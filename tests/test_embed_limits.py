"""#604: no embedding input exceeds the served artifact's max_input_tokens, as the server counts it.

``bounded_embedder`` plays llama-server at the httpx transport: ``/tokenize`` counts one token per
whitespace-separated word plus the EOS it appends, and ``/v1/embeddings`` refuses a whole request with
the 400 ``exceed_context_size_error`` as soon as one input counts more than ``LIMIT``.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from knowledge_base.db import release_chunks
from tests.conftest import add_chunk

LIMIT = 64
DIM = 8


def count(text: str) -> int:
    return len(text.split()) + 1


class BoundedEmbedder:
    def __init__(self) -> None:
        self.inputs: list[list[str]] = []
        self.refused = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if request.url.path == "/tokenize":
            assert body["add_special"] is True
            return httpx.Response(200, json={"tokens": [0] * count(body["content"])})
        self.inputs.append(body["input"])
        over = [n for n in map(count, body["input"]) if n > LIMIT]
        if over:
            self.refused += 1
            return httpx.Response(
                400,
                json={
                    "error": {
                        "code": 400,
                        "message": f"request ({over[0]} tokens) exceeds the available context size",
                        "type": "exceed_context_size_error",
                    }
                },
            )
        vectors = [[1.0] + [0.0] * (DIM - 1) for _ in body["input"]]
        return httpx.Response(200, json={"data": [{"index": i, "embedding": v} for i, v in enumerate(vectors)]})


@pytest.fixture
def bounded_embedder(monkeypatch, fake_dns, http_requests) -> BoundedEmbedder:
    for name, value in {
        "KNOWLEDGE_BASE_EMBED_PROVIDER": "llama.cpp",
        "KNOWLEDGE_BASE_EMBED_MODEL": "Qwen/Qwen3-Embedding-0.6B",
        "KNOWLEDGE_BASE_EMBED_DIM": str(DIM),
        "KNOWLEDGE_BASE_EMBED_URL": "http://embedder.example.test",
        "KNOWLEDGE_BASE_EMBED_ARTIFACT_SHA256": "a" * 64,
        "KNOWLEDGE_BASE_EMBED_POOLING": "last",
        "KNOWLEDGE_BASE_EMBED_NORMALIZATION": "l2",
        "KNOWLEDGE_BASE_EMBED_MAX_INPUT_TOKENS": str(LIMIT),
    }.items():
        monkeypatch.setenv(name, value)
    fake_dns["embedder.example.test"] = ["100.64.0.10"]
    stub = BoundedEmbedder()
    http_requests.handlers["embedder.example.test"] = stub
    return stub


@pytest.fixture
def conn(bounded_embedder) -> sqlite3.Connection:
    from knowledge_base.db import open_declared_db

    return open_declared_db()


def test_an_over_length_folder_summary_no_longer_fails_its_batch(conn, bounded_embedder):
    from knowledge_base.folder_summaries import update_folder_summary

    for i in range(3):  # each file contributes 200 characters of two-character words to the summary
        add_chunk(conn, "ab " * 100, source_uri=f"/docs/f/file{i}.md", content_hash=f"h{i}")
    conn.commit()
    summary_tokens = count(" ".join(f"file{i}.md: " + ("ab " * 100)[:200] for i in range(3)))
    assert summary_tokens > LIMIT

    assert update_folder_summary(conn, "/docs/f") is True
    assert conn.execute("SELECT COUNT(*) FROM folder_summaries_vec").fetchone()[0] == 1
    assert bounded_embedder.refused == 0
    ((sent,),) = bounded_embedder.inputs
    assert count(sent) <= LIMIT
    summary = conn.execute("SELECT summary FROM folder_summaries WHERE folder_path = '/docs/f'").fetchone()[0]
    assert _folder_truncations(conn) == [("/docs/f", _active_space(conn), count(summary), count(sent))]


def _active_space(conn: sqlite3.Connection) -> str:
    return conn.execute("SELECT name FROM embed_spaces WHERE status = 'active'").fetchone()[0]


def _folder_truncations(conn: sqlite3.Connection) -> list[tuple]:
    return [
        tuple(r)
        for r in conn.execute(
            "SELECT folder_path, space_name, tokens_before, tokens_after FROM folder_summary_truncations"
            " ORDER BY folder_path"
        )
    ]


def _empty_folder(conn: sqlite3.Connection) -> None:
    for chunk_id, uri in conn.execute("SELECT id, source_uri FROM passages").fetchall():
        release_chunks(conn, uri, [chunk_id])


def _folder_of(conn: sqlite3.Connection, n_files: int, words: int) -> None:
    """*n_files* documents in /docs/f whose first chunks hold *words* two-character words each."""
    _empty_folder(conn)
    for i in range(n_files):
        add_chunk(conn, "ab " * words, source_uri=f"/docs/f/file{i}.md", content_hash=f"h{words}-{i}")
    conn.commit()


def test_a_folder_summary_that_fits_leaves_no_truncation_record(conn, bounded_embedder):
    from knowledge_base.folder_summaries import update_folder_summary

    _folder_of(conn, 1, 10)
    assert update_folder_summary(conn, "/docs/f") is True
    assert conn.execute("SELECT COUNT(*) FROM folder_summaries_vec").fetchone()[0] == 1
    assert _folder_truncations(conn) == []


def test_a_refresh_that_fits_clears_the_folder_truncation_record(conn, bounded_embedder):
    from knowledge_base.folder_summaries import update_folder_summary

    _folder_of(conn, 3, 100)
    assert update_folder_summary(conn, "/docs/f") is True
    assert len(_folder_truncations(conn)) == 1

    _folder_of(conn, 1, 10)
    assert update_folder_summary(conn, "/docs/f") is True
    assert _folder_truncations(conn) == []
    assert conn.execute("SELECT COUNT(*) FROM folder_summaries_vec").fetchone()[0] == 1


def test_a_dropped_folder_summary_takes_its_truncation_record(conn, bounded_embedder):
    from knowledge_base.folder_summaries import update_folder_summary

    _folder_of(conn, 3, 100)
    assert update_folder_summary(conn, "/docs/f") is True
    _empty_folder(conn)
    conn.commit()
    assert update_folder_summary(conn, "/docs/f") is False
    assert conn.execute("SELECT COUNT(*) FROM folder_summaries").fetchone()[0] == 0
    assert _folder_truncations(conn) == []


def test_re_embed_records_the_folder_summaries_its_promotion_cuts(conn, bounded_embedder):
    from knowledge_base.embed_swap import re_embed
    from knowledge_base.folder_summaries import update_folder_summary

    _folder_of(conn, 3, 100)
    assert update_folder_summary(conn, "/docs/f") is True
    (before,) = _folder_truncations(conn)

    result = re_embed(conn)

    assert _folder_truncations(conn) == [(before[0], result["space"], *before[2:])]


#: One section of 3 x LIMIT distinct words, under the 1,000 characters every chunker keeps as one chunk.
WORDS = [f"w{i}" for i in range(3 * LIMIT)]
SECTION = " ".join(WORDS)


def _stored(conn: sqlite3.Connection, source_uri: str) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT content, metadata FROM passages WHERE source_uri = ? ORDER BY chunk_index", (source_uri,)
    ).fetchall()


def _assert_split(conn: sqlite3.Connection, embedder: BoundedEmbedder, source_uri: str, text: str) -> list:
    rows = _stored(conn, source_uri)
    assert embedder.refused == 0
    assert len(rows) > 1
    assert all(count(row["content"]) <= LIMIT for row in rows)
    assert "".join(row["content"] for row in rows) == text
    return [json.loads(row["metadata"]) for row in rows]


def test_an_over_length_markdown_section_is_split_not_failed(conn, bounded_embedder, tmp_path):
    from knowledge_base.ingest import ingest_file

    path = tmp_path / "notes.md"
    path.write_text(SECTION)
    ingest_file(conn, path)
    _assert_split(conn, bounded_embedder, path.resolve().as_posix(), SECTION)


def test_an_over_length_semantic_pdf_section_is_split_with_each_piece_s_own_images(
    conn, bounded_embedder, tmp_path, monkeypatch
):
    from knowledge_base import ingest

    words = [*WORDS[: LIMIT * 2], "![](fig.png)", *WORDS[LIMIT * 2 :]]
    text = "## Methods\n\n" + " ".join(words)
    monkeypatch.setattr(ingest, "_extract_pdf_markdown", lambda _path, image_dir=None: (text, {0: 1}))
    conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('chunk_strategy', 'semantic')")
    conn.commit()
    path = tmp_path / "paper.pdf"
    path.write_bytes(b"%PDF-1.7 not parsed: the extractor is patched")
    ingest.ingest_file(conn, path)
    metas = _assert_split(conn, bounded_embedder, path.resolve().as_posix(), text)
    assert [meta.get("images") for meta in metas].count(["fig.png"]) == 1
    assert sum("images" in meta for meta in metas) == 1
    assert all(meta["pages"] == [1] for meta in metas)


def test_an_image_reference_cut_by_the_split_still_lists_its_image(conn, bounded_embedder, tmp_path, monkeypatch):
    from knowledge_base import ingest

    caption = " ".join(f"c{i}" for i in range(LIMIT + 16))  # longer than a piece, so a cut falls inside it
    words = [*WORDS[: LIMIT - 5], f"![{caption}](fig.png)", *WORDS[LIMIT - 5 :]]
    text = "## Methods\n\n" + " ".join(words)
    monkeypatch.setattr(ingest, "_extract_pdf_markdown", lambda _path, image_dir=None: (text, {0: 1}))
    conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('chunk_strategy', 'semantic')")
    conn.commit()
    path = tmp_path / "paper.pdf"
    path.write_bytes(b"%PDF-1.7 not parsed: the extractor is patched")
    ingest.ingest_file(conn, path)
    metas = _assert_split(conn, bounded_embedder, path.resolve().as_posix(), text)
    rows = _stored(conn, path.resolve().as_posix())
    assert not any("![" in row["content"] and "](fig.png)" in row["content"] for row in rows)
    assert [meta.get("images") for meta in metas].count(["fig.png"]) == 1


def test_an_image_reference_on_its_own_line_is_never_cut(conn, bounded_embedder, tmp_path, monkeypatch):
    from knowledge_base import ingest

    caption = " ".join(f"c{i}" for i in range(10))
    text = "## Methods\n\n" + " ".join(WORDS[: LIMIT - 5]) + f"\n![{caption}](fig.png)\n" + " ".join(WORDS[LIMIT:])
    monkeypatch.setattr(ingest, "_extract_pdf_markdown", lambda _path, image_dir=None: (text, {0: 1}))
    conn.execute("INSERT OR REPLACE INTO config (key, value) VALUES ('chunk_strategy', 'semantic')")
    conn.commit()
    path = tmp_path / "paper.pdf"
    path.write_bytes(b"%PDF-1.7 not parsed: the extractor is patched")
    ingest.ingest_file(conn, path)
    _assert_split(conn, bounded_embedder, path.resolve().as_posix(), text)
    assert any(f"![{caption}](fig.png)" in row["content"] for row in _stored(conn, path.resolve().as_posix()))


def test_an_over_length_python_function_is_split_into_named_pieces(conn, bounded_embedder, tmp_path):
    from knowledge_base.ingest import ingest_file

    source = f'def f():\n    s = "{SECTION}"\n    return s'
    path = tmp_path / "mod.py"
    path.write_text(source + "\n")
    ingest_file(conn, path)
    metas = _assert_split(conn, bounded_embedder, path.resolve().as_posix(), source)
    assert [meta["name"] for meta in metas] == [f"f[{k}]" for k in range(len(metas))]
    assert {(meta["start_line"], meta["end_line"]) for meta in metas} == {(1, 3)}


def test_an_over_length_stored_text_is_split_not_failed(conn, bounded_embedder):
    from knowledge_base.ingest import ingest_text

    ingest_text(conn, SECTION, source_uri="/docs/stored.md", source_type="markdown")
    _assert_split(conn, bounded_embedder, "/docs/stored.md", SECTION)


def test_a_space_recording_another_limit_is_refused_before_any_request(conn, bounded_embedder, http_requests):
    """A space's limit can only be the declaration's: one recording another is never embedded into (#573's check)."""
    from knowledge_base.embed_swap import backfill_space, create_space
    from knowledge_base.exceptions import EmbeddingModelMismatchError

    add_chunk(conn, SECTION, source_uri="/docs/a.md")
    conn.commit()
    create_space(conn, "alt", "Qwen/Qwen3-Embedding-0.6B", DIM)
    conn.execute("UPDATE embed_spaces SET max_input_tokens = ? WHERE name = 'alt'", (LIMIT * 2,))
    conn.commit()
    with pytest.raises(EmbeddingModelMismatchError, match="max_input_tokens"):
        backfill_space(conn, "alt")
    assert http_requests == []


def test_re_ingesting_an_unchanged_file_counts_nothing(conn, bounded_embedder, http_requests, tmp_path):
    from knowledge_base.ingest import ingest_file

    path = tmp_path / "short.md"
    path.write_text("A short note that fits.")
    ingest_file(conn, path)
    before = len(http_requests)
    assert ingest_file(conn, path)["chunks_skipped"] == 1
    assert [r.url.path for r in http_requests[before:]] == []


def test_a_piece_the_limit_split_cuts_is_still_a_redaction_fixpoint(conn, bounded_embedder, monkeypatch):
    """#592: the split can cut mid-word, which a redaction rule reads as a boundary: each stored piece is scrubbed."""
    from knowledge_base import ingest
    from knowledge_base.redact import scrub

    monkeypatch.setattr(ingest, "split_inputs", lambda texts, cfg: [[t[:400], t[400:]] for t in texts])
    text = "x" * 399 + "_me_" + "0" * 32 + " plain words"
    ingest.ingest_text(conn, text, source_uri="/docs/cut.md", source_type="markdown")
    contents = [r[0] for r in conn.execute("SELECT content FROM passages WHERE source_uri = '/docs/cut.md'")]
    assert len(contents) == 2
    assert all(c == scrub(c) for c in contents)


def test_re_ingesting_a_file_whose_chunk_redaction_changed_counts_nothing(
    conn, bounded_embedder, http_requests, tmp_path
):
    """#592 with #604: the split's stored-chunk lookup hashes the text that is stored, the scrubbed one."""
    from knowledge_base.ingest import ingest_file

    path = tmp_path / "edge.md"
    # The second 1000-character window starts at "me_", which the per-chunk scrub then redacts.
    path.write_text("x" * 799 + "_me_" + "0" * 32 + " " + "word " * 40)  # each chunk fits the limit
    ingest_file(conn, path)
    before = len(http_requests)
    assert ingest_file(conn, path)["chunks_added"] == 0
    assert [r.url.path for r in http_requests[before:]] == []


@pytest.mark.parametrize(
    ("before", "repeat"),
    [("w" * 329 + "(", 4), ("(", 16), ("", 16)],
    ids=["cut-before-the-link", "cut-after-a-link-near-the-start", "cut-after-a-leading-link"],
)
def test_the_limit_split_does_not_cut_a_link_that_fits(before, repeat):
    """#592: a link is not redacted, so the input-limit split moves a cut out of a link, to its start or its end."""
    from knowledge_base.embeddings import split_to_limit
    from knowledge_base.redact import link_extents

    link = "https://maps.example.test/api?key=" + "Ab3dE5fG7hI9jK1lM2nO" * repeat
    text = before + link + ")" + "v" * 600  # no whitespace for _fit's own pull-back to reach

    def by_chars(t: str) -> int:  # cuts anywhere, as a subword tokenizer can
        return len(t) // 4 + 1

    pieces = split_to_limit(text, 100, by_chars)
    assert "".join(pieces) == text
    cuts, at = [], 0
    for piece in pieces[:-1]:
        at += len(piece)
        cuts.append(at)
    assert all(not (s < c < e) for c in cuts for s, e in link_extents(text))
    assert all(by_chars(p) <= 100 and len(p) > 1 for p in pieces)


@pytest.mark.parametrize(
    "text",
    [
        "w" * 50 + "(" + "https://maps.example.test/api?key=" + "Ab3dE5fG7hI9jK1lM2nO" * 30 + ")" + "v" * 300,
        "w" * 50 + "(" + "https://maps.example.test/api?key=" + "Ab3dE5fG7hI9jK1lM2nO" * 300 + ")",
    ],
    ids=["a-link-over-the-limit", "a-link-past-the-lookahead"],
)
def test_the_limit_split_still_ends_when_a_link_cannot_be_kept_whole(text):
    """#592: when neither edge of a link fits, the split keeps its own cut, so it ends and every piece fits."""
    from knowledge_base.embeddings import split_to_limit

    def by_chars(t: str) -> int:
        return len(t) // 4 + 1

    pieces = split_to_limit(text, 100, by_chars)
    assert "".join(pieces) == text
    assert all(by_chars(p) <= 100 for p in pieces)


def test_an_ingest_sends_one_input_per_request_by_default(conn, bounded_embedder, tmp_path):
    from knowledge_base.ingest import ingest_file

    path = tmp_path / "notes.md"
    path.write_text(SECTION)
    ingest_file(conn, path)
    assert len(bounded_embedder.inputs) > 1  # the section is split into several pieces
    assert {len(sent) for sent in bounded_embedder.inputs} == {1}


def test_an_ingest_groups_inputs_by_the_declared_batch_size(conn, bounded_embedder, tmp_path, monkeypatch):
    from knowledge_base.ingest import ingest_file

    monkeypatch.setenv("KNOWLEDGE_BASE_EMBED_BATCH_SIZE", "2")
    path = tmp_path / "notes.md"
    path.write_text(SECTION)
    ingest_file(conn, path)
    assert max(len(sent) for sent in bounded_embedder.inputs) == 2


#: Long stored texts, each word holding a sentinel no report may carry.
LONG = " ".join(f"zqxsentinel{i}" for i in range(2 * LIMIT))
LONGER = " ".join(f"zqxsentinel{i}" for i in range(3 * LIMIT))
SHORT = "a short stored note"


def _store(conn: sqlite3.Connection, *chunks: tuple[str, str]) -> list[int]:
    """Insert chunks raw, as stored before #604 split long ones; their ids in order."""
    ids = [add_chunk(conn, text, source_uri=uri, content_hash=f"h{n}") for n, (uri, text) in enumerate(chunks)]
    conn.commit()
    return [i for i in ids if i is not None]


def test_a_backfill_reports_each_stored_chunk_it_truncates(conn, bounded_embedder, http_requests):
    from knowledge_base.embed_swap import backfill_space, create_space
    from knowledge_base.routes import embeddings as routes

    fits = f"{SHORT} " * 4  # too many bytes to go uncounted (#707)
    old, _, older = _store(conn, ("/docs/old.md", LONG), ("/docs/new.md", fits), ("/docs/older.md", LONGER))
    create_space(conn, "alt", "Qwen/Qwen3-Embedding-0.6B", DIM)

    result = backfill_space(conn, "alt")

    assert bounded_embedder.refused == 0
    sent = [t for batch in bounded_embedder.inputs for t in batch if t.startswith("zqxsentinel")]
    assert [count(t) <= LIMIT for t in sent] == [True, True]
    assert result["truncated_chunks"] == [
        {"chunk_id": old, "source_uri": "/docs/old.md", "tokens_before": count(LONG), "tokens_after": count(sent[0])},
        {
            "chunk_id": older,
            "source_uri": "/docs/older.md",
            "tokens_before": count(LONGER),
            "tokens_after": count(sent[1]),
        },
    ]
    with patch.object(routes, "_get_conn", return_value=conn):
        tool = routes.backfill_embed_space_tool("alt")
    assert json.loads(tool)["truncated_chunks"] == result["truncated_chunks"]
    assert "zqxsentinel" not in json.dumps(result)
    assert "zqxsentinel" not in tool
    counted = [json.loads(r.content)["content"] for r in http_requests if r.url.path == "/tokenize"]
    assert counted.count(fits) == 1


def test_a_resumed_backfill_still_reports_the_truncations_of_its_interrupted_run(conn, bounded_embedder, http_requests):
    from knowledge_base.embed_swap import backfill_space, create_space

    old, _, older = _store(conn, ("/docs/old.md", LONG), ("/docs/new.md", SHORT), ("/docs/older.md", LONGER))
    create_space(conn, "alt", "Qwen/Qwen3-Embedding-0.6B", DIM)
    requests = 0

    def fail_the_second_request(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        if request.url.path == "/v1/embeddings":
            requests += 1
            if requests == 2:
                return httpx.Response(500, json={"error": "down"})
        return bounded_embedder(request)

    http_requests.handlers["embedder.example.test"] = fail_the_second_request
    with pytest.raises(httpx.HTTPStatusError):
        backfill_space(conn, "alt", batch_size=1)

    result = backfill_space(conn, "alt", batch_size=1)

    assert [entry["chunk_id"] for entry in result["truncated_chunks"]] == [old, older]
    assert "zqxsentinel" not in json.dumps(result)


def test_re_embed_reports_the_chunks_its_backfill_truncates(conn, bounded_embedder):
    from knowledge_base.embed_swap import re_embed

    (chunk,) = _store(conn, ("/docs/old.md", LONG))

    result = re_embed(conn)

    assert [(e["chunk_id"], e["source_uri"]) for e in result["truncated_chunks"]] == [(chunk, "/docs/old.md")]
    assert "zqxsentinel" not in json.dumps(result)


#: Two token shapes a redaction rule matches, built here and nowhere committed as one (#638).
SECRET_A = "ghp_" + "Aq7Xw3Rt9Lp2Vb6Nm4Kc8Hd1Fs5Gj0Ay"
SECRET_B = "ghp_" + "Dq7Xw3Rt9Lp2Vb6Nm4Kc8Hd1Fs5Gj0Ay"


def _windows(text: str, size: int = 12) -> set[str]:
    return {text[i : i + size] for i in range(len(text) - size + 1)}


def _store_dirty(conn: sqlite3.Connection) -> tuple[int, int]:
    """A short and a long row stored before redaction; their content changes on rewrite, so the trigger fires."""

    ids = [
        add_chunk(conn, text, source_uri=uri)
        for uri, text in (("/docs/short.md", "a short note " + SECRET_A), ("/docs/long.md", LONG + " " + SECRET_B))
    ]
    conn.commit()
    short, long = (int(i or 0) for i in ids)
    return short, long


def test_a_rewrite_records_and_reports_the_chunk_it_re_embeds_cut(conn, bounded_embedder, capsys):
    import os

    from knowledge_base.db import get_connection
    from knowledge_base.indexer import main

    _short, long = _store_dirty(conn)
    (active,) = conn.execute("SELECT name FROM embed_spaces WHERE status = 'active'").fetchone()
    conn.close()

    with pytest.raises(SystemExit) as done:
        main(["--db", os.environ["KNOWLEDGE_BASE_DB"], "redact", "--rewrite"])
    out, err = capsys.readouterr()

    assert done.value.code in (0, None)
    assert bounded_embedder.refused == 0
    (sent,) = [t for batch in bounded_embedder.inputs for t in batch if t.startswith("zqxsentinel")]
    check = get_connection(Path(os.environ["KNOWLEDGE_BASE_DB"]))
    try:
        (stored,) = check.execute("SELECT content FROM chunks WHERE id = ?", (long,)).fetchone()
        rows = [
            tuple(r)
            for r in check.execute("SELECT chunk_id, space_name, tokens_before, tokens_after FROM embed_truncations")
        ]
    finally:
        check.close()
    assert rows == [(long, active, count(stored), count(sent))]
    assert json.loads(out)["truncated_chunks"] == [
        {"chunk_id": long, "source_uri": "/docs/long.md", "tokens_before": count(stored), "tokens_after": count(sent)}
    ]
    for secret in (SECRET_A, SECRET_B):
        assert not _windows(secret) & _windows(out + err)
    assert "zqxsentinel" not in out + err


def test_a_resumed_rewrite_still_reports_the_cut_its_interrupted_run_stored(conn, bounded_embedder, monkeypatch):
    from knowledge_base import redact_store
    from knowledge_base.exceptions import KnowledgeBaseError

    _short, long = _store_dirty(conn)

    def boom(*_a, **_k):
        raise KnowledgeBaseError("interrupted after the rows committed")

    with monkeypatch.context() as m:
        m.setattr(redact_store, "purge_deleted_content", boom)
        with pytest.raises(KnowledgeBaseError):
            redact_store.rewrite(conn, batch_size=1)

    result = redact_store.rewrite(conn)

    assert [entry["chunk_id"] for entry in result["truncated_chunks"]] == [long]
    assert "zqxsentinel" not in json.dumps(result)


def _truncations(conn: sqlite3.Connection) -> list[tuple]:
    return [
        tuple(r)
        for r in conn.execute("SELECT chunk_id, space_name, tokens_before, tokens_after FROM embed_truncations")
    ]


def _assert_figure_cut_recorded(conn, bounded_embedder, caplog) -> None:
    """The one stored figure keeps its whole text and is recorded cut, as a backfill records a chunk (#648)."""
    assert bounded_embedder.refused == 0
    (sent,) = [t for batch in bounded_embedder.inputs for t in batch if t.startswith("zqxsentinel")]
    ((figure, stored),) = conn.execute("SELECT id, content FROM passages WHERE source_type = 'figure'").fetchall()
    (active,) = conn.execute("SELECT name FROM embed_spaces WHERE status = 'active'").fetchone()
    assert LONG in stored
    assert count(sent) <= LIMIT < count(stored)
    assert _truncations(conn) == [(figure, active, count(stored), count(sent))]
    assert "zqxsentinel" not in caplog.text


def test_a_pdf_figure_stored_cut_records_its_truncation(conn, bounded_embedder, caplog):
    from knowledge_base.vision import CaptionMap, _persist_figures

    figure = {"description": LONG, "figure_type": "diagram", "title": "T", "entities_mentioned": []}
    with caplog.at_level("DEBUG"):
        _persist_figures(conn, "/docs/paper.pdf", None, {0: [figure]}, CaptionMap({}, {}), "vision-model", None)

    _assert_figure_cut_recorded(conn, bounded_embedder, caplog)


def _png() -> bytes:
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (200, 200), color=(128, 128, 128)).save(buf, format="PNG")
    return buf.getvalue()


def _html_images(conn, tmp_path, fake_dns, http_requests) -> None:
    from knowledge_base.web import _extract_html_images

    fake_dns["img.example.test"] = ["203.0.113.7"]
    http_requests.handlers["img.example.test"] = lambda request: httpx.Response(200, content=_png())
    _extract_html_images(conn, '<img src="http://img.example.test/a.png" alt="a">', "https://page.example.test/")


def _web_screenshot(conn, tmp_path, fake_dns, http_requests) -> None:
    from knowledge_base.web import _extract_web_figures

    shot = tmp_path / "shot.png"
    shot.write_bytes(_png())
    _extract_web_figures(conn, "https://page.example.test/", shot)


def _element_captures(conn, tmp_path, fake_dns, http_requests) -> None:
    from knowledge_base.web import _extract_element_captures

    shot = tmp_path / "canvas.png"
    shot.write_bytes(_png())
    # The first capture is gone, so the stored figure's capture index (1) is not its position in the batch (0).
    captures = [{"path": tmp_path / "missing.png", "tag": "svg"}, {"path": shot, "tag": "canvas"}]
    _extract_element_captures(conn, "https://page.example.test/", captures)


@pytest.mark.parametrize("writer", [_html_images, _web_screenshot, _element_captures])
def test_a_web_figure_stored_cut_records_its_truncation(
    conn, bounded_embedder, fake_dns, http_requests, public_net, tmp_path, caplog, writer
):
    vision = {"base_url": "http://vision.example.test", "model": "vision-model"}
    answer = [{"description": LONG, "figure_type": "diagram", "title": "T"}]
    with (
        patch("knowledge_base.vision._get_vision_config", return_value=vision),
        patch("knowledge_base.vision._vision_call", return_value=answer),
        patch("knowledge_base.vision._get_omniparser_config", return_value=None),
        caplog.at_level("DEBUG"),
    ):
        writer(conn, tmp_path, fake_dns, http_requests)

    _assert_figure_cut_recorded(conn, bounded_embedder, caplog)


def test_reingest_splits_a_chunk_stored_cut(conn, tmp_path, bounded_embedder):
    """A chunk stored cut (here by a backfill, #620) is split by re-ingesting its document, though its text is known."""
    from knowledge_base.ingest import reingest_file

    doc = tmp_path / "long.md"
    doc.write_text(SECTION)
    uri = doc.resolve().as_posix()
    cut = add_chunk(conn, SECTION, source_uri=uri)
    conn.execute("INSERT INTO embed_truncations VALUES (?, ?, 193, 64)", (cut, _active_space(conn)))
    conn.commit()

    result = reingest_file(conn, doc)

    pieces = [r["content"] for r in _stored(conn, uri)]
    assert (result["chunks_deleted"], result["chunks_added"]) == (1, len(pieces))
    assert len(pieces) > 1 and " ".join(pieces).split() == WORDS
    assert _truncations(conn) == [] and bounded_embedder.refused == 0
