"""Parse a PDF in child processes that a memory ceiling and a time limit bound (#687).

pymupdf4llm keeps about 20 MB a page until its call returns, so a document is parsed a slice of pages at a time, each
slice in its own child, and a slice over a limit again in two halves (#696, #818). The limits are enforced from this
side: MuPDF holds the GIL, so a thread of the child could not run, and macOS ignores ``RLIMIT_AS``. The calling
process never loads the parser.

``python -m knowledge_base.pdf_parser`` is the child.
"""

from __future__ import annotations

import ctypes
import json
import logging
import math
import os
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, cast

from .chunking import IMAGE_REF_RE
from .exceptions import PdfParseError

logger = logging.getLogger(__name__)

PAGES_PER_CHILD = 20
MEMORY_LIMIT_MB = 3072
TIME_LIMIT_S = 600  # a slice of OCR pages can take minutes
LEAST_TIME_S = 30.0  # half of a slow slice gets half its time, never less than this
MOST_UNPARSED_PAGES = 3
MOST_LOST_S = 4 * TIME_LIMIT_S  # in killed slices: pages far apart cost a full descent of halves each
LEAST_TYPE_PT = 2.0  # smaller type is not read on paper: the cells of a heat map, say
LEAST_OWN_LETTERS = 200  # letters and digits in a page's own text, to tell that the parser dropped it
LEAST_SHARE_PARSED = 0.1  # of those letters; a page of formulas gives 0.11 (#866)

_POLL_S = 0.05
_EXIT_GRACE_S = 5
_RUSAGE_INFO_V0 = 0
_PHYS_FOOTPRINT = 9  # index in rusage_info_v0 read as uint64: a 16-byte uuid, then ri_phys_footprint is the 8th field

# FastMCP runs tool calls in threads: the ceiling bounds the host only while one child runs at a time.
_one_child = threading.Lock()


def parse_pdf(
    path: Path, image_dir: Path | None = None, unparsed: dict[int, int] | None = None
) -> list[tuple[int | None, str]]:
    """The ``(page number, markdown)`` of every page of *path*, its figures written to *image_dir*.

    A slice over a limit is parsed again in two halves, down to one page; a page that breaks a limit alone gives its
    flat text instead, and *unparsed* takes its number and how many pieces of that text were left out as too small to
    read (#818). So does a page of whose own text the parser gives next to nothing, such as a scan with a visible stamp
    over its hidden text (#866). When pymupdf4llm is missing or refuses the document, every page is its flat text,
    numbered ``None``.
    Raises :class:`PdfParseError`, naming the file, when the parser fails, when no page can be parsed or more than
    ``MOST_UNPARSED_PAGES`` cannot, and when the killed slices have cost more than ``MOST_LOST_S``.
    """
    earlier = _files(image_dir)
    pages: list[tuple[int | None, str]] = []
    given_up: dict[int, int] = {}
    dropped: dict[int, int] = {}
    lost = 0.0
    # A stack of (first page, page count, time limit), the next slice last.
    mode, slices = "markdown", [(0, PAGES_PER_CHILD, float(TIME_LIMIT_S))]
    while slices:
        first, count, limit = slices.pop()
        started = time.monotonic()
        part = _run_child(path, mode, first, count, image_dir, limit)
        if "over" in part:
            lost += time.monotonic() - started
            held, half = part["held"], part["held"] // 2
            # The flat text of a whole document is halved on memory too, but gives up no page and gets no second time.
            last_resort = mode == "flat" and (part["slow"] or not half)
            if last_resort or not held or len(given_up) + 1 == part["page_count"]:
                raise _refused(part["over"], given_up)
            if lost > MOST_LOST_S:
                raise _refused(f"{part['over']}, and {lost:.0f} s went to slices that broke a limit", given_up)
            if half:
                logger.warning("%s: parsing its %d pages again in two halves", part["over"], held)
                if part["slow"]:
                    limit = max(LEAST_TIME_S, limit / 2)
                slices += [(first + half, held - half, limit), (first, half, limit)]
                continue
            if len(given_up) == MOST_UNPARSED_PAGES:
                raise _refused(part["over"], given_up)
            logger.warning("%s: taking its flat text", part["over"])
            part = _run_child(path, "readable", first, 1, None, TIME_LIMIT_S)
            if "over" in part:
                raise _refused(part["over"], given_up)
            given_up[first + 1] = part["left_out"]
        if "refusal" in part:
            logger.warning("pymupdf4llm failed (%s), falling back to flat extraction", part["refusal"])
            _remove_new_files(image_dir, earlier)  # flat text refers to no figure
            given_up.clear()  # nothing is left out of the flat text of a whole document
            dropped.clear()
            pages, mode, slices = [], "flat", [(0, PAGES_PER_CHILD, float(TIME_LIMIT_S))]
            continue
        pages += [(number, text) for number, text in part["pages"]]
        dropped |= {int(number): left_out for number, left_out in part.get("dropped", {}).items()}
        if not slices and first + count < part["page_count"]:
            slices.append((first + count, PAGES_PER_CHILD, float(TIME_LIMIT_S)))
    if unparsed is not None:
        unparsed.update(sorted((given_up | dropped).items()))
    return pages


def _refused(error: str, given_up: dict[int, int]) -> PdfParseError:
    before = f"; pages {', '.join(map(str, given_up))} had broken a limit before" if given_up else ""
    return PdfParseError(error + before)


def _files(directory: Path | None) -> set[Path]:
    return set(directory.iterdir()) if directory is not None and directory.is_dir() else set()


def _remove_new_files(directory: Path | None, earlier: set[Path]) -> None:
    for file in _files(directory) - earlier:
        file.unlink()


def _run_child(path: Path, mode: str, first: int, count: int, image_dir: Path | None, limit: float) -> dict[str, Any]:
    """Parse the *count* pages of *path* from the 0-based page *first*, fewer at its end, in one watched child.

    A child over the memory limit or its time *limit* gives ``over``, the error, ``slow``, whether it was the time,
    ``held``, the pages of its slice, and ``page_count``, the document's: both 0 when it died before it could tell.
    """
    where = f"{path}: the slice of the PDF from page {first + 1}"
    with _one_child, tempfile.TemporaryDirectory(prefix="kb-pdf-") as tmp:
        out, held, err = (Path(tmp) / name for name in ("pages.json", "pages.held", "stderr"))
        # -P keeps the working directory off the child's import path.
        argv = [sys.executable, "-P", "-m", __name__, mode, str(path), str(first), str(count), str(limit), str(out)]
        if image_dir is not None:
            argv.append(str(image_dir))
        figures = _files(image_dir)
        with err.open("wb") as stderr:
            child = subprocess.Popen(  # noqa: S603  # trusted argv, no shell
                argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=stderr
            )
        try:
            broken = _watch(child, limit)
        finally:
            child.kill()
            child.wait()
        if broken in ("memory", "time"):
            _remove_new_files(image_dir, figures)
            told = held.read_text().split() if held.exists() else []
            pages, page_count = map(int, told) if len(told) == 2 else (0, 0)
            if pages == 1:
                where = f"{path}: page {first + 1} of the PDF"
            what = f"memory limit of {MEMORY_LIMIT_MB} MB" if broken == "memory" else f"time limit of {limit:g} s"
            error = f"{where} exceeded the parser's {what}"
            return {"over": error, "slow": broken == "time", "held": pages, "page_count": page_count}
        if broken is not None:
            raise PdfParseError(f"{where} {broken}")
        if child.returncode != 0:
            said = err.read_text(errors="replace").strip().splitlines()
            raise PdfParseError(f"{where} failed: {said[-1] if said else f'the parser exited {child.returncode}'}")
        return json.loads(out.read_text())


def _watch(child: subprocess.Popen, limit: float) -> str | None:
    """Wait for *child* to exit; what it did wrong if it must be killed instead, ``memory`` or ``time`` for a limit."""
    deadline = time.monotonic() + limit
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
            return "time"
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


def _put_back(page: Any, parsed: str) -> tuple[str, int] | None:
    """The ``_readable`` text of *page* with the images of its *parsed* text, when that gives next to none of it."""

    def letters(text: str) -> int:
        return sum(map(str.isalnum, text))

    # The address of a link or an image is no text; a DOI can hold parentheses of its own.
    given = letters(re.sub(r"\]\((?:[^()]|\([^()]*\))*\)", "]", parsed))
    if given >= LEAST_SHARE_PARSED * letters(page.get_text()):
        return None
    text, left_out = _readable(page)
    own = letters(text)  # without the type that nobody reads: the parser may leave out the cells of a heat map
    if own < LEAST_OWN_LETTERS or given >= LEAST_SHARE_PARSED * own:
        return None
    return "\n\n".join([text, *(match.group(0) for match in IMAGE_REF_RE.finditer(parsed))]), left_out


def _readable(page: Any) -> tuple[str, int]:
    """The text of *page* set in type of ``LEAST_TYPE_PT`` or more, and how many pieces of text are smaller."""
    import fitz  # pymupdf

    blocks, left_out = [], 0
    for block in page.get_text("dict", flags=fitz.TEXTFLAGS_TEXT)["blocks"]:  # as get_text() reads it, no image
        lines = []
        for line in block.get("lines", []):
            spans = line["spans"]
            left_out += sum(span["size"] < LEAST_TYPE_PT and bool(span["text"].strip()) for span in spans)
            # A space can be a span of its own, in any size: without it two words become one.
            kept = [span["text"] for span in spans if span["size"] >= LEAST_TYPE_PT or not span["text"].strip()]
            if text := "".join(kept).strip():
                lines.append(text)
        if lines:
            blocks.append("\n".join(lines))
    return "\n\n".join(blocks), left_out


def main() -> None:
    mode, path, first, count, limit, out, *image_dir = sys.argv[1:]
    # The kernel ends this process at the limit even when the parent that watches it is gone.
    signal.alarm(math.ceil(float(limit)) + 5)

    import fitz  # pymupdf

    with fitz.open(path) as doc:
        page_count = doc.page_count
        wanted = range(int(first), min(int(first) + int(count), page_count))
        # The parent splits a slice it kills by the first count, and knows the last page of a document by the second.
        told = Path(out).with_suffix(".told")
        told.write_text(f"{len(wanted)} {page_count}")
        told.replace(Path(out).with_suffix(".held"))  # whole or not at all: it may be killed at any moment
        flat = [(None, doc[i].get_text()) for i in wanted] if mode == "flat" else []
        result: dict[str, Any] = {"page_count": page_count, "pages": flat}
        if mode == "readable":
            text, result["left_out"] = _readable(doc[wanted[0]])
            result["pages"] = [(wanted[0] + 1, text)]
        if mode == "markdown" and wanted:
            try:
                pages = _markdown_pages(path, wanted, image_dir[0] if image_dir else None)
                result["dropped"] = {}
                for at, (index, (number, text)) in enumerate(zip(wanted, pages, strict=True)):
                    try:
                        own = _put_back(doc[index], text)
                    except RuntimeError:  # MuPDF cannot read it: the page stays as parsed
                        continue
                    if own:
                        pages[at] = (number, own[0])
                        result["dropped"][number] = own[1]
                result["pages"] = pages
            except (ImportError, RuntimeError, OSError) as exc:
                result = {"refusal": f"{type(exc).__name__}: {exc}"}
    Path(out).write_text(json.dumps(result))


if __name__ == "__main__":
    main()
