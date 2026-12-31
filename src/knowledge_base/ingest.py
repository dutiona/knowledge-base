"""Ingest pipeline for PDF, markdown, and code files."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sqlite3
import tempfile
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from functools import partial
from datetime import UTC, datetime
from importlib.metadata import PackageNotFoundError, version
from itertools import groupby
from pathlib import Path
from typing import NamedTuple

from .chunking import (
    CHUNK_OVERLAP,
    CHUNK_SIZE,
    IMAGE_REF_RE,
    chunk_by_section as _chunk_by_section,
    chunk_markdown as _chunk_markdown,
    chunk_python_ast as _chunk_python_ast,
    chunk_text as _chunk_text,
)
from .db import (
    _batched_execute,
    _batched_select,
    bump_chunk_count,
    get_vec_table_name,
    insert_chunk_vec,
    release_chunks,
    require_active_space,
)
from .migrate import _main_db_path
from .redact import redact_json, scrub
from .documents import document_name, document_path, naming_folder, other_spellings
from .embed_swap import declared_provider_config, record_truncation, space_embedder
from .embeddings import Cuts, split_inputs
from .exceptions import (
    KnowledgeBaseError,
    NotFoundError,
    NotTextError,
    OutsideCorpusError,
    PageTextError,
    PdfParseError,
    ValidationError,
)
from .page_text import PAGE_FILE_SUFFIX, Chosen, choose, page_file_of, read_page_file
from .pdf_parser import parse_pdf
from .utils import content_hash as _content_hash
from .utils import without_userinfo

logger = logging.getLogger(__name__)


__all__ = [
    "CHUNK_OVERLAP",
    "CHUNK_SIZE",
    "damaged_documents",
    "ingest_directory",
    "ingest_file",
    "ingest_text",
    "kb_data_dir",
    "pdf_image_dir",
    "reingest_file",
    "remove_document",
]


def kb_data_dir(conn: sqlite3.Connection | None = None) -> Path:
    """Base directory for on-disk artifacts (figures, rendered pages).

    Resolution order (#391):

    1. ``KNOWLEDGE_BASE_DATA_DIR`` environment variable (stripped and
       ``expanduser``-ed, mirroring ``resolve_db_path``'s handling of
       ``KNOWLEDGE_BASE_DB``);
    2. the directory of *conn*'s main database file — artifacts live beside
       the DB they belong to (same convention as ``migrate.py`` backups), so
       tests on tmp-path DBs and relocated production DBs are isolated
       structurally, not by remembering a knob;
    3. the default home data dir (conn-less callers, in-memory DBs).

    Resolved at call time, not import time, so a monkeypatched environment
    takes effect immediately.
    """
    env = os.environ.get("KNOWLEDGE_BASE_DATA_DIR")
    if env and env.strip():
        return Path(env).expanduser()
    if conn is not None:
        db_file = _main_db_path(conn)
        if db_file is not None:
            return db_file.parent
    return Path.home() / ".local" / "share" / "knowledge-base"


def _detect_source_type(path: Path) -> str:
    """Detect source_type from file extension."""
    ext = path.suffix.lower()
    if ext == ".pdf":
        return "pdf"
    if ext in (".md", ".txt", ".typ", ".rst"):
        return "markdown"
    if ext in (
        ".py",
        ".rs",
        ".cpp",
        ".c",
        ".h",
        ".hpp",
        ".toml",
        ".yaml",
        ".yml",
        ".json",
    ):
        return "code"
    return "markdown"


#: What a file's text can be stored as. A figure is what extraction finds in it, and has no history.
_FILE_SOURCE_TYPES = ("code", "markdown", "note", "pdf", "web")


def _file_source_type(path: Path, given: str | None) -> str:
    if given is None:
        return _detect_source_type(path)
    if given not in _FILE_SOURCE_TYPES:
        raise ValidationError(f"source_type must be one of {', '.join(_FILE_SOURCE_TYPES)}, got {given!r}")
    return given


def _embed_with_config(conn: sqlite3.Connection, texts: list[str]) -> tuple[list[list[float] | None], Cuts]:
    """Embed document *texts* into the active space, after its identity check (ADR-0015 §3, #573).

    Returns the vectors, None for a text whose embedding had zero norm, and the texts the embedder cut to fit its
    input limit, by position, for the store to record with their vectors (#648).
    """
    return space_embedder(conn, require_active_space(conn))(texts)


def _bounded_chunks(conn: sqlite3.Connection, texts: list[str], resplit: bool = False) -> list[list[tuple[int, str]]]:
    """Each chunk as the pieces that fit the active space's ``max_input_tokens`` (#604), as from ``split_to_limit``.

    A chunk already stored whole is kept whole without being counted, so dedup skips it and an unchanged
    re-ingest sends the embedder nothing. With *resplit*, one a space stores cut (#620) is counted again.
    """
    cfg = declared_provider_config(conn, require_active_space(conn))
    if cfg.max_input_tokens is None:
        return [[(0, text)] for text in texts]
    known_whole = "SELECT 1 FROM chunks WHERE content_hash = ?"
    if resplit:
        known_whole += " AND id NOT IN (SELECT chunk_id FROM embed_truncations)"
    stored = [conn.execute(known_whole, (_content_hash(text),)).fetchone() is not None for text in texts]
    split = iter(split_inputs([text for text, known in zip(texts, stored, strict=True) if not known], cfg))
    return [[(0, text)] if known else next(split) for text, known in zip(texts, stored, strict=True)]


_WHOLE_URL = re.compile(r"(?i)https?://\S+")


def _metadata_leaf(value: str) -> str:
    """A whole URL is a stored reference and keeps all but its userinfo (owner ruling); other text is scrubbed."""
    return without_userinfo(value) if _WHOLE_URL.fullmatch(value) else scrub(value)


def redact_metadata(metadata: str) -> str:
    """A chunk's metadata JSON with every string and object key redacted, or ``metadata`` when nothing changes."""
    value = json.loads(metadata)
    clean = redact_json(value, _metadata_leaf)
    return metadata if clean == value else json.dumps(clean)


def _now() -> str:
    """The time of an ingest, as SQLite's ``datetime('now')`` writes it; one per ingest."""
    return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _hold(
    conn: sqlite3.Connection,
    chunk_id: int,
    *,
    source_uri: str,
    source_type: str,
    chunk_index: int,
    chunk_strategy: str = "mechanical",
    metadata: str = "{}",
    ingested_at: str,
    revision: int | None = None,
) -> None:
    """Record that a document holds a stored chunk, and where; commits nothing.

    A *revision* holds a chunk once, as its latest ingest found it, but a figure never replaces the document's own text,
    and text keeps the time its revision was published.
    Without one it is the document's head, read once the first statement holds the write lock, so no concurrent call
    can move the head in between. A chunk another call deleted meanwhile raises ``IntegrityError``.
    """
    conn.execute(
        "INSERT INTO documents (source_uri, head, observed_at) VALUES (?, 1, ?) ON CONFLICT DO NOTHING",
        (source_uri, ingested_at),
    )
    conn.execute(
        "INSERT INTO chunk_occurrences"
        " (chunk_id, source_uri, revision, source_type, chunk_index, chunk_strategy, metadata, ingested_at)"
        " VALUES (?, ?, coalesce(?, (SELECT head FROM documents WHERE source_uri = ?)), ?, ?, ?, ?, ?)"
        " ON CONFLICT(source_uri, revision, chunk_id) DO UPDATE SET source_type = excluded.source_type,"
        " chunk_index = excluded.chunk_index, chunk_strategy = excluded.chunk_strategy, metadata = excluded.metadata,"
        " ingested_at ="
        " iif(chunk_occurrences.source_type = 'figure', excluded.ingested_at, chunk_occurrences.ingested_at)"
        " WHERE excluded.source_type <> 'figure' OR chunk_occurrences.source_type = 'figure'",
        # The metadata is neither hashed nor embedded, so this is its one complete point to redact.
        (
            chunk_id,
            source_uri,
            revision,
            source_uri,
            source_type,
            chunk_index,
            chunk_strategy,
            redact_metadata(metadata),
            ingested_at,
        ),
    )


def _insert_chunk(
    conn: sqlite3.Connection,
    *,
    content_hash: str,
    content: str,
    source_type: str,
    source_uri: str,
    chunk_index: int,
    embedding: list[float] | None = None,
    chunk_strategy: str = "mechanical",
    metadata: str = "{}",
    vec_table: str | None = None,
    bump_count: bool = True,
    cut: tuple[int, int] | None = None,
    ingested_at: str | None = None,
    revision: int | None = None,
) -> int:
    """Insert a new chunk, its embedding and its first document, in *revision* (``_hold``'s).

    Returns the new chunk id. *cut* is the (tokens counted, tokens kept) of an *embedding* the embedder cut to fit,
    recorded with the vector against the space that owns *vec_table* (#648).

    *bump_count* is threaded straight through to :func:`insert_chunk_vec`: batch
    callers pass ``False`` to skip the per-row ``chunk_count`` UPDATE and instead
    bump once after the loop (#392). It defaults to ``True`` so single/incidental
    callers keep the per-row bookkeeping.
    """
    cursor = conn.execute("INSERT INTO chunks (content_hash, content) VALUES (?, ?)", (content_hash, content))
    chunk_id = cursor.lastrowid
    assert chunk_id is not None  # noqa: S101  # internal invariant: a successful INSERT into a rowid table always sets lastrowid

    _hold(
        conn,
        chunk_id,
        source_uri=source_uri,
        source_type=source_type,
        chunk_index=chunk_index,
        chunk_strategy=chunk_strategy,
        metadata=metadata,
        ingested_at=ingested_at or _now(),
        revision=revision,
    )

    if embedding is not None:
        insert_chunk_vec(conn, chunk_id, embedding, table_name=vec_table, bump_count=bump_count)
        if cut is not None:
            (space,) = conn.execute(
                "SELECT name FROM embed_spaces WHERE table_name = ?", (vec_table or get_vec_table_name(conn),)
            ).fetchone()
            record_truncation(conn, chunk_id, space, cut)

    return chunk_id


#: A figure to store: its index, its text, its metadata JSON, its vector, and the embedder's cut of the text or None.
Figure = tuple[int, str, str, list[float] | None, tuple[int, int] | None]


def replace_figures(
    conn: sqlite3.Connection, source_uri: str, old_ids: list[int], figures: list[Figure]
) -> tuple[int, int]:
    """Make *source_uri* hold *figures* in place of its figure chunks *old_ids*, in one transaction (#597).

    A figure whose text is already stored is not stored again, so one extracted again unchanged keeps its id. One the
    document holds outside *old_ids*, from another writer or another page, stays there, so replacing these figures never
    takes it away. Commits; any failure rolls back, so the old figures stay and the thread's connection carries nothing
    to the next commit.

    Returns the number of figures held and the number let go.
    """
    already = "SELECT 1 FROM passages WHERE source_uri = ? AND id = ?"
    replaced = set(old_ids)
    held: set[int] = set()
    n_vectors = 0
    vec_table = get_vec_table_name(conn)  # for every insert, and for one chunk_count bump (#392)
    ingested_at = _now()
    try:
        for chunk_index, text, metadata, vector, cut in figures:
            document = {
                "source_uri": source_uri,
                "source_type": "figure",
                "chunk_index": chunk_index,
                "metadata": metadata,
                "ingested_at": ingested_at,
            }
            text_hash = _content_hash(text)
            stored = conn.execute("SELECT id FROM chunks WHERE content_hash = ?", (text_hash,)).fetchone()
            if stored:
                chunk_id = stored["id"]
                if chunk_id in replaced or not conn.execute(already, (source_uri, chunk_id)).fetchone():
                    _hold(conn, chunk_id, **document)
                    replaced.discard(chunk_id)
                held.add(chunk_id)
                continue
            held.add(
                _insert_chunk(
                    conn,
                    content_hash=text_hash,
                    content=text,
                    embedding=vector,
                    vec_table=vec_table,
                    bump_count=False,
                    cut=cut,
                    **document,
                )
            )
            n_vectors += vector is not None
        if n_vectors:
            bump_chunk_count(conn, vec_table, n_vectors)
        gone = [chunk_id for chunk_id in old_ids if chunk_id not in held]
        _batched_execute(
            conn,
            "DELETE FROM chunk_occurrences WHERE source_uri = ? AND source_type = 'figure' AND chunk_id IN ({ph})",
            gone,
            [source_uri],
        )
        earlier_text = _batched_select(
            conn,
            "SELECT chunk_id FROM chunk_occurrences WHERE chunk_id IN ({ph}) AND source_uri = ?",
            gone,
            [source_uri],
        )
        release_chunks(conn, source_uri, list(set(gone) - {row["chunk_id"] for row in earlier_text}))
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return len(held), len(gone)


_IMAGE_REF_RE = IMAGE_REF_RE  # back-compat alias used in this module

# pdf_image_dir hashing/truncation knobs
_HASH_READ_CHUNK_BYTES = 8192  # streaming read size when hashing the source file
_FILE_HASH_HEX_LEN = 16  # chars of the sha256 hex digest kept for the dir name
_STEM_MAX_LEN = 64  # max chars of the sanitized file stem kept for the dir name

# How far into a text file a NUL marks it as binary; git reads as many.
_BINARY_PROBE_BYTES = 8000

# Separator inserted between per-page texts when joining PDF markdown pages.
_PAGE_SEPARATOR = "\n\n"


def _get_chunk_strategy(conn: sqlite3.Connection) -> str:
    """Read the active chunk strategy from config. Defaults to 'mechanical'."""
    row = conn.execute("SELECT value FROM config WHERE key = 'chunk_strategy'").fetchone()
    return row["value"] if row else "mechanical"


def pdf_image_dir(path: Path, conn: sqlite3.Connection | None = None) -> Path:
    """Content-hash keyed directory for extracted images.

    Pass *conn* where available so the directory is derived from the live
    DB's location (see :func:`kb_data_dir`) — ingest-time writers and
    vision-time readers agree as long as they use the same database.
    """
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(_HASH_READ_CHUNK_BYTES):
            h.update(chunk)
    file_hash = h.hexdigest()[:_FILE_HASH_HEX_LEN]
    sanitized = re.sub(r"[^\w\-.]", "_", path.stem)[:_STEM_MAX_LEN]
    return kb_data_dir(conn) / "figures" / f"{sanitized}_{file_hash}" / "extracted"


#: Called with what became of a PDF's page file, None without one: it raises to refuse the PDF.
_RepairCheck = Callable[[Chosen | None], None]


class _PageNotes(NamedTuple):
    """What an ingest says of a PDF's pages: what became of its page file (#776), None without one, and the pages the
    parser gave up or dropped the text of (#866), each with how many pieces of its flat text were left out (#818)."""

    chosen: Chosen | None
    unparsed: dict[int, int]

    def answer(self) -> dict:
        said: dict = {} if self.chosen is None else {"page_text": self.chosen.answer()}
        if self.unparsed:
            said["unparsed_pages"] = {str(page): {"text_left_out": n} for page, n in self.unparsed.items()}
        return said


def _extract_pdf_markdown(
    path: Path, image_dir: Path | None = None, check: _RepairCheck | None = None
) -> tuple[str, dict[int, int], _PageNotes]:
    """The redacted markdown of a PDF, its page map (the offset at which each page starts, to its number), and what is
    to be said of its pages.

    The map is empty when the parser fell back to flat text, whose pages carry no number. A page file is checked
    before the parser runs, and *check* is called before any text is returned.
    """
    page_file = read_page_file(path)
    unparsed: dict[int, int] = {}
    pages = parse_pdf(path, image_dir, unparsed)
    chosen = None
    if page_file is not None:
        pages, chosen = choose(pages, page_file, lambda text: _DAMAGED_CHARACTER.search(text) is not None, path)
    if check is not None:
        check(chosen)
    page_map: dict[int, int] = {}
    offset = 0
    texts = []
    for number, raw in pages:
        # Redact each page before its length moves the next offset, so page_map stays exact.
        page_text = scrub(raw)
        if number is not None:
            page_map[offset] = number
        texts.append(page_text)
        offset += len(page_text) + len(_PAGE_SEPARATOR)
    used = set(chosen.used) if chosen else set()  # their text is the page file's, whatever the parser did
    notes = _PageNotes(chosen, {page: n for page, n in unparsed.items() if page not in used})
    return _PAGE_SEPARATOR.join(texts), page_map, notes


@contextmanager
def _reading_images(
    conn: sqlite3.Connection, path: Path, source_type: str
) -> Iterator[tuple[Path, Callable[[], str | None]]]:
    """A folder of its own for the images of one reading of the PDF at *path*, and what puts it in the place of the
    earlier one, to be called once the text is stored (#850); it returns what to say when it cannot.

    Until then no other reading sees or loses an image, and a killed one leaves a folder that nothing reads.
    """
    kept = pdf_image_dir(path, conn)
    if source_type != "pdf":
        yield kept, lambda: None
        return
    kept.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=kept.parent, prefix=f"{kept.name}.", ignore_cleanup_errors=True) as tmp:
        read, earlier = Path(tmp) / "read", Path(tmp) / "earlier"

        def keep() -> str | None:
            try:
                if kept.exists():
                    kept.rename(earlier)
                if read.exists():
                    read.rename(kept)
            except OSError as e:  # a full disk, or another reading's images at this very moment
                if earlier.exists() and not kept.exists():
                    earlier.rename(kept)
                return (
                    f"the text was stored, but the images extracted with it were not ({e.strerror or e}): those of the "
                    "earlier reading stay, if there were any. Run this again on the same file once that is repaired."
                )
            return None

        yield read, keep


def _extract_markdown_text(path: Path) -> str:
    """Read a markdown/text file as UTF-8, replacing undecodable bytes, and redact it.

    Raises :class:`NotTextError` for a file with a NUL near its start, git's own test for a binary one (#436).
    """
    with path.open("rb") as f:
        if b"\0" in f.read(_BINARY_PROBE_BYTES):
            raise NotTextError(f"{path} is not UTF-8 text: it holds NUL bytes, as a binary file or UTF-16 text does")
    return scrub(path.read_text(encoding="utf-8", errors="replace"))


#: A chunk to store: its index in the document, its text, the text's hash and its metadata JSON.
_Item = tuple[int, str, str, str]


def _text_chunks(conn: sqlite3.Connection, clean: str, resplit: bool = False) -> list[str]:
    """Already-redacted *clean* text as it is stored: windows, each split to the input limit, each piece a fixpoint.

    A window can start mid-word, which a rule reads as a boundary, and the input-limit split cuts anywhere, so each
    window and each piece is scrubbed again (#592).
    """
    windows = [scrub(c) for c in _chunk_text(clean)]
    if not windows:
        return []
    return [scrub(piece) for pieces in _bounded_chunks(conn, windows, resplit) for _at, piece in pieces]


def _stored_repairs(conn: sqlite3.Connection, source_uri: str) -> set[int]:
    """The pages that the current passages of *source_uri* name as taken from a page file (#776)."""
    rows = conn.execute("SELECT metadata FROM passages WHERE source_uri = ? AND source_type = 'pdf'", (source_uri,))
    return {page for (metadata,) in rows for page in json.loads(metadata or "{}").get("page_text", {}).get("pages", [])}


def _keep_repairs(conn: sqlite3.Connection, source_uri: str, path: Path, chosen: Chosen | None) -> None:
    """Refuse to store *path* when a page stored from a page file would go back to the parser's text (#776)."""
    undone = sorted(_stored_repairs(conn, source_uri) - set(chosen.used if chosen else ()))
    if not undone:
        return

    def why(page: int) -> str:
        if chosen is None:
            return "no page file is read for it"  # the file is gone, or the PDF is ingested as another type
        if page in chosen.refused:
            return f"its supplied text is refused ({chosen.refused[page]})"
        return (
            "the parser's page is no longer damaged, and the page file has no formula or table for it"
            if page in chosen.unneeded
            else "the page file no longer holds it"
        )

    by_reason: dict[str, list[int]] = {}
    for page in undone:
        by_reason.setdefault(why(page), []).append(page)
    pages = "; ".join(
        f"page{'s' if len(held) > 1 else ''} {', '.join(map(str, held))}: {reason}"
        for reason, held in by_reason.items()
    )
    raise PageTextError(
        f"{path} is stored with pages read by another reader, and ingesting it now would put the parser's text back "
        f"({pages}). Nothing was stored. Put {page_file_of(path).name} back as it was; or, to go back to the parser's "
        "text, move the PDF away, remove its document, put the PDF back and ingest it: that drops every revision of "
        "the document, its figures, its links to its paper and entities, and what rests on a passage that no other "
        "document holds."
    )


def _name_pages(items: list[_Item], notes: _PageNotes) -> list[_Item]:
    """*items* with the pages each took from a page file (#776), and those the parser gave up (#818) or dropped the
    text of (#866), named in its metadata.

    A passage names such pages among those the cut lists for it, and one held more than once those of all its places:
    the document keeps one copy, and every used page must stay named for ``_keep_repairs``.
    """
    used = set(notes.chosen.used) if notes.chosen else set()
    if not used and not notes.unparsed:
        return items
    pages: dict[str, set[int]] = {}
    for _index, _text, text_hash, metadata in items:
        pages.setdefault(text_hash, set()).update(json.loads(metadata).get("pages", []))
    named = []
    for index, text, text_hash, metadata in items:
        said: dict = {}
        if notes.chosen and (repaired := pages[text_hash] & used):
            said["page_text"] = {"reader": notes.chosen.reader, "pages": sorted(repaired)}
        if given_up := pages[text_hash] & notes.unparsed.keys():
            said["unparsed_pages"] = sorted(given_up)
        if said:
            metadata = json.dumps(json.loads(metadata) | said)
        named.append((index, text, text_hash, metadata))
    return named


def _file_chunks(
    conn: sqlite3.Connection,
    path: Path,
    source_type: str,
    resplit: bool = False,
    source_uri: str | None = None,
    image_dir: Path | None = None,
) -> tuple[list[_Item], str, _PageNotes]:
    """The chunks of the file at *path*, in document order, the chunk strategy they were cut with, and what
    is to be said of a PDF's pages.

    A PDF is cut by its pages and sections and a Python file by its AST, each chunk keeping its own metadata; every
    other file is cut as ``ingest_text`` cuts text. *resplit* is ``_bounded_chunks``'s. A PDF stored under
    *source_uri* is refused when reading it now would undo a repair (``_keep_repairs``). Its images go to *image_dir*.
    """
    strategy = _get_chunk_strategy(conn)
    effective_strategy = "semantic" if source_type == "pdf" and strategy == "semantic" else "mechanical"

    if source_type == "pdf":
        check = None if source_uri is None else partial(_keep_repairs, conn, source_uri, path)
        text, page_map, notes = _extract_pdf_markdown(path, image_dir=image_dir, check=check)
    else:
        text = _extract_markdown_text(path)
        page_map: dict[int, int] = {}
        image_dir = None
        notes = _PageNotes(None, {})

    ast_chunks = None
    if source_type == "code" and path.suffix.lower() == ".py":
        ast_chunks = _chunk_python_ast(text)

    if ast_chunks:
        # A piece keeps its function's line range and is named like chunk_python_ast's own oversize split.
        ast_chunks = [
            {**ac, "text": piece, "name": f"{ac['name']}[{k}]" if len(pieces) > 1 else ac["name"]}
            for ac, pieces in zip(
                ast_chunks, _bounded_chunks(conn, [scrub(ac["text"]) for ac in ast_chunks], resplit), strict=True
            )
            for k, (_at, piece) in enumerate(pieces)
        ]
        items: list[_Item] = []
        for i, ac in enumerate(ast_chunks):
            meta = json.dumps(
                {
                    "name": ac["name"],
                    "type": ac["type"],
                    "start_line": ac["start_line"],
                    "end_line": ac["end_line"],
                }
            )
            items.append((i, ac["text"], _content_hash(ac["text"]), meta))
    elif source_type == "pdf":
        unplaced: set[int] = set()
        if effective_strategy == "semantic":
            md_chunks = _chunk_by_section(text, page_map=page_map, image_dir=image_dir if page_map else None)
        else:
            md_chunks = _chunk_markdown(
                text, page_map=page_map, image_dir=image_dir if page_map else None, unplaced=unplaced
            )
        if not md_chunks:
            return [], effective_strategy, notes
        # No passage comes from a page without text, which the cut names between two others.
        starts = sorted(page_map)
        ends = [*starts[1:], len(text)]
        empty = {page_map[start] for start, end in zip(starts, ends, strict=False) if not text[start:end].strip()}
        # The split counts, and looks up, the text that is stored (#592).
        md_chunks = [(scrub(chunk_text), [p for p in pages if p not in empty]) for chunk_text, pages in md_chunks]
        # A piece keeps its parent's pages and lists the images whose reference starts in it. They are read from
        # the whole parent, because a cut can fall inside a reference's caption.
        split: list[tuple[str, dict, list[str]]] = []
        pieces_of = _bounded_chunks(conn, [chunk_text for chunk_text, _ in md_chunks], resplit)
        for at_chunk, ((chunk_text, pages), pieces) in enumerate(zip(md_chunks, pieces_of, strict=True)):
            # A piece of a passage that the embedder's limit cuts again has no place of its own either.
            placed = at_chunk not in unplaced and len(pieces) == 1
            # The mark says that they are its own: several stored before #824 may be the whole section's (#837).
            where = {"pages": pages} | ({"own_pages": True} if placed and len(pages) > 1 else {})
            refs = [(m.start(), Path(m.group(2)).name) for m in _IMAGE_REF_RE.finditer(chunk_text)]
            ends = [start for start, _piece in pieces[1:]] + [len(chunk_text)]
            for (start, piece), end in zip(pieces, ends, strict=True):
                split.append((piece, where, [name for at, name in refs if start <= at < end]))
        try:
            extractor_tag = f"pymupdf4llm@{version('pymupdf4llm')}"
        except PackageNotFoundError:
            extractor_tag = "pymupdf4llm"
        items = []
        for i, (chunk_text, where, images) in enumerate(split):
            chunk_meta: dict = {"extractor": extractor_tag, **where}
            if images:
                chunk_meta["images"] = images
            items.append((i, chunk_text, _content_hash(chunk_text), json.dumps(chunk_meta)))
    else:
        items = [(i, c, _content_hash(c), "{}") for i, c in enumerate(_text_chunks(conn, text, resplit))]

    # A cut can start a chunk mid-word, which a rule reads as a boundary: every stored chunk is a fixpoint (#592).
    items = [(i, (clean := scrub(t)), h if clean == t else _content_hash(clean), m) for i, t, h, m in items]
    if not _letters(text for _index, text, _hash, _metadata in items):
        # Marks alone, such as the "# ." that Tesseract reads in a scan without letters, answer no search (#856).
        items = [item for item in items if _IMAGE_REF_RE.search(item[1])]
    return _name_pages(items, notes), effective_strategy, notes


class _Stored(NamedTuple):
    """What storing a document's text did."""

    added: int
    skipped: int
    held: dict[int, str]  #: the id of each chunk the text is made of to its content, in document order
    revision: int | None = None  #: the document's current revision; None when there was no text to store
    superseded: int = 0  #: how many passages of the revision before are not in this one

    def answer(self) -> dict[str, int]:
        """What an ingest reports of it."""
        counts = {"chunks_added": self.added, "chunks_skipped": self.skipped}
        if self.revision is not None:
            counts |= {"revision": self.revision, "chunks_superseded": self.superseded}
        return counts


def _insert_chunks(
    conn: sqlite3.Connection,
    items: list[_Item],
    *,
    source_uri: str,
    source_type: str,
    chunk_strategy: str,
    session_id: str | None = None,
    keep_repairs: Callable[[], None] | None = None,
) -> _Stored:
    """Make the *items* the current text of *source_uri*, each new one embedded before the first write; commits nothing.

    When the current revision holds other text passages than the *items*, one more or one less, they become the next
    revision, and the document's figures move to it. The same ones only have their position and labels refreshed and the
    document's observation time set. A document without text yet takes them in its current revision. No item, no write.
    A document that holds a passage was ingested in *session_id*, when one is given.

    A chunk repeated within the items is held once, at its first index (#553); one already stored under any document
    is skipped, not stored again: the document only holds it too.
    """
    stored: list[tuple[_Item, int]] = []
    new_items: list[_Item] = []
    skipped = 0
    seen: set[str] = set()
    for item in items:
        if item[2] in seen:
            skipped += 1
            continue
        # Recorded before the probe, so later repeats of an already-stored chunk skip here: one query per distinct hash.
        seen.add(item[2])
        existing = conn.execute("SELECT id FROM chunks WHERE content_hash = ?", (item[2],)).fetchone()
        if existing:
            stored.append((item, existing["id"]))
            skipped += 1
            continue
        new_items.append(item)
    if not items:
        if keep_repairs is not None:
            keep_repairs()
        return _Stored(0, 0, {})
    embeddings, cuts = _embed_with_config(conn, [item[1] for item in new_items]) if new_items else ([], {})

    ingested_at = _now()
    # First, because it takes the write lock: another call that published while this one embedded is then seen.
    conn.execute(
        "INSERT INTO documents (source_uri, head, observed_at) VALUES (?, 1, ?) ON CONFLICT DO NOTHING",
        (source_uri, ingested_at),
    )
    if keep_repairs is not None:
        keep_repairs()  # again, now that no other call can store a repair in between (#776)
    (head,) = conn.execute("SELECT head FROM documents WHERE source_uri = ?", (source_uri,)).fetchone()
    text_now = "SELECT id FROM passages WHERE source_uri = ? AND source_type <> 'figure'"
    before = {row["id"] for row in conn.execute(text_now, (source_uri,))}
    again = {chunk_id for _, chunk_id in stored}
    revision = head + 1 if before and (new_items or again != before) else head

    for (idx, _text, _hash, meta_json), chunk_id in stored:
        _hold(
            conn,
            chunk_id,
            source_uri=source_uri,
            source_type=source_type,
            chunk_index=idx,
            chunk_strategy=chunk_strategy,
            metadata=meta_json,
            ingested_at=ingested_at,
            revision=revision,
        )

    # One vec table for every insert and the single batched chunk_count bump, which counts the vectors inserted (#392).
    vec_table = get_vec_table_name(conn)
    n_inserted = 0
    ids = {item[2]: chunk_id for item, chunk_id in stored}
    for i, ((idx, chunk_text, chunk_hash, meta_json), emb_vec) in enumerate(zip(new_items, embeddings, strict=True)):
        ids[chunk_hash] = _insert_chunk(
            conn,
            content_hash=chunk_hash,
            content=chunk_text,
            source_type=source_type,
            source_uri=source_uri,
            chunk_index=idx,
            embedding=emb_vec,
            chunk_strategy=chunk_strategy,
            metadata=meta_json,
            vec_table=vec_table,
            bump_count=False,
            cut=cuts.get(i),
            ingested_at=ingested_at,
            revision=revision,
        )
        if emb_vec is not None:
            n_inserted += 1
    if n_inserted:
        bump_chunk_count(conn, vec_table, n_inserted)
    if session_id is not None:
        conn.execute(
            "INSERT OR IGNORE INTO document_sessions (source_uri, session_id) VALUES (?, ?)", (source_uri, session_id)
        )
    if revision != head:
        figures = "source_uri = ? AND revision = ? AND source_type = 'figure'"
        conn.execute(
            f"UPDATE OR IGNORE chunk_occurrences SET revision = ? WHERE {figures}",  # noqa: S608  # literal condition
            (revision, source_uri, head),
        )
        conn.execute(f"DELETE FROM chunk_occurrences WHERE {figures}", (source_uri, head))  # noqa: S608  # now text
    # Last: searches serve the new revision only once all of it is there.
    conn.execute(
        "UPDATE documents SET head = ?, observed_at = ? WHERE source_uri = ?", (revision, ingested_at, source_uri)
    )
    held = {ids[text_hash]: text for _index, text, text_hash, _metadata in items}
    return _Stored(len(new_items), skipped, held, revision, len(before - again))


#: The error a lost race becomes: while this document embedded, another call stored one of its passages or deleted one.
_RACE = "another call changed some of the same passages meanwhile; the document was not stored, retry"


#: The rows a re-ingest links again: their table, their name and the column naming their chunk.
_LINKS = (
    ("papers", "title", "abstract_chunk_id"),
    ("methods", "name", "chunk_id"),
    ("datasets", "name", "chunk_id"),
    ("metrics", "name", "chunk_id"),
)


#: What a wrong character table in a PDF gives: U+FFFD, or a control character that is no tab or line break.
_DAMAGED_CHARACTER = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f\ufffd]")


def _damage(texts: Iterable[str]) -> dict[str, int]:
    """How many passages *texts* holds, and how many of them hold a damaged character (#750)."""
    damaged = [_DAMAGED_CHARACTER.search(text) is not None for text in texts]
    return {"passages": len(damaged), "damaged_passages": sum(damaged)}


def _uncertain_pages(items: list[_Item]) -> dict[str, int]:
    """How many passages name pages that may not all be their own (#824): several, without the mark; {} for none.

    A text repeated within the *items* is one passage, with the metadata of its first place (``_insert_chunks``).
    """
    first: dict[str, str] = {}
    for _index, _text, text_hash, metadata in items:
        first.setdefault(text_hash, metadata)
    held = [json.loads(metadata) for metadata in first.values()]
    count = sum(len(meta.get("pages", [])) > 1 and "own_pages" not in meta for meta in held)
    return {"pages_uncertain": count} if count else {}


def _store_document(
    conn: sqlite3.Connection,
    items: list[_Item],
    *,
    source_uri: str,
    source_type: str,
    chunk_strategy: str,
    session_id: str | None = None,
    keep_repairs: Callable[[], None] | None = None,
) -> _Stored:
    """``_insert_chunks`` in one transaction: the one owner of every ingest that keeps history (#597).

    Commits once; any failure rolls back, so the thread's reused connection never carries half a document (#554).
    """
    try:
        stored = _insert_chunks(
            conn,
            items,
            source_uri=source_uri,
            source_type=source_type,
            chunk_strategy=chunk_strategy,
            session_id=session_id,
            keep_repairs=keep_repairs,
        )
        conn.commit()
    except sqlite3.IntegrityError as e:
        conn.rollback()
        raise KnowledgeBaseError(_RACE) from e
    except BaseException:
        conn.rollback()
        raise
    return stored


def _letters(texts: Iterable[str]) -> int:
    """How many letters and digits *texts* hold outside the names of images, all that some PDFs of pictures give."""
    return sum(sum(map(str.isalnum, _IMAGE_REF_RE.sub(r"\1", text))) for text in texts)


def stored_letters(conn: sqlite3.Connection, source_uri: str) -> int:
    """``_letters`` of the current revision of *source_uri*, its figures aside."""
    held = "SELECT content FROM passages WHERE source_uri = ? AND source_type <> 'figure'"
    return _letters(row["content"] for row in conn.execute(held, (source_uri,)))


def less_than_stored(conn: sqlite3.Connection, source_uri: str, text: str) -> tuple[int, int] | None:
    """The ``_letters`` of *text*, redacted, and of *source_uri*'s current text, when the first are less than half of
    the second. A passage repeats the end of the one before it, which counts once here. No embedder is asked."""
    given, held, before = _letters([scrub(text)]), 0, ""
    rows = conn.execute(
        "SELECT content FROM passages WHERE source_uri = ? AND source_type <> 'figure' ORDER BY chunk_index",
        (source_uri,),
    )
    for (content,) in rows:
        # More than the usual overlap where the cut would have split a link; over several short passages, too.
        repeats = (CHUNK_OVERLAP, *range(min(len(content), len(before)), 0, -1))
        own = content[next((n for n in repeats if before.endswith(content[:n])), 0) :]
        held, before = held + _letters([own]), (before + own)[-4 * CHUNK_SIZE :]
    return (given, held) if 2 * given < held else None


def _no_text_warning(images: bool, source_type: str, stays: bool = False) -> str:
    return (
        f"{'only its images were stored' if images else 'nothing was stored'}: no text was found in this file."
        f"{' A PDF without text is usually a scan, pictures of its pages.' if source_type == 'pdf' else ''}"
        f"{' The text stored from it earlier stays.' if stays else ''}"
        " Running this again on the same file gives the same answer."
    )


def ingest_file(
    conn: sqlite3.Connection,
    path: Path,
    source_type: str | None = None,
    session_id: str | None = None,
) -> dict:
    """Store the file at *path* as one document, in one transaction.

    *source_type* is the extension's unless given. A passage already stored is not stored again, and a file whose text
    changed becomes the document's next revision: what it no longer has is kept as history, which
    :func:`reingest_file` drops. When every passage was skipped, ``duplicate_of_paper_id`` names
    the other paper registered with the same bytes, if there is one. A file without text never takes the place of
    stored text, and its ``warning`` says so.

    Returns ``file``, the document's name (``documents.document_name``, which may refuse the file), ``chunks_added`` and
    ``chunks_skipped``, with ``revision`` and ``chunks_superseded`` when it holds text, and for a PDF ``passages`` and
    ``damaged_passages``: the file's distinct text passages, and those of them that hold a damaged character, with
    ``pages_uncertain`` when some passages name the pages of a longer text (#824). A PDF with a page file beside it also
    returns ``page_text``: the reader, the pages ``used``, those ``refused`` with the reason, and how many were
    ``unneeded`` (``page_text.choose``). One with a page that breaks the parser's limits, or whose text the parser
    drops, returns ``unparsed_pages``: each such page, and how many pieces of its text were left out. Raises
    ``PdfParseError`` or ``NotTextError`` when the file cannot be read as its type, and ``PageTextError`` when its page
    file is refused or when ingesting it would undo a repair made from one; nothing is then stored.
    """
    name = document_name(conn, path)  # first: a refused file is not read
    path = path.resolve()
    source_type = _file_source_type(path, source_type)

    with _reading_images(conn, path, source_type) as (images, keep_images):
        items, strategy, notes = _file_chunks(conn, path, source_type, source_uri=name, image_dir=images)
        textless = not _letters(text for _index, text, _hash, _metadata in items)
        stays = textless and stored_letters(conn, name) > 0
        if stays:  # images alone would hide the text from every search
            items = []
        stored = _store_document(
            conn,
            items,
            source_uri=name,
            source_type=source_type,
            chunk_strategy=strategy,
            session_id=session_id,
            keep_repairs=partial(_keep_repairs, conn, name, path, notes.chosen),  # whatever type is asked for now
        )
        lost_images = keep_images() if items else None

    result: dict = {"file": name, **stored.answer()}
    if source_type == "pdf":
        result |= _damage(stored.held.values()) | _uncertain_pages(items)
    result |= notes.answer()
    if lost_images:
        result["warning"] = lost_images
    elif textless:
        result["warning"] = _no_text_warning(bool(items), source_type, stays)

    if stored.added == 0 and stored.skipped > 0:
        from .papers import compute_file_hash

        try:
            file_hash = compute_file_hash(path)
        except OSError:
            file_hash = None
        if file_hash:
            existing_paper = conn.execute(
                "SELECT paper_id FROM paper_paths WHERE content_hash = ?"
                " AND paper_id NOT IN (SELECT paper_id FROM paper_paths WHERE path = ?)",  # its own paper (#845)
                (file_hash, name),
            ).fetchone()
            if existing_paper:
                result["duplicate_of_paper_id"] = existing_paper["paper_id"]

    return result


def ingest_text(
    conn: sqlite3.Connection,
    text: str,
    *,
    source_uri: str,
    source_type: str,
    session_id: str | None = None,
    metadata: dict | None = None,
) -> dict[str, int]:
    """Make *text* the current text of one document: the single path for text stored by content or by URL.

    No text is deleted: other text than the document's current revision becomes its next one, and the same text only
    sets its observation time. A chunk repeated within *text*, or whose hash is already stored under any source, is
    skipped (the document only holds the stored one too). Every new chunk is embedded before the first write, so an
    embedder failure stores nothing. Commits once; any failure rolls back (``_store_document``, which stores files the
    same way).

    Returns ``chunks_added`` and ``chunks_skipped``, and unless *text* is empty ``revision`` and ``chunks_superseded``,
    the passages of the revision before that this one does not hold.
    """
    # Redact the whole text before chunking: a 1000-character window can cut a token in two.
    chunks = _text_chunks(conn, scrub(text))
    if not chunks:
        return {"chunks_added": 0, "chunks_skipped": 0}
    meta_json = json.dumps(metadata or {})
    return _store_document(
        conn,
        [(i, c, _content_hash(c), meta_json) for i, c in enumerate(chunks)],
        source_uri=source_uri,
        source_type=source_type,
        chunk_strategy="mechanical",
        session_id=session_id,
    ).answer()


def _replace_document(
    conn: sqlite3.Connection,
    items: list[_Item],
    *,
    source_uri: str,
    source_type: str,
    chunk_strategy: str,
    session_id: str | None,
    keep_repairs: Callable[[], None],
    file_hash: str,
    keep_figures: bool,
) -> tuple[int, int, dict[int, str]]:
    """:func:`reingest_file`'s one transaction: the passages deleted, those added, and the document's text by chunk."""
    try:
        added, _, document, *_ = _insert_chunks(
            conn,
            items,
            source_uri=source_uri,
            source_type=source_type,
            chunk_strategy=chunk_strategy,
            session_id=session_id,
            keep_repairs=keep_repairs,
        )
        rows = conn.execute("SELECT id, source_type FROM all_passages WHERE source_uri = ?", (source_uri,)).fetchall()
        kept = {r["id"] for r in rows if keep_figures and r["source_type"] == "figure"} | document.keys()
        gone = list({r["id"] for r in rows} - kept)
        links = {
            table: _batched_select(conn, f"SELECT id, {name} AS name FROM {table} WHERE {column} IN ({{ph}})", gone)  # noqa: S608  # hardcoded names
            for table, name, column in _LINKS
        }
        deleted = release_chunks(conn, source_uri, gone)
        conn.execute(
            "DELETE FROM chunk_occurrences WHERE source_uri = ?"
            " AND revision < (SELECT head FROM documents WHERE source_uri = chunk_occurrences.source_uri)",
            (source_uri,),
        )
        for table, _name, column in _LINKS:
            for row in links[table]:
                if table == "papers":
                    target = next(iter(document), None)  # an abstract is its document's first chunk
                else:
                    named = re.compile(r"\b" + re.escape(row["name"]) + r"\b")
                    target = next((chunk_id for chunk_id, text in document.items() if named.search(text)), None)
                conn.execute(
                    f"UPDATE {table} SET {column} = ? WHERE id = ? AND {column} IS NULL",  # noqa: S608  # hardcoded names
                    (target, row["id"]),
                )
        conn.execute("UPDATE paper_paths SET content_hash = ? WHERE path = ?", (file_hash, source_uri))
        conn.commit()
    except sqlite3.IntegrityError as e:
        conn.rollback()
        raise KnowledgeBaseError(_RACE) from e
    except BaseException:
        conn.rollback()
        raise
    return deleted, added, document


def _loss_warning(conn: sqlite3.Connection, source_uri: str, texts: set[str], allow_less_text: bool) -> str | None:
    """Why a file's *texts* must not replace the document's current text, or None (#844, #850)."""
    given, held = _letters(texts), stored_letters(conn, source_uri)
    # An emptied file, or one a parser reads as empty or as images alone, is no wish to delete the document.
    if not texts or (held and not given):
        return (
            "nothing was changed: no text was found in this file, so what was stored from it earlier stays. "
            "Running this again on the same file gives the same answer. To take the document out of the store: "
            "delete the file or move it away, then run knowledge-base-ingest remove with the server stopped."
        )
    if allow_less_text or 2 * given >= held:
        return None
    return (
        f"nothing was changed: this file now gives {given:,} letters and digits, less than half of the {held:,} "
        "stored from it. If it was cut by mistake, repair it and run this again. If the shorter text is right: "
        "knowledge-base-ingest reingest --allow-less-text."
    )


def reingest_file(
    conn: sqlite3.Connection,
    path: Path,
    source_type: str | None = None,
    session_id: str | None = None,
    *,
    allow_less_text: bool = False,
) -> dict:
    """Replace what an ingested file's document holds by the file's current passages, in one transaction.

    A passage the file still has keeps its chunk, so its vectors and the conclusions resting on it stay; the others
    are let go (``release_chunks``), those of earlier revisions included, and the papers and named entities left without
    a link are linked to the new ones. Extracted figures stay while the file's bytes are the ones its registered paper
    recorded. Every new passage is embedded before the first write; any failure changes nothing, and neither does a file
    that gives no text (#844) or, unless *allow_less_text*, less than half of the letters of the document's current text
    (#850): the ``warning`` says so. A PDF's result counts its passages and names its ``page_text`` and
    ``unparsed_pages`` as ``ingest_file``'s does. Raises ``NotFoundError`` for a file that is gone or was never
    ingested, and what ``ingest_file`` raises.
    """
    source_uri = document_name(conn, path)
    path = path.resolve()

    # Check that this source_uri was previously ingested
    known = conn.execute("SELECT 1 FROM documents WHERE source_uri = ?", (source_uri,)).fetchone() is not None
    if not path.exists():
        if known:
            raise NotFoundError(
                f"{source_uri} no longer exists: remove its document with knowledge-base-ingest remove {source_uri} "
                "(server stopped)"
            )
        raise NotFoundError(f"Path does not exist: {path}")
    if not known:
        raise NotFoundError(f"No chunks found for source_uri: {source_uri}")

    from .papers import compute_file_hash

    source_type = _file_source_type(path, source_type)
    file_hash = compute_file_hash(path)
    recorded = conn.execute("SELECT content_hash FROM paper_paths WHERE path = ?", (source_uri,)).fetchone()
    keep_figures = recorded is not None and recorded["content_hash"] == file_hash

    with _reading_images(conn, path, source_type) as (images, keep_images):
        items, strategy, notes = _file_chunks(
            conn, path, source_type, resplit=True, source_uri=source_uri, image_dir=images
        )
        keep_repairs = partial(_keep_repairs, conn, source_uri, path, notes.chosen)  # whatever type is asked for now
        keep_repairs()  # first: it says what to do about it, which a warning on the length would hide
        texts = {text for _index, text, _hash, _metadata in items}
        if warning := _loss_warning(conn, source_uri, texts, allow_less_text):
            result: dict = {"file": source_uri, "chunks_deleted": 0, "chunks_added": 0, "warning": warning}
        else:
            deleted, added, document = _replace_document(
                conn,
                items,
                source_uri=source_uri,
                source_type=source_type,
                chunk_strategy=strategy,
                session_id=session_id,
                keep_repairs=keep_repairs,
                file_hash=file_hash,
                keep_figures=keep_figures,
            )
            texts = set(document.values())
            result = {"file": source_uri, "chunks_deleted": deleted, "chunks_added": added}
            if lost_images := keep_images():
                result["warning"] = lost_images
            elif not _letters(texts):
                result["warning"] = _no_text_warning(True, source_type)
    if source_type == "pdf":
        result |= _damage(texts) | _uncertain_pages(items)
    result |= notes.answer()
    return result


def damaged_documents(conn: sqlite3.Connection) -> list[dict]:
    """The PDFs that hold a damaged passage, the largest share of damaged ones first (#750); reads all their text."""
    rows = conn.execute("SELECT source_uri, content FROM passages WHERE source_type = 'pdf' ORDER BY source_uri")
    documents = [
        {"file": source_uri, **_damage(row["content"] for row in held)}
        for source_uri, held in groupby(rows, key=lambda row: row["source_uri"])
    ]
    damaged = [document for document in documents if document["damaged_passages"]]
    return sorted(damaged, key=lambda document: document["damaged_passages"] / document["passages"], reverse=True)


def remove_document(conn: sqlite3.Connection, source_uri: str) -> dict:
    """Remove the document stored under *source_uri* (#595, #631), in one transaction.

    It lets go of every chunk of every revision, a web page's figures included: one that no other document holds is
    deleted, with its vectors in every space and every reference to it, and one that another document holds stays
    (#611). A file document is removed only once its file is gone (deleted or moved); while the file exists it is
    refused, since ``reingest`` replaces it. Without a declared corpus folder a ``corpus:/`` document is refused too,
    since nothing can tell. The name is taken as it is stored.
    """
    uri = without_userinfo(source_uri)  # ingest stores a URL without its userinfo
    is_page = uri.lower().startswith(("http://", "https://"))
    is_file = not is_page and not uri.lower().startswith("content://")
    if is_file and document_path(uri).exists():
        raise ValidationError(
            f"{uri} exists: reingest replaces a file document from its file; remove takes a URL, a content:// "
            "document, or a file document whose file is gone"
        )
    ids = [r[0] for r in conn.execute("SELECT DISTINCT chunk_id FROM chunk_occurrences WHERE source_uri = ?", (uri,))]
    if not ids:
        # Told, not removed: a second removal of one spelling must not take the page that stands under another.
        others = other_spellings(conn, uri) if is_page else []
        raise NotFoundError(
            f"no document is stored under {uri}" + (f"; the page is stored under {', '.join(others)}" if others else "")
        )
    try:
        deleted = release_chunks(conn, uri, ids)
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    return {"source_uri": uri, "chunks_deleted": deleted, "chunks_kept": len(ids) - deleted}


def ingest_directory(
    conn: sqlite3.Connection,
    directory: Path,
    extensions: set[str] | None = None,
    session_id: str | None = None,
) -> list[dict]:
    """Ingest every file under *directory*, at any depth, whose suffix is in *extensions*; one result a file.

    By default those are PDF, Markdown, text, Typst and reStructuredText files, not code. The files share one session, a
    new one unless *session_id* is given. A result is ``ingest_file``'s. A file that cannot be read as its type, or that
    links out of the declared corpus folder, fails alone, its result holding the ``error`` too; any other failure stops
    the call and keeps the files stored before it. A store whose names disagree with the declared corpus folder is
    refused before the first file.
    """
    import uuid

    if extensions is None:
        extensions = {".pdf", ".md", ".txt", ".typ", ".rst"}
    if session_id is None:
        session_id = str(uuid.uuid4())
    naming_folder(conn)
    results = []
    for f in sorted(directory.rglob("*")):
        # A page file belongs to its PDF (#776): it is never a document, even when .json files are asked for.
        if f.is_file() and f.suffix.lower() in extensions and not f.name.lower().endswith(".pdf" + PAGE_FILE_SUFFIX):
            try:
                result = ingest_file(conn, f, session_id=session_id)
            except (PdfParseError, NotTextError, OutsideCorpusError, PageTextError) as exc:
                # the document's own failure: the next file is ingested (#687)
                logger.warning("%s", exc)
                outside = isinstance(exc, OutsideCorpusError)  # it has no name
                name = f.resolve().as_posix() if outside else document_name(conn, f)
                results.append({"file": name, "chunks_added": 0, "chunks_skipped": 0, "error": str(exc)})
                continue
            results.append(result)

    return results
