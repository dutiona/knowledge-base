"""Tests for paper registration, retrieval, relationships, and suggestions."""

import contextlib
import hashlib
import json
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import pytest

from knowledge_base.db import get_connection, init_schema
from knowledge_base.exceptions import NotFoundError, ValidationError
from knowledge_base.ingest import ingest_file, ingest_text
from knowledge_base.papers import (
    correct_papers,
    add_relationship,
    compute_file_hash,
    get_paper,
    get_paper_chunks,
    get_paper_paths,
    get_paper_source_uri,
    get_relationships,
    register_paper,
    register_papers,
    relocate_paper,
    suggest_relationships,
)
from knowledge_base.search import search
from tests.conftest import GITHUB_TOKEN, roll_back_v7


def _setup(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)
    return conn


# --- register_paper / get_paper ---


def test_register_and_get_paper(tmp_path):
    conn = _setup(tmp_path)
    result = register_paper(conn, "Attention Is All You Need", ["Vaswani, A."], 2017, "NeurIPS")
    assert "paper_id" in result

    papers = get_paper(conn, paper_id=result["paper_id"])
    assert len(papers) == 1
    assert papers[0]["title"] == "Attention Is All You Need"
    assert papers[0]["authors"] == ["Vaswani, A."]
    assert papers[0]["year"] == 2017


def test_get_paper_by_doi(tmp_path):
    conn = _setup(tmp_path)
    register_paper(conn, "Test Paper", doi="10.1234/test")
    papers = get_paper(conn, doi="10.1234/test")
    assert len(papers) == 1
    assert papers[0]["doi"] == "10.1234/test"


def test_get_paper_by_title_pattern(tmp_path):
    conn = _setup(tmp_path)
    register_paper(conn, "Deep Residual Learning for Image Recognition")
    register_paper(conn, "Attention Is All You Need")

    papers = get_paper(conn, title_pattern="Residual")
    assert len(papers) == 1
    assert "Residual" in papers[0]["title"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_register_paper_links_chunks(tmp_path):
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Abstract of the paper about transformers.\n")
    ingest_file(conn, md)

    result = register_paper(conn, "Transformer Paper", source_uri=str(md.resolve()))
    assert result["abstract_chunk_id"] is not None

    papers = get_paper(conn, paper_id=result["paper_id"])
    assert len(papers[0]["chunks"]) >= 1


def test_get_paper_no_match(tmp_path):
    conn = _setup(tmp_path)
    assert get_paper(conn, paper_id=999) == []
    assert get_paper(conn, doi="nonexistent") == []
    assert get_paper(conn, title_pattern="nonexistent") == []
    assert get_paper(conn) == []


def test_get_paper_title_pattern_escapes_like_wildcards(tmp_path):
    """LIKE wildcards % and _ in user input must be treated as literals."""
    conn = _setup(tmp_path)
    register_paper(conn, "100% Accurate Object Detection")
    register_paper(conn, "Totally Different Topic")

    # '%' in search should be literal, not a wildcard
    papers = get_paper(conn, title_pattern="100%")
    assert len(papers) == 1
    assert papers[0]["title"] == "100% Accurate Object Detection"

    # '_' in search should be literal single-char, not wildcard
    register_paper(conn, "A_B Method for Classification")
    register_paper(conn, "AXB Method for Classification")
    papers = get_paper(conn, title_pattern="A_B")
    assert len(papers) == 1
    assert papers[0]["title"] == "A_B Method for Classification"


# --- add_relationship / get_relationships ---


def test_add_and_get_relationship(tmp_path):
    conn = _setup(tmp_path)
    p1 = register_paper(conn, "Paper A")["paper_id"]
    p2 = register_paper(conn, "Paper B")["paper_id"]

    result = add_relationship(conn, p1, p2, "extends", 0.9)
    assert result["relation_type"] == "extends"

    rels = get_relationships(conn, p1)
    assert len(rels) == 1
    assert rels[0]["target_title"] == "Paper B"
    assert rels[0]["confidence"] == 0.9


def test_relationship_upsert(tmp_path):
    conn = _setup(tmp_path)
    p1 = register_paper(conn, "Paper A")["paper_id"]
    p2 = register_paper(conn, "Paper B")["paper_id"]

    add_relationship(conn, p1, p2, "cites", 0.5)
    add_relationship(conn, p1, p2, "cites", 0.95)  # upsert

    rels = get_relationships(conn, p1)
    assert len(rels) == 1
    assert rels[0]["confidence"] == 0.95


def test_relationship_invalid_type(tmp_path):
    conn = _setup(tmp_path)
    p1 = register_paper(conn, "Paper A")["paper_id"]
    p2 = register_paper(conn, "Paper B")["paper_id"]

    with pytest.raises(ValidationError, match="Invalid relation_type"):
        add_relationship(conn, p1, p2, "invalid_type")


def test_relationship_direction_filter(tmp_path):
    conn = _setup(tmp_path)
    p1 = register_paper(conn, "Paper A")["paper_id"]
    p2 = register_paper(conn, "Paper B")["paper_id"]
    add_relationship(conn, p1, p2, "cites")

    outgoing = get_relationships(conn, p1, direction="outgoing")
    assert len(outgoing) == 1

    incoming = get_relationships(conn, p1, direction="incoming")
    assert len(incoming) == 0

    incoming_p2 = get_relationships(conn, p2, direction="incoming")
    assert len(incoming_p2) == 1


@pytest.mark.usefixtures("stub_document_embedder")
def test_relationship_with_evidence(tmp_path):
    conn = _setup(tmp_path)
    md = tmp_path / "evidence.md"
    md.write_text("Paper A extends Paper B by adding attention.\n")
    ingest_file(conn, md)
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    p1 = register_paper(conn, "Paper A")["paper_id"]
    p2 = register_paper(conn, "Paper B")["paper_id"]
    add_relationship(conn, p1, p2, "extends", evidence_chunk_id=chunk_id)

    rels = get_relationships(conn, p1)
    assert rels[0]["evidence_chunk_id"] == chunk_id
    assert "attention" in rels[0]["evidence_content"]


# --- suggest_relationships ---


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_relationships_by_doi(tmp_path):
    conn = _setup(tmp_path)

    # Ingest a file that mentions a DOI
    md = tmp_path / "citing.md"
    md.write_text("We build on the work of 10.1234/target for our method.\n")
    ingest_file(conn, md)

    # Register the citing paper linked to the ingested file
    p1 = register_paper(conn, "Citing Paper", source_uri=str(md.resolve()))["paper_id"]
    # Register the target paper with matching DOI
    register_paper(conn, "Target Paper", doi="10.1234/target")

    result = suggest_relationships(conn, p1)
    assert len(result["suggestions"]) >= 1
    assert result["suggestions"][0]["match_method"] == "doi"
    assert result["suggestions"][0]["target_title"] == "Target Paper"


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_relationships_by_title(tmp_path):
    conn = _setup(tmp_path)

    md = tmp_path / "citing.md"
    md.write_text("We extend Attention Is All You Need with sparse patterns.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Sparse Attention", source_uri=str(md.resolve()))["paper_id"]
    register_paper(conn, "Attention Is All You Need")

    result = suggest_relationships(conn, p1)
    # Exact substring should now match via FTS5 as title_fts
    assert len(result["suggestions"]) >= 1
    assert result["suggestions"][0]["match_method"] == "title_words"


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_skips_existing_relationships(tmp_path):
    conn = _setup(tmp_path)

    md = tmp_path / "citing.md"
    md.write_text("References 10.1234/existing in the bibliography.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Paper A", source_uri=str(md.resolve()))["paper_id"]
    p2 = register_paper(conn, "Paper B", doi="10.1234/existing")["paper_id"]
    add_relationship(conn, p1, p2, "cites")

    result = suggest_relationships(conn, p1)
    assert len(result["suggestions"]) == 0


def test_relationship_invalid_direction(tmp_path):
    conn = _setup(tmp_path)
    p1 = register_paper(conn, "Paper A")["paper_id"]
    rels = get_relationships(conn, p1, direction="invalid")
    assert rels == []


def test_relationship_confidence_range(tmp_path):
    conn = _setup(tmp_path)
    p1 = register_paper(conn, "Paper A")["paper_id"]
    p2 = register_paper(conn, "Paper B")["paper_id"]

    with pytest.raises(ValidationError, match="confidence"):
        add_relationship(conn, p1, p2, "cites", confidence=1.5)

    with pytest.raises(ValidationError, match="confidence"):
        add_relationship(conn, p1, p2, "cites", confidence=-0.1)


def test_suggest_no_chunks(tmp_path):
    conn = _setup(tmp_path)
    p1 = register_paper(conn, "Lonely Paper")["paper_id"]
    result = suggest_relationships(conn, p1)
    assert result == {"suggestions": [], "unmatched": []}


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_title_fts5_fuzzy_match(tmp_path):
    """FTS5 should match even when title words appear in different order or with extra words."""
    conn = _setup(tmp_path)

    md = tmp_path / "citing.md"
    # Text mentions the title words but not as an exact substring
    md.write_text("We build on residual learning techniques for deep image recognition tasks.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Our Method", source_uri=str(md.resolve()))["paper_id"]
    register_paper(conn, "Deep Residual Learning for Image Recognition")

    result = suggest_relationships(conn, p1)
    title_matches = [s for s in result["suggestions"] if s["match_method"] == "title_words"]
    assert len(title_matches) >= 1
    assert title_matches[0]["target_title"] == "Deep Residual Learning for Image Recognition"
    assert 0.3 <= title_matches[0]["confidence"] <= 0.7


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_title_fts5_short_title_skipped(tmp_path):
    """Titles with fewer than 3 words should not be FTS5-matched (too ambiguous)."""
    conn = _setup(tmp_path)

    md = tmp_path / "citing.md"
    md.write_text("We study attention mechanisms in deep learning.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Our Paper", source_uri=str(md.resolve()))["paper_id"]
    register_paper(conn, "Deep Learning")  # 2-word title

    result = suggest_relationships(conn, p1)
    title_matches = [s for s in result["suggestions"] if s["match_method"] == "title_words"]
    assert len(title_matches) == 0


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_author_year_parenthetical(tmp_path):
    """Match '(Vaswani et al., 2017)' style citations."""
    conn = _setup(tmp_path)

    md = tmp_path / "citing.md"
    md.write_text("The transformer architecture (Vaswani et al., 2017) revolutionized NLP.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Our NLP Paper", source_uri=str(md.resolve()))["paper_id"]
    register_paper(conn, "Attention Is All You Need", ["Vaswani, A.", "Shazeer, N."], 2017)

    result = suggest_relationships(conn, p1)
    author_matches = [s for s in result["suggestions"] if s["match_method"] == "author_year"]
    assert len(author_matches) >= 1
    assert author_matches[0]["target_title"] == "Attention Is All You Need"
    assert 0.3 <= author_matches[0]["confidence"] <= 0.6


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_author_year_narrative(tmp_path):
    """Match 'Vaswani et al. (2017)' narrative style citations."""
    conn = _setup(tmp_path)

    md = tmp_path / "citing.md"
    md.write_text("Vaswani et al. (2017) introduced the transformer architecture.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Follow-up Paper", source_uri=str(md.resolve()))["paper_id"]
    register_paper(conn, "Attention Is All You Need", ["Vaswani, A."], 2017)

    result = suggest_relationships(conn, p1)
    author_matches = [s for s in result["suggestions"] if s["match_method"] == "author_year"]
    assert len(author_matches) >= 1


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_unmatched_dois_reported(tmp_path):
    """DOIs that don't match any registered paper should appear in unmatched."""
    conn = _setup(tmp_path)

    md = tmp_path / "citing.md"
    md.write_text("We cite 10.1234/known and 10.5678/unknown in our work.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Citing Paper", source_uri=str(md.resolve()))["paper_id"]
    register_paper(conn, "Known Paper", doi="10.1234/known")

    result = suggest_relationships(conn, p1)
    # result is now a dict with 'suggestions' and 'unmatched'
    assert any(u["doi"] == "10.5678/unknown" for u in result["unmatched"])


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_returns_structured_result(tmp_path):
    """suggest_relationships should return a dict with 'suggestions' and 'unmatched' keys."""
    conn = _setup(tmp_path)

    md = tmp_path / "citing.md"
    md.write_text("Some text referencing 10.9999/orphan in passing.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Paper X", source_uri=str(md.resolve()))["paper_id"]

    result = suggest_relationships(conn, p1)
    assert isinstance(result, dict)
    assert "suggestions" in result
    assert "unmatched" in result


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_author_year_compound_surname(tmp_path):
    """Match compound surnames like O'Malley and MacDonald."""
    conn = _setup(tmp_path)

    md = tmp_path / "citing.md"
    md.write_text("Prior work by O'Malley et al. (2020) and (MacDonald, 2019) is relevant.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Our Paper", source_uri=str(md.resolve()))["paper_id"]
    register_paper(conn, "O'Malley Study", ["O'Malley, Sean"], 2020)
    register_paper(conn, "MacDonald Analysis", ["MacDonald, Ian"], 2019)

    result = suggest_relationships(conn, p1)
    author_matches = [s for s in result["suggestions"] if s["match_method"] == "author_year"]
    matched_titles = {s["target_title"] for s in author_matches}
    assert "O'Malley Study" in matched_titles
    assert "MacDonald Analysis" in matched_titles


@pytest.mark.usefixtures("stub_document_embedder")
def test_suggest_title_no_substring_false_positive(tmp_path):
    """Title word matching should not match 'net' inside 'internet'."""
    conn = _setup(tmp_path)

    md = tmp_path / "citing.md"
    md.write_text("We studied internet protocols and network architecture.\n")
    ingest_file(conn, md)

    p1 = register_paper(conn, "Internet Paper", source_uri=str(md.resolve()))["paper_id"]
    # "net" should NOT match via substring of "internet"
    register_paper(conn, "The Net Effect on Random Systems")

    result = suggest_relationships(conn, p1)
    title_matches = [s for s in result["suggestions"] if s["match_method"] == "title_words"]
    # "net", "effect", "random", "systems" — only "systems" is absent,
    # but "net" should not match as a word in "internet"
    false_positives = [s for s in title_matches if "Net Effect" in s["target_title"]]
    assert len(false_positives) == 0


# --- paper_paths table ---


def test_paper_paths_table_exists(tmp_path):
    conn = _setup(tmp_path)
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='paper_paths'").fetchone()
    assert row is not None
    assert "paper_id" in row[0]
    assert "content_hash" in row[0]
    assert "is_primary" in row[0]


@pytest.mark.usefixtures("stub_document_embedder")
def test_migrate_paper_paths_from_existing(tmp_path):
    """Migration populates paper_paths from papers with abstract_chunk_id."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Some paper content.\n")
    ingest_file(conn, md)
    source_uri = str(md.resolve())

    conn.execute(
        "INSERT INTO papers (title, abstract_chunk_id) "
        "VALUES (?, (SELECT id FROM passages WHERE source_uri = ? LIMIT 1))",
        ("Old Paper", source_uri),
    )
    conn.commit()

    # Clear paper_paths to simulate pre-migration state; the step runs before v7 moves the column it reads
    roll_back_v7(conn)
    conn.execute("DELETE FROM paper_paths")
    conn.commit()

    from knowledge_base.db import _migrate_paper_paths

    _migrate_paper_paths(conn)

    row = conn.execute("SELECT * FROM paper_paths").fetchone()
    assert row is not None
    assert row["path"] == source_uri
    assert row["is_primary"] == 1


# --- core helpers ---


@pytest.mark.usefixtures("stub_document_embedder")
def test_get_paper_paths(tmp_path):
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content.\n")
    ingest_file(conn, md)
    source_uri = str(md.resolve())

    pid = register_paper(conn, "Test", source_uri=source_uri)["paper_id"]

    paths = get_paper_paths(conn, pid)
    assert len(paths) == 1
    assert paths[0]["path"] == source_uri
    assert paths[0]["is_primary"] == 1


def test_compute_file_hash(tmp_path):
    f = tmp_path / "test.pdf"
    f.write_bytes(b"hello world")
    h = compute_file_hash(f)
    assert len(h) == 64
    assert h == hashlib.sha256(b"hello world").hexdigest()


def test_compute_file_hash_large_file(tmp_path):
    f = tmp_path / "large.bin"
    f.write_bytes(b"x" * 20000)
    h = compute_file_hash(f)
    assert h == hashlib.sha256(b"x" * 20000).hexdigest()


@pytest.mark.usefixtures("stub_document_embedder")
def test_get_paper_source_uri(tmp_path):
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content.\n")
    ingest_file(conn, md)
    source_uri = str(md.resolve())

    pid = register_paper(conn, "Test", source_uri=source_uri)["paper_id"]

    assert get_paper_source_uri(conn, pid) == source_uri


@pytest.mark.usefixtures("stub_document_embedder")
def test_get_paper_source_uri_fallback(tmp_path):
    """Falls back to abstract_chunk_id hop when no paper_paths entry."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content.\n")
    ingest_file(conn, md)
    source_uri = str(md.resolve())

    pid = register_paper(conn, "Test", source_uri=source_uri)["paper_id"]
    conn.execute("DELETE FROM paper_paths WHERE paper_id = ?", (pid,))
    conn.commit()

    assert get_paper_source_uri(conn, pid) == source_uri


@pytest.mark.usefixtures("stub_document_embedder")
def test_get_paper_chunks(tmp_path):
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content of the paper.\n")
    ingest_file(conn, md)
    source_uri = str(md.resolve())

    pid = register_paper(conn, "Test", source_uri=source_uri)["paper_id"]

    chunks = get_paper_chunks(conn, pid)
    assert len(chunks) >= 1
    assert "Content of the paper" in chunks[0]["content"]


# --- register_paper populates paper_paths ---


@pytest.mark.usefixtures("stub_document_embedder")
def test_register_paper_creates_paper_path(tmp_path):
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Abstract.\n")
    ingest_file(conn, md)

    result = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))
    paths = get_paper_paths(conn, result["paper_id"])
    assert len(paths) == 1
    assert paths[0]["path"] == md.resolve().as_posix()
    assert paths[0]["is_primary"] == 1
    assert paths[0]["content_hash"] is not None


@pytest.mark.usefixtures("stub_document_embedder")
def test_register_paper_path_conflict_skips_insert(tmp_path):
    """If source_uri is already owned by another paper, paper_paths insert is skipped."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Shared content.\n")
    ingest_file(conn, md)
    source_uri = str(md.resolve())

    p1 = register_paper(conn, "First Paper", source_uri=source_uri)
    p2 = register_paper(conn, "Second Paper", source_uri=source_uri)

    # First paper owns the path
    paths1 = get_paper_paths(conn, p1["paper_id"])
    assert len(paths1) == 1

    # Second paper has no paper_paths entry (conflict skipped)
    paths2 = get_paper_paths(conn, p2["paper_id"])
    assert len(paths2) == 0


@pytest.mark.usefixtures("stub_document_embedder")
def test_get_paper_resilient_to_broken_abstract_chunk(tmp_path):
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Paper content for resilience test.\n")
    ingest_file(conn, md)

    result = register_paper(conn, "Resilient", source_uri=str(md.resolve()))
    paper_id = result["paper_id"]

    # Break the abstract_chunk_id link
    conn.execute("UPDATE papers SET abstract_chunk_id = NULL WHERE id = ?", (paper_id,))
    conn.commit()

    papers = get_paper(conn, paper_id=paper_id)
    assert len(papers[0]["chunks"]) >= 1


# --- relocate_paper ---


@pytest.mark.usefixtures("stub_document_embedder")
def test_relocate_paper(tmp_path):
    conn = _setup(tmp_path)
    old_dir = tmp_path / "old"
    old_dir.mkdir()
    md = old_dir / "paper.md"
    md.write_text("Paper content.\n")
    ingest_file(conn, md)

    result = register_paper(conn, "Movable", source_uri=str(md.resolve()))
    paper_id = result["paper_id"]

    new_dir = tmp_path / "new"
    new_dir.mkdir()
    new_path = new_dir / "paper.md"
    md.rename(new_path)

    res = relocate_paper(conn, paper_id, str(new_path.resolve()))
    assert res["old_path"] == str((old_dir / "paper.md").resolve())
    assert res["new_path"] == str(new_path.resolve())

    # paper_paths updated
    paths = get_paper_paths(conn, paper_id)
    assert paths[0]["path"] == str(new_path.resolve())
    assert paths[0]["content_hash"] is not None

    # chunks.source_uri updated
    chunks = conn.execute("SELECT id FROM passages WHERE source_uri = ?", (str(new_path.resolve()),)).fetchall()
    assert len(chunks) >= 1

    # Old path has no chunks
    old_chunks = conn.execute(
        "SELECT id FROM passages WHERE source_uri = ?",
        (str((old_dir / "paper.md").resolve()),),
    ).fetchall()
    assert len(old_chunks) == 0


def test_relocate_paper_no_entry(tmp_path):
    conn = _setup(tmp_path)
    pid = register_paper(conn, "No Path Paper")["paper_id"]
    conn.execute("DELETE FROM paper_paths WHERE paper_id = ?", (pid,))
    conn.commit()
    with pytest.raises(NotFoundError, match="No paper_paths entry"):
        relocate_paper(conn, pid, "/new/path")


@pytest.mark.usefixtures("stub_document_embedder")
def test_relocate_paper_rolls_back_on_partial_failure(tmp_path):
    """If the chunks UPDATE fails, the paper_paths UPDATE must be rolled back."""
    import sqlite3

    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Some content.\n")
    ingest_file(conn, md)

    result = register_paper(conn, "Rollback Test", source_uri=str(md.resolve()))
    paper_id = result["paper_id"]

    old_path = get_paper_paths(conn, paper_id)[0]["path"]

    new_dir = tmp_path / "moved"
    new_dir.mkdir()
    new_path = new_dir / "paper.md"
    md.rename(new_path)

    # Install a trigger that makes the passages' UPDATE fail via RAISE(ABORT)
    conn.execute(
        """
        CREATE TRIGGER _test_fail_chunks_update
        BEFORE UPDATE OF source_uri ON chunk_occurrences
        BEGIN
            SELECT RAISE(ABORT, 'simulated chunk update failure');
        END
        """
    )
    conn.commit()

    with pytest.raises(sqlite3.IntegrityError, match="simulated chunk update"):
        relocate_paper(conn, paper_id, str(new_path.resolve()))

    # Connection must be clean (not left in a dirty transaction)
    assert not conn.in_transaction, "connection left dirty after partial failure"

    # paper_paths must be unchanged — the first UPDATE was rolled back
    paths = get_paper_paths(conn, paper_id)
    assert paths[0]["path"] == old_path, "paper_paths was not rolled back after partial failure"


# --- correcting the records of registered papers (#758) ---

HASHES = {"first": "a" * 64, "second": "b" * 64}


@pytest.fixture
def registered(kb_conn, stub_embedder, stub_document_embedder):
    """Two papers, each with a file of recorded hash and a passage, and one without a file that holds a DOI."""
    ids = {}
    for name, digest in HASHES.items():
        uri = f"/corpus/{name}.pdf"
        ingest_text(kb_conn, f"What the {name} document says.", source_uri=uri, source_type="pdf")
        ids[name] = register_paper(
            kb_conn, f"Wrong {name}", ["A. Wrong"], 1999, "Nowhere", f"10.1/{name}", "@misc{wrong}", source_uri=uri
        )["paper_id"]
        kb_conn.execute("UPDATE paper_paths SET content_hash = ? WHERE path = ?", (digest, uri))
    ids["other"] = register_paper(kb_conn, "Another", doi="10.1/taken")["paper_id"]
    kb_conn.commit()
    return kb_conn, ids


def _entry(ids: dict[str, int], name: str, before: dict, after: dict, **changes) -> dict:
    return {"id": ids[name], "sha256": HASHES.get(name), "before": before, "after": after, **changes}


def _field(conn, paper_id: int, field: str):
    (value,) = conn.execute(f"SELECT {field} FROM papers WHERE id = ?", (paper_id,)).fetchone()  # noqa: S608  # literal names
    return json.loads(value or "[]") if field == "authors" else value


def _good(ids: dict[str, int]) -> dict:
    return _entry(ids, "first", {"title": "Wrong first"}, {"title": "Right first"})


def _titled(conn, word: str) -> list[int]:
    return [r[0] for r in conn.execute("SELECT rowid FROM papers_fts WHERE papers_fts MATCH ?", (word,))]


def test_a_list_corrects_the_fields_it_names_and_nothing_else(registered):
    conn, ids = registered

    def searches():  # all but the paper's name, which follows its record
        hits = [search(conn, "what the document says", mode=mode) for mode in ("fts", "vec", "hybrid")]
        return [[replace(hit, paper={}) for hit in found] for found in hits]

    def others() -> list[str]:  # every table but the papers and their title index
        return [line for line in conn.iterdump() if not line.startswith('INSERT INTO "papers')]

    def papers() -> list[tuple]:
        return [tuple(row) for row in conn.execute("SELECT * FROM papers ORDER BY id")]

    before, records, found = others(), papers(), searches()
    corrections = [
        {**_good(ids), "file": "theme/first.pdf"},  # a list's own note
        _entry(
            ids,
            "second",
            {"title": "Wrong second", "authors": ["A. Wrong"], "year": 1999, "venue": "Nowhere", "doi": "10.1/second"},
            {"title": "Exact second", "authors": None, "year": None, "venue": None, "doi": None},
        ),
    ]

    assert correct_papers(conn, corrections) == 2

    first, second, other = (get_paper(conn, paper_id=paper_id)[0] for paper_id in ids.values())
    assert (first["title"], first["authors"], first["year"], first["doi"]) == (
        "Right first",
        ["A. Wrong"],
        1999,
        "10.1/first",
    )
    assert [second[k] for k in ("title", "authors", "year", "venue", "doi", "bibtex")] == [
        "Exact second",
        [],
        None,
        None,
        None,
        "@misc{wrong}",
    ]
    assert other["title"] == "Another"
    assert [p["id"] for p in get_paper(conn, title_pattern="Right")] == [ids["first"]]
    assert get_paper(conn, title_pattern="Wrong") == []
    assert (_titled(conn, "right"), _titled(conn, "wrong")) == ([ids["first"]], [])
    assert others() == before and searches() == found
    assert {"Right first", "Exact second"} <= {hit.paper["title"] for hit in search(conn, "what the document says")}
    assert not conn.in_transaction

    back = [{**c, "before": c["after"], "after": c["before"]} for c in corrections]
    assert correct_papers(conn, back) == 2
    assert papers() == records
    assert _titled(conn, "wrong") == [ids["first"], ids["second"]]


def test_a_list_goes_back_after_a_redaction_and_null_authors(registered):
    conn, ids = registered
    correction = _entry(
        ids,
        "first",
        {"venue": "Nowhere", "authors": ["A. Wrong"]},
        {"venue": f"Hall {GITHUB_TOKEN}", "authors": None},
    )
    correct_papers(conn, [correction])
    assert get_paper(conn, paper_id=ids["first"])[0]["venue"] == "Hall [REDACTED:github-pat]"

    correct_papers(conn, [{**correction, "before": correction["after"], "after": correction["before"]}])

    paper = get_paper(conn, paper_id=ids["first"])[0]
    assert (paper["venue"], paper["authors"]) == ("Nowhere", ["A. Wrong"])


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (lambda ids: _entry(ids, "second", {"title": "Wrong", "year": 1999}, {"title": "T", "year": 1}), r"\(title\)"),
        (lambda ids: _entry(ids, "second", {"year": 1999}, {"year": 1}, sha256="c" * 64), r"\(sha256\)"),
        (lambda ids: _entry(ids, "second", {"year": 1999}, {"year": 1}, sha256=None), r"\(sha256\)"),
        (lambda ids: _entry(ids, "other", {"venue": ""}, {"venue": "Hall"}), r"\(venue\)"),
        (lambda ids: _entry(ids, "second", {"year": 1999}, {"year": 1}, id=999), r"999 \(not registered\)"),
        (lambda ids: _entry(ids, "second", {"doi": "10.1/second"}, {"doi": "10.1/taken"}), "another paper has"),
        (lambda ids: _good(ids), "twice"),
        (lambda ids: _entry(ids, "second", {"title": "Wrong second"}, {"title": " "}), "title must be"),
        (lambda ids: _entry(ids, "second", {"title": "Wrong second"}, {"title": None}), "title must be"),
        (lambda ids: _entry(ids, "second", {"year": 1999}, {"year": "2001"}), "year must be"),
        (lambda ids: _entry(ids, "second", {"year": 1999}, {"year": True}), "year must be"),
        (lambda ids: _entry(ids, "second", {"authors": ["A. Wrong"]}, {"authors": "B"}), "authors must be"),
        (lambda ids: _entry(ids, "second", {"venue": "Nowhere"}, {"venue": ["x"]}), "venue must be"),
        (lambda ids: _entry(ids, "second", {"added_at": "x"}, {"added_at": "y"}), "no field 'added_at'"),
        (lambda ids: _entry(ids, "second", {"year": 1999}, {"year": 1, "venue": "V"}), "the same fields"),
        (lambda ids: _entry(ids, "second", {}, {}), "the same fields"),
        (lambda ids: _entry(ids, "second", {"year": 1999.0}, {"year": 1}), "year must be"),  # equal only in Python
        (lambda ids: _entry(ids, "second", {"year": 1999}, {"year": 2**63}), "year must be"),
        (lambda ids: _entry(ids, "second", {"year": 1999}, {"year": 1}, id="2"), "id must be"),
        (lambda ids: _entry(ids, "second", {"year": 1999}, {"year": 1}, id=2**63), "id must be"),
        (lambda ids: {"id": ids["second"]}, "entry 2"),
        (lambda ids: "second", "entry 2"),
    ],
)
def test_one_bad_entry_refuses_the_whole_list(registered, bad, reason):
    conn, ids = registered
    before = list(conn.iterdump())

    with pytest.raises(ValidationError, match=reason) as refused:
        correct_papers(conn, [_good(ids), bad(ids)])

    assert "Wrong" not in str(refused.value) and "10.1/" not in str(refused.value)  # ids and fields, never their text
    assert not conn.in_transaction
    assert list(conn.iterdump()) == before


def test_null_and_the_empty_string_are_different_values(registered):
    conn, ids = registered
    conn.execute("UPDATE papers SET venue = '' WHERE id = ?", (ids["first"],))
    conn.commit()
    for stale in (None, " "):
        with pytest.raises(ValidationError, match=r"\(venue\)"):
            correct_papers(conn, [_entry(ids, "first", {"venue": stale}, {"venue": "Hall"})])
    assert correct_papers(conn, [_entry(ids, "first", {"venue": ""}, {"venue": None})]) == 1
    assert get_paper(conn, paper_id=ids["first"])[0]["venue"] is None


@pytest.mark.parametrize(
    ("field", "stored"),
    [("year", 20170), ("year", -1), ("year", 2**63 - 1), ("venue", ""), ("doi", ""), ("authors", None)],
)
def test_what_a_list_replaces_can_be_put_back(registered, field, stored):
    conn, ids = registered
    conn.execute(f"UPDATE papers SET {field} = ? WHERE id = ?", (stored, ids["first"]))  # noqa: S608  # literal names
    conn.commit()
    kept = _field(conn, ids["first"], field)
    new = {"year": 2017, "venue": "Hall", "doi": "10.1/new", "authors": ["A. Right"]}[field]
    for before, after in ((stored, new), (new, stored)):
        assert correct_papers(conn, [_entry(ids, "first", {field: before}, {field: after})]) == 1
    assert _field(conn, ids["first"], field) == kept


@pytest.mark.parametrize(
    ("field", "stored", "listed"),
    [("title", " ", " "), ("year", "n.d.", "n.d."), ("year", 1.5, 1.5), ("authors", '["A", 1]', ["A", 1])],
)
def test_a_value_that_could_not_be_put_back_is_not_replaced(registered, field, stored, listed):
    conn, ids = registered
    conn.execute(f"UPDATE papers SET {field} = ? WHERE id = ?", (stored, ids["first"]))  # noqa: S608  # literal names
    conn.commit()
    new = {"title": "Right", "year": 2017, "authors": ["A. Right"]}[field]
    with pytest.raises(ValidationError, match=f"{field} must be"):
        correct_papers(conn, [_entry(ids, "first", {field: listed}, {field: new})])


def test_every_stale_paper_is_named(registered):
    conn, ids = registered
    stale = [_entry(ids, name, {"title": "T", "year": 1}, {"title": "U", "year": 2}) for name in ("first", "second")]
    with pytest.raises(ValidationError) as refused:
        correct_papers(conn, stale)
    assert f"{ids['first']} (title, year); {ids['second']} (title, year)" in str(refused.value)


def test_an_empty_source_uri_names_no_document(kb_conn, stub_document_embedder):
    ingest_text(kb_conn, "A text without a name.", source_uri="", source_type="note")
    paper = register_paper(kb_conn, "A paper", source_uri="")
    assert paper["abstract_chunk_id"] is None


# --- a list of papers to register (#815) ---


@pytest.fixture
def ingested(kb_conn, stub_document_embedder, tmp_path):
    """Two files that hold a passage and have no paper, one with a paper, and a file never ingested."""
    files = {}
    for name in ("first", "second", "owned", "new"):
        files[name] = tmp_path / f"{name}.md"
        files[name].write_text(f"What the {name} document says.\n")
        if name != "new":
            ingest_file(kb_conn, files[name])
    register_paper(kb_conn, "Owned", doi="10.1/taken", source_uri=str(files["owned"]))
    register_paper(kb_conn, "Another", doi="10.1/also-taken")
    return kb_conn, files


def _record(file, **fields) -> dict:
    sha256 = hashlib.sha256(file.read_bytes()).hexdigest() if file.exists() else "0" * 64
    return {"file": str(file), "sha256": sha256, "title": f"Title of {file.stem}", **fields}


def test_a_list_registers_its_papers_and_changes_nothing_else(ingested):
    conn, files = ingested

    def others() -> list[str]:
        return [line for line in conn.iterdump() if not line.startswith(('INSERT INTO "paper', 'INSERT INTO "sqlite_'))]

    before = others()
    full = {
        "authors": ["Doe, Jane"],
        "year": 2026,
        "venue": f"Hall {GITHUB_TOKEN}",
        "doi": "10.1/x",
        "bibtex": "@misc{x}",
    }
    records = [_record(files["first"], **full, note="a list's own note"), _record(files["second"])]

    assert register_papers(conn, records) == 2

    (first,), (second,) = (get_paper(conn, title_pattern=f"Title of {name}") for name in ("first", "second"))
    assert [first[k] for k in ("authors", "year", "venue", "doi", "bibtex")] == [
        ["Doe, Jane"],
        2026,
        "Hall [REDACTED:github-pat]",
        "10.1/x",
        "@misc{x}",
    ]
    assert [second[k] for k in ("authors", "year", "venue", "doi", "bibtex")] == [[], None, None, None, None]
    for paper, record in zip((first, second), records, strict=True):
        assert [c["id"] for c in paper["chunks"]] == [paper["abstract_chunk_id"]]
        (path,) = get_paper_paths(conn, paper["id"])
        assert (path["path"], path["content_hash"]) == (str(Path(record["file"]).resolve()), record["sha256"])
    assert others() == before
    assert not conn.in_transaction


def test_two_spellings_of_a_corpus_file_are_one_file(kb_conn, stub_document_embedder, tmp_path, monkeypatch):
    monkeypatch.setenv("KNOWLEDGE_BASE_CORPUS_ROOT", str(tmp_path))
    file = tmp_path / "a.md"
    file.write_text("What the document says.\n")
    ingest_file(kb_conn, file)
    record = _record(file)

    with pytest.raises(ValidationError, match=r"entry 2 \(corpus:/a\.md\) is the same file as entry 1 \(/.*a\.md\)"):
        register_papers(kb_conn, [record, {**record, "file": "corpus:/a.md"}])
    assert register_papers(kb_conn, [{**record, "file": "corpus:/a.md"}]) == 1


def _superseded(conn, files) -> dict:
    """A file whose text is only history: the document's current revision holds nothing."""
    conn.execute("UPDATE documents SET head = head + 1 WHERE source_uri = ?", (str(files["second"].resolve()),))
    conn.commit()
    return _record(files["second"])


def _deleted(_conn, files) -> dict:
    record = _record(files["second"])
    files["second"].unlink()
    return record


@pytest.mark.parametrize(
    ("bad", "reason"),
    [
        (lambda _c, f: _record(f["new"]), r"run knowledge-base-ingest ingest on them first: .*new\.md$"),
        (_superseded, r"run knowledge-base-ingest ingest on them first: .*second\.md$"),
        (lambda _c, f: _record(f["owned"]), r"already: .*owned\.md$"),
        (lambda _c, f: _record(f["first"]), r"entry 2 .* is the same file as entry 1 "),
        (_deleted, r"not there: .*second\.md$"),
        (lambda _c, f: _record(f["second"], sha256="0" * 64), r"sha256 of the list: .*second\.md$"),
        (lambda _c, f: _record(f["second"], doi="10.1/taken"), r"doi .*: [^;]*second\.md$"),
        (lambda _c, f: _record(f["second"], doi="10.1/x"), r"doi .*first\.md; .*second\.md$"),
        (lambda _c, f: {k: v for k, v in _record(f["second"]).items() if k != "file"}, r"entry 2 needs"),
        (
            lambda _c, f: {k: v for k, v in _record(f["second"]).items() if k != "sha256"},
            r"entry 2 \(.*second\.md\) needs",
        ),
        (
            lambda _c, f: {k: v for k, v in _record(f["second"]).items() if k != "title"},
            r"entry 2 \(.*second\.md\) needs",
        ),
        (lambda _c, f: {**_record(f["second"]), "file": {"doi": "10.1/x"}}, "entry 2: file must be"),
        (lambda _c, f: _record(f["second"], title=" "), r"entry 2 \(.*second\.md\): title must be"),
        (lambda _c, f: _record(f["second"], year="2026"), r"entry 2 \(.*second\.md\): year must be"),
        (lambda _c, f: "second", r"entry 2 needs"),
    ],
)
def test_one_bad_entry_registers_nothing(ingested, bad, reason):
    conn, files = ingested
    entry = bad(conn, files)
    before = list(conn.iterdump())

    with pytest.raises(ValidationError, match=reason) as refused:
        register_papers(conn, [_record(files["first"], doi="10.1/x"), entry])

    assert "Title of" not in str(refused.value) and "10.1/" not in str(refused.value)
    assert not conn.in_transaction
    assert list(conn.iterdump()) == before


def test_every_faulty_file_is_named(ingested, tmp_path):
    conn, files = ingested
    other = tmp_path / "other.md"
    other.write_text("Never ingested.\n")
    with pytest.raises(ValidationError, match=r"new\.md.*other\.md"):
        register_papers(conn, [_record(files["new"]), _record(other)])
    files["second"].unlink()
    with pytest.raises(ValidationError, match=r"sha256 of the list: .*first\.md; .*not there: .*second\.md$"):
        register_papers(conn, [_record(files["first"], sha256="0" * 64), _record(files["second"])])
    malformed = [_record(files["first"], year="2026"), "second", _record(files["owned"], title=" ")]
    with pytest.raises(
        ValidationError,
        match=r"1 \(.*first\.md\): year .*; entry 2 needs .*; entry 3 \(.*owned\.md\): title ",
    ):
        register_papers(conn, malformed)
    unhashed = {"file": str(files["first"]), "title": "T"}
    with pytest.raises(ValidationError, match=r"entry 1 .* needs file.*; entry 2 .* is the same file as entry 1 "):
        register_papers(conn, [unhashed, _record(files["first"])])
    twice = [_record(files["first"], year="2026"), _record(files["first"])]
    with pytest.raises(ValidationError, match=r"entry 1 .* year .*; entry 2 .* is the same file as entry 1 "):
        register_papers(conn, twice)
    files["second"].write_text("There again.\n")
    taken = [_record(files["first"], doi="10.1/taken"), _record(files["second"], doi="10.1/also-taken")]
    with pytest.raises(ValidationError, match=r"first\.md.*second\.md"):
        register_papers(conn, taken)


def test_a_file_registered_while_the_files_are_read_is_refused(ingested, tmp_path):
    conn, files = ingested

    def meanwhile(path):
        with contextlib.closing(get_connection(tmp_path / "test.db")) as another:
            another.execute(
                "INSERT INTO paper_paths (paper_id, path) VALUES ((SELECT max(id) FROM papers), ?)", (str(path),)
            )
            another.commit()
        return hashlib.sha256(path.read_bytes()).hexdigest()

    record = _record(files["first"])
    with (
        patch("knowledge_base.papers.compute_file_hash", side_effect=meanwhile),
        pytest.raises(ValidationError, match="already"),
    ):
        register_papers(conn, [record])
    assert get_paper(conn, title_pattern="Title of") == []
