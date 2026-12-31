"""What a file document is called, and moving every file name of a store from one folder to another (#724).

With a corpus folder declared (``KNOWLEDGE_BASE_CORPUS_ROOT``), a file is ``corpus:/`` and its place in that folder, the
same on every machine; without one it is its absolute path. A store holds one kind of file names.
"""

from __future__ import annotations

import posixpath
import re
import sqlite3
from pathlib import Path
from urllib.parse import quote

from .exceptions import OutsideCorpusError, ValidationError
from .settings import CORPUS_ROOT_VAR, corpus_root
from .utils import without_userinfo

__all__ = ["NAME_COLUMNS", "document_name", "document_path", "naming_folder", "other_spellings", "rebase_paths"]

_CORPUS = "corpus:/"
_IS_CORPUS_FILE = f"source_uri GLOB '{_CORPUS}*'"
_IS_ABSOLUTE_FILE = "source_uri GLOB '/*'"  # GLOB, not LIKE: it reads the index on source_uri

#: Every (table, column) that holds the name of a file.
NAME_COLUMNS: tuple[tuple[str, str], ...] = (
    ("documents", "source_uri"),  # first: a trigger refuses a passage under a name that has no row here
    ("chunk_occurrences", "source_uri"),
    ("document_sessions", "source_uri"),
    ("paper_paths", "path"),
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


_WEB_ADDRESS = re.compile(r"(?is)\A(https?)://([^/?#]*)([^#]*)(.*)")


def _one_spelling(url: str) -> str:
    """*url* without userinfo, its host in lower case, without the usual port and the place on the page (#895).

    A blank or a letter outside ASCII is written as the request writes it. A ``#/…`` or ``#!…`` stays, since some sites
    tell their pages apart by it.
    """
    [(scheme, host, rest, place)] = _WEB_ADDRESS.findall(without_userinfo(url))
    scheme = scheme.lower()
    rest = re.sub(r"[^!-~]+", lambda letters: quote(letters[0]), rest)
    host = host.lower().removesuffix(":443" if scheme == "https" else ":80").removesuffix(":")
    return f"{scheme}://{host}{'' if rest.startswith('/') else '/'}{rest}{place if place[1:2] in ('/', '!') else ''}"


def _spellings(conn: sqlite3.Connection, url: str) -> list[str]:
    """The documents that hold the page at *url*. One named with userinfo, before #592, waits for ``redact``."""
    rows = conn.execute(
        "SELECT source_uri FROM documents WHERE source_uri LIKE 'http://%' OR source_uri LIKE 'https://%'"
        " ORDER BY source_uri"
    )
    plain = _one_spelling(url)
    return [name for (name,) in rows if name == without_userinfo(name) and _one_spelling(name) == plain]


def other_spellings(conn: sqlite3.Connection, name: str) -> list[str]:
    """The other documents that hold the web page of the document *name*, under other spellings of its address."""
    return [other for other in _spellings(conn, name) if other != name]


def document_name(conn: sqlite3.Connection, path: Path | str) -> str:
    """The name under which *conn*'s store holds the file at *path*, which need not exist.

    A name that is no path (``corpus:/``, ``content://``) is returned as given. A web page goes on under the spelling of
    its address that is stored: *path* itself, else the plain one, else any; a new one gets the plain one. Raises
    ``OutsideCorpusError`` for a file outside the declared corpus folder, and what :func:`naming_folder` raises.
    """
    name = str(path)
    if name.startswith(_CORPUS):
        return _plain(name)
    if name.lower().startswith("content://"):
        return name
    if name.lower().startswith(("http://", "https://")):
        plain, stored = _one_spelling(name), _spellings(conn, name)
        return next((n for n in (without_userinfo(name), plain, *stored) if n in stored), plain)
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
    Returns how many ``documents`` and ``papers`` moved. A move between absolute and ``corpus:/`` names also returns
    ``papers_left``: the papers' paths outside *old* that keep a name of another kind than *new*.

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
        a_document, a_paper = _AT_OR_UNDER.format(column="source_uri"), _AT_OR_UNDER.format(column="path")
        counts = {
            "documents": _count(conn, "chunk_occurrences", "source_uri", a_document, old),
            "papers": _count(conn, "paper_paths", "paper_id", a_paper, old),
        }
        if was != becomes:
            stays = f"NOT {a_paper} AND NOT {becomes.replace('source_uri', 'path')}"
            counts["papers_left"] = _count(conn, "paper_paths", "path", stays, old)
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
