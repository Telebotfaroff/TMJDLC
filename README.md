# TMJDLC

A Python-based Javtiful downloader with a Telegram bot interface. It uses WZGram for Telegram, yt-dlp for downloads, Playwright for stream detection, SQLite for the job queue, and a private GitHub repository for persistent data.

## Features

- Single-video and channel batch downloads.
- Automatic 720p video selection.
- Persistent queue with retry, cancellation, and restart recovery.
- Separate download and upload workers with configurable limits.
- Telegram, GoFile, or combined delivery.
- Automatic MP4 validation and splitting for large Telegram uploads.
- Live process, queue, worker, and storage status.
- Javtiful channel catalogue.
- GitHub-backed database snapshots and configuration.

## Run in Google Colab

1. Open the [TMJDLC Colab notebook](https://colab.research.google.com/github/Telebotfaroff/TMJDLC/blob/main/notebooks/TMJDLC_Download_Test.ipynb).
2. Provide `GITHUB_TOKEN` as a Colab Secret or environment variable.
3. Run the notebook cells and keep the runtime active while jobs are processing.

The GitHub token needs read/write access to the private `gitroff/Database` repository. On first startup, the bot creates the required data layout. Add Telegram credentials to `config/secrets.json` in that private repository.

**Runtime note:** Colab is temporary and may disconnect or reclaim an idle session. Queue and configuration snapshots are stored in GitHub, but downloaded media on temporary Colab storage is not guaranteed to survive a disconnect. Run only one active TMJDLC instance against the same data repository at a time.

## Bot commands

Use `/start` to open the bot menu.

| Command | Purpose |
|---|---|
| `/dl` | Download a Javtiful video |
| `/batch` | Download videos from a Javtiful channel |
| `/queue` | View queued jobs |
| `/cancel` | Cancel a job or batch |
| `/retry` | Retry a failed job |
| `/settings` | Configure workers and delivery |
| `/channels` | Browse the channel catalogue |
| `/processes` | View active and waiting processes |
| `/storage` | View storage status |
| `/help` | Show help |

The Telegram menu also provides upload destination, worker settings, and menu customization.

## Upload configuration

Choose Telegram, GoFile, or Both from **Upload Destination** in the bot menu.

- Telegram uploads use the configured primary bot and optional helper or secondary upload-only bots.
- Videos larger than 1,950,000,000 bytes are split into sequentially uploaded MP4 parts.
- GoFile can use `GOFILE_API_TOKEN` from the private repository's `config/secrets.json`. If no token is supplied, the bot uses a persistent guest account.
- GoFile uploads are grouped into public folders, with folder state and upload records persisted in the database.

Optional secondary Telegram upload credentials are `TG_SECONDARY_BOT_TOKEN`, `TG_SECONDARY_API_ID`, and `TG_SECONDARY_API_HASH`. Configure all three together and grant the secondary bot posting permission in the destination channel.

## Runtime settings

Worker limits and disk safeguards are configurable through the bot settings and environment:

- Download workers: 1–2.
- Upload workers: 1–4.
- Per-worker waiting upload backlog: 0–2.
- Minimum free disk before pausing new downloads: `TMJDLC_MIN_FREE_DISK_GB` (default: 3 GiB).
- Disable automatic local cleanup with `TMJDLC_AUTO_CLEAN=false`.

FFmpeg and FFprobe are required for media validation and thumbnail generation.

## Javtiful stream detection

See the [Javtiful Stream Detection Guide](docs/JAVTIFUL_STREAM_DETECTION.md) for the browser-capture workflow, request-header handling, stream handoff, MP4 validation, troubleshooting, and maintenance notes.

## Project stack

- Python
- WZGram / Telegram MTProto
- Playwright
- yt-dlp
- SQLite
- GitHub-backed persistence
- FFmpeg / FFprobe
