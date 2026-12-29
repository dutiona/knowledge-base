"""Papers route: paper metadata, relationships, conclusions, bibtex."""

from __future__ import annotations

import json
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from .._conn import _get_conn
from . import tool
from ..bibtex import export_bibtex, sync_bibtex
from ..conclusions import (
    get_conclusion_chain,
    get_conclusions,
    record_conclusion,
    supersede_conclusion,
)
from ..exceptions import NotFoundError
from ..jobs import LINKS_JOB, submit_job
from ..links import links_of
from ..papers import (
    add_relationship,
    get_paper,
    get_paper_paths,
    get_relationships,
    register_paper,
    relocate_paper,
    suggest_relationships,
)

mcp = FastMCP("papers-routes")

_ALLOWED_BIB_EXTENSIONS = {".bib", ".bibtex"}


def _validate_bib_path(output_path: str) -> Path:
    """Validate that output_path is a safe .bib file location.

    Raises ValueError if the path has an unsafe extension or resolves
    outside the user's home directory or current working directory.
    """
    p = Path(output_path).expanduser().resolve()
    if p.suffix.lower() not in _ALLOWED_BIB_EXTENSIONS:
        raise ValueError(f"output_path must have a .bib or .bibtex extension, got: {p.suffix!r}")
    home = Path.home().resolve()
    cwd = Path.cwd().resolve()
    if not (p.is_relative_to(home) or p.is_relative_to(cwd)):
        raise ValueError(f"output_path must be under home ({home}) or cwd ({cwd}), got: {p}")
    return p


@tool(mcp)
def register_paper_tool(
    title: str,
    authors: list[str] | None = None,
    year: int | None = None,
    venue: str | None = None,
    doi: str | None = None,
    bibtex: str | None = None,
    source_uri: str | None = None,
    skip_links: bool = False,
) -> str:
    """Register a research paper. Optionally link to already-ingested chunks via source_uri.

    Args:
        title: Paper title.
        authors: List of author names.
        year: Publication year.
        venue: Conference or journal name.
        doi: Digital Object Identifier.
        bibtex: Raw BibTeX entry, stored for export; like the other fields, a secret in it is stored redacted.
        source_uri: An already-ingested file, by its path or by the source_uri results cite, to link its chunks.
        skip_links: If True, do not queue the job that links papers (useful for bulk imports).
    """
    conn = _get_conn()
    result = register_paper(conn, title, authors, year, venue, doi, bibtex, source_uri)
    paper_id = result.get("paper_id")
    if paper_id and source_uri and not skip_links:
        submit_job(conn, paper_id, LINKS_JOB, {"paper_id": paper_id})
    return json.dumps(result)


@tool(mcp)
def get_paper_tool(
    paper_id: int | None = None,
    title_pattern: str | None = None,
    doi: str | None = None,
) -> str:
    """Retrieve paper metadata, related chunks, and relationships.

    Args:
        paper_id: Lookup by paper ID.
        title_pattern: Lookup by title substring match.
        doi: Lookup by DOI.
    """
    conn = _get_conn()
    return json.dumps(get_paper(conn, paper_id, title_pattern, doi))


@tool(mcp)
def add_relationship_tool(
    source_paper_id: int,
    target_paper_id: int,
    relation_type: str,
    confidence: float = 1.0,
    evidence_chunk_id: int | None = None,
) -> str:
    """Add a typed relationship between two papers. Upserts on conflict.

    Args:
        source_paper_id: ID of the source paper.
        target_paper_id: ID of the target paper.
        relation_type: One of: extends, contradicts, replicates, cites, compares, applies, implements.
        confidence: Confidence score 0.0-1.0 (default 1.0).
        evidence_chunk_id: Optional chunk ID containing evidence for this relationship.
    """
    conn = _get_conn()
    return json.dumps(
        add_relationship(
            conn,
            source_paper_id,
            target_paper_id,
            relation_type,
            confidence,
            evidence_chunk_id,
        )
    )


@tool(mcp)
def get_relationships_tool(
    paper_id: int,
    relation_type: str | None = None,
    direction: str = "both",
) -> str:
    """Get relationships for a paper.

    Args:
        paper_id: Paper ID to query relationships for.
        relation_type: Filter by type (extends, contradicts, replicates, cites, compares, applies, implements).
        direction: 'outgoing', 'incoming', or 'both' (default).
    """
    conn = _get_conn()
    return json.dumps(get_relationships(conn, paper_id, relation_type, direction))


@tool(mcp)
def record_conclusion_tool(
    claim: str,
    confidence: float = 1.0,
    source_chunk_ids: list[int] | None = None,
    session_context: str | None = None,
) -> str:
    """Record an analytical conclusion with evidence links to source chunks.

    Args:
        claim: The conclusion claim text.
        confidence: Confidence score 0.0-1.0.
        source_chunk_ids: List of chunk IDs serving as evidence.
        session_context: Context about why this conclusion was drawn.
    """
    conn = _get_conn()
    return json.dumps(record_conclusion(conn, claim, confidence, source_chunk_ids, session_context))


@tool(mcp)
def get_conclusions_tool(
    keyword: str | None = None,
    min_confidence: float = 0.0,
    include_superseded: bool = False,
) -> str:
    """Search conclusions by keyword and confidence threshold.

    Args:
        keyword: Search term for claim text.
        min_confidence: Minimum confidence threshold (default 0.0).
        include_superseded: Include conclusions that are superseded or withdrawn (evidence deleted) (default false).
    """
    conn = _get_conn()
    return json.dumps(get_conclusions(conn, keyword, min_confidence, include_superseded))


@tool(mcp)
def supersede_conclusion_tool(
    old_conclusion_id: int,
    new_claim: str,
    confidence: float = 1.0,
    source_chunk_ids: list[int] | None = None,
    session_context: str | None = None,
) -> str:
    """Supersede an old conclusion with a new one, maintaining the chain.

    Args:
        old_conclusion_id: ID of the conclusion to supersede.
        new_claim: The updated conclusion claim.
        confidence: Confidence score for the new conclusion.
        source_chunk_ids: Updated evidence chunk IDs.
        session_context: Context for why the conclusion changed.
    """
    conn = _get_conn()
    return json.dumps(
        supersede_conclusion(
            conn,
            old_conclusion_id,
            new_claim,
            confidence,
            source_chunk_ids,
            session_context,
        )
    )


@tool(mcp)
def get_conclusion_chain_tool(conclusion_id: int) -> str:
    """Follow the supersession chain for a conclusion (oldest to newest).

    Args:
        conclusion_id: Any conclusion ID in the chain.
    """
    conn = _get_conn()
    return json.dumps(get_conclusion_chain(conn, conclusion_id))


@tool(mcp)
def export_bibtex_tool(
    paper_ids: list[int] | None = None,
    title_pattern: str | None = None,
    output_path: str | None = None,
) -> str:
    """Export papers as BibTeX for Typst citation workflow.

    Args:
        paper_ids: Export specific papers by ID.
        title_pattern: Export papers matching title substring.
        output_path: Optional file path to write .bib file (returns content if omitted).
    """
    conn = _get_conn()
    bibtex_str = export_bibtex(conn, paper_ids, title_pattern)
    if output_path:
        try:
            p = _validate_bib_path(output_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(bibtex_str, encoding="utf-8")
            return json.dumps({"written_to": str(p), "entries": bibtex_str.count("@")})
        except (OSError, ValueError) as e:
            raise ToolError(str(e)) from e
    return json.dumps({"bibtex": bibtex_str, "entries": bibtex_str.count("@")})


@tool(mcp)
def sync_bibtex_tool(
    output_path: str,
    paper_ids: list[int] | None = None,
    title_pattern: str | None = None,
) -> str:
    """Append only new papers to an existing .bib file, skipping duplicates.

    Args:
        output_path: Path to the .bib file (created if it doesn't exist).
        paper_ids: Sync specific papers by ID.
        title_pattern: Sync papers matching title substring.
    """
    try:
        p = _validate_bib_path(output_path)
    except ValueError as e:
        raise ToolError(str(e)) from e
    conn = _get_conn()
    try:
        result = sync_bibtex(conn, str(p), paper_ids, title_pattern)
        return json.dumps(result)
    except OSError as e:
        raise ToolError(f"Failed to sync {p}: {e}") from e


@tool(mcp)
def suggest_relationships_tool(paper_id: int) -> str:
    """Suggest citation relationships by matching DOIs, title words, and author+year.

    Returns suggestions (candidate relationships with confidence scores) and
    unmatched DOIs found in text that don't match any registered paper.

    Args:
        paper_id: Paper ID to analyze for citation references.
    """
    conn = _get_conn()
    return json.dumps(suggest_relationships(conn, paper_id))


@tool(mcp)
def related_papers(document: str) -> str:
    """List the stored papers linked to one paper: those it cites, those that cite it, and those close in meaning.

    Only registered papers have links. The closest papers, 5 of its folder and 3 of other folders, are close in meaning
    by their whole text; that tells nothing else about how two papers relate. Citations, newest first, are found in the
    text or added by hand, and some are missed. A list holds at most 20 papers; ``not_shown`` counts the others, which
    this tool cannot list. A paper whose ``document`` is null is stored without a file: its links cannot be asked for.

    Args:
        document: The paper's document name as given: a search result's ``source_uri``, or a listed paper's
            ``document``.
    """
    return json.dumps(links_of(_get_conn(), document))


@tool(mcp)
def scan_relationships(paper_id: int | None = None) -> str:
    """Make the links between stored papers again: who cites whom, and each paper's closest papers.

    Queues one background job, which covers all papers whatever paper is given. It replaces every
    'similar' link and deletes no other. An ingest of a paper's file queues it too.

    Args:
        paper_id: The paper to file the job under; default the first one.
    """
    conn = _get_conn()
    if paper_id is None:
        row = conn.execute("SELECT id FROM papers ORDER BY id LIMIT 1").fetchone()
        missing = "no paper is registered, so there is nothing to link"
    else:
        row = conn.execute("SELECT id FROM papers WHERE id = ?", (paper_id,)).fetchone()
        missing = f"paper {paper_id} is not registered"
    if row is None:
        raise NotFoundError(missing)
    return json.dumps({"job_id": submit_job(conn, row["id"], LINKS_JOB, {"paper_id": row["id"]})})


@tool(mcp)
def relocate_paper_tool(paper_id: int, new_path: str) -> str:
    """Update a paper's filesystem path after moving/renaming the file.

    Updates all internal references so lookups continue to work.

    Args:
        paper_id: The paper to update.
        new_path: The new absolute path to the file, inside the corpus folder if one is declared.
    """
    conn = _get_conn()
    return json.dumps(relocate_paper(conn, paper_id, new_path))


@tool(mcp)
def get_paper_paths_tool(paper_id: int) -> str:
    """List all registered filesystem paths for a paper.

    Args:
        paper_id: The paper to look up.
    """
    conn = _get_conn()
    return json.dumps(get_paper_paths(conn, paper_id))
