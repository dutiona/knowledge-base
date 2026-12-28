"""The links between stored papers: the citation rule measured on 2026-12-26 (#557), and the closest papers (#181)."""

from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from unittest.mock import patch

import numpy as np
import pytest

from knowledge_base import links
from knowledge_base.db import get_connection, init_schema, insert_chunk_vec
from knowledge_base.exceptions import KnowledgeBaseError
from knowledge_base.links import link_citations, link_closest
from knowledge_base.papers import add_relationship, correct_paper, register_paper
from tests.conftest import _hold, add_chunk, add_revision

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


def test_a_failed_write_changes_no_link_and_leaves_no_transaction_open(conn):
    _paper(conn, "/cited.pdf", LONG, "its own text")
    _citing(conn, f"[1] {LONG}")
    # Raised after the row is written, as a full disk would, so only a rollback takes the row away.
    conn.execute(
        "CREATE TRIGGER fails AFTER INSERT ON relationships WHEN NEW.relation_type = 'cites'"
        " BEGIN SELECT RAISE(FAIL, 'the write failed'); END"
    )
    conn.commit()

    with pytest.raises(sqlite3.Error, match="the write failed"):
        link_citations(conn)

    assert not conn.in_transaction
    assert _cites(conn) == {}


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


# ---------------------------------------------------------------------------
# The closest papers (#181). Vectors have two dimensions, given as angles in degrees: the closest is the next angle.
# ---------------------------------------------------------------------------


@pytest.fixture
def plane(tmp_path):
    with closing(get_connection(tmp_path / "plane.db")) as conn:
        conn.execute("CREATE TABLE config (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO config (key, value) VALUES ('embed_model', 'test'), ('embed_dim', '2')")
        conn.commit()
        init_schema(conn)
        yield conn


def _at(degrees: float, length: float = 1.0) -> list[float]:
    return [length * math.cos(math.radians(degrees)), length * math.sin(math.radians(degrees))]


def _placed(conn, uri: str, *vectors: list[float]) -> int:
    """A registered paper with one passage for each vector."""
    paper, ids = _paper(conn, uri, f"The paper at {uri}", *(f"{uri} passage {i}" for i in range(len(vectors))))
    for chunk_id, vector in zip(ids, vectors, strict=True):
        insert_chunk_vec(conn, chunk_id, vector)
    conn.commit()
    return paper


def _closest(conn, paper: int) -> list[tuple[int, float]]:
    return [
        (row["target_paper_id"], row["confidence"])
        for row in conn.execute(
            "SELECT target_paper_id, confidence FROM relationships"
            " WHERE relation_type = 'similar' AND source_paper_id = ? ORDER BY confidence DESC, id",
            (paper,),
        )
    ]


def _ids(links: list[tuple[int, float]]) -> list[int]:
    return [paper for paper, _ in links]


def test_a_paper_gets_its_five_closest_in_its_folder_and_three_in_others(plane):
    first = _placed(plane, "/topology/0.pdf", _at(0))
    same = [_placed(plane, f"/topology/{n}.pdf", _at(10 * n)) for n in range(1, 8)]
    other = [
        _placed(plane, f"/{folder}/x.pdf", _at(angle)) for folder, angle in zip("abcd", (5, 15, 25, 35), strict=True)
    ]

    assert link_closest(plane)["closest_links"] == 8 * 8 + 4 * 3  # those of other folders have no neighbour in theirs

    links = _closest(plane, first)
    assert _ids(links) == [other[0], same[0], other[1], same[1], other[2], same[2], same[3], same[4]]
    assert links[1][1] == pytest.approx(math.cos(math.radians(10)))
    assert first not in _ids(_closest(plane, same[6]))  # the seventh is not among the five of its neighbour's


def test_a_link_goes_one_way(plane):
    lonely = _placed(plane, "/a/0.pdf", _at(90))
    crowd = [_placed(plane, f"/a/{n}.pdf", _at(n)) for n in range(1, 8)]
    link_closest(plane)
    assert _ids(_closest(plane, lonely)) == crowd[:1:-1]
    assert all(lonely not in _ids(_closest(plane, paper)) for paper in crowd)


def test_folders_of_one_name_under_two_parents_are_two(plane):
    here = _placed(plane, "/a/papers/0.pdf", _at(0))
    for n in range(1, 5):
        _placed(plane, f"/b/papers/{n}.pdf", _at(n))
    link_closest(plane)
    assert len(_closest(plane, here)) == 3


def test_the_folder_is_the_primary_files(plane):
    moved = _placed(plane, "/a/0.pdf", _at(0))
    plane.execute("INSERT INTO paper_paths (paper_id, path, is_primary) VALUES (?, '/b/copy.pdf', 0)", (moved,))
    for n in range(1, 5):
        _placed(plane, f"/a/{n}.pdf", _at(n))
    link_closest(plane)
    assert len(_closest(plane, moved)) == 4


def test_only_the_current_text_counts_and_no_figure(plane, monkeypatch):
    paper = _placed(plane, "/a/0.pdf", _at(0))
    near, far = _placed(plane, "/a/1.pdf", _at(1)), _placed(plane, "/a/2.pdf", _at(60))
    figure = add_chunk(plane, "a figure", source_uri="/a/0.pdf", source_type="figure", chunk_index=9)
    insert_chunk_vec(plane, figure, _at(90, 50))
    plane.commit()
    link_closest(plane)
    assert _closest(plane, paper) == [
        (near, pytest.approx(math.cos(math.radians(1)))),
        (far, pytest.approx(math.cos(math.radians(60)))),
    ]

    monkeypatch.setattr("tests.conftest.TEST_EMBED_DIM", 2)
    add_revision(plane, "/a/0.pdf", "its new text, at 45 degrees", source_type="pdf")
    link_closest(plane)
    assert _ids(_closest(plane, paper)) == [far, near]


def test_links_are_stored_nearest_first(plane):
    """Their ids keep the order of the papers stored as 0, which related_papers reads (#790)."""
    paper = _placed(plane, "/a/0.pdf", _at(0))
    farthest, far, near = (_placed(plane, f"/a/{n}.pdf", _at(angle)) for n, angle in enumerate((170, 100, 10), 1))
    link_closest(plane)
    stored = plane.execute(
        "SELECT target_paper_id, confidence FROM relationships WHERE source_paper_id = ? ORDER BY id", (paper,)
    ).fetchall()
    assert [row["target_paper_id"] for row in stored] == [near, far, farthest]
    assert [row["confidence"] for row in stored][1:] == [0.0, 0.0]


def test_a_passage_counts_by_its_direction_and_once(plane):
    """Neither its vector's length nor a second file of the paper that holds it gives it more weight."""
    paper = _placed(plane, "/a/0.pdf", _at(0, 100), _at(90))
    other = _placed(plane, "/a/1.pdf", _at(45))
    plane.execute("INSERT INTO paper_paths (paper_id, path, is_primary) VALUES (?, '/a/copy.pdf', 0)", (paper,))
    (held,) = plane.execute("SELECT id FROM chunks WHERE content = '/a/0.pdf passage 0'").fetchone()
    _hold(plane, held, source_uri="/a/copy.pdf", source_type="pdf", chunk_index=0, ingested_at="2026-02-01 00:00:00")
    plane.commit()
    link_closest(plane)
    assert _closest(plane, paper) == [(other, pytest.approx(1.0))]


def test_a_closeness_is_stored_between_0_and_1(plane):
    paper, equal, opposite = (_placed(plane, f"/a/{n}.pdf", v) for n, v in enumerate((_at(33), _at(33), _at(213))))
    link_closest(plane)
    (first, top), (second, bottom) = _closest(plane, paper)
    assert (first, second, bottom) == (equal, opposite, 0.0)
    assert 1.0 - 1e-6 < top <= 1.0


@pytest.mark.parametrize("vectors", [(), ([0.0, 0.0],), (_at(20), _at(200))])
def test_a_paper_without_a_direction_has_no_link_and_is_no_neighbour(plane, vectors):
    paper = _placed(plane, "/a/0.pdf", *vectors)
    a, b = _placed(plane, "/a/1.pdf", _at(0)), _placed(plane, "/a/2.pdf", _at(1))
    assert link_closest(plane) == {"closest_links": 2}
    assert _closest(plane, paper) == []
    assert _ids(_closest(plane, a)) == [b]


def test_a_paper_deleted_while_the_vectors_are_read_is_no_error(plane):
    a, b, c = (_placed(plane, f"/a/{n}.pdf", _at(n)) for n in range(3))
    active = links.get_active_space

    def delete_meanwhile(conn):  # between the reading of the passages and that of their vectors
        conn.execute("DELETE FROM paper_paths WHERE paper_id = ?", (b,))
        conn.execute("DELETE FROM papers WHERE id = ?", (b,))
        conn.commit()
        return active(conn)

    with patch.object(links, "get_active_space", side_effect=delete_meanwhile):
        assert link_closest(plane) == {"closest_links": 2}
    assert _ids(_closest(plane, a)) == [c]


def test_the_folder_is_the_primary_files_though_only_the_other_has_text(plane):
    paper = _placed(plane, "/b/copy.pdf", _at(0))
    plane.execute("UPDATE paper_paths SET is_primary = 0")
    plane.execute("INSERT INTO paper_paths (paper_id, path, is_primary) VALUES (?, '/a/scan.pdf', 1)", (paper,))
    for n in range(1, 5):
        _placed(plane, f"/a/{n}.pdf", _at(n))
    link_closest(plane)
    assert len(_closest(plane, paper)) == 4


def test_equal_closeness_goes_by_paper_and_every_run_gives_the_same_links(plane):
    papers = [_placed(plane, f"/a/{n}.pdf", _at(12)) for n in range(9)]
    link_closest(plane)
    first = [_ids(_closest(plane, paper)) for paper in papers]
    link_closest(plane)
    assert [_ids(_closest(plane, paper)) for paper in papers] == first
    assert first[0] == papers[1:6]


def test_a_pass_replaces_every_similar_link_and_no_other(plane):
    a, b, c = (_placed(plane, f"/a/{n}.pdf", _at(n)) for n in range(3))
    _placed(plane, "/b/far.pdf")
    add_relationship(plane, a, b, "similar", 0.123)
    add_relationship(plane, a, 4, "similar", 0.9)
    add_relationship(plane, a, c, "cites")
    link_closest(plane)
    assert _ids(_closest(plane, a)) == [b, c]
    assert _closest(plane, a)[0][1] > 0.9
    assert _cites(plane) == {(a, c): None}


def test_vectors_stored_as_int8_are_read(plane):
    paper, far, near = (_placed(plane, f"/a/{n}.pdf", _at(angle)) for n, angle in enumerate((0, 80, 10)))
    plane.execute("CREATE VIRTUAL TABLE small USING vec0(embedding int8[2], +chunk_id INTEGER)")
    for row in plane.execute("SELECT chunk_id, embedding FROM chunks_vec").fetchall():
        small = (np.frombuffer(row["embedding"], dtype=np.float32) * 127).round().astype(np.int8).tobytes()
        plane.execute(
            "INSERT INTO small (rowid, embedding, chunk_id) VALUES (?, vec_int8(?), ?)",
            (row["chunk_id"], small, row["chunk_id"]),
        )
    plane.execute("UPDATE embed_spaces SET table_name = 'small', element_type = 'int8' WHERE status = 'active'")
    plane.commit()
    link_closest(plane)
    assert _closest(plane, paper) == [
        (near, pytest.approx(math.cos(math.radians(10)), abs=0.01)),
        (far, pytest.approx(math.cos(math.radians(80)), abs=0.01)),
    ]


@pytest.mark.parametrize("change", ["space", "paper"])
def test_a_change_between_the_reading_and_the_writing(plane, change):
    a, b, c = (_placed(plane, f"/a/{n}.pdf", _at(n)) for n in range(3))
    link_closest(plane)
    before, find = _closest(plane, a), links._find_closest

    def change_meanwhile(conn):
        found = find(conn)
        if change == "space":
            conn.execute("UPDATE embed_spaces SET table_name = 'another' WHERE status = 'active'")
        else:
            conn.execute("DELETE FROM relationships")
            conn.execute("DELETE FROM papers WHERE id = ?", (b,))
        conn.commit()
        return found

    with patch.object(links, "_find_closest", side_effect=change_meanwhile):
        if change == "space":
            with pytest.raises(KnowledgeBaseError, match="run it again"):
                link_closest(plane)
            assert _closest(plane, a) == before
        else:
            assert link_closest(plane) == {"closest_links": 2}
            assert _ids(_closest(plane, a)) == [c]
