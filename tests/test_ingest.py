"""Tests for ingest pipeline (embeddings mocked)."""

import contextlib
import hashlib
import json
import re
import shutil
import socket
import sqlite3
import subprocess
from importlib.metadata import version
from pathlib import Path
from unittest.mock import patch, MagicMock

from knowledge_base.chunking import chunk_python_ast as _chunk_python_ast
from knowledge_base.chunking import chunk_text as _chunk_text
from knowledge_base.db import _cleanup_conclusion_refs, get_connection, init_schema
from knowledge_base.ingest import (
    _damage,
    ingest_directory,
    ingest_file,
    ingest_text,
    less_than_stored,
    pdf_image_dir,
    reingest_file,
)
from knowledge_base.utils import is_private_ip
from knowledge_base.web import (
    _extract_html_images,
    _extract_web_figures,
    _get_browser_config,
    _parse_image_candidates,
    _parse_srcset,
    _render_with_browser,
    _validate_image_url,
    configure_browser,
    ingest_url,
)
from knowledge_base.papers import (
    register_paper,
    get_paper,
    add_relationship,
    get_relationships,
)
from knowledge_base.conclusions import (
    record_conclusion,
    get_conclusions,
    supersede_conclusion,
)
from knowledge_base.exceptions import NotFoundError, NotTextError, ValidationError
from knowledge_base.extraction import record_method, record_dataset, record_metric
from tests.conftest import add_chunk
from tests.declared_env import TEST_EMBED_DIM
import httpx
import pytest

# Every host name the tests below fetch from: answered with a documentation address the SSRF floor accepts.
_PUBLIC_HOSTS = (
    "example.com",
    "other.com",
    "page.example.test",
    "img.example.test",
    "vision.example.test",
)


@pytest.fixture(autouse=True)
def _public_names(fake_dns, public_net):
    for host in _PUBLIC_HOSTS:
        fake_dns[host] = ["203.0.113.10"]


def _respond(status=200, **kwargs):
    """A handler answering every request with a fresh ``httpx.Response``."""
    return lambda request: httpx.Response(status, **kwargs)


def _by_path(routes):
    """A handler answering by request path; ``routes`` maps a path to a handler."""
    return lambda request: routes.get(request.url.path, _respond(404))(request)


def _fake_embed_odd_none(texts, model="bge-m3", expected_dim=None, **_kwargs):
    """Like _fake_embed but returns None at odd indices — mimics embed() yielding
    None for zero-norm vectors, so some chunks get NO vec row. Used to prove the
    batched chunk_count bump counts VEC INSERTS (n_inserted), not chunk iterations.
    """
    dim = expected_dim if expected_dim is not None else TEST_EMBED_DIM
    return [None if i % 2 == 1 else [0.1] * dim for i in range(len(texts))]


def test_chunk_text_basic():
    text = "a" * 2000
    chunks = _chunk_text(text, size=1000, overlap=200)
    # 0-1000, 800-1800, 1600-2000 = 3 chunks with 200 overlap
    assert len(chunks) == 3
    assert len(chunks[0]) == 1000


def test_chunk_text_short():
    chunks = _chunk_text("short text", size=1000)
    assert len(chunks) == 1
    assert chunks[0] == "short text"


def test_chunk_text_empty():
    assert _chunk_text("") == []
    assert _chunk_text("   ") == []


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_markdown_file(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md_file = tmp_path / "test.md"
    md_file.write_text("# Test\n\nSome content about transformers and attention mechanisms.\n")

    result = ingest_file(conn, md_file)
    assert result["chunks_added"] >= 1
    assert result["chunks_skipped"] == 0

    # Verify FTS works on ingested content
    rows = conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'transformers'").fetchall()
    assert len(rows) >= 1


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_file_result_uses_forward_slashes(tmp_path):
    """ingest_file return dict 'file' key must use forward slashes (#158)."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md_file = tmp_path / "test.md"
    md_file.write_text("Content.\n")
    result = ingest_file(conn, md_file)

    assert "\\" not in result["file"], f"Backslash in result: {result['file']}"
    assert result["file"] == md_file.as_posix()


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_dedup(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md_file = tmp_path / "test.md"
    md_file.write_text("Duplicate content test paragraph.\n")

    r1 = ingest_file(conn, md_file)
    r2 = ingest_file(conn, md_file)

    assert r1["chunks_added"] == 1
    assert r2["chunks_added"] == 0
    assert r2["chunks_skipped"] == 1


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_multichunk_doc_chunk_count_matches_per_row(tmp_path):
    """#392: batched chunk_count bump must equal the per-row result.

    Ingesting an N-chunk document fires ONE db.bump_chunk_count(delta=N) instead
    of N per-row UPDATEs. The resulting embed_spaces.chunk_count for the active
    space must equal N — byte-identical to what N per-row ``chunk_count + 1`` bumps
    would have produced.
    """
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    start = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]

    # ~5000 chars of fixed-size text -> several mechanical chunks (size 1000).
    md_file = tmp_path / "big.md"
    md_file.write_text(" ".join(f"paragraph{i} about transformers and attention" for i in range(400)) + "\n")
    result = ingest_file(conn, md_file)
    added = result["chunks_added"]
    assert added > 1, "fixture must produce multiple chunks to exercise the batched bump"

    # Active-space chunk_count advanced by exactly the number of embedded chunks.
    active = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]
    assert active == start + added

    # Cross-check the registry counter against the actual vec-table row count: the
    # batched bump did not over- or under-count relative to real embeddings.
    vec_rows = conn.execute("SELECT COUNT(*) AS n FROM chunks_vec").fetchone()["n"]
    assert active == vec_rows


def test_ingest_partial_none_embeddings_chunk_count_counts_vec_inserts(tmp_path, stub_document_embedder):
    """#392: the batched bump must count VEC INSERTS, not chunk iterations.

    With some embeddings None (zero-norm), those chunk rows are still recorded
    but get NO vec row. chunk_count must advance by the number of embedded chunks
    (== vec-table rows), strictly fewer than chunks_added. This pins n_inserted to
    actual inserts; a regression to bump_chunk_count(vec_table, len(chunks)) would
    make chunk_count == start + added != start + vec_rows and fail here.
    """
    stub_document_embedder.answer = _fake_embed_odd_none
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    start = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]

    md_file = tmp_path / "big.md"
    md_file.write_text(" ".join(f"paragraph{i} about transformers and attention" for i in range(400)) + "\n")
    result = ingest_file(conn, md_file)
    added = result["chunks_added"]
    assert added > 1, "fixture must produce multiple chunks"

    active = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]
    vec_rows = conn.execute("SELECT COUNT(*) AS n FROM chunks_vec").fetchone()["n"]

    # The odd-index None embeddings skipped at least one vec insert...
    assert vec_rows < added, "the None-embedding path must be exercised (fewer vec rows than chunks)"
    # ...and chunk_count tracks vec inserts exactly, NOT the chunk-iteration count.
    assert active == start + vec_rows


# --- reingest_file ---


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_updates_paper_paths_hash(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "paper.md"
    md.write_text("Original content.\n")
    ingest_file(conn, md)
    source_uri = str(md.resolve())

    register_paper(conn, "Test", source_uri=source_uri)

    old_hash = conn.execute("SELECT content_hash FROM paper_paths WHERE path = ?", (source_uri,)).fetchone()[
        "content_hash"
    ]

    md.write_text("Updated content.\n")
    reingest_file(conn, md)

    new_hash = conn.execute("SELECT content_hash FROM paper_paths WHERE path = ?", (source_uri,)).fetchone()[
        "content_hash"
    ]

    assert new_hash != old_hash
    assert new_hash is not None


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_replaces_chunks(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "doc.md"
    md.write_text("Original content about neural networks.\n")
    ingest_file(conn, md)

    old_ids = [r["id"] for r in conn.execute("SELECT id FROM chunks").fetchall()]
    assert len(old_ids) >= 1

    # Modify file and reingest
    md.write_text("Updated content about reinforcement learning.\n")
    result = reingest_file(conn, md)

    assert result["chunks_deleted"] == len(old_ids)
    assert result["chunks_added"] >= 1

    # Old content gone from chunks table
    remaining = conn.execute(
        "SELECT id FROM chunks WHERE id IN ({})".format(",".join("?" * len(old_ids))),  # noqa: S608  # placeholders are only '?' marks; values bound via params
        old_ids,
    ).fetchall()
    assert len(remaining) == 0

    # New content present
    rows = conn.execute("SELECT content FROM chunks").fetchall()
    assert any("reinforcement" in r["content"] for r in rows)


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_updates_fts(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "doc.md"
    md.write_text("Attention mechanisms in transformers.\n")
    ingest_file(conn, md)

    md.write_text("Convolutional neural networks for vision.\n")
    reingest_file(conn, md)

    # Old term should not match
    old_matches = conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'transformers'").fetchall()
    assert len(old_matches) == 0

    # New term should match
    new_matches = conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'convolutional'").fetchall()
    assert len(new_matches) >= 1


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_cleans_vec_table(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "doc.md"
    md.write_text("Vector embedding test content.\n")
    ingest_file(conn, md)

    old_vec_count = conn.execute("SELECT COUNT(*) as c FROM chunks_vec").fetchone()["c"]
    assert old_vec_count >= 1

    md.write_text("Replaced vector content.\n")
    reingest_file(conn, md)

    new_vec_count = conn.execute("SELECT COUNT(*) as c FROM chunks_vec").fetchone()["c"]
    # Should have same number (1 chunk replaced by 1 chunk), not doubled
    assert new_vec_count == old_vec_count


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_relinks_paper_abstract_chunk(tmp_path):
    """After reingest, abstract_chunk_id should point to the new first chunk."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "paper.md"
    md.write_text("Abstract of the paper about transformers.\n")
    ingest_file(conn, md)

    paper = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))
    old_chunk_id = paper["abstract_chunk_id"]
    assert old_chunk_id is not None

    md.write_text("Completely rewritten paper.\n")
    reingest_file(conn, md)

    # Paper should still exist with abstract_chunk_id pointing to the NEW first chunk
    papers = get_paper(conn, paper_id=paper["paper_id"])
    assert len(papers) == 1
    new_chunk_id = papers[0]["abstract_chunk_id"]
    assert new_chunk_id is not None, "abstract_chunk_id should not be None after reingest"
    assert new_chunk_id != old_chunk_id, "Should point to new chunk, not old one"

    # Verify the new chunk actually exists and belongs to the same source_uri
    chunk = conn.execute("SELECT * FROM passages WHERE id = ?", (new_chunk_id,)).fetchone()
    assert chunk is not None
    assert chunk["source_uri"] == str(md.resolve())
    assert chunk["chunk_index"] == 0


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_relinks_multiple_papers_same_source(tmp_path):
    """Multiple papers linked to same source should all get relinked."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "paper.md"
    md.write_text("Shared abstract content.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Paper A", source_uri=str(md.resolve()))
    p2 = register_paper(conn, "Paper B", source_uri=str(md.resolve()))
    assert p1["abstract_chunk_id"] is not None
    assert p2["abstract_chunk_id"] is not None

    md.write_text("Updated shared content.\n")
    reingest_file(conn, md)

    papers_a = get_paper(conn, paper_id=p1["paper_id"])
    papers_b = get_paper(conn, paper_id=p2["paper_id"])
    assert papers_a[0]["abstract_chunk_id"] is not None
    assert papers_b[0]["abstract_chunk_id"] is not None

    # Both should point to the same new first chunk
    assert papers_a[0]["abstract_chunk_id"] == papers_b[0]["abstract_chunk_id"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_does_not_relink_unrelated_papers(tmp_path):
    """Papers linked to a different source should not be affected."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md_a = tmp_path / "a.md"
    md_a.write_text("Content A.\n")
    ingest_file(conn, md_a)

    md_b = tmp_path / "b.md"
    md_b.write_text("Content B.\n")
    ingest_file(conn, md_b)

    register_paper(conn, "Paper A", source_uri=str(md_a.resolve()))
    paper_b = register_paper(conn, "Paper B", source_uri=str(md_b.resolve()))
    old_b_chunk = paper_b["abstract_chunk_id"]

    # Reingest only file A
    md_a.write_text("Updated A.\n")
    reingest_file(conn, md_a)

    # Paper B should be untouched
    papers_b = get_paper(conn, paper_id=paper_b["paper_id"])
    assert papers_b[0]["abstract_chunk_id"] == old_b_chunk


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_nullifies_relationship_evidence(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "evidence.md"
    md.write_text("Paper A extends Paper B by adding attention.\n")
    ingest_file(conn, md)
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    p1 = register_paper(conn, "Paper A")["paper_id"]
    p2 = register_paper(conn, "Paper B")["paper_id"]
    add_relationship(conn, p1, p2, "extends", evidence_chunk_id=chunk_id)

    md.write_text("New evidence content.\n")
    reingest_file(conn, md)

    rels = get_relationships(conn, p1)
    assert len(rels) == 1
    assert rels[0]["evidence_chunk_id"] is None


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_deletes_zombie_conclusion_with_empty_chunk_refs(tmp_path):
    """Conclusion whose *all* source_chunk_ids are removed should be deleted (#160)."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "source.md"
    md.write_text("Evidence for a conclusion.\n")
    ingest_file(conn, md)
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    record_conclusion(conn, "Test claim", 0.9, [chunk_id])

    md.write_text("Different evidence.\n")
    reingest_file(conn, md)

    conclusions = get_conclusions(conn)
    assert len(conclusions) == 0, "Zombie conclusion with no evidence should be deleted"


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_keeps_conclusion_with_remaining_chunk_refs(tmp_path):
    """Conclusion with some surviving source_chunk_ids should be kept (#160)."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Ingest two separate files so we get chunk_ids from different sources
    md1 = tmp_path / "evidence1.md"
    md1.write_text("First piece of evidence.\n")
    ingest_file(conn, md1)
    chunk_id_1 = conn.execute("SELECT id FROM passages WHERE source_uri = ?", (str(md1.resolve()),)).fetchone()["id"]

    md2 = tmp_path / "evidence2.md"
    md2.write_text("Second piece of evidence.\n")
    ingest_file(conn, md2)
    chunk_id_2 = conn.execute("SELECT id FROM passages WHERE source_uri = ?", (str(md2.resolve()),)).fetchone()["id"]

    record_conclusion(conn, "Multi-evidence claim", 0.9, [chunk_id_1, chunk_id_2])

    # Reingest only md1 — chunk_id_1 is replaced, chunk_id_2 survives
    md1.write_text("Rewritten evidence.\n")
    reingest_file(conn, md1)

    conclusions = get_conclusions(conn)
    assert len(conclusions) == 1, "Conclusion with surviving evidence should be kept"
    assert chunk_id_1 not in conclusions[0]["source_chunk_ids"]
    assert chunk_id_2 in conclusions[0]["source_chunk_ids"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_zombie_deletion_clears_superseded_by_fk(tmp_path):
    """Deleting a zombie must not violate superseded_by FK constraint (#160)."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "source.md"
    md.write_text("Evidence for original claim.\n")
    ingest_file(conn, md)
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    # v1 → superseded by v2 (both reference the same chunk)
    v1 = record_conclusion(conn, "Original claim", 0.9, [chunk_id])
    supersede_conclusion(conn, v1["conclusion_id"], "Revised claim", 0.95, [chunk_id])

    # Reingest deletes the chunk — both conclusions lose all evidence
    md.write_text("Completely different content.\n")
    reingest_file(conn, md)

    # Both zombies should be deleted without IntegrityError
    conclusions = get_conclusions(conn, include_superseded=True)
    assert len(conclusions) == 0, "Both zombie conclusions should be deleted"


def test_cleanup_conclusion_refs_only_touches_affected_rows(tmp_path):
    """_cleanup_conclusion_refs must not modify conclusions unrelated to the deleted IDs (#277)."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Two conclusions: one references chunk 10, the other references chunk 20
    conn.execute(
        "INSERT INTO conclusions (claim, source_chunk_ids) VALUES (?, ?)",
        ("Affected claim", json.dumps([10, 20])),
    )
    conn.execute(
        "INSERT INTO conclusions (claim, source_chunk_ids) VALUES (?, ?)",
        ("Unrelated claim", json.dumps([30, 40])),
    )

    _cleanup_conclusion_refs(conn, [10])

    rows = conn.execute("SELECT claim, source_chunk_ids FROM conclusions ORDER BY claim").fetchall()
    assert len(rows) == 2
    assert json.loads(rows[0]["source_chunk_ids"]) == [20]  # 10 removed
    assert json.loads(rows[1]["source_chunk_ids"]) == [30, 40]  # untouched


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_relinks_method_by_name_search(tmp_path):
    """After reingest, method.chunk_id should point to the new chunk containing the method name."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Create a multi-chunk document where "TransformerXL" appears in chunk 1 (not chunk 0)
    # Each chunk needs to be large enough to be its own chunk
    chunk0_text = "Introduction. " * 80  # ~1100 chars, no method name
    chunk1_text = "We propose TransformerXL for sequence modeling. " * 30  # has the method name
    md = tmp_path / "paper.md"
    md.write_text(chunk0_text + chunk1_text)
    ingest_file(conn, md)

    # Verify we got multiple chunks
    chunks = conn.execute(
        "SELECT id, chunk_index, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
        (str(md.resolve()),),
    ).fetchall()
    assert len(chunks) >= 2, f"Expected >=2 chunks, got {len(chunks)}"

    # Find the chunk that contains "TransformerXL"
    method_chunk = next(c for c in chunks if "TransformerXL" in c["content"])
    old_chunk_id = method_chunk["id"]

    # Register a paper and a method linked to that chunk
    paper = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))
    record_method(conn, "TransformerXL", paper["paper_id"], "A method", old_chunk_id)

    # Reingest with slightly different content but same method name still in a non-first chunk
    chunk0_text_new = "Revised introduction. " * 80
    chunk1_text_new = "We introduce TransformerXL as an improved architecture. " * 30
    md.write_text(chunk0_text_new + chunk1_text_new)
    reingest_file(conn, md)

    # Method should be re-linked to the new chunk containing "TransformerXL"
    row = conn.execute(
        "SELECT chunk_id FROM methods WHERE paper_id = ? AND name = 'TransformerXL'",
        (paper["paper_id"],),
    ).fetchone()
    assert row["chunk_id"] is not None, "method chunk_id should not be None after reingest"
    assert row["chunk_id"] != old_chunk_id, "Should point to new chunk, not old one"

    # Verify the new chunk contains the method name
    new_chunk = conn.execute("SELECT content FROM chunks WHERE id = ?", (row["chunk_id"],)).fetchone()
    assert "TransformerXL" in new_chunk["content"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_relinks_dataset_by_name_search(tmp_path):
    """After reingest, dataset.chunk_id should point to the new chunk containing the dataset name."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    chunk0_text = "Background section. " * 80
    chunk1_text = "We evaluate on ImageNet-1K benchmark dataset. " * 30
    md = tmp_path / "paper.md"
    md.write_text(chunk0_text + chunk1_text)
    ingest_file(conn, md)

    chunks = conn.execute(
        "SELECT id, chunk_index, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
        (str(md.resolve()),),
    ).fetchall()
    assert len(chunks) >= 2

    dataset_chunk = next(c for c in chunks if "ImageNet-1K" in c["content"])
    old_chunk_id = dataset_chunk["id"]

    paper = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))
    record_dataset(conn, "ImageNet-1K", paper["paper_id"], "A dataset", old_chunk_id)

    chunk0_new = "Updated background. " * 80
    chunk1_new = "Results on ImageNet-1K show improvements. " * 30
    md.write_text(chunk0_new + chunk1_new)
    reingest_file(conn, md)

    row = conn.execute(
        "SELECT chunk_id FROM datasets WHERE paper_id = ? AND name = 'ImageNet-1K'",
        (paper["paper_id"],),
    ).fetchone()
    assert row["chunk_id"] is not None, "dataset chunk_id should not be None after reingest"
    assert row["chunk_id"] != old_chunk_id


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_relinks_metric_by_name_search(tmp_path):
    """After reingest, metric.chunk_id should point to the new chunk containing the metric name."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    chunk0_text = "Introduction to our work. " * 80
    chunk1_text = "We achieve top-1 accuracy of 85.3% on the benchmark. " * 30
    md = tmp_path / "paper.md"
    md.write_text(chunk0_text + chunk1_text)
    ingest_file(conn, md)

    chunks = conn.execute(
        "SELECT id, chunk_index, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
        (str(md.resolve()),),
    ).fetchall()
    assert len(chunks) >= 2

    metric_chunk = next(c for c in chunks if "accuracy" in c["content"])
    old_chunk_id = metric_chunk["id"]

    paper = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))
    record_metric(conn, "accuracy", 85.3, paper["paper_id"], chunk_id=old_chunk_id)

    chunk0_new = "Revised introduction. " * 80
    chunk1_new = "Our model achieves accuracy of 87.1% surpassing prior work. " * 30
    md.write_text(chunk0_new + chunk1_new)
    reingest_file(conn, md)

    row = conn.execute(
        "SELECT chunk_id FROM metrics WHERE paper_id = ? AND name = 'accuracy'",
        (paper["paper_id"],),
    ).fetchone()
    assert row["chunk_id"] is not None, "metric chunk_id should not be None after reingest"
    assert row["chunk_id"] != old_chunk_id


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_relinks_entity_at_chunk_index_zero(tmp_path):
    """Entities linked to chunk_index=0 should be re-linked to the new first chunk."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "paper.md"
    md.write_text("We use BERT for text classification.\n")
    ingest_file(conn, md)

    first_chunk = conn.execute(
        "SELECT id FROM passages WHERE source_uri = ? AND chunk_index = 0",
        (str(md.resolve()),),
    ).fetchone()
    old_chunk_id = first_chunk["id"]

    paper = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))
    record_method(conn, "BERT", paper["paper_id"], "A method", old_chunk_id)

    md.write_text("Updated: we fine-tune BERT on downstream tasks.\n")
    reingest_file(conn, md)

    row = conn.execute(
        "SELECT chunk_id FROM methods WHERE paper_id = ? AND name = 'BERT'",
        (paper["paper_id"],),
    ).fetchone()
    assert row["chunk_id"] is not None, "method chunk_id should not be None after reingest"
    assert row["chunk_id"] != old_chunk_id


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_leaves_null_when_no_name_match(tmp_path):
    """If the entity name doesn't appear in any new chunk, chunk_id stays NULL."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "paper.md"
    md.write_text("We use SpecialMethod for experiments.\n")
    ingest_file(conn, md)

    chunk = conn.execute(
        "SELECT id FROM passages WHERE source_uri = ? LIMIT 1",
        (str(md.resolve()),),
    ).fetchone()

    paper = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))
    record_method(conn, "SpecialMethod", paper["paper_id"], "A method", chunk["id"])

    # Reingest with content that does NOT contain "SpecialMethod"
    md.write_text("Completely different content with no method references.\n")
    reingest_file(conn, md)

    row = conn.execute(
        "SELECT chunk_id FROM methods WHERE paper_id = ? AND name = 'SpecialMethod'",
        (paper["paper_id"],),
    ).fetchone()
    assert row["chunk_id"] is None, "Should remain NULL when name not found in new chunks"


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_does_not_relink_unrelated_entities(tmp_path):
    """Entities from other papers should not be affected by reingest."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md_a = tmp_path / "a.md"
    md_a.write_text("Paper A uses MethodA for analysis.\n")
    ingest_file(conn, md_a)

    md_b = tmp_path / "b.md"
    md_b.write_text("Paper B uses MethodB for testing.\n")
    ingest_file(conn, md_b)

    chunk_b = conn.execute(
        "SELECT id FROM passages WHERE source_uri = ? LIMIT 1",
        (str(md_b.resolve()),),
    ).fetchone()

    paper_b = register_paper(conn, "Paper B", source_uri=str(md_b.resolve()))
    record_method(conn, "MethodB", paper_b["paper_id"], "B's method", chunk_b["id"])
    old_b_chunk_id = chunk_b["id"]

    # Reingest only file A
    md_a.write_text("Updated paper A content.\n")
    reingest_file(conn, md_a)

    # Paper B's method should be untouched
    row = conn.execute(
        "SELECT chunk_id FROM methods WHERE paper_id = ? AND name = 'MethodB'",
        (paper_b["paper_id"],),
    ).fetchone()
    assert row["chunk_id"] == old_b_chunk_id, "Unrelated entity should not be affected"


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_nonexistent_source(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "never_ingested.md"
    md.write_text("Some content.\n")

    with pytest.raises(NotFoundError, match="No chunks found"):
        reingest_file(conn, md)


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_idempotent_content(tmp_path):
    """Reingest same content = nothing deleted, nothing added (#611)."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "doc.md"
    md.write_text("Stable content that does not change.\n")
    r1 = ingest_file(conn, md)

    r2 = reingest_file(conn, md)
    assert (r2["chunks_deleted"], r2["chunks_added"]) == (0, 0)

    total = conn.execute("SELECT COUNT(*) as c FROM chunks").fetchone()["c"]
    assert total == r1["chunks_added"]


# --- reingest batching (issue #40) ---


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.db._SQL_BATCH_SIZE", 2)
def test_reingest_batches_in_clauses(tmp_path):
    """reingest_file works when old chunk count exceeds _SQL_BATCH_SIZE.

    With batch size 2, a file producing 4 chunks forces multi-batch IN clauses
    for every FK cleanup and deletion step.
    """
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Create a file that produces exactly 4 chunks (each paragraph is a chunk)
    paragraphs = [f"Paragraph {i} " + "word " * 200 for i in range(4)]
    md = tmp_path / "big.md"
    md.write_text("\n\n".join(paragraphs))
    ingest_file(conn, md)

    old_ids = [r["id"] for r in conn.execute("SELECT id FROM chunks").fetchall()]
    assert len(old_ids) >= 3, f"Need >=3 chunks to test batching, got {len(old_ids)}"

    # Set up FK references that span multiple batches
    source_uri = str(md.resolve())
    paper = register_paper(conn, "Batched Paper", source_uri=source_uri)
    assert paper["abstract_chunk_id"] is not None

    # Add relationship evidence pointing to one of the old chunks
    p2 = register_paper(conn, "Other Paper")
    add_relationship(
        conn,
        paper["paper_id"],
        p2["paper_id"],
        "cites",
        evidence_chunk_id=old_ids[1],
    )

    # Add conclusion referencing multiple old chunks
    record_conclusion(
        conn,
        claim="Test claim",
        source_chunk_ids=old_ids[:3],
    )

    # Add method/dataset/metric referencing old chunks
    pid = paper["paper_id"]
    conn.execute(
        "INSERT INTO methods (name, chunk_id, paper_id) VALUES (?, ?, ?)",
        ("test_method", old_ids[0], pid),
    )
    conn.execute(
        "INSERT INTO datasets (name, chunk_id, paper_id) VALUES (?, ?, ?)",
        ("test_dataset", old_ids[1], pid),
    )
    conn.execute(
        "INSERT INTO metrics (name, value, chunk_id, paper_id) VALUES (?, ?, ?, ?)",
        ("test_metric", 0.95, old_ids[2], pid),
    )
    conn.commit()

    # Reingest with batch_size=2 (monkeypatched above)
    new_paragraphs = [f"New paragraph {i} " + "text " * 200 for i in range(4)]
    md.write_text("\n\n".join(new_paragraphs))
    result = reingest_file(conn, md)

    assert result["chunks_deleted"] == len(old_ids)
    assert result["chunks_added"] >= 3

    # All old chunks should be gone
    remaining = conn.execute(
        "SELECT id FROM chunks WHERE id IN ({})".format(",".join("?" * len(old_ids))),  # noqa: S608  # placeholders are only '?' marks; values bound via params
        old_ids,
    ).fetchall()
    assert len(remaining) == 0

    # Paper should be re-linked to new first chunk
    papers = get_paper(conn, paper_id=paper["paper_id"])
    assert papers[0]["abstract_chunk_id"] is not None
    new_chunk = conn.execute("SELECT * FROM passages WHERE id = ?", (papers[0]["abstract_chunk_id"],)).fetchone()
    assert new_chunk["chunk_index"] == 0
    assert new_chunk["source_uri"] == source_uri

    # Relationship evidence should be nullified
    rels = get_relationships(conn, paper["paper_id"])
    assert rels[0]["evidence_chunk_id"] is None

    # Conclusion with all source_chunk_ids removed should be deleted (#160)
    conclusions = get_conclusions(conn)
    assert len(conclusions) == 0

    # Methods/datasets/metrics should be nullified
    assert conn.execute("SELECT chunk_id FROM methods WHERE name='test_method'").fetchone()["chunk_id"] is None
    assert conn.execute("SELECT chunk_id FROM datasets WHERE name='test_dataset'").fetchone()["chunk_id"] is None
    assert conn.execute("SELECT chunk_id FROM metrics WHERE name='test_metric'").fetchone()["chunk_id"] is None

    # Vec table should only have new chunks
    vec_count = conn.execute("SELECT COUNT(*) as c FROM chunks_vec").fetchone()["c"]
    assert vec_count == result["chunks_added"]


# --- ingest_url ---

FAKE_HTML = """
<html><head><title>Test Page</title></head>
<body>
<article>
<h1>Attention Is All You Need</h1>
<p>The dominant sequence transduction models are based on complex recurrent or
convolutional neural networks that include an encoder and a decoder.</p>
</article>
</body></html>
"""


@pytest.fixture
def fake_page(http_requests):
    http_requests.handlers["example.com"] = _respond(html=FAKE_HTML)


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.usefixtures("fake_page")
def test_ingest_url_basic(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    result = ingest_url(conn, "https://example.com/paper")
    assert result["chunks_added"] >= 1
    assert result["source_uri"] == "https://example.com/paper"
    assert result["source_type"] == "web"

    # Check chunk is stored with correct source_uri
    rows = conn.execute("SELECT source_uri, source_type FROM passages").fetchall()
    assert all(r["source_uri"] == "https://example.com/paper" for r in rows)
    assert all(r["source_type"] == "web" for r in rows)


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_url_multichunk_chunk_count_matches_per_row(http_requests, tmp_path):
    """#392: the batched chunk_count bump on the web-text path must equal the per-row result.

    Ingesting a multi-chunk web page now fires ONE bump_chunk_count(delta=N) instead
    of N per-row UPDATEs. The active-space chunk_count must end up identical to N
    per-row ``chunk_count + 1`` bumps, and equal to the actual vec-table row count.
    """
    # A long article body that mechanically chunks into several pieces (size 1000).
    long_body = " ".join(f"paragraph{i} about transformers and attention" for i in range(400))
    long_html = f"<html><head><title>Long Page</title></head><body><article><p>{long_body}</p></article></body></html>"

    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    start = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]

    http_requests.handlers["example.com"] = _respond(html=long_html)
    result = ingest_url(conn, "https://example.com/long")
    added = result["chunks_added"]
    assert added > 1, "fixture must produce multiple web-text chunks to exercise the batched bump"

    active = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]
    assert active == start + added
    # Registry counter equals the real vec-table row count: batched bump did not drift.
    vec_rows = conn.execute("SELECT COUNT(*) AS n FROM chunks_vec").fetchone()["n"]
    assert active == vec_rows


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.usefixtures("fake_page")
def test_ingest_url_dedup(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    r1 = ingest_url(conn, "https://example.com/paper")
    r2 = ingest_url(conn, "https://example.com/paper")

    assert r1["chunks_added"] >= 1
    assert r2["chunks_added"] == 0
    assert r2["chunks_skipped"] >= 1


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.usefixtures("fake_page")
def test_ingest_url_stores_title_in_metadata(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    ingest_url(conn, "https://example.com/paper")

    row = conn.execute("SELECT metadata FROM passages LIMIT 1").fetchone()
    meta = json.loads(row["metadata"])
    assert "title" in meta


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_url_http_error(http_requests, tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    def _refuse(request):
        raise httpx.ConnectError("Connection refused", request=request)

    http_requests.handlers["example.com"] = _refuse

    with pytest.raises(ValidationError, match="Failed to fetch"):
        ingest_url(conn, "https://example.com/down")


def test_ingest_url_rejects_non_http_schemes(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    with pytest.raises(ValidationError, match="http or https"):
        ingest_url(conn, "file:///etc/passwd")

    with pytest.raises(ValidationError, match="http or https"):
        ingest_url(conn, "ftp://internal/data")


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_url_no_content(http_requests, tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    http_requests.handlers["example.com"] = _respond(html="<html><body></body></html>")

    result = ingest_url(conn, "https://example.com/empty")
    assert result["chunks_added"] == 0
    assert result["warning"] == (
        "the page's text was not stored: no text was found in this page. "
        "A page that builds its text with a script needs browser rendering."
    )


def _sections(count: int, lines: int) -> str:
    """A page that holds each section in an article of its own, of which trafilatura reads the first (#869)."""
    line = "<p>Part {} line {} says that the opening keeps what the structuring element can hold.</p>"
    parts = (f"<div><article>{''.join(line.format(k, n) for n in range(lines))}</article></div>" for k in range(count))
    return f"<html><body><main>{''.join(parts)}</main></body></html>"


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_page_stored_in_part_says_so(http_requests, kb_conn):
    http_requests.handlers["example.com"] = _respond(html=_sections(5, 12))
    result = ingest_url(kb_conn, "https://example.com/post")
    said = re.fullmatch(
        r"the text taken from this page has 180 words, and a plainer reading of the page finds about (\d+) words\. "
        r"The others can be comments and lists around the text, or a part of the text that was not taken: "
        r"compare the stored text with the page\. ingest_text stores a text that you pass in\.",
        result["warning"],
    )
    assert said and 800 <= int(said[1]) <= 900  # how the library joins paragraphs is its own affair
    stored = " ".join(r[0] for r in kb_conn.execute("SELECT content FROM chunks"))
    assert result["chunks_added"] > 0 and "Part 0 line 11" in stored and "Part 1" not in stored

    again = ingest_url(kb_conn, "https://example.com/post")
    assert again["chunks_added"] == 0 and again["warning"] == result["warning"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_failed_plainer_reading_stores_the_page_and_says_so(http_requests, kb_conn):
    http_requests.handlers["example.com"] = _respond(html=_sections(5, 12))
    with patch("knowledge_base.web.trafilatura.baseline", side_effect=RuntimeError("a broken page")):
        result = ingest_url(kb_conn, "https://example.com/post")
    assert result["chunks_added"] > 0 and "could not be checked" in result["warning"]


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(("sections", "lines"), [(1, 60), (2, 12), (5, 2)])
def test_a_page_stored_whole_half_or_short_says_nothing(http_requests, kb_conn, sections, lines):
    """All of it, just over half of it, and a fifth of a page of under 200 words."""
    http_requests.handlers["example.com"] = _respond(html=_sections(sections, lines))
    assert "warning" not in ingest_url(kb_conn, "https://example.com/post")


def _page_of(words: int, tag: str = "opening") -> str:
    """A page whose article has *words* words, none in another page of another *tag*."""
    lines = [" ".join(f"{tag}{i + n}" for n in range(min(12, words - i))) for i in range(0, words, 12)]
    return f"<html><body><main><article>{''.join(f'<p>{line}.</p>' for line in lines)}</article></main></body></html>"


def _found(conn, word: str) -> int:
    """How many passages a search returns that hold *word*."""
    return conn.execute("SELECT count(*) FROM passages WHERE content LIKE ?", (f"%{word}%",)).fetchone()[0]


@pytest.mark.parametrize("words", [60, 280])
def test_a_page_that_now_gives_less_than_half_of_its_text_changes_nothing(
    http_requests, kb_conn, stub_document_embedder, words
):
    """#881: a consent form with status 200 took the place of the article in every search."""
    url = "https://example.com/post"
    http_requests.handlers["example.com"] = _respond(html=_page_of(600))
    first = ingest_url(kb_conn, url)
    assert first["words"] == 600 and "warning" not in first
    rows = "SELECT id, source_uri, revision, ingested_at, metadata, d.head, d.observed_at FROM chunk_occurrences"
    rows += " JOIN documents d USING (source_uri) ORDER BY id"
    kb_conn.execute("UPDATE documents SET observed_at = '2026-01-01'")
    before = kb_conn.execute(rows).fetchall()

    http_requests.handlers["example.com"] = _respond(html=_page_of(words, "consent"))
    stub_document_embedder.down = True  # a refusal needs no embedder
    result = ingest_url(kb_conn, url)

    assert (result["words"], result["chunks_added"], result["chunks_skipped"]) == (words, 0, 0)
    assert "revision" not in result and "chunks_superseded" not in result
    assert re.fullmatch(
        r"nothing was changed: this page now gives [\d,]+ letters and digits, less than half of the [\d,]+ stored from "
        r"it, so the text stored earlier stays\. It may have answered with a login or consent form, or a notice\. If "
        r"the shorter text is right, ingest it again with allow_less_text \(knowledge-base-ingest ingest-url "
        r"--allow-less-text\)\.",
        result["warning"],
    )
    assert _found(kb_conn, "opening5") and not _found(kb_conn, "consent5")
    assert kb_conn.execute(rows).fetchall() == before


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(("words", "taken"), [(80, True), (70, False)])
def test_what_two_passages_repeat_counts_once(http_requests, kb_conn, words, taken):
    """150 words in two passages, the second of which begins with the end of the first."""
    url = "https://example.com/post"
    http_requests.handlers["example.com"] = _respond(html=_page_of(150, "granular"))
    assert ingest_url(kb_conn, url)["chunks_added"] == 2
    http_requests.handlers["example.com"] = _respond(html=_page_of(words, "granulas"))
    assert ("warning" not in ingest_url(kb_conn, url)) is taken


_NUMBERED = [f"w{n:03}" for n in range(90)]


@pytest.mark.parametrize(
    "text",
    [
        "A sentence of the page's own text. " * 100,
        " ".join([*_NUMBERED[:20], f"https://x.test/{'a' * 790}", *_NUMBERED[20:]]),
    ],
    ids=["one that repeats itself", "one with a link that no passage cuts"],
)
def test_a_stored_text_is_weighed_as_it_is(kb_conn, stub_document_embedder, text):
    """What a passage repeats of the one before is 200 characters, or more where the cut would have split a link."""
    ingest_text(kb_conn, text, source_uri="https://example.com/post", source_type="web")
    assert kb_conn.execute("SELECT count(*) FROM passages").fetchone()[0] > 1
    letters = sum(map(str.isalnum, text))
    assert less_than_stored(kb_conn, "https://example.com/post", "a") == (1, letters)


def test_a_stored_text_cut_to_the_embedders_limit_is_weighed_as_it_is(kb_conn, stub_document_embedder):
    """A piece shorter than the overlap: the next window repeats the end of two pieces."""
    text = " ".join(f"w{n:04}" for n in range(300))
    windows = _chunk_text(text)
    pieces = [w[a:b] for w in windows for a, b in ((0, 900), (900, None)) if w[a:b]]
    ingest_text(kb_conn, "placeholder", source_uri="https://example.com/post", source_type="web")
    for i, piece in enumerate(pieces, 1):
        add_chunk(kb_conn, piece, source_uri="https://example.com/post", source_type="web", chunk_index=i)
    letters = sum(map(str.isalnum, text)) + len("placeholder")
    assert less_than_stored(kb_conn, "https://example.com/post", "a") == (1, letters)


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_page_that_really_became_short_is_let_in(http_requests, kb_conn):
    url = "https://example.com/post"
    http_requests.handlers["example.com"] = _respond(html=_page_of(600))
    ingest_url(kb_conn, url)
    http_requests.handlers["example.com"] = _respond(html=_page_of(60, "notice"))
    result = ingest_url(kb_conn, url, allow_less_text=True)

    assert (result["revision"], result["words"]) == (2, 60) and "warning" not in result
    assert _found(kb_conn, "notice5") and not _found(kb_conn, "opening5")


@pytest.mark.usefixtures("stub_document_embedder")
def test_another_text_of_more_than_half_the_length_is_taken_and_counted(http_requests, kb_conn):
    """Length alone cannot tell a long consent form from an article that was edited; the answer gives its numbers."""
    url = "https://example.com/post"
    http_requests.handlers["example.com"] = _respond(html=_page_of(600))
    ingest_url(kb_conn, url)
    http_requests.handlers["example.com"] = _respond(html=_page_of(400, "consent"))
    result = ingest_url(kb_conn, url)

    assert (result["revision"], result["words"]) == (2, 400) and result["chunks_superseded"] > 0


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_first_page_says_how_many_words_were_taken(http_requests, kb_conn):
    """Nothing is stored to compare a consent form with: its few words are what tells."""
    http_requests.handlers["example.com"] = _respond(html=_page_of(60, "consent"))
    assert ingest_url(kb_conn, "https://example.com/new")["words"] == 60


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_text_passed_in_under_its_name_may_be_short(kb_conn):
    """ingest_text is given the document itself: what it is given becomes the current text, whatever its length."""
    for words in (600, 60):
        text = " ".join(f"note{words}x{i}" for i in range(words))
        result = ingest_text(kb_conn, text, source_uri="content:///note", source_type="markdown")
    assert result["revision"] == 2 and _found(kb_conn, "note60x5") and not _found(kb_conn, "note600x5")


# --- AST-aware code chunking ---

SAMPLE_PYTHON = '''\
"""Module docstring."""

import os

CONSTANT = 42


def helper(x):
    """A helper function."""
    return x + 1


class MyModel:
    """A model class."""

    def __init__(self, dim):
        self.dim = dim

    def forward(self, x):
        return x * self.dim


def train():
    model = MyModel(10)
    return model.forward(5)
'''


def test_chunk_python_ast_splits_by_symbol():
    chunks = _chunk_python_ast(SAMPLE_PYTHON)
    # Should have: module-level block (imports + CONSTANT), helper, MyModel, train
    assert len(chunks) >= 3

    texts = [c["text"] for c in chunks]
    # Each function/class should be its own chunk
    assert any("def helper" in t for t in texts)
    assert any("class MyModel" in t for t in texts)
    assert any("def train" in t for t in texts)


def test_chunk_python_ast_metadata():
    chunks = _chunk_python_ast(SAMPLE_PYTHON)
    for chunk in chunks:
        assert "name" in chunk
        assert "type" in chunk
        assert "start_line" in chunk
        assert "end_line" in chunk
        assert chunk["start_line"] <= chunk["end_line"]

    # Find the helper function chunk
    helper_chunk = next(c for c in chunks if c["name"] == "helper")
    assert helper_chunk["type"] == "function"

    # Find the class chunk
    model_chunk = next(c for c in chunks if c["name"] == "MyModel")
    assert model_chunk["type"] == "class"


def test_chunk_python_ast_module_level():
    """Module-level code (imports, constants) should be captured."""
    chunks = _chunk_python_ast(SAMPLE_PYTHON)
    module_chunk = next(c for c in chunks if c["type"] == "module")
    assert "import os" in module_chunk["text"]
    assert "CONSTANT = 42" in module_chunk["text"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_python_file_uses_ast(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    py_file = tmp_path / "model.py"
    py_file.write_text(SAMPLE_PYTHON)
    result = ingest_file(conn, py_file)

    assert result["chunks_added"] >= 3

    # Check metadata is stored
    rows = conn.execute("SELECT metadata FROM passages WHERE source_type = 'code'").fetchall()
    for row in rows:
        meta = json.loads(row["metadata"])
        assert "name" in meta
        assert "type" in meta


def test_chunk_python_ast_syntax_error():
    """Invalid Python should fall back gracefully."""
    chunks = _chunk_python_ast("def broken(:\n    pass\n")
    # Should return empty list (caller falls back to fixed-size)
    assert chunks == []


def test_chunk_python_ast_empty():
    chunks = _chunk_python_ast("")
    assert chunks == []


# ---------- entity_mentions FK cleanup on reingest (#47) ----------


def _create_entity_with_mention(conn, paper_id, canonical_name, chunk_id, surface_form):
    """Insert an entity + mention row, return the entity id."""
    conn.execute(
        "INSERT INTO entities (canonical_name, entity_type, paper_id) VALUES (?, ?, ?)",
        (canonical_name, "method", paper_id),
    )
    entity_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    conn.execute(
        "INSERT INTO entity_mentions (entity_id, surface_form, chunk_id) VALUES (?, ?, ?)",
        (entity_id, surface_form, chunk_id),
    )
    return entity_id


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_deletes_entity_mentions(tmp_path):
    """reingest_file must delete entity_mentions referencing old chunks."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "entities.md"
    md.write_text("Transformers use self-attention mechanisms.\n")
    ingest_file(conn, md)
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    paper_id = register_paper(conn, "Test Paper")["paper_id"]
    entity_id = _create_entity_with_mention(conn, paper_id, "transformer", chunk_id, "Transformers")
    conn.commit()

    # Reingest — should NOT raise FK violation
    md.write_text("Updated content about attention.\n")
    reingest_file(conn, md)

    # entity_mentions referencing old chunk should be gone
    remaining = conn.execute(
        "SELECT COUNT(*) as cnt FROM entity_mentions WHERE entity_id = ?",
        (entity_id,),
    ).fetchone()["cnt"]
    assert remaining == 0


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_preserves_unrelated_entity_mentions(tmp_path):
    """reingest_file must not delete entity_mentions for other source files."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Ingest two files
    md1 = tmp_path / "file1.md"
    md1.write_text("Content about BERT.\n")
    ingest_file(conn, md1)
    chunk_id_1 = conn.execute("SELECT id FROM passages WHERE source_uri = ?", (str(md1),)).fetchone()["id"]

    md2 = tmp_path / "file2.md"
    md2.write_text("Content about GPT.\n")
    ingest_file(conn, md2)
    chunk_id_2 = conn.execute("SELECT id FROM passages WHERE source_uri = ?", (str(md2),)).fetchone()["id"]

    paper_id = register_paper(conn, "Test Paper")["paper_id"]
    _create_entity_with_mention(conn, paper_id, "bert", chunk_id_1, "BERT")
    eid2 = _create_entity_with_mention(conn, paper_id, "gpt", chunk_id_2, "GPT")
    conn.commit()

    # Reingest only file1
    md1.write_text("Updated BERT content.\n")
    reingest_file(conn, md1)

    # file2's entity_mentions should be untouched
    remaining = conn.execute(
        "SELECT COUNT(*) as cnt FROM entity_mentions WHERE entity_id = ?",
        (eid2,),
    ).fetchone()["cnt"]
    assert remaining == 1


# ---------------------------------------------------------------------------
# Browser rendering config tests
# ---------------------------------------------------------------------------


def test_get_browser_config_default(tmp_path):
    """Returns None when no browser config is set."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    assert _get_browser_config(conn) is None


def test_configure_browser_cdp(tmp_path):
    """CDP mode stores mode, endpoint, and venv."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    conn.execute("INSERT INTO config (key, value) VALUES ('allow_loopback_base_url', 'true')")  # #572

    venv = tmp_path / "fakevenv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")

    result = configure_browser(conn, cdp_endpoint="ws://localhost:3000", venv_path=str(venv))
    cfg = result["browser"]
    assert cfg["mode"] == "cdp"
    assert cfg["endpoint"] == "ws://localhost:3000"
    assert cfg["venv"] == str(venv)


def test_configure_browser_local_venv(tmp_path):
    """Local mode stores mode and venv, no endpoint."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    venv = tmp_path / "fakevenv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")

    result = configure_browser(conn, venv_path=str(venv))
    cfg = result["browser"]
    assert cfg["mode"] == "local"
    assert cfg["venv"] == str(venv)
    assert "endpoint" not in cfg


def test_configure_browser_invalid_cdp(tmp_path):
    """Non-ws:// CDP endpoint raises ValidationError."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    venv = tmp_path / "fakevenv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")

    with pytest.raises(ValidationError, match="ws://"):
        configure_browser(conn, cdp_endpoint="http://localhost:3000", venv_path=str(venv))


def test_configure_browser_invalid_venv(tmp_path):
    """Nonexistent venv path raises ValidationError."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    with pytest.raises(ValidationError, match="Python executable not found"):
        configure_browser(conn, venv_path="/nonexistent/venv")


@pytest.mark.parametrize("arguments", [{"venv_path": "browser"}, {"venv_path": ""}, {"cdp_endpoint": ""}])
def test_a_refused_browser_configuration_leaves_the_stored_one(kb_conn, tmp_path, monkeypatch, arguments):
    """A relative venv, and one argument left out of the pair that disables."""
    venv = tmp_path / "browser"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").touch()
    monkeypatch.chdir(tmp_path)
    stored = configure_browser(kb_conn, venv_path=str(venv))

    with pytest.raises(ValidationError, match="venv_path"):
        configure_browser(kb_conn, **arguments)

    assert configure_browser(kb_conn) == stored


def test_configure_browser_cdp_without_venv(tmp_path):
    """CDP endpoint without venv raises ValidationError."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    with pytest.raises(ValidationError, match="venv_path is required"):
        configure_browser(conn, cdp_endpoint="ws://localhost:3000")


def test_configure_browser_disable(tmp_path):
    """Empty strings clear all browser config."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    conn.execute("INSERT INTO config (key, value) VALUES ('allow_loopback_base_url', 'true')")  # #572

    venv = tmp_path / "fakevenv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")

    configure_browser(conn, cdp_endpoint="ws://localhost:3000", venv_path=str(venv))
    assert _get_browser_config(conn) is not None

    result = configure_browser(conn, cdp_endpoint="", venv_path="")
    assert result["browser"] is None
    assert _get_browser_config(conn) is None


def _fake_venv(tmp_path):
    venv = tmp_path / "fakevenv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")
    return venv


@pytest.mark.parametrize(
    ("endpoint", "match"),
    [
        ("ws://100.64.0.7:3000", "private"),
        ("ws://203.0.113.7:3000", "private"),
        ("ws://localhost:3000", "IP address"),
        ("wss://cdp.example.test", "IP address"),
    ],
)
def test_configure_browser_keeps_the_floor(tmp_path, monkeypatch, endpoint, match):
    """#572: the CDP endpoint keeps the SSRF floor, and a name (which Playwright would resolve again) is refused."""
    monkeypatch.setenv("KNOWLEDGE_BASE_HOST_ADDRESSES", "203.0.113.7")
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    with pytest.raises(ValidationError, match=match):
        configure_browser(conn, cdp_endpoint=endpoint, venv_path=str(_fake_venv(tmp_path)))
    assert conn.execute("SELECT 1 FROM config WHERE key = 'browser_endpoint'").fetchone() is None


def test_configure_browser_accepts_a_public_literal(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    result = configure_browser(conn, cdp_endpoint="ws://203.0.113.10:3000", venv_path=str(_fake_venv(tmp_path)))
    assert result["browser"]["endpoint"] == "ws://203.0.113.10:3000"


def test_a_refused_stored_cdp_endpoint_disables_the_fallback(tmp_path, caplog):
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    conn.executemany(
        "INSERT INTO config (key, value) VALUES (?, ?)",
        [
            ("browser_mode", "cdp"),
            ("browser_venv", str(_fake_venv(tmp_path))),
            ("browser_endpoint", "ws://169.254.169.254/"),
        ],
    )
    conn.commit()
    assert _get_browser_config(conn) is None
    assert "CDP endpoint" in caplog.text


@pytest.mark.parametrize(
    "endpoint",
    [
        "ws://100.64.0.7:3000\\@203.0.113.10:3000/",  # Python reads 203.0.113.10, a browser 100.64.0.7
        "ws://user@203.0.113.10:3000/",
        "ws://203.0.113.10:3000/\tx",
        "ws://[2001:db8::10%25eth0]:3000/",  # a zone id: accepted by Python, invalid for a browser
    ],
)
def test_a_cdp_endpoint_that_parsers_could_read_differently_is_refused(tmp_path, endpoint):
    """#572 review: the floor must check the host the browser will connect to, so ambiguous forms are refused."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    with pytest.raises(ValidationError, match="CDP endpoint"):
        configure_browser(conn, cdp_endpoint=endpoint, venv_path=str(_fake_venv(tmp_path)))
    assert conn.execute("SELECT 1 FROM config WHERE key = 'browser_endpoint'").fetchone() is None


def test_a_stored_cdp_endpoint_with_a_parser_differential_is_refused_at_use(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    conn.executemany(
        "INSERT INTO config (key, value) VALUES (?, ?)",
        [
            ("browser_mode", "cdp"),
            ("browser_venv", str(_fake_venv(tmp_path))),
            ("browser_endpoint", "ws://100.64.0.7:3000\\@203.0.113.10:3000/"),
        ],
    )
    conn.commit()
    assert _get_browser_config(conn) is None


def test_the_stored_cdp_endpoint_is_the_canonical_checked_form(tmp_path):
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    configure_browser(
        conn, cdp_endpoint="WS://203.0.113.10:3000/devtools/browser/x?t=1#frag", venv_path=str(_fake_venv(tmp_path))
    )
    stored = conn.execute("SELECT value FROM config WHERE key = 'browser_endpoint'").fetchone()["value"]
    assert stored == "ws://203.0.113.10:3000/devtools/browser/x?t=1"


def test_configure_browser_query_mode(tmp_path):
    """None args return current config without modifying."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    # Query when unconfigured
    result = configure_browser(conn)
    assert result["browser"] is None

    # Configure, then query
    venv = tmp_path / "fakevenv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")
    configure_browser(conn, venv_path=str(venv))

    result = configure_browser(conn)
    assert result["browser"]["mode"] == "local"


# ---------------------------------------------------------------------------
# Subprocess render tests
# ---------------------------------------------------------------------------


def _make_fake_venv(base: Path) -> Path:
    """Create a fake venv directory with a python binary stub."""
    venv = base / "fakevenv"
    (venv / "bin").mkdir(parents=True, exist_ok=True)
    py = venv / "bin" / "python"
    py.write_text("#!/bin/sh\n")
    py.chmod(0o755)
    return venv


@patch("knowledge_base.web.subprocess.run")
def test_render_with_browser_success(mock_run, tmp_path):
    """Successful render returns html and screenshot_path."""
    venv = _make_fake_venv(tmp_path)

    def _fake_run(cmd, **kwargs):
        # Write output files that the real script would produce
        out_dir = Path(cmd[3])
        (out_dir / "page.html").write_text("<html><body>Rendered</body></html>")
        (out_dir / "screenshot.png").write_bytes(b"PNG_FAKE")
        return subprocess.CompletedProcess(cmd, 0)

    mock_run.side_effect = _fake_run

    config = {"mode": "local", "venv": str(venv)}
    result = _render_with_browser("https://example.com", config)

    assert result is not None
    assert "Rendered" in result["html"]
    assert result["screenshot_path"].exists()
    assert result["tmpdir"].exists()

    # Cleanup
    import shutil

    shutil.rmtree(result["tmpdir"], ignore_errors=True)


@patch("knowledge_base.web.subprocess.run")
def test_render_with_browser_timeout(mock_run, tmp_path):
    """TimeoutExpired returns None and cleans tmpdir."""
    venv = _make_fake_venv(tmp_path)
    mock_run.side_effect = subprocess.TimeoutExpired(cmd=["x"], timeout=60)

    config = {"mode": "local", "venv": str(venv)}
    result = _render_with_browser("https://example.com", config)
    assert result is None


@patch("knowledge_base.web.subprocess.run")
def test_render_with_browser_subprocess_error(mock_run, tmp_path):
    """CalledProcessError returns None."""
    venv = _make_fake_venv(tmp_path)
    mock_run.side_effect = subprocess.CalledProcessError(1, cmd=["x"])

    config = {"mode": "local", "venv": str(venv)}
    result = _render_with_browser("https://example.com", config)
    assert result is None


@patch("knowledge_base.web.subprocess.run")
def test_render_with_browser_cdp_mode_args(mock_run, tmp_path):
    """CDP mode includes --cdp flag in subprocess command."""
    venv = _make_fake_venv(tmp_path)

    def _fake_run(cmd, **kwargs):
        out_dir = Path(cmd[3])
        (out_dir / "page.html").write_text("<html>OK</html>")
        return subprocess.CompletedProcess(cmd, 0)

    mock_run.side_effect = _fake_run

    config = {
        "mode": "cdp",
        "endpoint": "ws://localhost:3000",
        "venv": str(venv),
    }
    result = _render_with_browser("https://example.com", config)

    # Verify --cdp flag was passed
    called_cmd = mock_run.call_args[0][0]
    assert "--cdp" in called_cmd
    assert "ws://localhost:3000" in called_cmd

    if result and result.get("tmpdir"):
        import shutil

        shutil.rmtree(result["tmpdir"], ignore_errors=True)


def test_render_with_browser_invalid_venv(tmp_path):
    """Returns None when venv python is not found."""
    config = {"mode": "local", "venv": str(tmp_path / "nonexistent")}
    result = _render_with_browser("https://example.com", config)
    assert result is None


# ---------------------------------------------------------------------------
# Integration tests (ingest_url with browser fallback)
# ---------------------------------------------------------------------------

# HTML that trafilatura will extract < 200 chars from (JS-only page)
_JS_ONLY_HTML = "<html><head><title>App</title></head><body><div id='app'></div></body></html>"

# HTML with substantial content (> 200 chars) for rendered fallback
_RENDERED_HTML = (
    "<html><head><title>Rendered App</title></head><body><article>"
    + "<p>"
    + "This is a paragraph of rendered content about transformers. " * 20
    + "</p>"
    + "</article></body></html>"
)


@pytest.fixture
def js_only_page(http_requests):
    """A JS-only page that trafilatura can't extract from."""
    http_requests.handlers["example.com"] = _respond(html=_JS_ONLY_HTML)


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.usefixtures("js_only_page")
@patch("knowledge_base.web._render_with_browser")
def test_ingest_url_browser_rendered(mock_render, tmp_path):
    """Browser fallback fires and produces chunks when trafilatura fails."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    # Configure browser
    venv = tmp_path / "fakevenv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")
    configure_browser(conn, venv_path=str(venv))

    tmpdir = tmp_path / "render_out"
    tmpdir.mkdir()
    mock_render.return_value = {
        "html": _RENDERED_HTML,
        "screenshot_path": None,
        "tmpdir": tmpdir,
    }

    result = ingest_url(conn, "https://example.com/spa")
    assert result["chunks_added"] >= 1
    assert result["browser_rendered"] is True


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.usefixtures("js_only_page")
def test_ingest_url_no_browser_configured(tmp_path):
    """No browser config → 0 chunks, browser_rendered False."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    result = ingest_url(conn, "https://example.com/spa")
    assert result["chunks_added"] == 0
    assert result["browser_rendered"] is False


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.usefixtures("js_only_page")
@patch("knowledge_base.web._render_with_browser")
def test_ingest_url_browser_fallback_also_empty(mock_render, tmp_path):
    """Browser renders but trafilatura still extracts nothing → 0 chunks."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    venv = tmp_path / "fakevenv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")
    configure_browser(conn, venv_path=str(venv))

    tmpdir = tmp_path / "render_out"
    tmpdir.mkdir()
    mock_render.return_value = {
        "html": "<html><body></body></html>",
        "screenshot_path": None,
        "tmpdir": tmpdir,
    }

    result = ingest_url(conn, "https://example.com/spa")
    assert result["chunks_added"] == 0
    assert result["warning"] == "the page's text was not stored: no text was found in this page."  # a browser tried


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.usefixtures("fake_page")
@patch("knowledge_base.web._render_with_browser")
def test_ingest_url_no_fallback_when_trafilatura_succeeds(mock_render, tmp_path):
    """When trafilatura extracts >= 200 chars, browser fallback is not called."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    result = ingest_url(conn, "https://example.com/paper")
    assert result["chunks_added"] >= 1
    assert result["browser_rendered"] is False
    mock_render.assert_not_called()


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.usefixtures("js_only_page")
@patch("knowledge_base.web._render_with_browser")
def test_ingest_url_browser_fallback_near_empty(mock_render, tmp_path):
    """Trafilatura < 200 chars, browser renders better content → fallback used."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    venv = tmp_path / "fakevenv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")
    configure_browser(conn, venv_path=str(venv))

    tmpdir = tmp_path / "render_out"
    tmpdir.mkdir()
    mock_render.return_value = {
        "html": _RENDERED_HTML,
        "screenshot_path": None,
        "tmpdir": tmpdir,
    }

    result = ingest_url(conn, "https://example.com/spa")
    assert result["browser_rendered"] is True
    assert result["chunks_added"] >= 1


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.usefixtures("js_only_page")
@patch("knowledge_base.web._render_with_browser")
def test_ingest_url_browser_fallback_tmpdir_cleanup(mock_render, tmp_path):
    """Tmpdir is cleaned up after browser fallback (both success and exception)."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    venv = tmp_path / "fakevenv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")
    configure_browser(conn, venv_path=str(venv))

    tmpdir = tmp_path / "render_out"
    tmpdir.mkdir()
    mock_render.return_value = {
        "html": _RENDERED_HTML,
        "screenshot_path": None,
        "tmpdir": tmpdir,
    }

    ingest_url(conn, "https://example.com/spa")
    # tmpdir should be cleaned up by the finally block
    assert not tmpdir.exists()


# ---------------------------------------------------------------------------
# _extract_web_figures tests
# ---------------------------------------------------------------------------


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
def test_extract_web_figures_success(mock_vision_cfg, mock_vision_call, tmp_path):
    """Extracts a figure chunk from a screenshot via vision pipeline."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    mock_vision_cfg.return_value = {
        "base_url": "http://localhost:11434",
        "model": "llava",
    }
    mock_vision_call.return_value = [
        {
            "description": "A bar chart comparing model accuracy across benchmarks.",
            "figure_type": "chart",
            "title": "Accuracy Comparison",
        }
    ]

    # Create a fake screenshot
    screenshot = tmp_path / "screenshot.png"
    screenshot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    count = _extract_web_figures(conn, "https://example.com/page", screenshot)
    assert count == 1

    row = conn.execute(
        "SELECT content, source_type, source_uri, metadata FROM passages WHERE source_type = 'figure'"
    ).fetchone()
    assert row is not None
    assert "bar chart" in row["content"]
    assert row["source_uri"] == "https://example.com/page"
    meta = json.loads(row["metadata"])
    assert meta["original_source_type"] == "web"
    assert meta["figure_type"] == "chart"


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._get_vision_config")
def test_extract_web_figures_no_vision_config(mock_vision_cfg, tmp_path):
    """Returns 0 when vision is not configured."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    mock_vision_cfg.side_effect = Exception("not configured")

    screenshot = tmp_path / "screenshot.png"
    screenshot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    count = _extract_web_figures(conn, "https://example.com/page", screenshot)
    assert count == 0


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
def test_extract_web_figures_dedup(mock_vision_cfg, mock_vision_call, tmp_path):
    """Does not duplicate figure chunks on re-ingest."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    mock_vision_cfg.return_value = {
        "base_url": "http://localhost:11434",
        "model": "llava",
    }
    mock_vision_call.return_value = [
        {
            "description": "A diagram of attention mechanism.",
            "figure_type": "diagram",
            "title": "Attention",
        }
    ]

    screenshot = tmp_path / "screenshot.png"
    screenshot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    count1 = _extract_web_figures(conn, "https://example.com/page", screenshot)
    assert count1 == 1

    # Re-ingest: old figures cleaned up, new one inserted (same content → 1 total)
    count2 = _extract_web_figures(conn, "https://example.com/page", screenshot)
    assert count2 == 1

    total = conn.execute(
        "SELECT COUNT(*) as cnt FROM passages WHERE source_uri = ? AND source_type = 'figure'",
        ("https://example.com/page",),
    ).fetchone()["cnt"]
    assert total == 1


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
def test_extract_web_figures_chunk_count_matches_per_row(mock_vision_cfg, mock_vision_call, tmp_path):
    """#392: _extract_web_figures batches the chunk_count bump across N screenshot figures."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    mock_vision_cfg.return_value = {"base_url": "http://localhost:11434", "model": "llava"}
    # Two distinct figures from one screenshot (multi-figure list disables single-figure
    # OmniParser enrichment) → exercises the batched bump with N == 2.
    mock_vision_call.return_value = [
        {"description": "A bar chart of accuracy.", "figure_type": "chart", "title": "Accuracy"},
        {"description": "A line plot of loss.", "figure_type": "chart", "title": "Loss"},
    ]

    screenshot = tmp_path / "screenshot.png"
    screenshot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")

    start = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]

    count = _extract_web_figures(conn, "https://example.com/page", screenshot)
    assert count == 2

    active = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]
    assert active == start + count
    vec_rows = conn.execute("SELECT COUNT(*) AS n FROM chunks_vec").fetchone()["n"]
    assert active == vec_rows


# ---------------------------------------------------------------------------
# _extract_html_images tests (issue #82)
# ---------------------------------------------------------------------------

# Helpers for image tests

_VISION_CFG = {"base_url": "http://localhost:11434", "model": "llava"}

_FIGURE_RESPONSE = [
    {
        "description": "A scientific diagram showing neural network architecture.",
        "figure_type": "diagram",
        "title": "Architecture Overview",
    }
]


def _make_test_png(width=200, height=200):
    """Create a minimal valid PNG of given dimensions using Pillow."""
    import io

    from PIL import Image

    img = Image.new("RGB", (width, height), color=(128, 128, 128))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_test_jpeg(width=200, height=200):
    """Create a minimal valid JPEG of given dimensions."""
    import io

    from PIL import Image

    img = Image.new("RGB", (width, height), color=(128, 128, 128))
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


# --- Candidate parsing ---


def test_parse_image_candidates_basic():
    """Parses qualifying <img> tags and returns (url, alt) tuples."""
    html = (
        "<html><body>"
        '<img src="https://example.com/fig.png" alt="A figure">'
        '<img src="data:image/png;base64,abc" alt="inline">'
        '<img src="https://example.com/icon.svg">'
        "</body></html>"
    )
    result = _parse_image_candidates(html, "https://example.com/page")
    assert result == [("https://example.com/fig.png", "A figure")]


def test_parse_image_candidates_exclude_urls():
    """Images in exclude_urls are skipped (cross-source dedup)."""
    html = (
        "<html><body>"
        '<img src="https://example.com/already-seen.png">'
        '<img src="https://example.com/new-image.png">'
        "</body></html>"
    )
    result = _parse_image_candidates(
        html,
        "https://example.com/page",
        exclude_urls=frozenset({"https://example.com/already-seen.png"}),
    )
    assert result is not None
    assert len(result) == 1
    assert result[0][0] == "https://example.com/new-image.png"


def test_parse_image_candidates_empty_vs_parse_failure():
    """Empty HTML returns [] (no images); parse failure returns None."""
    # Empty HTML parses fine but has no <img> tags → empty list
    result = _parse_image_candidates("", "https://example.com/page")
    assert result == []

    # Parse exception → None (caller must not trigger stale cleanup)
    with patch("knowledge_base.web._ImgTagParser.feed", side_effect=Exception("boom")):
        result = _parse_image_candidates("<html><body></body></html>", "https://example.com/page")
        assert result is None


# --- _parse_srcset unit tests ---


def test_parse_srcset_w_descriptors():
    result = _parse_srcset("small.jpg 300w, medium.jpg 600w, large.jpg 1200w")
    assert result == "large.jpg"


def test_parse_srcset_x_descriptors():
    result = _parse_srcset("normal.jpg 1x, retina.jpg 2x, ultra.jpg 3x")
    assert result == "ultra.jpg"


def test_parse_srcset_x_with_src_baseline():
    """src acts as implicit 1x — should not be downgraded by lower-density srcset."""
    result = _parse_srcset("thumb.jpg 0.5x", current_src="default.jpg")
    assert result == "default.jpg"


def test_parse_srcset_x_upgrade_over_src():
    """srcset with higher density should beat the implicit 1x src."""
    result = _parse_srcset("retina.jpg 2x", current_src="default.jpg")
    assert result == "retina.jpg"


def test_parse_srcset_no_descriptors():
    result = _parse_srcset("first.jpg, second.jpg, third.jpg")
    assert result == "third.jpg"


def test_parse_srcset_skips_svg():
    result = _parse_srcset("vector.svg 2x, raster.png 1x")
    assert result == "raster.png"


def test_parse_srcset_skips_data_uri():
    result = _parse_srcset("data:image/png;base64,abc 1x, real.jpg 2x")
    assert result == "real.jpg"


def test_parse_srcset_malformed():
    """Malformed descriptors are skipped; valid entries survive."""
    result = _parse_srcset("bad.jpg ???, good.jpg 2x, broken.jpg w")
    assert result == "good.jpg"


def test_parse_srcset_whitespace():
    """Handles extraneous whitespace around entries."""
    result = _parse_srcset("  small.jpg 300w ,  large.jpg 1200w  ")
    assert result == "large.jpg"


def test_parse_srcset_empty():
    assert _parse_srcset("") is None
    assert _parse_srcset("   ") is None


def test_parse_srcset_all_svg():
    """All candidates are SVG — returns None."""
    assert _parse_srcset("a.svg 1x, b.svgz 2x") is None


# --- _parse_image_candidates with srcset/picture ---


def test_parse_image_candidates_img_srcset():
    """Standalone <img srcset> resolves to best candidate."""
    html = '<img src="fallback.jpg" srcset="small.jpg 300w, large.jpg 1200w" alt="test">'
    result = _parse_image_candidates(html, "https://example.com/page")
    assert result is not None
    assert len(result) == 1
    assert result[0] == ("https://example.com/large.jpg", "test")


def test_parse_image_candidates_picture_element():
    """<picture> with <source> picks first qualifying source's best candidate."""
    html = """
    <picture>
      <source srcset="hero.webp 1200w, hero-sm.webp 600w" type="image/webp">
      <source srcset="hero.jpg 1200w, hero-sm.jpg 600w" type="image/jpeg">
      <img src="fallback.jpg" alt="Hero">
    </picture>
    """
    result = _parse_image_candidates(html, "https://example.com/")
    assert result is not None
    assert len(result) == 1
    assert result[0] == ("https://example.com/hero.webp", "Hero")


def test_parse_image_candidates_picture_source_ordering():
    """Second source is ignored when first qualifies."""
    html = """
    <picture>
      <source srcset="first.jpg 800w">
      <source srcset="second.jpg 1200w">
      <img src="fallback.jpg" alt="test">
    </picture>
    """
    result = _parse_image_candidates(html, "https://example.com/")
    assert result is not None
    assert len(result) == 1
    # First source wins even though second has higher resolution
    assert result[0][0] == "https://example.com/first.jpg"


def test_parse_image_candidates_picture_fallback():
    """No qualifying sources → falls back to <img src>."""
    html = """
    <picture>
      <source srcset="vector.svg 2x" type="image/svg+xml">
      <img src="fallback.jpg" alt="test">
    </picture>
    """
    result = _parse_image_candidates(html, "https://example.com/")
    assert result is not None
    assert len(result) == 1
    assert result[0] == ("https://example.com/fallback.jpg", "test")


def test_parse_image_candidates_picture_svg_source_skipped():
    """type='image/svg+xml' source is skipped; next raster source wins."""
    html = """
    <picture>
      <source srcset="vector.svg 2x" type="image/svg+xml">
      <source srcset="raster.jpg 1200w" type="image/jpeg">
      <img src="fallback.jpg" alt="test">
    </picture>
    """
    result = _parse_image_candidates(html, "https://example.com/")
    assert result is not None
    assert len(result) == 1
    assert result[0][0] == "https://example.com/raster.jpg"


def test_parse_image_candidates_srcset_mixed_svg_raster():
    """SVG filtered pre-selection in srcset; raster candidate wins over SVG."""
    # With 2x raster surviving after SVG filter, it beats implicit 1x src
    html = '<img src="fallback.jpg" srcset="vector.svg 3x, raster.png 2x" alt="test">'
    result = _parse_image_candidates(html, "https://example.com/")
    assert result is not None
    assert len(result) == 1
    assert result[0][0] == "https://example.com/raster.png"


def test_parse_image_candidates_srcset_dedup():
    """srcset URL deduped against plain src from another img."""
    html = """
    <img src="photo.jpg" alt="first">
    <img src="other.jpg" srcset="photo.jpg 2x" alt="second">
    """
    result = _parse_image_candidates(html, "https://example.com/")
    assert result is not None
    # photo.jpg appears once (from first img); second img's srcset resolves
    # to photo.jpg which is deduped
    assert len(result) == 1
    assert result[0] == ("https://example.com/photo.jpg", "first")


def test_parse_image_candidates_picture_media_source_skipped():
    """Sources with media attribute are skipped (can't evaluate server-side)."""
    html = """
    <picture>
      <source media="(max-width: 0px)" srcset="never.jpg 1200w">
      <source srcset="actual.jpg 800w">
      <img src="fallback.jpg" alt="test">
    </picture>
    """
    result = _parse_image_candidates(html, "https://example.com/")
    assert result is not None
    assert len(result) == 1
    # media source skipped, unconditional source wins
    assert result[0][0] == "https://example.com/actual.jpg"


def test_parse_image_candidates_picture_all_media_sources_fallback():
    """When all sources have media, falls back to <img src>."""
    html = """
    <picture>
      <source media="(min-width: 800px)" srcset="wide.jpg 1200w">
      <source media="(max-width: 799px)" srcset="narrow.jpg 600w">
      <img src="fallback.jpg" alt="test">
    </picture>
    """
    result = _parse_image_candidates(html, "https://example.com/")
    assert result is not None
    assert len(result) == 1
    assert result[0][0] == "https://example.com/fallback.jpg"


def test_parse_image_candidates_img_srcset_without_src():
    """<img srcset> without src is valid HTML and should resolve."""
    html = '<img srcset="small.jpg 1x, large.jpg 2x" alt="test">'
    result = _parse_image_candidates(html, "https://example.com/")
    assert result is not None
    assert len(result) == 1
    assert result[0] == ("https://example.com/large.jpg", "test")


# --- Integration: srcset/picture through _extract_html_images ---


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_srcset_end_to_end(_mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path):
    """Full pipeline: <picture> + srcset HTML -> vision -> figure chunks."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _respond(content=png_bytes)

    html = """<html><body>
    <picture>
      <source srcset="hero-sm.webp 600w, hero-lg.webp 1200w" type="image/webp">
      <img src="hero-fallback.jpg" alt="Hero diagram">
    </picture>
    </body></html>"""
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 1

    row = conn.execute("SELECT content, metadata FROM passages WHERE source_type = 'figure'").fetchone()
    assert row is not None
    meta = json.loads(row["metadata"])
    assert meta["figure_type"] == "web_image"
    # Should have resolved to the best srcset candidate (hero-lg.webp 1200w)
    assert meta["image_url"] == "https://example.com/hero-lg.webp"
    assert meta["alt_text"] == "Hero diagram"


# --- Core extraction ---


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_basic(_mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path):
    """Extracts one qualifying <img> and stores as figure chunk."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _respond(content=png_bytes)

    html = '<html><body><img src="https://example.com/diagram.png"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 1

    row = conn.execute(
        "SELECT content, source_type, source_uri, chunk_index, metadata FROM passages WHERE source_type = 'figure'"
    ).fetchone()
    assert row is not None
    assert "neural network" in row["content"]
    assert row["source_uri"] == "https://example.com/page"
    assert row["chunk_index"] >= 2_000_000
    meta = json.loads(row["metadata"])
    assert meta["figure_type"] == "web_image"
    assert meta["original_source_type"] == "web"
    assert meta["image_url"] == "https://example.com/diagram.png"


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_multiple(_mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path):
    """Extracts multiple qualifying images."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    mock_vision_cfg.return_value = _VISION_CFG
    # Return different descriptions per call to avoid content-hash dedup
    mock_vision_call.side_effect = [
        [
            {
                "description": f"Figure {i} description.",
                "figure_type": "diagram",
                "title": f"Fig {i}",
            }
        ]
        for i in range(3)
    ]

    png_bytes = _make_test_png()
    # Each call needs a fresh stream mock (streams get consumed)
    http_requests.handlers["example.com"] = _respond(content=png_bytes)

    html = (
        "<html><body>"
        '<img src="https://example.com/fig1.png">'
        '<img src="https://example.com/fig2.png">'
        '<img src="https://example.com/fig3.png">'
        "</body></html>"
    )
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 3


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_chunk_count_matches_per_row(
    _mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path
):
    """#392: _extract_html_images batches the chunk_count bump (one per N figures).

    The active-space chunk_count must equal the number of figure chunks inserted
    and the actual vec-table row count — identical to the old per-row path.
    """
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.side_effect = [
        [{"description": f"Figure {i} description.", "figure_type": "diagram", "title": f"Fig {i}"}] for i in range(3)
    ]
    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _respond(content=png_bytes)

    start = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]

    html = (
        "<html><body>"
        '<img src="https://example.com/fig1.png">'
        '<img src="https://example.com/fig2.png">'
        '<img src="https://example.com/fig3.png">'
        "</body></html>"
    )
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 3

    active = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]
    assert active == start + count
    vec_rows = conn.execute("SELECT COUNT(*) AS n FROM chunks_vec").fetchone()["n"]
    assert active == vec_rows


# --- Filtering ---


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_filters_small_html_attrs(_mock_ip, mock_vision_cfg, http_requests, tmp_path):
    """Skips images with HTML width/height < 100px without downloading."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG

    html = '<html><body><img src="https://example.com/small.png" width="50" height="50"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 0
    assert http_requests == []


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_filters_small_pixels(_mock_ip, mock_vision_cfg, http_requests, tmp_path):
    """Skips images whose downloaded pixels are < 100px."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG

    small_png = _make_test_png(width=50, height=50)
    http_requests.handlers["example.com"] = _respond(content=small_png)

    html = '<html><body><img src="https://example.com/small.png"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 0


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_filters_decorative_url(_mock_ip, mock_vision_cfg, http_requests, tmp_path):
    """Skips images with decorative URL patterns (logo, icon, etc.)."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG

    html = '<html><body><img src="https://example.com/logo.png"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 0
    assert http_requests == []


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_filters_decorative_alt(_mock_ip, mock_vision_cfg, http_requests, tmp_path):
    """Skips images with decorative alt text (word boundary match)."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG

    html = '<html><body><img src="https://example.com/img.png" alt="Company logo"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 0
    assert http_requests == []


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_filters_svg(_mock_ip, mock_vision_cfg, http_requests, tmp_path):
    """Skips SVG images."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG

    html = '<html><body><img src="https://example.com/diagram.svg"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 0
    assert http_requests == []


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_filters_data_uri(_mock_ip, mock_vision_cfg, http_requests, tmp_path):
    """Skips data URI images."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG

    html = '<html><body><img src="data:image/png;base64,iVBOR..."></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 0
    assert http_requests == []


# --- URL handling ---


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_resolves_relative_urls(
    _mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path
):
    """Resolves relative <img> src against base URL."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _respond(content=png_bytes)

    html = '<html><body><img src="/images/fig1.png"></body></html>'
    _extract_html_images(conn, html, "https://example.com/papers/page")

    # The download used the resolved absolute URL
    assert http_requests.urls() == ["https://example.com/images/fig1.png"]


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._get_vision_config")
def test_extract_html_images_rejects_private_ip(mock_vision_cfg, http_requests, tmp_path):
    """SSRF guard: rejects private IP image URLs."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG

    html = '<html><body><img src="http://192.168.1.1/secret.png"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 0
    assert http_requests == []


def test_is_private_ip_literals():
    """is_private_ip correctly identifies non-global IPs."""
    assert is_private_ip("127.0.0.1") is True
    assert is_private_ip("192.168.1.1") is True
    assert is_private_ip("10.0.0.1") is True
    assert is_private_ip("169.254.169.254") is True
    assert is_private_ip("localhost") is True
    # is_global coverage: unspecified address
    assert is_private_ip("0.0.0.0") is True


@patch("knowledge_base.utils.socket.getaddrinfo")
def test_is_private_ip_rejects_mixed_resolution(mock_getaddrinfo):
    """is_private_ip rejects hostnames that resolve to any private IP (#151)."""
    # Simulate DNS returning both a public and a private address
    mock_getaddrinfo.return_value = [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("10.0.0.1", 0)),
    ]
    assert is_private_ip("multi-homed.example.com") is True


@patch("knowledge_base.utils.socket.getaddrinfo")
def test_is_private_ip_allows_all_public(mock_getaddrinfo):
    """is_private_ip allows hostnames where all resolved IPs are public."""
    mock_getaddrinfo.return_value = [
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0)),
        (socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.35", 0)),
    ]
    assert is_private_ip("safe.example.com") is False


@patch("knowledge_base.utils.socket.getaddrinfo")
def test_is_private_ip_rejects_ipv6_loopback(mock_getaddrinfo):
    """is_private_ip rejects hostnames resolving to IPv6 loopback (#151)."""
    mock_getaddrinfo.return_value = [
        (socket.AF_INET6, socket.SOCK_STREAM, 0, "", ("::1", 0, 0, 0)),
    ]
    assert is_private_ip("ipv6-loopback.example.com") is True


def test_validate_image_url():
    """_validate_image_url rejects non-http, private IPs."""
    # Scheme checks (no DNS needed)
    assert _validate_image_url("ftp://example.com/img.png") is False
    # IP literal checks (no DNS needed)
    assert _validate_image_url("http://192.168.1.1/img.png") is False
    assert _validate_image_url("http://127.0.0.1/img.png") is False
    assert _validate_image_url("http://localhost/img.png") is False
    # Public IP literal (should pass)
    assert _validate_image_url("https://93.184.216.34/img.png") is True


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._get_vision_config")
@patch(
    "knowledge_base.web.is_private_ip",
    side_effect=lambda h: h in ("169.254.169.254",),
)
def test_extract_html_images_rejects_redirect_to_private(_mock_ip, mock_vision_cfg, http_requests, tmp_path):
    """SSRF guard: rejects images that redirect to private IPs."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG

    # The image redirects to a private address that would serve a valid PNG
    http_requests.handlers["example.com"] = _respond(
        302, headers={"Location": "http://169.254.169.254/latest/meta-data"}
    )
    http_requests.handlers["169.254.169.254"] = _respond(content=_make_test_png())

    html = '<html><body><img src="https://example.com/redirect-img.png"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 0


# --- Dedup ---


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_dedup_by_url(_mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path):
    """Two <img> with same src → only one download."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _respond(content=png_bytes)

    html = '<html><body><img src="https://example.com/same.png"><img src="https://example.com/same.png"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 1
    assert len(http_requests) == 1


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_dedup_by_content_hash(
    _mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path
):
    """Two different images with identical vision description → one chunk."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    # Both images produce identical description
    mock_vision_call.return_value = _FIGURE_RESPONSE

    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _respond(content=png_bytes)

    html = '<html><body><img src="https://example.com/img1.png"><img src="https://example.com/img2.png"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    # Second image should be skipped due to content hash collision
    assert count == 1


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_cross_page_content_hash(
    _mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path
):
    """Global content_hash uniqueness: same description from different pages → both hold the one chunk."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _respond(content=png_bytes)
    http_requests.handlers["other.com"] = _respond(content=png_bytes)

    html = '<html><body><img src="https://example.com/fig.png"></body></html>'
    count1 = _extract_html_images(conn, html, "https://page1.com/a")
    assert count1 == 1

    # Different page, different image URL, same vision description
    html2 = '<html><body><img src="https://other.com/fig.png"></body></html>'
    count2 = _extract_html_images(conn, html2, "https://page2.com/b")
    assert count2 == 1
    assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
    holders = conn.execute("SELECT source_uri FROM passages ORDER BY occurrence_id")
    assert [r[0] for r in holders] == ["https://page1.com/a", "https://page2.com/b"]


# --- Error handling ---


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_download_failure(_mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path):
    """Download failure on one image doesn't block others."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    png_bytes = _make_test_png()

    def _refuse(request):
        raise httpx.ConnectError("connection refused", request=request)

    http_requests.handlers["example.com"] = _by_path({"/broken.png": _refuse, "/good.png": _respond(content=png_bytes)})

    html = (
        '<html><body><img src="https://example.com/broken.png"><img src="https://example.com/good.png"></body></html>'
    )
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 1


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_non_png_conversion(_mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path):
    """JPEG images are converted to PNG before vision call."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    jpeg_bytes = _make_test_jpeg()
    http_requests.handlers["example.com"] = _respond(content=jpeg_bytes)

    html = '<html><body><img src="https://example.com/photo.jpg"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 1

    # Verify vision was called with PNG base64
    b64_arg = mock_vision_call.call_args[0][0]
    import base64

    decoded = base64.b64decode(b64_arg)
    assert decoded[:4] == b"\x89PNG"


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_oversized_download(_mock_ip, mock_vision_cfg, http_requests, tmp_path, monkeypatch):
    """Skips images over the fetch cap (KNOWLEDGE_BASE_FETCH_MAX_BYTES)."""
    monkeypatch.setenv("KNOWLEDGE_BASE_FETCH_MAX_BYTES", str(1024 * 1024))
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG

    # A streamed body of 12MB with no content-length: only the byte counter can catch it
    chunk = b"\x00" * (1024 * 1024)
    http_requests.handlers["example.com"] = lambda request: httpx.Response(200, content=iter([chunk] * 12))

    html = '<html><body><img src="https://example.com/huge.png"></body></html>'
    count = _extract_html_images(conn, html, "https://example.com/page")
    assert count == 0


# --- Lifecycle ---


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_stale_cleanup(_mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path):
    """Re-extraction replaces old inline image chunks."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG

    png_bytes = _make_test_png()
    source_url = "https://example.com/page"

    # First extraction
    mock_vision_call.return_value = [
        {
            "description": "Old figure description.",
            "figure_type": "diagram",
            "title": "Old",
        }
    ]
    http_requests.handlers["example.com"] = _respond(content=png_bytes)
    html = '<html><body><img src="https://example.com/fig.png"></body></html>'
    count1 = _extract_html_images(conn, html, source_url)
    assert count1 == 1

    # Second extraction with different description
    mock_vision_call.return_value = [
        {
            "description": "New figure description.",
            "figure_type": "chart",
            "title": "New",
        }
    ]
    http_requests.handlers["example.com"] = _respond(content=png_bytes)
    count2 = _extract_html_images(conn, html, source_url)
    assert count2 == 1

    # Only one chunk should remain (old one cleaned up)
    total = conn.execute(
        "SELECT COUNT(*) as cnt FROM passages"
        " WHERE source_uri = ? AND source_type = 'figure' AND chunk_index >= 2000000",
        (source_url,),
    ).fetchone()["cnt"]
    assert total == 1
    # And it should be the new one
    row = conn.execute(
        "SELECT content FROM passages WHERE source_uri = ? AND source_type = 'figure' AND chunk_index >= 2000000",
        (source_url,),
    ).fetchone()
    assert "New figure" in row["content"]


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_reingest_same_description(
    _mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path
):
    """Re-ingest with identical vision output leaves exactly 1 chunk (regression)."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    png_bytes = _make_test_png()
    source_url = "https://example.com/page"
    html = '<html><body><img src="https://example.com/fig.png"></body></html>'

    http_requests.handlers["example.com"] = _respond(content=png_bytes)
    count1 = _extract_html_images(conn, html, source_url)
    assert count1 == 1

    # Re-ingest with same description — stale cleanup first, then dedup should still insert
    http_requests.handlers["example.com"] = _respond(content=png_bytes)
    count2 = _extract_html_images(conn, html, source_url)
    assert count2 == 1

    total = conn.execute(
        "SELECT COUNT(*) as cnt FROM passages"
        " WHERE source_uri = ? AND source_type = 'figure' AND chunk_index >= 2000000",
        (source_url,),
    ).fetchone()["cnt"]
    assert total == 1


@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_embed_failure_preserves_old(
    _mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path, stub_document_embedder
):
    """If embedding fails, old chunks are preserved (no data loss)."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    png_bytes = _make_test_png()
    source_url = "https://example.com/page"
    html = '<html><body><img src="https://example.com/fig.png"></body></html>'

    # First extraction with the fake embedder
    http_requests.handlers["example.com"] = _respond(content=png_bytes)
    count1 = _extract_html_images(conn, html, source_url)
    assert count1 == 1

    def _embed_failed(*_args, **_kwargs):
        raise RuntimeError("embed failed")

    # Second extraction: embed raises → should preserve old chunks
    stub_document_embedder.answer = _embed_failed
    http_requests.handlers["example.com"] = _respond(content=png_bytes)
    mock_vision_call.return_value = [
        {
            "description": "Different description.",
            "figure_type": "chart",
            "title": "X",
        }
    ]
    with contextlib.suppress(Exception):  # Expected to propagate
        _extract_html_images(conn, html, source_url)

    # Old chunk should still be there
    total = conn.execute(
        "SELECT COUNT(*) as cnt FROM passages"
        " WHERE source_uri = ? AND source_type = 'figure' AND chunk_index >= 2000000",
        (source_url,),
    ).fetchone()["cnt"]
    assert total == 1


# --- Rendered DOM (Phase 2) ---


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_rendered_dom_dedup(_mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path):
    """Rendered DOM adds JS-injected images but deduplicates shared ones."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.side_effect = [
        [{"description": f"Fig {i}.", "figure_type": "diagram", "title": f"F{i}"}] for i in range(3)
    ]
    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _respond(content=png_bytes)

    static_html = (
        "<html><body>"
        '<img src="https://example.com/shared.png">'
        '<img src="https://example.com/static-only.png">'
        "</body></html>"
    )
    rendered_html = (
        "<html><body>"
        '<img src="https://example.com/shared.png">'
        '<img src="https://example.com/js-injected.png">'
        "</body></html>"
    )
    count = _extract_html_images(
        conn,
        static_html,
        source_url="https://example.com/page",
        extra_html_sources=[(rendered_html, "https://example.com/page")],
    )
    assert count == 3

    urls = {
        json.loads(r["metadata"])["image_url"]
        for r in conn.execute("SELECT metadata FROM passages WHERE source_type = 'figure'").fetchall()
    }
    assert urls == {
        "https://example.com/shared.png",
        "https://example.com/static-only.png",
        "https://example.com/js-injected.png",
    }


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_rendered_only_when_static_empty(
    _mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path
):
    """When static HTML has no images, rendered DOM images are still extracted."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE
    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _respond(content=png_bytes)

    static_html = "<html><body>No images here.</body></html>"
    rendered_html = '<html><body><img src="https://example.com/lazy.png"></body></html>'

    count = _extract_html_images(
        conn,
        static_html,
        source_url="https://example.com/page",
        extra_html_sources=[(rendered_html, "https://example.com/page")],
    )
    assert count == 1


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_extract_html_images_aborts_on_extra_source_parse_failure(
    _mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path
):
    """When an extra HTML source fails to parse, abort to avoid data loss.

    The delete-all-then-reinsert pattern means proceeding with partial
    candidates would lose figures previously extracted from the failed source.
    """
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE
    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _respond(content=png_bytes)

    # Pre-seed a figure chunk to verify it survives
    add_chunk(conn, "existing figure", source_uri="https://example.com/page", source_type="figure", chunk_index=10000)
    conn.commit()
    before = conn.execute(
        "SELECT COUNT(*) FROM passages WHERE source_uri = ? AND source_type = 'figure'",
        ("https://example.com/page",),
    ).fetchone()[0]
    assert before == 1

    static_html = '<html><body><img src="https://example.com/good.png"></body></html>'

    with patch("knowledge_base.web._parse_image_candidates") as mock_parse:
        # First call (primary HTML) succeeds, second call (extra source) fails
        mock_parse.side_effect = [
            [("https://example.com/good.png", "good image")],
            None,  # parse failure
        ]
        count = _extract_html_images(
            conn,
            static_html,
            source_url="https://example.com/page",
            extra_html_sources=[("bad html", "https://example.com/page")],
        )

    assert count == 0, "should abort when extra source parse fails"

    after = conn.execute(
        "SELECT COUNT(*) FROM passages WHERE source_uri = ? AND source_type = 'figure'",
        ("https://example.com/page",),
    ).fetchone()[0]
    assert after == before, "existing figure chunks must not be deleted"


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_ingest_url_preserves_figures_on_extraction_failure(
    _mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path
):
    """ingest_url must NOT delete stale figures when _extract_html_images raises."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    source_url = "https://example.com/article"
    html_with_img = (
        "<html><head><title>Page</title></head><body>"
        "<p>" + "word " * 80 + "</p>"
        '<img src="https://example.com/fig.png">'
        "</body></html>"
    )

    # First ingest: create a figure chunk via _extract_html_images
    png_bytes = _make_test_png()
    http_requests.handlers["example.com"] = _by_path(
        {"/article": _respond(html=html_with_img), "/fig.png": _respond(content=png_bytes)}
    )
    result = ingest_url(conn, source_url)
    assert result.get("figures_extracted", 0) >= 1

    before = conn.execute(
        "SELECT COUNT(*) as cnt FROM passages"
        " WHERE source_uri = ? AND source_type = 'figure' AND chunk_index >= 2000000",
        (source_url,),
    ).fetchone()["cnt"]
    assert before >= 1

    # Second ingest: _extract_html_images raises — figures must be preserved
    with patch(
        "knowledge_base.web._extract_html_images",
        side_effect=Exception("vision unavailable"),
    ):
        ingest_url(conn, source_url)

    after = conn.execute(
        "SELECT COUNT(*) as cnt FROM passages"
        " WHERE source_uri = ? AND source_type = 'figure' AND chunk_index >= 2000000",
        (source_url,),
    ).fetchone()["cnt"]
    assert after == before, "Figures deleted despite extraction failure — data loss!"


# --- Integration with ingest_url ---


_RICH_HTML = """<html>
<head><title>Test Page</title></head>
<body>
<h1>Research Results</h1>
<p>This is a paragraph with enough text content to pass the 200 character threshold
that trafilatura needs to consider this page as having real content. We add more text
here to ensure we get well past the minimum. More filler text for the threshold.</p>
<img src="https://example.com/results-chart.png" alt="Results chart">
</body>
</html>"""


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_ingest_url_extracts_inline_images(_mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path):
    """ingest_url with <img> tags extracts inline images when no browser fallback."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    http_requests.handlers["example.com"] = _by_path(
        {"/article": _respond(html=_RICH_HTML), "/results-chart.png": _respond(content=_make_test_png())}
    )

    result = ingest_url(conn, "https://example.com/article")
    assert result.get("figures_extracted", 0) >= 1


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.web._extract_html_images")
@patch("knowledge_base.web._extract_web_figures")
@patch("knowledge_base.web._render_with_browser")
@patch("knowledge_base.web._get_browser_config")
def test_ingest_url_runs_inline_even_with_screenshot_figures(
    mock_browser_cfg,
    mock_render,
    mock_web_figures,
    mock_html_images,
    http_requests,
    tmp_path,
):
    """Phase 1 inline extraction runs even when screenshot figures were extracted."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    http_requests.handlers["example.com"] = _respond(html="<html><body>Short</body></html>")

    mock_browser_cfg.return_value = {"mode": "local", "venv": "/tmp/venv"}
    mock_render.return_value = {
        "html": "<html><body>Rendered content that is long enough</body></html>",
        "screenshot_path": Path("/tmp/fake.png"),
        "final_url": "https://example.com/page",
        "tmpdir": None,
    }
    mock_web_figures.return_value = 2
    mock_html_images.return_value = 1

    with patch("knowledge_base.web.Path.exists", return_value=True):
        result = ingest_url(conn, "https://example.com/page")

    # Phase 1 always runs now — not skipped when screenshots extracted
    mock_html_images.assert_called_once()
    # Total = screenshot figures + inline figures
    assert result["figures_extracted"] == 3


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.web._extract_html_images")
@patch("knowledge_base.web._extract_web_figures")
@patch("knowledge_base.web._render_with_browser")
@patch("knowledge_base.web._get_browser_config")
def test_ingest_url_passes_rendered_html_to_extract_images(
    mock_browser_cfg,
    mock_render,
    mock_web_figures,
    mock_html_images,
    http_requests,
    tmp_path,
):
    """When browser fallback fires, rendered HTML is passed as extra_html_sources."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)

    http_requests.handlers["example.com"] = _respond(html="<html><body>Short</body></html>")

    rendered_html = "<html><body>Rendered with lots of content for the page</body></html>"
    mock_browser_cfg.return_value = {"mode": "local", "venv": "/tmp/venv"}
    mock_render.return_value = {
        "html": rendered_html,
        "screenshot_path": None,
        "final_url": "https://example.com/spa-final",
        "tmpdir": None,
    }
    mock_web_figures.return_value = 0
    mock_html_images.return_value = 2

    ingest_url(conn, "https://example.com/spa")

    mock_html_images.assert_called_once()
    call_kwargs = mock_html_images.call_args
    # Base URL should use Playwright's final URL, not httpx response.url
    assert call_kwargs.kwargs.get("extra_html_sources") == [
        (rendered_html, "https://example.com/spa-final"),
    ]


_EMPTY_HTML_WITH_IMG = """<html>
<head><title>Image Only Page</title></head>
<body>
<img src="https://example.com/diagram.png" alt="Architecture diagram">
</body>
</html>"""


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_ingest_url_extracts_images_even_when_no_text(
    _mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path
):
    """Inline image extraction runs even when trafilatura returns no text."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    http_requests.handlers["example.com"] = _by_path(
        {"/page": _respond(html=_EMPTY_HTML_WITH_IMG), "/diagram.png": _respond(content=_make_test_png())}
    )

    # trafilatura returns empty for this HTML
    with (
        patch("knowledge_base.web.trafilatura.extract", return_value=""),
        patch("knowledge_base.web.trafilatura.extract_metadata", return_value=None),
    ):
        result = ingest_url(conn, "https://example.com/page")

    assert result.get("figures_extracted", 0) >= 1


@pytest.mark.usefixtures("stub_document_embedder")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._get_vision_config")
@patch("knowledge_base.web.is_private_ip", return_value=False)
def test_ingest_url_uses_response_url_for_base(_mock_ip, mock_vision_cfg, mock_vision_call, http_requests, tmp_path):
    """Relative <img> src resolved against response.url (post-redirect), not original URL."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    mock_vision_cfg.return_value = _VISION_CFG
    mock_vision_call.return_value = _FIGURE_RESPONSE

    html = "<html><head><title>Redirected</title></head><body><p>" + "x" * 300 + '</p><img src="fig.png"></body></html>'
    # Original URL was example.com/old/page, redirected to example.com/new/page
    http_requests.handlers["example.com"] = _by_path(
        {
            "/old/page": _respond(301, headers={"Location": "https://example.com/new/page"}),
            "/new/page": _respond(html=html),
            "/new/fig.png": _respond(content=_make_test_png()),
        }
    )

    ingest_url(conn, "https://example.com/old/page")

    # The image was fetched at the URL resolved against the post-redirect URL
    assert "https://example.com/new/fig.png" in http_requests.urls()


# --- duplicate detection by content hash (issue #59, task 10) ---


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_detects_duplicate_by_hash(tmp_path):
    """If a file with same content hash exists under a different path, return info."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md1 = tmp_path / "dir1" / "paper.md"
    md1.parent.mkdir()
    md1.write_text("Identical content.\n")
    ingest_file(conn, md1)
    register_paper(conn, "Paper A", source_uri=str(md1.resolve()))

    # Copy same content to different path
    md2 = tmp_path / "dir2" / "paper.md"
    md2.parent.mkdir()
    md2.write_text("Identical content.\n")
    result = ingest_file(conn, md2)

    # Chunks are deduplicated by content_hash, so no new chunks added
    assert result["chunks_added"] == 0
    assert result["chunks_skipped"] >= 1
    assert result["duplicate_of_paper_id"] is not None


# ---------------------------------------------------------------------------
# PDF markdown extraction tests (Phase 2, issue #60)
# ---------------------------------------------------------------------------


_SIMPLE_PAGES = [
    (1, "## Introduction\nThis paper presents a novel approach.\n"),
    (2, "## Methods\nWe used a transformer architecture.\n"),
]


def _parsed(pages):
    """The parser's child answers *pages*; tests/test_pdf_parser.py covers the child itself."""
    return patch("knowledge_base.ingest.parse_pdf", return_value=pages)


def _parsed_but(pages, unparsed):
    """The parser gives *pages*, and gave up those of *unparsed*."""

    def parse(_path, _image_dir, given_up):
        given_up.update(unparsed)
        return pages

    return patch("knowledge_base.ingest.parse_pdf", side_effect=parse)


def _pages_named(conn) -> dict[str, list[int] | None]:
    rows = conn.execute("SELECT content, metadata FROM passages ORDER BY chunk_index")
    return {row["content"].split("\n")[0]: json.loads(row["metadata"]).get("unparsed_pages") for row in rows}


@pytest.mark.usefixtures("stub_document_embedder")
def test_unparsed_pages_are_named_in_the_result_and_in_their_passages(kb_conn, tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    pages = [(1, "## One\n" + "first " * 60), (2, "## Two\n" + "second " * 60), (3, "## Three\n" + "third " * 60)]
    with _parsed_but(pages, {2: 12100}):
        (first,) = ingest_directory(kb_conn, tmp_path)
        again = [reingest_file(kb_conn, pdf) for _ in range(2)]

    for result in (first, *again):
        assert result["unparsed_pages"] == {"2": {"text_left_out": 12100}}
    assert [(result["chunks_added"], result["chunks_deleted"]) for result in again] == [(0, 0)] * 2
    assert _pages_named(kb_conn) == {"## One": None, "## Two": [2], "## Three": None}


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("unparsed", [1, 2])
def test_a_passage_on_a_parsed_and_an_unparsed_page_names_the_second(kb_conn, tmp_path, unparsed):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    same = "## Same\n" + "words " * 60
    with _parsed_but([(1, same), (2, same)], {unparsed: 0}):
        ingest_file(kb_conn, pdf)

    assert _pages_named(kb_conn) == {"## Same": [unparsed]}


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_pdf_parsed_whole_says_nothing_of_unparsed_pages(kb_conn, tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    with _parsed(_SIMPLE_PAGES):
        result = ingest_file(kb_conn, pdf)

    assert "unparsed_pages" not in result
    assert set(_pages_named(kb_conn).values()) == {None}
    before = [row[0] for row in kb_conn.execute("SELECT content_hash FROM passages ORDER BY chunk_index")]
    with _parsed_but(_SIMPLE_PAGES, {2: 0}):  # the notice is metadata: it changes no passage, and reaches a stored one
        again = ingest_file(kb_conn, pdf)
    assert again["chunks_added"] == 0 and again["unparsed_pages"] == {"2": {"text_left_out": 0}}
    assert _pages_named(kb_conn) == {"## Introduction": None, "## Methods": [2]}
    assert [row[0] for row in kb_conn.execute("SELECT content_hash FROM passages ORDER BY chunk_index")] == before


@pytest.mark.usefixtures("stub_document_embedder")
def test_an_unparsed_page_whose_text_a_page_file_gives_is_not_named(kb_conn, tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    page_file = {"pdf_sha256": hashlib.sha256(pdf.read_bytes()).hexdigest(), "reader": "r", "pages": {"1": "Read."}}
    (tmp_path / "paper.pdf.pages.json").write_text(json.dumps(page_file))
    with _parsed_but([(1, "f\ufffdx"), (2, "## Two\nwords")], {1: 3, 2: 0}):
        result = ingest_file(kb_conn, pdf)

    assert result["page_text"]["used"] == [1] and result["unparsed_pages"] == {"2": {"text_left_out": 0}}


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize(("limit", "pieces"), [(10_000, 1), (200, 2)])
def test_the_label_of_a_table_is_stored_with_it(kb_conn, tmp_path, monkeypatch, limit, pieces):
    """#819. A table over the embedder's input limit is still cut: the label is in its first piece."""
    prose, table = "The opening keeps the large grains. " * 30, "|A|B|\n|---|---|\n" + "|x|1|\n" * 40
    page = f"## Results\n\n{prose}\n\nMean reversion predictor\n\n{table}\n{prose}"
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    monkeypatch.setattr(
        "knowledge_base.ingest._bounded_chunks",
        lambda _conn, texts, _resplit=False: [[(i, t[i : i + limit]) for i in range(0, len(t), limit)] for t in texts],
    )
    with _parsed([(1, page), (2, prose), (3, prose)]):
        ingest_file(kb_conn, pdf)

    rows = kb_conn.execute("SELECT content FROM passages ORDER BY chunk_index")
    stored = [row["content"] for row in rows if "|x|" in row["content"]]
    assert len(stored) == pieces
    assert stored[0].startswith("Mean reversion predictor\n\n|A|B|")


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_pdf_uses_markdown_chunks(tmp_path):
    """End-to-end: ingest a PDF → chunks have markdown structure + metadata."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")

    with _parsed(_SIMPLE_PAGES):
        result = ingest_file(conn, pdf, source_type="pdf")

    assert result["chunks_added"] >= 1

    rows = conn.execute("SELECT content, metadata FROM passages WHERE source_type = 'pdf'").fetchall()
    assert len(rows) >= 1
    # At least one chunk should start with a heading
    assert any(r["content"].startswith("##") for r in rows)
    # Metadata should contain extractor tag
    for r in rows:
        meta = json.loads(r["metadata"])
        assert "extractor" in meta
        assert meta["extractor"].startswith("pymupdf4llm")


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_pdf_uses_markdown(tmp_path):
    """Reingest produces markdown-aware chunks for PDFs."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")

    with _parsed(_SIMPLE_PAGES):
        ingest_file(conn, pdf, source_type="pdf")
    with _parsed([(1, "## Abstract\n" + "Another edition of the paper. " * 20)]):
        result = reingest_file(conn, pdf)

    assert result["chunks_added"] >= 1
    assert result["chunks_deleted"] >= 1

    rows = conn.execute("SELECT metadata FROM passages WHERE source_type = 'pdf'").fetchall()
    for r in rows:
        meta = json.loads(r["metadata"])
        assert "extractor" in meta


@pytest.mark.usefixtures("stub_document_embedder")
def test_pdf_chunk_metadata_extractor(tmp_path):
    """PDF chunk metadata includes extractor version and page numbers."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")

    with _parsed(_SIMPLE_PAGES):
        ingest_file(conn, pdf, source_type="pdf")

    rows = conn.execute("SELECT metadata FROM passages WHERE source_type = 'pdf'").fetchall()
    assert len(rows) >= 1
    for r in rows:
        meta = json.loads(r["metadata"])
        assert meta["extractor"] == f"pymupdf4llm@{version('pymupdf4llm')}"
        assert "pages" in meta
        assert isinstance(meta["pages"], list)


def test_pdf_image_dir_content_hash(tmp_path):
    """pdf_image_dir uses content hash, so different content → different dirs."""
    pdf_a = tmp_path / "paper.pdf"
    pdf_a.write_bytes(b"%PDF content A")
    pdf_b = tmp_path / "paper2.pdf"
    pdf_b.write_bytes(b"%PDF content B")

    dir_a = pdf_image_dir(pdf_a)
    dir_b = pdf_image_dir(pdf_b)
    assert dir_a != dir_b

    # Same content, different filename → same hash prefix
    pdf_c = tmp_path / "copy.pdf"
    pdf_c.write_bytes(b"%PDF content A")
    dir_c = pdf_image_dir(pdf_c)
    # Hash part should match but stem differs
    assert dir_a.parent.name != dir_c.parent.name  # different stems
    # But both contain the same hash substring
    hash_a = dir_a.parent.name.split("_")[-1]
    hash_c = dir_c.parent.name.split("_")[-1]
    assert hash_a == hash_c


# --- Session ID tests ---


def _sessions(conn, document: Path | str) -> list[str]:
    uri = document if isinstance(document, str) else document.resolve().as_posix()
    rows = conn.execute("SELECT session_id FROM document_sessions WHERE source_uri = ? ORDER BY session_id", (uri,))
    return [r[0] for r in rows]


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_file_with_session_id(tmp_path):
    """ingest_file records the session of the document."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "doc.md"
    md.write_text("Hello world from session test")

    result = ingest_file(conn, md, session_id="test-session-42")
    assert result["chunks_added"] >= 1

    assert _sessions(conn, md) == ["test-session-42"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_file_without_session_id(tmp_path):
    """Omitting session_id records none."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "doc.md"
    md.write_text("No session content here")

    ingest_file(conn, md)

    assert _sessions(conn, md) == []


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_directory_shares_session_id(tmp_path):
    """All files in a directory ingest share the same session_id."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("Document A content for session")
    (docs / "b.md").write_text("Document B content for session")

    ingest_directory(conn, docs)

    (shared,) = _sessions(conn, docs / "a.md")  # auto-generated UUID
    assert _sessions(conn, docs / "b.md") == [shared]


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_directory_explicit_session_id(tmp_path):
    """Caller-provided session_id is used instead of auto-generated UUID."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "a.md").write_text("Document A explicit session")
    (docs / "b.md").write_text("Document B explicit session")

    ingest_directory(conn, docs, session_id="my-custom-session")

    assert _sessions(conn, docs / "a.md") == _sessions(conn, docs / "b.md") == ["my-custom-session"]


@pytest.mark.parametrize(
    ("extensions", "stored"),
    [(None, ["notes.md", "sub/deep/paper.txt"]), ({".py"}, ["sub/code.py"])],
    ids=["default", "given"],
)
def test_ingest_directory_stores_every_matching_file_at_any_depth(
    kb_conn, stub_document_embedder, tmp_path, extensions, stored
):
    docs = tmp_path / "docs"
    for name in ("notes.md", "sub/deep/paper.txt", "sub/code.py", "sheet.csv"):
        (docs / name).parent.mkdir(parents=True, exist_ok=True)
        (docs / name).write_text(f"value = 'the text of {name}'")

    results = ingest_directory(kb_conn, docs, extensions=extensions)

    files = [(docs / name).resolve() for name in stored]
    found = [r["source_uri"] for r in kb_conn.execute("SELECT DISTINCT source_uri FROM passages ORDER BY source_uri")]
    assert found == [r["file"] for r in results] == [f.as_posix() for f in files]


def test_an_ingest_embeds_its_passages_and_nothing_else(kb_conn, stub_document_embedder, tmp_path):
    first, folder = tmp_path / "first.md", tmp_path / "papers"
    folder.mkdir()
    first.write_text("A note on erosions.")
    for name in ("a.md", "b.md"):
        (folder / name).write_text(f"What {name} says of openings.")

    ingest_file(kb_conn, first)
    ingest_directory(kb_conn, folder)
    first.write_text("A note on dilations.")
    reingest_file(kb_conn, first)

    assert stub_document_embedder == [
        "A note on erosions.",
        "What a.md says of openings.",
        "What b.md says of openings.",
        "A note on dilations.",
    ]


# --- a file that is not text (#436) ---

_WORD_FILE = b"PK\x03\x04\x14\x00\x00\x00\x08\x00 word/document.xml"


@pytest.mark.parametrize("content", [_WORD_FILE, "A note.".encode("utf-16")], ids=["binary", "utf-16"])
def test_a_file_that_is_not_text_is_refused(kb_conn, stub_document_embedder, tmp_path, content):
    path = tmp_path / "report.docx"
    path.write_bytes(content)

    with pytest.raises(NotTextError, match=r"report\.docx is not UTF-8 text"):
        ingest_file(kb_conn, path)

    assert kb_conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0


def test_a_file_that_is_not_text_does_not_stop_its_directory(kb_conn, stub_document_embedder, tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.txt").write_bytes(_WORD_FILE)
    (tmp_path / "docs" / "b.txt").write_text("A note.")

    refused, stored = ingest_directory(kb_conn, tmp_path / "docs")

    assert "a.txt is not UTF-8 text" in refused["error"]
    assert (stored["chunks_added"], "error" in stored) == (1, False)


# --- the sessions a document was ingested in (#139) ---


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_file_dedup_records_session(tmp_path):
    """When chunks are deduped, the new session is still recorded."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    test_file = tmp_path / "a.md"
    test_file.write_text("# Hello\n\nSome content here for testing.")

    # First ingest — creates chunks with session-1
    r1 = ingest_file(conn, test_file, session_id="session-1")
    assert r1["chunks_added"] > 0

    # Second ingest — same content, different session
    r2 = ingest_file(conn, test_file, session_id="session-2")
    assert r2["chunks_added"] == 0  # All deduped
    assert r2["chunks_skipped"] > 0

    assert _sessions(conn, test_file) == ["session-1", "session-2"]


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.usefixtures("fake_page")
def test_ingest_url_dedup_records_session(tmp_path):
    """When URL chunks are deduped, the new session is still recorded."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    url = "https://example.com/test"
    r1 = ingest_url(conn, url, session_id="ws-1")
    assert r1["chunks_added"] > 0

    r2 = ingest_url(conn, url, session_id="ws-2")
    assert r2["chunks_added"] == 0
    assert r2["chunks_skipped"] > 0

    assert _sessions(conn, url) == ["ws-1", "ws-2"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_preserves_historical_sessions(tmp_path):
    """reingest_file preserves session associations from prior ingestions."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    test_file = tmp_path / "a.md"
    test_file.write_text("# Original\n\nOriginal content here.")
    ingest_file(conn, test_file, session_id="sess-1")

    ingest_file(conn, test_file, session_id="sess-2")

    # Reingest with modified content
    test_file.write_text("# Updated\n\nUpdated content here.")
    result = reingest_file(conn, test_file, session_id="sess-3")
    assert result["chunks_added"] > 0

    assert _sessions(conn, test_file) == ["sess-1", "sess-2", "sess-3"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_multi_session_dedup_co_occurrence(tmp_path):
    """End-to-end: deduped chunks still produce correct co-occurrence counts."""
    from knowledge_base.db import co_occurrence_pairs

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    a = tmp_path / "a.md"
    b = tmp_path / "b.md"
    a.write_text("# Paper A\n\nContent of paper A.")
    b.write_text("# Paper B\n\nContent of paper B.")

    # Session 1: ingest both files
    ingest_file(conn, a, session_id="s1")
    ingest_file(conn, b, session_id="s1")

    # Session 2: re-ingest same files (all deduped)
    r_a = ingest_file(conn, a, session_id="s2")
    r_b = ingest_file(conn, b, session_id="s2")
    assert r_a["chunks_skipped"] > 0
    assert r_b["chunks_skipped"] > 0

    # co_occurrence should see 2 shared sessions for (a, b)
    pairs = co_occurrence_pairs(conn, min_sessions=1)
    assert len(pairs) == 1
    assert pairs[0]["co_sessions"] == 2

    # min_sessions=2 should still include them
    pairs_2 = co_occurrence_pairs(conn, min_sessions=2)
    assert len(pairs_2) == 1

    # min_sessions=3 should exclude them
    pairs_3 = co_occurrence_pairs(conn, min_sessions=3)
    assert len(pairs_3) == 0


@pytest.mark.usefixtures("stub_document_embedder")
def test_embed_failure_does_not_leave_orphan_session_rows(tmp_path):
    """A file ingest whose embedder fails records neither its session nor its new chunks (#180)."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    test_file = tmp_path / "doc.md"
    chunk_a = "# Shared Section\n\n" + ("Existing content. " * 120)
    test_file.write_text(chunk_a + "\n\n# Original Section\n\n" + ("Original content. " * 120))
    r1 = ingest_file(conn, test_file, session_id="session-1")
    assert r1["chunks_added"] >= 2, f"Expected >=2 chunks, got {r1['chunks_added']}"

    # Keep the first chunks (deduped), replace the rest (new chunks)
    test_file.write_text(chunk_a + "\n\n# Brand New Section\n\n" + ("Completely new content. " * 120))
    with (
        patch("knowledge_base.ingest._embed_with_config", side_effect=RuntimeError("Ollama down")),
        pytest.raises(RuntimeError, match="Ollama down"),
    ):
        ingest_file(conn, test_file, session_id="session-2")

    assert _sessions(conn, test_file) == ["session-1"]
    total_chunks = conn.execute("SELECT COUNT(*) as cnt FROM chunks").fetchone()["cnt"]
    assert total_chunks == r1["chunks_added"], "Chunks leaked from failed embed call"


# --- chunk_strategy dispatch tests ---


def test_get_chunk_strategy_default(tmp_path):
    """No config row returns 'mechanical'."""
    from knowledge_base.ingest import _get_chunk_strategy

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    conn.execute("CREATE TABLE IF NOT EXISTS config (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.commit()
    assert _get_chunk_strategy(conn) == "mechanical"


def test_get_chunk_strategy_reads_config(tmp_path):
    """Config set to 'semantic' returns 'semantic'."""
    from knowledge_base.ingest import _get_chunk_strategy

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)
    conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('chunk_strategy', 'semantic')")
    conn.commit()
    assert _get_chunk_strategy(conn) == "semantic"


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_file_mechanical_default(tmp_path):
    """Default config: chunks have chunk_strategy='mechanical'."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md = tmp_path / "doc.md"
    md.write_text("Simple content for mechanical test")

    ingest_file(conn, md)

    rows = conn.execute(
        "SELECT chunk_strategy FROM passages WHERE source_uri = ?",
        (str(md.resolve()),),
    ).fetchall()
    assert len(rows) >= 1
    assert all(r["chunk_strategy"] == "mechanical" for r in rows)


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_file_semantic_nonpdf(tmp_path):
    """Config 'semantic' with non-PDF file still uses mechanical chunking."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)
    conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('chunk_strategy', 'semantic')")
    conn.commit()

    md = tmp_path / "doc.md"
    md.write_text("Non-PDF content stays mechanical")

    ingest_file(conn, md)

    rows = conn.execute(
        "SELECT chunk_strategy FROM passages WHERE source_uri = ?",
        (str(md.resolve()),),
    ).fetchall()
    assert len(rows) >= 1
    assert all(r["chunk_strategy"] == "mechanical" for r in rows)


# --- Zero-norm embedding handling (#150) ---


def _fake_embed_with_zero(texts, model="bge-m3", expected_dim=None, **_kwargs):
    """Return None for the second text to simulate a zero-norm embedding."""
    dim = expected_dim if expected_dim is not None else TEST_EMBED_DIM
    result = []
    for i, _ in enumerate(texts):
        if i == 1:
            result.append(None)
        else:
            result.append([0.1] * dim)
    return result


def test_ingest_skips_vec_for_none_embedding(tmp_path, stub_document_embedder):
    """Chunks with None embeddings get FTS-indexed but no vec row."""
    stub_document_embedder.answer = _fake_embed_with_zero
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    md_file = tmp_path / "multi.md"
    # Each section needs >1000 chars to force separate chunks
    md_file.write_text(
        "# Section A\n\n" + "First chunk content. " * 80 + "\n\n"
        "# Section B\n\n" + "Second chunk zero-norm. " * 80 + "\n\n"
        "# Section C\n\n" + "Third chunk content ok. " * 80 + "\n"
    )

    ingest_file(conn, md_file)

    # All chunks should be in FTS (text table)
    chunk_count = conn.execute("SELECT COUNT(*) as c FROM chunks").fetchone()["c"]
    assert chunk_count >= 3

    # But vec table should have one fewer entry than chunks
    vec_count = conn.execute("SELECT COUNT(*) as c FROM chunks_vec").fetchone()["c"]
    assert vec_count == chunk_count - 1


# ---------------------------------------------------------------------------
# Phase 3: per-element canvas/SVG screenshot capture (#132)
# ---------------------------------------------------------------------------


class TestElementCapture:
    """Phase 3: per-element canvas/SVG screenshot capture."""

    def test_render_with_browser_produces_element_captures(self, tmp_path):
        """_render_with_browser returns element captures when present."""
        import json as _json

        elements_manifest = [
            {"file": "element_0.png", "tag": "canvas", "width": 400, "height": 300},
        ]

        def _fake_subprocess_run(cmd, **kwargs):
            out_dir = Path(cmd[3])  # 4th arg is output_dir
            (out_dir / "page.html").write_text("<html></html>")
            (out_dir / "screenshot.png").write_bytes(b"\x89PNG fake")
            (out_dir / "elements.json").write_text(_json.dumps(elements_manifest))
            (out_dir / "element_0.png").write_bytes(_make_test_png(400, 300))
            return MagicMock(returncode=0)

        with (
            patch(
                "knowledge_base.web._find_venv_python",
                return_value=Path("/usr/bin/python3"),
            ),
            patch(
                "knowledge_base.web.subprocess.run",
                side_effect=_fake_subprocess_run,
            ),
        ):
            result = _render_with_browser("https://example.com", {"venv": "/fake", "mode": "local"})

        assert result is not None
        assert result["element_captures"] == [
            {
                "path": result["tmpdir"] / "element_0.png",
                "tag": "canvas",
                "width": 400,
                "height": 300,
            },
        ]

    @pytest.mark.parametrize("manifest", [b"[{", b'[{"tag": "canvas"}]', b"null", b"\xff"])
    def test_an_unreadable_manifest_is_not_an_empty_one(self, manifest):
        """None keeps the stored element figures, where an empty list would remove them (#410)."""

        def _fake_subprocess_run(cmd, **_kwargs):
            (Path(cmd[3]) / "page.html").write_text("<html></html>")
            (Path(cmd[3]) / "elements.json").write_bytes(manifest)

        with (
            patch("knowledge_base.web._find_venv_python", return_value=Path("/usr/bin/python3")),
            patch("knowledge_base.web.subprocess.run", side_effect=_fake_subprocess_run),
        ):
            result = _render_with_browser("https://example.com", {"venv": "/fake", "mode": "local"})

        assert result is not None
        shutil.rmtree(result["tmpdir"])
        assert result["element_captures"] is None

    @pytest.mark.usefixtures("stub_document_embedder")
    @patch("knowledge_base.vision._vision_call")
    @patch("knowledge_base.vision._get_vision_config")
    def test_extract_element_captures_basic(self, mock_vision_cfg, mock_vision_call, tmp_path):
        """Per-element captures are sent to vision and stored as figure chunks."""
        mock_vision_cfg.return_value = {
            "base_url": "http://localhost:11434",
            "model": "gemma3:27b",
        }
        mock_vision_call.return_value = [
            {
                "description": "An interactive D3.js bar chart showing quarterly revenue.",
                "figure_type": "chart",
                "title": "Quarterly Revenue",
            }
        ]

        db_path = tmp_path / "test.db"
        conn = get_connection(db_path)
        init_schema(conn)
        png_bytes = _make_test_png(400, 300)
        capture_path = tmp_path / "element_0.png"
        capture_path.write_bytes(png_bytes)

        captures = [{"path": capture_path, "tag": "canvas", "width": 400, "height": 300}]

        from knowledge_base.web import _extract_element_captures

        count = _extract_element_captures(conn, "https://example.com/dashboard", captures)

        assert count == 1
        row = conn.execute("SELECT * FROM passages WHERE source_type = 'figure' AND chunk_index >= 3000000").fetchone()
        assert row is not None
        meta = json.loads(row["metadata"])
        assert meta["figure_type"] == "chart"
        assert meta["element_tag"] == "canvas"
        assert "D3.js bar chart" in row["content"]

    @pytest.mark.usefixtures("stub_document_embedder")
    @patch("knowledge_base.vision._vision_call")
    @patch("knowledge_base.vision._get_vision_config")
    def test_extract_element_captures_chunk_count_matches_per_row(self, mock_vision_cfg, mock_vision_call, tmp_path):
        """#392: _extract_element_captures batches the chunk_count bump across N captures."""
        mock_vision_cfg.return_value = {"base_url": "http://localhost:11434", "model": "gemma3:27b"}
        # One vision call per capture; distinct descriptions to avoid content-hash dedup.
        mock_vision_call.side_effect = [
            [{"description": f"Element {i} chart.", "figure_type": "chart", "title": f"E{i}"}] for i in range(2)
        ]

        conn = get_connection(tmp_path / "test.db")
        init_schema(conn)
        captures = []
        for i in range(2):
            p = tmp_path / f"element_{i}.png"
            p.write_bytes(_make_test_png(400, 300))
            captures.append({"path": p, "tag": "canvas", "width": 400, "height": 300})

        from knowledge_base.web import _extract_element_captures

        start = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]
        count = _extract_element_captures(conn, "https://example.com/dashboard", captures)
        assert count == 2

        active = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]
        assert active == start + count
        vec_rows = conn.execute("SELECT COUNT(*) AS n FROM chunks_vec").fetchone()["n"]
        assert active == vec_rows

    @pytest.mark.usefixtures("stub_document_embedder")
    @patch("knowledge_base.vision._vision_call")
    @patch("knowledge_base.vision._get_vision_config")
    @patch("knowledge_base.web.is_private_ip", return_value=False)
    @patch("knowledge_base.web._render_with_browser")
    @patch("knowledge_base.web._get_browser_config")
    def test_ingest_url_extracts_element_captures(
        self,
        mock_browser_cfg,
        mock_render,
        _mock_ip,
        mock_vision_cfg,
        mock_vision_call,
        http_requests,
        tmp_path,
    ):
        """ingest_url processes element captures from browser rendering."""
        mock_vision_cfg.return_value = {
            "base_url": "http://localhost:11434",
            "model": "gemma3:27b",
        }
        mock_vision_call.return_value = [
            {
                "description": "A D3 scatter plot of gene expression levels.",
                "figure_type": "chart",
                "title": "Expression Scatter",
            }
        ]

        # The page has minimal content (triggers browser fallback)
        http_requests.handlers["example.com"] = _respond(html="<html><body>short</body></html>")

        mock_browser_cfg.return_value = {"venv": "/fake", "mode": "local"}

        # Browser render returns element captures
        tmpdir = tmp_path / "browser_out"
        tmpdir.mkdir()
        capture_png = tmpdir / "element_0.png"
        capture_png.write_bytes(_make_test_png(500, 400))

        mock_render.return_value = {
            "html": "<html><canvas width='500' height='400'></canvas></html>",
            "screenshot_path": None,
            "final_url": "https://example.com/viz",
            "tmpdir": tmpdir,
            "element_captures": [
                {"path": capture_png, "tag": "canvas", "width": 500, "height": 400},
            ],
        }

        db_path = tmp_path / "test.db"
        conn = get_connection(db_path)
        init_schema(conn)

        result = ingest_url(conn, "https://example.com/viz")

        assert result["figures_extracted"] >= 1
        row = conn.execute("SELECT * FROM passages WHERE source_type = 'figure' AND chunk_index >= 3000000").fetchone()
        assert row is not None
        assert "scatter plot" in row["content"].lower()

    @patch(
        "knowledge_base.vision._get_vision_config",
        side_effect=RuntimeError("no vision"),
    )
    def test_extract_element_captures_no_vision(self, _mock_cfg, tmp_path):
        """Returns 0 when vision is not configured."""
        db_path = tmp_path / "test.db"
        conn = get_connection(db_path)
        init_schema(conn)
        from knowledge_base.web import _extract_element_captures

        count = _extract_element_captures(
            conn,
            "https://x.com",
            [
                {
                    "path": tmp_path / "x.png",
                    "tag": "canvas",
                    "width": 100,
                    "height": 100,
                }
            ],
        )
        assert count == 0

    def test_extract_element_captures_empty_list(self, tmp_path):
        """Returns 0 for empty captures list."""
        db_path = tmp_path / "test.db"
        conn = get_connection(db_path)
        init_schema(conn)
        from knowledge_base.web import _extract_element_captures

        count = _extract_element_captures(conn, "https://x.com", [])
        assert count == 0

    @pytest.mark.usefixtures("stub_document_embedder")
    @patch("knowledge_base.vision._vision_call")
    @patch("knowledge_base.vision._get_vision_config")
    def test_extract_element_captures_stale_cleanup(self, mock_vision_cfg, mock_vision_call, tmp_path):
        """Re-extraction deletes stale element-capture chunks."""
        mock_vision_cfg.return_value = {
            "base_url": "http://localhost:11434",
            "model": "gemma3:27b",
        }
        mock_vision_call.return_value = [{"description": "Old chart.", "figure_type": "chart", "title": "Old"}]

        db_path = tmp_path / "test.db"
        conn = get_connection(db_path)
        init_schema(conn)
        png = tmp_path / "el.png"
        png.write_bytes(_make_test_png(200, 200))

        from knowledge_base.web import _extract_element_captures

        _extract_element_captures(
            conn,
            "https://x.com",
            [{"path": png, "tag": "canvas", "width": 200, "height": 200}],
        )
        old_count = conn.execute("SELECT COUNT(*) as c FROM passages WHERE chunk_index >= 3000000").fetchone()["c"]
        assert old_count == 1

        # Re-extract with new description
        mock_vision_call.return_value = [
            {
                "description": "New chart with updated data.",
                "figure_type": "chart",
                "title": "New",
            }
        ]
        _extract_element_captures(
            conn,
            "https://x.com",
            [{"path": png, "tag": "canvas", "width": 200, "height": 200}],
        )
        rows = conn.execute("SELECT content FROM passages WHERE chunk_index >= 3000000").fetchall()
        assert len(rows) == 1
        assert "New chart" in rows[0]["content"]

    @pytest.mark.usefixtures("stub_document_embedder")
    @patch("knowledge_base.vision._vision_call")
    @patch("knowledge_base.vision._get_vision_config")
    def test_extract_element_captures_svg(self, mock_vision_cfg, mock_vision_call, tmp_path):
        """SVG elements use svg_capture figure_type when vision returns empty type."""
        mock_vision_cfg.return_value = {
            "base_url": "http://localhost:11434",
            "model": "gemma3:27b",
        }
        mock_vision_call.return_value = [{"description": "An SVG flow diagram.", "figure_type": "", "title": "Flow"}]

        db_path = tmp_path / "test.db"
        conn = get_connection(db_path)
        init_schema(conn)
        png = tmp_path / "el.png"
        png.write_bytes(_make_test_png(300, 200))

        from knowledge_base.web import _extract_element_captures

        _extract_element_captures(
            conn,
            "https://x.com",
            [{"path": png, "tag": "svg", "width": 300, "height": 200}],
        )
        meta = json.loads(
            conn.execute("SELECT metadata FROM passages WHERE chunk_index >= 3000000").fetchone()["metadata"]
        )
        assert meta["figure_type"] == "svg_capture"
        assert meta["element_tag"] == "svg"

    def test_extract_element_captures_missing_png(self, tmp_path):
        """Skips captures whose PNG file does not exist."""
        db_path = tmp_path / "test.db"
        conn = get_connection(db_path)
        init_schema(conn)
        from knowledge_base.web import _extract_element_captures

        with patch(
            "knowledge_base.vision._get_vision_config",
            return_value={
                "base_url": "http://localhost:11434",
                "model": "gemma3:27b",
            },
        ):
            count = _extract_element_captures(
                conn,
                "https://x.com",
                [
                    {
                        "path": tmp_path / "nonexistent.png",
                        "tag": "canvas",
                        "width": 200,
                        "height": 200,
                    }
                ],
            )
        assert count == 0


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_intra_document_duplicate_chunks(tmp_path, monkeypatch):
    """Two identical chunks in ONE document dedup-skip instead of crashing (#553).

    Real PDFs produce this (repeated boilerplate page content); the dedup pass
    only checked existing DB rows, so the second in-batch duplicate hit the
    chunks.content_hash UNIQUE constraint.
    """
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    f = tmp_path / "dup.txt"
    f.write_text("placeholder — chunks are injected below")
    monkeypatch.setattr(
        "knowledge_base.ingest._chunk_text",
        lambda text: ["identical chunk body", "identical chunk body", "unique chunk body"],
    )

    result = ingest_file(conn, f, session_id="dupsess")

    assert result["chunks_added"] == 2
    assert result["chunks_skipped"] == 1
    n_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert n_chunks == 2
    # vec rows must stay in lockstep with chunk rows
    n_vec = conn.execute("SELECT COUNT(*) FROM chunks_vec").fetchone()[0]
    assert n_vec == 2
    # positional indices are preserved (gap where the duplicate sat) — downstream
    # consumers order by chunk_index, so gaps are coherent
    indices = [r[0] for r in conn.execute("SELECT chunk_index FROM passages ORDER BY chunk_index")]
    assert indices == [0, 2]
    assert _sessions(conn, f) == ["dupsess"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_intra_batch_duplicate_of_existing_chunk(tmp_path, monkeypatch):
    """In-batch duplicates of an already-persisted chunk: the document holds it once (#553 review)."""
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    first = tmp_path / "first.txt"
    first.write_text("seed")
    monkeypatch.setattr("knowledge_base.ingest._chunk_text", lambda text: ["persisted chunk body"])
    ingest_file(conn, first)

    second = tmp_path / "second.txt"
    second.write_text("dup twice against existing")
    monkeypatch.setattr(
        "knowledge_base.ingest._chunk_text",
        lambda text: ["persisted chunk body", "persisted chunk body", "fresh body"],
    )
    result = ingest_file(conn, second, session_id="sess2")

    assert result["chunks_added"] == 1
    assert result["chunks_skipped"] == 2
    # held once, at its first index, despite two repeats
    rows = conn.execute(
        "SELECT chunk_index, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
        (second.resolve().as_posix(),),
    )
    assert [tuple(r) for r in rows] == [(0, "persisted chunk body"), (2, "fresh body")]


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_intra_document_duplicate_chunks(tmp_path, monkeypatch):
    """Reingest of a doc with intra-document duplicate chunks must not crash (#553 review).

    Reingest once bypassed the batch-hash guard, so the second in-document duplicate hit
    the chunks.content_hash UNIQUE constraint and aborted the whole reingest. The
    intra-batch collapse runs on every path.
    """
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    f = tmp_path / "dup.txt"
    f.write_text("placeholder — chunks are injected below")
    monkeypatch.setattr("knowledge_base.ingest._chunk_text", lambda text: ["original body"])
    ingest_file(conn, f)

    # Reingest with intra-document duplicates (old chunks are deleted first, so the
    # crash is purely the in-batch duplicate, not a collision with a persisted row).
    monkeypatch.setattr(
        "knowledge_base.ingest._chunk_text",
        lambda text: ["identical chunk body", "identical chunk body", "unique chunk body"],
    )
    result = reingest_file(conn, f)

    assert result["chunks_added"] == 2  # duplicate collapsed, not crashed
    n_chunks = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    assert n_chunks == 2
    # vec rows must stay in lockstep with chunk rows
    n_vec = conn.execute("SELECT COUNT(*) FROM chunks_vec").fetchone()[0]
    assert n_vec == 2


@pytest.mark.usefixtures("stub_document_embedder")
def test_reingest_rolls_back_on_midway_failure(tmp_path, monkeypatch):
    """A failure after the new chunks are stored must roll back, not leave half a document (#554 review).

    On a persistent thread-local connection with no autocommit, a mid-reingest exception used to leave a
    dirty transaction that the next successful write would commit.
    """
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    f = tmp_path / "doc.txt"
    f.write_text("placeholder — chunks are injected below")
    monkeypatch.setattr("knowledge_base.ingest._chunk_text", lambda text: ["alpha body", "beta body"])
    ingest_file(conn, f)
    assert conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 2

    # Force a failure once "gamma body" is stored, before "beta body" is let go.
    monkeypatch.setattr("knowledge_base.ingest._chunk_text", lambda text: ["alpha body", "gamma body"])

    def _boom(*_args, **_kwargs):
        raise RuntimeError("simulated mid-reingest failure")

    monkeypatch.setattr("knowledge_base.ingest.release_chunks", _boom)

    with pytest.raises(RuntimeError, match="simulated mid-reingest failure"):
        reingest_file(conn, f)

    # The insert rolled back: the original chunks and vec rows survive intact.
    rows = [r["content"] for r in conn.execute("SELECT content FROM passages ORDER BY chunk_index")]
    assert rows == ["alpha body", "beta body"]
    assert conn.execute("SELECT COUNT(*) FROM chunks_vec").fetchone()[0] == 2


# --- #569: vision and the browser fallback are off unless switched on ---

_ARTICLE = "<p>" + ("Attention mechanisms let a model weigh every token of its input. " * 6) + "</p>"


def _page(body: str):
    html = f"<html><head><title>T</title></head><body><article><h1>Article</h1>{body}</article></body></html>"
    return _respond(html=html)


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_url_with_vision_off_makes_no_vision_request(kb_conn, http_requests, monkeypatch):
    monkeypatch.delenv("KNOWLEDGE_BASE_VISION")
    kb_conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('vision_base_url', 'https://vision.example.test')"
    )
    kb_conn.commit()
    http_requests.handlers["page.example.test"] = _page(
        _ARTICLE + '<img src="https://img.example.test/fig.png" width="800" height="600" alt="Results chart">'
    )

    result = ingest_url(kb_conn, "https://page.example.test/article")

    assert result["figures_extracted"] == 0
    assert result["chunks_added"] >= 1
    assert http_requests.hosts() == ["page.example.test"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_url_with_the_browser_off_launches_nothing(kb_conn, http_requests, monkeypatch, tmp_path):
    from knowledge_base.web import configure_browser

    monkeypatch.delenv("KNOWLEDGE_BASE_BROWSER")
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("#!/bin/sh\n")
    (venv / "bin" / "python").chmod(0o755)
    kb_conn.execute(
        "INSERT INTO config (key, value) VALUES ('browser_mode', 'local'), ('browser_venv', ?)", (str(venv),)
    )
    kb_conn.commit()
    http_requests.handlers["page.example.test"] = _page("<div id='app'></div><script>render()</script>")

    with patch("knowledge_base.web.subprocess.run") as run:
        result = ingest_url(kb_conn, "https://page.example.test/app")

    run.assert_not_called()
    assert result["browser_rendered"] is False
    assert http_requests.hosts() == ["page.example.test"]
    with pytest.raises(ValidationError, match="KNOWLEDGE_BASE_BROWSER"):
        configure_browser(kb_conn, venv_path=str(venv))
    with pytest.raises(ValidationError, match="KNOWLEDGE_BASE_BROWSER"):
        configure_browser(kb_conn)


# --- ingest_text: the one insert-only path for text stored by content or by URL (#543) ---


def _rows(conn, source_uri):
    return conn.execute(
        "SELECT id, content, source_type, metadata FROM passages WHERE source_uri = ? ORDER BY id", (source_uri,)
    ).fetchall()


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_text_stores_chunks_under_its_source_uri(kb_conn):
    from knowledge_base.ingest import ingest_text

    text = "".join(f"passage {i} about attention and transformers. " for i in range(60))
    result = ingest_text(
        kb_conn, text, source_uri="content:///notes.md", source_type="markdown", metadata={"title": "N"}
    )

    rows = _rows(kb_conn, "content:///notes.md")
    assert result == {"chunks_added": len(rows), "chunks_skipped": 0, "revision": 1, "chunks_superseded": 0}
    assert len(rows) > 1
    assert {r["source_type"] for r in rows} == {"markdown"}
    assert {json.loads(r["metadata"])["title"] for r in rows} == {"N"}
    assert not kb_conn.in_transaction


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_text_skips_identical_text(kb_conn):
    from knowledge_base.ingest import ingest_text

    first = ingest_text(kb_conn, "a short note", source_uri="content:///a", source_type="markdown")
    again = ingest_text(kb_conn, "a short note", source_uri="content:///a", source_type="markdown")

    assert first == {"chunks_added": 1, "chunks_skipped": 0, "revision": 1, "chunks_superseded": 0}
    assert again == {"chunks_added": 0, "chunks_skipped": 1, "revision": 1, "chunks_superseded": 0}


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_text_makes_changed_text_current_and_keeps_the_original(kb_conn):
    from knowledge_base.ingest import ingest_text

    ingest_text(kb_conn, "the first version", source_uri="content:///doc", source_type="markdown")
    stored = "SELECT * FROM chunk_occurrences WHERE revision = 1"
    before = [tuple(r) for r in kb_conn.execute(stored)]
    ingest_text(kb_conn, "the second version", source_uri="content:///doc", source_type="markdown")

    assert [r["content"] for r in _rows(kb_conn, "content:///doc")] == ["the second version"]
    assert [tuple(r) for r in kb_conn.execute(stored)] == before


def test_ingest_text_stores_nothing_when_the_embedder_fails(kb_conn, stub_document_embedder):
    from knowledge_base.ingest import ingest_text

    def _down(*_args, **_kwargs):
        raise httpx.ConnectError("connection refused")

    stub_document_embedder.answer = _down
    with pytest.raises(httpx.ConnectError):
        ingest_text(kb_conn, "text " * 500, source_uri="content:///x", source_type="markdown", session_id="s")

    assert kb_conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
    assert kb_conn.execute("SELECT COUNT(*) FROM document_sessions").fetchone()[0] == 0
    assert not kb_conn.in_transaction


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_text_stores_repeated_chunks_once(kb_conn):
    from knowledge_base.ingest import ingest_text

    text = "word " * 1000  # period 5: the fixed windows at 0, 800, 1600, ... are identical
    chunks = _chunk_text(text)
    distinct = len(set(chunks))
    assert distinct < len(chunks)

    result = ingest_text(kb_conn, text, source_uri="content:///rep", source_type="markdown")

    assert (result["chunks_added"], result["chunks_skipped"]) == (distinct, len(chunks) - distinct)
    assert len(_rows(kb_conn, "content:///rep")) == distinct
    assert not kb_conn.in_transaction


@pytest.mark.usefixtures("stub_document_embedder")
def test_ingest_text_rolls_back_a_failed_write(kb_conn):
    import knowledge_base.ingest as ingest_mod

    real_insert = ingest_mod._insert_chunk
    calls = []

    def _fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return real_insert(*args, **kwargs)

    text = "".join(f"distinct passage number {i}. " for i in range(120))
    with patch.object(ingest_mod, "_insert_chunk", _fail_second), pytest.raises(sqlite3.OperationalError):
        ingest_mod.ingest_text(kb_conn, text, source_uri="content:///rb", source_type="markdown")

    assert not kb_conn.in_transaction
    kb_conn.commit()
    assert _rows(kb_conn, "content:///rb") == []


# ---------------------------------------------------------------------------
# Reingest over a chunk another document holds (#592)
# ---------------------------------------------------------------------------

_SHARED_FN = 'def shared_attention(query, key):\n    """Scaled dot-product attention."""\n    return query @ key\n'


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("session", [None, "s-new"])
def test_reingest_links_a_chunk_another_document_holds(kb_conn, tmp_path, session):
    """B's first function is A's; reingesting B used to insert that chunk again and fail on the UNIQUE hash."""
    a = tmp_path / "a.py"
    a.write_text(_SHARED_FN)
    b = tmp_path / "b.py"
    b.write_text(_SHARED_FN + "\n\ndef own_helper():\n    return 42\n")
    ingest_file(kb_conn, a)
    ingest_file(kb_conn, b, session_id="s-1")
    shared_id = kb_conn.execute("SELECT id FROM passages WHERE source_uri = ?", (a.resolve().as_posix(),)).fetchone()[
        "id"
    ]
    own_id = kb_conn.execute("SELECT id FROM passages WHERE source_uri = ?", (b.resolve().as_posix(),)).fetchone()["id"]
    ingest_file(kb_conn, b, session_id="s-2")
    pid = kb_conn.execute("INSERT INTO papers (title, abstract_chunk_id) VALUES ('B', ?)", (own_id,)).lastrowid
    kb_conn.execute("INSERT INTO methods (name, paper_id, chunk_id) VALUES ('shared_attention', ?, ?)", (pid, own_id))
    kb_conn.commit()

    b.write_text(_SHARED_FN + "\n\ndef own_helper():\n    return 43\n")
    reingest_file(kb_conn, b, session_id=session)

    assert set(_sessions(kb_conn, b)) == {"s-1", "s-2", session} - {None}
    assert kb_conn.execute("SELECT abstract_chunk_id FROM papers WHERE id = ?", (pid,)).fetchone()[0] == shared_id
    assert kb_conn.execute("SELECT chunk_id FROM methods WHERE paper_id = ?", (pid,)).fetchone()[0] == shared_id


# ---------------------------------------------------------------------------
# One function stores every new document; a failed file ingest stores nothing (#597)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("name", "body"), [("notes.md", "# Notes\n\n"), ("lib.rs", "// a Rust module\n")])
def test_a_text_file_is_stored_as_its_text_would_be(kb_conn, stub_document_embedder, tmp_path, name, body):
    """Converged onto ingest_text's chunker and store: a file's text through ingest_text stores nothing new."""
    from knowledge_base.ingest import ingest_text

    f = tmp_path / name
    f.write_text(body + "".join(f"distinct passage number {i}. " for i in range(120)))
    stored = ingest_file(kb_conn, f)
    again = ingest_text(kb_conn, f.read_text(), source_uri="content:///copy", source_type="markdown")
    assert stored["chunks_added"] > 1
    assert (again["chunks_added"], again["chunks_skipped"]) == (0, stored["chunks_added"])


def _failing_second_insert():
    import knowledge_base.ingest as ingest_mod

    real_insert = ingest_mod._insert_chunk
    calls = []

    def _fail_second(*args, **kwargs):
        calls.append(1)
        if len(calls) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        return real_insert(*args, **kwargs)

    return patch.object(ingest_mod, "_insert_chunk", _fail_second)


@pytest.mark.parametrize("kind", ["markdown", "python", "pdf"])
def test_a_failed_file_ingest_leaves_no_rows(kb_conn, stub_document_embedder, tmp_path, kind):
    from knowledge_base.db import get_vec_table_name

    pages = [
        (1, "## Methods\n" + "We erode the image with a disk. " * 60 + "\n"),
        (2, "## Results\n" + "The opening keeps the large grains. " * 60 + "\n"),
    ]
    if kind == "markdown":
        f = tmp_path / "notes.md"
        f.write_text("".join(f"distinct passage number {i}. " for i in range(120)))
    elif kind == "python":
        f = tmp_path / "ops.py"
        f.write_text("def erode(image):\n    return image - 1\n\n\ndef dilate(image):\n    return image + 1\n")
    else:
        f = tmp_path / "paper.pdf"
        f.write_bytes(b"%PDF-1.4 fake")
    with (
        _failing_second_insert(),
        _parsed(pages),
        pytest.raises(sqlite3.OperationalError),
    ):
        ingest_file(kb_conn, f, source_type="pdf" if kind == "pdf" else None, session_id="s")

    assert not kb_conn.in_transaction
    kb_conn.commit()
    assert _rows(kb_conn, f.resolve().as_posix()) == []
    assert kb_conn.execute("SELECT COUNT(*) FROM document_sessions").fetchone()[0] == 0
    assert kb_conn.execute(f"SELECT COUNT(*) FROM [{get_vec_table_name(kb_conn)}]").fetchone()[0] == 0  # noqa: S608


# ---------------------------------------------------------------------------
# The damage of a PDF's text (#750)
# ---------------------------------------------------------------------------

_DAMAGED = "## Methods\n" + "We erode f\ufffdx\ufffd with a disk. " * 25 + "\n"
_CLEAN = "## Results\n" + "The opening keeps the large grains. " * 25 + "\n"


@pytest.mark.parametrize("text", ["f\ufffdx", "f\x01x\x02", "a\x85b", "a\x00b", "a\x7fb"])
def test_a_replacement_or_control_character_is_damage(text):
    assert _damage([text, "clean"]) == {"passages": 2, "damaged_passages": 1}


@pytest.mark.parametrize("text", ["a\tb\r\nc", "théorème ﬁnal", "数学形態学", "∑ α ≤ β ⊕ 𝔼", "👩‍🔬", "a\u00a0b\u00adc"])
def test_legitimate_text_is_not_damage(text):
    assert _damage([text]) == {"passages": 1, "damaged_passages": 0}


def test_ingest_counts_the_damaged_passages_of_a_pdf(kb_conn, stub_document_embedder, tmp_path):
    """A repeated passage counts once, as in the store, and a passage already stored still counts."""
    paper, copy, notes = tmp_path / "paper.pdf", tmp_path / "copy.pdf", tmp_path / "notes.md"
    paper.write_bytes(b"%PDF-1.4 fake")
    copy.write_bytes(b"%PDF-1.4 fake")
    notes.write_text(_DAMAGED, encoding="utf-8")
    with _parsed([(1, _DAMAGED), (2, _CLEAN), (3, _DAMAGED)]):
        first, second = ingest_file(kb_conn, paper), ingest_file(kb_conn, copy)

    assert (first["chunks_added"], first["chunks_skipped"]) == (2, 1)
    assert (first["passages"], first["damaged_passages"]) == (2, 1)
    assert (second["chunks_added"], second["passages"], second["damaged_passages"]) == (0, 2, 1)
    assert not {"passages", "damaged_passages"} & set(ingest_file(kb_conn, notes))


def test_reingest_counts_the_damage_of_the_current_text(kb_conn, stub_document_embedder, tmp_path):
    paper = tmp_path / "paper.pdf"
    paper.write_bytes(b"%PDF-1.4 fake")
    with _parsed([(1, _DAMAGED), (2, _CLEAN)]):
        ingest_file(kb_conn, paper)
    with _parsed([(1, _CLEAN)]):
        result = reingest_file(kb_conn, paper)

    assert (result["chunks_deleted"], result["passages"], result["damaged_passages"]) == (1, 1, 0)
