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


def test_upload_sends_file_and_returns_verified_share_link(monkeypatch, tmp_path: Path):
    queue = FakeQueue({"filenext_api_keys": '["fn_live_' + "a" * 20 + '"]'})
    source = tmp_path / "sample.mp4"
    source.write_bytes(b"video-data")
    captured = {}

    def fake_post(url, **kwargs):
        captured["url"] = url
        captured["headers"] = kwargs["headers"]
        captured["data"] = kwargs["data"]
        return FakeResponse(200, {
            "file_id": "file-123", "share_url": "https://openfile.one/f/abc",
            "name": source.name, "size": source.stat().st_size,
        })

    monkeypatch.setattr(filenext.requests, "post", fake_post)
    result = filenext.upload_file(queue, source)

    assert captured["url"] == "https://openfile.one/api/v1/upload"
    assert captured["headers"]["Authorization"].startswith("Bearer fn_live_")
    assert "multipart/form-data" in captured["headers"]["Content-Type"]
    assert result["file_id"] == "file-123"
    assert result["share_url"] == "https://openfile.one/f/abc"


def test_file_over_2_gib_fails_without_splitting(monkeypatch, tmp_path: Path):
    source = tmp_path / "large.mp4"
    source.write_bytes(b"x")
    monkeypatch.setattr(filenext.Path, "stat", lambda self: type("S", (), {"st_size": filenext.MAX_STANDARD_UPLOAD_BYTES + 1, "is_file": True})())
    with pytest.raises(filenext.FileNextError, match="2 GiB"):
        filenext.upload_file(FakeQueue({"filenext_api_keys": '["fn_live_' + "a" * 20 + '"]'}), source)
