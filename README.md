# Video download bot

For a local install, use Python 3.11+, FFmpeg and Node.js 22+. Install
`requirements.txt`, copy `.env.example` to `.env`, set `BOT_TOKEN`, then run
`python bot.py`. The Dockerfile includes FFmpeg and Node.js.
Run only one polling process per bot token.
The bot must be an administrator of `@unbox_uzb` for reliable subscription checks.

The Dockerfile health check requests `GET /` on the container's loopback
address using `PORT` (default `10000`). It checks that the bot process can
serve HTTP. Keep Coolify's dashboard health-check override disabled to use
the image check. Configure single-container replacement for the polling bot.

## Diagnostics

- Check hosting logs for `Media download/upload failed` and the traceback.
- Instagram can behave differently on hosting IPs. If logs require authentication,
  configure `YTDLP_COOKIES_FILE` with a private Netscape-format cookies file.
  Do not commit cookies or tokens. Cookies do not guarantee access to every post.
- `RAPIDAPI_KEY` is optional and requires access to the configured API. On failure,
  Instagram falls back to yt-dlp.
- Update yt-dlp when a platform changes its extractor requirements.
- YouTube prefers up to 720p and skips formats reported to exceed the 50 MiB
  upload budget. When the size is unavailable, the downloader checks the completed
  file. `yt-dlp[default]` installs the JavaScript challenge scripts used with Node.js.
- `YOINKU_API_KEY` optionally enables the existing YouTube fallback when direct
  download fails. Set it as a runtime secret if you use this service.
- Store `downloads/bot_database.db` on persistent storage to preserve statistics.
- Self-pinging cannot guarantee continuous operation on hosting that suspends apps.

Run regression checks with `python -m unittest discover -s tests -v`.

## Verification on 2026-09-06

The supplied Instagram Reel `DcbOyxnir5M` downloaded locally as a 567251-byte MP4
with yt-dlp 2026.8.19, with both the original and revised Instagram downloader.
This does not reproduce the hosting failure. Hosting logs are needed to distinguish
IP restrictions, dependency versions, subscription checks and Telegram upload errors.
Telegram delivery and FFmpeg conversion were not tested end-to-end locally because
no bot token or FFmpeg executable was available.


## Replit deployment

The shared deployment uses one Reserved VM and pulls a pinned Khoji commit from
this repo. Its build and start commands are in the
[GetRestrictedMessages Replit branch](https://github.com/sapient369/GetRestrictedMessages/tree/codex/replit-production#replit-deployment).

For a standalone deployment, import this repo's `codex/replit-production` branch
as a Reserved VM background worker using `.replit`. Set `BOT_TOKEN`,
`DURABLE_DATABASE_URL`, and `DURABLE_DATABASE_TOKEN` in Publishing Secrets. Set
`YOINKU_API_KEY` if the YouTube fallback is enabled. The shared deployment uses
the same secrets with the `KHOJI_` prefix.

> [!IMPORTANT]
> **Keep the database in Cloudflare when moving Replit accounts.** Khoji's live
> stats and Telegram file cache belong to the Cloudflare Durable Object.
> Cached Telegram file IDs expire 90 days after they are saved. Cloudflare
> deletes expired entries automatically, including between bot deployments.
> In the next Replit account, import this branch and set the same Cloudflare
> gateway URL and its bearer token as publishing secrets. Stop the previous
> Telegram poller before starting the new one. Compare the startup stats with
> the previous deployment after the new worker connects. Store credentials in
> publishing secrets and keep them out of GitHub.

The Cloudflare Worker configuration is in `cloudflare/wrangler.jsonc`. To move
from PostgreSQL, run `cloudflare/import_postgres.py` against the old database
with a temporary import credential. Compare user, download, and cache counts
before switching hosts. Remove the migration credential after the final
snapshot. A Replit-to-Replit move uses the same Cloudflare database and skips
the PostgreSQL import.
