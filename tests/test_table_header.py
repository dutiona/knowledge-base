"""#330: a Markdown table that the input limit cuts repeats its header in every piece."""

import math

import pytest

from knowledge_base.embeddings import split_to_limit

HEAD = "| name | value |\n| --- | --- |\n"
LIMIT = 200


def _rows(n: int, first: int = 0) -> str:
    return "".join(f"| row {i:03} | {i * 7:05} |\n" for i in range(first, first + n))


def _cut(text: str, limit: int = LIMIT, count=len) -> list[str]:
    """The pieces, once checked: each fits, and their own parts are *text* again."""
    pairs = split_to_limit(text, limit, count)
    ends = [at for at, _piece in pairs[1:]] + [len(text)]
    assert pairs[0][0] == 0
    assert all(at < end for (at, _piece), end in zip(pairs, ends, strict=True))
    assert all(piece.endswith(text[at:end]) for (at, piece), end in zip(pairs, ends, strict=True))
    assert all(count(piece) <= limit for _at, piece in pairs)
    return [piece for _at, piece in pairs]


def _once_each(pieces: list[str], rows: str) -> bool:
    return all(sum(piece.splitlines().count(row) for piece in pieces) == 1 for row in rows.splitlines())


def test_every_piece_of_a_long_table_begins_with_its_header():
    rows = _rows(30)
    pieces = _cut(HEAD + rows)
    assert len(pieces) == 4  # as few as the limit allows: 8 rows fit beside the header
    assert min(piece.count("| row") for piece in pieces) >= 6
    assert all(piece.startswith(HEAD + "| row") for piece in pieces)
    assert _once_each(pieces, rows)


@pytest.mark.parametrize("title", ["Table 2: Values", "TABLE II\n\nVALUES", "(b) Word2Vec"])
@pytest.mark.parametrize("before", ["", "## Results\n"], ids=["", "under a heading"])
def test_every_piece_of_a_table_has_its_title_and_the_text_below_has_neither(before, title):
    rows = _rows(20)
    pieces = _cut(f"{before}{title}\n\n{HEAD}{rows}\nThe text below. " + "word " * 60)
    assert pieces[0].startswith(f"{before}{title}\n\n{HEAD}")
    assert _once_each(pieces, rows)
    assert all(piece.startswith(f"{title}\n\n{HEAD}| row") for piece in pieces[1:] if "| row" in piece)
    assert title not in pieces[-1] and "| row" not in pieces[-1]


@pytest.mark.parametrize("before", ["", "## Results\n", "## A\n\n### B\n"], ids=["", "a heading", "two"])
def test_a_title_below_its_table_stands_above_each_piece(before):
    rows, title = _rows(20), "Table 2: Values"
    pieces = _cut(f"{before}{HEAD}{rows}\n{title}")
    assert len(pieces) > 2 and _once_each(pieces, rows)
    assert pieces[0].startswith(f"{title}\n\n{before}{HEAD}| row")
    assert all(piece.startswith(f"{title}\n\n{HEAD}| row") for piece in pieces[1:])


def test_a_heading_too_long_for_one_piece_with_the_title_and_a_row_is_cut_as_text():
    rows = _rows(20)
    assert _once_each(_cut(f"## {'w' * 160}\n{HEAD}{rows}\nTable 2: Values"), rows)


def test_a_title_too_long_to_repeat_leaves_the_header_alone():
    """Title and header take at most a quarter of the limit together."""
    rows, title = _rows(30), "Table 2: Values" + " of the long table" * 2
    pieces = _cut(f"{title}\n\n{HEAD}{rows}")
    assert sum(title in piece for piece in pieces) == 1
    assert all(piece.startswith(HEAD + "| row") for piece in pieces[1:])


def test_a_row_that_fits_beside_the_header_alone_keeps_the_header():
    title = "Table 2: V"
    long = "| long | " + "x" * (LIMIT - len(HEAD) - len("| long |  |\n")) + " |\n"
    pieces = _cut(f"{title}\n\n{HEAD}{_rows(6)}{long}{_rows(6, first=50)}")
    assert HEAD + long in pieces
    assert sum(title in piece for piece in pieces) == 1


@pytest.mark.parametrize(
    "before",
    [
        "The text goes on here, and ends.",
        "The text goes on\n\n## Results",
        "Table 1: it goes on\n\n## Results",
        "The text.\n\nPage 4: it goes on",
    ],
)
def test_the_line_before_a_table_is_repeated_only_when_it_is_its_title(before):
    rows = _rows(20)
    pieces = _cut(f"{before}\n\n{HEAD}{rows}")
    assert sum("goes on" in piece for piece in pieces) == 1
    assert all(piece.startswith(HEAD) for piece in pieces[1:])


@pytest.mark.parametrize("title", ["Table 1: First", "TABLE I\n\nFIRST", "TABLE I\n\n\n\nFIRST"])
@pytest.mark.parametrize("after", ["", "\n\nTable 2: Second"])
def test_a_title_between_two_tables_is_the_upper_ones_alone(after, title):
    first, second = _rows(20), _rows(20, first=500)
    pieces = _cut(f"{HEAD}{first}\n{title}\n\n{HEAD}{second}{after}")
    for piece in pieces:
        rows = [line for line in piece.splitlines() if line.startswith("| row")]
        assert ("first" in piece.lower()) == any(row in first for row in rows)
        assert ("Table 2" in piece) == (bool(after) and any(row in second for row in rows))


def test_a_cut_between_a_title_and_its_table_leaves_the_title_with_both():
    rows, title = _rows(20), "Table 2: Values"
    pieces = _cut(f"{'word ' * 28}\n\n{title}\n\n{HEAD}{rows}")
    assert title in pieces[0] and "| row" not in pieces[0]
    assert all(piece.startswith(f"{title}\n\n{HEAD}| row") for piece in pieces[1:])


def test_each_piece_has_the_header_of_its_own_table():
    other = "| year | count |\n|---|---|\n"
    first, second = _rows(20), _rows(20, first=500)
    pieces = _cut(f"{HEAD}{first}\n{other}{second}")
    for piece in pieces:
        for row in piece.splitlines():
            if row.startswith("| row"):
                assert (other if row in second else HEAD) in piece[: piece.index(row)]
    assert _once_each(pieces, first + second)


@pytest.mark.parametrize("before", [0, 1, 4, 5, 6])
def test_a_row_over_half_a_piece_stays_whole(before):
    long = "| long | " + "x " * 70 + "|\n"
    rows = _rows(before) + long + _rows(12, first=100)
    pieces = _cut(HEAD + rows)
    assert _once_each(pieces, rows)
    assert all(piece.startswith(HEAD) for piece in pieces)


def test_the_text_counted_grows_in_line_with_the_table():
    """#839: each count is a request to the embedder, with the text it counts."""

    def counted(rows: int) -> list[int]:
        sizes: list[int] = []
        pieces = split_to_limit(HEAD + _rows(rows), LIMIT, lambda text: sizes.append(len(text)) or len(text))
        assert len(pieces) == math.ceil(rows / 8)
        return sizes

    short, long = counted(200), counted(800)
    assert sum(long) < 5 * sum(short)
    assert len(long) < 5 * len(short)


@pytest.mark.parametrize("rows", range(780, 800, 3))
def test_the_last_pieces_stay_even_when_the_parts_count_more_than_the_whole(rows):
    """A tokenizer merges characters across a cut, so what is left, told from the pieces, drifts from the truth."""
    pieces = _cut(HEAD + _rows(rows), count=lambda text: len(text) + 10 if text else 0)
    assert min(piece.count("| row") for piece in pieces[-3:]) >= 4


def test_a_row_that_must_fit_by_its_size_is_not_counted():
    counted: list[str] = []
    split_to_limit(HEAD + _rows(100), LIMIT, lambda text: counted.append(text) or len(text))
    assert not [text for text in counted if text.startswith(HEAD) and text.count("| row") == 1]


def test_a_damaged_character_does_not_end_a_row():
    """The parser leaves such characters in cells (#750), and ``str.splitlines`` ends a line at some of them."""
    rows = "".join(f"| row\x1c{i:03} | {'x' * 60}\x1e{'y' * 60} |\n" for i in range(6))
    pieces = _cut(HEAD.replace("name", "na\x1dme") + rows)
    assert len(pieces) == 6
    assert all(piece.endswith(" |\n") and piece.count("| row") == 1 for piece in pieces)
    assert all(piece.startswith("| na\x1dme") for piece in pieces)


@pytest.mark.parametrize(("wider", "repeated"), [(0, True), (1, False)])
@pytest.mark.parametrize("part", ["header", "row"])
def test_the_largest_header_and_the_largest_row_that_fit(part, wider, repeated):
    head = "| " + "n" * (LIMIT // 4 - 19 + wider * (part == "header")) + " | v |\n|---|---|\n"
    long = "| long | " + "x" * (LIMIT - len(head) - 12 + wider * (part == "row")) + " |\n"
    if part == "row":
        assert len(head + long) == LIMIT + wider
    else:
        assert len(head) == LIMIT // 4 + wider
        long = ""
    pieces = _cut(head + _rows(8) + long + _rows(8, first=100))
    assert all(piece.startswith(head) for piece in pieces[1:]) is repeated


@pytest.mark.parametrize("before", [0, 18, 60, 120])
def test_a_count_that_does_not_grow_with_length_doubles_no_text(before):
    """It can refuse the text up to a row and take a longer one: the cut then goes to a place that fits."""
    prose, rows = "w" * before + "\n\n", _rows(4) + "| long | " + "x " * 70 + "|\n" + _rows(6, first=100)
    text = prose + HEAD + rows
    refused = {text[: text.index(row)] for row in rows.splitlines()} | {prose}
    _cut(text, count=lambda t: 999 if t in refused else len(t))  # checks that each piece moves on, and fits


def test_a_row_stays_whole_though_the_cut_before_it_is_refused():
    rows = _rows(4) + "| long | " + "x " * 70 + "|\n" + _rows(4, first=100)
    refused = HEAD + _rows(4)
    pieces = _cut(HEAD + rows, count=lambda t: 999 if t == refused else len(t))
    assert _once_each(pieces, rows)
    assert all(piece.startswith(HEAD) for piece in pieces)


def test_a_table_without_closing_pipes_repeats_its_header():
    pieces = _cut("| name | value\n| --- | ---\n" + _rows(20).replace(" |\n", "\n"))
    assert len(pieces) > 1 and all(piece.startswith("| name | value\n| --- | ---\n| row") for piece in pieces)


def test_a_header_of_many_characters_and_few_tokens_is_never_a_piece_alone():
    wide = "| a | b |\n|" + "-" * 400 + "|---|\n"

    def count(text: str) -> int:  # a run of dashes is one token, as in a real tokenizer
        return len(text.replace("-", ""))

    rows = _rows(4) + "| long | " + "x " * 70 + "|\n" + _rows(4, first=100)
    pieces = _cut(wide + rows, count=count)
    assert all(piece.startswith(wide + "| ") for piece in pieces)
    assert _once_each(pieces, rows)


@pytest.mark.parametrize("before", range(150, 200, 7))
def test_the_header_itself_is_not_cut(before):
    rows = _rows(12)
    pieces = _cut("w" * before + "\n\n" + HEAD + rows)
    assert all(HEAD in piece for piece in pieces if "|" in piece)
    assert _once_each(pieces, rows)


@pytest.mark.parametrize(
    ("text", "lengths"),
    [
        (HEAD + _rows(6), [151]),
        (_rows(20), [200, 200]),
        ("| " + "n" * 40 + " | v |\n|---|---|\n" + _rows(20), [139, 140, 180]),
        ("| ![](a.png) | v |\n|---|---|\n" + _rows(20), [129, 140, 160]),
        (HEAD + _rows(10) + "| long | " + "x " * 100 + "|\n" + _rows(10, first=100), [151, 161, 150, 180]),
        (HEAD + "| long | " + "x " * 100 + "|\n" + _rows(10), [148, 134, 160]),
        (HEAD + "\nNo row follows. " + "word " * 80, [148, 150, 150]),
        ("One line of prose.\n" * 30, [190, 190, 190]),
    ],
    ids=[
        "fits",
        "no-separator",
        "long-header",
        "image-in-header",
        "one-row-too-long",
        "first-row-too-long",
        "no-rows",
        "prose",
    ],
)
def test_what_cannot_repeat_a_header_is_cut_as_before(text, lengths):
    pieces = _cut(text)
    assert "".join(pieces) == text
    assert [len(piece) for piece in pieces] == lengths
