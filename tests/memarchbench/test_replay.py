"""The golden set's harness (#250): the pinned snapshot and the replayed searches.

Small stores with real FTS5 and sqlite-vec, and distinct vectors: passage ``i`` is the ``i``-th nearest to the query
in both legs, so every rank asserted here is exact.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from _pytest.outcomes import Failed, Skipped

from knowledge_base import migrate
from knowledge_base.db import get_connection, init_schema, insert_chunk_vec, require_active_space
from knowledge_base.exceptions import EmbeddingModelMismatchError
from knowledge_base.settings import IDENTITY_FIELDS
from tests.conftest import add_chunk
from tests.declared_env import TEST_EMBED_DIM
from tests.memarchbench import golden, replay

QUERY = "attention"
QUERY_VECTOR = [1.0] + [0.0] * (TEST_EMBED_DIM - 1)
FOLDER = "/corpus/agent-memory"


def _store(path: Path, documents: list[str]) -> list[str]:
    """One passage per document, the first the nearest to the query; the passages' hashes."""
    conn = get_connection(path)
    init_schema(conn)
    hashes = []
    for i, uri in enumerate(documents):
        content = f"{QUERY} " * (len(documents) - i) + f"filler{i}"
        chunk_id = add_chunk(conn, content, source_uri=uri, source_type="pdf")
        insert_chunk_vec(conn, chunk_id, [1.0, 0.01 * (i + 1)] + [0.0] * (TEST_EMBED_DIM - 2))
        hashes.append(conn.execute("SELECT content_hash FROM chunks WHERE id = ?", (chunk_id,)).fetchone()[0])
    conn.commit()
    conn.close()  # the last close checkpoints: the file alone is the store, as the snapshot is
    return hashes


def hash_of(conn, chunk_id: int) -> str:
    return conn.execute("SELECT content_hash FROM chunks WHERE id = ?", (chunk_id,)).fetchone()[0]


def _open(path: Path):
    return replay.open_snapshot(path, hashlib.sha256(path.read_bytes()).hexdigest())


def _vectors(conn, *queries: str):
    space = require_active_space(conn)
    return {field: space[field] for field in IDENTITY_FIELDS}, {
        golden.vector_key("", query): QUERY_VECTOR for query in queries
    }


def _question(doc: str, content_hash: str, **changes) -> golden.Question:
    fields = {
        "id": "q1",
        "query": QUERY,
        "type": "single_hop",
        "category": "paraphrase",
        "judged_by": "model",
        "judgments": (golden.Judgment(doc, content_hash, 2),),
    }
    return golden.Question(**{**fields, **changes})


def test_another_file_than_the_recorded_snapshot_is_refused_without_its_path(tmp_path):
    path = tmp_path / "store.db"
    _store(path, [f"{FOLDER}/a.pdf"])
    with pytest.raises(ValueError, match="README") as refused:
        replay.open_snapshot(path, "0" * 64)
    assert "0" * 64 in str(refused.value) and hashlib.sha256(path.read_bytes()).hexdigest() in str(refused.value)
    assert str(tmp_path) not in str(refused.value)


def test_a_run_leaves_the_snapshot_file_untouched(tmp_path):
    path = tmp_path / "store.db"
    (first, *_rest) = _store(path, [f"{FOLDER}/a.pdf", f"{FOLDER}/b.pdf"])
    before = path.read_bytes()
    conn = _open(path)

    runs = replay.run(conn, [_question("agent-memory/a.pdf", first)], _vectors(conn, QUERY))

    assert runs["corpus/vec"]["q1"] == {first: 1} and runs["corpus/fts"]["q1"] == {first: 1}
    assert sorted(runs) == ["corpus/fts", "corpus/hybrid", "corpus/vec"]
    assert path.read_bytes() == before and sorted(p.name for p in tmp_path.iterdir()) == ["store.db"]


def test_the_copy_is_brought_to_the_current_schema_and_the_snapshot_is_not(tmp_path, monkeypatch):
    path = tmp_path / "store.db"
    _store(path, [f"{FOLDER}/a.pdf"])
    before, recorded = path.read_bytes(), migrate.CURRENT_SCHEMA_VERSION
    monkeypatch.setitem(migrate._MIGRATIONS, recorded + 1, (lambda c: c.execute("CREATE TABLE newer (x)"), False))
    monkeypatch.setattr(migrate, "CURRENT_SCHEMA_VERSION", recorded + 1)

    conn = _open(path)

    assert migrate.get_schema_version(conn) == recorded + 1
    assert conn.execute("SELECT COUNT(*) FROM newer").fetchone()[0] == 0
    assert path.read_bytes() == before and migrate.peek_schema_version(path) == recorded


def test_a_judgment_its_document_does_not_hold_stops_the_run(tmp_path):
    path = tmp_path / "store.db"
    _first, second = _store(path, [f"{FOLDER}/a.pdf", f"{FOLDER}/b.pdf"])
    conn = _open(path)
    with pytest.raises(ValueError, match=r"q1: .*a\.pdf does not hold"):
        replay.run(conn, [_question("agent-memory/a.pdf", second)], _vectors(conn, QUERY))


def test_a_span_must_lie_inside_its_passage(tmp_path):
    (content_hash,) = _store(tmp_path / "s.db", [f"{FOLDER}/a.pdf"])
    conn = _open(tmp_path / "s.db")
    (length,) = conn.execute("SELECT length(content) FROM chunks").fetchone()

    def spanned(end: int) -> golden.Question:
        judgment = golden.Judgment("agent-memory/a.pdf", content_hash, 2, span=(0, end))
        return _question("agent-memory/a.pdf", content_hash, judgments=(judgment,))

    assert replay.span_faults(conn, [spanned(length), _question("agent-memory/a.pdf", content_hash)]) == []
    assert replay.span_faults(conn, [spanned(length + 1)]) == [
        f"q1: the span of {content_hash} ends at {length + 1}, beyond its passage of {length} characters"
    ]


def test_vectors_of_another_embedder_are_refused_by_search(tmp_path):
    path = tmp_path / "store.db"
    (first,) = _store(path, [f"{FOLDER}/a.pdf"])
    conn = _open(path)
    identity, vectors = _vectors(conn, QUERY)
    with pytest.raises(EmbeddingModelMismatchError):
        replay.run(conn, [_question("agent-memory/a.pdf", first)], ({**identity, "model": "another"}, vectors))


def test_a_question_without_its_vector_names_the_command_that_makes_it(tmp_path):
    path = tmp_path / "store.db"
    (first,) = _store(path, [f"{FOLDER}/a.pdf"])
    conn = _open(path)
    with pytest.raises(ValueError, match=r"q1: .*tests\.memarchbench embed"):
        replay.run(conn, [_question("agent-memory/a.pdf", first)], _vectors(conn, "another question"))


def test_a_pool_holds_public_passages_only_and_says_nothing_of_where_they_ranked(tmp_path):
    path = tmp_path / "store.db"
    public, private, neighbour = _store(
        path, [f"{FOLDER}/a.pdf", "/corpus/private-notes/n.pdf", "/corpus/static-dynamic-bridge/c.pdf"]
    )
    conn = _open(path)

    pooled = replay.pool(conn, _question("agent-memory/a.pdf", public), _vectors(conn, QUERY))

    assert {content_hash for content_hash, _text in pooled} == {public, neighbour}
    assert all(len(passage) == 2 for passage in pooled)  # a hash and a text: no document, leg, rank or grade
    assert private not in dict(pooled)


def test_a_passage_graded_0_brings_no_neighbours(tmp_path):
    path = tmp_path / "store.db"
    conn = get_connection(path)
    init_schema(conn)
    uri = f"{FOLDER}/a.pdf"
    before, named, after = (  # no vector and none of the query's words: only a neighbour's place brings one in
        hash_of(conn, add_chunk(conn, f"words{i}", source_uri=uri, source_type="pdf", chunk_index=i)) for i in range(3)
    )
    conn.commit()
    conn.close()
    conn = _open(path)

    def pooled(grade: int) -> set[str]:
        question = _question(
            "agent-memory/a.pdf", named, judgments=(golden.Judgment("agent-memory/a.pdf", named, grade),)
        )
        return {content_hash for content_hash, _text in replay.pool(conn, question, _vectors(conn, QUERY))}

    assert pooled(1) == {before, named, after}
    assert pooled(0) == {named}  # else grading a pool to its end would walk through whole documents


def test_quotes_finds_a_run_of_eight_words_and_not_of_seven(tmp_path):
    path = tmp_path / "store.db"
    conn = get_connection(path)
    init_schema(conn)
    add_chunk(conn, "the quick brown fox jumps over the lazy dog near the river bank", source_uri="/corpus/x/a.pdf")
    add_chunk(conn, "how a C++20 library stays generic without losing its speed", source_uri="/corpus/x/b.pdf")
    conn.commit()

    assert replay.quotes(conn, "He said: the quick brown fox jumps over the lazy, then left.") == [
        "the quick brown fox jumps over the lazy"
    ]
    assert replay.quotes(conn, "quick brown fox jumps over the lazy cat") == []
    assert replay.quotes(conn, "a C++20 library stays generic without losing") == [
        "a Cplusplus 20 library stays generic without losing"
    ]
    assert replay.quotes(conn, '"C++" -x* NEAR(a b) OR "unterminated one two three four five six') == []


def test_without_the_snapshot_the_gate_skips_and_fails_when_it_is_required(tmp_path, monkeypatch):
    monkeypatch.delenv("GOLDEN_SNAPSHOT", raising=False)
    with pytest.raises(Skipped, match="README"):
        replay.require_snapshot(tmp_path / "absent.db")
    monkeypatch.setenv("GOLDEN_SNAPSHOT", "required")
    with pytest.raises(Failed, match="README"):
        replay.require_snapshot(tmp_path / "absent.db")
