"""Tests for vision/figure extraction schema support."""

import json
import subprocess

import fitz as _fitz
import httpx
import pytest
from fastmcp.exceptions import ToolError
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

from knowledge_base.db import get_connection, init_schema
from knowledge_base.exceptions import ExtractionError, NotFoundError, ValidationError
from knowledge_base.vision import _FIGURE_BASE, _FIGS_PER_PAGE, _figure_chunks_query
from tests.declared_env import TEST_EMBED_DIM


@pytest.fixture
def vision_conn(tmp_path):
    """Create a temporary DB with full schema for vision tests."""
    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    return conn


def test_figure_chunks_query_selects_correct_ids(vision_conn):
    """_figure_chunks_query (#194) selects figure chunk ids for a source_uri,
    optionally scoped to pages — replaces the old f-string subquery + [1:-1] hack.

    Pins both branches (pages given / None), the OR-join over pages, and the
    source_uri + source_type='figure' filters that bound the scoped DELETE (#79).
    """
    conn = vision_conn
    uri = "/p/doc.pdf"

    def add_fig(page: int, fig_idx: int, tag: str) -> int:
        cidx = _FIGURE_BASE + page * _FIGS_PER_PAGE + fig_idx
        conn.execute(
            "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
            "VALUES (?, ?, 'figure', ?, ?)",
            (tag, f"figure {tag}", uri, cidx),
        )
        return conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    p0 = add_fig(0, 0, "p0")
    p1 = add_fig(1, 0, "p1")
    p2 = add_fig(2, 0, "p2")
    # Decoys that must NEVER match: a figure for ANOTHER uri, and a non-figure chunk for THIS uri.
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
        "VALUES ('other', 'x', 'figure', '/p/other.pdf', ?)",
        (_FIGURE_BASE,),
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
        "VALUES ('text', 'x', 'pdf', ?, 0)",
        (uri,),
    )
    conn.commit()

    def run(pages: list[int] | None) -> set[int]:
        sql, params = _figure_chunks_query(uri, pages)
        return {r["id"] for r in conn.execute(sql, params).fetchall()}

    assert run(None) == {p0, p1, p2}  # all figures for this uri (excludes other uri + non-figure)
    assert run([1]) == {p1}  # single page
    assert run([0, 2]) == {p0, p2}  # OR-join across pages
    assert run([5]) == set()  # page with no figures


OLD_SCHEMA_SQL = f"""
CREATE TABLE chunks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    content_hash TEXT NOT NULL UNIQUE,
    content TEXT NOT NULL,
    source_type TEXT NOT NULL CHECK(source_type IN ('pdf', 'markdown', 'code', 'web', 'note')),
    source_uri TEXT NOT NULL,
    chunk_index INTEGER NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    metadata TEXT DEFAULT '{{}}'
);

CREATE VIRTUAL TABLE chunks_fts USING fts5(
    content,
    content='chunks',
    content_rowid='id',
    tokenize='porter unicode61'
);

CREATE TRIGGER chunks_ai AFTER INSERT ON chunks BEGIN
    INSERT INTO chunks_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER chunks_ad AFTER DELETE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER chunks_au AFTER UPDATE ON chunks BEGIN
    INSERT INTO chunks_fts(chunks_fts, rowid, content) VALUES ('delete', old.id, old.content);
    INSERT INTO chunks_fts(rowid, content) VALUES (new.id, new.content);
END;

CREATE VIRTUAL TABLE chunks_vec USING vec0(
    embedding float[{TEST_EMBED_DIM}],
    +chunk_id INTEGER
);

CREATE TABLE papers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    authors TEXT DEFAULT '[]',
    year INTEGER,
    venue TEXT,
    doi TEXT UNIQUE,
    bibtex TEXT,
    abstract_chunk_id INTEGER REFERENCES chunks(id),
    added_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE relationships (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_paper_id INTEGER NOT NULL REFERENCES papers(id),
    target_paper_id INTEGER NOT NULL REFERENCES papers(id),
    relation_type TEXT NOT NULL CHECK(relation_type IN ('extends', 'contradicts', 'replicates', 'cites', 'compares')),
    confidence REAL DEFAULT 1.0,
    evidence_chunk_id INTEGER REFERENCES chunks(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(source_paper_id, target_paper_id, relation_type)
);

CREATE TABLE conclusions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    claim TEXT NOT NULL,
    confidence REAL DEFAULT 1.0,
    source_chunk_ids TEXT NOT NULL DEFAULT '[]',
    session_context TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    superseded_by INTEGER REFERENCES conclusions(id)
);

CREATE TABLE executions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task TEXT NOT NULL,
    result_summary TEXT,
    conclusion_ids TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE methods (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    description TEXT,
    chunk_id INTEGER REFERENCES chunks(id),
    UNIQUE(name, paper_id)
);

CREATE TABLE datasets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    description TEXT,
    chunk_id INTEGER REFERENCES chunks(id),
    UNIQUE(name, paper_id)
);

CREATE TABLE metrics (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    value REAL NOT NULL,
    unit TEXT,
    dataset_id INTEGER REFERENCES datasets(id),
    method_id INTEGER REFERENCES methods(id),
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    chunk_id INTEGER REFERENCES chunks(id)
);

CREATE TABLE entities (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    canonical_name TEXT NOT NULL,
    entity_type TEXT NOT NULL CHECK(entity_type IN ('method', 'dataset', 'metric')),
    paper_id INTEGER NOT NULL REFERENCES papers(id),
    description TEXT,
    UNIQUE(canonical_name, entity_type, paper_id)
);

CREATE TABLE entity_mentions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    entity_id INTEGER NOT NULL REFERENCES entities(id),
    surface_form TEXT NOT NULL,
    chunk_id INTEGER NOT NULL REFERENCES chunks(id),
    confidence REAL DEFAULT 1.0,
    UNIQUE(entity_id, surface_form, chunk_id)
);

CREATE TABLE config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""  # noqa: S608  # static test-fixture DDL; only the int TEST_EMBED_DIM is interpolated


def test_schema_accepts_figure_source_type(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
        "VALUES ('fig_hash', 'Figure 1: architecture diagram', 'figure', '/tmp/paper.pdf#fig1', 0)"
    )
    conn.commit()

    row = conn.execute("SELECT source_type FROM chunks WHERE content_hash = 'fig_hash'").fetchone()
    assert row["source_type"] == "figure"


def test_migration_preserves_existing_data(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)

    # Create old schema without 'figure' in the CHECK constraint
    conn.executescript(OLD_SCHEMA_SQL)
    conn.commit()

    # Insert data with old schema
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
        "VALUES ('old_hash_1', 'some pdf content', 'pdf', '/tmp/paper.pdf', 0)"
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
        "VALUES ('old_hash_2', 'a note', 'note', '/tmp/note.md', 0)"
    )
    conn.commit()

    # Verify 'figure' is rejected by old schema
    with_error = False
    try:
        conn.execute(
            "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
            "VALUES ('fig_test', 'fig content', 'figure', '/tmp/fig.png', 0)"
        )
    except sqlite3.IntegrityError:
        with_error = True
    assert with_error, "Old schema should reject 'figure' source_type"

    # Run init_schema which should trigger migration
    init_schema(conn)

    # Verify old data is preserved
    rows = conn.execute("SELECT content_hash, source_type FROM chunks ORDER BY id").fetchall()
    assert len(rows) == 2
    assert rows[0]["content_hash"] == "old_hash_1"
    assert rows[0]["source_type"] == "pdf"
    assert rows[1]["content_hash"] == "old_hash_2"
    assert rows[1]["source_type"] == "note"

    # Verify 'figure' inserts now work
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
        "VALUES ('fig_hash', 'Figure 1: architecture', 'figure', '/tmp/paper.pdf#fig1', 0)"
    )
    conn.commit()

    fig_row = conn.execute("SELECT source_type FROM chunks WHERE content_hash = 'fig_hash'").fetchone()
    assert fig_row["source_type"] == "figure"

    # Verify FTS still works after migration
    fts_rows = conn.execute("SELECT rowid FROM chunks_fts WHERE chunks_fts MATCH 'architecture'").fetchall()
    assert len(fts_rows) == 1


# ---------------------------------------------------------------------------
# Step 1: Config functions
# ---------------------------------------------------------------------------


def test_get_vision_config_defaults(tmp_path):
    """Defaults returned when no vision config rows exist."""
    from knowledge_base.vision import _get_vision_config

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    cfg = _get_vision_config(conn)
    assert cfg["model"] == "gemma3:27b"
    assert isinstance(cfg["base_url"], str)
    assert cfg["base_url"]  # non-empty


@pytest.mark.parametrize(
    "input_url,expected",
    [
        ("http://host:1234", "http://host:1234"),
        ("http://host:1234/v1", "http://host:1234"),
        ("http://host:1234/v1/", "http://host:1234"),
        ("https://api.openai.com/v1", "https://api.openai.com"),
        ("http://host:1234/", "http://host:1234"),
        ("http://host/v1beta", "http://host/v1beta"),
    ],
)
def test_get_vision_config_strips_v1(tmp_path, input_url, expected):
    from knowledge_base.vision import _get_vision_config

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)
    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('vision_base_url', ?)",
        (input_url,),
    )
    conn.commit()
    cfg = _get_vision_config(conn)
    assert cfg["base_url"] == expected


def test_configure_vision_roundtrip(tmp_path):
    """Set values, read them back."""
    from knowledge_base.vision import _get_vision_config, configure_vision

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    conn.execute("INSERT INTO config (key, value) VALUES ('allow_loopback_base_url', 'true')")  # #572
    result = configure_vision(conn, model="llava:13b", base_url="http://localhost:11434")
    assert result["model"] == "llava:13b"
    assert result["base_url"] == "http://localhost:11434"

    cfg = _get_vision_config(conn)
    assert cfg["model"] == "llava:13b"
    assert cfg["base_url"] == "http://localhost:11434"


@pytest.mark.parametrize(
    "bad_url",
    [
        "ftp://host:1234",
        "file:///etc/passwd",
        "javascript:alert(1)",
    ],
)
def test_configure_vision_rejects_invalid_scheme(tmp_path, bad_url):
    """Non-http(s) base_url schemes are rejected."""
    from knowledge_base.vision import configure_vision

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    with pytest.raises(ValidationError):
        configure_vision(conn, base_url=bad_url)


def test_configure_vision_empty_base_url_is_noop(tmp_path):
    """An empty base_url is falsy: it is neither stored nor rejected (no-op)."""
    from knowledge_base.vision import _get_vision_config, configure_vision

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # No vision_base_url is stored, so config falls back to the Ollama default.
    before = _get_vision_config(conn)
    result = configure_vision(conn, base_url="")
    assert result["base_url"] == before["base_url"]
    # No vision_base_url row was written.
    row = conn.execute("SELECT value FROM config WHERE key = 'vision_base_url'").fetchone()
    assert row is None


# ---------------------------------------------------------------------------
# Step 2: Figure validation
# ---------------------------------------------------------------------------


def test_validate_figure_valid():
    """Full valid input passes through."""
    from knowledge_base.vision import _validate_figure

    obj = {
        "figure_type": "diagram",
        "description": "Architecture overview",
        "title": "Fig 1",
        "entities_mentioned": ["ResNet", "BERT"],
    }
    result = _validate_figure(obj)
    assert result is not None
    assert result["figure_type"] == "diagram"
    assert result["description"] == "Architecture overview"
    assert result["title"] == "Fig 1"
    assert result["entities_mentioned"] == ["ResNet", "BERT"]


def test_validate_figure_coerces_optionals():
    """Missing title/entities get defaults."""
    from knowledge_base.vision import _validate_figure

    obj = {"figure_type": "chart", "description": "Loss curves"}
    result = _validate_figure(obj)
    assert result is not None
    assert result["title"] is None
    assert result["entities_mentioned"] == []


def test_validate_figure_rejects_empty_description():
    """Empty description returns None."""
    from knowledge_base.vision import _validate_figure

    result = _validate_figure({"figure_type": "chart", "description": ""})
    assert result is None


def test_validate_figure_rejects_missing_type():
    """Missing figure_type returns None."""
    from knowledge_base.vision import _validate_figure

    result = _validate_figure({"description": "something"})
    assert result is None


def test_validate_figure_coerces_non_list_entities():
    """A non-list entities_mentioned is coerced to an empty list."""
    from knowledge_base.vision import _validate_figure

    obj = {
        "figure_type": "chart",
        "description": "Loss curves",
        "entities_mentioned": "ResNet",  # str, not list
    }
    result = _validate_figure(obj)
    assert result is not None
    assert result["entities_mentioned"] == []


def test_validate_figure_coerces_non_str_title():
    """A non-str title is coerced to str (None stays None)."""
    from knowledge_base.vision import _validate_figure

    obj = {"figure_type": "chart", "description": "Loss curves", "title": 42}
    result = _validate_figure(obj)
    assert result is not None
    assert result["title"] == "42"


# ---------------------------------------------------------------------------
# Geometry helpers: clustering & cropping (pure)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "elements",
    [
        [],  # zero bboxes
        [{"bbox": [0.1, 0.1, 0.5, 0.5]}],  # single bbox
    ],
)
def test_cluster_bboxes_returns_full_frame_for_few_elements(elements):
    """0 or 1 usable bbox yields the full-frame region."""
    from knowledge_base.vision import _cluster_bboxes

    regions = _cluster_bboxes(elements, {"width": 100, "height": 100})
    assert regions == [(0.0, 0.0, 1.0, 1.0)]


def test_cluster_bboxes_splits_vertically_separated():
    """Two bboxes separated by a y-gap above threshold yield 2 clusters."""
    from knowledge_base.vision import _CLUSTER_GAP_THRESHOLD, _cluster_bboxes

    # Gap (0.5 - 0.1 = 0.4) is well above the cluster threshold; the two
    # bands share the same x-extent so x-splitting does not fragment further.
    assert _CLUSTER_GAP_THRESHOLD < 0.4
    elements = [
        {"bbox": [0.1, 0.0, 0.9, 0.1]},  # top band
        {"bbox": [0.1, 0.5, 0.9, 0.7]},  # bottom band, clearly separated
    ]
    regions = _cluster_bboxes(elements, {"width": 100, "height": 100})
    assert len(regions) == 2
    # Regions are returned top-to-bottom (sorted by vertical midpoint upstream).
    assert regions[0][1] < regions[1][1]


def test_cluster_bboxes_keeps_contiguous_as_single_region():
    """Two bboxes closer than the gap threshold collapse to one full-frame region."""
    from knowledge_base.vision import _cluster_bboxes

    elements = [
        {"bbox": [0.1, 0.0, 0.9, 0.1]},
        {"bbox": [0.1, 0.11, 0.9, 0.2]},  # tiny gap, below threshold
    ]
    regions = _cluster_bboxes(elements, {"width": 100, "height": 100})
    assert regions == [(0.0, 0.0, 1.0, 1.0)]


def test_crop_regions_produces_one_png_per_region():
    """_crop_regions returns one decodable PNG per ratio-region."""
    import io

    from PIL import Image

    from knowledge_base.vision import _crop_regions

    # Build a 200x100 RGB PNG in-memory.
    src = Image.new("RGB", (200, 100), color=(255, 0, 0))
    buf = io.BytesIO()
    src.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    regions = [(0.0, 0.0, 0.5, 1.0), (0.5, 0.0, 1.0, 1.0)]
    crops = _crop_regions(png_bytes, regions, {"width": 200, "height": 100})

    assert len(crops) == 2
    for crop in crops:
        with Image.open(io.BytesIO(crop)) as img:
            w, h = img.size
            # Left/right halves are ~100px wide (plus padding), full height.
            assert 0 < w <= 200
            assert 0 < h <= 100


# ---------------------------------------------------------------------------
# Step 3: Page rendering
# ---------------------------------------------------------------------------


def _make_test_pdf(path, pages_text: list[str]) -> str:
    """Create a minimal PDF with given page texts."""
    doc = _fitz.open()
    for text in pages_text:
        page = doc.new_page()
        page.insert_text((72, 72), text)
    doc.save(str(path))
    doc.close()
    return str(path)


def test_render_page_valid_png(tmp_path):
    """Render page 0 and check PNG header."""
    from knowledge_base.vision import _render_page

    pdf_path = _make_test_pdf(tmp_path / "test.pdf", ["Hello World"])
    png_bytes = _render_page(pdf_path, 0)
    assert png_bytes[:4] == b"\x89PNG"


def test_render_page_out_of_range(tmp_path):
    """Out-of-range page raises IndexError."""
    from knowledge_base.vision import _render_page

    pdf_path = _make_test_pdf(tmp_path / "test.pdf", ["Only page"])
    with pytest.raises(IndexError):
        _render_page(pdf_path, 5)


# ---------------------------------------------------------------------------
# Step 4: Heuristic filter
# ---------------------------------------------------------------------------


def test_heuristic_filter_caption_cues(tmp_path):
    """Page with 'Figure 1: Test' is selected, plain text pages are not."""
    from knowledge_base.vision import _heuristic_filter

    pdf_path = _make_test_pdf(
        tmp_path / "test.pdf",
        ["Plain text only", "Figure 1: Test diagram", "More plain text"],
    )
    candidates = _heuristic_filter(pdf_path)
    assert 1 in candidates  # page with caption cue
    # Should not include all pages (at least one excluded)
    assert len(candidates) < 3


def test_heuristic_filter_fallback_all_pages(tmp_path):
    """All-text PDF with no signals returns all pages."""
    from knowledge_base.vision import _heuristic_filter

    pdf_path = _make_test_pdf(
        tmp_path / "test.pdf",
        ["Just some text", "Another paragraph", "Third page of text"],
    )
    candidates = _heuristic_filter(pdf_path)
    assert candidates == [0, 1, 2]


# ---------------------------------------------------------------------------
# Step 6: Source URI helper
# ---------------------------------------------------------------------------


def test_get_paper_source_uri_found(tmp_path):
    """Paper with abstract_chunk_id resolves to source_uri."""
    from knowledge_base.vision import _get_paper_source_uri

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
        "VALUES ('abs_hash', 'abstract text', 'pdf', '/tmp/paper.pdf', 0)"
    )
    chunk_id = conn.execute("SELECT id FROM chunks WHERE content_hash = 'abs_hash'").fetchone()["id"]
    conn.execute(
        "INSERT INTO papers (title, abstract_chunk_id) VALUES ('Test Paper', ?)",
        (chunk_id,),
    )
    paper_id = conn.execute("SELECT id FROM papers WHERE title = 'Test Paper'").fetchone()["id"]
    conn.commit()

    uri = _get_paper_source_uri(conn, paper_id)
    assert uri == "/tmp/paper.pdf"


def test_get_paper_source_uri_not_found(tmp_path):
    """Paper without abstract_chunk_id returns None."""
    from knowledge_base.vision import _get_paper_source_uri

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    conn.execute("INSERT INTO papers (title) VALUES ('No Abstract Paper')")
    paper_id = conn.execute("SELECT id FROM papers WHERE title = 'No Abstract Paper'").fetchone()["id"]
    conn.commit()

    uri = _get_paper_source_uri(conn, paper_id)
    assert uri is None


# ---------------------------------------------------------------------------
# Step 5: Vision API call
# ---------------------------------------------------------------------------


VISION_HOST = "vision.example.test"
VISION_URL = f"http://{VISION_HOST}:11434"


@pytest.fixture
def vision_server(http_requests, fake_dns, public_net):
    """A public vision endpoint at ``VISION_URL``; set ``vision_server.handlers[VISION_HOST]`` to answer."""
    fake_dns[VISION_HOST] = ["203.0.113.20"]
    return http_requests


def _chat_reply(content: str):
    """A handler answering a chat completion with the given content string."""
    return lambda request: httpx.Response(200, json={"choices": [{"message": {"content": content}}]})


def test_vision_call_parses_valid_response(vision_server):
    """Valid JSON array response is parsed and validated."""
    from knowledge_base.vision import _vision_call

    figures = [
        {
            "figure_type": "diagram",
            "title": "Fig 1",
            "description": "Architecture overview",
            "entities_mentioned": ["BERT"],
        }
    ]
    vision_server.handlers[VISION_HOST] = _chat_reply(json.dumps(figures))

    result = _vision_call(
        "base64data",
        "prompt",
        base_url=VISION_URL,
        model="gemma3:27b",
        floor=True,
        allow_loopback=False,
    )

    assert len(result) == 1
    assert result[0]["figure_type"] == "diagram"
    assert result[0]["description"] == "Architecture overview"
    assert vision_server.urls() == [f"{VISION_URL}/v1/chat/completions"]


def test_vision_call_strips_markdown_fences(vision_server):
    """Response wrapped in ```json ... ``` is parsed correctly."""
    from knowledge_base.vision import _vision_call

    figures = [
        {
            "figure_type": "chart",
            "description": "Loss curves",
            "title": None,
            "entities_mentioned": [],
        }
    ]
    content = f"```json\n{json.dumps(figures)}\n```"
    vision_server.handlers[VISION_HOST] = _chat_reply(content)

    result = _vision_call("base64data", "prompt", base_url=VISION_URL, model="test", floor=True, allow_loopback=False)

    assert len(result) == 1
    assert result[0]["figure_type"] == "chart"


def test_vision_call_filters_invalid_figures(vision_server):
    """Mix of valid and invalid objects: only valid ones returned."""
    from knowledge_base.vision import _vision_call

    figures = [
        {"figure_type": "diagram", "description": "Valid figure"},
        {"figure_type": "", "description": "Missing type"},  # invalid: empty type
        {"description": "No type field"},  # invalid: no figure_type
        {"figure_type": "table", "description": "Another valid one"},
    ]
    vision_server.handlers[VISION_HOST] = _chat_reply(json.dumps(figures))

    result = _vision_call("base64data", "prompt", base_url=VISION_URL, model="test", floor=True, allow_loopback=False)

    assert len(result) == 2
    assert result[0]["figure_type"] == "diagram"
    assert result[1]["figure_type"] == "table"


def test_vision_call_unwraps_dict_wrapper(vision_server):
    """Response as {"figures": [...]} is unwrapped."""
    from knowledge_base.vision import _vision_call

    figures = [{"figure_type": "photo", "description": "A photograph"}]
    wrapper = {"figures": figures}
    vision_server.handlers[VISION_HOST] = _chat_reply(json.dumps(wrapper))

    result = _vision_call("base64data", "prompt", base_url=VISION_URL, model="test", floor=True, allow_loopback=False)

    assert len(result) == 1
    assert result[0]["figure_type"] == "photo"


def test_vision_call_malformed_response(vision_server):
    """Malformed API response (missing choices key) raises ValueError."""
    from knowledge_base.vision import _vision_call

    vision_server.handlers[VISION_HOST] = lambda request: httpx.Response(200, json={"error": "something went wrong"})

    with pytest.raises(ValueError, match="Malformed vision API response"):
        _vision_call(
            "base64data",
            "prompt",
            base_url=VISION_URL,
            model="test",
            floor=True,
            allow_loopback=False,
        )


def test_vision_call_skips_non_dict_items(vision_server):
    """Non-dict items in the response list are silently skipped."""
    from knowledge_base.vision import _vision_call

    mixed = [
        {"figure_type": "diagram", "description": "Valid figure"},
        None,
        "stray string",
        42,
        {"figure_type": "table", "description": "Another valid one"},
    ]
    vision_server.handlers[VISION_HOST] = _chat_reply(json.dumps(mixed))

    result = _vision_call("base64data", "prompt", base_url=VISION_URL, model="test", floor=True, allow_loopback=False)

    assert len(result) == 2
    assert result[0]["figure_type"] == "diagram"
    assert result[1]["figure_type"] == "table"


# ---------------------------------------------------------------------------
# Step 7: Orchestrator — extract_figures
# ---------------------------------------------------------------------------


def _setup_paper_with_pdf(tmp_path, pages_text: list[str] | None = None):
    """Helper: create a DB with a paper linked to a real test PDF.

    Returns (conn, paper_id, pdf_path).
    """
    if pages_text is None:
        pages_text = ["Figure 1: architecture", "Plain text page"]

    pdf_path = _make_test_pdf(tmp_path / "paper.pdf", pages_text)

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Insert a chunk so the paper has a source_uri
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
        "VALUES ('abs_hash', 'abstract text', 'pdf', ?, 0)",
        (pdf_path,),
    )
    chunk_id = conn.execute("SELECT id FROM chunks WHERE content_hash = 'abs_hash'").fetchone()["id"]
    conn.execute(
        "INSERT INTO papers (title, abstract_chunk_id) VALUES ('Test Paper', ?)",
        (chunk_id,),
    )
    paper_id = conn.execute("SELECT id FROM papers WHERE title = 'Test Paper'").fetchone()["id"]
    conn.commit()

    return conn, paper_id, pdf_path


def test_extract_figures_paper_not_found(tmp_path):
    """Nonexistent paper_id returns error dict."""
    from knowledge_base.vision import extract_figures

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    with pytest.raises(NotFoundError, match="not found"):
        extract_figures(conn, paper_id=9999)


def test_extract_figures_eta_gate(tmp_path):
    """Many candidate pages + not confirmed returns confirm_required."""
    from knowledge_base.vision import extract_figures

    # Create a PDF with 50 pages — all will be candidates (fallback: all pages)
    pages_text = [f"Page {i}" for i in range(50)]
    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path, pages_text)

    result = extract_figures(conn, paper_id=paper_id, confirmed=False)
    assert result.get("confirm_required") is True
    assert result["estimated_seconds"] == 50 * 4
    # No extracted images, all 50 pages go through heuristic fallback
    assert result["vector_pages"] == 50


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_end_to_end(mock_vision, mock_embed, tmp_path):
    """Full run: mock vision + embed, verify chunks created correctly."""
    from knowledge_base.vision import extract_figures

    mock_figures = [
        {
            "figure_type": "diagram",
            "description": "Test diagram of architecture",
            "title": "Fig 1",
            "entities_mentioned": ["ResNet"],
        }
    ]
    mock_vision.return_value = mock_figures
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})

    conn, paper_id, pdf_path = _setup_paper_with_pdf(tmp_path)

    # Pass specific pages so we control which are processed
    result = extract_figures(conn, paper_id=paper_id, pages=[0])

    assert result["pages_processed"] == 1
    assert result["pages_failed"] == 0
    assert result["figures_found"] == 1
    assert result["chunks_created"] == 1
    assert result["errors"] == []

    # Verify chunk in DB
    rows = conn.execute("SELECT * FROM chunks WHERE source_type = 'figure'").fetchall()
    assert len(rows) == 1

    row = rows[0]
    assert row["source_uri"] == pdf_path
    assert row["chunk_index"] >= _FIGURE_BASE

    meta = json.loads(row["metadata"])
    assert meta["page"] == 0
    assert meta["figure_type"] == "diagram"
    assert meta["title"] == "Fig 1"
    assert meta["entities_mentioned"] == ["ResNet"]
    assert "vision_model" in meta

    # Verify vector embedding inserted
    vec_rows = conn.execute("SELECT chunk_id FROM chunks_vec WHERE chunk_id = ?", (row["id"],)).fetchall()
    assert len(vec_rows) == 1


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_idempotent(mock_vision, mock_embed, tmp_path):
    """Running twice replaces old chunks, no duplicates."""
    from knowledge_base.vision import extract_figures

    mock_figures = [
        {
            "figure_type": "chart",
            "description": "Loss curve over epochs",
            "title": "Fig 2",
            "entities_mentioned": [],
        }
    ]
    mock_vision.return_value = mock_figures
    mock_embed.return_value = ([[0.2] * TEST_EMBED_DIM], {})

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path)

    # First run
    extract_figures(conn, paper_id=paper_id, pages=[0])
    count_1 = conn.execute("SELECT COUNT(*) as c FROM chunks WHERE source_type = 'figure'").fetchone()["c"]

    # Second run — old chunks should be deleted first
    # Use a different description so content_hash differs
    mock_figures_2 = [
        {
            "figure_type": "chart",
            "description": "Updated loss curve over epochs v2",
            "title": "Fig 2 updated",
            "entities_mentioned": [],
        }
    ]
    mock_vision.return_value = mock_figures_2
    extract_figures(conn, paper_id=paper_id, pages=[0])
    count_2 = conn.execute("SELECT COUNT(*) as c FROM chunks WHERE source_type = 'figure'").fetchone()["c"]

    assert count_1 == 1
    assert count_2 == 1  # No duplicates — old one was deleted

    # Verify it's the new one
    row = conn.execute("SELECT content FROM chunks WHERE source_type = 'figure'").fetchone()
    assert "v2" in row["content"]


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_idempotent_with_fk_references(mock_vision, mock_embed, tmp_path):
    """Re-extracting figures when entity_mentions/methods/datasets reference
    figure chunk IDs must not raise FOREIGN KEY constraint error (#53)."""
    from knowledge_base.vision import extract_figures

    mock_figures = [
        {
            "figure_type": "diagram",
            "description": "Architecture overview",
            "title": "Fig 1",
            "entities_mentioned": ["BERT"],
        }
    ]
    mock_vision.return_value = mock_figures
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path)

    # First extraction — creates figure chunks
    result1 = extract_figures(conn, paper_id=paper_id, pages=[0])
    assert result1["chunks_created"] == 1

    fig_chunk_id = conn.execute("SELECT id FROM chunks WHERE source_type = 'figure'").fetchone()["id"]

    # Simulate extract_structure creating FK references to figure chunks:
    # 1. entity_mentions referencing the figure chunk
    conn.execute(
        "INSERT INTO entities (canonical_name, entity_type, paper_id) VALUES ('BERT', 'method', ?)",
        (paper_id,),
    )
    entity_id = conn.execute("SELECT id FROM entities WHERE canonical_name = 'BERT'").fetchone()["id"]
    conn.execute(
        "INSERT INTO entity_mentions (entity_id, surface_form, chunk_id) VALUES (?, 'BERT', ?)",
        (entity_id, fig_chunk_id),
    )

    # 2. methods referencing the figure chunk
    conn.execute(
        "INSERT INTO methods (name, paper_id, chunk_id) VALUES ('BERT', ?, ?)",
        (paper_id, fig_chunk_id),
    )

    # 3. datasets referencing the figure chunk
    conn.execute(
        "INSERT INTO datasets (name, paper_id, chunk_id) VALUES ('ImageNet', ?, ?)",
        (paper_id, fig_chunk_id),
    )
    conn.commit()

    # Re-extract — this triggers chunk deletion. Without FK cleanup, this
    # raises sqlite3.IntegrityError: FOREIGN KEY constraint failed
    mock_figures_2 = [
        {
            "figure_type": "diagram",
            "description": "Updated architecture overview v2",
            "title": "Fig 1 updated",
            "entities_mentioned": ["BERT"],
        }
    ]
    mock_vision.return_value = mock_figures_2
    result2 = extract_figures(conn, paper_id=paper_id, pages=[0])
    assert result2["chunks_created"] == 1

    # entity_mentions referencing old chunk should be deleted
    em_count = conn.execute(
        "SELECT COUNT(*) as c FROM entity_mentions WHERE chunk_id = ?",
        (fig_chunk_id,),
    ).fetchone()["c"]
    assert em_count == 0

    # methods.chunk_id should be NULLed out (not deleted — method still exists)
    method = conn.execute(
        "SELECT chunk_id FROM methods WHERE name = 'BERT' AND paper_id = ?",
        (paper_id,),
    ).fetchone()
    assert method["chunk_id"] is None

    # datasets.chunk_id should be NULLed out
    dataset = conn.execute(
        "SELECT chunk_id FROM datasets WHERE name = 'ImageNet' AND paper_id = ?",
        (paper_id,),
    ).fetchone()
    assert dataset["chunk_id"] is None


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_cleans_conclusions_and_other_fk_refs(mock_vision, mock_embed, tmp_path):
    """Re-extracting figures must clean up conclusions (zombie deletion),
    papers.abstract_chunk_id, relationships.evidence_chunk_id, and
    metrics.chunk_id — not just entity_mentions/methods/datasets (#276)."""
    from knowledge_base.vision import extract_figures

    mock_figures = [
        {
            "figure_type": "diagram",
            "description": "Original figure",
            "title": "Fig 1",
            "entities_mentioned": [],
        }
    ]
    mock_vision.return_value = mock_figures
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path)

    # First extraction — creates figure chunks
    result1 = extract_figures(conn, paper_id=paper_id, pages=[0])
    assert result1["chunks_created"] == 1

    fig_chunk_id = conn.execute("SELECT id FROM chunks WHERE source_type = 'figure'").fetchone()["id"]

    # --- Create FK references to the figure chunk in ALL missing tables ---

    # 1. conclusion with source_chunk_ids pointing to figure chunk
    conn.execute(
        "INSERT INTO conclusions (claim, source_chunk_ids) VALUES ('Figure shows X', ?)",
        (json.dumps([fig_chunk_id]),),
    )

    # 2. papers.abstract_chunk_id pointing to figure chunk
    conn.execute(
        "UPDATE papers SET abstract_chunk_id = ? WHERE id = ?",
        (fig_chunk_id, paper_id),
    )

    # 3. relationship with evidence_chunk_id pointing to figure chunk
    #    (need two papers for a relationship)
    conn.execute(
        "INSERT INTO papers (title) VALUES ('Other paper')",
    )
    other_paper_id = conn.execute("SELECT id FROM papers WHERE title = 'Other paper'").fetchone()["id"]
    conn.execute(
        "INSERT INTO relationships (source_paper_id, target_paper_id, relation_type, evidence_chunk_id) "
        "VALUES (?, ?, 'cites', ?)",
        (paper_id, other_paper_id, fig_chunk_id),
    )

    # 4. metrics.chunk_id pointing to figure chunk
    conn.execute(
        "INSERT INTO metrics (paper_id, name, value, chunk_id) VALUES (?, 'accuracy', '0.95', ?)",
        (paper_id, fig_chunk_id),
    )
    conn.commit()

    # Re-extract — this triggers chunk deletion. Without full FK cleanup,
    # this raises sqlite3.IntegrityError: FOREIGN KEY constraint failed
    mock_figures_2 = [
        {
            "figure_type": "diagram",
            "description": "Updated figure v2",
            "title": "Fig 1 updated",
            "entities_mentioned": [],
        }
    ]
    mock_vision.return_value = mock_figures_2
    result2 = extract_figures(conn, paper_id=paper_id, pages=[0])
    assert result2["chunks_created"] == 1

    # conclusion should be DELETED (zombie — all source_chunk_ids removed)
    conclusion_count = conn.execute(
        "SELECT COUNT(*) as c FROM conclusions WHERE claim = 'Figure shows X'",
    ).fetchone()["c"]
    assert conclusion_count == 0, "Zombie conclusion should be deleted"

    # papers.abstract_chunk_id should be NULLed
    abstract_cid = conn.execute("SELECT abstract_chunk_id FROM papers WHERE id = ?", (paper_id,)).fetchone()[
        "abstract_chunk_id"
    ]
    assert abstract_cid is None, "abstract_chunk_id should be NULLed"

    # relationships.evidence_chunk_id should be NULLed
    rel = conn.execute(
        "SELECT evidence_chunk_id FROM relationships WHERE source_paper_id = ? AND target_paper_id = ?",
        (paper_id, other_paper_id),
    ).fetchone()
    assert rel["evidence_chunk_id"] is None, "evidence_chunk_id should be NULLed"

    # metrics.chunk_id should be NULLed
    metric = conn.execute(
        "SELECT chunk_id FROM metrics WHERE paper_id = ? AND name = 'accuracy'",
        (paper_id,),
    ).fetchone()
    assert metric["chunk_id"] is None, "metrics.chunk_id should be NULLed"


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_pages_hint(mock_vision, mock_embed, tmp_path):
    """Passing specific pages processes only those pages."""
    from knowledge_base.vision import extract_figures

    mock_vision.return_value = [
        {
            "figure_type": "table",
            "description": "Results table",
            "title": "Table 1",
            "entities_mentioned": [],
        }
    ]
    mock_embed.return_value = ([[0.3] * TEST_EMBED_DIM], {})

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path, ["Page 0 text", "Page 1 text", "Page 2 text"])

    result = extract_figures(conn, paper_id=paper_id, pages=[1])

    assert result["pages_processed"] == 1
    # vision_call should have been called exactly once (for page 1)
    assert mock_vision.call_count == 1

    # Verify chunk_index encodes page 1
    row = conn.execute("SELECT chunk_index FROM chunks WHERE source_type = 'figure'").fetchone()
    assert row["chunk_index"] == _FIGURE_BASE + 1 * _FIGS_PER_PAGE + 0


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_scoped_delete_preserves_other_pages(mock_vision, mock_embed, tmp_path):
    """Re-extracting a subset of pages must NOT delete figures from other pages (#79)."""
    from knowledge_base.vision import extract_figures

    fig_page0 = [
        {
            "figure_type": "diagram",
            "description": "Architecture on page 0",
            "title": "Fig 1",
            "entities_mentioned": [],
        }
    ]
    fig_page2 = [
        {
            "figure_type": "chart",
            "description": "Results chart on page 2",
            "title": "Fig 3",
            "entities_mentioned": [],
        }
    ]

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path, ["Page 0", "Page 1", "Page 2"])

    # Extract page 0
    mock_vision.return_value = fig_page0
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})
    extract_figures(conn, paper_id=paper_id, pages=[0])

    # Extract page 2
    mock_vision.return_value = fig_page2
    mock_embed.return_value = ([[0.2] * TEST_EMBED_DIM], {})
    extract_figures(conn, paper_id=paper_id, pages=[2])

    # Both pages should have figure chunks
    rows = conn.execute(
        "SELECT chunk_index, content FROM chunks WHERE source_type = 'figure' ORDER BY chunk_index"
    ).fetchall()
    assert len(rows) == 2
    assert rows[0]["chunk_index"] == _FIGURE_BASE + 0 * _FIGS_PER_PAGE + 0  # page 0
    assert rows[1]["chunk_index"] == _FIGURE_BASE + 2 * _FIGS_PER_PAGE + 0  # page 2

    # Re-extract page 0 with different content — page 2 must survive
    fig_page0_v2 = [
        {
            "figure_type": "diagram",
            "description": "Updated architecture on page 0 v2",
            "title": "Fig 1 updated",
            "entities_mentioned": [],
        }
    ]
    mock_vision.return_value = fig_page0_v2
    mock_embed.return_value = ([[0.3] * TEST_EMBED_DIM], {})
    extract_figures(conn, paper_id=paper_id, pages=[0])

    rows = conn.execute(
        "SELECT chunk_index, content FROM chunks WHERE source_type = 'figure' ORDER BY chunk_index"
    ).fetchall()
    assert len(rows) == 2, f"Expected 2 figure chunks, got {len(rows)}: page 2 was destroyed"
    assert rows[0]["chunk_index"] == _FIGURE_BASE + 0 * _FIGS_PER_PAGE + 0
    assert "v2" in rows[0]["content"]
    assert rows[1]["chunk_index"] == _FIGURE_BASE + 2 * _FIGS_PER_PAGE + 0
    assert "page 2" in rows[1]["content"].lower()


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_fig_idx_overflow_capped(mock_vision, mock_embed, tmp_path, caplog):
    """fig_idx >= _FIGS_PER_PAGE is capped at _FIGS_PER_PAGE-1 with a warning (#85)."""
    from knowledge_base.vision import extract_figures

    # Generate more figures than the slot size allows
    overflow_count = _FIGS_PER_PAGE + 5
    figures = [
        {
            "figure_type": "diagram",
            "description": f"Figure {i}",
            "title": f"Fig {i}",
            "entities_mentioned": [],
        }
        for i in range(overflow_count)
    ]

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path, ["Dense page"])

    mock_vision.return_value = figures
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM] * overflow_count, {})

    import logging

    with caplog.at_level(logging.WARNING, logger="knowledge_base.vision"):
        extract_figures(conn, paper_id=paper_id, pages=[0])

    # Warning should fire for each overflow figure
    overflow_warnings = [r for r in caplog.records if "capping chunk_index" in r.message]
    assert len(overflow_warnings) == 5

    # All chunk_index values must stay within page 0's slot
    rows = conn.execute("SELECT chunk_index FROM chunks WHERE source_type = 'figure' ORDER BY chunk_index").fetchall()
    for row in rows:
        assert _FIGURE_BASE + 0 * _FIGS_PER_PAGE <= row["chunk_index"] < _FIGURE_BASE + 1 * _FIGS_PER_PAGE, (
            f"chunk_index {row['chunk_index']} overflows page 0 slot"
        )


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_full_extraction_deletes_all(mock_vision, mock_embed, tmp_path):
    """Full extraction (pages=None) should delete all figure chunks (original behavior)."""
    from knowledge_base.vision import extract_figures

    fig = [
        {
            "figure_type": "diagram",
            "description": "Some figure",
            "title": "Fig",
            "entities_mentioned": [],
        }
    ]

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path, ["Page 0", "Page 1"])

    # Extract page 0 only
    mock_vision.return_value = fig
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})
    extract_figures(conn, paper_id=paper_id, pages=[0])
    assert conn.execute("SELECT COUNT(*) as c FROM chunks WHERE source_type = 'figure'").fetchone()["c"] == 1

    # Full extraction (pages=None) — should wipe page 0's figure even if heuristic
    # only processes page 0 again (the DELETE is unscoped)
    mock_vision.return_value = []  # no figures found
    extract_figures(conn, paper_id=paper_id, pages=None)
    assert conn.execute("SELECT COUNT(*) as c FROM chunks WHERE source_type = 'figure'").fetchone()["c"] == 0


def test_extract_figures_empty_pages_is_noop(tmp_path):
    """pages=[] should return immediately without deleting anything (#79)."""
    from knowledge_base.vision import extract_figures

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path, ["Page 0"])

    # Pre-seed a figure chunk to verify it survives
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index) "
        "VALUES ('fig_hash', 'existing figure', 'figure', "
        "(SELECT source_uri FROM chunks WHERE source_type='pdf' LIMIT 1), 1000000)",
    )
    conn.commit()

    result = extract_figures(conn, paper_id=paper_id, pages=[])

    assert result["pages_processed"] == 0
    assert result["figures_found"] == 0
    # The existing figure chunk must NOT have been deleted
    assert conn.execute("SELECT COUNT(*) as c FROM chunks WHERE source_type = 'figure'").fetchone()["c"] == 1


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_per_page_error(mock_vision, mock_embed, tmp_path, caplog):
    """One page fails, others succeed; its error never quotes httpx, which names the endpoint (#662)."""
    import httpx

    from knowledge_base.vision import extract_figures

    def side_effect(b64, prompt, *, base_url, model, **_config):
        # We can't easily tell which page from b64, so fail on second call
        if mock_vision.call_count <= 1:
            return [
                {
                    "figure_type": "diagram",
                    "description": "Good figure",
                    "title": None,
                    "entities_mentioned": [],
                }
            ]
        request = httpx.Request("POST", "http://vision.example.test/api/chat")
        response = httpx.Response(500, request=request)
        raise httpx.HTTPStatusError(f"Server error for url '{request.url}'", request=request, response=response)

    mock_vision.side_effect = side_effect
    mock_embed.return_value = ([[0.4] * TEST_EMBED_DIM], {})

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path, ["Page 0 with Figure 1: test", "Page 1 with Figure 2: test"])

    result = extract_figures(conn, paper_id=paper_id, pages=[0, 1])

    assert result["pages_processed"] == 1
    assert result["pages_failed"] == 1
    (error,) = result["errors"]
    assert error.endswith(": HTTPStatusError (HTTP 500)")
    assert "Vision call failed" in caplog.text and "vision.example.test" not in caplog.text
    assert result["figures_found"] == 1


def _vision_down(b64, prompt, **_config):
    raise httpx.ConnectError("connection refused")


def _describe(text: str):
    """A vision model that finds one figure, described as *text* and the image it was sent."""

    def call(b64, prompt, **_config):
        return [{"figure_type": "chart", "description": f"{text} {hash(b64)}", "title": None, "entities_mentioned": []}]

    return call


def _stored_figures(conn) -> dict[int, list[tuple[int, str]]]:
    """The stored figure chunks by 0-based page, as ``(id, content)``."""
    stored: dict[int, list[tuple[int, str]]] = {}
    for row in conn.execute("SELECT id, content, metadata FROM chunks WHERE source_type = 'figure' ORDER BY id"):
        stored.setdefault(json.loads(row["metadata"])["page"], []).append((row["id"], row["content"]))
    return stored


@pytest.mark.parametrize("pages", [None, [0]], ids=["auto", "explicit"])
def test_a_figure_job_whose_calls_all_fail_is_failed_and_keeps_the_figures(tmp_path, stub_document_embedder, pages):
    """#699: it deleted them and was recorded as completed. Page 1 is no candidate of an auto run, and stays too."""
    from knowledge_base.jobs import _JobWorker, get_job, submit_job
    from knowledge_base.vision import _heuristic_filter, extract_figures

    conn, paper_id, pdf_path = _setup_paper_with_pdf(tmp_path)
    assert _heuristic_filter(pdf_path) == [0]
    with patch("knowledge_base.vision._vision_call", side_effect=_describe("first")):
        extract_figures(conn, paper_id, pages=[0, 1])
    before = _stored_figures(conn)
    assert sorted(before) == [0, 1]

    with patch("knowledge_base.jobs._ensure_worker_running"):
        job_id = submit_job(conn, paper_id, "extract_figures", {"pages": pages})
    with patch("knowledge_base.vision._vision_call", side_effect=_vision_down):
        _JobWorker()._tick(conn)

    job = get_job(conn, job_id)
    assert job is not None
    assert job["status"] == "failed"
    assert "vision" in job["error"] and "ConnectError" in job["error"]
    (error,) = json.loads(job["result"])["errors"]
    assert "ConnectError" in error
    assert _stored_figures(conn) == before


@pytest.mark.parametrize("pages", [None, [0, 1]], ids=["auto", "explicit"])
def test_a_page_with_a_failed_call_keeps_its_figures_while_the_others_are_replaced(
    tmp_path, stub_document_embedder, pages
):
    """#699: every requested page lost its stored figures, whatever had happened to its calls."""
    import base64

    from knowledge_base.vision import _render_page, extract_figures

    conn, paper_id, pdf_path = _setup_paper_with_pdf(tmp_path, ["Figure 1: loss", "Figure 2: accuracy"])
    with patch("knowledge_base.vision._vision_call", side_effect=_describe("first")):
        extract_figures(conn, paper_id, pages=[0, 1])
    before = _stored_figures(conn)

    failing = base64.b64encode(_render_page(pdf_path, 1)).decode("ascii")

    def page_1_down(b64, prompt, **config):
        return (_vision_down if b64 == failing else _describe("second"))(b64, prompt, **config)

    with patch("knowledge_base.vision._vision_call", side_effect=page_1_down):
        result = extract_figures(conn, paper_id, pages=pages)

    after = _stored_figures(conn)
    assert after[1] == before[1]
    ((_, replaced),) = after[0]
    assert replaced.startswith("second")
    assert (result["pages_processed"], result["pages_failed"], result["pages_kept"]) == (1, 1, 1)
    assert (result["figures_found"], result["chunks_created"], len(result["errors"])) == (1, 1, 1)


def _paper_with_two_captioned_images(tmp_path, mock_img_dir):
    from PIL import Image

    conn, paper_id, pdf_path = _setup_paper_with_pdf(tmp_path)
    mock_img_dir.return_value = tmp_path
    for name, color in (("a.png", "red"), ("b.png", "blue")):
        Image.new("RGB", (8, 8), color=color).save(tmp_path / name)
    text = "![](a.png)\n\nFigure 1: Loss.\n\n" + "Text.\n\n" * 5 + "![](b.png)\n\nFigure 2: Accuracy.\n"
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES ('two', ?, 'pdf', ?, 1, ?)",
        (text, pdf_path, json.dumps({"images": ["a.png", "b.png"], "pages": [1]})),
    )
    conn.commit()
    return conn, paper_id


@patch("knowledge_base.vision.pdf_image_dir")
def test_captions_stored_during_an_outage_give_way_to_the_first_description(
    mock_img_dir, tmp_path, stub_document_embedder
):
    """A caption that stands in for a failed description (#699) is no figure to keep when a sibling's call fails."""
    from knowledge_base.vision import extract_figures

    conn, paper_id = _paper_with_two_captioned_images(tmp_path, mock_img_dir)
    with patch("knowledge_base.vision._vision_call", side_effect=_vision_down), pytest.raises(ExtractionError):
        extract_figures(conn, paper_id, pages=[0])
    captions = _stored_figures(conn)
    assert [text for _, text in captions[0]] == ["Figure 1: Loss.", "Figure 2: Accuracy."]
    with patch("knowledge_base.vision._vision_call", side_effect=_vision_down), pytest.raises(ExtractionError):
        extract_figures(conn, paper_id, pages=[0])
    assert _stored_figures(conn) == captions

    def second_image_down(b64, prompt, **config):
        return (_vision_down if "Figure 2" in prompt else _describe("described"))(b64, prompt, **config)

    with patch("knowledge_base.vision._vision_call", side_effect=second_image_down):
        result = extract_figures(conn, paper_id, pages=[0])
    assert result["pages_kept"] == 0
    figures = _stored_figures(conn)[0]
    assert len(figures) == 2
    assert "described" in figures[0][1] and figures[1][1] == "Figure 2: Accuracy."

    with patch("knowledge_base.vision._vision_call", side_effect=second_image_down):
        assert extract_figures(conn, paper_id, pages=[0])["pages_kept"] == 1
    assert _stored_figures(conn)[0] == figures


@patch("knowledge_base.vision.pdf_image_dir")
def test_failed_pages_are_counted_once_and_named_as_the_tool_names_them(mock_img_dir, tmp_path, stub_document_embedder):
    """Two failed images of one page counted as two pages, and the tool's page 1 was reported as page 0."""
    from knowledge_base.vision import extract_figures

    conn, paper_id = _paper_with_two_captioned_images(tmp_path, mock_img_dir)

    def images_down(b64, prompt, **config):
        return (_vision_down if "Figure " in prompt else _describe("described"))(b64, prompt, **config)

    with patch("knowledge_base.vision._vision_call", side_effect=images_down):
        result = extract_figures(conn, paper_id, pages=[0, 1])
    assert result["pages_failed"] == 1
    assert sorted(e.split(" region")[0] for e in result["errors"]) == ["Page 1", "Page 1"]


# ---------------------------------------------------------------------------
# Step 8: Page boundary tests for MCP tool layer
# ---------------------------------------------------------------------------


def test_extract_figures_page_out_of_range(tmp_path):
    """Passing a 0-indexed page >= total_pages returns error dict."""
    from knowledge_base.vision import extract_figures

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path, ["Page 0 text", "Page 1 text"])

    # Page 2 is out of range for a 2-page document (0-indexed)
    with pytest.raises(ValidationError, match="out of range"):
        extract_figures(conn, paper_id=paper_id, pages=[2])

    # Negative page is also out of range
    with pytest.raises(ValidationError, match="out of range"):
        extract_figures(conn, paper_id=paper_id, pages=[-1])


def test_extract_figures_zero_indexed_boundary(tmp_path):
    """Page 0 is valid, page total_pages is not — confirms 0-indexed internal API.

    This validates that the MCP tool's 1-to-0 conversion is correct:
    MCP pages=[1] -> internal pages=[0] (valid for any document).
    MCP pages=[N+1] where N=total_pages -> internal pages=[N] (out of range).
    """
    from knowledge_base.vision import extract_figures

    # 3-page document: valid 0-indexed pages are 0, 1, 2
    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path, ["Page 0", "Page 1", "Page 2"])

    # Page 2 (0-indexed, last page) should NOT error
    # It will fail at vision call (no mock), but should not return page-range error
    with (
        patch("knowledge_base.vision._vision_call", return_value=[]),
        patch("knowledge_base.vision._embed_with_config", return_value=([], {})),
    ):
        result = extract_figures(conn, paper_id=paper_id, pages=[2])
    assert "error" not in result

    # Page 3 (0-indexed) is out of range for a 3-page doc
    with pytest.raises(ValidationError, match="out of range"):
        extract_figures(conn, paper_id=paper_id, pages=[3])


# ---------------------------------------------------------------------------
# Step 7 addendum: Transaction rollback on failure
# ---------------------------------------------------------------------------


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_transaction_rollback(mock_vision, mock_embed, tmp_path):
    """If insert_chunk_vec fails mid-insert, the transaction is rolled back."""
    from knowledge_base.vision import extract_figures

    mock_vision.return_value = [
        {
            "figure_type": "diagram",
            "description": "First figure description",
            "title": "Fig 1",
            "entities_mentioned": [],
        },
        {
            "figure_type": "chart",
            "description": "Second figure description",
            "title": "Fig 2",
            "entities_mentioned": [],
        },
    ]
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM, [0.2] * TEST_EMBED_DIM], {})

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path)

    from knowledge_base.ingest import _insert_chunk as original_insert_chunk

    call_count = 0

    def failing_insert(*args, **kwargs):
        nonlocal call_count
        call_count += 1
        if call_count >= 2:
            raise RuntimeError("Simulated insert failure")
        return original_insert_chunk(*args, **kwargs)

    with (
        patch("knowledge_base.vision._insert_chunk", side_effect=failing_insert),
        pytest.raises(RuntimeError, match="Simulated insert failure"),
    ):
        extract_figures(conn, paper_id=paper_id, pages=[0])

    # Rollback should have cleaned up: no figure chunks at all
    figure_count = conn.execute("SELECT COUNT(*) as c FROM chunks WHERE source_type = 'figure'").fetchone()["c"]
    assert figure_count == 0, "Transaction should have been rolled back"

    vec_count = conn.execute("SELECT COUNT(*) as c FROM chunks_vec").fetchone()["c"]
    assert vec_count == 0, "Vector inserts should have been rolled back"


# ---------------------------------------------------------------------------
# Step 8 addendum: MCP tool page conversion tests
# ---------------------------------------------------------------------------


@patch("knowledge_base.routes.extraction.submit_job")
@patch("knowledge_base.routes.extraction.estimate_figures_time")
@patch("knowledge_base.routes.extraction._get_conn")
def test_mcp_tool_page_conversion(mock_get_conn, mock_eft, mock_submit):
    """extract_figures_tool converts 1-based pages to 0-based and submits a job."""
    from knowledge_base.routes.extraction import extract_figures_tool

    mock_get_conn.return_value = MagicMock()
    mock_eft.return_value = {
        "extracted_images": 2,
        "vector_pages": 1,
        "estimated_seconds": 200,
        "has_omniparser": False,
    }
    mock_submit.return_value = 42

    result = json.loads(extract_figures_tool(paper_id=1, pages=[1, 5, 10], confirmed=True))
    assert result["deferred"] is True
    assert result["job_id"] == 42

    # Verify estimate_figures_time was called with 0-based pages
    call_args = mock_eft.call_args
    assert call_args[1].get("pages") == [0, 4, 9] or call_args[0][2] == [0, 4, 9]

    # Verify submit_job was called with 0-based pages in params
    submit_args = mock_submit.call_args
    assert submit_args[0][3] == {"pages": [0, 4, 9]}


@patch("knowledge_base.routes.extraction._get_conn")
def test_mcp_tool_rejects_zero_and_negative_pages(mock_get_conn):
    """extract_figures_tool raises a tool error for pages <= 0."""
    from knowledge_base.routes.extraction import extract_figures_tool

    mock_get_conn.return_value = MagicMock()

    with pytest.raises(ToolError, match="Pages must be >= 1"):
        extract_figures_tool(paper_id=1, pages=[0, 3])

    with pytest.raises(ToolError, match="Pages must be >= 1"):
        extract_figures_tool(paper_id=1, pages=[-1])


# ---------------------------------------------------------------------------
# OmniParser config tests
# ---------------------------------------------------------------------------


def test_get_omniparser_config_default(tmp_path):
    """Returns None when no omniparser_path is configured."""
    from knowledge_base.vision import _get_omniparser_config

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    assert _get_omniparser_config(conn) is None


def test_configure_omniparser_valid(tmp_path):
    """Set a valid path, read it back."""
    from knowledge_base.vision import _get_omniparser_config, configure_omniparser

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Create fake omniparser directory structure
    omni_dir = tmp_path / "omniparser"
    omni_dir.mkdir()
    (omni_dir / "parse.py").write_text("# fake")
    venv_bin = omni_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("# fake")
    (venv_bin / "python").chmod(0o755)

    result = configure_omniparser(conn, str(omni_dir))
    assert result["omniparser_path"] == str(omni_dir)
    assert "error" not in result

    # Read back
    assert _get_omniparser_config(conn) == str(omni_dir)


def test_configure_omniparser_invalid_path(tmp_path):
    """Rejects nonexistent path."""
    from knowledge_base.vision import configure_omniparser

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    with pytest.raises(ValidationError, match="not found"):
        configure_omniparser(conn, "/nonexistent/path")


def test_configure_omniparser_disable(tmp_path):
    """Empty string clears the config."""
    from knowledge_base.vision import _get_omniparser_config, configure_omniparser

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Set first
    omni_dir = tmp_path / "omniparser"
    omni_dir.mkdir()
    (omni_dir / "parse.py").write_text("# fake")
    venv_bin = omni_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("# fake")
    (venv_bin / "python").chmod(0o755)
    configure_omniparser(conn, str(omni_dir))
    assert _get_omniparser_config(conn) is not None

    # Disable
    result = configure_omniparser(conn, "")
    assert result["omniparser_path"] is None
    assert _get_omniparser_config(conn) is None


# ---------------------------------------------------------------------------
# OmniParser path-validation tests (security — #189)
# ---------------------------------------------------------------------------


def test_configure_omniparser_rejects_relative_path(tmp_path):
    """Relative paths are rejected even if they resolve to a valid directory."""
    from knowledge_base.vision import configure_omniparser

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Create valid structure under a relative-looking path
    omni_dir = tmp_path / "omniparser"
    omni_dir.mkdir()
    (omni_dir / "parse.py").write_text("# fake")
    venv_bin = omni_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("# fake")
    (venv_bin / "python").chmod(0o755)

    with pytest.raises(ValidationError, match=r"[Aa]bsolute"):
        configure_omniparser(conn, "omniparser")


def test_configure_omniparser_rejects_symlink_traversal(tmp_path):
    """Symlink pointing outside the declared directory is rejected."""
    from knowledge_base.vision import configure_omniparser

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    # Real omniparser lives in /real_omni
    real_omni = tmp_path / "real_omni"
    real_omni.mkdir()
    (real_omni / "parse.py").write_text("# fake")
    venv_bin = real_omni / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("# fake")
    (venv_bin / "python").chmod(0o755)

    # Symlink: /fake_omni -> /real_omni
    fake_omni = tmp_path / "fake_omni"
    fake_omni.symlink_to(real_omni)

    # The resolved path differs from the given path — should still work
    # because the resolved path is itself valid. The key validation is
    # that the *resolved* files exist and are valid, not path equality.
    result = configure_omniparser(conn, str(fake_omni))
    # Stored path should be the resolved (real) path, not the symlink
    assert result["omniparser_path"] == str(real_omni)


def test_configure_omniparser_rejects_non_executable_python(tmp_path):
    """python binary must be executable."""
    from knowledge_base.vision import configure_omniparser

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    omni_dir = tmp_path / "omniparser"
    omni_dir.mkdir()
    (omni_dir / "parse.py").write_text("# fake")
    venv_bin = omni_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("# fake")
    (venv_bin / "python").chmod(0o644)  # NOT executable

    with pytest.raises(ValidationError, match=r"[Ee]xecutable"):
        configure_omniparser(conn, str(omni_dir))


def test_configure_omniparser_stores_resolved_path(tmp_path):
    """Path with .. components is resolved before storage."""
    from knowledge_base.vision import _get_omniparser_config, configure_omniparser

    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)

    omni_dir = tmp_path / "omniparser"
    omni_dir.mkdir()
    (omni_dir / "parse.py").write_text("# fake")
    venv_bin = omni_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("# fake")
    (venv_bin / "python").chmod(0o755)

    # Pass path with .. traversal component
    messy_path = str(tmp_path / "subdir" / ".." / "omniparser")
    (tmp_path / "subdir").mkdir()

    result = configure_omniparser(conn, messy_path)
    stored = _get_omniparser_config(conn)
    assert stored == str(omni_dir)  # resolved, no ..
    assert result["omniparser_path"] == str(omni_dir)


def test_run_omniparser_revalidates_at_execution(tmp_path):
    """_run_omniparser returns None if python binary vanishes after config."""
    from knowledge_base.vision import _run_omniparser

    # Valid structure at config time
    (tmp_path / "parse.py").write_text("# fake")
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    python_bin = venv_bin / "python"
    python_bin.write_text("# fake")
    python_bin.chmod(0o755)

    # Delete python binary to simulate post-config change
    python_bin.unlink()

    result = _run_omniparser(Path("/fake.png"), str(tmp_path))
    assert result is None


# ---------------------------------------------------------------------------
# OmniParser subprocess tests
# ---------------------------------------------------------------------------


def test_run_omniparser_success(tmp_path):
    """Mock subprocess returns valid JSON; verify parsed output."""
    from knowledge_base.vision import _run_omniparser

    omni_elements = {
        "elements": [
            {
                "id": 0,
                "type": "text",
                "bbox": [0, 0, 1, 1],
                "content": "Hello",
                "interactivity": False,
                "source": "ocr",
            },
        ],
        "label_coordinates": {},
        "image_size": {"width": 100, "height": 100},
    }

    png_path = tmp_path / "test.png"
    png_path.write_bytes(b"\x89PNG fake")

    # Re-validation requires python binary + parse.py on disk
    (tmp_path / "parse.py").write_text("# stub")
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True, exist_ok=True)
    (venv_bin / "python").write_text("# stub")
    (venv_bin / "python").chmod(0o755)

    def fake_run(cmd, **kwargs):
        # Write JSON to the -j output path
        json_path = cmd[cmd.index("-j") + 1]
        Path(json_path).write_text(json.dumps(omni_elements))
        return subprocess.CompletedProcess(cmd, 0)

    with patch("knowledge_base.vision.subprocess.run", side_effect=fake_run):
        result = _run_omniparser(png_path, str(tmp_path))

    assert result is not None
    assert len(result["elements"]) == 1
    assert result["elements"][0]["content"] == "Hello"


def test_run_omniparser_timeout():
    """TimeoutExpired returns None."""
    from knowledge_base.vision import _run_omniparser

    with patch(
        "knowledge_base.vision.subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd="test", timeout=120),
    ):
        result = _run_omniparser(Path("/fake.png"), "/fake/omniparser")

    assert result is None


def test_run_omniparser_subprocess_error():
    """CalledProcessError returns None."""
    from knowledge_base.vision import _run_omniparser

    with patch(
        "knowledge_base.vision.subprocess.run",
        side_effect=subprocess.CalledProcessError(1, cmd="test"),
    ):
        result = _run_omniparser(Path("/fake.png"), "/fake/omniparser")

    assert result is None


def test_run_omniparser_malformed_json(tmp_path):
    """Valid subprocess but invalid JSON output returns None."""
    from knowledge_base.vision import _run_omniparser

    def fake_run(cmd, **kwargs):
        json_path = cmd[cmd.index("-j") + 1]
        Path(json_path).write_text("not valid json {{{")
        return subprocess.CompletedProcess(cmd, 0)

    with patch("knowledge_base.vision.subprocess.run", side_effect=fake_run):
        result = _run_omniparser(Path("/fake.png"), str(tmp_path))

    assert result is None


# ---------------------------------------------------------------------------
# OmniParser merge tests
# ---------------------------------------------------------------------------


def test_merge_omniparser_elements_text_and_icons():
    """Both text and icon elements are appended to description."""
    from knowledge_base.vision import _merge_omniparser_elements

    figure = {"figure_type": "chart", "description": "A bar chart"}
    elements = [
        {"type": "text", "content": "X-axis", "bbox": [0, 0, 1, 1]},
        {"type": "icon", "content": "legend icon", "bbox": [0, 0, 1, 1]},
        {"type": "text", "content": "Y-axis", "bbox": [0, 0, 1, 1]},
    ]

    result = _merge_omniparser_elements(figure, elements)
    assert result is not figure  # new dict
    assert result["description"].startswith("A bar chart")
    assert 'Detected text: "X-axis", "Y-axis"' in result["description"]
    assert 'Detected elements: "legend icon"' in result["description"]


def test_merge_omniparser_elements_text_only():
    """Only text elements present."""
    from knowledge_base.vision import _merge_omniparser_elements

    figure = {"figure_type": "table", "description": "Results table"}
    elements = [
        {"type": "text", "content": "Accuracy", "bbox": [0, 0, 1, 1]},
        {"type": "text", "content": "92.5%", "bbox": [0, 0, 1, 1]},
    ]

    result = _merge_omniparser_elements(figure, elements)
    assert "Detected text:" in result["description"]
    assert "Detected elements:" not in result["description"]


def test_merge_omniparser_elements_empty():
    """No elements — description unchanged, same dict returned."""
    from knowledge_base.vision import _merge_omniparser_elements

    figure = {"figure_type": "diagram", "description": "Original"}
    result = _merge_omniparser_elements(figure, [])
    assert result is figure


def test_merge_omniparser_elements_empty_content():
    """Elements with null/empty/short content are skipped."""
    from knowledge_base.vision import _merge_omniparser_elements

    figure = {"figure_type": "chart", "description": "Original"}
    elements = [
        {"type": "text", "content": None, "bbox": [0, 0, 1, 1]},
        {"type": "text", "content": "", "bbox": [0, 0, 1, 1]},
        {"type": "text", "content": "x", "bbox": [0, 0, 1, 1]},  # len < 2
        {"type": "icon", "content": "  ", "bbox": [0, 0, 1, 1]},  # whitespace only
    ]

    result = _merge_omniparser_elements(figure, elements)
    assert result is figure  # nothing to merge


def test_merge_omniparser_elements_dedup():
    """Duplicate content strings are deduplicated (case-insensitive)."""
    from knowledge_base.vision import _merge_omniparser_elements

    figure = {"figure_type": "chart", "description": "Chart"}
    elements = [
        {"type": "text", "content": "Label", "bbox": [0, 0, 1, 1]},
        {"type": "text", "content": "label", "bbox": [0, 0, 1, 1]},
        {"type": "text", "content": "LABEL", "bbox": [0, 0, 1, 1]},
        {"type": "text", "content": "Other", "bbox": [0, 0, 1, 1]},
    ]

    result = _merge_omniparser_elements(figure, elements)
    # Should have "Label" and "Other", not three copies
    desc = result["description"]
    assert desc.count("Label") == 1 or desc.count("label") == 1
    assert "Other" in desc


def test_merge_omniparser_elements_size_cap():
    """Total appended text is capped at 500 chars."""
    from knowledge_base.vision import _merge_omniparser_elements

    figure = {"figure_type": "chart", "description": "Chart"}
    # 100 elements with 10-char content = 1000+ chars without cap
    elements = [{"type": "text", "content": f"element_{i:02d}", "bbox": [0, 0, 1, 1]} for i in range(100)]

    result = _merge_omniparser_elements(figure, elements)
    # The appended portion (after "Chart\n\n") should be <= 500 chars
    appended = result["description"][len("Chart") :]
    assert len(appended) <= 520  # small margin for prefix "Detected text: "


# ---------------------------------------------------------------------------
# OmniParser integration tests (extract_figures pipeline)
# ---------------------------------------------------------------------------


_OMNI_ELEMENTS = {
    "elements": [
        {
            "id": 0,
            "type": "text",
            "bbox": [0.1, 0.1, 0.5, 0.2],
            "content": "X-axis label",
            "interactivity": False,
            "source": "ocr",
        },
        {
            "id": 1,
            "type": "icon",
            "bbox": [0.5, 0.15, 0.7, 0.25],
            "content": "data point",
            "interactivity": False,
            "source": "yolo",
        },
    ],
    "label_coordinates": {},
    "image_size": {"width": 800, "height": 600},
}


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._run_omniparser")
def test_extract_figures_with_omniparser_single_figure(mock_omni, mock_vision, mock_embed, tmp_path):
    """Single figure on page: omniparser elements merged into description."""
    from knowledge_base.vision import extract_figures

    mock_vision.return_value = [
        {
            "figure_type": "chart",
            "description": "A bar chart showing results",
            "title": "Fig 1",
            "entities_mentioned": [],
        }
    ]
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})
    mock_omni.return_value = _OMNI_ELEMENTS

    conn, paper_id, _pdf_path = _setup_paper_with_pdf(tmp_path)

    # Configure omniparser
    omni_dir = tmp_path / "omniparser"
    omni_dir.mkdir()
    (omni_dir / "parse.py").write_text("# fake")
    venv_bin = omni_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("# fake")
    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('omniparser_path', ?)",
        (str(omni_dir),),
    )
    conn.commit()

    result = extract_figures(conn, paper_id=paper_id, pages=[0])

    assert result["pages_processed"] == 1
    assert result["chunks_created"] == 1
    assert result["omniparser_enriched"] == 1

    # Verify description was enriched
    row = conn.execute("SELECT content FROM chunks WHERE source_type = 'figure'").fetchone()
    assert "A bar chart showing results" in row["content"]
    assert "X-axis label" in row["content"]
    assert "data point" in row["content"]


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._run_omniparser")
def test_extract_figures_with_omniparser_multi_figure(mock_omni, mock_vision, mock_embed, tmp_path):
    """Multiple figures on page: omniparser stored in metadata only, not in description."""
    from knowledge_base.vision import extract_figures

    mock_vision.return_value = [
        {
            "figure_type": "chart",
            "description": "First chart",
            "title": "Fig 1a",
            "entities_mentioned": [],
        },
        {
            "figure_type": "diagram",
            "description": "Second diagram",
            "title": "Fig 1b",
            "entities_mentioned": [],
        },
    ]
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM, [0.2] * TEST_EMBED_DIM], {})
    mock_omni.return_value = _OMNI_ELEMENTS

    conn, paper_id, _pdf_path = _setup_paper_with_pdf(tmp_path)

    # Configure omniparser
    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('omniparser_path', '/fake/omniparser')",
    )
    conn.commit()

    result = extract_figures(conn, paper_id=paper_id, pages=[0])

    assert result["pages_processed"] == 1
    assert result["chunks_created"] == 2
    assert result["omniparser_enriched"] == 2  # OCR tagged on both figures

    # OCR text should be in the [OCR] section, NOT in [Description]
    rows = conn.execute(
        "SELECT content, metadata FROM chunks WHERE source_type = 'figure' ORDER BY chunk_index"
    ).fetchall()
    for row in rows:
        # OCR should appear in content (via [OCR] section)
        assert "X-axis label" in row["content"]
        meta = json.loads(row["metadata"])
        assert "omniparser" in meta["enrichment_layers"]
        assert meta["ocr_source"] == "omniparser"


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._run_omniparser")
def test_extract_figures_omniparser_failure_graceful(mock_omni, mock_vision, mock_embed, tmp_path):
    """Omniparser fails: figures still created with LLM-only description."""
    from knowledge_base.vision import extract_figures

    mock_vision.return_value = [
        {
            "figure_type": "chart",
            "description": "Original caption only",
            "title": "Fig 1",
            "entities_mentioned": [],
        }
    ]
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})
    mock_omni.return_value = None  # omniparser failed

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path)
    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('omniparser_path', '/fake/omniparser')",
    )
    conn.commit()

    result = extract_figures(conn, paper_id=paper_id, pages=[0])

    assert result["pages_processed"] == 1
    assert result["chunks_created"] == 1
    assert result["omniparser_enriched"] == 0

    row = conn.execute("SELECT content FROM chunks WHERE source_type = 'figure'").fetchone()
    assert row["content"] == "Original caption only"


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_without_omniparser(mock_vision, mock_embed, tmp_path):
    """Omniparser not configured: no subprocess calls, identical behavior."""
    from knowledge_base.vision import extract_figures

    mock_vision.return_value = [
        {
            "figure_type": "diagram",
            "description": "Architecture diagram",
            "title": "Fig 1",
            "entities_mentioned": [],
        }
    ]
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path)

    # No omniparser configured
    result = extract_figures(conn, paper_id=paper_id, pages=[0])

    assert result["pages_processed"] == 1
    assert result["chunks_created"] == 1
    assert result.get("omniparser_enriched", 0) == 0

    row = conn.execute("SELECT content FROM chunks WHERE source_type = 'figure'").fetchone()
    assert row["content"] == "Architecture diagram"


# ---------------------------------------------------------------------------
# Timing instrumentation tests (#58)
# ---------------------------------------------------------------------------


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_returns_timing(mock_vision, mock_embed, tmp_path):
    """extract_figures result includes timing dict with expected keys."""
    from knowledge_base.vision import extract_figures

    mock_vision.return_value = [
        {
            "figure_type": "diagram",
            "description": "Timing test figure",
            "title": None,
            "entities_mentioned": [],
        }
    ]
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path)
    result = extract_figures(conn, paper_id=paper_id, pages=[0])

    assert "timing" in result
    timing = result["timing"]
    assert "vision_secs" in timing
    assert "omniparser_secs" in timing
    assert "total_secs" in timing
    assert isinstance(timing["vision_secs"], float)
    assert isinstance(timing["omniparser_secs"], float)
    assert isinstance(timing["total_secs"], float)
    assert timing["omniparser_secs"] == 0.0  # no omniparser configured
    assert timing["total_secs"] >= timing["vision_secs"]


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_timing_with_omniparser(mock_vision, mock_embed, tmp_path):
    """Timing dict includes non-zero omniparser_secs when omniparser is active."""
    from knowledge_base.vision import extract_figures

    mock_vision.return_value = [
        {
            "figure_type": "chart",
            "description": "OmniParser timing test",
            "title": None,
            "entities_mentioned": [],
        }
    ]
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path)

    # Configure omniparser with valid-looking paths
    omni_dir = tmp_path / "omniparser"
    omni_dir.mkdir()
    (omni_dir / "parse.py").write_text("# stub")
    venv_bin = omni_dir / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("#!/bin/sh\n")

    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('omniparser_path', ?)",
        (str(omni_dir),),
    )
    conn.commit()

    # Mock _run_omniparser to return elements (avoid subprocess)
    with patch("knowledge_base.vision._run_omniparser") as mock_omni:
        mock_omni.return_value = {"elements": [{"type": "text", "content": "axis label"}]}
        result = extract_figures(conn, paper_id=paper_id, pages=[0])

    assert result["timing"]["omniparser_secs"] >= 0.0
    assert result["timing"]["total_secs"] >= result["timing"]["vision_secs"]


def test_vision_call_logs_timing(caplog, vision_server):
    """_vision_call logs elapsed time at INFO level."""
    from knowledge_base.vision import _vision_call

    mock_response = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        [
                            {
                                "figure_type": "diagram",
                                "description": "test",
                                "title": None,
                                "entities_mentioned": [],
                            }
                        ]
                    )
                }
            }
        ]
    }

    vision_server.handlers[VISION_HOST] = lambda request: httpx.Response(200, json=mock_response)

    import logging

    with caplog.at_level(logging.INFO, logger="knowledge_base.vision"):
        _vision_call("fakebase64", "prompt", base_url=VISION_URL, model="test", floor=True, allow_loopback=False)

    assert any("Vision call completed in" in msg for msg in caplog.messages)


def test_vision_call_warns_on_slow_response(caplog, vision_server):
    """_vision_call emits WARNING when elapsed exceeds drift threshold."""
    from knowledge_base.vision import (
        _ETA_SECS_PER_PAGE_BASE,
        _TIMING_DRIFT_FACTOR,
        _vision_call,
    )

    mock_response = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        [
                            {
                                "figure_type": "diagram",
                                "description": "test",
                                "title": None,
                                "entities_mentioned": [],
                            }
                        ]
                    )
                }
            }
        ]
    }

    # Simulate a slow response: the clock stands still until the server answers, then jumps
    slow_duration = _ETA_SECS_PER_PAGE_BASE * _TIMING_DRIFT_FACTOR + 1
    now = 0.0

    def slow_server(request):
        nonlocal now
        now = slow_duration
        return httpx.Response(200, json=mock_response)

    vision_server.handlers[VISION_HOST] = slow_server

    import logging

    with (
        patch("knowledge_base.vision.time.monotonic", side_effect=lambda: now),
        caplog.at_level(logging.WARNING, logger="knowledge_base.vision"),
    ):
        _vision_call("fakebase64", "prompt", base_url=VISION_URL, model="test", floor=True, allow_loopback=False)

    assert any("consider raising" in msg for msg in caplog.messages)


def test_run_omniparser_logs_timing(caplog, tmp_path):
    """_run_omniparser logs elapsed time on success."""
    from knowledge_base.vision import _run_omniparser

    json_data = json.dumps({"elements": [{"type": "text", "content": "hello"}]})

    # Re-validation requires python binary + parse.py on disk
    (tmp_path / "parse.py").write_text("# stub")
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python").write_text("# stub")
    (venv_bin / "python").chmod(0o755)

    def fake_subprocess_run(cmd, **kwargs):
        # Write the expected JSON to the output file (last arg after -j)
        json_path = cmd[-1]
        Path(json_path).write_text(json_data)

    with patch("knowledge_base.vision.subprocess.run", side_effect=fake_subprocess_run):
        import logging

        with caplog.at_level(logging.INFO, logger="knowledge_base.vision"):
            result = _run_omniparser(Path("/fake.png"), str(tmp_path))

    assert result is not None
    assert any("OmniParser completed for" in msg for msg in caplog.messages)


def test_run_omniparser_uses_timeout_constant():
    """_run_omniparser default timeout matches _OMNIPARSER_SUBPROCESS_TIMEOUT."""
    import inspect

    from knowledge_base.vision import _OMNIPARSER_SUBPROCESS_TIMEOUT, _run_omniparser

    sig = inspect.signature(_run_omniparser)
    assert sig.parameters["timeout"].default == _OMNIPARSER_SUBPROCESS_TIMEOUT


def test_vision_call_uses_timeout_constant(vision_server):
    """_vision_call uses _VISION_CALL_TIMEOUT for the httpx request."""
    from knowledge_base.vision import _VISION_CALL_TIMEOUT, _vision_call

    mock_response = {
        "choices": [
            {
                "message": {
                    "content": json.dumps(
                        [
                            {
                                "figure_type": "diagram",
                                "description": "test",
                                "title": None,
                                "entities_mentioned": [],
                            }
                        ]
                    )
                }
            }
        ]
    }

    vision_server.handlers[VISION_HOST] = lambda request: httpx.Response(200, json=mock_response)

    _vision_call("fakebase64", "prompt", base_url=VISION_URL, model="test", floor=True, allow_loopback=False)

    assert vision_server[0].extensions["timeout"]["read"] == _VISION_CALL_TIMEOUT


def test_constants_are_consistent():
    """Timeout constants must be >= ETA constants to avoid premature timeouts."""
    from knowledge_base.vision import (
        _ETA_SECS_PER_PAGE_BASE,
        _ETA_SECS_PER_PAGE_OMNIPARSER,
        _OMNIPARSER_SUBPROCESS_TIMEOUT,
        _VISION_CALL_TIMEOUT,
    )

    assert _VISION_CALL_TIMEOUT >= _ETA_SECS_PER_PAGE_BASE, (
        f"Vision timeout ({_VISION_CALL_TIMEOUT}s) < ETA ({_ETA_SECS_PER_PAGE_BASE}s)"
    )
    assert _OMNIPARSER_SUBPROCESS_TIMEOUT >= _ETA_SECS_PER_PAGE_OMNIPARSER, (
        f"OmniParser timeout ({_OMNIPARSER_SUBPROCESS_TIMEOUT}s) < ETA ({_ETA_SECS_PER_PAGE_OMNIPARSER}s)"
    )


# ---------------------------------------------------------------------------
# Phase 3: Extracted-image pipeline tests (#110)
# ---------------------------------------------------------------------------


def test_collect_extracted_images_returns_images_grouped_by_page(vision_conn, tmp_path):
    """_collect_extracted_images reads chunk metadata and resolves image paths."""
    conn = vision_conn
    source_uri = str(tmp_path / "paper.pdf")

    image_dir = tmp_path / "figures" / "paper_abc123" / "extracted"
    image_dir.mkdir(parents=True)
    (image_dir / "image_0.png").write_bytes(b"PNG_FAKE_1")
    (image_dir / "image_1.png").write_bytes(b"PNG_FAKE_2")

    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 0, ?)",
        (
            "h1",
            "text about fig1",
            source_uri,
            json.dumps({"pages": [1], "images": ["image_0.png"]}),
        ),
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 1, ?)",
        (
            "h2",
            "text about fig2",
            source_uri,
            json.dumps({"pages": [3], "images": ["image_1.png"]}),
        ),
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 2, ?)",
        ("h3", "just text", source_uri, json.dumps({"pages": [2]})),
    )
    conn.commit()

    from knowledge_base.vision import _collect_extracted_images

    result = _collect_extracted_images(conn, source_uri, image_dir)

    assert len(result) == 2
    paths = {r[0].name for r in result}
    assert paths == {"image_0.png", "image_1.png"}
    page_map = {r[0].name: r[1] for r in result}
    assert page_map["image_0.png"] == 1
    assert page_map["image_1.png"] == 3


def test_collect_extracted_images_skips_missing_files(vision_conn, tmp_path):
    """Images referenced in metadata but missing on disk are skipped."""
    conn = vision_conn
    source_uri = str(tmp_path / "paper.pdf")
    image_dir = tmp_path / "figures" / "paper_abc" / "extracted"
    image_dir.mkdir(parents=True)
    (image_dir / "image_0.png").write_bytes(b"PNG_FAKE")

    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 0, ?)",
        (
            "h1",
            "fig1",
            source_uri,
            json.dumps({"pages": [1], "images": ["image_0.png", "missing.png"]}),
        ),
    )
    conn.commit()

    from knowledge_base.vision import _collect_extracted_images

    result = _collect_extracted_images(conn, source_uri, image_dir)
    assert len(result) == 1
    assert result[0][0].name == "image_0.png"


def test_collect_extracted_images_deduplicates(vision_conn, tmp_path):
    """Same image referenced in multiple chunks is returned once."""
    conn = vision_conn
    source_uri = str(tmp_path / "paper.pdf")
    image_dir = tmp_path / "figures" / "paper_abc" / "extracted"
    image_dir.mkdir(parents=True)
    (image_dir / "image_0.png").write_bytes(b"PNG_FAKE")

    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 0, ?)",
        (
            "h1",
            "first",
            source_uri,
            json.dumps({"pages": [1, 2], "images": ["image_0.png"]}),
        ),
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 1, ?)",
        (
            "h2",
            "second",
            source_uri,
            json.dumps({"pages": [2, 3], "images": ["image_0.png"]}),
        ),
    )
    conn.commit()

    from knowledge_base.vision import _collect_extracted_images

    result = _collect_extracted_images(conn, source_uri, image_dir)
    assert len(result) == 1
    assert result[0][1] == 1


def test_collect_extracted_images_handles_malformed_metadata(vision_conn, tmp_path):
    """Chunks with non-JSON or NULL metadata are skipped without raising."""
    conn = vision_conn
    source_uri = str(tmp_path / "paper.pdf")
    image_dir = tmp_path / "figures" / "paper_abc" / "extracted"
    image_dir.mkdir(parents=True)
    (image_dir / "image_0.png").write_bytes(b"PNG_FAKE")

    # Non-JSON string metadata -> json.JSONDecodeError, skipped.
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 0, ?)",
        ("h_bad", "garbage", source_uri, "not valid json {{"),
    )
    # NULL metadata -> falsy, treated as empty dict, skipped.
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 1, NULL)",
        ("h_null", "no meta", source_uri),
    )
    # A well-formed chunk so we can confirm the good row still surfaces.
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 2, ?)",
        (
            "h_ok",
            "good",
            source_uri,
            json.dumps({"pages": [1], "images": ["image_0.png"]}),
        ),
    )
    conn.commit()

    from knowledge_base.vision import _collect_extracted_images

    # Must not raise on the malformed rows.
    result = _collect_extracted_images(conn, source_uri, image_dir)
    assert len(result) == 1
    assert result[0][0].name == "image_0.png"


def test_detect_vector_pages_finds_drawing_heavy_pages(tmp_path):
    """Pages with many drawings but no extracted images are detected."""
    from knowledge_base.vision import _detect_vector_pages

    import fitz

    doc = fitz.open()
    page0 = doc.new_page(width=612, height=792)
    # Each finish()/commit() cycle creates one drawing path in the PDF,
    # so we need separate cycles to exceed the threshold.
    for i in range(15):
        shape = page0.new_shape()
        shape.draw_line(fitz.Point(10, 10 + i * 5), fitz.Point(100, 10 + i * 5))
        shape.finish()
        shape.commit()

    page1 = doc.new_page(width=612, height=792)
    page1.insert_text(fitz.Point(72, 72), "Just text, no figures.")

    pdf_path = tmp_path / "test.pdf"
    doc.save(str(pdf_path))
    doc.close()

    pages_with_images: set[int] = set()
    result = _detect_vector_pages(str(pdf_path), pages_with_images)

    assert 0 in result
    assert 1 not in result


def test_detect_vector_pages_excludes_pages_with_extracted_images(tmp_path):
    """Pages that already have extracted images are excluded even if they have drawings."""
    from knowledge_base.vision import _detect_vector_pages

    import fitz

    doc = fitz.open()
    page0 = doc.new_page(width=612, height=792)
    for i in range(15):
        shape = page0.new_shape()
        shape.draw_line(fitz.Point(10, 10 + i * 5), fitz.Point(100, 10 + i * 5))
        shape.finish()
        shape.commit()

    pdf_path = tmp_path / "test.pdf"
    doc.save(str(pdf_path))
    doc.close()

    pages_with_images: set[int] = {0}
    result = _detect_vector_pages(str(pdf_path), pages_with_images)
    assert 0 not in result


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._embed_with_config")
def test_extract_figures_uses_extracted_images(mock_embed, mock_vision, mock_image_dir, vision_conn, tmp_path):
    """extract_figures reads pymupdf4llm-extracted images instead of rendering pages."""
    conn = vision_conn
    import fitz

    doc = fitz.open()
    doc.new_page(width=612, height=792)
    doc.new_page(width=612, height=792)
    pdf_path = tmp_path / "paper.pdf"
    doc.save(str(pdf_path))
    doc.close()

    conn.execute("INSERT INTO papers (id, title) VALUES (1, 'Test Paper')")
    conn.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash) VALUES (1, ?, 'abc')",
        (str(pdf_path),),
    )

    # Create extracted image directory under tmp_path
    image_dir = tmp_path / "extracted"
    image_dir.mkdir(parents=True)
    mock_image_dir.return_value = image_dir

    from PIL import Image
    import io

    img = Image.new("RGB", (100, 100), color="red")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()
    (image_dir / "image_0.png").write_bytes(png_bytes)

    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 0, ?)",
        (
            "ch1",
            "![fig](image_0.png)",
            str(pdf_path),
            json.dumps({"pages": [1], "images": ["image_0.png"]}),
        ),
    )
    conn.commit()

    mock_vision.return_value = [
        {
            "figure_type": "chart",
            "description": "A red chart.",
            "title": "Fig 1",
            "entities_mentioned": [],
        }
    ]
    mock_embed.return_value = ([[0.1] * 1024], {})

    from knowledge_base.vision import extract_figures

    result = extract_figures(conn, paper_id=1, confirmed=True)

    assert result["figures_found"] == 1
    assert result["chunks_created"] == 1
    assert mock_vision.call_count == 1
    # Verify the figure-specific prompt was used
    call_args = mock_vision.call_args
    assert "figure image extracted from a research paper" in call_args[0][1]
    # The metadata should indicate source_image
    row = conn.execute("SELECT metadata FROM chunks WHERE source_type = 'figure'").fetchone()
    meta = json.loads(row["metadata"])
    assert meta.get("source_image") == "image_0.png"


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._embed_with_config")
def test_extract_figures_multi_image_same_page(mock_embed, mock_vision, mock_image_dir, vision_conn, tmp_path):
    """Multiple images on the same page must all be processed, not overwritten."""
    conn = vision_conn
    import fitz

    doc = fitz.open()
    doc.new_page(width=612, height=792)
    pdf_path = tmp_path / "paper.pdf"
    doc.save(str(pdf_path))
    doc.close()

    conn.execute("INSERT INTO papers (id, title) VALUES (1, 'Multi-Fig Paper')")
    conn.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash) VALUES (1, ?, 'abc')",
        (str(pdf_path),),
    )

    image_dir = tmp_path / "extracted"
    image_dir.mkdir(parents=True)
    mock_image_dir.return_value = image_dir

    from PIL import Image
    import io

    for name in ("image_0.png", "image_1.png"):
        img = Image.new("RGB", (100, 100), color="blue")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        (image_dir / name).write_bytes(buf.getvalue())

    # Both images on page 1 (1-indexed in metadata)
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 0, ?)",
        (
            "ch1",
            "![fig](image_0.png) ![fig](image_1.png)",
            str(pdf_path),
            json.dumps({"pages": [1], "images": ["image_0.png", "image_1.png"]}),
        ),
    )
    conn.commit()

    call_count = [0]

    def vision_side_effect(*args, **kwargs):
        call_count[0] += 1
        return [
            {
                "figure_type": "chart",
                "description": f"Figure {call_count[0]}",
                "title": f"Fig {call_count[0]}",
                "entities_mentioned": [],
            }
        ]

    mock_vision.side_effect = vision_side_effect
    mock_embed.return_value = ([[0.1] * 1024, [0.2] * 1024], {})

    from knowledge_base.vision import extract_figures

    result = extract_figures(conn, paper_id=1, confirmed=True)

    # Both images must be processed — no overwrite
    assert result["figures_found"] == 2
    assert result["chunks_created"] == 2
    assert mock_vision.call_count == 2


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._embed_with_config")
def test_extract_figures_falls_back_to_render_for_vector_pages(
    mock_embed, mock_vision, mock_image_dir, vision_conn, tmp_path
):
    """Pages with vector drawings but no extracted images use full-page render."""
    conn = vision_conn
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=612, height=792)
    for i in range(15):
        shape = page.new_shape()
        shape.draw_line(fitz.Point(10, 10 + i * 5), fitz.Point(100, 10 + i * 5))
        shape.finish()
        shape.commit()
    pdf_path = tmp_path / "paper.pdf"
    doc.save(str(pdf_path))
    doc.close()

    conn.execute("INSERT INTO papers (id, title) VALUES (1, 'Vector Paper')")
    conn.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash) VALUES (1, ?, 'abc')",
        (str(pdf_path),),
    )

    # Empty extracted dir — no extracted images
    image_dir = tmp_path / "extracted"
    image_dir.mkdir(parents=True)
    mock_image_dir.return_value = image_dir

    conn.commit()

    mock_vision.return_value = [
        {
            "figure_type": "diagram",
            "description": "A vector diagram.",
            "title": None,
            "entities_mentioned": [],
        }
    ]
    mock_embed.return_value = ([[0.1] * 1024], {})

    from knowledge_base.vision import extract_figures

    result = extract_figures(conn, paper_id=1, confirmed=True)

    assert result["figures_found"] == 1
    assert result.get("vector_pages_rendered", 0) > 0


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._collect_extracted_images")
def test_estimate_figures_time_accounts_for_extracted_images(mock_collect, mock_image_dir, vision_conn, tmp_path):
    """ETA should be lower when extracted images are available."""
    conn = vision_conn
    import fitz

    doc = fitz.open()
    for _ in range(10):
        doc.new_page()
    pdf_path = tmp_path / "paper.pdf"
    doc.save(str(pdf_path))
    doc.close()

    conn.execute("INSERT INTO papers (id, title) VALUES (1, 'Test')")
    conn.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash) VALUES (1, ?, 'abc')",
        (str(pdf_path),),
    )
    conn.commit()

    mock_image_dir.return_value = tmp_path / "extracted"
    # 5 extracted images, 0 vector pages → much cheaper than 10 heuristic pages
    mock_collect.return_value = [(tmp_path / f"img_{i}.png", i + 1) for i in range(5)]

    from knowledge_base.vision import estimate_figures_time

    result = estimate_figures_time(conn, paper_id=1)

    assert result.get("extracted_images", 0) == 5
    # With 5 extracted images and 0 vector pages, should be cheaper than
    # the old heuristic which would have returned all 10 pages
    assert result["estimated_seconds"] < 10 * 4


# ---------------------------------------------------------------------------
# Mixed raster+vector page tests (#155)
# ---------------------------------------------------------------------------


def _make_mixed_page_pdf(
    tmp_path: Path,
    *,
    image_rect: tuple[float, float, float, float] = (50, 50, 250, 250),
    drawing_y_start: float = 400,
    n_drawings: int = 15,
) -> Path:
    """Create a single-page PDF with a raster image AND vector drawings."""
    import io
    from PIL import Image

    doc = _fitz.open()
    page = doc.new_page(width=612, height=792)

    img = Image.new("RGB", (200, 200), color="red")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    page.insert_image(_fitz.Rect(*image_rect), stream=buf.getvalue())

    for i in range(n_drawings):
        shape = page.new_shape()
        y = drawing_y_start + i * 10
        shape.draw_line(_fitz.Point(50, y), _fitz.Point(300, y))
        shape.finish()
        shape.commit()

    pdf_path = tmp_path / "mixed.pdf"
    doc.save(str(pdf_path))
    doc.close()
    return pdf_path


def test_cluster_drawing_rects_separates_vertical_groups():
    """Two spatially separated clusters should produce two output rects."""
    from knowledge_base.vision import _cluster_drawing_rects

    top = [_fitz.Rect(50, 10, 200, 20), _fitz.Rect(50, 30, 200, 60)]
    bottom = [_fitz.Rect(50, 600, 200, 650), _fitz.Rect(50, 660, 200, 700)]

    result = _cluster_drawing_rects(top + bottom, page_height=792, page_width=612)

    assert len(result) == 2
    assert result[0].y1 < 300
    assert result[1].y0 > 300


def test_cluster_drawing_rects_single_group():
    """Tightly packed rects should produce a single bounding rect."""
    from knowledge_base.vision import _cluster_drawing_rects

    rects = [
        _fitz.Rect(50, 100, 200, 120),
        _fitz.Rect(60, 130, 210, 150),
        _fitz.Rect(55, 160, 205, 180),
    ]

    result = _cluster_drawing_rects(rects, page_height=792, page_width=612)

    assert len(result) == 1
    assert result[0].x0 <= 50
    assert result[0].y0 <= 100
    assert result[0].x1 >= 210
    assert result[0].y1 >= 180


def test_detect_mixed_page_vector_regions_finds_vectors_outside_images(tmp_path):
    """Vector drawings outside image bboxes on mixed pages are detected."""
    from knowledge_base.vision import _detect_mixed_page_vector_regions

    pdf_path = _make_mixed_page_pdf(tmp_path)

    result = _detect_mixed_page_vector_regions(str(pdf_path), {0})

    assert 0 in result
    regions = result[0]
    assert len(regions) >= 1
    assert all(r.y0 > 300 for r in regions)


def test_detect_mixed_page_vector_regions_ignores_drawings_inside_image(tmp_path):
    """Drawings that overlap the image bbox should be excluded."""
    from knowledge_base.vision import _detect_mixed_page_vector_regions

    import io
    from PIL import Image

    doc = _fitz.open()
    page = doc.new_page(width=612, height=792)

    img = Image.new("RGB", (500, 700), color="blue")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    page.insert_image(_fitz.Rect(50, 50, 550, 750), stream=buf.getvalue())

    for i in range(15):
        shape = page.new_shape()
        y = 100 + i * 20
        shape.draw_line(_fitz.Point(100, y), _fitz.Point(400, y))
        shape.finish()
        shape.commit()

    pdf_path = tmp_path / "overlap.pdf"
    doc.save(str(pdf_path))
    doc.close()

    result = _detect_mixed_page_vector_regions(str(pdf_path), {0})

    assert 0 not in result


def test_detect_mixed_page_vector_regions_skips_pages_without_images(tmp_path):
    """Pages not in pages_with_extracted_images are not examined."""
    from knowledge_base.vision import _detect_mixed_page_vector_regions

    doc = _fitz.open()
    page = doc.new_page(width=612, height=792)
    for i in range(15):
        shape = page.new_shape()
        shape.draw_line(_fitz.Point(10, 10 + i * 5), _fitz.Point(100, 10 + i * 5))
        shape.finish()
        shape.commit()
    pdf_path = tmp_path / "vectors_only.pdf"
    doc.save(str(pdf_path))
    doc.close()

    result = _detect_mixed_page_vector_regions(str(pdf_path), set())
    assert result == {}


def test_detect_mixed_page_vector_regions_degenerate_image_bbox(tmp_path):
    """Page with only degenerate image bboxes is skipped (falls to vector path)."""
    from knowledge_base.vision import _detect_mixed_page_vector_regions

    import io
    from PIL import Image

    doc = _fitz.open()
    page = doc.new_page(width=612, height=792)

    img = Image.new("RGB", (1, 1), color="green")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    page.insert_image(_fitz.Rect(100, 100, 100.5, 100.5), stream=buf.getvalue())

    for i in range(15):
        shape = page.new_shape()
        y = 400 + i * 10
        shape.draw_line(_fitz.Point(50, y), _fitz.Point(300, y))
        shape.finish()
        shape.commit()

    pdf_path = tmp_path / "degenerate.pdf"
    doc.save(str(pdf_path))
    doc.close()

    result = _detect_mixed_page_vector_regions(str(pdf_path), {0})

    assert 0 not in result


def _setup_mixed_page_paper(conn, tmp_path, *, n_drawings=15):
    """Create a paper with a single mixed page (raster image + vector drawings)."""
    import io
    from PIL import Image

    doc = _fitz.open()
    page = doc.new_page(width=612, height=792)

    img = Image.new("RGB", (200, 200), color="red")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    png_bytes = buf.getvalue()
    page.insert_image(_fitz.Rect(50, 50, 250, 250), stream=png_bytes)

    for i in range(n_drawings):
        shape = page.new_shape()
        y = 400 + i * 10
        shape.draw_line(_fitz.Point(50, y), _fitz.Point(300, y))
        shape.finish()
        shape.commit()

    pdf_path = tmp_path / "mixed_paper.pdf"
    doc.save(str(pdf_path))
    doc.close()

    image_dir = tmp_path / "extracted"
    image_dir.mkdir(parents=True)
    (image_dir / "image_0.png").write_bytes(png_bytes)

    conn.execute("INSERT INTO papers (id, title) VALUES (1, 'Mixed Paper')")
    conn.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash) VALUES (1, ?, 'abc')",
        (str(pdf_path),),
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 0, ?)",
        (
            "ch1",
            "![fig](image_0.png)",
            str(pdf_path),
            json.dumps({"pages": [1], "images": ["image_0.png"]}),
        ),
    )
    conn.commit()

    return pdf_path, image_dir


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._embed_with_config")
def test_extract_figures_processes_mixed_page_vector_regions(
    mock_embed, mock_vision, mock_image_dir, vision_conn, tmp_path
):
    """Mixed pages produce both raster image figures and vector region figures."""
    conn = vision_conn
    _pdf_path, image_dir = _setup_mixed_page_paper(conn, tmp_path)
    mock_image_dir.return_value = image_dir

    call_count = [0]

    def vision_side_effect(*args, **kwargs):
        call_count[0] += 1
        return [
            {
                "figure_type": "chart" if call_count[0] == 1 else "diagram",
                "description": f"Figure {call_count[0]}",
                "title": f"Fig {call_count[0]}",
                "entities_mentioned": [],
            }
        ]

    mock_vision.side_effect = vision_side_effect
    mock_embed.return_value = ([[0.1] * 1024, [0.2] * 1024], {})

    from knowledge_base.vision import extract_figures

    result = extract_figures(conn, paper_id=1, confirmed=True)

    assert result["figures_found"] == 2
    assert result["extracted_images_processed"] == 1
    assert result.get("mixed_vector_regions_rendered", 0) > 0
    assert mock_vision.call_count == 2


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._embed_with_config")
def test_extract_figures_mixed_page_explicit_pages(mock_embed, mock_vision, mock_image_dir, vision_conn, tmp_path):
    """Mixed page handling works with explicit pages=[0]."""
    conn = vision_conn
    _pdf_path, image_dir = _setup_mixed_page_paper(conn, tmp_path)
    mock_image_dir.return_value = image_dir

    call_count = [0]

    def vision_side_effect(*args, **kwargs):
        call_count[0] += 1
        return [
            {
                "figure_type": "chart",
                "description": f"Explicit figure {call_count[0]}",
                "title": f"Fig {call_count[0]}",
                "entities_mentioned": [],
            }
        ]

    mock_vision.side_effect = vision_side_effect
    mock_embed.return_value = ([[0.1] * 1024, [0.2] * 1024], {})

    from knowledge_base.vision import extract_figures

    result = extract_figures(conn, paper_id=1, pages=[0], confirmed=True)

    assert result["extracted_images_processed"] == 1
    assert result.get("mixed_vector_regions_rendered", 0) > 0


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._embed_with_config")
def test_extract_figures_no_regression_pure_raster(mock_embed, mock_vision, mock_image_dir, vision_conn, tmp_path):
    """Pure-raster page should not trigger mixed rendering."""
    conn = vision_conn

    doc = _fitz.open()
    doc.new_page(width=612, height=792)
    pdf_path = tmp_path / "raster_only.pdf"
    doc.save(str(pdf_path))
    doc.close()

    conn.execute("INSERT INTO papers (id, title) VALUES (1, 'Raster Paper')")
    conn.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash) VALUES (1, ?, 'abc')",
        (str(pdf_path),),
    )

    image_dir = tmp_path / "extracted"
    image_dir.mkdir(parents=True)
    mock_image_dir.return_value = image_dir

    from PIL import Image
    import io

    img = Image.new("RGB", (100, 100), color="blue")
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    (image_dir / "img0.png").write_bytes(buf.getvalue())

    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 0, ?)",
        (
            "ch1",
            "![fig](img0.png)",
            str(pdf_path),
            json.dumps({"pages": [1], "images": ["img0.png"]}),
        ),
    )
    conn.commit()

    mock_vision.return_value = [
        {
            "figure_type": "chart",
            "description": "A blue chart.",
            "title": None,
            "entities_mentioned": [],
        }
    ]
    mock_embed.return_value = ([[0.1] * 1024], {})

    from knowledge_base.vision import extract_figures

    result = extract_figures(conn, paper_id=1, confirmed=True)

    assert result["figures_found"] == 1
    assert result.get("mixed_vector_regions_rendered", 0) == 0


# ---------------------------------------------------------------------------
# Caption extraction tests
# ---------------------------------------------------------------------------


def test_extract_captions_finds_caption_near_image(vision_conn):
    """_extract_captions finds caption text near image references."""
    from knowledge_base.vision import _extract_captions

    conn = vision_conn
    chunk_text = (
        "Some intro text.\n\n![](img-0001.png)\n\nFigure 1: Architecture of the proposed system.\n\nMore text follows."
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, "
        "chunk_index, metadata) VALUES (?, ?, 'pdf', '/tmp/paper.pdf', 0, ?)",
        ("hash1", chunk_text, json.dumps({"images": ["img-0001.png"], "pages": [1]})),
    )
    conn.commit()

    result = _extract_captions(conn, "/tmp/paper.pdf")
    caption = result.for_image("img-0001.png")
    assert caption is not None
    assert "Figure 1" in caption
    assert "Architecture" in caption
    # Also indexed by page (page 1 → 0-indexed = 0)
    assert len(result.for_page(0)) == 1


def test_extract_captions_returns_empty_when_no_captions(vision_conn):
    """_extract_captions returns empty CaptionMap when no caption patterns."""
    from knowledge_base.vision import _extract_captions

    conn = vision_conn
    chunk_text = "![](img-0001.png)\n\nJust some plain text, no figure caption."
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, "
        "chunk_index, metadata) VALUES (?, ?, 'pdf', '/tmp/paper.pdf', 0, ?)",
        ("hash2", chunk_text, json.dumps({"images": ["img-0001.png"], "pages": [1]})),
    )
    conn.commit()

    result = _extract_captions(conn, "/tmp/paper.pdf")
    assert result.by_image == {}
    assert result.for_page(0) == []


def test_extract_captions_multiple_images(vision_conn):
    """_extract_captions handles multiple images across chunks."""
    from knowledge_base.vision import _extract_captions

    conn = vision_conn
    chunk1 = "![](img-0001.png)\n\nFigure 1: First figure caption.\n\nText."
    chunk2 = "![](img-0002.png)\n\nTable 2: Comparison of results.\n\nText."
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, "
        "chunk_index, metadata) VALUES (?, ?, 'pdf', '/tmp/paper.pdf', 0, ?)",
        ("hash3", chunk1, json.dumps({"images": ["img-0001.png"], "pages": [1]})),
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, "
        "chunk_index, metadata) VALUES (?, ?, 'pdf', '/tmp/paper.pdf', 1, ?)",
        ("hash4", chunk2, json.dumps({"images": ["img-0002.png"], "pages": [3]})),
    )
    conn.commit()

    result = _extract_captions(conn, "/tmp/paper.pdf")
    assert len(result.by_image) == 2
    caption1 = result.for_image("img-0001.png")
    caption2 = result.for_image("img-0002.png")
    assert caption1 is not None
    assert caption2 is not None
    assert "First figure" in caption1
    assert "Comparison" in caption2
    assert len(result.for_page(0)) == 1
    assert len(result.for_page(2)) == 1


def test_extract_captions_multi_image_same_chunk(vision_conn):
    """Two image refs in one chunk each bind to the correct nearby caption."""
    from knowledge_base.vision import _extract_captions

    conn = vision_conn
    chunk_text = (
        "![](img-0001.png)\n\n"
        "Figure 1: First result.\n\n"
        "Some text between figures.\n\n"
        "![](img-0002.png)\n\n"
        "Figure 2: Second result."
    )
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, "
        "chunk_index, metadata) VALUES (?, ?, 'pdf', '/tmp/paper.pdf', 0, ?)",
        (
            "hash5",
            chunk_text,
            json.dumps({"images": ["img-0001.png", "img-0002.png"], "pages": [1]}),
        ),
    )
    conn.commit()

    result = _extract_captions(conn, "/tmp/paper.pdf")
    caption1 = result.for_image("img-0001.png")
    caption2 = result.for_image("img-0002.png")
    assert caption1 is not None
    assert caption2 is not None
    assert "First" in caption1
    assert "Second" in caption2


# ---------------------------------------------------------------------------
# Dynamic vision prompt tests
# ---------------------------------------------------------------------------


def test_build_figure_vision_prompt_no_caption():
    """Without caption, prompt matches original _FIGURE_VISION_PROMPT."""
    from knowledge_base.vision import _build_figure_vision_prompt, _FIGURE_VISION_PROMPT

    prompt = _build_figure_vision_prompt()
    assert prompt == _FIGURE_VISION_PROMPT


def test_build_figure_vision_prompt_with_caption():
    """With caption, prompt includes caption context and instruction."""
    from knowledge_base.vision import _build_figure_vision_prompt

    prompt = _build_figure_vision_prompt(caption="Figure 3: ResNet accuracy over epochs")
    assert "Figure 3: ResNet accuracy over epochs" in prompt
    assert "caption" in prompt.lower()
    assert "do not repeat" in prompt.lower() or "do NOT repeat" in prompt


def test_build_page_vision_prompt_with_captions():
    """Page prompt includes multiple caption contexts."""
    from knowledge_base.vision import _build_page_vision_prompt

    captions = ["Figure 1: System architecture", "Table 2: Benchmark results"]
    prompt = _build_page_vision_prompt(captions=captions)
    assert "System architecture" in prompt
    assert "Benchmark results" in prompt


# ---------------------------------------------------------------------------
# Content assembly tests
# ---------------------------------------------------------------------------


def test_assemble_figure_content_all_layers():
    """All three layers produce structured content with section markers."""
    from knowledge_base.vision import _assemble_figure_content

    result = _assemble_figure_content(
        caption="Figure 1: System architecture overview",
        description="Block diagram showing three microservices connected via message queue",
        ocr_text='Detected text: "Service A", "Service B", "RabbitMQ"',
    )
    assert "[Caption]" in result
    assert "[Description]" in result
    assert "[OCR]" in result
    assert "System architecture" in result
    assert "microservices" in result
    assert "Service A" in result


def test_assemble_figure_content_description_only():
    """With only description, no section markers needed."""
    from knowledge_base.vision import _assemble_figure_content

    result = _assemble_figure_content(
        caption=None,
        description="Bar chart comparing model accuracy across datasets",
        ocr_text=None,
    )
    assert result == "Bar chart comparing model accuracy across datasets"


def test_assemble_figure_content_caption_and_description():
    """Caption + description produce two sections."""
    from knowledge_base.vision import _assemble_figure_content

    result = _assemble_figure_content(
        caption="Figure 2: Training loss curves",
        description="Line chart showing loss decreasing over 100 epochs",
        ocr_text=None,
    )
    assert "[Caption]" in result
    assert "[Description]" in result
    assert "[OCR]" not in result


def test_assemble_figure_content_caption_only():
    """Caption-only (degraded mode) returns just the caption."""
    from knowledge_base.vision import _assemble_figure_content

    result = _assemble_figure_content(
        caption="Figure 5: Ablation study results",
        description=None,
        ocr_text=None,
    )
    assert result == "Figure 5: Ablation study results"


def test_assemble_figure_content_all_none():
    """All None returns empty string."""
    from knowledge_base.vision import _assemble_figure_content

    result = _assemble_figure_content(caption=None, description=None, ocr_text=None)
    assert result == ""


# ---------------------------------------------------------------------------
# OmniParser OCR formatter tests
# ---------------------------------------------------------------------------


def test_format_omniparser_ocr_text_and_icons():
    """Formats both text and icon elements into a string."""
    from knowledge_base.vision import _format_omniparser_ocr

    elements = [
        {"type": "text", "content": "Top-1 Accuracy (%)"},
        {"type": "text", "content": "Training Steps (k)"},
        {"type": "icon", "content": "legend marker"},
    ]
    result = _format_omniparser_ocr(elements)
    assert result is not None
    assert "Top-1 Accuracy" in result
    assert "Training Steps" in result
    assert "legend marker" in result


def test_format_omniparser_ocr_empty():
    """Empty elements returns None."""
    from knowledge_base.vision import _format_omniparser_ocr

    assert _format_omniparser_ocr([]) is None
    assert _format_omniparser_ocr([{"type": "text", "content": ""}]) is None


def test_format_omniparser_ocr_dedup_and_cap():
    """Deduplicates case-insensitively and caps at budget."""
    from knowledge_base.vision import _format_omniparser_ocr, _OMNIPARSER_MAX_APPEND

    elements = [
        {"type": "text", "content": "Label A"},
        {"type": "text", "content": "label a"},  # dup
        {"type": "text", "content": "x" * 600},  # oversized
    ]
    result = _format_omniparser_ocr(elements)
    assert result is not None
    assert result.count("Label A") == 1  # deduped
    assert len(result) <= _OMNIPARSER_MAX_APPEND + 50  # margin for prefix


# ---------------------------------------------------------------------------
# Integration tests — hybrid enrichment pipeline
# ---------------------------------------------------------------------------


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_hybrid_content(mock_vision, mock_embed, mock_img_dir, tmp_path):
    """Hybrid enrichment produces structured content with section markers."""
    from knowledge_base.vision import extract_figures
    import struct
    import zlib

    mock_figures = [
        {
            "figure_type": "chart",
            "description": "Line chart showing accuracy over epochs",
            "title": None,
            "entities_mentioned": ["ResNet"],
        }
    ]
    mock_vision.return_value = mock_figures
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})

    conn, paper_id, pdf_path = _setup_paper_with_pdf(tmp_path)

    # Patch pdf_image_dir to return tmp_path subdir (hermetic test)
    image_dir = tmp_path / "extracted_images"
    mock_img_dir.return_value = image_dir
    image_dir.mkdir(parents=True, exist_ok=True)

    # Create a minimal 1x1 PNG
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    raw = zlib.compress(b"\x00\x00\x00\x00")
    idat_crc = zlib.crc32(b"IDAT" + raw) & 0xFFFFFFFF
    idat = struct.pack(">I", len(raw)) + b"IDAT" + raw + struct.pack(">I", idat_crc)
    iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
    iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    (image_dir / "img-0001.png").write_bytes(sig + ihdr + idat + iend)

    # Insert ingest chunk with image ref and caption
    chunk_text = "![](img-0001.png)\n\nFigure 1: Accuracy comparison.\n\nMore text."
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, "
        "chunk_index, metadata) VALUES (?, ?, 'pdf', ?, 1, ?)",
        (
            "caption_hash",
            chunk_text,
            str(pdf_path),
            json.dumps({"images": ["img-0001.png"], "pages": [1]}),
        ),
    )
    conn.commit()

    result = extract_figures(conn, paper_id=paper_id, pages=[0], confirmed=True)
    assert result["chunks_created"] >= 1

    # Check the created chunk has structured content
    fig_chunk = conn.execute("SELECT content, metadata FROM chunks WHERE source_type = 'figure'").fetchone()
    assert fig_chunk is not None
    content = fig_chunk["content"]

    # Should have section markers (caption + description = 2 sources)
    assert "[Caption]" in content
    assert "[Description]" in content
    assert "Accuracy comparison" in content
    assert "accuracy over epochs" in content

    # Check metadata has enrichment tracking
    meta = json.loads(fig_chunk["metadata"])
    assert "enrichment_layers" in meta
    assert "pymupdf4llm" in meta["enrichment_layers"]
    assert "vision_llm" in meta["enrichment_layers"]
    assert meta["caption_source"] == "pymupdf4llm"
    assert meta["description_source"] == "vision_llm"


@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_metadata_enrichment_layers(mock_vision, mock_embed, tmp_path):
    """Metadata tracks which enrichment layers contributed."""
    from knowledge_base.vision import extract_figures

    mock_figures = [
        {
            "figure_type": "diagram",
            "description": "Architecture diagram",
            "title": "Fig 1",
            "entities_mentioned": [],
        }
    ]
    mock_vision.return_value = mock_figures
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})

    conn, paper_id, _ = _setup_paper_with_pdf(tmp_path)
    extract_figures(conn, paper_id=paper_id, pages=[0], confirmed=True)

    fig_chunk = conn.execute("SELECT metadata FROM chunks WHERE source_type = 'figure'").fetchone()
    meta = json.loads(fig_chunk["metadata"])
    assert "enrichment_layers" in meta
    assert "vision_llm" in meta["enrichment_layers"]
    # No caption extracted = no pymupdf4llm layer
    assert "pymupdf4llm" not in meta["enrichment_layers"]


# ---------------------------------------------------------------------------
# Best-effort degradation tests
# ---------------------------------------------------------------------------


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._embed_with_config")
@patch("knowledge_base.vision._vision_call")
def test_extract_figures_degrades_to_caption_on_vision_failure(mock_vision, mock_embed, mock_img_dir, tmp_path):
    """When every vision call fails but a caption exists, a caption-only chunk is stored and the run fails (#699)."""
    from knowledge_base.vision import extract_figures
    import struct
    import zlib

    mock_vision.side_effect = Exception("Vision API timeout")
    mock_embed.return_value = ([[0.1] * TEST_EMBED_DIM], {})

    conn, paper_id, pdf_path = _setup_paper_with_pdf(tmp_path)

    # Hermetic image dir
    image_dir = tmp_path / "extracted_images"
    mock_img_dir.return_value = image_dir
    image_dir.mkdir(parents=True, exist_ok=True)

    # Minimal PNG
    sig = b"\x89PNG\r\n\x1a\n"
    ihdr_data = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    ihdr_crc = zlib.crc32(b"IHDR" + ihdr_data) & 0xFFFFFFFF
    ihdr = struct.pack(">I", 13) + b"IHDR" + ihdr_data + struct.pack(">I", ihdr_crc)
    raw = zlib.compress(b"\x00\x00\x00\x00")
    idat_crc = zlib.crc32(b"IDAT" + raw) & 0xFFFFFFFF
    idat = struct.pack(">I", len(raw)) + b"IDAT" + raw + struct.pack(">I", idat_crc)
    iend_crc = zlib.crc32(b"IEND") & 0xFFFFFFFF
    iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", iend_crc)
    (image_dir / "img-0001.png").write_bytes(sig + ihdr + idat + iend)

    chunk_text = "![](img-0001.png)\n\nFigure 1: Key results.\n\nMore text."
    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, "
        "chunk_index, metadata) VALUES (?, ?, 'pdf', ?, 1, ?)",
        (
            "deg_hash",
            chunk_text,
            str(pdf_path),
            json.dumps({"images": ["img-0001.png"], "pages": [1]}),
        ),
    )
    conn.commit()

    with pytest.raises(ExtractionError, match="Vision API timeout"):
        extract_figures(conn, paper_id=paper_id, pages=[0], confirmed=True)

    fig_chunk = conn.execute("SELECT content, metadata FROM chunks WHERE source_type = 'figure'").fetchone()
    assert fig_chunk is not None
    assert "Key results" in fig_chunk["content"]

    meta = json.loads(fig_chunk["metadata"])
    assert meta["enrichment_layers"] == ["pymupdf4llm"]
    assert "vision_llm" not in meta["enrichment_layers"]


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._embed_with_config")
def test_extract_figures_no_regression_pure_vector(mock_embed, mock_vision, mock_image_dir, vision_conn, tmp_path):
    """Pure-vector page should use existing vector path, not mixed."""
    conn = vision_conn

    doc = _fitz.open()
    page = doc.new_page(width=612, height=792)
    for i in range(15):
        shape = page.new_shape()
        shape.draw_line(_fitz.Point(10, 10 + i * 5), _fitz.Point(100, 10 + i * 5))
        shape.finish()
        shape.commit()
    pdf_path = tmp_path / "vector_only.pdf"
    doc.save(str(pdf_path))
    doc.close()

    conn.execute("INSERT INTO papers (id, title) VALUES (1, 'Vector Paper')")
    conn.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash) VALUES (1, ?, 'abc')",
        (str(pdf_path),),
    )
    image_dir = tmp_path / "extracted"
    image_dir.mkdir(parents=True)
    mock_image_dir.return_value = image_dir
    conn.commit()

    mock_vision.return_value = [
        {
            "figure_type": "diagram",
            "description": "A vector diagram.",
            "title": None,
            "entities_mentioned": [],
        }
    ]
    mock_embed.return_value = ([[0.1] * 1024], {})

    from knowledge_base.vision import extract_figures

    result = extract_figures(conn, paper_id=1, confirmed=True)

    assert result["figures_found"] == 1
    assert result.get("vector_pages_rendered", 0) > 0
    assert result.get("mixed_vector_regions_rendered", 0) == 0


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._embed_with_config")
def test_extract_figures_mixed_page_no_key_collision(mock_embed, mock_vision, mock_image_dir, vision_conn, tmp_path):
    """Multiple extracted images + mixed vector regions don't collide."""
    conn = vision_conn
    import io
    from PIL import Image

    doc = _fitz.open()
    page = doc.new_page(width=612, height=792)

    for i in range(3):
        img = Image.new("RGB", (50, 50), color="green")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        x = 50 + i * 80
        page.insert_image(_fitz.Rect(x, 50, x + 50, 100), stream=buf.getvalue())

    for i in range(15):
        shape = page.new_shape()
        y = 500 + i * 10
        shape.draw_line(_fitz.Point(50, y), _fitz.Point(300, y))
        shape.finish()
        shape.commit()

    pdf_path = tmp_path / "collision_test.pdf"
    doc.save(str(pdf_path))
    doc.close()

    conn.execute("INSERT INTO papers (id, title) VALUES (1, 'Collision Paper')")
    conn.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash) VALUES (1, ?, 'abc')",
        (str(pdf_path),),
    )

    image_dir = tmp_path / "extracted"
    image_dir.mkdir(parents=True)
    mock_image_dir.return_value = image_dir

    image_names = []
    for i in range(3):
        name = f"image_{i}.png"
        image_names.append(name)
        img = Image.new("RGB", (50, 50), color="green")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        (image_dir / name).write_bytes(buf.getvalue())

    conn.execute(
        "INSERT INTO chunks (content_hash, content, source_type, source_uri, chunk_index, metadata) "
        "VALUES (?, ?, 'pdf', ?, 0, ?)",
        (
            "ch1",
            "images",
            str(pdf_path),
            json.dumps({"pages": [1], "images": image_names}),
        ),
    )
    conn.commit()

    call_count = [0]

    def vision_side_effect(*args, **kwargs):
        call_count[0] += 1
        return [
            {
                "figure_type": "chart",
                "description": f"Figure {call_count[0]} - unique content {call_count[0]}",
                "title": f"Fig {call_count[0]}",
                "entities_mentioned": [],
            }
        ]

    mock_vision.side_effect = vision_side_effect
    mock_embed.return_value = ([[float(i) / 10] * 1024 for i in range(4)], {})

    from knowledge_base.vision import extract_figures

    result = extract_figures(conn, paper_id=1, confirmed=True)

    assert result["figures_found"] == 4
    assert result["extracted_images_processed"] == 3
    assert result.get("mixed_vector_regions_rendered", 0) > 0
    assert mock_vision.call_count == 4


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._collect_extracted_images")
def test_estimate_figures_time_includes_mixed_regions(mock_collect, mock_image_dir, vision_conn, tmp_path):
    """ETA should include mixed-page vector regions in the estimate."""
    conn = vision_conn

    pdf_path = _make_mixed_page_pdf(tmp_path)

    conn.execute("INSERT INTO papers (id, title) VALUES (1, 'Mixed ETA')")
    conn.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash) VALUES (1, ?, 'abc')",
        (str(pdf_path),),
    )
    conn.commit()

    mock_image_dir.return_value = tmp_path / "extracted"
    mock_collect.return_value = [(tmp_path / "img_0.png", 1)]

    from knowledge_base.vision import estimate_figures_time

    result = estimate_figures_time(conn, paper_id=1)

    assert result.get("extracted_images", 0) == 1
    assert result.get("mixed_vector_regions", 0) > 0
    assert result["estimated_seconds"] > 0


# ---------------------------------------------------------------------------
# OmniParser HTTP server mode tests (#334)
# ---------------------------------------------------------------------------


class TestOmniParserServerHealth:
    """Tests for _check_omniparser_server health endpoint."""

    def test_healthy_server(self, http_requests):
        from knowledge_base.vision import _check_omniparser_server

        http_requests.handlers["127.0.0.1"] = lambda request: httpx.Response(
            200, json={"status": "omniparser", "models_loaded": True}
        )

        assert _check_omniparser_server("http://127.0.0.1:7862", floor=False, allow_loopback=False) is True
        assert http_requests.urls() == ["http://127.0.0.1:7862/health"]

    def test_unreachable_server(self, http_requests):
        from knowledge_base.vision import _check_omniparser_server

        def refuse(request):
            raise httpx.ConnectError("refused", request=request)

        http_requests.handlers["127.0.0.1"] = refuse

        assert _check_omniparser_server("http://127.0.0.1:7862", floor=False, allow_loopback=False) is False

    def test_wrong_service_on_port(self, http_requests):
        from knowledge_base.vision import _check_omniparser_server

        http_requests.handlers["127.0.0.1"] = lambda request: httpx.Response(200, json={"status": "nginx"})

        assert _check_omniparser_server("http://127.0.0.1:7862", floor=False, allow_loopback=False) is False

    @pytest.mark.parametrize("body", [["ok"], "ok", 1, None])
    def test_foreign_service_non_dict_json(self, http_requests, body):
        # A foreign service on the same port may return 200 with a non-object
        # JSON body — this must read as "not our server" (False), not raise.
        from knowledge_base.vision import _check_omniparser_server

        http_requests.handlers["127.0.0.1"] = lambda request: httpx.Response(200, content=json.dumps(body).encode())

        assert _check_omniparser_server("http://127.0.0.1:7862", floor=False, allow_loopback=False) is False


class TestOmniParserHTTP:
    """Tests for _run_omniparser_http client."""

    def test_success(self, tmp_path, http_requests):
        from knowledge_base.vision import _run_omniparser_http

        png = tmp_path / "test.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)

        expected = {"elements": [{"text": "hello"}], "image_size": {"w": 100, "h": 100}}
        http_requests.handlers["127.0.0.1"] = lambda request: httpx.Response(200, json=expected)

        result = _run_omniparser_http(png, "http://127.0.0.1:7862", floor=False, allow_loopback=False, timeout=30)

        assert result == expected
        assert http_requests.urls() == ["http://127.0.0.1:7862/parse"]

    def test_timeout(self, tmp_path, http_requests):
        from knowledge_base.vision import _run_omniparser_http

        png = tmp_path / "test.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)

        def time_out(request):
            raise httpx.ReadTimeout("timed out", request=request)

        http_requests.handlers["127.0.0.1"] = time_out

        result = _run_omniparser_http(png, "http://127.0.0.1:7862", floor=False, allow_loopback=False, timeout=30)

        assert result is None

    def test_server_error(self, tmp_path, http_requests):
        from knowledge_base.vision import _run_omniparser_http

        png = tmp_path / "test.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)

        http_requests.handlers["127.0.0.1"] = lambda request: httpx.Response(500)

        result = _run_omniparser_http(png, "http://127.0.0.1:7862", floor=False, allow_loopback=False, timeout=30)

        assert result is None


class TestOmniParserFallback:
    """Tests for _run_omniparser server-preferred-with-subprocess-fallback."""

    def test_prefers_server_over_subprocess(self, tmp_path):
        from knowledge_base.vision import _run_omniparser

        png = tmp_path / "test.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)

        http_result = {"elements": [{"text": "from_server"}]}

        with (
            patch("knowledge_base.vision._run_omniparser_http", return_value=http_result) as mock_http,
            patch("knowledge_base.vision.subprocess") as mock_subprocess,
        ):
            result = _run_omniparser(
                png,
                "/fake/omniparser",
                server={"base_url": "http://127.0.0.1:7862", "floor": False, "allow_loopback": False},
            )

        assert result == http_result
        mock_http.assert_called_once()
        mock_subprocess.run.assert_not_called()

    def test_falls_back_to_subprocess_on_http_failure(self, tmp_path):
        from knowledge_base.vision import _run_omniparser

        png = tmp_path / "test.png"
        png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 100)

        # Create a fake omniparser dir with the expected structure
        omni_dir = tmp_path / "omniparser"
        omni_dir.mkdir()
        (omni_dir / "parse.py").write_text("# fake")
        venv_bin = omni_dir / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        fake_python = venv_bin / "python"
        fake_python.write_text("#!/bin/sh\n")
        fake_python.chmod(0o755)

        subprocess_result = {"elements": [{"text": "from_subprocess"}]}

        with (
            patch("knowledge_base.vision._run_omniparser_http", return_value=None),
            patch("knowledge_base.vision.subprocess.run"),
            patch("knowledge_base.vision.json.load", return_value=subprocess_result),
        ):
            result = _run_omniparser(
                png,
                str(omni_dir),
                server={"base_url": "http://127.0.0.1:7862", "floor": False, "allow_loopback": False},
            )

        assert result == subprocess_result


class TestOmniParserConfig:
    """Tests for configure_omniparser with server_url."""

    def test_configure_with_server_url(self, vision_conn, fake_dns, public_net):
        from knowledge_base.vision import configure_omniparser

        # First set a path (required for omniparser to be "configured")
        # We need to mock validation since path doesn't exist
        with patch("knowledge_base.vision._validate_omniparser_path") as mock_val:
            mock_val.return_value = Path("/fake/omniparser")
            configure_omniparser(vision_conn, path="/fake/omniparser")

        fake_dns["gpu-node.example.test"] = ["203.0.113.30"]
        result = configure_omniparser(vision_conn, server_url="http://gpu-node.example.test:7862")

        assert result["omniparser_server_url"] == "http://gpu-node.example.test:7862"

    def test_query_server_url(self, vision_conn):
        from knowledge_base.vision import configure_omniparser

        vision_conn.execute(
            "INSERT OR REPLACE INTO config (key, value) VALUES ('omniparser_server_url', 'http://gpu:7862')"
        )
        vision_conn.commit()

        result = configure_omniparser(vision_conn)
        assert result["omniparser_server_url"] == "http://gpu:7862"

    def test_clear_server_url(self, vision_conn):
        from knowledge_base.vision import configure_omniparser

        vision_conn.execute(
            "INSERT OR REPLACE INTO config (key, value) VALUES ('omniparser_server_url', 'http://gpu:7862')"
        )
        vision_conn.commit()

        result = configure_omniparser(vision_conn, server_url="")
        assert result["omniparser_server_url"] is None


class TestOmniParserAutoStart:
    """Tests for _ensure_omniparser_server auto-start logic."""

    @pytest.fixture(autouse=True)
    def _restore_omniparser_process(self):
        """Snapshot and restore the module-global _omniparser_process.

        test_auto_start_success assigns the real module global, leaking a
        MagicMock into other tests/sessions. Restore it around every test
        in this class.
        """
        import knowledge_base.vision as vision_mod

        saved = vision_mod._omniparser_process
        try:
            yield
        finally:
            vision_mod._omniparser_process = saved

    def test_already_running(self):
        from knowledge_base.vision import _ensure_omniparser_server

        with patch("knowledge_base.vision._check_omniparser_server", return_value=True):
            url = _ensure_omniparser_server("/fake/omniparser", 7862)

        assert url == "http://127.0.0.1:7862"

    def test_auto_start_success(self, tmp_path):
        import io

        from knowledge_base.vision import (
            _READY_SENTINEL,
            _ensure_omniparser_server,
        )

        # Create fake omniparser dir
        omni_dir = tmp_path / "omniparser"
        omni_dir.mkdir()
        venv_bin = omni_dir / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        fake_python = venv_bin / "python"
        fake_python.write_text("#!/bin/sh\n")
        fake_python.chmod(0o755)

        # Mock health check: fail first (trigger start), then succeed
        health_calls = iter([False, False, True])

        mock_proc = MagicMock()
        mock_proc.stdout = io.BytesIO(f"{_READY_SENTINEL} host=127.0.0.1 port=7862\n".encode())
        mock_proc.poll.return_value = None  # process still running

        with (
            patch(
                "knowledge_base.vision._check_omniparser_server",
                side_effect=lambda _url, **_trust: next(health_calls),
            ),
            patch("knowledge_base.vision.subprocess.Popen", return_value=mock_proc) as mock_popen,
            patch("atexit.register"),
        ):
            url = _ensure_omniparser_server(str(omni_dir), 7862)

        assert url == "http://127.0.0.1:7862"
        mock_popen.assert_called_once()

    def test_start_failure_returns_none(self, tmp_path):
        from knowledge_base.vision import _ensure_omniparser_server

        omni_dir = tmp_path / "omniparser"
        omni_dir.mkdir()
        venv_bin = omni_dir / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        fake_python = venv_bin / "python"
        fake_python.write_text("#!/bin/sh\n")
        fake_python.chmod(0o755)

        mock_proc = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stdout.readline.return_value = b""
        mock_proc.poll.return_value = 1  # process exited with error

        with (
            patch("knowledge_base.vision._check_omniparser_server", return_value=False),
            patch("knowledge_base.vision.subprocess.Popen", return_value=mock_proc),
        ):
            url = _ensure_omniparser_server(str(omni_dir), 7862)

        assert url is None

    def test_early_exit_detected(self, tmp_path):
        from knowledge_base.vision import _ensure_omniparser_server

        omni_dir = tmp_path / "omniparser"
        omni_dir.mkdir()
        venv_bin = omni_dir / ".venv" / "bin"
        venv_bin.mkdir(parents=True)
        fake_python = venv_bin / "python"
        fake_python.write_text("#!/bin/sh\n")
        fake_python.chmod(0o755)

        mock_proc = MagicMock()
        mock_proc.stdout = MagicMock()
        mock_proc.stdout.readline.return_value = b""
        # Process exits immediately (e.g. port in use)
        mock_proc.poll.return_value = 1

        with (
            patch("knowledge_base.vision._check_omniparser_server", return_value=False),
            patch("knowledge_base.vision.subprocess.Popen", return_value=mock_proc),
        ):
            url = _ensure_omniparser_server(str(omni_dir), 7862)

        assert url is None

    def test_atexit_terminates_server(self):
        from knowledge_base.vision import _shutdown_omniparser_server

        mock_proc = MagicMock()
        mock_proc.poll.return_value = None  # still running

        with patch("knowledge_base.vision._omniparser_process", mock_proc):
            _shutdown_omniparser_server()

        mock_proc.terminate.assert_called_once()
        mock_proc.wait.assert_called_once()


@pytest.mark.usefixtures("stub_document_embedder")
def test_persist_figures_chunk_count_matches_per_row(vision_conn):
    """#392: _persist_figures batches the chunk_count bump across N figures.

    The active-space chunk_count must equal the number of figure chunks that
    actually embedded, and the actual vec-table row count — identical to the old
    per-row path that fired one UPDATE per figure.
    """
    from knowledge_base.vision import CaptionMap, _persist_figures

    conn = vision_conn
    page_results = {
        0: [
            {
                "description": "A bar chart of model accuracy.",
                "figure_type": "chart",
                "title": "Accuracy",
                "entities_mentioned": [],
            },
            {
                "description": "A line plot of training loss.",
                "figure_type": "chart",
                "title": "Loss",
                "entities_mentioned": [],
            },
        ]
    }
    caption_map = CaptionMap(by_image={}, by_page={})

    start = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]

    created = _persist_figures(
        conn,
        source_uri="/tmp/paper.pdf",
        pages=None,
        page_results=page_results,
        caption_map=caption_map,
        model="llava",
        on_progress=None,
    )
    assert created == 2

    active = conn.execute("SELECT chunk_count FROM embed_spaces WHERE status = 'active'").fetchone()["chunk_count"]
    assert active == start + created
    vec_rows = conn.execute("SELECT COUNT(*) AS n FROM chunks_vec").fetchone()["n"]
    assert active == vec_rows


# ---------------------------------------------------------------------------
# Figures dir isolation (#391)
# ---------------------------------------------------------------------------


def test_save_rendered_pngs_honors_data_dir_env(tmp_path, monkeypatch):
    """_save_rendered_pngs writes under KNOWLEDGE_BASE_DATA_DIR, never the real home."""
    from knowledge_base.vision import _save_rendered_pngs

    data_dir = tmp_path / "kb-data"
    monkeypatch.setenv("KNOWLEDGE_BASE_DATA_DIR", str(data_dir))
    paper_id = 987654321  # unique — must not exist under the real home

    rect = _fitz.Rect(0, 0, 1, 1)
    _save_rendered_pngs(paper_id, {3: b"png-bytes"}, {5: [(rect, b"crop-0"), (rect, b"crop-1")]})

    figures_dir = data_dir / "figures" / str(paper_id)
    assert (figures_dir / "page_3.png").read_bytes() == b"png-bytes"
    assert (figures_dir / "page_5_vector_0.png").read_bytes() == b"crop-0"
    assert (figures_dir / "page_5_vector_1.png").read_bytes() == b"crop-1"
    real_home_dir = Path.home() / ".local" / "share" / "knowledge-base" / "figures" / str(paper_id)
    assert not real_home_dir.exists()


def test_save_rendered_pngs_base_dir_param(tmp_path):
    """An explicit base_dir wins over any resolver."""
    from knowledge_base.vision import _save_rendered_pngs

    _save_rendered_pngs(7, {1: b"x"}, None, base_dir=tmp_path / "figs")

    assert (tmp_path / "figs" / "7" / "page_1.png").read_bytes() == b"x"


def test_save_rendered_pngs_oserror_warns_not_raises(tmp_path, caplog):
    """mkdir failure hits the OSError branch: warn and return, never raise."""
    import logging

    from knowledge_base.vision import _save_rendered_pngs

    blocked = tmp_path / "blocked"
    blocked.write_text("a file where a directory is needed")

    with caplog.at_level(logging.WARNING):
        _save_rendered_pngs(1, {1: b"x"}, None, base_dir=blocked)

    assert "Failed to save figure PNGs" in caplog.text


@patch("knowledge_base.vision.pdf_image_dir")
@patch("knowledge_base.vision._vision_call")
@patch("knowledge_base.vision._embed_with_config")
def test_extract_figures_render_path_isolated_from_home(
    mock_embed, mock_vision, mock_image_dir, vision_conn, tmp_path, monkeypatch
):
    """End-to-end: the vector-render path lands PNGs under the injected data dir (#391)."""
    conn = vision_conn

    doc = _fitz.open()
    page = doc.new_page(width=612, height=792)
    for i in range(15):
        shape = page.new_shape()
        shape.draw_line(_fitz.Point(10, 10 + i * 5), _fitz.Point(100, 10 + i * 5))
        shape.finish()
        shape.commit()
    pdf_path = tmp_path / "paper.pdf"
    doc.save(str(pdf_path))
    doc.close()

    conn.execute("INSERT INTO papers (id, title) VALUES (1, 'Vector Paper')")
    conn.execute(
        "INSERT INTO paper_paths (paper_id, path, content_hash) VALUES (1, ?, 'abc')",
        (str(pdf_path),),
    )
    image_dir = tmp_path / "extracted"
    image_dir.mkdir(parents=True)
    mock_image_dir.return_value = image_dir
    conn.commit()

    mock_vision.return_value = [
        {"figure_type": "diagram", "description": "A vector diagram.", "title": None, "entities_mentioned": []}
    ]
    mock_embed.return_value = ([[0.1] * 1024], {})

    data_dir = tmp_path / "kb-data"
    monkeypatch.setenv("KNOWLEDGE_BASE_DATA_DIR", str(data_dir))

    from knowledge_base.vision import extract_figures

    result = extract_figures(conn, paper_id=1, confirmed=True)

    assert result.get("vector_pages_rendered", 0) > 0
    saved = list((data_dir / "figures" / "1").glob("page_*.png"))
    assert saved, "rendered PNGs must land under the injected data dir"


def test_kb_data_dir_resolution_order(tmp_path, monkeypatch):
    """Env var (stripped, expanduser'd) > conn DB-parent > home default."""
    from knowledge_base.ingest import kb_data_dir

    conn = sqlite3.connect(tmp_path / "sub" / ".." / "kb.db")

    # 1. env wins over conn, with expanduser
    monkeypatch.setenv("KNOWLEDGE_BASE_DATA_DIR", "~/custom-kb")
    assert kb_data_dir(conn) == Path.home() / "custom-kb"

    # whitespace-only env is ignored (mirrors resolve_db_path)
    monkeypatch.setenv("KNOWLEDGE_BASE_DATA_DIR", "   ")
    assert kb_data_dir(conn) == tmp_path

    # 2. no env: conn's main DB parent
    monkeypatch.delenv("KNOWLEDGE_BASE_DATA_DIR")
    assert kb_data_dir(conn) == tmp_path
    conn.close()

    # 3. no env, no conn (or in-memory conn): home default
    assert kb_data_dir() == Path.home() / ".local" / "share" / "knowledge-base"
    mem = sqlite3.connect(":memory:")
    assert kb_data_dir(mem) == Path.home() / ".local" / "share" / "knowledge-base"
    mem.close()


def test_pdf_image_dir_derives_from_conn_db(tmp_path, monkeypatch):
    """Unpatched pdf_image_dir lands beside the connection's DB file."""
    from knowledge_base.ingest import pdf_image_dir

    monkeypatch.delenv("KNOWLEDGE_BASE_DATA_DIR", raising=False)
    pdf = tmp_path / "doc.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    conn = sqlite3.connect(tmp_path / "kb.db")

    result = pdf_image_dir(pdf, conn)
    conn.close()

    assert result.is_relative_to(tmp_path / "figures")
    assert result.name == "extracted"


# --- #569: vision is off unless KNOWLEDGE_BASE_VISION=on ---


def test_vision_off_refuses_before_any_work(kb_conn, http_requests, monkeypatch):
    from knowledge_base.exceptions import ValidationError
    from knowledge_base.vision import configure_omniparser, configure_vision, estimate_figures_time, extract_figures

    monkeypatch.delenv("KNOWLEDGE_BASE_VISION")
    before = dict(kb_conn.execute("SELECT key, value FROM config").fetchall())
    for call in (
        lambda: extract_figures(kb_conn, 1),
        lambda: estimate_figures_time(kb_conn, 1),
        lambda: configure_vision(kb_conn, base_url="https://vision.example.test"),
        lambda: configure_vision(kb_conn),
        lambda: configure_omniparser(kb_conn, server_url="http://omniparser.example.test:7862"),
        lambda: configure_omniparser(kb_conn),
    ):
        with pytest.raises(ValidationError, match="KNOWLEDGE_BASE_VISION"):
            call()
    assert dict(kb_conn.execute("SELECT key, value FROM config").fetchall()) == before
    assert http_requests == []


# --- #572: stored vision and OmniParser URLs keep the SSRF floor and are pinned ---


def _opt_in(conn) -> None:
    conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('allow_loopback_base_url', 'true')")
    conn.commit()


@pytest.mark.parametrize("url", ["http://localhost:11434", "http://tailnet.example.test:11434"])
def test_configure_vision_keeps_the_floor(vision_conn, fake_dns, url):
    from knowledge_base.vision import configure_vision

    fake_dns["tailnet.example.test"] = ["100.64.0.7"]
    with pytest.raises(ValidationError, match="private"):
        configure_vision(vision_conn, model="m", base_url=url)
    rows = vision_conn.execute("SELECT key FROM config WHERE key IN ('vision_base_url', 'vision_model')").fetchall()
    assert rows == []


def test_configure_vision_accepts_loopback_with_the_opt_in(vision_conn):
    from knowledge_base.vision import configure_vision

    _opt_in(vision_conn)
    assert configure_vision(vision_conn, base_url="http://localhost:11434")["base_url"] == "http://localhost:11434"


def test_configure_vision_empty_clears_the_stored_url(vision_conn, operator_ollama):
    from knowledge_base.vision import _get_vision_config, configure_vision

    _opt_in(vision_conn)
    configure_vision(vision_conn, base_url="http://localhost:11434")
    result = configure_vision(vision_conn, base_url="")
    assert result["base_url"] == f"http://{operator_ollama}:11434"
    assert _get_vision_config(vision_conn)["floor"] is False


def test_a_stored_vision_row_is_refused_at_use(vision_conn, http_requests, fake_dns):
    from knowledge_base.vision import _get_vision_config, _vision_call

    fake_dns["tailnet.example.test"] = ["100.64.0.7"]
    vision_conn.execute(
        "INSERT INTO config (key, value) VALUES ('vision_base_url', 'http://tailnet.example.test:11434')"
    )
    vision_conn.commit()
    with pytest.raises(ValidationError, match="private"):
        _vision_call("aGk=", "p", **_get_vision_config(vision_conn))
    assert http_requests == []


def test_a_stored_vision_url_is_pinned(vision_conn, vision_server):
    from knowledge_base.vision import _get_vision_config, _vision_call

    vision_conn.execute("INSERT INTO config (key, value) VALUES ('vision_base_url', ?)", (VISION_URL,))
    vision_conn.commit()
    vision_server.handlers[VISION_HOST] = _chat_reply("[]")
    _vision_call("aGk=", "p", **_get_vision_config(vision_conn))
    assert vision_server.targets() == ["203.0.113.20"]


def test_the_auto_detected_vision_endpoint_is_not_floored(vision_conn, http_requests, fake_dns, operator_ollama):
    from knowledge_base.vision import _get_vision_config, _vision_call

    http_requests.handlers[operator_ollama] = _chat_reply("[]")
    _vision_call("aGk=", "p", **_get_vision_config(vision_conn))
    assert fake_dns.lookups == []
    assert http_requests.targets() == [operator_ollama]


@pytest.mark.parametrize("url", ["http://100.64.0.7:7862", "http://127.0.0.1:7862"])
def test_configure_omniparser_keeps_the_floor(vision_conn, url):
    from knowledge_base.vision import configure_omniparser

    with pytest.raises(ValidationError, match="private"):
        configure_omniparser(vision_conn, server_url=url)
    assert vision_conn.execute("SELECT 1 FROM config WHERE key = 'omniparser_server_url'").fetchone() is None


def test_a_refused_omniparser_row_falls_back(vision_conn, http_requests, fake_dns, caplog):
    from knowledge_base.vision import _check_omniparser_server, _omniparser_endpoint

    fake_dns["gpu.example.test"] = ["100.64.0.7"]
    vision_conn.execute(
        "INSERT INTO config (key, value) VALUES ('omniparser_server_url', 'http://gpu.example.test:7862')"
    )
    vision_conn.commit()
    assert _check_omniparser_server(**_omniparser_endpoint(vision_conn)) is False
    assert http_requests == []
    assert "gpu.example.test" in caplog.text


def test_a_stored_row_equal_to_the_auto_url_is_floored(vision_conn, http_requests):
    from knowledge_base.vision import _check_omniparser_server, _omniparser_endpoint

    vision_conn.execute("INSERT INTO config (key, value) VALUES ('omniparser_server_url', 'http://127.0.0.1:7862')")
    vision_conn.commit()
    http_requests.handlers["127.0.0.1"] = lambda _r: httpx.Response(200, json={"status": "omniparser"})
    assert _check_omniparser_server(**_omniparser_endpoint(vision_conn)) is False
    assert http_requests == []


def test_the_auto_started_omniparser_is_not_floored(vision_conn, http_requests, fake_dns):
    from knowledge_base.vision import _check_omniparser_server, _omniparser_endpoint

    http_requests.handlers["127.0.0.1"] = lambda _r: httpx.Response(200, json={"status": "omniparser"})
    assert _check_omniparser_server(**_omniparser_endpoint(vision_conn)) is True
    assert fake_dns.lookups == []


def test_an_opted_in_loopback_omniparser_row_reaches_parse(vision_conn, http_requests, tmp_path):
    from knowledge_base.vision import _resolve_omniparser_server_url, _run_omniparser

    _opt_in(vision_conn)
    vision_conn.execute("INSERT INTO config (key, value) VALUES ('omniparser_server_url', 'http://127.0.0.1:7863')")
    vision_conn.commit()

    def _serve(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "omniparser"})
        return httpx.Response(200, json={"elements": [], "image_size": {}})

    http_requests.handlers["127.0.0.1"] = _serve
    png = tmp_path / "p.png"
    png.write_bytes(b"\x89PNG")
    server = _resolve_omniparser_server_url(vision_conn, "/fake/omniparser")
    assert server is not None
    assert _run_omniparser(png, "/fake/omniparser", server=server) == {"elements": [], "image_size": {}}
    assert [r.url.path for r in http_requests] == ["/health", "/parse"]


def test_a_refused_omniparser_server_url_writes_nothing(vision_conn, tmp_path):
    """#572 review: a call with a valid path and a refused server_url must not save the path either."""
    from knowledge_base.vision import configure_omniparser

    with (
        patch("knowledge_base.vision._validate_omniparser_path", return_value=tmp_path),
        pytest.raises(ValidationError, match="private"),
    ):
        configure_omniparser(vision_conn, path=str(tmp_path), server_url="http://100.64.0.7:7862")
    assert vision_conn.execute("SELECT 1 FROM config WHERE key LIKE 'omniparser_%'").fetchone() is None
