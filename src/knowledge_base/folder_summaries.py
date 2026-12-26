"""Folder-level semantic embeddings for search context boosting.

Computes and stores per-folder summaries with embedding vectors.
Used at search time to boost results from semantically relevant directories.
"""

from __future__ import annotations

import hashlib
import posixpath
import sqlite3

from .db import escape_like, require_active_space
from .embed_swap import record_folder_truncation, space_embedder
from .redact import scrub
from .utils import serialize_f32 as _serialize_f32

__all__ = ["update_folder_summary"]


def _folder_like_params(folder_path: str) -> tuple[str, str]:
    """Return (direct_children, exclude_subdirs) LIKE params for a folder.

    Handles escaping of ``%``, ``_``, and ``\\`` in the folder path.
    Callers must include ``ESCAPE '\\'`` in the SQL statement.
    """
    escaped = escape_like(folder_path.rstrip("/") + "/")
    return f"{escaped}%", f"{escaped}%/%"


def compute_folder_hash(conn: sqlite3.Connection, folder_path: str) -> str:
    """Compute a content hash for a folder from the passages its documents hold.

    The hash is derived from the sorted set of (source_uri, content_hash)
    pairs of the documents directly in the folder, so a new file changes it
    even when all its passages were stored before.  Returns empty string
    when the folder contains no indexed document.
    """
    like, not_like = _folder_like_params(folder_path)
    rows = conn.execute(
        r"SELECT DISTINCT source_uri, content_hash FROM passages"
        r" WHERE source_uri LIKE ? ESCAPE '\'"
        r" AND source_uri NOT LIKE ? ESCAPE '\'"
        " ORDER BY source_uri, content_hash",
        (like, not_like),
    ).fetchall()
    if not rows:
        return ""
    combined = "|".join(f"{row['source_uri']}|{row['content_hash']}" for row in rows)
    return hashlib.sha256(combined.encode()).hexdigest()[:16]


def _build_folder_summary(conn: sqlite3.Connection, folder_path: str) -> str:
    """Build a summary string for a folder from its documents.

    Concatenates the first chunk of each unique source_uri in the folder
    (truncated to 200 chars each), separated by newlines.
    """
    like, not_like = _folder_like_params(folder_path)
    rows = conn.execute(
        r"SELECT source_uri, content FROM passages"
        r" WHERE source_uri LIKE ? ESCAPE '\'"
        r" AND source_uri NOT LIKE ? ESCAPE '\'"
        " AND chunk_index = 0"
        " ORDER BY source_uri",
        (like, not_like),
    ).fetchall()
    parts = []
    for row in rows:
        filename = posixpath.basename(row["source_uri"])
        snippet = row["content"][:200].replace("\n", " ").strip()
        parts.append(f"{filename}: {snippet}")
    # File names stay as written (identity) and cuts and joined lines can make a match: redact the whole.
    return scrub("\n".join(parts))


def drop_summary(conn: sqlite3.Connection, folder_path: str) -> None:
    """Delete *folder_path*'s summary and its vector; commits nothing."""
    conn.execute("DELETE FROM folder_summaries WHERE folder_path = ?", (folder_path,))
    conn.execute("DELETE FROM folder_summaries_vec WHERE folder_path = ?", (folder_path,))


def update_folder_summary(
    conn: sqlite3.Connection,
    folder_path: str,
) -> bool:
    """Recompute folder summary and embedding if content changed.

    Returns True if the summary was created or updated, False if skipped
    (content unchanged or folder empty).
    """
    folder_path = folder_path.rstrip("/")
    current_hash = compute_folder_hash(conn, folder_path)

    if not current_hash:
        # No chunks in this folder — clean up stale entry if present
        drop_summary(conn, folder_path)
        conn.commit()
        return False

    # Check for staleness
    existing = conn.execute(
        "SELECT content_hash FROM folder_summaries WHERE folder_path = ?",
        (folder_path,),
    ).fetchone()
    if existing and existing["content_hash"] == current_hash:
        return False

    # Build summary and embed
    summary = _build_folder_summary(conn, folder_path)
    if not summary:
        return False

    # folder_summaries_vec is at the ACTIVE space's dim, so embed into the active space, at the declared endpoint,
    # after the identity check (#569, #573).
    active = require_active_space(conn)
    (embedding,), cuts = space_embedder(conn, active)([summary])

    # Upsert folder_summaries
    conn.execute(
        "INSERT INTO folder_summaries (folder_path, summary, content_hash, updated_at)"
        " VALUES (?, ?, ?, datetime('now'))"
        " ON CONFLICT(folder_path) DO UPDATE SET"
        " summary = excluded.summary,"
        " content_hash = excluded.content_hash,"
        " updated_at = excluded.updated_at",
        (folder_path, summary, current_hash),
    )

    # Upsert folder_summaries_vec (delete + insert since vec0 has no ON CONFLICT)
    conn.execute(
        "DELETE FROM folder_summaries_vec WHERE folder_path = ?",
        (folder_path,),
    )
    if embedding is not None:
        conn.execute(
            "INSERT INTO folder_summaries_vec (embedding, folder_path) VALUES (?, ?)",
            (_serialize_f32(embedding), folder_path),
        )
    # A vector built from the start of a cut summary is recorded with it; the record is cleared once it fits (#656).
    record_folder_truncation(conn, folder_path, active["name"], cuts.get(0) if embedding is not None else None)

    conn.commit()
    return True
