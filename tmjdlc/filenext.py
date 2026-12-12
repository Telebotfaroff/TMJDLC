"""FileNext-only video delivery client for TMJDLC."""
from __future__ import annotations

import json
import logging
import re
import threading
from pathlib import Path
from typing import Callable

import requests
from requests_toolbelt.multipart.encoder import MultipartEncoder, MultipartEncoderMonitor

log = logging.getLogger("tmjdlc.filenext")
API_BASE = "https://openfile.one/api/v1"
MAX_STANDARD_UPLOAD_BYTES = 2 * 1024**3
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
    if not re.fullmatch(r"fn_live_[^\\s]{12,512}", key):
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


def upload_file(queue, path: str | Path, *, on_progress: Callable[[int, int], None] | None = None) -> dict:
    file_path = Path(path)
    if not file_path.is_file() or file_path.stat().st_size <= 0:
        raise FileNextError(f"Upload file is missing or empty: {file_path.name}", retryable=False)
    size = file_path.stat().st_size
    if size > MAX_STANDARD_UPLOAD_BYTES:
        raise FileNextError(
            "File exceeds FileNext's verified 2 GiB standard-upload limit. "
            "No splitting was performed; resumable upload support is not available in this integration.",
            status=413, retryable=False,
        )
    name = file_path.name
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
        last_error = None
        for offset, key in enumerate(ordered):
            file_handle = file_path.open("rb")
            try:
                encoder = MultipartEncoder(fields={
                    "file": (name, file_handle, "application/octet-stream"),
                    "name": name,
                })
                def update(monitor):
                    if on_progress:
                        on_progress(min(monitor.bytes_read, monitor.len), monitor.len)
                monitor = MultipartEncoderMonitor(encoder, update)
                response = requests.post(
                    f"{API_BASE}/upload",
                    data=monitor,
                    headers={
                        **monitor.headers,
                        "Authorization": f"Bearer {key}",
                    },
                    timeout=(30, 600),
                )
                try:
                    payload = response.json()
                except ValueError:
                    payload = {}
                if response.status_code < 200 or response.status_code >= 300:
                    message = str(payload.get("error") or payload.get("code") or f"FileNext returned HTTP {response.status_code}")
                    last_error = FileNextError(message, status=response.status_code)
                    if response.status_code in (401, 403):
                        continue
                    raise last_error
                file_id = str(payload.get("file_id") or "")
                share_url = str(payload.get("share_url") or "")
                if not file_id or not share_url:
                    raise FileNextError("FileNext returned an incomplete upload response.", status=response.status_code)
                queue.set_setting("filenext_key_cursor", str((cursor + offset + 1) % len(keys)))
                return {
                    "file_id": file_id,
                    "file_name": str(payload.get("name") or name),
                    "file_size": int(payload.get("size") or size),
                    "share_url": share_url,
                }
            except requests.RequestException as exc:
                last_error = FileNextError(f"FileNext connection failed: {exc}", status=0)
                raise last_error from exc
            finally:
                file_handle.close()
        raise last_error or FileNextError("All configured FileNext keys were rejected.", retryable=False)
