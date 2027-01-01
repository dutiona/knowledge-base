"""Schema versioning + backup-before-migrate framework (#450).

Parity with memory-engine ``src/store/schema.rs`` +
``memory-engine-cli/src/commands/{migrate,schema}.rs`` + ``db.rs``: the
read path *validates* the version (see ``db.init_schema``) and the explicit,
backed-up ``migrate()`` path *mutates*. The schema version lives in the existing
``config`` key/value table under ``schema_version``.

This module is intentionally **independent of ``db.py``** (no import in this
direction): every function takes a ``conn``/``db_path``; ``peek_schema_version``
opens its own raw read-only connection. ``db.py`` imports the constant + the
``get_schema_version``/``set_schema_version`` helpers from here (one direction,
no cycle). ``db.py`` reads ``migrate.CURRENT_SCHEMA_VERSION`` via the module
attribute so tests can monkeypatch it.

The v1 schema is the idempotent builds in ``db.init_schema``; each later version is
one ``_MIGRATIONS`` entry + one function. ``db.init_schema`` runs the same functions
for a fresh or legacy-unversioned database, so every origin converges to one shape.
"""

from __future__ import annotations

import contextlib
import shutil
import sqlite3
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

from .exceptions import KnowledgeBaseError
from .redact import scrub

__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "PENDING_KEY",
    "SCHEMA_VERSION_KEY",
    "add_v2_space_columns",
    "add_v3_embed_refusals",
    "add_v4_embed_truncations",
    "add_v5_folder_summary_truncations",
    "add_v6_query_log",
    "add_v7_chunk_occurrences",
    "add_v8_revisions",
    "add_v9_search_names",
    "add_v10_current_chunks",
    "backup_database",
    "get_schema_version",
    "migrate",
    "peek_schema_version",
    "resolve_backup_path",
    "restore_backup",
    "schema_report",
    "set_schema_version",
]

#: The schema version this build targets. A fresh DB is stamped with this; the
#: read path validates against it.
CURRENT_SCHEMA_VERSION = 10

#: The source types a stored passage can have.
SOURCE_TYPE_CHECK = "CHECK(source_type IN ('pdf', 'markdown', 'code', 'web', 'note', 'figure'))"

#: `config` key under which the applied schema version is stored.
SCHEMA_VERSION_KEY = "schema_version"

#: In ``config`` while the file may hold the bytes of a secret whose row is gone, until ``redact --rewrite`` purges it.
PENDING_KEY = "redact_rewrite_pending"

#: One version step's DDL, run in a transaction with foreign keys on. Keyed by the **target** version (the one it
#: produces), so `_MIGRATIONS[2]` migrates v1 → v2.
Migration = Callable[[sqlite3.Connection], None]

#: v2 (#573): the ADR-0015 served artifact and each space's query instruction.
_V2_SPACE_COLUMNS = (
    ("artifact_sha256", "TEXT"),
    ("pooling", "TEXT"),
    ("normalization", "TEXT"),
    ("max_input_tokens", "INTEGER"),
    ("query_instruction", "TEXT"),
)


def add_v2_space_columns(conn: sqlite3.Connection) -> None:
    """Add the missing v2 ``embed_spaces`` columns, all NULL; commits nothing (``migrate`` owns the transaction)."""
    present = {row[1] for row in conn.execute("PRAGMA table_info(embed_spaces)")}
    for name, sql_type in _V2_SPACE_COLUMNS:
        if name not in present:
            conn.execute(f"ALTER TABLE embed_spaces ADD COLUMN {name} {sql_type}")


def add_v3_embed_refusals(conn: sqlite3.Connection) -> None:
    """v3 (#579): the chunks each space's embedder refused, and every space's count recounted; commits nothing.

    A refusal leaves with its chunk or its space (foreign keys) and with its text (a rewrite is tried again). The
    recount sets each ``chunk_count`` to the vectors its table holds, repairing what backfills counted before.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS embed_refusals ("
        " chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,"
        " space_name TEXT NOT NULL REFERENCES embed_spaces(name) ON DELETE CASCADE,"
        " PRIMARY KEY (chunk_id, space_name))"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS chunks_au_refusals AFTER UPDATE OF content ON chunks"
        " BEGIN DELETE FROM embed_refusals WHERE chunk_id = new.id; END"
    )
    for name, table in conn.execute(
        "SELECT e.name, e.table_name FROM embed_spaces e JOIN sqlite_master m ON m.name = e.table_name"
    ).fetchall():
        count = conn.execute(f"SELECT COUNT(*) FROM [{table}]").fetchone()[0]  # noqa: S608  # table from sqlite_master
        conn.execute("UPDATE embed_spaces SET chunk_count = ? WHERE name = ?", (count, name))


def add_v4_embed_truncations(conn: sqlite3.Connection) -> None:
    """v4 (#620): the chunks each space stored cut to fit ``max_input_tokens``, with their counts; commits nothing.

    A record is written with its vector, so a resumed backfill still reports what an interrupted one stored. It leaves
    with its chunk or its space (foreign keys), and with its text, but only when the text really changes.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS embed_truncations ("
        " chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE,"
        " space_name TEXT NOT NULL REFERENCES embed_spaces(name) ON DELETE CASCADE,"
        " tokens_before INTEGER NOT NULL,"
        " tokens_after INTEGER NOT NULL,"
        " PRIMARY KEY (chunk_id, space_name))"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS chunks_au_truncations AFTER UPDATE OF content ON chunks"
        " WHEN old.content IS NOT new.content"
        " BEGIN DELETE FROM embed_truncations WHERE chunk_id = new.id; END"
    )


def add_v5_folder_summary_truncations(conn: sqlite3.Connection) -> None:
    """v5 (#656): the folder summaries whose vector was cut to fit ``max_input_tokens``, with counts; commits nothing.

    Nothing writes one since #723, and v8 drops the table.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS folder_summary_truncations ("
        " folder_path TEXT PRIMARY KEY REFERENCES folder_summaries(folder_path) ON DELETE CASCADE,"
        " space_name TEXT NOT NULL REFERENCES embed_spaces(name) ON DELETE CASCADE,"
        " tokens_before INTEGER NOT NULL,"
        " tokens_after INTEGER NOT NULL)"
    )


def add_v6_query_log(conn: sqlite3.Connection) -> None:
    """v6 (#533): one row per ``search_index`` call, with the verdict a person gave it; commits nothing.

    No foreign key, so a chunk's deletion leaves the log alone. ``IF NOT EXISTS`` keeps the rows of a store that was
    rolled back to v5 (restamped, the table left in place) and migrates again.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS query_log ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT,"
        " created_at TEXT NOT NULL DEFAULT (datetime('now')),"
        " machine TEXT,"  # NULL over stdio
        " query TEXT NOT NULL,"  # redacted
        " top_k INTEGER NOT NULL,"
        " mode TEXT NOT NULL,"
        " keyword_prefilter INTEGER NOT NULL,"
        " source_type TEXT,"  # the filters: NULL = not filtered
        " chunk_strategy TEXT,"
        " space_name TEXT,"  # the space queried: NULL in fts mode
        " embed_model TEXT,"
        " embed_artifact_sha256 TEXT,"
        " reranked INTEGER,"  # NULL = not asked, or no hit; 0 = fell back; 1 = done
        " fts_chunk_ids TEXT,"  # JSON, best first: NULL = the leg did not run
        " vec_chunk_ids TEXT,"
        " result_chunk_ids TEXT,"  # JSON, as served: NULL = the search failed
        " failure TEXT,"
        " judgment TEXT,"
        " judged_content_hash TEXT,"
        " judged_at TEXT)"
    )


def add_v7_chunk_occurrences(conn: sqlite3.Connection) -> None:
    """v7 (#611): which documents hold each chunk, and which sessions ingested each document; commits nothing.

    A chunk keeps its id, text and vectors, and the document its row named becomes its first holder. ``db.init_schema``
    runs this after its legacy steps, which need the columns it moves, in one transaction with the version stamp.
    """
    conn.execute(
        "CREATE TABLE chunk_occurrences ("
        " id INTEGER PRIMARY KEY,"  # the lowest is the first document that held the chunk
        " chunk_id INTEGER NOT NULL REFERENCES chunks(id),"  # no ON DELETE: SQLite refuses to delete a held chunk
        f" source_uri TEXT NOT NULL, source_type TEXT NOT NULL {SOURCE_TYPE_CHECK}, chunk_index INTEGER NOT NULL,"
        " chunk_strategy TEXT NOT NULL DEFAULT 'mechanical', metadata TEXT NOT NULL DEFAULT '{}',"
        " ingested_at TEXT NOT NULL DEFAULT (datetime('now')))"
    )
    conn.execute(
        "INSERT INTO chunk_occurrences"
        " (chunk_id, source_uri, source_type, chunk_index, chunk_strategy, metadata, ingested_at)"
        " SELECT id, source_uri, source_type, chunk_index, chunk_strategy, coalesce(metadata, '{}'), created_at"
        " FROM chunks ORDER BY id"
    )
    conn.execute("CREATE UNIQUE INDEX idx_chunk_occurrences_document ON chunk_occurrences(source_uri, chunk_id)")
    conn.execute("CREATE INDEX idx_chunk_occurrences_chunk ON chunk_occurrences(chunk_id)")
    conn.execute(
        "CREATE TABLE document_sessions ("
        " source_uri TEXT NOT NULL, session_id TEXT NOT NULL, PRIMARY KEY (source_uri, session_id)) WITHOUT ROWID"
    )
    conn.execute(
        "INSERT INTO document_sessions"
        " SELECT DISTINCT c.source_uri, s.session_id FROM chunk_sessions s JOIN chunks c ON c.id = s.chunk_id"
    )
    conn.execute(
        "CREATE VIEW passages AS SELECT c.id, c.content_hash, c.content, o.id AS occurrence_id, o.source_uri,"
        " o.source_type, o.chunk_index, o.chunk_strategy, o.metadata, o.ingested_at"
        " FROM chunk_occurrences o JOIN chunks c ON c.id = o.chunk_id"
    )
    conn.execute("DROP TABLE chunk_sessions")
    conn.execute("DROP INDEX idx_chunks_session_id")
    for column in ("source_uri", "source_type", "chunk_index", "chunk_strategy", "metadata", "session_id"):
        conn.execute(f"ALTER TABLE chunks DROP COLUMN {column}")


def add_v8_revisions(conn: sqlite3.Connection) -> None:
    """v8 (#677): each document's current revision, and the revision each of its rows is in; commits nothing.

    Everything a document holds is its revision 1, and its head, so ``passages`` serves what it served. The folder
    summaries go (#723). Dropping one that held a secret leaves its bytes in the file, so ``redact`` then asks for a
    rewrite.
    """
    conn.execute(
        "CREATE TABLE documents (source_uri TEXT PRIMARY KEY, head INTEGER NOT NULL, observed_at TEXT NOT NULL)"
        " WITHOUT ROWID"
    )
    conn.execute(
        "INSERT INTO documents SELECT source_uri, 1, MAX(ingested_at) FROM chunk_occurrences GROUP BY source_uri"
    )
    conn.execute("ALTER TABLE chunk_occurrences ADD COLUMN revision INTEGER NOT NULL DEFAULT 1")
    conn.execute("DROP INDEX idx_chunk_occurrences_document")
    conn.execute(
        "CREATE UNIQUE INDEX idx_chunk_occurrences_document ON chunk_occurrences(source_uri, revision, chunk_id)"
    )
    # A foreign key, which SQLite cannot add to a table: without its document's row a passage would leave every reader.
    for name, event in (("insert", "INSERT"), ("update", "UPDATE OF source_uri")):
        conn.execute(
            f"CREATE TRIGGER chunk_occurrences_document_{name} BEFORE {event} ON chunk_occurrences"  # noqa: S608  # literal names
            " WHEN NOT EXISTS (SELECT 1 FROM documents WHERE source_uri = NEW.source_uri)"
            " BEGIN SELECT RAISE(ABORT, 'a passage needs the row of its document'); END"
        )
    conn.execute("DROP VIEW passages")
    conn.execute(
        "CREATE VIEW all_passages AS SELECT c.id, c.content_hash, c.content, o.id AS occurrence_id, o.source_uri,"
        " o.source_type, o.chunk_index, o.chunk_strategy, o.metadata, o.ingested_at, o.revision,"
        " o.revision = d.head AS is_head, d.observed_at"
        " FROM chunk_occurrences o JOIN chunks c ON c.id = o.chunk_id JOIN documents d ON d.source_uri = o.source_uri"
    )
    conn.execute("CREATE VIEW passages AS SELECT * FROM all_passages WHERE is_head")
    conn.execute("ALTER TABLE query_log ADD COLUMN include_superseded INTEGER NOT NULL DEFAULT 0")

    if conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'folder_summaries'").fetchone():
        summaries = conn.execute("SELECT summary FROM folder_summaries").fetchall()
        if any(scrub(summary) != summary for (summary,) in summaries):
            conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, '1')", (PENDING_KEY,))
    for table in ("folder_summary_truncations", "folder_summaries_vec", "folder_summaries"):
        conn.execute(f"DROP TABLE IF EXISTS {table}")


def add_v9_search_names(conn: sqlite3.Connection) -> None:
    """v9 (#684): the names whose signs count, and a keyword index that reads them as words; commits nothing.

    The triggers write the index; the view ``chunks_named`` is what its ``rebuild`` and its ``integrity-check`` read.
    """
    for name in ("chunks_ai", "chunks_ad", "chunks_au"):
        conn.execute(f"DROP TRIGGER {name}")
    conn.execute("DROP TABLE chunks_fts")
    conn.execute("CREATE TABLE search_names (name TEXT PRIMARY KEY) WITHOUT ROWID")
    conn.executemany("INSERT INTO search_names (name) VALUES (?)", [("c++",), ("c#",), ("f#",)])
    names = "(SELECT group_concat(name, ' ') FROM search_names)"  # read at each write, never written into a trigger
    conn.execute(f"CREATE VIEW chunks_named AS SELECT id, spelled(content, {names}) AS content FROM chunks")  # noqa: S608  # our own SQL
    conn.execute(
        "CREATE VIRTUAL TABLE chunks_fts USING fts5("
        "content, content='chunks_named', content_rowid='id', tokenize='porter unicode61')"
    )
    add = f"INSERT INTO chunks_fts(rowid, content) VALUES (new.id, spelled(new.content, {names}));"  # noqa: S608
    remove = (
        "INSERT INTO chunks_fts(chunks_fts, rowid, content)"  # noqa: S608
        f" VALUES ('delete', old.id, spelled(old.content, {names}));"
    )
    for name, event, body in (
        ("chunks_ai", "INSERT", add),
        ("chunks_ad", "DELETE", remove),
        ("chunks_au", "UPDATE", f"{remove} {add}"),
    ):
        conn.execute(f"CREATE TRIGGER {name} AFTER {event} ON chunks BEGIN {body} END")
    conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('rebuild')")


def add_v10_current_chunks(conn: sqlite3.Connection) -> None:
    """v10 (#900): the chunks that a current revision holds, so that a search need not work them out; commits nothing.

    Triggers alone write the table, after every change of the two tables it follows from. They look at what those hold
    then, so a statement of several rows ends right whatever the order. ``REPLACE`` is the one way past them: SQLite
    fires no trigger for the row that it takes away.
    """

    def held(chunk: str) -> str:
        return (
            "EXISTS (SELECT 1 FROM chunk_occurrences o JOIN documents d"  # noqa: S608  # our own SQL, here and below
            f" ON d.source_uri = o.source_uri AND d.head = o.revision WHERE o.chunk_id = {chunk})"
        )

    def head_of(row: str) -> str:
        return f"SELECT chunk_id FROM chunk_occurrences WHERE source_uri = {row}.source_uri AND revision = {row}.head"  # noqa: S608

    # No INSERT OR IGNORE: inside a trigger, the conflict clause of the statement that fired it counts instead.
    new = "NOT EXISTS (SELECT 1 FROM current_chunks c WHERE c.chunk_id = {})"
    steps = {
        "chunk_occurrences": (
            f"DELETE FROM current_chunks WHERE chunk_id = OLD.chunk_id AND NOT {held('OLD.chunk_id')};",  # noqa: S608
            f"INSERT INTO current_chunks SELECT NEW.chunk_id WHERE {held('NEW.chunk_id')}"
            f" AND {new.format('NEW.chunk_id')};",
            "chunk_id, source_uri, revision",
        ),
        "documents": (
            f"DELETE FROM current_chunks WHERE chunk_id IN ({head_of('OLD')})"  # noqa: S608
            f" AND NOT {held('current_chunks.chunk_id')};",
            f"INSERT INTO current_chunks {head_of('NEW')} AND {new.format('chunk_occurrences.chunk_id')};",
            "source_uri, head",
        ),
    }
    conn.execute("CREATE TABLE current_chunks (chunk_id INTEGER PRIMARY KEY)")
    conn.execute(
        "INSERT INTO current_chunks SELECT DISTINCT o.chunk_id FROM chunk_occurrences o"
        " JOIN documents d ON d.source_uri = o.source_uri AND d.head = o.revision"
    )
    for table, (leave, enter, columns) in steps.items():
        for name, event, body in (
            ("ai", "INSERT", enter),
            ("ad", "DELETE", leave),
            ("au", f"UPDATE OF {columns}", f"{leave} {enter}"),
        ):
            conn.execute(f"CREATE TRIGGER current_chunks_{table}_{name} AFTER {event} ON {table} BEGIN {body} END")


_MIGRATIONS: dict[int, Migration] = {
    2: add_v2_space_columns,
    3: add_v3_embed_refusals,
    4: add_v4_embed_truncations,
    5: add_v5_folder_summary_truncations,
    6: add_v6_query_log,
    7: add_v7_chunk_occurrences,
    8: add_v8_revisions,
    9: add_v9_search_names,
    10: add_v10_current_chunks,
}


# --- version read/write on the config table ------------------------------------


def get_schema_version(conn: sqlite3.Connection) -> int | None:
    """Read the applied schema version, or ``None`` if unstamped.

    Tolerates a missing ``config`` table (a brand-new DB) → ``None``. Raises
    :class:`KnowledgeBaseError` if the stored value is not an integer.
    """
    try:
        row = conn.execute("SELECT value FROM config WHERE key = ?", (SCHEMA_VERSION_KEY,)).fetchone()
    except sqlite3.OperationalError as exc:
        # Only a MISSING config table means "unversioned". A locked/busy DB also
        # raises OperationalError — misreading that as fresh would trigger a
        # destructive bootstrap. Re-raise anything that isn't "no such table".
        if "no such table" in str(exc):
            return None
        raise
    if row is None:
        return None
    raw = row[0]
    try:
        return int(raw)
    except (TypeError, ValueError) as exc:
        raise KnowledgeBaseError(f"corrupt schema_version in config: {raw!r}") from exc


def set_schema_version(conn: sqlite3.Connection, version: int) -> None:
    """Upsert the schema version. Stored as TEXT (config.value is ``TEXT NOT NULL``)."""
    conn.execute(
        "INSERT INTO config (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (SCHEMA_VERSION_KEY, str(version)),
    )


# --- backup path resolution ----------------------------------------------------


def _main_db_path(conn: sqlite3.Connection) -> Path | None:
    """The on-disk path of the connection's ``main`` database, or ``None`` for
    an in-memory / transient DB."""
    for _seq, name, file in conn.execute("PRAGMA database_list"):
        if name == "main":
            return Path(file) if file else None
    return None


def resolve_backup_path(conn: sqlite3.Connection, backup_dir: Path | None = None) -> Path | None:
    """Where to write the pre-migration backup, or ``None`` if the DB is in-memory.

    Defaults beside the live DB (``<db_parent>/backups/``), NOT a CWD-relative
    ``data/backups`` (matches ME ``db.rs:88``). Filename carries a UTC timestamp
    + the from-version. Rejects a null byte in the resolved path.
    """
    src = _main_db_path(conn)
    if src is None:
        return None
    directory = backup_dir if backup_dir is not None else src.parent / "backups"
    from_version = get_schema_version(conn) or 0
    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    target = Path(directory) / f"{src.stem}.{ts}.v{from_version}.db"
    if "\x00" in str(target):
        raise KnowledgeBaseError(f"invalid backup path (null byte): {target!r}")
    directory.mkdir(parents=True, exist_ok=True)
    return target


# --- backup + restore ----------------------------------------------------------


def _sqlite_str_literal(path: Path) -> str:
    """A safely single-quoted SQLite string literal for a path (VACUUM INTO
    cannot be parameterized). POSIX-normalized for Windows backslash safety."""
    return "'" + path.as_posix().replace("'", "''") + "'"


def backup_database(conn: sqlite3.Connection, backup_path: Path) -> Path:
    """Take a WAL-safe, self-contained backup at ``backup_path`` via VACUUM INTO.

    Checkpoints the WAL first (defense-in-depth; VACUUM INTO snapshots
    consistently regardless), writes to a ``.partial`` then atomically renames,
    and integrity-checks the result before returning.
    """
    # Defense-in-depth: empty the WAL so a manual file copy elsewhere stays
    # consistent. A `busy=1` result is harmless (VACUUM INTO is WAL-safe).
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    tmp = backup_path.with_name(backup_path.name + ".partial")
    tmp.unlink(missing_ok=True)
    backup_path.unlink(missing_ok=True)
    conn.execute(f"VACUUM INTO {_sqlite_str_literal(tmp)}")

    # Verify the backup opens clean before we trust it. Non-URI connect to a temp
    # file we own — avoids a `?`/`#` in the path colliding with URI query syntax.
    check = sqlite3.connect(str(tmp))
    try:
        ok = check.execute("PRAGMA integrity_check").fetchone()
        if not ok or ok[0] != "ok":
            raise KnowledgeBaseError(f"backup failed integrity_check: {ok}")
    finally:
        check.close()

    tmp.replace(backup_path)
    return backup_path


def restore_backup(db_path: Path, backup_path: Path) -> None:
    """Atomically restore ``backup_path`` over ``db_path``.

    Precondition: the migrating connection is already closed. Deletes the live
    WAL sidecars (a stale ``-wal``/``-shm`` would otherwise replay the partial
    migration on next open), then copies the backup to a temp name and
    ``os.replace``-s it into place (never a delete-then-copy window).
    """
    # Copy FIRST: a slow copy that fails (e.g. disk full) leaves the live DB and
    # its sidecars untouched and fully recoverable. Only once the copy succeeds
    # do we delete the stale sidecars and atomically swap the restored file in.
    tmp = db_path.with_name(db_path.name + ".restoring")
    shutil.copyfile(backup_path, tmp)
    for sidecar in ("-wal", "-shm", "-journal"):
        Path(str(db_path) + sidecar).unlink(missing_ok=True)
    tmp.replace(db_path)


# --- the migrate orchestrator --------------------------------------------------


def _assert_exclusive(conn: sqlite3.Connection) -> None:
    """Fail fast (rather than risk a split-brain restore) if another connection —
    e.g. a running MCP server — holds the DB. `BEGIN EXCLUSIVE` cannot be acquired
    while anyone else is reading/writing; we immediately release it (this is a
    point-in-time guard, paired with the documented stop-the-server precondition,
    not a held lock across the VACUUM-INTO backup)."""
    try:
        conn.execute("BEGIN EXCLUSIVE")
        conn.execute("ROLLBACK")
    except sqlite3.OperationalError as exc:
        raise KnowledgeBaseError(f"database is busy ({exc}); stop the MCP server before migrating") from exc


def migrate(conn: sqlite3.Connection, *, backup_dir: Path | None = None) -> dict:
    """Apply pending version-gated migrations with backup + restore-on-fail.

    Assumes a **stamped** DB (the CLI bootstraps a fresh DB via ``init_schema``
    first). Reads the live version; for each pending target runs its registry
    entry in an explicit transaction (``isolation_level=None`` + ``BEGIN
    IMMEDIATE``: Python's sqlite3 opens none before DDL, so each statement would
    commit alone), stamping the version **inside** the same transaction.
    On any per-step failure: rollback → re-raise → close → restore
    the backup → re-raise.
    """
    current = CURRENT_SCHEMA_VERSION
    live = get_schema_version(conn)
    if live is None:
        raise KnowledgeBaseError("database is unversioned; initialize it first (init_schema)")
    if live > current:
        raise KnowledgeBaseError(f"database schema v{live} is newer than this build (v{current}); upgrade the code")
    pending = list(range(live + 1, current + 1))
    report: dict = {
        "from_version": live,
        "to_version": current,
        "pending": pending,
        "backup_path": None,
        "applied": [],
    }
    if not pending:
        return report

    db_path = _main_db_path(conn)
    orig_iso = conn.isolation_level
    conn.isolation_level = None  # autocommit; we manage transactions explicitly
    _assert_exclusive(conn)  # offline-migrate guard (before any mutation)

    backup_path = resolve_backup_path(conn, backup_dir)
    if backup_path is not None:
        backup_database(conn, backup_path)
        report["backup_path"] = str(backup_path)

    try:
        for target in pending:
            try:
                conn.execute("BEGIN IMMEDIATE")
                _MIGRATIONS[target](conn)
                set_schema_version(conn, target)
                conn.execute("COMMIT")
            except Exception:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
            report["applied"].append(target)
    except Exception:
        with contextlib.suppress(sqlite3.Error):
            conn.close()  # guarded: a close error must not bypass the restore
        if backup_path is not None and db_path is not None:
            restore_backup(db_path, backup_path)
        raise
    else:
        conn.isolation_level = orig_iso
    return report


# --- read-only version reporting (release-gate verify) -------------------------


def peek_schema_version(db_path: Path) -> int | None:
    """Read the schema version from ``db_path`` **read-only**, without creating
    or mutating it. ``None`` if the file does not exist or is unstamped."""
    path = Path(db_path)
    if not path.is_file():
        return None
    # `as_uri()` percent-encodes the path, so a literal ? or # in it cannot
    # collide with the URI query. Read-only: never creates or mutates the DB.
    conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)
    try:
        return get_schema_version(conn)
    finally:
        conn.close()


def schema_report(db_path: Path) -> dict:
    """Report live-vs-current version for the release-gate.

    ``matches`` is True only when the DB is stamped at exactly
    ``CURRENT_SCHEMA_VERSION``; an unstamped/absent DB (``None``) reports
    ``matches=False`` (uninitialized). ``newer`` flags a DB from a future build.
    """
    live = peek_schema_version(db_path)
    current = CURRENT_SCHEMA_VERSION
    return {
        "schema_version": live,
        "current_schema_version": current,
        "matches": live == current,
        "newer": live is not None and live > current,
    }
