from __future__ import annotations

import os
import shutil
from collections.abc import Callable
from pathlib import Path
from typing import Any

from tmjdlc.models.stream import StreamResult


class YtDlpStreamDownloader:
    """Download a resolved HLS/DASH/MP4 source using yt-dlp."""

    @staticmethod
    def build_options(
        stream: StreamResult,
        output_dir: str | Path,
        filename: str,
        *,
        progress_hook: Callable[[dict[str, Any]], None] | None = None,
        concurrent_fragments: int = 8,
    ) -> dict[str, Any]:
        if stream.format not in {"hls", "dash", "mp4"}:
            raise ValueError(f"Unsupported stream format: {stream.format}")
        if not filename or Path(filename).name != filename:
            raise ValueError("filename must be a plain file name without directories")

        destination = Path(output_dir)
        destination.mkdir(parents=True, exist_ok=True)
        hooks = [progress_hook] if progress_hook else []
        options = {
            "format": "best",
            "outtmpl": str(destination / f"{filename}.%(ext)s"),
            "noplaylist": True,
            "quiet": True,
            "no_warnings": True,
            "http_headers": dict(stream.headers),
            "retries": 5,
            "fragment_retries": 5,
            "file_access_retries": 3,
            "continuedl": True,
            "overwrites": False,
            "concurrent_fragment_downloads": max(1, concurrent_fragments),
            "buffersize": 1024 * 1024,
            "merge_output_format": "mp4",
            "progress_hooks": hooks,
        }
        # Parallel byte-range downloads for direct HTTP MP4 sources.
        # yt-dlp native hooks provide reliable per-second Telegram progress. Enable aria2 explicitly if preferred.
        use_aria2 = os.getenv("TMJDLC_USE_ARIA2", "false").lower() in {"1", "true", "yes", "on"}
        if stream.format == "mp4" and use_aria2 and shutil.which("aria2c"):
            options["external_downloader"] = {"http": "aria2c", "https": "aria2c"}
            options["external_downloader_args"] = {
                "aria2c": ["-c", "-x", "8", "-s", "8", "-k", "1M"]
            }
        return options

    def download(
        self,
        stream: StreamResult,
        output_dir: str | Path,
        filename: str,
        *,
        progress_hook: Callable[[dict[str, Any]], None] | None = None,
        concurrent_fragments: int = 8,
    ) -> Path:
        try:
            import yt_dlp
        except ImportError as exc:
            raise RuntimeError(
                "yt-dlp is required. Install it with pip install yt-dlp."
            ) from exc

        options = self.build_options(
            stream,
            output_dir,
            filename,
            progress_hook=progress_hook,
            concurrent_fragments=concurrent_fragments,
        )
        try:
            with yt_dlp.YoutubeDL(options) as downloader:
                info = downloader.extract_info(stream.stream_url, download=True)
                prepared = Path(downloader.prepare_filename(info))
        except Exception as exc:
            # Keep the useful HTTP/transport diagnostic while redacting signed
            # query strings so short-lived CDN credentials never reach Telegram.
            import re

            detail = str(exc).strip()
            detail = re.sub(
                r"(https?://[^\\s?'\\\"<>]+)\\?[^\\s'\\\"<>]*",
                r"\\1?[QUERY REDACTED]",
                detail,
            )
            detail = detail[:900] or "No additional downloader details were provided."
            raise RuntimeError(
                f"Media download failed ({type(exc).__name__}): {detail}"
            ) from None

        merged = prepared.with_suffix(".mp4")
        if merged.exists():
            return merged

        candidates = [prepared] if prepared.exists() else []
        candidates.extend(
            candidate for candidate in sorted(Path(output_dir).glob(f"{filename}.*"))
            if candidate not in candidates and candidate.is_file()
        )
        if candidates:
            downloaded = candidates[0]
            # Some Javtiful CDN URLs end in .svg even though the response is
            # video/mp4. Trust the ISO-BMFF file signature, not the URL suffix.
            if stream.format == "mp4":
                try:
                    with downloaded.open("rb") as media_file:
                        signature = media_file.read(12)
                    is_mp4 = len(signature) >= 8 and signature[4:8] == b"ftyp"
                except OSError:
                    is_mp4 = False
                if is_mp4 and downloaded.suffix.lower() != ".mp4":
                    target = downloaded.with_suffix(".mp4")
                    if target.exists():
                        target = downloaded.with_name(f"{downloaded.stem}.verified.mp4")
                    downloaded.replace(target)
                    return target
            return downloaded
        raise RuntimeError("yt-dlp completed without producing an output file.")
