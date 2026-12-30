"""Another reader's text for the pages of a PDF that the parser read damaged (#776), or that hold a formula or a table
(#799), which the parser reads worse.

Beside ``<name>.pdf``, ``<name>.pdf.pages.json`` holds ``pdf_sha256``, ``reader`` and ``pages``: the Markdown of
each page the reader read, by its number from 1. Whatever reads the pages writes that file: nothing here calls a model.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import NamedTuple

from .chunking import IMAGE_REF_RE
from .exceptions import PageTextError
from .html_tables import markdown_tables
from .utils import compute_file_hash

PAGE_FILE_SUFFIX = ".pages.json"

_PICTURE_TEXT_RE = re.compile(r"\*\*----- Start of picture text.*?End of picture text -----\*\*(?:<br>)?", re.DOTALL)
_BROKEN_WORD_RE = re.compile(r"-\s*\n\s*")
_WORD_RE = re.compile(r"[a-z]{2,}")
_ROMAN_RE = re.compile(r"[ivxlcdm]+")
_PARAGRAPH_BREAK_RE = re.compile(r"\n\s*\n")
_DISPLAY_FORMULA_RE = re.compile(r"\$\$(.*?)\$\$", re.DOTALL)
# With the pipes at both ends: the chunker keeps no other table whole.
_TABLE_SEPARATOR_RE = re.compile(r"^[ \t]*\|(?:[ \t]*:?-+:?[ \t]*\|)+[ \t]*$", re.MULTILINE)

# Chosen on 2,546 pages that an OCR model read (#776): none of the 383 damaged pages is refused, and 298 of 339 prose
# paragraphs removed on purpose are caught. Stricter values refuse sound pages.
_UNIT_LEAST_WORDS = 25
_UNIT_LETTER_SHARE = 0.75
_WINDOW_WORDS = 60
_LOST_BELOW = 0.25
#: As many pages as make a running line in ``chunking``: on two pages nothing tells a stamp from prose.
_STAMP_PAGES = 3


class PageFile(NamedTuple):
    reader: str
    pages: dict[int, str]


class Chosen(NamedTuple):
    """What became of a page file's pages: those used, those refused with the reason, and those not needed."""

    reader: str
    used: list[int]
    refused: dict[int, str]
    unneeded: list[int]

    def answer(self) -> dict:
        refused = {str(page): reason for page, reason in self.refused.items()}
        return {"reader": self.reader, "used": self.used, "refused": refused, "unneeded": len(self.unneeded)}


def page_file_of(pdf: Path) -> Path:
    return pdf.with_name(pdf.name + PAGE_FILE_SUFFIX)


def read_page_file(pdf: Path) -> PageFile | None:
    """The page file beside *pdf*, or None without one; ``PageTextError`` when it is not one, or is another PDF's."""
    file = page_file_of(pdf)
    if not file.is_file():
        return None
    try:
        held = json.loads(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise PageTextError(f"{file} cannot be read as a page file: {e}") from e
    pages = held.get("pages") if isinstance(held, dict) else None
    if (
        not isinstance(held, dict)
        or not isinstance(held.get("reader"), str)
        or not held["reader"]
        or not isinstance(pages, dict)
        or not all(number.isascii() and number.isdigit() and len(number) < 10 and int(number) >= 1 for number in pages)
        or not all(isinstance(text, str) for text in pages.values())
    ):
        raise PageTextError(
            f'{file} is not a page file: it holds "pdf_sha256", a "reader" name and "pages", '
            "the text of each page by its number from 1"
        )
    if held.get("pdf_sha256") != compute_file_hash(pdf):
        raise PageTextError(f"{file} was written for another file than {pdf.name}: its pdf_sha256 is not this PDF's")
    return PageFile(held["reader"], {int(number): text for number, text in pages.items()})


def _clean(text: str) -> str:
    return _PICTURE_TEXT_RE.sub(" ", IMAGE_REF_RE.sub(" ", text))


def _words(text: str) -> list[str]:
    return _WORD_RE.findall(_BROKEN_WORD_RE.sub("", text).lower())


def _triples(words: list[str]) -> list[tuple[str, ...]]:
    return [tuple(words[i : i + 3]) for i in range(len(words) - 2)]


def _prose(paragraph: str) -> list[str]:
    """The words of *paragraph* when it is a stretch of prose: enough words, and few signs beside their letters."""
    words = _words(paragraph)
    letters = sum(map(len, words)) / max(1, len(re.sub(r"\s", "", paragraph)))
    return words if len(words) >= _UNIT_LEAST_WORDS and letters > _UNIT_LETTER_SHARE else []


def _edges(page: str) -> dict[int, tuple[str, ...]]:
    """The first and the last two paragraphs of *page* that are prose, by their place: the words of each, but for its
    Roman numerals."""
    paragraphs = _PARAGRAPH_BREAK_RE.split(page)
    held = [i for i, paragraph in enumerate(paragraphs) if paragraph.strip()]
    prose = {i: _prose(paragraphs[i]) for i in {*held[:2], *held[-2:]}}
    return {i: tuple(w for w in words if not _ROMAN_RE.fullmatch(w)) for i, words in prose.items() if words}


def _stamps(pages: list[str]) -> frozenset[tuple[str, ...]]:
    """Each publisher's stamp of *pages*: a licence or download line at the edge of three pages or more, and of half of
    them, since a prompt that an appendix repeats stands on fewer. A reader leaves a stamp out as it does a running
    head (#879). A page number or a date in figures may change in it: numbers are no words here."""
    on = Counter(words for page in pages for words in {*_edges(_clean(page)).values()})
    least = max(_STAMP_PAGES, len(pages) / 2)
    return frozenset(words for words, held in on.items() if held >= least)


def _without(stamps: frozenset[tuple[str, ...]], page: str) -> str:
    """*page* without the *stamps* at its edge; the same words inside it are its own prose."""
    page = _clean(page)
    gone = {i for i, words in _edges(page).items() if words in stamps}
    return "\n\n".join(p for i, p in enumerate(_PARAGRAPH_BREAK_RE.split(page)) if i not in gone)


def _units(page: str) -> Iterator[list[tuple[str, ...]]]:
    """The word triples of each stretch of prose of *page*: a paragraph, or its windows when it is long."""
    for paragraph in _PARAGRAPH_BREAK_RE.split(page):
        words = _prose(paragraph)
        if not words:
            continue
        if len(words) <= _WINDOW_WORDS:
            yield _triples(words)
        else:
            step = _WINDOW_WORDS // 2
            for start in range(0, len(words) - step, step):
                yield _triples(words[start : start + _WINDOW_WORDS])


def keeps_prose(parser_page: str, supplied: str) -> bool:
    """Whether *supplied* holds the prose of *parser_page*: each stretch has a quarter of its word triples there.

    It sees dropped prose only, of 25 words or more that the parser read as prose: not an invented word, a wrong symbol
    or a short dropped item.
    """
    have = set(_triples(_words(_clean(supplied))))
    units = _units(_clean(parser_page))
    return all(sum(triple in have for triple in unit) / len(unit) >= _LOST_BELOW for unit in units)


def _holds_formula_or_table(text: str) -> bool:
    return _TABLE_SEPARATOR_RE.search(text) is not None or any(
        formula.group(1).strip() for formula in _DISPLAY_FORMULA_RE.finditer(text)
    )


def choose(
    pages: list[tuple[int | None, str]], file: PageFile, is_damaged: Callable[[str], bool], where: Path
) -> tuple[list[tuple[int | None, str]], Chosen]:
    """The parser's *pages* with those of *file* that read one better put in their place, and what became of each.

    A supplied page is needed when the parser's page is damaged, or when its own text holds a display formula or a
    table. It is used when its HTML tables become Markdown ones, it is not damaged itself, and it keeps the parser's
    prose. It then carries the image references the parser wrote for the page, in place of the reader's own. Pages are
    matched by their order in the PDF. ``PageTextError`` names *where* when *file* holds a page beyond the PDF.
    """
    beyond = sorted(number for number in file.pages if number > len(pages))
    if beyond:
        raise PageTextError(
            f"{page_file_of(where)} holds page {beyond[0]}, and {where.name} has {len(pages)} pages: "
            "it was written for another file"
        )
    chosen = Chosen(file.reader, [], {}, [])
    out = list(pages)
    stamps = _stamps([page for _number, page in pages])
    for number, supplied in sorted(file.pages.items()):
        parser_number, parser_page = pages[number - 1]
        converted = markdown_tables(supplied)
        better = converted is None or _holds_formula_or_table(converted)
        if not is_damaged(parser_page) and not better:
            chosen.unneeded.append(number)
        elif parser_number is None:
            chosen.refused[number] = "flat text"
        elif converted is None:
            chosen.refused[number] = "table"
        elif is_damaged(converted):
            chosen.refused[number] = "damaged"
        elif not (text := IMAGE_REF_RE.sub("", converted).strip()) or not keeps_prose(
            _without(stamps, parser_page), converted
        ):
            chosen.refused[number] = "dropped text"  # a page without text drops all of it, and no passage could name it
        else:
            references = [match.group(0) for match in IMAGE_REF_RE.finditer(parser_page)]
            out[number - 1] = (parser_number, "\n\n".join([text, *references]))
            chosen.used.append(parser_number)
    return out, chosen
