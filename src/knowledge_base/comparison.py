"""A/B comparison of embedding spaces.

Both spaces rank the same chunks, those both hold a vector for, and neither gets the folder boost, so that only their
embeddings can tell them apart (#679).
"""

from __future__ import annotations

import sqlite3
from statistics import mean, stdev

from .embed_swap import get_space
from .search import search


def _spearman_rho(ranks_a: list[int], ranks_b: list[int]) -> float:
    """Compute Spearman's rank correlation coefficient."""
    n = len(ranks_a)
    if n < 2:
        return 0.0
    d_squared = sum((a - b) ** 2 for a, b in zip(ranks_a, ranks_b, strict=True))
    return 1 - (6 * d_squared) / (n * (n**2 - 1))


def _coverage(conn: sqlite3.Connection, space_a: str, space_b: str) -> tuple[set[int], dict]:
    """The chunks both spaces hold a vector for, and the result's ``coverage`` and ``warnings``."""
    stored = {row[0] for row in conn.execute("SELECT id FROM chunks")}
    tables = (get_space(conn, name)["table_name"] for name in (space_a, space_b))
    # Every vec writer stores rowid = chunk_id, and reading rowids alone skips the vectors.
    missing_a, missing_b = (stored - {row[0] for row in conn.execute(f"SELECT rowid FROM [{t}]")} for t in tables)  # noqa: S608  # trusted internal identifier
    compared = stored - missing_a - missing_b
    warnings = []
    if missing_a != missing_b:
        warnings.append(
            f"The spaces hold different chunks: of {len(stored)}, {space_a!r} has no vector for {len(missing_a)} and"
            f" {space_b!r} for {len(missing_b)}. Only the {len(compared)} chunks both hold are compared."
        )
    return compared, {
        "coverage": {
            "chunks": len(stored),
            "compared": len(compared),
            "missing_a": len(missing_a),
            "missing_b": len(missing_b),
        },
        "warnings": warnings,
    }


def compare_spaces(
    conn: sqlite3.Connection,
    query: str,
    space_a: str,
    space_b: str,
    top_k: int = 10,
    mode: str = "vec",
) -> dict:
    """Compare search results for the same query across two embedding spaces."""
    compared, coverage = _coverage(conn, space_a, space_b)
    result = _compare(conn, query, space_a, space_b, top_k, mode, compared)
    return {**result, "uninformative": result["metrics"]["overlap_at_k"] is None, **coverage}


def _compare(
    conn: sqlite3.Connection, query: str, space_a: str, space_b: str, top_k: int, mode: str, compared: set[int]
) -> dict:
    """One query's results over the *compared* chunks; overlap and Jaccard are None when they say nothing."""
    info_a = get_space(conn, space_a)
    info_b = get_space(conn, space_b)

    results_a, results_b = (
        search(conn, query, top_k=top_k, mode=mode, space_name=name, among=compared, folder_boost=False)
        for name in (space_a, space_b)
    )

    ids_a = [r.chunk_id for r in results_a]
    ids_b = [r.chunk_id for r in results_b]
    set_a = set(ids_a)
    set_b = set(ids_b)
    common = set_a & set_b
    union = set_a | set_b

    # fts mode reads no embedding, so its two arms are one search
    informative = bool(union) and mode != "fts"

    # Overlap@K — denominator avoids understating on small result sets
    denom = min(top_k, len(results_a), len(results_b))
    overlap_at_k = len(common) / denom if denom else 0.0

    # Jaccard
    jaccard = len(common) / len(union) if union else 0.0

    # Rank correlation (Spearman's rho on common results)
    # Re-rank common results to consecutive 0..N-1 within each space
    # to satisfy Spearman's formula requirement for permutation ranks.
    rank_correlation = None
    if informative and len(common) >= 5:
        rank_map_a = {cid: rank for rank, cid in enumerate(ids_a)}
        rank_map_b = {cid: rank for rank, cid in enumerate(ids_b)}
        # Sort common IDs by their rank in space A, assign consecutive ranks
        common_by_a = sorted(common, key=lambda cid: rank_map_a[cid])
        common_by_b = sorted(common, key=lambda cid: rank_map_b[cid])
        # Map each common ID to its consecutive rank in each ordering
        rerank_a = {cid: i for i, cid in enumerate(common_by_a)}
        rerank_b = {cid: i for i, cid in enumerate(common_by_b)}
        ranks_a = [rerank_a[cid] for cid in common_by_a]
        ranks_b = [rerank_b[cid] for cid in common_by_a]
        rank_correlation = round(_spearman_rho(ranks_a, ranks_b), 4)

    return {
        "query": query,
        "space_a": {
            "name": space_a,
            "model": info_a["model"],
            "dim": info_a["dim"],
            "result_count": len(results_a),
            "results": [
                {
                    "chunk_id": r.chunk_id,
                    "content": r.content[:200],
                    "score": round(r.score, 6),
                }
                for r in results_a
            ],
        },
        "space_b": {
            "name": space_b,
            "model": info_b["model"],
            "dim": info_b["dim"],
            "result_count": len(results_b),
            "results": [
                {
                    "chunk_id": r.chunk_id,
                    "content": r.content[:200],
                    "score": round(r.score, 6),
                }
                for r in results_b
            ],
        },
        "metrics": {
            "overlap_count": len(common),
            "overlap_at_k": round(overlap_at_k, 4) if informative else None,
            "jaccard": round(jaccard, 4) if informative else None,
            "rank_correlation": rank_correlation,
        },
    }


def batch_compare_spaces(
    conn: sqlite3.Connection,
    space_a: str,
    space_b: str,
    queries: list[str],
    top_k: int = 10,
    mode: str = "vec",
) -> dict:
    """Run multiple queries against two spaces, return aggregated metrics."""
    compared, coverage = _coverage(conn, space_a, space_b)
    metrics = [_compare(conn, query, space_a, space_b, top_k, mode, compared)["metrics"] for query in queries]
    overlaps, jaccards, correlations = (
        [m[name] for m in metrics if m[name] is not None] for name in ("overlap_at_k", "jaccard", "rank_correlation")
    )

    def _stats(values: list[float]) -> dict:
        if not values:
            return {"mean": None, "std": None, "min": None, "max": None}
        return {
            "mean": round(mean(values), 4),
            "std": round(stdev(values), 4) if len(values) > 1 else 0.0,
            "min": round(min(values), 4),
            "max": round(max(values), 4),
        }

    return {
        "space_a": space_a,
        "space_b": space_b,
        "queries_analyzed": len(queries),
        "overlap_at_k": _stats(overlaps),
        "jaccard": _stats(jaccards),
        "rank_correlation": {
            **_stats(correlations),
            "valid_count": len(correlations),
        },
        "uninformative": not overlaps,
        **coverage,
    }
