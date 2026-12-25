"""The query log (#533): one row per ``search_index`` call, and the verdict a person gives it.

It is the raw material of the retrieval golden set (#250): real questions, each with enough of what the search did to
tell a miss from an outage, a filter or an unusable query embedding.
"""

from __future__ import annotations

import json
import logging
import sqlite3

from .exceptions import KnowledgeBaseError, NotFoundError, ValidationError
from .redact import scrub
from .search import SearchResult, SearchTrace

__all__ = ["VERDICTS", "judge", "log_search"]

logger = logging.getLogger(__name__)

#: What a person can say of a search: it answered, in part, or missed what the store should have given.
VERDICTS = ("answered", "partial", "missed")

#: How long a log write waits for the store's write lock: a search is never held up for the log's sake.
_LOCK_WAIT_MS = 1000


def _ids(chunk_ids: list[int] | None) -> str | None:
    return None if chunk_ids is None else json.dumps(chunk_ids)


def log_search(
    conn: sqlite3.Connection,
    query: str,
    *,
    machine: str | None,
    top_k: int,
    mode: str,
    keyword_prefilter: bool,
    source_type: str | None,
    chunk_strategy: str | None,
    rerank: bool,
    trace: SearchTrace,
    results: list[SearchResult] | None,
    failure: str | None = None,
) -> None:
    """Store one search, its query redacted; *results* is ``None`` when it failed. Never raises, and commits."""
    try:
        space = trace.space or {}
        values = {
            "machine": machine,
            "query": scrub(query),
            "top_k": top_k,
            "mode": mode,
            "keyword_prefilter": keyword_prefilter,
            "source_type": source_type,
            "chunk_strategy": chunk_strategy,
            "space_name": space.get("name"),
            "embed_model": space.get("model"),
            "embed_artifact_sha256": space.get("artifact_sha256"),
            # NULL without a hit: the reranker had nothing to score, which is not a fallback.
            "reranked": any(r.match_type == "reranked" for r in results) if rerank and results else None,
            "fts_chunk_ids": _ids(trace.fts),
            "vec_chunk_ids": _ids(trace.vec),
            "result_chunk_ids": _ids(None if results is None else [r.chunk_id for r in results]),
            "failure": failure,
        }
        timeout = conn.execute("PRAGMA busy_timeout").fetchone()[0]
        conn.execute(f"PRAGMA busy_timeout = {_LOCK_WAIT_MS}")
        try:
            with conn:
                conn.execute(
                    f"INSERT INTO query_log ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})",  # noqa: S608  # fixed column names
                    list(values.values()),
                )
        finally:
            conn.execute(f"PRAGMA busy_timeout = {int(timeout)}")
    except Exception as e:
        logger.warning("a search was not logged (%s)", type(e).__name__)


def judge(
    conn: sqlite3.Connection, verdict: str, query: str, *, machine: str | None, chunk_id: int | None = None
) -> dict:
    """Record *verdict* on *machine*'s latest search for *query*, replacing an earlier verdict on it.

    The query is the search's name: one server answers every session, so "the latest search" may be someone else's.
    No error quotes it. The chunk that answers is kept as its content hash, which outlives a re-ingest or a new store.
    """
    if verdict not in VERDICTS:
        raise ValidationError(f"verdict must be one of {', '.join(VERDICTS)}")
    row = conn.execute(
        "SELECT id, query, created_at, failure FROM query_log"
        " WHERE machine IS ? AND lower(trim(query)) = lower(trim(?)) ORDER BY id DESC LIMIT 1",
        (machine, scrub(query)),
    ).fetchone()
    if row is None:
        raise NotFoundError("no search by this machine has these words; pass the exact query given to search_index")
    if row["failure"] is not None:
        raise KnowledgeBaseError("that search failed, so there is no answer to judge; search again first")
    content_hash = None
    if chunk_id is not None:
        chunk = conn.execute("SELECT content_hash FROM chunks WHERE id = ?", (chunk_id,)).fetchone()
        if chunk is None:
            raise NotFoundError(f"chunk {chunk_id} not found")
        content_hash = chunk["content_hash"]
    with conn:
        conn.execute(
            "UPDATE query_log SET judgment = ?, judged_content_hash = ?, judged_at = datetime('now') WHERE id = ?",
            (verdict, content_hash, row["id"]),
        )
    return {"judged": verdict, "query": row["query"], "searched_at": row["created_at"]}
