"""Schema-version + backup-before-migrate framework (#450).

Covers the 4 acceptance criteria and the review-hardened seams (WAL-safe restore,
stamp-validate split, atomic backup, in-memory guards).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

import pytest

from knowledge_base import migrate as m
from knowledge_base.db import (
    _migrate_normalize_source_uri,
    get_connection,
    init_schema,
    insert_chunk_vec,
    rename_document,
)
from knowledge_base.exceptions import KnowledgeBaseError
from knowledge_base.utils import content_hash
from tests.conftest import (
    _way_back_to,
    add_chunk,
    add_revision,
    assert_current_chunks,
    roll_back_v7,
    roll_back_v8,
    roll_back_v9,
    roll_back_v10,
)
from tests.declared_env import TEST_EMBED_DIM


def _seed(conn: sqlite3.Connection) -> int:
    add_chunk(conn, "c1", source_uri="a.md", source_type="note")
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]


# --- version read/write --------------------------------------------------------


def test_fresh_db_stamps_current_version(tmp_path):  # AC-1
    conn = get_connection(tmp_path / "k.db")
    init_schema(conn)
    assert m.get_schema_version(conn) == m.CURRENT_SCHEMA_VERSION


def test_get_schema_version_missing_config_returns_none():
    conn = sqlite3.connect(":memory:")
    assert m.get_schema_version(conn) is None


def test_get_schema_version_corrupt_raises():
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    conn.execute("INSERT INTO config VALUES ('schema_version', 'notanint')")
    with pytest.raises(KnowledgeBaseError):
        m.get_schema_version(conn)


def test_set_schema_version_stores_text(tmp_path):  # F6
    conn = get_connection(tmp_path / "k.db")
    init_schema(conn)
    m.set_schema_version(conn, 5)
    val = conn.execute("SELECT value FROM config WHERE key='schema_version'").fetchone()[0]
    assert val == "5" and isinstance(val, str)


# --- init_schema validate-then-converge (F2) -----------------------------------


def test_init_schema_early_returns_when_current(tmp_path):
    conn = get_connection(tmp_path / "k.db")
    init_schema(conn)
    init_schema(conn)  # second call: version == CURRENT → no-op
    assert m.get_schema_version(conn) == m.CURRENT_SCHEMA_VERSION


def test_init_schema_raises_on_newer_db(tmp_path, monkeypatch):
    conn = get_connection(tmp_path / "k.db")
    init_schema(conn)  # stamps the current version
    monkeypatch.setattr(m, "CURRENT_SCHEMA_VERSION", m.CURRENT_SCHEMA_VERSION - 1)  # pretend code is older
    with pytest.raises(KnowledgeBaseError, match="newer"):
        init_schema(conn)


def test_init_schema_raises_when_behind(tmp_path, monkeypatch):
    conn = get_connection(tmp_path / "k.db")
    init_schema(conn)  # stamps the current version
    monkeypatch.setattr(m, "CURRENT_SCHEMA_VERSION", m.CURRENT_SCHEMA_VERSION + 1)  # pretend code is newer
    with pytest.raises(KnowledgeBaseError, match=r"behind|migrate"):
        init_schema(conn)


# --- backup path resolution (F3, F8) -------------------------------------------


def test_resolve_backup_path_beside_db(tmp_path):
    conn = get_connection(tmp_path / "k.db")
    init_schema(conn)
    p = m.resolve_backup_path(conn)
    assert p is not None
    assert p.parent == tmp_path / "backups"
    assert p.suffix == ".db"


def test_resolve_backup_path_memory_returns_none():
    conn = sqlite3.connect(":memory:")
    assert m.resolve_backup_path(conn) is None


# --- backup + restore (R1, R5; AC-2) -------------------------------------------


def test_backup_creates_self_contained_file(tmp_path):  # AC-2
    conn = get_connection(tmp_path / "k.db")
    init_schema(conn)
    _seed(conn)
    bp = m.resolve_backup_path(conn)
    assert bp is not None
    out = m.backup_database(conn, bp)
    assert out.is_file()
    b = sqlite3.connect(f"file:{out.as_posix()}?mode=ro", uri=True)
    try:
        assert b.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert b.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 1
    finally:
        b.close()


def test_restore_backup_roundtrip_deletes_sidecars(tmp_path):  # R1
    db = tmp_path / "k.db"
    conn = get_connection(db)
    init_schema(conn)
    n = _seed(conn)
    bp = m.resolve_backup_path(conn)
    assert bp is not None
    bp = m.backup_database(conn, bp)
    conn.execute("DELETE FROM chunk_occurrences")
    conn.commit()
    conn.close()
    Path(str(db) + "-wal").write_bytes(b"stale")  # orphan sidecar
    m.restore_backup(db, bp)
    assert not Path(str(db) + "-wal").exists()  # sidecar deleted
    conn2 = get_connection(db)
    try:
        assert conn2.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == n
        assert conn2.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn2.close()


# --- migrate() (no-op for v1; restore-on-fail keystone, AC-4) ------------------


def test_migrate_v1_is_noop(tmp_path):
    conn = get_connection(tmp_path / "k.db")
    init_schema(conn)
    rep = m.migrate(conn)
    assert rep["pending"] == []
    assert rep["backup_path"] is None
    assert rep["applied"] == []


def test_migrate_aborts_when_db_busy(tmp_path, monkeypatch):  # E (offline guard)
    db = tmp_path / "k.db"
    conn = get_connection(db)
    init_schema(conn)
    nxt = m.CURRENT_SCHEMA_VERSION + 1
    monkeypatch.setattr(m, "CURRENT_SCHEMA_VERSION", nxt)
    monkeypatch.setattr(m, "_MIGRATIONS", {nxt: lambda c: None})
    conn.execute("PRAGMA busy_timeout=0")  # don't wait on the lock
    holder = sqlite3.connect(db)  # a second "server" holds a write lock
    holder.execute("BEGIN IMMEDIATE")
    holder.execute("INSERT INTO config VALUES ('lockx', 'y')")
    try:
        with pytest.raises(KnowledgeBaseError, match="busy"):
            m.migrate(conn)
        assert not (tmp_path / "backups").exists()  # aborted before any backup
    finally:
        holder.rollback()
        holder.close()


def test_a_store_that_is_locked_is_not_read_as_a_new_one(tmp_path):
    """No version means a new store, which ``migrate`` then builds: only a missing table may say so."""
    db = tmp_path / "k.db"
    conn = get_connection(db)
    init_schema(conn)
    conn.execute("PRAGMA journal_mode = DELETE")  # in WAL mode a writer does not lock a reader out
    conn.close()
    holder, reader = sqlite3.connect(db, isolation_level=None), sqlite3.connect(db, timeout=0)
    try:
        holder.execute("BEGIN EXCLUSIVE")
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            m.get_schema_version(reader)
    finally:
        holder.close()
        reader.close()


@pytest.mark.parametrize("committed", [False, True])
def test_failed_migration_restores_backup(tmp_path, monkeypatch, committed):  # AC-4 keystone
    db = tmp_path / "k.db"
    conn = get_connection(db)
    init_schema(conn)
    before = _seed(conn)

    def boom(c: sqlite3.Connection) -> None:
        c.execute("DELETE FROM chunk_occurrences")  # destructive mutation
        if committed:  # beyond the step's own rollback: only the backup undoes it
            c.execute("COMMIT")
        raise RuntimeError("boom")

    current = m.CURRENT_SCHEMA_VERSION
    monkeypatch.setattr(m, "CURRENT_SCHEMA_VERSION", current + 1)
    monkeypatch.setattr(m, "_MIGRATIONS", {current + 1: boom})

    with pytest.raises(RuntimeError, match="boom"):
        m.migrate(conn, backup_dir=tmp_path / "bk")

    # Immediately after restore (no connection open): the live WAL sidecars were
    # deleted, so no orphan can replay the partial migration on next open.
    assert not Path(str(db) + "-wal").exists()
    assert not Path(str(db) + "-shm").exists()

    conn2 = get_connection(db)  # migrate closed the original conn on failure
    try:
        assert m.get_schema_version(conn2) == current, "version must NOT advance"
        assert conn2.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == before
        assert conn2.execute("SELECT COUNT(*) FROM chunk_occurrences").fetchone()[0] == before
        assert conn2.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn2.close()


def test_a_store_whose_backup_is_damaged_is_not_migrated(tmp_path, monkeypatch):
    """The backup is the way back from a failed step, so no step runs on a store that cannot give a sound one."""
    db = tmp_path / "k.db"
    conn = get_connection(db)
    init_schema(conn)
    conn.execute("INSERT INTO papers (title) VALUES ('A')")
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute("INSERT INTO jobs (paper_id, job_type, status) VALUES (1, 'auto_relate', 'no such status')")
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    conn.commit()
    current, ran = m.CURRENT_SCHEMA_VERSION, []
    monkeypatch.setattr(m, "CURRENT_SCHEMA_VERSION", current + 1)
    monkeypatch.setattr(m, "_MIGRATIONS", {current + 1: ran.append})

    with pytest.raises(KnowledgeBaseError, match=r"backup failed integrity_check.*CHECK constraint failed in jobs"):
        m.migrate(conn, backup_dir=tmp_path / "bk")

    conn.close()
    assert ran == []
    assert m.peek_schema_version(db) == current
    assert list((tmp_path / "bk").glob("*.db")) == []  # nothing that passes for a backup


# --- peek + report (Phase 3, F7) -----------------------------------------------


def test_peek_missing_file_returns_none(tmp_path):
    p = tmp_path / "nope.db"
    assert m.peek_schema_version(p) is None
    assert not p.exists()  # read-only peek must not create it


def test_peek_reads_stamped_version(tmp_path):
    db = tmp_path / "k.db"
    conn = get_connection(db)
    init_schema(conn)
    conn.close()
    assert m.peek_schema_version(db) == m.CURRENT_SCHEMA_VERSION


def test_schema_report_matches(tmp_path):  # AC-3
    db = tmp_path / "k.db"
    conn = get_connection(db)
    init_schema(conn)
    conn.close()
    r = m.schema_report(db)
    assert r["matches"] is True
    assert r["schema_version"] == m.CURRENT_SCHEMA_VERSION
    assert r["newer"] is False


def test_schema_report_unstamped_is_mismatch(tmp_path):  # AC-3
    r = m.schema_report(tmp_path / "nope.db")
    assert r["matches"] is False
    assert r["schema_version"] is None


def test_normalize_source_uri_migration_still_works(tmp_path):
    # The legacy idempotent build is now the v1 baseline; it still normalizes.
    db = tmp_path / "k.db"
    conn = get_connection(db)
    init_schema(conn)
    roll_back_v7(conn)  # the step runs before v7 moves the column it rewrites
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index)"
        r" VALUES ('h2', 'c', 'note', 'C:\a\b.md', 0)"
    )
    conn.commit()
    _migrate_normalize_source_uri(conn)
    conn.commit()
    got = conn.execute("SELECT source_uri FROM chunks WHERE content_hash='h2'").fetchone()[0]
    assert got == "C:/a/b.md"


# --- schema v7: the documents that hold a chunk (#611) --------------------------


def _v6_store(path, *, stamped: bool = True) -> sqlite3.Connection:
    """A v6 store: two chunks of one document in one session and one of another in two, each with its vector."""
    conn = get_connection(path)
    init_schema(conn)
    roll_back_v7(conn)
    for i, (uri, source_type) in enumerate((("/d/a.pdf", "pdf"), ("/d/a.pdf", "pdf"), ("/d/b.md", "markdown")), 1):
        conn.execute(
            "INSERT INTO chunks (id, content_hash, content, source_type, source_uri, chunk_index, chunk_strategy,"
            " metadata, created_at) VALUES (?, ?, ?, ?, ?, ?, 'semantic', ?, '2026-01-01 00:00:00')",
            (i * 10, f"h{i}", f"passage number {i}", source_type, uri, i, f'{{"pages": [{i}]}}' if i != 3 else None),
        )
        insert_chunk_vec(conn, i * 10, [float(i)] * TEST_EMBED_DIM)
    conn.executemany(
        "INSERT INTO chunk_sessions (chunk_id, session_id) VALUES (?, ?)",
        [(10, "s1"), (20, "s1"), (30, "s1"), (30, "s2")],
    )
    if not stamped:
        conn.execute("DELETE FROM config WHERE key = 'schema_version'")
    conn.commit()
    return conn


def _shape(conn: sqlite3.Connection) -> list[tuple]:
    """Every object of the schema, with the SQL of those v7 to v10 made, and the columns of ``chunks`` by name."""
    made = {"chunk_occurrences", "document_sessions", "passages", "all_passages", "documents"}
    made |= {"search_names", "chunks_named", "chunks_fts", "chunks_ai", "chunks_ad", "chunks_au"}
    made |= {
        "current_chunks",
        *(name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'trigger'")),
    }
    objects = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
    columns = conn.execute("SELECT 'column', name, type FROM pragma_table_info('chunks') ORDER BY name").fetchall()
    shown = [(t, name, " ".join(sql.split()) if name in made else None) for t, name, sql in objects]
    return shown + [tuple(c) for c in columns]


def _columns(conn: sqlite3.Connection) -> set[str]:
    return {r[0] for r in conn.execute("SELECT name FROM pragma_table_info('chunks')")}


def test_every_origin_converges_to_one_shape(tmp_path):
    fresh = get_connection(tmp_path / "fresh.db")
    init_schema(fresh)
    unversioned = _v6_store(tmp_path / "unversioned.db", stamped=False)
    init_schema(unversioned)
    old = _v6_store(tmp_path / "v5.db")
    old.execute("DROP TABLE query_log")
    m.set_schema_version(old, 5)
    old.commit()
    assert m.migrate(old, backup_dir=tmp_path / "backups")["applied"] == [6, 7, 8, 9, 10]

    names = {name for _type, name, *_ in _shape(fresh)}
    assert {"chunk_occurrences", "document_sessions", "passages", "all_passages", "documents", "search_names"} <= names
    assert "current_chunks" in names
    assert not [name for name in names if name.startswith("folder_summ")]
    assert _shape(fresh) == _shape(unversioned) == _shape(old)
    assert _columns(fresh) == {"id", "content_hash", "content", "created_at"}
    assert [m.get_schema_version(conn) for conn in (fresh, unversioned, old)] == [10, 10, 10]


def test_a_first_start_killed_inside_its_last_steps_restarts(tmp_path, monkeypatch):
    db = tmp_path / "k.db"
    _v6_store(db, stamped=False).close()

    def _killed(*_args):
        raise KeyboardInterrupt

    conn = get_connection(db)
    with monkeypatch.context() as patched, pytest.raises(KeyboardInterrupt):
        patched.setattr(m, "set_schema_version", _killed)
        init_schema(conn)
    conn.close()
    conn = get_connection(db)
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE name = 'chunk_occurrences'").fetchone()[0] == 0
    assert conn.execute("SELECT source_uri FROM chunks WHERE id = 30").fetchone()[0] == "/d/b.md"

    init_schema(conn)
    assert m.get_schema_version(conn) == 10
    assert conn.execute("SELECT COUNT(*) FROM passages").fetchone()[0] == 3


def test_v7_keeps_ids_vectors_full_text_and_sessions(tmp_path):
    conn = _v6_store(tmp_path / "k.db")
    vectors = conn.execute("SELECT rowid, embedding, chunk_id FROM chunks_vec ORDER BY rowid").fetchall()

    m.migrate(conn, backup_dir=tmp_path / "backups")

    rows = conn.execute(
        "SELECT id, content, source_uri, source_type, chunk_index, chunk_strategy, metadata, ingested_at"
        " FROM passages ORDER BY occurrence_id"
    )
    then = "2026-01-01 00:00:00"
    assert [tuple(r) for r in rows] == [
        (10, "passage number 1", "/d/a.pdf", "pdf", 1, "semantic", '{"pages": [1]}', then),
        (20, "passage number 2", "/d/a.pdf", "pdf", 2, "semantic", '{"pages": [2]}', then),
        (30, "passage number 3", "/d/b.md", "markdown", 3, "semantic", "{}", then),
    ]
    assert conn.execute("SELECT rowid, embedding, chunk_id FROM chunks_vec ORDER BY rowid").fetchall() == vectors
    assert len(conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'passage'").fetchall()) == 3
    sessions = conn.execute("SELECT source_uri, session_id FROM document_sessions ORDER BY 1, 2")
    assert [tuple(r) for r in sessions] == [("/d/a.pdf", "s1"), ("/d/b.md", "s1"), ("/d/b.md", "s2")]
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_the_way_back_keeps_ids_first_holders_and_the_query_log(tmp_path):
    """The README's SQL gives back the v6 store, first holders only; `migrate` then takes it to v7 again."""
    conn = _v6_store(tmp_path / "k.db")
    per_chunk = (
        "SELECT id, content_hash, content, source_type, source_uri, chunk_index, chunk_strategy,"
        " coalesce(metadata, '{}'), created_at FROM chunks ORDER BY id"
    )
    before = [tuple(r) for r in conn.execute(per_chunk)]
    m.migrate(conn, backup_dir=tmp_path / "backups")
    conn = get_connection(tmp_path / "k.db")
    conn.execute("INSERT INTO documents VALUES ('/d/z.md', 1, '2026-01-02 00:00:00')")
    conn.execute(
        "INSERT INTO chunk_occurrences (chunk_id, source_uri, source_type, chunk_index)"
        " VALUES (10, '/d/z.md', 'note', 9)"
    )
    later = add_chunk(conn, "stored after the upgrade", source_uri="/d/new.md")
    conn.execute("INSERT INTO document_sessions VALUES ('/d/new.md', 's3')")
    conn.execute("INSERT INTO query_log (query, top_k, mode, keyword_prefilter) VALUES ('opening', 10, 'fts', 0)")
    conn.commit()

    roll_back_v7(conn)

    assert m.get_schema_version(conn) == 6
    assert [tuple(r) for r in conn.execute(per_chunk)][:3] == before
    assert conn.execute("SELECT source_uri FROM chunks WHERE id = ?", (later,)).fetchone()[0] == "/d/new.md"
    sessions = conn.execute("SELECT chunk_id, session_id FROM chunk_sessions ORDER BY 1, 2").fetchall()
    assert [tuple(r) for r in sessions] == [(10, "s1"), (20, "s1"), (30, "s1"), (30, "s2"), (later, "s3")]
    assert [r[0] for r in conn.execute("SELECT query FROM query_log")] == ["opening"]
    assert len(conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'passage OR upgrade'").fetchall()) == 4
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []

    assert m.migrate(conn, backup_dir=tmp_path / "backups")["applied"] == [7, 8, 9, 10]
    assert conn.execute("SELECT COUNT(*) FROM passages").fetchone()[0] == 4


# --- schema v8: a document's revisions (#677) -----------------------------------

PAGE = "https://page.example.test/api"


def _v7_store(path) -> sqlite3.Connection:
    """A v7 store: a passage two documents share, a page that already holds two texts, a session and a logged search."""
    conn = get_connection(path)
    init_schema(conn)
    roll_back_v7(conn)
    with patch.object(m, "CURRENT_SCHEMA_VERSION", 7):  # as the release before made it, not as the way back leaves it
        m.migrate(conn, backup_dir=path.parent / "backups")
    held = [
        ("a shared passage", "/d/a.pdf", 0, "2026-01-01 00:00:00"),
        ("a passage of one", "/d/a.pdf", 1, "2026-01-01 00:00:00"),
        ("the call takes two arguments", PAGE, 0, "2026-01-02 00:00:00"),
        ("the call takes three arguments", PAGE, 0, "2026-01-03 00:00:00"),
    ]
    for i, (text, uri, index, at) in enumerate(held, 1):
        conn.execute("INSERT INTO chunks (id, content_hash, content) VALUES (?, ?, ?)", (i, content_hash(text), text))
        insert_chunk_vec(conn, i, [float(i)] * TEST_EMBED_DIM)
        _hold_v7(conn, i, uri, index, at)
    _hold_v7(conn, 1, "/d/b.pdf", 0, "2026-01-04 00:00:00")
    conn.execute("INSERT INTO document_sessions VALUES ('/d/a.pdf', 's1')")
    conn.execute("INSERT INTO query_log (query, top_k, mode, keyword_prefilter) VALUES ('arguments', 10, 'fts', 0)")
    conn.commit()
    return conn


def _hold_v7(conn: sqlite3.Connection, chunk_id: int, uri: str, index: int, at: str) -> None:
    conn.execute(
        "INSERT INTO chunk_occurrences (chunk_id, source_uri, source_type, chunk_index, ingested_at)"
        " VALUES (?, ?, 'pdf', ?, ?)",
        (chunk_id, uri, index, at),
    )


def _served(conn: sqlite3.Connection) -> tuple[list, list]:
    """The rows of ``passages`` by v7's columns, and the full-text hits of a query."""
    rows = conn.execute(
        "SELECT id, content_hash, content, occurrence_id, source_uri, source_type, chunk_index, chunk_strategy,"
        " metadata, ingested_at FROM passages ORDER BY occurrence_id"
    )
    hits = conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'arguments OR passage' ORDER BY rowid")
    return [tuple(r) for r in rows], [r[0] for r in hits]


def _tables(conn: sqlite3.Connection) -> dict[str, list[tuple]]:
    """Every row of every table a reader's data is in; the shadow tables hold the vectors.

    Without the segments of the full-text index, whose bytes depend on its rebuilds: ``_served`` reads what it finds.
    """
    names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")]
    return {
        name: sorted((tuple(r) for r in conn.execute(f"SELECT * FROM [{name}]")), key=repr)  # noqa: S608
        for name in names
        if not name.startswith(("folder_summ", "sqlite_", "chunks_fts"))
    }


def test_v8_serves_what_v7_served(tmp_path):
    conn = _v7_store(tmp_path / "k.db")
    before = _served(conn)

    assert m.migrate(conn, backup_dir=tmp_path / "backups")["applied"] == [8, 9, 10]

    assert _served(conn) == before
    documents = [tuple(r) for r in conn.execute("SELECT source_uri, head, observed_at FROM documents ORDER BY 1")]
    assert documents == [
        ("/d/a.pdf", 1, "2026-01-01 00:00:00"),
        ("/d/b.pdf", 1, "2026-01-04 00:00:00"),
        (PAGE, 1, "2026-01-03 00:00:00"),
    ]
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []


def test_the_way_back_to_v7_changes_no_row_and_v8_applies_again(tmp_path):
    conn = _v7_store(tmp_path / "k.db")
    shape, before = _shape(conn), _tables(conn)
    m.migrate(conn, backup_dir=tmp_path / "backups")

    roll_back_v8(conn)

    assert m.get_schema_version(conn) == 7
    assert _tables(conn) == before
    assert _shape(conn) == shape
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert m.migrate(conn, backup_dir=tmp_path / "backups")["applied"] == [8, 9, 10]


def test_the_way_back_to_v7_gives_the_release_before_its_summary_tables(tmp_path):
    """v0.2.0-rc.7 writes to all three (#723): without one, its ``remove``, ``rebase-paths`` and ``re-embed`` fail."""
    conn = _v7_store(tmp_path / "k.db")
    (space,) = conn.execute("SELECT name FROM embed_spaces").fetchone()

    conn.execute("INSERT INTO folder_summaries (folder_path, summary, content_hash) VALUES ('/d', 's', 'h')")
    conn.execute("INSERT INTO folder_summaries_vec (embedding, folder_path) VALUES (?, '/d')", (b"vector",))
    conn.execute("INSERT INTO folder_summary_truncations VALUES ('/d', ?, 9, 4)", (space,))
    conn.execute("UPDATE folder_summaries_vec SET folder_path = '/e' WHERE folder_path = '/d'")
    conn.commit()

    assert m.migrate(conn, backup_dir=tmp_path / "backups")["applied"] == [8, 9, 10]
    assert not conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'folder_summ%'").fetchall()


def test_the_way_back_to_v7_from_two_revisions_keeps_every_text(tmp_path):
    """A passage two revisions hold keeps its newest row; v7 then serves the earlier text beside the current one."""
    conn = _v7_store(tmp_path / "k.db")
    m.migrate(conn, backup_dir=tmp_path / "backups")
    add_revision(conn, PAGE, "the call takes three arguments", "and returns one")
    stored = {t: rows for t, rows in _tables(conn).items() if t.startswith("chunks")}
    newest = conn.execute(
        "SELECT id, source_uri, MAX(revision), chunk_index, ingested_at FROM all_passages GROUP BY source_uri, id"
    ).fetchall()

    roll_back_v8(conn)

    assert {t: rows for t, rows in _tables(conn).items() if t.startswith("chunks")} == stored
    cited = conn.execute("SELECT id, source_uri, chunk_index, ingested_at FROM passages ORDER BY source_uri, id")
    assert [tuple(r) for r in cited] == [(i, uri, index, at) for i, uri, _, index, at in newest]
    page = conn.execute("SELECT content FROM passages WHERE source_uri = ? ORDER BY id", (PAGE,))
    assert [r[0] for r in page] == [
        "the call takes two arguments",
        "the call takes three arguments",
        "and returns one",
    ]
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert m.migrate(conn, backup_dir=tmp_path / "backups")["applied"] == [8, 9, 10]


# --- schema v9: the names whose signs count (#684) ------------------------------


def _v8_store(path) -> sqlite3.Connection:
    """A v8 store as the release before made it, not as the way back leaves it."""
    conn = get_connection(path)
    nothing = dict.fromkeys(("add_v9_search_names", "add_v10_current_chunks"), lambda _conn: None)
    with patch.multiple(m, CURRENT_SCHEMA_VERSION=8, **nothing):
        init_schema(conn)
    for text in ("the call takes two arguments", "a C++ passage", "a C passage"):
        add_chunk(conn, text, source_uri="/d/a.md")
    conn.commit()
    return conn


def test_the_way_back_to_v8_changes_no_row_and_v9_applies_again(tmp_path):
    conn = _v8_store(tmp_path / "k.db")
    shape, rows, served = _shape(conn), _tables(conn), _served(conn)
    assert m.migrate(conn, backup_dir=tmp_path / "backups")["applied"] == [9, 10]
    assert _served(conn) == served

    roll_back_v9(conn)

    assert m.get_schema_version(conn) == 8
    assert (_shape(conn), _tables(conn), _served(conn)) == (shape, rows, served)
    conn.execute("INSERT INTO chunks_fts(chunks_fts, rank) VALUES ('integrity-check', 1)")
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert m.migrate(conn, backup_dir=tmp_path / "backups")["applied"] == [9, 10]


# --- schema v10: the table of the current passages (#900) ------------------------


def _v9_store(path) -> sqlite3.Connection:
    """A v9 store as the release before made it, with a passage that two documents hold and one that is history."""
    conn = get_connection(path)
    with patch.object(m, "add_v10_current_chunks"), patch.object(m, "CURRENT_SCHEMA_VERSION", 9):
        init_schema(conn)
    add_chunk(conn, "the call takes two arguments", source_uri="/d/a.md")
    add_chunk(conn, "a passage of both", source_uri="/d/a.md", chunk_index=1)
    conn.commit()
    add_revision(conn, "/d/b.md", "a passage of both")
    add_revision(conn, "/d/a.md", "the call takes three arguments")
    return conn


def test_v10_is_filled_from_what_the_documents_hold(tmp_path):
    conn = _v9_store(tmp_path / "k.db")
    served = _served(conn)
    assert m.migrate(conn, backup_dir=tmp_path / "backups")["applied"] == [10]

    assert _served(conn) == served
    current = "SELECT content FROM chunks JOIN current_chunks ON chunk_id = id ORDER BY id"
    assert [r[0] for r in conn.execute(current)] == ["a passage of both", "the call takes three arguments"]


def test_the_way_back_to_v9_changes_no_row_and_v10_applies_again(tmp_path):
    conn = _v9_store(tmp_path / "k.db")
    shape, rows, served = _shape(conn), _tables(conn), _served(conn)
    m.migrate(conn, backup_dir=tmp_path / "backups")

    roll_back_v10(conn)

    assert m.get_schema_version(conn) == 9
    assert (_shape(conn), _tables(conn), _served(conn)) == (shape, rows, served)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    add_revision(conn, "/d/a.md", "the release before changes the store meanwhile")
    assert m.migrate(conn, backup_dir=tmp_path / "backups")["applied"] == [10]
    assert_current_chunks(conn)


def test_a_way_back_refuses_a_store_at_another_version(kb_conn):
    shape, before = _shape(kb_conn), _tables(kb_conn)
    with pytest.raises(sqlite3.IntegrityError):
        _way_back_to(kb_conn, 6)
    kb_conn.rollback()
    assert (_shape(kb_conn), _tables(kb_conn)) == (shape, before)


def test_a_passage_without_its_document_is_refused(kb_conn):
    chunk = add_chunk(kb_conn, "a passage", source_uri="/d/a.md")
    kb_conn.commit()
    hold = "INSERT INTO chunk_occurrences (chunk_id, source_uri, source_type, chunk_index) VALUES (?, ?, 'note', 0)"
    for sql, values in (
        (hold, (chunk, "/d/b.md")),
        ("UPDATE chunk_occurrences SET source_uri = ?", ("/d/b.md",)),
    ):
        with pytest.raises(sqlite3.IntegrityError, match="needs the row of its document"):
            kb_conn.execute(sql, values)
        kb_conn.rollback()

    rename_document(kb_conn, "/d/a.md", "/d/b.md")
    assert [tuple(r) for r in kb_conn.execute("SELECT source_uri, head FROM documents")] == [("/d/b.md", 1)]
    assert [r["source_uri"] for r in kb_conn.execute("SELECT source_uri FROM passages")] == ["/d/b.md"]
