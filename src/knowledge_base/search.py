"""Hybrid search: FTS5 BM25 + sqlite-vec cosine similarity, merged via RRF."""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field

from .common_words import telling
from .db import (
    _batched_select,
    require_active_space,
    space_query_instruction,
)
from .embed_swap import declared_provider_config, get_space, supplied_query_vector
from .embeddings import embed_query, truncate_embedding
from .exceptions import KnowledgeBaseError, NotFoundError, ValidationError
from .keywords import build_fts_query, extract_keywords, query_words
from .search_names import spell
from .utils import DeadlineExceeded, deadline_left
from .utils import serialize_f32 as _serialize_f32

logger = logging.getLogger(__name__)


@dataclass
class SearchResult:
    """A single hybrid-search hit: a chunk plus its fusion/rerank score and provenance.

    ``source_uri``, ``source_type`` and ``chunk_index`` are those of the first document holding the chunk that passes
    the filters; ``also_in`` names the others that hold it. ``revision`` counts for the cited document only, and
    ``ingested_at`` is when its row was stored. ``observed_at``, the last time an ingest found the document's current
    text, is None when the cited passage is not part of it. Times are in UTC. ``pages`` are those of a PDF that the
    passage comes from, from 1, or None when they are not known closely (``_shown_pages``). ``paper`` holds what is
    known of the title, the authors' line and the year of the paper registered for the cited document.
    """

    chunk_id: int
    content: str
    source_type: str
    source_uri: str
    chunk_index: int
    score: float
    match_type: str  # 'fts', 'vec', 'hybrid', 'reranked'
    revision: int
    ingested_at: str
    observed_at: str | None
    also_in: list[str] = field(default_factory=list)
    pages: list[int] | None = None
    paper: dict = field(default_factory=dict)

    @property
    def superseded(self) -> bool:
        return self.observed_at is None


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

#: A passage that names more pages is shown with none.
_SHOWN_PAGES = 2


def _shown_pages(metadata: str) -> list[int] | None:
    """The pages that a passage's *metadata* names, or None unless they are its own for sure: none beats a wrong one.

    A single page is. Several are with the mark of an ingest since #837: before #824 they were those of the section.
    """
    held = json.loads(metadata)
    pages = held.get("pages")
    known = isinstance(pages, list) and (len(pages) == 1 or (len(pages) <= _SHOWN_PAGES and "own_pages" in held))
    return pages if known and all(type(page) is int and page > 0 for page in pages) else None


def _authors_line(authors: str | None) -> str | None:
    """A paper's stored *authors* as a citation names them, or None when the record does not name each one."""
    try:
        names = json.loads(authors or "[]")
    except ValueError:
        return None
    if not (isinstance(names, list) and names and all(isinstance(name, str) and name.strip() for name in names)):
        return None
    return " and ".join(names) if len(names) < 3 else f"{names[0]} et al."


def _name_papers(conn: sqlite3.Connection, results: list[SearchResult]) -> None:
    """Fill in the ``paper`` of each result whose cited document is a registered paper's file."""
    rows = _batched_select(
        conn,
        "SELECT f.path, p.title, p.authors, p.year FROM paper_paths f JOIN papers p ON p.id = f.paper_id"
        " WHERE f.path IN ({ph})",
        list({result.source_uri for result in results}),
    )
    known = {
        row["path"]: {
            "title": row["title"] if row["title"].strip() else None,
            "authors": _authors_line(row["authors"]),
            "year": row["year"] if isinstance(row["year"], int) else None,
        }
        for row in rows
    }
    for result in results:
        result.paper = {name: value for name, value in known.get(result.source_uri, {}).items() if value is not None}


# Default parameters for Reciprocal Rank Fusion merge
RRF_K = 60

# Each leg fetches this multiple of the deeper of top_k and the rerank pool: headroom to refill what a filter or a
# concurrent deletion takes away. MAX_TOP_K times it must stay within sqlite-vec's 4096-row KNN limit.
SEARCH_OVERFETCH_MULTIPLIER = 3

# Without the reranker, the fusion ranks the first FUSION_HEAD passages of each leg, or top_k when that is more (#810):
# the first results are then the same for every request of up to FUSION_HEAD results. 30 is what a default request of
# 10 fetched before, so a default search did not change.
FUSION_HEAD = 30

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


#: That a row of ``chunk_occurrences`` is in its document's current revision. EXISTS, not (source_uri, revision) IN
#: (SELECT ...): 12 ms more a search against 1 s on 35,391 rows.
_IN_HEAD = (
    "EXISTS (SELECT 1 FROM documents d"
    " WHERE d.source_uri = chunk_occurrences.source_uri AND d.head = chunk_occurrences.revision)"
)


def _holders(
    source_type: str | None, chunk_strategy: str | None, among: Collection[int] | None, include_superseded: bool
) -> tuple[str, str, list[str]]:
    """The table whose ``chunk_id`` names every eligible chunk, the condition on it, and the condition's parameters.

    Without a filter it is the table that the store keeps of the current ones (#900). The condition is ``""`` when every
    chunk is eligible.
    """
    condition, params = _eligibility(source_type, chunk_strategy, among)
    if not condition and not include_superseded:
        return "current_chunks", "true", params
    return "chunk_occurrences", " AND ".join(filter(None, (condition, "" if include_superseded else _IN_HEAD))), params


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
    """End the block, and a statement in it, once the enclosing deadline passes; outside one, nothing changes (#675)."""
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
    except DeadlineExceeded as e:
        raise KeywordSearchExpired from e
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
    include_superseded: bool = False,
) -> list[tuple[int, float]]:
    """BM25 full-text search. Returns (chunk_id, bm25_score) pairs.

    Only chunks passing *source_type*, *chunk_strategy* and *among* in a document's current revision, or in any with
    *include_superseded*, are returned. Raises ``KeywordSearchExpired`` at the enclosing deadline.
    """
    table, condition, params = _holders(source_type, chunk_strategy, among, include_superseded)
    # EXISTS, not rowid IN (SELECT ...): 8 ms against 5.9 s on a corpus of 35,066 chunks.
    eligible = (
        f" AND EXISTS (SELECT 1 FROM {table} WHERE chunk_id = chunks_fts.rowid AND {condition})"  # noqa: S608  # fixed names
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
    include_superseded: bool = False,
) -> list[tuple[int, float]]:
    """Vector similarity search in *table_name*. Returns (chunk_id, distance) pairs.

    Only chunks passing *source_type*, *chunk_strategy* and *among* in a document's current revision, or in any with
    *include_superseded*, are returned.
    """
    table, condition, params = _holders(source_type, chunk_strategy, among, include_superseded)
    # sqlite-vec applies a rowid IN during the KNN, so LIMIT counts eligible rows; a JOIN would filter after the
    # LIMIT. Every vec writer stores rowid = chunk_id, and the subquery binds no id list (no variable limit).
    eligible = f" AND rowid IN (SELECT chunk_id FROM {table} WHERE {condition})" if condition else ""  # noqa: S608  # fixed names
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


def _fuse(
    fts_results: list[tuple[int, float]], vec_results: list[tuple[int, float]], head: int
) -> list[tuple[int, float]]:
    """The fusion of the first *head* passages of each leg, then, as refill, the fusion of what the legs hold beyond.

    A larger request fetches deeper, and a passage that both legs rank in the middle outscores one that a single leg
    ranks first: fused over the whole fetch, the first results changed with the number asked for (#810). A refill
    passage's score is capped at the head's lowest, so scores still go down the list.
    """
    first = _rrf_merge(fts_results[:head], vec_results[:head])
    held = {chunk_id for chunk_id, _ in first}
    floor = first[-1][1] if first else 0.0
    rest = [(cid, min(score, floor)) for cid, score in _rrf_merge(fts_results, vec_results) if cid not in held]
    return first + rest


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
    include_superseded: bool = False,
) -> list[SearchResult]:
    """
    Hybrid search over indexed chunks.

    Stages: each leg is asked for its best ``max(top_k, rerank_top_n if rerank else 0) * SEARCH_OVERFETCH_MULTIPLIER``
    eligible ``(chunk_id, raw score)`` pairs, or for ``FUSION_HEAD`` when that is more and the search is hybrid without
    the reranker; it returns fewer when fewer chunks are eligible.
    A chunk is eligible for a leg when it passes the filters and that leg can retrieve it: it matches the FTS query,
    or it has a vector in the queried space. Fusion keeps every candidate. Without the reranker it ranks the first
    ``max(top_k, FUSION_HEAD)`` of each leg, and what the legs hold beyond comes after, so the first results are the
    same for every request of up to ``FUSION_HEAD`` results. With it, the fusion is over the whole fetch and the
    reranker scores the first ``rerank_top_n``. ``top_k`` is cut last, from the chunks of the ranked pool
    that still exist. Fewer than ``top_k`` hits come back only when fewer eligible chunks are retrievable, or when
    chunks deleted during the query exhaust the pool itself.

    Args:
        conn: Open SQLite connection to the knowledge-base DB.
        query: Natural language search query. Its words are matched as plain
            terms (OR-joined, ranked by BM25); FTS5 operators have no special
            meaning. A word that half or more of the stored texts hold is left
            out, unless no other word of the query is in any text.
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
            embedding.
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
        include_superseded: Also return the passages that only an earlier
            revision of a document holds. By default a document is searched as
            it was last ingested.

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
    if mode == "hybrid" and not rerank:
        depth = max(depth, FUSION_HEAD)  # a request of fewer than 10 results still fuses the same head (#810)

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
        asked = spell(conn, query)
        if keyword_prefilter:
            words = extract_keywords(asked)
        else:
            with _until_deadline(conn):
                words = telling(conn, query_words(asked))
        fts_query = build_fts_query(words)
        if fts_query:
            fts_results = _fts_search(conn, fts_query, depth, source_type, chunk_strategy, among, include_superseded)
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
            conn, query_embedding, depth, queried["table_name"], source_type, chunk_strategy, among, include_superseded
        )
        trace.vec = [cid for cid, _ in vec_results]

    # Merge
    if mode == "hybrid" and fts_results and vec_results:
        if rerank:  # as before #810: the reranker's candidates are the fusion of the whole fetch
            merged = _rrf_merge(fts_results, vec_results)
        else:
            merged = _fuse(fts_results, vec_results, max(top_k, FUSION_HEAD))
        match_type = "hybrid"
    elif fts_results:
        merged = [(cid, 1.0 / (RRF_K + rank + 1)) for rank, (cid, _) in enumerate(fts_results)]
        match_type = "fts"
    elif vec_results:
        merged = [(cid, 1.0 / (RRF_K + rank + 1)) for rank, (cid, _) in enumerate(vec_results)]
        match_type = "vec"
    else:
        return []

    score_map = dict(merged)
    ranked = merged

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
    # With history: a passage that a current revision holds is cited as without it. One that none holds is cited by the
    # first document that held it, at the last of its revisions that did.
    source, first = "passages", "occurrence_id"
    if include_superseded:
        source = "all_passages"
        first = (
            "is_head DESC, iif(is_head, occurrence_id, MIN(occurrence_id) OVER (PARTITION BY id, source_uri)),"
            " revision DESC"
        )
    results: list[SearchResult] = []
    taken = 0
    while len(results) < top_k and taken < len(ranked):
        batch = ranked[taken : taken + top_k - len(results)]
        taken += len(batch)
        rows = _batched_select(
            conn,
            "SELECT id, content, source_type, source_uri, chunk_index, metadata, revision, ingested_at,"  # noqa: S608  # fixed column names
            f" iif(is_head, observed_at, NULL) AS observed_at FROM {source}"
            f" WHERE id IN ({{ph}}) ORDER BY {passing_first}{first}",
            [cid for cid, _ in batch],
            params,
        )
        holders: dict[int, list[sqlite3.Row]] = {}
        for row in rows:
            holders.setdefault(row["id"], []).append(row)
        for cid, score in batch:
            if cid not in holders:
                continue
            cited = holders[cid][0]
            others = dict.fromkeys(row["source_uri"] for row in holders[cid])  # each once, in order
            del others[cited["source_uri"]]
            results.append(
                SearchResult(
                    chunk_id=cid,
                    content=cited["content"],
                    source_type=cited["source_type"],
                    source_uri=cited["source_uri"],
                    chunk_index=cited["chunk_index"],
                    score=score,
                    match_type="reranked" if cid in reranked_ids else match_type,
                    revision=cited["revision"],
                    ingested_at=cited["ingested_at"],
                    observed_at=cited["observed_at"],
                    also_in=list(others),
                    pages=_shown_pages(cited["metadata"]) if cited["source_type"] == "pdf" else None,
                )
            )

    _name_papers(conn, results)
    return results


#: The most passages that ``read_on`` gives on each side.
MAX_READ_ON = 5


def read_on(conn: sqlite3.Connection, chunk_id: int, document: str, before: int = 1, after: int = 1) -> dict:
    """The passages around *chunk_id* in the current text of *document*, a stored name that is never resolved.

    One passage can stand in several documents, so the name says in which to read. ``before`` and ``after`` are in the
    document's order, without the passage itself; ``more_before`` and ``more_after`` count what is left on each side.
    Figures are no part of the text. One statement, so that a concurrent ingest cannot mix two revisions.
    """
    if not (0 <= before <= MAX_READ_ON and 0 <= after <= MAX_READ_ON):
        raise ValidationError(f"before and after must be between 0 and {MAX_READ_ON}")
    rows = conn.execute(
        "WITH text AS (SELECT id, content, source_type, chunk_index, metadata, revision,"
        "  row_number() OVER (ORDER BY chunk_index, occurrence_id) AS place, count(*) OVER () AS passages"
        "  FROM passages WHERE source_uri = :document AND source_type <> 'figure'),"
        " here AS (SELECT place FROM text WHERE id = :chunk)"
        " SELECT text.*, text.place - here.place AS away FROM text, here"
        " WHERE text.place BETWEEN here.place - :before AND here.place + :after ORDER BY text.place",
        {"document": document, "chunk": chunk_id, "before": before, "after": after},
    ).fetchall()
    if not rows:
        raise NotFoundError(
            "the current text of this document has no such passage. Give a search result's chunk_id and source_uri as "
            "they are; a superseded passage and a figure cannot be read on from"
        )

    def shown(row: sqlite3.Row) -> dict:
        passage = {"chunk_id": row["id"], "chunk_index": row["chunk_index"], "content": row["content"]}
        pages = _shown_pages(row["metadata"]) if row["source_type"] == "pdf" else None
        return passage | ({"pages": pages} if pages else {})

    return {
        "document": document,
        "revision": rows[0]["revision"],
        "before": [shown(row) for row in rows if row["away"] < 0],
        "after": [shown(row) for row in rows if row["away"] > 0],
        "more_before": rows[0]["place"] - 1,
        "more_after": rows[-1]["passages"] - rows[-1]["place"],
    }
