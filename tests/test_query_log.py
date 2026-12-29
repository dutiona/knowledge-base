"""The query log (#533): one row per search, and the verdict a person gives it."""

from __future__ import annotations

import json
import re
import shlex
import sqlite3
import subprocess
import time
from collections.abc import Iterator
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import pytest
from fastmcp.exceptions import ToolError

from knowledge_base.db import get_connection, init_schema
from knowledge_base.exceptions import ValidationError
from knowledge_base.routes.search import judge_query, search_index
from tests.conftest import GITHUB_TOKEN, names_the_embedder, roll_back_v7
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
        "include_superseded": 0,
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
    assert (row["failure"], row["embed_model"]) == ("the embedding service failed (HTTP 503)", TEST_EMBED_MODEL)
    assert not names_the_embedder(json.dumps(row))
    assert row["result_chunk_ids"] is None and row["vec_chunk_ids"] is None
    assert json.loads(row["fts_chunk_ids"])  # what the search knew before it failed


@pytest.mark.parametrize("mode", ["hybrid", "vec"])
def test_a_refusal_by_the_embedder_mid_search_is_a_failed_search(store, mode):
    """The user got no answer, so a verdict must not land on an older search with the same words."""
    with (
        patch("knowledge_base.search.embed_query", side_effect=ValidationError("no /tokenize")),
        pytest.raises(ToolError, match="no /tokenize"),
    ):
        search_index("quokkas", mode=mode)
    assert [(r["failure"], r["result_chunk_ids"]) for r in _rows(store)] == [("ValidationError", None)]


def test_a_refused_query_embedding_is_a_failed_search(store):
    with pytest.raises(ToolError, match="differs in model"):
        search_index("quokkas", query_embedding=[1.0], query_embedding_identity={"model": "other-model"})
    (row,) = _rows(store)
    assert (row["failure"], row["fts_chunk_ids"], row["vec_chunk_ids"]) == ("EmbeddingModelMismatchError", None, None)


def test_a_broken_index_is_logged_by_its_exceptions_name(store):
    store.execute("DROP TABLE chunks_fts")
    with pytest.raises(ToolError, match="the full-text index is unusable"):
        search_index("quokkas")
    assert [(r["failure"], r["result_chunk_ids"]) for r in _rows(store)] == [("OperationalError", None)]


@pytest.mark.parametrize(
    "refused",
    [
        {"mode": "invalid"},
        {"space_name": "nope"},
        {"top_k": 0},
        {"query_embedding_identity": {"model": TEST_EMBED_MODEL}},
        {"query_embedding": [1.0], "mode": "fts"},
    ],
)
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


@pytest.mark.parametrize("outcome", ["hits", "nothing", "failure"])
def test_a_locked_store_does_not_delay_a_search(store, stub_embedder, tmp_path, caplog, outcome):
    query = "absentword" if outcome == "nothing" else "quokkas"
    stub_embedder.down = 503 if outcome == "failure" else None
    other = get_connection(tmp_path / "test.db")
    other.execute("BEGIN IMMEDIATE")
    started = time.monotonic()
    if outcome == "failure":
        with pytest.raises(ToolError, match="HTTP 503"):
            search_index(query)
    else:
        assert bool(json.loads(search_index(query, mode="fts"))) == (outcome == "hits")
    assert time.monotonic() - started < 0.9, "below the 1 s that each search waited before #675"
    other.rollback()
    other.close()

    assert _rows(store) == [] and not store.in_transaction
    assert store.execute("PRAGMA busy_timeout").fetchone()[0] == 30_000
    assert [r.name for r in caplog.records if r.levelname == "WARNING"] == ["knowledge_base.query_log"]

    search_index("quokkas", mode="fts")
    assert [r["query"] for r in _rows(store)] == ["quokkas"], "the next search is logged"


# --- the verdict ---

_VERDICT = ("judgment", "judged_content_hash", "judged_at")


def _verdicts(rows: list[dict]) -> list[str | None]:
    return [r["judgment"] for r in rows]


def test_a_verdict_lands_on_the_callers_own_search(kb_http):
    """Another machine ran the same words later; only the verdict's three columns change, on the caller's row alone."""
    _call(kb_http, "ingest_text", {"name": "quokkas.md", "content": DOCUMENT})
    _, answer = _call(kb_http, "search_index", {"query": "Quokkas"}, machine="laptop")
    chunk_id = json.loads(answer)[0]["chunk_id"]
    _call(kb_http, "search_index", {"query": "Quokkas"}, machine="desktop")
    before = _http_rows()

    verdict = {"verdict": "partial", "query": "Quokkas", "chunk_id": chunk_id}
    is_error, reply = _call(kb_http, "judge_query", verdict, machine="laptop")

    assert not is_error
    assert json.loads(reply) == {"judged": "partial", "query": "Quokkas", "searched_at": before[0]["created_at"]}
    mine, theirs = _http_rows()
    assert theirs == before[1]
    assert {k: v for k, v in mine.items() if k not in _VERDICT} == {
        k: v for k, v in before[0].items() if k not in _VERDICT
    }
    conn = get_connection()
    (content_hash,) = conn.execute("SELECT content_hash FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
    conn.close()
    assert (mine["judgment"], mine["judged_content_hash"]) == ("partial", content_hash)
    assert mine["judged_at"]


@pytest.mark.parametrize(
    ("searched", "judged"),
    [
        ("Quokkas", "Quokkas"),
        ("Quokkas on Rottnest", "  quokkas ON rottnest "),
        (f"who uses {GITHUB_TOKEN}", f"who uses {GITHUB_TOKEN}"),
    ],
    ids=["verbatim", "case and blanks", "a redacted secret"],
)
def test_a_verdict_over_stdio_finds_its_search_by_its_words(store, searched, judged):
    search_index(searched)
    judge_query("answered", judged)
    assert _verdicts(_rows(store)) == ["answered"]


def test_the_later_of_two_same_searches_is_judged_and_a_new_verdict_replaces_the_last(store):
    search_index("quokkas")
    search_index("quokkas")
    judge_query("answered", "quokkas", chunk_id=1)
    judge_query("missed", "quokkas")
    first, second = _rows(store)
    assert _verdicts([first, second]) == [None, "missed"]
    assert second["judged_content_hash"] is None


def test_a_failed_search_takes_no_verdict(store, stub_embedder):
    """Nor does the older search with the same words, which the verdict is not about."""
    search_index("quokkas")
    stub_embedder.down = 503
    with pytest.raises(ToolError):
        search_index("quokkas")

    with pytest.raises(ToolError, match="that search failed"):
        judge_query("missed", "quokkas")
    assert _verdicts(_rows(store)) == [None, None]


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        (("maybe", "quokkas"), "answered, partial, missed"),
        (("missed", "quokkas", 999), "chunk 999"),
        (("missed", "wombats"), "no search"),
    ],
    ids=["verdict", "chunk", "query"],
)
def test_a_bad_verdict_is_refused_without_quoting_the_query(store, arguments, message):
    search_index("quokkas")
    with pytest.raises(ToolError, match=message) as raised:
        judge_query(*arguments)
    assert arguments[1] not in str(raised.value)
    assert _verdicts(_rows(store)) == [None]


# --- carrying the log to a new database file ---


def _file_with_searches(path: Path, *queries: str) -> Path:
    """A closed store whose log holds *queries*, the first of them with a verdict."""
    with closing(get_connection(path)) as conn:
        init_schema(conn)
        conn.executemany(
            "INSERT INTO query_log (query, top_k, mode, keyword_prefilter, include_superseded)"
            " VALUES (?, 10, 'fts', 0, 1)",
            [(q,) for q in queries],
        )
        conn.execute("UPDATE query_log SET judgment = 'good', judged_content_hash = 'abc' WHERE id = 1")
        conn.commit()
    return path


def _log(path: Path) -> list[dict]:
    with closing(get_connection(path)) as conn:
        return _rows(conn)


def _carry_as_the_readme_says(new: Path, old: Path) -> subprocess.CompletedProcess[str]:
    """Run the very block the README gives an operator who replaces the database file, its two names filled in."""
    readme = Path(__file__).parents[1].joinpath("README.md").read_text(encoding="utf-8")
    (block,) = re.findall(r"^```bash\n(python3 - <new knowledge\.db> .*?)^```$", readme, re.S | re.M)
    for name, path in (("<new knowledge.db>", new), ("<old knowledge.db>", old)):
        block = block.replace(name, shlex.quote(str(path)))
    return subprocess.run(["bash", "-c", block], capture_output=True, text=True)  # noqa: S603, S607  # our own page


def test_the_readmes_script_puts_the_old_files_log_in_the_new_file(tmp_path):
    old = _file_with_searches(tmp_path / "old.db", "quokkas", "wombats")
    new = _file_with_searches(tmp_path / "new.db", "a trial", "another", "a third")
    kept = _log(old)

    done = _carry_as_the_readme_says(new, old)

    assert (done.returncode, done.stdout) == (0, "2 searches carried over\n"), done.stderr
    assert _log(new) == kept
    assert _log(old) == kept


def test_the_readmes_script_leaves_the_new_files_log_when_it_fails(tmp_path):
    """The old file is of an earlier schema, whose log has a column less."""
    old = _file_with_searches(tmp_path / "old.db", "quokkas")
    with closing(get_connection(old)) as conn:
        roll_back_v7(conn)
    new = _file_with_searches(tmp_path / "new.db", "a trial")
    kept = _log(new)

    done = _carry_as_the_readme_says(new, old)

    assert done.returncode != 0
    assert "values were supplied" in done.stderr  # the rows of the old log do not fit
    assert _log(new) == kept
