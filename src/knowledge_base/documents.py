"""What a document is called: moving every file name of a store from one folder to another (#724)."""

from __future__ import annotations

import posixpath
import sqlite3

from .exceptions import ValidationError

__all__ = ["NAME_COLUMNS", "rebase_paths"]

#: Every (table, column) that holds the name of a file or of a folder.
NAME_COLUMNS: tuple[tuple[str, str], ...] = (
    ("chunk_occurrences", "source_uri"),
    ("document_sessions", "source_uri"),
    ("paper_paths", "path"),
    ("folder_summaries", "folder_path"),
    ("folder_summaries_vec", "folder_path"),
    ("folder_summary_truncations", "folder_path"),
)

# A name that is a folder's own or lies under it; :folder ends with "/". substr, not LIKE, which ignores case and
# reads "_" as a wildcard.
_AT_OR_UNDER = "substr({column} || '/', 1, length(:folder)) = :folder"


def _first_name_under(conn: sqlite3.Connection, folder: str) -> str | None:
    for table, column in NAME_COLUMNS:
        row = conn.execute(
            f"SELECT {column} FROM {table} WHERE {_AT_OR_UNDER.format(column=column)} LIMIT 1",  # noqa: S608  # literal names
            {"folder": f"{folder}/"},
        ).fetchone()
        if row:
            return row[0]
    return None


def rebase_paths(conn: sqlite3.Connection, old: str, new: str) -> dict[str, int]:
    """Move every name that is *old* or lies under it to *new*, in one transaction, and commit it.

    Both are absolute paths, of a folder or of one file, and neither is looked up on disk. Returns how many
    ``documents``, ``papers`` and ``folders`` moved. Raises ``ValidationError`` before the first write when a move
    cannot be made, or could not be undone by the same call with its arguments swapped; any failure changes nothing.
    """
    for prefix in (old, new):
        if not posixpath.isabs(prefix):
            raise ValidationError(f"{prefix!r} is not an absolute path")
    old, new = old.rstrip("/"), new.rstrip("/")
    for prefix in (old, new):
        # ingest stores resolved paths, so no file would match another spelling; normpath keeps a leading '//'
        if prefix and (posixpath.normpath(prefix) != prefix or prefix.startswith("//")):
            raise ValidationError(f"{prefix!r} is not a plain path: write it without '//', '.' or '..'")
    if f"{new}/".startswith(f"{old}/") or f"{old}/".startswith(f"{new}/"):
        raise ValidationError(f"{old or '/'} and {new or '/'} must differ, and neither may lie under the other")

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("PRAGMA defer_foreign_keys = ON")  # a folder's cut record refers to its summary by name
        if _first_name_under(conn, old) is None:
            raise ValidationError(f"no name is stored at or under {old}")
        if (taken := _first_name_under(conn, new)) is not None:
            raise ValidationError(f"{taken} is already stored at or under {new}: moving back would move it too")
        counts = {
            kind: conn.execute(
                f"SELECT COUNT(DISTINCT {counted}) FROM {table} WHERE {_AT_OR_UNDER.format(column=column)}",  # noqa: S608  # literal names
                {"folder": f"{old}/"},
            ).fetchone()[0]
            for kind, table, column, counted in (
                ("documents", "chunk_occurrences", "source_uri", "source_uri"),
                ("papers", "paper_paths", "path", "paper_id"),
                ("folders", "folder_summaries", "folder_path", "folder_path"),
            )
        }
        for table, column in NAME_COLUMNS:
            conn.execute(
                f"UPDATE {table} SET {column} = :new || substr({column}, length(:old) + 1)"  # noqa: S608  # literal names
                f" WHERE {_AT_OR_UNDER.format(column=column)}",
                {"new": new, "old": old, "folder": f"{old}/"},
            )
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return counts
