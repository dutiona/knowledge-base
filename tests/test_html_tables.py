"""HTML tables as Markdown tables (#799)."""

from __future__ import annotations

import pytest

from knowledge_base.html_tables import markdown_tables


def _table(*rows: str) -> str:
    return "<table>" + "".join(f"<tr>{row}</tr>" for row in rows) + "</table>"


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        (
            _table("<td rowspan=2>Model</td><td colspan='2'>Score</td>", "<td>dev</td><td>test</td>"),
            "| Model | Score | Score |\n| --- | --- | --- |\n| Model | dev | test |",
        ),
        (_table("<th>a|b</th>", "<td>1 &lt; 2<br>or\n 3</td>"), "| a\\|b |\n| --- |\n| 1 < 2 or 3 |"),
        ("<TABLE border=1><TR><TD>a</TD></TR></TABLE>", "| a |\n| --- |"),
        # a pipe that a formula already escapes keeps its one backslash: a second would free it
        (_table(r"<td>$\|x\|$</td><td>a\\|b</td>"), "| $\\|x\\|$ | a\\\\\\|b |\n| --- | --- |"),
        (_table("<td>x<sup>2</sup></td>", "<td></td>"), "| x<sup>2</sup> |\n| --- |\n|  |"),
        # a row whose cells all come from the row above says nothing more
        (
            _table("<td rowspan=2>a</td><td rowspan=2>b</td>", "", "<td>1</td><td>2</td>"),
            "| a | b |\n| --- | --- |\n| 1 | 2 |",
        ),
        (_table("<td rowspan=1000>a</td><td>b</td>"), "| a | b |\n| --- | --- |"),
        # written over several lines, in its parts
        (
            "<table>\n <thead>\n  <tr>\n   <th>A</th>\n   <th>B</th>\n  </tr>\n </thead>\n"
            " <tbody>\n  <tr><td>1</td>\n  <td>2</td></tr>\n </tbody>\n</table>",
            "| A | B |\n| --- | --- |\n| 1 | 2 |",
        ),
    ],
)
def test_a_table_becomes_a_markdown_table(source, expected):
    assert markdown_tables(source) == expected


def test_the_text_around_each_table_stays():
    text = f"Before.\n{_table('<td>a</td>')}\nBetween.\n\n{_table('<td>b</td>')}\n\nAfter."
    assert markdown_tables(text) == "Before.\n\n| a |\n| --- |\n\nBetween.\n\n| b |\n| --- |\n\nAfter."


@pytest.mark.parametrize("text", ["", "  No table, $$x < y$$.\n", "A <tablet> is no table.", "| a |\n| --- |\n"])
def test_a_text_without_an_html_table_is_returned_as_it_is(text):
    assert markdown_tables(text) == text


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(_table("<td>a</td>", "<td>b</td><td>c</td>"), id="a hole"),
        pytest.param(_table("<td>a</td><td rowspan=2>b</td>", "<td colspan=2>c</td>"), id="two cells on one place"),
        pytest.param(_table(f"<td>{_table('<td>a</td>')}</td>"), id="a table inside a table"),
        pytest.param("Text <table><tr><td>a</td></tr>", id="a table left open"),
        pytest.param("Text <TABLE><tr><td>a", id="a table left open, in capitals"),
        pytest.param("a</td></tr></table>", id="a table never opened"),
        pytest.param("<table><tr><td>a<td>b</td></tr></table>", id="a cell left open"),
        pytest.param("<table><tr><td>a</td></table>", id="a row left open"),
        pytest.param("<table><tr><td>a</td><tr><td>b</td></tr></table>", id="a row left open before another"),
        pytest.param("<table><td>a</td></table>", id="a cell outside a row"),
        pytest.param("<table><tr></tr><td>a</td></table>", id="a cell after its row"),
        pytest.param(_table("<td>a</td>", '<td><b title="x>b</b></td>'), id="a quote left open in a cell"),
        pytest.param('<table><tr><td>a</td></tr><b title="x>b</b></table>', id="a quote left open after the rows"),
        pytest.param(_table("<td>a<![CDATA[b]]></td>"), id="text the parser would drop"),
        pytest.param("<table><tr>loose<td>a</td></tr></table>", id="text between the cells"),
        pytest.param("<table></table>", id="no cell"),
        *(
            pytest.param(_table(f"<td colspan='{n}'>a</td>"), id=f"colspan {n}")
            for n in ("x", "0", "-1", "", "1001", "1000000000", "²")
        ),
        pytest.param(_table("<td rowspan='9' colspan='x'>a</td>"), id="one span of two"),
        pytest.param(_table("<td rowspan=1000000000>a</td>"), id="a huge rowspan"),
        pytest.param(_table("<td rowspan=999 colspan=999>ab</td>", *[""] * 999), id="too long once repeated"),
    ],
)
def test_a_table_that_cannot_be_converted_gives_none(text):
    assert markdown_tables(text) is None
