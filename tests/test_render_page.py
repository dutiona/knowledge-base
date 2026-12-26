"""The browser subprocess's own code, with a stand-in for Playwright's page (#384)."""

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from knowledge_base.browser import render_page


def _element(width: float = 200, height: float = 100, x: float = 0, y: float = 0, tag: str = "canvas") -> MagicMock:
    element = MagicMock()
    element.bounding_box.return_value = {"x": x, "y": y, "width": width, "height": height}
    element.evaluate.return_value = tag
    element.screenshot.side_effect = lambda path: Path(path).write_bytes(b"png")
    return element


def _captures(tmp_path: Path, *elements: MagicMock) -> list[dict] | None:
    page = MagicMock()
    page.query_selector_all.return_value = list(elements)
    render_page._capture_elements(page, tmp_path)
    manifest = tmp_path / "elements.json"
    return json.loads(manifest.read_text()) if manifest.exists() else None


def test_a_visible_element_is_captured_and_listed(tmp_path):
    assert _captures(tmp_path, _element(80, 80), _element(300.7, 90, tag="svg")) == [
        {"file": "element_0.png", "tag": "canvas", "width": 80, "height": 80},
        {"file": "element_1.png", "tag": "svg", "width": 300, "height": 90},
    ]
    assert sorted(p.name for p in tmp_path.glob("*.png")) == ["element_0.png", "element_1.png"]


def test_an_element_too_small_outside_the_page_or_without_a_box_is_skipped(tmp_path):
    hidden = _element()
    hidden.bounding_box.return_value = None
    skipped = [_element(79, 200), _element(200, 79), _element(x=-200), _element(y=-100), hidden]

    assert _captures(tmp_path, *skipped) is None  # and no manifest
    assert not any(element.screenshot.called for element in skipped)
    assert _captures(tmp_path, *skipped, _element(x=-199)) == [
        {"file": "element_0.png", "tag": "canvas", "width": 200, "height": 100}
    ]


def test_at_most_ten_elements_are_captured(tmp_path):
    captures = _captures(tmp_path, *(_element() for _ in range(12)))
    assert captures is not None
    assert len(captures) == 10


@pytest.mark.parametrize("url", ["ftp://example.com/a", "file:///etc/passwd", "example.com"])
def test_a_url_that_is_not_http_is_refused_before_the_browser_starts(url, tmp_path, monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)  # its import would raise ImportError
    monkeypatch.setattr(sys, "argv", ["render_page.py", url, str(tmp_path)])
    with pytest.raises(SystemExit) as refusal:
        render_page.main()
    assert refusal.value.code == 1
    assert "Rejected URL scheme" in capsys.readouterr().err
