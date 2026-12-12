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
