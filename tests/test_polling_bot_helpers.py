from __future__ import annotations

import asyncio
import os
import tempfile

# polling_bot builds its Telegram application at import time; no network call is made.
os.environ.setdefault("TG_BOT_TOKEN", "123456:TEST_TOKEN")
os.environ.setdefault("TMJDLC_WORK_DIR", os.path.join(tempfile.gettempdir(), "tmjdlc-test-work"))

from tmjdlc import polling_bot


def test_progress_helpers_render_with_speed():
    assert polling_bot._fmt_bytes(1024) == "1.0 KiB"
    assert polling_bot._fmt_eta(65) == "1m 5s"
    assert polling_bot._fmt_speed(999999) == "976.6 KiB/s"
    assert polling_bot._progress_bar(50, 4) == "██░░"
    message = polling_bot._progress_text(
        "Download", "123", "Sample", 50, 512, 1024, 999999, 10, 1
    )
    assert "50%" in message
    assert "976.6 KiB/s" in message
    assert "Attempt" in message
    assert "\\n" not in message
    assert message.count("\n") >= 5


def test_completed_job_cleanup_removes_only_media_and_sidecars(tmp_path):
    media = tmp_path / "javtiful-123.mp4"
    part = tmp_path / "javtiful-123.mp4.part"
    ytdl = tmp_path / "javtiful-123.mp4.ytdl"
    unrelated = tmp_path / "keep.txt"
    for path in (media, part, ytdl, unrelated):
        path.write_bytes(b"x")

    cleaned = asyncio.run(polling_bot.cleanup_completed_job(media, "123"))

    assert cleaned is True
    assert not media.exists()
    assert not part.exists()
    assert not ytdl.exists()
    assert unrelated.exists()


def test_file_size_limit_is_exactly_two_gib():
    assert polling_bot.MAX_UPLOAD_FILE_BYTES == 2 * 1024 * 1024 * 1024


def test_completion_post_caption_format():
    title = "Sample JAV title"
    size = polling_bot._fmt_bytes(1024)
    link = "https://videonext.in/s/example"
    caption = (
        f"🎬 <b>{polling_bot.html.escape(title)}</b>\n"
        f"📦 Size: <b>{size}</b>\n\n"
        f"☁️ <a href=\"{polling_bot.html.escape(link, quote=True)}\">Open FileNext link</a>"
    )
    assert "Sample JAV title" in caption
    assert "1.0 KiB" in caption
    assert f'href="{link}"' in caption



def test_status_edit_retries_transient_telegram_network_error(monkeypatch):
    from telegram.error import NetworkError

    calls = []

    async def flaky_edit(*args, **kwargs):
        calls.append((args, kwargs))
        if len(calls) == 1:
            raise NetworkError("connection dropped")
        return "edited"

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(polling_bot, "_raw_app_edit_message_text", flaky_edit)
    monkeypatch.setattr(polling_bot, "_telegram_send_lock", asyncio.Lock())
    monkeypatch.setattr(polling_bot, "_telegram_send_blocked_until", 0.0)
    monkeypatch.setattr(polling_bot, "_telegram_send_last_at", 0.0)
    monkeypatch.setattr(polling_bot, "TELEGRAM_SEND_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(polling_bot.asyncio, "sleep", no_wait)

    result = asyncio.run(polling_bot.edit_telegram_message(123, 456, "progress"))

    assert result == "edited"
    assert len(calls) == 2


def test_status_edit_gives_up_without_raising_after_repeated_network_errors(monkeypatch):
    from telegram.error import NetworkError

    calls = []

    async def failing_edit(*args, **kwargs):
        calls.append((args, kwargs))
        raise NetworkError("connection dropped")

    async def no_wait(_seconds):
        return None

    monkeypatch.setattr(polling_bot, "_raw_app_edit_message_text", failing_edit)
    monkeypatch.setattr(polling_bot, "_telegram_send_lock", asyncio.Lock())
    monkeypatch.setattr(polling_bot, "_telegram_send_blocked_until", 0.0)
    monkeypatch.setattr(polling_bot, "_telegram_send_last_at", 0.0)
    monkeypatch.setattr(polling_bot, "TELEGRAM_SEND_INTERVAL_SECONDS", 0.0)
    monkeypatch.setattr(polling_bot.asyncio, "sleep", no_wait)

    result = asyncio.run(polling_bot.edit_telegram_message(123, 456, "progress"))

    assert result is None
    assert len(calls) == 3

def test_activity_user_label_escapes_names_and_includes_username():
    from types import SimpleNamespace

    label = polling_bot.activity_user_label(
        12345, SimpleNamespace(first_name="A&B", last_name="User", username="sample_user")
    )

    assert 'tg://user?id=12345' in label
    assert "A&amp;B User" in label
    assert "@sample_user" in label

def test_flood_wait_cooldown_adds_safety_buffer():
    from types import SimpleNamespace

    assert polling_bot._flood_wait_cooldown_seconds(
        SimpleNamespace(retry_after=40)
    ) == 100
    assert polling_bot._flood_wait_cooldown_seconds(
        SimpleNamespace(retry_after=120)
    ) == 180
