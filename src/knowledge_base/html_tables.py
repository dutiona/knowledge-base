"""HTML tables as Markdown tables, which the chunker keeps whole (#799)."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from typing import NamedTuple

# The innermost tables: the tags of one around them are left over, and no search runs past the next table.
_TABLE_RE = re.compile(r"<table\b(?:(?!<table\b).)*?</table\s*>", re.DOTALL | re.IGNORECASE)
_TABLE_TAG_RE = re.compile(r"</?table\b", re.IGNORECASE)
# A pipe with no backslash before it, or an even number of them, which leaves it unescaped.
_BARE_PIPE_RE = re.compile(r"(?<!\\)((?:\\\\)*)\|")
_SPAN_RE = re.compile(r"[1-9][0-9]{0,2}|1000")
_MOST_CHARACTERS = 1_000_000  # merged cells are repeated: a few bytes of spans can ask for gigabytes


class _Cell(NamedTuple):
    text: str
    rows: int
    columns: int


class _TableParser(HTMLParser):
    """The cells of one ``<table>``, row by row; ``ok`` is false when it is not a plain table.

    ``closed`` says that ``</table>`` was read: a quote left open in a tag swallows all that follows, without a word.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[_Cell]] = []
        self.ok = True
        self.closed = False
        self._in_row = False
        self._parts: list[str] | None = None  # of the open cell
        self._spans = (1, 1)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "tr":
            self.ok &= not self._in_row
            self._in_row = True
            self.rows.append([])
        elif tag in ("td", "th"):
            held = dict(attrs)
            spans = [held.get(name, "1") or "" for name in ("rowspan", "colspan")]
            if self._parts is not None or not self._in_row or not all(map(_SPAN_RE.fullmatch, spans)):
                self.ok = False
                return
            self._parts, self._spans = [], (int(spans[0]), int(spans[1]))
        elif self._parts is not None:
            self._parts.append(" " if tag == "br" else self.get_starttag_text() or "")

    def handle_endtag(self, tag: str) -> None:
        if tag in ("td", "th"):
            if self._parts is None:
                self.ok = False
                return
            text = _BARE_PIPE_RE.sub(r"\1\\|", " ".join("".join(self._parts).split()))
            self.rows[-1].append(_Cell(text, *self._spans))
            self._parts = None
        elif tag in ("tr", "table"):
            self.ok &= self._parts is None and self._in_row == (tag == "tr")
            self._in_row = False
            self.closed = tag == "table"
        elif self._parts is not None and tag != "br":
            self._parts.append(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        if self._parts is not None:
            self._parts.append(data)
        elif data.strip():
            self.ok = False

    def unknown_decl(self, data: str) -> None:
        self.ok = False  # <![CDATA[text]]>, which the parser would drop


def _markdown_table(source: str) -> str | None:
    parser = _TableParser()
    parser.feed(source)
    parser.close()
    if not (parser.ok and parser.closed):
        return None
    left = len(parser.rows)
    size = sum(min(c.rows, left - y) * c.columns * (len(c.text) + 3) for y, row in enumerate(parser.rows) for c in row)
    if size > _MOST_CHARACTERS:
        return None
    grid: dict[tuple[int, int], str] = {}
    for y, row in enumerate(parser.rows):
        x = 0
        for cell in row:
            while (y, x) in grid:
                x += 1
            for place in (
                (i, j) for i in range(y, min(y + cell.rows, len(parser.rows))) for j in range(x, x + cell.columns)
            ):
                if place in grid:
                    return None
                grid[place] = cell.text
            x += cell.columns
    own = [y for y, row in enumerate(parser.rows) if row]  # a row without a cell of its own repeats the one above
    if not own:
        return None
    columns = range(1 + max(x for _, x in grid))
    if any((y, x) not in grid for y in own for x in columns):
        return None
    lines = ["| " + " | ".join(grid[y, x] for x in columns) + " |" for y in own]
    return "\n".join([lines[0], "|" + " --- |" * len(columns), *lines[1:]])


def markdown_tables(text: str) -> str | None:
    """*text* with each HTML table as a Markdown one, or None when one of them cannot be converted.

    The first row is the header, and a merged cell is repeated in each place it covers, so that every row keeps its
    header. A table cannot be converted when it has a hole, overlapping cells, a table inside it, a row or cell left
    open, text between its cells, a span outside 1 to 1000, or a million characters once its merged cells are repeated.
    """
    parts: list[str] = []
    end = 0
    for match in _TABLE_RE.finditer(text):
        table = _markdown_table(match.group(0))
        if table is None:
            return None
        parts += [text[end : match.start()].strip("\n"), table]
        end = match.end()
    if not parts:
        return None if _TABLE_TAG_RE.search(text) else text
    parts.append(text[end:].strip("\n"))
    converted = "\n\n".join(part for part in parts if part.strip())
    return None if _TABLE_TAG_RE.search(converted) else converted
