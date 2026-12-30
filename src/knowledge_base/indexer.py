"""Standalone CLI for knowledge-base indexing operations.

Wraps the same domain functions used by the MCP server routes, but runs
as a short-lived batch process rather than a long-running stdio server.
Designed for cron jobs, CI pipelines, and manual bulk ingestion.
"""

from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import time
from contextlib import nullcontext
from pathlib import Path

import httpx

from . import migrate as _mig
from .auth import RedactingFormatter
from .db import get_connection, init_schema, open_declared_db, resolve_db_path
from .exceptions import KnowledgeBaseError, ValidationError
from .jobs import shutdown_worker
from .store_lock import hold
from .utils import error_text

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _get_conn(db_path: Path) -> sqlite3.Connection:
    """The embedding commands' connection: through the startup gate (#569)."""
    return open_declared_db(db_path)


def _drain_jobs(
    conn: sqlite3.Connection,
    job_ids: list[int],
    timeout: float = 300.0,
) -> list[dict]:
    """Block until the specified *job_ids* are no longer pending/running; return those that failed or did not end."""
    if not job_ids:
        return []
    placeholders = ",".join("?" for _ in job_ids)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        row = conn.execute(
            f"SELECT COUNT(*) AS n FROM jobs WHERE id IN ({placeholders}) AND status IN ('pending', 'running')",  # noqa: S608  # placeholders are only '?' marks; values bound via params
            job_ids,
        ).fetchone()
        if row["n"] == 0:
            break
        time.sleep(0.1)
    else:
        logger.warning("Job drain timed out after %.0fs", timeout)
    rows = conn.execute(
        f"SELECT * FROM jobs WHERE status <> 'completed' AND id IN ({placeholders})",  # noqa: S608  # placeholders are only '?' marks; values bound via params
        job_ids,
    ).fetchall()
    return [
        {"id": r["id"], "job_type": r["job_type"], "paper_id": r["paper_id"]}
        | {"error": r["error"] if r["status"] == "failed" else f"not finished, still {r['status']}"}
        for r in rows
    ]


def _read_only(args: argparse.Namespace) -> bool:
    """The commands that never write the store: they take no store lock and run beside a server (#596)."""
    if args.command == "migrate":
        return args.check
    if args.command == "redact":
        return not args.rewrite
    if args.command == "names":
        return args.action == "list" or args.dry_run
    return args.command in ("status", "schema")


def _require_current_store(db: Path) -> None:
    """Refuse a store the command would otherwise create, bootstrap or migrate through ``init_schema``.

    Only ``ingest``, ``ingest-url`` and ``migrate`` may start a store, and ``migrate`` backs an older one up first.
    """
    if not db.is_file():
        raise KnowledgeBaseError(f"no database at {db}")
    live, current = _mig.peek_schema_version(db), _mig.CURRENT_SCHEMA_VERSION
    if live is None or live < current:
        raise KnowledgeBaseError(
            f"{db} is at schema {live or 'none'}, this build needs {current}: run knowledge-base-ingest migrate"
        )
    if live > current:
        raise KnowledgeBaseError(f"{db} is at schema {live}, newer than this build's {current}")


def _print(data: object, *, quiet: bool = False) -> None:
    if not quiet:
        print(json.dumps(data, indent=2))


def _print_error(data: object) -> None:
    """Always print errors, even in quiet mode."""
    print(json.dumps(data, indent=2), file=sys.stderr)


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------


def _link_papers_of(conn: sqlite3.Connection, results: list[dict]) -> list[dict]:
    """Link the papers again when an ingested file is one's (#557), and wait; returns the job that failed, if any."""
    from .links import request_links

    job_id = request_links(conn, (r["file"] for r in results if "error" not in r))
    return [] if job_id is None else _drain_jobs(conn, [job_id])


def cmd_ingest(args: argparse.Namespace) -> None:
    from .ingest import ingest_directory, ingest_file

    p = Path(args.path).expanduser().resolve()
    if not p.exists():
        _print_error({"error": f"Path does not exist: {p}"})
        sys.exit(1)
    if p.is_dir() and args.source_type is not None:
        _print_error({"error": "--source-type is not supported for directories"})
        sys.exit(1)

    conn = _get_conn(args.db)
    if p.is_dir():
        results = ingest_directory(conn, p, session_id=args.session_id)
        total_added = sum(r["chunks_added"] for r in results)
        total_skipped = sum(r["chunks_skipped"] for r in results)
        total_superseded = sum(r.get("chunks_superseded", 0) for r in results)
        failures = [r for r in results if "error" in r]
        _print(
            {
                "files_processed": len(results),
                "files_failed": len(failures),
                "chunks_added": total_added,
                "chunks_skipped": total_skipped,
                "chunks_superseded": total_superseded,
                "details": results,
            },
            quiet=args.quiet,
        )
        if failures:
            _print_error({"error": f"{len(failures)} of {len(results)} files failed", "details": failures})
    else:
        results, failures = [ingest_file(conn, p, args.source_type, session_id=args.session_id)], []
        _print(results[0], quiet=args.quiet)

    unlinked = _link_papers_of(conn, results)
    if unlinked:
        _print_error({"error": "the files are stored, but the links between papers were not made", "details": unlinked})
    if failures or unlinked:
        sys.exit(1)


def cmd_reingest(args: argparse.Namespace) -> None:
    from .ingest import reingest_file

    _require_current_store(args.db)
    conn = _get_conn(args.db)
    p = Path(args.path).expanduser().resolve()
    result = reingest_file(  # refuses a missing file
        conn, p, args.source_type, session_id=args.session_id, allow_less_text=args.allow_less_text
    )

    _print(result, quiet=args.quiet)
    unlinked = _link_papers_of(conn, [result])
    if unlinked:
        _print_error({"error": "the file is stored, but the links between papers were not made", "details": unlinked})
        sys.exit(1)


def cmd_ingest_url(args: argparse.Namespace) -> None:
    from .web import ingest_url

    conn = _get_conn(args.db)
    result = ingest_url(conn, args.url, session_id=args.session_id, allow_less_text=args.allow_less_text)
    _print(result, quiet=args.quiet)


def cmd_re_embed(args: argparse.Namespace) -> None:
    """Re-embed to the declared identity (#569): set the new KNOWLEDGE_BASE_EMBED_* first, unit stopped."""
    from .embed_swap import re_embed

    _require_current_store(args.db)
    conn = open_declared_db(args.db, transition="re-embed")
    result = re_embed(conn, batch_size=args.batch_size)
    _print(result, quiet=args.quiet)


def cmd_rebind(args: argparse.Namespace) -> None:
    """Record a moved endpoint, or repair drifted config identity rows (#569); unit stopped."""
    _require_current_store(args.db)
    open_declared_db(args.db, transition="rebind").close()
    _print({"rebound": str(args.db)}, quiet=args.quiet)


def cmd_remove(args: argparse.Namespace) -> None:
    """Remove one URL, content or gone file's document (#595, #631); the store lock keeps the server stopped."""
    from .ingest import remove_document

    _require_current_store(args.db)
    conn = get_connection(args.db)  # it embeds nothing: no declaration needed
    try:
        result = remove_document(conn, args.source_uri)
    finally:
        conn.close()
    _print(result, quiet=args.quiet)


def cmd_rebase_paths(args: argparse.Namespace) -> None:
    """Move every file name under one folder to another (#724); the store lock keeps the server stopped."""
    from .documents import rebase_paths

    _require_current_store(args.db)
    conn = get_connection(args.db)  # it embeds nothing: no declaration needed
    try:
        result = rebase_paths(conn, args.old, args.new)
    finally:
        conn.close()
    _print(result, quiet=args.quiet)


def cmd_names(args: argparse.Namespace) -> None:
    """List the names whose signs count in the keyword search, or change the list (#684)."""
    from .search_names import change, listed

    _require_current_store(args.db)
    conn = get_connection(args.db)  # it embeds nothing: no declaration needed
    try:
        if args.action == "list":
            result: dict[str, object] = {"names": listed(conn)}
        else:
            add = args.action == "add"
            passages = change(conn, args.name, add=add, dry_run=args.dry_run)
            result = {"added" if add else "removed": args.name, "passages": passages, "dry_run": args.dry_run}
    finally:
        conn.close()
    _print(result, quiet=args.quiet)


def _read_list(file: Path, of: str) -> list:
    """The JSON list in *file*, which should hold *of*."""
    not_a_list = f"{file} is not a JSON list of {of}"
    try:
        entries = json.loads(file.expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValidationError(f"{not_a_list}: {e}") from e
    if not isinstance(entries, list):
        raise ValidationError(not_a_list)
    return entries


def cmd_register_papers(args: argparse.Namespace) -> None:
    """Register the papers of a list (#815), then link all papers; the store lock keeps the server stopped."""
    from .links import link_papers
    from .papers import register_papers

    _require_current_store(args.db)
    records = _read_list(args.file, "papers")
    conn = get_connection(args.db)  # it embeds nothing: no declaration needed
    try:
        registered = register_papers(conn, records)
        try:
            links = link_papers(conn)
        except Exception as e:
            raise KnowledgeBaseError(
                f"{registered} papers are registered, but the links between papers are not complete: "
                "run knowledge-base-ingest link-papers"
            ) from e
    finally:
        conn.close()
    _print({"registered": registered, "links": links}, quiet=args.quiet)


def cmd_correct_papers(args: argparse.Namespace) -> None:
    """Correct paper records from a list (#758); the store lock keeps the server stopped."""
    from .papers import correct_papers

    _require_current_store(args.db)
    corrections = _read_list(args.file, "corrections")
    conn = get_connection(args.db)  # it embeds nothing: no declaration needed
    try:
        corrected = correct_papers(conn, corrections)
    finally:
        conn.close()
    _print({"corrected": corrected}, quiet=args.quiet)


def cmd_link_papers(args: argparse.Namespace) -> None:
    """Make the links between stored papers (#557, #181); the store lock keeps the server stopped."""
    from .links import link_papers

    _require_current_store(args.db)
    conn = get_connection(args.db)  # it embeds nothing: no declaration needed
    try:
        result = link_papers(conn)
    finally:
        conn.close()
    _print(result, quiet=args.quiet)


def cmd_status(args: argparse.Namespace) -> None:
    from .embed_swap import get_embed_config
    from .ingest import damaged_documents

    _require_current_store(args.db)
    conn = get_connection(args.db)  # read-only report: no declaration needed

    if args.damaged:
        _print(damaged_documents(conn), quiet=args.quiet)
        return

    chunks = conn.execute("SELECT COUNT(*) AS n FROM chunks").fetchone()["n"]
    sources = conn.execute("SELECT COUNT(DISTINCT source_uri) AS n FROM chunk_occurrences").fetchone()["n"]
    papers = conn.execute("SELECT COUNT(*) AS n FROM papers").fetchone()["n"]

    job_rows = conn.execute("SELECT status, COUNT(*) AS n FROM jobs GROUP BY status").fetchall()
    jobs = {row["status"]: row["n"] for row in job_rows}

    config = get_embed_config(conn)
    config.pop("api_key", None)

    _print(
        {
            "chunks": chunks,
            "sources": sources,
            "papers": papers,
            "jobs": jobs,
            "embedding": config,
        },
        quiet=args.quiet,
    )


def cmd_redact(args: argparse.Namespace) -> None:
    """Report stored rows that hold a secret (#592); ``--rewrite`` (server stopped) redacts them."""
    from .redact_store import needs_rewrite, report, rewrite

    _require_current_store(args.db)
    # the rewrite re-embeds, so it needs the declared embedder; the report only reads
    conn = open_declared_db(args.db) if args.rewrite else get_connection(args.db)
    try:
        result = rewrite(conn) if args.rewrite else report(conn)
    finally:
        conn.close()  # a held connection is what --rewrite refuses
    _print(result, quiet=args.quiet)
    sys.exit(1 if needs_rewrite(result) else 0)


def cmd_schema(args: argparse.Namespace) -> None:
    """Report live-vs-current schema version. Exit non-zero on any mismatch
    (release-gate verify, ME parity). Read-only — never creates/mutates the DB."""
    report = _mig.schema_report(args.db)
    _print(report, quiet=args.quiet)
    sys.exit(0 if report["matches"] else 1)


def cmd_migrate(args: argparse.Namespace) -> None:
    """Apply pending schema migrations (backs up first). ``--check`` is a dry run
    that exits non-zero unless the DB is already at the current version."""
    current = _mig.CURRENT_SCHEMA_VERSION
    if args.check:
        live = _mig.peek_schema_version(args.db)
        pending = list(range(live + 1, current + 1)) if live is not None else []
        _print(
            {
                "schema_version": live,
                "current_schema_version": current,
                "pending": pending,
                "newer": live is not None and live > current,
            },
            quiet=args.quiet,
        )
        sys.exit(0 if live == current else 1)

    backup_dir = args.backup_dir.expanduser() if args.backup_dir is not None else None
    conn = get_connection(args.db)  # raw open — does NOT run init_schema/validation
    try:
        # Fail fast (not a 30s stall) if a forgotten-running server holds the lock.
        conn.execute("PRAGMA busy_timeout=5000")
        if _mig.get_schema_version(conn) is None:
            # Fresh / unversioned DB: bootstrap the baseline (builds + stamps). A
            # brand-new empty DB (no `config` table) has nothing to lose; an
            # existing unversioned/legacy DB (config present, data possible) is
            # backed up first so a failed convergent build is recoverable.
            backup_path = None
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='config'").fetchone():
                bp = _mig.resolve_backup_path(conn)
                if bp is not None:
                    backup_path = _mig.backup_database(conn, bp)
            init_schema(conn)
            _print(
                {
                    "bootstrapped": True,
                    "schema_version": current,
                    "backup_path": str(backup_path) if backup_path else None,
                    "applied": [],
                },
                quiet=args.quiet,
            )
            return
        # Existing stamped DB: run pending migrations under backup + restore-on-fail.
        report = _mig.migrate(conn, backup_dir=backup_dir)
        _print(report, quiet=args.quiet)
    finally:
        conn.close()  # idempotent; migrate() may have already closed it on failure


# ---------------------------------------------------------------------------
# Argument parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="knowledge-base-ingest",
        description="Batch indexing CLI for the knowledge-base.",
    )
    parser.add_argument(
        "--db-path",
        "--db",
        dest="db",
        type=Path,
        default=None,
        help=(
            "Path to the SQLite database. Precedence: this flag > "
            "$KNOWLEDGE_BASE_DB > the default "
            "(~/.local/share/knowledge-base/knowledge.db)."
        ),
    )
    parser.add_argument("--verbose", "-v", action="store_true", help="Enable debug logging.")
    parser.add_argument("--quiet", "-q", action="store_true", help="Suppress stdout output.")

    sub = parser.add_subparsers(dest="command")

    # -- ingest ---------------------------------------------------------------
    p_ingest = sub.add_parser("ingest", help="Ingest a file or directory.")
    p_ingest.add_argument("path", help="File or directory to ingest.")
    p_ingest.add_argument("--source-type", dest="source_type", default=None)
    p_ingest.add_argument("--session-id", dest="session_id", default=None)

    # -- reingest -------------------------------------------------------------
    p_reingest = sub.add_parser("reingest", help="Re-ingest a file: replace the passages that changed.")
    p_reingest.add_argument("path", help="File to re-ingest.")
    p_reingest.add_argument("--source-type", dest="source_type", default=None)
    p_reingest.add_argument("--session-id", dest="session_id", default=None)
    p_reingest.add_argument(
        "--allow-less-text",
        action="store_true",
        help="Replace the text even when the file now gives less than half of it; without this, nothing changes.",
    )

    # -- ingest-url -----------------------------------------------------------
    p_url = sub.add_parser("ingest-url", help="Ingest a web page by URL.")
    p_url.add_argument("url", help="URL to fetch and ingest.")
    p_url.add_argument("--session-id", dest="session_id", default=None)
    p_url.add_argument(
        "--allow-less-text",
        action="store_true",
        help="Take the page's text even when it is less than half of the stored one; without this, nothing changes.",
    )

    # -- remove ---------------------------------------------------------------
    p_remove = sub.add_parser(
        "remove",
        help=(
            "Remove one document and its chunks: a URL, a content:// document, or a file that no longer exists "
            "(server stopped)."
        ),
        description=(
            "Remove the document stored under SOURCE_URI, a web page's figures included, in one transaction. A passage "
            "that no other document holds is deleted with its vectors in every embedding space and every reference to "
            "it (chunks_deleted); one that another document holds stays (chunks_kept). A file document is "
            "removed only once its file is gone (deleted or moved); reingest replaces one that exists. A registered "
            "paper keeps its record and path (move its file with relocate_paper_tool instead: it keeps its chunks), "
            "and images extracted from the file stay on disk. The removed text stays in the database file until "
            "knowledge-base-ingest redact --rewrite purges it."
        ),
    )
    p_remove.add_argument(
        "source_uri",
        help=(
            "the document's source_uri as search results show it: an http(s) URL (matched without its userinfo), "
            "content://<machine>/<name>, or the name of a file that no longer exists"
        ),
    )

    # -- rebase-paths ---------------------------------------------------------
    p_rebase = sub.add_parser(
        "rebase-paths",
        help="Move every file name under one folder to another, and back (server stopped).",
        description=(
            "Rename every stored file name that is OLD, or lies under it, to NEW, in one transaction: the "
            "documents keep their passages, sessions and papers. No file is read or moved, and "
            "nothing is embedded. It refuses when something is already stored at or under NEW, or when some files "
            "would keep absolute names and others corpus:/ names. Swap the arguments to go back."
        ),
    )
    p_rebase.add_argument("old", metavar="OLD", help="a folder, or one file, as stored: an absolute path or corpus:/…")
    p_rebase.add_argument(
        "new", metavar="NEW", help="what replaces it: an absolute path, or corpus:/ for portable names"
    )

    # -- names ----------------------------------------------------------------
    p_names = sub.add_parser(
        "names", help="The names whose signs count in the keyword search, such as C++: list, add or remove."
    )
    actions = p_names.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="Print the names.")
    for action, does in (("add", "Add a name"), ("remove", "Remove a name")):
        p_change = actions.add_parser(action, help=f"{does} and rebuild the keyword index (server stopped).")
        p_change.add_argument("name", help="Letters and digits that end with + or #, such as C++ or F#.")
        p_change.add_argument("--dry-run", action="store_true", help="Only say how many passages it touches.")

    # -- register-papers ------------------------------------------------------
    p_register = sub.add_parser(
        "register-papers",
        help="Register the papers of a list whose files are ingested, and link them (server stopped).",
        description=(
            'Register papers from a JSON list of {"file", "sha256", "title", "authors", "year", "venue", "doi", '
            '"bibtex"}, the first three required: a file already ingested, by its path or the name a result cites, the '
            "hash of its bytes, and what the record must hold. One entry that does not hold refuses the whole list. "
            "The links between papers are made once, after the list."
        ),
    )
    p_register.add_argument("file", metavar="FILE", type=Path, help="the JSON list")

    # -- correct-papers -------------------------------------------------------
    p_correct = sub.add_parser(
        "correct-papers",
        help="Correct the title, authors, year, venue, DOI or BibTeX of papers from a list (server stopped).",
        description=(
            'Correct paper records from a JSON list of {"id", "sha256", "before", "after"}: the paper, the hash '
            "recorded for its file, and the same fields as the record holds them now and as it must hold them. Every "
            "entry is compared with the store first, and one difference refuses the whole list. Passages, vectors and "
            "paper ids do not change. Exchange before and after to go back."
        ),
    )
    p_correct.add_argument("file", metavar="FILE", type=Path, help="the JSON list")

    # -- link-papers ----------------------------------------------------------
    sub.add_parser(
        "link-papers",
        help="Find the citations between stored papers and store them as links (server stopped).",
        description=(
            "Read the stored text of every registered paper and store a cites link to each stored paper that it names, "
            "with the passage that shows it. No model, no request to a service. Nothing is deleted: "
            "citations_unsupported counts the stored citations that the text does not show today, because a person "
            "made them or a title was corrected since. An ingest of a paper's file and a registration do the same."
        ),
    )

    # -- re-embed -------------------------------------------------------------
    p_embed = sub.add_parser(
        "re-embed",
        help="Re-embed all chunks to the declared KNOWLEDGE_BASE_EMBED_* identity (server stopped).",
    )
    p_embed.add_argument("--batch-size", type=int, default=32)

    # -- rebind ---------------------------------------------------------------
    sub.add_parser(
        "rebind",
        help="Adopt a moved KNOWLEDGE_BASE_EMBED_URL for the same identity (server stopped).",
    )

    # -- status ---------------------------------------------------------------
    p_status = sub.add_parser("status", help="Show index statistics.")
    p_status.add_argument(
        "--damaged",
        action="store_true",
        help="List the PDFs whose stored text holds replacement or control characters, worst first.",
    )

    # -- migrate --------------------------------------------------------------
    p_migrate = sub.add_parser("migrate", help="Apply pending schema migrations (backs up the DB first).")
    p_migrate.add_argument(
        "--check",
        action="store_true",
        help="Dry run: report pending migrations without mutating (exit non-zero unless already current).",
    )
    p_migrate.add_argument(
        "--backup-dir",
        dest="backup_dir",
        type=Path,
        default=None,
        help="Directory for the pre-migration backup (default: <db dir>/backups).",
    )

    # -- redact ---------------------------------------------------------------
    p_redact = sub.add_parser(
        "redact",
        help="Report stored chunks holding a secret (exit 1 if any); never prints them.",
    )
    p_redact.add_argument(
        "--rewrite",
        action="store_true",
        help="Redact them, re-embed and purge the file (server stopped).",
    )

    # -- schema ---------------------------------------------------------------
    sub.add_parser(
        "schema",
        help="Report live vs current schema version (exit non-zero on mismatch).",
    )

    return parser


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    # Apply the #449 precedence: explicit --db-path/--db > $KNOWLEDGE_BASE_DB >
    # default. From here on, args.db is a concrete resolved Path.
    args.db = resolve_db_path(args.db)

    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(RedactingFormatter())
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.WARNING, handlers=[handler])

    if args.command is None:
        parser.print_help()
        sys.exit(0)

    dispatch = {
        "ingest": cmd_ingest,
        "reingest": cmd_reingest,
        "ingest-url": cmd_ingest_url,
        "remove": cmd_remove,
        "rebase-paths": cmd_rebase_paths,
        "register-papers": cmd_register_papers,
        "correct-papers": cmd_correct_papers,
        "link-papers": cmd_link_papers,
        "names": cmd_names,
        "re-embed": cmd_re_embed,
        "rebind": cmd_rebind,
        "status": cmd_status,
        "migrate": cmd_migrate,
        "schema": cmd_schema,
        "redact": cmd_redact,
    }

    try:
        # Every writing command holds the store lock (#596); the job worker stops before it is released.
        with nullcontext() if _read_only(args) else hold(args.db, f"knowledge-base-ingest {args.command}"):
            try:
                dispatch[args.command](args)
            finally:
                shutdown_worker()
    except (KnowledgeBaseError, ValueError) as exc:
        _print_error({"error": error_text(exc)})
        sys.exit(1)
    except httpx.HTTPError as exc:
        _print_error({"error": f"{args.command} failed: {error_text(exc)}; rerun it"})
        sys.exit(1)


if __name__ == "__main__":
    main()
