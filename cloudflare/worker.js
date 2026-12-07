import { DurableObject } from "cloudflare:workers";

const operations = new Set([
  "/ready", "/add-user", "/increment-download", "/user-stats", "/stats",
  "/cache-get", "/cache-put", "/import-postgres",
]);
const encoder = new TextEncoder();
const SECONDS_PER_DAY = 24 * 60 * 60;
const CACHE_TTL = 90 * SECONDS_PER_DAY;
const LEGACY_CACHE_TTL = 7 * SECONDS_PER_DAY;
const CACHE_TTL_EXTENSION = CACHE_TTL - LEGACY_CACHE_TTL;
const validId = value => Number.isSafeInteger(value) && value !== 0;
const validDate = value => typeof value === "string" && /^\d{4}-\d{2}-\d{2}$/.test(value);
const now = () => Math.floor(Date.now() / 1000);
const json = (body, status = 200) =>
  Response.json(body, { status, headers: { "Cache-Control": "no-store" } });

function authorized(request, token) {
  if (!token || token.length < 32) return false;
  const actual = encoder.encode(request.headers.get("Authorization") ?? "");
  const expected = encoder.encode(`Bearer ${token}`);
  return actual.length === expected.length && crypto.subtle.timingSafeEqual(actual, expected);
}

async function authorizedImport(request, expectedHash) {
  if (!expectedHash || !/^[0-9a-f]{64}$/.test(expectedHash)) return false;
  const match = /^Bearer ([0-9a-f]{64})$/.exec(request.headers.get("Authorization") ?? "");
  if (!match) return false;
  const digest = new Uint8Array(await crypto.subtle.digest("SHA-256", encoder.encode(match[1])));
  const hex = Array.from(digest, value => value.toString(16).padStart(2, "0")).join("");
  return crypto.subtle.timingSafeEqual(encoder.encode(hex), encoder.encode(expectedHash));
}
function validCacheKey(botId, chatId, linkHash) {
  return validId(botId) && validId(chatId) && typeof linkHash === "string" && /^[0-9a-f]{64}$/.test(linkHash);
}

function validCacheRow(row) {
  return Array.isArray(row) && row.length === 7 && validCacheKey(...row.slice(0, 3)) &&
    typeof row[3] === "string" && row[3].length >= 1 && row[3].length <= 1024 &&
    (row[4] === "photo" || row[4] === "video") && typeof row[5] === "boolean" &&
    Number.isSafeInteger(row[6]) && row[6] > 0;
}

export class KhojiDatabase extends DurableObject {
  constructor(ctx, env) {
    super(ctx, env);
    this.sql = ctx.storage.sql;
    this.sql.exec(`CREATE TABLE IF NOT EXISTS media_cache (
      bot_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, link_hash TEXT NOT NULL,
      file_id TEXT NOT NULL, kind TEXT NOT NULL CHECK (kind IN ('photo', 'video')),
      streaming INTEGER NOT NULL, expires_at INTEGER NOT NULL,
      PRIMARY KEY (bot_id, chat_id, link_hash)
    )`);
    this.sql.exec("CREATE INDEX IF NOT EXISTS media_cache_expiry ON media_cache (expires_at)");

    // Migrate existing entries once, keeping their original cache dates.
    const storage = ctx.storage;
    storage.transactionSync(() => {
      if (storage.kv.get("media-cache-retention-90")) return;
      this.sql.exec("DELETE FROM media_cache WHERE expires_at <= ?", now());
      this.sql.exec("UPDATE media_cache SET expires_at = expires_at + ?", CACHE_TTL_EXTENSION);
      storage.kv.put("media-cache-retention-90", true);
    });
    ctx.blockConcurrencyWhile(async () => {
      if (await storage.getAlarm() === null) await this.scheduleCacheCleanup();
    });
  }

  async scheduleCacheCleanup() {
    const storage = this.ctx.storage;
    const scheduled = await storage.getAlarm();
    const { expires_at: expiry } = this.sql.exec("SELECT MIN(expires_at) AS expires_at FROM media_cache").one();
    if (expiry === null) {
      if (scheduled !== null) await storage.deleteAlarm();
      return;
    }
    if (scheduled !== expiry * 1000) await storage.setAlarm(expiry * 1000);
  }

  async alarm() {
    this.sql.exec("DELETE FROM media_cache WHERE expires_at <= ?", now());
    await this.scheduleCacheCleanup();
  }

  stats() {
    return this.sql.exec(`SELECT COUNT(*) AS total_users,
      COALESCE(SUM(downloads_count), 0) AS total_downloads FROM khoji_users`).one();
  }

  saveCache([botId, chatId, hash, fileId, kind, streaming, expiresAt]) {
    this.sql.exec(`INSERT INTO media_cache VALUES (?, ?, ?, ?, ?, ?, ?)
      ON CONFLICT(bot_id, chat_id, link_hash) DO UPDATE SET
      file_id = excluded.file_id, kind = excluded.kind, streaming = excluded.streaming,
      expires_at = excluded.expires_at WHERE excluded.expires_at >= media_cache.expires_at`,
      botId, chatId, hash, fileId, kind, Number(streaming), expiresAt);
  }

  async importRows({ users, media }) {
    if (!Array.isArray(users) || !Array.isArray(media) || users.length === 0 ||
        users.some(row => !Array.isArray(row) || row.length !== 4 || !validId(row[0]) ||
          (row[1] !== null && typeof row[1] !== "string") ||
          (row[2] !== null && !validDate(row[2])) ||
          (row[3] !== null && (!Number.isSafeInteger(row[3]) || row[3] < 0))) ||
        media.some(row => !validCacheRow(row))) return { status: 400 };
    if (new Set(users.map(row => row[0])).size !== users.length) return { status: 400 };

    const currentTime = now();
    const cacheCount = this.ctx.storage.transactionSync(() => {
      for (const [id, username, joinedAt, downloads] of users) {
        this.sql.exec(`INSERT INTO khoji_users VALUES (?, ?, ?, ?)
          ON CONFLICT (user_id) DO UPDATE SET
          username = COALESCE(excluded.username, khoji_users.username),
          joined_at = COALESCE(MIN(khoji_users.joined_at, excluded.joined_at),
                               khoji_users.joined_at, excluded.joined_at),
          downloads_count = MAX(COALESCE(khoji_users.downloads_count, 0), excluded.downloads_count)`,
          id, username, joinedAt, downloads ?? 0);
      }
      this.sql.exec("DELETE FROM media_cache WHERE expires_at <= ?", currentTime);
      for (const row of media) {
        if (row[6] > currentTime) this.saveCache([...row.slice(0, 6), row[6] + CACHE_TTL_EXTENSION]);
      }
      return this.sql.exec("SELECT COUNT(*) AS total FROM media_cache").one().total;
    });
    await this.scheduleCacheCleanup();
    return { status: 200, result: { ...this.stats(), cache_rows: cacheCount } };
  }

  async khojiDatabase(operation, args) {
    const stage = this.sql.exec("SELECT stage FROM khoji_storage_state WHERE singleton = 1").toArray()[0]?.stage;
    if (stage !== "ready") return { status: 503 };

    const { user_id, username, today, bot_id, chat_id, link_hash, file_id, kind, streaming } = args;
    switch (operation) {
      case "/ready": return { status: 200 };
      case "/add-user":
        if (!validId(user_id) || !validDate(today) || (username !== null && typeof username !== "string")) return { status: 400 };
        this.sql.exec(`INSERT INTO khoji_users VALUES (?, ?, ?, 0) ON CONFLICT(user_id) DO UPDATE
          SET username = COALESCE(excluded.username, khoji_users.username)`, user_id, username, today);
        return { status: 200 };
      case "/increment-download":
        if (!validId(user_id)) return { status: 400 };
        this.sql.exec("UPDATE khoji_users SET downloads_count = COALESCE(downloads_count, 0) + 1 WHERE user_id = ?", user_id);
        return { status: 200 };
      case "/user-stats": {
        if (!validId(user_id)) return { status: 400 };
        const user = this.sql.exec("SELECT downloads_count FROM khoji_users WHERE user_id = ?", user_id).toArray()[0];
        return { status: 200, result: { ...this.stats(), user_downloads: user?.downloads_count ?? 0 } };
      }
      case "/stats": {
        if (!validDate(today)) return { status: 400 };
        const todayUsers = this.sql.exec("SELECT COUNT(*) AS total FROM khoji_users WHERE joined_at = ?", today).one().total;
        return { status: 200, result: { ...this.stats(), today_users: todayUsers } };
      }
      case "/cache-get": {
        if (!validCacheKey(bot_id, chat_id, link_hash)) return { status: 400 };
        const item = this.sql.exec(`SELECT file_id, kind, streaming FROM media_cache
          WHERE bot_id = ? AND chat_id = ? AND link_hash = ? AND expires_at > ?`,
          bot_id, chat_id, link_hash, now()).toArray()[0];
        return { status: 200, result: { media: item ? [item.file_id, item.kind, Boolean(item.streaming)] : null } };
      }
      case "/cache-put": {
        const row = [bot_id, chat_id, link_hash, file_id, kind, streaming, now() + CACHE_TTL];
        if (!validCacheRow(row)) return { status: 400 };
        this.saveCache(row);
        await this.scheduleCacheCleanup();
        return { status: 200 };
      }
      case "/import-postgres": return this.importRows(args);
      default: return { status: 404 };
    }
  }
}

export default {
  async fetch(request, env) {
    const { pathname } = new URL(request.url);
    const importing = pathname === "/import-postgres";
    if (request.method !== "POST" || !operations.has(pathname)) return new Response(null, { status: 404 });
    const allowed = importing
      ? await authorizedImport(request, env.KHOJI_IMPORT_TOKEN_SHA256)
      : authorized(request, env.KHOJI_GATEWAY_TOKEN);
    if (!allowed) return new Response(null, { status: 404 });

    let args;
    try {
      const body = await request.text();
      if (body.length > (importing ? 1024 * 1024 : 4096)) return json({}, 413);
      args = JSON.parse(body);
    } catch {
      return json({}, 400);
    }
    if (!args || typeof args !== "object" || Array.isArray(args)) return json({}, 400);

    const database = env.KHOJI_DATABASE.jurisdiction("eu").getByName("singleton");
    const { status, result } = await database.khojiDatabase(pathname, args);
    return json(result ?? {}, status);
  },
};
