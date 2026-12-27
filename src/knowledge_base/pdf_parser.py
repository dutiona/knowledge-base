"""Parse a PDF in child processes that a memory ceiling and a time limit bound (#687).

pymupdf4llm keeps about 20 MB a page until its call returns, so a document is parsed a slice of pages at a time, each
slice in its own child, and a slice over the ceiling again in two halves (#696). The limits are enforced from this
side: MuPDF holds the GIL, so a thread of the child could not run, and macOS ignores ``RLIMIT_AS``. The calling
process never loads the parser.

``python -m knowledge_base.pdf_parser`` is the child.
"""

from __future__ import annotations

import ctypes
import json
import logging
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, cast

from .exceptions import PdfParseError

logger = logging.getLogger(__name__)

PAGES_PER_CHILD = 20
MEMORY_LIMIT_MB = 3072
TIME_LIMIT_S = 600  # a slice of OCR pages can take minutes

_POLL_S = 0.05
_EXIT_GRACE_S = 5
_RUSAGE_INFO_V0 = 0
_PHYS_FOOTPRINT = 9  # index in rusage_info_v0 read as uint64: a 16-byte uuid, then ri_phys_footprint is the 8th field

# FastMCP runs tool calls in threads: the ceiling bounds the host only while one child runs at a time.
_one_child = threading.Lock()


def parse_pdf(path: Path, image_dir: Path | None = None) -> list[tuple[int | None, str]]:
    """The ``(page number, markdown)`` of every page of *path*, its figures written to *image_dir*.

    When pymupdf4llm is missing or refuses the document, every page is its flat text instead, numbered ``None``.
    Raises :class:`PdfParseError`, naming the file, when a single page breaks the memory limit, a slice breaks the
    time limit or the parser fails.
    """
    earlier = _files(image_dir)
    pages: list[tuple[int | None, str]] = []
    mode, slices = "markdown", [(0, PAGES_PER_CHILD)]  # a stack of (first page, page count), the next slice last
    while slices:
        first, count = slices.pop()
        part = _run_child(path, mode, first, count, image_dir)
        if "over_memory" in part:
            held, half = part["held"], part["held"] // 2
            if half == 0:
                raise PdfParseError(part["over_memory"])
            logger.warning("%s: parsing its %d pages again in two halves", part["over_memory"], held)
            slices += [(first + half, held - half), (first, half)]
            continue
        if "refusal" in part:
            logger.warning("pymupdf4llm failed (%s), falling back to flat extraction", part["refusal"])
            _remove_new_files(image_dir, earlier)  # flat text refers to no figure
            pages, mode, slices = [], "flat", [(0, PAGES_PER_CHILD)]
            continue
        pages += [(number, text) for number, text in part["pages"]]
        if not slices and first + count < part["page_count"]:
            slices.append((first + count, PAGES_PER_CHILD))
    return pages


def _files(directory: Path | None) -> set[Path]:
    return set(directory.iterdir()) if directory is not None and directory.is_dir() else set()


def _remove_new_files(directory: Path | None, earlier: set[Path]) -> None:
    for file in _files(directory) - earlier:
        file.unlink()


def _run_child(path: Path, mode: str, first: int, count: int, image_dir: Path | None) -> dict[str, Any]:
    """Parse the *count* pages of *path* from the 0-based page *first*, fewer at its end, in one watched child.

    A child over the memory limit gives ``over_memory``, the error, and ``held``, the pages of its slice: 0 when it
    died before it could tell.
    """
    where = f"{path}: the slice of the PDF from page {first + 1}"
    with _one_child, tempfile.TemporaryDirectory(prefix="kb-pdf-") as tmp:
        out, held, err = (Path(tmp) / name for name in ("pages.json", "pages.held", "stderr"))
        # -P keeps the working directory off the child's import path.
        argv = [sys.executable, "-P", "-m", __name__, mode, str(path), str(first), str(count), str(out)]
        if image_dir is not None:
            argv.append(str(image_dir))
        figures = _files(image_dir)
        with err.open("wb") as stderr:
            child = subprocess.Popen(  # noqa: S603  # trusted argv, no shell
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr
            )
        try:
            broken = _watch(child)
        finally:
            child.kill()
            child.wait()
        if broken == "memory":
            _remove_new_files(image_dir, figures)
            pages = int(held.read_text() or 0) if held.exists() else 0
            if pages == 1:
                where = f"{path}: page {first + 1} of the PDF"
            error = f"{where} exceeded the parser's memory limit of {MEMORY_LIMIT_MB} MB"
            return {"over_memory": error, "held": pages}
        if broken is not None:
            raise PdfParseError(f"{where} {broken}")
        if child.returncode != 0:
            said = err.read_text(errors="replace").strip().splitlines()
            raise PdfParseError(f"{where} failed: {said[-1] if said else f'the parser exited {child.returncode}'}")
        return json.loads(out.read_text())


def _watch(child: subprocess.Popen) -> str | None:
    """Wait for *child* to exit; what it did wrong if it must be killed instead, ``memory`` for the memory limit."""
    deadline = time.monotonic() + TIME_LIMIT_S
    while child.poll() is None:
        used = _memory_mb(child.pid)
        if used is None:  # it is exiting, or nothing bounds it
            try:
                child.wait(timeout=_EXIT_GRACE_S)
            except subprocess.TimeoutExpired:
                return "cannot be bounded: the parser's memory is unreadable"
        elif used > MEMORY_LIMIT_MB:
            return "memory"
        elif time.monotonic() > deadline:
            # Not retried in halves: the time is spent, and a parser that hangs would hang in each of them.
            return f"exceeded the parser's time limit of {TIME_LIMIT_S} s"
        time.sleep(_POLL_S)
    return None


def _memory_mb(pid: int) -> float | None:
    """What *pid* costs the host, compressed and swapped pages included; None when it cannot be read."""
    if sys.platform == "darwin":
        info = (ctypes.c_uint64 * 16)()
        libproc = ctypes.CDLL("/usr/lib/libproc.dylib")
        if libproc.proc_pid_rusage(pid, _RUSAGE_INFO_V0, ctypes.byref(info)) != 0:
            return None
        return info[_PHYS_FOOTPRINT] / 2**20
    try:
        lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    except OSError:
        return None
    kib = [int(line.split()[1]) for line in lines if line.startswith(("VmRSS:", "VmSwap:"))]
    return sum(kib) / 2**10 if kib else None  # a zombie has neither line


def _markdown_pages(path: str, wanted: range, image_dir: str | None) -> list[tuple[int, str]]:
    import pymupdf4llm

    if image_dir:
        Path(image_dir).mkdir(parents=True, exist_ok=True)
        # pymupdf4llm names an image in the text by its path from the working folder. From the image folder that is the
        # file's name alone, so neither the cut of the text nor the text tells where this machine keeps its data (#728).
        path = str(Path(path).resolve())
        os.chdir(image_dir)
    # With page_chunks=True, to_markdown returns a list of per-page dicts
    # (the stub annotates it as str), so narrow to the documented shape.
    chunks = cast(
        "list[dict[str, Any]]",
        pymupdf4llm.to_markdown(
            path,
            pages=list(wanted),
            write_images=image_dir is not None,
            image_path="." if image_dir else "",
            image_format="png",
            page_chunks=True,
            force_text=True,
        ),
    )
    pages = []
    for index, chunk in zip(wanted, chunks, strict=True):
        meta = chunk.get("metadata", {})
        pages.append((meta.get("page_number") or meta.get("page") or index + 1, chunk["text"]))
    return pages


def main() -> None:
    # The kernel ends this process at the limit even when the parent that watches it is gone.
    signal.alarm(TIME_LIMIT_S + 5)
    mode, path, first, count, out, *image_dir = sys.argv[1:]

    import fitz  # pymupdf

    with fitz.open(path) as doc:
        page_count = doc.page_count
        wanted = range(int(first), min(int(first) + int(count), page_count))
        # The parent splits a slice it kills by this count.
        Path(out).with_suffix(".held").write_text(str(len(wanted)))
        flat = [(None, doc[i].get_text()) for i in wanted] if mode == "flat" else []
    result: dict[str, Any] = {"page_count": page_count, "pages": flat}
    if mode == "markdown" and wanted:
        try:
            result["pages"] = _markdown_pages(path, wanted, image_dir[0] if image_dir else None)
        except (ImportError, RuntimeError, OSError) as exc:
            result = {"refusal": f"{type(exc).__name__}: {exc}"}
    Path(out).write_text(json.dumps(result))


if __name__ == "__main__":
    main()
