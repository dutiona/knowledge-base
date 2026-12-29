"""Paper registration, retrieval, relationships, and citation suggestions."""

from __future__ import annotations

import contextlib
import json
import re
import sqlite3

from .db import RELATIONSHIP_TYPES, escape_like, rename_document
from .documents import document_name, document_path
from .exceptions import NotFoundError, ValidationError
from .redact import redact_json
from .utils import TITLE_STOPWORDS as _STOPWORDS, compute_file_hash  # re-export

__all__ = [
    "add_relationship",
    "compute_file_hash",
    "correct_paper",
    "correct_papers",
    "export_bibtex",
    "get_paper",
    "get_paper_chunks",
    "get_paper_paths",
    "get_paper_source_uri",
    "get_relationships",
    "register_paper",
    "register_papers",
    "relocate_paper",
    "suggest_relationships",
    "sync_bibtex",
]


def get_paper_paths(conn: sqlite3.Connection, paper_id: int) -> list[dict]:
    """Get all registered paths for a paper."""
    rows = conn.execute(
        "SELECT id, path, content_hash, is_primary, added_at "
        "FROM paper_paths WHERE paper_id = ? ORDER BY is_primary DESC, added_at",
        (paper_id,),
    ).fetchall()
    return [dict(r) for r in rows]


def get_paper_source_uri(conn: sqlite3.Connection, paper_id: int) -> str | None:
    """Get primary source path for a paper via paper_paths.

    Falls back to the first document holding the abstract chunk
    if no paper_paths entry exists.
    """
    row = conn.execute(
        "SELECT path FROM paper_paths WHERE paper_id = ? AND is_primary = TRUE LIMIT 1",
        (paper_id,),
    ).fetchone()
    if row:
        return row["path"]

    # Legacy fallback
    row = conn.execute(
        "SELECT source_uri FROM chunk_occurrences"
        " WHERE chunk_id = (SELECT abstract_chunk_id FROM papers WHERE id = ?) ORDER BY id LIMIT 1",
        (paper_id,),
    ).fetchone()
    return row["source_uri"] if row else None


def get_paper_chunks(
    conn: sqlite3.Connection,
    paper_id: int,
    include_figures: bool = False,
) -> list[dict]:
    """Get chunks for a paper via paper_paths.

    Args:
        include_figures: If True, include figure chunks. Default False
            (matches extraction.py usage). get_paper passes True to
            include all chunk types.
    """
    source_uri = get_paper_source_uri(conn, paper_id)
    if not source_uri:
        return []
    query = "SELECT id, content, chunk_index FROM passages WHERE source_uri = ?"
    if not include_figures:
        query += " AND source_type != 'figure'"
    query += " ORDER BY chunk_index"
    chunks = conn.execute(query, (source_uri,)).fetchall()
    return [{"id": c["id"], "content": c["content"], "chunk_index": c["chunk_index"]} for c in chunks]


def relocate_paper(
    conn: sqlite3.Connection,
    paper_id: int,
    new_path: str,
    content_hash: str | None = None,
) -> dict:
    """Update a paper's filesystem path after a move/rename.

    Updates paper_paths and the document's passages atomically: a file ingested
    at its new path before this call becomes one document with the old one.
    Validates: new_path must exist, must not be owned by another paper,
    and content hash must match if previous hash is known.
    """
    new_path = document_name(conn, new_path)

    current = conn.execute(
        "SELECT id, path, content_hash FROM paper_paths WHERE paper_id = ? AND is_primary = TRUE LIMIT 1",
        (paper_id,),
    ).fetchone()
    if not current:
        raise NotFoundError(f"No paper_paths entry for paper {paper_id}")

    old_path = current["path"]

    p = document_path(new_path)
    if not p.exists():
        raise ValidationError(f"New path does not exist: {new_path}")

    conflict = conn.execute(
        "SELECT paper_id FROM paper_paths WHERE path = ? AND paper_id != ?",
        (new_path, paper_id),
    ).fetchone()
    if conflict:
        raise ValidationError(f"Path already owned by paper {conflict['paper_id']}: {new_path}")

    if content_hash is None:
        try:
            content_hash = compute_file_hash(p)
        except OSError as e:
            raise ValidationError(f"Cannot read file for hashing: {e}") from e

    if current["content_hash"] and content_hash != current["content_hash"]:
        raise ValidationError(
            "Content hash mismatch — file at new_path has different content "
            f"(expected {current['content_hash']}, actual {content_hash})"
        )

    try:
        conn.execute(
            "UPDATE paper_paths SET path = ?, content_hash = ? WHERE id = ?",
            (new_path, content_hash, current["id"]),
        )
        rename_document(conn, old_path, new_path)
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    return {"paper_id": paper_id, "old_path": old_path, "new_path": new_path}


def _insert_paper(conn: sqlite3.Connection, name: str | None, file_hash: str | None, fields: dict) -> dict:
    """Insert a paper with *fields*, redacted, and the document *name* as its file; commits nothing.

    Its abstract is the document's first current passage, if any. A document that another paper has stays with that
    one, which ``path_conflict`` then names.
    """
    fields = _as_stored(fields)
    row = conn.execute("SELECT id FROM passages WHERE source_uri = ? ORDER BY chunk_index LIMIT 1", (name,)).fetchone()
    abstract_chunk_id = row and row["id"]
    paper_id = conn.execute(
        "INSERT INTO papers (title, authors, year, venue, doi, bibtex, abstract_chunk_id) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            fields["title"],
            json.dumps(fields.get("authors") or []),
            *(fields.get(field) for field in ("year", "venue", "doi", "bibtex")),
            abstract_chunk_id,
        ),
    ).lastrowid
    result = {"paper_id": paper_id, "abstract_chunk_id": abstract_chunk_id}
    if name:
        owner = conn.execute("SELECT paper_id FROM paper_paths WHERE path = ?", (name,)).fetchone()
        if owner:
            result["path_conflict"] = owner["paper_id"]
        else:
            conn.execute(
                "INSERT INTO paper_paths (paper_id, path, content_hash, is_primary) VALUES (?, ?, ?, TRUE)",
                (paper_id, name, file_hash),
            )
    return result


def register_paper(
    conn: sqlite3.Connection,
    title: str,
    authors: list[str] | None = None,
    year: int | None = None,
    venue: str | None = None,
    doi: str | None = None,
    bibtex: str | None = None,
    source_uri: str | None = None,
) -> dict:
    """Register a paper. Optionally link to already-ingested chunks via source_uri.

    Its text is stored redacted; ``source_uri`` is a file's path or the name a result cites, and is stored as that name.
    """
    file_hash = None
    if source_uri:
        source_uri = document_name(conn, source_uri)
        # Hash is best-effort: the paper is still registered when its file is not on this machine or cannot be read
        with contextlib.suppress(OSError, ValidationError):
            file_hash = compute_file_hash(document_path(source_uri))
    fields = {"title": title, "authors": authors, "year": year, "venue": venue, "doi": doi, "bibtex": bibtex}
    result = _insert_paper(conn, source_uri or None, file_hash, fields)
    conn.commit()
    return result


_CORRECTABLE = ("title", "authors", "year", "venue", "doi", "bibtex")


def _check_fields(entry: str, fields: dict) -> None:
    """Refuse a value that a record cannot hold; *entry* names the paper in the message."""
    for name, value in fields.items():
        if name not in _CORRECTABLE:
            raise ValidationError(f"{entry}: no field {name!r} to correct, only {', '.join(_CORRECTABLE)}")
        if name == "title":
            valid, rule = isinstance(value, str) and value.strip(), "a string that is not blank"
        elif name == "authors":
            valid = value is None or (isinstance(value, list) and all(isinstance(author, str) for author in value))
            rule = "a list of strings, or null"
        elif name == "year":
            valid, rule = value is None or (type(value) is int and value.bit_length() < 64), "an integer, or null"
        else:
            valid, rule = value is None or isinstance(value, str), "a string, or null"
        if not valid:
            raise ValidationError(f"{entry}: {name} must be {rule}")


def _as_stored(fields: dict) -> dict:
    """*fields* redacted as :func:`register_paper` stores them, ``authors`` as a list."""
    clean = dict(zip(fields, redact_json(list(fields.values())), strict=True))
    if clean.get("authors", ...) is None:
        clean["authors"] = []
    return clean


def correct_paper(conn: sqlite3.Connection, paper_id: int, **fields: str | list[str] | int | None) -> None:
    """Replace the *fields* given of a registered paper, None clearing one but the title; commits nothing.

    They are among title, authors, year, venue, doi and bibtex. The paper keeps its id, its files and its passages.
    """
    if not fields:
        raise ValidationError(f"paper {paper_id}: no field to correct")
    _check_fields(f"paper {paper_id}", fields)
    values = _as_stored(fields)
    if "authors" in values:
        values["authors"] = json.dumps(values["authors"])
    try:
        updated = conn.execute(
            f"UPDATE papers SET {', '.join(f'{name} = ?' for name in values)} WHERE id = ?",  # noqa: S608  # names of _CORRECTABLE
            (*values.values(), paper_id),
        )
    except sqlite3.IntegrityError as e:
        raise ValidationError(f"paper {paper_id}: another paper has this doi") from e
    if updated.rowcount == 0:
        raise NotFoundError(f"paper {paper_id} is not registered")


def _differences(conn: sqlite3.Connection, correction: dict) -> str | None:
    """How the store differs from what *correction* expects of its paper: the names of the fields, never their text."""
    row = conn.execute(
        "SELECT p.*, f.content_hash AS sha256 FROM papers p"
        " LEFT JOIN paper_paths f ON f.paper_id = p.id AND f.is_primary = TRUE WHERE p.id = ?",
        (correction["id"],),
    ).fetchone()
    if row is None:
        return "not registered"
    expected = _as_stored(correction["before"])
    now = _as_stored({name: json.loads(row[name] or "[]") if name == "authors" else row[name] for name in expected})
    differ = [name for name in expected if now[name] != expected[name]]
    if row["sha256"] != correction["sha256"]:
        differ.append("sha256")
    return ", ".join(differ) or None


def correct_papers(conn: sqlite3.Connection, corrections: list[dict]) -> int:
    """Correct the records of a list of papers in one transaction, or none of them (#758); returns how many.

    Each correction holds the paper's ``id``, the ``sha256`` recorded for its primary file (None when there is none),
    and in ``before`` and ``after`` the same fields of :func:`correct_paper`: what the record holds now, and what it
    must hold. Other keys are ignored. The list with the two exchanged goes back.

    Raises ``ValidationError``, naming papers by id, when an entry is malformed, a paper is named twice, a record or a
    hash is not what the list expects, or a DOI belongs to another paper.
    """
    seen: set[int] = set()
    for number, correction in enumerate(corrections, 1):
        try:
            paper_id, _sha256, before, after = (correction[key] for key in ("id", "sha256", "before", "after"))
        except (KeyError, TypeError) as e:
            raise ValidationError(f"entry {number} needs id, sha256, before and after") from e
        if type(paper_id) is not int or paper_id.bit_length() > 63:
            raise ValidationError(f"entry {number}: id must be a paper's integer id")
        if paper_id in seen:
            raise ValidationError(f"paper {paper_id} is in the list twice")
        seen.add(paper_id)
        if not (isinstance(before, dict) and isinstance(after, dict) and after and before.keys() == after.keys()):
            raise ValidationError(f"paper {paper_id}: before and after must name the same fields, one at least")
        for fields in (before, after):  # before too: what replaces a value must be able to give it back
            _check_fields(f"paper {paper_id}", fields)

    conn.execute("BEGIN IMMEDIATE")
    try:
        stale = [f"{c['id']} ({differ})" for c in corrections if (differ := _differences(conn, c))]
        if stale:
            raise ValidationError(f"nothing was corrected, these papers are not what the list says: {'; '.join(stale)}")
        for correction in corrections:
            correct_paper(conn, correction["id"], **correction["after"])
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return len(corrections)


def register_papers(conn: sqlite3.Connection, records: list[dict]) -> int:
    """Register a list of papers in one transaction, or none of them (#815); returns how many.

    Each record holds its ``file``, a path or the name a result cites, already ingested; the ``sha256`` of the file's
    bytes; the ``title``; and any other field of :func:`correct_paper`. Other keys are ignored.

    Raises ``ValidationError``, naming entries by number or by file, when a record is malformed, a file is not there,
    has other bytes, was not ingested or is a paper's already, or a file or a DOI is not the record's alone.
    """
    papers: dict[str, tuple[int, str, dict]] = {}  # by the document's name: entry, file as listed, fields
    faults = []
    for number, record in enumerate(records, 1):
        try:
            name, file, fields = _listed_paper(conn, f"entry {number}", record)
        except ValidationError as e:
            faults.append(str(e))
            continue
        if name in papers:
            faults.append(f"entry {number}: {file} is the file of entry {papers[name][0]}")
        else:
            papers[name] = (number, file, fields)
    if faults:
        # once each: a corpus folder that is not declared is the same fault for every entry
        raise ValidationError(f"nothing was registered: {'; '.join(dict.fromkeys(faults))}")

    files = {name: file for name, (_, file, _) in papers.items()}
    hashes: dict[str, str | None] = dict.fromkeys(files)
    for name in files:
        with contextlib.suppress(OSError):
            hashes[name] = compute_file_hash(document_path(name))
    listed = dict(zip(files, (record["sha256"] for record in records), strict=True))
    _refuse(
        {
            "without the sha256 of the list": [files[n] for n in files if hashes[n] not in (None, listed[n])],
            "not there": [files[n] for n in files if hashes[n] is None],
        }
    )

    conn.execute("BEGIN IMMEDIATE")
    try:

        def found(query: str, value: str | None) -> bool:
            return conn.execute(query, (value,)).fetchone() is not None

        dois = {name: _as_stored(fields).get("doi") for name, (_, _, fields) in papers.items()}
        given = [doi for doi in dois.values() if doi is not None]
        _refuse(
            {
                "with no text in the store, run knowledge-base-ingest ingest on them first": [
                    files[n] for n in files if not found("SELECT 1 FROM passages WHERE source_uri = ?", n)
                ],
                "of a registered paper already": [
                    files[n] for n in files if found("SELECT 1 FROM paper_paths WHERE path = ?", n)
                ],
                "with the doi of another paper, in the store or in the list": [
                    files[n]
                    for n, doi in dois.items()
                    if given.count(doi) > 1 or found("SELECT 1 FROM papers WHERE doi = ?", doi)
                ],
            }
        )
        for name, (_, _, fields) in papers.items():
            _insert_paper(conn, name, hashes[name], fields)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return len(papers)


def _listed_paper(conn: sqlite3.Connection, entry: str, record: dict) -> tuple[str, str, dict]:
    """The document's name, the file and the fields that *record* gives; *entry* names it in a refusal."""
    try:
        file, _sha256, _title = (record[key] for key in ("file", "sha256", "title"))
    except (KeyError, TypeError) as e:
        raise ValidationError(f"{entry} needs file, sha256 and title") from e
    if not isinstance(file, str) or not file:
        raise ValidationError(f"{entry}: file must be a path or a name that a result cites")
    fields = {name: record[name] for name in _CORRECTABLE if name in record}
    _check_fields(entry, fields)
    return document_name(conn, file), file, fields


def _refuse(faulty: dict[str, list[str]]) -> None:
    """Refuse a list when any of the groups of files in *faulty*, each under what is wrong with it, holds one."""
    if any(faulty.values()):
        groups = (f"files {what}: {'; '.join(files)}" for what, files in faulty.items() if files)
        raise ValidationError(f"nothing was registered, {'; '.join(groups)}")


def get_paper(
    conn: sqlite3.Connection,
    paper_id: int | None = None,
    title_pattern: str | None = None,
    doi: str | None = None,
) -> list[dict]:
    """Retrieve papers by ID, title substring, or DOI."""
    if paper_id is not None:
        rows = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchall()
    elif doi is not None:
        rows = conn.execute("SELECT * FROM papers WHERE doi = ?", (doi,)).fetchall()
    elif title_pattern is not None:
        rows = conn.execute(
            "SELECT * FROM papers WHERE title LIKE ? ESCAPE '\\'",
            (f"%{escape_like(title_pattern)}%",),
        ).fetchall()
    else:
        return []

    results = []
    for row in rows:
        paper = {
            "id": row["id"],
            "title": row["title"],
            "authors": json.loads(row["authors"]),
            "year": row["year"],
            "venue": row["venue"],
            "doi": row["doi"],
            "bibtex": row["bibtex"],
            "abstract_chunk_id": row["abstract_chunk_id"],
            "added_at": row["added_at"],
        }

        # Fetch related chunks via paper_paths (with legacy fallback)
        paper["chunks"] = get_paper_chunks(conn, row["id"], include_figures=True)

        # Fetch relationships
        rels = conn.execute(
            "SELECT r.*, p.title as related_title"
            " FROM relationships r"
            " JOIN papers p ON ("
            "   CASE WHEN r.source_paper_id = ? THEN r.target_paper_id"
            "        ELSE r.source_paper_id END"
            " ) = p.id"
            " WHERE r.source_paper_id = ? OR r.target_paper_id = ?",
            (row["id"], row["id"], row["id"]),
        ).fetchall()
        paper["relationships"] = [
            {
                "id": r["id"],
                "source_paper_id": r["source_paper_id"],
                "target_paper_id": r["target_paper_id"],
                "relation_type": r["relation_type"],
                "confidence": r["confidence"],
                "direction": "outgoing" if r["source_paper_id"] == row["id"] else "incoming",
                "related_title": r["related_title"],
            }
            for r in rels
        ]

        results.append(paper)
    return results


def add_relationship(
    conn: sqlite3.Connection,
    source_paper_id: int,
    target_paper_id: int,
    relation_type: str,
    confidence: float = 1.0,
    evidence_chunk_id: int | None = None,
) -> dict:
    """Add a typed relationship between two papers. Upserts on conflict."""
    valid_types = set(RELATIONSHIP_TYPES)
    if relation_type not in valid_types:
        raise ValidationError(f"Invalid relation_type. Must be one of: {valid_types}")

    if not 0.0 <= confidence <= 1.0:
        raise ValidationError("confidence must be between 0.0 and 1.0")

    conn.execute(
        "INSERT INTO relationships"
        " (source_paper_id, target_paper_id, relation_type, confidence, evidence_chunk_id)"
        " VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT(source_paper_id, target_paper_id, relation_type)"
        " DO UPDATE SET confidence = excluded.confidence,"
        " evidence_chunk_id = excluded.evidence_chunk_id",
        (
            source_paper_id,
            target_paper_id,
            relation_type,
            confidence,
            evidence_chunk_id,
        ),
    )
    conn.commit()
    return {
        "source_paper_id": source_paper_id,
        "target_paper_id": target_paper_id,
        "relation_type": relation_type,
        "confidence": confidence,
    }


def get_relationships(
    conn: sqlite3.Connection,
    paper_id: int,
    relation_type: str | None = None,
    direction: str = "both",
) -> list[dict]:
    """Get relationships for a paper. direction: 'outgoing', 'incoming', or 'both'."""
    if direction not in ("outgoing", "incoming", "both"):
        return []

    conditions = []
    params: list = []

    if direction in ("outgoing", "both"):
        conditions.append("r.source_paper_id = ?")
        params.append(paper_id)
    if direction in ("incoming", "both"):
        conditions.append("r.target_paper_id = ?")
        params.append(paper_id)

    where = " OR ".join(conditions)
    if relation_type:
        where = f"({where}) AND r.relation_type = ?"
        params.append(relation_type)

    rows = conn.execute(
        f"SELECT r.*, sp.title as source_title, tp.title as target_title"  # noqa: S608  # trusted internal identifier, not user input
        " FROM relationships r"
        " JOIN papers sp ON r.source_paper_id = sp.id"
        " JOIN papers tp ON r.target_paper_id = tp.id"
        f" WHERE {where}",
        params,
    ).fetchall()

    results = []
    for r in rows:
        entry = {
            "id": r["id"],
            "source_paper_id": r["source_paper_id"],
            "source_title": r["source_title"],
            "target_paper_id": r["target_paper_id"],
            "target_title": r["target_title"],
            "relation_type": r["relation_type"],
            "confidence": r["confidence"],
            "evidence_chunk_id": r["evidence_chunk_id"],
        }
        if r["evidence_chunk_id"]:
            chunk = conn.execute("SELECT content FROM chunks WHERE id = ?", (r["evidence_chunk_id"],)).fetchone()
            entry["evidence_content"] = chunk["content"] if chunk else None
        results.append(entry)
    return results


# Re-export bibtex symbols for backward compatibility
from .bibtex import (  # noqa: E402, F401
    _bibtex_key,
    export_bibtex,
    sync_bibtex,
)


def _extract_author_year_citations(text: str) -> list[tuple[str, int]]:
    """Extract (surname, year) pairs from parenthetical and narrative citations.

    Handles:
      - (Vaswani et al., 2017)
      - (Vaswani, 2017)
      - (Vaswani & Shazeer, 2017)
      - Vaswani et al. (2017)
      - Vaswani (2017)
    """
    patterns = [
        # Parenthetical: (Surname et al., YYYY) or (Surname, YYYY) or (Surname & Other, YYYY)
        r"\(([A-Z][a-zA-Z'\-]+)(?:\s+(?:et\s+al\.|&\s+[A-Z][a-zA-Z'\-]+))?,\s*((?:19|20)\d{2})\)",
        # Narrative: Surname et al. (YYYY) or Surname (YYYY)
        r"([A-Z][a-zA-Z'\-]+)(?:\s+et\s+al\.)?\s+\(((?:19|20)\d{2})\)",
    ]
    results = []
    for pat in patterns:
        for m in re.finditer(pat, text):
            results.append((m.group(1).lower(), int(m.group(2))))
    return results


def _surname_from_author(author: str) -> str:
    """Extract lowercase surname from 'Last, First' or 'First Last' format."""
    if "," in author:
        return author.split(",")[0].strip().lower()
    parts = author.split()
    return parts[-1].lower() if parts else ""


def suggest_relationships(
    conn: sqlite3.Connection,
    paper_id: int,
) -> dict:
    """Suggest citation relationships by matching DOIs, titles, and author+year.

    Returns dict with 'suggestions' (list of candidate relationships) and
    'unmatched' (list of DOIs found in text that don't match any registered paper).
    """
    empty = {"suggestions": [], "unmatched": []}
    paper = conn.execute("SELECT * FROM papers WHERE id = ?", (paper_id,)).fetchone()
    if not paper:
        return empty

    # Get all chunks for this paper via paper_paths (with legacy fallback)
    source_uri = get_paper_source_uri(conn, paper_id)
    chunks = []
    if source_uri:
        chunks = conn.execute(
            "SELECT content FROM passages WHERE source_uri = ?",
            (source_uri,),
        ).fetchall()

    if not chunks:
        return empty

    full_text = " ".join(c["content"] for c in chunks)
    suggestions = []
    suggested_ids: set[int] = set()
    unmatched = []

    # Prefetch existing cites to avoid N+1 queries
    existing_cites = {
        row["target_paper_id"]
        for row in conn.execute(
            "SELECT target_paper_id FROM relationships WHERE source_paper_id = ? AND relation_type = 'cites'",
            (paper_id,),
        ).fetchall()
    }

    # Strategy 1: DOI matching (highest precision)
    doi_pattern = r"10\.\d{4,}/[^\s,;}\])\"']+"
    found_dois = set(re.findall(doi_pattern, full_text))
    for doi in found_dois:
        if doi == paper["doi"]:
            continue
        match = conn.execute("SELECT id, title FROM papers WHERE doi = ?", (doi,)).fetchone()
        if match:
            if match["id"] not in existing_cites:
                suggestions.append(
                    {
                        "target_paper_id": match["id"],
                        "target_title": match["title"],
                        "relation_type": "cites",
                        "confidence": 0.9,
                        "match_method": "doi",
                        "matched_doi": doi,
                    }
                )
                suggested_ids.add(match["id"])
        else:
            unmatched.append({"doi": doi})

    # Strategy 2: Title word-ratio matching (skip stopwords and short words)
    other_papers = conn.execute("SELECT id, title, authors, year FROM papers WHERE id != ?", (paper_id,)).fetchall()
    text_words = set(re.findall(r"\b\w+\b", full_text.lower()))
    for other in other_papers:
        if other["id"] in suggested_ids or other["id"] in existing_cites:
            continue
        title_words = other["title"].split()
        if len(title_words) < 3:
            continue
        # Only count meaningful words (skip stopwords and very short words)
        meaningful = [w for w in title_words if w.lower() not in _STOPWORDS and len(w) > 2]
        if len(meaningful) < 2:
            continue
        matched_words = sum(1 for w in meaningful if w.lower() in text_words)
        match_ratio = matched_words / len(meaningful)

        if match_ratio >= 0.6:
            # Scale confidence: 0.6 ratio → 0.3, 1.0 ratio → 0.6
            confidence = round(0.3 + (match_ratio - 0.6) * 0.75, 2)
            suggestions.append(
                {
                    "target_paper_id": other["id"],
                    "target_title": other["title"],
                    "relation_type": "cites",
                    "confidence": confidence,
                    "match_method": "title_words",
                }
            )
            suggested_ids.add(other["id"])

    # Strategy 3: Author surname + year heuristic
    author_year_refs = _extract_author_year_citations(full_text)
    # Group papers by year for O(citations) instead of O(citations × papers)
    papers_by_year: dict[int, list] = {}
    for other in other_papers:
        if other["year"] is not None:
            papers_by_year.setdefault(other["year"], []).append(other)

    for surname, year in author_year_refs:
        for other in papers_by_year.get(year, []):
            if other["id"] in suggested_ids or other["id"] in existing_cites:
                continue
            authors = json.loads(other["authors"]) if other["authors"] else []
            if not authors:
                continue
            if any(_surname_from_author(a) == surname for a in authors):
                suggestions.append(
                    {
                        "target_paper_id": other["id"],
                        "target_title": other["title"],
                        "relation_type": "cites",
                        "confidence": 0.4,
                        "match_method": "author_year",
                        "matched_author": surname,
                        "matched_year": year,
                    }
                )
                suggested_ids.add(other["id"])

    return {"suggestions": suggestions, "unmatched": unmatched}
