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
import time
def to_markdown(path, pages, **kwargs):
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
    pdf = make_pdf(tmp_path / "slow.pdf", 4)

    start = time.monotonic()
    with (
        # Counted here and not by the child, which a loaded host may not start within the second.
        patch.object(pdf_parser.subprocess, "Popen", side_effect=subprocess.Popen) as launched,
        pytest.raises(PdfParseError, match=r"slow\.pdf.* time limit of 1 s"),
    ):
        ingest_file(kb_conn, pdf)

    assert time.monotonic() - start < 15
    assert launched.call_count == 1  # smaller slices would only hang again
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
    for killed_before in (False, True):
        if killed_before:  # an ingest killed mid-parse left the figures aside and a partial directory
            image_dir.rename(image_dir.with_name("extracted.earlier"))
            image_dir.mkdir()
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


def test_a_single_page_over_the_memory_limit_is_named(fake_parser, tmp_path, monkeypatch):
    fake_parser(HUNGRY.replace("HEAVIEST = 0", "HEAVIEST = 4"))
    monkeypatch.setattr(pdf_parser, "MEMORY_LIMIT_MB", 480)
    with pytest.raises(PdfParseError, match=r"hungry\.pdf: page 4 of the PDF exceeded .* memory limit of 480 MB"):
        parse_pdf(make_pdf(tmp_path / "hungry.pdf", 5))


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
