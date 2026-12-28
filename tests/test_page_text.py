"""The page file beside a PDF and the test a supplied page text must pass (#776)."""

from __future__ import annotations

import hashlib
import json

import pytest

from knowledge_base.exceptions import PageTextError
from knowledge_base.page_text import keeps_prose, read_page_file


def _paragraph(tag: str, words: int) -> str:
    """A prose paragraph of *words* distinct words, none shared with another *tag*."""
    letters = "abcdefghijklmnopqrstuvwxyz"
    return " ".join(f"{tag}{letters[i // 26]}{letters[i % 26]}" for i in range(words))


def test_a_supplied_text_that_holds_the_parsers_prose_passes():
    page = _paragraph("intro", 40) + "\n\n" + _paragraph("method", 40)
    assert keeps_prose(page, page.upper())


def test_a_supplied_text_that_lacks_a_paragraph_is_refused():
    kept, dropped = _paragraph("intro", 40), _paragraph("method", 40)
    assert not keeps_prose(f"{kept}\n\n{dropped}", kept)


def test_a_dropped_part_of_a_long_paragraph_is_refused():
    words = _paragraph("body", 150).split()
    assert not keeps_prose(" ".join(words), " ".join(words[:60] + words[120:]))


def test_a_short_paragraph_is_no_unit():
    assert keeps_prose(_paragraph("intro", 40) + "\n\n" + _paragraph("note", 24), _paragraph("intro", 40))


def test_a_paragraph_of_symbols_is_no_unit():
    formula = " ".join(f"x{i} = {i} + {i}0 ∑∫ ab" for i in range(30))
    assert keeps_prose(_paragraph("intro", 40) + "\n\n" + formula, _paragraph("intro", 40))


def test_a_word_broken_at_a_line_end_is_one_word():
    words = _paragraph("intro", 40).split()
    broken = " ".join(f"{w[:3]}-\n{w[3:]}" for w in words)
    assert keeps_prose(broken, " ".join(words))


def test_picture_text_and_image_references_are_not_prose():
    marks = ("**----- Start of picture text -----**<br>", "**----- End of picture text -----**<br>")
    picture = marks[0] + _paragraph("axis", 40) + marks[1]
    page = _paragraph("intro", 40) + "\n\n" + picture + "\n\n![](figure-1.png)"
    assert keeps_prose(page, _paragraph("intro", 40))


def _pdf(tmp_path, pages: object, **changes: object):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    held = {"pdf_sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(), "reader": "some-reader", "pages": pages}
    (tmp_path / "paper.pdf.pages.json").write_text(json.dumps({**held, **changes}))
    return pdf


def test_a_pdf_without_a_page_file_has_none(tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    assert read_page_file(pdf) is None


def test_a_page_file_gives_its_reader_and_its_pages_by_number(tmp_path):
    held = read_page_file(_pdf(tmp_path, {"3": "three", "12": "twelve"}))
    assert held is not None
    assert (held.reader, held.pages) == ("some-reader", {3: "three", 12: "twelve"})


@pytest.mark.parametrize(
    ("pages", "changes"),
    [
        ({"1": "text"}, {"pdf_sha256": "0" * 64}),
        ({"1": "text"}, {"reader": ""}),
        ({"1": 7}, {}),
        ({"0": "text"}, {}),
        ({"one": "text"}, {}),
        (["text"], {}),
    ],
)
def test_a_page_file_of_another_shape_or_hash_is_refused(tmp_path, pages, changes):
    with pytest.raises(PageTextError, match=r"paper\.pdf\.pages\.json"):
        read_page_file(_pdf(tmp_path, pages, **changes))


def test_a_page_file_without_a_key_or_that_is_no_json_is_refused(tmp_path):
    pdf = _pdf(tmp_path, {"1": "text"})
    file = tmp_path / "paper.pdf.pages.json"
    file.write_text(json.dumps({"reader": "some-reader", "pages": {"1": "text"}}))
    with pytest.raises(PageTextError, match=r"paper\.pdf\.pages\.json"):
        read_page_file(pdf)
    file.write_text("{not json")
    with pytest.raises(PageTextError, match=r"paper\.pdf\.pages\.json"):
        read_page_file(pdf)
