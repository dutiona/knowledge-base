"""Hybrid search: FTS5 BM25 + sqlite-vec cosine similarity, merged via RRF."""

from __future__ import annotations

import json
import logging
import posixpath
import sqlite3
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field

from .db import (
    _batched_select,
    require_active_space,
    space_query_instruction,
)
from .embed_swap import declared_provider_config, get_space, supplied_query_vector
from .embeddings import embed_query, truncate_embedding
from .exceptions import KnowledgeBaseError, ValidationError
from .keywords import build_fts_query, compile_fts_query, extract_keywords
from .utils import DeadlineExceeded, deadline_left
from .utils import serialize_f32 as _serialize_f32

logger = logging.getLogger(__name__)


@dataclass
class SearchResult:
    """A single hybrid-search hit: a chunk plus its fusion/rerank score and provenance.

    ``source_uri``, ``source_type`` and ``chunk_index`` are those of the first document holding the chunk that passes
    the filters; ``also_in`` names the others that hold it.
    """

    chunk_id: int
    content: str
    source_type: str
    source_uri: str
    chunk_index: int
    score: float
    match_type: str  # 'fts', 'vec', 'hybrid', 'reranked'
    also_in: list[str] = field(default_factory=list)


@dataclass
class SearchTrace:
    """What :func:`search` did, filled in as it goes, so a search that raises leaves what was known by then."""

    space: dict | None = None  # the queried embedding space; None in fts mode
    fts: list[int] | None = None  # the FTS leg's chunk ids, best first; None when the leg did not run
    vec: list[int] | None = None  # the vector leg's, likewise


__all__ = [
    "SearchResult",
    "SearchTrace",
    "search",
]

# Default parameters for Reciprocal Rank Fusion merge
RRF_K = 60

# Folder-boost defaults: multiply scores for chunks in semantically relevant folders
FOLDER_BOOST_FACTOR = 1.15
FOLDER_BOOST_TOP_N = 5

# Folder boost: include folders whose distance is within this multiple of the
# best folder's distance; fall back to this minimum distance when best is zero.
FOLDER_BOOST_DISTANCE_THRESHOLD_MULTIPLIER = 2
FOLDER_BOOST_MIN_DISTANCE = 1e-6

# Each leg fetches this multiple of the deeper of top_k and the rerank pool: headroom for fusion. MAX_TOP_K times it
# must stay within sqlite-vec's 4096-row KNN limit.
SEARCH_OVERFETCH_MULTIPLIER = 3

# Default search parameters
DEFAULT_TOP_K = 10
DEFAULT_RERANK_TOP_N = 20
MAX_TOP_K = 500

VALID_MODES = frozenset({"hybrid", "fts", "vec"})
VALID_SOURCE_TYPES = frozenset({"pdf", "markdown", "code", "web", "note", "figure"})
VALID_CHUNK_STRATEGIES = frozenset({"mechanical", "semantic"})


def _eligibility(
    source_type: str | None, chunk_strategy: str | None, among: Collection[int] | None = None
) -> tuple[str, list[str]]:
    """The SQL condition on ``chunk_occurrences`` one document holding a candidate must pass, with its parameters.

    One document must pass every filter, and hold a chunk of *among* when it is given; ``("", [])`` without a filter.
    """
    given = [
        (f"{column} = ?", value)
        for column, value in (("source_type", source_type), ("chunk_strategy", chunk_strategy))
        if value
    ]
    if among is not None:
        given.append(("chunk_id IN (SELECT value FROM json_each(?))", json.dumps(list(among))))
    return " AND ".join(condition for condition, _ in given), [value for _, value in given]


class KeywordSearchExpired(DeadlineExceeded):
    """The keyword leg did not end by the deadline; the same query would not either, so a retry is not offered."""

    def __init__(self) -> None:
        super().__init__("the keyword search did not finish in time; use a shorter query")


def _deadline_passed() -> bool:
    try:
        deadline_left()
    except DeadlineExceeded:
        return True
    return False


@contextmanager
def _until_deadline(conn: sqlite3.Connection) -> Iterator[None]:
    """End the block's statement once the enclosing deadline passes; outside one, nothing changes (#675)."""
    try:
        left = deadline_left()
    except DeadlineExceeded as e:
        raise KeywordSearchExpired from e
    if left is None:
        yield
        return
    conn.set_progress_handler(_deadline_passed, 1000)
    try:
        yield
    except sqlite3.OperationalError as e:
        if e.sqlite_errorcode != sqlite3.SQLITE_INTERRUPT:
            raise
        raise KeywordSearchExpired from e
    finally:
        conn.set_progress_handler(None, 0)


def _fts_search(
    conn: sqlite3.Connection,
    query: str,
    limit: int,
    source_type: str | None = None,
    chunk_strategy: str | None = None,
    among: Collection[int] | None = None,
) -> list[tuple[int, float]]:
    """BM25 full-text search. Returns (chunk_id, bm25_score) pairs.

    Only chunks passing *source_type*, *chunk_strategy* and *among* are returned. Raises ``KeywordSearchExpired`` at the
    enclosing deadline.
    """
    condition, params = _eligibility(source_type, chunk_strategy, among)
    # EXISTS, not rowid IN (SELECT ...): 8 ms against 5.9 s on a corpus of 35,066 chunks.
    eligible = (
        f" AND EXISTS (SELECT 1 FROM chunk_occurrences WHERE chunk_id = chunks_fts.rowid AND {condition})"  # noqa: S608  # fixed column names
        if condition
        else ""
    )
    with _until_deadline(conn):
        rows = conn.execute(
            f"SELECT rowid, bm25(chunks_fts) AS score FROM chunks_fts WHERE chunks_fts MATCH ?{eligible}"  # noqa: S608  # fixed column names
            " ORDER BY score LIMIT ?",
            (query, *params, limit),
        ).fetchall()
    return [(row["rowid"], row["score"]) for row in rows]


def _vec_search(
    conn: sqlite3.Connection,
    query_embedding: list[float],
    limit: int,
    table_name: str,
    source_type: str | None = None,
    chunk_strategy: str | None = None,
    among: Collection[int] | None = None,
) -> list[tuple[int, float]]:
    """Vector similarity search in *table_name*. Returns (chunk_id, distance) pairs.

    Only chunks passing *source_type*, *chunk_strategy* and *among* are returned.
    """
    condition, params = _eligibility(source_type, chunk_strategy, among)
    # sqlite-vec applies a rowid IN during the KNN, so LIMIT counts eligible rows; a JOIN would filter after the
    # LIMIT. Every vec writer stores rowid = chunk_id, and the subquery binds no id list (no variable limit).
    eligible = f" AND rowid IN (SELECT chunk_id FROM chunk_occurrences WHERE {condition})" if condition else ""  # noqa: S608  # fixed column names
    rows = conn.execute(
        f"SELECT chunk_id, distance FROM [{table_name}] WHERE embedding MATCH ?{eligible} ORDER BY distance LIMIT ?",  # noqa: S608  # trusted internal identifier and fixed column names, not user input
        (_serialize_f32(query_embedding), *params, limit),
    ).fetchall()
    # sqlite-vec returns chunks at one distance in storage order, which differs between two spaces (#679).
    return sorted(((row["chunk_id"], row["distance"]) for row in rows), key=lambda hit: (hit[1], hit[0]))


def _rrf_merge(
    fts_results: list[tuple[int, float]],
    vec_results: list[tuple[int, float]],
    k: int = RRF_K,
) -> list[tuple[int, float]]:
    """Reciprocal Rank Fusion. Returns (chunk_id, rrf_score) sorted descending."""
    scores: dict[int, float] = {}

    for rank, (chunk_id, _) in enumerate(fts_results):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank + 1)

    for rank, (chunk_id, _) in enumerate(vec_results):
        scores[chunk_id] = scores.get(chunk_id, 0.0) + 1.0 / (k + rank + 1)

    return sorted(scores.items(), key=lambda x: x[1], reverse=True)


def _folder_boost(
    conn: sqlite3.Connection,
    space_name: str,
    query_embedding: list[float],
    chunk_ids: list[int],
    scores: dict[int, float],
    boost_factor: float = FOLDER_BOOST_FACTOR,
    top_folders: int = FOLDER_BOOST_TOP_N,
) -> dict[int, float]:
    """Apply a score multiplier to chunks from semantically relevant folders.

    Compares query_embedding, embedded for *space_name*, against folder_summaries_vec embeddings.
    A chunk held by a document whose parent folder is a top-scoring folder
    gets its RRF score multiplied by boost_factor, once. Nothing is boosted
    unless *space_name* is the active space, whose model embedded the folder summaries.

    Returns a new scores dict with boosted values.
    """
    if not chunk_ids:
        return scores

    # Check if folder_summaries_vec has any rows
    has_folders = conn.execute("SELECT 1 FROM folder_summaries_vec LIMIT 1").fetchone()
    if not has_folders:
        return scores

    # One statement, so one snapshot: a promotion swaps the active space and rebuilds folder_summaries_vec in one
    # transaction. CROSS JOIN keeps embed_spaces the outer loop, so the KNN never runs, and never meets another
    # dimension, unless the query's space is the active one.
    folder_rows = conn.execute(
        "SELECT f.folder_path, f.distance FROM embed_spaces s CROSS JOIN folder_summaries_vec f"
        " WHERE s.status = 'active' AND s.name = ? AND f.embedding MATCH ? AND f.k = ? ORDER BY f.distance",
        (space_name, _serialize_f32(query_embedding), top_folders),
    ).fetchall()
    if not folder_rows:
        return scores

    # Use the top folder's distance as threshold — boost folders within 2x of best
    best_distance = folder_rows[0]["distance"]
    threshold = (
        best_distance * FOLDER_BOOST_DISTANCE_THRESHOLD_MULTIPLIER if best_distance > 0 else FOLDER_BOOST_MIN_DISTANCE
    )
    boosted_folders = set()
    for row in folder_rows:
        if row["distance"] <= threshold:
            boosted_folders.add(row["folder_path"])

    if not boosted_folders:
        return scores

    # Look up the documents holding each candidate chunk (batched for safety)
    held = _batched_select(
        conn, "SELECT chunk_id, source_uri FROM chunk_occurrences WHERE chunk_id IN ({ph})", chunk_ids
    )
    in_boosted = {row["chunk_id"] for row in held if posixpath.dirname(row["source_uri"]) in boosted_folders}
    return {chunk_id: score * boost_factor if chunk_id in in_boosted else score for chunk_id, score in scores.items()}


def _fetch_chunk_contents(conn: sqlite3.Connection, chunk_ids: list[int]) -> dict[int, str]:
    """Fetch content for chunk IDs. Returns {chunk_id: content} dict."""
    rows = _batched_select(conn, "SELECT id, content FROM chunks WHERE id IN ({ph})", chunk_ids)
    return {row["id"]: row["content"] for row in rows}


def search(
    conn: sqlite3.Connection,
    query: str,
    top_k: int = DEFAULT_TOP_K,
    source_type: str | None = None,
    mode: str = "hybrid",
    keyword_prefilter: bool = False,
    chunk_strategy: str | None = None,
    space_name: str | None = None,
    rerank: bool = False,
    rerank_top_n: int = DEFAULT_RERANK_TOP_N,
    trace: SearchTrace | None = None,
    query_embedding: list[float] | None = None,
    query_embedding_identity: Mapping[str, object] | None = None,
    among: Collection[int] | None = None,
    folder_boost: bool = True,
) -> list[SearchResult]:
    """
    Hybrid search over indexed chunks.

    Stages: each leg returns at most ``max(top_k, rerank_top_n if rerank else 0) * SEARCH_OVERFETCH_MULTIPLIER``
    eligible ``(chunk_id, raw score)`` pairs, best first. A chunk is eligible for a leg when it passes the filters
    and that leg can retrieve it: it matches the FTS query, or it has a vector in the queried space. Fusion and the
    folder boost keep every candidate; the reranker scores the first ``rerank_top_n``; ``top_k`` is cut last, from the
    chunks of the ranked pool that still exist. Fewer than ``top_k`` hits come back only when fewer eligible chunks are
    retrievable, or when chunks deleted during the query exhaust the pool itself.

    Args:
        conn: Open SQLite connection to the knowledge-base DB.
        query: Natural language search query. Its words are matched as plain
            terms (OR-joined, ranked by BM25); FTS5 operators have no special
            meaning.
        top_k: Number of results to return.
        source_type: Filter by source type (pdf, markdown, code, web, note, figure).
            Filters are applied inside both retrieval legs, before fusion. A chunk
            passes when one document holding it passes every filter.
        mode: 'hybrid' (default), 'fts' (keyword only), 'vec' (semantic only).
        keyword_prefilter: Match the FTS leg on at most 5 intent keywords,
            with stopwords and filler stripped, instead of every word of the
            query. Only affects hybrid and fts modes.
        chunk_strategy: Filter by chunk strategy ('mechanical' or 'semantic').
            None (default) returns all chunks regardless of strategy.
        space_name: Search against a specific embedding space instead of the
            active one. The space's own model/dim/provider are used for query
            embedding. Folder boost is disabled for non-active spaces.
        rerank: When True, apply cross-encoder reranking to the top
            candidates before final selection.
        rerank_top_n: Number of fused candidates to feed into the reranker,
            whatever ``top_k`` is. Larger values improve recall at the cost of
            latency.
        trace: Filled with the queried space and each leg's candidates.
        query_embedding: The query's vector from the caller's own run of the
            space's embedder, searched instead of asking the server's.
        query_embedding_identity: The ADR-0015 identity of the embedder that
            made it, which must be the queried space's.
        among: When given, the only chunk ids eligible, in both legs.
        folder_boost: False leaves the folder boost out, which only the active
            space ever gets.

    Returns:
        Up to ``top_k`` SearchResult hits. Without reranking, ordered by
        descending fused score. With ``rerank=True``, reranked hits come
        first (descending cross-encoder score, ``match_type='reranked'``),
        followed by any un-reranked tail in fused-score order — the two
        score scales are not comparable, so they are never co-sorted.
        Empty when nothing matches.

    Raises:
        ValidationError: If mode, source_type, or chunk_strategy are invalid,
            top_k or rerank_top_n is not in [1, MAX_TOP_K], or the query
            embedding is not one the space's embedder returns.
        KnowledgeBaseError: If the space's embedder returned no usable vector:
            never the keyword leg's hits alone.
        EmbeddingModelMismatchError: If the query embedding's identity is not
            the space's, or the declared endpoint cannot serve the space.
        sqlite3.OperationalError: If the full-text index is unusable (for
            example ``chunks_fts`` is missing).
    """
    if mode not in VALID_MODES:
        raise ValidationError(f"mode must be one of {sorted(VALID_MODES)}, got {mode!r}")
    if top_k < 1 or top_k > MAX_TOP_K:
        raise ValidationError(f"top_k must be between 1 and {MAX_TOP_K}, got {top_k}")
    if rerank_top_n < 1 or rerank_top_n > MAX_TOP_K:
        raise ValidationError(f"rerank_top_n must be between 1 and {MAX_TOP_K}, got {rerank_top_n}")
    if source_type and source_type not in VALID_SOURCE_TYPES:
        raise ValidationError(f"source_type must be one of {sorted(VALID_SOURCE_TYPES)}, got {source_type!r}")
    if chunk_strategy and chunk_strategy not in VALID_CHUNK_STRATEGIES:
        raise ValidationError(f"chunk_strategy must be one of {sorted(VALID_CHUNK_STRATEGIES)}, got {chunk_strategy!r}")
    if query_embedding is None and query_embedding_identity is not None:
        raise ValidationError("query_embedding is missing: query_embedding_identity only describes it")
    if query_embedding is not None and mode == "fts":
        raise ValidationError("mode 'fts' searches no embedding; drop query_embedding or use another mode")

    trace = trace or SearchTrace()
    depth = max(top_k, rerank_top_n if rerank else 0) * SEARCH_OVERFETCH_MULTIPLIER

    # Only the embedding legs need a space (#573): the named one, else the active one, resolved and
    # checked before either leg runs. fts mode resolves and checks nothing.
    queried: dict | None = None
    if mode in ("hybrid", "vec"):
        queried = get_space(conn, space_name) if space_name else dict(require_active_space(conn))
        trace.space = queried
        if query_embedding is None:
            query_provider_cfg = declared_provider_config(conn, queried)
        else:
            query_embedding = supplied_query_vector(queried, query_embedding, query_embedding_identity)

    fts_results: list[tuple[int, float]] = []
    vec_results: list[tuple[int, float]] = []

    if mode in ("hybrid", "fts"):
        if keyword_prefilter:
            keywords = extract_keywords(query)
            fts_query = build_fts_query(keywords)
        else:
            fts_query = compile_fts_query(query)
        if fts_query:
            fts_results = _fts_search(conn, fts_query, depth, source_type, chunk_strategy, among)
            trace.fts = [cid for cid, _ in fts_results]

    if queried is not None:
        if query_embedding is None:
            base_dim = queried["matryoshka_base_dim"]
            query_embedding = embed_query(
                query,
                instruction=space_query_instruction(queried),
                model=queried["model"],
                expected_dim=base_dim or queried["dim"],
                _provider_cfg=query_provider_cfg,
            )
            if query_embedding is not None and base_dim:
                query_embedding = truncate_embedding(query_embedding, queried["dim"])
            if query_embedding is None:
                raise KnowledgeBaseError("the embedding service returned no usable vector for this query")
        vec_results = _vec_search(
            conn, query_embedding, depth, queried["table_name"], source_type, chunk_strategy, among
        )
        trace.vec = [cid for cid, _ in vec_results]

    # Merge
    if mode == "hybrid" and fts_results and vec_results:
        merged = _rrf_merge(fts_results, vec_results)
        match_type = "hybrid"
    elif fts_results:
        merged = [(cid, 1.0 / (RRF_K + rank + 1)) for rank, (cid, _) in enumerate(fts_results)]
        match_type = "fts"
    elif vec_results:
        merged = [(cid, 1.0 / (RRF_K + rank + 1)) for rank, (cid, _) in enumerate(vec_results)]
        match_type = "vec"
    else:
        return []

    # --- Folder boost (#126), over every fused candidate ---
    score_map = dict(merged)
    if folder_boost and queried is not None and query_embedding is not None:
        score_map = _folder_boost(conn, queried["name"], query_embedding, [cid for cid, _ in merged], score_map)

    ranked = sorted(score_map.items(), key=lambda x: x[1], reverse=True)

    # --- Cross-encoder reranking (#106) ---
    reranked_ids: set[int] = set()
    if rerank:
        try:
            from .reranker import rerank as rerank_fn

            rerank_cids = [cid for cid, _ in ranked[:rerank_top_n]]
            if rerank_cids:
                contents = _fetch_chunk_contents(conn, rerank_cids)
                fetchable_cids = [cid for cid in rerank_cids if cid in contents]

                if fetchable_cids:
                    texts = [contents[cid] for cid in fetchable_cids]
                    rerank_scores = rerank_fn(query, texts)
                    # Replace RRF scores with reranker scores
                    for cid, rs in zip(fetchable_cids, rerank_scores, strict=True):
                        score_map[cid] = rs
                        reranked_ids.add(cid)

                # Re-sort in two tiers: reranked items first (cross-encoder
                # order), then the un-reranked tail (RRF order). Cross-encoder
                # scores ([0, 1]) and RRF scores (~1/(RRF_K + rank)) are not
                # comparable, so a flat sort would let tail items the reranker
                # never saw outrank items it explicitly scored (#387).
                ranked = sorted(score_map.items(), key=lambda x: (x[0] in reranked_ids, x[1]), reverse=True)
        except (ImportError, RuntimeError, ValueError, OSError):
            # Graceful degradation: if reranker fails (missing deps,
            # bad model path, inference error), fall back to RRF ordering.
            # A wrong-length score list raises mid-mutation (zip strict=True),
            # so drop any partially-recorded ids — otherwise results would be
            # stamped match_type="reranked" while carrying RRF scores/order.
            reranked_ids.clear()
            logger.warning("Reranker failed, falling back to RRF ordering", exc_info=True)

    # No filter here: the legs returned only eligible chunks, and a leg that lost its predicate shows up as a
    # wrong-type hit, cited by its first document, instead of a silent under-fill (how #423 hid). A chunk a concurrent
    # re-ingest deleted since the legs ran is gone from this fetch; the next ranked candidate takes its place.
    condition, params = _eligibility(source_type, chunk_strategy)
    passing_first = f"({condition}) DESC, " if condition else ""
    results: list[SearchResult] = []
    taken = 0
    while len(results) < top_k and taken < len(ranked):
        batch = ranked[taken : taken + top_k - len(results)]
        taken += len(batch)
        rows = _batched_select(
            conn,
            "SELECT id, content, source_type, source_uri, chunk_index FROM passages"  # noqa: S608  # fixed column names
            f" WHERE id IN ({{ph}}) ORDER BY {passing_first}occurrence_id",
            [cid for cid, _ in batch],
            params,
        )
        holders: dict[int, list[sqlite3.Row]] = {}
        for row in rows:
            holders.setdefault(row["id"], []).append(row)
        for cid, score in batch:
            if cid not in holders:
                continue
            cited, *others = holders[cid]
            results.append(
                SearchResult(
                    chunk_id=cid,
                    content=cited["content"],
                    source_type=cited["source_type"],
                    source_uri=cited["source_uri"],
                    chunk_index=cited["chunk_index"],
                    score=score,
                    match_type="reranked" if cid in reranked_ids else match_type,
                    also_in=[row["source_uri"] for row in others],
                )
            )

    return results
