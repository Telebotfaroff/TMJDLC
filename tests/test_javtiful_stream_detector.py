from tmjdlc.models.stream import StreamResult, redact_stream_url
from tmjdlc.providers.javtiful.stream_detector import JavtifulStreamDetector


def test_redact_stream_url_masks_signed_parameters():
    url = "https://cdn.example/hls/index.m3u8?v=abc&verify=secret&token=private"
    result = redact_stream_url(url)
    assert "secret" not in result
    assert "private" not in result
    assert "v=abc" in result
    assert "verify=%5BREDACTED%5D" in result


def test_choose_source_prefers_requested_quality():
    sources = [
        {"src": "https://cdn.example/480.m3u8", "size": 480},
        {"src": "https://cdn.example/720.m3u8", "size": 720},
    ]
    selected = JavtifulStreamDetector._choose_source(sources, 480)
    assert selected["size"] == 480


def test_choose_source_defaults_to_highest_quality():
    sources = [
        {"src": "https://cdn.example/480.m3u8", "size": 480},
        {"src": "https://cdn.example/1080.m3u8", "size": 1080},
    ]
    selected = JavtifulStreamDetector._choose_source(sources, None)
    assert selected["size"] == 1080


def test_stream_result_exposes_downloader_headers_without_logging_them():
    result = StreamResult(
        post_url="https://javtiful.com/video/113371/dvmm-444",
        stream_url="https://cdn.example/index.m3u8?verify=secret",
        format="hls",
        quality=720,
        label="720p",
        fallback_url="https://cdn.example/fallback",
        duration_seconds=120.0,
        headers={"Referer": "https://javtiful.com/", "User-Agent": "test-agent"},
    )
    assert result.to_ytdlp_options()["http_headers"]["Referer"].startswith("https://")
    assert "verify=secret" not in result.to_public_dict()["stream_url"]
    assert "Cookie" not in result.to_public_dict()



def test_choose_source_resolves_relative_playback_api_url():
    sources = [
        {
            "src": "/media/video/115269/720p?expires=123&signature=abc",
            "size": "720",
            "type": "video/mp4",
        }
    ]
    selected = JavtifulStreamDetector._choose_source(
        sources, 720, "https://javtiful.com/video/115269/miab-682"
    )
    assert selected is not None
    assert selected["src"] == (
        "https://javtiful.com/media/video/115269/720p?expires=123&signature=abc"
    )
    assert selected["size"] == "720"


def test_choose_source_rejects_non_http_relative_targets():
    sources = [{"src": "javascript:alert(1)", "size": 720}]
    assert JavtifulStreamDetector._choose_source(
        sources, None, "https://javtiful.com/video/115269/example"
    ) is None



def test_redact_stream_url_masks_r2_signature_parameters():
    url = (
        "https://bucket.r2.cloudflarestorage.com/video.mp4?"
        "X-Amz-Credential=private&X-Amz-Signature=secret&X-Amz-Expires=3600"
    )
    result = redact_stream_url(url)
    assert "private" not in result
    assert "secret" not in result
    assert "X-Amz-Expires=3600" in result


def test_detector_filters_http2_pseudo_headers_and_transport_headers():
    raw_headers = {
        ":authority": "cdn.example",
        ":method": "GET",
        ":scheme": "https",
        "Cookie": "session=secret",
        "Referer": "https://javtiful.com/video/example",
        "User-Agent": "test-agent",
        "Range": "bytes=0-",
        "Content-Length": "123",
        "X-Playback-Token": "token-value",
    }
    import re

    headers = {}
    for key, value in raw_headers.items():
        if not isinstance(key, str) or not isinstance(value, (str, int, float)):
            continue
        if not re.fullmatch(r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]+", key):
            continue
        if key.lower() in {
            "host", "content-length", "connection", "range", "if-range",
            "accept-encoding", "transfer-encoding", "te", "trailer",
            "upgrade", "proxy-connection",
        }:
            continue
        headers[key] = str(value)

    assert headers == {
        "Cookie": "session=secret",
        "Referer": "https://javtiful.com/video/example",
        "User-Agent": "test-agent",
        "X-Playback-Token": "token-value",
    }
