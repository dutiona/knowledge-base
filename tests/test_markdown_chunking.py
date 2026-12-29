"""Tests for _chunk_markdown — heading-aware chunking with page provenance."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import pytest

from knowledge_base.chunking import _is_label
from knowledge_base.chunking import chunk_markdown as _chunk_markdown
from knowledge_base.chunking import chunk_text as _chunk_text


def test_chunk_markdown_no_headings():
    """Text without headings falls back to _chunk_text behavior."""
    text = "No headings here, just plain text. " * 50  # ~1750 chars
    result = _chunk_markdown(text, max_chunk_size=1000)
    flat = _chunk_text(text, size=1000)
    assert len(result) == len(flat)
    for (chunk_text, pages), flat_chunk in zip(result, flat, strict=True):
        # _chunk_markdown strips chunks; _chunk_text doesn't
        assert chunk_text == flat_chunk.strip()
        assert pages == []


def test_chunk_markdown_heading_split():
    """Text with headings produces one chunk per heading section."""
    text = "## Section A\nContent A.\n\n## Section B\nContent B.\n"
    result = _chunk_markdown(text, max_chunk_size=1000)
    assert len(result) == 2
    assert result[0][0].startswith("## Section A")
    assert result[1][0].startswith("## Section B")


def test_chunk_markdown_heading_preserved():
    """Each chunk starts with its heading line."""
    text = "## Intro\nSome intro text.\n\n### Details\nDetailed content here.\n"
    result = _chunk_markdown(text, max_chunk_size=1000)
    for chunk_text, _ in result:
        assert chunk_text.startswith("#"), f"Chunk does not start with heading: {chunk_text[:50]}"


def test_chunk_markdown_oversized_section():
    """Long section is sub-chunked; heading prepended to first sub-chunk only."""
    body = "Word " * 300  # ~1500 chars
    text = f"## Big Section\n{body}"
    result = _chunk_markdown(text, max_chunk_size=500)
    assert len(result) > 1, "Should produce multiple chunks"
    assert result[0][0].startswith("## Big Section")
    # Second chunk should NOT start with the heading
    assert not result[1][0].startswith("## Big Section")


def test_chunk_markdown_table_intact():
    """Markdown table is never split across chunks."""
    table_rows = "\n".join(f"| col1_{i} | col2_{i} |" for i in range(30))
    table = f"| Header1 | Header2 |\n|---------|----------|\n{table_rows}"
    text = f"## Table Section\n{table}\n"
    # Table is ~700 chars, set chunk size small to test it stays intact
    result = _chunk_markdown(text, max_chunk_size=200)
    # Find the chunk(s) containing table rows
    table_chunks = [ct for ct, _ in result if "| col1_" in ct]
    assert len(table_chunks) == 1, f"Table should be in exactly 1 chunk, got {len(table_chunks)}"
    # Verify all rows are present
    for i in range(30):
        assert f"col1_{i}" in table_chunks[0]


def test_chunk_markdown_tiny_sections_merged():
    """Small deeper sections merge into preceding parent section."""
    text = "## Parent\nParent content.\n\n### Child A\nA.\n\n### Child B\nB.\n"
    result = _chunk_markdown(text, max_chunk_size=1000)
    # Children should merge into parent since they're deeper level
    assert len(result) == 1, f"Expected 1 merged chunk, got {len(result)}"
    assert "Parent content" in result[0][0]
    assert "Child A" in result[0][0]
    assert "Child B" in result[0][0]


def test_chunk_markdown_same_level_not_merged():
    """Same-level sibling sections are NOT merged."""
    text = "## Section A\nContent A.\n\n## Section B\nContent B.\n"
    result = _chunk_markdown(text, max_chunk_size=1000)
    assert len(result) == 2, f"Same-level siblings should not merge, got {len(result)}"


def test_chunk_markdown_image_refs_sanitized():
    """Absolute image paths in ![](…) refs are replaced with basenames."""
    text = "## Figures\n![fig1](/tmp/images/figure_001.png)\nSome text.\n"
    mock_dir = Path("/tmp/images")
    with patch.object(Path, "exists", return_value=True):
        result = _chunk_markdown(text, max_chunk_size=1000, image_dir=mock_dir)
    assert len(result) >= 1
    chunk_text = result[0][0]
    assert "![fig1](figure_001.png)" in chunk_text
    assert "/tmp/images/" not in chunk_text


def test_chunk_markdown_page_provenance():
    """Page numbers are correctly assigned to chunks via page_map."""
    text = "## Page 0 Content\nFirst page text.\n\n## Page 1 Content\nSecond page text.\n"
    page0_len = len("## Page 0 Content\nFirst page text.\n\n")
    page_map = {0: 0, page0_len: 1}
    result = _chunk_markdown(text, max_chunk_size=1000, page_map=page_map)
    assert len(result) == 2
    assert 0 in result[0][1], f"First chunk should be on page 0, got {result[0][1]}"
    assert 1 in result[1][1], f"Second chunk should be on page 1, got {result[1][1]}"


def test_chunk_markdown_oversized_preserves_order():
    """In oversized sections, prose→table→prose order is preserved."""
    intro = "Intro text. " * 100  # ~1200 chars, oversized
    table = "\n| A | B |\n| --- | --- |\n| 1 | 2 |\n"
    outro = "Outro text. " * 100  # ~1200 chars
    text = f"## Results\n{intro}{table}{outro}"
    result = _chunk_markdown(text, max_chunk_size=1000)

    # Find which chunks have what
    intro_idx = next(i for i, (c, _) in enumerate(result) if "Intro text" in c)
    table_idx = next(i for i, (c, _) in enumerate(result) if "| A | B |" in c)
    outro_idx = next(i for i, (c, _) in enumerate(result) if "Outro text" in c)
    assert intro_idx < table_idx < outro_idx, f"Expected intro({intro_idx}) < table({table_idx}) < outro({outro_idx})"


def test_chunk_markdown_empty_input():
    """Empty text produces no chunks."""
    assert _chunk_markdown("") == []
    assert _chunk_markdown("   \n  ") == []


def test_chunk_markdown_preamble_before_headings():
    """Text before the first heading becomes its own chunk."""
    text = "This is preamble text before any heading.\n\n## First Section\nContent.\n"
    result = _chunk_markdown(text, max_chunk_size=1000)
    assert len(result) >= 2
    assert "preamble" in result[0][0]
    assert result[1][0].startswith("## First Section")


def test_chunk_markdown_offset_accuracy_across_pages():
    """Char offsets must be exact so page_map lookups land on the right page.

    Regression test for #202: offset drift in _chunk_markdown.
    """
    # Build a document where each section is on a distinct "page".
    # Page boundaries are placed exactly at the start of each heading.
    sec_a = "## Alpha\nAlpha body text.\n"
    sec_b = "### Beta\nBeta body text.\n"
    sec_c = "## Gamma\nGamma body text.\n"
    text = sec_a + sec_b + sec_c

    # page 0 covers sec_a, page 1 covers sec_b, page 2 covers sec_c
    page_map = {
        0: 0,
        len(sec_a): 1,
        len(sec_a) + len(sec_b): 2,
    }

    result = _chunk_markdown(text, max_chunk_size=1000, page_map=page_map)

    # Alpha + Beta merge (Beta is deeper) → pages should span [0, 1]
    merged = next((c, p) for c, p in result if "Alpha" in c)
    assert 0 in merged[1], f"Merged chunk missing page 0: {merged[1]}"
    assert 1 in merged[1], f"Merged chunk missing page 1: {merged[1]}"

    # Gamma is same level as Alpha → separate chunk, page 2 only
    gamma = next((c, p) for c, p in result if "Gamma" in c)
    assert 2 in gamma[1], f"Gamma chunk missing page 2: {gamma[1]}"
    assert 0 not in gamma[1], f"Gamma chunk should not include page 0: {gamma[1]}"


def test_chunk_markdown_offset_exact_with_preamble():
    """Offsets stay exact when a non-empty preamble precedes headings."""
    preamble = "Preamble paragraph.\n"
    sec_a = "## Section A\nA content.\n"
    sec_b = "## Section B\nB content.\n"
    text = preamble + sec_a + sec_b

    # Page 0 = preamble, page 1 = sec_a, page 2 = sec_b
    page_map = {
        0: 0,
        len(preamble): 1,
        len(preamble) + len(sec_a): 2,
    }

    result = _chunk_markdown(text, max_chunk_size=1000, page_map=page_map)

    preamble_chunk = next((c, p) for c, p in result if "Preamble" in c)
    assert 0 in preamble_chunk[1]

    a_chunk = next((c, p) for c, p in result if "Section A" in c)
    assert 1 in a_chunk[1], f"Section A should be on page 1: {a_chunk[1]}"

    b_chunk = next((c, p) for c, p in result if "Section B" in c)
    assert 2 in b_chunk[1], f"Section B should be on page 2: {b_chunk[1]}"


def test_a_paragraph_set_as_a_heading_is_kept():
    """A PDF can set a whole paragraph as a heading: a section too long for one chunk, with no text under its line."""
    words = [f"word{i}" for i in range(180)]  # 1,300 characters on one heading line
    chunks = [chunk for chunk, _ in _chunk_markdown(f"## {' '.join(words)}\n\n## Next\nText.\n", max_chunk_size=1000)]
    stored = " ".join(chunks)
    assert [word for word in words if word not in stored] == []
    assert chunks[0].startswith("## word0 ")
    assert chunks[-1] == "## Next\nText."


@pytest.mark.parametrize(
    "section",
    [
        pytest.param("## Next\nShort text.\n", id="tiny"),
        pytest.param("## Next\n" + "Some text. " * 40, id="one chunk"),
        pytest.param("## Next\n" + "Some text. " * 200, id="split"),
        pytest.param("## Next\n| a | b |\n|---|---|\n" + "| 1 | 2 |\n" * 120, id="split, a table first"),
        pytest.param("## " + "word " * 240 + "\n", id="a paragraph set as a heading"),
        pytest.param("### Next\n" + "Some text. " * 90, id="deeper, too long to merge"),
        pytest.param("# Next\n" + "Some text. " * 40, id="shallower"),
    ],
)
@pytest.mark.parametrize("headings", ["## 4 Results\n\n", "# Part\n\n## 4 Results\n\n## 4.1 Speed\n\n"])
def test_a_heading_without_text_opens_the_next_passage(headings, section):
    """A heading alone answers no search (#745): it goes before the next passage, and the others stay as they are."""
    first, *others = [chunk for chunk, _ in _chunk_markdown(section)]
    opened, *after = [chunk for chunk, _ in _chunk_markdown(headings + section)]
    assert opened.startswith(headings.strip())
    assert opened.removeprefix(headings.strip()).lstrip() == first
    assert after == others


@pytest.mark.parametrize(
    ("body", "pages"),
    [
        pytest.param("Some text. " * 60, [0, 1, 2], id="one chunk"),
        pytest.param("Some text. " * 200, [0, 1], id="split"),
    ],
)
def test_a_heading_without_text_gives_its_page(body, pages):
    """The passage a heading opens starts on the heading's page and ends where its own text does."""
    heading, section = "## 4 Results\n\n", f"## Next\n{body}"
    page_map = {0: 0, len(heading): 1, len(heading + section) - 5: 2}
    assert _chunk_markdown(heading + section, page_map=page_map)[0][1] == pages


def test_a_last_heading_is_kept():
    """Nothing follows a heading that ends its document: it stays a passage, so its text is not lost."""
    chunks = [chunk for chunk, _ in _chunk_markdown("## Section\nText.\n\n## Last\n")]
    assert chunks == ["## Section\nText.", "## Last"]


def test_a_long_run_of_headings_is_cut():
    """A contents page set as headings does not become one passage of any length before the text after it."""
    headings = [f"## {i} Title of a chapter" for i in range(200)]  # 5,000 characters
    chunks = [chunk for chunk, _ in _chunk_markdown("\n\n".join(headings) + "\n\n## Text\nSome text.\n")]
    assert [line for chunk in chunks for line in chunk.splitlines() if line] == [*headings, "## Text", "Some text."]
    assert max(map(len, chunks)) < 2000


def _table(cell: str, rows: int = 12) -> str:
    return "\n".join(["|A|B|", "|---|---|", *[f"|{cell}|{i}|" for i in range(rows)]])


PROSE = " ".join(f"word{i}" for i in range(300))  # 2,600 characters: its section is always split


@pytest.mark.parametrize(
    "title",
    [
        "Table 1: Results",
        "**TABLE IV** Results",
        "_Table A.2._ Results",
        "Table 5 | Results",
        "Tableau 2 – Résultats",
        "Table 2 – continued",
        "Table 1. results",
        "TAB. 3.3: Niveaux d'exécution",
        "Tab. 4.7 : Impact",
        "**Table1** Results",
        "- Table 3: Results",
        "1. Table 3: Results",
        "Tab. III: Results",
        "TABLE III\n\nA COMPARISON OF THE BEST CONSTANTS",
        "**Table C.1**\n\n_Eigenvalues of S_",
        "Table 2.\n\nPercentage of Subjects (Experiment 1).",
    ],
)
def test_a_table_keeps_its_title(title):
    """A paper prints a title above or below its table: either way it is stored with the table (#764), whether its
    number stands in the title or alone above it (#841)."""
    plain = [chunk for chunk, _ in _chunk_markdown(f"## R\n{PROSE}\n\n{_table('x')}\n\n\n{PROSE}\n")]
    table = next(i for i, chunk in enumerate(plain) if "|x|" in chunk)
    above = [chunk for chunk, _ in _chunk_markdown(f"## R\n{PROSE}\n\n{title} \n\n{_table('x')}\n\n\n{PROSE}\n")]
    assert above == [*plain[:table], f"{title}\n\n{_table('x')}", *plain[table + 1 :]]
    below = [chunk for chunk, _ in _chunk_markdown(f"## R\n{PROSE}\n\n{_table('x')}\n\n\n{title} \n\n{PROSE}\n")]
    assert below[: table + 1] == [*plain[:table], f"{_table('x')}\n\n{title}"]
    assert set(PROSE.split()) <= set(" ".join(below[table + 1 :]).split())


@pytest.mark.parametrize("above", [True, False], ids=["above", "below"])
def test_tables_in_a_row_keep_their_own_titles(above):
    """A title between two tables is the upper one's when that one has none yet."""
    pairs = [(f"Table {i}: Title {i}", _table(f"cell{i}", 40)) for i in (1, 2, 3)]
    body = "\n\n\n".join("\n\n".join(pair if above else reversed(pair)) for pair in pairs)
    chunks = [chunk for chunk, _ in _chunk_markdown(f"## R\n{body}\n")]
    assert len(chunks) == 3
    for i, chunk in enumerate(chunks, 1):
        assert [j for j in (1, 2, 3) if f"Title {j}" in chunk] == [j for j in (1, 2, 3) if f"cell{j}" in chunk] == [i]


@pytest.mark.parametrize(
    "line",
    [
        "Table 3 shows the results.",
        "**Table 3** shows the results.",
        "Table 2.24 lists the types.",
        "Table 30, Requirements",
        "TABLE I",
        "Tables are long.",
        "Figure 3: A curve.",
        "Fig. 4.11: Une courbe.",
        "Tab. 3.3 montre les niveaux.",
        "- Table 3 shows the results.",
        "Tab 3 is open.",
        "Table1 shows the results.",
        "Tablet 3: A device.",
        "FIGURE 2\n\nThe text of a figure.",
        "TABLE I\n\nFigure 2: A curve.",
        "TABLE I\n\n- An item.",
    ],
)
def test_a_line_that_is_no_table_title_stays_in_the_text(line):
    for body in (f"{PROSE}\n\n{line} \n\n{_table('x')}\n", f"{_table('x')}\n\n\n{line} \n\n{PROSE}\n"):
        chunks = [chunk for chunk, _ in _chunk_markdown(f"## R\n{body}")]
        assert [chunk for chunk in chunks if line in chunk and "|x|" in chunk] == []
        assert any(line in chunk for chunk in chunks)


def test_a_short_rest_goes_with_the_title():
    """A page number with a running header, or one short sentence, is no passage of its own once the title is gone."""
    header, title, sentence = "12 \n\n\n\nA running header", "Table 1: Results", "A short sentence."
    table = _table("x", 200)
    for body in (f"{header} \n\n{title} \n\n{table}\n", f"{table}\n\n\n{title} \n\n{sentence}\n"):
        ((chunk, _),) = _chunk_markdown(f"## R\n{body}")
        assert title in chunk
        assert header in chunk or sentence in chunk
    long_rest = "Some text. " * 30  # 330 characters
    chunks = [chunk for chunk, _ in _chunk_markdown(f"## R\n{long_rest}\n\n{title}\n\n{table}\n")]
    assert chunks == [f"## R\n{long_rest.strip()}", f"{title}\n\n{table}"]


def test_a_heading_opens_a_titled_table():
    heading, title, table = "## R\n\n", "Table 1: Results", _table("x", 200)
    text, page_map = f"{heading}{title}\n\n{table}\n", {0: 0, len(heading): 1}
    assert _chunk_markdown(text, page_map=page_map) == [(f"## R\n{title}\n\n{table}", [0, 1])]


# ---------------------------------------------------------------------------
# The short label above a table (#819)
# ---------------------------------------------------------------------------

_PROSE = "The opening keeps the large grains. " * 30


def _pages(*pages: str) -> tuple[str, dict[int, int]]:
    """The pages joined as the ingest joins them, and their page map."""
    offsets, at = {}, 0
    for number, page in enumerate(pages, 1):
        offsets[at] = number
        at += len(page) + 2
    return "\n\n".join(pages), offsets


def _table_passages(*pages: str) -> list[str]:
    text, page_map = _pages(*pages)
    return [chunk for chunk, _ in _chunk_markdown(text, page_map=page_map) if "|---|" in chunk]


def test_each_table_under_one_title_keeps_its_own_label():
    labels = [
        "Minimum variance portfolio",
        "**Mean reversion predictor**",
        "(b) Word2Vec",
        "Fig. 7. Classification of N = 300",
    ]
    tables = "\n\n".join(f"{label}\n\n{_table(f'v{i}')}" for i, label in enumerate(labels))
    passages = _table_passages(f"## Results\n\n{_PROSE}\n\n{tables}\n\n{_PROSE}", _PROSE, _PROSE)
    assert [passage.split("\n\n")[0] for passage in passages] == labels
    assert all(f"v{i}" in passage for i, passage in enumerate(passages))


@pytest.mark.parametrize(
    "line",
    [
        "The results are given below.",
        "The results are:",
        "The data are in Table 2 (see the appendix.)",
        "Source: the authors",
        "**Note.** Standard errors in parentheses",
        "xii",
        "42",
        "- an item",
        "1. Prepare the samples",
        "2) Weigh them",
        "3.\tKeep the grains",
        "> a quotation",
        "![](figure-1.png)",
        "```",
        "**----- End of picture text -----**<br>",
        "word " * 21,
        "two lines\nof a paragraph",
    ],
)
def test_a_line_that_is_no_label_is_left_above_its_table(line):
    text, page_map = _pages(f"## A\n\n{_PROSE}\n\n{line.strip()}\n\n{_table('v')}\n\n{_PROSE}", _PROSE, _PROSE)
    passages = [chunk for chunk, _ in _chunk_markdown(text, page_map=page_map)]
    assert [passage[0] for passage in passages if "|---|" in passage] == ["|"]
    assert passages == [chunk for chunk, _ in _chunk_markdown(text)]  # as without the rule


def test_a_heading_is_no_label():
    assert _is_label("Results", frozenset()) and not _is_label("### Results", frozenset())


@pytest.mark.parametrize("roman", [False, True])
@pytest.mark.parametrize("header", ["Page {} of 40", "**{} generic programming**", "Published as a conference paper"])
def test_a_running_header_is_no_label(header, roman):
    numbers = ("viii", "ix", "x") if roman else (8, 9, 10)
    pages = [f"{header.format(n)}\n\n{_table(f'v{n}')}\n\n{_PROSE}" for n in numbers]
    assert [passage[0] for passage in _table_passages(*pages)] == ["|"] * 3


def test_a_running_footer_is_no_label_of_the_next_page():
    pages = [f"{_PROSE}\n\nProceedings of a conference", f"{_table('v')}\n\n{_PROSE}\n\nProceedings of a conference"]
    assert [passage[0] for passage in _table_passages(*pages)] == ["|"]


def test_a_label_at_the_foot_of_a_page_goes_with_the_table_of_the_next():
    (passage,) = _table_passages(f"{_PROSE}\n\nMean reversion predictor", f"{_table('v')}\n\n{_PROSE}", _PROSE)
    assert passage.startswith("Mean reversion predictor\n\n|")


@pytest.mark.parametrize(("others", "label"), [((), False), ((_PROSE, _PROSE, _PROSE), True)])
def test_a_line_on_two_pages_is_a_header_in_a_short_document_only(others, label):
    pages = [f"Copy Constructible\n\n{_table(f'v{n}')}\n\n{_PROSE}" for n in (1, 2)]
    assert [passage.startswith("Copy") for passage in _table_passages(*pages, *others)] == [label] * 2


def test_in_a_document_of_one_page_only_a_line_inside_it_is_a_label():
    middle = f"{_PROSE}\n\n{_PROSE}"
    first, second = _table_passages(
        f"Some notes\n\n{_table('v')}\n\n{middle}\n\nWord pairs\n\n{_table('w')}\n\n{middle}"
    )
    assert first.startswith("|") and second.startswith("Word pairs\n\n|")


def test_a_label_above_a_titled_table():
    above = f"{_PROSE}\n\nWord pairs\n\nTable 1: Results\n\n{_table('v')}\n\n{_PROSE}"
    below = f"{_PROSE}\n\nWord pairs\n\n{_table('v')}\n\nTable 1: Results\n\n{_PROSE}"
    assert _table_passages(above, _PROSE, _PROSE)[0].startswith("Table 1: Results\n\n|")
    (passage,) = _table_passages(below, _PROSE, _PROSE)
    assert passage.startswith("Word pairs\n\n|") and passage.endswith("Table 1: Results")


def test_a_label_costs_no_word():
    page = f"{' '.join(f'a{n}' for n in range(400))}\n\nMean reversion predictor\n\n{_table('v')}\n\n{_PROSE}"
    text, page_map = _pages(page, _PROSE, _PROSE)
    passages = [chunk for chunk, _ in _chunk_markdown(text, page_map=page_map)]
    assert any(passage.startswith("Mean reversion predictor\n\n|A|B|") for passage in passages)
    assert Counter(text.split()) <= Counter(" ".join(passages).split())  # windows overlap: a word can only be more


# --- the pages of a piece of a long section (#824) ---


def _page(number: int, words: int = 150) -> str:
    """Prose whose every word says which page it is on."""
    return " ".join(f"p{number}w{i:03}" for i in range(words)) + "\n\n"


def _document(*pages: str) -> tuple[str, dict[int, int]]:
    """The pages as one text, and where each begins, numbered from 1."""
    page_map, text = {}, ""
    for number, page in enumerate(pages, 1):
        page_map[len(text)] = number
        text += page
    return text, page_map


def _pages_read(passage: str) -> list[int]:
    return sorted({int(number) for number in re.findall(r"p(\d+)w\d{3}", passage)})


def test_a_piece_of_a_long_section_names_its_own_pages():
    table = "| p3w900 | p3w901 |\n| --- | --- |\n" + "".join(f"| p3w{i} | p3w{i} |\n" for i in range(902, 920)) + "\n"
    text, page_map = _document("## Results\n" + _page(1), _page(2), _page(3) + table, _page(4))

    passages = _chunk_markdown(text, page_map=page_map)

    assert len(passages) > 4
    assert [pages for _, pages in passages] == [_pages_read(passage) for passage, _ in passages]
    assert next(pages for passage, pages in passages if passage.startswith("| p3w900")) == [3]


def test_a_repeated_text_is_found_at_its_own_place():
    """Windows of one text said again and again differ by nothing but their place."""
    text, page_map = _document("## Results\n" + "again and " * 200, "again and " * 200, "again and " * 200)
    pages = [pages for _, pages in _chunk_markdown(text, page_map=page_map)]
    assert pages[0] == [1] and pages[-1] == [3]
    assert pages == sorted(pages)


def test_a_heading_kept_with_the_text_it_opens_counts_for_its_page():
    text, page_map = _document("## p1w000\n\n", _page(2))
    first, *rest = _chunk_markdown(text, page_map=page_map)
    assert first[1] == [1, 2]
    assert [pages for _, pages in rest] == [[2]] * len(rest)


@pytest.mark.parametrize("gap", ["\n\n", "\n\n\n\n", "\n \n\n"])
@pytest.mark.parametrize("above", [True, False], ids=["title above", "title below"])
def test_a_table_kept_with_its_title_names_their_page(gap, above):
    """The blank lines between the two are not stored, so the passage does not stand in the text as it is."""
    table, title = "| a | b |\n| --- | --- |\n| p2w900 | p2w901 |", "Table 1: p2w000"
    text, page_map = _document(
        "## Results\n" + _page(1), gap.join([title, table] if above else [table, title]) + "\n\n", _page(3)
    )
    passages = _chunk_markdown(text, page_map=page_map)
    assert [pages for passage, pages in passages if "p2w900" in passage and "p2w000" in passage] == [[2]]
    assert passages[-1][1] == [3]
