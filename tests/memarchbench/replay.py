"""The golden set's harness (#250): open the pinned snapshot, replay the questions, in the store's variants.

It returns ranks and computes no metric (``scores.py`` does). An ablation is never a second ranking path: "boost off"
is ``search(folder_boost=False)``, "outside the folders" the same call once documents are renamed, inside a transaction
that is rolled back.

Every output names a passage by its hash, and a document only when it is in ``golden.PUBLIC_FOLDERS``.
"""

from __future__ import annotations

import hashlib
import os
import platform
import random
import re
import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from knowledge_base.db import get_connection, rename_document, require_active_space, space_query_instruction
from knowledge_base.search import search
from knowledge_base.utils import content_hash, serialize_f32

from . import golden

BASELINE = golden.FIXTURES / "golden_baseline.json"
TOP_K = 20
_README = "tests/memarchbench/fixtures/README.md"
#: variant -> (documents moved outside the folders, the folder boost applied)
VARIANTS = {
    "corpus": (False, True),
    "corpus_no_boost": (False, False),
    "half_moved": (True, True),
    "half_moved_no_boost": (True, False),
}
RUNS = [f"{variant}/{mode}" for variant in VARIANTS for mode in ("vec", "hybrid")] + ["corpus/fts"]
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
    message = f"the corpus snapshot is not on this machine: {_README} says where it is placed"
    if os.environ.get("GOLDEN_SNAPSHOT") == "required":
        pytest.fail(message)
    pytest.skip(message)


def open_snapshot(path: Path, sha256: str) -> sqlite3.Connection:
    """An in-memory copy of the snapshot at *path*, which must have the recorded *sha256*.

    The file is opened read-only and immutable and closed again: callers may write to the copy, the snapshot cannot
    change.
    """
    digest = hashlib.sha256()
    with path.open("rb") as file:
        while block := file.read(1 << 20):
            digest.update(block)
    if digest.hexdigest() != sha256:
        raise ValueError(
            f"this file is not the recorded snapshot: recorded {sha256}, found {digest.hexdigest()} ({_README})"
        )
    source = sqlite3.connect(f"{path.as_uri()}?mode=ro&immutable=1", uri=True)
    copy = get_connection(Path(":memory:"))
    source.backup(copy)
    source.close()
    return copy


def moves(key: str) -> bool:
    """Whether ``half_moved`` moves the document *key* outside the folders: a fixed half, blind to the questions."""
    return int(content_hash(key), 16) % 2 == 0


def _move_half(conn: sqlite3.Connection) -> None:
    """Move the documents that ``moves`` names outside the folders; the caller rolls back."""
    uris = [
        uri for (uri,) in conn.execute("SELECT DISTINCT source_uri FROM chunk_occurrences WHERE source_uri LIKE '/%'")
    ]
    for uri in uris:
        if moves(golden.doc_key(uri)):
            rename_document(conn, uri, f"content://moved/{golden.doc_key(uri)}")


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
    conn.rollback()
    for name, (moved, boost) in VARIANTS.items():
        if moved:
            _move_half(conn)
        try:
            for mode in ("vec", "hybrid", "fts"):
                if f"{name}/{mode}" not in RUNS:
                    continue  # fts sees no folder: it is the same in every variant
                for question in questions:
                    given = {}  # fts searches no vector, and refuses one
                    if mode != "fts":
                        given = {"query_embedding": wanted[question.id], "query_embedding_identity": vectors[0]}
                    yield (
                        f"{name}/{mode}",
                        question.id,
                        search(conn, question.query, mode=mode, top_k=TOP_K, folder_boost=boost, **given),
                    )
        finally:
            conn.rollback()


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


def run(conn: sqlite3.Connection, questions: list[golden.Question], vectors: Vectors) -> dict:
    """The rank of every judged passage of grade 1 or 2 in the first ``TOP_K``, per run and scored question, and under
    ``nearest`` the distance from each question's vector to the nearest stored one (the one thing measured on a
    question the corpus cannot answer)."""
    scored = [question for question in questions if question.scored]
    ids = _judged(conn, scored)
    graded = {(q.id, j.content_hash) for q in scored for j in q.judgments if j.relevance > 0}
    runs: dict = {name: {question.id: {} for question in scored} for name in RUNS}
    for name, question_id, hits in _hits(conn, scored, vectors):
        for rank, hit in enumerate(hits, 1):
            if (question_id, ids.get(hit.chunk_id)) in graded:
                runs[name][question_id][ids[hit.chunk_id]] = rank
    space = require_active_space(conn)
    instruction = space_query_instruction(space)
    nearest = f"SELECT distance FROM [{space['table_name']}] WHERE embedding MATCH ? AND k = 1"  # noqa: S608  # the store's own table
    runs["nearest"] = {
        question.id: round(
            conn.execute(nearest, (serialize_f32(_vector(question, instruction, vectors)),)).fetchone()[0], 3
        )
        for question in questions
    }
    return runs


def pool(conn: sqlite3.Connection, question: golden.Question, vectors: Vectors) -> list[tuple[str, str]]:
    """The passages to grade for *question*, as ``(content_hash, text)`` in a shuffled order: the first 10 of every
    run, the passages the question already names and their neighbours in the document (windows overlap).

    Only passages a public document holds, and nothing of where a passage came from or ranked.
    """
    named = _judged(conn, [question])
    chosen = set(named)
    for chunk_id in named:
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
    words = _WORD.findall(text)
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
