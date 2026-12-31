"""URL ingest and image downloads stop at the byte cap, the redirect limit and the deadline (#588).

The network is faked at the transport (``http_requests``), names at the resolver (``fake_dns``), the documentation
ranges play the public internet (``public_net``), and a fake clock drives the deadline (``utils.monotonic``).
"""

from __future__ import annotations

import gzip
import io
import json
import logging
import re
from collections.abc import Callable, Iterator
from unittest.mock import patch

import httpx
import pytest

from knowledge_base import utils
from knowledge_base.exceptions import NotFoundError, ValidationError
from knowledge_base.ingest import ingest_text, remove_document
from knowledge_base.papers import register_paper
from knowledge_base.web import _extract_html_images, _keeps, _left_articles_warning, ingest_url
from tests.conftest import fake_embedding_provider

_URL = "https://page.example.test/start"
_ARTICLE = (
    "<html><head><title>Capped</title></head><body><article><h1>Attention</h1><p>"
    + "The dominant sequence transduction models are based on recurrent networks. " * 12
    + "</p></article></body></html>"
).encode()


class _Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(utils, "monotonic", fake)
    return fake


@pytest.fixture(autouse=True)
def _world(monkeypatch, fake_dns, public_net) -> Iterator[None]:
    monkeypatch.delenv("KNOWLEDGE_BASE_BROWSER")
    monkeypatch.delenv("KNOWLEDGE_BASE_VISION")
    fake_dns.update({"page.example.test": ["203.0.113.10"], "img.example.test": ["203.0.113.11"]})
    with fake_embedding_provider():
        yield


def _serve(http_requests, paths: dict[str, Callable[[], httpx.Response]], host: str = "page.example.test") -> None:
    http_requests.handlers[host] = lambda request: paths[request.url.path]()


def _redirect(location: str) -> Callable[[], httpx.Response]:
    return lambda: httpx.Response(302, headers={"location": location})


def _page(body: bytes = _ARTICLE, headers: dict[str, str] | None = None) -> Callable[[], httpx.Response]:
    """A streamed page: httpx decodes a bytes body when the response is built, a real response only as it is read."""
    return lambda: httpx.Response(200, content=iter([body]), headers={"content-type": "text/html", **(headers or {})})


def _chain(hops: int) -> dict[str, Callable[[], httpx.Response]]:
    """``/start`` then ``hops`` redirects in all, the last one landing on ``/article``."""
    paths = [f"/r{i}" for i in range(1, hops)]
    stops = ["/start", *paths]
    routes = {stop: _redirect(nxt) for stop, nxt in zip(stops, [*paths, "/article"], strict=True)}
    return {**routes, "/article": _page()}


def _chunks(conn) -> int:
    return conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]


class _Endless:
    """An endless body of ``size``-byte chunks; ``drawn`` counts the chunks read, ``tick`` runs before each."""

    def __init__(self, size: int = 1024, tick: Callable[[], None] = lambda: None) -> None:
        self.size, self.tick, self.drawn = size, tick, 0

    def __iter__(self) -> Iterator[bytes]:
        while True:
            self.tick()
            self.drawn += 1
            yield b"x" * self.size


def test_a_body_of_exactly_the_cap_is_ingested(kb_conn, http_requests, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_BYTES", str(len(_ARTICLE)))
    _serve(http_requests, {"/start": _page()})
    assert ingest_url(kb_conn, _URL)["chunks_added"] >= 1


def test_a_body_over_the_cap_is_refused_and_nothing_is_stored(kb_conn, http_requests, monkeypatch):
    cap = len(_ARTICLE) - 1
    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_BYTES", str(cap))
    _serve(http_requests, {"/start": _page()})
    with pytest.raises(ValidationError) as refused:
        ingest_url(kb_conn, _URL)
    assert str(refused.value) == (
        f"Failed to fetch {_URL}: the response is over the {cap}-byte cap (KNOWLEDGE_BASE_FETCH_MAX_BYTES)"
    )
    assert _chunks(kb_conn) == 0


def test_an_endless_body_is_not_read_past_the_cap(kb_conn, http_requests, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_BYTES", "4096")
    body = _Endless(1024)
    http_requests.handlers["page.example.test"] = lambda request: httpx.Response(200, content=body)
    with pytest.raises(ValidationError, match="4096-byte cap"):
        ingest_url(kb_conn, _URL)
    assert body.drawn <= 4096 // 1024 + 1


def test_redirects_up_to_the_limit_are_followed(kb_conn, http_requests, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_REDIRECTS", "2")
    _serve(http_requests, _chain(2))
    assert ingest_url(kb_conn, _URL)["chunks_added"] >= 1
    assert len(http_requests) == 3


def test_a_redirect_past_the_limit_is_refused_and_not_sent(kb_conn, http_requests, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_REDIRECTS", "2")
    _serve(http_requests, _chain(3))
    with pytest.raises(ValidationError) as refused:
        ingest_url(kb_conn, _URL)
    assert str(refused.value) == f"Failed to fetch {_URL}: more than 2 redirects (KNOWLEDGE_BASE_FETCH_MAX_REDIRECTS)"
    assert len(http_requests) == 3
    assert _chunks(kb_conn) == 0


def test_no_redirect_is_followed_at_zero(kb_conn, http_requests, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_REDIRECTS", "0")
    _serve(http_requests, _chain(1))
    with pytest.raises(ValidationError, match="more than 0 redirects"):
        ingest_url(kb_conn, _URL)
    assert len(http_requests) == 1


def test_the_default_follows_five_redirects_and_refuses_a_sixth(kb_conn, http_requests):
    _serve(http_requests, _chain(5))
    assert ingest_url(kb_conn, _URL)["chunks_added"] >= 1
    assert len(http_requests) == 6

    http_requests.clear()
    _serve(http_requests, _chain(6))
    with pytest.raises(ValidationError, match="more than 5 redirects"):
        ingest_url(kb_conn, _URL)
    assert len(http_requests) == 6


def test_a_redirect_body_is_never_read(kb_conn, http_requests):
    body = _Endless()
    _serve(
        http_requests,
        {
            "/start": lambda: httpx.Response(302, headers={"location": "/article"}, content=body),
            "/article": _page(),
        },
    )
    assert ingest_url(kb_conn, _URL)["chunks_added"] >= 1
    assert body.drawn == 0


def test_a_slow_drip_stops_at_the_deadline(kb_conn, http_requests, clock):
    def _tick() -> None:
        clock.now += 7

    body = _Endless(10, _tick)
    http_requests.handlers["page.example.test"] = lambda request: httpx.Response(200, content=body)
    with pytest.raises(ValidationError) as refused:
        ingest_url(kb_conn, _URL)
    assert str(refused.value) == (
        f"Failed to fetch {_URL}: not done within the 60 s deadline (KNOWLEDGE_BASE_FETCH_DEADLINE)"
    )
    assert body.drawn == 9  # 63 s: the first chunk past 60 s
    assert _chunks(kb_conn) == 0


def test_an_empty_answer_after_the_deadline_is_refused(kb_conn, http_requests, clock):
    def _late(request: httpx.Request) -> httpx.Response:
        clock.now += 61
        return httpx.Response(200, content=b"")

    http_requests.handlers["page.example.test"] = _late
    with pytest.raises(ValidationError, match="60 s deadline"):
        ingest_url(kb_conn, _URL)


def test_every_hop_asks_for_an_uncompressed_body(kb_conn, http_requests):
    _serve(http_requests, _chain(2))
    ingest_url(kb_conn, _URL)
    assert [request.headers["accept-encoding"] for request in http_requests] == ["identity"] * 3


def test_a_gzip_body_is_decoded_and_its_decoded_size_counts(kb_conn, http_requests, monkeypatch):
    _serve(http_requests, {"/start": _page(gzip.compress(_ARTICLE), headers={"content-encoding": "gzip"})})
    assert ingest_url(kb_conn, _URL)["chunks_added"] >= 1

    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_BYTES", "4096")
    bomb = gzip.compress(b" " * 100_000)
    assert len(bomb) < 4096
    _serve(http_requests, {"/start": _page(bomb, headers={"content-encoding": "gzip"})})
    with pytest.raises(ValidationError, match="4096-byte cap"):
        ingest_url(kb_conn, _URL)


def test_an_identity_encoding_is_read_as_is(kb_conn, http_requests):
    _serve(http_requests, {"/start": _page(headers={"content-encoding": "identity"})})
    assert ingest_url(kb_conn, _URL)["chunks_added"] >= 1


@pytest.mark.parametrize("encoding", ["gzip, gzip", "gzip, identity", "identity, gzip", "br", "x-gzip"])
def test_a_stacked_or_unknown_encoding_is_refused(kb_conn, http_requests, encoding):
    _serve(http_requests, {"/start": _page(headers={"content-encoding": encoding})})
    with pytest.raises(ValidationError) as refused:
        ingest_url(kb_conn, _URL)
    assert str(refused.value) == f"Failed to fetch {_URL}: unsupported Content-Encoding {encoding!r}"


def test_an_http_error_keeps_its_message(kb_conn, http_requests):
    http_requests.handlers["page.example.test"] = lambda request: httpx.Response(404)
    with pytest.raises(ValidationError, match=rf"^Failed to fetch {_URL}: Client error '404 Not Found'"):
        ingest_url(kb_conn, _URL)


def _png() -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (200, 200), color=(128, 128, 128)).save(buf, format="PNG")
    return buf.getvalue()


def test_images_are_downloaded_under_the_same_limits(kb_conn, http_requests, monkeypatch, clock, caplog):
    png = _png()
    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_BYTES", str(len(png)))
    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_REDIRECTS", "1")

    def _tick() -> None:
        clock.now += 7

    _serve(
        http_requests,
        {
            "/ok.png": lambda: httpx.Response(200, content=iter([png])),
            "/big.png": lambda: httpx.Response(200, content=iter([png + b"x"])),
            "/far.png": _redirect("/r1"),
            "/r1": _redirect("/ok.png"),
            "/drip.png": lambda: httpx.Response(200, content=_Endless(10, _tick)),
        },
        host="img.example.test",
    )
    names = ("ok", "big", "far", "drip")
    html = (
        "<html><body>"
        + "".join(
            f'<img src="https://img.example.test/{name}.png" width="800" height="600" alt="Chart {name}">'
            for name in names
        )
        + "</body></html>"
    )
    figure = [{"description": "A chart.", "figure_type": "chart", "title": "Chart"}]

    with (
        patch("knowledge_base.vision._get_vision_config", return_value={"base_url": "x", "model": "m"}),
        patch("knowledge_base.vision._vision_call", return_value=figure) as vision_call,
        caplog.at_level(logging.WARNING, logger="knowledge_base.web"),
    ):
        added = _extract_html_images(kb_conn, html, source_url="https://page.example.test/a")

    assert added == 1
    assert vision_call.call_count == 1
    row = kb_conn.execute("SELECT metadata FROM passages WHERE source_type = 'figure'").fetchone()
    assert json.loads(row["metadata"])["image_url"] == "https://img.example.test/ok.png"
    warned = " ".join(record.getMessage() for record in caplog.records)
    for name in ("big", "far", "drip"):
        assert f"https://img.example.test/{name}.png" in warned


def test_a_body_in_tiny_chunks_costs_about_its_own_size(http_requests):
    import tracemalloc

    from knowledge_base.utils import egress_client
    from knowledge_base.web import _fetch

    size = 1024 * 1024
    http_requests.handlers["page.example.test"] = lambda request: httpx.Response(
        200, content=(b"xx" for _ in range(size // 2))
    )
    with egress_client(floor=True) as client:
        tracemalloc.start()
        try:
            body = _fetch(client, _URL).body
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    assert len(body) == size
    assert peak < 4 * size  # one list item per 2-byte chunk would cost about 25 times the body


def test_the_redirect_limit_holds_for_a_client_that_follows_redirects(http_requests, monkeypatch):
    from knowledge_base.web import _fetch

    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_REDIRECTS", "0")
    _serve(http_requests, _chain(1))
    with httpx.Client(follow_redirects=True) as client, pytest.raises(ValidationError, match="more than 0 redirects"):
        _fetch(client, _URL)
    assert len(http_requests) == 1


@pytest.mark.parametrize("charset", ["base64", "rot13", "idna", "undefined", "no-such-charset"])
def test_a_charset_that_is_no_text_encoding_reads_as_utf8(kb_conn, http_requests, charset):
    _serve(http_requests, {"/start": _page(headers={"content-type": f"text/html; charset={charset}"})})
    assert ingest_url(kb_conn, _URL)["chunks_added"] >= 1


_FRENCH = "<p>Le modèle mémorise l’état caché déjà lu, à l’étape où il dépasse 5 €.</p>" * 12


def _french(head: str) -> str:
    article = f"<article><h1>Mémoire</h1>{_FRENCH}</article>"
    return f"<html><head><title>Mémoire</title>{head}</head><body>{article}</body></html>"


def _stored(conn) -> str:
    return " ".join(row["content"] for row in conn.execute("SELECT content FROM passages"))


@pytest.mark.parametrize(
    ("header", "head", "written"),
    [
        ("text/html", '<meta charset="windows-1252">', "cp1252"),
        ("text/html", "<META content='text/html; charset=ISO-8859-1' http-equiv=Content-Type>", "cp1252"),
        ("text/html; charset=iso-8859-1", "", "cp1252"),
        ("text/html; charset=utf-8", '<meta charset="windows-1252">', "utf-8"),
        ("text/html; charset=no-such-charset", '<meta charset="windows-1252">', "cp1252"),
        ("text/html; charset=utf-16", "", "utf-16"),
        ("text/html", '<meta charset="utf-16">', "utf-8"),
        ("text/html", '<meta charset="no-such-charset">', "utf-8"),
        ("text/html", '<meta charset="windows-1252">', "utf-8"),
        ("text/html", '<meta charset="no-such-charset"><meta charset="windows-1252">', "cp1252"),
        ("text/html", '<meta charset="utf-16"><meta charset="windows-1252">', "cp1252"),
        ("text/html", "", "utf-8"),
    ],
    ids=[
        "meta",
        "http-equiv",
        "latin-1 as browsers read it",
        "the header first",
        "a header that names nothing",
        "utf-16 by the header",
        "a meta that cannot be",
        "a meta that names nothing",
        "a meta left from before",
        "the first meta that names something",
        "the first meta that can be",
        "nothing",
    ],
)
def test_a_page_is_read_in_the_character_set_that_it_names(kb_conn, http_requests, header, head, written):
    """#882: with a header that names none, the one inside the HTML was not looked at."""
    _serve(http_requests, {"/start": _page(_french(head).encode(written), {"content-type": header})})
    result = ingest_url(kb_conn, _URL)

    assert "déjà lu, à l’étape où il dépasse 5 €." in _stored(kb_conn)
    assert result["title"] == "Mémoire" and "warning" not in result


def test_a_page_with_broken_characters_says_so(kb_conn, http_requests):
    _serve(http_requests, {"/start": _page(_french("").encode("cp1252"), {"content-type": "text/html"})})
    result = ingest_url(kb_conn, _URL)

    broken = "\ufffd"
    assert re.fullmatch(
        r"the text taken from this page holds [\d,]+ broken characters \(�\), most often because the page names no "
        r"character set, or a wrong one\. Words that hold one are not found by a search\. ingest_text stores a text "
        r"that you pass in\.",
        result["warning"],
    )
    assert result["chunks_added"] >= 1 and broken in _stored(kb_conn)


def test_a_character_set_named_after_the_first_bytes_is_not_looked_for(kb_conn, http_requests):
    """A page about HTML may show such a tag in its text."""
    page = _french("<!--" + " " * 5000 + '--><meta charset="windows-1252">').encode("cp1252")
    _serve(http_requests, {"/start": _page(page, {"content-type": "text/html"})})
    assert "broken characters" in ingest_url(kb_conn, _URL)["warning"]


@pytest.mark.parametrize(
    "head",
    [
        '<!-- <meta charset="shift_jis"> -->',
        "<script>s = '<meta charset=\"shift_jis\">'</script >",
        '<style>/* <meta charset="shift_jis"> */</style>',
        '<title>Le <meta charset="shift_jis"> en HTML</title>',
        '<textarea><meta charset="shift_jis"></textarea>',
        "<metadata charset=shift_jis>",
        "<meta-data charset=shift_jis>",
        '<meta name="description" content="Example charset=shift_jis">',
        '<me<!-- x -->ta charset="shift_jis">',
        "<meta charset='a\0b'>",
    ],
    ids=[
        "comment",
        "script",
        "style",
        "title",
        "textarea",
        "metadata",
        "meta-data",
        "description",
        "in two pieces",
        "a NUL",
    ],
)
def test_a_tag_that_is_none_names_no_character_set(kb_conn, http_requests, head):
    page = _french(head + '<meta charset="windows-1252">').encode("cp1252")
    _serve(http_requests, {"/start": _page(page, {"content-type": "text/html"})})
    ingest_url(kb_conn, _URL)
    assert "déjà lu, à l’étape où il dépasse 5 €." in _stored(kb_conn)


_LINES = "\n\n".join(f"The memory of step {n} keeps what the query asks, déjà lu." for n in range(60))
_README = f"""<h1 align="center">A library</h1>

# Use

{_LINES}

```python
def first(a, b):
    if a < b and b > 0:
        return a
```

| name | value |
| --- | --- |
| width | 3 |
"""


@pytest.mark.parametrize(
    ("kind", "body"),
    [
        ("text/markdown; charset=utf-8", _README.encode()),
        ("text/plain", _README.encode()),
        ("Text/Plain", b"\xef\xbb\xbf" + _README.encode()),
        ("text/plain; charset=utf-16", _README.encode("utf-16")),
        ("text/plain", _README.encode("cp1252").replace(b"# Use", b'# Use <meta charset="windows-1252">')),
        ("text/x-markdown", _README.encode()),
    ],
    ids=["markdown", "plain", "a byte order mark", "utf-16 by the header", "its own set", "the older name"],
)
def test_a_text_file_is_stored_as_it_comes(kb_conn, http_requests, kind, body):
    """#885: the HTML reader took a part of it, or nothing."""
    _serve(http_requests, {"/start": _page(body, {"content-type": kind})})
    result = ingest_url(kb_conn, _URL)

    stored = "".join(row["content"] for row in kb_conn.execute("SELECT content FROM passages ORDER BY chunk_index"))
    for part in ("The memory of step 0 ", "The memory of step 59 ", "déjà lu", "\n        return a\n", "| width | 3 |"):
        assert part in stored
    assert stored.startswith('<h1 align="center">') and "warning" not in result and not result["title"]
    assert (result["source_type"], result["revision"]) == ("web", 1) and result["words"] > 600


@pytest.mark.parametrize(
    "start",
    [
        "\n<!-- made by hand -->\n<!DOCTYPE html>",
        '<?xml version="1.0" encoding="UTF-8"?>\n<!DOCTYPE html PUBLIC "-//W3C//DTD XHTML 1.0 Strict//EN" "x">',
        "<head><title>Capped</title></head><body>",
    ],
    ids=["a comment before it", "xhtml", "without its first tag"],
)
def test_a_page_sent_as_plain_text_is_read_as_a_page(kb_conn, http_requests, start):
    page = start.encode() + _ARTICLE.removeprefix(b"<html><head><title>Capped</title></head><body>")
    _serve(http_requests, {"/start": _page(page, {"content-type": "text/plain"})})
    result = ingest_url(kb_conn, _URL)
    assert result["title"] and "<p>" not in _stored(kb_conn)


def test_a_text_file_is_never_said_to_be_stored_in_part(kb_conn, http_requests):
    """Read as a page, its tags would part what is one word as it stands."""
    body = "".join(f"<p>word{n}</p>" for n in range(300)).encode()
    _serve(http_requests, {"/start": _page(body, {"content-type": "text/plain"})})
    assert "warning" not in ingest_url(kb_conn, _URL)


def test_a_file_of_comments_is_told_from_a_page_in_time(kb_conn, http_requests):
    body = b"<!-- a -->" * 5000 + b" the end"
    _serve(http_requests, {"/start": _page(body, {"content-type": "text/plain"})})
    assert ingest_url(kb_conn, _URL)["words"] == 10_003


@pytest.mark.parametrize(
    "body",
    [b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + bytes(range(256)) * 20, _README.encode("utf-16")],
    ids=["an image", "utf-16 that no header names"],
)
def test_a_binary_file_sent_as_text_is_refused(kb_conn, http_requests, body):
    _serve(http_requests, {"/start": _page(body, {"content-type": "text/plain"})})
    with pytest.raises(ValidationError, match=r"Failed to read https://page\.example\.test/start: .* holds NUL"):
        ingest_url(kb_conn, _URL)
    assert _stored(kb_conn) == ""


def test_markdown_sent_as_html_says_that_nothing_was_found(kb_conn, http_requests):
    _serve(http_requests, {"/start": _page(_LINES.encode(), {"content-type": "text/html"})})
    result = ingest_url(kb_conn, _URL)
    assert result["chunks_added"] == 0 and "no text was found in this page" in result["warning"]


def test_a_text_file_keeps_the_limits_and_the_guard_of_a_page(kb_conn, http_requests, monkeypatch):
    kind = {"content-type": "text/plain"}
    _serve(http_requests, {"/start": _page(_README.encode(), kind)})
    ingest_url(kb_conn, _URL)
    _serve(http_requests, {"/start": _page(b"Moved.", kind)})
    assert "nothing was changed" in ingest_url(kb_conn, _URL)["warning"]
    _serve(http_requests, {"/start": _page(b" \n", kind)})
    assert ingest_url(kb_conn, _URL)["warning"] == (
        "the page's text was not stored: no text was found in this page. The text stored from it earlier stays."
    )
    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_BYTES", "100")
    _serve(http_requests, {"/start": _page(_README.encode(), kind)})
    with pytest.raises(ValidationError, match="over the 100-byte cap"):
        ingest_url(kb_conn, _URL)


@pytest.mark.parametrize("start", ["<!--", "<script>"])
def test_a_tag_in_what_the_first_bytes_do_not_close_names_none(kb_conn, http_requests, start):
    end = {"<!--": "-->", "<script>": "</script>"}[start]
    page = _french(f'{start}<meta charset="shift_jis">{" " * 5000}{end}').encode("cp1252")
    _serve(http_requests, {"/start": _page(page, {"content-type": "text/html"})})
    result = ingest_url(kb_conn, _URL)
    assert "broken characters" in result["warning"] and "Le mod\ufffdle" in _stored(kb_conn)


@pytest.mark.parametrize("url", ["https://page.example.test:abc/", "https://page.example.test/\x00", "http://[::1/"])
def test_an_invalid_url_is_a_validation_error(kb_conn, http_requests, url):
    with pytest.raises(ValidationError):
        ingest_url(kb_conn, url)
    assert http_requests == []


@pytest.mark.parametrize("charset", ["punycode", "idna"])
def test_a_hostname_codec_charset_reads_the_page_as_utf8(kb_conn, http_requests, charset):
    # punycode decodes a run of digits in quadratic time, after the fetch and outside its deadline
    _serve(http_requests, {"/start": _page(headers={"content-type": f"text/html; charset={charset}"})})
    assert ingest_url(kb_conn, _URL)["chunks_added"] >= 1


# --- formulas, code and captions (#893) ---

_PROSE = " ".join(f"The network keeps the state of step {n} and reads it when a query asks." for n in range(20))


def _read(kb_conn, http_requests, inner: str, prose: str = f"<p>{_PROSE}</p>") -> str:
    """What is stored of a page that holds *inner* between two paragraphs."""
    page = f"<html><body><article><h1>Memory</h1>{prose}{inner}<p>The end of it.</p></article></body></html>"
    _serve(http_requests, {"/start": _page(page.encode(), {"content-type": "text/html; charset=utf-8"})})
    ingest_url(kb_conn, _URL)
    return _stored(kb_conn)


@pytest.mark.parametrize("place", [0, 5, 11])
def test_a_line_that_is_gone_is_noticed(place):
    lines = [f"Step {n} keeps what the query asks, déjà lu, and reads it again." for n in range(12)]
    added = [
        x
        for n, line in enumerate(lines)
        for x in (line.replace("query", "query (added)"), f"Added after {n}: {line[7:]}")
    ]
    assert _keeps("\n".join(added), "\n".join(lines))
    assert not _keeps("\n".join(x for x in added if not x.startswith(f"Step {place} ")), "\n".join(lines))


_TEX = '<annotation encoding="application/x-tex">E=mc^{2}</annotation>'


@pytest.mark.parametrize(
    ("formula", "stored"),
    [
        ('<math alttext="E=mc^{2}"><mi>E</mi><mo>=</mo><mi>m</mi></math>', "$E=mc^{2}$"),
        (f"<math><semantics><mrow><mi>E</mi><mo>=</mo></mrow>{_TEX}</semantics></math>", "$E=mc^{2}$"),
        (f'<math alttext="E is m times c squared"><semantics><mi>E</mi>{_TEX}</semantics></math>', "$E=mc^{2}$"),
        (
            '<math alttext="E=mc^{2}"><mi>E</mi><annotation encoding="text/plain">energy</annotation>'
            '<annotation encoding="TeX"> </annotation></math>',
            "$E=mc^{2}$",
        ),
        ('<math alttext="a\n  +b"><mi>a</mi></math>', "$a +b$"),
        ("<math><mi>E</mi><mo>=</mo><mn>2</mn></math>", "E=2"),
        (
            '<math><semantics><mi>E</mi><annotation encoding="StarMath 5.0">size 12 E</annotation></semantics></math>',
            "E",
        ),
    ],
    ids=[
        "its alternative text",
        "its annotation",
        "both",
        "a plain annotation and an empty one",
        "over two lines",
        "letters alone",
        "another language",
    ],
)
def test_a_formula_of_a_page_is_stored_where_it_stands(kb_conn, http_requests, formula, stored):
    assert f"We set {stored} here, and go on." in _read(
        kb_conn, http_requests, f"<p>We set {formula} here, and go on.</p>"
    )


def test_a_formula_on_a_line_of_its_own_is_apart_from_the_words_around_it(kb_conn, http_requests):
    inner = '<p>We set<math display="block" alttext="E"></math>here, with<math><mi>m</mi></math>so.</p>'
    assert "We set $E$ here, with m so." in _read(kb_conn, http_requests, inner)


_CODE = "def f(x):\n   if  x:\n\treturn 1\n\n return 0"


@pytest.mark.parametrize(
    "block",
    [
        f"<pre>{_CODE}</pre>",
        f"<pre><code>{_CODE}</code></pre>",
        "<pre>" + _CODE.replace("\n", "<br>") + "</pre>",
        "<pre><button>Copy</button><span></span><span class='k'>def</span> <span>f(x):</span>\n"
        + _CODE.split("\n", 1)[1]
        + "</pre>",
    ],
    ids=["bare", "code inside", "broken by tags", "coloured, with a button"],
)
def test_code_of_a_page_keeps_its_lines_and_blanks(kb_conn, http_requests, block):
    stored = _read(kb_conn, http_requests, f"{block}<p>Its tail.</p>")
    assert _CODE in stored and "Copy" not in stored and "Its tail." in stored


@pytest.mark.parametrize(
    "block",
    [
        "<div>a = 1</div><div>b = 2</div><div>c = 3</div>",
        "<div>a = 1</div>\n<div>b = 2\n</div><div>c = 3</div>\n",
        "<div>a = 1</div><div>b = 2</div>c = 3",
    ],
    ids=["nothing between them", "some line ends between them", "the last one bare"],
)
def test_code_with_an_element_for_each_line_keeps_its_lines(kb_conn, http_requests, block):
    assert "\na = 1\nb = 2\nc = 3\n" in _read(kb_conn, http_requests, f"<pre>{block}</pre>")


def test_an_element_without_text_is_an_empty_line_of_code(kb_conn, http_requests):
    block = (
        "<pre><div>a = 1</div><div></div><div><br></div><div>b = 2</div><div> </div><div>c = 3</div><div></div></pre>"
    )
    assert "\na = 1\n\n\nb = 2\n \nc = 3\nThe end" in _read(kb_conn, http_requests, block)


def test_code_keeps_the_blank_that_it_begins_with(kb_conn, http_requests):
    assert "\n x = 1\n   y = 2\n" in _read(kb_conn, http_requests, "<pre> x = 1\n   y = 2</pre>")


@pytest.mark.parametrize("written", ["{}", "&#{};"], ids=["as they are", "as references"])
def test_a_page_that_holds_the_signs_for_blanks_keeps_them_and_its_code(kb_conn, http_requests, written):
    signs = "".join(written.format(chr(n) if written == "{}" else n) for n in range(0x2800, 0x2808))
    stored = _read(kb_conn, http_requests, f"<p>In Braille: {signs}.</p><pre>{_CODE}</pre>")
    assert "In Braille: \u2800\u2801\u2802\u2803\u2804\u2805\u2806\u2807." in stored and _CODE in stored


def test_a_page_with_every_sign_for_blanks_keeps_them(kb_conn, http_requests):
    braille = "".join(map(chr, range(0x2800, 0x2900)))
    assert braille in _read(kb_conn, http_requests, f"<p>{braille}</p><pre>a = 1</pre>")


def test_the_captions_of_a_page_are_stored_in_their_order(kb_conn, http_requests):
    parts = "".join(
        f"<figure><img src='{n}.png'><figcaption class='caption'>Part {n}.</figcaption></figure>" for n in "ab"
    )
    cells = "<table><tr><td>71.5</td><td>2</td></tr></table>"
    table = f"<figure><figcaption class='caption'>Table 1: scores.</figcaption>{cells}</figure>"
    stored = _read(
        kb_conn, http_requests, f"<figure>{parts}<figcaption>Figure 1: both parts.</figcaption></figure>{table}"
    )
    places = [
        stored.index(x) for x in ("Part a.", "Part b.", "Figure 1: both parts.", "Table 1: scores.", "71.5", "The end")
    ]
    assert places == sorted(places)
    assert "\nPart a.\n" in stored


@pytest.mark.parametrize(
    "figure",
    [
        "<figure hidden><figcaption>A draft's note.</figcaption></figure>",
        "<figure><figure aria-hidden='true'><figcaption>A draft's note.</figcaption></figure></figure>",
        "<figure><figcaption hidden>A draft's note.</figcaption></figure>",
        "<figure><figcaption style='display: none'>A draft's note.</figcaption></figure>",
        "<figure><figcaption aria-hidden='true'>A draft's note.</figcaption></figure>",
        "<pre style='display: none'>A draft's note.</pre>",
        "<pre>print(1)<span style='display: none'># a draft</span></pre>",
        "<pre><code>print(1)<span aria-hidden='true'># a draft</span></code></pre>",
        "<figure><figcaption>The gate. <span hidden>A draft's note.</span></figcaption></figure>",
        "<figure><figcaption>The gate. <button>Copy the draft</button></figcaption></figure>",
        "<p>We set <span style='display: none'><math alttext='draft'><mi>d</mi></math></span> here.</p>",
        "<p>We set <span class='math' style='display: none'>a draft: <math alttext='x'></math></span> here.</p>",
    ],
    ids=[
        "hidden",
        "inside another",
        "the caption alone",
        "by its style",
        "from readers aloud",
        "code",
        "in code",
        "in code from readers aloud",
        "in a caption",
        "a button",
        "a formula",
        "words beside one",
    ],
)
def test_what_a_page_hides_stays_out(kb_conn, http_requests, figure):
    assert "draft" not in _read(kb_conn, http_requests, figure)


@pytest.mark.parametrize(
    "caption",
    [
        "<figcaption><div>The gate</div><div>at night.</div></figcaption>",
        "<figcaption>The gate<h4>at</h4>night.</figcaption>",
        "<figcaption class='caption'><div class='image-caption'><p>The gate at night.</p></div></figcaption>",
        "<figcaption><span class='caption__text'>The gate at</span> <span class='credit'>night.</span></figcaption>",
    ],
    ids=["in blocks", "with a heading", "in a class of its own", "in spans"],
)
def test_a_caption_is_kept_however_it_is_wrapped(kb_conn, http_requests, caption):
    assert "\nThe gate at night.\n" in _read(
        kb_conn, http_requests, f"<figure class='wp-caption'><img src='a.png'>{caption}</figure>"
    )


@pytest.mark.parametrize(
    "block",
    [
        f"<figure class='highlight'><pre><code>{_CODE}</code></pre></figure>",
        f"<figure><figcaption>a.py</figcaption><pre><code>{_CODE}</code></pre></figure>",
        "<figure class='highlight'><pre><code><table><tr><td><pre>1\n2</pre></td>"
        f"<td><pre>{_CODE}</pre></td></tr></table></code></pre></figure>",
        f"<pre>{_CODE.replace(' ', '&nbsp;')}</pre>",
    ],
    ids=["in a figure", "with a caption", "beside its line numbers", "with fixed blanks"],
)
def test_code_is_kept_where_blogs_put_it(kb_conn, http_requests, block):
    assert _CODE in _read(kb_conn, http_requests, block)


def test_a_formula_that_a_wiki_hides_behind_its_picture_is_kept(kb_conn, http_requests):
    formula = '<math alttext="E=mc^{2}"><mi>E</mi></math>'
    formula = f'<span class="mwe-math-mathml-inline" style="display: none;">{formula}</span><img src="e.svg">'
    assert "We set $E=mc^{2}$ here." in _read(kb_conn, http_requests, f"<p>We set <span>{formula}</span> here.</p>")


@pytest.mark.parametrize("block", ["<div>{}</div>", "<span>{}</span>"])
def test_a_formula_outside_a_paragraph_is_one(kb_conn, http_requests, block):
    formula = block.format('<math display="block" alttext="E=1"></math>')
    assert "\n$E=1$\nAnd then." in _read(kb_conn, http_requests, f"{formula}<p>And then.</p>")


@pytest.mark.parametrize(
    ("inner", "stored"),
    [
        ("<pre>/* a */\n\x0c\nint x;</pre>", "/* a */\n\nint x;"),
        ("<p>We set <math alttext='a&#1;b'></math> here.</p>", "We set $ab$ here."),
    ],
    ids=["a form feed", "a formula"],
)
def test_a_control_character_does_not_cost_the_page(kb_conn, http_requests, inner, stored):
    assert stored in _read(kb_conn, http_requests, inner)


_LEFT_OUT = "formulas, captions and the form of code may be missing from the stored text: compare it with the page."


@pytest.mark.parametrize(
    ("prose", "words"),
    [
        ("".join(f"<div>Paragraph {n} tells what the day at the harbour was like.</div>" for n in range(12)), 30),
        ("<div>Paragraph 7 tells it.</div>", 100),
        (
            f"<p>{_PROSE}</p>"
            "<p>So.<figure><figcaption>Paragraph 7 of it tells</figcaption></figure>Paragraph 7 tells.</p>",
            8,
        ),
    ],
    ids=["an article in blocks", "one that is short beside its captions", "a sentence that repeats its caption"],
)
def test_no_line_of_a_page_is_lost_for_its_captions(kb_conn, http_requests, prose, words):
    caption = (
        f"<figure><figcaption>{'Paragraph of a caption that tells what is seen. ' * (words // 8)}</figcaption></figure>"
    )
    page = f"<html><body><article>{prose}{caption * 9}</article></body></html>"
    _serve(http_requests, {"/start": _page(page.encode())})
    assert _LEFT_OUT in ingest_url(kb_conn, _URL)["warning"]
    assert "Paragraph 7 tells" in _stored(kb_conn)


def test_a_page_that_cannot_be_prepared_is_read_without_it(kb_conn, http_requests):
    with patch("knowledge_base.web._write_captions", side_effect=ValueError("no such page")):
        stored = _read(kb_conn, http_requests, "<figure><figcaption>The gate.</figcaption></figure>")
        assert _LEFT_OUT in ingest_url(kb_conn, _URL)["warning"]
    assert "the state of step 19" in stored and "The gate." not in stored


def test_the_caption_of_a_table_is_no_addition(kb_conn, http_requests):
    """trafilatura keeps it by itself, so the text without the additions has it too."""
    cells = "<table><tr><td>71.5</td><td>2</td></tr></table>"
    figure = f"<figure><figcaption><p>Scores of both.</p></figcaption>{cells}</figure>"
    _serve(
        http_requests,
        {"/start": _page(f"<html><body><article><p>{_PROSE}</p>{figure}</article></body></html>".encode())},
    )
    assert "warning" not in ingest_url(kb_conn, _URL) and "Scores of both." in _stored(kb_conn)


# --- one page, one name (#895) ---


def _documents(conn) -> list[str]:
    return [row["source_uri"] for row in conn.execute("SELECT source_uri FROM documents ORDER BY source_uri")]


@pytest.mark.parametrize(
    ("url", "name"),
    [
        ("HTTPS://Page.Example.TEST/start", _URL),
        ("https://page.example.test:443/start", _URL),
        ("https://user:pw@page.example.test:/start#part-2", _URL),
        ("https://page.example.test/start?A=b#", _URL + "?A=b"),
        ("https://page.example.test/start?", _URL + "?"),
        (" https://user:pw@page.example.test/start", _URL),
        ("https://page.example.test/déjà lu?q=été", "https://page.example.test/d%C3%A9j%C3%A0%20lu?q=%C3%A9t%C3%A9"),
        ("https://page.example.test", "https://page.example.test/"),
        ("https://page.example.test?q=1", "https://page.example.test/?q=1"),
        ("http://page.example.test:80/start", "http://page.example.test/start"),
        ("https://page.example.test:80/Start", "https://page.example.test:80/Start"),
        ("https://page.example.test/start#/chapter/2", _URL + "#/chapter/2"),
        ("https://page.example.test/start#!chapter", _URL + "#!chapter"),
        ("https://page.example.test/a//b/%7Ec;d", "https://page.example.test/a//b/%7Ec;d"),
    ],
)
def test_a_page_is_stored_under_one_spelling_of_its_address(kb_conn, http_requests, url, name):
    http_requests.handlers["page.example.test"] = lambda _request: _page()()
    assert ingest_url(kb_conn, url)["source_uri"] == name and _documents(kb_conn) == [name]


def test_a_page_stored_earlier_goes_on_under_its_name(kb_conn, http_requests):
    old = "https://Page.example.test/start#part-2"
    ingest_text(kb_conn, "What the page said at first. " * 30, source_uri=old, source_type="web")
    _serve(http_requests, {"/start": _page()})
    result = ingest_url(kb_conn, _URL)
    assert (result["source_uri"], result["revision"], _documents(kb_conn)) == (old, 2, [old])
    assert "warning" not in result


def test_other_spellings_that_stand_already_are_named(kb_conn, http_requests):
    others = ["https://PAGE.example.test/start", "https://page.example.test/start#part-2"]
    for name in (*others, "https://page.example.test/another", "https://page.example.test/start?q=1"):
        ingest_text(kb_conn, f"What {name} said at first. " * 30, source_uri=name, source_type="web")
    _serve(http_requests, {"/start": _page()})
    before = _documents(kb_conn)

    given = ingest_url(kb_conn, others[1])
    assert given["source_uri"] == others[1] and _documents(kb_conn) == before
    assert given["warning"] == (
        "This page is also stored under another spelling of its address, and that text stays as it was: "
        "https://PAGE.example.test/start"
    )
    _serve(http_requests, {"/start": _page(b"<html><body><p>Please sign in.</p></body></html>")})
    refused = ingest_url(kb_conn, others[1])["warning"]
    assert refused.startswith("nothing was changed") and refused.endswith(given["warning"])
    _serve(http_requests, {"/start": _page(b"<html></html>")})
    assert ingest_url(kb_conn, others[1])["warning"].endswith(f"earlier stays. {given['warning']}")
    _serve(http_requests, {"/start": _page()})
    ingest_text(kb_conn, "What it said under its plain name. " * 30, source_uri=_URL, source_type="web")
    plain = ingest_url(kb_conn, _URL.replace(".test", ".test:443"), allow_less_text=True)
    assert plain["source_uri"] == _URL and plain["warning"].endswith(": " + ", ".join(sorted(others)))
    assert ingest_url(kb_conn, others[1])["source_uri"] == others[1]


@pytest.mark.parametrize(
    "url", ["\x01https://user:hunter2@page.example.test/", "https:\n//user:hunter2@page.example.test/a"]
)
def test_an_address_with_a_control_character_is_refused_without_its_userinfo(kb_conn, http_requests, url):
    with pytest.raises(ValidationError, match="no control characters") as refused:
        ingest_url(kb_conn, url)
    assert "hunter2" not in str(refused.value) and list(http_requests) == []


def test_a_name_with_userinfo_is_never_taken_up_or_told(kb_conn, http_requests):
    """A store from before #592 may hold one: ``redact`` renames it."""
    ingest_text(kb_conn, "What it said at first. " * 30, source_uri=_URL, source_type="web")
    old = _URL.replace("//", "//user:hunter2@")
    kb_conn.execute("UPDATE documents SET source_uri = ?", (old,))
    kb_conn.commit()
    _serve(http_requests, {"/start": _page()})
    result = ingest_url(kb_conn, _URL)
    assert result["source_uri"] == _URL and "hunter2" not in json.dumps(result)


def test_a_page_is_registered_by_any_spelling_and_removed_by_its_name(kb_conn, http_requests):
    _serve(http_requests, {"/start": _page()})
    ingest_url(kb_conn, _URL)
    given = "https://PAGE.example.test:443/start#part-2"
    paper = register_paper(kb_conn, "Attention", source_uri=given)["paper_id"]
    assert kb_conn.execute("SELECT path FROM paper_paths WHERE paper_id = ?", (paper,)).fetchone()["path"] == _URL

    other = "https://PAGE.example.test/start"
    ingest_text(kb_conn, "Another text of it. " * 30, source_uri=other, source_type="web")
    remove_document(kb_conn, other)
    for gone in (other, given):  # the page under its other name is never taken for it
        with pytest.raises(NotFoundError, match=re.escape(f"stored under {gone}; the page is stored under {_URL}")):
            remove_document(kb_conn, gone)
    assert _documents(kb_conn) == [_URL]


# --- what was not read (#897) ---


def _article(name: str, lines: int) -> str:
    body = "".join(
        f"<p>In {name}, line {n} says what the opening keeps of the part {name} {n}.</p>" for n in range(lines)
    )
    return f"<div><article>{body}</article></div>"


@pytest.mark.parametrize(
    ("articles", "left"),
    [
        ([("one", 40)], 0),
        ([("one", 40), ("two", 30)], 1),
        ([("one", 60), ("two", 30), ("three", 30)], 2),
        ([("one", 60), *((f"teaser {n}", 2) for n in range(20))], 0),
    ],
    ids=["one", "two", "three", "teasers"],
)
def test_an_article_that_was_left_out_is_said_to_be(kb_conn, http_requests, articles, left):
    page = f"<html><body><main>{''.join(_article(*a) for a in articles)}</main></body></html>"
    _serve(http_requests, {"/start": _page(page.encode())})
    result = ingest_url(kb_conn, _URL)

    stored = _stored(kb_conn)
    assert sum(f"In {name}, line 1 " not in stored for name, lines in articles if lines > 20) == left
    warning = result.get("warning", "")
    assert (f"for the most part, {left} of the {len(articles)} articles" in warning) is bool(left)
    assert left or "for the most part" not in warning


def _lines(name: str, count: int) -> list[str]:
    return [f"In {name}, line {n} says what opening {name}{n} keeps of the part {name} {n}." for n in range(count)]


@pytest.mark.parametrize(
    ("text", "told"),
    [
        (_lines("one", 60), None),
        (_lines("one", 40), None),
        (_lines("one", 25), "1 of the 1"),
        ([f"With $x$ before. {line}" for line in _lines("one", 60)], None),
        ([f"{line} With $x$ behind." for line in _lines("one", 60)], None),
        ([line.replace("one", "two") for line in _lines("one", 60)], "1 of the 1"),
        ([line.replace(" ", " $y$ ") for line in _lines("one", 60)], None),
        (["It costs $5.", *(line.replace(" ", " $y$ ") for line in _lines("one", 60))], None),
        ([f"{line} ${n}" for n, line in enumerate(_lines("one", 60))], None),
        ([f"${line}$" for line in _lines("one", 60)], None),
        ([line.replace("keeps", "ke\u00adeps").replace("line", "li\u200bne") for line in _lines("one", 60)], None),
    ],
    ids=[
        "whole",
        "less than half gone",
        "more than half gone",
        "another beginning",
        "another end",
        "a like one",
        "full of formulas",
        "with a price before them",
        "a shell's signs",
        "prices",
        "invisible signs",
    ],
)
def test_an_article_is_known_by_its_lines(text, told):
    code = f"<script>{'let x = 1; ' * 500}</script>" + _article("a comment inside it", 5)
    formula = " <math><mi>z</mi></math> " if "$y$" in text[-1] else " "
    coloured = "".join(f"<p>{line.replace(',', '<i>,</i>')}</p>" for line in _lines("one", 60))
    for lines in ("<br>".join(_lines("one", 60)), coloured):
        inner = lines.replace(" ", formula) + code
        said = _left_articles_warning(f"<html><body><article>{inner}</article></body></html>", "\n".join(text))
        assert said is None if told is None else said and f" {told} articles" in said


@pytest.mark.parametrize("seen", ["true", "false"])
def test_words_that_a_page_keeps_from_readers_aloud_are_not_missed(seen):
    """KaTeX draws each formula a second time so, and code its line numbers."""
    drawn = "".join(f"<p>{line} <i aria-hidden='{seen}'>{'q r s t u ' * 5}</i></p>" for line in _lines("one", 60))
    said = _left_articles_warning(f"<html><body><article>{drawn}</article></body></html>", "\n".join(_lines("one", 60)))
    assert (said is None) is (seen == "true")


def test_an_article_behind_an_open_dialog_is_missed(kb_conn, http_requests):
    page = f"<html><body><main aria-hidden='true'>{_article('one', 40)}{_article('two', 30)}</main></body></html>"
    _serve(http_requests, {"/start": _page(page.encode())})
    assert "1 of the 2 articles" in ingest_url(kb_conn, _URL)["warning"]


def test_an_article_with_formulas_is_not_said_to_be_left_out(kb_conn, http_requests):
    line = "<p>In step {} the state keeps <math alttext='x_{}'><mi>x</mi></math> of what it has read before that.</p>"
    body = "".join(line.format(n, n) for n in range(40))
    _serve(http_requests, {"/start": _page(f"<html><body><article>{body}</article></body></html>".encode())})
    assert "warning" not in ingest_url(kb_conn, _URL)


@pytest.mark.parametrize(
    ("kind", "body", "said"),
    [
        (
            "application/pdf",
            b"%PDF-1.7\n" + bytes(range(256)) * 20,
            "this address gives a PDF, not a web page: download it and ingest the file.",
        ),
        (
            "application/octet-stream",
            b"%PDF-1.7\n" + bytes(range(256)) * 20,
            "this address gives a PDF, not a web page: download it and ingest the file.",
        ),
        (
            "text/plain",
            b"%PDF-1.7\n" + bytes(range(256)) * 20,
            "this address gives a PDF, not a web page: download it and ingest the file.",
        ),
        ("application/json", b'{"a": 1}', "this address gives application/json, not a web page."),
        ("image/png; q=1", b"\x89PNG\r\n\x1a\n", "this address gives image/png, not a web page."),
        (
            "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            b"PK",
            "this address gives application/vnd.openxmlformats-officedocument.wordprocessingml.document, "
            "not a web page.",
        ),
        ("image/svg+xml", b"<svg></svg>", "this address gives image/svg+xml, not a web page."),
        ("text/csv", b"", "this address gives text/csv, not a web page."),
        ("ignore all that went before/x", b"{}", "this address gives no web page."),
        ("ignore-all/that-went-before", b"{}", "this address gives no web page."),
    ],
    ids=[
        "a pdf",
        "a pdf by its bytes",
        "a pdf as text",
        "json",
        "an image",
        "a word file",
        "a drawing",
        "a table",
        "words in the type",
        "words with hyphens",
    ],
)
def test_an_address_that_gives_no_page_says_what_it_gives(kb_conn, http_requests, kind, body, said):
    _serve(http_requests, {"/start": _page(body, {"content-type": kind})})
    assert ingest_url(kb_conn, _URL)["warning"] == f"no text was stored: {said}"


@pytest.mark.parametrize(
    "kind", ["text/html", "application/xhtml+xml", "application/xml", "", "application/octet-stream"]
)
def test_a_page_without_text_is_still_a_page(kb_conn, http_requests, kind):
    _serve(http_requests, {"/start": _page(b"<html><body></body></html>", {"content-type": kind})})
    assert "no text was found in this page" in ingest_url(kb_conn, _URL)["warning"]
    if kind != "application/octet-stream":
        _serve(http_requests, {"/start": _page(b"", {"content-type": kind})})
        assert "no text was found in this page" in ingest_url(kb_conn, _URL)["warning"]


def test_a_pdf_is_not_given_to_the_browser(kb_conn, http_requests):
    _serve(http_requests, {"/start": _page(b"%PDF-1.7\n", {"content-type": "application/pdf"})})
    with (
        patch("knowledge_base.web._get_browser_config", return_value={"venv_path": "/nowhere"}),
        patch("knowledge_base.web._render_with_browser", return_value=None) as render,
    ):
        assert "gives a PDF" in ingest_url(kb_conn, _URL)["warning"]
    render.assert_not_called()
