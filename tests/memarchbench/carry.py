"""Carry the golden set's judgments from the recorded snapshot to a new one (#784).

A program carries only what is certain: a judgment follows when its judged text is still there, character for
character but for runs of white space, in a passage of the document of the same key. Everything else is graded again.
Nothing here prints or returns a passage's text but ``batches``, which writes it outside the repository.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from knowledge_base.chunking import IMAGE_REF_RE

from . import golden

_WORD = re.compile(r"[^\W_]+")
#: A new passage shares the old one's subject when it holds a run of this many of its words.
_SHARED_RUN = 8
#: The set is graded by two readers, and the lower grade stands: one reader alone writes no set.
READERS = 2


@dataclass(frozen=True)
class Followed:
    """What became of the judgments: the questions with those that followed, and the rest."""

    questions: list[golden.Question]
    #: By question, the hashes of the new passages to grade because a judgment of theirs could not follow.
    to_grade: dict[str, list[str]]
    #: One line for each judgment that has no place in the new snapshot: its document holds no passage there, or no
    #: new passage of the document shares a word with it.
    listed: list[str]
    #: How many judgments were kept, followed by their span, followed whole, covered by a carried judgment of the
    #: passage their text went to, sent to grading and listed; and how many 0s were dropped with their passage.
    counts: dict[str, int]


def _anywhere(text: str) -> re.Pattern[str]:
    """*text*, to be found character for character, a run of white space matching any other.

    It may start or end inside a word: a passage cut by size does, and the new passage then holds it within a word.
    """
    words = text.split()
    if not words:
        return re.compile(r"(?!)")  # nothing to find matches nowhere
    before, after = (r"\s+" if edge.isspace() else "" for edge in (text[0], text[-1]))
    return re.compile(before + r"\s+".join(map(re.escape, words)) + after)


def _runs(text: str) -> set[tuple[str, ...]]:
    words = _WORD.findall(text.lower())
    return {tuple(words[i : i + _SHARED_RUN]) for i in range(len(words) - _SHARED_RUN + 1)}


def _passages(conn: sqlite3.Connection) -> dict[str, list[tuple[str, str]]]:
    """The text passages of every document of *conn*, by the document's key, as ``(content_hash, text)``."""
    held: dict[str, list[tuple[str, str]]] = {}
    rows = conn.execute(  # the view holds each document's current revision only, as search does
        "SELECT source_uri, content_hash, content FROM passages WHERE source_type <> 'figure'"
        " ORDER BY source_uri, chunk_index"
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
    before = {content_hash for (content_hash,) in old.execute("SELECT content_hash FROM chunks")}
    counts = {"kept": 0, "by span": 0, "whole": 0, "covered": 0, "to grade": 0, "listed": 0, "zeros dropped": 0}
    followed, to_grade, listed = [], {}, []
    for question in questions:
        carried: dict[tuple[str, int], golden.Judgment] = {}
        again: set[str] = set()
        moved: list[tuple[golden.Judgment, list[str]]] = []  # those that could not follow, with their homes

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
            if judgment.relevance == 0:
                # A passage that holds a 0's text may hold an answer beside it, and a 0 needs no home: what took
                # its place is graded if the new pool holds it, as any passage with no line.
                counts["zeros dropped"] += 1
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
            # Its text moved to passages the recorded snapshot did not hold: those that share a run of its words,
            # else the one that shares the most words, so that a short or much changed passage still has a home.
            fresh = [(content_hash, new_text) for content_hash, new_text in passages if content_hash not in before]
            runs, words = _runs(text), set(_WORD.findall(text.lower()))
            homes = [content_hash for content_hash, new_text in fresh if runs & _runs(new_text)]
            if not homes and fresh:
                shared, nearest = max((len(words & set(_WORD.findall(t.lower()))), h) for h, t in fresh)
                homes = [nearest] if shared else []
            moved.append((there, homes))
        for judgment, homes in moved:
            if not homes:
                counts["listed"] += 1
                listed.append(f"{question.id}: a judgment of {judgment.doc} finds no new passage that holds its words")
            elif all((home, judgment.part) in carried for home in homes):
                counts["covered"] += 1  # a carried judgment already speaks for the passage its text went to
            else:
                counts["to grade"] += 1
                again.update(homes)
        followed.append(dataclasses.replace(question, judgments=tuple(carried.values())))
        if again:
            to_grade[question.id] = sorted(again)
    return Followed(followed, to_grade, listed, counts)


#: A question's pool: the passages to look at for it, as ``(content_hash, text)``; ``replay.pool`` is one.
Pool = Callable[[golden.Question], list[tuple[str, str]]]
#: By question, the passages the readers must grade: each hash with the public document that holds it.
Wanted = dict[str, dict[str, str]]


def wanted(new: sqlite3.Connection, followed: Followed, pool: Pool) -> Wanted:
    """What the readers must grade on the snapshot *new*: the passages named when a judgment could not follow, and
    the passages of each question's *pool* that lack a judgment for one of its parts.

    A written judgment, a 0 too, is the only record that a passage was graded: the pool is the search of the day.
    Only a passage a public document holds is wanted, and no question the corpus cannot answer.
    """

    def holder(content_hash: str) -> str | None:
        rows = new.execute(
            "SELECT source_uri FROM passages WHERE content_hash = ? ORDER BY source_uri", (content_hash,)
        )
        return next((key for (uri,) in rows if golden._is_public(key := golden.doc_key(uri))), None)

    out: Wanted = {}
    for question in followed.questions:
        if not question.scored:
            continue
        parts = Counter(judgment.content_hash for judgment in question.judgments)
        asked = [*followed.to_grade.get(question.id, []), *(content_hash for content_hash, _text in pool(question))]
        # A passage that holds a judgment for every part has nothing left to grade; one that lacks a part is asked,
        # as when a 0 for that part was dropped with the passage it was given to.
        held = {content_hash: holder(content_hash) for content_hash in asked if parts[content_hash] < question.parts}
        if public := {content_hash: doc for content_hash, doc in sorted(held.items()) if doc}:
            out[question.id] = public
    return out


def batches(
    new: sqlite3.Connection, followed: Followed, asked: Wanted, folder: Path, parts: dict[str, list[str]]
) -> None:
    """Write the readers' batches under *folder*: ``one/pools.md`` for the questions of one part, ``two/pools.md`` for
    those of two, whose parts' wording *parts* gives. They hold paper text: *folder* is never under the repository.

    ``ValueError`` before anything is written when a question of two parts has no wording.
    """
    questions = {question.id: question for question in followed.questions}
    missing = sorted(
        name for name in asked if questions[name].parts > 1 and len(parts.get(name, [])) != questions[name].parts
    )
    if missing:
        raise ValueError(f"parts.json holds no wording for the parts of {', '.join(missing)}")
    blocks: dict[str, list[str]] = {"one": [], "two": []}
    for name, hashes in sorted(asked.items()):
        question = questions[name]
        wording = "".join(f"Part {letter}: {text}\n" for letter, text in zip("ab", parts.get(name, []), strict=False))
        passages = []
        for content_hash in hashes:
            (text,) = new.execute("SELECT content FROM chunks WHERE content_hash = ?", (content_hash,)).fetchone()
            passages.append(f"\n## passage {content_hash}\n\n{IMAGE_REF_RE.sub('', text).strip()}\n")
        kind = "one" if question.parts == 1 else "two"
        blocks[kind].append(f"# {name}: {question.query}\n{wording if kind == 'two' else ''}" + "".join(passages))
    for kind, held in blocks.items():
        if held:
            (folder / kind).mkdir(parents=True, exist_ok=True)
            (folder / kind / "pools.md").write_text("\n".join(held))


@dataclass(frozen=True)
class Taken:
    questions: list[golden.Question]
    #: One line for each passage and part on which two readers are two grades apart; the lower grade was written.
    for_owner: list[str]
    #: How many wanted passages a reader gave no grade for.
    missing: int


_GRADE_LINE = re.compile(r"^`?(q\d+) ([0-9a-f]{16}) ([012])(?: ([012]))?`?\s*$", re.MULTILINE)


def take(followed: Followed, asked: Wanted, answers: list[list[Path]]) -> Taken:
    """The questions of *followed* with the readers' grades for what was *asked*: the lower grade stands for each part.
    *answers* holds, for each reader, the files of that reader's answers, one for each batch.

    A grade is taken only for a part the passage has no carried judgment for, and a 0 is written as a judgment, so
    that the next carry knows the passage was graded.
    """
    readers = []
    for files in answers:
        grades: dict[tuple[str, str], list[int]] = {}
        for path in files:
            for name, content_hash, first, second in _GRADE_LINE.findall(path.read_text()):
                given = [int(first)] + ([int(second)] if second else [])
                if grades.setdefault((name, content_hash), given) != given:
                    raise ValueError(f"{path.name} grades {name} {content_hash} twice, differently")
        readers.append(grades)
    questions, for_owner, missing = [], [], 0
    for question in followed.questions:
        judgments = list(question.judgments)
        carried = {(judgment.content_hash, judgment.part) for judgment in judgments}
        for content_hash, doc in asked.get(question.id, {}).items():
            given = [reader.get((question.id, content_hash)) for reader in readers]
            if not all(grades is not None and len(grades) == question.parts for grades in given):
                missing += 1
                continue
            for part in range(1, question.parts + 1):
                if (content_hash, part) in carried:
                    continue
                said = sorted(grades[part - 1] for grades in given if grades)
                if said[-1] - said[0] == 2:
                    for_owner.append(f"{question.id} {content_hash} part {part}: the readers say 0 and 2")
                judgments.append(golden.Judgment(doc, content_hash, said[0], part))
        questions.append(dataclasses.replace(question, judgments=tuple(judgments)))
    return Taken(questions, for_owner, missing)


def lines(questions: list[golden.Question]) -> str:
    """*questions* as the committed file holds them, one JSON object per line."""
    out = []
    for question in questions:
        judgments = []
        for judgment in question.judgments:
            raw: dict = {"doc": judgment.doc, "content_hash": judgment.content_hash, "relevance": judgment.relevance}
            raw["part"] = judgment.part
            if judgment.span:
                raw["span"] = list(judgment.span)
            judgments.append(raw)
        fields = {"schema": 3, "id": question.id, "query": question.query, "source": "seeded", "type": question.type}
        fields |= {"category": question.category, "judged_by": question.judged_by, "parts": question.parts}
        if question.set:
            fields["set"] = question.set
        out.append(json.dumps(fields | {"judgments": judgments}, ensure_ascii=False))
    return "".join(f"{line}\n" for line in out)


def run(
    old: sqlite3.Connection,
    new: sqlite3.Connection,
    questions: list[golden.Question],
    pool: Pool,
    folder: Path,
    *,
    renamed: dict[str, str] | None = None,
    answers: list[list[Path]] | None = None,
    parts: dict[str, list[str]] | None = None,
) -> tuple[str | None, list[str]]:
    """Carry *questions* from *old* to *new*: the new set's text, or None while something is left to do, and what to
    say. *pool* is the new snapshot's; batches and the owner's list go under *folder*.

    Without *answers* the readers' batches are written, and the set comes back only when nothing is to grade. With
    them it comes back when every wanted passage has its grades. A judgment whose document is gone stops everything.
    One run asks once: the neighbours of an answer the readers find are asked by the next run on the same snapshot.
    """
    followed = follow(old, new, questions, renamed)
    said = ["judgments: " + ", ".join(f"{count} {what}" for what, count in followed.counts.items())]
    if answers and len(answers) != READERS:
        return None, [*said, f"the set takes {READERS} readers' answers, --grades once for each: nothing was written"]
    if followed.listed:
        how = "name a renamed document with --renamed OLD=NEW, or take out of the set a judgment whose text is gone"
        return None, [*said, *followed.listed, f"nothing was written: {how}"]
    asked = wanted(new, followed, pool)
    count = sum(map(len, asked.values()))
    if asked and not answers:
        batches(new, followed, asked, folder, parts or {})
        return None, [*said, f"{count} passages to grade, in {len(asked)} questions: their batches are in {folder}"]
    taken = take(followed, asked, answers or [])
    if taken.missing:
        return None, [*said, f"{taken.missing} of {count} passages lack a grade from every reader: nothing was written"]
    if taken.for_owner:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "for-owner.md").write_text("".join(f"{line}\n" for line in taken.for_owner))
        said.append(f"{len(taken.for_owner)} grades two apart, written with the lower one: {folder / 'for-owner.md'}")
    return lines(taken.questions), [*said, f"{count} passages graded"]
