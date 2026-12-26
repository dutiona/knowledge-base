"""Tests for rebase_paths: moving every file name of a store from one folder to another (#724)."""

from __future__ import annotations

import sqlite3

import pytest

from knowledge_base.db import insert_chunk_vec, require_active_space
from knowledge_base.documents import rebase_paths
from knowledge_base.exceptions import ValidationError
from knowledge_base.folder_summaries import update_folder_summary
from knowledge_base.ingest import ingest_text
from knowledge_base.papers import register_paper
from knowledge_base.utils import serialize_f32
from tests.conftest import add_chunk
from tests.declared_env import TEST_EMBED_DIM

OLD = "/corpus/agent-memory"
NEW = "/srv/shared/papers"
#: Documents that share the old folder's leading characters, but lie outside it.
BESIDE = (f"{OLD}-old/retrieval/notes.md", "/corpus/AGENT-MEMORY/retrieval/notes.md")
INSIDE = ("overview.md", "retrieval/paper.md", "retrieval/notes.md", "consolidation/sleep.md")


@pytest.fixture
def store(kb_conn, stub_document_embedder) -> sqlite3.Connection:
    """Two theme folders and a file beside them, with everything that can name a file or a folder."""
    names = [f"{OLD}/{name}" for name in INSIDE] + list(BESIDE)
    for number, name in enumerate(names):
        ingest_text(kb_conn, f"Passage number {number}.", source_uri=name, source_type="markdown", session_id="s1")
    for folder in sorted({name.rsplit("/", 1)[0] for name in names}):
        assert update_folder_summary(kb_conn, folder)

    paper = f"{OLD}/retrieval/paper.md"
    paper_id = register_paper(kb_conn, "A paper", source_uri=paper)["paper_id"]
    register_paper(kb_conn, "A paper beside", source_uri=BESIDE[0])
    figure = add_chunk(kb_conn, "A figure.", source_uri=paper, source_type="figure", chunk_index=1_000_000)
    insert_chunk_vec(kb_conn, figure, [0.1] * TEST_EMBED_DIM)
    kb_conn.execute("INSERT INTO jobs (paper_id, job_type) VALUES (?, 'auto_relate')", (paper_id,))
    kb_conn.execute(
        "INSERT INTO folder_summary_truncations (folder_path, space_name, tokens_before, tokens_after)"
        " VALUES (?, ?, 100, 50)",
        (f"{OLD}/retrieval", require_active_space(kb_conn)["name"]),
    )
    kb_conn.commit()
    return kb_conn


def _dump(conn: sqlite3.Connection) -> list[str]:
    """Every row of every table, the shadow tables that hold the vectors included."""
    return list(conn.iterdump())


def _names_under(conn: sqlite3.Connection, folder: str) -> list[tuple[str, str]]:
    """Every (table, value) of a text value that is *folder* or lies under it."""
    tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return [
        (table, value)
        for table in tables
        for row in conn.execute(f"SELECT * FROM [{table}]")  # noqa: S608
        for value in row
        if isinstance(value, str) and f"{value}/".startswith(f"{folder}/")
    ]


def _documents(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT source_uri FROM chunk_occurrences")}


def test_a_folder_moves_and_comes_back(store):
    before = _dump(store)

    moved = rebase_paths(store, f"{OLD}/", f"{NEW}/")

    assert moved == {"documents": 4, "papers": 1, "folders": 3}
    assert _documents(store) == {f"{NEW}/{name}" for name in INSIDE} | set(BESIDE)
    assert _names_under(store, OLD) == []
    assert {table for table, _ in _names_under(store, NEW)} >= {
        "chunk_occurrences",
        "document_sessions",
        "paper_paths",
        "folder_summaries",
        "folder_summary_truncations",
    }
    assert store.execute("SELECT COUNT(*) FROM folder_summaries_vec WHERE folder_path = ?", (NEW,)).fetchone()[0] == 1
    assert not store.in_transaction

    assert rebase_paths(store, NEW, OLD) == moved
    assert _dump(store) == before


def test_one_files_whole_name_moves_into_a_folder_that_holds_documents(store):
    before = _dump(store)
    old, new = f"{OLD}/retrieval/notes.md", f"{OLD}/consolidation/notes.md"

    assert rebase_paths(store, old, new) == {"documents": 1, "papers": 0, "folders": 0}
    assert new in _documents(store)
    assert _names_under(store, old) == []

    rebase_paths(store, new, old)
    assert _dump(store) == before


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        ("corpus/agent-memory", NEW, "absolute path"),
        (OLD, "", "absolute path"),
        (OLD, OLD, "neither"),
        (OLD, f"{OLD}/", "neither"),
        (OLD, f"{OLD}/retrieval", "neither"),
        (f"{OLD}/retrieval", OLD, "neither"),
        ("/", NEW, "neither"),
        (OLD, "/", "neither"),
        ("/corpus/nothing", NEW, "no name is stored"),
        (OLD, "/srv//corpus", "plain path"),
        (OLD, "//srv/corpus", "plain path"),
        (OLD, "/srv/../corpus", "plain path"),
        ("/corpus/./agent-memory", NEW, "plain path"),
    ],
)
def test_a_move_that_cannot_be_made_changes_nothing(store, old, new, reason):
    before = _dump(store)
    with pytest.raises(ValidationError, match=reason):
        rebase_paths(store, old, new)
    assert _dump(store) == before
    assert not store.in_transaction


@pytest.mark.parametrize(
    ("sql", "name"),
    [
        ("INSERT INTO document_sessions (source_uri, session_id) VALUES (?, 's2')", f"{NEW}/elsewhere/z.md"),
        ("INSERT INTO paper_paths (paper_id, path, is_primary) VALUES (1, ?, FALSE)", NEW),
        ("INSERT INTO folder_summaries (folder_path, summary, content_hash) VALUES (?, 's', 'h')", f"{NEW}/elsewhere"),
        ("INSERT INTO folder_summaries_vec (embedding, folder_path) VALUES (?, ?)", f"{NEW}/elsewhere"),
        (None, f"{NEW}/elsewhere/z.md"),
    ],
    ids=["session", "paper-path", "folder-summary", "folder-vector", "document"],
)
def test_a_name_already_at_the_new_folder_refuses_the_move(store, sql, name):
    if sql is None:
        add_chunk(store, "A passage nothing else holds.", source_uri=name)
    elif "folder_summaries_vec" in sql:
        store.execute(sql, (serialize_f32([0.1] * TEST_EMBED_DIM), name))
    else:
        store.execute(sql, (name,))
    store.commit()
    before = _dump(store)

    with pytest.raises(ValidationError, match="already stored"):
        rebase_paths(store, OLD, NEW)

    assert _dump(store) == before


def test_a_failure_part_way_changes_nothing(store):
    store.execute("CREATE TRIGGER boom BEFORE UPDATE ON paper_paths BEGIN SELECT RAISE(ABORT, 'boom'); END")
    store.commit()
    before = _dump(store)

    with pytest.raises(sqlite3.IntegrityError, match="boom"):
        rebase_paths(store, OLD, NEW)

    assert _dump(store) == before
    assert not store.in_transaction


# --- to portable names and back ---

CORPUS = "corpus:/"


@pytest.fixture
def corpus_store(store) -> sqlite3.Connection:
    """The store without the documents that lie beside the corpus folder; a paper's path there stays."""
    store.execute("DELETE FROM chunk_occurrences WHERE source_uri IN (?, ?)", BESIDE)
    store.execute("DELETE FROM document_sessions WHERE source_uri IN (?, ?)", BESIDE)
    store.commit()
    return store


def test_a_corpus_moves_to_portable_names_and_comes_back(corpus_store):
    before = _dump(corpus_store)

    moved = rebase_paths(corpus_store, OLD, CORPUS)

    # beside the corpus folder: one paper's path, and two folders' summaries
    assert moved == {"documents": 4, "papers": 1, "folders": 3, "papers_left": 1, "folders_left": 2}
    assert _documents(corpus_store) == {f"{CORPUS}{name}" for name in INSIDE}
    assert _names_under(corpus_store, OLD) == []
    folders = {name for (name,) in corpus_store.execute("SELECT folder_path FROM folder_summaries")}
    assert {"corpus:", "corpus:/retrieval", "corpus:/consolidation"} < folders

    back = rebase_paths(corpus_store, CORPUS, OLD)
    assert (back["documents"], back["papers"], back["folders"]) == (4, 1, 3)
    assert _dump(corpus_store) == before


def test_a_paper_whose_path_is_a_url_stays_and_is_counted(corpus_store):
    corpus_store.execute("INSERT INTO papers (id, title) VALUES (77, 'A page')")
    corpus_store.execute("INSERT INTO paper_paths (paper_id, path) VALUES (77, 'https://example.org/p')")
    corpus_store.commit()
    assert rebase_paths(corpus_store, OLD, CORPUS)["papers_left"] == 2
    kept = corpus_store.execute("SELECT path FROM paper_paths WHERE paper_id = 77").fetchone()[0]
    assert kept == "https://example.org/p"


def test_a_move_that_would_mix_the_corpus_with_absolute_names_is_refused(store):
    before = _dump(store)
    with pytest.raises(ValidationError, match="2 file documents lie outside"):
        rebase_paths(store, OLD, CORPUS)
    assert _dump(store) == before


def test_part_of_a_corpus_does_not_go_back_to_absolute_names(corpus_store):
    rebase_paths(corpus_store, OLD, CORPUS)
    before = _dump(corpus_store)
    with pytest.raises(ValidationError, match="2 file documents lie outside"):  # overview.md and consolidation/
        rebase_paths(corpus_store, "corpus:/retrieval", f"{OLD}/retrieval")
    assert _dump(corpus_store) == before


def test_a_mixed_store_is_brought_together_one_file_at_a_time(corpus_store):
    rebase_paths(corpus_store, OLD, CORPUS)
    strays = [f"{OLD}/retrieval/late.md", "/elsewhere/other.md"]
    for number, name in enumerate(strays):
        ingest_text(corpus_store, f"Added too late, {number}.", source_uri=name, source_type="markdown")

    assert rebase_paths(corpus_store, strays[0], "corpus:/retrieval/late.md")["documents"] == 1
    assert rebase_paths(corpus_store, strays[1], "corpus:/late/other.md")["documents"] == 1

    assert _documents(corpus_store) == {f"{CORPUS}{n}" for n in (*INSIDE, "retrieval/late.md", "late/other.md")}


def test_a_folder_moves_inside_the_corpus(corpus_store):
    rebase_paths(corpus_store, OLD, CORPUS)
    assert rebase_paths(corpus_store, "corpus:/retrieval", "corpus:/search")["documents"] == 2
    assert "corpus:/search/paper.md" in _documents(corpus_store)


@pytest.mark.parametrize(
    ("old", "new", "reason"),
    [
        (OLD, "corpus:/a/../b", "plain"),
        (OLD, "corpus:/a//b", "plain"),
        (OLD, "corpus://", "plain"),
        (OLD, "corpus:", "absolute path or a corpus:/ name"),
        (OLD, "https://example.org/", "absolute path or a corpus:/ name"),
        ("content://laptop", CORPUS, "absolute path or a corpus:/ name"),
        ("corpus:/retrieval", CORPUS, "neither"),
        (CORPUS, NEW, "no name is stored"),
    ],
)
def test_a_corpus_prefix_that_cannot_be_moved_is_refused(corpus_store, old, new, reason):
    before = _dump(corpus_store)
    with pytest.raises(ValidationError, match=reason):
        rebase_paths(corpus_store, old, new)
    assert _dump(corpus_store) == before


def test_one_file_does_not_take_the_name_of_the_corpus_folder(corpus_store):
    """A folder's name is no name for a file: no ingest would find it, and swapping the arguments could not undo it."""
    corpus_store.execute("DELETE FROM chunk_occurrences WHERE source_uri != ?", (f"{OLD}/overview.md",))
    corpus_store.commit()
    before = _dump(corpus_store)
    with pytest.raises(ValidationError, match="is one file"):
        rebase_paths(corpus_store, f"{OLD}/overview.md", CORPUS)
    assert _dump(corpus_store) == before

    rebase_paths(corpus_store, f"{OLD}/overview.md", "corpus:/overview.md")
    with pytest.raises(ValidationError, match="is one file"):
        rebase_paths(corpus_store, "corpus:/overview.md", "/")


def test_a_place_of_the_corpus_already_taken_refuses_the_move(corpus_store):
    rebase_paths(corpus_store, OLD, CORPUS)
    ingest_text(corpus_store, "Again.", source_uri=f"{OLD}/overview.md", source_type="markdown")
    with pytest.raises(ValidationError, match="already stored"):
        rebase_paths(corpus_store, f"{OLD}/overview.md", "corpus:/overview.md")
