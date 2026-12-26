"""Embedding space lifecycle: create, backfill, promote, deprecate, cleanup.

Manages multiple embedding spaces (each with its own sqlite-vec table)
for zero-downtime model migration, A/B comparison, and rollback.
"""

from __future__ import annotations

import logging
import math
import re
import sqlite3
import time
from collections.abc import Callable, Mapping
from typing import Any


from .db import (
    SPACE_NAME_RE,
    _batched_select,
    _serialize_f32,
    get_active_space,
    space_table_name,
)
from .embeddings import Cuts, ProviderConfig, embed_with_cuts, get_provider, truncate_embedding
from .exceptions import EmbeddingModelMismatchError, KnowledgeBaseError, ValidationError
from .settings import (
    IDENTITY_FIELDS,
    declared_identity,
    identity_mismatch,
    load_embed_settings,
    require_identity,
    serving_identity,
)
from .utils import loopback_opt_in

logger = logging.getLogger(__name__)


def get_embed_config(conn: sqlite3.Connection) -> dict:
    """Get current embedding provider configuration from the config table.

    Reads the full ``(provider, model, dim, base_url, api_key, allow_loopback)`` tuple.
    ``api_key`` is the **raw** spec (inline or ``env:VARNAME``) — resolved only at call
    time, never returned by tools. The rows record the ``KNOWLEDGE_BASE_EMBED_*``
    declaration: seeded on a blank database (``db._seed_default_config``) and bound to it at
    every start (#569); the key spec names the declared variable (``env:`` or, #660, ``file:``).
    """
    model = conn.execute("SELECT value FROM config WHERE key = 'embed_model'").fetchone()
    dim = conn.execute("SELECT value FROM config WHERE key = 'embed_dim'").fetchone()
    provider_row = conn.execute("SELECT value FROM config WHERE key = 'embed_provider'").fetchone()
    base_url_row = conn.execute("SELECT value FROM config WHERE key = 'embed_base_url'").fetchone()
    api_key_row = conn.execute("SELECT value FROM config WHERE key = 'embed_api_key'").fetchone()

    base_url = base_url_row["value"] if base_url_row else None
    api_key = api_key_row["value"] if api_key_row else None
    allow_loopback = loopback_opt_in(conn)

    provider = provider_row["value"]

    return {
        "model": model["value"],
        "dim": int(dim["value"]),
        "provider": provider,
        "base_url": base_url,
        "api_key": api_key,
        "allow_loopback": allow_loopback,
    }


_REMEDY_ACTIVE = "re-embed under the declaration with `knowledge-base-ingest re-embed` (unit stopped)"
_REMEDY_SPACE = "the declared endpoint cannot produce this space's vectors; use it under a declaration that serves it"


def declared_provider_config(conn: sqlite3.Connection, space: Mapping[str, object]) -> ProviderConfig:
    """The provider for embedding into or querying *space*, after checking it can serve it (ADR-0015 §3, #573).

    Every embedding call takes its provider here, so nothing embeds without the check. The active
    space is the store's identity and must equal the whole declaration; any other space must equal
    what the declared endpoint produces for it (``settings.serving_identity``). The URL and key
    source are this process's own declaration, never the ``config`` rows, so another process
    rewriting those rows (a ``rebind`` run while the server is up) cannot redirect it (#569).
    """
    declared = load_embed_settings()
    active = space["status"] == "active"
    require_identity(
        space,
        declared_identity(declared) if active else serving_identity(declared, space),
        subject=f"the {'active ' if active else ''}space {space['name']!r}",
        remedy=_REMEDY_ACTIVE if active else _REMEDY_SPACE,
    )
    return ProviderConfig(
        family=declared.provider,
        base_url=declared.base_url,
        api_key=declared.api_key_source,
        fallbacks=declared.fallbacks,
        allow_loopback=loopback_opt_in(conn),
        # The space's own limit: require_identity just checked it equals the declaration's (#604).
        max_input_tokens=declared.max_input_tokens,
        batch_size=declared.batch_size,
    )


def supplied_query_vector(
    space: Mapping[str, Any], vector: list[float], identity: Mapping[str, object] | None
) -> list[float]:
    """A caller's own query embedding, ready to search *space* with, or a refusal (ADR-0015 §3, #676).

    The declared *identity* must equal the space's; an omitted field equals only a recorded null. It is declared, not
    proven: its length and, in an l2 space, its unit norm are all that *vector* itself can contradict. *vector* is the
    embedder's own output, so a Matryoshka space takes it whole and cuts it here, as it does the server's.
    """
    identity = identity or {}
    if not identity.keys() <= set(IDENTITY_FIELDS):  # a misspelled field would otherwise pass as an omitted one
        raise ValidationError(f"query_embedding_identity takes only {', '.join(IDENTITY_FIELDS)}")
    if fields := identity_mismatch({field: identity.get(field) for field in IDENTITY_FIELDS}, space):
        clauses = ", ".join(f"{field} (the space records {space[field]!r})" for field in fields)
        raise EmbeddingModelMismatchError(
            f"query_embedding_identity does not match the space {space['name']!r}: it differs in {clauses}"
        )
    length = space["matryoshka_base_dim"] or space["dim"]
    if len(vector) != length:
        raise ValidationError(
            f"query_embedding must be the {length} numbers this space's embedder returns, got {len(vector)}"
        )
    kept = vector[: space["dim"]]
    whole, norm = math.hypot(*vector), math.hypot(*kept)
    if not math.isfinite(whole) or norm == 0:
        raise ValidationError("query_embedding must be finite and not zero")
    if space["normalization"] == "l2" and abs(whole - 1) > 0.01:
        raise ValidationError(f"query_embedding has norm {whole:.3g}; this space's embedder returns unit vectors")
    return [x / norm for x in kept]


# ---------------------------------------------------------------------------
# Space lifecycle
# ---------------------------------------------------------------------------


#: SQL: the chunks a document holds under one strategy; one held under both belongs to each strategy's space.
_HELD_AS = "SELECT DISTINCT chunk_id FROM chunk_occurrences WHERE chunk_strategy = ?"


def create_space(
    conn: sqlite3.Connection,
    name: str,
    model: str,
    dim: int,
    chunk_strategy: str = "mechanical",
    matryoshka_base_dim: int | None = None,
    query_instruction: str | None = None,
) -> dict:
    """Create a new embedding space in 'populating' status.

    Creates the registry entry and the backing vec0 virtual table. The caller chooses the shape
    (*model*, *dim*, *matryoshka_base_dim*) and the query instruction (None: the model's default);
    the provider and the served artifact are the declared endpoint's, which fills the space, so a
    space that endpoint cannot serve is refused (ADR-0015 §4).
    """
    if not SPACE_NAME_RE.match(name):
        raise ValueError(f"Space name must be alphanumeric/underscore only, got: {name!r}")
    if chunk_strategy not in ("mechanical", "semantic"):
        raise ValueError(f"chunk_strategy must be 'mechanical' or 'semantic', got: {chunk_strategy!r}")
    if matryoshka_base_dim is not None and matryoshka_base_dim <= dim:
        raise ValueError(f"matryoshka_base_dim ({matryoshka_base_dim}) must be greater than dim ({dim})")
    declared = load_embed_settings()
    identity = serving_identity(declared, {"model": model, "dim": dim, "matryoshka_base_dim": matryoshka_base_dim})
    require_identity(
        {**identity, "model": model},
        identity,
        subject=f"the new space {name!r}",
        remedy="the declared endpoint serves one model; create a space of the declared model",
    )

    existing = conn.execute("SELECT 1 FROM embed_spaces WHERE name = ?", (name,)).fetchone()
    if existing:
        raise ValueError(f"Embedding space {name!r} already exists")

    tbl = space_table_name(name)

    # Count target chunks for progress tracking
    total = conn.execute(f"SELECT COUNT(*) FROM ({_HELD_AS})", (chunk_strategy,)).fetchone()[0]  # noqa: S608  # constant SQL

    conn.execute(
        "INSERT INTO embed_spaces"
        " (name, chunk_strategy, status, table_name, total_chunks, query_instruction, model, provider, dim,"
        " matryoshka_base_dim, element_type, artifact_sha256, pooling, normalization, max_input_tokens)"
        " VALUES (?, ?, 'populating', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (name, chunk_strategy, tbl, total, query_instruction, *(identity[field] for field in IDENTITY_FIELDS)),
    )
    conn.execute(f"""
        CREATE VIRTUAL TABLE IF NOT EXISTS [{tbl}] USING vec0(
            embedding float[{dim}],
            +chunk_id INTEGER
        )
    """)
    conn.commit()

    return {
        "space": name,
        "table_name": tbl,
        "status": "populating",
        "total_chunks": total,
        "matryoshka_base_dim": matryoshka_base_dim,
        "query_instruction": query_instruction,
    }


def _pending_chunks(table: str) -> str:
    """The FROM/WHERE of a space's pending chunks: those with no vector in its table and no refusal.

    Binds the space's name. The one completeness rule, across strategies: the active table serves them all (#674).
    """
    return (
        f"FROM chunks c LEFT JOIN [{table}] v ON c.id = v.chunk_id "  # noqa: S608  # table: a trusted internal identifier
        "WHERE v.chunk_id IS NULL "
        "AND NOT EXISTS (SELECT 1 FROM embed_refusals r WHERE r.chunk_id = c.id AND r.space_name = ?)"
    )


def space_embedder(
    conn: sqlite3.Connection, space: Mapping[str, Any]
) -> Callable[[list[str]], tuple[list[list[float] | None], Cuts]]:
    """Embed stored texts into *space*: its vectors, and the inputs its provider cut to fit (#620, #638).

    The provider is resolved once, through the identity check, before the first request.
    """
    provider = get_provider(cfg=declared_provider_config(conn, space))
    model, dim, base_dim = space["model"], space["dim"], space["matryoshka_base_dim"]

    def embed(texts: list[str]) -> tuple[list[list[float] | None], Cuts]:
        vectors, cuts = embed_with_cuts(provider, texts, model=model, expected_dim=base_dim or dim)
        if base_dim:
            vectors = [truncate_embedding(v, dim) if v is not None else None for v in vectors]
        return vectors, cuts

    return embed


def record_truncation(conn: sqlite3.Connection, chunk_id: int, space_name: str, cut: tuple[int, int]) -> None:
    """Record that *space_name* stores *chunk_id*'s vector cut to fit, as (tokens counted, tokens kept) (#620)."""
    conn.execute(
        "INSERT OR REPLACE INTO embed_truncations (chunk_id, space_name, tokens_before, tokens_after)"
        " VALUES (?, ?, ?, ?)",
        (chunk_id, space_name, *cut),
    )


def record_folder_truncation(
    conn: sqlite3.Connection, folder_path: str, space_name: str, cut: tuple[int, int] | None
) -> None:
    """Record that *folder_path*'s vector in *space_name* was cut to fit, or that it was not (*cut* None) (#656)."""
    if cut is None:
        conn.execute("DELETE FROM folder_summary_truncations WHERE folder_path = ?", (folder_path,))
    else:
        conn.execute(
            "INSERT OR REPLACE INTO folder_summary_truncations (folder_path, space_name, tokens_before, tokens_after)"
            " VALUES (?, ?, ?, ?)",
            (folder_path, space_name, *cut),
        )


def truncated_chunks(conn: sqlite3.Connection, space_name: str) -> list[dict]:
    """Every chunk *space_name* stores cut, by id, first document and token counts, never its text (#620)."""
    return [
        dict(row)
        for row in conn.execute(
            "SELECT t.chunk_id, (SELECT source_uri FROM chunk_occurrences WHERE chunk_id = t.chunk_id ORDER BY id"
            " LIMIT 1) AS source_uri, t.tokens_before, t.tokens_after FROM embed_truncations t"
            " WHERE t.space_name = ? ORDER BY t.chunk_id",
            (space_name,),
        )
    ]


def backfill_space(
    conn: sqlite3.Connection,
    space_name: str,
    batch_size: int = 32,
    *,
    every_strategy: bool = False,
) -> dict:
    """Embed a populating space's pending chunks; a rerun resumes where the last one stopped.

    Only the chunks of the space's own strategy, unless *every_strategy*: a space built to serve needs them all (#674).
    A chunk the embedder answers with no usable vector (zero norm, whole or after Matryoshka truncation) is recorded
    as refused for the space (#579): it is neither counted nor sent again, so ``chunk_count`` equals the vectors
    stored. Each batch writes in one transaction that skips a chunk deleted or rewritten while it embedded, which
    stays pending. A chunk stored cut to fit ``max_input_tokens`` is recorded with its vector (#620), and
    ``truncated_chunks`` lists every such chunk of the space, by id, document and token counts, never its text.
    """
    space = conn.execute("SELECT * FROM embed_spaces WHERE name = ?", (space_name,)).fetchone()
    if space is None:
        raise ValueError(f"Embedding space {space_name!r} not found")
    if space["status"] not in ("populating",):
        raise ValueError(f"Can only backfill spaces in 'populating' status, got: {space['status']!r}")

    tbl = space["table_name"]
    model = space["model"]
    embed = space_embedder(conn, dict(space))
    strategy, total = space["chunk_strategy"], space["total_chunks"]
    if every_strategy:
        strategy, total = None, conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        conn.execute("UPDATE embed_spaces SET total_chunks = ? WHERE name = ?", (total, space_name))
        conn.commit()

    processed = stored = refused = 0
    last_id = 0
    while True:
        batch = conn.execute(
            f"SELECT c.id, c.content, c.content_hash {_pending_chunks(tbl)}"
            f" AND (? IS NULL OR c.id IN ({_HELD_AS})) AND c.id > ? ORDER BY c.id LIMIT ?",
            (space_name, strategy, strategy, last_id, batch_size),
        ).fetchall()
        if not batch:
            break
        last_id = batch[-1]["id"]
        embeddings, cuts = embed([row["content"] for row in batch])
        processed += len(batch)

        conn.execute("BEGIN IMMEDIATE")
        try:
            current = {
                r["id"]: r["content_hash"]
                for r in _batched_select(
                    conn, "SELECT id, content_hash FROM chunks WHERE id IN ({ph})", [row["id"] for row in batch]
                )
            }
            batch_stored = 0
            for i, (row, vec) in enumerate(zip(batch, embeddings, strict=True)):
                if current.get(row["id"]) != row["content_hash"]:
                    continue  # deleted or rewritten while it embedded: pending again
                if vec is None:
                    conn.execute(
                        "INSERT OR IGNORE INTO embed_refusals (chunk_id, space_name) VALUES (?, ?)",
                        (row["id"], space_name),
                    )
                    logger.warning(
                        "chunk %d: %s returned no usable vector (zero norm); space %r records it and will not send it "
                        "again",
                        row["id"],
                        model,
                        space_name,
                    )
                    refused += 1
                    continue
                conn.execute(
                    f"INSERT INTO [{tbl}] (rowid, embedding, chunk_id) VALUES (?, ?, ?)",  # noqa: S608  # trusted internal identifier, not user input
                    (row["id"], _serialize_f32(vec), row["id"]),
                )
                if i in cuts:
                    record_truncation(conn, row["id"], space_name, cuts[i])
                batch_stored += 1
            conn.execute(
                "UPDATE embed_spaces SET chunk_count = chunk_count + ? WHERE name = ?", (batch_stored, space_name)
            )
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        stored += batch_stored

    return {
        "space": space_name,
        "chunks_processed": processed,
        "chunks_refused": refused,
        "truncated_chunks": truncated_chunks(conn, space_name),
        "total_chunks": total,
    }


#: Each (folder, summary) row's vector, and the (tokens counted, tokens kept) of a summary the embedder cut to fit.
_FolderVectors = dict[tuple[str, str], "tuple[list[float] | None, tuple[int, int] | None]"]


def _folder_rows(conn: sqlite3.Connection) -> list[tuple[str, str]]:
    return [(r["folder_path"], r["summary"]) for r in conn.execute("SELECT folder_path, summary FROM folder_summaries")]


def _embed_folder_summaries(
    embed: Callable[[list[str]], tuple[list[list[float] | None], Cuts]], rows: list[tuple[str, str]]
) -> _FolderVectors:
    if not rows:
        return {}
    vectors, cuts = embed([text for _path, text in rows])
    return {row: (vector, cuts.get(i)) for i, (row, vector) in enumerate(zip(rows, vectors, strict=True))}


def _write_folder_summaries_vec(conn: sqlite3.Connection, space_name: str, dim: int, vectors: _FolderVectors) -> None:
    """Recreate folder_summaries_vec at *dim*, fill it and replace the folder cut records with *space_name*'s.

    Commits nothing: the caller owns the transaction.
    """
    conn.execute("DELETE FROM folder_summary_truncations")
    conn.execute("DROP TABLE IF EXISTS folder_summaries_vec")
    conn.execute(f"""
        CREATE VIRTUAL TABLE folder_summaries_vec USING vec0(
            embedding float[{dim}],
            +folder_path TEXT
        )
    """)
    for (path, _text), (vec, cut) in vectors.items():
        if vec is not None:
            conn.execute(
                "INSERT INTO folder_summaries_vec (embedding, folder_path) VALUES (?, ?)",
                (_serialize_f32(vec), path),
            )
            if cut is not None:
                record_folder_truncation(conn, path, space_name, cut)


def promote_space(conn: sqlite3.Connection, space_name: str) -> dict:
    """Promote a space to active, deprecating the current active space.

    All or nothing (#569): the folder summaries are embedded first, outside the write lock,
    then one ``BEGIN IMMEDIATE`` transaction rechecks completeness, re-embeds only the
    summaries that changed meanwhile, swaps the statuses, syncs the config identity rows,
    drops the ``similar`` relationships and rebuilds ``folder_summaries_vec``. A failure,
    Ctrl-C included, changes nothing. Only a space of the declared identity can be promoted.
    """
    space = conn.execute("SELECT * FROM embed_spaces WHERE name = ?", (space_name,)).fetchone()
    if space is None:
        raise ValueError(f"Embedding space {space_name!r} not found")
    if space["status"] not in ("populating", "deprecated"):
        raise ValueError(f"Can only promote spaces in 'populating' or 'deprecated' status, got: {space['status']!r}")
    # Only the declared identity becomes active, so the next start's bind passes.
    require_identity(
        dict(space),
        declared_identity(load_embed_settings()),
        subject=f"the space {space_name!r}",
        remedy="only a space of the declared identity can be promoted",
    )
    if conn.in_transaction:
        raise KnowledgeBaseError("promote_space needs a connection with no open transaction; commit or roll back first")
    _check_promotable(conn, space)  # fail fast; rechecked under the lock
    embed = space_embedder(conn, dict(space))
    snapshot = _embed_folder_summaries(embed, _folder_rows(conn))

    level = conn.isolation_level
    conn.isolation_level = None  # explicit BEGIN: Python's sqlite3 opens no transaction before DDL
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            # The target may have changed or gone while its summaries embedded unlocked.
            current_space = conn.execute("SELECT * FROM embed_spaces WHERE name = ?", (space_name,)).fetchone()
            if current_space is None or dict(current_space) != dict(space):
                raise ValueError(f"Embedding space {space_name!r} changed during promotion; rerun it")
            _check_promotable(conn, space)
            current = _folder_rows(conn)
            changed = [row for row in current if row not in snapshot]
            vectors = {row: snapshot[row] for row in current if row in snapshot}
            vectors.update(_embed_folder_summaries(embed, changed))
            old_name = _swap_active(conn, space)
            _write_folder_summaries_vec(conn, space_name, space["dim"], vectors)
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    finally:
        conn.isolation_level = level

    return {"promoted": space_name, "deprecated": old_name}


def _check_promotable(conn: sqlite3.Connection, space: sqlite3.Row) -> None:
    """Refuse a space with a pending chunk of any strategy (#579, #674), or whose embedder gave no chunk a vector."""
    name, table, strategy = space["name"], space["table_name"], space["chunk_strategy"]
    live = conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
    if live == 0:
        return
    pending, others = conn.execute(
        f"SELECT COUNT(*), COUNT(*) FILTER (WHERE c.id NOT IN ({_HELD_AS})) {_pending_chunks(table)}", (strategy, name)
    ).fetchone()
    if others:
        raise ValueError(
            f"Cannot promote space {name!r}: {others} of {live} chunks have no vector in it and are not {strategy!r}, "
            "the one strategy its backfill embeds; vector search would lose them"
        )
    if pending and space["status"] == "deprecated":
        # backfill_space takes only populating spaces; the documented rollback is a re-embed.
        raise ValueError(
            f"Cannot promote space {name!r}: {pending} chunks were added or rewritten since it was deprecated; "
            "roll back with knowledge-base-ingest re-embed"
        )
    if pending:
        raise ValueError(
            f"Cannot promote space {name!r}: only {live - pending} of {live} chunks backfilled "
            "(run backfill_space to sync)"
        )
    if conn.execute(f"SELECT 1 FROM [{table}] LIMIT 1").fetchone() is None:  # noqa: S608  # trusted internal identifier
        raise ValueError(
            f"Cannot promote space {name!r}: the embedder returned no usable vector for any of its {live} chunks"
        )


def _swap_active(conn: sqlite3.Connection, space: sqlite3.Row) -> str | None:
    """Make *space* active and sync the config identity rows; commits nothing. Returns the old active name."""
    space_name = space["name"]
    old_active = get_active_space(conn)
    old_name = old_active["name"] if old_active else None

    # Atomic status swap
    if old_name:
        conn.execute(
            "UPDATE embed_spaces SET status = 'deprecated' WHERE name = ?",
            (old_name,),
        )
    conn.execute(
        "UPDATE embed_spaces SET status = 'active' WHERE name = ?",
        (space_name,),
    )

    # Sync config table
    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('embed_model', ?)",
        (space["model"],),
    )
    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('embed_dim', ?)",
        (str(space["dim"]),),
    )
    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('embed_provider', ?)",
        (space["provider"],),
    )
    # Invalidate similarity relationships (embedding space changed)
    conn.execute("DELETE FROM relationships WHERE relation_type = 'similar'")
    return old_name


def deprecate_space(conn: sqlite3.Connection, space_name: str) -> dict:
    """Mark a space as deprecated. Cannot deprecate the active space."""
    space = conn.execute("SELECT status FROM embed_spaces WHERE name = ?", (space_name,)).fetchone()
    if space is None:
        raise ValueError(f"Embedding space {space_name!r} not found")
    if space["status"] == "active":
        raise ValueError("Cannot deprecate the active embedding space")

    conn.execute(
        "UPDATE embed_spaces SET status = 'deprecated' WHERE name = ?",
        (space_name,),
    )
    conn.commit()
    return {"deprecated": space_name}


def cleanup_space(conn: sqlite3.Connection, space_name: str) -> dict:
    """Drop a deprecated space's vec table and registry entry."""
    space = conn.execute(
        "SELECT status, table_name FROM embed_spaces WHERE name = ?",
        (space_name,),
    ).fetchone()
    if space is None:
        raise ValueError(f"Embedding space {space_name!r} not found")
    if space["status"] != "deprecated":
        raise ValueError(f"Can only clean up deprecated spaces, got: {space['status']!r}")

    tbl = space["table_name"]
    conn.execute(f"DROP TABLE IF EXISTS [{tbl}]")
    conn.execute("DELETE FROM embed_spaces WHERE name = ?", (space_name,))
    conn.commit()
    return {"cleaned": space_name}


def list_spaces(conn: sqlite3.Connection) -> list[dict]:
    """Return all embedding spaces as dicts."""
    rows = conn.execute("SELECT * FROM embed_spaces ORDER BY created_at").fetchall()
    return [dict(row) for row in rows]


def get_space(conn: sqlite3.Connection, name: str) -> dict:
    """Look up an embedding space by name. Raises ValueError if not found."""
    row = conn.execute("SELECT * FROM embed_spaces WHERE name = ?", (name,)).fetchone()
    if row is None:
        raise ValueError(f"Embedding space {name!r} not found")
    return dict(row)


# ---------------------------------------------------------------------------
# Convenience wrapper (backward compat)
# ---------------------------------------------------------------------------


def re_embed(conn: sqlite3.Connection, batch_size: int = 32) -> dict:
    """Re-embed all chunks, of every strategy, to the declared identity via the space lifecycle (#569, #573, #674).

    Creates a space of the declaration's whole identity, backfills it, promotes it, and
    re-embeds folder summaries. The old space is left as 'deprecated' (not auto-cleaned). If
    the backfill or the promotion fails, the new space is removed again and the error re-raised.
    """
    declared = load_embed_settings()
    new_model, new_dim = declared.model, declared.dim

    active = get_active_space(conn)
    strategy = active["chunk_strategy"] if active else "mechanical"  # only recorded: the space gets every chunk

    # Generate unique space name
    sanitized = re.sub(r"[^a-zA-Z0-9_]", "_", new_model)
    space_name = f"{sanitized}_{new_dim}"

    # Avoid collisions
    existing = conn.execute("SELECT 1 FROM embed_spaces WHERE name = ?", (space_name,)).fetchone()
    if existing:
        space_name = f"{space_name}_{int(time.time())}"

    # A reconstruction of the same model keeps the space's query instruction (policy, not identity).
    instruction = active["query_instruction"] if active is not None and active["model"] == new_model else None
    create_space(
        conn,
        space_name,
        new_model,
        new_dim,
        strategy,
        matryoshka_base_dim=declared.matryoshka_base_dim,
        query_instruction=instruction,
    )
    try:
        result = backfill_space(conn, space_name, batch_size, every_strategy=True)
        promote_space(conn, space_name)
    except BaseException:
        try:
            deprecate_space(conn, space_name)
            cleanup_space(conn, space_name)
        except Exception:
            logger.exception("could not remove the failed re-embed's space %r", space_name)
        raise

    # Count folder summaries re-embedded (done inside promote_space)
    folders_count = conn.execute("SELECT COUNT(*) FROM folder_summaries_vec").fetchone()[0]

    return {
        "chunks_processed": result["chunks_processed"],
        "chunks_refused": result["chunks_refused"],
        "truncated_chunks": result["truncated_chunks"],
        "folders_processed": folders_count,
        "model": new_model,
        "dim": new_dim,
        "space": space_name,
    }
