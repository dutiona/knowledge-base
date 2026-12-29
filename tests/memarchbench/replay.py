"""The golden set's harness (#250): open the pinned snapshot and replay the questions.

It returns ranks and computes no metric (``scores.py`` does).

Every output names a passage by its hash, and a document only when it is in ``golden.PUBLIC_FOLDERS``.
"""

from __future__ import annotations

import os
import platform
import random
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from knowledge_base import migrate
from knowledge_base.db import get_connection, require_active_space, space_query_instruction
from knowledge_base.search import search
from knowledge_base.search_names import spell
from knowledge_base.utils import compute_file_hash

from . import golden

BASELINE = golden.FIXTURES / "golden_baseline.json"
TOP_K = 20
_README = "tests/memarchbench/fixtures/README.md"
NO_SNAPSHOT = f"the corpus snapshot is not on this machine: {_README} says where it is placed"
RUNS = ["corpus/vec", "corpus/hybrid", "corpus/fts"]
_WORD = re.compile(r"[^\W_]+")

Vectors = tuple[dict, dict[str, list[float]]]


def snapshot_path(sha256: str) -> Path:
    """Where the snapshot named *sha256* is placed: outside the repository, under its own name."""
    return Path.home() / ".local" / "share" / "knowledge-base" / "snapshots" / f"{sha256}.db"


def require_snapshot(path: Path) -> None:
    """Skip the calling test without the snapshot, as every test skips without its resource; fail instead when
    ``GOLDEN_SNAPSHOT=required``, which the merge gate sets."""
    if path.exists():
        return
    if os.environ.get("GOLDEN_SNAPSHOT") == "required":
        pytest.fail(NO_SNAPSHOT)
    pytest.skip(NO_SNAPSHOT)


def open_snapshot(path: Path, sha256: str) -> sqlite3.Connection:
    """An in-memory copy of the snapshot at *path*, which must have the recorded *sha256*, at the current schema.

    The file is opened read-only and immutable and closed again: callers may write to the copy, the snapshot cannot
    change.
    """
    found = compute_file_hash(path)
    if found != sha256:
        raise ValueError(f"this file is not the recorded snapshot: recorded {sha256}, found {found} ({_README})")
    source = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    copy = get_connection(Path(":memory:"))
    source.backup(copy)
    source.close()
    migrate.migrate(copy)
    return copy


def _vector(question: golden.Question, instruction: str, vectors: Vectors) -> list[float]:
    try:
        return vectors[1][golden.vector_key(instruction, question.query)]
    except KeyError:
        raise ValueError(
            f"{question.id}: no vector for its text; run `python -m tests.memarchbench embed` with the embedder up"
        ) from None


def _hits(
    conn: sqlite3.Connection, questions: list[golden.Question], vectors: Vectors
) -> Iterator[tuple[str, str, list]]:
    """For each run and question: the run's name, the question's id and its ``TOP_K`` hits, best first."""
    instruction = space_query_instruction(require_active_space(conn))
    wanted = {question.id: _vector(question, instruction, vectors) for question in questions}
    for mode in ("vec", "hybrid", "fts"):
        for question in questions:
            given = {}  # fts searches no vector, and refuses one
            if mode != "fts":
                given = {"query_embedding": wanted[question.id], "query_embedding_identity": vectors[0]}
            yield f"corpus/{mode}", question.id, search(conn, question.query, mode=mode, top_k=TOP_K, **given)


def _judged(conn: sqlite3.Connection, questions: list[golden.Question]) -> dict[int, str]:
    """The chunk id of every judged passage, by its hash; refuses a judgment its document does not hold."""
    ids = {}
    for question in questions:
        for judgment in question.judgments:
            held = conn.execute(
                "SELECT c.id, o.source_uri FROM chunks c JOIN chunk_occurrences o ON o.chunk_id = c.id"
                " WHERE c.content_hash = ?",
                (judgment.content_hash,),
            ).fetchall()
            if judgment.doc not in {golden.doc_key(row["source_uri"]) for row in held}:
                raise ValueError(f"{question.id}: {judgment.doc} does not hold the passage {judgment.content_hash}")
            ids[held[0]["id"]] = judgment.content_hash
    return ids


def span_faults(conn: sqlite3.Connection, questions: list[golden.Question]) -> list[str]:
    """One line for each span that ends beyond its passage's stored text: the loader, with no store, cannot tell."""
    faults = []
    for question in questions:
        for judgment in question.judgments:
            if judgment.span is None:
                continue
            row = conn.execute("SELECT length(content) FROM chunks WHERE content_hash = ?", (judgment.content_hash,))
            length = (row.fetchone() or (0,))[0]
            if judgment.span[1] > length:
                faults.append(
                    f"{question.id}: the span of {judgment.content_hash} ends at {judgment.span[1]}, beyond its passage"
                    f" of {length} characters"
                )
    return faults


def run(conn: sqlite3.Connection, questions: list[golden.Question], vectors: Vectors) -> dict:
    """The rank of every judged passage of grade 1 or 2 in the first ``TOP_K``, per run and scored question."""
    scored = [question for question in questions if question.scored]
    ids = _judged(conn, scored)
    graded = {(q.id, j.content_hash) for q in scored for j in q.judgments if j.relevance > 0}
    runs: dict = {name: {question.id: {} for question in scored} for name in RUNS}
    for name, question_id, hits in _hits(conn, scored, vectors):
        for rank, hit in enumerate(hits, 1):
            if (question_id, ids.get(hit.chunk_id)) in graded:
                runs[name][question_id][ids[hit.chunk_id]] = rank
    return runs


def pool(conn: sqlite3.Connection, question: golden.Question, vectors: Vectors) -> list[tuple[str, str]]:
    """The passages to grade for *question*, as ``(content_hash, text)`` in a shuffled order: the first 10 of every
    run, the passages the question already names and, for those graded 1 or 2, their neighbours in the document
    (windows overlap). A passage graded 0 brings none: grading a pool to its end stays around the answers.

    Only passages a public document holds, and nothing of where a passage came from or ranked.
    """
    named = _judged(conn, [question])
    chosen = set(named)
    answers = {judgment.content_hash for judgment in question.judgments if judgment.relevance > 0}
    for chunk_id in (chunk_id for chunk_id, content_hash in named.items() if content_hash in answers):
        places = conn.execute("SELECT source_uri, chunk_index FROM chunk_occurrences WHERE chunk_id = ?", (chunk_id,))
        for uri, index in places.fetchall():
            near = conn.execute(
                "SELECT chunk_id FROM chunk_occurrences WHERE source_uri = ? AND chunk_index BETWEEN ? AND ?",
                (uri, index - 1, index + 1),
            )
            chosen.update(neighbour for (neighbour,) in near)
    for _name, _id, hits in _hits(conn, [question], vectors):
        chosen.update(hit.chunk_id for hit in hits[:10])
    passages = []
    for chunk_id in sorted(chosen):
        holders = conn.execute("SELECT source_uri FROM chunk_occurrences WHERE chunk_id = ?", (chunk_id,))
        if any(golden._is_public(golden.doc_key(uri)) for (uri,) in holders):
            passages.append(
                tuple(conn.execute("SELECT content_hash, content FROM chunks WHERE id = ?", (chunk_id,)).fetchone())
            )
    random.Random(question.id).shuffle(passages)
    return passages


def quotes(conn: sqlite3.Connection, text: str) -> list[str]:
    """The runs of 8 consecutive words of *text* that a stored passage holds, whichever document it is in.

    A word is a run of letters or digits and a run is one quoted FTS5 phrase, so no operator reaches the query.
    """
    words = _WORD.findall(spell(conn, text))  # as the index writes them
    found = []
    for start in range(len(words) - 7):
        phrase = " ".join(words[start : start + 8])
        if conn.execute("SELECT 1 FROM chunks_fts WHERE chunks_fts MATCH ? LIMIT 1", (f'"{phrase}"',)).fetchone():
            found.append(phrase)
    return found


def recorded_on(conn: sqlite3.Connection) -> dict[str, str]:
    """The platform a run is recorded on: another one may order near-equal distances differently."""
    return {
        "machine": platform.machine(),
        "sqlite": sqlite3.sqlite_version,
        "sqlite_vec": conn.execute("SELECT vec_version()").fetchone()[0],
    }
