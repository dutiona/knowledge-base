"""Embeddings route: embed spaces lifecycle + comparison tools."""

from __future__ import annotations

import json

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from .._conn import _get_conn
from . import tool
from ..comparison import batch_compare_spaces, compare_spaces
from ..db import get_active_space
from ..exceptions import KnowledgeBaseError, NotFoundError
from ..embed_swap import (
    backfill_space,
    cleanup_space,
    create_space,
    deprecate_space,
    get_embed_config,
    list_spaces,
    promote_space,
)

mcp = FastMCP("embeddings-routes")


@tool(mcp)
def embed_config() -> str:
    """Get current embedding provider configuration (provider, model, dimension)."""
    conn = _get_conn()
    config = get_embed_config(conn)
    config.pop("api_key", None)  # never expose the key (or env: spec) over the tool surface
    active = get_active_space(conn)
    if active:
        config["active_space"] = active["name"]
        config["element_type"] = active.get("element_type", "float32")
        if active.get("matryoshka_base_dim"):
            config["matryoshka_base_dim"] = active["matryoshka_base_dim"]
    return json.dumps(config)


@tool(mcp)
def list_embed_spaces_tool() -> str:
    """List all embedding spaces with status, progress, and chunk strategy."""
    conn = _get_conn()
    return json.dumps(list_spaces(conn))


@tool(mcp)
def create_embed_space_tool(
    name: str,
    model: str,
    dim: int,
    chunk_strategy: str = "mechanical",
    matryoshka_base_dim: int | None = None,
    query_instruction: str | None = None,
) -> str:
    """Create a new embedding space in 'populating' status, filled by the declared endpoint.

    The provider and the served artifact are the declaration's. A space of another model is
    accepted only when the declared endpoint serves the model a request names (Ollama, or
    OpenAI at its canonical origin); otherwise only the declared model can be used.

    Args:
        name: Unique space name (alphanumeric + underscores only).
        model: Embedding model name (e.g. 'qwen3-embedding').
        dim: Embedding dimension (e.g. 768, 1024). For Matryoshka models,
            this is the truncated storage dimension.
        chunk_strategy: Which chunks to embed ('mechanical' or 'semantic').
        matryoshka_base_dim: Native embedding dimension of the model when using
            Matryoshka truncation. The provider embeds at this dimension, then
            the system truncates to ``dim`` and L2 re-normalizes before storage.
            Must be greater than ``dim``. Only useful with MRL-capable models
            (e.g. Qwen3-Embedding, nomic-embed-text-v2-moe).
        query_instruction: Text put before every query into this space. Omitted: the
            model's default (KB's ADR-0015 instruction for Qwen3-Embedding, none
            otherwise); ``""``: none.
    """
    conn = _get_conn()
    try:
        result = create_space(conn, name, model, dim, chunk_strategy, matryoshka_base_dim, query_instruction)
        return json.dumps(result)
    except ValueError as e:
        raise ToolError(str(e)) from e


@tool(mcp)
def backfill_embed_space_tool(name: str, batch_size: int = 32) -> str:
    """Backfill an embedding space with chunk embeddings. Resumable.

    Args:
        name: Name of the space to backfill (must be in 'populating' status).
        batch_size: Chunks read and embedded per step (default 32); each embedding request carries
            KNOWLEDGE_BASE_EMBED_BATCH_SIZE of them.
    """
    conn = _get_conn()
    try:
        result = backfill_space(conn, name, batch_size)
        return json.dumps(result)
    except ValueError as e:
        raise ToolError(str(e)) from e


@tool(mcp)
def promote_embed_space_tool(name: str) -> str:
    """Promote an embedding space to active. Deprecates the current active space.

    Also updates config (embed_model, embed_dim, embed_provider)
    and invalidates all 'similar' relationships. Only a space of the declared
    identity that holds every chunk, whatever its strategy, can be promoted.

    Args:
        name: Name of the space to promote.
    """
    conn = _get_conn()
    try:
        result = promote_space(conn, name)
        result["note"] = (
            "All 'similar' relationships removed (embedding space changed). "
            "scan_relationships() recomputes them where the similarity scan is on; it is off by default."
        )
        return json.dumps(result)
    except ValueError as e:
        raise ToolError(str(e)) from e


@tool(mcp)
def deprecate_embed_space_tool(name: str) -> str:
    """Mark an embedding space as deprecated.

    Args:
        name: Name of the space to deprecate (cannot be the active space).
    """
    conn = _get_conn()
    try:
        result = deprecate_space(conn, name)
        return json.dumps(result)
    except ValueError as e:
        raise ToolError(str(e)) from e


@tool(mcp)
def cleanup_embed_space_tool(name: str) -> str:
    """Drop a deprecated space's vec table and remove its registry entry.

    Args:
        name: Name of the deprecated space to clean up.
    """
    conn = _get_conn()
    try:
        result = cleanup_space(conn, name)
        return json.dumps(result)
    except ValueError as e:
        raise ToolError(str(e)) from e


@tool(mcp)
def compare_spaces_tool(
    query: str,
    space_a: str,
    space_b: str,
    top_k: int = 10,
    mode: str = "vec",
) -> str:
    """Compare search results for a query across two embedding spaces.

    Both spaces rank the chunks they both hold. Returns side-by-side results with overlap metrics, rank correlation and
    coverage (chunks each space has no vector for). ``uninformative`` is true, and the metrics null, when nothing was
    compared.

    Args:
        query: Search query to compare.
        space_a: Name of the first embedding space.
        space_b: Name of the second embedding space.
        top_k: Number of results per space (default 10).
        mode: Search mode - 'vec' (default for comparison), 'hybrid', or 'fts'
            (reads no embedding, so always uninformative).
    """
    conn = _get_conn()
    try:
        result = compare_spaces(conn, query, space_a, space_b, top_k, mode)
        return json.dumps(result)
    except ValueError as e:
        raise ToolError(str(e)) from e


@tool(mcp)
def batch_compare_spaces_tool(
    space_a: str,
    space_b: str,
    queries: list[str],
    top_k: int = 10,
    mode: str = "vec",
) -> str:
    """Batch-compare two embedding spaces with multiple queries.

    Both spaces rank the chunks they both hold. Returns aggregated overlap, Jaccard and rank correlation metrics, and
    coverage. ``uninformative`` is true when nothing was compared.

    Args:
        space_a: Name of the first embedding space.
        space_b: Name of the second embedding space.
        queries: List of search queries to compare.
        top_k: Number of results per space per query (default 10).
        mode: Search mode (default 'vec').
    """
    conn = _get_conn()
    try:
        result = batch_compare_spaces(conn, space_a, space_b, queries, top_k, mode)
        return json.dumps(result)
    except ValueError as e:
        raise ToolError(str(e)) from e


@tool(mcp)
def benchmark_spaces_tool(
    baseline_space: str | None = None,
    sample_queries: int = 50,
    top_k: int = 10,
) -> str:
    """Benchmark all non-deprecated spaces against a baseline.

    Samples random chunk content as queries, runs batch_compare_spaces
    for each non-baseline space, and reports aggregated quality metrics
    plus storage estimates.

    Args:
        baseline_space: Name of the baseline space. Defaults to the active space.
        sample_queries: Number of random chunk texts to use as queries (default 50).
        top_k: Number of results per space per query (default 10).
    """
    conn = _get_conn()

    spaces = list_spaces(conn)
    if not spaces:
        raise NotFoundError("No embedding spaces found")

    # Resolve baseline
    baseline_name: str
    if baseline_space is not None:
        baseline_name = baseline_space
    else:
        active = get_active_space(conn)
        if active is None:
            raise NotFoundError("No active space and no baseline specified")
        baseline_name = active["name"]

    baseline = next((s for s in spaces if s["name"] == baseline_name), None)
    if baseline is None:
        raise NotFoundError(f"Baseline space {baseline_name!r} not found")

    # Sample queries from chunks
    rows = conn.execute(
        "SELECT content FROM chunks ORDER BY RANDOM() LIMIT ?",
        (sample_queries,),
    ).fetchall()
    queries = [r["content"] for r in rows]
    if not queries:
        raise NotFoundError("No chunks in database to sample queries from")

    # Compare each non-deprecated, non-baseline space
    results = []
    for space in spaces:
        if space["name"] == baseline_name:
            continue
        if space["status"] == "deprecated":
            continue

        try:
            comparison = batch_compare_spaces(conn, baseline_name, space["name"], queries, top_k, mode="vec")
        except (KnowledgeBaseError, ValueError, RuntimeError, ImportError, OSError) as e:
            results.append({"space": space["name"], "error": str(e)})
            continue

        # Storage estimate: every space stores float32 vectors, so the ratio is the dim ratio.
        storage_ratio = space["dim"] / baseline["dim"] if baseline["dim"] else 1.0

        results.append(
            {
                "space": space["name"],
                "element_type": space.get("element_type", "float32"),
                "dim": space["dim"],
                "status": space["status"],
                "chunk_count": space.get("chunk_count", 0),
                "storage_ratio_vs_baseline": round(storage_ratio, 4),
                "metrics": {
                    "overlap_at_k": comparison["overlap_at_k"],
                    "jaccard": comparison["jaccard"],
                    "rank_correlation": comparison["rank_correlation"],
                },
                "uninformative": comparison["uninformative"],
                "coverage": comparison["coverage"],
                "warnings": comparison["warnings"],
            }
        )

    return json.dumps(
        {
            "baseline": baseline_name,
            "baseline_element_type": baseline.get("element_type", "float32"),
            "queries_sampled": len(queries),
            "top_k": top_k,
            "comparisons": results,
        }
    )
