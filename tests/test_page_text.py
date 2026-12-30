"""The page file beside a PDF and the test a supplied page text must pass (#776)."""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from unittest.mock import patch

import pytest

from knowledge_base import ingest
from knowledge_base.exceptions import PageTextError
from knowledge_base.db import get_connection
from knowledge_base.ingest import ingest_directory, ingest_file, reingest_file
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
        ({"9" * 5000: "text"}, {}),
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
    for written, reason in (("{not json", "cannot be read as a page file"), ('["text"]', "is not a page file")):
        file.write_text(written)
        with pytest.raises(PageTextError, match=rf"paper\.pdf\.pages\.json {reason}"):
            read_page_file(pdf)


# ---------------------------------------------------------------------------
# Through ingest: the parser's pages are a patch, as in tests/test_ingest.py
# ---------------------------------------------------------------------------

_PROSE = _paragraph("erode", 40)
_DAMAGED_PAGE = f"## Methods\n\n{_PROSE}\n\nThe opening f\ufffdx\ufffd keeps the large grains.\n"
_REPAIRED = f"## Methods\n\n{_PROSE}\n\nThe opening $f(x)$ keeps the large grains.\n"
_PROSE_OF_THE_CLEAN_PAGE = _paragraph("grain", 40)
_CLEAN_PAGE = f"## Results\n\n{_PROSE_OF_THE_CLEAN_PAGE}\n"
_PAGES = [(1, _CLEAN_PAGE), (2, _DAMAGED_PAGE)]


def _parsed(pages):
    return patch("knowledge_base.ingest.parse_pdf", return_value=pages)


def _texts(conn) -> str:
    rows = conn.execute("SELECT content FROM passages WHERE source_type = 'pdf' ORDER BY chunk_index")
    return "\n".join(row["content"] for row in rows)


def _hashes(conn) -> list[str]:
    return [row[0] for row in conn.execute("SELECT content_hash FROM passages ORDER BY chunk_index")]


def _used_pages(conn) -> set[int]:
    rows = conn.execute("SELECT metadata FROM passages WHERE source_type = 'pdf'")
    return {page for row in rows for page in json.loads(row["metadata"]).get("page_text", {}).get("pages", [])}


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_damaged_page_takes_the_supplied_text_and_an_undamaged_page_does_not(kb_conn, tmp_path):
    pdf = _pdf(tmp_path, {"1": "Something else altogether.", "2": _REPAIRED})
    with _parsed(_PAGES):
        result = ingest_file(kb_conn, pdf)

    text = _texts(kb_conn)
    assert "$f(x)$" in text and "\ufffd" not in text
    assert "Something else altogether." not in text and "## Results" in text
    assert result["page_text"] == {"reader": "some-reader", "used": [2], "refused": {}, "unneeded": 1}
    assert result["damaged_passages"] == 0


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(
    ("supplied", "reason"),
    [
        ("## Methods\n\nThe opening $f(x)$ keeps the large grains.\n", "dropped text"),
        (_REPAIRED + "\x01", "damaged"),
    ],
)
def test_a_supplied_text_that_fails_a_condition_leaves_the_parsers_page(kb_conn, tmp_path, supplied, reason):
    pdf = _pdf(tmp_path, {"2": supplied})
    with _parsed(_PAGES):
        result = ingest_file(kb_conn, pdf)

    assert "f\ufffdx\ufffd" in _texts(kb_conn)
    assert result["page_text"] == {"reader": "some-reader", "used": [], "refused": {"2": reason}, "unneeded": 0}


_LICENCE = _paragraph("licence", 40)


def _between(before: str = "", after: str = "") -> list[tuple[int, str]]:
    """Four damaged pages of prose, each its own, between *before* and *after*, where ``#`` is the page's number and
    ``~`` its Roman one."""
    pages = []
    for n, roman in enumerate(("i", "ii", "iii", "iv"), 1):
        own = f"{_paragraph(f'page{chr(96 + n)}', 40)}\n\nThe set f\ufffdx\ufffd.\n"
        pages.append((n, (before + own + after).replace("#", str(n)).replace("~", roman)))
    return pages


def _reading(tmp_path):
    """A reader's text for the four pages: all of the prose, the formula sound, no stamp."""
    texts = {str(n): f"{_paragraph(f'page{chr(96 + n)}', 40)}\n\nThe set $f(x)$.\n" for n in range(1, 5)}
    return _pdf(tmp_path, texts)


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(
    ("before", "after"),
    [
        (_LICENCE + "\n\n", ""),
        ("", "\n" + _LICENCE),
        ("", f"\n{_LICENCE} page # of 4, posted 2026-12-0#"),
        ("Running head\n\n" + _LICENCE + "\n\n", ""),
        ("", f"\n{_LICENCE} page ~ of iv"),
        ("", f"\n{_paragraph('licence', 24)} CC"),
    ],
    ids=[
        "first",
        "last",
        "last, with a number that changes",
        "under a running head",
        "last, with a Roman number",
        "of 25 words, one of Roman letters",
    ],
)
def test_a_stamp_on_every_page_is_no_lost_prose(kb_conn, tmp_path, before, after):
    """#879: a preprint server's licence line, which a reader leaves out as it does a running head."""
    pdf = _reading(tmp_path)
    with _parsed(_between(before, after)):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["used"] == [1, 2, 3, 4] and result["page_text"]["refused"] == {}
    assert "\ufffd" not in _texts(kb_conn)


@pytest.mark.usefixtures("stub_document_embedder")
def test_prose_that_a_reader_loses_beside_a_stamp_is_still_refused(kb_conn, tmp_path):
    """Each page loses prose of its own on top of the stamp: three pages in a row make no stamp of it."""
    pages = _between("", "\n" + _LICENCE)
    pdf = _pdf(tmp_path, {str(n): "The set $f(x)$.\n" for n, _text in pages})
    with _parsed(pages):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["refused"] == dict.fromkeys("1234", "dropped text")


@pytest.mark.usefixtures("stub_document_embedder")
def test_prose_repeated_inside_the_pages_is_no_stamp(kb_conn, tmp_path):
    """A prompt or a definition given again on each page stands between other paragraphs, a stamp at the edge."""
    around = [_paragraph(tag, 6) for tag in ("one", "two", "three", "four")]
    inside = "\n\n".join([*around[:2], _LICENCE, *around[2:]])
    pages = [(n, f"{inside}\n\nf\ufffdx\ufffd\n") for n in range(1, 5)]
    pdf = _pdf(tmp_path, {str(n): "\n\n".join(around) + "\n\n$f(x)$\n" for n in range(1, 5)})
    with _parsed(pages):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["refused"] == dict.fromkeys("1234", "dropped text")


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(("clean_pages", "taken"), [(0, True), (3, True), (4, False)])
def test_a_stamp_stands_on_three_pages_and_on_half_of_them(kb_conn, tmp_path, clean_pages, taken):
    """The whole of a paper of three pages, then three pages of six. Three of seven may be a prompt in an appendix."""
    clean = [(n, f"{_paragraph(f'clean{chr(96 + n)}', 40)}\n") for n in range(1, clean_pages + 1)]
    pages = [*clean, *((n + clean_pages, text) for n, text in _between("", "\n" + _LICENCE)[:3])]
    own = {n: f"{_paragraph(f'page{chr(96 + n)}', 40)}\n\nThe set $f(x)$.\n" for n in (1, 2, 3)}
    pdf = _pdf(tmp_path, {str(n + clean_pages): text for n, text in own.items()})
    with _parsed(pages):
        result = ingest_file(kb_conn, pdf)

    assert len(result["page_text"]["used"]) == (3 if taken else 0)


@pytest.mark.usefixtures("stub_document_embedder")
def test_the_words_of_a_stamp_inside_a_page_are_its_prose(kb_conn, tmp_path):
    """A paper on licences quotes the line that also stands at the foot of its pages."""
    around = [_paragraph(tag, 6) for tag in ("one", "two", "three", "four")]
    quoting = "\n\n".join([*around[:2], _LICENCE, *around[2:], "f\ufffdx\ufffd"])
    pages = [*_between("", "\n" + _LICENCE), (5, quoting)]
    pdf = _pdf(tmp_path, {"5": "\n\n".join(around) + "\n\n$f(x)$\n"})
    with _parsed(pages):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["refused"] == {"5": "dropped text"}


@pytest.mark.usefixtures("stub_document_embedder")
def test_the_words_of_a_block_of_symbols_make_no_stamp(kb_conn, tmp_path):
    """On three pages they stand between signs, on the fourth they are a sentence, which the reader lost."""
    symbols = " = 1 + 2 ∑∫ ".join(_LICENCE.split())
    pages = [*_between("", "\n" + symbols)[:3], (4, f"f\ufffdx\ufffd\n\n{_LICENCE}\n")]
    pdf = _pdf(tmp_path, {"4": "$f(x)$\n"})
    with _parsed(pages):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["refused"] == {"4": "dropped text"}


@pytest.mark.usefixtures("stub_document_embedder")
def test_two_pages_do_not_tell_a_stamp_from_prose(kb_conn, tmp_path):
    pdf = _pdf(tmp_path, {str(n): f"{_paragraph(f'page{chr(96 + n)}', 40)}\n\nThe set $f(x)$.\n" for n in (1, 2)})
    with _parsed(_between("", "\n" + _LICENCE)[:2]):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["refused"] == dict.fromkeys("12", "dropped text")


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_supplied_page_without_text_is_refused(kb_conn, tmp_path):
    """The parser's page has no stretch of prose to miss, and no passage could name a page that gives no text."""
    pdf = _pdf(tmp_path, {"2": "\n![img-0.jpeg](img-0.jpeg)\n"})
    with _parsed([(1, _CLEAN_PAGE), (2, "f\ufffdx\ufffd\n")]):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["refused"] == {"2": "dropped text"} and "f\ufffdx\ufffd" in _texts(kb_conn)


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_used_page_keeps_the_parsers_images_and_not_the_readers(kb_conn, tmp_path):
    pdf = _pdf(tmp_path, {"2": "![img-0.jpeg](img-0.jpeg)\n\n" + _REPAIRED})
    figures = ingest.pdf_image_dir(pdf, kb_conn)
    figures.mkdir(parents=True)
    (figures / "figure-2.png").write_bytes(b"png")
    with _parsed([(1, _CLEAN_PAGE), (2, _DAMAGED_PAGE + "\n![](figure-2.png)\n")]):
        ingest_file(kb_conn, pdf)

    text = _texts(kb_conn)
    assert "![](figure-2.png)" in text and "img-0.jpeg" not in text
    rows = kb_conn.execute("SELECT metadata FROM passages WHERE content LIKE '%figure-2.png%'").fetchall()
    assert rows and all(json.loads(row["metadata"])["images"] == ["figure-2.png"] for row in rows)


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_secret_in_a_supplied_text_is_redacted(kb_conn, tmp_path):
    secret = "ghp_" + "a1B2" * 9
    pdf = _pdf(tmp_path, {"2": f"{_REPAIRED}\ntoken {secret}\n"})
    with _parsed(_PAGES):
        ingest_file(kb_conn, pdf)

    assert "$f(x)$" in _texts(kb_conn) and secret not in _texts(kb_conn)


def _html_table(rows: int) -> str:
    """A table with a header over two columns and a first cell over all its rows."""
    body = "".join(f"<tr><td>operator {i}</td><td>{i} grains kept</td></tr>" for i in range(rows))
    head = f"<tr><td rowspan='{rows + 1}'>Openings</td><td colspan='2'>Measured on disks</td></tr>"
    return f"<table>{head}{body}</table>"


@pytest.mark.usefixtures("stub_document_embedder")
def test_an_html_table_of_a_supplied_page_is_stored_whole(kb_conn, tmp_path):
    table = _html_table(40)
    pdf = _pdf(tmp_path, {"2": f"{_REPAIRED}\n{table}\n"})
    with _parsed(_PAGES):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["used"] == [2] and len(table) > 1000
    assert "<td" not in _texts(kb_conn)
    rows = kb_conn.execute("SELECT content FROM passages WHERE content LIKE '%operator%'").fetchall()
    assert len(rows) == 1
    assert "| Openings | Measured on disks | Measured on disks |\n| --- |" in rows[0]["content"]
    assert "| Openings | operator 39 | 39 grains kept |" in rows[0]["content"]


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(
    ("table", "reason"),
    [("<table><tr><td>a", "table"), ("<table><tr><td>f&#xFFFD;x</td></tr></table>", "damaged")],
)
def test_a_table_that_cannot_be_stored_leaves_the_parsers_page(kb_conn, tmp_path, table, reason):
    pdf = _pdf(tmp_path, {"2": f"{_REPAIRED}\n{table}\n"})
    with _parsed(_PAGES):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["refused"] == {"2": reason} and "f\ufffdx\ufffd" in _texts(kb_conn)


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_secret_spelled_with_a_character_reference_is_redacted(kb_conn, tmp_path):
    rest = "p_" + "a1B2" * 9
    pdf = _pdf(tmp_path, {"2": f"{_REPAIRED}\n<table><tr><td>gh{rest.replace('p', '&#112;', 1)}</td></tr></table>\n"})
    with _parsed(_PAGES):
        ingest_file(kb_conn, pdf)

    assert "$f(x)$" in _texts(kb_conn) and "a1B2a1B2" not in _texts(kb_conn)


@pytest.mark.usefixtures("stub_document_embedder")
def test_flat_text_uses_no_supplied_page(kb_conn, tmp_path):
    pdf = _pdf(tmp_path, {"2": _REPAIRED})
    with _parsed([(None, _CLEAN_PAGE), (None, _DAMAGED_PAGE)]):
        result = ingest_file(kb_conn, pdf)

    assert "f\ufffdx\ufffd" in _texts(kb_conn)
    assert result["page_text"]["refused"] == {"2": "flat text"}


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_page_beyond_the_pdf_is_refused_and_nothing_is_stored(kb_conn, tmp_path):
    pdf = _pdf(tmp_path, {"3": _REPAIRED})
    with _parsed(_PAGES), pytest.raises(PageTextError, match="page 3"):
        ingest_file(kb_conn, pdf)

    assert _hashes(kb_conn) == []


@pytest.mark.usefixtures("stub_document_embedder")
def test_without_a_page_file_the_passages_are_the_same(kb_conn, tmp_path):
    plain, other = tmp_path / "plain.pdf", tmp_path / "other"
    plain.write_bytes(b"%PDF-1.4 fake")
    other.mkdir()
    with _parsed(_PAGES):
        result = ingest_file(kb_conn, plain)
        before = _hashes(kb_conn)
        ingest_file(kb_conn, _pdf(other, {"1": "Something else altogether."}))

    assert "page_text" not in result
    assert sorted(_hashes(kb_conn)) == sorted(before + before)  # a page file that repairs nothing changes no passage


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_passage_names_the_reader_and_its_used_pages(kb_conn, tmp_path):
    pdf = _pdf(tmp_path, {"2": _REPAIRED})
    with _parsed(_PAGES):
        ingest_file(kb_conn, pdf)

    rows = kb_conn.execute("SELECT content, metadata FROM passages WHERE source_type = 'pdf'").fetchall()
    named = {"$f(x)$" in row["content"]: json.loads(row["metadata"]) for row in rows}
    assert named[True]["page_text"] == {"reader": "some-reader", "pages": [2]}
    assert named[True]["extractor"].startswith("pymupdf4llm")
    assert "page_text" not in named[False]


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_passage_held_twice_names_the_used_pages_of_both_places(kb_conn, tmp_path):
    pdf = _pdf(tmp_path, {"2": _REPAIRED, "3": _REPAIRED})
    with _parsed([(1, _CLEAN_PAGE), (2, _DAMAGED_PAGE), (3, _DAMAGED_PAGE)]):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["used"] == [2, 3]
    assert _used_pages(kb_conn) == {2, 3}


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_second_reingest_with_the_same_page_file_adds_nothing(kb_conn, tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    with _parsed(_PAGES):
        ingest_file(kb_conn, pdf)
        _pdf(tmp_path, {"2": _REPAIRED})
        first, second = reingest_file(kb_conn, pdf), reingest_file(kb_conn, pdf)

    assert first["page_text"]["used"] == [2] and first["chunks_added"] >= 1
    assert (second["chunks_added"], second["chunks_deleted"], second["page_text"]["used"]) == (0, 0, [2])
    assert "\ufffd" not in _texts(kb_conn)


# ---------------------------------------------------------------------------
# A formula or a table is a reason to use a page (#799)
# ---------------------------------------------------------------------------

_FORMULA = "\n$$\n\\delta(f) = \\max_{b \\in B} f(x + b)\n$$\n"


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(
    ("extra", "stored"),
    [
        (_FORMULA, "\\max_{b \\in B}"),
        ("\n$$E = 1$$\n", "$$E = 1$$"),
        ("\n| disk | kept |\n| --- | --- |\n| 3 | 12 |\n", "| 3 | 12 |"),
        ("\n|disk|kept|\n|:--|--:|\n|3|12|\n", "|3|12|"),
        ("\n<table><tr><td>disk</td></tr><tr><td>3</td></tr></table>\n", "| disk |\n| --- |\n| 3 |"),
    ],
)
def test_a_supplied_formula_or_table_replaces_an_undamaged_page(kb_conn, tmp_path, extra, stored):
    pdf = _pdf(tmp_path, {"1": _CLEAN_PAGE + extra})
    with _parsed([(1, _CLEAN_PAGE)]):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"] == {"reader": "some-reader", "used": [1], "refused": {}, "unneeded": 0}
    assert stored in _texts(kb_conn) and _used_pages(kb_conn) == {1}


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(
    "extra",
    [
        "",
        "\nThe opening $f(x)$ keeps them.\n",
        "\n$$$$\n",
        "\n$$ $$\n",
        "\n$$$$\nwords\n$$$$\n",
        "\n|---||\n",
        "\n---\n",
        "\na | b\n",
    ],
)
def test_a_supplied_page_without_a_formula_or_a_table_is_not_needed(kb_conn, tmp_path, extra):
    pdf = _pdf(tmp_path, {"1": _CLEAN_PAGE + "\nThe reader's own words.\n" + extra})
    with _parsed([(1, _CLEAN_PAGE)]):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"] == {"reader": "some-reader", "used": [], "refused": {}, "unneeded": 1}
    assert "The reader's own words." not in _texts(kb_conn)


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(
    ("supplied", "reason"),
    [
        ("## Results\n" + _FORMULA, "dropped text"),
        (_CLEAN_PAGE + "\n<table><tr><td>3", "table"),
        (_CLEAN_PAGE + _FORMULA + "\x01", "damaged"),
    ],
)
def test_a_refused_formula_or_table_leaves_the_undamaged_page(kb_conn, tmp_path, supplied, reason):
    pdf = _pdf(tmp_path, {"1": supplied})
    with _parsed([(1, _CLEAN_PAGE)]):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["refused"] == {"1": reason} and result["page_text"]["used"] == []
    assert _PROSE_OF_THE_CLEAN_PAGE in _texts(kb_conn) and _used_pages(kb_conn) == set()


# ---------------------------------------------------------------------------
# A repair is not undone quietly
# ---------------------------------------------------------------------------


def _repaired(conn, tmp_path):
    """A stored PDF whose page 2 came from its page file."""
    pdf = _pdf(tmp_path, {"2": _REPAIRED})
    with _parsed(_PAGES):
        ingest_file(conn, pdf)
    assert _used_pages(conn) == {2}
    return pdf


def _page_file(tmp_path, pages):
    _pdf(tmp_path, pages)


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("again", [ingest_file, reingest_file])
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda tmp_path: (tmp_path / "paper.pdf.pages.json").unlink(), "no page file is read for it"),
        (lambda tmp_path: _page_file(tmp_path, {"1": "Other."}), "the page file no longer holds it"),
        (lambda tmp_path: _page_file(tmp_path, {"2": "## Methods\n\nShort.\n"}), "dropped text"),
    ],
)
def test_an_ingest_that_would_undo_a_repair_is_refused(kb_conn, tmp_path, again, change, reason):
    pdf = _repaired(kb_conn, tmp_path)
    figures = ingest.pdf_image_dir(pdf, kb_conn)
    figures.mkdir(parents=True)
    (figures / "earlier.png").write_bytes(b"png")
    before = _hashes(kb_conn)
    change(tmp_path)

    with _parsed(_PAGES), pytest.raises(PageTextError, match=f"page 2: .*{reason}"):
        again(kb_conn, pdf)
    with _parsed(_PAGES), pytest.raises(PageTextError, match="page 2"):
        again(kb_conn, pdf, source_type="markdown")  # the stored document decides, not the type asked for
    pdf.write_bytes(b"")
    with pytest.raises(PageTextError, match="page 2"):
        again(kb_conn, pdf, source_type="markdown")  # nor whether it gives any text

    assert _hashes(kb_conn) == before and _used_pages(kb_conn) == {2}
    assert [file.name for file in figures.iterdir()] == ["earlier.png"]


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("again", [ingest_file, reingest_file])
def test_a_repaired_pdf_does_not_hold_back_another(kb_conn, tmp_path, again):
    other = tmp_path / "other.pdf"
    other.write_bytes(b"%PDF-1.4 other")
    with _parsed([(1, _CLEAN_PAGE)]):
        ingest_file(kb_conn, other)
    _repaired(kb_conn, tmp_path)

    with _parsed([(1, _CLEAN_PAGE)]):
        assert again(kb_conn, other)["chunks_added"] == 0


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_parser_page_that_is_no_longer_damaged_does_not_undo_a_repair_quietly(kb_conn, tmp_path):
    pdf = _repaired(kb_conn, tmp_path)
    with _parsed([(1, _CLEAN_PAGE), (2, _REPAIRED)]), pytest.raises(PageTextError, match="no longer damaged"):
        reingest_file(kb_conn, pdf)


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(
    ("change", "reason"),
    [
        (lambda tmp_path: _page_file(tmp_path, {"1": _CLEAN_PAGE}), "no formula or table for it"),
        (lambda tmp_path: (tmp_path / "paper.pdf.pages.json").unlink(), "no page file is read for it"),
    ],
)
def test_a_used_formula_page_is_not_undone_quietly(kb_conn, tmp_path, change, reason):
    pdf = _pdf(tmp_path, {"1": _CLEAN_PAGE + _FORMULA})
    with _parsed([(1, _CLEAN_PAGE)]):
        ingest_file(kb_conn, pdf)
    before = _hashes(kb_conn)
    change(tmp_path)

    with _parsed([(1, _CLEAN_PAGE)]), pytest.raises(PageTextError, match=f"page 1: .*{reason}"):
        reingest_file(kb_conn, pdf)

    assert _hashes(kb_conn) == before and _used_pages(kb_conn) == {1}


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_used_page_whose_passage_repeats_an_earlier_one_is_still_protected(kb_conn, tmp_path):
    pdf = _pdf(tmp_path, {"2": _REPAIRED, "3": _REPAIRED})
    pages = [(1, _CLEAN_PAGE), (2, _DAMAGED_PAGE), (3, _DAMAGED_PAGE)]
    with _parsed(pages):
        ingest_file(kb_conn, pdf)
    _page_file(tmp_path, {"2": _REPAIRED})

    with _parsed(pages), pytest.raises(PageTextError, match="page 3"):
        reingest_file(kb_conn, pdf)


@pytest.mark.usefixtures("stub_document_embedder")
def test_the_refusal_names_the_pages_by_reason(kb_conn, tmp_path):
    pdf = _pdf(tmp_path, {"2": _REPAIRED, "3": _REPAIRED.replace("Methods", "Appendix")})
    pages = [(1, _CLEAN_PAGE), (2, _DAMAGED_PAGE), (3, _DAMAGED_PAGE.replace("Methods", "Appendix"))]
    with _parsed(pages):
        ingest_file(kb_conn, pdf)
    (tmp_path / "paper.pdf.pages.json").unlink()

    with _parsed(pages), pytest.raises(PageTextError, match=r"pages 2, 3: no page file is read for it"):
        reingest_file(kb_conn, pdf)


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_page_file_that_gains_a_page_is_accepted(kb_conn, tmp_path):
    pdf = _repaired(kb_conn, tmp_path)
    pages = [(1, _CLEAN_PAGE), (2, _DAMAGED_PAGE), (3, _DAMAGED_PAGE.replace("Methods", "Appendix"))]
    _page_file(tmp_path, {"2": _REPAIRED, "3": _REPAIRED.replace("Methods", "Appendix")})
    with _parsed(pages):
        result = reingest_file(kb_conn, pdf)

    assert result["page_text"]["used"] == [2, 3] and _used_pages(kb_conn) == {2, 3}


def test_a_repair_stored_while_this_call_embedded_is_not_overwritten(kb_conn, tmp_path, stub_document_embedder):
    """Another call stores the repair after this one took the parser's pages: the check under the write lock sees it."""
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    with _parsed(_PAGES):
        ingest_file(kb_conn, pdf)
    other = get_connection(tmp_path / "test.db")

    def meanwhile(texts, **kwargs):
        if not (tmp_path / "raced").exists():
            (tmp_path / "raced").touch()
            _pdf(tmp_path, {"2": _REPAIRED})
            with _parsed(_PAGES):
                reingest_file(other, pdf)
            (tmp_path / "paper.pdf.pages.json").unlink()
        return embed(texts, **kwargs)

    embed = stub_document_embedder.embed
    racing = patch.object(stub_document_embedder, "embed", meanwhile)
    parsed = _parsed([(1, _CLEAN_PAGE), (2, _DAMAGED_PAGE + "\nA line the parser reads now.\n")])
    with parsed, racing, pytest.raises(PageTextError, match="page 2"):
        reingest_file(kb_conn, pdf)

    assert "$f(x)$" in _texts(kb_conn) and _used_pages(kb_conn) == {2}
    other.close()


# ---------------------------------------------------------------------------
# A folder
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_bad_page_file_fails_its_pdf_alone_and_no_page_file_is_a_document(kb_conn, tmp_path):
    folder = tmp_path / "corpus"
    (folder / "a").mkdir(parents=True)
    (folder / "b").mkdir()
    _pdf(folder / "a", {"1": "text"}, pdf_sha256="0" * 64)
    _pdf(folder / "b", {"2": _REPAIRED})
    with _parsed(_PAGES):
        results = ingest_directory(kb_conn, folder, extensions={".pdf", ".json"})

    assert [Path(result["file"]).parent.name for result in results] == ["a", "b"]
    assert "pdf_sha256" in results[0]["error"] and results[0]["chunks_added"] == 0
    assert results[1]["page_text"]["used"] == [2]


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("read", [ingest_file, reingest_file])
def test_a_passage_that_cannot_be_placed_names_its_sections_pages_and_is_counted(kb_conn, tmp_path, read):
    """The paper is stored all the same (#824); an answer without such a passage does not speak of it."""
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 a paper")
    with _parsed([(1, "## Methods\n\n" + "one two three " * 100), (2, "four five six " * 100)]):
        assert "pages_uncertain" not in ingest_file(kb_conn, pdf)
        with patch("knowledge_base.chunking._place", return_value=None):
            result = read(kb_conn, pdf)
    rows = [json.loads(row["metadata"]) for row in kb_conn.execute("SELECT metadata FROM passages")]
    assert result["pages_uncertain"] == len(rows) > 2
    assert [(row["pages"], row.get("own_pages")) for row in rows] == [([1, 2], None)] * len(rows)


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_passage_cut_again_for_the_embedder_is_counted_when_it_runs_over_pages(kb_conn, tmp_path):
    """Its pieces have the pages of the whole; on one page that is their own."""
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 a paper")

    def halves(_conn, texts, _resplit):
        return [[(0, text[: len(text) // 2]), (len(text) // 2, text[len(text) // 2 :])] for text in texts]

    pages = [
        (1, "## Methods\n\nOn the first page alone."),
        (2, "## Results\n\nOn the second"),
        (3, "and on the third."),
    ]
    with _parsed(pages), patch("knowledge_base.ingest._bounded_chunks", halves):
        result = ingest_file(kb_conn, pdf)
    rows = [json.loads(r["metadata"]) for r in kb_conn.execute("SELECT metadata FROM passages ORDER BY chunk_index")]
    assert [(row["pages"], row.get("own_pages")) for row in rows] == [([1], None)] * 2 + [([2, 3], None)] * 2
    assert result["pages_uncertain"] == 2


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("strategy", ["mechanical", "semantic"])
@pytest.mark.parametrize("words", [10, 60, 400], ids=["merged", "whole", "cut"])
def test_no_passage_names_a_page_without_text(kb_conn, tmp_path, strategy, words):
    """The parser can give a page up and find no text on it (#818): it is no part of the passages around it."""
    kb_conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('chunk_strategy', ?)", (strategy,))
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 a paper")
    text = {n: " ".join(f"p{n}w{i:03}" for i in range(words)) for n in (2, 4, 6)}
    pages = ["", f"## One\n\n{text[2]}", "", f"## Two\n\n{text[4]}", " \n", text[6], ""]
    with _parsed(list(enumerate(pages, 1))):
        ingest_file(kb_conn, pdf)
    rows = kb_conn.execute("SELECT content, metadata FROM passages ORDER BY chunk_index").fetchall()
    read = [sorted({int(n) for n in re.findall(r"p(\d)w\d{3}", row["content"])}) for row in rows]
    assert [json.loads(row["metadata"])["pages"] for row in rows] == read


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_page_without_text_still_counts_where_running_lines_are_told(kb_conn, tmp_path):
    """Two pages of three do not make a label a running header (#819), whether or not the third has text."""
    table = "|A|B|\n|---|---|\n" + "|x|1|\n" * 10
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 a paper")
    page = "The opening keeps the large grains. " * 40 + f"\n\nMean predictor\n\n{table}"
    with _parsed([(1, f"## Results\n\n{page}"), (2, page), (3, "")]):
        ingest_file(kb_conn, pdf)
    stored = [row["content"] for row in kb_conn.execute("SELECT content FROM passages") if "|x|" in row["content"]]
    assert stored and all("Mean predictor\n\n|A|B|" in content for content in stored)


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_passage_held_once_is_counted_once(kb_conn, tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 a paper")
    twice = [(1, "## Results\n\nOn the first"), (2, "and on the second.")]
    with (
        _parsed(twice),
        patch("knowledge_base.ingest._bounded_chunks", lambda _c, texts, _r: [[(0, "same"), (4, "same")]] * len(texts)),
    ):
        result = ingest_file(kb_conn, pdf)
    assert (result["passages"], result["pages_uncertain"]) == (1, 1)


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_passage_over_two_pages_is_marked_and_gets_the_mark_when_it_is_ingested_again(kb_conn, tmp_path):
    """Without the mark, two pages may be those of a section, as before #824 (#837); the text itself is unchanged."""
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 a paper")

    def marks():
        rows = kb_conn.execute("SELECT metadata FROM passages ORDER BY chunk_index")
        return [(held["pages"], held.get("own_pages")) for held in (json.loads(row["metadata"]) for row in rows)]

    with _parsed(
        [(1, "## Methods\n\nOn the first page alone."), (2, "## Results\n\nOn the second"), (3, "and third.")]
    ):
        result = ingest_file(kb_conn, pdf)
        assert marks() == [([1], None), ([2, 3], True)] and "pages_uncertain" not in result
        kb_conn.execute("UPDATE chunk_occurrences SET metadata = json_remove(metadata, '$.own_pages')")
        assert ingest_file(kb_conn, pdf)["chunks_added"] == 0
    assert marks() == [([1], None), ([2, 3], True)]
