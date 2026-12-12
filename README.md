# TMJDLC

[Open in Google Colab](https://colab.research.google.com/github/Telebotfaroff/TMJDLC/blob/filenext/notebooks/TMJDLC_FileNext_Colab.ipynb)
A Python-based Javtiful downloader with a Telegram control bot and **FileNext-only video delivery**. The job queue, settings, API keys, and upload history are stored locally in SQLite.

## Features

- Single-video and Javtiful channel batch downloads.
- Automatic 720p selection.
- Durable local SQLite queue with retry, cancellation, and worker leases.
- Separate download and FileNext upload workers.
- FileNext API-key management inside Telegram.
- Telegram messages are used for bot commands, controls, and progress notifications only.
- No Telegram video uploads, no Telegram fallback, no GoFile, and no video splitting.
- Small files use FileNext's single-request endpoint; large files use its resumable chunked-upload API (up to the documented 5 TB per file).
- Live queue, worker, process, system RAM, and storage status.

## Run

Install the project and runtime tools:

```bash
pip install -e .
sudo apt-get update -qq && sudo apt-get install -y ffmpeg aria2
python -m playwright install --with-deps chromium
```

Current runtime configuration:

- `TG_BOT_TOKEN`
The command/control layer uses `python-telegram-bot` over the official Telegram Bot API. Only the bot token is required for Telegram; no API ID, API hash, MTProto session, or user account is used. Each user connects their own FileNext API key with `/setkey`; the key is validated and stored against that Telegram user ID in SQLite. Set `FILENEXT_DEVELOPER_KEY` on the server to enable developer attribution and commission. This server key is never sent to users.

The database path defaults to `/content/tmjdlc.sqlite3` and can be changed with `TMJDLC_DB_PATH`. SQLite file permissions are restricted where the host supports it. SQLite is backed up to private Telegram channel -1005669240169 every 5 minutes and during graceful shutdown. A fresh host restores the latest pinned backup before queue initialization. Existing non-empty local databases are never overwritten. The bot must be an administrator in the backup channel with permission to post and pin messages. Compressed backups are limited to Telegram Bot API's 20 MB download limit.

## Bot commands

| Command | Access | Purpose |
|---|---|---|
| `/start` | Everyone | Open the bot welcome screen |
| `/help` | Everyone | Show setup and command help |
| `/setkey` | Everyone | Connect your personal FileNext API key |
| `/setchannel` | Everyone | Open channel publishing controls; connect/change using the button and forward a channel post |
| `/setchannel off` | Everyone | Disable channel publishing (also available with the Disconnect button) |
| `/samples` | Everyone | Choose sample screenshots with ON/OFF buttons |
| Send Javtiful URL | Everyone | Start a single-video download |
| `/dl URL` | Admins | Download one Javtiful video |
| `/batch URL` | Admins | Inspect and queue a Javtiful channel |
| `/queue`, `/cancel`, `/retry` | Admins | Manage jobs |
| `/settings`, `/panel` | Admins | Configure workers and view status |
| `/addkey`, `/keys`, `/delkey` | Admins | Manage server FileNext key slots |
| `/processes`, `/storage`, `/system` | Admins | View runtime, RAM, CPU, and storage details |
| `/earnings` | Admins | View developer earnings |

## Telegram delivery

- Every completed FileNext share link is sent to the requesting user's private bot chat.
- Channel publishing is optional. Use `/setchannel @channelname` to also publish the title, thumbnail, and FileNext link in a channel where the bot is an administrator.
- Use `/setchannel off` to disable channel publishing and return to private-chat-only delivery.

## FileNext delivery

- API base: `https://videonext.in/api/v1` (older FileNext API hosts remain supported).
- Authentication: Bearer API key.
- Files up to 90 MiB use multipart `POST /v1/upload`; larger files use `POST /v1/uploads`, signed part PUTs, and `/complete`.
- Chunked uploads resume from SQLite-persisted `upload_id` state and FileNext's uploaded-parts status; failed parts are retried individually.
- A successful response must contain both `file_id` and `share_url`.
- API keys are stored in the SQLite settings table and can be rotated across configured keys.
- Upload progress is throttled in Telegram; transfer speed is not displayed.
- Videos are never split into separate deliverables. FileNext internally stores large uploads as chunks and returns one share URL.

## Runtime settings

- Global task limit: automatically detected from available RAM and free disk, capped at 40 concurrent jobs.
- Protected free-storage reserve: 5 GiB by default; admins can raise it to 8, 10, or 15 GiB from Settings → Storage reserve.
- RAM safety budget: reserve 2 GiB for the runtime and 2 GiB per active job.
- Disk safety budget: reserve at least 5 GiB (configurable upward in Settings) plus up to 2 GiB per active job.
- Capacity is recalculated every 15 seconds and also checked before accepting each request.
- FileNext upload workers: 1–4, independently configurable.
- Automatic local cleanup: `TMJDLC_AUTO_CLEAN` (default true).

FFmpeg and FFprobe are used for media probing and download validation.

## Javtiful stream detection

See [Javtiful Stream Detection Guide](docs/JAVTIFUL_STREAM_DETECTION.md).
