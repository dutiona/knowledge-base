"""Tests for hybrid search (embeddings mocked)."""

import json
import sqlite3
from collections.abc import Set
from unittest.mock import patch

import httpx
import pytest

from knowledge_base.db import delete_chunks_cascade, get_connection, init_schema, insert_chunk_vec
from knowledge_base.embed_swap import create_space
from knowledge_base.exceptions import ValidationError
from knowledge_base.ingest import ingest_file
from knowledge_base.routes.search import search_index
from knowledge_base.search import MAX_TOP_K, SEARCH_OVERFETCH_MULTIPLIER, SearchTrace, search, _rrf_merge
from knowledge_base.utils import serialize_f32
from tests.declared_env import TEST_EMBED_DIM, TEST_EMBED_MODEL


def _fake_embed_single(text, model="bge-m3", **_kwargs):
    return [0.1] * TEST_EMBED_DIM


def _store_with(tmp_path, *texts):
    """A store holding one markdown document per text (real chunks and ``chunks_fts``)."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    for i, text in enumerate(texts):
        doc = tmp_path / f"doc{i}.md"
        doc.write_text(text + "\n")
        ingest_file(conn, doc)
    return conn


def test_rrf_merge():
    fts = [(1, -2.0), (2, -1.5), (3, -1.0)]
    vec = [(2, 0.1), (4, 0.2), (1, 0.3)]

    merged = _rrf_merge(fts, vec)
    ids = [cid for cid, _ in merged]

    # IDs 1 and 2 appear in both lists, so they should rank highest
    assert 1 in ids[:2]
    assert 2 in ids[:2]


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_search_fts_mode(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "paper.md"
    md.write_text("Attention mechanisms in neural networks enable selective focus.\n")
    ingest_file(conn, md)

    results = search(conn, "attention", mode="fts")
    assert len(results) >= 1
    assert "attention" in results[0].content.lower()


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_search_vec_mode(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "paper.md"
    md.write_text("Attention mechanisms in neural networks enable selective focus.\n")
    ingest_file(conn, md)

    results = search(conn, "focus models", mode="vec")
    assert len(results) >= 1


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_search_source_type_filter(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "notes.md"
    md.write_text("Some notes about transformers.\n")
    ingest_file(conn, md)

    # Filter by non-existent type
    results = search(conn, "transformers", source_type="pdf", mode="fts")
    assert len(results) == 0

    # Filter by correct type
    results = search(conn, "transformers", source_type="markdown", mode="fts")
    assert len(results) >= 1


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_search_hybrid_uses_keyword_prefilter(tmp_path):
    """Hybrid search with keyword_prefilter=True extracts intent keywords for FTS."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "paper.md"
    md.write_text("Rust error handling in async code uses Result types and the ? operator.\n")
    ingest_file(conn, md)

    # With keyword prefilter, a verbose query should still find the doc
    results = search(
        conn,
        "What are the best practices for Rust error handling in async code?",
        mode="hybrid",
        keyword_prefilter=True,
    )
    assert len(results) >= 1
    assert "rust" in results[0].content.lower()


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_search_keyword_prefilter_stopword_only_query(tmp_path):
    """When keyword_prefilter=True and query is all stopwords, FTS leg is skipped gracefully."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "doc.md"
    md.write_text("Some content about neural networks.\n")
    ingest_file(conn, md)

    # All-stopword query: FTS leg produces nothing, vec leg still works in hybrid
    results = search(
        conn,
        "what is the",
        mode="hybrid",
        keyword_prefilter=True,
    )
    assert results
    assert {r.match_type for r in results} == {"vec"}


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_search_fts_with_keyword_prefilter(tmp_path):
    """FTS-only mode also respects keyword_prefilter."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "doc.md"
    md.write_text("Neural network architectures for image classification tasks.\n")
    ingest_file(conn, md)

    results = search(
        conn,
        "What neural network is best for image classification?",
        mode="fts",
        keyword_prefilter=True,
    )
    assert len(results) >= 1


# --- the query is compiled into valid FTS5 (#319, #427) ---

_IDENTIFIERS = "Compiled with C++ and trained as ResNet-50. Attention is naïve about Gödel."


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(
    "query",
    ["C++", "ResNet-50", "attention?", "what is attention", "naive godel", "AND OR NOT attention", "attention*"],
)
def test_search_fts_finds_a_query_that_is_not_fts5_grammar(tmp_path, query):
    conn = _store_with(tmp_path, _IDENTIFIERS)

    results = search(conn, query, mode="fts")

    assert [r.match_type for r in results] == ["fts"]
    assert "ResNet-50" in results[0].content


@pytest.mark.usefixtures("stub_document_embedder")
def test_search_fts_an_unbalanced_quote_finds_its_document(tmp_path):
    conn = _store_with(tmp_path, "An unbalanced bracket is not a quote.", "Unrelated text about rivers.")

    results = search(conn, '"unbalanced quote', mode="fts")

    assert [r.match_type for r in results] == ["fts"]
    assert "unbalanced" in results[0].content


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("query", ["(", '"', "^", "a*", "col:foo", "NEAR(a b)", "a\x00b", "\x00", "?!.,;"])
def test_search_fts_raises_nothing_for_a_hostile_query(tmp_path, query):
    conn = _store_with(tmp_path, _IDENTIFIERS)

    assert isinstance(search(conn, query, mode="fts"), list)


@pytest.mark.usefixtures("stub_document_embedder")
def test_search_fts_raises_nothing_for_any_bmp_code_point(tmp_path):
    conn = _store_with(tmp_path, _IDENTIFIERS)

    for code in range(0x10000):
        if 0xD800 <= code <= 0xDFFF:  # a lone surrogate cannot be bound as a parameter
            continue
        char = chr(code)
        search(conn, char, mode="fts")
        search(conn, f"a{char}b {char}", mode="fts")


@pytest.mark.usefixtures("stub_document_embedder")
def test_search_fts_ranks_the_rare_term_above_stopword_filler(tmp_path):
    filler = [f"What is the thing number {i}? It is the one that is what it is." for i in range(8)]
    conn = _store_with(tmp_path, *filler, "The attention head weighs tokens.")

    results = search(conn, "what is the attention", mode="fts")

    assert "attention" in results[0].content


@pytest.mark.usefixtures("stub_document_embedder")
def test_search_hybrid_reports_a_lexical_hit_for_an_identifier(tmp_path):
    conn = _store_with(tmp_path, _IDENTIFIERS)

    results = search(conn, "C++", mode="hybrid")

    assert [r.match_type for r in results] == ["hybrid"]


def test_search_hybrid_keeps_the_rare_term_chunk_above_a_stopword_only_chunk(tmp_path, stub_document_embedder):
    # Strictly separated scores: the vectors make the attention chunk the only near neighbour of the query, so no tie
    # order decides the result.
    stub_document_embedder.answer = lambda texts, model=None, expected_dim=None: [
        [1.0 if "attention" in t else 0.0, 0.0 if "attention" in t else 1.0]
        + [0.0] * ((expected_dim or TEST_EMBED_DIM) - 2)
        for t in texts
    ]
    conn = _store_with(tmp_path, "The the the the.", "The attention head weighs tokens.", "Rivers flow to the sea.")

    fts = search(conn, "the attention", mode="fts")
    hybrid = search(conn, "the attention", mode="hybrid")

    assert len(fts) == 3  # OR: a chunk holding only "the" is a lexical hit, ranked below the rare term's
    assert "attention" in fts[0].content
    assert "attention" in hybrid[0].content
    assert hybrid[0].match_type == "hybrid"


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("mode", ["fts", "hybrid"])
def test_search_surfaces_a_missing_fts_index(tmp_path, mode):
    conn = _store_with(tmp_path, _IDENTIFIERS)
    conn.execute("DROP TABLE chunks_fts")

    with pytest.raises(sqlite3.OperationalError, match="chunks_fts"):
        search(conn, "attention", mode=mode)


# --- chunk_strategy filter tests ---


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_search_no_strategy_filter_by_default(tmp_path):
    """Default search (no chunk_strategy) returns all chunks regardless of strategy."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Insert chunks with different strategies
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, chunk_strategy) "
        "VALUES ('mech1', 'mechanical attention mechanism', 'pdf', '/tmp/a.pdf', 0, 'mechanical')"
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, chunk_strategy) "
        "VALUES ('sem1', 'semantic attention mechanism', 'pdf', '/tmp/b.pdf', 0, 'semantic')"
    )
    conn.commit()

    # Default: no strategy filter — both chunks visible (vec leg filters
    # implicitly via active space table, but FTS leg returns all)
    results = search(conn, "attention", mode="fts")
    assert len(results) == 2


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_search_explicit_strategy_filter(tmp_path):
    """chunk_strategy='semantic' returns only semantic chunks."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, chunk_strategy) "
        "VALUES ('mech2', 'mechanical transformer model', 'pdf', '/tmp/a.pdf', 0, 'mechanical')"
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, chunk_strategy) "
        "VALUES ('sem2', 'semantic transformer model', 'pdf', '/tmp/b.pdf', 0, 'semantic')"
    )
    conn.commit()

    results = search(conn, "transformer", mode="fts", chunk_strategy="semantic")
    assert len(results) == 1
    assert results[0].content.startswith("semantic")


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_search_explicit_strategy_filter_both_directions(tmp_path):
    """Explicit chunk_strategy filters in both directions."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, chunk_strategy) "
        "VALUES ('md1', 'markdown deep learning notes', 'markdown', '/tmp/notes.md', 0, 'mechanical')"
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, chunk_strategy) "
        "VALUES ('pdf1', 'semantic deep learning paper', 'pdf', '/tmp/paper.pdf', 0, 'semantic')"
    )
    conn.commit()

    # No filter — both visible
    all_results = search(conn, "deep learning", mode="fts")
    assert len(all_results) == 2

    # Explicit semantic filter
    sem_results = search(conn, "deep learning", mode="fts", chunk_strategy="semantic")
    assert len(sem_results) == 1
    assert sem_results[0].source_type == "pdf"

    # Explicit mechanical filter
    mech_results = search(conn, "deep learning", mode="fts", chunk_strategy="mechanical")
    assert len(mech_results) == 1
    assert mech_results[0].source_type == "markdown"


# --- Input validation (issue #188) ---


@pytest.mark.parametrize(
    "param, value, match",
    [
        ("mode", "invalid", "mode"),
        ("top_k", -1, "top_k"),
        ("top_k", 0, "top_k"),
        ("top_k", 501, "top_k"),
        ("rerank_top_n", 0, "rerank_top_n"),
        ("rerank_top_n", 501, "rerank_top_n"),
        ("source_type", "invalid_type", "source_type"),
        ("chunk_strategy", "invalid_strategy", "chunk_strategy"),
    ],
)
def test_search_input_validation(tmp_path, param, value, match):
    """search() should reject invalid parameter values."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)
    with pytest.raises(ValidationError, match=match):
        search(conn, "test", **{param: value})


def test_search_index_tool_raises_a_tool_error(tmp_path):
    """A refused search is an MCP tool error carrying KB's reason, not a JSON result."""
    from fastmcp.exceptions import ToolError

    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    with (
        patch("knowledge_base.routes.search._get_conn", return_value=conn),
        pytest.raises(ToolError, match="mode must be one of"),
    ):
        search_index("test", mode="invalid")


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("mode", ["fts", "hybrid"])
def test_search_index_reports_a_missing_fts_index_as_a_tool_error(tmp_path, mode):
    from fastmcp.exceptions import ToolError

    conn = _store_with(tmp_path, _IDENTIFIERS)
    conn.execute("DROP TABLE chunks_fts")

    with (
        patch("knowledge_base.routes.search._get_conn", return_value=conn),
        pytest.raises(ToolError, match="the full-text index is unusable") as raised,
    ):
        search_index("attention", mode=mode)

    assert "no such table" not in str(raised.value)


def test_compare_spaces_reports_a_missing_fts_index_as_a_tool_error(tmp_path):
    from fastmcp.exceptions import ToolError

    from knowledge_base.routes.embeddings import compare_spaces_tool

    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    with (
        patch("knowledge_base.routes.embeddings._get_conn", return_value=conn),
        patch(
            "knowledge_base.routes.embeddings.compare_spaces",
            side_effect=sqlite3.OperationalError("no such table: main.chunks_fts"),
        ),
        pytest.raises(ToolError, match="the full-text index is unusable"),
    ):
        compare_spaces_tool("q", "a", "b", mode="fts")


def test_search_index_does_not_explain_another_database_failure(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    with (
        patch("knowledge_base.routes.search._get_conn", return_value=conn),
        patch("knowledge_base.routes.search.search", side_effect=sqlite3.OperationalError("database is locked")),
        pytest.raises(sqlite3.OperationalError, match="locked"),
    ):
        search_index("q")


@pytest.mark.parametrize(("status", "retry"), [(503, True), (429, True), (401, False)])
def test_an_embedder_failure_never_names_the_embedder(tmp_path, status, retry):

    from fastmcp.exceptions import ToolError

    from tests.conftest import embedder_error, names_the_embedder

    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    with (
        patch("knowledge_base.routes.search._get_conn", return_value=conn),
        patch("knowledge_base.routes.search.search", side_effect=embedder_error(status)),
        pytest.raises(ToolError) as raised,
    ):
        search_index("q")

    text = str(raised.value)
    assert f"HTTP {status}" in text
    assert not names_the_embedder(text)
    assert ("retry later" in text) is retry


def test_an_unknown_space_is_refused_with_its_reason(tmp_path):
    from fastmcp.exceptions import ToolError

    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    with (
        patch("knowledge_base.routes.search._get_conn", return_value=conn),
        patch("knowledge_base.search.embed_query", return_value=[0.1] * TEST_EMBED_DIM),
        pytest.raises(ToolError, match="nope"),
    ):
        search_index("q", space_name="nope")


def _chunk(conn, content, source_type="pdf", chunk_strategy="mechanical", source_uri=None) -> int:
    (chunk_id,) = conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, chunk_strategy)"
        " VALUES (?, ?, ?, ?, 0, ?) RETURNING id",
        (content, content, source_type, source_uri or f"/{content}/doc.{source_type}", chunk_strategy),
    ).fetchone()
    conn.commit()
    return chunk_id


_QUERY_VECTOR = [1.0] + [0.0] * (TEST_EMBED_DIM - 1)


def test_vec_search_queries_the_space_it_embedded_for(tmp_path, stub_document_embedder):
    """A promotion between the query embedding and the vec leg must not switch the table the leg reads."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    y = _chunk(conn, "y")
    x = _chunk(conn, "x")
    insert_chunk_vec(conn, y, _QUERY_VECTOR)
    second = create_space(conn, "second", TEST_EMBED_MODEL, TEST_EMBED_DIM)
    insert_chunk_vec(conn, x, _QUERY_VECTOR, table_name=second["table_name"])
    conn.commit()

    def _promote_while_embedding(texts, model=None, expected_dim=None):
        other = get_connection(tmp_path / "test.db")
        other.execute("UPDATE embed_spaces SET status = 'deprecated' WHERE status = 'active'")
        other.execute("UPDATE embed_spaces SET status = 'active' WHERE name = 'second'")
        other.commit()
        other.close()
        return [_QUERY_VECTOR for _ in texts]

    stub_document_embedder.answer = _promote_while_embedding
    assert [r.chunk_id for r in search(conn, "q", mode="vec")] == [y]


# --- The eligible candidate pool (#423, #545, #546) ---
#
# _graded makes BM25 and L2 agree, so the fused order is insertion order in every mode: the oracle of each test below
# is the eligible ids, in order, cut to top_k.


def _graded(
    conn,
    kinds: list[tuple[str, str]],
    *,
    unmatched: Set[int] = frozenset(),
    unvectored: Set[int] = frozenset(),
) -> list[int]:
    """One chunk per ``(source_type, chunk_strategy)``, strongest first, each in its own folder.

    Chunk ``i`` repeats the query term ``n - i`` times (``unmatched``: never) and has the vector ``[1, 0.01 (i + 1)]``
    (``unvectored``: none) against the query vector ``[1, 0]``.
    """
    n = len(kinds)
    ids = []
    for i, (source_type, chunk_strategy) in enumerate(kinds):
        content = f"filler{i}" if i in unmatched else "attention " * (n - i) + f"filler{i}"
        chunk_id = _chunk(conn, content, source_type, chunk_strategy, source_uri=f"/graded/{i}/doc.{source_type}")
        if i not in unvectored:
            insert_chunk_vec(conn, chunk_id, [1.0, 0.01 * (i + 1)] + [0.0] * (TEST_EMBED_DIM - 2))
        ids.append(chunk_id)
    conn.commit()
    return ids


# The decoys outnumber every leg's depth when top_k and rerank_top_n are at most 5, so a leg that filters after its
# LIMIT finds nothing; the mixed tail separates each filter from their conjunction.
DEEP = [("web", "mechanical")] * (SEARCH_OVERFETCH_MULTIPLIER * 5 + 1) + [
    ("pdf", "mechanical"),
    ("web", "semantic"),
    ("pdf", "semantic"),
] * 2
WEAKER_PDF = [("web", "mechanical"), ("pdf", "mechanical")]
MODES = ["fts", "vec", "hybrid"]
FILTERS = {
    "pdf": {"source_type": "pdf"},
    "semantic": {"chunk_strategy": "semantic"},
    "pdf+semantic": {"source_type": "pdf", "chunk_strategy": "semantic"},
    "code": {"source_type": "code"},
}


def _eligible(ids, kinds, filters):
    return [
        cid
        for cid, (source_type, chunk_strategy) in zip(ids, kinds, strict=True)
        if filters.get("source_type", source_type) == source_type
        and filters.get("chunk_strategy", chunk_strategy) == chunk_strategy
    ]


class _Recorder:
    """A reranker that records each call's texts and keeps their order (strictly decreasing scores)."""

    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def __call__(self, query, candidates, **_kwargs):
        self.calls.append(list(candidates))
        return [1.0 - i / (len(candidates) + 1) for i in range(len(candidates))]


def _failing_rerank(query, candidates, **_kwargs):
    raise RuntimeError("reranker down")


@pytest.fixture
def graded_store(tmp_path, stub_document_embedder):
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    stub_document_embedder.answer = lambda texts, model=None, expected_dim=None: [_QUERY_VECTOR for _ in texts]
    return conn


@pytest.mark.parametrize("rerank", [False, True], ids=["plain", "rerank"])
@pytest.mark.parametrize("mode", MODES)
def test_a_filtered_top_1_returns_the_weaker_pdf(graded_store, mode, rerank):
    web, pdf = _graded(graded_store, WEAKER_PDF)
    with patch("knowledge_base.reranker.rerank", _Recorder()):
        assert [r.chunk_id for r in search(graded_store, "attention", top_k=1, mode=mode, rerank=rerank)] == [web]
        results = search(graded_store, "attention", top_k=1, source_type="pdf", mode=mode, rerank=rerank)

    assert [r.chunk_id for r in results] == [pdf]
    assert results[0].match_type == ("reranked" if rerank else mode)


@pytest.mark.parametrize("filter_name", list(FILTERS))
@pytest.mark.parametrize("reranker", ["off", "recorder", "failing"])
@pytest.mark.parametrize("mode", MODES)
def test_a_filtered_search_returns_min_top_k_eligible_in_fused_order(graded_store, mode, reranker, filter_name):
    ids = _graded(graded_store, DEEP)
    filters = FILTERS[filter_name]
    rerank_fn = _failing_rerank if reranker == "failing" else _Recorder()
    with patch("knowledge_base.reranker.rerank", rerank_fn):
        results = search(
            graded_store,
            "attention",
            top_k=3,
            source_type=filters.get("source_type"),
            mode=mode,
            chunk_strategy=filters.get("chunk_strategy"),
            rerank=reranker != "off",
            rerank_top_n=3,
        )

    assert [r.chunk_id for r in results] == _eligible(ids, DEEP, filters)[:3]


@pytest.mark.parametrize("mode", MODES)
def test_min_top_k_eligible_counts_the_chunks_a_running_leg_retrieves(graded_store, mode):
    """A chunk the query does not match is the vec leg's alone; one without a vector, the FTS leg's alone."""
    kinds = DEEP + [("pdf", "mechanical")] * 2
    ids = _graded(graded_store, kinds, unmatched={len(DEEP)}, unvectored={len(DEEP) + 1})
    both = _eligible(ids[: len(DEEP)], DEEP, {"source_type": "pdf"})
    unmatched, unvectored = ids[len(DEEP)], ids[len(DEEP) + 1]

    found = [r.chunk_id for r in search(graded_store, "attention", top_k=10, source_type="pdf", mode=mode)]

    if mode == "fts":
        assert found == [*both, unvectored]
    elif mode == "vec":
        assert found == [*both, unmatched]
    else:  # the two single-leg chunks tie on RRF score
        assert found[: len(both)] == both
        assert set(found[len(both) :]) == {unmatched, unvectored}
        assert len(found) == len(both) + 2


@pytest.mark.parametrize("mode", ["vec", "hybrid"])
def test_min_top_k_eligible_with_a_zero_norm_query_embedding(graded_store, stub_document_embedder, mode):
    """A zero-norm query embedding skips the vec leg, as before; hybrid still answers from the FTS leg."""
    _, pdf = _graded(graded_store, WEAKER_PDF)
    stub_document_embedder.answer = lambda texts, model=None, expected_dim=None: [None for _ in texts]

    found = [r.chunk_id for r in search(graded_store, "attention", top_k=1, source_type="pdf", mode=mode)]

    assert found == ([] if mode == "vec" else [pdf])


# --- the trace a search leaves (#533) ---


@pytest.mark.parametrize(
    ("case", "query", "mode", "fts", "vec"),
    [
        ("both legs", "attention", "hybrid", [0, 2], [0, 1]),
        ("fts mode", "attention", "fts", [0, 2], None),
        ("vec mode", "attention", "vec", None, [0, 1]),
        ("a leg that found nothing", "absentword", "fts", [], None),
        ("a blank query", " ", "hybrid", None, [0, 1]),
        ("an unusable query embedding", "attention", "hybrid", [0, 2], None),
    ],
)
def test_the_trace_tells_what_each_leg_returned(graded_store, stub_document_embedder, case, query, mode, fts, vec):
    """Each leg's chunks, best first; ``None`` for a leg that did not run, never for one that found nothing."""
    ids = _graded(graded_store, [("web", "mechanical")] * 3, unmatched={1}, unvectored={2})
    if case == "an unusable query embedding":
        stub_document_embedder.answer = lambda texts, model=None, expected_dim=None: [None for _ in texts]
    trace = SearchTrace()

    results = search(graded_store, query, mode=mode, trace=trace)

    assert (trace.fts, trace.vec) == tuple(None if leg is None else [ids[i] for i in leg] for leg in (fts, vec))
    assert (trace.space or {}).get("name") == (None if mode == "fts" else "default")
    assert results == search(graded_store, query, mode=mode)  # tracing changes nothing


def test_the_trace_survives_an_embedder_failure(graded_store, stub_document_embedder):
    (chunk,) = _graded(graded_store, [("web", "mechanical")])
    stub_document_embedder.down = 503
    trace = SearchTrace()

    with pytest.raises(httpx.HTTPStatusError):
        search(graded_store, "attention", trace=trace)

    assert (trace.fts, trace.vec) == ([chunk], None)
    assert trace.space is not None and trace.space["model"] == TEST_EMBED_MODEL


def test_search_index_returns_the_weaker_pdf(graded_store):
    """The live tool forwards the filter, so its MCP and HTTP callers get the eligible pool too."""
    _, pdf = _graded(graded_store, WEAKER_PDF)
    with patch("knowledge_base.routes.search._get_conn", return_value=graded_store):
        hits = json.loads(search_index("attention", top_k=1, source_type="pdf", mode="fts"))

    assert [hit["chunk_id"] for hit in hits] == [pdf]


@pytest.mark.parametrize("mode", ["vec", "hybrid"])
def test_the_deepest_vector_leg_stays_under_the_knn_cap(graded_store, mode):
    """sqlite-vec refuses a KNN deeper than 4096 rows; the deepest search must stay under it."""
    _graded(graded_store, WEAKER_PDF)

    assert len(search(graded_store, "attention", top_k=MAX_TOP_K, mode=mode, chunk_strategy="mechanical")) == 2
    with patch("knowledge_base.reranker.rerank", _Recorder()):
        deepest = search(graded_store, "attention", top_k=MAX_TOP_K, mode=mode, rerank=True, rerank_top_n=MAX_TOP_K)
    assert len(deepest) == 2


@pytest.mark.parametrize("filter_name", ["none", "pdf"])
@pytest.mark.parametrize("rerank_top_n", [3, 20])
@pytest.mark.parametrize("top_k", [1, 5])
@pytest.mark.parametrize("mode", MODES)
def test_the_reranker_sees_min_rerank_top_n_eligible_candidates(graded_store, mode, top_k, rerank_top_n, filter_name):
    ids = _graded(graded_store, DEEP)
    filters = {"source_type": "pdf"} if filter_name == "pdf" else {}
    content = {row["id"]: row["content"] for row in graded_store.execute("SELECT id, content FROM chunks")}
    recorder = _Recorder()
    with patch("knowledge_base.reranker.rerank", recorder):
        search(
            graded_store,
            "attention",
            top_k=top_k,
            source_type=filters.get("source_type"),
            mode=mode,
            rerank=True,
            rerank_top_n=rerank_top_n,
        )

    assert recorder.calls == [[content[cid] for cid in _eligible(ids, DEEP, filters)[:rerank_top_n]]]


def test_the_folder_boost_ranks_the_whole_pool(graded_store):
    """A boosted chunk beyond 2 * top_k still wins: 1.15 / 63 at rank 3 beats 1 / 61 at rank 1."""
    ids = _graded(graded_store, [("web", "mechanical")] * 3)
    graded_store.execute(
        "INSERT INTO folder_summaries_vec (embedding, folder_path) VALUES (?, ?)",
        (serialize_f32(_QUERY_VECTOR), "/graded/2"),
    )
    graded_store.commit()

    assert [r.chunk_id for r in search(graded_store, "attention", top_k=1, mode="vec")] == [ids[2]]


@pytest.mark.parametrize("dim", [TEST_EMBED_DIM, 8], ids=["same-dim", "other-dim"])
def test_a_promotion_during_the_query_never_applies_the_new_spaces_folder_boost(
    graded_store, stub_document_embedder, tmp_path, dim
):
    """A promotion swaps the active space and rebuilds folder_summaries_vec in one transaction while the query embeds.

    The boost belongs to the space the query was embedded for: the new space's folder summaries never boost it, and
    at another dimension never fail it.
    """
    ids = _graded(graded_store, [("web", "mechanical")] * 3)
    create_space(graded_store, "second", TEST_EMBED_MODEL, TEST_EMBED_DIM)

    def _promote_while_embedding(texts, model=None, expected_dim=None):
        other = get_connection(tmp_path / "test.db")
        other.execute("UPDATE embed_spaces SET status = 'deprecated' WHERE status = 'active'")
        other.execute("UPDATE embed_spaces SET status = 'active' WHERE name = 'second'")
        other.execute("DROP TABLE folder_summaries_vec")
        other.execute(
            f"CREATE VIRTUAL TABLE folder_summaries_vec USING vec0(embedding float[{dim}], +folder_path TEXT)"
        )
        other.execute(
            "INSERT INTO folder_summaries_vec (embedding, folder_path) VALUES (?, ?)",
            (serialize_f32([1.0] + [0.0] * (dim - 1)), "/graded/2"),
        )
        other.commit()
        other.close()
        return [_QUERY_VECTOR for _ in texts]

    stub_document_embedder.answer = _promote_while_embedding
    assert [r.chunk_id for r in search(graded_store, "attention", top_k=1, mode="vec")] == [ids[0]]


def test_a_chunk_deleted_mid_search_is_replaced_from_the_ranked_tail(graded_store, tmp_path):
    """A re-ingest that deletes a candidate while the query runs costs a hit only if the ranked pool runs out."""
    ids = _graded(graded_store, [("pdf", "mechanical")] * 5)

    def _deleting_rerank(query, candidates, **_kwargs):
        other = get_connection(tmp_path / "test.db")
        delete_chunks_cascade(other, [ids[0]])
        other.commit()
        other.close()
        return [1.0] * len(candidates)

    with patch("knowledge_base.reranker.rerank", _deleting_rerank):
        found = [
            r.chunk_id for r in search(graded_store, "attention", top_k=3, mode="fts", rerank=True, rerank_top_n=1)
        ]

    assert found == ids[1:4]
