from tmjdlc.downloaders import YtDlpStreamDownloader
from tmjdlc.providers.javtiful.stream_detector import StreamResult


def test_ytdlp_options_use_resolved_headers_and_fragment_concurrency(tmp_path):
    stream = StreamResult(
        post_url="https://javtiful.com/video/113371/dvmm-444",
        stream_url="https://cdn.example/index.m3u8?verify=secret",
        format="hls",
        quality=720,
        label="720p",
        fallback_url=None,
        duration_seconds=120,
        headers={"Referer": "https://javtiful.com/", "User-Agent": "test-agent"},
    )
    options = YtDlpStreamDownloader.build_options(
        stream, tmp_path, "DVMM-444", concurrent_fragments=3
    )
    assert options["http_headers"]["Referer"] == "https://javtiful.com/"
    assert options["concurrent_fragment_downloads"] == 3
    assert options["noplaylist"] is True
    assert options["outtmpl"].endswith("DVMM-444.%(ext)s")


def test_ytdlp_options_reject_unsafe_filename(tmp_path):
    stream = StreamResult(
        post_url="https://javtiful.com/video/113371/dvmm-444",
        stream_url="https://cdn.example/index.m3u8",
        format="hls",
        quality=720,
        label="720p",
        fallback_url=None,
        duration_seconds=None,
        headers={},
    )
    try:
        YtDlpStreamDownloader.build_options(stream, tmp_path, "../escape")
    except ValueError as exc:
        assert "plain file name" in str(exc)
    else:
        raise AssertionError("unsafe filename should be rejected")



def test_download_renames_mp4_content_with_misleading_svg_extension(tmp_path, monkeypatch):
    import sys
    import types

    output_file = tmp_path / "JAV-123.svg"

    class FakeYoutubeDL:
        def __init__(self, options):
            self.options = options

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def extract_info(self, url, download):
            assert download is True
            output_file.write_bytes(
                b"\\x00\\x00\\x00\\x20ftypisom\\x00\\x00\\x02\\x00"
            )
            return {"ext": "svg"}

        def prepare_filename(self, info):
            return str(output_file)

    monkeypatch.setitem(
        sys.modules,
        "yt_dlp",
        types.SimpleNamespace(YoutubeDL=FakeYoutubeDL),
    )
    stream = StreamResult(
        post_url="https://javtiful.com/video/123/example",
        stream_url="https://cdn.example/video.svg?token=temporary",
        format="mp4",
        quality=720,
        label="720p",
        fallback_url=None,
        duration_seconds=60,
        headers={"Referer": "https://javtiful.com/", "Cookie": "session=private"},
    )

    result = YtDlpStreamDownloader().download(stream, tmp_path, "JAV-123")

    assert result.name == "JAV-123.mp4"
    assert result.read_bytes()[4:8] == b"ftyp"
    assert not output_file.exists()
