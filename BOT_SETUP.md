# TMJDLC — FileNext branch setup

This branch uses Telegram for the control bot and **FileNext as the only video destination**.

## Environment

The current Pyrogram control-bot runtime requires:

- `TG_BOT_TOKEN`
- `TG_API_ID`
- `TG_API_HASH`

The API ID/hash are only used by the current Telegram command/control client. They are not used to upload videos. The old secondary uploader credentials, helper bot tokens, GitHub token, GoFile token, and FileNext environment key are not used.

Admins and the private backup-channel ID are hardcoded in `tmjdlc/polling_bot.py`. Automatic Telegram SQLite backup/restore is still a separate pending implementation; do not assume a remote backup exists yet.

## Install

```bash
pip install -e .
sudo apt-get update -qq && sudo apt-get install -y ffmpeg aria2
python -m playwright install --with-deps chromium
python -m tmjdlc.bot
```

The SQLite database defaults to `/content/tmjdlc.sqlite3`. Override it with `TMJDLC_DB_PATH`. The queue, settings, FileNext API keys, and upload records are local SQLite data; there is no GitHub database synchronization.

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
- The current reference uploader uses `POST https://openfile.one/api/v1/upload` with Bearer authentication and multipart form data.
- The verified standard-upload limit is 2 GiB. Larger files fail clearly and are not split. Resumable upload support is not implemented.
- Upload progress notifications are throttled; speed is not shown.

## Workers

- Download workers: configurable 1–4.
- FileNext upload workers: configurable 1–4.
- Ready backlog: configurable 0–2 per upload worker.
- Low-disk protection pauses new downloads.
- Successful downloads are cleaned locally when automatic cleanup is enabled.

## Notes

Keep the runtime active while jobs are processing. The local SQLite database and downloaded media are on the runtime's storage. Off-host SQLite backup/restore has not been wired into this branch yet.
