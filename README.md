# TMJDLC

A Python-based Javtiful downloader with a Telegram control bot and **FileNext-only video delivery**. The job queue, settings, API keys, and upload history are stored locally in SQLite.

## Features

- Single-video and Javtiful channel batch downloads.
- Automatic 720p selection.
- Durable local SQLite queue with retry, cancellation, and worker leases.
- Separate download and FileNext upload workers.
- FileNext API-key management inside Telegram.
- Telegram messages are used for bot commands, controls, and progress notifications only.
- No Telegram video uploads, no Telegram fallback, no GoFile, and no video splitting.
- Files above FileNext's verified 2 GiB standard-upload limit fail clearly.
- Live queue, worker, process, and storage status.

## Run

Install the project and runtime tools:

```bash
pip install -e .
sudo apt-get update -qq && sudo apt-get install -y ffmpeg aria2
python -m playwright install --with-deps chromium
```

Current runtime configuration:

- `TG_BOT_TOKEN`
- `TG_API_ID`
- `TG_API_HASH`

The current command/control layer still uses Pyrogram, so the API ID and API hash are required by that layer. They are not used for video uploads. FileNext API keys are added through the bot and stored in SQLite; no FileNext key environment variable is required.

The database path defaults to `/content/tmjdlc.sqlite3` and can be changed with `TMJDLC_DB_PATH`. SQLite file permissions are restricted where the host supports it. Local SQLite is not automatically backed up off-host yet.

## Bot commands

| Command | Purpose |
|---|---|
| `/start` | Open the dashboard |
| `/dl URL` | Download one Javtiful video |
| `/batch URL` | Inspect and queue a Javtiful channel |
| `/queue` | View and manage jobs |
| `/cancel JOB_ID` | Cancel a job |
| `/retry JOB_ID` | Retry a failed job |
| `/settings` | Configure workers |
| `/addkey KEY` | Add a FileNext API key (admins) |
| `/keys` | List masked FileNext key slots |
| `/delkey SLOT` | Remove a FileNext key (admins) |
| `/processes` | View active and waiting processes |
| `/storage` | View runtime storage |
| `/help` | Show help |

## FileNext delivery

- Endpoint: `https://openfile.one/api/v1/upload`
- Authentication: Bearer API key.
- Upload uses multipart form data.
- A successful response must contain both `file_id` and `share_url`.
- API keys are stored in the SQLite settings table and can be rotated across configured keys.
- Upload progress is throttled in Telegram; transfer speed is not displayed.
- Files above 2 GiB are rejected without splitting. Resumable uploads are not enabled because a verified resumable endpoint has not been found in the reference implementation.

## Runtime settings

- Download workers: 1–4.
- FileNext upload workers: 1–4.
- Ready backlog per upload worker: 0–2.
- Minimum free disk before pausing downloads: `TMJDLC_MIN_FREE_DISK_GB` (default 3 GiB).
- Automatic local cleanup: `TMJDLC_AUTO_CLEAN` (default true).

FFmpeg and FFprobe are used for media probing and download validation.

## Javtiful stream detection

See [Javtiful Stream Detection Guide](docs/JAVTIFUL_STREAM_DETECTION.md).
