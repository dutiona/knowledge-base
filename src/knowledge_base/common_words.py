"""The words of a question that half or more of the stored texts hold, left out of the keyword search (#900).

BM25 gives such a word next to no weight, but a search scores every text that holds it: "the" and "in" make a question
match nine passages of ten. Which words they are is counted in the index: no list of words, no language.

Each word is counted once and its count kept for the process, until the indexed texts change: an ingest, a deletion, a
redaction or another list of names.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass

from .keywords import build_fts_query
from .search_names import listed
from .utils import deadline_left

__all__ = ["telling"]

#: What the keyword index holds, as it says itself: the two records change with every write to it.
Mark = tuple[object, ...]


@dataclass(frozen=True)
class _Counts:
    """How many texts there are, and how many hold each word counted so far, while the index has one mark.

    Never changed, only replaced whole: searches on other threads read it meanwhile.
    """

    mark: Mark
    texts: int
    held: Mapping[str, int]


#: By store file, not by connection: the server's threads, and their connections, come and go between two searches.
_remembered: dict[str, _Counts] = {}

#: Past this many words a store's counts are forgotten, so that they cannot grow for ever.
_MOST_WORDS = 50_000


def _mark(conn: sqlite3.Connection) -> Mark:
    """A value that another index, or the same one after a write, does not have.

    FTS5's structure record (rowid 10) holds a count of all that was written since the last rebuild; its averages
    (rowid 1) the number of texts and of words, which alone show a text without a word (sqlite.org/fts5.html, "Fts5 Data
    Structures"). Only commands that stop the server rebuild; the names, which one of them changes, are in the mark too.
    Not ``PRAGMA data_version``: every search writes its line in the log.
    """
    records = conn.execute("SELECT block FROM chunks_fts_data WHERE id IN (1, 10) ORDER BY id")
    return (*listed(conn), *(block for (block,) in records))


def _count(conn: sqlite3.Connection, word: str) -> int:
    """How many texts hold *word*, by the expression that searches it."""
    return conn.execute(
        "SELECT count(*) FROM chunks_fts WHERE chunks_fts MATCH ?", (build_fts_query([word]),)
    ).fetchone()[0]


def telling(conn: sqlite3.Connection, words: list[str]) -> list[str]:
    """Those of *words* that some texts hold, but fewer than half; all of them when there is none.

    A word that no text holds finds nothing either way. Counted as one that is left, it would leave a question of
    common words and one misspelt word without a hit.

    Read in one transaction, so the counts are of one moment. Inside the caller's own every word is counted, and none
    remembered: FTS5 writes the mark at the commit, and a rollback would take back what was counted.
    """
    if not words:
        return words
    ours = not conn.in_transaction
    if ours:
        conn.execute("BEGIN")
    try:
        (file,) = conn.execute("SELECT file FROM pragma_database_list WHERE name = 'main'").fetchone()
        mark = _mark(conn)
        counts = _remembered.get(file) if ours else None
        if counts is None or counts.mark != mark:
            counts = _Counts(mark, conn.execute("SELECT count(*) FROM chunks_fts_docsize").fetchone()[0], {})
        new: dict[str, int] = {}
        for word in words:
            if word not in counts.held:
                deadline_left()  # a short statement ends before SQLite's own look at the time
                new[word] = _count(conn, word)
    finally:
        if ours:
            conn.rollback()
    held = {**counts.held, **new} if new else counts.held
    if ours and file and new:
        _remembered[file] = _Counts(mark, counts.texts, held if len(held) <= _MOST_WORDS else {})
    return [word for word in words if 0 < 2 * held[word] < counts.texts] or words
