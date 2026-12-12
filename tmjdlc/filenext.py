""""FileNext uploader with resumable chunked uploads."""
from __future__ import annotations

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
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

log = logging.getLogger("tmjdlc.filenext")
API_BASE = "https://videonext.in/api/v1"
ONE_REQUEST_MAX = 90 * 1024 * 1024
MAX_PART_URLS = 100
PART_URL_BATCH = 4
PART_UPLOAD_WORKERS = max(1, min(8, int(os.getenv('FILENEXT_PART_WORKERS', '8'))))
MAX_PART_ATTEMPTS = 5
_upload_lock = threading.Lock()


class FileNextError(RuntimeError):
    def __init__(self, message: str, *, status: int = 0, retryable: bool | None = None):
        super().__init__(message)
        self.status = status
        self.retryable = (status == 0 or status == 429 or status >= 500) if retryable is None else retryable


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
    return {"file_id": file_id, "file_name": str(payload.get("name") or name),
            "file_size": int(payload.get("size") or size), "share_url": share_url}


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
