# Javtiful Stream Detection and Download Guide

This document explains the current TMJDLC Javtiful download path: how the browser discovers the real media request, why the browser session headers matter, how the selected stream is handed to yt-dlp, and how the downloaded file is validated.

> **Implementation reference:** This guide describes the code on `main`. The main entry points are `scripts/detect_stream.py`, `tmjdlc/providers/javtiful/stream_detector.py`, and `tmjdlc/downloaders/yt_dlp.py`.

## 1. The important idea

TMJDLC does not guess a video URL from the Javtiful page HTML. It opens the actual video page in Chromium, activates the player, and observes the browser's network traffic.

That matters because the playable media URL can be:
- generated only after the player is activated;
- hosted on a CDN rather than `javtiful.com`;
- short-lived or signed;
- accessible only when the request carries the same cookies and headers as the browser session;
- labelled with a misleading URL suffix such as `.svg`, even though the response body is an MP4.

The browser-observed response is the source of truth. The URL extension alone is not.

## 2. End-to-end flow

```text
Telegram user sends a Javtiful post URL
                 |
                 v
       Javtiful provider / queue
                 |
                 v
  JavtifulStreamDetector.detect(post_url)
                 |
                 v
       scripts/detect_stream.py
                 |
                 v
    Launch Chromium with Playwright
                 |
                 v
       Open the actual post page
                 |
                 v
     Activate the Javtiful player
                 |
                 v
 Observe request + response network events
                 |
                 v
 Select successful media response and
 capture its URL, MIME type and request headers
                 |
                 v
 Write private resolved-stream.json
                 |
                 v
 Stream detector builds StreamResult
                 |
                 v
 yt-dlp downloads using captured headers
                 |
                 v
 Check file signature; rename real MP4
 if its filename extension is misleading
                 |
                 v
       Validate / upload / cleanup
```

The provider can resolve the stream again when a download attempt fails. This is important because signed media URLs and playback sessions can expire.

## 3. How the browser finds the stream

### 3.1 Navigate to a video post

The detector accepts an absolute HTTP(S) URL and validates that the hostname is `javtiful.com` or `www.javtiful.com` at the provider boundary.

Playwright launches Chromium and navigates with `wait_until="domcontentloaded"`. The detector then allows the player scripts to initialize.

Use a **specific video post URL**, not the Javtiful homepage or a model/channel listing URL, for a single-video download.

### 3.2 Keep the target page in control

The detector installs a navigation guard:
- external top-level document navigations are blocked;
- pop-up pages are closed;
- media requests to external CDN hosts are still allowed;
- if the final top-level page is no longer Javtiful, captured media is discarded.

This distinction is essential: the video may be served from another host, but the page that initiated playback must remain the intended Javtiful post.

### 3.3 Activate the player

The detector tries visible play controls in this order:

1. `.front-playback-start`
2. `.front-playback-start-center`
3. accessible Play buttons;
4. common player overlay controls;
5. the player container or video element.

It then repeats the Javtiful play-gate action in page JavaScript and requests muted playback on `#front-player` or the first video element. Muted playback helps avoid autoplay restrictions in headless Chromium.

Do not remove the second activation step casually: it mirrors the working Colab playback flow and can be necessary to trigger the real media request.

### 3.4 Observe requests and responses

Listeners are attached before navigation and playback. They record:
- HTTP(S) request URLs, methods and resource types;
- media-like requests and their response status;
- response `Content-Type`;
- request headers from the browser request;
- playback API responses and any source entries exposed by the page;
- failed requests and basic player state for diagnostics.

Media classification uses both URL suffixes and MIME types. Recognized formats include HLS (`.m3u8`), DASH (`.mpd`), MP4 (`.mp4` / `.m4v` or `video/mp4`), and WebM.

A playback API URL may be only an intermediate endpoint. When a successful final media response is available, the detector prefers that response and maps it back to the original full URL observed by Playwright.

### 3.5 Choose a source

The detector prioritizes HLS, then DASH, then direct MP4/M4V, then other supported media. If a preferred quality is supplied, it tries to match that quality; otherwise it uses the selected available source.

The resolved payload includes the media URL, MIME type, HTTP status, quality when known, duration when available, page URL, user agent, and the selected browser request headers.

## 4. Why captured headers are essential

A CDN URL can be valid but still fail when copied into a separate HTTP client. The browser may have obtained access using:
- a session `Cookie`;
- a `Referer` pointing to the Javtiful post;
- a browser `User-Agent`;
- other ordinary playback or authorization headers.

TMJDLC transfers the browser's request headers to the downloader through the private resolved-stream file. The stream detector preserves usable headers and supplies Referer and User-Agent fallbacks.

### Header filtering

Playwright can expose HTTP/2 pseudo-headers such as `:authority`, `:method`, and `:scheme`. These are protocol metadata, not normal HTTP header names. Passing them to a normal downloader can fail with errors such as:

```text
Invalid leading whitespace, reserved character(s), or return character(s)
in header name: ':Authority'
```

TMJDLC therefore accepts only valid RFC token header names and removes transport-managed headers such as:
- `host`, `content-length`, `connection`;
- `range`, `if-range`;
- `accept-encoding`;
- `transfer-encoding`, `te`, `trailer`, `upgrade`;
- `proxy-connection`.

The downloader should generate those transport details itself. Ordinary headers such as Cookie, Referer, User-Agent, and valid playback headers are retained.

**Do not remove the Cookie or Referer header as a generic cleanup step.** Doing so can turn a browser-successful stream into a 401/403 response.

## 5. Private handoff between detector and downloader

The Python provider runs the shared script as a subprocess. It creates a temporary directory and asks the script to write `resolved-stream.json` there.

This file is an internal handoff, not a user-facing artifact. It contains a short-lived signed URL and may contain session cookies or other request headers. The temporary directory is removed after the provider reads it.

Never:
- commit `resolved-stream.json`;
- upload it to GitHub Actions artifacts or a public file host;
- paste its contents into Telegram, issue reports, or public logs;
- print the full signed media URL or Cookie header.

The diagnostic report redacts common signed URL query parameters, but treat the entire local detector output directory as sensitive because request-header data can be present in its detailed media records.

## 6. Downloading with yt-dlp

The provider converts the resolved payload into a `StreamResult` containing:
- the Javtiful post URL;
- the direct stream URL;
- normalized media format and quality;
- duration when known;
- the captured HTTP headers.

`YtDlpStreamDownloader` passes those headers through yt-dlp's `http_headers` option. It enables retries, fragment retries, continued downloads, progress hooks, and concurrent fragment downloads. Optional aria2 acceleration can be enabled for direct MP4 downloads with `TMJDLC_USE_ARIA2=true` when aria2c is installed.

If the download fails, the exception is shortened and signed query strings are redacted before it is returned to the bot. The provider's retry path should resolve a fresh stream rather than blindly reusing an expired signed URL.

## 7. The misleading .svg extension: verify the file bytes

A real-world successful Javtiful test returned:

- HTTP status: `200`;
- response MIME type: `video/mp4`;
- downloaded size: approximately `2,144,373,900` bytes;
- URL/output suffix: `.svg`;
- first bytes: `00 00 00 20 66 74 79 70 69 73 6f 6d ...`.

The bytes at offsets 4–7 were `ftyp`, which is the ISO Base Media File Format (ISOBMFF) file-type box signature used by MP4-family files. The body was binary video data, not SVG/XML text.

That is why TMJDLC does not trust the URL suffix for this case. After yt-dlp finishes, the downloader reads the first 12 bytes. For a stream classified as MP4, it checks:

```python
with downloaded.open("rb") as media_file:
    signature = media_file.read(12)

is_mp4 = len(signature) >= 8 and signature[4:8] == b"ftyp"
```

If the signature is valid and the output suffix is not `.mp4`, the file is renamed to `.mp4`. If the target name already exists, a `.verified.mp4` name is used to avoid overwriting it.

This is a content-signature check, not a blind extension change. Do not rename every `.svg` download to MP4; only do so when the stream is classified as MP4 and the file signature confirms it.

## 8. How to run the detector manually

From the repository root, with the Python dependencies and Playwright Chromium installed:

```bash
python scripts/detect_stream.py \
  --url "https://javtiful.com/<actual-video-post>" \
  --output /tmp/tmjdcl-detection-report \
  --timeout 45 \
  --capture-seconds 20 \
  --resolved-output /tmp/tmjdcl-resolved-stream.json
```

The exact post URL is required. The output directory contains diagnostic JSON; the resolved JSON contains sensitive, temporary playback data and must stay private.

Useful options:
- `--timeout`: navigation/action timeout in seconds;
- `--capture-seconds`: how long to observe network requests after playback activation;
- `--quality`: preferred detected quality, if available;
- `--headed`: run a visible browser where a graphical display is available;
- `--resolved-output`: write the private downloader handoff file.

The TMJDLC provider invokes this same script automatically. You normally do not need to run the script manually when using the Telegram bot.

## 9. Colab workflow

1. Open the TMJDLC Colab notebook from the repository README.
2. Run the setup/dependency cells.
3. Make sure the runtime is using the latest `main` code before testing a recent detector fix.
4. Start the bot cell and keep the runtime active while the job is processing.
5. Send a direct Javtiful video post URL to the bot.
6. Watch the detector and download progress messages. Do not share raw resolved-stream data or cookies.
7. After a successful upload, TMJDLC can clean the local video file according to its cleanup setting.

If you update code while a bot process is already running, restart that process (and, when needed, the Colab runtime) so Python does not continue using already-imported old modules.

## 10. Troubleshooting

| Symptom | Likely cause | What to check |
|---|---|---|
| No media requests detected | Wrong page type, player did not start, or playback request did not occur | Use a direct video post URL; inspect the redacted detector report and player state |
| Browser sees a stream but downloader gets 403 | Signed URL expired or browser session headers were not carried over | Confirm the resolved payload includes ordinary Cookie/Referer/User-Agent headers; resolve again immediately before download |
| Header error mentions `:Authority` or another colon-prefixed name | HTTP/2 pseudo-header leaked into normal HTTP headers | Confirm the current main-branch header-name filter is present |
| Downloaded file is named `.svg` | CDN URL suffix does not describe the response body | Check MIME type and MP4 `ftyp` signature; the downloader should perform the verified rename |
| Detector takes longer than expected | Navigation, player startup and configured capture window all contribute | Check `--timeout` and `--capture-seconds`; do not shorten the capture window until early stream capture is implemented and tested |
| A retry still fails | The page/session may not be producing a fresh usable response | Inspect the latest redacted diagnostic report; ensure each retry runs a fresh detection instead of reusing an expired URL |

### Important timing detail

The current detector uses a fixed post-play capture window. The CLI default is 20 seconds, while the provider passes its configured capture duration (currently 15 seconds by default). This means a media response can arrive before the detector finishes waiting. Event-driven early exit is a separate optimization and should not be assumed to exist in this implementation.

## 11. Code map

| File | Responsibility |
|---|---|
| `scripts/detect_stream.py` | Chromium launch, page navigation, player activation, network listeners, media selection, redacted diagnostics and private resolved payload |
| `tmjdlc/providers/javtiful/stream_detector.py` | Runs the shared detector, reads the private payload, classifies the stream, filters headers and creates `StreamResult` |
| `tmjdlc/downloaders/yt_dlp.py` | Passes captured headers to yt-dlp, downloads the stream and verifies/renames MP4 content |
| `tmjdlc/models/stream.py` | Shared stream result model |
| `tests/test_ytdlp_downloader.py` | Regression coverage for MP4 content with a misleading extension |
| `tests/test_javtiful_stream_detector.py` | Regression coverage for HTTP/2 pseudo-header and transport-header filtering |

## 12. Maintenance checklist

When changing Javtiful detection, preserve these invariants:

- Attach network listeners before player activation.
- Use the actual post page as the Referer.
- Keep external CDN media requests enabled while blocking unexpected top-level navigations.
- Prefer a successful final media response over an intermediate playback API URL.
- Carry the browser's valid session headers into the downloader.
- Filter HTTP/2 pseudo-headers and transport-managed headers.
- Keep signed URLs and cookies out of public logs, artifacts and commits.
- Verify MP4 by its `ftyp` signature before correcting a misleading extension.
- Keep regression tests for header filtering and misleading MP4 extensions.
- Resolve a fresh stream after a failed attempt; do not assume signed URLs remain valid.

---

**Summary:** TMJDLC's reliable Javtiful path is browser playback capture → final media response + session headers → private stream handoff → yt-dlp download → MP4 signature verification. The key is to reuse the browser's request context and validate the downloaded bytes rather than trusting a CDN filename.
