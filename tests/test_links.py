"""The links between stored papers: the citation rule measured on 2026-12-26 (#557)."""

from __future__ import annotations

import pytest

from knowledge_base import links
from knowledge_base.db import get_connection, init_schema
from knowledge_base.links import link_citations
from knowledge_base.papers import add_relationship, correct_paper, register_paper
from tests.conftest import add_chunk, add_revision

LONG = "A Generic Library for Digital Topology and Its Uses"  # over 30 folded characters: enough alone
SHORT = "Cling: An Interpreter"  # 12 to 29: needs its first author


@pytest.fixture
def conn(tmp_path):
    conn = get_connection(tmp_path / "kb.db")
    init_schema(conn)
    yield conn
    conn.close()


def _paper(conn, uri: str, title: str, *texts: str, authors=("Doe, Jane",), year: int | None = 2020, doi=None):
    """A registered paper with its passages; returns its id and theirs."""
    texts = tuple(f"The text of {uri}." if text == "its own text" else text for text in texts)
    ids = [add_chunk(conn, text, source_uri=uri, source_type="pdf", chunk_index=i) for i, text in enumerate(texts)]
    return register_paper(conn, title, list(authors), year, doi=doi, source_uri=uri)["paper_id"], ids


def _cites(conn) -> dict[tuple[int, int], int | None]:
    rows = conn.execute(
        "SELECT source_paper_id, target_paper_id, evidence_chunk_id FROM relationships WHERE relation_type = 'cites'"
    )
    return {(row[0], row[1]): row[2] for row in rows}


def _citing(conn, *texts: str, year: int | None = 2020) -> tuple[int, list[int]]:
    return _paper(conn, "/citing.pdf", "The paper that cites the others here", *texts, year=year)


def test_a_title_in_a_passage_is_a_citation_with_the_last_passage_as_evidence(conn):
    cited, _ = _paper(conn, "/cited.pdf", LONG, "its own text")
    citing, ids = _citing(
        conn,
        "As Doe shows in a generic library for digital topology and its uses,",
        "[1] Doe. A Generic Li-\nbrary for **Digital Topology** and its Uses. 2019.",
        "An appendix without references.",
    )

    assert link_citations(conn) == {"citations": 1, "citations_added": 1, "citations_unsupported": 0}
    assert _cites(conn) == {(citing, cited): ids[1]}
    row = conn.execute("SELECT confidence FROM relationships").fetchone()
    assert row["confidence"] == 1.0


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Vasilev. Cling: an interpreter. 2012.", True),
        ("Cling, an interpreter. " + "x" * 193 + "Vasilev", True),
        ("Cling, an interpreter. " + "x" * 194 + "Vasilev", False),  # one character too far
        ("We used Cling: an interpreter.", False),
        ("We used Cling: an interpreter. " + "x" * 300 + " Vasilev. Cling: an interpreter. 2012.", True),
    ],
)
def test_a_short_title_needs_its_first_author_nearby(conn, text, found):
    _paper(conn, "/cited.pdf", SHORT, "its own text", authors=("Vasilev, V.", "Naumann, A."), year=2012)
    _citing(conn, text)
    assert link_citations(conn)["citations"] == found


def test_a_title_too_short_to_tell_is_never_matched(conn):
    _paper(conn, "/cited.pdf", "Pandas", "its own text", authors=("McKinney, Wes",))
    _citing(conn, "McKinney. Pandas. 2010.")
    assert link_citations(conn)["citations"] == 0


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("doi:10.1145/ABC.68.", True),
        ("doi:10.1145/abc.681", False),  # another work, whose DOI begins the same
        ("doi:10.1145/abc.68x", False),
    ],
)
def test_a_doi_is_matched_to_its_end(conn, text, found):
    _paper(conn, "/cited.pdf", LONG, "its own text", doi="10.1145/abc.68")
    _citing(conn, text)
    assert link_citations(conn)["citations"] == found


def test_a_doi_that_ends_its_passage_is_found_whatever_follows(conn):
    cited, _ = _paper(conn, "/cited.pdf", LONG, "its own text", doi="10.1145/abc.68")
    citing, ids = _citing(conn, "https://doi.org/10.1145/abc.68", "1 Introduction")
    link_citations(conn)
    assert _cites(conn) == {(citing, cited): ids[0]}


@pytest.mark.parametrize(("citing_year", "found"), [(2019, True), (2018, False), (None, True)])
def test_a_cited_paper_is_at_most_one_year_younger(conn, citing_year, found):
    _paper(conn, "/cited.pdf", LONG, "its own text", year=2020)
    _citing(conn, f"[1] {LONG}", year=citing_year)
    assert link_citations(conn)["citations"] == found


def test_a_paper_does_not_cite_itself_nor_another_version_of_itself(conn):
    _paper(conn, "/a.pdf", LONG, LONG)
    _paper(conn, "/b.pdf", f"{LONG}: Extended Version", f"{LONG}: Extended Version")
    assert link_citations(conn)["citations"] == 0


def test_a_paper_whose_title_has_no_latin_letter_still_cites(conn):
    """Its title folds to nothing, and nothing is part of every title."""
    _paper(conn, "/cited.pdf", LONG, "its own text")
    _paper(conn, "/citing.pdf", "数学形態学", f"[1] {LONG}")
    assert link_citations(conn)["citations"] == 1


def test_a_title_cut_by_a_border_is_found_in_the_first_of_the_two_passages(conn):
    cited, _ = _paper(conn, "/cited.pdf", LONG, "its own text")
    citing, ids = _citing(conn, "Before.", "[1] Doe. A Generic Library for Digital", "Topology and Its Uses. 2019.")
    link_citations(conn)
    assert _cites(conn) == {(citing, cited): ids[1]}


def test_a_match_inside_a_passage_beats_a_later_border(conn):
    cited, _ = _paper(conn, "/cited.pdf", LONG, "its own text")
    citing, ids = _citing(conn, f"We extend {LONG}.", "[1] A Generic Library for Digital", "Topology and Its Uses.")
    link_citations(conn)
    assert _cites(conn) == {(citing, cited): ids[0]}


def test_the_files_of_a_paper_all_count_and_make_no_border_between_them(conn):
    cited, _ = _paper(conn, "/cited.pdf", LONG, "its own text")
    citing, ids = _citing(conn, "A Generic Library for Digital")
    preprint = add_chunk(conn, "Topology and Its Uses.", source_uri="/preprint.pdf", source_type="pdf")
    conn.execute("INSERT INTO paper_paths (paper_id, path, is_primary) VALUES (?, '/preprint.pdf', FALSE)", (citing,))
    conn.commit()
    assert link_citations(conn)["citations"] == 0

    last = add_chunk(conn, f"[1] {LONG}", source_uri="/preprint.pdf", source_type="pdf", chunk_index=1)
    conn.commit()
    link_citations(conn)
    assert _cites(conn) == {(citing, cited): last}
    assert last not in (preprint, *ids)


def test_only_the_current_text_counts(conn):
    _paper(conn, "/cited.pdf", LONG, "its own text")
    _citing(conn, f"[1] {LONG}")
    add_revision(conn, "/citing.pdf", "The reference was taken out.", source_type="pdf")
    assert link_citations(conn)["citations"] == 0


def test_a_second_pass_adds_nothing_and_new_evidence_replaces_evidence_that_left_the_text(conn):
    cited, _ = _paper(conn, "/cited.pdf", LONG, "its own text")
    citing, ids = _citing(conn, f"[1] {LONG}")
    link_citations(conn)
    assert link_citations(conn) == {"citations": 1, "citations_added": 0, "citations_unsupported": 0}
    assert _cites(conn) == {(citing, cited): ids[0]}

    add_revision(conn, "/citing.pdf", f"[7] Doe. {LONG}.", source_type="pdf")
    link_citations(conn)
    (evidence,) = _cites(conn).values()
    assert conn.execute("SELECT content FROM chunks WHERE id = ?", (evidence,)).fetchone()[0] == f"[7] Doe. {LONG}."


def test_a_link_made_by_hand_is_kept_as_it_is_and_counted(conn):
    cited, _ = _paper(conn, "/cited.pdf", LONG, "its own text")
    other, _ = _paper(conn, "/other.pdf", "Another work that nobody names in a passage", "its own text")
    citing, ids = _citing(conn, "See the first page.", f"[1] {LONG}")
    add_relationship(conn, citing, cited, "cites", 0.4, ids[0])
    add_relationship(conn, citing, other, "cites", 0.7)

    assert link_citations(conn) == {"citations": 1, "citations_added": 0, "citations_unsupported": 1}
    assert _cites(conn) == {(citing, cited): ids[0], (citing, other): None}
    assert {row[0] for row in conn.execute("SELECT confidence FROM relationships")} == {0.4, 0.7}


def test_a_citation_that_a_corrected_title_no_longer_supports_stays_and_is_counted(conn):
    cited, _ = _paper(conn, "/cited.pdf", LONG, "its own text")
    citing, ids = _citing(conn, f"[1] {LONG}")
    link_citations(conn)
    correct_paper(conn, cited, title="The title that its first page really prints")
    conn.commit()
    assert link_citations(conn) == {"citations": 0, "citations_added": 0, "citations_unsupported": 1}
    assert _cites(conn) == {(citing, cited): ids[0]}


@pytest.mark.parametrize("gone", ["paper", "passage", "passage of this paper"])
def test_what_is_deleted_between_the_reading_and_the_writing_is_left_out(conn, monkeypatch, gone):
    cited, _ = _paper(conn, "/cited.pdf", LONG, "its own text")
    _, ids = _citing(conn, f"[1] {LONG}")
    find = links._find_citations

    def then_delete(conn):
        found = find(conn)
        if gone == "paper":
            conn.execute("DELETE FROM paper_paths WHERE paper_id = ?", (cited,))
            conn.execute("DELETE FROM papers WHERE id = ?", (cited,))
        elif gone == "passage of this paper":  # another document holds the same text, so the chunk stays
            conn.execute(
                "UPDATE chunk_occurrences SET source_uri = '/cited.pdf', chunk_index = 9 WHERE chunk_id = ?", ids
            )
        else:
            conn.execute("UPDATE papers SET abstract_chunk_id = NULL")
            conn.execute("DELETE FROM chunk_occurrences WHERE chunk_id = ?", (ids[0],))
            conn.execute("DELETE FROM chunks WHERE id = ?", (ids[0],))
        conn.commit()
        return found

    monkeypatch.setattr(links, "_find_citations", then_delete)
    assert link_citations(conn)["citations_added"] == 0
    assert _cites(conn) == {}


def test_authors_stored_as_plain_text_are_read(conn):
    cited, _ = _paper(conn, "/cited.pdf", SHORT, "its own text", year=2012)
    conn.execute("UPDATE papers SET authors = 'Vassil Vasilev; Axel Naumann' WHERE id = ?", (cited,))
    _citing(conn, "V. Vasilev. Cling: an interpreter.")
    assert link_citations(conn)["citations"] == 1
