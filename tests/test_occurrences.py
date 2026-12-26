"""Which documents hold a stored passage: ``chunk_occurrences`` and ``document_sessions`` (#611, #173)."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from knowledge_base.db import co_occurrence_pairs, get_connection
from knowledge_base.exceptions import KnowledgeBaseError
from knowledge_base.ingest import ingest_file, ingest_text, remove_document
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
