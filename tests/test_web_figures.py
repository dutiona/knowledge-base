"""The stored figures of a web page that is ingested again: what the run describes is replaced, the rest stays."""

import base64
import io
import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from PIL import Image

from knowledge_base.browser.render_page import _capture_elements
from knowledge_base.ingest import ingest_text
from knowledge_base.web import ingest_url
from tests.conftest import fake_embedding_provider

URL = "https://page.example.test/a"
ARTICLE = "<p>" + "A sentence of the page's own text. " * 20 + "</p>"


def _png(width: int, height: int = 200) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height)).save(buf, format="PNG")
    return buf.getvalue()


class _Page:
    """A page and what surrounds it. An image is known by its width, and ``answers`` holds what vision says of it."""

    def __init__(self, conn, http, tmp_path) -> None:
        self.conn, self.http, self.tmp_path = conn, http, tmp_path
        self.images: dict[str, httpx.Response | bytes] = {}
        self.static: list[str] | None = None  # the images the HTML names, when not all
        self.text = ARTICLE
        self.answers: dict[int, str | None] = {}  # None: the call fails; "": it finds no figure
        self.rendered: dict | None = None
        http.handlers["page.example.test"] = lambda _r: httpx.Response(200, html=self.html())
        http.handlers["img.example.test"] = self.image

    def html(self) -> str:
        images = "".join(f'<img src="https://img.example.test/{name}">' for name in self.static or self.images)
        return f"<html><body><article>{self.text}{images}</article></body></html>"

    def image(self, request: httpx.Request) -> httpx.Response:
        found = self.images[request.url.path.lstrip("/")]
        return found if isinstance(found, httpx.Response) else httpx.Response(200, content=found)

    def vision(self, b64: str, _prompt: str, **_config) -> list[dict]:
        answer = self.answers[Image.open(io.BytesIO(base64.b64decode(b64))).width]
        if answer is None:
            raise httpx.ConnectError("vision is down")
        return [{"description": answer, "figure_type": "chart", "title": ""}] if answer else []

    def render(self, screenshot: int | None = None, elements: tuple[int | None, ...] = ()) -> None:
        """Make the next ingest render the page: a screenshot and elements of these widths, None for a lost capture."""
        self.text = ""
        captures = []
        for i, width in enumerate(elements):
            path = self.tmp_path / f"element_{i}.png"
            path.unlink(missing_ok=True)
            if width:
                path.write_bytes(_png(width))
            captures.append({"path": path, "tag": "canvas", "width": width or 0, "height": 200})
        shot = self.tmp_path / "screenshot.png"
        if screenshot:
            shot.write_bytes(_png(screenshot))
        self.rendered = {
            "html": f"<html><body>{ARTICLE}</body></html>",
            "screenshot_path": shot if screenshot else None,
            "final_url": URL,
            "element_captures": captures,
            "tmpdir": None,
        }

    def ingest(self, **options) -> dict:
        with fake_embedding_provider():
            return ingest_url(self.conn, URL, **options)

    def figures(self) -> list[str]:
        rows = self.conn.execute("SELECT content FROM passages WHERE source_type = 'figure' ORDER BY chunk_index, id")
        return sorted(r["content"] for r in rows)


@pytest.fixture
def page(kb_conn, http_requests, fake_dns, public_net, monkeypatch, tmp_path) -> _Page:
    fake_dns["page.example.test"] = fake_dns["img.example.test"] = ["203.0.113.10"]
    page = _Page(kb_conn, http_requests, tmp_path)
    monkeypatch.setattr("knowledge_base.vision._get_vision_config", lambda _conn: {"model": "vision"})
    monkeypatch.setattr("knowledge_base.vision._vision_call", page.vision)
    monkeypatch.setattr("knowledge_base.web._get_browser_config", lambda _conn: {"mode": "local"})
    monkeypatch.setattr("knowledge_base.web._render_with_browser", lambda *_a: page.rendered)
    return page


@pytest.mark.parametrize("failure", ["download", "decoding", "vision"])
def test_an_inline_image_that_fails_keeps_its_figure(page, failure):
    """The figures of the others are replaced, and the result counts the failure (#702)."""
    page.images.update({"a.png": _png(300), "b.png": _png(400)})
    page.answers = {300: "first a", 400: "first b"}
    assert (page.ingest()["figures_extracted"], page.figures()) == (2, ["first a", "first b"])

    page.answers = {300: "second a", 400: None if failure == "vision" else "second b"}
    if failure != "vision":
        page.images["b.png"] = httpx.Response(503) if failure == "download" else b"not an image"
    result = page.ingest()

    assert page.figures() == ["first b", "second a"]
    assert (result["figures_extracted"], result["figures_failed"]) == (1, 1)


def test_every_figure_stays_when_vision_is_down(page):
    page.images = {"a.png": _png(300)}
    page.answers = {300: "inline", 500: "screenshot", 600: "element"}
    page.render(screenshot=500, elements=(600,))
    page.ingest()

    page.answers = dict.fromkeys(page.answers)
    result = page.ingest()

    assert page.figures() == ["element", "inline", "screenshot"]
    assert (result["figures_extracted"], result["figures_failed"]) == (0, 3)


def test_a_page_whose_text_is_refused_keeps_its_figures(page):
    """A consent form's screenshot, images and elements are no figures of the article (#881)."""
    page.images = {"a.png": _png(300)}
    page.answers = {300: "inline", 500: "screenshot", 600: "element"}
    page.render(screenshot=500, elements=(600,))
    page.rendered |= {"html": f"<html><body><article>{ARTICLE * 5}</article></body></html>"}
    page.ingest()

    page.answers = {300: "consent logo", 500: "consent form", 600: "consent button"}
    for text, warning in ((ARTICLE, "nothing was changed"), ("", "The text stored from it earlier stays")):
        page.rendered |= {"html": f"<html><body><article>{text}</article></body></html>"}
        for allowed in (False, not text):  # no text at all is never let in
            result = page.ingest(allow_less_text=allowed)
            assert page.figures() == ["element", "inline", "screenshot"] and warning in result["warning"]
            assert (result["figures_extracted"], result["figures_failed"]) == (0, 0)
            assert bool(result["words"]) is bool(text)


def test_a_text_file_is_not_rendered_and_its_tags_are_its_text(page):
    """A short README by its address, with a picture in it (#885)."""
    page.images, page.answers = {"a.png": _png(300)}, {300: "a picture", 500: "a screenshot"}
    page.render(screenshot=500)
    text = '# A library\n\n<img src="https://img.example.test/a.png">\n'
    page.http.handlers["page.example.test"] = lambda _r: httpx.Response(200, text=text)
    result = page.ingest()

    assert (result["browser_rendered"], page.figures()) == (False, []) and "warning" not in result
    assert [r["content"] for r in page.conn.execute("SELECT content FROM passages")] == [text]


def test_a_refusal_never_comes_after_the_figures_were_replaced(page, monkeypatch):
    """The page is weighed once: a longer text that another call stores meanwhile makes no half refusal."""
    page.answers = {500: "screenshot"}
    page.render(screenshot=500)
    page.ingest()

    def vision(b64: str, _prompt: str, **_config) -> list[dict]:
        ingest_text(page.conn, " ".join(f"word{n}" for n in range(900)), source_uri=URL, source_type="web")
        return [{"description": "another screenshot", "figure_type": "chart", "title": ""}]

    monkeypatch.setattr("knowledge_base.vision._vision_call", vision)
    result = page.ingest()
    assert page.figures() == ["another screenshot"] and "warning" not in result and result["revision"] == 3


def test_an_address_that_now_gives_a_text_file_has_no_figures(page):
    page.images, page.answers = {"a.png": _png(300)}, {300: "of the page"}
    page.ingest()
    assert page.figures() == ["of the page"]
    page.http.handlers["page.example.test"] = lambda _r: httpx.Response(200, text="Moved.")
    assert "nothing was changed" in page.ingest()["warning"] and page.figures() == ["of the page"]
    page.http.handlers["page.example.test"] = lambda _r: httpx.Response(200, text="The whole text of a file. " * 40)
    down = httpx.ConnectError("the embedder is down")
    with patch("knowledge_base.web.ingest_text", side_effect=down), pytest.raises(httpx.ConnectError):
        page.ingest()
    assert page.figures() == ["of the page"]
    locked = sqlite3.OperationalError("database is locked")
    with patch("knowledge_base.web.replace_figures", side_effect=locked):
        stored = page.ingest()
    assert (stored["revision"], stored["chunks_added"] > 0) == (2, True) and page.figures() == ["of the page"]
    assert stored["warning"] == (
        "the text was stored, but the figures of the page that was at this address before could not be removed: "
        "ingest it again to remove them."
    )
    again = page.ingest()
    assert again["chunks_added"] == 0 and "warning" not in again and page.figures() == []


def test_a_page_of_figures_alone_still_replaces_them(page):
    page.text, page.images, page.answers = "", {"a.png": _png(300)}, {300: "first"}
    page.render()
    page.rendered |= {"html": "<html><body></body></html>"}
    page.ingest()
    page.answers = {300: "second"}
    assert page.ingest()["figures_extracted"] == 1 and page.figures() == ["second"]


@pytest.mark.parametrize("lost", ["vision", "capture"])
def test_an_element_that_fails_keeps_its_figure(page, lost):
    """Whether its description or its screenshot failed (#702)."""
    page.answers = {600: "first canvas", 700: "second canvas"}
    page.render(elements=(600, 700))
    page.ingest()
    assert page.figures() == ["first canvas", "second canvas"]

    page.answers = {600: None, 700: "second canvas, redrawn"}
    page.render(elements=(600 if lost == "vision" else None, 700))
    result = page.ingest()

    assert page.figures() == ["first canvas", "second canvas, redrawn"]
    assert (result["figures_extracted"], result["figures_failed"]) == (1, 1)


def test_an_unreadable_element_list_keeps_the_stored_elements(page):
    """Unknown is not none (#410)."""
    page.answers = {600: "canvas"}
    page.render(elements=(600,))
    page.ingest()

    page.render()
    page.rendered["element_captures"] = None
    page.ingest()

    assert page.figures() == ["canvas"]


def test_a_page_rendered_since_loses_the_inline_images_it_no_longer_has(page):
    """A page first stored from its HTML, then from a browser's rendering (#275)."""
    page.images = {"a.png": _png(300)}
    page.answers = {300: "inline", 500: "screenshot"}
    page.ingest()
    assert page.figures() == ["inline"]

    page.images = {}
    page.render(screenshot=500)
    page.ingest()

    assert page.figures() == ["screenshot"]


def test_a_figure_the_page_no_longer_shows_goes(page):
    """An image now too small to be a figure, a screenshot without one, an element that is gone (#275)."""
    page.images = {"a.png": _png(300)}
    page.answers = {300: "inline", 500: "screenshot", 600: "element"}
    page.render(screenshot=500, elements=(600,))
    page.ingest()
    assert page.figures() == ["element", "inline", "screenshot"]

    page.images = {"a.png": _png(20)}
    page.answers = {500: ""}
    page.render(screenshot=500)
    result = page.ingest()

    assert page.figures() == []
    assert (result["figures_extracted"], result["figures_failed"]) == (0, 0)


@pytest.mark.parametrize("step", ["bounding_box", "screenshot"])
def test_an_element_that_cannot_be_captured_keeps_its_place(tmp_path, step):
    """Its figure is found by that place, so it is listed and the elements after it do not move up (#702)."""
    lost, seen = MagicMock(), MagicMock()
    for element in (lost, seen):
        element.bounding_box.return_value = {"x": 0, "y": 0, "width": 200, "height": 100}
        element.evaluate.return_value = "canvas"
        element.screenshot.side_effect = lambda path: Path(path).touch()
    getattr(lost, step).side_effect = RuntimeError("the page navigated")

    browser_page = MagicMock()
    browser_page.query_selector_all.return_value = [lost, seen]
    _capture_elements(browser_page, tmp_path)

    captures = json.loads((tmp_path / "elements.json").read_text())
    assert [(tmp_path / c["file"]).exists() for c in captures] == [False, True]


@pytest.mark.parametrize("why", ["it fails", "it is not needed"])
def test_images_only_the_rendering_shows_stay_without_it(page, why):
    """The static HTML does not name them, which says nothing of the page; it does of its own images."""
    page.answers = {300: "static", 350: "static, since removed", 400: "injected by a script"}
    page.images = {"a.png": _png(300), "gone.png": _png(350)}
    page.render()
    page.rendered["html"] = page.html().replace("</article>", '<img src="https://img.example.test/b.png"></article>')
    page.images["b.png"] = _png(400)
    page.static = ["a.png", "gone.png"]
    page.ingest()
    assert page.figures() == ["injected by a script", "static", "static, since removed"]

    page.static = ["a.png"]
    page.answers[300] = "static, again"
    page.rendered = None
    if why == "it is not needed":
        page.text = ARTICLE
    page.ingest()

    assert page.figures() == ["injected by a script", "static, again"]
