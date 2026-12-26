"""Evidence-chained conclusions with provenance tracking."""

from __future__ import annotations

import json
import sqlite3

from .db import WITHDRAWN_CONCLUSION, escape_like
from .exceptions import KnowledgeBaseError, NotFoundError, ValidationError
from .redact import redact_json

__all__ = [
    "get_conclusion_chain",
    "get_conclusions",
    "record_conclusion",
    "supersede_conclusion",
]

_SELECT = f"SELECT *, {WITHDRAWN_CONCLUSION} AS withdrawn FROM conclusions"  # noqa: S608  # constant SQL


def _entry(row: sqlite3.Row) -> dict:
    return {
        **dict(row),
        "source_chunk_ids": json.loads(row["source_chunk_ids"]),
        "withdrawn": bool(row["withdrawn"]),
    }


def record_conclusion(
    conn: sqlite3.Connection,
    claim: str,
    confidence: float = 1.0,
    source_chunk_ids: list[int] | None = None,
    session_context: str | None = None,
    _commit: bool = True,
) -> dict:
    """Record a conclusion with evidence links to source chunks."""
    if not 0.0 <= confidence <= 1.0:
        raise ValidationError("confidence must be between 0.0 and 1.0")

    chunk_ids = source_chunk_ids or []

    # Validate that all chunk IDs exist
    if chunk_ids:
        placeholders = ",".join("?" * len(chunk_ids))
        existing = conn.execute(
            f"SELECT id FROM chunks WHERE id IN ({placeholders})",  # noqa: S608  # trusted internal identifier, not user input
            chunk_ids,
        ).fetchall()
        existing_ids = {row["id"] for row in existing}
        missing = [cid for cid in chunk_ids if cid not in existing_ids]
        if missing:
            raise NotFoundError(f"Chunk IDs not found: {missing}")

    claim, session_context = redact_json([claim, session_context])
    cursor = conn.execute(
        "INSERT INTO conclusions (claim, confidence, source_chunk_ids, session_context) VALUES (?, ?, ?, ?)",
        (claim, confidence, json.dumps(chunk_ids), session_context),
    )
    if _commit:
        conn.commit()
    return {"conclusion_id": cursor.lastrowid}


def get_conclusions(
    conn: sqlite3.Connection,
    keyword: str | None = None,
    min_confidence: float = 0.0,
    include_superseded: bool = False,
) -> list[dict]:
    """Search conclusions by keyword and confidence threshold; only current ones by default."""
    conditions = ["confidence >= ?"]
    params: list = [min_confidence]

    if not include_superseded:
        conditions.append(f"superseded_by IS NULL AND NOT {WITHDRAWN_CONCLUSION}")

    if keyword:
        conditions.append("claim LIKE ? ESCAPE '\\'")
        params.append(f"%{escape_like(keyword)}%")

    where = " AND ".join(conditions)
    rows = conn.execute(
        f"{_SELECT} WHERE {where} ORDER BY created_at DESC",  # trusted internal identifier, not user input
        params,
    ).fetchall()

    results = []
    for row in rows:
        entry = _entry(row)
        chunk_ids = entry["source_chunk_ids"]

        # Resolve source chunks
        if chunk_ids:
            placeholders = ",".join("?" * len(chunk_ids))
            chunks = conn.execute(
                "SELECT id, content, (SELECT source_uri FROM chunk_occurrences WHERE chunk_id = chunks.id"  # noqa: S608  # trusted internal identifier, not user input
                f" ORDER BY id LIMIT 1) AS source_uri FROM chunks WHERE id IN ({placeholders})",
                chunk_ids,
            ).fetchall()
            entry["source_chunks"] = [
                {"id": c["id"], "content": c["content"], "source_uri": c["source_uri"]} for c in chunks
            ]
        else:
            entry["source_chunks"] = []

        results.append(entry)
    return results


def supersede_conclusion(
    conn: sqlite3.Connection,
    old_conclusion_id: int,
    new_claim: str,
    confidence: float = 1.0,
    source_chunk_ids: list[int] | None = None,
    session_context: str | None = None,
) -> dict:
    """Supersede an old conclusion with a new one. Atomic transaction."""
    old = conn.execute("SELECT id, superseded_by FROM conclusions WHERE id = ?", (old_conclusion_id,)).fetchone()
    if not old:
        raise NotFoundError(f"Conclusion {old_conclusion_id} not found")

    if old["superseded_by"] is not None:
        raise ValidationError(f"Conclusion {old_conclusion_id} is already superseded by {old['superseded_by']}")

    # Atomic: insert new + update old in one transaction
    try:
        result = record_conclusion(
            conn,
            new_claim,
            confidence,
            source_chunk_ids,
            session_context,
            _commit=False,
        )

        new_id = result["conclusion_id"]
        conn.execute(
            "UPDATE conclusions SET superseded_by = ? WHERE id = ?",
            (new_id, old_conclusion_id),
        )
        conn.commit()
    except (sqlite3.Error, KnowledgeBaseError):
        conn.rollback()
        raise
    return {"old_conclusion_id": old_conclusion_id, "new_conclusion_id": new_id}


def get_conclusion_chain(
    conn: sqlite3.Connection,
    conclusion_id: int,
) -> list[dict]:
    """Follow the supersession chain for a conclusion (oldest first)."""
    visited: set[int] = set()

    # Walk backwards to find the root
    current_id = conclusion_id
    chain_ids = [current_id]
    visited.add(current_id)

    while True:
        prev = conn.execute("SELECT id FROM conclusions WHERE superseded_by = ?", (current_id,)).fetchone()
        if not prev or prev["id"] in visited:
            break
        current_id = prev["id"]
        visited.add(current_id)
        chain_ids.insert(0, current_id)

    # Walk forward from conclusion_id
    current_id = conclusion_id
    while True:
        row = conn.execute("SELECT superseded_by FROM conclusions WHERE id = ?", (current_id,)).fetchone()
        if not row or not row["superseded_by"] or row["superseded_by"] in visited:
            break
        current_id = row["superseded_by"]
        visited.add(current_id)
        chain_ids.append(current_id)

    # Fetch all conclusions in the chain
    placeholders = ",".join("?" * len(chain_ids))
    rows = conn.execute(
        f"{_SELECT} WHERE id IN ({placeholders})",  # trusted internal identifier, not user input
        chain_ids,
    ).fetchall()

    # Maintain order
    row_map = {r["id"]: _entry(r) for r in rows}
    return [row_map[cid] for cid in chain_ids if cid in row_map]
