""""FileNext uploader with resumable chunked uploads."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import time
from pathlib import Path
from typing import Callable

import requests
import aiohttp
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

log = logging.getLogger("tmjdlc.filenext")
API_BASE = "https://videonext.in/api/v1"
ONE_REQUEST_MAX = 90 * 1024 * 1024
MAX_PART_URLS = 100
PART_URL_BATCH = 4
PART_UPLOAD_WORKERS = max(1, min(8, int(os.getenv('FILENEXT_PART_WORKERS', '2'))))
MAX_PART_ATTEMPTS = 5
_upload_lock = threading.Lock()


class FileNextError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0, retryable: bool | None = None):
        super().__init__(message)
        self.status = status
        self.retryable = (status == 0 or status == 429 or status >= 500) if retryable is None else retryable


def user_key_setting(user_id: int) -> str:
    return f"filenext_user_key:{int(user_id)}"


def user_channel_setting(user_id: int) -> str:
    return f"filenext_user_channel:{int(user_id)}"


def get_user_api_key(queue, user_id: int) -> str:
    return str(queue.get_setting(user_key_setting(user_id), "") or "").strip()


def set_user_api_key(queue, user_id: int, value: str) -> None:
    key = str(value or "").strip()
    if not re.fullmatch(r"fn_live_\S{12,512}", key):
        raise ValueError("Invalid FileNext key. It must begin with fn_live_.")
    queue.set_setting(user_key_setting(user_id), key)


def get_user_channel(queue, user_id: int) -> str:
    return str(queue.get_setting(user_channel_setting(user_id), "") or "").strip()


def set_user_channel(queue, user_id: int, channel_id: int | str) -> None:
    value = str(channel_id or "").strip()
    if not value:
        raise ValueError("A Telegram channel ID is required.")
    queue.set_setting(user_channel_setting(user_id), value)


def clear_user_channel(queue, user_id: int) -> None:
    """Disable optional channel publishing for one Telegram user."""
    queue.set_setting(user_channel_setting(user_id), "")


def validate_api_key(key: str) -> bool:
    value = str(key or "").strip()
    if not re.fullmatch(r"fn_live_\S{12,512}", value):
        return False
    try:
        response = requests.get(
            f"{API_BASE}/me",
            headers={"Authorization": f"Bearer {value}"},
            timeout=(10, 20),
        )
        return response.status_code == 200
    except requests.RequestException:
        return False


def get_developer_earnings(developer_key: str) -> dict:
    response = requests.get(
        f"{API_BASE}/developer",
        headers={"Authorization": f"Bearer {str(developer_key).strip()}"},
        timeout=(10, 30),
    )
    payload = _json_response(response)
    _raise_response(response, payload, "developer earnings lookup")
    return payload


def list_api_keys(queue) -> list[str]:
    raw = queue.get_setting("filenext_api_keys", "[]")
    try:
        value = json.loads(raw or "[]")
    except (TypeError, ValueError):
        value = []
    return [str(item).strip() for item in value if str(item).strip()] if isinstance(value, list) else []


def add_api_key(queue, value: str) -> int:
    key = str(value or "").strip()
    if not re.fullmatch(r"fn_live_\S{12,512}", key):
        raise ValueError("Invalid FileNext key. It must begin with fn_live_.")
    keys = list_api_keys(queue)
    if key not in keys:
        keys.append(key)
        queue.set_setting("filenext_api_keys", json.dumps(keys))
    return len(keys)


def remove_api_key(queue, index: int) -> bool:
    keys = list_api_keys(queue)
    if index < 1 or index > len(keys):
        return False
    del keys[index - 1]
    queue.set_setting("filenext_api_keys", json.dumps(keys))
    queue.set_setting("filenext_key_cursor", "0")
    return True


def _json_response(response: requests.Response) -> dict:
    try:
        payload = response.json()
    except (ValueError, AttributeError):
        payload = {}
    if not isinstance(payload, dict):
        return {}
    return payload


def _raise_response(response: requests.Response, payload: dict, action: str) -> None:
    if not 200 <= response.status_code < 300:
        message = str(payload.get("error") or payload.get("code") or f"HTTP {response.status_code}")
        raise FileNextError(f"FileNext {action} failed ({response.status_code}): {message}",
                            status=response.status_code)


def _result(payload: dict, name: str, size: int) -> dict:
    file_id, share_url = str(payload.get("file_id") or ""), str(payload.get("share_url") or "")
    if not file_id or not share_url:
        raise FileNextError("FileNext returned an incomplete upload response.")
    result = {"file_id": file_id, "file_name": str(payload.get("name") or name),
              "file_size": int(payload.get("size") or size), "share_url": share_url}
    if payload.get("developer_status") is not None:
        result["developer_status"] = str(payload.get("developer_status"))
    if payload.get("developer_id") is not None:
        result["developer_id"] = str(payload.get("developer_id"))
    return result


def _upload_small(path: Path, key: str, name: str, size: int,
                  on_progress: Callable[[int, int], None] | None) -> dict:
    mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
    with path.open("rb") as handle:
        encoder = MultipartEncoder(fields={"file": (name, handle, mime), "name": name})
        def update(monitor):
            if on_progress:
                on_progress(min(monitor.bytes_read, monitor.len), monitor.len)
        monitor = MultipartEncoderMonitor(encoder, update)
        response = requests.post(
            f"{API_BASE}/upload", data=monitor,
            headers={"Content-Type": encoder.content_type, "Authorization": f"Bearer {key}"},
            timeout=(30, 900),
        )
    payload = _json_response(response)
    _raise_response(response, payload, "upload")
    return _result(payload, name, size)


def _request_part_urls(upload_id: str, numbers: list[int], headers: dict) -> dict[int, str]:
    response = requests.post(f"{API_BASE}/uploads/{upload_id}/parts", headers=headers,
                             json={"part_numbers": numbers}, timeout=(30, 90))
    payload = _json_response(response)
    _raise_response(response, payload, "part URL request")
    parts = payload.get("parts") or []
    urls = {int(part["part_number"]): str(part["url"]) for part in parts
            if isinstance(part, dict) and part.get("part_number") and part.get("url")}
    missing = set(numbers) - set(urls)
    if missing:
        raise FileNextError(f"FileNext did not return signed URLs for parts: {sorted(missing)[:5]}")
    return urls


def _chunked_upload(path: Path, key: str, name: str, size: int, queue,
                    state_key: str | None,
                    on_progress: Callable[[int, int], None] | None) -> dict:
    auth = {"Authorization": f"Bearer {key}"}
    saved = {}
    if state_key:
        try:
            saved = json.loads(queue.get_setting(state_key, "{}") or "{}")
        except (TypeError, ValueError):
            saved = {}
    upload_id = str(saved.get("upload_id") or "") if saved.get("size") == size and saved.get("name") == name else ""

    if upload_id:
        response = requests.get(f"{API_BASE}/uploads/{upload_id}", headers=auth, timeout=(30, 90))
        if response.status_code == 404:
            upload_id = ""
        else:
            current = _json_response(response)
            _raise_response(response, current, "resume status")
            up = current
    if not upload_id:
        mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
        response = requests.post(f"{API_BASE}/uploads", headers={**auth, "Content-Type": "application/json"},
                                 json={"name": name, "size": size, "mime": mime}, timeout=(30, 90))
        up = _json_response(response)
        _raise_response(response, up, "chunked upload start")
        upload_id = str(up.get("upload_id") or "")
        if not upload_id:
            raise FileNextError("FileNext did not return an upload_id.")
        if state_key:
            queue.set_setting(state_key, json.dumps({"upload_id": upload_id, "size": size, "name": name}))

    try:
        part_size, part_count = int(up["part_size"]), int(up["part_count"])
        if part_size <= 0 or part_count <= 0 or part_count > 500000:
            raise FileNextError("FileNext returned invalid chunk dimensions.", retryable=False)
        stored = {int(part["part_number"]) for part in (up.get("uploaded_parts") or [])
                  if isinstance(part, dict) and part.get("part_number")}
        urls = {int(part["part_number"]): str(part["url"]) for part in (up.get("parts") or [])
                if isinstance(part, dict) and part.get("part_number") and part.get("url")}
        done_bytes = sum(min(part_size, max(0, size - (number - 1) * part_size)) for number in stored)
        if on_progress:
            on_progress(min(done_bytes, size), size)

        progress_lock = threading.Lock()
        progress_done = done_bytes

        def upload_part(number: int, signed_url: str) -> tuple[int, int]:
            offset = (number - 1) * part_size
            expected = min(part_size, size - offset)
            with path.open("rb") as handle:
                handle.seek(offset)
                chunk = handle.read(expected)
            if len(chunk) != expected:
                raise FileNextError(
                    f"Local file changed while uploading part {number}.",
                    retryable=False,
                )

            url = signed_url
            for attempt in range(MAX_PART_ATTEMPTS):
                try:
                    part_response = requests.put(url, data=chunk, timeout=(30, 600))
                    if not 200 <= part_response.status_code < 300:
                        retry_after = part_response.headers.get("Retry-After", "")
                        raise FileNextError(
                            f"FileNext part {number} failed (HTTP {part_response.status_code}).",
                            status=part_response.status_code,
                        )
                    return number, expected
                except (requests.RequestException, FileNextError) as exc:
                    if attempt == MAX_PART_ATTEMPTS - 1:
                        raise
                    retry_after = 0
                    if isinstance(exc, FileNextError) and exc.status == 429:
                        try:
                            retry_after = min(60, max(0, int(retry_after or 0)))
                        except (TypeError, ValueError):
                            retry_after = 0
                        retry_after = max(retry_after, 2 * (attempt + 1))
                    time.sleep(max(retry_after, min(30, 2 ** attempt)))
                    # Signed URLs can expire or be rejected; request a fresh URL.
                    refreshed = _request_part_urls(upload_id, [number], auth)
                    url = refreshed[number]
            raise FileNextError(f"FileNext part {number} exhausted retries.")

        # Upload a small bounded group at a time. This keeps memory use predictable
        # while allowing multiple independent storage PUTs to run concurrently.
        with ThreadPoolExecutor(max_workers=PART_UPLOAD_WORKERS) as executor:
            for batch_start in range(1, part_count + 1, PART_URL_BATCH):
                batch_numbers = [
                    n for n in range(batch_start, min(batch_start + PART_URL_BATCH, part_count + 1))
                    if n not in stored
                ]
                if not batch_numbers:
                    continue
                batch_urls = {n: urls[n] for n in batch_numbers if n in urls}
                missing_urls = [n for n in batch_numbers if n not in batch_urls]
                for url_start in range(0, len(missing_urls), PART_URL_BATCH):
                    requested = missing_urls[url_start:url_start + PART_URL_BATCH]
                    batch_urls.update(_request_part_urls(upload_id, requested, auth))

                futures = [
                    executor.submit(upload_part, number, batch_urls[number])
                    for number in batch_numbers
                ]
                for future in as_completed(futures):
                    _number, uploaded_bytes = future.result()
                    with progress_lock:
                        progress_done += uploaded_bytes
                        current_done = progress_done
                    if on_progress:
                        on_progress(min(current_done, size), size)

        response = requests.post(f"{API_BASE}/uploads/{upload_id}/complete", headers=auth,
                                 timeout=(30, 300))
        payload = _json_response(response)
        _raise_response(response, payload, "chunked upload completion")
        result = _result(payload, name, size)
        if state_key:
            queue.set_setting(state_key, "")
        return result
    except (requests.RequestException, FileNextError) as exc:
        if isinstance(exc, FileNextError) and exc.status in (400, 401, 403, 404):
            # Preserve resumable state except when the API says the upload no longer exists.
            if exc.status == 404 and state_key:
                queue.set_setting(state_key, "")
        if isinstance(exc, FileNextError):
            raise
        raise FileNextError(f"FileNext chunked upload interrupted (upload_id={upload_id}): {exc}") from exc


def upload_file(queue, path: str | Path, *, on_progress: Callable[[int, int], None] | None = None,
                state_key: str | None = None) -> dict:
    file_path = Path(path)
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        raise FileNextError(f"Upload file is missing or empty: {file_path.name}", retryable=False)
    size, name = file_path.stat().st_size, file_path.name
    if state_key is None:
        identity = str(file_path.resolve()).encode("utf-8")
        state_key = "filenext_upload_state_" + hashlib.sha256(identity).hexdigest()
    if not name or "/" in name or "\\\\" in name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise FileNextError("Invalid upload filename.", retryable=False)

    with _upload_lock:
        keys = list_api_keys(queue)
        if not keys:
            raise FileNextError("No FileNext API key is configured. Ask an admin to add one with /addkey.", retryable=False)
        try:
            cursor = int(queue.get_setting("filenext_key_cursor", "0") or 0) % len(keys)
        except (TypeError, ValueError):
            cursor = 0
        ordered = keys[cursor:] + keys[:cursor]
        queue.set_setting("filenext_key_cursor", str((cursor + 1) % len(keys)))

    last_error = None
    for key in ordered:
        try:
            if size <= ONE_REQUEST_MAX:
                return _upload_small(file_path, key, name, size, on_progress)
            return _chunked_upload(file_path, key, name, size, queue, state_key, on_progress)
        except FileNextError as exc:
            last_error = exc
            if exc.status in (401, 403):
                continue
            raise
        except requests.RequestException as exc:
            raise FileNextError(f"FileNext connection failed: {exc}") from exc
    raise last_error or FileNextError("All configured FileNext keys were rejected.", retryable=False)


async def upload_file_async(queue, path: str | Path, *,
                            on_progress: Callable[[int, int], None] | None = None,
                            state_key: str | None = None,
                            chunk_workers: int | None = None,
                            user_key: str | None = None,
                            developer_key: str | None = None) -> dict:
    """Upload through one reusable aiohttp session and bounded concurrent part workers.

    SQLite key rotation and resumable upload state remain compatible with existing
    installations. The API base intentionally remains videonext.in.
    """
    file_path = Path(path)
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        raise FileNextError(f"Upload file is missing or empty: {file_path.name}", retryable=False)
    size, name = file_path.stat().st_size, file_path.name
    if not name or "/" in name or "\\" in name or any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
        raise FileNextError("Invalid upload filename.", retryable=False)
    if state_key is None:
        identity = str(file_path.resolve()).encode("utf-8")
        state_key = "filenext_upload_state_" + hashlib.sha256(identity).hexdigest()

    workers = max(1, min(8, int(chunk_workers or PART_UPLOAD_WORKERS)))
    timeout = aiohttp.ClientTimeout(total=900, connect=30, sock_connect=30, sock_read=600)
    developer_key = str(developer_key or os.getenv("FILENEXT_DEVELOPER_KEY", "")).strip()
    if user_key:
        selected_key = str(user_key).strip()
        if not re.fullmatch(r"fn_live_\S{12,512}", selected_key):
            raise FileNextError("The user's FileNext API key is invalid.", retryable=False)
        ordered = [selected_key]
    else:
        with _upload_lock:
            keys = list_api_keys(queue)
            if not keys:
                raise FileNextError(
                    "No FileNext API key is configured for this upload.",
                    retryable=False,
                )
            try:
                cursor = int(queue.get_setting("filenext_key_cursor", "0") or 0) % len(keys)
            except (TypeError, ValueError):
                cursor = 0
            ordered = keys[cursor:] + keys[:cursor]
            queue.set_setting("filenext_key_cursor", str((cursor + 1) % len(keys)))

    async def response_json(response, action: str) -> dict:
        try:
            payload = await response.json(content_type=None)
        except Exception:
            payload = {"error": (await response.text())[:500]}
        if not isinstance(payload, dict):
            payload = {}
        if not 200 <= response.status < 300:
            message = str(payload.get("error") or payload.get("message")
                          or f"HTTP {response.status}")
            raise FileNextError(
                f"FileNext {action} failed ({response.status}): {message}",
                status=response.status,
            )
        return payload

    async def api_request(session, method: str, endpoint: str, key: str,
                          *, payload: dict | None = None, action: str = "request",
                          developer_attribution: bool = False) -> dict:
        headers = {"Authorization": f"Bearer {key}"}
        if developer_attribution and developer_key:
            headers["X-FileNext-Developer"] = developer_key
        async with session.request(
            method, f"{API_BASE}{endpoint}",
            headers=headers,
            json=payload, timeout=timeout,
        ) as response:
            return await response_json(response, action)

    def read_part(number: int, part_size: int) -> tuple[bytes, int]:
        offset = (number - 1) * part_size
        expected = min(part_size, size - offset)
        with file_path.open("rb") as handle:
            handle.seek(offset)
            chunk = handle.read(expected)
        if len(chunk) != expected:
            raise FileNextError(
                f"Local file changed while reading upload part {number}.",
                retryable=False,
            )
        return chunk, expected

    last_error = None
    for key in ordered:
        try:
            connector = aiohttp.TCPConnector(
                limit=workers + 4, limit_per_host=workers + 4,
                ttl_dns_cache=300,
            )
            async with aiohttp.ClientSession(
                timeout=timeout, connector=connector
            ) as session:
                mime = mimetypes.guess_type(name)[0] or "application/octet-stream"
                if size <= ONE_REQUEST_MAX:
                    form = aiohttp.FormData()
                    form.add_field("name", name)
                    with file_path.open("rb") as handle:
                        form.add_field("file", handle, filename=name, content_type=mime)
                        if on_progress:
                            on_progress(0, size)
                        async with session.post(
                            f"{API_BASE}/upload", data=form,
                            headers={
                                "Authorization": f"Bearer {key}",
                                **({"X-FileNext-Developer": developer_key} if developer_key else {}),
                            }, timeout=timeout,
                        ) as response:
                            payload = await response_json(response, "upload")
                    result = _result(payload, name, size)
                    if on_progress:
                        on_progress(size, size)
                    return result

                saved = {}
                try:
                    saved = json.loads(queue.get_setting(state_key, "{}") or "{}")
                except (TypeError, ValueError):
                    saved = {}
                upload_id = (
                    str(saved.get("upload_id") or "")
                    if saved.get("size") == size and saved.get("name") == name else ""
                )
                if upload_id:
                    try:
                        up = await api_request(
                            session, "GET", f"/uploads/{upload_id}", key,
                            action="resume status",
                        )
                    except FileNextError as exc:
                        if exc.status != 404:
                            raise
                        upload_id = ""
                if not upload_id:
                    started = await api_request(
                        session, "POST", "/uploads", key,
                        payload={"name": name, "size": size, "mime": mime},
                        action="chunked upload start",
                        developer_attribution=True,
                    )
                    upload_id = str(started.get("upload_id") or "")
                    if not upload_id:
                        raise FileNextError("FileNext did not return an upload_id.")
                    up = started
                    queue.set_setting(
                        state_key,
                        json.dumps({"upload_id": upload_id, "size": size, "name": name}),
                    )

                part_size = int(up.get("part_size") or 0)
                part_count = int(up.get("part_count") or 0)
                if part_size <= 0 or part_count <= 0 or part_count > 500000:
                    raise FileNextError(
                        "FileNext returned invalid chunk dimensions.", retryable=False
                    )
                stored = {
                    int(part["part_number"])
                    for part in (up.get("uploaded_parts") or [])
                    if isinstance(part, dict) and part.get("part_number")
                }
                urls = {
                    int(part["part_number"]): str(part["url"])
                    for part in (up.get("parts") or [])
                    if isinstance(part, dict) and part.get("part_number") and part.get("url")
                }
                progress_lock = asyncio.Lock()
                url_lock = asyncio.Lock()
                completed_bytes = sum(
                    min(part_size, max(0, size - (number - 1) * part_size))
                    for number in stored
                )
                if on_progress:
                    on_progress(min(completed_bytes, size), size)

                async def signed_url(number: int) -> str:
                    async with url_lock:
                        if number not in urls:
                            response = await api_request(
                                session, "POST", f"/uploads/{upload_id}/parts", key,
                                payload={"part_numbers": [number]},
                                action="part URL request",
                            )
                            for item in response.get("parts") or []:
                                if isinstance(item, dict) and item.get("part_number") and item.get("url"):
                                    urls[int(item["part_number"])] = str(item["url"])
                        if number not in urls:
                            raise FileNextError(
                                f"FileNext did not return a signed URL for part {number}."
                            )
                        return urls[number]

                pending = [number for number in range(1, part_count + 1)
                           if number not in stored]
                pending_queue: asyncio.Queue[int] = asyncio.Queue()
                for number in pending:
                    pending_queue.put_nowait(number)

                async def upload_part(number: int) -> int:
                    nonlocal completed_bytes
                    chunk, expected = await asyncio.to_thread(read_part, number, part_size)
                    last = None
                    for attempt in range(MAX_PART_ATTEMPTS):
                        retry_delay = 0.0
                        try:
                            target = await signed_url(number)
                            async with session.put(
                                target, data=chunk,
                                headers={"Content-Length": str(expected)},
                                timeout=aiohttp.ClientTimeout(
                                    total=600, connect=30, sock_read=600
                                ),
                            ) as response:
                                if not 200 <= response.status < 300:
                                    retry_after = response.headers.get("Retry-After")
                                    try:
                                        retry_delay = min(60.0, max(0.0, float(retry_after or 0)))
                                    except (TypeError, ValueError):
                                        retry_delay = 0.0
                                    raise FileNextError(
                                        f"FileNext part {number} failed (HTTP {response.status}).",
                                        status=response.status,
                                    )
                                await response.read()
                            async with progress_lock:
                                completed_bytes += expected
                                current = min(completed_bytes, size)
                            if on_progress:
                                on_progress(current, size)
                            return expected
                        except (aiohttp.ClientError, asyncio.TimeoutError, FileNextError) as exc:
                            last = exc
                            urls.pop(number, None)
                            if attempt + 1 >= MAX_PART_ATTEMPTS:
                                break
                            if isinstance(exc, FileNextError) and exc.status in (400, 401):
                                raise
                            await asyncio.sleep(max(retry_delay, min(30.0, 2 ** attempt)))
                    raise FileNextError(
                        f"FileNext part {number} failed after retries: {last}"
                    ) from last

                async def part_worker() -> None:
                    while True:
                        try:
                            number = pending_queue.get_nowait()
                        except asyncio.QueueEmpty:
                            return
                        try:
                            await upload_part(number)
                        finally:
                            pending_queue.task_done()

                # Keep the task count bounded even when a provider returns thousands
                # of parts; workers share one keep-alive session and connection pool.
                worker_results = await asyncio.gather(*(
                    part_worker() for _ in range(min(workers, len(pending)))
                ), return_exceptions=True)
                worker_error = next(
                    (item for item in worker_results if isinstance(item, BaseException)),
                    None,
                )
                if worker_error:
                    raise worker_error
                completed = await api_request(
                    session, "POST", f"/uploads/{upload_id}/complete", key,
                    action="chunked upload completion",
                )
                result = _result(completed, name, size)
                queue.set_setting(state_key, "")
                return result
        except FileNextError as exc:
            last_error = exc
            if exc.status in (401, 403):
                continue
            raise
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise FileNextError(f"FileNext connection failed: {exc}") from exc
    raise last_error or FileNextError("All configured FileNext keys were rejected.", retryable=False)
