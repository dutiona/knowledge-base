"""The keyword search leaves out the words that half or more of the stored texts hold (#900)."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from pathlib import Path

import pytest

from knowledge_base import common_words, search_names, utils
from knowledge_base.common_words import telling
from knowledge_base.db import get_connection, init_schema
from knowledge_base.ingest import ingest_text, remove_document
from knowledge_base.keywords import query_words
from knowledge_base.search import KeywordSearchExpired, SearchTrace, search
from knowledge_base.utils import DeadlineExceeded, egress_deadline
from tests.conftest import add_chunk


@pytest.fixture(autouse=True)
def _nothing_remembered() -> Iterator[None]:
    common_words._remembered.clear()
    yield
    common_words._remembered.clear()


def _hold(conn: sqlite3.Connection, *texts: str) -> list[int]:
    ids = [add_chunk(conn, text, source_uri=f"/d/{text[:40]}.md") for text in texts]
    conn.commit()
    return ids


def _counted(conn: sqlite3.Connection, query: str) -> list[str]:
    """The countings that a keyword search for *query* makes."""
    made: list[str] = []
    conn.set_trace_callback(lambda sql: made.append(sql) if "count(*) FROM chunks_fts WHERE" in sql else None)
    try:
        search(conn, query, mode="fts")
    finally:
        conn.set_trace_callback(None)
    return made


# --- which words are left out -----------------------------------------------------


def test_a_word_that_half_the_texts_hold_is_left_out(kb_conn):
    _hold(kb_conn, "the opening", "the closing", "an erosion", "a dilation of the mask", "a mask", "one more")
    # "the" in 3 of 6, "mask" in 2 of 6
    assert telling(kb_conn, ["the", "mask"]) == ["mask"]
    assert telling(kb_conn, ["mask", "opening"]) == ["mask", "opening"]


def test_the_search_finds_by_the_words_that_are_left(kb_conn):
    ids = _hold(kb_conn, "the opening", "the closing", "the erosion")
    trace = SearchTrace()
    search(kb_conn, "the erosion", mode="fts", trace=trace)
    assert trace.fts == [ids[2]], "a text that only holds the common word is no hit"


@pytest.mark.parametrize("query", ["the", "the, THE", "the zzz", "zzz", "-- ???", "the -- zzz"])
def test_a_question_with_no_word_left_is_searched_whole(kb_conn, query):
    """A word that no text holds is no word left: else one misspelt word would hide what the others find."""
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    words = query_words(query)
    assert telling(kb_conn, words) == words
    trace = SearchTrace()
    search(kb_conn, query, mode="fts", trace=trace)
    assert len(trace.fts or []) == (2 if "the" in query else 0)


@pytest.mark.parametrize("texts", [[], ["the opening"], ["the opening", "a closing", "one more"]])
def test_a_small_store_finds_what_it_holds(kb_conn, texts):
    ids = _hold(kb_conn, *texts)
    trace = SearchTrace()
    search(kb_conn, "the opening", mode="fts", trace=trace)
    assert trace.fts == ids[:1]


def test_a_word_is_counted_as_it_is_searched(kb_conn):
    """C++ is not C, and C++20 is the two words side by side."""
    _hold(kb_conn, "C++ one", "C++ two", "C++ again", "C++20 three", "C four", "20 C five", "six")
    assert telling(kb_conn, query_words(search_names.spell(kb_conn, "C++ C++20 C"))) == ["Cplusplus-20", "C"]


def test_the_prefilter_keeps_its_own_words(kb_conn):
    ids = _hold(kb_conn, "opening", "opening again", "erosion")
    trace = SearchTrace()
    search(kb_conn, "opening erosion", mode="fts", keyword_prefilter=True, trace=trace)
    assert set(trace.fts or []) == set(ids)


# --- what is remembered, and until when -------------------------------------------


def test_a_word_is_counted_once_while_the_texts_stay(kb_conn, tmp_path):
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    assert len(_counted(kb_conn, "the opening")) == 2
    assert _counted(kb_conn, "the opening") == []
    assert len(_counted(kb_conn, "the erosion")) == 1, "only the new word"
    other = get_connection(tmp_path / "test.db")  # another thread's
    assert _counted(other, "the opening erosion") == []
    other.close()


def _ingest(conn: sqlite3.Connection) -> None:
    ingest_text(conn, "a dilation", source_uri="content:///new.md", source_type="markdown")


def _remove(conn: sqlite3.Connection) -> None:
    remove_document(conn, "/d/an erosion.md")


def _rewrite(conn: sqlite3.Connection) -> None:
    conn.execute("UPDATE chunks SET content = 'the erosion' WHERE content = 'an erosion'")
    conn.commit()


def _name(conn: sqlite3.Connection) -> None:
    search_names.change(conn, "j++", add=True, dry_run=False)


def _signs_alone(conn: sqlite3.Connection) -> None:
    _hold(conn, "--- ???")


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("change", [_ingest, _remove, _rewrite, _name, _signs_alone])
def test_any_change_of_the_texts_has_the_words_counted_again(kb_conn, tmp_path, change):
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    reader = get_connection(tmp_path / "test.db")
    _counted(reader, "the opening")
    change(kb_conn)
    assert len(_counted(reader, "the opening")) == 2
    reader.close()


def test_a_text_without_words_moves_the_half(kb_conn):
    _hold(kb_conn, "opening", "closing")
    assert telling(kb_conn, ["opening", "zzz"]) == ["opening", "zzz"]  # 1 of 2: none left, searched whole
    _hold(kb_conn, "--- ???")
    assert telling(kb_conn, ["opening", "zzz"]) == ["opening"]  # 1 of 3


def test_the_log_of_a_search_has_nothing_counted_again(kb_conn):
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    _counted(kb_conn, "the opening")
    kb_conn.execute("INSERT INTO query_log (query, top_k, mode, keyword_prefilter) VALUES ('q', 10, 'fts', 0)")
    kb_conn.commit()
    assert _counted(kb_conn, "the opening") == []


def test_each_write_gives_the_index_another_mark(kb_conn):
    marks = set()
    for i in range(400):
        if i % 4 == 3:
            kb_conn.execute("DELETE FROM chunk_occurrences WHERE chunk_id = (SELECT max(id) FROM chunks)")
            kb_conn.execute("DELETE FROM chunks WHERE id = (SELECT max(id) FROM chunks)")
            kb_conn.commit()
        else:
            _hold(kb_conn, f"passage {i % 7} {'word ' * (i % 50)} {i}")
        marks.add(common_words._mark(kb_conn))
    assert len(marks) == 400


def test_the_counts_of_one_search_are_of_one_moment(kb_conn, tmp_path, monkeypatch):
    """A text stored between two countings is seen by neither, and by the next search."""
    _hold(kb_conn, "the opening", "the closing", "an erosion", "a dilation", "one more")
    reader = get_connection(tmp_path / "test.db")
    count, seen = common_words._count, []

    def _and_a_write(conn: sqlite3.Connection, word: str) -> int:
        seen.append(count(conn, word))
        if len(seen) == 1:
            _hold(kb_conn, "the opening of the erosion")
        return seen[-1]

    monkeypatch.setattr(common_words, "_count", _and_a_write)
    telling(reader, ["the", "erosion"])
    assert seen == [2, 1]
    assert not reader.in_transaction
    telling(reader, ["the", "erosion"])
    assert seen[2:] == [3, 2]
    reader.close()


def test_what_a_transaction_counted_is_not_remembered(kb_conn):
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    add_chunk(kb_conn, "the third", source_uri="/d/x.md")
    assert telling(kb_conn, ["the", "opening"]) == ["opening"]
    assert kb_conn.in_transaction and not common_words._remembered
    kb_conn.rollback()
    assert kb_conn.execute("SELECT count(*) FROM chunks").fetchone()[0] == 3


def test_a_store_in_memory_is_counted_each_time():
    conn = get_connection(Path(":memory:"))
    init_schema(conn)
    _hold(conn, "the opening", "the closing", "an erosion")
    assert telling(conn, ["the", "opening"]) == ["opening"]
    assert not common_words._remembered
    conn.close()


def test_two_stores_do_not_share_their_counts(kb_conn, tmp_path):
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    assert telling(kb_conn, ["the", "erosion"]) == ["erosion"]
    other = get_connection(tmp_path / "other.db")
    init_schema(other)
    _hold(other, "an opening", "one closing", "the erosion")
    assert telling(other, ["the", "erosion"]) == ["the", "erosion"]
    other.close()


def _each_count_takes_a_second(monkeypatch) -> list[str]:
    """Put a clock of the test's own under the deadline; returns the words counted."""
    now, counted = [1000.0], []

    def _slow(_conn: sqlite3.Connection, word: str) -> int:
        counted.append(word)
        now[0] += 1
        return 1

    monkeypatch.setattr(utils, "monotonic", lambda: now[0])
    monkeypatch.setattr(common_words, "_count", _slow)
    return counted


def test_an_interrupted_count_leaves_no_more_words_than_the_limit(kb_conn, monkeypatch):
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    telling(kb_conn, ["the", "erosion"])
    monkeypatch.setattr(common_words, "_MOST_WORDS", 3)
    _each_count_takes_a_second(monkeypatch)
    with pytest.raises(DeadlineExceeded), egress_deadline(2.5):
        telling(kb_conn, ["a", "b", "c", "d", "e"])
    assert all(len(kept.held) <= 3 for kept in common_words._remembered.values())


def test_a_transaction_counts_its_own_writes(kb_conn):
    """FTS5 writes the index's mark at the commit, so inside a transaction an old mark says nothing."""
    _hold(kb_conn, "alpha", "beta", "gamma", "delta", "epsilon")
    assert telling(kb_conn, ["alpha", "beta"]) == ["alpha", "beta"]
    kb_conn.execute("UPDATE chunks SET content = 'beta' WHERE content IN ('gamma', 'delta')")
    assert telling(kb_conn, ["alpha", "beta"]) == ["alpha"]
    kb_conn.rollback()
    assert telling(kb_conn, ["alpha", "beta"]) == ["alpha", "beta"]


def test_a_search_inside_a_transaction_leaves_what_is_remembered(kb_conn):
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    telling(kb_conn, ["the", "opening"])
    add_chunk(kb_conn, "the third", source_uri="/d/x.md")
    telling(kb_conn, ["the", "opening"])
    kb_conn.rollback()
    assert _counted(kb_conn, "the opening") == []


def test_a_transaction_that_writes_nothing_adds_nothing_either(kb_conn):
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    telling(kb_conn, ["the"])
    kb_conn.execute("BEGIN")
    telling(kb_conn, ["the", "opening"])
    kb_conn.rollback()
    assert len(_counted(kb_conn, "the opening")) == 1


def test_words_already_counted_cost_nothing_at_the_limit(kb_conn, monkeypatch):
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    monkeypatch.setattr(common_words, "_MOST_WORDS", 3)
    telling(kb_conn, ["the", "opening", "erosion"])
    assert _counted(kb_conn, "the opening erosion") == []


def test_what_is_remembered_is_replaced_and_never_changed(kb_conn, tmp_path, monkeypatch):
    """Two searches at once: the one that ends last is remembered, and neither sees a count of the other come in."""
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    monkeypatch.setattr(common_words, "_MOST_WORDS", 3)
    telling(kb_conn, ["the", "an"])
    (before,) = common_words._remembered.values()
    other = get_connection(tmp_path / "test.db")
    count = common_words._count

    def _beside_another(conn: sqlite3.Connection, word: str) -> int:
        if word == "opening":
            telling(other, ["closing"])
        return count(conn, word)

    monkeypatch.setattr(common_words, "_count", _beside_another)
    telling(kb_conn, ["opening"])
    (after,) = common_words._remembered.values()
    assert set(before.held) == {"the", "an"} and set(after.held) == {"the", "an", "opening"}
    other.close()


def test_no_more_words_are_remembered_than_the_limit(kb_conn, monkeypatch):
    monkeypatch.setattr(common_words, "_MOST_WORDS", 3)
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    for words in (["a", "erosion"], ["b", "erosion"], ["a", "b", "c", "d"], ["a"]):
        telling(kb_conn, words)
        assert all(len(kept.held) <= 3 for kept in common_words._remembered.values())


def test_the_deadline_ends_the_counting_between_two_words(kb_conn, monkeypatch):
    """One short count ends before SQLite looks at the time, so a long query's many would go on past it."""
    _hold(kb_conn, "the opening", "the closing", "an erosion")
    counted = _each_count_takes_a_second(monkeypatch)
    with pytest.raises(KeywordSearchExpired), egress_deadline(2.5):
        search(kb_conn, " ".join(f"word{i}" for i in range(20)), mode="fts")
    assert counted == ["word0", "word1", "word2"] and not kb_conn.in_transaction


def test_the_deadline_ends_the_counting(kb_conn, monkeypatch):
    monkeypatch.setattr("knowledge_base.search._fts_search", lambda *_args: pytest.fail("the counting went on"))
    _hold(kb_conn, *(f"{'word ' * 50}{i}" for i in range(300)))
    with pytest.raises(KeywordSearchExpired), egress_deadline(0.0001):
        threading.Event().wait(0.001)
        search(kb_conn, " ".join(f"word{i}" for i in range(5000)), mode="fts")
    assert not kb_conn.in_transaction
