"""The names whose signs count in the keyword search (#684)."""

from __future__ import annotations

import sqlite3

import pytest

from knowledge_base.db import get_connection, init_schema
from knowledge_base.ingest import ingest_file, reingest_file, remove_document
from knowledge_base.redact_store import rewrite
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
