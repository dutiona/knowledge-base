"""Carry the golden set's judgments from the recorded snapshot to a new one (#784).

A program carries only what is certain: a judgment follows when its judged text is still there, character for
character but for runs of white space, in a passage of the document of the same key. Everything else is graded again.
Nothing here prints or returns a passage's text but ``batches``, which writes it outside the repository.
"""

from __future__ import annotations

import dataclasses
import re
import sqlite3
from dataclasses import dataclass

from . import golden

_WORD = re.compile(r"[^\W_]+")
#: A new passage shares the old one's subject when it holds a run of this many of its words.
_SHARED_RUN = 8


@dataclass(frozen=True)
class Followed:
    """What became of the judgments: the questions with those that followed, and the rest."""

    questions: list[golden.Question]
    #: By question, the hashes of the new passages to grade because a judgment of theirs could not follow.
    to_grade: dict[str, list[str]]
    #: One line for each judgment whose document holds no passage in the new snapshot.
    listed: list[str]
    #: How many judgments were kept, followed by their span, followed whole, sent to grading and listed.
    counts: dict[str, int]


def _anywhere(text: str) -> re.Pattern[str]:
    """*text*, to be found character for character, a run of white space matching any other."""
    return re.compile(r"\s+".join(map(re.escape, text.split())))


def _runs(text: str) -> set[tuple[str, ...]]:
    words = _WORD.findall(text.lower())
    return {tuple(words[i : i + _SHARED_RUN]) for i in range(len(words) - _SHARED_RUN + 1)}


def _passages(conn: sqlite3.Connection) -> dict[str, list[tuple[str, str]]]:
    """The text passages of every document of *conn*, by the document's key, as ``(content_hash, text)``."""
    held: dict[str, list[tuple[str, str]]] = {}
    rows = conn.execute(
        "SELECT o.source_uri, c.content_hash, c.content FROM chunk_occurrences o JOIN chunks c ON c.id = o.chunk_id"
        " WHERE o.source_type <> 'figure' ORDER BY o.source_uri, o.chunk_index"
    )
    for uri, content_hash, text in rows:
        held.setdefault(golden.doc_key(uri), []).append((content_hash, text))
    return held


def _higher(one: golden.Judgment, other: golden.Judgment) -> golden.Judgment:
    """Of two judgments of one passage for one part, the higher grade; a span stays with a 2."""
    best = max(one, other, key=lambda judgment: (judgment.relevance, judgment.span is not None))
    return best if best.relevance == 2 else dataclasses.replace(best, span=None)


def follow(
    old: sqlite3.Connection,
    new: sqlite3.Connection,
    questions: list[golden.Question],
    renamed: dict[str, str] | None = None,
) -> Followed:
    """Follow every judgment of *questions* from the snapshot *old* to *new*; *renamed* maps a document's old key to
    its new one. ``ValueError`` when a new key is outside the public folders."""
    renamed = renamed or {}
    if private := [key for key in renamed.values() if not golden._is_public(key)]:
        raise ValueError(f"{len(private)} renamed documents are not <public folder>/<file>")  # never printed
    held = _passages(new)
    counts = {"kept": 0, "by span": 0, "whole": 0, "to grade": 0, "listed": 0}
    followed, to_grade, listed = [], {}, []
    for question in questions:
        carried: dict[tuple[str, int], golden.Judgment] = {}
        again: set[str] = set()

        def take(judgment: golden.Judgment) -> None:
            key = (judgment.content_hash, judgment.part)
            carried[key] = _higher(carried[key], judgment) if key in carried else judgment  # noqa: B023

        for judgment in question.judgments:
            doc = renamed.get(judgment.doc, judgment.doc)
            passages = held.get(doc)
            if not passages:
                counts["listed"] += 1
                listed.append(f"{question.id}: {judgment.doc} holds no passage in the new snapshot")
                continue
            there = dataclasses.replace(judgment, doc=doc)
            if any(content_hash == judgment.content_hash for content_hash, _text in passages):
                counts["kept"] += 1
                take(there)
                continue
            (text,) = old.execute(
                "SELECT content FROM chunks WHERE content_hash = ?", (judgment.content_hash,)
            ).fetchone()
            judged = text[judgment.span[0] : judgment.span[1]] if judgment.span else text
            wanted = _anywhere(judged)
            found = [(content_hash, match) for content_hash, new_text in passages if (match := wanted.search(new_text))]
            if found:
                counts["by span" if judgment.span else "whole"] += 1
                for content_hash, match in found:
                    span = (match.start(), match.end()) if judgment.span else None
                    if span and span[1] - span[0] > golden.SPAN_LIMIT:
                        span = None  # white space made it longer than a span may be
                    take(dataclasses.replace(there, content_hash=content_hash, span=span))
                continue
            counts["to grade"] += 1
            runs = _runs(text)
            again.update(content_hash for content_hash, new_text in passages if runs & _runs(new_text))
        followed.append(dataclasses.replace(question, judgments=tuple(carried.values())))
        if again:
            to_grade[question.id] = sorted(again)
    return Followed(followed, to_grade, listed, counts)
