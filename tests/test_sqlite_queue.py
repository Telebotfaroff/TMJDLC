from __future__ import annotations

from pathlib import Path
import sqlite3

from tmjdlc.bot_queue import JobQueue


class FakeGitHubStore:
    def __init__(self):
        self.snapshots = 0
        self.upload_records = []

    def restore_database(self, destination):
        return False

    def save_database(self, source):
        assert Path(source).is_file()
        self.snapshots += 1

    def save_upload_record(self, record):
        self.upload_records.append(dict(record))
        return "uploads/test.json"


def test_sqlite_queue_lifecycle_and_live_process_listing(tmp_path):
    store = FakeGitHubStore()
    queue = JobQueue(store=store)
    queue.db_path = tmp_path / "tmjdlc.sqlite3"
    queue.initialize()

    job, created = queue.enqueue("12345", "https://javtiful.com/video/12345", 720)
    assert created is True

    claimed = queue.claim("download-1", 60, max_downloading=2, max_uploads=1, max_pending_uploads=1)
    assert claimed is not None
    assert claimed["id"] == job["id"]
    assert claimed["status"] == "downloading"

    assert queue.update_progress(job["id"], "download-1", "downloading", 42) is True
    assert queue.complete_stage(job["id"], "download-1", "download", {"size": 1024}) is True
    assert queue.set_status(job["id"], "download-1", "ready") is True

    live = queue.list_active_jobs()
    assert len(live) == 1
    assert live[0]["status"] == "ready"

    uploading = queue.claim_upload("upload-1", 60)
    assert uploading is not None
    assert uploading["status"] == "uploading"
    assert queue.set_status(job["id"], "upload-1", "completed") is True
    assert queue.counts()["completed"] == 1


def test_download_claim_obeys_active_download_limit(tmp_path):
    queue = JobQueue(store=FakeGitHubStore())
    queue.db_path = tmp_path / "tmjdlc.sqlite3"
    queue.initialize()
    for index in range(3):
        queue.enqueue(str(index), f"https://javtiful.com/video/{index}", 720)

    first = queue.claim("download-1", 60, max_downloading=2, max_uploads=1, max_pending_uploads=1)
    second = queue.claim("download-2", 60, max_downloading=2, max_uploads=1, max_pending_uploads=1)
    third = queue.claim("download-3", 60, max_downloading=2, max_uploads=1, max_pending_uploads=1)

    assert first is not None
    assert second is not None
    assert third is None


def test_completed_upload_record_is_saved_to_local_sqlite(tmp_path):
    queue = JobQueue()
    queue.db_path = tmp_path / "tmjdlc.sqlite3"
    queue.initialize()
    record = {
        "job_id": 77,
        "video_id": "777",
        "source_url": "https://javtiful.com/video/777",
        "filename": "sample.mp4",
        "file_size": 4096,
        "duration_seconds": 12,
        "width": 1280,
        "height": 720,
        "upload_destination": "filenext",
        "filenext": {"file_id": "file-77", "share_url": "https://openfile.one/f/77"},
        "uploaded_at": "2026-11-24T00:00:00Z",
    }

    saved_path = queue.save_upload_record(record)

    assert saved_path == "sqlite:77"
    with sqlite3.connect(queue.db_path) as connection:
        row = connection.execute(
            "SELECT video_id, upload_destination, metadata FROM tmjdlc_upload_records WHERE job_id=77"
        ).fetchone()
    assert row[0] == "777"
    assert row[1] == "filenext"
    assert '"share_url": "https://openfile.one/f/77"' in row[2]


def test_downloads_stop_when_one_video_is_waiting_for_single_uploader(tmp_path):
    queue = JobQueue(store=FakeGitHubStore())
    queue.db_path = tmp_path / "tmjdlc.sqlite3"
    queue.initialize()
    for index in range(3):
        queue.enqueue(str(index), f"https://javtiful.com/video/{index}", 720)

    first = queue.claim("download-1", 60, max_downloading=2, max_uploads=1, max_pending_uploads=1)
    assert first is not None
    assert queue.set_status(first["id"], "download-1", "ready") is True

    # One waiting upload already occupies the single-uploader backlog.
    assert queue.claim("download-2", 60, max_downloading=2, max_uploads=1, max_pending_uploads=1) is None

    uploading = queue.claim_upload("upload-1", 60)
    assert uploading is not None
    # The active uploader is full and there is no free ready slot.
    assert queue.claim("download-2", 60, max_downloading=2, max_uploads=1, max_pending_uploads=1) is None

def test_background_download_continues_while_upload_is_active(tmp_path):
    queue = JobQueue(store=FakeGitHubStore())
    queue.db_path = tmp_path / "tmjdlc.sqlite3"
    queue.initialize()
    first, _ = queue.enqueue("100", "https://javtiful.com/video/100", 720)
    second, _ = queue.enqueue("200", "https://javtiful.com/video/200", 720)

    downloading = queue.claim(
        "download-1", 60, max_downloading=1, max_uploads=1, max_pending_uploads=1
    )
    assert downloading is not None and downloading["id"] == first["id"]
    assert queue.set_status(first["id"], "download-1", "ready") is True
    uploading = queue.claim_upload("upload-1", 60)
    assert uploading is not None and uploading["id"] == first["id"]

    # Legacy mode waits for the active upload to finish.
    assert queue.claim(
        "download-2", 60, max_downloading=1, max_uploads=1, max_pending_uploads=1
    ) is None

    # Background mode keeps the next download running while upload 1 is active.
    next_job = queue.claim(
        "download-2", 60, max_downloading=1, max_uploads=1,
        max_pending_uploads=1, background_download=True,
    )
    assert next_job is not None
    assert next_job["id"] == second["id"]
    assert next_job["status"] == "downloading"


def test_background_download_still_respects_ready_backlog_limit(tmp_path):
    queue = JobQueue(store=FakeGitHubStore())
    queue.db_path = tmp_path / "tmjdlc.sqlite3"
    queue.initialize()
    first, _ = queue.enqueue("101", "https://javtiful.com/video/101", 720)
    queue.enqueue("202", "https://javtiful.com/video/202", 720)

    downloading = queue.claim(
        "download-1", 60, max_downloading=1, max_uploads=1,
        max_pending_uploads=1, background_download=True,
    )
    assert downloading is not None and downloading["id"] == first["id"]
    assert queue.set_status(first["id"], "download-1", "ready") is True

    # Prefetch does not grow without bound: one ready item fills this backlog.
    assert queue.claim(
        "download-2", 60, max_downloading=1, max_uploads=1,
        max_pending_uploads=1, background_download=True,
    ) is None



def test_manual_retry_preserves_completed_upload_stage_receipts(tmp_path):
    queue = JobQueue(store=FakeGitHubStore())
    queue.db_path = tmp_path / "tmjdlc.sqlite3"
    queue.initialize()
    job, _ = queue.enqueue("909", "https://javtiful.com/video/909", 720)
    claimed = queue.claim("download-1", 60)
    assert claimed is not None
    receipt = {
        "chat_id": -100123, "message_id": 456, "fallback": False,
        "parts": [{"chat_id": -100123, "message_id": 456, "file_id": "file-id"}],
        "part_count": 1,
    }
    assert queue.complete_stage(job["id"], "download-1", "video_upload", receipt) is True
    assert queue.set_status(job["id"], "download-1", "failed", error="simulated failure") is True

    retried, created = queue.enqueue(
        "909", "https://javtiful.com/video/909", 720, requested_by=42
    )

    assert created is True
    assert retried["status"] == "queued"
    assert queue.stage_done(job["id"], "video_upload") == receipt


def test_each_user_has_only_one_active_download_and_fifo_queue(tmp_path):
    queue = JobQueue()
    queue.db_path = tmp_path / "tmjdlc.sqlite3"
    queue.initialize()
    first, _ = queue.enqueue("u1-a", "https://javtiful.com/video/a", 720, requested_by=11)
    second, _ = queue.enqueue("u1-b", "https://javtiful.com/video/b", 720, requested_by=11)
    other, _ = queue.enqueue("u2-a", "https://javtiful.com/video/c", 720, requested_by=22)

    claimed_first = queue.claim("worker-1", 60, max_downloading=2, background_download=True)
    claimed_other = queue.claim("worker-2", 60, max_downloading=2, background_download=True)
    blocked_second = queue.claim("worker-3", 60, max_downloading=3, background_download=True)

    assert claimed_first["id"] == first["id"]
    assert claimed_other["id"] == other["id"]
    assert blocked_second is None

    assert queue.set_status(first["id"], "worker-1", "ready") is True
    # Move the ready item into the independent upload pool to free the ready buffer.
    assert queue.claim_upload("upload-1", 60) is not None
    next_for_user = queue.claim("worker-3", 60, max_downloading=3, background_download=True)
    assert next_for_user is not None
    assert next_for_user["id"] == second["id"]


def test_global_queue_positions_are_unique_and_recalculate(tmp_path):
    queue = JobQueue()
    queue.db_path = tmp_path / "tmjdlc.sqlite3"
    queue.initialize()
    first, _ = queue.enqueue("q1", "https://javtiful.com/video/1", 720, requested_by=1)
    second, _ = queue.enqueue("q2", "https://javtiful.com/video/2", 720, requested_by=2)
    third, _ = queue.enqueue("q3", "https://javtiful.com/video/3", 720, requested_by=3)

    assert [queue.queue_position(job["id"]) for job in (first, second, third)] == [1, 2, 3]
    assert queue.queued_job_count_for_user(1) == 1
    assert queue.request_cancel(first["id"]) == "cancelled"
    assert [queue.queue_position(job["id"]) for job in (second, third)] == [1, 2]
