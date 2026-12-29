"""Tests for conclusion recording, retrieval, supersession, and chains."""

import contextlib
import sqlite3

import pytest

from knowledge_base.db import get_connection, init_schema
from knowledge_base.exceptions import NotFoundError, ValidationError
from knowledge_base.ingest import ingest_file, reingest_file
from knowledge_base.conclusions import (
    get_conclusion_chain,
    get_conclusions,
    record_conclusion,
    supersede_conclusion,
)


def _setup(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)
    return conn


# --- record_conclusion ---


def test_record_conclusion_basic(tmp_path):
    conn = _setup(tmp_path)
    result = record_conclusion(conn, "Transformers outperform RNNs on translation tasks", 0.9)
    assert "conclusion_id" in result

    conclusions = get_conclusions(conn)
    assert len(conclusions) == 1
    assert conclusions[0]["claim"] == "Transformers outperform RNNs on translation tasks"
    assert conclusions[0]["confidence"] == 0.9


@pytest.mark.usefixtures("stub_document_embedder")
def test_record_conclusion_with_evidence(tmp_path):
    conn = _setup(tmp_path)
    md = tmp_path / "evidence.md"
    md.write_text("BLEU score improved from 28.4 to 41.0 with transformers.\n")
    ingest_file(conn, md)
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    result = record_conclusion(conn, "Transformers improve BLEU", 0.95, [chunk_id], "Comparing Table 2 results")
    assert "conclusion_id" in result

    conclusions = get_conclusions(conn)
    assert conclusions[0]["source_chunk_ids"] == [chunk_id]
    assert len(conclusions[0]["source_chunks"]) == 1
    assert "BLEU" in conclusions[0]["source_chunks"][0]["content"]
    assert conclusions[0]["session_context"] == "Comparing Table 2 results"


def test_record_conclusion_invalid_chunk_ids(tmp_path):
    conn = _setup(tmp_path)
    with pytest.raises(NotFoundError, match="999"):
        record_conclusion(conn, "Bad claim", source_chunk_ids=[999, 1000])


# --- get_conclusions ---


def test_get_conclusions_keyword_filter(tmp_path):
    conn = _setup(tmp_path)
    record_conclusion(conn, "Attention improves accuracy")
    record_conclusion(conn, "Dropout prevents overfitting")

    results = get_conclusions(conn, keyword="Attention")
    assert len(results) == 1
    assert "Attention" in results[0]["claim"]


def test_get_conclusions_keyword_escapes_like_wildcards(tmp_path):
    """LIKE wildcards % and _ in keyword must be treated as literals."""
    conn = _setup(tmp_path)
    record_conclusion(conn, "Achieves 100% recall on MNIST")
    record_conclusion(conn, "Totally unrelated finding")

    results = get_conclusions(conn, keyword="100%")
    assert len(results) == 1
    assert "100%" in results[0]["claim"]

    record_conclusion(conn, "Method A_B outperforms baseline")
    record_conclusion(conn, "Method AXB outperforms baseline")
    results = get_conclusions(conn, keyword="A_B")
    assert len(results) == 1
    assert "A_B" in results[0]["claim"]


def test_get_conclusions_confidence_filter(tmp_path):
    conn = _setup(tmp_path)
    record_conclusion(conn, "High confidence claim", 0.9)
    record_conclusion(conn, "Low confidence claim", 0.3)

    results = get_conclusions(conn, min_confidence=0.5)
    assert len(results) == 1
    assert results[0]["claim"] == "High confidence claim"


# --- supersede_conclusion ---


def test_supersede_conclusion(tmp_path):
    conn = _setup(tmp_path)
    r1 = record_conclusion(conn, "Initial finding", 0.7)
    old_id = r1["conclusion_id"]

    r2 = supersede_conclusion(conn, old_id, "Revised finding with more data", 0.9)
    assert r2["old_conclusion_id"] == old_id
    assert "new_conclusion_id" in r2

    # Old conclusion should be filtered by default
    active = get_conclusions(conn)
    assert len(active) == 1
    assert active[0]["claim"] == "Revised finding with more data"

    # Include superseded
    all_conclusions = get_conclusions(conn, include_superseded=True)
    assert len(all_conclusions) == 2


def test_supersede_already_superseded(tmp_path):
    conn = _setup(tmp_path)
    r1 = record_conclusion(conn, "Original", 0.5)
    supersede_conclusion(conn, r1["conclusion_id"], "Updated", 0.8)
    with pytest.raises(ValidationError, match="already superseded"):
        supersede_conclusion(conn, r1["conclusion_id"], "Double supersede attempt")


def test_conclusion_confidence_range(tmp_path):
    conn = _setup(tmp_path)
    with pytest.raises(ValidationError, match="confidence"):
        record_conclusion(conn, "Too confident", confidence=1.5)

    with pytest.raises(ValidationError, match="confidence"):
        record_conclusion(conn, "Negative", confidence=-0.1)


def test_supersede_nonexistent(tmp_path):
    conn = _setup(tmp_path)
    with pytest.raises(NotFoundError, match="999"):
        supersede_conclusion(conn, 999, "New claim")


def test_supersede_rolls_back_on_failure(tmp_path):
    """If the UPDATE step fails, the INSERT from record_conclusion is rolled back."""
    conn = _setup(tmp_path)
    r1 = record_conclusion(conn, "Original finding", 0.8)
    old_id = r1["conclusion_id"]

    class _FailingUpdate:
        """Proxy that raises on the superseded_by UPDATE."""

        def __init__(self, real_conn):
            self._conn = real_conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        def execute(self, sql, params=()):
            if "UPDATE conclusions SET superseded_by" in sql:
                raise sqlite3.OperationalError("simulated failure")
            return self._conn.execute(sql, params)

    proxy = _FailingUpdate(conn)
    with contextlib.suppress(sqlite3.OperationalError):
        supersede_conclusion(proxy, old_id, "Should be rolled back", 0.9)  # type: ignore[reportArgumentType]  # mock

    # The new conclusion must NOT have been persisted
    all_rows = conn.execute("SELECT * FROM conclusions").fetchall()
    assert len(all_rows) == 1
    assert all_rows[0]["claim"] == "Original finding"
    assert all_rows[0]["superseded_by"] is None


def test_supersede_rolls_back_on_validation_error(tmp_path):
    """If record_conclusion raises, no partial INSERT is left behind."""
    conn = _setup(tmp_path)
    r1 = record_conclusion(conn, "Original finding", 0.8)
    old_id = r1["conclusion_id"]

    with pytest.raises(NotFoundError):
        supersede_conclusion(conn, old_id, "Bad supersede", source_chunk_ids=[999])

    # Original must remain untouched, no orphan rows
    all_rows = conn.execute("SELECT * FROM conclusions").fetchall()
    assert len(all_rows) == 1
    assert all_rows[0]["superseded_by"] is None


# --- get_conclusion_chain ---


def test_conclusion_chain(tmp_path):
    conn = _setup(tmp_path)
    r1 = record_conclusion(conn, "V1: initial observation", 0.5)
    r2 = supersede_conclusion(conn, r1["conclusion_id"], "V2: refined with more data", 0.7)
    r3 = supersede_conclusion(conn, r2["new_conclusion_id"], "V3: confirmed by replication", 0.95)

    chain = get_conclusion_chain(conn, r1["conclusion_id"])
    assert len(chain) == 3
    assert chain[0]["claim"].startswith("V1")
    assert chain[1]["claim"].startswith("V2")
    assert chain[2]["claim"].startswith("V3")

    # Same chain regardless of which ID we start from
    chain_from_middle = get_conclusion_chain(conn, r2["new_conclusion_id"])
    assert len(chain_from_middle) == 3

    chain_from_end = get_conclusion_chain(conn, r3["new_conclusion_id"])
    assert len(chain_from_end) == 3


def test_conclusion_chain_single(tmp_path):
    conn = _setup(tmp_path)
    r = record_conclusion(conn, "Standalone conclusion")
    chain = get_conclusion_chain(conn, r["conclusion_id"])
    assert len(chain) == 1
    assert chain[0]["claim"] == "Standalone conclusion"


# --- supersession outlives the evidence (#678) ---


def _chain(conn, tmp_path, sources):
    """One conclusion per source name, each superseding the one before; returns their ids, oldest first."""
    ids: list[int] = []
    for name in sources:
        md = tmp_path / f"{name}.md"
        if not md.exists():
            md.write_text(f"Evidence from {name}.\n")
            ingest_file(conn, md)
        chunk = conn.execute("SELECT id FROM passages WHERE source_uri = ?", (md.resolve().as_posix(),)).fetchone()[
            "id"
        ]
        claim = f"claim {len(ids)}"
        if ids:
            ids.append(supersede_conclusion(conn, ids[-1], claim, 0.9, [chunk])["new_conclusion_id"])
        else:
            ids.append(record_conclusion(conn, claim, 0.9, [chunk])["conclusion_id"])
    return ids


def _rewrite(conn, source):
    """Re-ingest *source* with other words, so every passage it held goes."""
    source.write_text(f"Nothing left of {source.name}.\n")
    reingest_file(conn, source)


def _current(conn):
    return [c["id"] for c in get_conclusions(conn)]


def _withdrawn(conn):
    """Every stored conclusion, and whether its evidence is withdrawn."""
    return {c["id"]: c["withdrawn"] for c in get_conclusions(conn, include_superseded=True)}


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_middle_conclusion_losing_its_evidence_keeps_its_predecessor_superseded(tmp_path):
    conn = _setup(tmp_path)
    a, b, c = _chain(conn, tmp_path, ["a", "b", "c"])

    _rewrite(conn, tmp_path / "b.md")

    assert _current(conn) == [c]
    assert _withdrawn(conn) == {a: False, b: True, c: False}
    chain = get_conclusion_chain(conn, a)
    assert [(e["id"], e["superseded_by"], e["withdrawn"]) for e in chain] == [
        (a, b, False),
        (b, c, True),
        (c, None, False),
    ]


@pytest.mark.usefixtures("stub_document_embedder")
def test_the_latest_conclusion_losing_its_evidence_leaves_no_current_one(tmp_path):
    """The withdrawn claim is hidden and its predecessor stays superseded, until a new claim supersedes it."""
    conn = _setup(tmp_path)
    a, b, c = _chain(conn, tmp_path, ["a", "b", "c"])

    _rewrite(conn, tmp_path / "c.md")

    assert _current(conn) == []
    assert _withdrawn(conn) == {a: False, b: False, c: True}

    d = supersede_conclusion(conn, c, "claim on new evidence")["new_conclusion_id"]
    assert _current(conn) == [d]


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_withdrawn_conclusion_goes_once_nothing_it_replaced_is_left(tmp_path):
    """B is withdrawn first; when A goes, neither B nor C, withdrawn with A, keeps anything superseded (#160).

    A claim recorded without evidence has none to lose, and stays.
    """
    conn = _setup(tmp_path)
    opinion = record_conclusion(conn, "An opinion")["conclusion_id"]
    a, b, c = _chain(conn, tmp_path, ["shared", "b", "shared"])

    _rewrite(conn, tmp_path / "b.md")
    assert _withdrawn(conn) == {opinion: False, a: False, b: True, c: False}

    _rewrite(conn, tmp_path / "shared.md")
    assert _withdrawn(conn) == {opinion: False}


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_conclusion_keeps_its_evidence_when_an_ingest_changes_the_text(tmp_path):
    """The old passages become history, which `ingest` keeps and a conclusion can still quote."""
    conn = _setup(tmp_path)
    source = tmp_path / "a.md"
    source.write_text("The first reading of the paper.\n")
    ingest_file(conn, source)
    (chunk,) = [r["id"] for r in conn.execute("SELECT id FROM chunks")]
    conclusion = record_conclusion(conn, "A claim", 0.9, [chunk])["conclusion_id"]

    source.write_text("A better reading of the paper.\n")
    assert ingest_file(conn, source)["chunks_superseded"] == 1

    (entry,) = get_conclusions(conn)
    assert (entry["id"], entry["withdrawn"]) == (conclusion, False)
    assert [(c["id"], c["content"].strip()) for c in entry["source_chunks"]] == [
        (chunk, "The first reading of the paper.")
    ]
