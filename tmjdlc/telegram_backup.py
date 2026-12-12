"""Telegram-channel backup and restore for the local SQLite database."""
from __future__ import annotations

import asyncio
import gzip
import io
import logging
import os
import shutil
import sqlite3
import tempfile
from pathlib import Path

log = logging.getLogger("tmjdlc.telegram_backup")

MAX_RESTORE_BYTES = 20 * 1024 * 1024  # Standard cloud Bot API getFile download limit.
BACKUP_PREFIX = "tmjdlc-sqlite-backup-"


def database_is_empty(path: str | Path) -> bool:
    db = Path(path)
    return not db.exists() or db.stat().st_size == 0


def create_backup_archive(database_path: str | Path, archive_path: str | Path) -> Path:
    """Create a transactionally consistent SQLite snapshot and gzip it."""
    source = Path(database_path)
    target = Path(archive_path)
    if not source.is_file() or source.stat().st_size == 0:
        raise RuntimeError(f"SQLite database does not exist or is empty: {source}")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tmjdlc-backup-") as temp_dir:
        snapshot = Path(temp_dir) / "snapshot.sqlite3"
        with sqlite3.connect(str(source), timeout=60) as live:
            with sqlite3.connect(str(snapshot)) as copy:
                live.backup(copy, pages=256, sleep=0.05)
                result = copy.execute("PRAGMA integrity_check").fetchone()
                if not result or result[0] != "ok":
                    raise RuntimeError(f"SQLite snapshot failed integrity check: {result}")
        with snapshot.open("rb") as raw, target.open("wb") as output:
            with gzip.GzipFile(filename="", mode="wb", fileobj=output, compresslevel=6, mtime=0) as zipped:
                shutil.copyfileobj(raw, zipped, length=1024 * 1024)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    if target.stat().st_size > MAX_RESTORE_BYTES:
        target.unlink(missing_ok=True)
        raise RuntimeError(
            "Compressed SQLite backup exceeds Telegram Bot API's 20 MB download limit. "
            "Reduce database size or use a local Bot API server."
        )
    return target


def restore_backup_archive(archive_path: str | Path, database_path: str | Path,
                           *, only_if_empty: bool = True) -> bool:
    """Validate a compressed snapshot and atomically install it."""
    target = Path(database_path)
    if only_if_empty and not database_is_empty(target):
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="tmjdlc-restore-", dir=str(target.parent)) as temp_dir:
        candidate = Path(temp_dir) / "restored.sqlite3"
        with gzip.open(archive_path, "rb") as source, candidate.open("wb") as output:
            shutil.copyfileobj(source, output, length=1024 * 1024)
        with sqlite3.connect(str(candidate)) as check:
            result = check.execute("PRAGMA integrity_check").fetchone()
            if not result or result[0] != "ok":
                raise RuntimeError(f"Telegram backup is not a valid SQLite database: {result}")
        if only_if_empty and not database_is_empty(target):
            return False
        for suffix in ("-wal", "-shm"):
            Path(str(target) + suffix).unlink(missing_ok=True)
        os.replace(candidate, target)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass
    return True


async def restore_from_telegram(bot, database_path: str | Path, chat_id: int) -> bool:
    """Restore from the channel's latest pinned backup, but never overwrite a DB."""
    if not database_is_empty(database_path):
        log.info("Local SQLite database already exists; Telegram restore skipped.")
        return False
    chat = await bot.get_chat(chat_id)
    pinned = getattr(chat, "pinned_message", None)
    document = getattr(pinned, "document", None) if pinned else None
    if not document or not (document.file_name or "").startswith(BACKUP_PREFIX):
        log.warning("No pinned TMJDLC SQLite backup document found in backup channel %s.", chat_id)
        return False
    if document.file_size and document.file_size > MAX_RESTORE_BYTES:
        raise RuntimeError("Pinned Telegram backup exceeds the Bot API download limit.")
    telegram_file = await bot.get_file(document.file_id)
    buffer = io.BytesIO()
    await telegram_file.download_to_memory(out=buffer)
    if buffer.tell() > MAX_RESTORE_BYTES:
        raise RuntimeError("Downloaded Telegram backup exceeds the Bot API download limit.")
    buffer.seek(0)
    with tempfile.NamedTemporaryFile(prefix="tmjdlc-restore-", suffix=".sqlite3.gz", delete=False) as handle:
        handle.write(buffer.read())
        archive = Path(handle.name)
    try:
        restored = await asyncio.to_thread(
            restore_backup_archive, archive, database_path, only_if_empty=True
        )
    finally:
        archive.unlink(missing_ok=True)
    if restored:
        log.info("Restored SQLite database from pinned Telegram backup %s.", document.file_name)
    return restored


async def backup_to_telegram(bot, database_path: str | Path, chat_id: int) -> bool:
    """Upload a consistent gzip snapshot and pin it as the latest restore point."""
    import asyncio
    from datetime import datetime, timezone

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    filename = f"{BACKUP_PREFIX}{stamp}.sqlite3.gz"
    with tempfile.TemporaryDirectory(prefix="tmjdlc-telegram-backup-") as temp_dir:
        archive = Path(temp_dir) / filename
        await asyncio.to_thread(create_backup_archive, database_path, archive)
        with archive.open("rb") as document:
            message = await bot.send_document(
                chat_id=chat_id,
                document=document,
                filename=filename,
                caption=f"TMJDLC SQLite backup · {stamp} UTC",
                disable_notification=True,
            )
    await bot.pin_chat_message(
        chat_id=chat_id,
        message_id=message.message_id,
        disable_notification=True,
    )
    log.info("SQLite backup uploaded and pinned | message_id=%s | size=%s",
             message.message_id, message.document.file_size if message.document else "unknown")
    return True
