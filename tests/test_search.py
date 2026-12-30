"""Tests for hybrid search (embeddings mocked)."""

import json
import sqlite3
from collections.abc import Set
from unittest.mock import patch

import pytest

from knowledge_base.db import get_connection, init_schema, insert_chunk_vec, release_chunks
from knowledge_base.embed_swap import create_space
from knowledge_base.exceptions import KnowledgeBaseError, ValidationError
from knowledge_base.ingest import ingest_file
from knowledge_base.routes.search import search_index
from knowledge_base.search import FUSION_HEAD, MAX_TOP_K, SEARCH_OVERFETCH_MULTIPLIER, SearchTrace, search, _rrf_merge
from tests.conftest import add_chunk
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


@pytest.mark.parametrize("mode", ["fts", "hybrid"])
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_the_keyword_prefilter_leaves_the_filler_words_out(tmp_path, mode):
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    rust = add_chunk(conn, "Rust handles an error by its type.", source_uri="/docs/rust.md")
    filler = add_chunk(conn, "What are the words for that?", source_uri="/docs/filler.md")
    conn.commit()

    def keyword_leg(prefilter: bool) -> set[int]:
        trace = SearchTrace()
        search(conn, "What are the ways for Rust?", mode=mode, keyword_prefilter=prefilter, trace=trace)
        return set(trace.fts or [])

    assert keyword_leg(False) == {rust, filler}
    assert keyword_leg(True) == {rust}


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
    add_chunk(conn, "mechanical attention mechanism", source_uri="/tmp/a.pdf", source_type="pdf")
    add_chunk(
        conn, "semantic attention mechanism", source_uri="/tmp/b.pdf", source_type="pdf", chunk_strategy="semantic"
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

    add_chunk(conn, "mechanical transformer model", source_uri="/tmp/a.pdf", source_type="pdf")
    add_chunk(conn, "semantic transformer model", source_uri="/tmp/b.pdf", source_type="pdf", chunk_strategy="semantic")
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

    add_chunk(conn, "markdown deep learning notes", source_uri="/tmp/notes.md")
    add_chunk(
        conn, "semantic deep learning paper", source_uri="/tmp/paper.pdf", source_type="pdf", chunk_strategy="semantic"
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
def test_an_embedder_failure_never_names_the_embedder(tmp_path, stub_document_embedder, status, retry):

    from fastmcp.exceptions import ToolError

    from tests.conftest import names_the_embedder

    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    stub_document_embedder.down = status
    with (
        patch("knowledge_base.routes.search._get_conn", return_value=conn),
        pytest.raises(ToolError) as raised,
    ):
        search_index("q")

    text = str(raised.value)
    assert f"HTTP {status}" in text
    assert not names_the_embedder(text)
    assert ("retry later" in text) is retry


def test_an_embedder_that_cannot_be_reached_is_worth_a_retry(tmp_path):
    import httpx
    from fastmcp.exceptions import ToolError

    from tests.conftest import names_the_embedder
    from tests.declared_env import TEST_EMBED_URL

    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    unreachable = httpx.ConnectError(f"connection refused by {TEST_EMBED_URL}")
    with (
        patch("knowledge_base.routes.search._get_conn", return_value=conn),
        patch("knowledge_base.search.embed_query", side_effect=unreachable),
        pytest.raises(ToolError, match=r"the embedding service failed \(ConnectError\); retry later") as raised,
    ):
        search_index("q")

    assert not names_the_embedder(str(raised.value))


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
    chunk_id = add_chunk(
        conn,
        content,
        source_uri=source_uri or f"/{content}/doc.{source_type}",
        source_type=source_type,
        chunk_strategy=chunk_strategy,
    )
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
DEEP = [("web", "mechanical")] * (max(SEARCH_OVERFETCH_MULTIPLIER * 5, FUSION_HEAD) + 1) + [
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
def test_a_zero_norm_query_embedding_fails_the_search(graded_store, stub_document_embedder, mode):
    """Never the keyword leg alone, though it has a hit; the trace keeps what that leg found."""
    web, pdf = _graded(graded_store, WEAKER_PDF)
    stub_document_embedder.answer = lambda texts, model=None, expected_dim=None: [None for _ in texts]
    trace = SearchTrace()

    with pytest.raises(KnowledgeBaseError, match="returned no usable vector"):
        search(graded_store, "attention", mode=mode, trace=trace)

    assert (trace.fts, trace.vec) == (None if mode == "vec" else [web, pdf], None)


# --- the trace a search leaves (#533) ---


@pytest.mark.parametrize(
    ("case", "query", "mode", "fts", "vec"),
    [
        ("both legs", "attention", "hybrid", [0, 2], [0, 1]),
        ("fts mode", "attention", "fts", [0, 2], None),
        ("vec mode", "attention", "vec", None, [0, 1]),
        ("a leg that found nothing", "absentword", "fts", [], None),
        ("a blank query", " ", "hybrid", None, [0, 1]),
    ],
)
def test_the_trace_tells_what_each_leg_returned(graded_store, stub_document_embedder, case, query, mode, fts, vec):
    """Each leg's chunks, best first; ``None`` for a leg that did not run, never for one that found nothing."""
    ids = _graded(graded_store, [("web", "mechanical")] * 3, unmatched={1}, unvectored={2})
    trace = SearchTrace()

    search(graded_store, query, mode=mode, trace=trace)

    assert (trace.fts, trace.vec) == tuple(None if leg is None else [ids[i] for i in leg] for leg in (fts, vec))
    assert (trace.space or {}).get("name") == (None if mode == "fts" else "default")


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


def test_a_chunk_deleted_mid_search_is_replaced_from_the_ranked_tail(graded_store, tmp_path):
    """A re-ingest that deletes a candidate while the query runs costs a hit only if the ranked pool runs out."""
    ids = _graded(graded_store, [("pdf", "mechanical")] * 5)

    def _deleting_rerank(query, candidates, **_kwargs):
        other = get_connection(tmp_path / "test.db")
        (uri,) = other.execute("SELECT source_uri FROM passages WHERE id = ?", (ids[0],)).fetchone()
        release_chunks(other, uri, [ids[0]])
        other.commit()
        other.close()
        return [1.0] * len(candidates)

    with patch("knowledge_base.reranker.rerank", _deleting_rerank):
        found = [
            r.chunk_id for r in search(graded_store, "attention", top_k=3, mode="fts", rerank=True, rerank_top_n=1)
        ]

    assert found == ids[1:4]


# ---------------------------------------------------------------------------
# The fusion ranks a fixed head of each leg (#810)
# ---------------------------------------------------------------------------


def _crafted_legs(tmp_path, monkeypatch, count: int):
    """A store of *count* passages, and a way to give each leg its ranking: the legs then return its first ``depth``."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    ids = [add_chunk(conn, f"passage number {i}", source_uri=f"/docs/d{i}.md") for i in range(count)]
    conn.commit()

    def give(fts: list[int], vec: list[int]) -> None:
        monkeypatch.setattr(
            "knowledge_base.search._fts_search", lambda _conn, _query, depth, *_rest: [(c, 0.0) for c in fts[:depth]]
        )
        monkeypatch.setattr(
            "knowledge_base.search._vec_search", lambda _conn, _vector, depth, *_rest: [(c, 0.0) for c in vec[:depth]]
        )

    return conn, ids, give


@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_the_first_results_do_not_depend_on_the_number_asked(tmp_path, monkeypatch):
    """One passage is first in the keyword leg and absent from the vector leg; 25 passages stand in both legs between
    ranks 31 and 55. Asking for 20 results used to bring those 25 in front of it."""
    conn, ids, give = _crafted_legs(tmp_path, monkeypatch, 120)
    lone, only_fts, only_vec, both = ids[0], ids[1:30], ids[30:60], ids[60:85]
    give([lone, *only_fts, *both, *ids[85:100]], [*only_vec, *both, *ids[100:120]])

    first = {asked: [hit.chunk_id for hit in search(conn, "passage", top_k=asked)][:5] for asked in (5, 10, 20, 30)}

    assert first[5] == first[10] == first[20] == first[30]
    assert lone in first[20]


@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_a_request_for_a_few_results_gives_the_first_of_a_longer_one(tmp_path, monkeypatch):
    """Five passages stand in both legs between ranks 16 and 20: three times the 5 asked for would not reach them."""
    conn, ids, give = _crafted_legs(tmp_path, monkeypatch, 60)
    both = ids[:5]
    give([*ids[5:20], *both, *ids[20:30]], [*ids[30:45], *both, *ids[45:55]])

    asked = {top_k: [hit.chunk_id for hit in search(conn, "passage", top_k=top_k)] for top_k in (1, 5, 10, 30)}

    assert asked[5] == both
    assert all(found == asked[30][:top_k] for top_k, found in asked.items())


@pytest.mark.parametrize("mode", ["fts", "vec"])
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_a_search_of_one_leg_fetches_as_before(tmp_path, monkeypatch, mode):
    conn, ids, give = _crafted_legs(tmp_path, monkeypatch, 120)
    give(ids, ids)
    trace = SearchTrace()

    search(conn, "passage", top_k=1, mode=mode, trace=trace)

    assert len((trace.fts if mode == "fts" else trace.vec) or []) == SEARCH_OVERFETCH_MULTIPLIER


@pytest.mark.parametrize("one_leg", [False, True])
@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_a_request_is_filled_when_a_passage_goes_between_the_legs_and_the_fetch(tmp_path, monkeypatch, one_leg):
    conn, ids, give = _crafted_legs(tmp_path, monkeypatch, 120)
    gone = 10**9  # a passage the legs still rank and the store no longer holds
    if one_leg:  # the keyword leg finds nothing
        give([], [gone, *ids[:100]])
    else:
        give([gone, *ids], [gone, *reversed(ids)])

    hits = search(conn, "passage", top_k=100)

    assert len(hits) == 100 and gone not in {hit.chunk_id for hit in hits}
    assert [hit.score for hit in hits] == sorted((hit.score for hit in hits), reverse=True)


@patch("knowledge_base.search.embed_query", _fake_embed_single)
def test_the_reranked_search_is_as_before(tmp_path, monkeypatch):
    """With the reranker on, the candidates it scores are still the first 20 of the fusion over the whole fetch."""
    conn, ids, give = _crafted_legs(tmp_path, monkeypatch, 120)
    fts, vec = [ids[0], *ids[1:30], *ids[60:85], *ids[85:100]], [*ids[30:60], *ids[60:85], *ids[100:120]]
    give(fts, vec)
    scored: list[str] = []

    def stub(_query: str, texts: list[str]) -> list[float]:
        scored.extend(texts)
        return [0.5] * len(texts)

    monkeypatch.setattr("knowledge_base.reranker.rerank", stub)

    search(conn, "passage", top_k=10, rerank=True)

    as_before = [cid for cid, _ in _rrf_merge([(c, 0.0) for c in fts[:60]], [(c, 0.0) for c in vec[:60]])][:20]
    assert scored == [f"passage number {ids.index(cid)}" for cid in as_before]
