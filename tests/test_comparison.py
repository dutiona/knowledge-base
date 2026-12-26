"""Tests for A/B embedding space comparison (#99 Phase 3)."""

from __future__ import annotations

import math
from unittest.mock import patch

import pytest

from knowledge_base import comparison
from knowledge_base.comparison import (
    _spearman_rho,
    batch_compare_spaces,
    compare_spaces,
)
from knowledge_base.db import get_connection, init_schema
from knowledge_base.embed_swap import backfill_space, create_space
from knowledge_base.exceptions import KnowledgeBaseError
from knowledge_base.search import search
from knowledge_base.utils import serialize_f32
from tests.conftest import add_chunk
from tests.declared_env import TEST_EMBED_DIM

DIM = 4


def _fake_embed(texts, model="x", expected_dim=None, **_kw):
    dim = expected_dim or DIM
    return [[0.1] * dim for _ in texts]


def _fake_embed_single(text, model="x", expected_dim=None, **_kw):
    dim = expected_dim or DIM
    return [0.1] * dim


def _setup(tmp_path, dim=DIM):
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('embed_dim', ?)",
        (str(dim),),
    )
    conn.commit()
    return conn


def _add_chunk(conn, content, index=0, strategy="mechanical"):
    chunk_id = add_chunk(
        conn, content, source_uri="/test/paper.pdf", source_type="pdf", chunk_index=index, chunk_strategy=strategy
    )
    conn.commit()
    return chunk_id


# ---------------------------------------------------------------------------
# _spearman_rho unit tests
# ---------------------------------------------------------------------------


def test_spearman_rho_perfect():
    assert _spearman_rho([1, 2, 3], [1, 2, 3]) == 1.0


def test_spearman_rho_inverse():
    assert _spearman_rho([1, 2, 3], [3, 2, 1]) == -1.0


# ---------------------------------------------------------------------------
# compare_spaces tests
# ---------------------------------------------------------------------------


def _mock_provider(fake_fn):
    """Wrap a fake embed function in a mock provider."""
    from unittest.mock import MagicMock

    mock = MagicMock()
    mock.embed.side_effect = lambda texts, model=None, expected_dim=None: fake_fn(
        texts, model=model, expected_dim=expected_dim
    )
    return mock


def _create_and_backfill(conn, name, model="test-model", dim=DIM, strategy="mechanical", every_strategy=False):
    """Create a space and backfill it with fake embeddings."""
    create_space(conn, name, model, dim, chunk_strategy=strategy)
    with patch(
        "knowledge_base.embed_swap.get_provider",
        return_value=_mock_provider(_fake_embed),
    ):
        backfill_space(conn, name, every_strategy=every_strategy)


@patch("knowledge_base.search.embed_query", side_effect=_fake_embed_single)
def test_compare_spaces_identical(mock_es, tmp_path):
    conn = _setup(tmp_path)
    # Add chunks
    for i in range(5):
        _add_chunk(conn, f"chunk content number {i}", index=i)

    _create_and_backfill(conn, "space_a")
    _create_and_backfill(conn, "space_b")

    result = compare_spaces(conn, "test query", "space_a", "space_b", top_k=5, mode="vec")

    assert result["metrics"]["overlap_at_k"] == 1.0
    assert result["metrics"]["jaccard"] == 1.0
    assert result["warnings"] == []


def test_a_comparison_without_a_query_vector_fails(tmp_path, stub_document_embedder):
    """Two spaces must not look alike because both answered with the same keyword hits."""
    conn = _setup(tmp_path)
    _add_chunk(conn, "chunk content", index=0)
    _create_and_backfill(conn, "space_a")
    _create_and_backfill(conn, "space_b")

    stub_document_embedder.answer = lambda texts, model=None, expected_dim=None: [None for _ in texts]

    with pytest.raises(KnowledgeBaseError, match="returned no usable vector"):
        compare_spaces(conn, "chunk", "space_a", "space_b", top_k=5, mode="hybrid")


@patch("knowledge_base.search.embed_query", side_effect=_fake_embed_single)
def test_two_empty_spaces_are_uninformative_not_in_agreement(mock_es, tmp_path):
    conn = _setup(tmp_path)
    create_space(conn, "empty_a", "test-model", DIM)
    create_space(conn, "empty_b", "test-model", DIM)

    result = compare_spaces(conn, "test query", "empty_a", "empty_b", top_k=10, mode="vec")
    assert result["uninformative"] is True
    assert result["metrics"] == {"overlap_count": 0, "overlap_at_k": None, "jaccard": None, "rank_correlation": None}

    batch = batch_compare_spaces(conn, "empty_a", "empty_b", ["one", "two"])
    assert batch["uninformative"] is True
    assert batch["overlap_at_k"]["mean"] is None
    assert batch["jaccard"]["mean"] is None


@patch("knowledge_base.search.embed_query", side_effect=_fake_embed_single)
def test_a_space_without_vectors_leaves_nothing_to_compare(mock_es, tmp_path):
    conn = _setup(tmp_path)
    for i in range(3):
        _add_chunk(conn, f"chunk {i}", index=i)
    _create_and_backfill(conn, "full_space")
    create_space(conn, "empty_space", "test-model", DIM)

    result = compare_spaces(conn, "chunk", "full_space", "empty_space", mode="hybrid")
    assert result["uninformative"] is True
    assert result["coverage"] == {"chunks": 3, "compared": 0, "missing_a": 0, "missing_b": 3}
    assert len(result["warnings"]) == 1


def test_a_keyword_comparison_is_uninformative(tmp_path):
    """Keyword mode reads no embedding, so its two arms are one search."""
    conn = _setup(tmp_path)
    _add_chunk(conn, "attention")
    _create_and_backfill(conn, "one")
    _create_and_backfill(conn, "two")

    result = compare_spaces(conn, "attention", "one", "two", mode="fts")
    assert result["uninformative"] is True
    assert result["metrics"]["overlap_at_k"] is None


@pytest.mark.parametrize(
    ("whole_strategy", "other"),
    [("mechanical", {"strategy": "mechanical"}), ("semantic", {"every_strategy": True})],
)
@patch("knowledge_base.search.embed_query", side_effect=_fake_embed_single)
def test_coverage_reads_what_the_spaces_hold(mock_es, tmp_path, whole_strategy, other):
    """A space built whole records one strategy and holds both (#674), so its recorded one says nothing."""
    conn = _setup(tmp_path)
    _add_chunk(conn, "a note", index=0)
    _add_chunk(conn, "a paper", index=1, strategy="semantic")
    _create_and_backfill(conn, "whole", strategy=whole_strategy, every_strategy=True)
    _create_and_backfill(conn, "other", **other)

    result = compare_spaces(conn, "test query", "whole", "other")
    lacking = 0 if "every_strategy" in other else 1
    assert result["coverage"] == {"chunks": 2, "compared": 2 - lacking, "missing_a": 0, "missing_b": lacking}
    assert len(result["warnings"]) == lacking
    with patch.object(comparison, "_coverage", wraps=comparison._coverage) as coverage:
        batch = batch_compare_spaces(conn, "whole", "other", ["one", "two", "three"])
    assert (batch["coverage"], batch["warnings"]) == (result["coverage"], result["warnings"])
    assert coverage.call_count == 1  # it scans both tables: once per comparison, not per query


# ---------------------------------------------------------------------------
# Only the embeddings may tell two spaces apart (#679)
# ---------------------------------------------------------------------------

QUESTION = "the question"


class Geometry:
    """A store whose spaces place each chunk at a chosen angle from the question: the smaller, the closer."""

    def __init__(self, conn, embedder, monkeypatch):
        self.conn = conn
        self.declare = lambda model: monkeypatch.setenv("KNOWLEDGE_BASE_EMBED_MODEL", model)
        self.angles: dict[str, dict[str, float]] = {}
        self.ids: dict[str, int] = {}
        embedder.answer = lambda texts, model=None, expected_dim=None: [self._vector(model, t) for t in texts]

    def _vector(self, model, text):
        angle = 0.0 if text.endswith(QUESTION) else self.angles[model][text]
        return [math.cos(angle), math.sin(angle)] + [0.0] * (TEST_EMBED_DIM - 2)

    def chunk(self, text):
        self.ids[text] = add_chunk(self.conn, text, source_uri=f"/{text}/file.md", source_type="markdown")
        self.conn.commit()

    def space(self, name, angles):
        """Create *name* and embed the chunks of *angles* in it, in that order."""
        self.angles[name] = angles
        create_space(self.conn, name, name, TEST_EMBED_DIM)
        for text in angles:
            if text not in self.ids:
                self.chunk(text)
            self.conn.execute(
                f"INSERT INTO [chunks_vec_{name}] (rowid, embedding, chunk_id) VALUES (?, ?, ?)",  # noqa: S608  # test-local name
                (self.ids[text], serialize_f32(self._vector(name, text)), self.ids[text]),
            )
        self.conn.commit()

    def activate(self, name, boosted):
        """Make *name* the active space, with a folder summary that boosts the chunk *boosted* in every search."""
        self.declare(name)
        self.conn.execute("UPDATE embed_spaces SET status = 'deprecated' WHERE status = 'active'")
        self.conn.execute("UPDATE embed_spaces SET status = 'active' WHERE name = ?", (name,))
        self.conn.execute(
            "INSERT INTO folder_summaries_vec (embedding, folder_path) VALUES (?, ?)",
            (serialize_f32(self._vector(name, QUESTION)), f"/{boosted}"),
        )
        self.conn.commit()
        assert self.found(search(self.conn, QUESTION, top_k=1, mode="vec", space_name=name))[0] == boosted

    def found(self, hits):
        texts = {chunk_id: text for text, chunk_id in self.ids.items()}
        return [texts[h["chunk_id"] if isinstance(h, dict) else h.chunk_id] for h in hits]


@pytest.fixture
def geometry(kb_conn, stub_document_embedder, monkeypatch):
    return Geometry(kb_conn, stub_document_embedder, monkeypatch)


@pytest.mark.parametrize("active", ["one", "two"])
@pytest.mark.parametrize("mode", ["vec", "hybrid"])
def test_identical_rankings_agree_whichever_space_is_active(geometry, active, mode):
    ranking = {"first": 0.1, "second": 0.2, "third": 0.3}
    geometry.space("one", ranking)
    geometry.space("two", ranking)
    geometry.activate(active, boosted="second")

    for top_k in (1, 3):
        result = compare_spaces(geometry.conn, QUESTION, "one", "two", top_k=top_k, mode=mode)
        assert result["metrics"]["overlap_at_k"] == 1.0
        for arm in ("space_a", "space_b"):
            assert geometry.found(result[arm]["results"]) == list(ranking)[:top_k]


def test_a_chunk_one_space_lacks_is_left_out_of_both_arms(geometry):
    geometry.chunk("in neither")
    ranking = {"first": 0.1, "second": 0.2, "third": 0.3}
    geometry.space("whole", ranking)
    geometry.space("partial", {text: angle for text, angle in ranking.items() if text != "first"})

    result = compare_spaces(geometry.conn, QUESTION, "whole", "partial", top_k=1)
    assert geometry.found(result["space_a"]["results"]) == geometry.found(result["space_b"]["results"]) == ["second"]
    assert result["metrics"]["overlap_at_k"] == 1.0
    assert result["coverage"] == {"chunks": 4, "compared": 2, "missing_a": 1, "missing_b": 2}
    (warning,) = result["warnings"]
    assert "'whole' has no vector for 1 " in warning
    assert "'partial' for 2" in warning


def test_two_spaces_that_lack_as_many_but_other_chunks_are_warned_about(geometry):
    geometry.space("one", {"first": 0.1, "second": 0.2})
    geometry.space("two", {"second": 0.2, "third": 0.3})

    result = compare_spaces(geometry.conn, QUESTION, "one", "two")
    assert result["coverage"] == {"chunks": 3, "compared": 1, "missing_a": 1, "missing_b": 1}
    assert len(result["warnings"]) == 1


def _rank_of_the_answer(geometry, arm):
    return geometry.found(arm["results"]).index("the answer") + 1


@pytest.mark.parametrize("active", ["better", "worse"])
def test_a_better_space_wins_whichever_is_active_or_named_first(geometry, active):
    """The better space puts the answer second and the worse one third; a boost of either would hide or flip that."""
    geometry.space("better", {"decoy": 0.1, "the answer": 0.2, "other": 0.3, "last": 0.4})
    geometry.space("worse", {"other": 0.1, "decoy": 0.2, "the answer": 0.3, "last": 0.4})
    geometry.activate(active, boosted="the answer")

    for space_a, space_b in (("better", "worse"), ("worse", "better")):
        result = compare_spaces(geometry.conn, QUESTION, space_a, space_b)
        ranks = {result[arm]["name"]: _rank_of_the_answer(geometry, result[arm]) for arm in ("space_a", "space_b")}
        assert ranks == {"better": 2, "worse": 3}
        assert result["uninformative"] is False


def test_a_tie_stays_a_tie_whatever_order_the_chunks_were_stored_in(geometry):
    """sqlite-vec returns chunks at one distance in storage order, which a backfill does not reproduce."""
    ranking = {"nearest": 0.1, **{f"tied {i}": 0.2 for i in range(5)}, "the answer": 0.2, "last": 0.3}
    geometry.space("one", ranking)
    geometry.space("two", dict(reversed(ranking.items())))
    geometry.activate("one", boosted="the answer")

    for top_k in (3, 8):
        result = compare_spaces(geometry.conn, QUESTION, "one", "two", top_k=top_k)
        assert result["space_a"]["results"] == result["space_b"]["results"]
        assert result["metrics"]["overlap_at_k"] == 1.0
    assert result["metrics"]["rank_correlation"] == 1.0


def test_compare_spaces_invalid_name(tmp_path):
    conn = _setup(tmp_path)

    with pytest.raises(ValueError, match="not found"):
        compare_spaces(conn, "test query", "nonexistent_a", "nonexistent_b")


@patch("knowledge_base.search.embed_query", side_effect=_fake_embed_single)
def test_batch_compare_spaces(mock_es, tmp_path):
    conn = _setup(tmp_path)
    for i in range(5):
        _add_chunk(conn, f"batch chunk {i}", index=i)

    _create_and_backfill(conn, "batch_a")
    _create_and_backfill(conn, "batch_b")

    queries = ["query one", "query two", "query three"]
    result = batch_compare_spaces(conn, "batch_a", "batch_b", queries, top_k=5, mode="vec")

    assert result["queries_analyzed"] == 3
    assert result["space_a"] == "batch_a"
    assert result["space_b"] == "batch_b"
    assert result["overlap_at_k"]["mean"] is not None
    assert result["jaccard"]["mean"] is not None
    assert isinstance(result["warnings"], list)
