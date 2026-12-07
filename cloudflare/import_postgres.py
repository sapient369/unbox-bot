import json
import os
from getpass import getpass
from urllib.request import Request, urlopen

import psycopg


GATEWAY = "https://khoji-database-gateway.uzonline.workers.dev/import-postgres"


def main():
    database_url = os.environ["KHOJI_POSTGRES_DATABASE_URL"]
    with psycopg.connect(database_url, connect_timeout=5) as connection:
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
        users = connection.execute(
            "SELECT user_id, username, joined_at::text, downloads_count FROM users ORDER BY user_id"
        ).fetchall()
        media = connection.execute(
            """SELECT bot_id, chat_id, link_hash, file_id, kind, streaming, expires_at
               FROM media_cache WHERE expires_at > EXTRACT(EPOCH FROM now())"""
        ).fetchall()

    token = os.getenv("KHOJI_IMPORT_TOKEN") or getpass("Cloudflare migration token: ")
    data = json.dumps({"users": users, "media": media}).encode()
    request = Request(
        GATEWAY, data=data, headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "Khoji-Database/1.0",
        }, method="POST",
    )
    with urlopen(request, timeout=20) as response:
        stats = json.load(response)
    source_downloads = sum(row[3] or 0 for row in users)
    if stats["total_users"] < len(users) or stats["total_downloads"] < source_downloads:
        raise RuntimeError("Cloudflare totals are lower than the PostgreSQL snapshot.")
    print(f"PostgreSQL snapshot: {len(users)} users, {source_downloads} downloads, {len(media)} cache rows")
    print(f"Cloudflare verified: {stats['total_users']} users, {stats['total_downloads']} downloads, "
          f"{stats['cache_rows']} cache rows")


if __name__ == "__main__":
    main()
