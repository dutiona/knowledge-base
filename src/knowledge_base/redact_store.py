"""``knowledge-base-ingest redact``: find, and with the server stopped rewrite, stored rows that hold a secret (#592).

Rows stored before #592 were never redacted. The report reads them and names the rows a rewrite would change,
never their text. The rewrite stores them as ingest now would, merges rows that become identical, re-embeds
what changed, rebuilds the folder summaries and purges the old bytes from the file.
"""

from __future__ import annotations

import json
import posixpath
import re
import sqlite3
from collections import Counter
from itertools import groupby, product

from . import migrate as _migrate
from .db import (
    _batched_select,
    delete_chunk_vecs,
    get_active_space,
    get_vec_table_name,
    held_exclusively,
    insert_chunk_vec,
    purge_deleted_content,
    rename_document,
    require_active_space,
)
from .documents import IS_FILE
from .embed_swap import record_truncation, space_embedder, truncated_chunks
from .folder_summaries import update_folder_summary
from .chunking import CHUNK_OVERLAP
from .ingest import redact_metadata
from .redact import findings, redact_in_context, scrub
from .utils import content_hash, without_userinfo

#: Present while a ``--rewrite`` has committed its rows but not yet rebuilt the summaries and purged the file.
PENDING_KEY = "redact_rewrite_pending"


def _backups(conn: sqlite3.Connection) -> list[str]:
    db = _migrate._main_db_path(conn)
    if db is None or not (db.parent / "backups").is_dir():
        return []
    return sorted(p.name for p in (db.parent / "backups").glob("*.db"))


_PLACEHOLDER = re.compile(r"\[REDACTED:([a-z0-9-]+)\]")


def _added_rules(old: str, new: str) -> Counter[str]:
    """The placeholders *new* holds beyond *old*'s, by rule: what a metadata rewrite redacts, keys included."""
    return Counter(_PLACEHOLDER.findall(new)) - Counter(_PLACEHOLDER.findall(old))


#: How much of a neighbouring chunk is read as a chunk's context: past any secret a rule matches.
_CONTEXT = 4096
#: The most (before, after) pairs a row is read in; past it, each side is read alone. A source re-ingested many
#: times can put hundreds of revisions' windows on each side of a row they share.
_MAX_CONTEXTS = 64
#: The shortest overlap read as two windows of one document: less is too likely a coincidence.
_MIN_OVERLAP = CHUNK_OVERLAP // 2


def _contents(conn: sqlite3.Connection) -> dict[int, tuple[str, list[str]]]:
    """Each chunk whose content a rewrite changes: its new content, and the rules that change it.

    Before #592 the fixed-window chunker cut a secret where a window ended, so one row can hold a fragment no rule
    matches alone. A row is read between its neighbours, in each document that holds it, when they overlap it as that
    chunker's windows do, which gives the rules the whole secret.
    """
    contents: dict[int, str] = {}
    contexts: dict[int, dict[tuple[str, str], None]] = {}  # each chunk's distinct contexts, over all its documents

    def overlap(a: str, b: str) -> int:
        """How many characters ``a`` ends with that ``b`` starts with, as the old windows overlap, else 0.

        A window stored stripped (the markdown chunker's oversized sections) overlaps by less than 200.
        """
        top = min(CHUNK_OVERLAP, len(a) - 1, len(b) - 1)
        if top < _MIN_OVERLAP:
            return 0
        probe = b[:_MIN_OVERLAP]
        k = a.find(probe, len(a) - top)  # the first occurrence is the largest overlap
        while k >= 0 and not a.endswith(b[: len(a) - k]):
            k = a.find(probe, k + 1)
        return len(a) - k if k >= 0 else 0

    rows = conn.execute(
        "SELECT id, content, source_uri, chunk_index FROM passages ORDER BY source_uri, chunk_index, id"
    )
    for _uri, document in groupby(rows, key=lambda r: r["source_uri"]):
        # Re-ingesting a source can leave several revisions under it: a row's neighbours are the windows at the
        # adjacent indexes that overlap it, and a row two revisions share is read in each of their contexts.
        by_index: dict[int, list[sqlite3.Row]] = {}
        for row in document:
            by_index.setdefault(row["chunk_index"], []).append(row)
        for index, here in by_index.items():
            for cur in here:
                text = cur["content"]
                befores = {
                    r["content"][:-m][-_CONTEXT:]
                    for r in by_index.get(index - 1, ())
                    if (m := overlap(r["content"], text))
                } or {""}
                afters = {
                    r["content"][m:][:_CONTEXT]
                    for r in by_index.get(index + 1, ())
                    if (m := overlap(text, r["content"]))
                } or {""}
                contents[cur["id"]] = text
                read_in = contexts.setdefault(cur["id"], {})
                if len(befores) * len(afters) <= _MAX_CONTEXTS:
                    read_in.update(dict.fromkeys(product(befores, afters)))
                else:  # only a match longer than the row needs both sides at once
                    read_in.update(dict.fromkeys([*((b, "") for b in befores), *(("", a) for a in afters)]))

    changed: dict[int, tuple[str, list[str]]] = {}
    for chunk_id, text in contents.items():
        edged, rules = redact_in_context(text, contexts[chunk_id])
        content = scrub(edged)
        if content != text:
            changed[chunk_id] = (content, rules + findings(edged))
    return changed


def report(conn: sqlite3.Connection) -> dict:
    """What a rewrite would change: counts and chunk ids only, never stored text.

    A chunk's text counts once; its metadata and its URI count for each document that holds it.
    """
    to_rewrite = Counter[str]()
    spans = Counter[str]()
    contents = _contents(conn)
    ids = set(contents)
    to_rewrite["content"] = len(contents)
    for _content, rules in contents.values():
        spans.update(rules)
    for row in conn.execute("SELECT chunk_id, metadata, source_uri FROM chunk_occurrences"):
        if (clean := redact_metadata(row["metadata"])) != row["metadata"]:
            to_rewrite["metadata"] += 1
            spans.update(_added_rules(row["metadata"], clean))
            ids.add(row["chunk_id"])
        if without_userinfo(row["source_uri"]) != row["source_uri"]:
            to_rewrite["source_uri"] += 1
            ids.add(row["chunk_id"])
    summaries = sum(
        1 for (summary,) in conn.execute("SELECT summary FROM folder_summaries").fetchall() if scrub(summary) != summary
    )
    pending = conn.execute("SELECT 1 FROM config WHERE key = ?", (PENDING_KEY,)).fetchone() is not None
    return {
        "rows_scanned": conn.execute("SELECT COUNT(*) FROM chunks").fetchone()[0],
        "rows_to_rewrite": {k: to_rewrite[k] for k in ("content", "metadata", "source_uri")},
        "spans": dict(sorted(spans.items())),
        "chunk_ids": sorted(ids),
        "folder_summaries_to_rebuild": summaries,
        "rewrite_incomplete": pending,
        "backups": _backups(conn),
    }


def needs_rewrite(result: dict) -> bool:
    return bool(result["chunk_ids"] or result["folder_summaries_to_rebuild"] or result["rewrite_incomplete"])


def _merge_into(conn: sqlite3.Connection, dup: int, keep: int) -> None:
    """Move every reference from chunk ``dup`` to ``keep``, then delete ``dup``: ingest-time dedup's end state.

    The documents that hold ``dup`` then hold ``keep``; one that holds both keeps it once.

    A truncation record (#620) or a refusal (#579) is not moved: it describes ``dup``'s own vector or text, which the
    merge deletes, so it leaves with ``dup`` by cascade.
    """
    refs = conn.execute(
        'SELECT m.name AS t, p."from" AS c FROM sqlite_master AS m, pragma_foreign_key_list(m.name) AS p '
        "WHERE m.type = 'table' AND p.\"table\" = 'chunks' AND m.name NOT IN ('embed_truncations', 'embed_refusals')"
    ).fetchall()
    for table, column in refs:
        conn.execute(f"UPDATE OR IGNORE [{table}] SET [{column}] = ? WHERE [{column}] = ?", (keep, dup))  # noqa: S608  # names from sqlite_master
        conn.execute(f"DELETE FROM [{table}] WHERE [{column}] = ?", (dup,))  # noqa: S608  # rows a UNIQUE constraint held back
    for row in conn.execute(
        "SELECT DISTINCT c.id, c.source_chunk_ids FROM conclusions c, json_each(c.source_chunk_ids) j"
        " WHERE j.value = ?",
        (dup,),
    ).fetchall():
        moved = [keep if cid == dup else cid for cid in json.loads(row["source_chunk_ids"])]
        conn.execute(
            "UPDATE conclusions SET source_chunk_ids = ? WHERE id = ?",
            (json.dumps(list(dict.fromkeys(moved))), row["id"]),
        )
    conn.execute("DELETE FROM chunks WHERE id = ?", (dup,))


def _plan(conn: sqlite3.Connection) -> tuple[list[dict], list[tuple[int, int]]]:
    """Each chunk's new text and hash, in id order; a chunk whose new hash another one holds merges into that one."""
    contents = _contents(conn)
    owner = dict(conn.execute("SELECT content_hash, id FROM chunks").fetchall())
    changes: list[dict] = []
    merges: list[tuple[int, int]] = []
    for chunk_id, old_hash in conn.execute("SELECT id, content_hash FROM chunks ORDER BY id"):
        if chunk_id not in contents:
            continue
        content = contents[chunk_id][0]
        new_hash = content_hash(content)
        del owner[old_hash]
        if new_hash in owner:
            merges.append((chunk_id, owner[new_hash]))
            continue
        owner[new_hash] = chunk_id
        changes.append({"id": chunk_id, "content": content, "hash": new_hash})
    return changes, merges


def _rewrite_documents(conn: sqlite3.Connection) -> set[int]:
    """Redact the metadata and the URI of every document of every chunk; commits nothing. Returns the chunks touched."""
    touched: set[int] = set()
    uris: dict[str, str] = {}
    for row in conn.execute("SELECT id, chunk_id, source_uri, metadata FROM chunk_occurrences").fetchall():
        if (metadata := redact_metadata(row["metadata"])) != row["metadata"]:
            conn.execute("UPDATE chunk_occurrences SET metadata = ? WHERE id = ?", (metadata, row["id"]))
            touched.add(row["chunk_id"])
        if (uri := without_userinfo(row["source_uri"])) != row["source_uri"]:
            uris[row["source_uri"]] = uri
            touched.add(row["chunk_id"])
    for old, new in uris.items():
        rename_document(conn, old, new)
    return touched


def _apply(
    conn: sqlite3.Connection,
    changes: list[dict],
    merges: list[tuple[int, int]],
    embedded: dict[int, list[float] | None],
    cuts: dict[int, tuple[int, int]],
    space_name: str | None,
) -> tuple[dict[str, int], int]:
    """One transaction: rows, merges, vectors in every space, stale summaries, and the pending marker.

    Returns the vectors removed from each space's table, and the number of chunks rewritten.

    A re-embedded chunk cut to fit the embedder's input limit is recorded with its vector (#638), after its row's
    update: the update's trigger drops the chunk's earlier records.
    """
    tables = [r[0] for r in conn.execute("SELECT table_name FROM embed_spaces").fetchall()]
    active = get_vec_table_name(conn)
    dropped = [c["id"] for c in changes] + [dup for dup, _ in merges]
    removed: dict[str, int] = {}
    conn.execute("BEGIN IMMEDIATE")
    try:
        for table in tables:
            removed[table] = sum(
                r[0]
                for r in _batched_select(conn, f"SELECT COUNT(*) FROM [{table}] WHERE chunk_id IN ({{ph}})", dropped)  # noqa: S608
            )
            delete_chunk_vecs(conn, dropped, table_name=table)
        for dup, keep in merges:
            _merge_into(conn, dup, keep)
        for c in changes:
            conn.execute(
                "UPDATE chunks SET content = ?, content_hash = ? WHERE id = ?", (c["content"], c["hash"], c["id"])
            )
            if (vector := embedded.get(c["id"])) is not None:
                insert_chunk_vec(conn, c["id"], vector, table_name=active)
                if c["id"] in cuts:
                    assert space_name is not None  # noqa: S101  # internal invariant: a cut comes from a re-embed, which resolved the space
                    record_truncation(conn, c["id"], space_name, cuts[c["id"]])
        rewritten = _rewrite_documents(conn) | {c["id"] for c in changes}
        stale = [r[0] for r in conn.execute("SELECT folder_path, summary FROM folder_summaries") if scrub(r[1]) != r[1]]
        for path in stale:
            conn.execute("DELETE FROM folder_summaries WHERE folder_path = ?", (path,))
            conn.execute("DELETE FROM folder_summaries_vec WHERE folder_path = ?", (path,))
        conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES (?, '1')", (PENDING_KEY,))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return removed, len(rewritten)


def _rebuild_summaries(conn: sqlite3.Connection) -> int:
    """Rebuild every file folder's summary that is missing or stale; each one commits on its own."""
    folders = {
        posixpath.dirname(u)
        for (u,) in conn.execute(f"SELECT DISTINCT source_uri FROM chunk_occurrences WHERE {IS_FILE}")  # noqa: S608  # literal condition
    }
    folders |= {p for (p,) in conn.execute("SELECT folder_path FROM folder_summaries")}
    return sum(update_folder_summary(conn, folder) for folder in sorted(folders))


def rewrite(conn: sqlite3.Connection, batch_size: int = 32) -> dict:
    """Store every row as ingest now would, with the server stopped; a rerun finishes an interrupted run.

    ``truncated_chunks`` lists every chunk of the active space stored cut, as ``backfill_space`` does.
    """
    with held_exclusively(conn):
        changes, merges = _plan(conn)
        embedded: dict[int, list[float] | None] = {}
        cuts: dict[int, tuple[int, int]] = {}
        space_name = None
        if changes:
            space = require_active_space(conn)
            space_name = space["name"]
            embed = space_embedder(conn, space)
            for i in range(0, len(changes), batch_size):  # every vector before the first write
                batch = changes[i : i + batch_size]
                ids = [c["id"] for c in batch]
                vectors, batch_cuts = embed([c["content"] for c in batch])
                embedded.update(zip(ids, vectors, strict=True))
                cuts.update({ids[k]: cut for k, cut in batch_cuts.items()})
        removed, rewritten = _apply(conn, changes, merges, embedded, cuts, space_name)
        rebuilt = _rebuild_summaries(conn)
        purge_deleted_content(conn)
        conn.execute("DELETE FROM config WHERE key = ?", (PENDING_KEY,))
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    result = report(conn)
    active = get_active_space(conn)
    result.update(
        rewritten=rewritten,
        merged=len(merges),
        vectors_removed=removed,
        folders_rebuilt=rebuilt,
        truncated_chunks=truncated_chunks(conn, active["name"]) if active is not None else [],
    )
    return result
