"""Pure chunking functions for text, markdown, and Python source code.

All functions in this module are stateless and have no database or I/O
dependencies.  They accept text and return structured chunk data.
"""

from __future__ import annotations

import ast
import re
from bisect import bisect_right
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from .redact import link_extents

__all__ = [
    "CHUNK_OVERLAP",
    "CHUNK_SIZE",
    "IMAGE_REF_RE",
    "chunk_by_section",
    "chunk_markdown",
    "chunk_python_ast",
    "chunk_text",
    "heading_level",
    "pages_for_range",
    "sanitize_image_refs",
]

CHUNK_SIZE = 1000  # characters
CHUNK_OVERLAP = 200

# ---------------------------------------------------------------------------
# Compiled regex patterns
# ---------------------------------------------------------------------------

_HEADING_RE = re.compile(r"^(#{1,6}) ", re.MULTILINE)
_HEADING_LINE_RE = re.compile(r"^#{1,6} .*\n?", re.MULTILINE)
_TABLE_LINE_RE = re.compile(r"^\|.*\|", re.MULTILINE)
_TABLE_RE = re.compile(r"(?:^\|.*\|.*(?:\n|\Z))+", re.MULTILINE)
_SEPARATOR_RE = re.compile(r"\|[\s:|-]*-[\s:|-]*")
_TABLE_NUMBER = r"[A-Z]{0,2}[.-]?\d+(?:[.-]\d+)*[a-z]?"
# "Table 3: ...", "**TABLE IV** ...", "Tab. 2.1 : ...", "Table1 ...", "- Table 3: ..."; "Table 3 shows" is a sentence.
_TABLE_TITLE_RE = re.compile(
    rf"(?:(?:[-*+]|\d+[.)])\s+)?[*_~`]*(?:(?i:table|tableau)\s+[*_~`]*(?>{_TABLE_NUMBER}|[A-Z]+)"
    rf"|(?i:table|tableau)[*_~`]*(?>{_TABLE_NUMBER})|(?i:tab)\.\s*[*_~`]*(?>{_TABLE_NUMBER}|[IVXLC]+))"
    r"(?![A-Za-z\d,]|[*_~`]*\s+[a-z])(?=\W*\w)"
)
# "TABLE III" alone: the next paragraph is what it says (#841).
_TABLE_NUMBER_RE = re.compile(rf"[*_~`]*(?i:table|tableau|tab\.)\s*[*_~`]*(?:{_TABLE_NUMBER}|[IVXLC]+)[*_~`.:]*")
_TITLE_TEXT_MAX_CHARS = 300
_FIGURE_RE = re.compile(r"\W*(?i:figure|fig\.)")
# What a table's label is told by (#819): see _is_label and _running_lines.
_EMPHASIS_RE = re.compile(r"[*_~`]+")
_NO_LABEL_RE = re.compile(
    r"\s*(?:#|\||!\[|```|~~~|[-*+]\s|\d+[.)]\s|>|<|\*\*-----|[*_]*(?i:sources?|notes?)[*_]*\s*[:.])"
)
_LABEL_MAX_CHARS = 100
_RUNNING_MAX_CHARS = 120
_RUNNING_PAGES = 3
IMAGE_REF_RE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")

_SECTION_HEADING_RE = re.compile(r"^(#{1,2}) ", re.MULTILINE)
_SUBSECTION_HEADING_RE = re.compile(r"^(###) ", re.MULTILINE)
# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------


def heading_level(section: str) -> int | None:
    """Return heading level (1-6) of a section's first line, or None."""
    m = _HEADING_RE.match(section)
    return len(m.group(1)) if m else None


def pages_for_range(start: int, end: int, page_map: dict[int, int]) -> list[int]:
    """Look up which pages a char range [start, end) spans."""
    if not page_map:
        return []
    import bisect

    offsets = sorted(page_map.keys())
    pages: list[int] = []
    idx = bisect.bisect_right(offsets, start) - 1
    if idx < 0:
        idx = 0
    for i in range(idx, len(offsets)):
        off = offsets[i]
        if off >= end:
            break
        next_off = offsets[i + 1] if i + 1 < len(offsets) else float("inf")
        if next_off > start:
            pages.append(page_map[off])
    return pages


def sanitize_image_refs(text: str, image_dir: Path | None = None) -> str:
    """Replace absolute image paths with basenames in ![](…) refs."""

    def _replace(m: re.Match) -> str:
        alt, path_str = m.group(1), m.group(2)
        basename = Path(path_str).name
        if image_dir and not (image_dir / basename).exists():
            return m.group(0)  # keep original if file not found
        return f"![{alt}]({basename})"

    return IMAGE_REF_RE.sub(_replace, text)


# ---------------------------------------------------------------------------
# Fixed-size chunking
# ---------------------------------------------------------------------------


def chunk_text(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    return [chunk for _, chunk in _windows(text, size, overlap)]


def _windows(text: str, size: int, overlap: int) -> list[tuple[int, str]]:
    """The fixed-size chunks of *text*, each with its place in it."""
    if size <= 0:
        size = CHUNK_SIZE
    if overlap >= size:
        overlap = 0
    if len(text) <= size:
        return [(0, text)] if text.strip() else []
    # A cut inside a link leaves a fragment that is no longer one, which redaction then reads as text (#592).
    links = link_extents(text)
    starts = [s for s, _ in links]

    def link_at(pos: int) -> tuple[int, int] | None:
        i = bisect_right(starts, pos) - 1
        return links[i] if i >= 0 and links[i][0] < pos < links[i][1] else None

    chunks = []
    start = 0
    while start < len(text):
        end = start + size
        if (cut := link_at(end)) is not None:
            # A link starting the window stretches it, but never past four windows: the per-chunk scrub keeps
            # that rare fragment safe, and an embedder may refuse a chunk the size of a whole huge URL.
            end = cut[0] if cut[0] > start else min(cut[1], start + 4 * size)
        chunk = text[start:end]
        if chunk.strip():
            chunks.append((start, chunk))
        if end >= len(text):
            break
        nxt = end - overlap
        if (cut := link_at(nxt)) is not None:
            nxt = cut[0]
        start = nxt if nxt > start else end
    return chunks


# ---------------------------------------------------------------------------
# Markdown-aware chunking
# ---------------------------------------------------------------------------


def _split_at_pattern(text: str, pattern: re.Pattern) -> list[tuple[str, int]]:
    """Split text at heading boundaries, returning (section_text, char_offset)."""
    raw = pattern.split(text)
    sections: list[tuple[str, int]] = []
    offset = 0

    if raw:
        preamble = raw[0]
        if preamble.strip():
            sections.append((preamble, 0))
        offset = len(preamble)

        i = 1
        while i < len(raw) - 1:
            hashes = raw[i]
            rest = raw[i + 1]
            section_text = hashes + " " + rest
            sections.append((section_text, offset))
            offset += len(section_text)
            i += 2

    return sections


def _paragraph_split(
    text: str,
    max_size: int,
    base_offset: int,
    page_map: dict[int, int],
    image_dir: Path | None,
    running: frozenset[str] | None,
) -> list[tuple[str, list[int]]]:
    """Split text at paragraph boundaries, respecting atomic tables.

    A table and its title or label, or a heading and what follows it, are never parted.
    """
    paragraphs: list[tuple[str, int]] = []  # (paragraph, char_offset), the blank ones left out
    offset = base_offset
    for para in text.split("\n\n"):
        if para.strip():
            before, at = paragraphs[-1] if paragraphs else ("", 0)
            if _is_split_title(before, para):
                paragraphs[-1] = (f"{before}\n\n{para}", at)
            else:
                paragraphs.append((para, offset))
        offset += len(para) + 2  # +2 for "\n\n"

    kinds: list[tuple[str, str]] = []
    for para, _ in paragraphs:
        body = "\n".join(line for line in para.strip().split("\n") if not _HEADING_RE.match(line)) or para
        kinds.append(("table" if _TABLE_LINE_RE.match(body) else "prose", body))
    joined = _join_table_titles(kinds, 0, running)

    units: list[tuple[str, int, int]] = []  # (text, start, end)
    glued = False  # to the paragraph before
    for i, (para, start) in enumerate(paragraphs):
        title_moved = not joined[i][1]
        title_below = title_moved and i > 0 and kinds[i - 1][0] == "table" and joined[i - 1][1].endswith(kinds[i][1])
        opened = bool(units) and len(units[-1][0]) < max_size and only_headings(units[-1][0])
        if glued or title_below or opened:
            units[-1] = (f"{units[-1][0]}\n\n{para}", units[-1][1], start + len(para))
        else:
            units.append((para, start, start + len(para)))
        glued = title_moved and not title_below

    chunks: list[tuple[str, int, int]] = []
    for unit, start, end in units:
        if chunks and len(chunks[-1][0]) + 2 + len(unit) <= max_size:
            chunks[-1] = (f"{chunks[-1][0]}\n\n{unit}", chunks[-1][1], end)
        else:
            chunks.append((unit, start, end))
    return [
        (sanitize_image_refs(chunk.strip(), image_dir), pages_for_range(start, end, page_map))
        for chunk, start, end in chunks
    ]


def _split_prose_table_segments(body_lines: list[str]) -> list[tuple[str, str]]:
    """Walk lines in order, grouping them into prose/table segments.

    Returns a list of ``(segment_type, segment_text)`` tuples where
    ``segment_type`` is ``"prose"`` or ``"table"``, preserving document order.
    """
    segments: list[tuple[str, str]] = []
    prose_buf: list[str] = []
    table_buf: list[str] = []
    in_table = False

    def flush_prose() -> None:
        if prose_buf:
            segments.append(("prose", "\n".join(prose_buf)))
            prose_buf.clear()

    def flush_table() -> None:
        if table_buf:
            segments.append(("table", "\n".join(table_buf)))
            table_buf.clear()

    for line in body_lines:
        if _TABLE_LINE_RE.match(line):
            if not in_table:
                flush_prose()
                in_table = True
            table_buf.append(line)
        else:
            if in_table:
                flush_table()
                in_table = False
            prose_buf.append(line)
    flush_prose()
    flush_table()
    return segments


def tables(text: str) -> Iterator[tuple[int, list[str]]]:
    """Each Markdown table of *text* that has rows: its start, and its lines, the header and the separator first."""
    for run in _TABLE_RE.finditer(text):
        lines = re.findall(r".+\n?", run.group())  # splitlines also ends a line at a damaged character
        if len(lines) > 2 and _SEPARATOR_RE.fullmatch(lines[1]):
            yield run.start(), lines


def _bare(line: str) -> str:
    """*line* without its emphasis marks, its white space collapsed."""
    return " ".join(_EMPHASIS_RE.sub("", line).split())


def _shape(line: str) -> str:
    """What a running line keeps from page to page: its words, each number, a Roman one too, as ``#``."""
    return re.sub(r"\d+|\b[ivxlcdm]+\b", "#", _bare(line).lower())


def _running_lines(text: str, page_map: dict[int, int] | None) -> frozenset[str] | None:
    """The shapes of the running headers and footers of *text*; None without pages, where none can be told.

    A short line is one when it is among the first two or the last two paragraphs of three pages, or of every page of
    a shorter document. On a single page nothing tells a header from a label, so each short line at its edge counts.
    """
    if not page_map:
        return None
    starts = sorted(page_map)
    pages_with: Counter[str] = Counter()
    for start, end in zip(starts, [*starts[1:], len(text)], strict=True):
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text[start:end]) if p.strip()]
        edges = {*paragraphs[:2], *paragraphs[-2:]}
        pages_with.update({_shape(p) for p in edges if "\n" not in p and len(_bare(p)) <= _RUNNING_MAX_CHARS})
    return frozenset(line for line, pages in pages_with.items() if pages >= min(_RUNNING_PAGES, len(starts)))


def _is_label(paragraph: str, running: frozenset[str]) -> bool:
    """Whether *paragraph*, right above a table, says what the table holds: short, no sentence, no running line, and no
    note or source, which belongs to the table above it."""
    line = paragraph.strip()
    bare = _bare(line)
    return (
        "\n" not in line
        and len(bare) <= _LABEL_MAX_CHARS
        and re.search(r"[^\W\d_]{3}", bare) is not None
        and not bare.rstrip(")]\"'”’»").endswith((".", ":", ";", ",", "!", "?"))
        and _NO_LABEL_RE.match(line) is None
        and re.fullmatch(r"(?i)[ivxlcdm]+", bare) is None
        and _shape(line) not in running
    )


def _is_split_title(number: str, text: str) -> bool:
    """Whether two paragraphs are a table's title: its *number* alone, then its *text*, which is short and no heading,
    list item, note, table, or caption of a figure."""
    return (
        _TABLE_NUMBER_RE.fullmatch(number.strip()) is not None
        and 0 < len(text.strip()) <= _TITLE_TEXT_MAX_CHARS
        and _NO_LABEL_RE.match(text) is None
        and _FIGURE_RE.match(text) is None
    )


def _title_at_end(text: str) -> tuple[str, str] | None:
    """What stands before the table title that ends *text*, and the title; None when *text* ends otherwise."""
    rest, _, last = text.rstrip().rpartition("\n\n")
    if _TABLE_TITLE_RE.match(last.lstrip()):
        return rest, last
    before, _, number = rest.rstrip().rpartition("\n\n")
    return (before, f"{number}\n\n{last}") if _is_split_title(number, last) else None


def _title_at_start(text: str) -> tuple[str, str] | None:
    """The table title that begins *text*, and what stands after it; None when *text* begins otherwise."""
    first, _, rest = text.strip().partition("\n\n")
    if _TABLE_TITLE_RE.match(first):
        return first, rest
    second, _, after = rest.lstrip("\n").partition("\n\n")
    return (f"{first}\n\n{second}", after) if _is_split_title(first, second) else None


def titled_tables(text: str) -> Iterator[tuple[int, list[str], str, bool]]:
    """Each table of ``tables``, with its title or label in this passage ("" for none) and whether that stands above it.

    As in ``_join_table_titles``, a title between two tables is the upper one's when that one has none above. Which
    lines run through the paper is not known here, so a label counts only as the first text of its section.
    """
    own = 0  # where the text that no table before has taken begins
    for start, lines in tables(text):
        end = start + sum(map(len, lines))
        above = text[own:start]
        if headings := list(_HEADING_LINE_RE.finditer(above)):
            above = above[headings[-1].end() :]
        found = _title_at_end(above)
        title = found[1].strip() if found else above.strip()
        own = end
        if found or _is_label(title, frozenset()):
            yield start, lines, title, True
        elif below := _title_at_start(text[end:]):
            place = _place(below[0], text, end)  # its two paragraphs may stand further apart in the text
            own = place[1] if place else end
            yield start, lines, below[0], False
        else:
            yield start, lines, "", False


def _join_table_titles(
    segments: list[tuple[str, str]], tiny: int, running: frozenset[str] | None
) -> list[tuple[str, str]]:
    """Move each table's title, right above or below it, into the table's segment.

    A title between two tables is the upper one's when that one has none yet. What the title leaves of its own segment
    goes with it when shorter than *tiny*: a page number or a running header is no passage. Without a title above it, a
    table takes the short label there (``_is_label``), when *running* tells the running lines from it.
    """
    joined: list[tuple[str, str]] = []
    untitled = False  # the segment before is a table without a title
    for kind, text in segments:
        labelled, title = False, ""
        if kind == "prose" and untitled:
            if found := _title_at_start(text):
                title, rest = found
                if len(rest) < tiny and _title_at_end(rest) is None:
                    title, rest = text.strip(), ""
                joined[-1] = ("table", f"{joined[-1][1]}\n\n{title}")
                text = rest
        elif kind == "table" and joined and joined[-1][0] == "prose":
            if found := _title_at_end(joined[-1][1]):
                rest, title = found
                if len(rest.strip()) < tiny:
                    title, rest = joined[-1][1].strip(), ""
                joined[-1] = ("prose", rest)
                text = f"{title.lstrip()}\n\n{text}"
            else:
                rest, _, title = joined[-1][1].rstrip().rpartition("\n\n")
                if running is not None and _is_label(title, running):
                    joined[-1] = ("prose", rest)
                    labelled = True
        untitled = kind == "table" and text.startswith("|")
        if labelled:
            text = f"{title.strip()}\n\n{text}"
        joined.append((kind, text))
    return joined


def _place(segment: str, text: str, at: int) -> tuple[int, int] | None:
    """Where *segment* begins and ends in *text*, from *at* on, or None when it is not there.

    Its paragraphs may stand further apart in *text*: a table kept with its title does not keep the blank lines.
    """
    begin = -1
    for paragraph in filter(None, map(str.strip, re.split(r"\n\s*\n", segment))):
        found = text.find(paragraph, at)
        if found < 0:
            return None
        begin, at = found if begin < 0 else begin, found + len(paragraph)
    return begin, at


def only_headings(text: str) -> bool:
    """Whether every line of *text* that is not blank is a heading."""
    return all(_HEADING_RE.match(line) for line in text.splitlines() if line.strip())


def chunk_markdown(
    text: str,
    max_chunk_size: int = CHUNK_SIZE,
    overlap: int = CHUNK_OVERLAP,
    page_map: dict[int, int] | None = None,
    image_dir: Path | None = None,
    unplaced: set[int] | None = None,
) -> list[tuple[str, list[int]]]:
    """Split markdown into chunks respecting structure boundaries.

    Returns list of (chunk_text, page_numbers). A chunk whose own place in the text is not known has the pages of its
    whole section, and its position in the list is added to *unplaced*.
    """
    if not text.strip():
        return []

    # Use finditer to get exact heading positions — no offset arithmetic needed
    heading_matches = list(_HEADING_RE.finditer(text))
    sections: list[tuple[str, int]] = []  # (section_text, char_offset)

    if heading_matches:
        # Text before the first heading (preamble)
        preamble = text[: heading_matches[0].start()]
        if preamble.strip():
            sections.append((preamble, 0))

        # Each heading runs from its match.start() to the next heading's start()
        for i, m in enumerate(heading_matches):
            end = heading_matches[i + 1].start() if i + 1 < len(heading_matches) else len(text)
            sections.append((text[m.start() : end], m.start()))
    else:
        # No headings — treat entire text as one section
        if text.strip():
            sections.append((text, 0))

    if not sections:
        # No headings at all — fall back to chunk_text
        chunks = chunk_text(text, max_chunk_size, overlap)
        pm = page_map or {}
        return [(sanitize_image_refs(c, image_dir), pages_for_range(0, len(text), pm)) for c in chunks]

    # Process sections: handle tables, oversized, and merging
    result: list[tuple[str, list[int]]] = []
    merge_buffer = ""
    merge_offset = 0
    merge_level: int | None = None
    pm = page_map or {}
    running = _running_lines(text, page_map)

    def _flush_buffer() -> None:
        nonlocal merge_buffer, merge_offset, merge_level
        if merge_buffer.strip():
            sanitized = sanitize_image_refs(merge_buffer.strip(), image_dir)
            pages = pages_for_range(merge_offset, merge_offset + len(merge_buffer), pm)
            result.append((sanitized, pages))
        merge_buffer = ""
        merge_level = None

    for section_text, sec_offset in sections:
        level = heading_level(section_text)

        # Check if this section should merge into the buffer
        if (
            merge_buffer
            and len(merge_buffer) + len(section_text) <= max_chunk_size
            and level is not None
            and merge_level is not None
            and level > merge_level  # strictly deeper
        ):
            merge_buffer += section_text
            continue

        # A heading with no text of its own opens this section's first passage: alone, it answers no search (#745).
        # A run of headings as long as a chunk is a contents page: a passage of its own.
        opening, start = "", sec_offset
        if merge_buffer and len(merge_buffer) < max_chunk_size and only_headings(merge_buffer):
            opening, start, merge_buffer = merge_buffer, merge_offset, ""
        elif merge_buffer:
            _flush_buffer()

        # Check if section fits in one chunk
        if len(section_text) <= max_chunk_size:
            # Start new merge buffer if section is tiny
            if len(section_text) < max_chunk_size // 4:
                merge_buffer = opening + section_text
                merge_offset = start
                merge_level = level
            else:
                sanitized = sanitize_image_refs((opening + section_text).strip(), image_dir)
                pages = pages_for_range(start, sec_offset + len(section_text), pm)
                result.append((sanitized, pages))
            continue

        # Oversized section — split carefully, preserving document order
        lines = section_text.split("\n")
        heading_line = opening + lines[0] if level is not None else ""
        body_lines = lines[1:] if heading_line else lines
        if not any(line.strip() for line in body_lines):  # a paragraph set as a heading is the text
            heading_line, body_lines = opening, lines
        body_at = 0 if body_lines is lines else len(lines[0]) + 1  # where the next segment begins, at the earliest

        # Walk lines in order, alternating between prose and table segments
        segments = _join_table_titles(_split_prose_table_segments(body_lines), max_chunk_size // 4, running)

        for seg_type, seg_text in segments:
            if not seg_text.strip():
                continue
            place = _place(seg_text, section_text, body_at)
            begin, body_at = place or (0, body_at)
            if seg_type == "table":
                pieces = [(seg_text, begin, body_at)]
            else:
                begin -= len(seg_text) - len(seg_text.lstrip())
                pieces = [
                    (piece, begin + at + len(piece) - len(piece.lstrip()), begin + at + len(piece.rstrip()))
                    for at, piece in _windows(seg_text, max_chunk_size, overlap)
                ]
            for piece, piece_from, piece_to in pieces:
                if place is None:  # never seen, but no reason to refuse a paper: the section's pages, and counted
                    piece_from, piece_to = 0, len(section_text)
                    if unplaced is not None:
                        unplaced.add(len(result))
                piece_from += sec_offset
                if heading_line:
                    piece, piece_from, heading_line = f"{heading_line}\n{piece}", start, ""
                pages = pages_for_range(piece_from, sec_offset + piece_to, pm)
                result.append((sanitize_image_refs(piece.strip(), image_dir), pages))

    # Flush remaining buffer
    _flush_buffer()

    return result


def chunk_by_section(
    text: str,
    max_section_size: int = 8000,
    page_map: dict[int, int] | None = None,
    image_dir: Path | None = None,
) -> list[tuple[str, list[int]]]:
    """Split markdown into section-level chunks for 32K-context embedding models.

    Primary split at H1/H2 headings. Oversized sections split at H3, then
    paragraph boundaries. No overlap between chunks.

    Returns list of (chunk_text, page_numbers) matching chunk_markdown signature.
    """
    if not text.strip():
        return []

    pm = page_map or {}
    running = _running_lines(text, page_map)

    # Split at H1/H2 boundaries
    sections = _split_at_pattern(text, _SECTION_HEADING_RE)

    # Oversized — try splitting at H3 boundaries
    parts: list[tuple[str, int]] = []
    for section_text, sec_offset in sections:
        if len(section_text.strip()) <= max_section_size:
            parts.append((section_text, sec_offset))
        else:
            subsections = _split_at_pattern(section_text, _SUBSECTION_HEADING_RE)
            parts.extend((sub_text, sec_offset + sub_offset) for sub_text, sub_offset in subsections)

    result: list[tuple[str, list[int]]] = []
    opening, start = "", 0
    for i, (part, offset) in enumerate(parts, 1):
        if not opening:
            start = offset
        opened = opening + part
        # A heading with no text of its own opens the next passage, as in chunk_markdown.
        if i < len(parts) and len(opened) < max_section_size and only_headings(opened):
            opening = opened
            continue
        opening = ""
        if len(part.strip()) <= max_section_size:
            sanitized = sanitize_image_refs(opened.strip(), image_dir)
            result.append((sanitized, pages_for_range(start, offset + len(part), pm)))
        else:
            # Still too large — paragraph fallback
            result.extend(_paragraph_split(opened, max_section_size, start, pm, image_dir, running))

    return result


# ---------------------------------------------------------------------------
# AST-aware Python chunking
# ---------------------------------------------------------------------------


def chunk_python_ast(source: str, max_chunk_chars: int = CHUNK_SIZE) -> list[dict]:
    """Split Python source into semantic chunks using the ast module.

    Returns list of dicts with keys: text, name, type, start_line, end_line.
    Oversized chunks (> max_chunk_chars) are split using fixed-size chunking.
    Returns empty list on syntax error (caller should fall back to fixed-size).
    """
    if not source.strip():
        return []

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return []

    lines = source.splitlines(keepends=True)
    chunks = []

    # Collect top-level node line ranges
    top_level_ranges: list[tuple[int, int, str, str]] = []  # (start, end, name, type)
    for node in ast.iter_child_nodes(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end_line = node.end_lineno or node.lineno
            top_level_ranges.append((node.lineno, end_line, node.name, "function"))
        elif isinstance(node, ast.ClassDef):
            end_line = node.end_lineno or node.lineno
            top_level_ranges.append((node.lineno, end_line, node.name, "class"))

    # Collect module-level code (lines not covered by any function/class)
    if top_level_ranges:
        covered = set()
        for start, end, _, _ in top_level_ranges:
            for i in range(start, end + 1):
                covered.add(i)

        module_lines = []
        for i, line in enumerate(lines, 1):
            if i not in covered:
                module_lines.append(line)

        module_text = "".join(module_lines).strip()
        if module_text:
            chunks.append(
                {
                    "text": module_text,
                    "name": "<module>",
                    "type": "module",
                    "start_line": 1,
                    "end_line": len(lines),
                }
            )

    # Add function/class chunks
    for start, end, name, node_type in top_level_ranges:
        text = "".join(lines[start - 1 : end]).rstrip()
        if text:
            chunks.append(
                {
                    "text": text,
                    "name": name,
                    "type": node_type,
                    "start_line": start,
                    "end_line": end,
                }
            )

    # Split oversized chunks to stay within embedding model token limits
    bounded = []
    for chunk in chunks:
        if len(chunk["text"]) <= max_chunk_chars:
            bounded.append(chunk)
        else:
            sub_texts = chunk_text(chunk["text"], size=max_chunk_chars)
            for i, sub in enumerate(sub_texts):
                bounded.append(
                    {
                        "text": sub,
                        "name": f"{chunk['name']}[{i}]",
                        "type": chunk["type"],
                        "start_line": chunk["start_line"],
                        "end_line": chunk["end_line"],
                    }
                )

    return bounded
