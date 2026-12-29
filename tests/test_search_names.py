"""The names whose signs count in the keyword search (#684)."""

from __future__ import annotations

import json
import sqlite3

import pytest

from knowledge_base.db import get_connection, init_schema
from knowledge_base.indexer import main
from knowledge_base.ingest import ingest_file, reingest_file, remove_document
from knowledge_base.redact_store import rewrite
from knowledge_base.search import search
from knowledge_base.search_names import change, listed, spelled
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


@pytest.fixture
def cli(named, tmp_path, capsys):
    """Run ``knowledge-base-ingest names`` on the store of ``named``; its answer, or its error after an exit of 1."""

    def run(*argv: str) -> dict:
        try:
            main(["--db", str(tmp_path / "test.db"), "names", *argv])
        except SystemExit as exc:
            assert exc.code == 1
            return json.loads(capsys.readouterr().err)
        return json.loads(capsys.readouterr().out)

    return run


def test_the_list_is_changed_from_the_command_line(cli, named, tmp_path, stub_document_embedder):
    assert cli("list") == {"names": ["c#", "c++", "f#"]}
    assert cli("add", "Blitz++", "--dry-run") == {"added": "Blitz++", "passages": 1, "dry_run": True}
    assert cli("list") == {"names": ["c#", "c++", "f#"]}
    assert _found(named, "Blitz") == {TEXTS[4]}

    assert cli("add", "Blitz++") == {"added": "Blitz++", "passages": 1, "dry_run": False}
    assert (_found(named, "Blitz"), _found(named, "blitz++")) == (set(), {TEXTS[4]})
    ingest_file(named, _document(tmp_path / "later.md", "Later Blitz++ news"))
    assert (len(_found(named, "Blitz")), len(_found(named, "Blitz++"))) == (0, 2)
    _in_step(named)

    assert cli("remove", "Blitz++") == {"removed": "Blitz++", "passages": 2, "dry_run": False}
    ingest_file(named, _document(tmp_path / "last.md", "The last Blitz++ news"))
    assert len(_found(named, "Blitz")) == 3
    _in_step(named)


def _document(path, text: str):
    path.write_text(text)
    return path


def test_without_a_name_the_search_is_as_before_the_list(cli, named, tmp_path, stub_document_embedder):
    for name in ("C++", "C#", "F#"):
        cli("remove", name)
    ingest_file(named, _document(tmp_path / "later.md", "Later C++ news"))
    _in_step(named)
    assert cli("list") == {"names": []}
    assert _found(named, "C++") == {TEXTS[0], TEXTS[1], TEXTS[2], "Later C++ news"}


@pytest.mark.parametrize(
    ("argv", "reason"),
    [
        *[
            (("add", name), "a name is letters and digits, at least one letter, that end with")
            for name in ("model", "std::enable_if", "ResNet-50", ".NET", "Objective-C++", "A*", "10+", "++", "", "C ++")
        ],
        (("add", "the+"), "'the' is a common word"),
        (("add", "i++"), "'i' is a common word"),
        (("add", "c++"), "already on the list"),
        (("add", "C++", "--dry-run"), "already on the list"),
        (("remove", "Q#"), "not on the list"),
    ],
)
def test_a_change_is_refused_with_its_reason(cli, argv, reason):
    assert reason in cli(*argv)["error"]
    assert cli("list") == {"names": ["c#", "c++", "f#"]}


def test_the_list_and_the_index_change_together(named):
    named.execute("DROP TABLE chunks_fts")
    with pytest.raises(sqlite3.OperationalError):
        change(named, "Blitz++", add=True, dry_run=False)
    assert listed(named) == ["c#", "c++", "f#"]


def test_a_dry_run_waits_for_no_writer(cli, named):
    named.execute("BEGIN IMMEDIATE")
    assert cli("add", "Blitz++", "--dry-run")["passages"] == 1
    named.rollback()
