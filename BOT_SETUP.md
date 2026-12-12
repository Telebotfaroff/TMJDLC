# TMJDLC — FileNext branch setup

This branch uses Telegram for the control bot and **FileNext as the only video destination**.

## Environment

The control bot uses the official Telegram Bot API through `python-telegram-bot`. Only `TG_BOT_TOKEN` is required; no API ID, API hash, MTProto session, or user account is needed. The old secondary uploader credentials, helper bot tokens, GitHub token, GoFile token, and FileNext environment key are not used.

Admins and the private backup-channel ID are hardcoded in `tmjdlc/polling_bot.py`. Automatic SQLite backups are sent to private channel -1005669240169 every 5 minutes and during graceful shutdown. A fresh host restores the latest pinned backup before queue initialization and worker startup. Existing non-empty databases are never overwritten. Make the bot an administrator in that channel with permission to send documents and pin messages. Compressed backups are limited to 20 MB.

## Install

```bash
pip install -e .
sudo apt-get update -qq && sudo apt-get install -y ffmpeg aria2
python -m playwright install --with-deps chromium
python -m tmjdlc.bot
```

The SQLite database defaults to `/content/tmjdlc.sqlite3`. Override it with `TMJDLC_DB_PATH`. The queue, settings, FileNext API keys, and upload records are local SQLite data; there is no GitHub database synchronization. Optional TMJDLC_BACKUP_INTERVAL_SECONDS changes the backup interval (default 300 seconds (5 minutes); minimum 300 seconds).

## Add FileNext API keys

Only admins can manage keys:

- `/addkey fn_live_YOUR_API_KEY` — add a key. The command message is deleted after processing where Telegram permits.
- `/keys` — show configured key slots with masked values.
- `/delkey 1` — remove the key in slot 1.

Keys are stored in SQLite, not in environment variables. Multiple configured keys are rotated between upload jobs.

## Delivery behavior

- FileNext is the only video upload destination.
- Telegram is used for bot commands, status messages, progress updates, and sending the FileNext share link.
- No Telegram video upload, Telegram channel destination, Telegram fallback, GoFile upload, or video splitting remains.
- API base: `https://videonext.in/api/v1` (legacy API hosts remain supported).
- Files up to 90 MiB use `POST /v1/upload`; larger files use the official chunked flow: `POST /v1/uploads`, signed part PUTs, and `POST /v1/uploads/{id}/complete`.
- Upload IDs are persisted in SQLite. On restart/retry, the bot checks `GET /v1/uploads/{id}` and skips parts already stored. Failed parts are retried individually.
- The video is never split into multiple deliverables; FileNext assembles the chunks into one file and one share URL (documented maximum 5 TB per file).
- Upload progress notifications are throttled; speed is not shown.

## Workers

- Download workers: configurable 1–4.
- FileNext upload workers: configurable 1–4.
- Ready backlog: configurable 0–2 per upload worker.
- Low-disk protection pauses new downloads.
- Successful downloads are cleaned locally when automatic cleanup is enabled.

## Notes

Keep the runtime active while jobs are processing. The local SQLite database and downloaded media are on the runtime's storage. Off-host SQLite backup/restore has not been wired into this branch yet.
