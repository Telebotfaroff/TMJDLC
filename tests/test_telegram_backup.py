from __future__ import annotations

import sqlite3

import pytest

from tmjdlc.telegram_backup import (
    create_backup_archive,
    database_is_empty,
    restore_backup_archive,
)


def _make_db(path, value="original"):
    with sqlite3.connect(path) as connection:
        connection.execute("CREATE TABLE IF NOT EXISTS sample (value TEXT)")
        connection.execute("DELETE FROM sample")
        connection.execute("INSERT INTO sample(value) VALUES (?)", (value,))


def test_sqlite_backup_round_trip(tmp_path):
    source = tmp_path / "source.sqlite3"
    archive = tmp_path / "backup.sqlite3.gz"
    restored = tmp_path / "restored.sqlite3"
    _make_db(source, "preserve queue and settings")

    create_backup_archive(source, archive)
    assert archive.is_file() and archive.stat().st_size > 0
    assert database_is_empty(restored)
    assert restore_backup_archive(archive, restored) is True
    assert not database_is_empty(restored)

    with sqlite3.connect(restored) as connection:
        value = connection.execute("SELECT value FROM sample").fetchone()[0]
    assert value == "preserve queue and settings"


def test_restore_never_overwrites_existing_database(tmp_path):
    source = tmp_path / "source.sqlite3"
    archive = tmp_path / "backup.sqlite3.gz"
    destination = tmp_path / "existing.sqlite3"
    _make_db(source, "backup")
    _make_db(destination, "keep local")
    create_backup_archive(source, archive)

    assert restore_backup_archive(archive, destination, only_if_empty=True) is False
    with sqlite3.connect(destination) as connection:
        value = connection.execute("SELECT value FROM sample").fetchone()[0]
    assert value == "keep local"


def test_corrupt_archive_is_rejected_without_creating_database(tmp_path):
    archive = tmp_path / "bad.sqlite3.gz"
    destination = tmp_path / "restored.sqlite3"
    archive.write_bytes(b"not a gzip archive")

    with pytest.raises((OSError, EOFError)):
        restore_backup_archive(archive, destination)
    assert not destination.exists()


def test_database_is_empty_for_missing_and_zero_byte_files(tmp_path):
    path = tmp_path / "empty.sqlite3"
    assert database_is_empty(path)
    path.touch()
    assert database_is_empty(path)
