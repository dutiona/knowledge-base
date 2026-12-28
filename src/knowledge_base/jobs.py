"""Deferred extraction job queue with background worker."""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from .db import get_connection, init_schema
from .exceptions import ExtractionError
from .redact import redact_json, scrub, scrub_quoted
from .utils import error_text

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


#: The job that links papers. Its stored name is that of the scan it began as: the table's CHECK allows three names,
#: and a new one would be a schema change.
LINKS_JOB = "auto_relate"


def submit_job(
    conn: sqlite3.Connection,
    paper_id: int,
    job_type: str,
    params: dict[str, Any] | None = None,
) -> int:
    """Insert a pending job row, wake the worker, return job_id.

    If a pending/running job already exists for the same (paper_id, job_type),
    returns the existing job_id instead of creating a duplicate. A links job is always a new one: the pass
    under way may have read the paper before the change that asks for it, and one pass answers all that wait.
    """
    params_json = json.dumps(redact_json(params or {}), sort_keys=True)

    # Extract DB path from connection so the worker uses the same database
    db_path = _get_db_path(conn)

    existing = conn.execute(
        "SELECT id FROM jobs WHERE paper_id = ? AND job_type = ? AND params = ? AND status IN ('pending', 'running')"
        " AND job_type <> ?",
        (paper_id, job_type, params_json, LINKS_JOB),
    ).fetchone()
    if existing:
        _ensure_worker_running(db_path)
        return existing["id"]

    cursor = conn.execute(
        "INSERT INTO jobs (paper_id, job_type, params) VALUES (?, ?, ?)",
        (paper_id, job_type, params_json),
    )
    conn.commit()
    job_id = cursor.lastrowid
    if job_id is None:
        raise ExtractionError("INSERT did not produce a row id for the new job")
    _ensure_worker_running(db_path)
    return job_id


def get_job(conn: sqlite3.Connection, job_id: int) -> dict[str, Any] | None:
    """Read a single job row."""
    row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        return None
    return dict(row)


def list_jobs(
    conn: sqlite3.Connection,
    status: str | None = None,
    paper_id: int | None = None,
) -> list[dict[str, Any]]:
    """List jobs with optional filters."""
    clauses: list[str] = []
    params: list[Any] = []
    if status is not None:
        clauses.append("status = ?")
        params.append(status)
    if paper_id is not None:
        clauses.append("paper_id = ?")
        params.append(paper_id)

    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    query = f"SELECT * FROM jobs{where} ORDER BY created_at DESC"  # noqa: S608  # trusted internal identifier, not user input
    rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------


class _JobWorker:
    """Singleton daemon thread that processes jobs sequentially."""

    def __init__(self) -> None:
        self._thread: threading.Thread | None = None
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._stop_flag = False
        self._db_path: Path | None = None

    def start(self, db_path: Path | None = None) -> None:
        with self._lock:
            if db_path is not None:
                self._db_path = db_path
            if self._thread is not None and self._thread.is_alive():
                self._event.set()
                return
            self._stop_flag = False
            self._thread = threading.Thread(target=self._run, daemon=True, name="job-worker")
            self._thread.start()

    def stop(self, timeout: float | None = 10) -> None:
        """Signal the worker to stop and wait for it, at most *timeout* seconds (``None``: until it exits)."""
        self._stop_flag = True
        self._event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)
            self._thread = None

    def reset(self) -> None:
        """Stop and clear state — for test isolation."""
        self.stop()
        self._stop_flag = False

    def notify(self) -> None:
        self._event.set()

    def _run(self) -> None:
        args = (self._db_path,) if self._db_path is not None else ()
        conn = get_connection(*args)
        init_schema(conn)
        conn.execute("PRAGMA busy_timeout=5000")

        # Crash recovery: reset stale running jobs
        conn.execute("UPDATE jobs SET status = 'pending', started_at = NULL WHERE status = 'running'")
        conn.commit()
        logger.info("Job worker started (crash recovery applied)")

        while not self._stop_flag:
            try:
                self._tick(conn)
            except Exception:
                logger.exception("Unexpected error in job worker loop")

    def _tick(self, conn: sqlite3.Connection) -> None:
        """Process one job or sleep.

        What a job leaves uncommitted commits with its completion, is rolled back before its failure is recorded
        (#643), and is never committed by its progress reports. A unit the job commits itself stays.
        """
        # Atomic claim: UPDATE ... RETURNING
        row = conn.execute(
            "UPDATE jobs SET status = 'running', started_at = datetime('now')"
            " WHERE id = ("
            "   SELECT id FROM jobs WHERE status = 'pending'"
            "   ORDER BY created_at LIMIT 1"
            " ) RETURNING *"
        ).fetchone()
        conn.commit()

        if row is None:
            self._event.wait(timeout=5.0)
            self._event.clear()
            return

        job = dict(row)
        job_id = job["id"]
        logger.info("Job %d started: %s for paper %d", job_id, job["job_type"], job["paper_id"])

        # Build throttled progress callback
        _progress_counter = 0

        def on_progress(msg: str) -> None:
            nonlocal _progress_counter
            _progress_counter += 1
            # Throttle: write every 5th call, or on phase transitions (non-"chunk" messages)
            if _progress_counter % 5 != 0 and msg.startswith("chunk "):
                return
            # Inside the job's open transaction the row rides with it: committing here would store the job's writes.
            opened = not conn.in_transaction
            conn.execute("UPDATE jobs SET progress = ? WHERE id = ?", (scrub(msg), job_id))
            if opened:
                conn.commit()

        try:
            # Verify paper still exists
            paper = conn.execute("SELECT id FROM papers WHERE id = ?", (job["paper_id"],)).fetchone()
            if paper is None:
                raise ValueError(f"Paper {job['paper_id']} no longer exists")

            result = self._dispatch(conn, job, on_progress)
            conn.execute(
                "UPDATE jobs SET status = 'completed', result = ?, completed_at = datetime('now') WHERE id = ?",
                (json.dumps(redact_json(result)), job_id),
            )
            conn.commit()
            logger.info("Job %d completed", job_id)
        except ExtractionError as exc:
            conn.rollback()  # what the job left uncommitted must not commit with its failure (#643)
            detail = scrub(error_text(exc))  # a stored, caller-visible error never quotes httpx (#662)
            # Preserve structured error data (per-chunk failures, raw LLM output)
            result_data: dict[str, Any] = {"error": detail}
            if exc.errors:
                result_data["errors"] = exc.errors
            if exc.raw:
                result_data["raw"] = exc.raw
            conn.execute(
                "UPDATE jobs SET status = 'failed', error = ?, result = ?, completed_at = datetime('now') WHERE id = ?",
                (detail, json.dumps(redact_json(result_data, scrub_quoted)), job_id),
            )
            conn.commit()
            logger.error("Job %d failed: %s", job_id, detail)
        except Exception as exc:
            conn.rollback()  # as above (#643)
            detail = scrub(error_text(exc))  # as above (#662)
            conn.execute(
                "UPDATE jobs SET status = 'failed', error = ?, completed_at = datetime('now') WHERE id = ?",
                (detail, job_id),
            )
            conn.commit()
            logger.error("Job %d failed: %s", job_id, detail)

    def _dispatch(
        self,
        conn: sqlite3.Connection,
        job: dict[str, Any],
        on_progress: Callable[[str], None],
    ) -> dict[str, Any]:
        params = json.loads(job["params"])

        if job["job_type"] == "extract_structure":
            from .extraction import extract_structure

            return extract_structure(
                conn,
                job["paper_id"],
                on_progress=on_progress,
                max_workers=params.get("max_workers", 1),
            )
        elif job["job_type"] == "extract_figures":
            from .vision import extract_figures

            return extract_figures(
                conn,
                job["paper_id"],
                pages=params.get("pages"),
                confirmed=True,
                on_progress=on_progress,
            )
        elif job["job_type"] == LINKS_JOB:
            from .auto_relate import auto_relate, is_enabled
            from .links import link_citations

            # One pass covers every paper, so it answers the jobs that wait as it begins, and no later one: it may have
            # read before the change that asks for that one. The similarity scan is per paper: while it is on, each job
            # runs.
            answered = (
                []
                if is_enabled(conn)
                else conn.execute(
                    "SELECT id FROM jobs WHERE job_type = ? AND status = 'pending'", (LINKS_JOB,)
                ).fetchall()
            )
            result = link_citations(conn) | auto_relate(
                conn,
                job["paper_id"],
                on_progress=on_progress,
                only_compare_higher=params.get("only_compare_higher", False),
            )
            conn.executemany(
                "UPDATE jobs SET status = 'completed', result = ?, completed_at = datetime('now') WHERE id = ?",
                [(json.dumps({"done_by_job": job["id"]}), row["id"]) for row in answered],
            )
            return result
        else:
            raise ValueError(f"Unknown job type: {job['job_type']}")


_worker = _JobWorker()


def _get_db_path(conn: sqlite3.Connection) -> Path | None:
    """Extract the database file path from a connection."""
    row = conn.execute("PRAGMA database_list").fetchone()
    if row and row["file"]:
        return Path(row["file"])
    return None


def _ensure_worker_running(db_path: Path | None = None) -> None:
    _worker.start(db_path=db_path)


def shutdown_worker() -> None:
    """Stop this process's worker and wait until it exits: its running job ends normally, pending ones stay pending.

    The entry points call it before they release the store lock, so the lock is never free while this process can
    still write (#596).
    """
    _worker.stop(timeout=None)


def get_worker() -> _JobWorker:
    """Expose worker for test isolation."""
    return _worker
