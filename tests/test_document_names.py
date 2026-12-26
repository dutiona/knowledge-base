"""Tests for the names of file documents: their place in the declared corpus folder, or their absolute path (#724)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from unittest.mock import patch

import fitz
import pytest

from knowledge_base.documents import document_name, document_path
from knowledge_base.exceptions import NotFoundError, ValidationError
from knowledge_base.ingest import ingest_directory, ingest_file, reingest_file, remove_document
from knowledge_base.papers import get_paper_chunks, register_paper, relocate_paper
from knowledge_base.redact_store import _rebuild_summaries
from knowledge_base.settings import CORPUS_ROOT_VAR, check_environment
from knowledge_base.vision import _resolve_paper_context
from tests.conftest import add_chunk

ELSEWHERE = "https://example.org/a%20page?q=1"


@pytest.fixture
def corpus(tmp_path, monkeypatch) -> Path:
    """The declared corpus folder, with one file in a theme folder."""
    root = tmp_path.resolve() / "corpus"
    (root / "memory").mkdir(parents=True)
    (root / "memory" / "a.md").write_text("# A\n")
    monkeypatch.setenv(CORPUS_ROOT_VAR, str(root))
    return root


def _holds(conn, *names: str) -> None:
    """Make *conn*'s store hold one document under each of *names*."""
    for name in names:
        add_chunk(conn, f"What {name} says.", source_uri=name)
    conn.commit()


def test_a_file_of_the_corpus_is_named_by_its_place(kb_conn, corpus):
    assert document_name(kb_conn, corpus / "memory" / "a.md") == "corpus:/memory/a.md"
    assert document_name(kb_conn, corpus / "memory" / ".." / "overview.md") == "corpus:/overview.md"
    assert document_path("corpus:/memory/a.md") == corpus / "memory" / "a.md"


def test_a_link_to_the_corpus_names_the_same_documents(kb_conn, corpus, tmp_path, monkeypatch):
    link = tmp_path / "link"
    link.symlink_to(corpus)
    assert document_name(kb_conn, link / "memory" / "a.md") == "corpus:/memory/a.md"
    monkeypatch.setenv(CORPUS_ROOT_VAR, str(link))
    assert document_name(kb_conn, corpus / "memory" / "a.md") == "corpus:/memory/a.md"


def test_a_file_outside_the_corpus_is_refused(kb_conn, corpus, tmp_path):
    beside = tmp_path / "corpus-old" / "a.md"
    with pytest.raises(ValidationError, match="ingest_text"):
        document_name(kb_conn, beside)
    (corpus / "link.md").symlink_to(beside)
    with pytest.raises(ValidationError, match="outside"):
        document_name(kb_conn, corpus / "link.md")


def test_without_a_corpus_a_file_is_named_by_its_absolute_path(kb_conn, tmp_path):
    _holds(kb_conn, "/srv/papers/b.md", ELSEWHERE)
    path = tmp_path.resolve() / "a.md"
    assert document_name(kb_conn, path) == path.as_posix()
    assert document_path(path.as_posix()) == path


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "undeclared"])
@pytest.mark.parametrize("name", ["corpus:/memory/a.md", ELSEWHERE, "content://laptop/notes/a.md"])
def test_a_name_that_is_no_path_passes_unchanged(kb_conn, request, declared, name):
    """A paper is registered by the name a result cites, also on a machine that has no corpus."""
    _holds(kb_conn, "corpus:/memory/a.md")
    if declared:
        request.getfixturevalue("corpus")
    assert document_name(kb_conn, name) == name


def test_a_url_is_named_as_its_page_is_stored_without_a_password(kb_conn):
    add_chunk(kb_conn, "The page.", source_uri="https://example.org/paper", source_type="web")
    result = register_paper(kb_conn, "A page", source_uri="https://reader:example-pass@example.org/paper")
    assert result["abstract_chunk_id"] is not None
    assert kb_conn.execute("SELECT path FROM paper_paths").fetchone()[0] == "https://example.org/paper"


@pytest.mark.parametrize("name", ["corpus:/../a.md", "corpus:/memory/../../a.md", "corpus:/memory//a.md", "corpus:/"])
def test_a_corpus_name_that_is_not_plain_is_refused(kb_conn, corpus, name):
    with pytest.raises(ValidationError, match="plain"):
        document_name(kb_conn, name)
    with pytest.raises(ValidationError, match="plain"):
        document_path(name)


def test_a_corpus_name_that_leaves_the_folder_by_a_link_is_refused(corpus, tmp_path):
    (corpus / "out").symlink_to(tmp_path)
    with pytest.raises(ValidationError, match="outside"):
        document_path("corpus:/out/a.md")


def test_a_store_of_corpus_names_needs_the_folder_declared(kb_conn, tmp_path):
    _holds(kb_conn, "corpus:/memory/a.md")
    with pytest.raises(ValidationError, match=CORPUS_ROOT_VAR):
        document_name(kb_conn, tmp_path / "a.md")
    with pytest.raises(ValidationError, match=CORPUS_ROOT_VAR):
        document_path("corpus:/memory/a.md")


def test_a_store_of_absolute_names_is_renamed_before_the_folder_is_declared(kb_conn, corpus):
    kb_conn.execute("INSERT INTO papers (id, title) VALUES (1, 'P')")
    kb_conn.execute("INSERT INTO paper_paths (paper_id, path, is_primary) VALUES (1, '/srv/p.pdf', TRUE)")
    kb_conn.execute("INSERT INTO folder_summaries (folder_path, summary, content_hash) VALUES ('/srv', 's', 'h')")
    _holds(kb_conn, "corpus:/memory/b.md")
    # a paper's path or a folder's summary left absolute names no document
    assert document_name(kb_conn, corpus / "memory" / "a.md") == "corpus:/memory/a.md"

    kb_conn.execute("DELETE FROM chunk_occurrences")
    _holds(kb_conn, "/srv/papers/b.md")
    with pytest.raises(ValidationError, match="rebase-paths"):
        document_name(kb_conn, corpus / "memory" / "a.md")


@pytest.mark.parametrize("declared", [True, False], ids=["declared", "undeclared"])
def test_a_store_of_both_kinds_of_names_is_refused(kb_conn, tmp_path, request, declared):
    _holds(kb_conn, "corpus:/memory/b.md", "/srv/papers/b.md")
    path = request.getfixturevalue("corpus") / "memory" / "a.md" if declared else tmp_path / "a.md"
    with pytest.raises(ValidationError, match="README"):
        document_name(kb_conn, path)


def test_a_relative_corpus_folder_stops_the_start(monkeypatch):
    monkeypatch.setenv(CORPUS_ROOT_VAR, "papers")
    with pytest.raises(ValidationError, match=CORPUS_ROOT_VAR):
        check_environment()


def test_a_corpus_folder_that_does_not_exist_is_refused_when_used(kb_conn, tmp_path, monkeypatch):
    monkeypatch.setenv(CORPUS_ROOT_VAR, str(tmp_path / "missing"))
    check_environment()  # the server starts: the folder may be mounted later
    with pytest.raises(ValidationError, match="does not exist"):
        document_name(kb_conn, tmp_path / "missing" / "a.md")


# --- every reader and writer of a path ---

PAPER = "corpus:/memory/paper.pdf"
NAMES = {"corpus:/overview.md", "corpus:/memory/a.md", PAPER}


def _documents(conn) -> set[str]:
    return {name for (name,) in conn.execute("SELECT source_uri FROM chunk_occurrences")}


def _folders(conn) -> set[str]:
    return {name for (name,) in conn.execute("SELECT folder_path FROM folder_summaries")}


@pytest.fixture
def ingested(kb_conn, corpus, stub_document_embedder) -> Path:
    """The corpus folder, ingested, with a paper registered on its PDF."""
    (corpus / "overview.md").write_text("# Overview\n\nWhat the corpus holds.\n")
    with fitz.open() as pdf:
        pdf.new_page().insert_text((72, 72), "A paper about sleep and memory.")
        pdf.save(corpus / "memory" / "paper.pdf")
    results = ingest_directory(kb_conn, corpus)
    assert {result["file"] for result in results} == NAMES == _documents(kb_conn)
    assert register_paper(kb_conn, "Sleep", source_uri=str(corpus / "memory" / "paper.pdf"))["paper_id"] == 1
    return corpus


@pytest.fixture
def moved(ingested, tmp_path, monkeypatch) -> Path:
    """The same files in another folder, now the declared one; the first folder is gone."""
    elsewhere = tmp_path.resolve() / "elsewhere" / "papers"
    shutil.copytree(ingested, elsewhere)
    shutil.rmtree(ingested)
    monkeypatch.setenv(CORPUS_ROOT_VAR, str(elsewhere))
    return elsewhere


def test_a_moved_corpus_is_ingested_again_without_a_new_document(kb_conn, moved, stub_document_embedder):
    held, summaries = _documents(kb_conn), _folders(kb_conn)
    assert summaries == {"corpus:", "corpus:/memory"}
    stub_document_embedder.clear()

    assert [result["chunks_added"] for result in ingest_directory(kb_conn, moved)] == [0, 0, 0]

    assert (_documents(kb_conn), _folders(kb_conn)) == (held, summaries)
    assert stub_document_embedder == []  # neither a passage nor a folder's summary is new


def test_a_moved_file_is_reingested_into_its_document(kb_conn, moved):
    result = reingest_file(kb_conn, moved / "memory" / "a.md")
    assert result == {"file": "corpus:/memory/a.md", "chunks_deleted": 0, "chunks_added": 0}
    (moved / "memory" / "a.md").write_text("# A\n\nIt changed.\n")
    assert reingest_file(kb_conn, moved / "memory" / "a.md")["chunks_added"] == 1
    assert _documents(kb_conn) == NAMES


def test_a_moved_paper_keeps_its_passages_and_its_file(kb_conn, moved):
    assert "sleep and memory" in get_paper_chunks(kb_conn, 1)[0]["content"]
    context = _resolve_paper_context(kb_conn, 1)
    assert (context.source_uri, context.pdf_path) == (PAPER, moved / "memory" / "paper.pdf")


@pytest.mark.parametrize("act", [ingest_file, reingest_file])
def test_a_file_outside_the_corpus_is_refused_before_it_is_read(
    kb_conn, ingested, tmp_path, stub_document_embedder, act
):
    stray = tmp_path / "stray.md"
    stray.write_text("# Stray\n")
    stub_document_embedder.clear()
    with patch("knowledge_base.ingest._file_chunks") as read, pytest.raises(ValidationError, match="outside"):
        act(kb_conn, stray)
    read.assert_not_called()
    assert stub_document_embedder == []
    assert _documents(kb_conn) == NAMES


def test_a_link_out_of_the_corpus_fails_alone_in_a_folder(kb_conn, ingested, tmp_path):
    stray = tmp_path / "stray.md"
    stray.write_text("# Stray\n")
    (ingested / "memory" / "0-link.md").symlink_to(stray)
    (ingested / "memory" / "new.md").write_text("# New\n\nA new file.\n")

    results = {result["file"]: result for result in ingest_directory(kb_conn, ingested)}

    assert "outside" in results[stray.resolve().as_posix()]["error"]
    assert results["corpus:/memory/new.md"]["chunks_added"] == 1
    assert _documents(kb_conn) == NAMES | {"corpus:/memory/new.md"}


def test_a_folder_is_refused_whole_when_the_store_names_files_otherwise(kb_conn, ingested, monkeypatch):
    monkeypatch.delenv(CORPUS_ROOT_VAR)
    with patch("knowledge_base.ingest._file_chunks") as read, pytest.raises(ValidationError, match=CORPUS_ROOT_VAR):
        ingest_directory(kb_conn, ingested)
    read.assert_not_called()


def test_a_corpus_file_is_removed_only_once_it_is_known_to_be_gone(kb_conn, moved, monkeypatch):
    name = "corpus:/overview.md"
    with pytest.raises(ValidationError, match="reingest"):
        remove_document(kb_conn, name)

    monkeypatch.delenv(CORPUS_ROOT_VAR)
    with pytest.raises(ValidationError, match=CORPUS_ROOT_VAR):  # nothing here can tell
        remove_document(kb_conn, name)
    assert name in _documents(kb_conn)

    monkeypatch.setenv(CORPUS_ROOT_VAR, str(moved))
    (moved / "overview.md").unlink()
    with pytest.raises(NotFoundError, match=f"remove {name}"):
        reingest_file(kb_conn, moved / "overview.md")
    assert remove_document(kb_conn, name)["chunks_deleted"] == 1
    assert name not in _documents(kb_conn)
    assert "corpus:" not in _folders(kb_conn)


def test_a_paper_is_registered_by_path_or_by_cited_name(kb_conn, ingested, monkeypatch):
    def recorded() -> tuple:
        return tuple(kb_conn.execute("SELECT path, content_hash FROM paper_paths").fetchone())

    by_path = recorded()
    assert by_path[0] == PAPER
    kb_conn.execute("DELETE FROM paper_paths")
    register_paper(kb_conn, "Sleep, by its name", source_uri=PAPER)
    assert recorded() == by_path

    # where no corpus is declared the name still links the paper; its file cannot be read for the hash
    monkeypatch.delenv(CORPUS_ROOT_VAR)
    kb_conn.execute("DELETE FROM paper_paths")
    result = register_paper(kb_conn, "Sleep, elsewhere", source_uri=PAPER)
    assert result["abstract_chunk_id"] is not None
    assert recorded() == (PAPER, None)


def test_a_paper_relocated_in_the_corpus_takes_its_new_place(kb_conn, moved):
    (moved / "sleep").mkdir()
    file = (moved / "memory" / "paper.pdf").rename(moved / "sleep" / "paper.pdf")
    result = relocate_paper(kb_conn, 1, str(file))
    assert (result["old_path"], result["new_path"]) == (PAPER, "corpus:/sleep/paper.pdf")
    assert _documents(kb_conn) == NAMES - {PAPER} | {"corpus:/sleep/paper.pdf"}


def test_the_redaction_rebuilds_the_summaries_of_corpus_folders(kb_conn, ingested):
    kb_conn.execute("DELETE FROM folder_summaries")
    kb_conn.execute("DELETE FROM folder_summaries_vec")
    kb_conn.commit()
    assert _rebuild_summaries(kb_conn) == 2
    assert _folders(kb_conn) == {"corpus:", "corpus:/memory"}


def test_both_reingest_surfaces_find_the_paper_by_its_name(kb_conn, moved, tmp_path, capsys):
    from knowledge_base.indexer import main
    from knowledge_base.routes import ingestion

    file = str(moved / "memory" / "paper.pdf")
    with (
        patch.object(ingestion, "_get_conn", return_value=kb_conn),
        patch("knowledge_base.jobs.submit_job", return_value=1) as submit,
    ):
        assert json.loads(ingestion.reingest(file))["file"] == PAPER
        assert [call.args[1:3] for call in submit.call_args_list] == [(1, "auto_relate")]

        submit.reset_mock()
        db = kb_conn.execute("PRAGMA database_list").fetchone()["file"]
        with patch("knowledge_base.indexer._drain_jobs", return_value=[]):
            main(["--db", db, "reingest", file])
        assert json.loads(capsys.readouterr().out)["file"] == PAPER
        assert [call.args[1:3] for call in submit.call_args_list] == [(1, "auto_relate")]
