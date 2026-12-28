"""The names whose signs count in the keyword search (#684)."""

from __future__ import annotations

import sqlite3

import pytest

from knowledge_base.db import get_connection, init_schema
from knowledge_base.ingest import ingest_file, reingest_file, remove_document
from knowledge_base.redact_store import rewrite
from knowledge_base.search import search
from knowledge_base.search_names import spelled
from tests.conftest import add_chunk


def _in_step(conn: sqlite3.Connection) -> None:
    """The index holds what ``chunks_named`` says, no more and no less; FTS5 raises otherwise."""
    conn.execute("INSERT INTO chunks_fts(chunks_fts, rank) VALUES ('integrity-check', 1)")
    conn.commit()


@pytest.mark.parametrize(
    ("text", "written"),
    [
        ("A C++20 library", "A Cplusplus-20 library"),
        ("_C++_ (c++) “C#”", "_Cplusplus-_ (cplusplus-) “Csharp-”"),
        ("C++C++", "Cplusplus-Cplusplus-"),
        *[
            (text, text)
            for text in (
                "libstdc++ and paper.pdf#page=3",
                "Blitz++",
                "std::enable_if",
                "ResNet-50 GPT-3.5",
                "C+ C",
                "a\x00b",
            )
        ],
    ],
)
def test_spelled(text, written):
    assert spelled(text, "c++ c# f#") == written


def test_spelled_takes_the_longest_name():
    assert spelled("C++ C+", "c+ c++") == "Cplusplus- Cplus-"


@pytest.mark.parametrize("names", [None, ""])
def test_spelled_without_a_name_changes_nothing(names):
    assert spelled("C++ and C#", names) == "C++ and C#"


def test_the_index_follows_every_write(tmp_path, stub_document_embedder):
    conn = get_connection(tmp_path / "k.db")
    init_schema(conn)
    doc = tmp_path / "doc.md"
    for text, write in (
        ("# Doc\n\nC++ templates and C# generics.\n", ingest_file),
        ("# Doc\n\nC++20 concepts, not C# generics.\n", ingest_file),
        ("# Doc\n\nOnly F# now.\n", reingest_file),
    ):
        doc.write_text(text)
        write(conn, doc)
        _in_step(conn)
    add_chunk(conn, "a C++ key AKIA" + "Q7XW3RT9LP2VB6NM", source_uri="/d/k.md")
    conn.commit()
    assert rewrite(conn)["rewritten"] == 1
    _in_step(conn)
    doc.unlink()
    remove_document(conn, str(doc))
    _in_step(conn)


TEXTS = (
    "A C++20 library",
    "A C compiler",
    "C# generics",
    "F# functors",
    "Blitz++ arrays",
    "SugarCrepe++ benchmark",
    "std::enable_if trick",
    "ResNet-50 and GPT-3.5",
)


@pytest.fixture
def named(kb_conn) -> sqlite3.Connection:
    """A store with one document for each of ``TEXTS``."""
    for i, text in enumerate(TEXTS):
        add_chunk(kb_conn, text, source_uri=f"/d/{i}.md")
    kb_conn.commit()
    return kb_conn


def _found(conn: sqlite3.Connection, query: str, **options) -> set[str]:
    return {hit.content for hit in search(conn, query, mode="fts", **options)}


@pytest.mark.parametrize("keyword_prefilter", [False, True])
@pytest.mark.parametrize(
    ("query", "text"),
    [
        ("C++", TEXTS[0]),
        ("c++20", TEXTS[0]),
        ("C", TEXTS[1]),
        ("C#", TEXTS[2]),
        ("F#", TEXTS[3]),
        ("Blitz", TEXTS[4]),
        ("SugarCrepe", TEXTS[5]),
        ("std::enable_if", TEXTS[6]),
        ("ResNet-50", TEXTS[7]),
        ("GPT-3.5", TEXTS[7]),
    ],
)
def test_a_search_finds_a_name_by_its_signs(named, query, text, keyword_prefilter):
    assert _found(named, query, keyword_prefilter=keyword_prefilter) == {text}


def test_a_name_and_its_letter_are_two_words_of_one_query(named):
    assert _found(named, "C++ versus C") == {TEXTS[0], TEXTS[1]}


def test_the_embedder_reads_the_query_as_typed(named, stub_embedder):
    search(named, "C++ templates", mode="hybrid")
    assert stub_embedder == ["C++ templates"]
