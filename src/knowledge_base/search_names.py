"""The names whose signs count in the keyword search: ``C++`` is not ``C`` (#684).

FTS5 drops ``+`` and ``#``. So each name of the store's ``search_names`` table is written as a word, ``C++`` as
``Cplusplus-``, in what the index reads and in what a query searches. Only the index sees it: stored text never changes.
"""

from __future__ import annotations

import re
import sqlite3
from functools import lru_cache

from .exceptions import NotFoundError, ValidationError
from .utils import STOPWORDS

__all__ = ["FIRST_NAMES", "NAMES_SQL", "change", "listed", "register", "spell", "spelled"]

#: What a store's list starts with.
FIRST_NAMES = ("c++", "c#", "f#")

#: The list as SQL gives it to ``spelled``, read at each write: no trigger holds the names of the moment it was made.
NAMES_SQL = "(SELECT group_concat(name, ' ') FROM search_names)"


#: A name: letters and digits, at least one letter, then its signs. A sign inside a word already counts, as a phrase.
_NAME = re.compile(r"(?=[0-9]*[a-z])([a-z0-9]+)[+#]+")


@lru_cache(maxsize=8)
def _pattern(names: str) -> re.Pattern[str]:
    longest_first = sorted(names.split(), key=len, reverse=True)
    return re.compile(rf"(?<![A-Za-z0-9])(?:{'|'.join(map(re.escape, longest_first))})", re.IGNORECASE | re.ASCII)


def spelled(text: str, names: str | None) -> str:
    """*text* with each of *names* (separated by spaces) written as a word and a dash: ``C++20`` as ``Cplusplus-20``.

    The dash ends the word for FTS5 and keeps a query's token whole, so ``C++20`` is the phrase "cplusplus 20", which
    ``C++`` finds too. A name inside a longer word (``libstdc++``) is left alone.

    An index keeps what this gave when it was built: changing it takes a schema version that rebuilds ``chunks_fts``.
    """
    if not names:
        return text
    return _pattern(names).sub(lambda name: name[0].replace("+", "plus").replace("#", "sharp") + "-", text)


def register(conn: sqlite3.Connection) -> None:
    """Let the SQL of *conn* call ``spelled``, as the triggers of ``chunks`` and the view ``chunks_named`` do."""
    conn.create_function("spelled", 2, spelled, deterministic=True)


def spell(conn: sqlite3.Connection, query: str) -> str:
    """*query* as the keyword index of *conn*'s store writes it."""
    return spelled(query, conn.execute(f"SELECT {NAMES_SQL}").fetchone()[0])


def listed(conn: sqlite3.Connection) -> list[str]:
    return [name for (name,) in conn.execute("SELECT name FROM search_names ORDER BY name")]


def _checked(name: str) -> str:
    """*name* in lower case, or ``ValidationError`` when it is no name whose signs could count."""
    lower = name.strip().lower()
    if not (match := _NAME.fullmatch(lower)):
        raise ValidationError(
            f"{name!r} cannot be listed: a name is letters and digits that end with + or #, such as C++ or F#. "
            "Any other word is searched as it is written, and signs inside one (ResNet-50, std::enable_if) already "
            "keep its parts together."
        )
    if match[1] in STOPWORDS:
        raise ValidationError(f"{name!r} cannot be listed: {match[1]!r} is a common word")
    return lower


def change(conn: sqlite3.Connection, name: str, *, add: bool, dry_run: bool) -> int:
    """Add *name* to the list or remove it, and rebuild the keyword index in the same transaction.

    Returns how many stored passages, superseded ones included, the index then writes otherwise; *dry_run* stops there.
    """
    before = listed(conn)
    lower = _checked(name) if add else name.strip().lower()
    if add and lower in before:
        raise ValidationError(f"{name!r} is already on the list")
    if not add and lower not in before:
        raise NotFoundError(f"{name!r} is not on the list: {', '.join(before) or 'it is empty'}")
    after = [*before, lower] if add else [other for other in before if other != lower]
    (passages,) = conn.execute(
        "SELECT count(*) FROM chunks WHERE spelled(content, ?) <> spelled(content, ?)",
        (" ".join(before), " ".join(after)),
    ).fetchone()
    if not dry_run:
        with conn:
            conn.execute(
                "INSERT INTO search_names (name) VALUES (?)" if add else "DELETE FROM search_names WHERE name = ?",
                (lower,),
            )
            conn.execute("INSERT INTO chunks_fts(chunks_fts) VALUES ('rebuild')")
    return passages
