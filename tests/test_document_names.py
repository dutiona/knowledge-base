"""Tests for the names of file documents: their place in the declared corpus folder, or their absolute path (#724)."""

from __future__ import annotations

from pathlib import Path

import pytest

from knowledge_base.documents import document_name, document_path
from knowledge_base.exceptions import ValidationError
from knowledge_base.settings import CORPUS_ROOT_VAR, check_environment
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
