"""Which documents hold a stored passage: ``chunk_occurrences`` and ``document_sessions`` (#611, #173)."""

from __future__ import annotations

import json
import random
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from knowledge_base.conclusions import get_conclusions, record_conclusion
from knowledge_base.db import (
    co_occurrence_pairs,
    delete_chunks_cascade,
    get_connection,
    get_index_stats,
    insert_chunk_vec,
    rename_document,
)
from knowledge_base.embed_swap import backfill_space, create_space, promote_space, truncated_chunks
from knowledge_base.exceptions import KnowledgeBaseError, ValidationError
from knowledge_base.ingest import (
    Figure,
    _hold,
    ingest_directory,
    ingest_file,
    ingest_text,
    pdf_image_dir,
    reingest_file,
    remove_document,
    replace_figures,
)
from knowledge_base.search import FUSION_HEAD, SearchTrace, search
from knowledge_base.papers import (
    add_relationship,
    get_paper_chunks,
    register_paper,
    relocate_paper,
    suggest_relationships,
)
from knowledge_base.vision import CaptionMap, _collect_extracted_images, _extract_captions, _persist_figures
from knowledge_base.web import _replace_figures
from tests.conftest import StubEmbedder, add_chunk, add_revision, assert_current_chunks
from tests.declared_env import TEST_EMBED_DIM, TEST_EMBED_MODEL

NOTE = "content:///note.md"
PAGE = "https://page.example.test/article"
SHARED = "Grayscale opening removes the bright details smaller than its structuring element."
OWN = "A second passage that only one of the two documents holds."
VECTOR = [0.1] * TEST_EMBED_DIM
RETRY = "another call changed some of the same passages meanwhile; the document was not stored, retry"


@pytest.fixture
def store(kb_conn: sqlite3.Connection, stub_document_embedder: StubEmbedder) -> Iterator[sqlite3.Connection]:
    """A store that must end sound: no chunk without a document, no document without a head that holds
    passages, no dangling row, and vectors counted right."""
    yield kb_conn
    orphans = "SELECT COUNT(*) FROM chunks WHERE id NOT IN (SELECT chunk_id FROM chunk_occurrences)"
    assert kb_conn.execute(orphans).fetchone()[0] == 0
    assert kb_conn.execute("PRAGMA foreign_key_check").fetchall() == []
    held = "SELECT source_uri, revision FROM chunk_occurrences"
    assert kb_conn.execute(f"SELECT source_uri, head FROM documents EXCEPT {held}").fetchall() == []  # noqa: S608
    without_document = "SELECT source_uri FROM chunk_occurrences EXCEPT SELECT source_uri FROM documents"
    assert kb_conn.execute(without_document).fetchall() == []
    for table, count in kb_conn.execute("SELECT table_name, chunk_count FROM embed_spaces").fetchall():
        assert kb_conn.execute(f"SELECT COUNT(*) FROM [{table}]").fetchone()[0] == count  # noqa: S608  # registry name


def _holders(conn: sqlite3.Connection, content: str) -> list[tuple[str, str, int]]:
    """The (source_uri, source_type, chunk_index) of each document holding *content*, the first holder first."""
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT source_uri, source_type, chunk_index FROM passages WHERE content = ? ORDER BY occurrence_id",
            (content,),
        )
    ]


def _file(tmp_path: Path, name: str, text: str) -> tuple[Path, str]:
    path = tmp_path / "docs" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return path, path.resolve().as_posix()


# --- every holder is recorded -----------------------------------------------------


def test_a_second_document_holds_the_passage_too(store, stub_document_embedder):
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")
    ingest_text(store, SHARED, source_uri=NOTE, source_type="markdown")

    assert stub_document_embedder == [SHARED]
    assert store.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
    assert _holders(store, SHARED) == [(PAGE, "web", 0), (NOTE, "markdown", 0)]


@pytest.mark.parametrize("name", ["paper.pdf", "note.md"])
def test_a_document_that_comes_back_empty_keeps_its_text(store, tmp_path, name):
    """A PDF that a parser reads as empty, or an emptied file, must not vanish from the searches."""
    path, uri = _file(tmp_path, name, SHARED)
    for text in (SHARED, "", " \n"):
        path.write_text(text)
        with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, text)]):
            result = ingest_file(store, path)
    assert (result["chunks_added"], result["chunks_skipped"]) == (0, 0)
    assert _holders(store, SHARED) == [(uri, "pdf" if name.endswith("pdf") else "markdown", 0)]
    assert [hit.content for hit in search(store, "grayscale opening", mode="fts")] == [SHARED]


@pytest.mark.parametrize("figure_first", [True, False])
def test_a_figure_never_takes_a_text_row(store, figure_first):
    def figure():
        _replace_figures(store, PAGE, (0, None), [(9000, SHARED, "{}", VECTOR, None)])

    def text():
        ingest_text(store, SHARED, source_uri=PAGE, source_type="web")

    for write in (figure, text) if figure_first else (text, figure):
        write()

    assert _holders(store, SHARED) == [(PAGE, "web", 0)]


def test_a_late_figure_extraction_leaves_the_text_published_meanwhile(store):
    """An extraction names the figures it replaces when it starts; by its end one can have become the page's text."""
    _replace_figures(store, PAGE, (0, None), [(9000, SHARED, "{}", VECTOR, None)])
    old = [chunk_id for (chunk_id,) in store.execute("SELECT id FROM passages")]
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")

    replace_figures(store, PAGE, old, [(9000, SHARED, "{}", VECTOR, None)])

    assert _holders(store, SHARED) == [(PAGE, "web", 0)]


def _remove_page_while_embedding(embedder: StubEmbedder, db: Path) -> None:
    """Another call removes PAGE's document while the next one embeds."""

    def answer(texts, **_kwargs) -> list:
        other = get_connection(db)
        remove_document(other, PAGE)
        other.close()
        return [VECTOR for _ in texts]

    embedder.answer = answer


@pytest.mark.parametrize("surface", ["text", "file", "command"])
def test_a_passage_deleted_while_the_rest_embeds_stores_nothing(
    store, stub_document_embedder, tmp_path, monkeypatch, capsys, surface
):
    from knowledge_base import indexer

    monkeypatch.setattr("knowledge_base.ingest._chunk_text", lambda text: text.split("\n\n"))
    db = tmp_path / "test.db"
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")
    path, _uri = _file(tmp_path, "a.md", f"{SHARED}\n\n{OWN}")

    _remove_page_while_embedding(stub_document_embedder, db)
    if surface == "command":
        with pytest.raises(SystemExit):
            indexer.main(["--db", str(db), "ingest", str(path)])
        assert RETRY in json.loads(capsys.readouterr().err)["error"]
    else:
        with pytest.raises(KnowledgeBaseError, match=RETRY):
            if surface == "file":
                ingest_file(store, path)
            else:
                ingest_text(store, path.read_text(), source_uri=NOTE, source_type="markdown")

    assert not store.in_transaction
    assert store.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0


def test_a_reingest_that_loses_a_passage_keeps_the_stored_document(
    store, stub_document_embedder, tmp_path, monkeypatch
):
    monkeypatch.setattr("knowledge_base.ingest._chunk_text", lambda text: text.split("\n\n"))
    path, uri = _file(tmp_path, "a.md", OWN)
    ingest_file(store, path)
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")
    path.write_text(f"{SHARED}\n\nA new passage.")

    _remove_page_while_embedding(stub_document_embedder, tmp_path / "test.db")
    with pytest.raises(KnowledgeBaseError, match=RETRY):
        reingest_file(store, path)

    assert not store.in_transaction
    assert [r["content"] for r in store.execute("SELECT content FROM chunks")] == [OWN]
    assert _holders(store, OWN) == [(uri, "markdown", 0)]


def test_a_session_pairs_only_the_documents_ingested_in_it(store):
    ingest_text(store, SHARED, source_uri="content:///first", source_type="markdown", session_id="s1")
    ingest_text(store, SHARED, source_uri="content:///second", source_type="markdown", session_id="s2")
    ingest_text(store, OWN, source_uri="content:///third", source_type="markdown", session_id="s2")

    pairs = co_occurrence_pairs(store)
    assert [(p["source_uri_a"], p["source_uri_b"]) for p in pairs] == [("content:///second", "content:///third")]


# --- a document lets go; the chunk leaves with its last document --------------------


def test_a_chunk_leaves_with_its_last_document(store):
    for uri, session in ((PAGE, "s1"), (NOTE, "s1")):
        ingest_text(store, SHARED, source_uri=uri, source_type="markdown", session_id=session)
    ingest_text(store, OWN, source_uri=PAGE, source_type="markdown", session_id="s1")

    assert remove_document(store, PAGE) == {"source_uri": PAGE, "chunks_deleted": 1, "chunks_kept": 1}
    assert _holders(store, SHARED) == [(NOTE, "markdown", 0)]
    assert [tuple(r) for r in store.execute("SELECT * FROM document_sessions")] == [(NOTE, "s1")]
    assert remove_document(store, NOTE) == {"source_uri": NOTE, "chunks_deleted": 1, "chunks_kept": 0}
    for table in ("chunks", "chunk_occurrences", "document_sessions"):
        assert store.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0  # noqa: S608  # literal names


def test_remove_leaves_another_papers_links_alone(store, tmp_path):
    """Each paper links to the passage both contain; the removed one's links go, the other's and its evidence stay."""
    draft, draft_uri = _file(tmp_path, "draft.md", SHARED)
    published, published_uri = _file(tmp_path, "published.md", SHARED)
    papers = []
    for path, uri in ((draft, draft_uri), (published, published_uri)):
        ingest_file(store, path)
        papers.append(paper := register_paper(store, uri, source_uri=uri)["paper_id"])
        chunk = store.execute("SELECT id FROM chunks").fetchone()[0]
        store.execute("UPDATE papers SET abstract_chunk_id = ? WHERE id = ?", (chunk, paper))
        store.execute("INSERT INTO methods (name, paper_id, chunk_id) VALUES ('opening', ?, ?)", (paper, chunk))
        store.execute("INSERT INTO datasets (name, paper_id, chunk_id) VALUES ('grains', ?, ?)", (paper, chunk))
        store.execute("INSERT INTO metrics (name, value, paper_id, chunk_id) VALUES ('area', 1, ?, ?)", (paper, chunk))
        entity = store.execute(
            "INSERT INTO entities (canonical_name, entity_type, paper_id) VALUES ('opening', 'method', ?)", (paper,)
        ).lastrowid
        store.execute(
            "INSERT INTO entity_mentions (entity_id, surface_form, chunk_id) VALUES (?, 'opening', ?)", (entity, chunk)
        )
    add_relationship(store, papers[0], papers[1], "cites", evidence_chunk_id=chunk)
    conclusion = record_conclusion(store, "claim", source_chunk_ids=[chunk])["conclusion_id"]
    store.commit()
    draft.unlink()

    remove_document(store, draft_uri)

    named = [(table, "chunk_id") for table in ("methods", "datasets", "metrics")]
    for table, column in (("papers", "abstract_chunk_id"), *named):
        links = store.execute(f"SELECT {column} FROM {table} ORDER BY id")  # noqa: S608  # literal names
        assert [r[0] for r in links] == [None, chunk]
    mentions = store.execute("SELECT e.paper_id FROM entity_mentions m JOIN entities e ON e.id = m.entity_id")
    assert [r[0] for r in mentions] == [papers[1]]
    assert store.execute("SELECT evidence_chunk_id FROM relationships").fetchone()[0] == chunk
    assert [c["id"] for c in get_conclusions(store)] == [conclusion]


@pytest.mark.parametrize("kind", ["pdf", "web"])
def test_an_identical_figure_keeps_its_id(store, kind):
    def extract(*descriptions: str) -> int:
        if kind == "web":
            figures: list[Figure] = [(9000 + i, d, "{}", VECTOR, None) for i, d in enumerate(descriptions)]
            return _replace_figures(store, PAGE, (0, None), figures)[0]
        found = {"figure_type": "chart", "title": "T", "entities_mentioned": []}
        results = {0: [{**found, "description": d} for d in descriptions]}
        return _persist_figures(store, PAGE, None, results, CaptionMap({}, {}), "vision-model", None)

    def ids() -> dict[str, int]:
        return {r["content"]: r["id"] for r in store.execute("SELECT content, id FROM passages")}

    assert extract("the kept figure", "the figure that goes") == 2
    before = ids()
    assert extract("a new figure", "the kept figure") == 2
    after = ids()

    kept, gone, new = (next((c for c in {**before, **after} if w in c), "") for w in ("kept", "goes", "new"))
    assert set(after) == {kept, new}
    assert gone in before and after[kept] == before[kept]


def test_a_figure_stays_with_its_first_writer(store):
    """The screenshot and the inline images of a page can say the same: clearing one range leaves the other's figure."""

    def write(lo: int, *texts: str) -> None:
        figures: list[Figure] = [(lo + i, text, "{}", VECTOR, None) for i, text in enumerate(texts)]
        _replace_figures(store, PAGE, (lo, lo + 1000), figures)

    write(1000, "a bar chart", "a bar chart")
    write(2000, "a bar chart")
    assert _holders(store, "a bar chart") == [(PAGE, "figure", 1000)]
    write(2000)
    assert _holders(store, "a bar chart") == [(PAGE, "figure", 1000)]


# --- re-ingest replaces only what changed -----------------------------------------


@pytest.fixture
def by_paragraph(monkeypatch) -> None:
    """Cut a text file at its blank lines, so a test says which passages change."""
    monkeypatch.setattr("knowledge_base.ingest._chunk_text", lambda text: text.split("\n\n"))


def _ids(conn: sqlite3.Connection, uri: str) -> dict[str, int]:
    return {
        r["content"]: r["id"] for r in conn.execute("SELECT content, id FROM passages WHERE source_uri = ?", (uri,))
    }


@pytest.mark.usefixtures("by_paragraph")
def test_reingesting_one_document_keeps_the_passage_searchable_through_the_other(store, tmp_path):
    a, a_uri = _file(tmp_path, "a.md", SHARED)
    b, b_uri = _file(tmp_path, "b.md", f"{SHARED}\n\n{OWN}")
    ingest_file(store, a)
    ingest_file(store, b)

    a.write_text("Entirely other words, on another subject than the one before.")
    assert reingest_file(store, a) == {"file": a_uri, "chunks_deleted": 0, "chunks_added": 1}
    (hit,) = search(store, "grayscale opening", mode="fts")
    assert hit.content == SHARED
    assert _holders(store, SHARED) == [(b_uri, "markdown", 0)]

    b.write_text(OWN)
    assert reingest_file(store, b, allow_less_text=True) == {"file": b_uri, "chunks_deleted": 1, "chunks_added": 0}
    assert search(store, "grayscale opening", mode="fts") == []


def _pdf_paper(conn: sqlite3.Connection, tmp_path: Path) -> tuple[Path, str, int]:
    """An ingested, registered PDF of two passages with one extracted figure; its pages are ``parse_pdf``'s patch."""
    path, uri = _file(tmp_path, "paper.pdf", "%PDF-1.4 fake")
    ingest_file(conn, path)
    paper = register_paper(conn, "P", source_uri=uri)["paper_id"]
    _replace_figures(conn, uri, (0, None), [(1_000_000, "a figure of the paper", "{}", VECTOR, None)])
    return path, uri, paper


def test_an_unchanged_reingest_keeps_ids_conclusions_and_figures(store, stub_document_embedder, tmp_path):
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, SHARED), (2, OWN)]):
        path, uri, paper = _pdf_paper(store, tmp_path)
        before = _ids(store, uri)
        assert len(before) > 1
        conclusion = record_conclusion(store, "claim", source_chunk_ids=list(before.values()))["conclusion_id"]
        abstract = store.execute("SELECT abstract_chunk_id FROM papers WHERE id = ?", (paper,)).fetchone()[0]
        stub_document_embedder.clear()

        assert reingest_file(store, path) == {
            "file": uri,
            "chunks_deleted": 0,
            "chunks_added": 0,
            "passages": 1,
            "damaged_passages": 0,
        }

    assert _ids(store, uri) == before
    assert stub_document_embedder == []
    (entry,) = get_conclusions(store)
    assert (entry["id"], entry["source_chunk_ids"]) == (conclusion, list(before.values()))
    assert store.execute("SELECT abstract_chunk_id FROM papers WHERE id = ?", (paper,)).fetchone()[0] == abstract


_NO_TEXT = "nothing was {}: no text was found in this file"
_SAME = "Running this again on the same file gives the same answer."
_SCAN = "A PDF without text is usually a scan, pictures of its pages."
_STAYS = "The text stored from it earlier stays."


@pytest.mark.parametrize("name", ["paper.pdf", "note.md"])
@pytest.mark.parametrize("empty", ["", " \n\n"])
def test_a_reingest_of_a_file_that_comes_back_empty_changes_nothing(store, tmp_path, name, empty):
    """#844: it deleted the document, and the conclusions that rested on it alone."""
    path, uri = _file(tmp_path, name, SHARED)
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, SHARED)]):
        ingest_file(store, path)
    before = _ids(store, uri)
    paper = register_paper(store, "P", source_uri=uri)["paper_id"]
    recorded = store.execute("SELECT content_hash FROM paper_paths WHERE paper_id = ?", (paper,)).fetchone()[0]
    record_conclusion(store, "claim", source_chunk_ids=list(before.values()))

    path.write_text(empty)
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, empty)]):
        result = reingest_file(store, path)
        assert reingest_file(store, path, allow_less_text=True) == result  # the option is for a shorter text

    assert (result["file"], result["chunks_deleted"], result["chunks_added"]) == (uri, 0, 0)
    assert result["warning"] == (
        "nothing was changed: no text was found in this file, so what was stored from it earlier stays. "
        "Running this again on the same file gives the same answer. "
        "To take the document out of the store: delete the file or move it away, "
        "then run knowledge-base-ingest remove with the server stopped."
    )
    assert _ids(store, uri) == before and len(get_conclusions(store)) == 1
    now = store.execute("SELECT content_hash FROM paper_paths WHERE paper_id = ?", (paper,)).fetchone()[0]
    assert now == recorded  # of the bytes whose text is stored

    path.unlink()  # the way out that the warning names
    assert remove_document(store, uri)["chunks_deleted"] == 1


@pytest.mark.parametrize("again", [ingest_file, reingest_file])
def test_a_pdf_that_comes_back_as_images_alone_keeps_its_text(store, tmp_path, again):
    path, uri = _file(tmp_path, "paper.pdf", "%PDF-1.4 fake")
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, SHARED)]):
        ingest_file(store, path)
    before = _ids(store, uri)
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, "![](paper.pdf-0001-01.png)"), (2, " ")]):
        result = again(store, path)
    assert "no text was found in this file" in result["warning"] and "earlier stays" in result["warning"]
    assert _ids(store, uri) == before


def test_a_new_pdf_of_images_alone_stores_them_and_says_that_it_has_no_text(store, tmp_path):
    """Its figures can still be described, from the images that its passages name."""
    path, _ = _file(tmp_path, "photos.pdf", "%PDF-1.4 fake")
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, "![](photos.pdf-0001-01.png)")]):
        result = ingest_file(store, path)
        assert result["chunks_added"] == 1
        assert result["warning"] == f"only its images were stored: no text was found in this file. {_SCAN} {_SAME}"
        assert ingest_file(store, path)["warning"] == result["warning"]
        assert reingest_file(store, path)["warning"] == result["warning"]


@pytest.mark.parametrize("image", ["", "![](scan.pdf-0002-01.png)"])
def test_marks_without_a_letter_are_not_stored(store, tmp_path, image):
    """#856: Tesseract reads a scan without letters as "# .", which was stored, and said to be images."""
    path, uri = _file(tmp_path, "scan.pdf", "%PDF-1.4 fake")
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, "# . \n\n"), (2, f"## _\n\n{image}")]):
        result = ingest_file(store, path)
    said = "only its images were stored" if image else "nothing was stored"
    assert result["warning"] == f"{said}: no text was found in this file. {_SCAN} {_SAME}"
    assert result["passages"] == len(_ids(store, uri)) == bool(image)


@pytest.mark.parametrize("again", [ingest_file, reingest_file])
@pytest.mark.parametrize("reading", ["", "![](scan.png)"])
def test_a_pdf_that_comes_back_empty_keeps_its_extracted_images(store, tmp_path, again, reading):
    path, _ = _file(tmp_path, "paper.pdf", "%PDF-1.4 fake")
    with _parsed_with_image(SHARED, "figure.png"):
        ingest_file(store, path)
    with _parsed_with_image(reading, "scan.png"):
        again(store, path)
    images = pdf_image_dir(path, store)
    assert [file.name for file in images.iterdir()] == ["figure.png"]
    assert [folder.name for folder in images.parent.iterdir()] == [images.name]


def _parts(count: int) -> str:
    """*count* sections of one passage each, of the same length."""
    return "\n\n".join(f"## Part {n:02}\n\n" + f"The part {n:02} speaks of grains. " * 20 for n in range(count))


def _letters(text: str) -> int:
    return sum(map(str.isalnum, text))


def _parsed_with_image(text: str, image: str):
    def parsed(_path, image_dir, *_):
        image_dir.mkdir(parents=True, exist_ok=True)
        (image_dir / image).write_bytes(b"png")
        return [(1, text)]

    return patch("knowledge_base.ingest.parse_pdf", side_effect=parsed)


def test_a_reingest_of_a_much_shorter_file_changes_nothing(store, tmp_path):
    """#850: a parser that gives up after the title, or a sync that cuts the file, is no wish to drop the rest."""
    path, uri = _file(tmp_path, "paper.pdf", "%PDF-1.4 fake")
    with _parsed_with_image(_parts(12), "figure.png"):
        ingest_file(store, path)
    before = _ids(store, uri)
    assert len(before) == 12
    record_conclusion(store, "claim", source_chunk_ids=list(before.values())[-1:])

    with _parsed_with_image(_parts(4), "other.png"):
        result = reingest_file(store, path)
    assert (result["chunks_deleted"], result["chunks_added"]) == (0, 0)
    assert result["warning"] == (
        f"nothing was changed: this file now gives {_letters(_parts(4)):,} letters and digits, less than half of the "
        f"{_letters(_parts(12)):,} stored from it. If it was cut by mistake, repair it and run this again. "
        "If the shorter text is right: knowledge-base-ingest reingest --allow-less-text."
    )
    assert _ids(store, uri) == before and len(get_conclusions(store)) == 1
    assert [file.name for file in pdf_image_dir(path, store).iterdir()] == ["figure.png"]

    with _parsed_with_image(_parts(4), "other.png"):
        allowed = reingest_file(store, path, allow_less_text=True)
    assert "warning" not in allowed and allowed["chunks_deleted"] == 8
    assert len(_ids(store, uri)) == 4 and get_conclusions(store) == []
    assert [file.name for file in pdf_image_dir(path, store).iterdir()] == ["other.png"]


@pytest.mark.parametrize(("parts", "goes_through"), [(9, True), (7, True), (5, False)])
def test_a_reingest_drops_up_to_half_of_the_text(store, tmp_path, parts, goes_through):
    path, uri = _file(tmp_path, "note.md", _parts(12))
    ingest_file(store, path)
    held = len(_ids(store, uri))
    path.write_text(_parts(parts))
    assert ("warning" not in reingest_file(store, path)) is goes_through
    assert (len(_ids(store, uri)) < held) is goes_through


def test_the_text_compared_is_the_current_one_not_the_history(store, tmp_path):
    path, uri = _file(tmp_path, "note.md", _parts(12))
    ingest_file(store, path)
    path.write_text(_parts(4))
    assert "warning" not in ingest_file(store, path)  # keeps the longer text as history
    result = reingest_file(store, path)
    assert "warning" not in result and result["chunks_deleted"] > 0
    assert {revision for revision, *_ in _revisions(store, uri)} == {2}


def test_a_failed_ingest_gives_the_images_back(store, tmp_path, stub_document_embedder):
    path, _ = _file(tmp_path, "paper.pdf", "%PDF-1.4 fake")
    with _parsed_with_image(SHARED, "figure.png"):
        ingest_file(store, path)
    failing = patch("knowledge_base.ingest._embed_with_config", side_effect=httpx.ConnectError("down"))
    for again in (ingest_file, reingest_file):
        with _parsed_with_image(OWN, "other.png"), failing, pytest.raises(httpx.ConnectError):
            again(store, path)
        images = pdf_image_dir(path, store)
        assert [file.name for file in images.iterdir()] == ["figure.png"]
        assert [folder.name for folder in images.parent.iterdir()] == [images.name]


@pytest.mark.parametrize("stuck", ["the new images", "the earlier images"])
@pytest.mark.parametrize("again", [ingest_file, reingest_file])
def test_images_that_cannot_be_replaced_stay_and_the_answer_says_so(store, tmp_path, again, stuck):
    path, _ = _file(tmp_path, "paper.pdf", "%PDF-1.4 fake")
    with _parsed_with_image(SHARED, "figure.png"):
        ingest_file(store, path)
    images, rename = pdf_image_dir(path, store), Path.rename

    def failing(self, target):
        if self.name == "read" if stuck == "the new images" else self == images:
            raise OSError(28, "No space left on device")
        return rename(self, target)

    with _parsed_with_image(OWN, "other.png"), patch.object(Path, "rename", failing):
        result = again(store, path)
    assert result["chunks_added"] == 1  # the text is stored all the same
    assert result["warning"] == (
        "the text was stored, but the images extracted with it were not (No space left on device): those of the "
        "earlier reading stay, if there were any. Run this again on the same file once that is repaired."
    )
    assert [file.name for file in images.iterdir()] == ["figure.png"]
    assert [folder.name for folder in images.parent.iterdir()] == [images.name]

    with _parsed_with_image(OWN, "other.png"):
        assert "warning" not in again(store, path)
    assert [file.name for file in images.iterdir()] == ["other.png"]


def test_two_readings_of_one_pdf_at_once_leave_the_images_of_the_stored_text(store, tmp_path):
    """Another process can read the same PDF meanwhile: neither may delete what the other reads or has stored."""
    path, uri = _file(tmp_path, "paper.pdf", "%PDF-1.4 fake")
    with _parsed_with_image(_parts(12), "first.png"):
        ingest_file(store, path)

    def meanwhile(_path, image_dir, *_):
        image_dir.mkdir(parents=True, exist_ok=True)
        (image_dir / "slow.png").write_bytes(b"png")
        with _parsed_with_image(_parts(9), "quick.png"):
            assert "warning" not in ingest_file(store, path)  # a whole ingest, inside the slow reading
        assert [file.name for file in image_dir.iterdir()] == ["slow.png"]
        return [(1, _parts(2))]  # and the slow reading is refused

    with patch("knowledge_base.ingest.parse_pdf", side_effect=meanwhile):
        assert "warning" in reingest_file(store, path)
    images = pdf_image_dir(path, store)
    assert [file.name for file in images.iterdir()] == ["quick.png"]
    assert [folder.name for folder in images.parent.iterdir()] == [images.name]
    assert len(_ids(store, uri)) == 9


def test_an_ingest_of_a_file_without_text_says_that_nothing_was_stored(store, tmp_path):
    scan, _ = _file(tmp_path, "scan.pdf", "%PDF-1.4 pictures")
    note, _ = _file(tmp_path, "note.md", " \n")
    paper, _ = _file(tmp_path, "paper.pdf", "%PDF-1.4 text")
    pages = {scan.name: [(1, ""), (2, " ")], paper.name: [(1, SHARED)]}
    with patch("knowledge_base.ingest.parse_pdf", side_effect=lambda path, *_: pages[path.name]):
        result = ingest_file(store, scan)
        assert result["warning"] == f"{_NO_TEXT.format('stored')}. {_SCAN} {_SAME}"
        assert (result["chunks_added"], result["passages"]) == (0, 0)
        assert ingest_file(store, note)["warning"] == f"{_NO_TEXT.format('stored')}. {_SAME}"

        by_name = {Path(r["file"]).name: r for r in ingest_directory(store, scan.parent)}
    assert "warning" in by_name["scan.pdf"] and "error" not in by_name["scan.pdf"]
    assert "warning" not in by_name["paper.pdf"]


def test_an_ingest_of_an_emptied_file_says_that_its_text_stays(store, tmp_path):
    path, _ = _file(tmp_path, "note.md", SHARED)
    ingest_file(store, path)
    path.write_text("")
    assert ingest_file(store, path)["warning"] == f"{_NO_TEXT.format('stored')}. {_STAYS} {_SAME}"


def test_a_paper_is_no_duplicate_of_itself(store, tmp_path):
    path, uri = _file(tmp_path, "paper.md", SHARED)
    ingest_file(store, path)
    paper = register_paper(store, "P", source_uri=uri)["paper_id"]
    assert "duplicate_of_paper_id" not in ingest_file(store, path)

    copy, copy_uri = _file(tmp_path, "copy.md", SHARED)
    assert ingest_file(store, copy)["duplicate_of_paper_id"] == paper
    digest = store.execute("SELECT content_hash FROM paper_paths WHERE path = ?", (uri,)).fetchone()[0]
    store.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash, is_primary) VALUES (?, ?, ?, FALSE)",
        (paper, copy_uri, digest),
    )
    store.commit()
    assert "duplicate_of_paper_id" not in ingest_file(store, copy)  # a second file of the same paper


def test_a_changed_pdf_drops_its_figures(store, tmp_path):
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, SHARED), (2, OWN)]):
        path, uri, _paper = _pdf_paper(store, tmp_path)
        text = {c for c in _ids(store, uri) if "figure" not in c}
        path.write_text("%PDF-1.4 the same text, another drawing")

        assert reingest_file(store, path)["chunks_deleted"] == 1

    assert set(_ids(store, uri)) == text


def test_reingest_updates_the_index_and_pages_of_a_moved_passage(store, tmp_path):
    path, _uri = _file(tmp_path, "paper.pdf", "%PDF-1.4 fake")
    section = "## Opening\n" + SHARED * 15
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, section)]):
        ingest_file(store, path)
    placed = (
        "SELECT id, chunk_index, metadata FROM passages WHERE content LIKE '%Opening%' ORDER BY chunk_index LIMIT 1"
    )
    (chunk, index, _) = store.execute(placed).fetchone()
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, "## Preface\n" + OWN * 15), (2, section)]):
        reingest_file(store, path)

    moved = store.execute(placed).fetchone()
    assert moved["id"] == chunk
    assert moved["chunk_index"] > index
    assert json.loads(moved["metadata"])["pages"] == [2]


@pytest.mark.usefixtures("by_paragraph")
def test_reingest_moves_only_its_own_papers_abstract(store, tmp_path):
    papers = {}
    for name in ("draft.md", "published.md"):
        path, uri = _file(tmp_path, name, f"{SHARED}\n\n{OWN}")
        ingest_file(store, path)
        papers[name] = register_paper(store, name, source_uri=uri)["paper_id"]
    shared = _ids(store, uri)[SHARED]
    store.execute("UPDATE papers SET abstract_chunk_id = ?", (shared,))
    store.commit()

    draft, draft_uri = _file(tmp_path, "draft.md", f"A new abstract.\n\n{OWN}")
    reingest_file(store, draft)

    abstracts = dict(store.execute("SELECT id, abstract_chunk_id FROM papers").fetchall())
    assert abstracts == {papers["draft.md"]: _ids(store, draft_uri)["A new abstract."], papers["published.md"]: shared}


def test_the_schema_refuses_to_delete_a_held_chunk(store):
    ingest_text(store, SHARED, source_uri=NOTE, source_type="markdown")
    (chunk,) = _ids(store, NOTE).values()
    with pytest.raises(sqlite3.IntegrityError, match="FOREIGN KEY"):
        delete_chunks_cascade(store, [chunk])
    store.rollback()


# --- search filters and cites by the holding document ------------------------------


@pytest.fixture
def query_vector(stub_embedder) -> None:
    """Every query embeds to the vector every stored passage has."""


LEGS = pytest.mark.parametrize("mode", ["fts", "vec"])


@LEGS
@pytest.mark.usefixtures("query_vector")
def test_a_filter_finds_a_passage_by_any_of_its_documents(store, mode):
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")
    ingest_text(store, SHARED, source_uri=NOTE, source_type="markdown")

    for source_type, cited, other in (("web", PAGE, NOTE), ("markdown", NOTE, PAGE), (None, PAGE, NOTE)):
        (hit,) = search(store, "opening", mode=mode, source_type=source_type)
        assert (hit.source_type, hit.source_uri, hit.also_in) == (source_type or "web", cited, [other])
    assert search(store, "opening", mode=mode, source_type="pdf") == []


@LEGS
@pytest.mark.usefixtures("query_vector")
def test_both_filters_must_hold_for_one_document(store, mode):
    chunk = add_chunk(store, SHARED, source_uri="/a.pdf", source_type="pdf", chunk_strategy="semantic")
    insert_chunk_vec(store, chunk, VECTOR)
    ingest_text(store, SHARED, source_uri=NOTE, source_type="markdown")

    assert search(store, "opening", mode=mode, source_type="pdf", chunk_strategy="mechanical") == []
    (hit,) = search(store, "opening", mode=mode, source_type="pdf", chunk_strategy="semantic")
    assert hit.source_uri == "/a.pdf"


@LEGS
@pytest.mark.usefixtures("query_vector")
def test_a_shared_passage_takes_one_slot_of_top_k(store, mode):
    for i in range(5):
        ingest_text(store, SHARED, source_uri=f"content:///copy{i}", source_type="markdown")
    ingest_text(store, OWN + " No opening here.", source_uri=NOTE, source_type="markdown")

    hits = search(store, "opening", mode=mode, source_type="markdown", top_k=2)
    assert {h.content for h in hits} == {SHARED, OWN + " No opening here."}


@pytest.mark.usefixtures("query_vector", "by_paragraph")
def test_a_hit_names_every_document_that_holds_it(store):
    from knowledge_base.routes.search import search_index

    for uri, texts in ((PAGE, [SHARED]), (NOTE, [SHARED, OWN]), ("content:///third", [SHARED])):
        ingest_text(store, "\n\n".join(texts), source_uri=uri, source_type="markdown")

    with patch("knowledge_base.routes.search._get_conn", return_value=store):
        shared, own = sorted(json.loads(search_index("opening passage")), key=lambda hit: hit["content"] != SHARED)
    assert (shared["source_uri"], shared["also_in"]) == (PAGE, [NOTE, "content:///third"])
    assert "also_in" not in own


# --- the paper that a result is from (#855) ------------------------------------------


_FIRST, _SECOND = "corpus:/a/preprint.pdf", "corpus:/a/journal.pdf"


def _shown(store: sqlite3.Connection, query: str = "opening", **asked) -> list[dict]:
    from knowledge_base.routes.search import search_index

    with patch("knowledge_base.routes.search._get_conn", return_value=store):
        return json.loads(search_index(query, mode="fts", **asked))


def _named(hit: dict) -> dict:
    return {name: hit[name] for name in ("title", "authors", "year") if name in hit}


@pytest.mark.parametrize(
    ("authors", "line"),
    [
        (["Roe, R."], "Roe, R."),
        (["R. Roe", "J. Doe"], "R. Roe and J. Doe"),
        (["R. Roe", "J. Doe", "A. Poe"], "R. Roe et al."),
    ],
)
def test_a_result_names_its_paper_and_changes_in_nothing_else(store, authors, line):
    add_chunk(store, SHARED, source_uri=_FIRST, source_type="pdf")
    add_chunk(store, "Another opening, in a note.", source_uri=NOTE)
    before = _shown(store)
    register_paper(store, "On  Openings ", authors, 0, source_uri=_FIRST)

    after = _shown(store)
    assert [_named(hit) for hit in after if hit["source_uri"] == _FIRST] == [
        {"title": "On  Openings ", "authors": line, "year": 0}  # as recorded, whatever it is
    ]
    assert [{k: v for k, v in hit.items() if k not in ("title", "authors", "year")} for hit in after] == before
    assert _shown(store, "nothing-of-the-kind") == []


@pytest.mark.parametrize("authors", ["[]", '[""]', '["R. Roe", " "]', "R. Roe; J. Doe", '"R. Roe"', "[1]", None])
def test_what_the_record_does_not_know_is_absent(store, authors):
    add_chunk(store, SHARED, source_uri=_FIRST, source_type="pdf")
    paper = register_paper(store, " ", source_uri=_FIRST)["paper_id"]
    for year in (None, "n.d.", 1.5):  # an old row may hold any
        store.execute("UPDATE papers SET authors = ?, year = ? WHERE id = ?", (authors, year, paper))
        (hit,) = _shown(store)
        assert _named(hit) == {}


def test_two_papers_that_share_a_passage_are_each_named_for_their_own_file(store):
    for uri, own in ((_FIRST, "The opening of the preprint."), (_SECOND, "The opening of the journal.")):
        add_chunk(store, own, source_uri=uri, source_type="pdf", chunk_index=1)
        register_paper(store, uri.rpartition("/")[2], ["R. Roe"], source_uri=uri)
    shared = add_chunk(store, SHARED, source_uri=_FIRST, source_type="pdf")
    _hold(store, shared, source_uri=_SECOND, source_type="pdf", chunk_index=0, ingested_at="2026-02-01 00:00:00")

    hits = _shown(store)
    assert len(hits) == 3 and {hit["source_uri"] for hit in hits} == {_FIRST, _SECOND}
    assert all(hit["title"] == hit["source_uri"].rpartition("/")[2] for hit in hits)


def test_the_filter_that_changes_the_cited_document_changes_the_paper(store):
    shared = add_chunk(store, SHARED, source_uri=PAGE, source_type="web")
    _hold(store, shared, source_uri=_FIRST, source_type="pdf", chunk_index=0, ingested_at="2026-02-01 00:00:00")
    register_paper(store, "On Openings", source_uri=_FIRST)
    assert [_named(hit) for hit in _shown(store, source_type="web")] == [{}]
    assert [_named(hit) for hit in _shown(store, source_type="pdf")] == [{"title": "On Openings"}]


def test_a_figure_and_an_earlier_text_name_their_paper(store):
    add_chunk(store, SHARED, source_uri=_FIRST, source_type="pdf")
    add_chunk(store, "A plot of an opening.", source_uri=_FIRST, source_type="figure", chunk_index=1_001_000)
    register_paper(store, "On Openings", source_uri=_FIRST)
    add_revision(store, _FIRST, "Now another text.", source_type="pdf")
    hits = _shown(store, include_superseded=True)
    assert {hit["source_type"]: hit.get("superseded") for hit in hits} == {"figure": None, "pdf": True}
    assert all(_named(hit) == {"title": "On Openings"} for hit in hits)


# --- the page of a passage (#825) --------------------------------------------------


def _pages(conn: sqlite3.Connection, **options) -> dict[str, list[int] | None]:
    """What each result of a search says of its pages, None when it says nothing, by the first word of its text."""
    from knowledge_base.routes.search import search_index

    with patch("knowledge_base.routes.search._get_conn", return_value=conn):
        hits = json.loads(search_index("opening", top_k=20, **options))
    return {hit["content"].removeprefix("## ").split()[0]: hit.get("pages") for hit in hits}


@pytest.mark.usefixtures("query_vector")
def test_a_result_from_a_pdf_says_its_page_when_it_is_one_or_two(store, tmp_path):
    pdf = tmp_path / "a.pdf"
    pdf.write_text("%PDF-1.4")
    pages = [
        (1, "## First\n\nThe opening of the paper."),
        (2, "## Second\n\nThe opening goes on"),
        (3, "over the page.\n\n## Third\n\nAn opening on three"),
        (4, "pages, here"),
        (5, "and there."),
    ]
    with patch("knowledge_base.ingest.parse_pdf", return_value=pages):
        ingest_file(store, pdf)
    assert _pages(store) == {"First": [1], "Second": [2, 3], "Third": None}


@pytest.mark.usefixtures("query_vector")
@pytest.mark.parametrize(
    "metadata",
    [
        {},
        {"pages": []},
        {"pages": [0]},
        {"pages": [True]},
        {"pages": ["7"]},
        {"pages": 7},
        {"pages": [7, 8]},
        {"pages": [7, 8, 9], "own_pages": True},
    ],
    ids=json.dumps,
)
def test_a_page_that_is_not_known_closely_is_not_shown(store, metadata):
    ingest_text(store, OWN + " An opening.", source_uri="/p/a.pdf", source_type="pdf", metadata=metadata)
    assert list(_pages(store).values()) == [None]


@pytest.mark.usefixtures("query_vector")
def test_a_paper_stored_before_824_shows_a_single_page_alone(store):
    """Two pages without the mark may be those of the section that the passage was cut from (#837)."""
    for name, pages in (("one", [7]), ("two", [7, 8])):
        ingest_text(store, f"{name} opening", source_uri=f"/p/{name}.pdf", source_type="pdf", metadata={"pages": pages})
    assert _pages(store) == {"one": [7], "two": None}


@pytest.mark.usefixtures("query_vector")
def test_a_figure_shows_no_page(store):
    _replace_figures(store, "/p/a.pdf", (0, None), [(9000, "An opening, drawn.", '{"pages": [7]}', VECTOR, None)])
    assert _pages(store) == {"An": None}


@pytest.mark.usefixtures("query_vector")
def test_the_pages_are_those_of_the_document_that_is_cited(store):
    opening = "opening of a text that two documents hold"
    ingest_text(store, opening, source_uri=NOTE, source_type="markdown")
    ingest_text(store, opening, source_uri="/p/a.pdf", source_type="pdf", metadata={"pages": [7]})
    assert _pages(store) == {"opening": None}
    assert _pages(store, source_type="pdf") == {"opening": [7]}


@pytest.mark.usefixtures("query_vector")
def test_a_passage_of_an_earlier_revision_has_its_own_page(store):
    for word, page in (("before", 4), ("after", 5)):
        ingest_text(store, f"{word} the opening", source_uri="/p/a.pdf", source_type="pdf", metadata={"pages": [page]})
    assert _pages(store, include_superseded=True) == {"before": [4], "after": [5]}


# --- a document with several revisions (#677) --------------------------------------

LATER = "What the document says since it was revised."


def _revisions(conn: sqlite3.Connection, uri: str) -> list[tuple[int, str, str]]:
    """The (revision, source_type, content) of each row of the document *uri*."""
    rows = conn.execute(
        "SELECT revision, source_type, content FROM all_passages WHERE source_uri = ? ORDER BY revision, chunk_index",
        (uri,),
    )
    return [tuple(r) for r in rows]


def test_remove_counts_a_passage_of_two_revisions_once(store):
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")
    ingest_text(store, OWN, source_uri=NOTE, source_type="markdown")
    add_revision(store, PAGE, SHARED, OWN, LATER, source_type="web")

    assert remove_document(store, PAGE) == {"source_uri": PAGE, "chunks_deleted": 2, "chunks_kept": 1}

    assert [r[0] for r in store.execute("SELECT source_uri FROM documents")] == [NOTE]


@pytest.mark.usefixtures("by_paragraph")
def test_reingest_leaves_one_revision_the_files(store, tmp_path):
    """What only an earlier revision held goes with what rests on it; what the file still holds stays."""
    path, uri = _file(tmp_path, "a.md", f"{SHARED}\n\n{OWN}")
    ingest_file(store, path)
    add_revision(store, uri, SHARED, LATER)
    ids = {r["content"]: r["id"] for r in store.execute("SELECT id, content FROM chunks")}
    only_earlier, kept = (
        record_conclusion(store, claim, source_chunk_ids=[ids[text]])["conclusion_id"]
        for claim, text in (("rests on what left", OWN), ("rests on what stays", SHARED))
    )
    path.write_text(f"{SHARED}\n\nThe file's own new passage.")

    assert reingest_file(store, path) == {"file": uri, "chunks_deleted": 2, "chunks_added": 1}

    ((head, *_), *_) = held = _revisions(store, uri)
    assert held == [(head, "markdown", SHARED), (head, "markdown", "The file's own new passage.")]
    assert _ids(store, uri)[SHARED] == ids[SHARED]
    assert [c["id"] for c in get_conclusions(store)] == [kept] != [only_earlier]


def test_reingest_keeps_a_figure_whose_text_an_earlier_revision_held(store, tmp_path):
    with patch("knowledge_base.ingest.parse_pdf", return_value=[(1, SHARED)]):
        path, uri, _paper = _pdf_paper(store, tmp_path)
        add_revision(store, uri, "a figure of the paper", source_type="pdf")  # held as text by the revision to come
        add_revision(store, uri, SHARED, source_type="pdf")
        _replace_figures(store, uri, (0, None), [(1_000_000, "a figure of the paper", "{}", VECTOR, None)])

        reingest_file(store, path)

    assert [(kind, text) for _, kind, text in _revisions(store, uri)] == [
        ("pdf", SHARED),
        ("figure", "a figure of the paper"),
    ]


def test_a_figure_that_goes_leaves_an_earlier_revisions_text(store):
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")
    add_revision(store, PAGE, LATER, source_type="web")
    _replace_figures(store, PAGE, (0, None), [(9000, SHARED, "{}", VECTOR, None)])
    assert (2, "figure", SHARED) in _revisions(store, PAGE)

    assert _replace_figures(store, PAGE, (0, None), []) == (0, 1)

    assert _revisions(store, PAGE) == [(1, "web", SHARED), (2, "web", LATER)]


def test_status_counts_what_documents_say_now_and_every_stored_text(store):
    """The first revision's two passages leave the counts by type and the recent list, not the total."""
    for text in (SHARED, OWN):
        ingest_text(store, text, source_uri=PAGE, source_type="web")
    add_revision(store, PAGE, LATER, source_type="web")

    stats = get_index_stats(store)
    assert (stats["total_chunks"], stats["by_type"]) == (3, {"web": 1})
    assert [(r["source_uri"], r["chunks"]) for r in stats["recent_ingestions"]] == [(PAGE, 1)]


def test_two_names_that_become_one_keep_the_survivors_revisions(store, tmp_path):
    """The absorbed name's revisions go below the survivor's, in their order; its figures join the survivor's head."""
    old, old_uri = _file(tmp_path, "old.md", SHARED)
    ingest_file(store, old)
    add_revision(store, old_uri, SHARED, OWN)
    paper = register_paper(store, "P", source_uri=old_uri)["paper_id"]
    _replace_figures(store, old_uri, (0, None), [(1_000_000, "a figure of the paper", "{}", VECTOR, None)])
    new = old.rename(old.with_name("new.md"))
    new_uri = new.resolve().as_posix()
    ingest_text(store, LATER, source_uri=new_uri, source_type="markdown")
    add_revision(store, new_uri, LATER, SHARED)

    relocate_paper(store, paper, str(new))

    assert _revisions(store, new_uri) == [
        (-1, "markdown", SHARED),
        (0, "markdown", SHARED),
        (0, "markdown", OWN),
        (1, "markdown", LATER),
        (2, "markdown", LATER),
        (2, "markdown", SHARED),
        (2, "figure", "a figure of the paper"),
    ]
    assert [tuple(r) for r in store.execute("SELECT source_uri, head FROM documents")] == [(new_uri, 2)]


def test_a_name_with_figures_alone_takes_the_others_current_text(store):
    """No text of the survivor is current, so the absorbed name's stays searchable. A figure that says what a third
    document's text says stays too."""
    ingest_text(store, "a figure", source_uri="content:///third.md", source_type="markdown")
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")
    add_revision(store, PAGE, LATER, source_type="web")
    _replace_figures(store, NOTE, (0, None), [(9000, "a figure", "{}", VECTOR, None)])

    rename_document(store, PAGE, NOTE)
    store.commit()

    assert _revisions(store, NOTE) == [(0, "web", SHARED), (1, "web", LATER), (1, "figure", "a figure")]


def test_the_others_current_text_wins_over_a_figure_that_says_the_same(store):
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")
    _replace_figures(store, NOTE, (0, None), [(9000, SHARED, "{}", VECTOR, None)])

    rename_document(store, PAGE, NOTE)
    store.commit()

    assert _revisions(store, NOTE) == [(1, "web", SHARED)]


# --- the table of the current passages (#900) --------------------------------------


def test_a_passage_of_two_documents_stays_current_until_both_let_go(kb_conn):
    shared = add_chunk(kb_conn, SHARED, source_uri=PAGE)
    add_revision(kb_conn, NOTE, SHARED)
    current = "SELECT chunk_id FROM current_chunks"
    for uri, left in ((PAGE, [(shared,)]), (NOTE, [])):
        kb_conn.execute("DELETE FROM chunk_occurrences WHERE source_uri = ?", (uri,))
        assert [tuple(r) for r in kb_conn.execute(current)] == left


@pytest.mark.parametrize("seed", range(4))
def test_any_write_to_either_table_keeps_the_current_passages(kb_conn, seed):
    """Not only what today's writers do: a head moved back or to a revision that holds nothing, a document gone before
    its rows, a row given another passage, revision or document. OR FAIL, since a trigger's own conflict clause would
    give way to it."""
    rng = random.Random(seed)
    names = [f"/d/{i}.md" for i in range(4)]
    chunks = [add_chunk(kb_conn, f"passage {i}", source_uri=names[i % 4]) for i in range(8)]

    def name_and_revision() -> tuple[str, int]:
        return rng.choice(names), rng.randint(0, 3)

    steps = {
        "document": lambda: ("INSERT OR IGNORE INTO documents VALUES (?, ?, 'now')", name_and_revision()),
        "no document": lambda: ("DELETE FROM documents WHERE source_uri = ?", (rng.choice(names),)),
        "head": lambda: ("UPDATE OR FAIL documents SET head = ? WHERE source_uri = ?", name_and_revision()[::-1]),
        "renamed": lambda: (
            "UPDATE OR IGNORE documents SET source_uri = ? WHERE source_uri = ?",
            rng.choices(names, k=2),
        ),
        "seen": lambda: ("UPDATE documents SET observed_at = 'later' WHERE source_uri = ?", (rng.choice(names),)),
        "held": lambda: (
            "INSERT OR IGNORE INTO chunk_occurrences (chunk_id, source_uri, source_type, chunk_index, revision)"
            " VALUES (?, ?, 'note', 0, ?)",
            (rng.choice(chunks), *name_and_revision()),
        ),
        "let go": lambda: (
            "DELETE FROM chunk_occurrences WHERE chunk_id = ? AND source_uri = ?",
            (rng.choice(chunks), rng.choice(names)),
        ),
        "moved": lambda: (
            "UPDATE OR IGNORE chunk_occurrences SET source_uri = ?, revision = revision + ? WHERE source_uri = ?",
            (*name_and_revision(), rng.choice(names)),
        ),
        "another document": lambda: (
            "UPDATE OR IGNORE chunk_occurrences SET source_uri = ? WHERE source_uri = ?",
            rng.choices(names, k=2),
        ),
        "another revision": lambda: (
            "UPDATE OR IGNORE chunk_occurrences SET revision = ? WHERE source_uri = ?",
            name_and_revision()[::-1],
        ),
        "another passage": lambda: (
            "UPDATE OR IGNORE chunk_occurrences SET chunk_id = ? WHERE chunk_id = ?",
            rng.choices(chunks, k=2),
        ),
    }
    seen = set()
    for step in range(400):
        kind = rng.choice(list(steps))
        sql, values = steps[kind]()
        try:
            changed = kb_conn.execute(sql, tuple(values)).rowcount
        except sqlite3.IntegrityError as e:  # a row whose document has no row is refused
            assert "needs the row of its document" in str(e)
            continue
        if changed:
            seen.add(kind)
        try:
            assert_current_chunks(kb_conn)
        except AssertionError as e:
            raise AssertionError(f"after step {step}, {kind}") from e
    assert seen == set(steps), "each kind of write took place"


def test_no_writer_replaces_a_row_of_the_two_tables():
    """SQLite's default fires no trigger for the row that REPLACE takes away, so the table would keep its passages."""
    replaces = re.compile(r"(?i)\bREPLACE\s+(?:INTO\s+)?(?:documents|chunk_occurrences)\b")
    assert replaces.search("INSERT OR REPLACE INTO documents") and replaces.search("UPDATE OR REPLACE documents SET")
    sources = Path(__file__).parents[1].joinpath("src").rglob("*.py")
    assert [p.name for p in sources if replaces.search(" ".join(re.sub(r'["\n]', " ", p.read_text()).split()))] == []


# --- search serves the head, and history on request --------------------------------


@pytest.mark.usefixtures("query_vector")
def test_the_table_gives_each_leg_the_list_that_the_documents_give(store):
    """Naming every chunk in ``among`` filters nothing out, and has the current ones worked out from the documents."""
    texts = [f"{n} opening {'of the mask ' * (n % 5)}" for n in range(12)]
    for n, text in enumerate(texts):
        ingest_text(store, text, source_uri=f"content:///{n}.md", source_type="markdown")
    add_revision(store, "content:///1.md", texts[2], "a later opening")  # shared, and its first text superseded
    add_revision(store, "content:///3.md", "another later opening")
    rename_document(store, "content:///4.md", "content:///5.md")  # two become one, the one's text history
    rename_document(store, "content:///6.md", "content:///moved.md")
    store.commit()
    everything = [r[0] for r in store.execute("SELECT id FROM chunks")]
    for query in ("opening", "later opening mask", "7 opening"):
        table, worked_out = SearchTrace(), SearchTrace()
        search(store, query, trace=table)
        search(store, query, trace=worked_out, among=everything)
        assert table.fts and table.vec
        assert (table.fts, table.vec) == (worked_out.fts, worked_out.vec)
        assert len(table.vec) < len(everything)


CONDITIONS: list[dict] = [
    {"source_type": "web"},
    {"chunk_strategy": "mechanical"},
    {"among": range(1, 99)},
    {"include_superseded": True},
]


@pytest.mark.usefixtures("query_vector")
def test_only_a_search_without_a_condition_reads_the_table(store):
    def legs(**condition) -> tuple[list[int] | None, list[int] | None]:
        trace = SearchTrace()
        search(store, "opening", trace=trace, **condition)
        return trace.fts, trace.vec

    ingest_text(store, STRONGER, source_uri=PAGE, source_type="web")
    add_revision(store, PAGE, SHARED, source_type="web")
    add_revision(store, NOTE, SHARED, OWN + " An opening.")
    before = [legs(**condition) for condition in CONDITIONS]
    fts, vec = legs()
    assert fts and vec and set(fts) == set(vec)

    store.execute("DELETE FROM current_chunks")
    assert legs() == ([], [])
    assert [legs(**condition) for condition in CONDITIONS] == before
    store.rollback()


EVERY_MODE = pytest.mark.parametrize("mode", ["fts", "vec", "hybrid"])
STRONGER = "Opening, opening, opening: the opening of an opening."  # beats SHARED for the word in every keyword leg


@EVERY_MODE
@pytest.mark.usefixtures("query_vector")
def test_a_superseded_passage_is_not_returned_and_takes_no_slot(store, mode):
    ingest_text(store, STRONGER, source_uri=PAGE, source_type="web")
    ingest_text(store, OWN + " No opening here.", source_uri=NOTE, source_type="markdown")
    add_revision(store, PAGE, SHARED, source_type="web")

    hits = search(store, "opening", mode=mode, top_k=2)

    assert {h.content for h in hits} == {SHARED, OWN + " No opening here."}
    assert [h.revision for h in hits if h.source_uri == PAGE] == [2]
    assert not any(h.superseded for h in hits)
    assert STRONGER not in {h.content for h in search(store, "opening", mode=mode, source_type="web")}


@EVERY_MODE
@pytest.mark.usefixtures("query_vector")
def test_a_long_history_does_not_crowd_the_current_text_out(store, stub_document_embedder, mode):
    """More old passages than a leg fetches, each ahead of every current one: a leg that let them in would be full."""
    farther = [0.1] * (TEST_EMBED_DIM - 1) + [0.0]  # from the query than VECTOR, which is the query's own
    stub_document_embedder.answer = lambda texts, **_: [VECTOR if STRONGER in text else farther for text in texts]
    for version in range(FUSION_HEAD + 5):
        ingest_text(store, f"{STRONGER} Version {version}.", source_uri=PAGE, source_type="web")
    ingest_text(store, "Entirely other words.", source_uri=PAGE, source_type="web")
    current = {f"Passage {n}, which names an opening once among many other words." for n in range(5)}
    for n, text in enumerate(sorted(current)):
        ingest_text(store, text, source_uri=f"content:///note{n}.md", source_type="markdown")
    trace = SearchTrace()

    hits = search(store, "opening", mode=mode, top_k=6, trace=trace)
    assert current <= {hit.content for hit in hits}
    old = {row["id"] for row in store.execute("SELECT id FROM all_passages WHERE NOT is_head")}
    assert len(old) > FUSION_HEAD
    assert not old & {*(trace.fts or []), *(trace.vec or [])}


@EVERY_MODE
@pytest.mark.usefixtures("query_vector")
def test_a_passage_superseded_in_one_document_cites_the_other(store, mode):
    """The first document that held it has moved on: only the one that still says it is cited, and named."""
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")
    ingest_text(store, SHARED, source_uri=NOTE, source_type="markdown")
    add_revision(store, PAGE, LATER, source_type="web")

    (hit,) = (h for h in search(store, "opening", mode=mode) if h.content == SHARED)
    assert (hit.source_uri, hit.also_in, hit.revision) == (NOTE, [], 1)

    (hit,) = (h for h in search(store, "opening", mode=mode, include_superseded=True) if h.content == SHARED)
    assert (hit.source_uri, hit.also_in, hit.revision, hit.superseded) == (NOTE, [PAGE], 1, False)


@EVERY_MODE
@pytest.mark.usefixtures("query_vector")
def test_history_returns_both_texts_and_says_which_is_which(store, mode):
    from knowledge_base.routes.search import search_index

    ingest_text(store, STRONGER, source_uri=PAGE, source_type="web")
    store.execute("UPDATE chunk_occurrences SET ingested_at = '2026-01-01 00:00:00'")
    add_revision(store, PAGE, SHARED, source_type="web")
    store.execute("UPDATE documents SET observed_at = '2026-03-01 00:00:00'")
    store.execute("UPDATE chunk_occurrences SET ingested_at = '2026-02-01 00:00:00' WHERE revision = 2")
    store.commit()

    with patch("knowledge_base.routes.search._get_conn", return_value=store):
        now, history = (
            {hit["content"]: hit for hit in json.loads(search_index("opening", mode=mode, include_superseded=asked))}
            for asked in (False, True)
        )

    current = {"revision": 2, "ingested_at": "2026-02-01 00:00:00", "observed_at": "2026-03-01 00:00:00"}
    earlier = {"revision": 1, "ingested_at": "2026-01-01 00:00:00", "superseded": True}
    reported = ("revision", "ingested_at", "observed_at", "superseded")
    assert set(now) == {SHARED} and set(history) == {SHARED, STRONGER}
    for hit, expected in ((now[SHARED], current), (history[SHARED], current), (history[STRONGER], earlier)):
        assert {key: hit[key] for key in reported if key in hit} == expected
    assert [r[0] for r in store.execute("SELECT include_superseded FROM query_log ORDER BY id")] == [0, 1]


@pytest.mark.usefixtures("query_vector")
def test_history_names_each_other_document_once(store):
    """The passage is in no current revision: the first document that held it is cited, at the last that did."""
    for uri in (PAGE, NOTE):
        ingest_text(store, SHARED, source_uri=uri, source_type="markdown")
        add_revision(store, uri, SHARED, OWN)
        add_revision(store, uri, LATER)

    (hit,) = (h for h in search(store, "opening", mode="fts", include_superseded=True) if h.content == SHARED)
    assert (hit.source_uri, hit.revision, hit.superseded, hit.also_in) == (PAGE, 2, True, [NOTE])


# --- ingest publishes revisions ----------------------------------------------------


def _say(conn: sqlite3.Connection, *passages: str, uri: str = PAGE) -> dict:
    return ingest_text(conn, "\n\n".join(passages), source_uri=uri, source_type="web")


def _answer(added: int, skipped: int, revision: int, superseded: int) -> dict:
    return {"chunks_added": added, "chunks_skipped": skipped, "revision": revision, "chunks_superseded": superseded}


def _now(conn: sqlite3.Connection, uri: str = PAGE) -> set[str]:
    return set(_ids(conn, uri))


@pytest.mark.usefixtures("by_paragraph")
@pytest.mark.parametrize("fault", ["embedder", "head"])
def test_a_failed_ingest_leaves_the_earlier_revision_current(store, stub_document_embedder, fault):
    _say(store, SHARED, OWN)
    before = list(store.iterdump())
    if fault == "embedder":
        stub_document_embedder.down = 503
    else:
        store.execute(
            "CREATE TEMP TRIGGER boom BEFORE UPDATE OF head ON documents BEGIN SELECT RAISE(ABORT, 'boom'); END"
        )

    with pytest.raises((httpx.HTTPStatusError, KnowledgeBaseError)):
        _say(store, SHARED, LATER)

    assert not store.in_transaction
    assert list(store.iterdump()) == before


def test_a_failed_text_keeps_the_page_whose_figures_were_replaced(store, stub_document_embedder):
    """A page's figures are stored before its text, in their own transaction: the promise is about text."""
    _say(store, SHARED)
    _replace_figures(store, PAGE, (0, None), [(9000, "a new figure", "{}", VECTOR, None)])
    stub_document_embedder.down = 503

    with pytest.raises(httpx.HTTPStatusError):
        _say(store, LATER)

    assert _now(store) == {SHARED, "a new figure"}


@pytest.mark.usefixtures("by_paragraph")
def test_the_same_text_again_is_no_revision_and_is_observed(store, stub_document_embedder):
    _say(store, SHARED, OWN)
    store.execute("UPDATE chunk_occurrences SET ingested_at = '2026-01-01 00:00:00'")
    store.execute("UPDATE documents SET observed_at = '2026-01-01 00:00:00'")
    store.commit()
    stub_document_embedder.clear()

    assert _say(store, OWN, SHARED) == _answer(0, 2, 1, 0)

    assert stub_document_embedder == []
    rows = store.execute("SELECT content, chunk_index, ingested_at, observed_at > '2026-06' FROM all_passages")
    then = "2026-01-01 00:00:00"
    assert {tuple(r) for r in rows} == {(OWN, 0, then, 1), (SHARED, 1, then, 1)}


@pytest.mark.usefixtures("by_paragraph")
def test_a_text_that_comes_back_is_a_new_revision_and_embeds_nothing(store, stub_document_embedder):
    _say(store, SHARED)
    _say(store, OWN)
    stub_document_embedder.clear()

    assert _say(store, SHARED) == _answer(0, 1, 3, 1)

    assert stub_document_embedder == []
    assert _revisions(store, PAGE) == [(1, "web", SHARED), (2, "web", OWN), (3, "web", SHARED)]


@pytest.mark.usefixtures("by_paragraph")
@pytest.mark.parametrize(
    ("again", "answer"),
    [
        ((SHARED,), _answer(0, 1, 2, 1)),  # the last passage of the text went, or one part is sent alone
        ((LATER,), _answer(1, 0, 2, 2)),  # a name reused for another text
        ((SHARED, OWN, LATER), _answer(1, 2, 2, 0)),
    ],
    ids=["less", "other", "more"],
)
def test_each_ingest_is_the_whole_document(store, stub_document_embedder, again, answer):
    _say(store, SHARED, OWN)

    assert _say(store, *again) == answer
    assert _now(store) == set(again)

    stub_document_embedder.clear()
    assert _say(store, SHARED, OWN, uri=NOTE)["revision"] == 1  # under its own name, what was hidden is found again
    assert stub_document_embedder == []
    assert {h.content for h in search(store, "opening passage", mode="fts")} >= {SHARED, OWN}


def test_text_that_extracts_to_nothing_publishes_nothing(store):
    _say(store, SHARED)
    assert ingest_text(store, " \n ", source_uri=PAGE, source_type="web") == {"chunks_added": 0, "chunks_skipped": 0}
    assert ingest_text(store, " \n ", source_uri=NOTE, source_type="web") == {"chunks_added": 0, "chunks_skipped": 0}
    assert _now(store) == {SHARED}
    assert [r[0] for r in store.execute("SELECT source_uri FROM documents")] == [PAGE]


@pytest.mark.usefixtures("by_paragraph")
def test_a_document_that_held_two_texts_before_the_upgrade_keeps_the_one_ingested(store):
    for index, text in enumerate((SHARED, OWN)):
        insert_chunk_vec(store, add_chunk(store, text, source_uri=PAGE, source_type="web", chunk_index=index), VECTOR)
    store.commit()

    assert _say(store, OWN) == _answer(0, 1, 2, 1)
    assert _now(store) == {OWN}


@pytest.mark.usefixtures("by_paragraph")
def test_a_pages_figures_stay_current_when_its_text_changes(store):
    figure = (9000, "a figure of the page", "{}", VECTOR, None)
    _replace_figures(store, PAGE, (0, None), [figure, (9001, LATER, "{}", VECTOR, None)])
    assert _say(store, SHARED) == _answer(1, 0, 1, 0)  # the first text joins the figures stored before it
    store.execute("UPDATE chunk_occurrences SET ingested_at = '2026-01-01 00:00:00'")
    store.commit()

    assert _say(store, LATER) == _answer(0, 1, 2, 1)  # the words of a figure, now text

    assert _revisions(store, PAGE) == [(1, "web", SHARED), (2, "web", LATER), (2, "figure", "a figure of the page")]
    (hit,) = search(store, "figure", mode="fts")
    assert (hit.revision, hit.ingested_at) == (2, "2026-01-01 00:00:00")


def _meanwhile(embedder: StubEmbedder, db: Path, act) -> None:
    """Run *act* on another connection while the next call embeds."""

    def answer(texts, **_kwargs) -> list:
        embedder.answer = lambda texts, **_: [VECTOR for _ in texts]
        other = get_connection(db)
        act(other)
        other.close()
        return [VECTOR for _ in texts]

    embedder.answer = answer


@pytest.mark.usefixtures("by_paragraph")
def test_two_calls_that_publish_at_once_are_two_revisions(store, stub_document_embedder, tmp_path):
    _say(store, SHARED)
    _meanwhile(stub_document_embedder, tmp_path / "test.db", lambda other: _say(other, OWN))

    assert _say(store, LATER) == _answer(1, 0, 3, 1)

    assert _revisions(store, PAGE) == [(1, "web", SHARED), (2, "web", OWN), (3, "web", LATER)]


@pytest.mark.usefixtures("by_paragraph")
def test_two_calls_that_bring_one_new_passage_store_one_and_refuse_the_other(store, stub_document_embedder, tmp_path):
    _say(store, SHARED)
    _meanwhile(stub_document_embedder, tmp_path / "test.db", lambda other: _say(other, OWN, LATER))

    with pytest.raises(KnowledgeBaseError, match=RETRY):
        _say(store, LATER, "A passage of the refused call.")

    assert _now(store) == {OWN, LATER}
    assert store.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 3


@pytest.mark.usefixtures("by_paragraph")
def test_a_figure_stored_while_a_text_is_published_is_current(store, stub_document_embedder, tmp_path):
    _say(store, SHARED)
    figure = (9000, "a figure of the page", "{}", VECTOR, None)
    _meanwhile(
        stub_document_embedder, tmp_path / "test.db", lambda other: _replace_figures(other, PAGE, (0, None), [figure])
    )

    _say(store, LATER)

    assert _now(store) == {LATER, "a figure of the page"}


@pytest.mark.parametrize("source_type", ["figure", "letter"])
def test_a_file_is_refused_as_a_type_no_text_has(store, stub_document_embedder, tmp_path, source_type):
    """A figure has no history: a file stored as one would keep each of its texts in searches."""
    path, _uri = _file(tmp_path, "a.md", SHARED)
    ingest_file(store, path, source_type="note")
    stub_document_embedder.clear()

    for call in (ingest_file, reingest_file):
        with pytest.raises(ValidationError, match="source_type must be one of code, markdown, note, pdf, web"):
            call(store, path, source_type=source_type)

    assert stub_document_embedder == []


@pytest.mark.usefixtures("by_paragraph")
def test_a_file_is_revised_by_ingest_and_replaced_by_reingest(store, tmp_path):
    path, uri = _file(tmp_path, "a.md", SHARED)
    assert ingest_file(store, path) == {"file": uri, **_answer(1, 0, 1, 0)}
    path.write_text(OWN)
    assert ingest_file(store, path) == {"file": uri, **_answer(1, 0, 2, 1)}

    path.write_text(LATER)
    assert reingest_file(store, path) == {"file": uri, "chunks_deleted": 2, "chunks_added": 1}
    assert _revisions(store, uri) == [(3, "markdown", LATER)]


# --- every other reader, and moves ------------------------------------------------


def test_relocating_onto_an_ingested_path_merges_the_two(store, tmp_path):
    """A moved file ingested before its relocation holds its passages under both paths."""
    old, old_uri = _file(tmp_path, "old.md", SHARED)
    ingest_file(store, old, session_id="s1")
    paper = register_paper(store, "P", source_uri=old_uri)["paper_id"]
    _replace_figures(store, old_uri, (0, None), [(1_000_000, "a figure of the paper", "{}", VECTOR, None)])
    new = old.rename(old.with_name("new.md"))
    new_uri = new.resolve().as_posix()
    ingest_file(store, new, session_id="s2")

    relocate_paper(store, paper, str(new))

    assert _holders(store, SHARED) == [(new_uri, "markdown", 0)]
    assert _holders(store, "a figure of the paper") == [(new_uri, "figure", 1_000_000)]
    assert [tuple(r) for r in store.execute("SELECT * FROM document_sessions")] == [(new_uri, "s1"), (new_uri, "s2")]


def test_relocating_onto_the_same_path_changes_nothing(store, tmp_path):
    path, uri = _file(tmp_path, "paper.md", SHARED)
    ingest_file(store, path, session_id="s1")
    paper = register_paper(store, "P", source_uri=uri)["paper_id"]

    relocate_paper(store, paper, str(path))

    assert _holders(store, SHARED) == [(uri, "markdown", 0)]
    assert [tuple(r) for r in store.execute("SELECT * FROM document_sessions")] == [(uri, "s1")]


def test_a_papers_chunks_include_shared_passages(store, tmp_path):
    """The published paper reads as itself, though every passage was first stored under its draft."""
    metadata = {"pages": [1], "images": ["fig.png"]}
    text = f"{SHARED} doi 10.1000/182\n\n![](fig.png)\n\nFigure 1: An opening."
    for uri in ("/draft.pdf", "/published.pdf"):
        ingest_text(store, text, source_uri=uri, source_type="pdf", metadata=metadata)
    cited = register_paper(store, "Cited", doi="10.1000/182")["paper_id"]
    paper = register_paper(store, "Published", source_uri="/published.pdf")
    (tmp_path / "fig.png").touch()

    ((chunk,),) = store.execute("SELECT id FROM chunks").fetchall()
    assert paper["abstract_chunk_id"] == chunk
    assert [c["id"] for c in get_paper_chunks(store, paper["paper_id"])] == [chunk]
    suggestions = suggest_relationships(store, paper["paper_id"])["suggestions"]
    assert [s["target_paper_id"] for s in suggestions] == [cited]
    assert _collect_extracted_images(store, "/published.pdf", tmp_path) == [(tmp_path / "fig.png", 1)]
    assert _extract_captions(store, "/published.pdf").by_image == {"fig.png": "Figure 1: An opening."}


def test_a_shared_passage_counts_once(store, tmp_path, capsys):
    from knowledge_base import indexer

    chunk = add_chunk(store, SHARED, source_uri="/a.pdf", source_type="pdf", chunk_strategy="semantic")
    insert_chunk_vec(store, chunk, VECTOR)
    for uri in (PAGE, NOTE):
        ingest_text(store, SHARED, source_uri=uri, source_type="web" if uri == PAGE else "markdown")
    space = store.execute("SELECT name FROM embed_spaces").fetchone()[0]
    store.execute("INSERT INTO embed_truncations VALUES (?, ?, 9, 4)", (chunk, space))
    record_conclusion(store, "claim", source_chunk_ids=[chunk])

    stats = get_index_stats(store)
    assert (stats["total_chunks"], stats["by_type"]) == (1, {"pdf": 1, "web": 1, "markdown": 1})
    assert {(r["source_uri"], r["chunks"]) for r in stats["recent_ingestions"]} == {("/a.pdf", 1), (PAGE, 1), (NOTE, 1)}
    indexer.main(["--db", str(tmp_path / "test.db"), "status"])
    status = json.loads(capsys.readouterr().out)
    assert (status["chunks"], status["sources"]) == (1, 3)

    assert get_conclusions(store)[0]["source_chunks"] == [{"id": chunk, "content": SHARED, "source_uri": "/a.pdf"}]
    assert [(t["chunk_id"], t["source_uri"]) for t in truncated_chunks(store, space)] == [(chunk, "/a.pdf")]

    for strategy in ("mechanical", "semantic"):  # held as both: each strategy's space takes it
        created = create_space(store, strategy, TEST_EMBED_MODEL, TEST_EMBED_DIM, chunk_strategy=strategy)
        assert created["total_chunks"] == 1
        assert backfill_space(store, strategy)["chunks_processed"] == 1
        promote_space(store, strategy)
