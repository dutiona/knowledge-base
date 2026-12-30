"""The passages before and after a search result, in its own document (#857)."""

from __future__ import annotations

import json
import sqlite3

import pytest

from knowledge_base.exceptions import NotFoundError, ValidationError
from knowledge_base.ingest import _hold
from knowledge_base.search import read_on
from tests.conftest import add_chunk, add_revision

PAPER, OTHER = "corpus:/a/paper.pdf", "content://desk/other.md"
WORDS = ["alpha", "bravo", "charlie", "delta", "echo", "foxtrot"]


def _document(conn: sqlite3.Connection, uri: str, texts: list[str], source_type: str = "markdown") -> list[int]:
    return [
        add_chunk(conn, text, source_uri=uri, source_type=source_type, chunk_index=i) for i, text in enumerate(texts)
    ]


def _texts(answer: dict) -> tuple[list[str], list[str]]:
    before, after = ([passage["content"] for passage in answer[side]] for side in ("before", "after"))
    return before, after


def test_the_passages_around_one_come_in_the_documents_order(kb_conn):
    ids = _document(kb_conn, OTHER, WORDS)

    answer = read_on(kb_conn, ids[2], OTHER)
    assert answer == {
        "document": OTHER,
        "revision": 1,
        "before": [{"chunk_id": ids[1], "chunk_index": 1, "content": "bravo"}],
        "after": [{"chunk_id": ids[3], "chunk_index": 3, "content": "delta"}],
        "more_before": 1,
        "more_after": 2,
    }
    answer = read_on(kb_conn, ids[3], OTHER, before=2, after=5)
    assert _texts(answer) == (["bravo", "charlie"], ["echo", "foxtrot"])
    assert (answer["more_before"], answer["more_after"]) == (1, 0)


def test_the_ends_of_a_document_say_that_nothing_is_left(kb_conn):
    ids = _document(kb_conn, OTHER, WORDS)
    first, last = read_on(kb_conn, ids[0], OTHER), read_on(kb_conn, ids[-1], OTHER)
    assert (first["before"], first["more_before"], first["more_after"]) == ([], 0, 4)
    assert (last["after"], last["more_after"], last["more_before"]) == ([], 0, 4)

    alone = add_chunk(kb_conn, "golf", source_uri="content://desk/one.md")
    answer = read_on(kb_conn, alone, "content://desk/one.md")
    assert (_texts(answer), answer["more_before"], answer["more_after"]) == (([], []), 0, 0)


def test_the_order_is_the_documents_and_not_that_of_the_ids(kb_conn):
    late = [add_chunk(kb_conn, text, source_uri=OTHER, chunk_index=i) for i, text in ((2, "end"), (0, "start"))]
    middle = add_chunk(kb_conn, "middle", source_uri=OTHER, chunk_index=1)
    assert _texts(read_on(kb_conn, middle, OTHER)) == (["start"], ["end"])
    assert _texts(read_on(kb_conn, late[0], OTHER)) == (["middle"], [])


def test_a_passage_of_two_documents_is_read_on_in_the_one_that_is_named(kb_conn):
    ids = _document(kb_conn, OTHER, ["alpha", "shared", "bravo"])
    add_chunk(kb_conn, "charlie", source_uri=PAPER, source_type="pdf", chunk_index=1)
    _hold(kb_conn, ids[1], source_uri=PAPER, source_type="pdf", chunk_index=0, ingested_at="2026-02-01 00:00:00")
    assert _texts(read_on(kb_conn, ids[1], OTHER)) == (["alpha"], ["bravo"])
    assert _texts(read_on(kb_conn, ids[1], PAPER)) == ([], ["charlie"])


def test_only_the_current_text_is_read(kb_conn):
    ids = _document(kb_conn, OTHER, ["alpha", "kept", "bravo"])
    add_revision(kb_conn, OTHER, "new start", "kept", "new end")
    answer = read_on(kb_conn, ids[1], OTHER, before=5, after=5)
    assert (_texts(answer), answer["revision"]) == ((["new start"], ["new end"]), 2)
    with pytest.raises(NotFoundError, match="superseded"):
        read_on(kb_conn, ids[0], OTHER)


def test_a_skipped_number_and_a_figure_do_not_count(kb_conn):
    first = add_chunk(kb_conn, "alpha", source_uri=PAPER, source_type="pdf", chunk_index=0)
    add_chunk(kb_conn, "bravo", source_uri=PAPER, source_type="pdf", chunk_index=2)
    figure = add_chunk(kb_conn, "a plot", source_uri=PAPER, source_type="figure", chunk_index=1_001_000)
    answer = read_on(kb_conn, first, PAPER, after=5)
    assert ([p["chunk_index"] for p in answer["after"]], answer["more_after"]) == ([2], 0)
    with pytest.raises(NotFoundError, match="figure"):
        read_on(kb_conn, figure, PAPER)


def test_the_pages_are_those_that_a_search_would_show(kb_conn):
    held = [{"pages": [3]}, {"pages": [3, 4]}, {"pages": [3, 4], "own_pages": True}, {}]
    ids = [
        add_chunk(kb_conn, text, source_uri=uri, source_type=kind, chunk_index=i, metadata=json.dumps(meta))
        for uri, kind in ((PAPER, "pdf"), (OTHER, "markdown"))
        for i, (text, meta) in enumerate(zip([f"{kind} {word}" for word in WORDS], held, strict=False))
    ]
    paper = read_on(kb_conn, ids[3], PAPER, before=3)["before"]
    assert [passage.get("pages") for passage in paper] == [[3], None, [3, 4]]
    assert not any("pages" in passage for passage in read_on(kb_conn, ids[7], OTHER, before=3)["before"])


@pytest.mark.parametrize("asked", [{"before": -1}, {"after": 6}])
def test_more_than_five_a_side_is_refused(kb_conn, asked):
    ids = _document(kb_conn, OTHER, WORDS)
    with pytest.raises(ValidationError, match="between 0 and 5"):
        read_on(kb_conn, ids[0], OTHER, **asked)


def test_an_unknown_place_is_refused_without_repeating_it(kb_conn):
    ids = _document(kb_conn, OTHER, WORDS)
    _document(kb_conn, PAPER, ["golf"], "pdf")
    for chunk_id, document in ((ids[0], PAPER), (ids[0], "/nowhere/marker-51c.pdf"), (99_999, OTHER)):
        with pytest.raises(NotFoundError, match="source_uri") as refused:
            read_on(kb_conn, chunk_id, document)
        assert "marker-51c" not in str(refused.value) and "99999" not in str(refused.value)


def test_nothing_is_written(kb_conn):
    ids = _document(kb_conn, OTHER, WORDS)
    kb_conn.commit()
    before = kb_conn.total_changes
    read_on(kb_conn, ids[1], OTHER)
    assert kb_conn.total_changes == before and not kb_conn.in_transaction
