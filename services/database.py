import sqlite3
import os
from contextlib import contextmanager
from datetime import datetime
import json
from time import time
from urllib.request import ProxyHandler, Request, build_opener, urlopen
from config import SUPABASE_URL, SUPABASE_KEY

# Render's default filesystem is ephemeral. Set DATABASE_PATH to a mounted
# persistent disk (for example /var/data/bot_database.db) in production.
DB_PATH = os.getenv("DATABASE_PATH", "downloads/bot_database.db")
POSTGRES_URL = os.getenv("KHOJI_POSTGRES_URL")
SQL_PARAM = "%s" if POSTGRES_URL else "?"
MEDIA_CACHE_TTL = 7 * 24 * 60 * 60
DURABLE_DATABASE_URL = os.getenv("DURABLE_DATABASE_URL")
DURABLE_DATABASE_TOKEN = os.getenv("DURABLE_DATABASE_TOKEN")
durable_database_opener = build_opener(ProxyHandler({}))


def _durable_database(operation, **payload):
    request = Request(
        f"{DURABLE_DATABASE_URL.rstrip('/')}/{operation}",
        data=json.dumps(payload).encode(),
        headers={
            "Authorization": f"Bearer {DURABLE_DATABASE_TOKEN}",
            "Content-Type": "application/json",
            "User-Agent": "Khoji-Database/1.0",
        },
        method="POST",
    )
    with durable_database_opener.open(request, timeout=5) as response:
        return json.load(response)

def _remote():
    return bool(SUPABASE_URL and SUPABASE_KEY)

def _api(path, method="GET", payload=None, params=""):
    url = SUPABASE_URL.rstrip("/") + "/rest/v1/" + path + params
    body = json.dumps(payload).encode() if payload is not None else None
    req = Request(url, data=body, method=method, headers={
        "apikey": SUPABASE_KEY, "Authorization": f"Bearer {SUPABASE_KEY}",
        "Content-Type": "application/json", "Prefer": "return=representation,resolution=merge-duplicates"})
    with urlopen(req, timeout=15) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else []

@contextmanager
def get_connection():
    if POSTGRES_URL:
        import psycopg

        with psycopg.connect(POSTGRES_URL, connect_timeout=5) as conn:
            yield conn
        return

    os.makedirs(os.path.dirname(os.path.abspath(DB_PATH)), exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    try:
        with conn:
            yield conn
    finally:
        conn.close()

def init_db():
    if DURABLE_DATABASE_URL:
        _durable_database("ready")
        return
    if _remote():
        return
    with get_connection() as conn:
        cursor = conn.cursor()
        user_id_type = "BIGINT" if POSTGRES_URL else "INTEGER"
        cursor.execute(f'''
            CREATE TABLE IF NOT EXISTS users (
                user_id {user_id_type} PRIMARY KEY,
                username TEXT,
                joined_at DATE,
                downloads_count INTEGER DEFAULT 0
            )
        ''')
        conn.commit()

def init_media_cache():
    if not POSTGRES_URL:
        return
    with get_connection() as conn:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS media_cache (
                bot_id BIGINT NOT NULL,
                chat_id BIGINT NOT NULL,
                link_hash TEXT NOT NULL,
                file_id TEXT NOT NULL,
                kind TEXT NOT NULL CHECK (kind IN ('photo', 'video')),
                streaming BOOLEAN NOT NULL,
                expires_at BIGINT NOT NULL,
                PRIMARY KEY (bot_id, chat_id, link_hash)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS media_cache_expiry ON media_cache (expires_at)")


def get_cached_media(bot_id, chat_id, link_hash):
    if DURABLE_DATABASE_URL:
        result = _durable_database("cache-get", bot_id=bot_id, chat_id=chat_id, link_hash=link_hash)
        return result.get("media")
    if not POSTGRES_URL:
        return None
    with get_connection() as conn:
        return conn.execute("""
            SELECT file_id, kind, streaming FROM media_cache
            WHERE bot_id = %s AND chat_id = %s AND link_hash = %s AND expires_at > %s
        """, (bot_id, chat_id, link_hash, int(time()))).fetchone()


def save_cached_media(bot_id, chat_id, link_hash, file_id, kind, streaming):
    if DURABLE_DATABASE_URL:
        _durable_database("cache-put", bot_id=bot_id, chat_id=chat_id, link_hash=link_hash,
                          file_id=file_id, kind=kind, streaming=streaming,
                          expires_at=int(time()) + MEDIA_CACHE_TTL)
        return
    if not POSTGRES_URL:
        return
    now = int(time())
    with get_connection() as conn:
        conn.execute("DELETE FROM media_cache WHERE expires_at <= %s", (now,))
        conn.execute("""
            INSERT INTO media_cache (bot_id, chat_id, link_hash, file_id, kind, streaming, expires_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (bot_id, chat_id, link_hash) DO UPDATE SET
                file_id = excluded.file_id, kind = excluded.kind,
                streaming = excluded.streaming, expires_at = excluded.expires_at
        """, (bot_id, chat_id, link_hash, file_id, kind, streaming, now + MEDIA_CACHE_TTL))


def add_user(user_id: int, username: str = None):
    if not user_id:
        return
    if DURABLE_DATABASE_URL:
        _durable_database("add-user", user_id=user_id, username=username,
                          today=datetime.now().strftime("%Y-%m-%d"))
        return
    if _remote():
        _api("users", "POST", {"user_id": user_id, "username": username,
              "joined_at": datetime.now().strftime("%Y-%m-%d"), "downloads_count": 0},
             "?on_conflict=user_id")
        return
    init_db()
    with get_connection() as conn:
        cursor = conn.cursor()
        today = datetime.now().strftime("%Y-%m-%d")
        cursor.execute(f'''
            INSERT INTO users (user_id, username, joined_at, downloads_count)
            VALUES ({SQL_PARAM}, {SQL_PARAM}, {SQL_PARAM}, 0)
            ON CONFLICT(user_id) DO UPDATE SET
            username = COALESCE(excluded.username, users.username)
        ''', (user_id, username, today))
        conn.commit()

def increment_download(user_id: int):
    if not user_id:
        return
    if DURABLE_DATABASE_URL:
        _durable_database("increment-download", user_id=user_id)
        return
    if _remote():
        rows = _api("users", params=f"?user_id=eq.{user_id}&select=downloads_count")
        if rows:
            _api("users", "PATCH", {"downloads_count": rows[0]["downloads_count"] + 1},
                 f"?user_id=eq.{user_id}")
        return
    init_db()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(f'''
            UPDATE users 
            SET downloads_count = downloads_count + 1 
            WHERE user_id = {SQL_PARAM}
        ''', (user_id,))
        conn.commit()

def get_user_and_global_stats(user_id: int):
    if DURABLE_DATABASE_URL:
        return _durable_database("user-stats", user_id=user_id)
    if _remote():
        users = _api("users", params="?select=downloads_count")
        mine = _api("users", params=f"?user_id=eq.{user_id}&select=downloads_count")
        return {"user_downloads": mine[0]["downloads_count"] if mine else 0,
                "total_users": len(users),
                "total_downloads": sum(u.get("downloads_count", 0) or 0 for u in users)}
    init_db()
    with get_connection() as conn:
        cursor = conn.cursor()
        
        # Foydalanuvchining shaxsiy yuklab olishlari
        cursor.execute(f'SELECT downloads_count FROM users WHERE user_id = {SQL_PARAM}', (user_id,))
        user_row = cursor.fetchone()
        user_downloads = user_row[0] if user_row else 0
        
        # Jami barcha foydalanuvchilar (guruhdagilar + lichkadagilar)
        cursor.execute('SELECT COUNT(*) FROM users')
        total_users = cursor.fetchone()[0]

        # Jami barcha yuklab olishlar
        cursor.execute('SELECT SUM(downloads_count) FROM users')
        row = cursor.fetchone()
        total_downloads = row[0] if (row and row[0] is not None) else 0

        return {
            "user_downloads": user_downloads,
            "total_users": total_users,
            "total_downloads": total_downloads
        }

def get_stats():
    if DURABLE_DATABASE_URL:
        return _durable_database("stats", today=datetime.now().strftime("%Y-%m-%d"))
    if _remote():
        users = _api("users", params="?select=joined_at,downloads_count")
        today = datetime.now().strftime("%Y-%m-%d")
        return {"total_users": len(users), "today_users": sum(1 for u in users if u.get("joined_at") == today),
                "total_downloads": sum(u.get("downloads_count", 0) or 0 for u in users)}
    init_db()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute('SELECT COUNT(*) FROM users')
        total_users = cursor.fetchone()[0]

        today = datetime.now().strftime("%Y-%m-%d")
        cursor.execute(f'SELECT COUNT(*) FROM users WHERE joined_at = {SQL_PARAM}', (today,))
        today_users = cursor.fetchone()[0]

        cursor.execute('SELECT SUM(downloads_count) FROM users')
        row = cursor.fetchone()
        total_downloads = row[0] if (row and row[0] is not None) else 0

        return {
            "total_users": total_users,
            "today_users": today_users,
            "total_downloads": total_downloads
        }
