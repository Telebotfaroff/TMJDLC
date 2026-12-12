from pathlib import Path

import pytest

from tmjdlc import filenext


class FakeQueue:
    def __init__(self, settings=None):
        self.settings = dict(settings or {})

    def get_setting(self, key, default=""):
        return self.settings.get(key, default)

    def set_setting(self, key, value):
        self.settings[key] = value


class FakeResponse:
    def __init__(self, status, payload):
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload


def test_add_list_and_remove_keys():
    queue = FakeQueue()
    key = "fn_live_" + "a" * 20
    assert filenext.add_api_key(queue, key) == 1
    assert filenext.add_api_key(queue, key) == 1
    assert filenext.list_api_keys(queue) == [key]
    assert filenext.remove_api_key(queue, 1)
    assert filenext.list_api_keys(queue) == []


def test_reject_invalid_key():
    with pytest.raises(ValueError):
        filenext.add_api_key(FakeQueue(), "not-a-key")

def test_reject_file_next_key_with_whitespace():
    with pytest.raises(ValueError):
        filenext.add_api_key(FakeQueue(), "fn_live_" + "a" * 10 + " " + "b" * 10)


def test_small_upload_uses_official_api(monkeypatch, tmp_path: Path):
    queue = FakeQueue({"filenext_api_keys": '["fn_live_' + "a" * 20 + '"]'})
    source = tmp_path / "sample.mp4"
    source.write_bytes(b"video-data")
    captured = {}

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured["headers"] = kwargs["headers"]
        return FakeResponse(201, {
            "file_id": "file-123", "share_url": "https://videonext.in/s/abc",
            "name": source.name, "size": source.stat().st_size,
        })

    monkeypatch.setattr(filenext.requests, "post", fake_post)
    result = filenext.upload_file(queue, source)

    assert captured["url"] == "https://videonext.in/api/v1/upload"
    assert captured["headers"]["Authorization"].startswith("Bearer fn_live_")
    assert "multipart/form-data" in captured["headers"]["Content-Type"]
    assert result["file_id"] == "file-123"
    assert result["share_url"] == "https://videonext.in/s/abc"


def test_large_upload_uses_chunked_api_and_clears_state(monkeypatch, tmp_path: Path):
    queue = FakeQueue({"filenext_api_keys": '["fn_live_' + "a" * 20 + '"]'})
    source = tmp_path / "large.mp4"
    source.write_bytes(b"abcdefghij")
    monkeypatch.setattr(filenext, "ONE_REQUEST_MAX", 5)
    calls = []

    def fake_post(url, **kwargs):
        calls.append(("POST", url))
        if url.endswith("/uploads"):
            return FakeResponse(201, {
                "upload_id": "up-1", "part_size": 4, "part_count": 3,
                "parts": [{"part_number": 1, "url": "https://storage/1"}],
                "uploaded_parts": [],
            })
        if url.endswith("/parts"):
            numbers = kwargs["json"]["part_numbers"]
            return FakeResponse(200, {"parts": [
                {"part_number": n, "url": f"https://storage/{n}"} for n in numbers
            ]})
        if url.endswith("/complete"):
            return FakeResponse(201, {
                "file_id": "big-1", "name": source.name, "size": 10,
                "share_url": "https://videonext.in/s/big",
            })
        raise AssertionError(url)

    def fake_put(url, **kwargs):
        calls.append(("PUT", url, kwargs["data"]))
        return FakeResponse(200, {})

    monkeypatch.setattr(filenext.requests, "post", fake_post)
    monkeypatch.setattr(filenext.requests, "put", fake_put)
    result = filenext.upload_file(queue, source)

    assert result["share_url"] == "https://videonext.in/s/big"
    assert [call[0] for call in calls].count("PUT") == 3
    assert sorted(call[2] for call in calls if call[0] == "PUT") == sorted([b"abcd", b"efgh", b"ij"])
    assert not any("filenext_upload_state_" in key and value for key, value in queue.settings.items())


def test_large_upload_resumes_existing_upload(monkeypatch, tmp_path: Path):
    source = tmp_path / "resume.mp4"
    source.write_bytes(b"abcdefgh")
    monkeypatch.setattr(filenext, "ONE_REQUEST_MAX", 1)
    queue = FakeQueue({
        "filenext_api_keys": '["fn_live_' + "a" * 20 + '"]',
        "saved": '{"upload_id":"up-resume","size":8,"name":"resume.mp4"}',
    })
    monkeypatch.setattr(filenext, "_request_part_urls", lambda upload_id, numbers, headers: {
        n: f"https://storage/{n}" for n in numbers
    })
    calls = []

    def fake_get(url, **kwargs):
        calls.append(("GET", url))
        return FakeResponse(200, {
            "upload_id": "up-resume", "part_size": 4, "part_count": 2,
            "uploaded_parts": [{"part_number": 1, "size": 4}],
        })

    def fake_put(url, **kwargs):
        calls.append(("PUT", url, kwargs["data"]))
        return FakeResponse(200, {})

    def fake_post(url, **kwargs):
        calls.append(("POST", url))
        return FakeResponse(201, {
            "file_id": "resumed", "name": source.name, "size": 8,
            "share_url": "https://videonext.in/s/resumed",
        })

    monkeypatch.setattr(filenext.requests, "get", fake_get)
    monkeypatch.setattr(filenext.requests, "put", fake_put)
    monkeypatch.setattr(filenext.requests, "post", fake_post)
    result = filenext.upload_file(queue, source, state_key="saved")

    assert result["file_id"] == "resumed"
    assert [call[2] for call in calls if call[0] == "PUT"] == [b"efgh"]
    assert queue.get_setting("saved") == ""
