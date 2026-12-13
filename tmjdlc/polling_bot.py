"""TMJDLC admin bot with FileNext-only video delivery."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import time
import uuid
from pathlib import Path
from io import BytesIO
from urllib.parse import urlparse

from dotenv import load_dotenv
from telegram import BotCommand, InlineKeyboardButton, InputMediaPhoto
from telegram.constants import ParseMode
from telegram.error import NetworkError, RetryAfter
from telegram.ext import (
    ApplicationBuilder, CallbackQueryHandler, CommandHandler, Defaults, MessageHandler,
    filters,
)
from telegram import InlineKeyboardMarkup as TelegramInlineKeyboardMarkup

from tmjdlc.bot_queue import JobQueue
from tmjdlc.telegram_backup import backup_to_telegram, restore_from_telegram
from tmjdlc.providers.javtiful import JavtifulProvider
from tmjdlc.providers.javtiful.channel import JavtifulChannelScraper

load_dotenv()

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(name)s | %(message)s")
# httpx logs Telegram Bot API URLs containing the bot token; keep them out of runtime logs.
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("tmjdlc.telegram")

TOKEN = os.getenv("TG_BOT_TOKEN", "").strip()
DEVELOPER_KEY = os.getenv("FILENEXT_DEVELOPER_KEY", "").strip()
ADMINS = {7367490186, 9241622805}  # Hardcoded bot administrators
BACKUP_CHAT_ID = -1005669240169  # Private Telegram channel for SQLite backups
BACKUP_INTERVAL_SECONDS = max(300, int(os.getenv("TMJDLC_BACKUP_INTERVAL_SECONDS", "300")))
# Up to 40 download worker tasks are pre-created; admin setting controls active jobs.
MAX_WORKERS = max(1, min(40, int(os.getenv("TMJDLC_MAX_WORKERS", "2"))))
MAX_UPLOAD_WORKERS = MAX_WORKERS  # Upload slots follow the same admin-selected global limit.
MAX_UPLOAD_FILE_BYTES = 2 * 1024 * 1024 * 1024  # FileNext-only branch: reject files above 2 GiB.
DOWNLOAD_FRAGMENTS = max(1, min(16, int(os.getenv("TMJDLC_DOWNLOAD_FRAGMENTS", "2"))))
POLL_SECONDS = max(2, int(os.getenv("TMJDLC_QUEUE_POLL_SECONDS", "4")))
MAX_PENDING_UPLOADS = max(0, min(2, int(os.getenv("TMJDLC_MAX_PENDING_UPLOADS", "0"))))
UPLOAD_QUEUE_POLL_SECONDS = max(1, int(os.getenv("TMJDLC_UPLOAD_QUEUE_POLL_SECONDS", "2")))
LEASE = max(900, int(os.getenv("TMJDLC_JOB_LEASE_SECONDS", "3600")))
DATA_DIR = Path(os.getenv("TMJDLC_DATA_DIR", "./data")).expanduser()
WORK = Path(os.getenv("TMJDLC_WORK_DIR", str(DATA_DIR / "work"))).expanduser()
MIN_FREE_DISK_GB = max(0.25, float(os.getenv("TMJDLC_MIN_FREE_DISK_GB", "0.5")))
DEFAULT_WORKER_LIMIT = 1
AUTO_CLEAN = os.getenv("TMJDLC_AUTO_CLEAN", "true").strip().lower() in {"1", "true", "yes", "on"}
PROGRESS_STEP = max(1, int(os.getenv("TMJDLC_NOTIFY_PROGRESS_STEP", "5")))
PROGRESS_INTERVAL_SECONDS = max(4.0, float(os.getenv("TMJDLC_NOTIFY_INTERVAL_SECONDS", "5")))

VIDEO_ID = re.compile(r"/video/(\d+)", re.I)
CHANNEL_URL = re.compile(r"https?://(?:www\.)?javtiful\.com/channel/[\w-]+/?(?:\?[^\s]*)?", re.I)

VIDEO_CODE = re.compile(r"(?i)([a-z0-9]{2,}(?:-[a-z0-9]{2,})*-\d{2,})")


def video_title_from_url(url: str, fallback_id: str) -> str:
    """Extract a catalogue code from the video URL slug, falling back safely."""
    parts = [part for part in urlparse(url).path.split("/") if part]
    slug = parts[-1] if parts and parts[-1].lower() != "video" else ""
    match = VIDEO_CODE.search(slug)
    if match:
        return match.group(1).upper()
    if slug and not slug.isdigit():
        return re.sub(r"[-_]+", " ", slug).strip().title()
    return fallback_id


def probe_video(path: Path) -> dict:
    """Read Telegram video attributes from the actual downloaded media."""
    result = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0",
         "-show_entries", "stream=width,height:format=duration",
         "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    payload = json.loads(result.stdout or "{}")
    stream = (payload.get("streams") or [{}])[0]
    duration = float((payload.get("format") or {}).get("duration") or 0)
    return {
        "duration": max(0, int(round(duration))),
        "width": int(stream.get("width") or 0),
        "height": int(stream.get("height") or 0),
    }



if not TOKEN or not ADMINS:
    raise RuntimeError("Set TG_BOT_TOKEN. Admin IDs are configured in the source.")

queue = JobQueue(max_attempts=int(os.getenv("TMJDLC_JOB_MAX_ATTEMPTS", "3")))
WORK.mkdir(parents=True, exist_ok=True)
worker_id = f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"
workers: list[asyncio.Task] = []
backup_task: asyncio.Task | None = None
parallel = MAX_WORKERS
active = 0
condition = asyncio.Condition()
# Four upload workers share one queue and one global in-process transfer cap.
channel_state: dict[int, dict] = {}
download_state: set[int] = set()
filenext_key_input_state: set[int] = set()
user_key_input_state: set[int] = set()
channel_setup_state: set[int] = set()
log_channel_setup_state: set[int] = set()
submission_lock = asyncio.Lock()
resource_monitor_task: asyncio.Task | None = None
upload_ready_event = asyncio.Event()
# Per-job progress and completion messages remain enabled during normal processing.
progress_notifications_enabled = True
_status_edit_locks: dict[tuple[int, int], asyncio.Lock] = {}
# One consolidated progress message per admin chat; original per-job message IDs
# are retained only as keys for their individual progress blocks.
_universal_status_message_ids: dict[int, int] = {}
_live_transfer_metrics: dict[int, dict] = {}
_dashboard_refresh_locks: dict[int, asyncio.Lock] = {}

class InlineKeyboardMarkup(TelegramInlineKeyboardMarkup):
    """Keep the existing row-list keyboard construction with python-telegram-bot."""
    def __init__(self, inline_keyboard):
        super().__init__(inline_keyboard=inline_keyboard)


class BotAPIClient:
    """Small Bot API facade shared by command handlers and background workers."""
    def __init__(self):
        self.bot = None

    async def send_message(self, *args, **kwargs):
        return await self.bot.send_message(*args, **kwargs)

    async def edit_message_text(self, chat_id, message_id, text, **kwargs):
        return await self.bot.edit_message_text(
            text=text, chat_id=chat_id, message_id=message_id, **kwargs
        )

    async def get_me(self):
        return await self.bot.get_me()

    async def get_chat_member(self, chat_id, user_id):
        return await self.bot.get_chat_member(chat_id=chat_id, user_id=user_id)


app = BotAPIClient()


# Admin/status notifications are isolated from media transfers.
# Telegram rate limits must never hold a download or upload worker hostage.
_raw_app_send_message = app.send_message
_telegram_send_lock = asyncio.Lock()
_telegram_send_last_at = 0.0
_telegram_send_blocked_until = 0.0
TELEGRAM_SEND_INTERVAL_SECONDS = max(
    1.0, float(os.getenv("TMJDLC_TELEGRAM_SEND_INTERVAL_SECONDS", "1.2"))
)


def _flood_wait_seconds(exc: RetryAfter) -> float:
    """Normalize python-telegram-bot RetryAfter values across library versions."""
    value = getattr(exc, "retry_after", 1)
    if hasattr(value, "total_seconds"):
        value = value.total_seconds()
    try:
        return max(1.0, float(value))
    except (TypeError, ValueError, OverflowError):
        return 1.0


def _flood_wait_cooldown_seconds(exc: RetryAfter) -> float:
    """Return Telegram's requested wait plus a safety buffer (minimum 100 seconds)."""
    return max(100.0, _flood_wait_seconds(exc) + 60.0)


def _defer_telegram_notifications(exc: RetryAfter, operation: str) -> None:
    """Pause Telegram-facing bot work for the server wait plus a 60s safety buffer."""
    global _telegram_send_blocked_until
    server_wait = _flood_wait_seconds(exc)
    cooldown = _flood_wait_cooldown_seconds(exc)
    _telegram_send_blocked_until = max(
        _telegram_send_blocked_until, time.monotonic() + cooldown
    )
    log.warning(
        "Telegram %s FloodWait | server_wait=%.1fs | global Telegram pause=%.1fs. "
        "Commands and Telegram notifications will resume automatically; "
        "download/FileNext upload workers continue.",
        operation, server_wait, cooldown,
    )


async def _wait_for_telegram_cooldown() -> None:
    """Hold Telegram-facing work until the shared FloodWait safety pause expires."""
    while True:
        remaining = _telegram_send_blocked_until - time.monotonic()
        if remaining <= 0:
            return
        log.info("Telegram FloodWait safety pause active | remaining=%.1fs", remaining)
        await asyncio.sleep(min(remaining, 5.0))


async def send_telegram_message(*args, **kwargs):
    """Rate-limit outgoing messages and wait out a shared Telegram FloodWait pause."""
    global _telegram_send_last_at
    async with _telegram_send_lock:
        await _wait_for_telegram_cooldown()
        delay = TELEGRAM_SEND_INTERVAL_SECONDS - (time.monotonic() - _telegram_send_last_at)
        if delay > 0:
            await asyncio.sleep(delay)
        await _wait_for_telegram_cooldown()
        try:
            message = await _raw_app_send_message(*args, **kwargs)
            _telegram_send_last_at = time.monotonic()
            return message
        except RetryAfter as exc:
            _defer_telegram_notifications(exc, "send")
            return None
        except Exception:
            _telegram_send_last_at = time.monotonic()
            raise

async def edit_telegram_message(chat_id: int, message_id: int, text: str, **kwargs):
    """Rate-limit and retry idempotent status edits after transient network failures."""
    global _telegram_send_last_at
    async with _telegram_send_lock:
        await _wait_for_telegram_cooldown()
        delay = TELEGRAM_SEND_INTERVAL_SECONDS - (time.monotonic() - _telegram_send_last_at)
        if delay > 0:
            await asyncio.sleep(delay)
        await _wait_for_telegram_cooldown()

        for attempt in range(3):
            try:
                result = await _raw_app_edit_message_text(
                    int(chat_id), int(message_id), str(text), **kwargs
                )
                _telegram_send_last_at = time.monotonic()
                return result
            except RetryAfter as exc:
                _defer_telegram_notifications(exc, "edit")
                return None
            except NetworkError as exc:
                _telegram_send_last_at = time.monotonic()
                if attempt == 2:
                    log.warning(
                        "Telegram status edit failed after %s attempts; "
                        "media workers will continue | chat_id=%s message_id=%s: %s",
                        attempt + 1, chat_id, message_id, exc,
                    )
                    return None
                wait_seconds = 2 ** attempt
                log.warning(
                    "Temporary Telegram network error during status edit; "
                    "retrying in %ss (attempt %s/3) | chat_id=%s message_id=%s: %s",
                    wait_seconds, attempt + 1, chat_id, message_id, exc,
                )
                await asyncio.sleep(wait_seconds)
            except Exception:
                _telegram_send_last_at = time.monotonic()
                raise


# Route background bot-client sends and edits through the shared notification gate.
_raw_app_edit_message_text = app.edit_message_text


async def _guarded_app_send_message(*args, **kwargs):
    return await send_telegram_message(*args, **kwargs)


async def _guarded_app_edit_message_text(*args, **kwargs):
    if len(args) >= 3:
        chat_id, message_id, text_value, *rest = args
        if rest:
            kwargs.setdefault("parse_mode", rest[0])
    else:
        chat_id = kwargs.pop("chat_id")
        message_id = kwargs.pop("message_id")
        text_value = kwargs.pop("text")
    return await edit_telegram_message(chat_id, message_id, text_value, **kwargs)


# Install once, after preserving the raw methods used by the gate helpers.
app.send_message = _guarded_app_send_message
app.edit_message_text = _guarded_app_edit_message_text


async def _heartbeat(job_id: int, identity: str, lost: asyncio.Event, stop: asyncio.Event):
    """Renew a claimed job lease until the worker finishes or loses ownership."""
    interval = max(5.0, LEASE / 3)
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
            return
        except asyncio.TimeoutError:
            pass
        try:
            renewed = await asyncio.to_thread(queue.heartbeat, job_id, identity, LEASE)
        except Exception:
            log.exception("Could not renew worker lease | job_id=%s", job_id)
            lost.set()
            return
        if not renewed:
            log.warning("Worker lease lost or cancellation requested | job_id=%s", job_id)
            lost.set()
            return



async def status_edit(chat_id: int | None, message_id: int | None, text: str,
                      cancel_job_id: int | None = None) -> None:
    """Best-effort, serialized edit for a job's Telegram status message.

    Notification failures must never fail or requeue a media job.
    """
    if not chat_id or not message_id or not progress_notifications_enabled:
        return
    key = (int(chat_id), int(message_id))
    lock = _status_edit_locks.setdefault(key, asyncio.Lock())
    async with lock:
        try:
            await edit_telegram_message(
                key[0], key[1], str(text), parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
                reply_markup=(
                    InlineKeyboardMarkup([[
                        InlineKeyboardButton("🛑 Cancel Task",
                                             callback_data=f"progress:cancel:{int(cancel_job_id)}")
                    ]]) if cancel_job_id is not None else None
                ),
            )
        except Exception as exc:
            message = str(exc).lower()
            if 'message is not modified' in message:
                return
            log.warning(
                'Could not update job status message | chat_id=%s message_id=%s: %s',
                key[0], key[1], exc,
            )


async def refresh_live_dashboard(chat_id: int) -> None:
    """Refresh a registered live dashboard, if this chat has one.

    A normal /start dashboard is an ordinary reply and is not registered as a
    live message. In that case there is nothing to refresh; job notifications
    continue independently.
    """
    message_id = _universal_status_message_ids.get(int(chat_id))
    if not message_id:
        return
    # The live dashboard message is optional. Avoid creating extra Telegram
    # traffic here; its next explicit /start or /panel request renders fresh data.
    return None



def _fmt_bytes(value) -> str:
    """Format a byte count for concise Telegram status messages."""
    if value is None:
        return "—"
    try:
        amount = max(0.0, float(value))
    except (TypeError, ValueError, OverflowError):
        return "—"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= 1024
    return f"{amount:.1f} TiB"


def _fmt_speed(value) -> str:
    """Format a transfer rate using the same binary units as file sizes."""
    try:
        speed = float(value)
    except (TypeError, ValueError, OverflowError):
        return "—"
    if speed <= 0:
        return "—"
    return f"{_fmt_bytes(speed)}/s"


def _fmt_eta(value) -> str:
    """Format an ETA in seconds."""
    if value is None:
        return "calculating…"
    try:
        seconds = max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError):
        return "calculating…"
    if seconds >= 3600:
        return f"{seconds // 3600}h {(seconds % 3600) // 60}m"
    if seconds >= 60:
        return f"{seconds // 60}m {seconds % 60}s"
    return f"{seconds}s"

def _progress_bar(percent: int, width: int = 14) -> str:
    """Build a bounded Unicode progress bar."""
    width = max(1, min(40, int(width)))
    value = max(0, min(100, int(percent)))
    filled = round(width * value / 100)
    return "█" * filled + "░" * (width - filled)


def _progress_text(stage: str, video_id: str, title: str, percent: int,
                   done: int, total: int, speed=None, eta=None, attempt=None) -> str:
    """Render a polished transfer card with size, live speed, ETA and attempt."""
    value = max(0, min(100, int(percent)))
    is_download = stage.lower() == "download"
    heading = "DOWNLOADING" if is_download else "UPLOADING"
    emoji = "⬇️" if is_download else "☁️"
    body = (
        f"{emoji} <b>{heading}</b> · <code>#{html.escape(str(video_id))}</code>\n"
        f"🎬 <b>{html.escape(str(title))}</b>\n"
        f"<code>━━━━━━━━━━━━━━━━━━━━</code>\n"
        f"<code>{_progress_bar(value, 12)}</code> <b>{value}%</b>\n"
        f"📦 <b>{_fmt_bytes(done)}</b> / {_fmt_bytes(total)}\n"
        f"⚡ <b>{_fmt_speed(speed)}</b>   ⏳ {_fmt_eta(eta)}"
    )
    if attempt is not None:
        body += f"\n🔁 Attempt <b>{int(attempt)}</b>"
    return body

def _cleanup_completed_job_sync(path: Path) -> bool:
    """Remove only the completed media file and its downloader-owned sidecars."""
    candidates = [path, *path.parent.glob(path.name + ".part*"),
                  path.with_name(path.name + ".ytdl")]
    ok = True
    for candidate in candidates:
        try:
            if candidate.is_file() or candidate.is_symlink():
                candidate.unlink(missing_ok=True)
        except OSError:
            ok = False
            log.warning("Could not remove completed download artifact: %s", candidate,
                        exc_info=True)
    return ok


async def cleanup_completed_job(path: Path, video_id: str) -> bool:
    """Clean the exact completed file and known yt-dlp sidecars off the event loop."""
    del video_id
    return await asyncio.to_thread(_cleanup_completed_job_sync, Path(path))


async def download_job(job: dict, identity: str):
    """Download and prepare one video, then hand it to the durable upload queue."""
    jid, vid, url = int(job["id"]), str(job["video_id"]), str(job["post_url"])
    chat_id, message_id = job.get("status_chat_id"), job.get("status_message_id")
    out = WORK / "downloads"
    out.mkdir(parents=True, exist_ok=True)
    lost, stop = asyncio.Event(), asyncio.Event()
    heartbeat_task = asyncio.create_task(_heartbeat(jid, identity, lost, stop))
    title = video_title_from_url(url, vid)

    def check_stop() -> None:
        if lost.is_set():
            raise RuntimeError("Download worker lease was lost.")
        if queue.is_cancel_requested(jid, identity):
            raise asyncio.CancelledError("Cancellation requested.")

    if chat_id is None:
        chat_id = job.get("requested_by")
    if progress_notifications_enabled and chat_id:
        try:
            notice_text = (
                "🚀 <b>DOWNLOAD IN PROGRESS</b>\n"
                "<code>━━━━━━━━━━━━━━━━━━━━</code>\n"
                f"🎬 <b>{html.escape(title)}</b>\n"
                f"🆔 Video: <code>{html.escape(vid)}</code>\n"
                "🟡 Status: <b>Preparing source</b>\n"
                "<code>━━━━━━━━━━━━━━━━━━━━</code>\n"
                "This message will update automatically."
            )
            if message_id:
                await status_edit(chat_id, message_id, notice_text, cancel_job_id=jid)
            else:
                notice = await send_telegram_message(
                    int(chat_id), notice_text, parse_mode=ParseMode.HTML,
                    disable_web_page_preview=True,
                )
                if notice:
                    chat_id, message_id = notice.chat.id, notice.message_id
                    await asyncio.to_thread(queue.set_status_message, jid, chat_id, message_id)
            await refresh_live_dashboard(chat_id)
        except Exception:
            log.exception("Could not prepare download status notification for job=%s", jid)

    try:
        check_stop()
        download_stage = await asyncio.to_thread(queue.stage_done, jid, "download")
        path = Path(download_stage["path"]) if download_stage and download_stage.get("path") else None
        page_title = str((download_stage or {}).get("page_title") or "").strip() or None
        website_thumbnail = str((download_stage or {}).get("thumbnail_url") or "").strip() or None
        if not path or not path.is_file() or path.stat().st_size == 0:
            await status_edit(chat_id, message_id, f"⬇️ Downloading {vid} (attempt {job['attempts']})…")
            last_notice = {"percent": -PROGRESS_STEP, "time": 0.0}
            loop = asyncio.get_running_loop()

            def progress_hook(data):
                if queue.is_cancel_requested(jid, identity):
                    raise RuntimeError("Cancellation requested.")
                if data.get("status") != "downloading":
                    return
                total = data.get("total_bytes") or data.get("total_bytes_estimate")
                done = data.get("downloaded_bytes", 0)
                if not total:
                    return
                percent = min(100, int(done * 100 / total))
                _live_transfer_metrics[jid] = {"speed": data.get("speed"), "done": done, "total": total,
                                               "eta": data.get("eta"), "updated": time.monotonic()}
                queue.update_progress(jid, identity, "downloading", percent)
                now = time.monotonic()
                if (now - last_notice["time"] >= PROGRESS_INTERVAL_SECONDS
                        and (percent >= last_notice["percent"] + PROGRESS_STEP or percent >= 100)):
                    last_notice.update(percent=percent, time=now)
                    if chat_id and message_id:
                        notice = _progress_text(
                            "Download", vid, title, percent, done, total,
                            data.get("speed"), data.get("eta"), int(job["attempts"])
                        )
                        asyncio.run_coroutine_threadsafe(
                            status_edit(chat_id, message_id, notice, cancel_job_id=jid), loop
                        )

            path = await asyncio.to_thread(
                lambda: JavtifulProvider(max_attempts=2).download(
                    url, out, f"javtiful-{vid}", quality=job.get("quality"),
                    progress_hook=progress_hook,
                    concurrent_fragments=DOWNLOAD_FRAGMENTS,
                )[0]
            )
            if not path.is_file() or path.stat().st_size == 0:
                raise RuntimeError("Downloader returned an empty file.")
            if path.stat().st_size > MAX_UPLOAD_FILE_BYTES:
                reason = "File exceeds the 2 GiB FileNext upload limit; splitting is disabled."
                await asyncio.to_thread(
                    queue.set_status, jid, identity, "failed",
                    error=reason, lease_seconds=LEASE,
                )
                await status_edit(chat_id, message_id, f"❌ <b>JOB FAILED</b> · {html.escape(reason)}")
                return
            if not await asyncio.to_thread(queue.complete_stage, jid, identity, "download",
                                           {"path": str(path), "size": path.stat().st_size}):
                raise RuntimeError("Could not persist download stage; worker ownership was lost.")
            await asyncio.to_thread(queue.flush_snapshot)

        if path and path.is_file() and path.stat().st_size > MAX_UPLOAD_FILE_BYTES:
            reason = "File exceeds the 2 GiB FileNext upload limit; splitting is disabled."
            await asyncio.to_thread(
                queue.set_status, jid, identity, "failed", error=reason, lease_seconds=LEASE,
            )
            await status_edit(chat_id, message_id, f"❌ <b>JOB FAILED</b> · {html.escape(reason)}")
            return
        check_stop()
        media_stage = await asyncio.to_thread(queue.stage_done, jid, "media_probe")
        if not media_stage or not all(media_stage.get(k) for k in ("duration", "width", "height")):
            media_info = await asyncio.to_thread(probe_video, path)
            if not await asyncio.to_thread(
                queue.complete_stage, jid, identity, "media_probe",
                {**media_info, "size": path.stat().st_size}
            ):
                raise RuntimeError("Could not persist media metadata; worker ownership was lost.")
        else:
            media_info = {
                "duration": int(media_stage.get("duration") or 0),
                "width": int(media_stage.get("width") or 0),
                "height": int(media_stage.get("height") or 0),
            }
        await asyncio.to_thread(
            queue.save_media, vid, jid, str(path), path.stat().st_size,
            float(media_info["duration"]), media_info["width"] or None,
            media_info["height"] or None,
        )
        check_stop()
        if not await asyncio.to_thread(
            queue.set_status, jid, identity, "ready",
            output_path=str(path), lease_seconds=LEASE,
        ):
            raise RuntimeError("Could not hand the downloaded video to the upload queue.")
        # Wake the uploader immediately; the shared status message moves
        # directly from download progress to upload progress without a
        # separate "ready" notification.
        upload_ready_event.set()
        log.info("Video ready for upload | job_id=%s video_id=%s", jid, vid)
    except asyncio.CancelledError:
        await asyncio.to_thread(queue.set_status, jid, identity, "cancelled",
                                error="Cancelled by administrator.", lease_seconds=LEASE)
        await status_edit(
            chat_id, message_id,
            "🛑 <b>DOWNLOAD CANCELLED</b>\n"
            f"🎬 Video: <code>{html.escape(vid)}</code>",
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {str(exc)[:650]}"
        log.exception("Download stage failed id=%s video_id=%s", jid, vid)
        current = await asyncio.to_thread(queue.get, jid)
        if current and current.get("worker_id") == identity:
            state = "cancelled" if current.get("cancel_requested") else (
                "queued" if int(current["attempts"]) < int(current["max_attempts"]) else "failed"
            )
            await asyncio.to_thread(queue.set_status, jid, identity, state,
                                    error=error, lease_seconds=LEASE)
            if state == "cancelled":
                await status_edit(
                    chat_id, message_id,
                    "🛑 <b>DOWNLOAD CANCELLED</b>\n"
                    f"🎬 Video: <code>{html.escape(vid)}</code>",
                )
            else:
                await status_edit(
                    chat_id, message_id,
                    f"{'⚠️ Requeued' if state == 'queued' else '❌ Failed'} download {vid}: {html.escape(error)}",
                )
    finally:
        stop.set()
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)


def _create_video_thumbnail(path: Path, job_id: int) -> Path | None:
    folder = WORK / "thumbnails"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / f"job-{int(job_id)}.jpg"
    try:
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-ss", "00:00:02",
             "-i", str(path), "-frames:v", "1", "-vf", "scale=640:-2",
             "-q:v", "4", "-y", str(target)],
            capture_output=True, text=True, timeout=45, check=True,
        )
        return target if target.is_file() and target.stat().st_size else None
    except Exception:
        target.unlink(missing_ok=True)
        return None

def _lookup_catalogue_metadata(post_url: str) -> dict | None:
    """Fetch full catalogue metadata from the public Jav-Metadata API."""
    import urllib.parse
    import urllib.request

    try:
        path = urlparse(str(post_url or "")).path
        match = VIDEO_CODE.search(path)
        if not match:
            log.info("No catalogue code found for metadata lookup | url=%s", post_url)
            return None
        code = match.group(1).upper()
        endpoint = "https://jav-metadata1.onrender.com/api/v1/search?" + urllib.parse.urlencode({"code": code})
        request = urllib.request.Request(endpoint, headers={"User-Agent": "TMJDLC/1.0", "Accept": "application/json"})
        with urllib.request.urlopen(request, timeout=20) as response:
            payload = json.loads(response.read(2 * 1024 * 1024).decode("utf-8"))
        if not isinstance(payload, dict) or payload.get("success") is not True:
            return None
        data = payload.get("data")
        if not isinstance(data, dict):
            return None
        return data
    except Exception as exc:
        log.warning("Jav-Metadata lookup failed: %s", exc)
        return None


def _download_website_thumbnail(url: str, job_id: int, referer: str, *, kind: str = "poster") -> Path | None:
    """Fetch the catalogue poster and normalize it to JPEG."""
    import urllib.request

    folder = WORK / "thumbnails"
    folder.mkdir(parents=True, exist_ok=True)
    safe_kind = re.sub(r"[^a-z0-9_-]", "", str(kind).lower()) or "poster"
    source = folder / f"job-{int(job_id)}-{safe_kind}.source"
    target = folder / f"job-{int(job_id)}-{safe_kind}.jpg"
    try:
        request = urllib.request.Request(
            url,
            headers={
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36",
                "Referer": referer,
                "Accept": "image/avif,image/webp,image/apng,image/svg+xml,image/*,*/*;q=0.8",
            },
        )
        with urllib.request.urlopen(request, timeout=20) as response:
            content_type = str(response.headers.get("Content-Type") or "").lower()
            payload = response.read(12 * 1024 * 1024 + 1)
        if not content_type.startswith("image/") or not payload or len(payload) > 12 * 1024 * 1024:
            raise ValueError("Website thumbnail response is not a supported image.")
        source.write_bytes(payload)
        subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(source),
             "-frames:v", "1", "-vf", "scale=640:-2", "-q:v", "4", "-y", str(target)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        return target if target.is_file() and target.stat().st_size else None
    except Exception:
        target.unlink(missing_ok=True)
        return None
    finally:
        source.unlink(missing_ok=True)


async def publish_user_channel_post(
    job: dict, video_path: Path, title: str, receipt: dict,
    *, file_size: int, thumbnail_url: str | None = None,
) -> bool:
    """Publish the catalogue poster, metadata, and optional sample album."""
    from tmjdlc.filenext import get_user_channel

    user_id = int(job.get("requested_by") or 0)
    channel = await asyncio.to_thread(get_user_channel, queue, user_id)
    job_id = int(job["id"])
    published_key = f"filenext_post_published:{job_id}"
    if await asyncio.to_thread(queue.get_setting, published_key, "") == "1":
        return True

    share_url = str(receipt.get("share_url") or "")
    if not share_url:
        raise RuntimeError("FileNext receipt has no share URL.")

    metadata = await asyncio.to_thread(_lookup_catalogue_metadata, str(job.get("post_url") or ""))
    metadata = metadata or {}
    display_title = str(metadata.get("title") or title or job.get("video_id") or "Video").strip()
    code = str(metadata.get("code") or job.get("video_id") or "").strip()
    actresses = metadata.get("actresses") or ([metadata.get("actress")] if metadata.get("actress") else [])
    if not isinstance(actresses, list):
        actresses = [str(actresses)]
    genres = metadata.get("genres") if isinstance(metadata.get("genres"), list) else []
    # Keep the original caption emojis and arrange the metadata as a clean Telegram HTML post.
    detail_lines = [
        f"🎬 <b>{html.escape(display_title[:220])}</b>",
        "",
        "━━━━━━━━━━━━━━━━━━",
        f"🆔 <code>{html.escape(code[:60])}</code>" if code else "",
        f"👩‍🎤 <b>{html.escape(', '.join(str(x) for x in actresses)[:130])}</b>" if actresses else "",
        f"📅 <b>Release Date:</b> {html.escape(str(metadata.get('releaseDate') or metadata.get('date') or '')[:24])}" if (metadata.get("releaseDate") or metadata.get("date")) else "",
        f"⏱ <b>Duration:</b> {html.escape(str(metadata.get('runtime') or '')[:24])}" if metadata.get("runtime") else "",
        f"🏢 <b>Studio:</b> {html.escape(str(metadata.get('studio') or '')[:60])}" if metadata.get("studio") else "",
        "",
        f"🏷 <b>{html.escape(', '.join(str(x) for x in genres)[:220])}</b>" if genres else "",
        "",
        f"📦 <b>File Size:</b> {_fmt_bytes(file_size)}",
        "",
        "━━━━━━━━━━━━━━━━━━",
        f"☁️ <a href=\"{html.escape(share_url, quote=True)}\"><b>Open FileNext link</b></a>",
    ]
    caption = "\n".join(line for line in detail_lines if line)
    if len(caption) > 1024:
        # Keep the same original emoji set and preserve the title, code, size and link.
        compact_lines = [
            f"🎬 <b>{html.escape(display_title[:180])}</b>",
            f"🆔 <code>{html.escape(code[:60])}</code>" if code else "",
            f"👩‍🎤 <b>{html.escape(', '.join(str(x) for x in actresses)[:100])}</b>" if actresses else "",
            f"📅 {html.escape(str(metadata.get('releaseDate') or metadata.get('date') or '')[:20])}" if (metadata.get("releaseDate") or metadata.get("date")) else "",
            f"⏱ {html.escape(str(metadata.get('runtime') or '')[:20])}" if metadata.get("runtime") else "",
            f"🏢 {html.escape(str(metadata.get('studio') or '')[:45])}" if metadata.get("studio") else "",
            f"🏷 {html.escape(', '.join(str(x) for x in genres)[:100])}" if genres else "",
            f"📦 <b>File Size:</b> {_fmt_bytes(file_size)}",
            f"☁️ <a href=\"{html.escape(share_url, quote=True)}\"><b>Open FileNext link</b></a>",
        ]
        caption = "\n".join(line for line in compact_lines if line)

    # Always upload the original catalogue cover as a Telegram photo; never use a video frame.
    cover_url = str(metadata.get("coverUrl") or "").strip()
    parsed_cover = urlparse(cover_url)
    if parsed_cover.scheme not in {"http", "https"} or not parsed_cover.netloc:
        cover_url = ""
    photo = None
    if cover_url:
        photo = await asyncio.to_thread(
            _download_website_thumbnail, cover_url, job_id,
            "https://jav-metadata1.onrender.com/", kind="poster",
        )

    samples_enabled = str(await asyncio.to_thread(
        queue.get_setting, f"user_samples:{user_id}", "false"
    )).lower() in {"1", "true", "yes", "on"}
    sample_urls = metadata.get("samples") if samples_enabled and isinstance(metadata.get("samples"), list) else []
    sample_paths = []
    if samples_enabled:
        for index, sample_url in enumerate(sample_urls[:10], 1):
            sample_url = str(sample_url or "").strip()
            parsed = urlparse(sample_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                continue
            sample_path = await asyncio.to_thread(
                _download_website_thumbnail, sample_url, job_id,
                "https://jav-metadata1.onrender.com/", kind=f"sample-{index}",
            )
            if sample_path:
                sample_paths.append(sample_path)

    targets = []
    if user_id:
        targets.append(user_id)
    if channel and str(channel) != str(user_id):
        targets.append(channel)

    try:
        for target in targets:
            try:
                if isinstance(photo, Path):
                    with photo.open("rb") as photo_file:
                        await app.bot.send_photo(
                            chat_id=target, photo=photo_file, caption=caption[:1024],
                            parse_mode=ParseMode.HTML,
                        )
                else:
                    await app.bot.send_message(
                        chat_id=target, text=caption[:4096], parse_mode=ParseMode.HTML,
                        disable_web_page_preview=True,
                    )
                if sample_paths:
                    media = []
                    handles = []
                    try:
                        for sample_path in sample_paths:
                            handle = sample_path.open("rb")
                            handles.append(handle)
                            media.append(InputMediaPhoto(media=handle))
                        await app.bot.send_media_group(chat_id=target, media=media)
                    finally:
                        for handle in handles:
                            handle.close()
            except Exception:
                log.exception("Metadata post delivery failed | job_id=%s target=%s", job_id, target)
                raise
        await asyncio.to_thread(queue.set_setting, published_key, "1")
        return True
    finally:
        if photo:
            photo.unlink(missing_ok=True)
        for sample_path in sample_paths:
            sample_path.unlink(missing_ok=True)


async def process_job(job: dict, identity: str):
    """Upload a completed Javtiful download to FileNext only; Telegram is notifications-only."""
    from tmjdlc.filenext import FileNextError, upload_file_async as filenext_upload_file

    jid, vid, url = int(job["id"]), str(job["video_id"]), str(job["post_url"])
    job_started_at = time.monotonic()
    chat_id, message_id = job.get("status_chat_id"), job.get("status_message_id")
    out = WORK / "downloads"
    out.mkdir(parents=True, exist_ok=True)
    lost, stop = asyncio.Event(), asyncio.Event()
    heartbeat_task = asyncio.create_task(_heartbeat(jid, identity, lost, stop))

    def check_stop() -> None:
        if lost.is_set():
            raise RuntimeError("Worker lease was lost; stopping this worker.")
        if queue.is_cancel_requested(jid, identity):
            raise asyncio.CancelledError("Cancellation requested.")

    title = video_title_from_url(url, vid)
    # Metadata must also be restored when the download stage was completed by
    # a previous worker; otherwise completion publishing references unbound locals.
    page_title = None
    website_thumbnail = None
    notify_chat = chat_id or job.get("requested_by")
    if progress_notifications_enabled and notify_chat and not message_id:
        try:
            notice = await send_telegram_message(int(notify_chat), f"🆕 Job #{jid} · {vid} queued for processing.")
            if notice:
                chat_id, message_id = notice.chat.id, notice.message_id
                await asyncio.to_thread(queue.set_status_message, jid, chat_id, message_id)
        except Exception:
            log.exception("Could not create initial status message for job=%s", jid)

    try:
        download_stage = await asyncio.to_thread(queue.stage_done, jid, "download")
        path = Path(download_stage["path"]) if download_stage and download_stage.get("path") else None
        if download_stage:
            page_title = str(download_stage.get("page_title") or "").strip() or None
            website_thumbnail = str(download_stage.get("thumbnail_url") or "").strip() or None
        if not path or not path.is_file() or path.stat().st_size == 0:
            check_stop()
            await status_edit(chat_id, message_id, f"⬇️ Downloading {vid} (attempt {job['attempts']})…")
            last_download_notice = {"percent": -PROGRESS_STEP, "time": 0.0}
            loop = asyncio.get_running_loop()

            def progress_hook(data):
                if queue.is_cancel_requested(jid, identity):
                    raise RuntimeError("Cancellation requested.")
                if data.get("status") != "downloading":
                    return
                total = data.get("total_bytes") or data.get("total_bytes_estimate")
                done = data.get("downloaded_bytes", 0)
                if not total:
                    return
                percent = min(100, int(done * 100 / total))
                queue.update_progress(jid, identity, "downloading", percent)
                now = time.monotonic()
                if (now - last_download_notice["time"] >= PROGRESS_INTERVAL_SECONDS
                        and (percent >= last_download_notice["percent"] + PROGRESS_STEP or percent >= 100)):
                    last_download_notice.update(percent=percent, time=now)
                    if chat_id and message_id:
                        notice_text = _progress_text(
                            "Download", vid, title, percent, done, total,
                            data.get("speed"), data.get("eta"), int(job["attempts"])
                        )
                        asyncio.run_coroutine_threadsafe(
                            status_edit(chat_id, message_id, notice_text, cancel_job_id=jid), loop
                        )

            path, stream_result = await asyncio.to_thread(
                lambda: JavtifulProvider(max_attempts=2).download(
                    url, out, f"javtiful-{vid}", quality=job.get("quality"),
                    progress_hook=progress_hook, concurrent_fragments=DOWNLOAD_FRAGMENTS,
                )
            )
            page_title = getattr(stream_result, "title", None)
            website_thumbnail = getattr(stream_result, "thumbnail_url", None)
            if not path.is_file() or path.stat().st_size == 0:
                raise RuntimeError("Downloader returned an empty file.")
            if path.stat().st_size > MAX_UPLOAD_FILE_BYTES:
                raise FileNextError(
                    "File exceeds the 2 GiB FileNext upload limit; splitting is disabled.",
                    retryable=False,
                )
            if not await asyncio.to_thread(
                queue.complete_stage, jid, identity, "download",
                {
                    "path": str(path), "size": path.stat().st_size,
                    "page_title": page_title, "thumbnail_url": website_thumbnail,
                },
            ):
                raise RuntimeError("Could not persist download stage; worker ownership was lost.")

        if path and path.is_file() and path.stat().st_size > MAX_UPLOAD_FILE_BYTES:
            raise FileNextError(
                "File exceeds the 2 GiB FileNext upload limit; splitting is disabled.",
                retryable=False,
            )
        check_stop()
        await status_edit(chat_id, message_id,
                          f"✅ Download complete · <code>{html.escape(title)}</code>\n"
                          "☁️ Preparing FileNext upload…")

        media_stage = await asyncio.to_thread(queue.stage_done, jid, "media_probe")
        if not media_stage or not all(media_stage.get(k) for k in ("duration", "width", "height")):
            media_info = await asyncio.to_thread(probe_video, path)
            await asyncio.to_thread(queue.complete_stage, jid, identity, "media_probe",
                                    {**media_info, "size": path.stat().st_size})
        else:
            media_info = {
                "duration": int(media_stage.get("duration") or 0),
                "width": int(media_stage.get("width") or 0),
                "height": int(media_stage.get("height") or 0),
            }
        await asyncio.to_thread(
            queue.save_media, vid, jid, str(path), path.stat().st_size,
            float(media_info.get("duration") or 0),
            media_info.get("width") or None, media_info.get("height") or None,
        )
        if not await asyncio.to_thread(queue.set_status, jid, identity, "uploading",
                                       output_path=str(path), lease_seconds=LEASE):
            raise RuntimeError("Job lease was lost before FileNext upload.")

        receipt = await asyncio.to_thread(queue.stage_done, jid, "filenext_upload")
        if not receipt or not receipt.get("share_url"):
            check_stop()
            await status_edit(chat_id, message_id,
                              f"☁️ Uploading <b>{html.escape(title)}</b> to FileNext…")
            loop = asyncio.get_running_loop()
            last_notice = {"percent": -PROGRESS_STEP, "time": time.monotonic(),
                           "bytes": 0, "speed": 0.0}

            def upload_progress(done, total):
                if not total:
                    return
                now = time.monotonic()
                elapsed = now - last_notice["time"]
                if elapsed > 0:
                    last_notice["speed"] = max(
                        0.0, (done - last_notice["bytes"]) / elapsed
                    )
                percent = min(100, int(done * 100 / total))
                if elapsed < PROGRESS_INTERVAL_SECONDS:
                    return
                if percent < last_notice["percent"] + PROGRESS_STEP and percent < 100:
                    return
                speed = last_notice["speed"]
                eta = (total - done) / speed if speed > 0 else None
                last_notice.update(percent=percent, time=now, bytes=done)
                queue.update_progress(jid, identity, "uploading", percent)
                if chat_id and message_id:
                    notice_text = _progress_text(
                        "Upload", vid, title, percent, done, total,
                        speed=speed, eta=eta,
                    )
                    asyncio.run_coroutine_threadsafe(
                            status_edit(chat_id, message_id, notice_text, cancel_job_id=jid), loop
                        )

            from tmjdlc.filenext import get_user_api_key
            user_id = int(job.get("requested_by") or 0)
            user_key = await asyncio.to_thread(get_user_api_key, queue, user_id)
            if not user_key:
                raise FileNextError("Your FileNext API key is missing. Set it again with /setkey.", retryable=False)
            receipt = await filenext_upload_file(
                queue, path, on_progress=upload_progress,
                user_key=user_key, developer_key=DEVELOPER_KEY or None,
            )
            if not await asyncio.to_thread(
                queue.complete_stage, jid, identity, "filenext_upload", receipt
            ):
                raise RuntimeError("FileNext upload finished, but its receipt could not be saved.")
            await asyncio.to_thread(queue.flush_snapshot)

        check_stop()
        await asyncio.to_thread(queue.save_upload_record, {
            "job_id": jid, "video_id": vid, "source_url": url,
            "filename": path.name, "file_size": path.stat().st_size,
            "duration_seconds": float(media_info.get("duration") or 0),
            "width": media_info.get("width"), "height": media_info.get("height"),
            "upload_destination": "filenext", "filenext": receipt,
            "uploaded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        })
        if not await asyncio.to_thread(queue.set_status, jid, identity, "completed",
                                       output_path=str(path), lease_seconds=LEASE):
            raise RuntimeError("Could not mark job completed because worker ownership was lost.")

        elapsed = max(time.monotonic() - job_started_at, 0.001)
        file_size = path.stat().st_size
        final_title = page_title or title
        publish_note = ""
        try:
            await publish_user_channel_post(
                job, path, final_title, receipt,
                file_size=file_size, thumbnail_url=website_thumbnail,
            )
        except Exception:
            publish_note = "\n⚠️ Upload succeeded, but the completion post could not be delivered."
            log.exception("Could not publish FileNext completion post | job_id=%s", jid)
        cleanup_note = ""
        if AUTO_CLEAN:
            cleaned = await cleanup_completed_job(path, vid)
            if cleaned:
                await asyncio.to_thread(queue.clear_media_path, vid)
                cleanup_note = "\n🧹 Local video files cleaned."
            else:
                cleanup_note = "\n⚠️ Upload finished, but some local files could not be cleaned."
        await status_edit(
            chat_id, message_id,
            f"✅ <b>UPLOAD COMPLETED</b> · <code>#{jid}</code>\n"
            f"⏱ Total processing time: <b>{_fmt_eta(elapsed)}</b>"
            f"{publish_note}{cleanup_note}",
        )
    except asyncio.CancelledError:
        await asyncio.to_thread(queue.set_status, jid, identity, "cancelled",
                                error="Cancelled by administrator.", lease_seconds=LEASE)
        await status_edit(
            chat_id, message_id,
            "🛑 <b>DOWNLOAD CANCELLED</b>\n"
            f"🎬 Video: <code>{html.escape(vid)}</code>",
        )
    except Exception as exc:
        error = f"{type(exc).__name__}: {str(exc)[:650]}"
        log.exception("FileNext job failed id=%s video_id=%s", jid, vid)
        current = await asyncio.to_thread(queue.get, jid)
        if current and current.get("worker_id") == identity:
            if current.get("cancel_requested"):
                state = "cancelled"
            elif isinstance(exc, FileNextError) and not exc.retryable:
                state = "failed"
            else:
                state = "queued" if int(current["attempts"]) < int(current["max_attempts"]) else "failed"
            await asyncio.to_thread(queue.set_status, jid, identity, state,
                                    error=error, lease_seconds=LEASE)
            if state == "cancelled":
                await status_edit(
                    chat_id, message_id,
                    "🛑 <b>DOWNLOAD CANCELLED</b>\n"
                    f"🎬 Video: <code>{html.escape(vid)}</code>",
                )
            else:
                await status_edit(chat_id, message_id,
                                  f"{'🔄 <b>RETRY QUEUED</b>' if state == 'queued' else '❌ <b>JOB FAILED</b>'}\n"
                                  f"🎬 Code: <code>{html.escape(vid)}</code>\n"
                                  f"🧾 {html.escape(error)}")
    finally:
        stop.set()
        heartbeat_task.cancel()
        await asyncio.gather(heartbeat_task, return_exceptions=True)

async def download_worker_loop(slot: int = 1):
    """Keep multiple downloads in flight so both upload slots stay supplied."""
    identity = f"{worker_id}-download-{slot}"
    while True:
        try:
            # Settings controls the active download count; pre-created workers
            # allow the setting to change without restarting the bot.
            if slot > parallel:
                await asyncio.sleep(UPLOAD_QUEUE_POLL_SECONDS)
                continue
            free_gb = shutil.disk_usage(WORK).free / (1024 ** 3)
            min_free_disk_gb = get_min_free_disk_gb()
            if free_gb < min_free_disk_gb:
                log.warning("Download paused: free disk %.2f GiB is below %.2f GiB", free_gb, min_free_disk_gb)
                await asyncio.sleep(max(POLL_SECONDS, 15))
                continue
            upload_concurrency = parallel
            upload_backlog = max(0, min(2, int(await asyncio.to_thread(
                queue.get_setting, "upload_backlog_per_worker", str(MAX_PENDING_UPLOADS)
            ) or MAX_PENDING_UPLOADS)))
            background_download = str(await asyncio.to_thread(
                queue.get_setting, "background_download", "true"
            )).lower() in {"1", "true", "yes", "on"}
            job = await asyncio.to_thread(
                queue.claim, identity, LEASE,
                max_downloading=parallel,
                max_uploads=parallel,
                max_pending_uploads=upload_backlog,
                background_download=background_download,
            )
            if job:
                log.info(
                    "Download slot claimed | slot=%s/%s | upload_capacity=%s | job_id=%s",
                    slot, parallel, upload_concurrency, job["id"],
                )
                await download_job(job, identity)
                continue
            recovered = await asyncio.to_thread(queue.recover_expired)
            if recovered:
                log.warning("Recovered expired queue jobs=%s", recovered)
                continue
            await asyncio.sleep(UPLOAD_QUEUE_POLL_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Download worker loop error | slot=%s", slot)
            await asyncio.sleep(POLL_SECONDS)


async def upload_worker_loop(slot: int = 1):
    """Drain ready videos; idle slots wait until the configured upload concurrency needs them."""
    identity = f"{worker_id}-upload-{slot}"
    while True:
        try:
            max_uploads = parallel
            if slot > max_uploads:
                await asyncio.sleep(UPLOAD_QUEUE_POLL_SECONDS)
                continue
            job = await asyncio.to_thread(queue.claim_upload, identity, LEASE)
            if job:
                await process_job(job, identity)
                continue
            upload_ready_event.clear()
            # Recheck after clearing so a ready event cannot be lost between
            # the empty claim and the wait.
            job = await asyncio.to_thread(queue.claim_upload, identity, LEASE)
            if job:
                await process_job(job, identity)
                continue
            try:
                await asyncio.wait_for(upload_ready_event.wait(),
                                       timeout=UPLOAD_QUEUE_POLL_SECONDS)
            except asyncio.TimeoutError:
                pass
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Upload worker loop error")
            await asyncio.sleep(POLL_SECONDS)

DEFAULT_MENU_ITEMS = [
    {"key": "download", "action": "download", "label": "⬇️ Download Video", "enabled": True, "order": 0},
    {"key": "batch", "action": "batch", "label": "📚 Batch Download", "enabled": True, "order": 1},
    {"key": "queue", "action": "queue", "label": "📋 Queue", "enabled": True, "order": 2},
    {"key": "settings", "action": "settings", "label": "⚙️ Settings", "enabled": True, "order": 3},
    {"key": "destination", "action": "destination", "label": "☁️ Upload Destination", "enabled": True, "order": 4},
    {"key": "storage", "action": "storage", "label": "💽 Storage", "enabled": True, "order": 5},
    {"key": "worker", "action": "worker", "label": "🖥 Worker Status", "enabled": True, "order": 6},
    {"key": "processes", "action": "processes", "label": "⚡ Live Processes", "enabled": True, "order": 7},
]
command_edit_state: dict[int, str] = {}


def get_menu_items() -> list[dict]:
    raw = queue.get_setting("menu_items", "")
    try:
        stored = json.loads(raw) if raw else []
    except (TypeError, json.JSONDecodeError):
        stored = []
    if not isinstance(stored, list):
        stored = []
    by_key = {
        str(item.get("key")): item for item in stored
        if isinstance(item, dict) and item.get("key")
    }
    items = []
    for default in DEFAULT_MENU_ITEMS:
        item = {**default, **by_key.get(default["key"], {})}
        item["label"] = str(item.get("label") or default["label"])[:40]
        item["enabled"] = bool(item.get("enabled", True))
        item["order"] = int(item.get("order", default["order"]))
        items.append(item)
    return sorted(items, key=lambda item: item["order"])


def save_menu_items(items: list[dict]) -> None:
    ordered = []
    for index, item in enumerate(sorted(items, key=lambda value: int(value.get("order", 0)))):
        ordered.append({**item, "order": index})
    queue.set_setting("menu_items", json.dumps(ordered, ensure_ascii=False))


def build_panel_keyboard() -> InlineKeyboardMarkup:
    # Keep first-run setup visible even when the user customizes their menu.
    rows = []
    visible = [item for item in get_menu_items() if item["enabled"]]
    rows.extend([
        [
            InlineKeyboardButton(item["label"], callback_data=f"home:{item['action']}")
            for item in visible[index:index + 2]
        ]
        for index in range(0, len(visible), 2)
    ])
    rows.append([InlineKeyboardButton("🎛 Customize Menu", callback_data="menu:show")])
    return InlineKeyboardMarkup(rows)


async def render_menu_settings(target, *, edit: bool = False):
    items = get_menu_items()
    rows = []
    for item in items:
        state = "🟢 On" if item["enabled"] else "⚪ Off"
        rows.append([
            InlineKeyboardButton(item["label"][:24], callback_data="menu:noop"),
            InlineKeyboardButton(state, callback_data=f"menu:toggle:{item['key']}"),
            InlineKeyboardButton("✏️ Rename", callback_data=f"menu:rename:{item['key']}"),
        ])
        rows.append([
            InlineKeyboardButton("⬆️", callback_data=f"menu:move:{item['key']}:up"),
            InlineKeyboardButton("⬇️", callback_data=f"menu:move:{item['key']}:down"),
        ])
    rows.extend([
        [InlineKeyboardButton("♻️ Reset defaults", callback_data="menu:reset")],
        [InlineKeyboardButton("🏠 Home", callback_data="home:show")],
    ])
    body = (
        "🎛 <b>Customise Telegram Menu</b>\n\n"
        "Turn buttons on/off, rename their labels, or change their order. "
        "Changes are saved to the private GitHub data repository."
    )
    markup = InlineKeyboardMarkup(rows)
    if edit:
        return await target.edit_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)
    return await target.reply_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)



async def deny(message) -> bool:
    """Reject commands and messages from users outside the configured admin allow-list."""
    user = getattr(message, "from_user", None)
    if user is not None and int(user.id) in ADMINS:
        return False
    try:
        await message.reply_text("⛔ Not authorized.")
    except Exception as exc:
        log.debug("Could not send access-denied reply: %s", exc)
    return True


async def commands_cmd(client, message):
    if await deny(message): return
    return await render_menu_settings(message)


async def help_cmd(client, message):
    if await deny(message):
        return
    body = (
        "🎬 <b>TMJDLC · HELP CENTER</b>\n"
        "<i>Everything you need to find a video and receive its FileNext link.</i>\n\n"
        "🔑 <b>ACCOUNT SETUP</b>\n"
        "• <code>/setkey</code> — connect or replace your personal FileNext API key\n"
        "• <code>/setchannel</code> — manage optional channel publishing\n"
        "• <code>/setchannel off</code> — send completed links only to your private chat\n"
        "• <code>/samples</code> — choose whether to receive preview screenshots\n\n"
        "🔎 <b>FIND & DOWNLOAD</b>\n"
        "• <code>/search KEYWORD</code> — search the Javtiful catalogue\n"
        "• Or send a Javtiful video URL directly in this chat.\n"
        "• Your personal queue supports 1 active download and up to 5 waiting videos.\n\n"
        "☁️ <b>FILE DELIVERY</b>\n"
        "Every video is delivered through <b>your FileNext account</b>. The maximum supported file size is <b>2 GiB</b>; files are not split.\n\n"
        "🛠 <b>ADMIN TOOLS</b>\n"
        "<code>/dl</code> · <code>/batch</code> · <code>/queue</code> · <code>/cancel</code> · <code>/retry</code>\n"
        "<code>/settings</code> · <code>/panel</code> · <code>/processes</code> · <code>/storage</code> · <code>/system</code>\n"
        "<code>/addkey</code> · <code>/keys</code> · <code>/delkey</code> · <code>/earnings</code> · <code>/setlogchannel</code>"
    )
    await message.reply_text(body, parse_mode=ParseMode.HTML)

async def render_samples_settings(target, uid: int, *, edit: bool = False):
    current = str(await asyncio.to_thread(
        queue.get_setting, f"user_samples:{uid}", "false"
    )).lower() in {"1", "true", "yes", "on"}
    enabled_label = "✅ ON" if current else "ON"
    disabled_label = "✅ OFF" if not current else "OFF"
    body = (
        "🖼 <b>Sample screenshots</b>\n\n"
        "Choose whether to receive the catalogue preview screenshots.\n\n"
        f"Current setting: <b>{'ON' if current else 'OFF'}</b>\n"
        "When ON, up to 10 available samples arrive together in an album after the poster."
    )
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton(enabled_label, callback_data="samples:set:on"),
        InlineKeyboardButton(disabled_label, callback_data="samples:set:off"),
    ]])
    if edit:
        try:
            return await target.edit_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" in str(exc):
                return target
            raise
    return await target.reply_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)


async def samples_cmd(client, message):
    """Show button controls for this user's catalogue preview screenshots."""
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2:
        value = parts[1].strip().lower()
        if value in {"on", "off"}:
            await asyncio.to_thread(
                queue.set_setting, f"user_samples:{uid}", "true" if value == "on" else "false"
            )
            await asyncio.to_thread(queue.flush_snapshot)
    return await render_samples_settings(message, uid)


async def setkey_cmd(client, message):
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    parts = (message.text or '').split(maxsplit=1)
    if len(parts) == 1:
        user_key_input_state.add(uid)
        return await message.reply_text(
            "🔐 <b>Connect your FileNext account</b>\n\n"
            "Send your FileNext API key in your next message. I'll validate it, save it to your account, "
            "and try to delete the message containing the key for privacy.\n\n"
            "Send <code>CANCEL</code> anytime to stop.",
            parse_mode=ParseMode.HTML,
        )
    return await save_user_key_from_message(message, parts[1].strip())


async def save_user_key_from_message(message, key: str):
    from tmjdlc.filenext import set_user_api_key, validate_api_key
    uid = int(message.from_user.id)
    valid = await asyncio.to_thread(validate_api_key, key)
    # Delete both valid and invalid key messages so secrets are not left in chat history.
    try:
        await message.delete()
    except Exception:
        pass
    if not valid:
        user_key_input_state.add(uid)
        return await send_telegram_message(
            message.chat.id,
            "❌ <b>That API key wasn't accepted.</b>\n\n"
            "Check the key in your FileNext account and send it again. "
            "Send <code>CANCEL</code> to stop.",
            parse_mode=ParseMode.HTML,
        )
    await asyncio.to_thread(set_user_api_key, queue, uid, key)
    user_key_input_state.discard(uid)
    await send_telegram_message(
        message.chat.id,
        "✅ <b>FileNext connected!</b>\n\n"
        "Your uploads will now be saved to your FileNext account. Send a video URL or use /search to get started.",
        parse_mode=ParseMode.HTML,
    )


async def render_user_channel_settings(client, target, uid: int, *, edit: bool = False):
    from tmjdlc.filenext import get_user_channel
    channel_id = await asyncio.to_thread(get_user_channel, queue, uid)
    channel_label = "Not connected"
    if channel_id:
        channel_label = f"Connected · <code>{html.escape(channel_id)}</code>"
        try:
            chat = await client.get_chat(int(channel_id))
            channel_label = f"Connected · <b>{html.escape(chat.title or channel_id)}</b>"
        except Exception:
            pass
    body = (
        "📢 <b>Channel publishing</b>\n\n"
        f"<b>Connected channel:</b> {channel_label}\n\n"
        "Your completed FileNext link always arrives in this private chat. "
        "Connect a channel to also publish the poster, title, and share link there.\n\n"
        "<i>You can disconnect it whenever you like.</i>"
    )
    rows = [[InlineKeyboardButton(
        "➕ Connect / Change channel", callback_data="userchannel:connect"
    )]]
    if channel_id:
        rows.append([InlineKeyboardButton(
            "🔌 Disconnect channel", callback_data="userchannel:disconnect"
        )])
    rows.append([InlineKeyboardButton("🏠 Close", callback_data="userchannel:close")])
    markup = InlineKeyboardMarkup(rows)
    if edit:
        try:
            return await target.edit_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" in str(exc):
                return target
            raise
    return await target.reply_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)


async def setlogchannel_cmd(client, message):
    """Connect or disconnect the private activity log channel (admins only)."""
    if await deny(message):
        return
    uid = int(message.from_user.id)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip().lower() in {"off", "none", "disable"}:
        log_channel_setup_state.discard(uid)
        await asyncio.to_thread(queue.set_setting, "activity_log_channel_id", "")
        await asyncio.to_thread(queue.flush_snapshot)
        return await message.reply_text("✅ Activity log channel disconnected.")
    log_channel_setup_state.add(uid)
    return await message.reply_text(
        "🧾 <b>Connect the activity log channel</b>\n\n"
        "1. Add this bot to your private Telegram channel as an administrator.\n"
        "2. Give it permission to post messages.\n"
        "3. Forward any post from that channel here.\n\n"
        "I'll verify the channel and save it. Use <code>/setlogchannel off</code> to disconnect it.",
        parse_mode=ParseMode.HTML,
    )


async def save_forwarded_log_channel(client, message, uid: int) -> bool:
    """Verify and save a forwarded channel as the activity log destination."""
    origin = getattr(message, "forward_origin", None)
    chat = getattr(origin, "chat", None) if origin else None
    chat = chat or getattr(message, "forward_from_chat", None)
    if not chat or getattr(chat, "type", None) != "channel":
        await message.reply_text(
            "I couldn't detect a channel. Please forward a regular post from your log channel."
        )
        return False
    try:
        me = await client.get_me()
        member = await client.get_chat_member(chat.id, me.id)
        status = str(getattr(member, "status", "")).lower()
        if status not in {"administrator", "creator"}:
            await message.reply_text(
                f"I found <b>{html.escape(chat.title or str(chat.id))}</b>, "
                "but the bot is not an administrator there. Add it as an admin with Post Messages permission, then forward a post again.",
                parse_mode=ParseMode.HTML,
            )
            return False
        if getattr(member, "can_post_messages", True) is False:
            await message.reply_text(
                "The bot is an administrator, but it cannot post there. Enable <b>Post Messages</b> and forward a post again.",
                parse_mode=ParseMode.HTML,
            )
            return False
        await asyncio.to_thread(
            queue.set_setting, "activity_log_channel_id", str(chat.id)
        )
        await asyncio.to_thread(queue.flush_snapshot)
        log_channel_setup_state.discard(uid)
        await message.reply_text(
            f"✅ Activity log channel connected: <b>{html.escape(chat.title or str(chat.id))}</b>\n\n"
            "I'll post new-user and download-request activity there. Video files and completion posts will not be sent to this channel.",
            parse_mode=ParseMode.HTML,
        )
        await post_activity_log(
            "🟢 <b>ACTIVITY LOG CONNECTED</b>\n"
            f"Channel: <b>{html.escape(chat.title or str(chat.id))}</b>"
        )
        return True
    except Exception as exc:
        log.info("Activity log channel verification failed | user_id=%s | error=%s",
                 uid, type(exc).__name__)
        await message.reply_text(
            "I couldn't verify the channel. Make sure the bot is an administrator with Post Messages permission, then forward a channel post again."
        )
        return False


async def setchannel_cmd(client, message):
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) == 2 and parts[1].strip().lower() in {"off", "none", "private"}:
        channel_setup_state.discard(uid)
        from tmjdlc.filenext import clear_user_channel
        await asyncio.to_thread(clear_user_channel, queue, uid)
        await asyncio.to_thread(queue.flush_snapshot)
        await message.reply_text("✅ Channel disconnected. Completed links will be sent only in your private chat.")
    return await render_user_channel_settings(client, message, uid)


async def begin_user_channel_setup(target, uid: int, *, edit: bool = False):
    channel_setup_state.add(uid)
    body = (
        "📢 <b>Connect a Telegram channel</b>\n\n"
        "1. Add TMJDLC to your channel as an administrator.\n"
        "2. Enable its <b>Post Messages</b> permission.\n"
        "3. Forward any post from that channel to this chat.\n\n"
        "I'll verify that I can publish there before saving it. "
        "Your private chat will continue receiving every completed link too."
    )
    markup = InlineKeyboardMarkup([[
        InlineKeyboardButton("✖ Cancel", callback_data="userchannel:cancel")
    ]])
    if edit:
        return await target.edit_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)
    return await target.reply_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)


async def save_forwarded_channel(client, message, uid: int) -> bool:
    """Detect a forwarded channel post and verify this bot can publish there."""
    origin = getattr(message, "forward_origin", None)
    chat = getattr(origin, "chat", None) if origin else None
    # Compatibility with older Telegram forward metadata.
    chat = chat or getattr(message, "forward_from_chat", None)
    if not chat or getattr(chat, "type", None) != "channel":
        await message.reply_text("I couldn't detect a channel from that message. Please forward a regular post from your channel.")
        return False
    try:
        me = await client.get_me()
        member = await client.get_chat_member(chat.id, me.id)
        status = str(getattr(member, "status", "")).lower()
        if status not in {"administrator", "creator"}:
            await message.reply_text(
                f"I found <b>{html.escape(chat.title or str(chat.id))}</b>, but I'm not an administrator there. "
                "Add me as an administrator with permission to post, then forward a channel post again.",
                parse_mode=ParseMode.HTML,
            )
            return False
        if getattr(member, "can_post_messages", True) is False:
            await message.reply_text(
                "I found your channel, but I don't have permission to post messages. Enable <b>Post Messages</b> for me and forward the post again.",
                parse_mode=ParseMode.HTML,
            )
            return False
        from tmjdlc.filenext import set_user_channel
        await asyncio.to_thread(set_user_channel, queue, uid, chat.id)
        channel_setup_state.discard(uid)
        await asyncio.to_thread(queue.flush_snapshot)
        await message.reply_text(
            f"✅ Channel connected: <b>{html.escape(chat.title or str(chat.id))}</b>\n"
            "I'll publish completed FileNext posts there and send you a copy here.",
            parse_mode=ParseMode.HTML,
        )
        await render_user_channel_settings(client, message, uid)
        return True
    except Exception as exc:
        log.info("Forwarded channel verification failed | user_id=%s | error=%s", uid, type(exc).__name__)
        await message.reply_text(
            "I detected the channel, but couldn't verify my access. Make sure I'm added as an administrator with posting permission, then forward a post again."
        )
        return False

async def earnings_cmd(client, message):
    if not message.from_user or int(message.from_user.id) not in ADMINS:
        return await message.reply_text('Admin only.')
    if not DEVELOPER_KEY:
        return await message.reply_text('FILENEXT_DEVELOPER_KEY is not configured on the server.')
    from tmjdlc.filenext import get_developer_earnings
    try:
        data = await asyncio.to_thread(get_developer_earnings, DEVELOPER_KEY)
        def dollars(value):
            return f"${int(value or 0) / 1_000_000:.2f}"
        body = (
            '💰 <b>FileNext developer earnings</b>\n\n'
            f"Approved: <b>{'Yes' if data.get('approved') else 'No'}</b>\n"
            f"Commission: <b>{float(data.get('commission_percent') or 0):.1f}%</b>\n"
            f"Earning files: <b>{int(data.get('earning_files') or 0)}</b>\n"
            f"Today: <b>{dollars(data.get('today_micros'))}</b>\n"
            f"Last 7 days: <b>{dollars(data.get('last_7_days_micros'))}</b>\n"
            f"Lifetime: <b>{dollars(data.get('total_micros'))}</b>"
        )
        await message.reply_text(body, parse_mode=ParseMode.HTML)
    except Exception as exc:
        await message.reply_text(f"Could not fetch developer earnings: {html.escape(str(exc)[:250])}", parse_mode=ParseMode.HTML)

async def start_cmd(client, message):
    if not message.from_user:
        return
    body = (
        "👋 <b>Welcome to TMJDLC</b>\n"
        "<i>Your personal Javtiful → FileNext assistant.</i>\n\n"
        "<blockquote>Find a video, send its link, and I'll take care of downloading it and uploading it to your FileNext account.</blockquote>\n\n"
        "🚀 <b>GET STARTED IN 3 STEPS</b>\n"
        "1. <b>Connect FileNext</b> — use <code>/setkey</code> to add your API key.\n"
        "2. <b>Choose a video</b> — send a Javtiful URL or search with <code>/search</code>.\n"
        "3. <b>Get your link</b> — I'll send your FileNext share link when the upload is ready.\n\n"
        "📋 <b>YOUR PERSONAL QUEUE</b>\n"
        "• 1 active download at a time.\n"
        "• Up to 5 videos can wait in your queue.\n"
        "• Waiting jobs are handled automatically.\n\n"
        "📢 <b>SHARE TO YOUR CHANNEL</b>\n"
        "Use <code>/setchannel</code> to publish completed links to your Telegram channel too.\n\n"
        "<i>Tip: Open /help anytime for the command guide.</i>"
    )
    await message.reply_text(body, parse_mode=ParseMode.HTML)

async def render_dashboard(target, *, edit: bool = False):
    counts = await asyncio.to_thread(queue.counts)
    usage = shutil.disk_usage(WORK)
    free_gb, total_gb, used_gb = usage.free / 1024**3, usage.total / 1024**3, usage.used / 1024**3
    downloads, uploads = int(counts.get("downloading", 0) or 0), int(counts.get("uploading", 0) or 0)
    ready, queued = int(counts.get("ready", 0) or 0), int(counts.get("queued", 0) or 0)
    download_limit = max(1, parallel)
    upload_limit = max(1, parallel)
    active = downloads + uploads + ready
    state_label, state_icon = ("WORKING", "🟢") if active else (("QUEUED", "🟡") if queued else ("IDLE", "⚪"))
    lines = [
        "⚡ <b>TMJDLC</b> · <i>Control Center</i>",
        f"{state_icon} <b>{state_label}</b> · FileNext delivery",
        "",
        f"⬇️ Downloads <b>{downloads}/{download_limit}</b>",
        f"☁️ FileNext uploads <b>{uploads}/{upload_limit}</b>",
        f"📦 Ready <b>{ready}</b> · 🕒 Waiting <b>{queued}</b>",
        "",
        f"💽 Storage <b>{free_gb:.1f} GiB free</b> / {total_gb:.1f} GiB",
        f"Used <b>{used_gb:.1f} GiB</b> · Protected reserve {get_min_free_disk_gb():.1f} GiB",
        "",
        f"✅ Completed <b>{counts.get('completed', 0)}</b> · ❌ Failed <b>{counts.get('failed', 0)}</b>",
        "",
        "☁️ <b>Only video destination: FileNext</b>",
    ]
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("⬇️ Download", callback_data="home:download"),
         InlineKeyboardButton("📚 Batch", callback_data="home:batch")],
        [InlineKeyboardButton("📋 Queue", callback_data="home:queue"),
         InlineKeyboardButton("⚙️ Settings", callback_data="home:settings")],
        [InlineKeyboardButton("☁️ FileNext", callback_data="home:destination"),
         InlineKeyboardButton("💽 Storage", callback_data="home:storage")],
        [InlineKeyboardButton("⚡ Live Processes", callback_data="home:processes")],
    ])
    text_body = "\n".join(lines)
    if edit:
        try:
            return await target.edit_text(text_body, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" in str(exc):
                return target
            raise
    return await target.reply_text(text_body, reply_markup=markup, parse_mode=ParseMode.HTML)


async def panel_cmd(client, message):
    if await deny(message): return
    return await render_dashboard(message)


async def storage_cmd(client, message):
    if await deny(message): return
    usage = shutil.disk_usage(WORK)
    await message.reply_text(
        f"💽 TMJDLC Storage\nTotal: {usage.total / 1024**3:.1f} GiB\n"
        f"Used: {usage.used / 1024**3:.1f} GiB\nFree: {usage.free / 1024**3:.1f} GiB\n"
        f"New downloads pause at the protected reserve of {get_min_free_disk_gb():.1f} GiB."
    )


def _system_memory_snapshot() -> tuple[int, int, int]:
    """Return total, used, and available RAM, respecting container limits."""
    values = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            key, _, rest = line.partition(":")
            if key in {"MemTotal", "MemAvailable"}:
                values[key] = int(rest.strip().split()[0]) * 1024
    except (OSError, ValueError, IndexError):
        values = {}
    total = int(values.get("MemTotal", 0))
    available = int(values.get("MemAvailable", 0))
    for limit_path, current_path in (
        (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory.current")),
        (Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
         Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")),
    ):
        try:
            limit_text = limit_path.read_text(encoding="utf-8").strip()
            current = int(current_path.read_text(encoding="utf-8").strip())
            if limit_text != "max":
                limit = int(limit_text)
                if 0 < limit < (1 << 60):
                    total = limit
                    available = max(0, limit - current)
                    break
        except (OSError, ValueError):
            continue
    if total <= 0:
        try:
            total = int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
        except (ValueError, OSError, AttributeError):
            total = 0
    if available <= 0 and total:
        available = min(total, _available_ram_bytes())
    available = max(0, min(total, available)) if total else max(0, available)
    return total, max(0, total - available), available


def _process_rss_bytes() -> int:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) * 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


async def system_cmd(client, message):
    if await deny(message):
        return
    gib = 1024 ** 3
    total_ram, used_ram, free_ram = _system_memory_snapshot()
    disk = shutil.disk_usage(WORK)
    try:
        load_text = " · ".join(f"{item:.2f}" for item in os.getloadavg())
    except (AttributeError, OSError):
        load_text = "Unavailable"
    process_ram = _process_rss_bytes()
    counts = await asyncio.to_thread(queue.counts)
    active_jobs = sum(int(counts.get(key, 0) or 0) for key in ("downloading", "uploading", "ready"))
    body = (
        "🖥 <b>SYSTEM STATUS</b>\n\n"
        "<b>RAM</b>\n"
        f"Total: <b>{_fmt_bytes(total_ram)}</b>\n"
        f"Used: <b>{_fmt_bytes(used_ram)}</b>\n"
        f"Available: <b>{_fmt_bytes(free_ram)}</b>\n"
        f"TMJDLC process: <b>{_fmt_bytes(process_ram)}</b>\n\n"
        "<b>STORAGE</b>\n"
        f"Work path: <code>{html.escape(str(WORK))}</code>\n"
        f"Total: <b>{disk.total / gib:.2f} GiB</b>\n"
        f"Used: <b>{disk.used / gib:.2f} GiB</b>\n"
        f"Free: <b>{disk.free / gib:.2f} GiB</b>\n"
        f"Protected reserve: <b>{get_min_free_disk_gb():.1f} GiB</b>\n\n"
        "<b>CPU & TASKS</b>\n"
        f"Logical CPUs: <b>{os.cpu_count() or 0}</b>\n"
        f"Load average (1/5/15m): <code>{load_text}</code>\n"
        f"Active tasks: <b>{active_jobs}/{parallel}</b>\n"
        f"Global task ceiling: <b>{MAX_WORKERS}</b>"
    )
    await message.reply_text(body, parse_mode=ParseMode.HTML)


def batch_keyboard(uid: int) -> InlineKeyboardMarkup:
    state = channel_state[uid]
    selection = state.get("selection", "all")
    skip = "ON" if state.get("skip_existing", True) else "OFF"
    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("📄 First page" + (" ✓" if selection == "first" else ""), callback_data="channel:select:first"),
            InlineKeyboardButton("📚 All pages" + (" ✓" if selection == "all" else ""), callback_data="channel:select:all"),
        ],
        [
            InlineKeyboardButton("🆕 Latest 5 pages" + (" ✓" if selection == "latest_pages:5" else ""), callback_data="channel:select:latest_pages:5"),
            InlineKeyboardButton("🗂 Latest 10 pages" + (" ✓" if selection == "latest_pages:10" else ""), callback_data="channel:select:latest_pages:10"),
        ],
        [InlineKeyboardButton("✍️ Choose specific pages", callback_data="channel:custom_pages")],
        [InlineKeyboardButton(f"⏭ Skip already queued: {skip}", callback_data="channel:toggle:skip")],
        [
            InlineKeyboardButton("➡️ Next: video limit", callback_data="channel:next"),
            InlineKeyboardButton("✖ Cancel", callback_data="channel:cancel"),
        ],
    ])


def batch_summary(info, state: dict) -> str:
    selection = state.get("selection", "new")
    selection_label = {
        "new": "New videos (skip existing)",
        "all": "All channel pages",
        "latest:10": "Latest 10 videos",
        "latest:25": "Latest 25 videos",
        "latest:50": "Latest 50 videos",
        "latest:100": "Latest 100 videos",
        "custom": f"Pages {state.get('pages', [])}",
    }.get(selection, selection)
    return (
        "📚 <b>CHANNEL IMPORT · SETUP</b>\n"
        "<code>━━━━━━━━━━━━━━━━━━━━</code>\n"
        f"🎬 <b>{html.escape(info.name)}</b>\n"
        f"📦 {info.total_videos} videos  ·  📄 {info.total_pages} pages\n\n"
        "🧭 <b>1. Choose which pages to scan</b>\n"
        f"Selected: <b>{html.escape(selection_label)}</b>\n"
        f"⏭ Skip videos already queued: <b>{'ON' if state.get('skip_existing', True) else 'OFF'}</b>\n\n"
        "<i>Choose a page range below. You can review the video limit before adding jobs.</i>"
    )


async def show_batch_menu(message, uid: int):
    state = channel_state[uid]
    try:
        await message.edit_text(
            "🧭 <b>STEP 1 OF 2 · PAGE SELECTION</b>\n\n" + batch_summary(state["info"], state),
            reply_markup=batch_keyboard(uid),
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        if "MESSAGE_NOT_MODIFIED" not in str(exc):
            raise


async def batch_cmd(client, message):
    if await deny(message):
        return
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2:
        return await message.reply_text("Usage: /batch CHANNEL_URL")
    url = parts[1].strip()
    status = await message.reply_text("🔎 Inspecting channel…")
    try:
        info = await asyncio.to_thread(JavtifulChannelScraper().inspect, url)
        channel_state[message.from_user.id] = {
            "info": info, "selection": "all", "quality": 720,
            "skip_existing": True,
            "status_chat_id": status.chat.id,
        }
        await status.edit_text(
            batch_summary(info, channel_state[message.from_user.id]),
            reply_markup=batch_keyboard(message.from_user.id),
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        await status.edit_text(f"Channel inspection failed: {type(exc).__name__}: {str(exc)[:350]}")


def selected_batch_pages(state: dict) -> list[int]:
    info = state["info"]
    selection = state.get("selection", "all")
    if selection == "custom":
        return list(state.get("pages", []))
    if selection == "first":
        return [1]
    if selection.startswith("latest_pages:"):
        count = int(selection.split(":", 1)[1])
        return list(range(max(1, info.total_pages - count + 1), info.total_pages + 1))
    return list(range(1, info.total_pages + 1))


async def queue_channel_batch(message, uid: int):
    if not await prompt_for_user_api_key(message, uid):
        return
    waiting_jobs = await asyncio.to_thread(queue.queued_job_count_for_user, uid)
    if waiting_jobs >= 5:
        return await message.reply_text(
            "💛 <b>Your personal queue is full</b>\n\n"
            "You already have <b>5 videos waiting</b>. Let a few finish first, then send your next video.\n\n"
            "Your existing jobs are saved — no need to resend them. ❤️",
            parse_mode=ParseMode.HTML,
        )
    state = channel_state.get(uid)
    if not state:
        return await message.edit_text("Batch session expired. Send /batch CHANNEL_URL again.")
    info = state["info"]
    selection = state.get("selection", "all")
    pages = selected_batch_pages(state)
    total_limit = state.get("total_videos")
    await message.edit_text("⏳ Collecting selected channel pages…")
    try:
        urls = await asyncio.to_thread(JavtifulChannelScraper().videos_for_pages, info, pages)
        if total_limit is not None:
            urls = urls[:int(total_limit)]
        items = []
        for url in urls:
            match = VIDEO_ID.search(url)
            if match:
                items.append((
                    match.group(1), url, 720, uid,
                ))
        if not items:
            raise RuntimeError("No video links were found in the selected pages.")
        batch_id = uuid.uuid4().hex[:12]
        live_status = await message.reply_text(
            f"⏳ <b>Batch pipeline</b> · <code>{batch_id}</code>\n"
            f"Each video will receive its own live progress notification.",
            parse_mode=ParseMode.HTML,
        )
        # Never share one Telegram message ID across batch jobs. Each job gets
        # a dedicated notification, persisted by its download/upload worker.
        added, skipped = await asyncio.to_thread(
            queue.enqueue_many, items, skip_existing=state.get("skip_existing", True),
            batch_id=batch_id,
        )
        if not added:
            await live_status.edit_text(
                f"ℹ️ <b>No new jobs</b> · <code>{batch_id}</code>\n"
                f"All {skipped} selected videos were already in the queue.",
                parse_mode=ParseMode.HTML,
            )
        keyboard = InlineKeyboardMarkup([[
            InlineKeyboardButton("🛑 Cancel remaining batch jobs", callback_data=f"batch:cancel:{batch_id}")
        ]]) if added else None
        await message.edit_text(
            f"✅ <b>Batch queued</b> · <code>{batch_id}</code>\n"
            f"Channel: {html.escape(info.name)}\n"
            f"Pages: {html.escape(selection)}\nRequested videos: {html.escape(str(total_limit or 'ALL'))}\nFound: {len(items)}\n"
            f"Added: {added}\nSkipped: {skipped}\nQuality: 720p (automatic)\n\n"
            "Use the button below to cancel all unfinished jobs from this batch.",
            reply_markup=keyboard, parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        await message.edit_text(f"❌ Batch failed: {type(exc).__name__}: {str(exc)[:350]}")
    finally:
        channel_state.pop(uid, None)


def queue_keyboard(jobs, offset: int) -> InlineKeyboardMarkup:
    rows = []
    for job in jobs:
        jid, status = int(job["id"]), str(job["status"])
        label = f"#{jid} · {str(job['video_id'])[:15]} · {status}"
        action = None
        if status in {"queued", "downloading", "ready", "uploading"}:
            action = InlineKeyboardButton("✖ Cancel", callback_data=f"job:cancel:ask:{jid}")
        row = [InlineKeyboardButton("🔎 " + label, callback_data=f"job:view:{jid}")]
        if action:
            row.append(action)
        rows.append(row)
    nav = []
    if offset > 0:
        nav.append(InlineKeyboardButton("⬅️ Newer", callback_data=f"queue:page:{max(0, offset-10)}"))
    if len(jobs) == 10:
        nav.append(InlineKeyboardButton("Older ➡️", callback_data=f"queue:page:{offset+10}"))
    if nav: rows.append(nav)
    rows.extend([
        [InlineKeyboardButton("🛑 Cancel queued", callback_data="queue:cancel_queued")],
        [InlineKeyboardButton("🚨 Cancel ALL tasks", callback_data="queue:cancel_all:ask")],
        [InlineKeyboardButton("🗑 Clear history", callback_data="queue:clear:ask"),
         InlineKeyboardButton("🔄 Refresh", callback_data=f"queue:page:{offset}")],
        [InlineKeyboardButton("🏠 Home", callback_data="home:show")],
    ])
    return InlineKeyboardMarkup(rows)


async def render_queue(target, offset: int = 0, edit: bool = False):
    counts, jobs = await asyncio.gather(
        asyncio.to_thread(queue.counts),
        asyncio.to_thread(queue.list_jobs, 10, offset),
    )
    lines = [
        "📋 <b>QUEUE CONTROL CENTER</b>",
        "<i>Monitor active work and manage pending jobs.</i>",
        "<code>━━━━━━━━━━━━━━━━━━━━</code>",
        f"⬇️ <b>Downloading</b>  {counts.get('downloading', 0)}    ⬆️ <b>Uploading</b>  {counts.get('uploading', 0)}",
        f"📦 <b>Ready</b>  {counts.get('ready', 0)}    🕒 <b>Waiting</b>  {counts.get('queued', 0)}",
        f"✅ <b>Completed</b>  {counts.get('completed', 0)}    ❌ <b>Failed</b>  {counts.get('failed', 0)}",
        "",
        "<b>ACTIVE & PENDING JOBS</b>",
    ]
    if not jobs:
        lines.append("✨ <i>Nothing is waiting right now. Send a video URL or start a channel import to add work.</i>")
    else:
        for job in jobs:
            status = str(job.get("status") or "unknown").upper()
            code = video_title_from_url(str(job.get("post_url") or ""), str(job.get("video_id") or "unknown"))
            jid = int(job.get("id") or 0)
            stage = str(job.get("current_stage") or "")
            percent = max(0, min(100, int(job.get("progress_percent") or 0)))
            status_icon = {
                "queued": "🕒", "downloading": "⬇️", "ready": "📦",
                "uploading": "⬆️", "completed": "✅", "failed": "❌",
                "cancelled": "⚫",
            }.get(str(job.get("status") or "").lower(), "•")
            progress = f" · <b>{percent}%</b>" if status in {"DOWNLOADING", "UPLOADING"} else ""
            stage_text = f" · {html.escape(stage)}" if stage else ""
            lines.append(
                f"{status_icon} <b>Job #{jid}</b>  ·  <code>{html.escape(code)}</code>\n"
                f"   <i>{status.title()}{stage_text}{progress}</i>"
            )
    body = "\n".join(lines)[:3900]
    markup = queue_keyboard(jobs, offset)
    if edit:
        try:
            return await target.edit_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" in str(exc):
                return target
            raise
    return await target.reply_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)

async def queue_cmd(client, message):
    if await deny(message): return
    return await render_queue(message)


async def render_processes(target, *, edit: bool = False):
    counts, jobs, upload_backlog = await asyncio.gather(
        asyncio.to_thread(queue.counts),
        asyncio.to_thread(queue.list_active_jobs, 100),
        asyncio.to_thread(queue.get_setting, "upload_backlog_per_worker", str(MAX_PENDING_UPLOADS)),
    )
    upload_concurrency = parallel
    upload_backlog = max(0, min(2, int(upload_backlog or 0)))
    downloading = [job for job in jobs if job.get("status") == "downloading"]
    uploading = [job for job in jobs if job.get("status") == "uploading"]
    ready = [job for job in jobs if job.get("status") == "ready"]
    free_gb = shutil.disk_usage(WORK).free / (1024 ** 3)
    queued_count = int(counts.get("queued", 0) or 0)
    lines = [
        "⚡ <b>TMJDLC · LIVE PROCESSES</b>",
        "🟢 <b>RUNNING</b>  ·  "
        f"⬇️ {len(downloading)}/{parallel}  ·  ⬆️ {len(uploading)}/{upload_concurrency}",
        f"📊 Queue <b>{queued_count}</b> waiting  ·  📦 <b>{len(ready)}</b> ready",
        f"💽 Storage <b>{free_gb:.1f} GiB</b> free  ·  Buffer limit {upload_backlog}/worker",
        "",
    ]

    def add_jobs(label: str, items: list[dict], kind: str, display_limit: int | None = None):
        lines.append(f"<b>{label}</b> · <b>{len(items)}</b>")
        if not items:
            lines.append("<i>None</i>")
            return
        shown = items if display_limit is None else items[:display_limit]
        for index, job in enumerate(shown, 1):
            jid = int(job.get("id") or 0)
            code = html.escape(video_title_from_url(
                str(job.get("post_url") or ""), str(job.get("video_id") or "unknown")
            ))
            percent = max(0, min(100, int(job.get("progress_percent") or 0)))
            worker_id = str(job.get("worker_id") or "")
            worker = html.escape(worker_id.split("-")[-1] if worker_id else "pending")
            attempt = int(job.get("attempts") or 0)
            max_attempts = int(job.get("max_attempts") or 0)
            metric = _live_transfer_metrics.get(jid) or {}

            if kind == "ready":
                path_value = job.get("output_path")
                size_bytes = None
                if path_value:
                    try:
                        ready_path = Path(str(path_value))
                        if ready_path.is_file():
                            size_bytes = ready_path.stat().st_size
                    except (OSError, ValueError):
                        pass
                size_text = _fmt_bytes(size_bytes) if size_bytes is not None else "size unavailable"
                lines.append(
                    f"{index}. <b>#{jid}</b> · <code>{code}</code> · "
                    f"📦 {size_text} · 🟡 Ready · W{worker}"
                )
                continue

            done = metric.get("done")
            total = metric.get("total")
            eta = metric.get("eta")
            size_text = (
                f"{_fmt_bytes(done)} / {_fmt_bytes(total)}"
                if total else (_fmt_bytes(done) if done is not None else "size pending")
            )
            eta_text = _fmt_eta(eta)
            icon = "⬇️" if kind == "download" else "⬆️"
            bar = _progress_bar(percent, 12)
            lines.append(
                f"{index}. <b>#{jid}</b> · <code>{code}</code> · <b>{percent}%</b>"
            )
            lines.append(
                f"   {icon} <code>{bar}</code> · 📦 {size_text}"
            )
            lines.append(
                f"   ⏳ {eta_text} · W{worker} · 🔁 {attempt}/{max_attempts}"
            )
        if display_limit is not None and len(items) > display_limit:
            lines.append(f"<i>…and {len(items) - display_limit} more ready</i>")

    add_jobs("⬇️ DOWNLOADING", downloading, "download")
    lines.append("")
    add_jobs("⬆️ UPLOADING", uploading, "upload")
    lines.append("")
    add_jobs("🟡 READY FOR UPLOAD", ready, "ready", display_limit=10)

    body = "\n".join(lines)[:3900]
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔄 Refresh", callback_data="processes:refresh"),
         InlineKeyboardButton("📋 Queue", callback_data="home:queue")],
        [InlineKeyboardButton("⚙️ Settings", callback_data="home:settings"),
         InlineKeyboardButton("🏠 Home", callback_data="home:show")],
    ])
    if edit:
        try:
            return await target.edit_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" in str(exc):
                return target
            raise
    return await target.reply_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)


async def processes_cmd(client, message):
    if await deny(message): return
    return await render_processes(message)


def catalogue_keyboard(channels: list[dict], offset: int = 0) -> InlineKeyboardMarkup:
    rows = []
    page = channels[offset:offset + 10]
    for index, channel in enumerate(page, start=offset):
        name = str(channel.get("name") or channel.get("slug") or "Javtiful channel")
        rows.append([InlineKeyboardButton(
            f"🎬 {name[:38]}", callback_data=f"catalogue:open:{index}"
        )])
    navigation = []
    if offset > 0:
        navigation.append(InlineKeyboardButton(
            "⬅️ Previous", callback_data=f"catalogue:page:{max(0, offset - 10)}"
        ))
    if offset + 10 < len(channels):
        navigation.append(InlineKeyboardButton(
            "Next ➡️", callback_data=f"catalogue:page:{offset + 10}"
        ))
    if navigation:
        rows.append(navigation)
    rows.extend([
        [InlineKeyboardButton("🔎 Scan Javtiful channels", callback_data="catalogue:scan")],
        [InlineKeyboardButton("🔄 Refresh", callback_data=f"catalogue:page:{offset}"),
         InlineKeyboardButton("🏠 Home", callback_data="home:show")],
    ])
    return InlineKeyboardMarkup(rows)


async def render_catalogue(target, offset: int = 0, *, edit: bool = False):
    body = (
        "📚 <b>Javtiful Channel Catalogue</b>\n\n"
        "The persistent GitHub catalogue has been removed from this branch.\n"
        "Send /batch followed by a Javtiful channel URL to inspect and queue a channel directly."
    )
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="home:show")]])
    if edit:
        return await target.edit_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)
    return await target.reply_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)


async def channels_cmd(client, message):
    if await deny(message): return
    return await render_catalogue(message)


async def destination_cmd(client, message, *, edit=False):
    from tmjdlc.filenext import list_api_keys
    keys = await asyncio.to_thread(list_api_keys, queue)
    body = (
        "☁️ <b>FileNext delivery</b>\n\n"
        "FileNext is the only video destination. Telegram is used only for bot commands and status notifications.\n"
        f"🔑 Configured API keys: <b>{len(keys)}</b>\n\n"
        "Manage keys with /addkey, /keys and /delkey.\n"
        "Files larger than 2 GiB are rejected without splitting."
    )
    markup = InlineKeyboardMarkup([[InlineKeyboardButton("⚙️ Settings", callback_data="home:settings"),
                                    InlineKeyboardButton("🏠 Home", callback_data="home:show")]])
    if edit:
        return await message.edit_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)
    return await message.reply_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)


async def settings_cmd(client, message, check_access=True, *, edit=False, section="home"):
    if check_access and await deny(message):
        return
    from tmjdlc.filenext import list_api_keys
    upload_backlog, background_download = await asyncio.gather(
        asyncio.to_thread(queue.get_setting, "upload_backlog_per_worker", str(MAX_PENDING_UPLOADS)),
        asyncio.to_thread(queue.get_setting, "background_download", "true"),
    )
    configured_workers = configured_global_task_limit()
    upload_concurrency = parallel
    upload_backlog = max(0, min(2, int(upload_backlog or 0)))
    background_download = str(background_download).lower() in {"1", "true", "yes", "on"}
    key_count = len(await asyncio.to_thread(list_api_keys, queue))
    if section == "workers":
        body = (
            "⚙️ <b>WORKERS & PERFORMANCE</b>\n\n"
            f"⬇️ Download workers <b>{configured_workers}/{MAX_WORKERS} configured</b>\n"
            f"☁️ FileNext upload workers <b>{configured_workers}/{MAX_UPLOAD_WORKERS} configured</b>\n"
            f"🛡 Live safe capacity <b>{parallel} per pool</b> (RAM/disk limited)\n"
            f"📦 Ready buffer <b>{upload_backlog} per worker</b>\n"
            f"🚀 Background pre-download <b>{'ON' if background_download else 'OFF'}</b>\n\n"
            "The configured limit is your target. Live capacity rises automatically when RAM and disk headroom allow."
        )
        rows = [
            [InlineKeyboardButton("− Global limit", callback_data="settings:workers:down"),
             InlineKeyboardButton(f"Limit · {configured_workers}", callback_data="settings:workers:show"),
             InlineKeyboardButton("+ Global limit", callback_data="settings:workers:up")],
            [InlineKeyboardButton(f"Buffer {n}" + (" ✓" if upload_backlog == n else ""),
                                  callback_data=f"settings:backlog:{n}") for n in (0, 1, 2)],
            [InlineKeyboardButton("Background pre-download · " + ("ON" if background_download else "OFF"),
                                  callback_data="settings:background_download:toggle")],
        ]
    elif section == "storage":
        reserve = get_min_free_disk_gb()
        body = (
            "💽 <b>STORAGE SAFETY RESERVE</b>\n\n"
            f"Protected free space: <b>{reserve:.1f} GiB</b>\n"
            "New downloads stop when free space approaches this reserve. "
            "The live task cap also budgets up to 2 GiB per active task."
        )
        rows = [[InlineKeyboardButton(
            f"{value} GiB" + (" ✓" if reserve == value else ""),
            callback_data=f"settings:diskreserve:{value}",
        ) for value in (0.5, 1, 1.5, 2)]]
    elif section == "destination":
        body = (
            "☁️ <b>FILENEXT DELIVERY</b>\n\n"
            "FileNext is the only video upload destination. No Telegram video upload, fallback, or splitting is used.\n\n"
            f"🔑 API keys configured: <b>{key_count}</b>\n"
            "Use /addkey, /keys and /delkey to manage keys."
        )
        rows = [
            [InlineKeyboardButton("➕ Add / Update API Key", callback_data="settings:key:add")],
            [InlineKeyboardButton("📋 List API Keys", callback_data="settings:key:list")],
        ]
    elif section == "queue":
        body = "📋 <b>QUEUE MANAGEMENT</b>\nMonitor jobs, cancel tasks, retry failures, or clear completed history."
        rows = [[InlineKeyboardButton("Open queue manager", callback_data="home:queue")]]
    else:
        body = (
            "⚙️ <b>SETTINGS</b>\n\n"
            f"⬇️ Downloads <b>{parallel}</b> · ☁️ FileNext uploads <b>{upload_concurrency}</b>\n"
            f"🔑 FileNext keys <b>{key_count}</b> · 📋 Queue <b>Automatic</b>"
        )
        rows = [
            [InlineKeyboardButton("⚡ Workers & performance", callback_data="settings:section:workers")],
            [InlineKeyboardButton("☁️ FileNext delivery & keys", callback_data="settings:section:destination")],
            [InlineKeyboardButton("💽 Storage reserve", callback_data="settings:section:storage")],
            [InlineKeyboardButton("📋 Queue management", callback_data="settings:section:queue")],
        ]
    rows.append([InlineKeyboardButton("‹ Settings", callback_data="settings:section:home"),
                 InlineKeyboardButton("⌂ Dashboard", callback_data="home:show")])
    markup = InlineKeyboardMarkup(rows)
    if edit:
        try:
            return await message.edit_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)
        except Exception as exc:
            if "MESSAGE_NOT_MODIFIED" in str(exc):
                return message
            raise
    return await message.reply_text(body, reply_markup=markup, parse_mode=ParseMode.HTML)


def _available_ram_bytes() -> int:
    host_available = 0
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("MemAvailable:"):
                    host_available = int(line.split()[1]) * 1024
                    break
    except (OSError, ValueError, IndexError):
        pass
    if not host_available:
        try:
            host_available = int(os.sysconf("SC_AVPHYS_PAGES") * os.sysconf("SC_PAGE_SIZE"))
        except (ValueError, OSError, AttributeError):
            host_available = 0

    # Respect container/cgroup RAM limits instead of trusting host memory alone.
    for limit_path, current_path in (
        (Path("/sys/fs/cgroup/memory.max"), Path("/sys/fs/cgroup/memory.current")),
        (Path("/sys/fs/cgroup/memory/memory.limit_in_bytes"),
         Path("/sys/fs/cgroup/memory/memory.usage_in_bytes")),
    ):
        try:
            limit_text = limit_path.read_text(encoding="utf-8").strip()
            current_text = current_path.read_text(encoding="utf-8").strip()
            if limit_text != "max":
                limit, current = int(limit_text), int(current_text)
                if 0 < limit < (1 << 60):
                    cgroup_available = max(0, limit - current)
                    host_available = min(host_available, cgroup_available) if host_available else cgroup_available
                    break
        except (OSError, ValueError):
            continue
    return max(0, host_available)


def get_min_free_disk_gb() -> float:
    """Respect the configured reserve while adapting it to small hosted disks."""
    try:
        configured = float(queue.get_setting("min_free_disk_gb", str(MIN_FREE_DISK_GB)))
    except (TypeError, ValueError, OverflowError):
        configured = MIN_FREE_DISK_GB
    total_gb = shutil.disk_usage(WORK).total / (1024 ** 3)
    host_limit = max(0.25, min(2.0, total_gb * 0.25))
    return max(0.25, min(host_limit, configured))


def configured_global_task_limit() -> int:
    """Return the admin-selected per-pool concurrency ceiling."""
    try:
        value = int(queue.get_setting("global_task_limit", str(DEFAULT_WORKER_LIMIT)))
    except (TypeError, ValueError, OverflowError):
        value = DEFAULT_WORKER_LIMIT
    return max(1, min(MAX_WORKERS, value))


def detect_global_task_limit() -> int:
    """Return the configured worker limit without RAM/disk-based concurrency caps."""
    return configured_global_task_limit()


async def resource_monitor_loop():
    """Refresh the configured worker limit so settings changes apply live."""
    global parallel
    while True:
        try:
            detected = detect_global_task_limit()
            if detected != parallel:
                log.info(
                    "Configured global task limit changed | old=%s | new=%s",
                    parallel, detected,
                )
                parallel = detected
                async with condition:
                    condition.notify_all()
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Could not refresh configured global task limit")
            await asyncio.sleep(15)


def activity_user_label(user_id: int, user=None) -> str:
    """Build a safe Telegram user label for private activity logs."""
    first = str(getattr(user, "first_name", "") or "").strip()
    last = str(getattr(user, "last_name", "") or "").strip()
    name = " ".join(part for part in (first, last) if part) or "Unknown user"
    username = str(getattr(user, "username", "") or "").strip()
    label = f'<a href="tg://user?id={int(user_id)}">{html.escape(name)}</a>'
    if username:
        label += f" · @{html.escape(username)}"
    return label


async def post_activity_log(body: str) -> None:
    """Send an activity event to the configured log channel without affecting jobs."""
    try:
        channel_id = await asyncio.to_thread(
            queue.get_setting, "activity_log_channel_id", ""
        )
        if not channel_id:
            return
        await send_telegram_message(
            int(channel_id), body, parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except Exception as exc:
        log.warning("Could not post activity log: %s", type(exc).__name__)


async def prompt_for_user_api_key(message, uid: int) -> bool:
    """Prompt users to connect their own FileNext API key before queuing uploads."""
    from tmjdlc.filenext import get_user_api_key
    user_key = await asyncio.to_thread(get_user_api_key, queue, uid)
    if user_key:
        return True
    body = (
        "🔑 <b>One quick setup before your first upload!</b>\n\n"
        "To use TMJDLC, connect your own <b>FileNext API key</b>. "
        "This lets me upload videos directly to your FileNext account and send you the share link.\n\n"
        "1. Tap <b>Get my API key</b> below and sign in to FileNext.\n"
        "2. Create or copy your API key from the API Keys page.\n"
        "3. Come back here and tap <b>Connect my key</b> (or send <code>/setkey</code>).\n\n"
        "🔒 Your key is saved privately for your account. I'll delete the message you send it in."
    )
    markup = InlineKeyboardMarkup([
        [InlineKeyboardButton("🔑 Get my FileNext API key", url="https://filenext.in/account/api-keys")],
        [InlineKeyboardButton("✅ Connect my key", callback_data="userkey:setup")],
    ])
    await message.reply_text(body, reply_markup=markup, parse_mode=ParseMode.HTML,
                             disable_web_page_preview=True)
    return False


async def queue_single_url(message, url: str, requested_by: int | None = None, actor=None):
    global parallel
    match = VIDEO_ID.search(url)
    if not match:
        return await message.reply_text("Send a valid Javtiful video URL.")
    uid = int(requested_by or message.from_user.id)
    if not await prompt_for_user_api_key(message, uid):
        return
    waiting_jobs = await asyncio.to_thread(queue.queued_job_count_for_user, uid)
    if waiting_jobs >= 5:
        return await message.reply_text(
            "💛 <b>Your personal queue is full</b>\n\n"
            "You already have <b>5 videos waiting</b>. Let a few finish first, then send your next video.\n\n"
            "Your existing jobs are saved — no need to resend them. ❤️",
            parse_mode=ParseMode.HTML,
        )
    async with submission_lock:
        limit = detect_global_task_limit()
        parallel = max(0, min(MAX_WORKERS, limit))
        # Worker concurrency follows the admin-configured global limit.
        user_active = await asyncio.to_thread(queue.active_job_count_for_user, uid)
        if user_active:
            return await message.reply_text(
                "⏳ <b>You already have a download running.</b>\n\n"
                "Please let it finish before starting another video. You can follow its progress in the active task message.",
                parse_mode=ParseMode.HTML,
            )
        global_active = await asyncio.to_thread(queue.active_job_count)
        total_capacity = limit * 2
        if global_active >= total_capacity:
            return await message.reply_text(
                f"⚠️ <b>The service is busy right now.</b>\n\n"
                "All download and upload slots are occupied. Please try again in a little while.",
                parse_mode=ParseMode.HTML,
            )
        display_title = video_title_from_url(url, match.group(1))
        status_body = (
            "🚀 <b>YOUR DOWNLOAD IS IN THE QUEUE</b>\n"
            "<code>━━━━━━━━━━━━━━━━━━━━</code>\n"
            f"🎬 <b>{html.escape(display_title)}</b>\n"
            f"🆔 Video: <code>{html.escape(match.group(1))}</code>\n"
            "🟡 <b>Getting things ready…</b>\n\n"
            "I'll update this message as your video downloads and uploads to FileNext.\n"
            "<i>Use the button below if you need to cancel.</i>"
        )
        status = await message.reply_text(status_body, parse_mode=ParseMode.HTML)
        internal_video_id = f"{match.group(1)}-u{uid}-{uuid.uuid4().hex[:8]}"
        job, created = await asyncio.to_thread(
            queue.enqueue, internal_video_id, url, 720,
            requested_by=uid, status_chat_id=status.chat.id,
            status_message_id=status.message_id,
        )
        if not created:
            await status.edit_text("ℹ️ <b>This video is already in progress.</b>\n\n"
                "I found an existing job for this video, so I didn't add a duplicate.",
                                   parse_mode=ParseMode.HTML)
            return
        await post_activity_log(
            "⬇️ <b>USER DOWNLOAD REQUEST</b>\n"
            f"👤 User: {activity_user_label(uid, actor or message.from_user)}\n"
            f"🆔 User ID: <code>{uid}</code>\n"
            f"🎬 Video: <b>{html.escape(display_title)}</b>\n"
            f"🔖 Video ID: <code>{html.escape(match.group(1))}</code>\n"
            f"📋 Job ID: <code>{int(job['id'])}</code>\n"
            f'🔗 <a href="{html.escape(url, quote=True)}">Javtiful source</a>'
        )
        await status.edit_text(
            status_body,
            parse_mode=ParseMode.HTML,
            reply_markup=InlineKeyboardMarkup([[
                InlineKeyboardButton("🛑 Cancel download", callback_data=f"progress:cancel:{int(job['id'])}")
            ]]),
        )


async def text_handler(client, message):
    text = (message.text or message.caption or "").strip()
    if not message.from_user:
        return
    uid = int(message.from_user.id)
    if uid in log_channel_setup_state:
        return await save_forwarded_log_channel(client, message, uid)
    if uid in channel_setup_state:
        return await save_forwarded_channel(client, message, uid)
    if uid in user_key_input_state:
        if text.upper() in {"CANCEL", "/CANCEL"}:
            user_key_input_state.discard(uid)
            return await message.reply_text("FileNext key setup cancelled.")
        return await save_user_key_from_message(message, text)
    if uid not in ADMINS:
        if VIDEO_ID.search(text) and urlparse(text).hostname in {"javtiful.com", "www.javtiful.com"}:
            return await queue_single_url(message, text)
        return await message.reply_text(
            "👋 <b>I'm ready when you are!</b>\n\n"
            "Send a Javtiful video link to start, or use <code>/search KEYWORD</code> to find one.\n\n"
            "First, connect your FileNext API key with /setkey. Channel publishing is optional — manage it with /setchannel.",
            parse_mode=ParseMode.HTML,
        )
    if uid in filenext_key_input_state:
        if text.upper() in {"CANCEL", "/CANCEL"}:
            filenext_key_input_state.discard(uid)
            return await message.reply_text("FileNext API key entry cancelled.")
        from tmjdlc.filenext import add_api_key
        try:
            count = await asyncio.to_thread(add_api_key, queue, text)
        except ValueError as exc:
            return await message.reply_text(
                f"{html.escape(str(exc))} Send the key again, or CANCEL.",
                parse_mode=ParseMode.HTML,
            )
        filenext_key_input_state.discard(uid)
        try:
            await message.delete()
        except Exception:
            pass
        await asyncio.to_thread(queue.flush_snapshot)
        return await send_telegram_message(
            message.chat.id,
            f"✅ FileNext API key saved in SQLite. Configured keys: <b>{count}</b>.",
            parse_mode=ParseMode.HTML,
        )
    editing_key = command_edit_state.pop(uid, None)
    if editing_key:
        if text.upper() == "CANCEL":
            return await message.reply_text("Menu label change cancelled.")
        label = text.strip()
        if not label or len(label) > 40 or label.startswith("/"):
            command_edit_state[uid] = editing_key
            return await message.reply_text("Use a label of 1–40 characters (not a slash command), or send CANCEL.")
        items = get_menu_items()
        if any(item["key"] != editing_key and item["label"].casefold() == label.casefold() for item in items):
            command_edit_state[uid] = editing_key
            return await message.reply_text("That label is already used by another menu button. Choose a different label.")
        for item in items:
            if item["key"] == editing_key:
                item["label"] = label
        await asyncio.to_thread(save_menu_items, items)
        await asyncio.to_thread(queue.flush_snapshot)
        return await render_menu_settings(message)
    menu = {item["label"]: item["action"] for item in get_menu_items() if item["enabled"]}
    if text in menu:
        action = menu[text]
        if action == "download":
            download_state.add(uid)
            return await message.reply_text("⬇️ Send a Javtiful video URL. Send /cancel to stop.")
        if action == "batch":
            channel_state[uid] = {"awaiting": "channel_url"}
            return await message.reply_text(
                "📚 Send a Javtiful channel page URL. I'll inspect it and show the page-selection options.\n"
                "Example: https://javtiful.com/channel/CHANNEL"
            )
        if action == "queue":
            return await queue_cmd(client, message)
        if action == "settings":
            return await settings_cmd(client, message)
        if action == "storage":
            return await storage_cmd(client, message)
        if action == "processes":
            return await render_processes(message)
        if action == "catalogue":
            return await render_catalogue(message)
        if action == "destination":
            return await destination_cmd(client, message)
        if action == "worker":
            counts = await asyncio.to_thread(queue.counts)
            active_downloads = counts.get("downloading", 0)
            active_uploads = counts.get("uploading", 0)
            return await message.reply_text(
                f"🖥 Worker Status\nDownload workers: {active_downloads}/{parallel}\n"
                f"Upload workers: {active_uploads}/{parallel}\nQueue polling: {POLL_SECONDS}s\n"
                f"Free disk: {shutil.disk_usage(WORK).free / 1024**3:.1f} GiB"
            )
    batch_input = channel_state.get(uid)
    if batch_input and batch_input.get("awaiting") == "channel_url":
        if text.upper() == "CANCEL":
            channel_state.pop(uid, None)
            return await message.reply_text("Batch selection cancelled.")
        status = await message.reply_text("🔎 Inspecting channel pages…")
        try:
            info = await asyncio.to_thread(JavtifulChannelScraper().inspect, text)
            channel_state[uid] = {
                "info": info, "selection": "new", "quality": 720,
                "skip_existing": True, "status_chat_id": status.chat.id,
            }
            return await status.edit_text(
                batch_summary(info, channel_state[uid]),
                reply_markup=batch_keyboard(uid),
                parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            channel_state[uid] = {"awaiting": "channel_url"}
            return await status.edit_text(
                f"❌ Channel inspection failed: {type(exc).__name__}: {str(exc)[:300]}\n"
                "Send another Javtiful channel URL, or CANCEL."
            )
    if uid in download_state:
        download_state.discard(uid)
        if not VIDEO_ID.search(text) or urlparse(text).hostname not in {"javtiful.com", "www.javtiful.com"}:
            return await message.reply_text("Please send a valid Javtiful video URL.")
        return await queue_single_url(message, text)
    batch = channel_state.get(uid)
    if batch and batch.get("awaiting") == "total_videos":
        if text.upper() == "CANCEL":
            channel_state.pop(uid, None)
            return await message.reply_text("🛑 Batch selection cancelled.")
        if text.upper() == "ALL":
            batch["total_videos"] = None
        elif text.isdigit() and int(text) > 0:
            batch["total_videos"] = int(text)
        else:
            return await message.reply_text("Send a positive video count (e.g. 50), ALL, or CANCEL.")
        batch.pop("awaiting", None)
        pages = selected_batch_pages(batch)
        limit_label = batch["total_videos"] if batch["total_videos"] is not None else "ALL"
        return await message.reply_text(
            "🧾 <b>BATCH REVIEW</b>\n\n"
            f"Channel: <b>{html.escape(batch['info'].name)}</b>\n"
            f"Pages: <b>{html.escape(str(pages))}</b>\n"
            f"Video limit: <b>{limit_label}</b>\n"
            f"Skip existing: <b>{'ON' if batch.get('skip_existing', True) else 'OFF'}</b>\n\n"
            "Ready to collect and queue these videos?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Confirm & queue", callback_data="channel:review")],
                [InlineKeyboardButton("✏️ Change pages", callback_data="channel:back_pages"),
                 InlineKeyboardButton("✖ Cancel", callback_data="channel:cancel")],
            ]),
            parse_mode=ParseMode.HTML,
        )
    if batch and batch.get("awaiting") == "custom_pages":
        if text.upper() == "CANCEL":
            batch.pop("awaiting", None)
            return await message.reply_text("Custom page selection cancelled. Use the batch buttons to choose another option.")
        try:
            pages = []
            for token in text.replace(" ", "").split(","):
                if "-" in token:
                    first, last = (int(x) for x in token.split("-", 1))
                    if first > last:
                        raise ValueError("Ranges must be ascending.")
                    pages.extend(range(first, last + 1))
                else:
                    pages.append(int(token))
            pages = sorted(set(pages))
            info = batch["info"]
            if not pages or min(pages) < 1 or max(pages) > info.total_pages:
                raise ValueError(f"Choose pages from 1 to {info.total_pages}.")
            batch["selection"] = "custom"
            batch["pages"] = pages
            batch.pop("awaiting", None)
            status = await message.reply_text("Custom pages saved.")
            await status.edit_text(
                "🧭 <b>PHASE 1/2 · SELECT PAGES</b>\n\n" + batch_summary(info, batch),
                reply_markup=batch_keyboard(uid), parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            return await message.reply_text(f"Invalid pages: {str(exc)[:250]}\nExample: 1-5,8")
        return
    if CHANNEL_URL.fullmatch(text):
        status = await message.reply_text("🔎 Inspecting Javtiful channel…")
        try:
            info = await asyncio.to_thread(JavtifulChannelScraper().inspect, text)
            channel_state[uid] = {
                "info": info, "selection": "new", "quality": 720,
                "skip_existing": True,
            }
            await status.edit_text(
                batch_summary(info, channel_state[uid]),
                reply_markup=batch_keyboard(uid), parse_mode=ParseMode.HTML,
            )
        except Exception as exc:
            await status.edit_text(f"Channel inspection failed: {type(exc).__name__}: {str(exc)[:400]}")
        return
    if VIDEO_ID.search(text) and urlparse(text).hostname in {"javtiful.com", "www.javtiful.com"}:
        return await queue_single_url(message, text)
    await message.reply_text("Use the menu buttons or send a Javtiful video/channel URL.")


async def callback_handler(client, callback):
    uid = callback.from_user.id
    data = callback.data or ""
    if data == "userkey:setup":
        user_key_input_state.add(int(uid))
        await callback.answer()
        return await callback.message.reply_text(
            "🔐 Send your FileNext API key in your next message. I'll validate and save it, "
            "then automatically delete the message containing your key. Send CANCEL to stop.",
            parse_mode=ParseMode.HTML,
        )
    # Per-user screenshot preferences are available to every bot user.
    if data.startswith("search:"):
        return await search_callback(client, callback, uid, data)
    if data.startswith("samples:set:"):
        choice = data.rsplit(":", 1)[-1].lower()
        if choice not in {"on", "off"}:
            return await callback.answer("Invalid screenshot setting.", show_alert=True)
        await asyncio.to_thread(
            queue.set_setting, f"user_samples:{uid}", "true" if choice == "on" else "false"
        )
        await asyncio.to_thread(queue.flush_snapshot)
        await callback.answer(
            "Sample screenshots enabled." if choice == "on" else "Sample screenshots disabled."
        )
        return await render_samples_settings(callback.message, uid, edit=True)
    if data == "userchannel:connect":
        await callback.answer()
        return await begin_user_channel_setup(callback.message, uid, edit=True)
    if data == "userchannel:cancel":
        channel_setup_state.discard(uid)
        await callback.answer("Channel setup cancelled.")
        return await render_user_channel_settings(client, callback.message, uid, edit=True)
    if data == "userchannel:disconnect":
        channel_setup_state.discard(uid)
        from tmjdlc.filenext import clear_user_channel
        await asyncio.to_thread(clear_user_channel, queue, uid)
        await asyncio.to_thread(queue.flush_snapshot)
        await callback.answer("Channel disconnected.")
        return await render_user_channel_settings(client, callback.message, uid, edit=True)
    if data == "userchannel:close":
        await callback.answer()
        return await callback.message.edit_reply_markup(reply_markup=None)
    if uid not in ADMINS:
        return await callback.answer("Not authorized.", show_alert=True)
    if data.startswith("progress:cancel:"):
        try:
            job_id = int(data.rsplit(":", 1)[-1])
        except ValueError:
            return await callback.answer("Invalid job ID.", show_alert=True)
        result = await asyncio.to_thread(queue.request_cancel, job_id)
        if result is None:
            return await callback.answer("This task is no longer cancellable.", show_alert=True)
        await callback.answer(
            "🛑 Task cancelled." if result == "cancelled"
            else "🛑 Cancellation requested."
        )
        try:
            await callback.message.edit_text(
                "🛑 <b>DOWNLOAD CANCELLED</b>\n\n"
                "The task has been stopped or is stopping at its next safe checkpoint.",
                parse_mode=ParseMode.HTML,
                reply_markup=None,
                disable_web_page_preview=True,
            )
        except Exception as exc:
            log.warning("Could not update cancelled task notification | job_id=%s: %s",
                        job_id, exc)
        return
    global parallel
    if data.startswith("settings:section:"):
        section = data.rsplit(":", 1)[-1]
        if section not in {"home", "workers", "storage", "destination", "queue"}:
            return await callback.answer("Unknown settings section.", show_alert=True)
        await callback.answer()
        return await settings_cmd(
            client, callback.message, check_access=False, edit=True, section=section
        )
    if data == "settings:key:add":
        filenext_key_input_state.add(uid)
        await callback.answer("Send your FileNext API key in chat.")
        return await callback.message.reply_text(
            "🔐 Send your FileNext API key in your next message. "
            "I'll delete that message after saving it. Send CANCEL to stop."
        )
    if data == "settings:key:list":
        await callback.answer()
        return await keys_cmd(client, callback.message)
    if data.startswith("settings:diskreserve:"):
        try:
            value = float(data.rsplit(":", 1)[-1])
        except ValueError:
            return await callback.answer("Invalid storage reserve.", show_alert=True)
        if value not in {0.5, 1.0, 1.5, 2.0}:
            return await callback.answer("Choose 0.5, 1, 1.5, or 2 GiB.", show_alert=True)
        await asyncio.to_thread(queue.set_setting, "min_free_disk_gb", str(value))
        await asyncio.to_thread(queue.flush_snapshot)
        parallel = detect_global_task_limit()
        async with condition:
            condition.notify_all()
        await callback.answer(f"Protected free space set to {value:.1f} GiB.")
        return await settings_cmd(
            client, callback.message, check_access=False, edit=True, section="storage"
        )
    if data.startswith("settings:uploads:"):
        return await callback.answer("Uploads now follow the global task limit.", show_alert=True)
    if data == "settings:background_download:toggle":
        current = str(await asyncio.to_thread(
            queue.get_setting, "background_download", "true"
        )).lower() in {"1", "true", "yes", "on"}
        enabled = not current
        await asyncio.to_thread(
            queue.set_setting, "background_download", "true" if enabled else "false"
        )
        await asyncio.to_thread(queue.flush_snapshot)
        await callback.answer(
            "Background downloads enabled. Uploads can be kept supplied."
            if enabled else "Background downloads paused while upload slots are busy."
        )
        return await settings_cmd(client, callback.message, check_access=False, edit=True, section="workers")
    if data.startswith("settings:backlog:"):
        value = int(data.rsplit(":", 1)[-1])
        if value not in {0, 1, 2}:
            return await callback.answer("Choose a backlog of 0, 1, or 2 per worker.", show_alert=True)
        await asyncio.to_thread(queue.set_setting, "upload_backlog_per_worker", str(value))
        await asyncio.to_thread(queue.flush_snapshot)
        await callback.answer(f"Upload backlog set to {value} per worker.")
        return await settings_cmd(client, callback.message, check_access=False, edit=True, section="workers")
    if data.startswith("settings:workers:"):
        direction = data.rsplit(":", 1)[-1]
        configured = configured_global_task_limit()
        if direction == "up":
            configured = min(MAX_WORKERS, configured + 1)
        elif direction == "down":
            configured = max(1, configured - 1)
        await asyncio.to_thread(queue.set_setting, "global_task_limit", str(configured))
        await asyncio.to_thread(queue.flush_snapshot)
        parallel = detect_global_task_limit()
        async with condition:
            condition.notify_all()
        await callback.answer(f"Saved {configured} workers per pool.")
        return await settings_cmd(client, callback.message, check_access=False, edit=True, section="workers")
    if data == "queue:cancel_queued":
        count = await asyncio.to_thread(queue.cancel_queued)
        await callback.answer(f"Cancelled {count} queued jobs.", show_alert=True)
        return await render_queue(callback.message, edit=True)
    if data == "queue:cancel_all:ask":
        counts = await asyncio.to_thread(queue.counts)
        await callback.answer()
        return await callback.message.edit_text(
            "🚨 <b>Cancel ALL unfinished tasks?</b>\n"
            f"Queued: <b>{counts.get('queued', 0)}</b>\n"
            f"Downloading: <b>{counts.get('downloading', 0)}</b>\n"
            f"Uploading: <b>{counts.get('uploading', 0)}</b>\n\n"
            "This affects every batch and individual job. Active transfers will stop at their next safe checkpoint. "
            "Completed jobs will not be changed.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🚨 Yes, cancel ALL", callback_data="queue:cancel_all:confirm"),
                 InlineKeyboardButton("↩️ Go back", callback_data="home:queue")]
            ]),
            parse_mode=ParseMode.HTML,
        )
    if data == "queue:cancel_all:confirm":
        result = await asyncio.to_thread(queue.cancel_all)
        await callback.answer("All unfinished tasks cancellation requested.", show_alert=True)
        return await callback.message.edit_text(
            "🛑 <b>Cancel all requested</b>\n"
            f"Queued cancelled: <b>{result['cancelled']}</b>\n"
            f"Active tasks stopping: <b>{result['stopping']}</b>\n"
            "Completed tasks were left untouched.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("📋 Open queue", callback_data="home:queue"),
                 InlineKeyboardButton("🏠 Home", callback_data="home:show")]
            ]),
            parse_mode=ParseMode.HTML,
        )
    if data == "queue:clear:ask":
        await callback.answer()
        return await callback.message.edit_text(
            "🗑 <b>Clear finished queue history?</b>\n"
            "This removes completed jobs not linked to the media catalogue, plus all failed and cancelled jobs. "
            "Queued and active jobs are not deleted.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🗑 Yes, clear history", callback_data="queue:clear:confirm"),
                 InlineKeyboardButton("No, go back", callback_data="home:queue")]]),
            parse_mode=ParseMode.HTML)
    if data == "queue:clear:confirm":
        count = await asyncio.to_thread(queue.clear_completed_history)
        await callback.answer(f"Deleted {count} finished queue records.", show_alert=True)
        return await render_queue(callback.message, edit=True)
    if data.startswith("queue:page:"):
        offset = int(data.rsplit(":", 1)[-1])
        await callback.answer()
        return await render_queue(callback.message, offset=offset, edit=True)
    if data.startswith("job:view:"):
        job_id = int(data.rsplit(":", 1)[-1])
        job = await asyncio.to_thread(queue.get, job_id)
        if not job:
            return await callback.answer("Job not found.", show_alert=True)
        status = str(job.get("status") or "unknown")
        video_id = html.escape(str(job.get("video_id") or "unknown"))
        post_url = html.escape(str(job.get("post_url") or ""))
        stage = html.escape(str(job.get("current_stage") or "—"))
        error = html.escape(str(job.get("last_error") or "—"))[:900]
        progress = int(job.get("progress_percent") or 0)
        attempts = f"{job.get('attempts', 0)}/{job.get('max_attempts', 0)}"
        created = html.escape(str(job.get("created_at") or "—"))
        updated = html.escape(str(job.get("updated_at") or "—"))
        body = (
            f"🧾 <b>Job #{job_id}</b>\n\n"
            f"🎬 Video: <code>{video_id}</code>\n"
            f"📌 Status: <b>{html.escape(status.upper())}</b>\n"
            f"⚙️ Stage: <b>{stage}</b>\n"
            f"📊 Progress: <b>{progress}%</b>\n"
            f"🔁 Attempts: <b>{attempts}</b>\n"
            f"🕒 Created: <code>{created}</code>\n"
            f"🔄 Updated: <code>{updated}</code>\n"
            f"🔗 Source: {post_url or '—'}\n"
            f"⚠️ Last error: <code>{error}</code>"
        )[:3900]
        rows = []
        if status in {"queued", "downloading", "ready", "uploading"}:
            rows.append([InlineKeyboardButton("✖ Cancel this task", callback_data=f"job:cancel:ask:{job_id}")])
        elif status == "failed":
            rows.append([InlineKeyboardButton("🔁 Retry job", callback_data=f"job:retry:{job_id}")])
        rows.append([InlineKeyboardButton("📋 Back to queue", callback_data="home:queue"),
                     InlineKeyboardButton("🏠 Home", callback_data="home:show")])
        await callback.answer()
        return await callback.message.edit_text(
            body, reply_markup=InlineKeyboardMarkup(rows), parse_mode=ParseMode.HTML
        )
    if data.startswith("job:cancel:ask:"):
        job_id = int(data.rsplit(":", 1)[-1])
        job = await asyncio.to_thread(queue.get, job_id)
        if not job or job.get("status") not in {"queued", "downloading", "ready", "uploading"}:
            return await callback.answer("This task is no longer cancellable.", show_alert=True)
        await callback.answer()
        return await callback.message.edit_text(
            f"✖ <b>Cancel task #{job_id}?</b>\n"
            f"Video ID: <code>{html.escape(str(job.get('video_id') or 'unknown'))}</code>\n"
            f"Current status: <b>{html.escape(str(job.get('status') or '').upper())}</b>\n\n"
            "Only this task will be cancelled. Other queue items will continue.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("✖ Yes, cancel this task", callback_data=f"job:cancel:confirm:{job_id}")],
                [InlineKeyboardButton("↩ Back to queue", callback_data="home:queue")],
            ]),
            parse_mode=ParseMode.HTML,
        )
    if data.startswith("job:cancel:confirm:"):
        job_id = int(data.rsplit(":", 1)[-1])
        result = await asyncio.to_thread(queue.request_cancel, job_id)
        await callback.answer("Task cancellation requested." if result else "Task is no longer cancellable.")
        return await render_queue(callback.message, edit=True)
    if data.startswith("job:retry:"):
        job_id = int(data.rsplit(":", 1)[-1])
        old = await asyncio.to_thread(queue.get, job_id)
        if not old or old["status"] != "failed":
            return await callback.answer("Only failed jobs can be retried.", show_alert=True)
        status = await callback.message.reply_text("🔁 Requeueing failed job…")
        job, created = await asyncio.to_thread(
            queue.enqueue, old["video_id"], old["post_url"], 720,
            requested_by=uid, status_chat_id=status.chat.id, status_message_id=status.message_id)
        await callback.answer("Retry queued." if created else "Job already queued.")
        await status.edit_text(f"🔁 Job #{job['id']} · {html.escape(str(job['status']))}")
        return await render_queue(callback.message, edit=True)
    if data.startswith("batch:cancel:"):
        batch_id = data.rsplit(":", 1)[-1]
        result = await asyncio.to_thread(queue.cancel_batch, batch_id)
        await callback.answer("Batch cancellation processed.")
        return await callback.message.edit_text(
            f"🛑 <b>Batch cancellation requested</b> · <code>{batch_id}</code>\n"
            f"Queued jobs cancelled: <b>{result['cancelled']}</b>\n"
            f"Active jobs stopping: <b>{result['stopping']}</b>\n"
            "Other batches and individual jobs were not changed.",
            parse_mode=ParseMode.HTML,
        )
    # Dashboard callbacks must be handled before the batch-session guard below.
    # Otherwise ordinary Home buttons are incorrectly reported as expired batches.
    if data == "home:show":
        await callback.answer()
        return await render_dashboard(callback.message, edit=True)
    if data == "home:download":
        download_state.add(uid)
        await callback.answer("Send a Javtiful video URL.")
        return await callback.message.edit_text(
            "⬇️ <b>Download Video</b>\n\nSend a Javtiful video URL. Send /cancel to stop.",
            parse_mode=ParseMode.HTML,
        )
    if data == "home:batch":
        channel_state[uid] = {"awaiting": "channel_url"}
        await callback.answer("Send a Javtiful channel URL.")
        return await callback.message.edit_text(
            "📚 <b>Batch Download</b>\n\nSend a Javtiful channel page URL. I'll inspect it and show the page-selection options.\n"
            "Example: https://javtiful.com/channel/CHANNEL",
            parse_mode=ParseMode.HTML,
        )
    if data == "home:queue":
        await callback.answer()
        return await render_queue(callback.message, edit=True)
    if data == "home:settings":
        await callback.answer()
        return await settings_cmd(client, callback.message, check_access=False, edit=True)
    if data == "home:destination":
        await callback.answer()
        return await destination_cmd(client, callback.message, edit=True)
    if data == "home:storage":
        usage = shutil.disk_usage(WORK)
        await callback.answer()
        return await callback.message.edit_text(
            f"💽 <b>TMJDLC Storage</b>\nTotal: {usage.total / 1024**3:.1f} GiB\n"
            f"Used: {usage.used / 1024**3:.1f} GiB\nFree: {usage.free / 1024**3:.1f} GiB\n"
            f"New downloads pause at the protected reserve of {get_min_free_disk_gb():.1f} GiB.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="home:show")]]),
            parse_mode=ParseMode.HTML,
        )
    if data == "home:processes":
        await callback.answer()
        return await render_processes(callback.message, edit=True)
    if data == "home:worker":
        counts = await asyncio.to_thread(queue.counts)
        await callback.answer()
        return await callback.message.edit_text(
            f"🖥 <b>Worker Status</b>\nDownload workers: {counts.get('downloading', 0)}/{parallel}\n"
            f"FileNext uploads: {counts.get('uploading', 0)}/{parallel}\n"
            f"Queue polling: {POLL_SECONDS}s\nFree disk: {shutil.disk_usage(WORK).free / 1024**3:.1f} GiB",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🏠 Home", callback_data="home:show")]]),
            parse_mode=ParseMode.HTML,
        )
    state = channel_state.get(uid)
    if data == "channel:cancel":
        channel_state.pop(uid, None)
        await callback.answer("Batch cancelled.")
        return await callback.message.edit_text("🛑 Channel batch cancelled.")
    if not state:
        await callback.answer("Session expired. Send the channel URL again.", show_alert=True)
        return await callback.message.edit_text("Batch session expired. Send /batch CHANNEL_URL again.")
    if data == "channel:custom_pages":
        state["awaiting"] = "custom_pages"
        await callback.answer("Send page numbers in chat.")
        return await callback.message.reply_text(
            f"Send page numbers for {state['info'].name}. Example: 1-5,8\n"
            f"Valid range: 1-{state['info'].total_pages}. Send CANCEL to stop."
        )
    if data.startswith("channel:select:"):
        value = data.removeprefix("channel:select:")
        if value in {"first", "all"}:
            state["selection"] = value
            state.pop("pages", None)
        elif value in {"latest_pages:5", "latest_pages:10"}:
            state["selection"] = value
            state.pop("pages", None)
        else:
            return await callback.answer("Unknown page selection.", show_alert=True)
        await callback.answer("Pages updated.")
        return await show_batch_menu(callback.message, uid)
    if data == "channel:next":
        state["awaiting"] = "total_videos"
        pages = selected_batch_pages(state)
        await callback.answer("Page selection saved.")
        return await callback.message.edit_text(
            "🎬 <b>PHASE 2/2 · TOTAL VIDEOS</b>\n\n"
            "How many videos should I collect from the selected pages?\n"
            f"Selected pages: <b>{len(pages)}</b>\n"
            f"Available videos on channel: <b>{state['info'].total_videos}</b>\n\n"
            "Send a number (e.g. <code>50</code>) or <code>ALL</code> for every video found.\n"
            "Send CANCEL to stop.",
            parse_mode=ParseMode.HTML,
        )
    if data == "channel:toggle:skip":
        state["skip_existing"] = not state.get("skip_existing", True)
        await callback.answer("Duplicate handling updated.")
        return await show_batch_menu(callback.message, uid)
    if data == "channel:review":
        if "total_videos" not in state:
            return await callback.answer("Choose the total video count first.", show_alert=True)
        await callback.answer("Starting batch collection…")
        return await queue_channel_batch(callback.message, uid)
    if data == "channel:back_pages":
        state.pop("total_videos", None)
        await callback.answer("Returning to page selection.")
        return await show_batch_menu(callback.message, uid)
    await callback.answer("Unknown batch action.", show_alert=True)


async def search_cmd(client, message):
    if not message.from_user:
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return await message.reply_text(
            "🔎 <b>Search the Javtiful catalogue</b>\n\n"
            "Send a title or video code after the command.\n"
            "<code>/search PPPE-465</code>\n\n"
            "Use the buttons on a result to browse or start its FileNext upload.",
            parse_mode=ParseMode.HTML,
        )
    query = parts[1].strip()[:120]
    status = await message.reply_text(f"🔎 Searching Javtiful for <b>{html.escape(query)}</b>…", parse_mode=ParseMode.HTML)
    try:
        from tmjdlc.providers.javtiful.search import JavtifulSearchScraper
        results, has_next = await asyncio.to_thread(JavtifulSearchScraper().search, query, 1)
        await render_search_page(client, status, int(message.from_user.id), query, 1, results, has_next)
    except Exception as exc:
        log.warning("Javtiful search failed | query=%s | %s", query, exc)
        await status.edit_text(
            "⚠️ <b>Search couldn't be completed.</b>\n\n"
            "The catalogue may be temporarily unavailable. Please try again shortly.",
            parse_mode=ParseMode.HTML,
            reply_markup=None,
        )


search_sessions: dict[int, dict] = {}


def _search_result_keyboard(uid: int, can_previous: bool, can_next: bool):
    rows = [[InlineKeyboardButton("⬇️ Download", callback_data=f"search:download:{uid}")]]
    navigation = []
    if can_previous:
        navigation.append(InlineKeyboardButton("◀️ Previous", callback_data=f"search:move:{uid}:prev"))
    if can_next:
        navigation.append(InlineKeyboardButton("Next ▶️", callback_data=f"search:move:{uid}:next"))
    if navigation:
        rows.append(navigation)
    return InlineKeyboardMarkup(rows)


async def render_search_result(client, message, uid: int):
    """Render exactly one search result in one replaceable Telegram message."""
    session = search_sessions.get(uid) or {}
    results = session.get("results") or []
    index = int(session.get("index", 0))
    if not results or not 0 <= index < len(results):
        return
    item = results[index]
    title = html.escape(str(item.get("title") or "Untitled result"))
    video_code = html.escape(str(item.get("video_id") or "—"))
    caption = (
        "🔎 <b>JAVTIFUL SEARCH RESULT</b>\n"
        "<code>━━━━━━━━━━━━━━━━━━━━</code>\n"
        f"🎬 <b>{title}</b>\n"
        f"🆔 Video ID: <code>{video_code}</code>\n"
        f"📄 Result <b>{index + 1}</b> of <b>{len(results)}</b>\n\n"
        "<i>Tap Download to add this video to your FileNext queue.</i>"
    )
    keyboard = _search_result_keyboard(
        uid, index > 0 or int(session.get("page", 1)) > 1,
        index + 1 < len(results) or bool(session.get("has_next")),
    )
    image_bytes = None
    if item.get("thumbnail"):
        try:
            from tmjdlc.providers.javtiful.search import (
                fetch_thumbnail_bytes, normalize_thumbnail_bytes,
            )
            downloaded = await asyncio.to_thread(fetch_thumbnail_bytes, item["thumbnail"])
            image_bytes = await asyncio.to_thread(normalize_thumbnail_bytes, downloaded)
        except Exception as exc:
            log.info("Could not fetch/normalize Javtiful search thumbnail; using text card: %s", exc)
            image_bytes = None

    is_photo = bool(getattr(message, "photo", None))
    try:
        if image_bytes is not None:
            filename = f"javtiful-{item.get('video_id', index)}.jpg"
            if is_photo:
                media_photo = BytesIO(image_bytes)
                media_photo.name = filename
                media = InputMediaPhoto(media=media_photo, caption=caption, parse_mode=ParseMode.HTML)
                await client.edit_message_media(
                    chat_id=message.chat.id, message_id=message.message_id,
                    media=media, reply_markup=keyboard,
                )
            else:
                send_photo = BytesIO(image_bytes)
                send_photo.name = filename
                sent = await client.send_photo(
                    chat_id=message.chat.id, photo=send_photo, caption=caption,
                    parse_mode=ParseMode.HTML, reply_markup=keyboard,
                )
                try:
                    await client.delete_message(chat_id=message.chat.id, message_id=message.message_id)
                except Exception:
                    pass
                session["message_id"] = sent.message_id
                return sent
        else:
            if is_photo:
                sent = await client.send_message(
                    chat_id=message.chat.id, text=caption,
                    parse_mode=ParseMode.HTML, reply_markup=keyboard,
                )
                try:
                    await client.delete_message(chat_id=message.chat.id, message_id=message.message_id)
                except Exception:
                    pass
                session["message_id"] = sent.message_id
                return sent
            await client.edit_message_text(
                chat_id=message.chat.id, message_id=message.message_id,
                text=caption, parse_mode=ParseMode.HTML, reply_markup=keyboard,
            )
        session["message_id"] = message.message_id
        return message
    except Exception as exc:
        log.warning("Could not render Javtiful search result | uid=%s | %s", uid, exc)
        raise


async def search_cmd(client, message):
    if not message.from_user:
        return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip():
        return await message.reply_text(
            "🔎 <b>Search the Javtiful catalogue</b>\n\n"
            "Send a title or video code after the command.\n"
            "<code>/search PPPE-465</code>\n\n"
            "Use the buttons on a result to browse or start its FileNext upload.",
            parse_mode=ParseMode.HTML,
        )
    query = parts[1].strip()[:120]
    status = await message.reply_text(
        f"🔎 Searching Javtiful for <b>{html.escape(query)}</b>…",
        parse_mode=ParseMode.HTML,
    )
    uid = int(message.from_user.id)
    try:
        from tmjdlc.providers.javtiful.search import JavtifulSearchScraper
        results, has_next = await asyncio.to_thread(JavtifulSearchScraper().search, query, 1)
        if not results:
            search_sessions[uid] = {"query": query, "page": 1, "results": [], "index": 0, "has_next": False}
            return await status.edit_text(
                f"🔎 No results found for <b>{html.escape(query)}</b>.",
                parse_mode=ParseMode.HTML, reply_markup=None,
            )
        search_sessions[uid] = {
            "query": query, "page": 1, "results": results,
            "index": 0, "has_next": has_next, "message_id": status.message_id,
        }
        await render_search_result(client, status, uid)
    except Exception as exc:
        log.warning("Javtiful search failed | query=%s | %s", query, exc)
        await status.edit_text(
            "⚠️ <b>Search couldn't be completed.</b>\n\n"
            "The catalogue may be temporarily unavailable. Please try again shortly.",
            parse_mode=ParseMode.HTML,
            reply_markup=None,
        )


async def search_callback(client, callback, uid: int, data: str):
    parts = data.split(":")
    if len(parts) < 3:
        return await callback.answer("Invalid search action.", show_alert=True)
    if int(parts[2]) != uid:
        return await callback.answer("This search belongs to another user.", show_alert=True)
    session = search_sessions.get(uid) or {}
    if parts[1] == "download":
        if len(parts) != 3 or not session.get("results"):
            return await callback.answer("This search has expired. Run /search again.", show_alert=True)
        index = int(session.get("index", 0))
        if not 0 <= index < len(session["results"]):
            return await callback.answer("This result has expired. Run /search again.", show_alert=True)
        url = session["results"][index]["url"]
        await callback.answer("Starting FileNext download…")
        return await queue_single_url(callback.message, url, requested_by=uid, actor=callback.from_user)
    if parts[1] == "move":
        if len(parts) != 4 or parts[3] not in {"next", "prev"} or not session.get("query"):
            return await callback.answer("Search expired. Run /search again.", show_alert=True)
        direction = parts[3]
        page = int(session.get("page", 1))
        index = int(session.get("index", 0))
        results = session.get("results") or []
        if direction == "next":
            if index + 1 < len(results):
                session["index"] = index + 1
            elif session.get("has_next"):
                try:
                    from tmjdlc.providers.javtiful.search import JavtifulSearchScraper
                    new_page = page + 1
                    new_results, has_next = await asyncio.to_thread(
                        JavtifulSearchScraper().search, session["query"], new_page
                    )
                    if not new_results:
                        session["has_next"] = False
                        return await callback.answer("No more results.", show_alert=True)
                    session.update({"page": new_page, "results": new_results, "index": 0, "has_next": has_next})
                except Exception as exc:
                    log.warning("Could not load next Javtiful search page: %s", exc)
                    return await callback.answer("Could not load more results. Try again.", show_alert=True)
            else:
                return await callback.answer("No more results.", show_alert=True)
        else:
            if index > 0:
                session["index"] = index - 1
            elif page > 1:
                try:
                    from tmjdlc.providers.javtiful.search import JavtifulSearchScraper
                    previous_page = page - 1
                    previous_results, _ = await asyncio.to_thread(
                        JavtifulSearchScraper().search, session["query"], previous_page
                    )
                    if not previous_results:
                        return await callback.answer("Previous results are unavailable.", show_alert=True)
                    session.update({
                        "page": previous_page, "results": previous_results,
                        "index": len(previous_results) - 1, "has_next": True,
                    })
                except Exception as exc:
                    log.warning("Could not load previous Javtiful search page: %s", exc)
                    return await callback.answer("Could not load previous results. Try again.", show_alert=True)
            else:
                return await callback.answer("This is the first result.", show_alert=True)
        await callback.answer()
        return await render_search_result(client, callback.message, uid)
    return await callback.answer("Unknown search action.", show_alert=True)


async def dl_cmd(client, message):
    if await deny(message): return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2:
        return await message.reply_text("Usage: /dl https://javtiful.com/video/ID/slug")
    url = parts[1].strip()
    match = VIDEO_ID.search(url)
    if not match or urlparse(url).hostname not in {"javtiful.com", "www.javtiful.com"}:
        return await message.reply_text("Expected a Javtiful video URL.")
    status = await message.reply_text("Adding to durable queue…")
    job, created = await asyncio.to_thread(
        queue.enqueue, match.group(1), url, 720,
        requested_by=message.from_user.id, status_chat_id=status.chat.id,
        status_message_id=status.message_id,
    )
    await status.edit_text(f"{'🕒 Queued' if created else '⏭ Already exists'} {match.group(1)} (job #{job['id']}, {job['status']}).")


async def cancel_cmd(client, message):
    if await deny(message): return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        return await message.reply_text("Usage: /cancel JOB_ID")
    result = await asyncio.to_thread(queue.request_cancel, int(parts[1].strip()))
    if result == "cancelled":
        return await message.reply_text("🛑 Job cancelled.")
    if result in {"downloading", "uploading"}:
        return await message.reply_text("🛑 Cancellation requested. The worker will stop at its next safe checkpoint.")
    await message.reply_text("Job not found or already completed.")


async def retry_cmd(client, message):
    if await deny(message): return
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or not parts[1].strip().isdigit():
        return await message.reply_text("Usage: /retry JOB_ID")
    old = await asyncio.to_thread(queue.get, int(parts[1].strip()))
    if not old or old["status"] != "failed":
        return await message.reply_text("Only failed jobs can be retried.")
    status = await message.reply_text("Requeueing…")
    job, _ = await asyncio.to_thread(
        queue.enqueue, old["video_id"], old["post_url"], old["quality"],
        requested_by=message.from_user.id, status_chat_id=status.chat.id,
        status_message_id=status.message_id,
    )
    await status.edit_text(f"🕒 Requeued {old['video_id']} (job #{job['id']}).")


async def log_update(client, message):
    user = message.from_user
    log.info("Telegram update received | user_id=%s | chat_id=%s | text=%s | admin=%s",
             user.id if user else None,
             message.chat.id if message.chat else None,
             ("[redacted]" if ((message.text or "").startswith("/addkey ")
                               or (message.text or "").startswith("/setkey")
                               or (user and user.id in filenext_key_input_state)
                               or (user and user.id in user_key_input_state))
              else (message.text or "")[:120]),
             bool(user and user.id in ADMINS))
    # A user's first private interaction is treated as their join event.
    if user and message.chat and str(getattr(message.chat, "type", "")) == "private":
        seen_key = f"activity_seen_user:{int(user.id)}"
        try:
            seen = await asyncio.to_thread(queue.get_setting, seen_key, "")
            if not seen:
                await asyncio.to_thread(queue.set_setting, seen_key, "true")
                await asyncio.to_thread(queue.flush_snapshot)
                await post_activity_log(
                    "🆕 <b>NEW USER JOINED</b>\n"
                    f"👤 User: {activity_user_label(user.id, user)}\n"
                    f"🆔 User ID: <code>{int(user.id)}</code>"
                )
        except Exception:
            log.exception("Could not record first interaction for user_id=%s", user.id)


async def addkey_cmd(client, message):
    if not message.from_user or message.from_user.id not in ADMINS:
        return await message.reply_text("⛔ Admin only.")
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        filenext_key_input_state.add(message.from_user.id)
        return await message.reply_text(
            "🔐 Send your FileNext API key in your next message. "
            "I'll delete that message after saving it. Send CANCEL to stop."
        )
    from tmjdlc.filenext import add_api_key
    try:
        count = await asyncio.to_thread(add_api_key, queue, parts[1].strip())
    except ValueError as exc:
        return await message.reply_text(html.escape(str(exc)))
    try:
        await message.delete()
    except Exception:
        pass
    await asyncio.to_thread(queue.flush_snapshot)
    await send_telegram_message(message.chat.id, f"✅ FileNext key saved in SQLite. Configured keys: <b>{count}</b>.", parse_mode=ParseMode.HTML)


async def keys_cmd(client, message):
    if not message.from_user or message.from_user.id not in ADMINS:
        return await message.reply_text("⛔ Admin only.")
    from tmjdlc.filenext import list_api_keys
    keys = await asyncio.to_thread(list_api_keys, queue)
    if not keys:
        return await message.reply_text("No FileNext API keys configured. Add one with /addkey.")
    lines = ["🔑 <b>FileNext API keys</b>"]
    lines.extend(f"{index}. <code>••••{html.escape(key[-4:])}</code>" for index, key in enumerate(keys, 1))
    lines.append("\nRemove a key with /delkey SLOT.")
    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def delkey_cmd(client, message):
    if not message.from_user or message.from_user.id not in ADMINS:
        return await message.reply_text("⛔ Admin only.")
    from tmjdlc.filenext import remove_api_key
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2 or not parts[1].strip().isdigit():
        return await message.reply_text("Usage: /delkey SLOT (example: /delkey 1)")
    removed = await asyncio.to_thread(remove_api_key, queue, int(parts[1].strip()))
    await message.reply_text("✅ FileNext key removed." if removed else "No key exists in that slot.")


async def register_telegram_commands(client):
    """Publish the supported bot commands in Telegram's Menu button."""
    commands = [
        BotCommand("start", "Open the bot dashboard"),
        BotCommand("help", "Show commands and setup help"),
        BotCommand("search", "Search Javtiful videos by keyword"),
        BotCommand("setkey", "Connect your personal FileNext API key"),
        BotCommand("setchannel", "Connect or disconnect your channel"),
        BotCommand("samples", "Set sample screenshots with buttons"),
    ]
    await client.set_my_commands(commands)
    log.info("Telegram command menu registered | commands=%s", len(commands))


async def _telegram_backup_loop(bot):
    while True:
        try:
            await backup_to_telegram(bot, queue.db_path, BACKUP_CHAT_ID)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Automatic Telegram SQLite backup failed; will retry next interval.")
        await asyncio.sleep(BACKUP_INTERVAL_SECONDS)


async def on_start(application):
    global backup_task
    client = application.bot
    app.bot = client
    await register_telegram_commands(client)
    # Restore before queue initialization and before any worker starts.
    try:
        restored = await restore_from_telegram(client, queue.db_path, BACKUP_CHAT_ID)
        if restored:
            log.info("Telegram backup restore completed before queue startup.")
    except Exception:
        log.exception("Telegram SQLite restore failed; preserving local database and continuing.")
        if not queue.db_path.exists() or queue.db_path.stat().st_size == 0:
            raise
    await asyncio.to_thread(queue.initialize)
    if not await asyncio.to_thread(queue.get_setting, "min_free_disk_gb", ""):
        await asyncio.to_thread(queue.set_setting, "min_free_disk_gb", str(MIN_FREE_DISK_GB))
        await asyncio.to_thread(queue.flush_snapshot)
    if not await asyncio.to_thread(queue.get_setting, "global_task_limit", ""):
        legacy_limit = await asyncio.to_thread(queue.get_setting, "download_concurrency", str(DEFAULT_WORKER_LIMIT))
        try:
            migrated_limit = max(1, min(MAX_WORKERS, int(legacy_limit or DEFAULT_WORKER_LIMIT)))
        except (TypeError, ValueError, OverflowError):
            migrated_limit = DEFAULT_WORKER_LIMIT
        await asyncio.to_thread(queue.set_setting, "global_task_limit", str(migrated_limit))
        await asyncio.to_thread(queue.flush_snapshot)
    if not await asyncio.to_thread(queue.get_setting, "upload_backlog_per_worker", ""):
        await asyncio.to_thread(queue.set_setting, "upload_backlog_per_worker", str(MAX_PENDING_UPLOADS))
    if not await asyncio.to_thread(queue.get_setting, "background_download", ""):
        await asyncio.to_thread(queue.set_setting, "background_download", "true")
    global parallel
    parallel = detect_global_task_limit()
    progress_notifications_enabled = True
    orphaned = await asyncio.to_thread(queue.recover_orphaned_jobs, 90)
    recovered = await asyncio.to_thread(queue.recover_expired)
    log.info(
        "Local SQLite queue ready; orphaned active jobs=%s | expired jobs=%s",
        orphaned, recovered,
    )
    global workers, resource_monitor_task
    resource_monitor_task = asyncio.create_task(
        resource_monitor_loop(), name="tmjdlc-resource-monitor"
    )
    workers = [
        *[
            asyncio.create_task(download_worker_loop(slot), name=f"tmjdlc-download-worker-{slot}")
            for slot in range(1, MAX_WORKERS + 1)
        ],
        *[
            asyncio.create_task(upload_worker_loop(slot), name=f"tmjdlc-upload-worker-{slot}")
            for slot in range(1, MAX_UPLOAD_WORKERS + 1)
        ],
    ]
    me = await client.get_me()
    log.info("Telegram Bot API started | bot_id=%s | username=@%s | admins=%s",
             me.id, me.username, sorted(ADMINS))
    backup_task = asyncio.create_task(
        _telegram_backup_loop(client), name="tmjdlc-telegram-sqlite-backup"
    )


async def on_stop(application):
    global backup_task, resource_monitor_task
    bot = getattr(application, "bot", application)
    if backup_task:
        backup_task.cancel()
        await asyncio.gather(backup_task, return_exceptions=True)
        backup_task = None
    if resource_monitor_task:
        resource_monitor_task.cancel()
        await asyncio.gather(resource_monitor_task, return_exceptions=True)
        resource_monitor_task = None
    for task in workers:
        task.cancel()
    if workers:
        await asyncio.gather(*workers, return_exceptions=True)
    await asyncio.to_thread(queue.flush_snapshot)
    try:
        await backup_to_telegram(bot, queue.db_path, BACKUP_CHAT_ID)
    except Exception:
        log.exception("Final Telegram SQLite backup failed during shutdown.")
    log.info("TMJDLC workers stopped.")



async def _dispatch_message(handler, update, context):
    message = update.effective_message
    if message:
        await _wait_for_telegram_cooldown()
        await handler(context.bot, message)


async def _dispatch_callback(update, context):
    if update.callback_query:
        await _wait_for_telegram_cooldown()
        await callback_handler(context.bot, update.callback_query)


async def telegram_application_error_handler(update, context):
    """Keep transient Bot API polling failures visible without noisy tracebacks."""
    error = context.error
    if isinstance(error, RetryAfter):
        _defer_telegram_notifications(error, "API")
        return
    if isinstance(error, NetworkError):
        log.warning(
            "Telegram polling/network interruption; polling will retry automatically: %s",
            error,
        )
        return
    if error is None:
        log.error("Telegram application reported an unknown error.")
        return
    log.error(
        "Unhandled Telegram application error | update_id=%s",
        getattr(update, "update_id", None),
        exc_info=(type(error), error, error.__traceback__),
    )


application = (
    ApplicationBuilder()
    .token(TOKEN)
    .defaults(Defaults(parse_mode=ParseMode.HTML))
    .get_updates_connect_timeout(15)
    .get_updates_read_timeout(30)
    .get_updates_write_timeout(20)
    .get_updates_pool_timeout(10)
    .post_init(on_start)
    .post_stop(on_stop)
    .build()
)
application.add_error_handler(telegram_application_error_handler)
app.bot = application.bot

# Log updates first, then route commands and private text through Bot API polling.
application.add_handler(MessageHandler(filters.ALL, lambda update, context: _dispatch_message(log_update, update, context)), group=-1)
command_routes = [
    ("start", start_cmd), ("help", help_cmd), ("panel", panel_cmd),
    ("storage", storage_cmd), ("system", system_cmd), ("processes", processes_cmd),
    (["channels", "catalogue"], channels_cmd), ("commands", commands_cmd),
    ("batch", batch_cmd), ("settings", settings_cmd), ("queue", queue_cmd),
    ("addkey", addkey_cmd), ("keys", keys_cmd), ("delkey", delkey_cmd),
    ("dl", dl_cmd), ("search", search_cmd), ("cancel", cancel_cmd), ("retry", retry_cmd),
    ("setkey", setkey_cmd), ("setchannel", setchannel_cmd), ("setlogchannel", setlogchannel_cmd), ("samples", samples_cmd), ("earnings", earnings_cmd),
]
for command, handler in command_routes:
    application.add_handler(CommandHandler(
        command,
        lambda update, context, selected=handler: _dispatch_message(selected, update, context),
        filters=filters.ChatType.PRIVATE,
    ))
application.add_handler(CallbackQueryHandler(
    _dispatch_callback,
    pattern=r"^(search:|samples:set:|userchannel:|home:|settings:|queue:|job:|channel:|batch:cancel:|processes:|catalogue:|menu:|progress:cancel:)",
))
application.add_handler(MessageHandler(
    (filters.TEXT | filters.PHOTO | filters.VIDEO | filters.Document.ALL | filters.FORWARDED)
    & filters.ChatType.PRIVATE & ~filters.COMMAND,
    lambda update, context: _dispatch_message(text_handler, update, context),
))



def main():
    application.run_polling(
        allowed_updates=["message", "callback_query"],
        drop_pending_updates=False,
        timeout=20,
        bootstrap_retries=-1,
        close_loop=True,
    )


if __name__ == "__main__":
    main()