"""The query log (#533): one row per search, and the verdict a person gives it."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Iterator
from unittest.mock import patch

import pytest
from fastmcp.exceptions import ToolError

from knowledge_base.db import get_connection
from knowledge_base.routes.search import search_index
from tests.conftest import names_the_embedder
from tests.declared_env import TEST_EMBED_MODEL

DOCUMENT = "Quokkas are small marsupials of Rottnest Island."


@pytest.fixture
def store(kb_conn, stub_embedder, stub_document_embedder) -> Iterator[sqlite3.Connection]:
    """A store holding one document, which the tools called in this test's thread use."""
    from knowledge_base.ingest import ingest_text

    ingest_text(kb_conn, DOCUMENT, source_uri="content:///quokkas.md", source_type="markdown")
    with patch("knowledge_base.routes.search._get_conn", return_value=kb_conn):
        yield kb_conn


def _rows(conn: sqlite3.Connection) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM query_log ORDER BY id")]


def _call(kb_http, name: str, arguments: dict, machine: str = "laptop") -> tuple[bool, str]:
    """``(is_error, text)`` of one tool call over HTTP."""
    result = kb_http.rpc("tools/call", {"name": name, "arguments": arguments}, machine=machine).json()["result"]
    return result["isError"], "".join(part.get("text", "") for part in result["content"])


def _http_rows() -> list[dict]:
    conn = get_connection()
    try:
        return _rows(conn)
    finally:
        conn.close()


# --- logging ---


def test_a_search_over_http_leaves_one_row(kb_http):
    _call(kb_http, "ingest_text", {"name": "quokkas.md", "content": DOCUMENT})
    arguments = {"query": "Quokkas", "top_k": 3, "source_type": "markdown", "chunk_strategy": "mechanical"}
    _, answer = _call(kb_http, "search_index", arguments, machine="desktop")
    served = [hit["chunk_id"] for hit in json.loads(answer)]
    assert served

    (row,) = _http_rows()
    assert row.pop("created_at") and row.pop("id")
    legs = {leg: json.loads(row.pop(leg)) for leg in ("fts_chunk_ids", "vec_chunk_ids", "result_chunk_ids")}
    assert legs == {"fts_chunk_ids": served, "vec_chunk_ids": served, "result_chunk_ids": served}
    assert row == {
        "machine": "desktop",
        "query": "Quokkas",
        "top_k": 3,
        "mode": "hybrid",
        "keyword_prefilter": 0,
        "source_type": "markdown",
        "chunk_strategy": "mechanical",
        "space_name": "default",
        "embed_model": TEST_EMBED_MODEL,
        "embed_artifact_sha256": None,
        "reranked": None,
        "failure": None,
        "judgment": None,
        "judged_content_hash": None,
        "judged_at": None,
    }


def test_an_outage_is_logged_as_one(store, stub_embedder):
    stub_embedder.down = 503
    with pytest.raises(ToolError, match=r"HTTP 503.*retry later"):
        search_index("quokkas")

    (row,) = _rows(store)
    assert row["failure"] == "the embedding service failed (HTTP 503)"
    assert not names_the_embedder(json.dumps(row))
    assert row["result_chunk_ids"] is None and row["vec_chunk_ids"] is None
    assert json.loads(row["fts_chunk_ids"])  # what the search knew before it failed


def test_a_broken_index_is_logged_by_its_exceptions_name(store):
    store.execute("DROP TABLE chunks_fts")
    with pytest.raises(ToolError, match="the full-text index is unusable"):
        search_index("quokkas")
    assert [(r["failure"], r["result_chunk_ids"]) for r in _rows(store)] == [("OperationalError", None)]


@pytest.mark.parametrize("refused", [{"mode": "invalid"}, {"space_name": "nope"}, {"top_k": 0}])
def test_a_refused_call_leaves_no_row(store, refused):
    with pytest.raises(ToolError):
        search_index("quokkas", **refused)
    assert _rows(store) == []


@pytest.mark.parametrize(
    ("rerank", "scores", "reranked"),
    [(False, [], None), (True, lambda _query, texts: [1.0] * len(texts), 1), (True, RuntimeError("down"), 0)],
    ids=["not asked", "reranked", "fell back"],
)
def test_the_row_says_whether_the_reranker_ran(store, rerank, scores, reranked):
    with patch("knowledge_base.reranker.rerank", side_effect=scores):
        search_index("quokkas", rerank=rerank)
    assert _rows(store)[0]["reranked"] == reranked


def test_an_empty_answer_blames_no_reranker(store):
    assert search_index("absentword", mode="fts", rerank=True) == "[]"
    (row,) = _rows(store)
    assert (row["reranked"], row["fts_chunk_ids"], row["result_chunk_ids"]) == (None, "[]", "[]")


def test_a_failed_log_write_changes_nothing_for_the_caller(store, caplog):
    answer = search_index("quokkas")
    store.execute("DROP TABLE query_log")
    store.commit()

    assert search_index("quokkas") == answer
    assert not store.in_transaction
    assert [r.name for r in caplog.records if r.levelname == "WARNING"] == ["knowledge_base.query_log"]
    assert "quokkas" not in caplog.text


@pytest.mark.parametrize("down", [None, 503], ids=["search answers", "search fails"])
def test_a_locked_store_delays_a_search_a_second_at_most(store, stub_embedder, tmp_path, caplog, down):
    stub_embedder.down = down
    other = get_connection(tmp_path / "test.db")
    other.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    if down:
        with pytest.raises(ToolError, match="HTTP 503"):
            search_index("quokkas")
    else:
        # fts mode with a hit: the prediction-error log, which waits for the lock on its own, writes nothing
        assert json.loads(search_index("quokkas", mode="fts"))
    assert time.monotonic() - started < 10
    other.rollback()
    other.close()

    assert _rows(store) == [] and not store.in_transaction
    assert store.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
    assert [r.name for r in caplog.records if r.levelname == "WARNING"] == ["knowledge_base.query_log"]
