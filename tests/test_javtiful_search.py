from tmjdlc.providers.javtiful.search import parse_search_results


def test_parse_search_results_extracts_title_thumbnail_and_deduplicates():
    page = """
    <div class="video-item">
      <a href="/video/12345-pppe-465" title="PPPE-465 Sample Title">
        <img src="/covers/123.jpg" alt="PPPE-465 Sample Title">
      </a>
    </div>
    <div class="video-item"><a href="/video/12345-duplicate"><img src="/covers/dup.jpg"></a></div>
    <a href="/video/67890-other"><h3>Other Result</h3><img data-src="//cdn.example/678.jpg"></a>
    <div class="pagination"><a rel="next" href="/search?q=x&page=2">Next</a></div>
    """
    results, has_next = parse_search_results(page)
    assert len(results) == 2
    assert results[0]["video_id"] == "12345"
    assert results[0]["title"] == "PPPE-465 Sample Title"
    assert results[0]["thumbnail"] == "https://javtiful.com/covers/123.jpg"
    assert results[1]["thumbnail"] == "https://cdn.example/678.jpg"
    assert has_next is True


def test_pagination_only_reports_a_later_page():
    page = '<a href="/search?q=x&page=2">2</a><a href="/search?q=x&page=3">3</a>'
    assert parse_search_results(page, current_page=3)[1] is False


def test_parse_search_results_handles_empty_page():
    results, has_next = parse_search_results("<html><body>No results</body></html>")
    assert results == []
    assert has_next is False


def test_normalize_thumbnail_bytes_converts_png_to_jpeg():
    from io import BytesIO

    from PIL import Image

    from tmjdlc.providers.javtiful.search import normalize_thumbnail_bytes

    source = BytesIO()
    Image.new("RGBA", (12, 8), (255, 0, 0, 128)).save(source, format="PNG")
    result = normalize_thumbnail_bytes(source.getvalue())
    converted = Image.open(BytesIO(result))
    assert converted.format == "JPEG"
    assert converted.mode == "RGB"
    assert converted.size == (12, 8)


def test_normalize_thumbnail_bytes_rejects_invalid_image():
    import pytest

    from tmjdlc.providers.javtiful.search import normalize_thumbnail_bytes

    with pytest.raises(ValueError, match="could not be decoded"):
        normalize_thumbnail_bytes(b"not-an-image")
