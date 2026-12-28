"""Links between stored papers, made from their stored text and vectors: no model, no request to a service.

Citations (#557): a paper cites a stored paper when that paper's title, or failing that its DOI, stands in a passage of
its current text. Titles and passages are compared folded to ASCII letters and digits, so case, hyphens, line breaks and
markup do not count. A reference whose title is printed otherwise is missed.

Closest papers (#181): a paper's vector is the mean of its passages' vectors, each taken by its direction alone, and the
closeness of two papers is the cosine between theirs. It ranks and has no bar, since the raw cosine is biased (#494).
"""

from __future__ import annotations

import json
import posixpath
import re
import sqlite3
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from itertools import pairwise

import numpy as np

from .db import get_active_space, get_vec_table_name
from .exceptions import KnowledgeBaseError
from .jobs import LINKS_JOB, submit_job

__all__ = ["link_citations", "link_closest", "link_papers", "request_links"]

#: Folded length from which a title is enough alone, and below which it says nothing even beside its author.
_TITLE_ALONE = 30
_TITLE_MIN = 12
#: Folded characters before and after a short title in which its first author's surname must stand.
_AUTHOR_WINDOW = 200
#: Folded characters taken from each side of a passage border: more than any title.
_BORDER = 300
_DOI_MIN = 10

#: How many closest papers a paper is linked to, in its own folder and in all the others.
_CLOSEST_IN_FOLDER = 5
_CLOSEST_ELSEWHERE = 3
#: Below this length a sum of directions points nowhere: they cancel out, and what is left is rounding.
_NO_DIRECTION = 1e-6


def _fold(text: str | None) -> str:
    ascii_text = unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "", ascii_text.lower())


def _first_surname(authors: str | None) -> str:
    """The first author's folded surname, from the JSON list, or from the ``;`` list that older rows hold."""
    try:
        first = (json.loads(authors or "[]") or [""])[0]
    except ValueError:
        first = (authors or "").split(";")[0]
    if "," in first:
        return _fold(first.split(",")[0])
    return _fold((first.split() or [""])[-1])


@dataclass
class _Paper:
    id: int
    title: str
    surname: str
    year: int | None
    doi: str
    #: Each file's passages as (chunk id, lower-cased text, folded text), the primary file last.
    files: list[list[tuple[int, str, str]]] = field(default_factory=list)

    def names(self, folded: str) -> bool:
        """Whether *folded* text holds this paper's title, somewhere beside its first author when the title is short."""
        if len(self.title) >= _TITLE_ALONE:
            return self.title in folded
        at = folded.find(self.title) if self.surname else -1
        while at >= 0:
            if self.surname in folded[max(0, at - _AUTHOR_WINDOW) : at + len(self.title) + _AUTHOR_WINDOW]:
                return True
            at = folded.find(self.title, at + 1)
        return False


def _papers(conn: sqlite3.Connection) -> list[_Paper]:
    papers = {
        row["id"]: _Paper(
            row["id"],
            _fold(row["title"]),
            _first_surname(row["authors"]),
            row["year"],
            (row["doi"] or "").strip().lower(),
        )
        for row in conn.execute("SELECT id, title, authors, year, doi FROM papers ORDER BY id")
    }
    files: dict[tuple[int, str], list[tuple[int, str, str]]] = defaultdict(list)
    for row in conn.execute(
        "SELECT f.paper_id, f.path, p.id, p.content FROM paper_paths f JOIN passages p ON p.source_uri = f.path"
        " WHERE p.source_type <> 'figure' ORDER BY f.paper_id, f.is_primary, f.id, p.chunk_index"
    ):
        files[row["paper_id"], row["path"]].append((row["id"], row["content"].lower(), _fold(row["content"])))
    for (paper_id, _path), passages in files.items():
        if paper_id in papers:
            papers[paper_id].files.append(passages)
    return list(papers.values())


def _evidence(citing: _Paper, cited: _Paper) -> int | None:
    """The last passage of *citing* that names *cited*, or None: the reference list stands at the end of a paper."""
    inside = border = None
    for passages in citing.files:
        for chunk_id, _raw, folded in passages:
            if cited.names(folded):
                inside = chunk_id
        for (chunk_id, _raw, before), (_id, _next, after) in pairwise(passages):
            if cited.names(before[-_BORDER:] + after[:_BORDER]):
                border = chunk_id
    return border if inside is None else inside


def _doi_evidence(citing: _Paper, doi: str) -> int | None:
    """The last passage of *citing* that holds *doi* to its end, so that 10.1/abc.68 is not read in 10.1/abc.681."""
    whole = re.compile(re.escape(doi) + r"(?![a-z0-9])")
    found = None
    for passages in citing.files:
        for chunk_id, raw, _folded in passages:
            if whole.search(raw):
                found = chunk_id
    return found


def _find_citations(conn: sqlite3.Connection) -> dict[tuple[int, int], int]:
    """Every (citing, cited) pair of papers that the stored text shows, with its evidence passage; writes nothing."""
    papers = _papers(conn)
    found: dict[tuple[int, int], int] = {}
    for citing in papers:
        # One search in the joined text rules out almost every pair. It holds every passage and every border, so it can
        # only let too much through, never too little.
        folded = "".join(text for passages in citing.files for _id, _raw, text in passages)
        raw = "\n".join(text for passages in citing.files for _id, text, _folded in passages)
        for cited in papers:
            if cited.id == citing.id or not cited.title or cited.title in citing.title:
                continue
            if citing.title and citing.title in cited.title:
                continue
            if citing.year and cited.year and cited.year > citing.year + 1:
                continue
            evidence = None
            if len(cited.title) >= _TITLE_MIN and cited.title in folded:
                evidence = _evidence(citing, cited)
            if evidence is None and len(cited.doi) >= _DOI_MIN and cited.doi in raw:
                evidence = _doi_evidence(citing, cited.doi)
            if evidence is not None:
                found[citing.id, cited.id] = evidence
    return found


def link_citations(conn: sqlite3.Connection) -> dict[str, int]:
    """Store a ``cites`` link for every citation between stored papers, with the passage that shows it.

    Nothing is deleted: the table does not say whether a link was made here or by a person. ``citations_unsupported``
    counts the stored ones that the text does not show today. A link that is there keeps its confidence, and its
    evidence too while that passage is in the paper's current text. The reading takes seconds and holds no lock; the
    writing is one short transaction, which leaves out what was deleted or replaced meanwhile.
    """
    found = _find_citations(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        stored = {
            (row["source_paper_id"], row["target_paper_id"])
            for row in conn.execute(
                "SELECT source_paper_id, target_paper_id FROM relationships WHERE relation_type = 'cites'"
            )
        }
        conn.executemany(
            "INSERT INTO relationships (source_paper_id, target_paper_id, relation_type, evidence_chunk_id)"
            " SELECT :citing, :cited, 'cites', :passage WHERE EXISTS (SELECT 1 FROM papers WHERE id = :cited)"
            " AND EXISTS (SELECT 1 FROM passages p JOIN paper_paths f ON f.path = p.source_uri"
            " WHERE p.id = :passage AND f.paper_id = :citing)"
            " ON CONFLICT (source_paper_id, target_paper_id, relation_type) DO UPDATE"
            " SET evidence_chunk_id = excluded.evidence_chunk_id"
            " WHERE relationships.evidence_chunk_id IS NULL OR relationships.evidence_chunk_id NOT IN"
            " (SELECT p.id FROM passages p JOIN paper_paths f ON f.path = p.source_uri WHERE f.paper_id = :citing)",
            [{"citing": citing, "cited": cited, "passage": passage} for (citing, cited), passage in found.items()],
        )
        (total,) = conn.execute("SELECT COUNT(*) FROM relationships WHERE relation_type = 'cites'").fetchone()
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {
        "citations": len(found),
        "citations_added": total - len(stored),
        "citations_unsupported": len(stored - found.keys()),
    }


def _directions(conn: sqlite3.Connection, table: str) -> dict[int, np.ndarray]:
    """Each paper's vector, of length one; a paper whose passages have none, or whose vectors cancel out, is absent."""
    holders: dict[int, set[int]] = defaultdict(set)
    for row in conn.execute(
        "SELECT f.paper_id, p.id FROM paper_paths f JOIN passages p ON p.source_uri = f.path"
        " WHERE p.source_type <> 'figure'"
    ):
        holders[row["id"]].add(row["paper_id"])
    space = get_active_space(conn)
    element = np.dtype(np.int8 if space and space["element_type"] == "int8" else np.float32)
    sums: dict[int, np.ndarray] = {}
    for row in conn.execute(f"SELECT rowid, embedding FROM [{table}]"):  # noqa: S608  # trusted internal identifier
        if not (papers := holders.get(row["rowid"])):
            continue
        vector = np.frombuffer(row["embedding"], dtype=element).astype(np.float64)
        length = np.linalg.norm(vector)
        if length > 0:
            for paper in papers:
                sums[paper] = sums.get(paper, 0) + vector / length
    lengths = {paper: np.linalg.norm(total) for paper, total in sums.items()}
    return {paper: sums[paper] / lengths[paper] for paper in sorted(sums) if lengths[paper] > _NO_DIRECTION}


def _find_closest(conn: sqlite3.Connection) -> tuple[str, list[tuple[int, int, float]]]:
    """The vector table read, and every (paper, neighbour, closeness) that it gives; writes nothing."""
    table = get_vec_table_name(conn)
    directions = _directions(conn, table)
    folders = {
        row["paper_id"]: posixpath.dirname(row["path"])
        for row in conn.execute("SELECT paper_id, path FROM paper_paths ORDER BY is_primary, id DESC")
    }
    papers = [paper for paper in directions if paper in folders]  # one deleted meanwhile has none
    if not papers:
        return table, []
    matrix = np.stack([directions[paper] for paper in papers])
    # Rounded, so that equal papers stay equal whatever their place in the product; the sort then keeps the id's order.
    closeness = np.round(matrix @ matrix.T, 12)
    found = []
    for row, paper in enumerate(papers):
        left = {True: _CLOSEST_IN_FOLDER, False: _CLOSEST_ELSEWHERE}
        for column in np.argsort(-closeness[row], kind="stable"):
            neighbour = papers[column]
            same = folders[neighbour] == folders[paper]
            if neighbour != paper and left[same]:
                left[same] -= 1
                found.append((paper, neighbour, float(closeness[row, column])))
    return table, found


def link_closest(conn: sqlite3.Connection) -> dict[str, int]:
    """Replace every ``similar`` link: each paper's closest ones in its folder, and in the others.

    A link goes from the paper to its neighbour, with their closeness as confidence, 0 when it is negative. Like
    :func:`link_citations`, this reads for seconds without a lock and writes in one short transaction.
    """
    table, found = _find_closest(conn)
    conn.execute("BEGIN IMMEDIATE")
    try:
        if get_vec_table_name(conn) != table:
            raise KnowledgeBaseError("the embedding space changed while the papers were compared: run it again")
        conn.execute("DELETE FROM relationships WHERE relation_type = 'similar'")
        conn.executemany(
            "INSERT INTO relationships (source_paper_id, target_paper_id, relation_type, confidence)"
            " SELECT :paper, :neighbour, 'similar', :closeness WHERE EXISTS (SELECT 1 FROM papers WHERE id = :paper)"
            " AND EXISTS (SELECT 1 FROM papers WHERE id = :neighbour)",
            [{"paper": p, "neighbour": n, "closeness": min(max(c, 0.0), 1.0)} for p, n, c in found],
        )
        (stored,) = conn.execute("SELECT COUNT(*) FROM relationships WHERE relation_type = 'similar'").fetchone()
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"closest_links": stored}


def link_papers(conn: sqlite3.Connection) -> dict[str, int]:
    """One pass over all papers: their citations, then their closest papers."""
    return link_citations(conn) | link_closest(conn)


def request_links(conn: sqlite3.Connection, documents: Iterable[str]) -> int | None:
    """Queue one pass over all papers when one of *documents* is a registered paper's file; its job id, or None."""
    owner = dict(conn.execute("SELECT path, paper_id FROM paper_paths").fetchall())
    paper_id = next((owner[name] for name in documents if name in owner), None)
    return None if paper_id is None else submit_job(conn, paper_id, LINKS_JOB, {"paper_id": paper_id})
