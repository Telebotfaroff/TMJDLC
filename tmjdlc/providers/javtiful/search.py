"""Javtiful search results scraper."""
from __future__ import annotations

from io import BytesIO
import re
from urllib.parse import urlencode, urljoin, urlsplit

import requests
from bs4 import BeautifulSoup

BASE_URL = "https://javtiful.com"
VIDEO_RE = re.compile(r"^/video/(\d+)(?:[-/]|$)", re.I)


def _first_text(node, selectors: tuple[str, ...]) -> str:
    for selector in selectors:
        found = node.select_one(selector)
        if found:
            value = found.get("title") or found.get_text(" ", strip=True)
            if value:
                return str(value).strip()
    return ""


def parse_search_results(document: str, base_url: str = BASE_URL, current_page: int = 1) -> tuple[list[dict[str, str]], bool]:
    soup = BeautifulSoup(document, "lxml")
    results: list[dict[str, str]] = []
    seen: set[str] = set()
    for anchor in soup.select('a[href*="/video/"]'):
        href = anchor.get("href", "").strip()
        absolute = urljoin(base_url, href)
        parsed = urlsplit(absolute)
        match = VIDEO_RE.match(parsed.path)
        if parsed.hostname not in {"javtiful.com", "www.javtiful.com"} or not match:
            continue
        video_id = match.group(1)
        if video_id in seen:
            continue
        seen.add(video_id)
        card = anchor
        if not card.select_one("img"):
            for _ in range(4):
                parent = getattr(card, "parent", None)
                if parent is None or getattr(parent, "name", "") in {"body", "html"}:
                    break
                card = parent
                if card.select_one("img"):
                    break
        image = card.select_one("img") or anchor.select_one("img")
        thumbnail = ""
        if image:
            thumbnail = (
                image.get("data-src") or image.get("data-original")
                or image.get("data-lazy-src") or image.get("src") or ""
            ).strip()
            if thumbnail.startswith("//"):
                thumbnail = "https:" + thumbnail
            elif thumbnail:
                thumbnail = urljoin(BASE_URL, thumbnail)
        title = (
            anchor.get("title") or anchor.get("aria-label")
            or _first_text(card, ("h2", "h3", ".video-title", ".title", "[title]"))
            or (image.get("alt", "").strip() if image else "")
        )
        if not title:
            title = re.sub(r"[-_]+", " ", parsed.path.rsplit("/", 1)[-1]).strip().title()
        results.append({
            "video_id": video_id,
            "url": f"{BASE_URL}{parsed.path}",
            "title": title[:250],
            "thumbnail": thumbnail,
        })
    page_numbers = []
    for link in soup.select('a[href*="page="], a[rel="next"]'):
        href = link.get("href", "")
        page_match = re.search(r"[?&]page=(\d+)", href)
        if page_match:
            page_numbers.append(int(page_match.group(1)))
    has_next = bool(soup.select_one('a[rel="next"], .pagination .next, a.next')) or (
        bool(page_numbers) and max(page_numbers) > int(current_page)
    )
    return results, has_next


class JavtifulSearchScraper:
    def __init__(self, *, timeout: int = 25, session: requests.Session | None = None):
        self.timeout = timeout
        self.session = session or requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9",
        })

    def search(self, query: str, page: int = 1) -> tuple[list[dict[str, str]], bool]:
        query = query.strip()
        if not query:
            raise ValueError("Search keyword cannot be empty.")
        if not 1 <= int(page) <= 1000:
            raise ValueError("Invalid search page.")
        params = {"q": query}
        if int(page) > 1:
            params["page"] = str(int(page))
        response = self.session.get(
            f"{BASE_URL}/search?{urlencode(params)}", timeout=self.timeout
        )
        response.raise_for_status()
        return parse_search_results(response.text, response.url, current_page=int(page))

def fetch_thumbnail_bytes(url: str, *, timeout: int = 20, max_bytes: int = 8 * 1024 * 1024) -> bytes:
    """Download and validate a Javtiful result thumbnail before sending it to Telegram."""
    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Invalid thumbnail URL.")
    response = requests.get(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/125.0 Safari/537.36",
            "Referer": BASE_URL + "/",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        },
        timeout=timeout,
        stream=True,
    )
    response.raise_for_status()
    content_type = response.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
    if not content_type.startswith("image/"):
        raise ValueError(f"Thumbnail response is not an image ({content_type or 'unknown content type'}).")
    content_length = response.headers.get("Content-Length")
    if content_length and int(content_length) > max_bytes:
        raise ValueError("Thumbnail exceeds the 8 MiB limit.")
    chunks = bytearray()
    for chunk in response.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        chunks.extend(chunk)
        if len(chunks) > max_bytes:
            raise ValueError("Thumbnail exceeds the 8 MiB limit.")
    if not chunks:
        raise ValueError("Thumbnail response was empty.")
    return bytes(chunks)


def normalize_thumbnail_bytes(data: bytes) -> bytes:
    """Decode any supported source image and return Telegram-safe JPEG bytes."""
    if not data:
        raise ValueError("Thumbnail response was empty.")
    try:
        from PIL import Image, ImageOps
    except ImportError as exc:
        raise RuntimeError("Pillow is required to normalize search thumbnails.") from exc
    try:
        with Image.open(BytesIO(data)) as source:
            source.load()
            image = ImageOps.exif_transpose(source).convert("RGB")
            output = BytesIO()
            image.save(output, format="JPEG", quality=88, optimize=True)
            encoded = output.getvalue()
    except Exception as exc:
        raise ValueError(f"Thumbnail image could not be decoded: {type(exc).__name__}.") from exc
    if not encoded:
        raise ValueError("Thumbnail conversion produced an empty image.")
    return encoded
