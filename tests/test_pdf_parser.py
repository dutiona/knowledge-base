"""One PDF cannot take the host down (#687): the parser runs in bounded child processes.

The child imports a fake ``pymupdf4llm`` from ``PYTHONPATH``, so these tests cross the real process boundary.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import time
from unittest.mock import patch

import fitz
import pytest

from knowledge_base import pdf_parser
from knowledge_base.db import get_connection, init_schema
from knowledge_base.exceptions import PdfParseError
from knowledge_base.ingest import ingest_directory, ingest_file, pdf_image_dir, reingest_file
from knowledge_base.pdf_parser import parse_pdf

PAGES = """
def to_markdown(path, pages, **kwargs):
    return [{"metadata": {"page_number": p + 1}, "text": f"## Page {p + 1}"} for p in pages]
"""
# It stops by itself at 1 GB, and at 30 s, so a missing bound fails the test and not the host.
ALLOCATES = """
import pathlib, time
def to_markdown(path, pages, image_path="", **kwargs):
    if "bad" in path:
        if image_path:
            pathlib.Path(image_path, "partial.png").write_bytes(b"x")
        held = []
        for _ in range(20):
            held.append(b"x" * (50 << 20))
            time.sleep(0.02)
    return [{"metadata": {"page_number": p + 1}, "text": f"## Page {p + 1} of {path}"} for p in pages]
"""
# 100 MB a page, all held until the call returns, as pymupdf4llm does; page HEAVIEST alone takes 600 MB.
HUNGRY = """
import pathlib, time
def to_markdown(path, pages, image_path="", **kwargs):
    held = []
    for p in pages:
        if image_path:
            pathlib.Path(image_path, f"page-{p + 1}-of-a-slice-of-{len(pages)}.png").write_bytes(b"x")
        held.append(b"x" * ((600 if p + 1 == HEAVIEST else 100) << 20))
        time.sleep(0.2)
    return [{"metadata": {"page_number": p + 1}, "text": f"## Page {p + 1}"} for p in pages]
HEAVIEST = 0
"""
HANGS = """
import pathlib, time
def to_markdown(path, pages, image_path="", **kwargs):
    for p in pages if image_path else ():
        pathlib.Path(image_path, f"page-{p + 1}-of-a-slice-of-{len(pages)}.png").write_bytes(b"x")
    time.sleep(30)
    return [{"metadata": {"page_number": p + 1}, "text": "late"} for p in pages]
"""


# Names each image as pymupdf4llm does: relative to the working folder when it is under it, else by its whole path.
ILLUSTRATES = """
import pathlib
def to_markdown(path, pages, image_path="", **kwargs):
    folder, text = pathlib.Path(image_path).resolve(), "words of the section " * 40
    for number in (1, 2):
        image = folder / f"figure-{number}.png"
        image.write_bytes(b"x")
        here = pathlib.Path.cwd()
        name = image.relative_to(here) if image.is_relative_to(here) else image
        text += f"\\n\\n![]({name.as_posix()})\\n\\nwhat figure {number} shows"
    return [{"metadata": {"page_number": p + 1}, "text": f"## Page {p + 1}\\n\\n{text}"} for p in pages]
"""


def make_pdf(path, pages=1, text="flat words"):
    with fitz.open() as doc:
        for number in range(pages):
            doc.new_page().insert_text((72, 72), f"{text} {number + 1}")
        doc.save(str(path))
    return path


@pytest.fixture
def fake_parser(tmp_path, monkeypatch):
    """Install the source of a fake pymupdf4llm for the parser's children."""
    lib = tmp_path / "fake-lib"
    lib.mkdir()
    monkeypatch.setenv("PYTHONPATH", str(lib))
    return lambda source: (lib / "pymupdf4llm.py").write_text(textwrap.dedent(source))


def _stored(conn):
    return conn.execute("SELECT DISTINCT source_uri FROM passages").fetchall()


def test_a_pdf_over_the_memory_limit_fails_alone(kb_conn, stub_document_embedder, fake_parser, tmp_path, monkeypatch):
    fake_parser(ALLOCATES)
    monkeypatch.setattr(pdf_parser, "MEMORY_LIMIT_MB", 300)
    docs = tmp_path / "docs"
    docs.mkdir()
    bad, good = make_pdf(docs / "a-bad.pdf"), make_pdf(docs / "b-good.pdf")

    failed, stored = ingest_directory(kb_conn, docs)

    assert (failed["file"], failed["chunks_added"], failed["chunks_skipped"]) == (bad.resolve().as_posix(), 0, 0)
    assert bad.resolve().as_posix() in failed["error"]
    assert "memory limit of 300 MB" in failed["error"]
    assert "error" not in stored
    assert [r["source_uri"] for r in _stored(kb_conn)] == [good.resolve().as_posix()]
    assert not pdf_image_dir(bad, kb_conn).exists()


def test_a_pdf_over_the_time_limit_is_refused(kb_conn, stub_document_embedder, fake_parser, tmp_path, monkeypatch):
    fake_parser(HANGS)
    monkeypatch.setattr(pdf_parser, "TIME_LIMIT_S", 1)
    pdf = make_pdf(tmp_path / "slow.pdf")

    start = time.monotonic()
    with (
        # Counted here and not by the child, which a loaded host may not start within the second.
        patch.object(pdf_parser.subprocess, "Popen", side_effect=subprocess.Popen) as launched,
        pytest.raises(PdfParseError, match=r"slow\.pdf.* time limit of 1 s"),
    ):
        ingest_file(kb_conn, pdf)

    assert time.monotonic() - start < 15
    assert launched.call_count == 1  # its only page: there is nothing to keep
    assert _stored(kb_conn) == []


def test_a_failed_reingest_keeps_the_chunks_and_figures(
    kb_conn, stub_document_embedder, fake_parser, tmp_path, monkeypatch
):
    pdf = make_pdf(tmp_path / "bad.pdf")
    fake_parser(PAGES)
    ingest_file(kb_conn, pdf)
    image_dir = pdf_image_dir(pdf, kb_conn)
    (image_dir / "figure.png").write_bytes(b"png")
    before = kb_conn.execute("SELECT id, content FROM chunks").fetchall()

    fake_parser(ALLOCATES)
    monkeypatch.setattr(pdf_parser, "MEMORY_LIMIT_MB", 300)
    with pytest.raises(PdfParseError):
        reingest_file(kb_conn, pdf)

    assert kb_conn.execute("SELECT id, content FROM chunks").fetchall() == before
    assert [p.name for p in image_dir.iterdir()] == ["figure.png"]
    assert [p.name for p in image_dir.parent.iterdir()] == [image_dir.name]


def test_slices_cover_every_page_once_and_in_order(fake_parser, tmp_path, monkeypatch):
    fake_parser(PAGES)
    monkeypatch.setattr(pdf_parser, "PAGES_PER_CHILD", 2)
    assert parse_pdf(make_pdf(tmp_path / "five.pdf", 5)) == [(n, f"## Page {n}") for n in range(1, 6)]


def test_a_slice_over_the_memory_limit_is_parsed_in_smaller_slices(fake_parser, tmp_path, monkeypatch):
    fake_parser(HUNGRY)
    monkeypatch.setattr(pdf_parser, "PAGES_PER_CHILD", 5)
    pdf, figures = make_pdf(tmp_path / "hungry.pdf", 6), tmp_path / "figures"
    whole = parse_pdf(pdf)

    monkeypatch.setattr(pdf_parser, "MEMORY_LIMIT_MB", 480)
    assert parse_pdf(pdf, figures) == whole == [(n, f"## Page {n}") for n in range(1, 7)]

    # Nothing stays of the slice of 5 that was killed after it had written figures.
    assert sorted(p.name for p in figures.iterdir()) == [
        f"page-{page}-of-a-slice-of-{size}.png" for page, size in enumerate((2, 2, 3, 3, 3, 1), start=1)
    ]


# ---------------------------------------------------------------------------
# A page that breaks a limit alone (#818)
# ---------------------------------------------------------------------------


@pytest.fixture
def children(monkeypatch):
    """The parser's launches as (mode, first page, pages, time limit); a slice that holds a page of ``broken`` breaks a
    limit after ``cost`` seconds of a clock that no test waits for."""

    class Children:
        def __init__(self):
            self.launches: list[tuple[str, int, int, float]] = []
            self.broken: set[int] = set()
            self.slow, self.pages, self.cost, self.untold, self.refuses_from = True, 0, None, False, None
            self.flat_holds = 20  # pages that a flat child can take
            self.now = 0.0

        def run(self, path, mode, first, count, image_dir, limit):
            wanted = range(first, min(first + count, self.pages))
            self.launches.append((mode, first + 1, len(wanted), limit))
            if mode == "readable":
                return {"page_count": self.pages, "pages": [(first + 1, "flat")], "left_out": 7}
            if mode == "flat":
                if len(wanted) > self.flat_holds:
                    return {"over": f"{path}: over", "slow": self.slow, "held": len(wanted), "page_count": self.pages}
                return {"page_count": self.pages, "pages": [(None, "flat") for _ in wanted]}
            if self.refuses_from is not None and first + 1 >= self.refuses_from:
                return {"refusal": "RuntimeError: no"}
            if self.broken & {p + 1 for p in wanted}:
                self.now += limit if self.cost is None else self.cost
                held, told = (0, 0) if self.untold else (len(wanted), self.pages)
                return {"over": f"{path}: over", "slow": self.slow, "held": held, "page_count": told}
            return {"page_count": self.pages, "pages": [(p + 1, f"## {p + 1}") for p in wanted]}

    fake = Children()
    monkeypatch.setattr(pdf_parser, "_run_child", fake.run)
    monkeypatch.setattr(pdf_parser.time, "monotonic", lambda: fake.now)
    return fake


@pytest.mark.parametrize(("source", "limits"), [(HUNGRY, {"MEMORY_LIMIT_MB": 480}), (HANGS, {"TIME_LIMIT_S": 4})])
def test_one_page_over_a_limit_gives_its_flat_text_and_the_others_are_parsed(
    fake_parser, tmp_path, monkeypatch, source, limits
):
    fake_parser(source.replace("HEAVIEST = 0", "HEAVIEST = 4").replace("sleep(30)", "sleep(30 if 3 in pages else 0)"))
    for name, value in {**limits, "LEAST_TIME_S": 2.0}.items():
        monkeypatch.setattr(pdf_parser, name, value)
    figures, unparsed = tmp_path / "figures", {}
    pages = parse_pdf(make_pdf(tmp_path / "one.pdf", 5), figures, unparsed)

    assert [number for number, _ in pages] == [1, 2, 3, 4, 5]
    assert pages[3][1] == "flat words 4"
    assert all("flat" not in text for number, text in pages if number != 4)
    assert unparsed == {4: 0}
    # Slices of 5, then 2 and 3, then 1 and 2 of the last 3: only those that ended keep their figures.
    assert sorted(file.name for file in figures.iterdir()) == [
        "page-1-of-a-slice-of-2.png",
        "page-2-of-a-slice-of-2.png",
        "page-3-of-a-slice-of-1.png",
        "page-5-of-a-slice-of-1.png",
    ]


def test_type_too_small_to_read_is_left_out_and_counted(fake_parser, tmp_path, monkeypatch):
    fake_parser(HUNGRY.replace("HEAVIEST = 0", "HEAVIEST = 1"))
    monkeypatch.setattr(pdf_parser, "MEMORY_LIMIT_MB", 480)
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), "The factors are weakly correlated.", fontsize=9)
        page.insert_text((72, 84), "Second line.", fontsize=2)
        for row in range(6):
            page.insert_text((72, 200 + 40 * row), f"0.1{row}", fontsize=0.4)
        doc.new_page().insert_text((72, 72), "next")
        doc.save(str(tmp_path / "map.pdf"))
    unparsed = {}
    pages = parse_pdf(tmp_path / "map.pdf", None, unparsed)

    assert " ".join((pages[0][1]).split()) == "The factors are weakly correlated. Second line."
    assert unparsed == {1: 6}


def test_a_space_set_apart_still_parts_two_words(fake_parser, tmp_path, monkeypatch):
    fake_parser(HUNGRY.replace("HEAVIEST = 0", "HEAVIEST = 1"))
    monkeypatch.setattr(pdf_parser, "MEMORY_LIMIT_MB", 480)
    with fitz.open() as doc:
        writer, at = fitz.TextWriter(doc.new_page().rect), fitz.Point(72, 72)
        # Each space is a span of its own; the second is in type too small to read.
        for text, font, size in (
            ("Factor", "helv", 9),
            (" ", "cour", 9),
            ("Miner", "tiro", 9),
            (" ", "cour", 1),
            ("X", "helv", 9),
        ):
            _, at = writer.append(at, text, font=fitz.Font(font), fontsize=size)
        writer.write_text(doc[0])
        doc.new_page()
        doc.save(str(tmp_path / "fonts.pdf"))
    assert parse_pdf(tmp_path / "fonts.pdf")[0][1] == "Factor Miner X"


def test_a_page_without_text_is_empty_and_named(fake_parser, tmp_path, monkeypatch):
    fake_parser(HUNGRY.replace("HEAVIEST = 0", "HEAVIEST = 1"))
    monkeypatch.setattr(pdf_parser, "MEMORY_LIMIT_MB", 480)
    with fitz.open() as doc:
        doc.new_page().draw_rect(fitz.Rect(72, 72, 200, 200))
        doc.new_page()
        doc.save(str(tmp_path / "drawing.pdf"))
    unparsed = {}
    pages = parse_pdf(tmp_path / "drawing.pdf", None, unparsed)
    assert pages[0] == (1, "") and [number for number, _ in pages] == [1, 2] and unparsed == {1: 0}


def test_a_document_that_breaks_no_limit_names_no_page(fake_parser, tmp_path):
    fake_parser(PAGES)
    unparsed = {}
    assert len(parse_pdf(make_pdf(tmp_path / "five.pdf", 5), None, unparsed)) == 5
    assert unparsed == {}


# The parser's answer for a stamped scan (#866): the stamp and the picture, without the text hidden under it.
STAMPED = """
def to_markdown(path, pages, **kwargs):
    text = "stamp of the shop\\n\\n![](scan.pdf-0001-00.png)"
    return [{"metadata": {"page_number": p + 1}, "text": text} for p in pages]
"""


@pytest.mark.parametrize(
    ("stamp", "words", "taken"),
    [
        ("stamp of the shop", 39, False),  # 14 letters of 195: too little text of its own to tell
        ("stamp of the shop", 40, True),
        ("stamp of my old bookshop", 40, False),  # 20 letters of 200, a tenth
        ("stamp of my old bookshop", 41, True),
        (
            "[stamp of the shop](https://shop.example/S0140-6736(20)30183-5/a-long-name)",
            40,
            True,
        ),  # the address is no text
    ],
)
def test_a_page_that_the_parser_drops_is_read_from_its_own_text(fake_parser, tmp_path, stamp, words, taken):
    fake_parser(STAMPED.replace("stamp of the shop", stamp))
    with fitz.open() as doc:
        for _ in range(5):  # more pages than a document may lose to the limits
            doc.new_page().insert_textbox((72, 72, 500, 700), "words " * words)
        doc.save(str(tmp_path / "scan.pdf"))
    unparsed = {}
    pages = parse_pdf(tmp_path / "scan.pdf", None, unparsed)

    assert [number for number, _ in pages] == [1, 2, 3, 4, 5]
    assert all(("words words" in text) is taken and text.endswith("![](scan.pdf-0001-00.png)") for _, text in pages)
    assert unparsed == (dict.fromkeys(range(1, 6), 0) if taken else {})


def test_type_too_small_to_read_does_not_make_a_page_look_dropped(fake_parser, tmp_path):
    """A heat map: the parser leaves the numbers in its cells out, as it should."""
    fake_parser(STAMPED)
    with fitz.open() as doc:
        page = doc.new_page()
        page.insert_text((72, 72), "stamp of the shop")
        page.insert_textbox((72, 100, 500, 700), "0123456789 " * 60, fontsize=0.5)
        doc.save(str(tmp_path / "map.pdf"))
    unparsed = {}
    assert parse_pdf(tmp_path / "map.pdf", None, unparsed)[0][1].startswith("stamp") and unparsed == {}


def test_a_page_whose_own_text_cannot_be_read_stays_as_parsed(tmp_path, monkeypatch):
    path, out = make_pdf(tmp_path / "scan.pdf", 2, ("words " * 7 + "\n") * 6), tmp_path / "pages.json"
    monkeypatch.setattr(sys, "argv", ["parser", "markdown", str(path), "0", "2", "30", str(out)])
    monkeypatch.setattr(pdf_parser, "_markdown_pages", lambda *_: [(1, "## One"), (2, "## Two")])
    monkeypatch.setattr(pdf_parser.signal, "alarm", lambda _seconds: None)
    readable = pdf_parser._readable

    def _broken_first(page):
        if page.number == 0:
            raise RuntimeError("a broken font")
        return readable(page)

    monkeypatch.setattr(pdf_parser, "_readable", _broken_first)
    pdf_parser.main()
    said = json.loads(out.read_text())
    assert said["pages"][0] == [1, "## One"] and "words words" in said["pages"][1][1]
    assert said["dropped"] == {"2": 0} and "refusal" not in said


def test_a_stamped_scan_gives_the_text_hidden_under_its_picture(tmp_path):
    """With the real parser, which takes the visible stamp for all the text there is."""
    hidden = "Cubical homology tells the shapes of an image apart by their holes and their parts. " * 12
    with fitz.open() as doc:
        page = doc.new_page()
        picture = fitz.Pixmap(fitz.csGRAY, fitz.IRect(0, 0, 60, 80))
        picture.clear_with(230)
        page.insert_image(page.rect, pixmap=picture)
        page.insert_textbox((60, 60, 540, 700), hidden, fontsize=10, render_mode=3)
        page.insert_text((60, 780), "Authorized use limited to one shop.", fontsize=7)
        doc.save(str(tmp_path / "scan.pdf"))
    unparsed = {}
    ((number, text),) = parse_pdf(tmp_path / "scan.pdf", None, unparsed)
    assert number == 1 and " ".join(text.split()).count("Cubical homology") == 12 and "Authorized use" in text
    assert unparsed == {1: 0}


def test_half_of_a_slow_slice_gets_half_its_time(children, tmp_path):
    children.pages, children.broken = 20, {6}
    unparsed = {}
    pages = parse_pdf(tmp_path / "a.pdf", None, unparsed)

    assert [number for number, _ in pages] == list(range(1, 21)) and unparsed == {6: 7}
    broken = [
        limit for mode, first, count, limit in children.launches if mode == "markdown" and first <= 6 < first + count
    ]
    assert broken == [600, 300, 150, 75, 37.5]
    assert children.now == sum(broken)


def test_half_of_a_heavy_slice_keeps_its_time(children, tmp_path):
    children.pages, children.broken, children.slow, children.cost = 12, {6}, False, 340
    parse_pdf(tmp_path / "a.pdf")
    assert {limit for _, _, _, limit in children.launches} == {600}


def test_a_parser_that_hangs_on_every_page_is_given_up(children, tmp_path):
    children.pages, children.broken = 200, set(range(1, 201))
    with pytest.raises(PdfParseError, match="over; pages 1, 2, 3 had broken a limit before"):
        parse_pdf(tmp_path / "a.pdf")
    assert children.now == 1380 and len([launch for launch in children.launches if launch[0] == "markdown"]) == 10


def test_a_document_that_loses_too_much_time_is_given_up(children, tmp_path):
    children.pages, children.broken = 200, {11, 61, 111}
    with pytest.raises(
        PdfParseError, match=r"2925 s went to slices that broke a limit; pages 11, 61 had broken a limit before"
    ):
        parse_pdf(tmp_path / "a.pdf")
    assert 2400 < children.now <= 3000


@pytest.mark.parametrize(("pages", "said"), [(1, "over$"), (3, "over; pages 1, 2 had broken a limit before$")])
def test_a_document_without_one_parsed_page_is_refused(children, tmp_path, pages, said):
    children.pages, children.broken = pages, set(range(1, pages + 1))
    with pytest.raises(PdfParseError, match=said):
        parse_pdf(tmp_path / "a.pdf")


def test_a_child_killed_before_it_told_its_pages_names_none(children, tmp_path):
    children.pages, children.broken, children.untold = 5, {2}, True
    with pytest.raises(PdfParseError, match=r"a\.pdf: over$"):
        parse_pdf(tmp_path / "a.pdf")
    assert len(children.launches) == 1


def test_a_flat_document_is_halved_on_memory_and_refused_on_time(children, tmp_path):
    """As before #818: the flat fallback of a whole document gives up no page."""
    children.pages, children.refuses_from, children.flat_holds, children.slow = 40, 1, 5, False
    unparsed = {}
    assert parse_pdf(tmp_path / "a.pdf", None, unparsed) == [(None, "flat")] * 40 and unparsed == {}

    children.flat_holds = 0
    with pytest.raises(PdfParseError, match=r"a\.pdf: over$"):
        parse_pdf(tmp_path / "a.pdf")

    children.flat_holds, children.slow, children.launches = 5, True, []
    with pytest.raises(PdfParseError, match=r"a\.pdf: over$"):
        parse_pdf(tmp_path / "a.pdf")
    assert [launch[0] for launch in children.launches] == ["markdown", "flat"]


def test_a_document_refused_later_is_flat_and_names_no_page(children, tmp_path):
    children.pages, children.broken, children.refuses_from = 40, {6}, 21
    unparsed = {}
    pages = parse_pdf(tmp_path / "a.pdf", None, unparsed)
    assert pages == [(None, "flat")] * 40 and unparsed == {}


@pytest.mark.parametrize(
    "source", ["raise ImportError('absent')", "def to_markdown(*a, **k): raise RuntimeError('no')"]
)
def test_a_refused_pdf_is_flat_text_on_every_page(fake_parser, tmp_path, monkeypatch, source):
    fake_parser(source)
    monkeypatch.setattr(pdf_parser, "PAGES_PER_CHILD", 2)
    pages = parse_pdf(make_pdf(tmp_path / "flat.pdf", 3))
    assert [(number, text.strip()) for number, text in pages] == [(None, f"flat words {n}") for n in (1, 2, 3)]


def test_a_refusal_leaves_no_figure_of_the_slices_before_it(fake_parser, tmp_path, monkeypatch):
    fake_parser(HUNGRY.replace("held = []", "held = []\n    if 2 in pages: raise RuntimeError('no')"))
    monkeypatch.setattr(pdf_parser, "PAGES_PER_CHILD", 2)
    figures = tmp_path / "figures"
    assert [number for number, _ in parse_pdf(make_pdf(tmp_path / "late.pdf", 3), figures)] == [None] * 3
    assert list(figures.iterdir()) == []


def test_the_flat_fallback_is_bounded_too(fake_parser, tmp_path, monkeypatch):
    fake_parser("raise ImportError('absent')")
    parse_child = pdf_parser._run_child

    def limit_the_flat_child(path, mode, *rest):
        if mode == "flat":
            monkeypatch.setattr(pdf_parser, "MEMORY_LIMIT_MB", 1)
        return parse_child(path, mode, *rest)

    monkeypatch.setattr(pdf_parser, "_run_child", limit_the_flat_child)
    with pytest.raises(PdfParseError, match="memory limit"):
        parse_pdf(make_pdf(tmp_path / "flat.pdf"))


def test_a_parser_crash_names_the_file_and_the_cause(fake_parser, tmp_path):
    fake_parser("import os\ndef to_markdown(*a, **k): os.abort()")
    with pytest.raises(PdfParseError, match=r"crash\.pdf.* exited -6"):
        parse_pdf(make_pdf(tmp_path / "crash.pdf"))
    (tmp_path / "broken.pdf").write_bytes(b"%PDF-1.4 fake")
    with pytest.raises(PdfParseError, match=r"broken\.pdf.*FileDataError"):
        parse_pdf(tmp_path / "broken.pdf")


def test_a_child_whose_memory_cannot_be_read_is_killed(fake_parser, tmp_path, monkeypatch):
    fake_parser(HANGS)
    monkeypatch.setattr(pdf_parser, "_memory_mb", lambda _pid: None)
    monkeypatch.setattr(pdf_parser, "_EXIT_GRACE_S", 0.2)
    with pytest.raises(PdfParseError, match="cannot be bounded"):
        parse_pdf(make_pdf(tmp_path / "blind.pdf"))


def test_a_pdf_is_cut_the_same_wherever_its_images_are_stored(
    stub_document_embedder, fake_parser, tmp_path, monkeypatch
):
    """The data folder's path and the working folder leave no trace in the passages (#728)."""
    fake_parser(ILLUSTRATES)
    pdf = make_pdf(tmp_path / "a.pdf", pages=2)
    places = {"short": tmp_path / "d", "long": tmp_path / ("a long name for a folder " * 8), "here": tmp_path / "w"}
    cut = {}
    for name, data in places.items():
        data.mkdir()
        monkeypatch.setenv("KNOWLEDGE_BASE_DATA_DIR", str(data))
        monkeypatch.chdir(data if name == "here" else tmp_path)
        conn = get_connection(tmp_path / f"{name}.db")
        init_schema(conn)
        ingest_file(conn, pdf)
        cut[name] = [tuple(r) for r in conn.execute("SELECT content, metadata FROM passages ORDER BY chunk_index")]
        assert {f.name for f in pdf_image_dir(pdf, conn).iterdir()} == {"figure-1.png", "figure-2.png"}
        conn.close()

    assert cut["short"] == cut["long"] == cut["here"]
    assert "![](figure-1.png)" in "".join(text for text, _ in cut["short"])


def test_the_ingesting_process_never_loads_the_parser():
    """The parser's memory, and its growth, stay in children that exit."""
    loaded = subprocess.run(  # noqa: S603  # fixed argv
        [sys.executable, "-c", "import json, sys, knowledge_base.ingest; print(json.dumps(sorted(sys.modules)))"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert not {"fitz", "pymupdf", "pymupdf4llm"} & set(json.loads(loaded.stdout))


@pytest.mark.slow
def test_slices_give_the_text_of_a_single_call(tmp_path, monkeypatch):
    pdf = make_pdf(tmp_path / "real.pdf", 3, "An ordinary sentence of the document, page")
    whole = parse_pdf(pdf)
    monkeypatch.setattr(pdf_parser, "PAGES_PER_CHILD", 1)
    assert parse_pdf(pdf) == whole
    assert [number for number, _ in whole] == [1, 2, 3]
