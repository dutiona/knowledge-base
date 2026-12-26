"""The golden set's harness (#250): the pinned snapshot, the store variants and the replayed searches.

Small stores with real FTS5 and sqlite-vec, and distinct vectors: passage ``i`` is the ``i``-th nearest to the query
in both legs, so every rank asserted here is exact.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from _pytest.outcomes import Failed, Skipped

from knowledge_base.db import get_connection, init_schema, insert_chunk_vec, require_active_space
from knowledge_base.exceptions import EmbeddingModelMismatchError
from knowledge_base.search import search
from knowledge_base.settings import IDENTITY_FIELDS
from knowledge_base.utils import serialize_f32
from tests.conftest import add_chunk
from tests.declared_env import TEST_EMBED_DIM
from tests.memarchbench import golden, replay

QUERY = "attention"
QUERY_VECTOR = [1.0] + [0.0] * (TEST_EMBED_DIM - 1)
SUMMARISED = "/corpus/agent-memory"


def _store(path: Path, documents: list[str]) -> list[str]:
    """One passage per document, the first the nearest to the query, and one summarised folder; the passages' hashes."""
    conn = get_connection(path)
    init_schema(conn)
    hashes = []
    for i, uri in enumerate(documents):
        content = f"{QUERY} " * (len(documents) - i) + f"filler{i}"
        chunk_id = add_chunk(conn, content, source_uri=uri, source_type="pdf")
        insert_chunk_vec(conn, chunk_id, [1.0, 0.01 * (i + 1)] + [0.0] * (TEST_EMBED_DIM - 2))
        hashes.append(conn.execute("SELECT content_hash FROM chunks WHERE id = ?", (chunk_id,)).fetchone()[0])
    conn.execute(
        "INSERT INTO folder_summaries (folder_path, summary, content_hash, updated_at)"
        " VALUES (?, 's', 'h', datetime('now'))",
        (SUMMARISED,),
    )
    conn.execute(
        "INSERT INTO folder_summaries_vec (embedding, folder_path) VALUES (?, ?)",
        (serialize_f32(QUERY_VECTOR), SUMMARISED),
    )
    conn.commit()
    conn.close()  # the last close checkpoints: the file alone is the store, as the snapshot is
    return hashes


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


def _named(moving: bool, taken: int = 0) -> str:
    """A file name in the summarised folder whose document ``moves()`` says moves, or stays."""
    names = (f"paper{n}.pdf" for n in range(1000))
    found = [name for name in names if replay.moves(f"agent-memory/{name}") is moving]
    return found[taken]


def test_another_file_than_the_recorded_snapshot_is_refused_without_its_path(tmp_path):
    path = tmp_path / "store.db"
    _store(path, [f"{SUMMARISED}/a.pdf"])
    with pytest.raises(ValueError, match="README") as refused:
        replay.open_snapshot(path, "0" * 64)
    assert "0" * 64 in str(refused.value) and hashlib.sha256(path.read_bytes()).hexdigest() in str(refused.value)
    assert str(tmp_path) not in str(refused.value)


def test_a_run_leaves_the_snapshot_file_untouched(tmp_path):
    path = tmp_path / "store.db"
    (first, *_rest) = _store(path, [f"{SUMMARISED}/a.pdf", f"{SUMMARISED}/b.pdf"])
    before = path.read_bytes()
    conn = _open(path)

    runs = replay.run(conn, [_question("agent-memory/a.pdf", first)], _vectors(conn, QUERY))

    assert runs["corpus/vec"]["q1"] == {first: 1} and runs["corpus/fts"]["q1"] == {first: 1}
    assert sorted(runs) == sorted(
        [f"{variant}/{mode}" for variant in replay.VARIANTS for mode in ("vec", "hybrid")] + ["corpus/fts"]
    )
    assert path.read_bytes() == before and sorted(p.name for p in tmp_path.iterdir()) == ["store.db"]


def test_the_boost_harms_the_best_passage_outside_the_folder(tmp_path):
    path = tmp_path / "store.db"
    documents = ["/corpus/static-dynamic-bridge/best.pdf"] + [f"{SUMMARISED}/d{i}.pdf" for i in range(11)]
    best, *_ = _store(path, documents)
    conn = _open(path)

    runs = replay.run(conn, [_question("static-dynamic-bridge/best.pdf", best)], _vectors(conn, QUERY))

    assert runs["corpus/vec"]["q1"] == {best: 10}  # nine boosted passages pass an unboosted first place
    assert runs["corpus_no_boost/vec"]["q1"] == {best: 1}


def test_the_boost_helps_the_fifth_passage_alone_in_the_folder(tmp_path):
    path = tmp_path / "store.db"
    documents = [f"/corpus/static-dynamic-bridge/d{i}.pdf" for i in range(12)]
    documents[4] = f"{SUMMARISED}/fifth.pdf"
    fifth = _store(path, documents)[4]
    conn = _open(path)

    runs = replay.run(conn, [_question("agent-memory/fifth.pdf", fifth)], _vectors(conn, QUERY))

    assert runs["corpus/vec"]["q1"] == {fifth: 1}
    assert runs["corpus_no_boost/vec"]["q1"] == {fifth: 5}


def test_an_answer_that_moves_while_its_rivals_stay_falls_only_with_the_boost(tmp_path):
    path = tmp_path / "store.db"
    answer = _named(moving=True)
    documents = [f"{SUMMARISED}/{answer}"] + [f"{SUMMARISED}/{_named(moving=False, taken=n)}" for n in range(11)]
    best, *_ = _store(path, documents)
    conn = _open(path)

    runs = replay.run(conn, [_question(f"agent-memory/{answer}", best)], _vectors(conn, QUERY))

    assert runs["corpus/vec"]["q1"] == {best: 1}
    assert runs["half_moved/vec"]["q1"] == {best: 10}
    assert runs["corpus_no_boost/vec"]["q1"] == {best: 1}
    # Every variant was rolled back: no moved document, and the folder summary is there.
    assert conn.execute("SELECT COUNT(*) FROM chunk_occurrences WHERE source_uri LIKE 'content://%'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM folder_summaries_vec").fetchone()[0] == 1


def test_without_the_boost_a_moved_document_ranks_where_it_did(tmp_path):
    """What lets the one run without the boost serve both arrangements."""
    path = tmp_path / "store.db"
    _store(path, [f"{SUMMARISED}/{_named(moving=n % 2 == 0, taken=n // 2)}" for n in range(12)])
    conn = _open(path)
    identity, _vectors_by_key = _vectors(conn, QUERY)

    def order() -> dict[str, list[int]]:
        given = {"query_embedding": QUERY_VECTOR, "query_embedding_identity": identity, "folder_boost": False}
        return {
            mode: [hit.chunk_id for hit in search(conn, QUERY, mode=mode, top_k=replay.TOP_K, **given)]
            for mode in ("vec", "hybrid")
        }

    before = order()
    replay._move_half(conn)

    moved = "SELECT COUNT(*) FROM chunk_occurrences WHERE source_uri LIKE 'content://moved/%'"
    assert conn.execute(moved).fetchone()[0] == 6
    assert order() == before and len(before["vec"]) == 12


def test_a_judgment_its_document_does_not_hold_stops_the_run(tmp_path):
    path = tmp_path / "store.db"
    _first, second = _store(path, [f"{SUMMARISED}/a.pdf", f"{SUMMARISED}/b.pdf"])
    conn = _open(path)
    with pytest.raises(ValueError, match=r"q1: .*a\.pdf does not hold"):
        replay.run(conn, [_question("agent-memory/a.pdf", second)], _vectors(conn, QUERY))


def test_vectors_of_another_embedder_are_refused_by_search(tmp_path):
    path = tmp_path / "store.db"
    (first,) = _store(path, [f"{SUMMARISED}/a.pdf"])
    conn = _open(path)
    identity, vectors = _vectors(conn, QUERY)
    with pytest.raises(EmbeddingModelMismatchError):
        replay.run(conn, [_question("agent-memory/a.pdf", first)], ({**identity, "model": "another"}, vectors))


def test_a_question_without_its_vector_names_the_command_that_makes_it(tmp_path):
    path = tmp_path / "store.db"
    (first,) = _store(path, [f"{SUMMARISED}/a.pdf"])
    conn = _open(path)
    with pytest.raises(ValueError, match=r"q1: .*tests\.memarchbench embed"):
        replay.run(conn, [_question("agent-memory/a.pdf", first)], _vectors(conn, "another question"))


def test_a_pool_holds_public_passages_only_and_says_nothing_of_where_they_ranked(tmp_path):
    path = tmp_path / "store.db"
    public, private, neighbour = _store(
        path, [f"{SUMMARISED}/a.pdf", "/corpus/private-notes/n.pdf", "/corpus/static-dynamic-bridge/c.pdf"]
    )
    conn = _open(path)

    pooled = replay.pool(conn, _question("agent-memory/a.pdf", public), _vectors(conn, QUERY))

    assert {content_hash for content_hash, _text in pooled} == {public, neighbour}
    assert all(len(passage) == 2 for passage in pooled)  # a hash and a text: no document, leg, rank or grade
    assert private not in dict(pooled)


def test_quotes_finds_a_run_of_eight_words_and_not_of_seven(tmp_path):
    path = tmp_path / "store.db"
    conn = get_connection(path)
    init_schema(conn)
    add_chunk(conn, "the quick brown fox jumps over the lazy dog near the river bank", source_uri="/corpus/x/a.pdf")
    conn.commit()

    assert replay.quotes(conn, "He said: the quick brown fox jumps over the lazy, then left.") == [
        "the quick brown fox jumps over the lazy"
    ]
    assert replay.quotes(conn, "quick brown fox jumps over the lazy cat") == []
    assert replay.quotes(conn, '"C++" -x* NEAR(a b) OR "unterminated one two three four five six') == []


def test_without_the_snapshot_the_gate_skips_and_fails_when_it_is_required(tmp_path, monkeypatch):
    monkeypatch.delenv("GOLDEN_SNAPSHOT", raising=False)
    with pytest.raises(Skipped, match="README"):
        replay.require_snapshot(tmp_path / "absent.db")
    monkeypatch.setenv("GOLDEN_SNAPSHOT", "required")
    with pytest.raises(Failed, match="README"):
        replay.require_snapshot(tmp_path / "absent.db")
