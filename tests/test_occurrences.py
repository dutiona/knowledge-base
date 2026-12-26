"""Which documents hold a stored passage: ``chunk_occurrences`` and ``document_sessions`` (#611, #173)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from knowledge_base.conclusions import get_conclusions, record_conclusion
from knowledge_base.db import co_occurrence_pairs, get_connection
from knowledge_base.exceptions import KnowledgeBaseError
from knowledge_base.ingest import Figure, ingest_file, ingest_text, remove_document
from knowledge_base.papers import add_relationship, register_paper
from knowledge_base.vision import CaptionMap, _persist_figures
from knowledge_base.web import _replace_figures
from tests.conftest import StubEmbedder
from tests.declared_env import TEST_EMBED_DIM

NOTE = "content:///note.md"
PAGE = "https://page.example.test/article"
SHARED = "Grayscale opening removes the bright details smaller than its structuring element."
OWN = "A second passage that only one of the two documents holds."
VECTOR = [0.1] * TEST_EMBED_DIM
RETRY = "another call changed some of the same passages meanwhile; the document was not stored, retry"


@pytest.fixture
def store(kb_conn: sqlite3.Connection, stub_document_embedder: StubEmbedder) -> Iterator[sqlite3.Connection]:
    """A store that must end sound: no chunk without a document, no dangling row, and vectors counted right."""
    yield kb_conn
    orphans = "SELECT COUNT(*) FROM chunks WHERE id NOT IN (SELECT chunk_id FROM chunk_occurrences)"
    assert kb_conn.execute(orphans).fetchone()[0] == 0
    assert kb_conn.execute("PRAGMA foreign_key_check").fetchall() == []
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


@pytest.mark.parametrize("figure_first", [True, False])
def test_a_figure_never_takes_a_text_row(store, figure_first):
    def figure():
        _replace_figures(store, PAGE, (0, None), [(9000, SHARED, "{}", VECTOR, None)])

    def text():
        ingest_text(store, SHARED, source_uri=PAGE, source_type="web")

    for write in (figure, text) if figure_first else (text, figure):
        write()

    assert _holders(store, SHARED) == [(PAGE, "web", 0)]


@pytest.mark.parametrize("surface", ["text", "file", "command"])
def test_a_passage_deleted_while_the_rest_embeds_stores_nothing(
    store, stub_document_embedder, tmp_path, monkeypatch, capsys, surface
):
    from knowledge_base import indexer

    monkeypatch.setattr("knowledge_base.ingest._chunk_text", lambda text: text.split("\n\n"))
    db = tmp_path / "test.db"
    ingest_text(store, SHARED, source_uri=PAGE, source_type="web")
    path, _uri = _file(tmp_path, "a.md", f"{SHARED}\n\n{OWN}")

    def _deleted_meanwhile(texts, **_kwargs):
        other = get_connection(db)
        remove_document(other, PAGE)
        other.close()
        return [VECTOR for _ in texts]

    stub_document_embedder.answer = _deleted_meanwhile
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


def test_a_file_of_shared_passages_joins_its_folders_summary(store, tmp_path):
    first, _ = _file(tmp_path, "a.md", SHARED)
    copy, _ = _file(tmp_path, "copy.md", SHARED)
    ingest_file(store, first)
    assert ingest_file(store, copy)["chunks_added"] == 0

    (summary,) = store.execute("SELECT summary FROM folder_summaries").fetchone()
    assert [line.split(":")[0] for line in summary.splitlines()] == ["a.md", "copy.md"]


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

    for table, column in (("papers", "abstract_chunk_id"), ("methods", "chunk_id")):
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
