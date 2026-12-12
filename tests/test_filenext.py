import asyncio
from pathlib import Path

from aiohttp import web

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


def test_user_keys_are_isolated_by_telegram_user():
    queue = FakeQueue()
    first = "fn_live_" + "a" * 20
    second = "fn_live_" + "b" * 20
    filenext.set_user_api_key(queue, 101, first)
    filenext.set_user_api_key(queue, 202, second)
    filenext.set_user_channel(queue, 101, -100123)
    assert filenext.get_user_api_key(queue, 101) == first
    assert filenext.get_user_api_key(queue, 202) == second
    assert filenext.get_user_channel(queue, 101) == "-100123"
    assert filenext.get_user_channel(queue, 202) == ""


def test_user_key_rejects_invalid_format():
    with pytest.raises(ValueError):
        filenext.set_user_api_key(FakeQueue(), 101, "not-a-key")


def test_user_key_and_developer_header_are_used_for_small_upload(monkeypatch, tmp_path: Path):
    async def scenario():
        queue = FakeQueue()
        source = tmp_path / "user-small.mp4"
        source.write_bytes(b"video")
        captured = {}

        async def upload(request):
            captured["authorization"] = request.headers.get("Authorization")
            captured["developer"] = request.headers.get("X-FileNext-Developer")
            return web.json_response({
                "file_id": "user-file", "name": source.name, "size": 5,
                "share_url": "https://videonext.in/s/user",
                "developer_status": "approved", "developer_id": "uid_developer",
            }, status=201)

        app = web.Application()
        app.router.add_post("/api/v1/upload", upload)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setattr(filenext, "API_BASE", f"http://127.0.0.1:{port}/api/v1")
        try:
            result = await filenext.upload_file_async(
                queue, source, user_key="fn_live_" + "u" * 20,
                developer_key="fn_live_" + "d" * 20,
            )
        finally:
            await runner.cleanup()
        assert captured["authorization"] == "Bearer fn_live_" + "u" * 20
        assert captured["developer"] == "fn_live_" + "d" * 20
        assert result["developer_status"] == "approved"
        assert result["developer_id"] == "uid_developer"

    asyncio.run(scenario())


def test_user_key_and_developer_header_are_used_on_chunked_start(monkeypatch, tmp_path: Path):
    async def scenario():
        queue = FakeQueue()
        source = tmp_path / "user-large.mp4"
        source.write_bytes(b"abcdefghij")
        captured = {}

        async def start(request):
            captured["authorization"] = request.headers.get("Authorization")
            captured["developer"] = request.headers.get("X-FileNext-Developer")
            return web.json_response({
                "upload_id": "user-upload", "part_size": 10, "part_count": 1,
                "parts": [{"part_number": 1, "url": f"{request.scheme}://{request.host}/part"}],
                "uploaded_parts": [],
            }, status=201)

        async def part(request):
            await request.read()
            return web.Response(status=200)

        async def complete(_request):
            return web.json_response({
                "file_id": "user-large", "name": source.name, "size": 10,
                "share_url": "https://videonext.in/s/user-large",
                "developer_status": "approved",
            }, status=201)

        app = web.Application()
        app.router.add_post("/api/v1/uploads", start)
        app.router.add_put("/part", part)
        app.router.add_post("/api/v1/uploads/user-upload/complete", complete)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setattr(filenext, "API_BASE", f"http://127.0.0.1:{port}/api/v1")
        monkeypatch.setattr(filenext, "ONE_REQUEST_MAX", 1)
        try:
            result = await filenext.upload_file_async(
                queue, source, user_key="fn_live_" + "u" * 20,
                developer_key="fn_live_" + "d" * 20, chunk_workers=1,
            )
        finally:
            await runner.cleanup()
        assert captured["authorization"] == "Bearer fn_live_" + "u" * 20
        assert captured["developer"] == "fn_live_" + "d" * 20
        assert result["developer_status"] == "approved"

    asyncio.run(scenario())


def test_async_chunked_upload_reuses_session_and_runs_parts_concurrently(monkeypatch, tmp_path: Path):
    async def scenario():
        queue = FakeQueue({"filenext_api_keys": '["fn_live_' + "a" * 20 + '"]'})
        source = tmp_path / "async-large.mp4"
        source.write_bytes(b"abcdefghij")
        monkeypatch.setattr(filenext, "ONE_REQUEST_MAX", 5)

        state = {"parts": {}, "active": 0, "peak": 0}
        lock = asyncio.Lock()

        async def start_upload(request):
            return web.json_response({
                "upload_id": "async-up-1",
                "part_size": 4,
                "part_count": 3,
                "parts": [{"part_number": 1, "url": f"{request.scheme}://{request.host}" + "/storage/1"}],
                "uploaded_parts": [],
            }, status=201)

        async def part_urls(request):
            payload = await request.json()
            base = str(request.url).split("/api/")[0]
            return web.json_response({
                "parts": [
                    {"part_number": number, "url": f"{base}/storage/{number}"}
                    for number in payload["part_numbers"]
                ]
            })

        async def store_part(request):
            number = int(request.match_info["number"])
            data = await request.read()
            async with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            await asyncio.sleep(0.05)
            state["parts"][number] = data
            async with lock:
                state["active"] -= 1
            return web.Response(status=200)

        async def complete_upload(_request):
            return web.json_response({
                "file_id": "async-file",
                "name": source.name,
                "size": source.stat().st_size,
                "share_url": "https://videonext.in/s/async",
            }, status=201)

        app = web.Application()
        app.router.add_post("/api/v1/uploads", start_upload)
        app.router.add_post("/api/v1/uploads/async-up-1/parts", part_urls)
        app.router.add_put("/storage/{number}", store_part)
        app.router.add_post("/api/v1/uploads/async-up-1/complete", complete_upload)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        monkeypatch.setattr(filenext, "API_BASE", f"http://127.0.0.1:{port}/api/v1")
        progress = []
        try:
            result = await filenext.upload_file_async(
                queue, source, on_progress=lambda done, total: progress.append((done, total)),
                chunk_workers=3,
            )
        finally:
            await runner.cleanup()

        assert result["file_id"] == "async-file"
        assert result["share_url"] == "https://videonext.in/s/async"
        assert state["parts"] == {1: b"abcd", 2: b"efgh", 3: b"ij"}
        assert state["peak"] >= 2
        assert progress[-1] == (10, 10)
        assert queue.get_setting("filenext_upload_state_" + __import__("hashlib").sha256(
            str(source.resolve()).encode("utf-8")
        ).hexdigest()) == ""

    asyncio.run(scenario())

 
def test_user_can_disable_optional_channel():
    queue = FakeQueue()
    filenext.set_user_channel(queue, 101, -100123)
    assert filenext.get_user_channel(queue, 101) == "-100123"
    filenext.clear_user_channel(queue, 101)
    assert filenext.get_user_channel(queue, 101) == ""
