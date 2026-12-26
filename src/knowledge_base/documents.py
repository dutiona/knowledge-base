"""What a file document is called, and moving every file name of a store from one folder to another (#724).

With a corpus folder declared (``KNOWLEDGE_BASE_CORPUS_ROOT``), a file is ``corpus:/`` and its place in that folder, the
same on every machine; without one it is its absolute path. A store holds one kind of file names.
"""

from __future__ import annotations

import posixpath
import sqlite3
from pathlib import Path

from .exceptions import OutsideCorpusError, ValidationError
from .settings import CORPUS_ROOT_VAR, corpus_root
from .utils import without_userinfo

__all__ = ["IS_FILE", "NAME_COLUMNS", "document_name", "document_path", "naming_folder", "rebase_paths"]

_CORPUS = "corpus:/"
_IS_CORPUS_FILE = f"source_uri GLOB '{_CORPUS}*'"
_IS_ABSOLUTE_FILE = "source_uri GLOB '/*'"  # GLOB, not LIKE: it reads the index on source_uri
#: The SQL condition for a ``source_uri`` that names a file.
IS_FILE = f"({_IS_ABSOLUTE_FILE} OR {_IS_CORPUS_FILE})"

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


def _declared_folder() -> Path | None:
    """The declared corpus folder, resolved as a file's path is; raises when it is not a folder of this machine."""
    root = corpus_root()
    if root is None:
        return None
    if not root.is_dir():
        raise ValidationError(f"the corpus folder {root} ({CORPUS_ROOT_VAR}) does not exist on this machine")
    return root.resolve()


def naming_folder(conn: sqlite3.Connection) -> Path | None:
    """The folder that names *conn*'s file documents, or None when they are named by their absolute paths.

    Raises ``ValidationError`` when the store's names and the declaration disagree: a file ingested then would be stored
    a second time, under another name.
    """
    portable, absolute = conn.execute(
        f"SELECT EXISTS (SELECT 1 FROM chunk_occurrences WHERE {_IS_CORPUS_FILE}),"  # noqa: S608  # literal conditions
        f" EXISTS (SELECT 1 FROM chunk_occurrences WHERE {_IS_ABSOLUTE_FILE})"
    ).fetchone()
    if portable and absolute:
        raise ValidationError(
            f"this store names some files by {_CORPUS} and others by an absolute path, so a file could be stored "
            "twice: the README's 'Moving the corpus' says how to bring them together"
        )
    root = _declared_folder()
    if root is None and portable:
        raise ValidationError(
            f"this store names its files by {_CORPUS}: declare the corpus folder of this machine in {CORPUS_ROOT_VAR}"
        )
    if root is not None and absolute:
        raise ValidationError(
            f"{CORPUS_ROOT_VAR} is declared, but this store names its files by absolute paths: with the server "
            f"stopped, run knowledge-base-ingest rebase-paths <the folder they were ingested from> {_CORPUS}"
        )
    return root


def document_name(conn: sqlite3.Connection, path: Path | str) -> str:
    """The name under which *conn*'s store holds the file at *path*, which need not exist.

    A name that is no path (``corpus:/``, a URL, ``content://``) is returned as given, but for a URL's userinfo, which
    is never stored. Raises ``OutsideCorpusError`` for a file outside the declared corpus folder, and what
    :func:`naming_folder` raises.
    """
    name = str(path)
    if name.startswith(_CORPUS):
        return _plain(name)
    if name.lower().startswith(("http://", "https://", "content://")):
        return without_userinfo(name)
    file, root = Path(path).resolve(), naming_folder(conn)
    if root is None:
        return file.as_posix()
    if not file.is_relative_to(root) or file == root:
        raise OutsideCorpusError(
            f"{file} is outside the corpus folder {root}: move it there, or pass its text to ingest_text"
        )
    return _CORPUS + file.relative_to(root).as_posix()


def document_path(name: str) -> Path:
    """The file that the document *name* is ingested from, on this machine; it may not exist.

    Raises ``ValidationError`` for a ``corpus:/`` name when no corpus folder is declared here, or when the name leaves
    that folder.
    """
    if not name.startswith(_CORPUS):
        return Path(name)
    place = _plain(name).removeprefix(_CORPUS)
    root = _declared_folder()
    if root is None:
        raise ValidationError(f"{name} is a file of the corpus folder, which {CORPUS_ROOT_VAR} does not declare here")
    file = (root / place).resolve()
    if not file.is_relative_to(root):
        raise OutsideCorpusError(f"{name} is a link to {file}, outside the corpus folder {root}")
    return file


def _plain(name: str) -> str:
    place = name.removeprefix(_CORPUS)
    if place in ("", ".", "..") or posixpath.normpath(place) != place or place.startswith(("/", "../")):
        raise ValidationError(f"{name!r} is not a plain name: write it without '//', '.' or '..'")
    return name


def _first_name_under(conn: sqlite3.Connection, folder: str) -> str | None:
    for table, column in NAME_COLUMNS:
        row = conn.execute(
            f"SELECT {column} FROM {table} WHERE {_AT_OR_UNDER.format(column=column)} LIMIT 1",  # noqa: S608  # literal names
            {"folder": f"{folder}/"},
        ).fetchone()
        if row:
            return row[0]
    return None


def _names_a_file(conn: sqlite3.Connection, name: str) -> bool:
    return any(
        conn.execute(f"SELECT 1 FROM {table} WHERE {column} = ? LIMIT 1", (name,)).fetchone()  # noqa: S608  # literal names
        for table, column in NAME_COLUMNS
        if column != "folder_path"
    )


def _prefix(name: str) -> str:
    """*name* as a prefix without its last ``/``; raises when no file's name can start with it."""
    if name.startswith(_CORPUS):
        return "corpus:" if name == _CORPUS else _plain(name.removesuffix("/"))
    if not posixpath.isabs(name):
        raise ValidationError(f"{name!r} is not an absolute path or a {_CORPUS} name")
    prefix = name.rstrip("/")
    # ingest stores resolved paths, so no file would match another spelling; normpath keeps a leading '//'
    if prefix and (posixpath.normpath(prefix) != prefix or prefix.startswith("//")):
        raise ValidationError(f"{prefix!r} is not a plain path: write it without '//', '.' or '..'")
    return prefix


def _count(conn: sqlite3.Connection, table: str, counted: str, condition: str, folder: str) -> int:
    sql = f"SELECT COUNT(DISTINCT {counted}) FROM {table} WHERE {condition}"  # noqa: S608  # literal names
    return conn.execute(sql, {"folder": f"{folder}/"}).fetchone()[0]


def rebase_paths(conn: sqlite3.Connection, old: str, new: str) -> dict[str, int]:
    """Move every name that is *old* or lies under it to *new*, in one transaction, and commit it.

    Each is an absolute path or a ``corpus:/`` name, of a folder or of one file, and neither is looked up on disk.
    Returns how many ``documents``, ``papers`` and ``folders`` moved. A move between absolute and ``corpus:/`` names
    also returns ``papers_left`` and ``folders_left``: the papers' paths and the folder summaries outside *old* that
    keep a name of another kind than *new*.

    Raises ``ValidationError`` before the first write when a move cannot be made, would leave the store with both kinds
    of file names, or could not be undone by the same call with its arguments swapped. Any failure changes nothing.
    """
    old, new = _prefix(old), _prefix(new)
    if f"{new}/".startswith(f"{old}/") or f"{old}/".startswith(f"{new}/"):
        raise ValidationError(f"{old or '/'} and {new or '/'} must differ, and neither may lie under the other")
    was, becomes = (
        (_IS_CORPUS_FILE if f"{prefix}/".startswith(_CORPUS) else _IS_ABSOLUTE_FILE) for prefix in (old, new)
    )

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("PRAGMA defer_foreign_keys = ON")  # a folder's cut record refers to its summary by name
        if _first_name_under(conn, old) is None:
            raise ValidationError(f"no name is stored at or under {old}")
        if new in ("", "corpus:") and _names_a_file(conn, old):
            raise ValidationError(f"{old} is one file: give its new name, not the folder {new}/")
        if (taken := _first_name_under(conn, new)) is not None:
            raise ValidationError(f"{taken} is already stored at or under {new}: moving back would move it too")
        if was != becomes:
            outside = f"NOT {_AT_OR_UNDER.format(column='source_uri')}"
            left = _count(conn, "chunk_occurrences", "source_uri", f"{was} AND {outside}", old)
            if left and not _count(conn, "chunk_occurrences", "source_uri", becomes, old):
                raise ValidationError(
                    f"{left} file documents lie outside {old or '/'} and would keep another kind of name: remove them, "
                    "or move them under it first"
                )
        moved = (
            ("documents", "chunk_occurrences", "source_uri", "source_uri"),
            ("papers", "paper_paths", "path", "paper_id"),
            ("folders", "folder_summaries", "folder_path", "folder_path"),
        )
        counts = {
            kind: _count(conn, table, counted, _AT_OR_UNDER.format(column=column), old)
            for kind, table, column, counted in moved
        }
        if was != becomes:
            for kind, table, column, _ in moved[1:]:
                other = becomes.replace("source_uri", f"{column} || '/'")
                stays = f"NOT {_AT_OR_UNDER.format(column=column)} AND NOT {other}"
                counts[f"{kind}_left"] = _count(conn, table, column, stays, old)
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
