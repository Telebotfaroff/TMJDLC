# TMJDLC — Botnext deployment

This branch is prepared for the Botnext Python 3.11 runtime. It remains a single-language Python application; no Node.js/npm runtime is required.

## Botnext configuration

- Repository: `Telebotfaroff/TMJDLC`
- Branch: `botnext`
- Runtime: Python 3.11
- Install command: `python -m pip install --upgrade pip && pip install -r requirements.txt && python -m playwright install chromium`
- Start command: `python -m tmjdlc.bot`
- Process type: long-running worker/background process (not a short-lived web request or scheduled task)

The repository also includes `runtime.txt`, `Procfile`, and `start_botnext.sh`. If Botnext uses the Procfile, it starts the same Python worker and installs Chromium before launch.

## Required environment

- `TG_BOT_TOKEN` — Telegram Bot API token. This must be a non-empty value.

Recommended environment:

- `TMJDLC_DATA_DIR=./data`
- `TMJDLC_DB_PATH=./data/tmjdlc.sqlite3`
- `TMJDLC_WORK_DIR=./data/work`
- `TMJDLC_MAX_WORKERS=2` (hard cap for each worker pool; increase only after checking resources)
- `TMJDLC_DOWNLOAD_FRAGMENTS=2`
- `FILENEXT_PART_WORKERS=2`
- `TMJDLC_MIN_FREE_DISK_GB=0.5`
- `TMJDLC_MAX_PENDING_UPLOADS=0`

If Botnext offers persistent storage, mount it and set all three data paths under that mount. Without persistent storage, local SQLite and downloaded files can be lost when the container is replaced; Telegram backup/restore remains enabled, but a persistent volume is preferred.

`FILENEXT_DEVELOPER_KEY` is optional. Users still connect their own FileNext API keys through the bot. Admin IDs and the Telegram backup-channel ID remain configured in `tmjdlc/polling_bot.py` as in the existing branch.

## Runtime requirements

Javtiful stream resolution uses Playwright Chromium. The install command downloads the browser binary. The Botnext base image must also provide the Linux shared libraries required by Chromium; if Botnext supports a build step with system-package installation, install Chromium's Playwright dependencies there. FFmpeg is not required for the core download/upload path; video-thumbnail extraction is optional and is skipped if FFmpeg is unavailable.

## Small-instance defaults

The Botnext branch starts with one download worker and one upload worker, with a configurable hard cap of two per pool and zero ready-buffer uploads by default. Set `TMJDLC_MAX_WORKERS` higher only after confirming the instance has enough RAM, CPU and disk. The disk reserve defaults to 0.5 GiB and is capped against the host's available disk size so a small instance does not remain permanently paused by the previous 5 GiB minimum.

## Launch

After setting `TG_BOT_TOKEN`, deploy the `botnext` branch as a long-running Python worker. Check startup logs for `Telegram Bot API started` and `Local SQLite queue ready`. If Chromium fails to launch because a shared library is missing, add the Playwright Chromium OS dependencies to the build image; installing the browser package alone cannot provide missing system libraries.
