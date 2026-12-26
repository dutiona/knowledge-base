"""Every path that stores a chunk or embeds one redacts first (#592).

A leak check looks at what was stored, what the FTS index answers and every text the embedder received, by
12-character windows, so a fragment of a secret fails as surely as the whole of it.
"""

from __future__ import annotations

import json
from pathlib import Path
import sqlite3
from contextlib import nullcontext
from unittest.mock import patch

import httpx
import pytest

from knowledge_base import ingest
from knowledge_base.db import get_connection, resolve_db_path
from knowledge_base.redact import scrub
from knowledge_base.utils import content_hash
from tests.conftest import GITHUB_TOKEN

# Example shapes built at run time, so no token literal is committed.
AWS_KEY = "AKIA" + "QX7RT9LP2VB6NM4K"


def _windows(text: str, size: int = 12) -> set[str]:
    return {text[i : i + size] for i in range(len(text) - size + 1)}


def _leaks(secret: str, *texts: str) -> bool:
    return any(_windows(secret) & _windows(t) for t in texts)


def _assert_clean(conn: sqlite3.Connection, embedded: list[str], *secrets: str) -> None:
    rows = conn.execute("SELECT content, content_hash FROM chunks").fetchall()
    assert rows
    for secret in secrets:
        assert not _leaks(secret, *(r["content"] for r in rows), *embedded)
        term = secret.split("_", 1)[-1]  # unicode61 splits on "_": the body is the searchable term
        assert not conn.execute("SELECT 1 FROM chunks_fts WHERE chunks_fts MATCH ?", (f'"{term}"',)).fetchone()
    for r in rows:
        assert r["content_hash"] == content_hash(r["content"])


def _document(secret: str) -> str:
    return f"# Notes\n\nThe deploy reads {secret} from the vault.\n\nThe rest is ordinary prose about attention.\n"


def test_ingest_text_neither_stores_nor_embeds_a_secret(kb_conn, stub_document_embedder):
    from knowledge_base.routes.ingestion import ingest_text

    with patch("knowledge_base.routes.ingestion._get_conn", return_value=kb_conn):
        result = json.loads(ingest_text("notes/deploy.md", _document(GITHUB_TOKEN) + f"aws {AWS_KEY}\n"))
    assert result["chunks_added"] == 1
    _assert_clean(kb_conn, stub_document_embedder, GITHUB_TOKEN, AWS_KEY)
    assert "[REDACTED:github-pat]" in kb_conn.execute("SELECT content FROM chunks").fetchone()["content"]


def test_ingest_text_over_http_neither_stores_nor_embeds_a_secret(kb_http, stub_document_embedder):
    arguments = {"name": "notes/deploy.md", "content": _document(GITHUB_TOKEN)}
    response = kb_http.rpc("tools/call", {"name": "ingest_text", "arguments": arguments})
    assert response.status_code == 200
    assert not response.json()["result"].get("isError")
    conn = get_connection(resolve_db_path())
    try:
        _assert_clean(conn, stub_document_embedder, GITHUB_TOKEN)
    finally:
        conn.close()


def test_ingest_url_neither_stores_nor_embeds_a_secret(
    kb_conn, stub_document_embedder, http_requests, fake_dns, public_net, monkeypatch
):
    from knowledge_base.web import ingest_url

    monkeypatch.delenv("KNOWLEDGE_BASE_BROWSER")
    monkeypatch.delenv("KNOWLEDGE_BASE_VISION")
    fake_dns.update({"page.example.test": ["203.0.113.10"]})
    body = (
        "<html><head><title>Deploy</title></head><body><article><h1>Deploy</h1><p>"
        + "The deploy reads the token from the vault and ships the service to production. " * 6
        + f"The token is {GITHUB_TOKEN} today."
        + "</p></article></body></html>"
    ).encode()
    http_requests.handlers["page.example.test"] = lambda request: httpx.Response(
        200, content=body, headers={"content-type": "text/html"}
    )
    assert ingest_url(kb_conn, "https://page.example.test/deploy")["chunks_added"] >= 1
    _assert_clean(kb_conn, stub_document_embedder, GITHUB_TOKEN)


def test_a_token_across_a_chunk_window_never_survives(kb_conn, stub_document_embedder):
    """``chunk_text`` cuts fixed 1000-character windows: redacting each chunk would keep the token's head."""
    text = "a" * 985 + " " + GITHUB_TOKEN + " " + "b" * 1200
    assert ingest.ingest_text(kb_conn, text, source_uri="content:///cut", source_type="markdown")["chunks_added"] >= 2
    _assert_clean(kb_conn, stub_document_embedder, GITHUB_TOKEN)


def test_documents_identical_after_redaction_store_one_chunk(kb_conn, stub_document_embedder):
    other = "ghp_" + "Yq7Xw3Rt9Lp2Vb6Nm4Kc8Hd1Fs5Gj0Ay" + "Ab3d"
    first = ingest.ingest_text(kb_conn, _document(GITHUB_TOKEN), source_uri="content:///a", source_type="markdown")
    second = ingest.ingest_text(kb_conn, _document(other), source_uri="content:///b", source_type="markdown")
    assert (first["chunks_added"], second["chunks_added"], second["chunks_skipped"]) == (1, 0, 1)


def test_file_ingest_redacts_markdown_code_and_pdf(kb_conn, stub_document_embedder, tmp_path):
    md = tmp_path / "deploy.md"
    md.write_text(_document(GITHUB_TOKEN))
    code = tmp_path / "settings.py"
    code.write_text(f'API_KEY = "{GITHUB_TOKEN}"\n\n\ndef region():\n    return "eu-west-1"\n')
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    pages = [(1, f"## Setup\nThe key is {AWS_KEY}.\n")]
    ingest.ingest_file(kb_conn, md)
    ingest.ingest_file(kb_conn, code)
    with patch.object(ingest, "parse_pdf", return_value=pages):
        ingest.ingest_file(kb_conn, pdf, source_type="pdf")
    _assert_clean(kb_conn, stub_document_embedder, GITHUB_TOKEN, AWS_KEY)
    names = [json.loads(r["metadata"]).get("name") for r in kb_conn.execute("SELECT metadata FROM passages")]
    assert "region" in names  # the redacted code still parses into its AST chunks


def test_flat_pdf_fallback_is_redacted(tmp_path):
    with patch.object(ingest, "parse_pdf", return_value=[(None, f"The key is {AWS_KEY} here")]):
        text, page_map = ingest._extract_pdf_markdown(tmp_path / "flat.pdf")
    assert page_map == {}
    assert "[REDACTED:aws-access-key]" in text
    assert not _leaks(AWS_KEY, text)


def test_pdf_page_map_counts_redacted_text(tmp_path):
    pdf = tmp_path / "paper.pdf"
    pdf.write_bytes(b"%PDF-1.4 fake")
    page1 = f"## Setup\nThe key is {AWS_KEY}.\n"
    pages = [(1, page1), (2, "## Results\nGood.\n")]
    with patch.object(ingest, "parse_pdf", return_value=pages):
        text, page_map = ingest._extract_pdf_markdown(pdf)
    assert page_map == {0: 1, len(scrub(page1)) + 2: 2}
    assert text[len(scrub(page1)) + 2 :].startswith("## Results")
    assert not _leaks(AWS_KEY, text)


QUERY_VALUE = "Xk9Lp2Rt5Yv8Bn1Cx4Df6Qw7Zz0Aa"  # a dotless high-entropy value, as a signed URL carries


def test_chunk_metadata_keys_are_redacted(kb_conn, stub_document_embedder):
    """Keys are content too, as in memory-engine (#652): a key holding a token is stored as its placeholder."""
    meta = {
        "title": f"Deploy {GITHUB_TOKEN}",
        "pages": [1, 2],
        "nested": {"alt": f"aws {AWS_KEY}", f"note {AWS_KEY}": 1},
        GITHUB_TOKEN: "value",
    }
    ingest.ingest_text(kb_conn, "ordinary prose", source_uri="content:///m", source_type="markdown", metadata=meta)
    raw = kb_conn.execute("SELECT metadata FROM passages").fetchone()["metadata"]
    assert json.loads(raw) == {
        "title": "Deploy [REDACTED:github-pat]",
        "pages": [1, 2],
        "nested": {"alt": "aws [REDACTED:aws-access-key]", "note [REDACTED:aws-access-key]": 1},
        "[REDACTED:github-pat]": "value",
    }
    for secret in (GITHUB_TOKEN, AWS_KEY):
        assert not _windows(secret) & _windows(raw)


def test_a_skipped_passages_metadata_is_redacted(kb_conn, stub_document_embedder):
    """A passage already stored is not stored again, but the document that holds it too brings its own metadata."""
    for uri, meta in (("content:///first", {}), ("content:///second", {GITHUB_TOKEN: f"aws {AWS_KEY}"})):
        ingest.ingest_text(kb_conn, "ordinary prose", source_uri=uri, source_type="markdown", metadata=meta)
    (raw,) = kb_conn.execute("SELECT metadata FROM passages WHERE source_uri = 'content:///second'").fetchone()
    assert json.loads(raw) == {"[REDACTED:github-pat]": "aws [REDACTED:aws-access-key]"}


def test_metadata_hex_under_a_context_key_is_redacted(kb_conn):
    """A hex secret whose only context word is its metadata key is redacted; a commit hash stays readable (#626)."""
    hex32, hex40 = "0123456789abcdef" * 2, "0123456789abcdef" * 2 + "01234567"
    raw = json.dumps({"api_key": hex32, "commit": hex40})
    ingest._insert_chunk(
        kb_conn, content_hash="h", content="c", source_type="markdown", source_uri="/m.md", chunk_index=0, metadata=raw
    )
    stored = json.loads(kb_conn.execute("SELECT metadata FROM passages").fetchone()["metadata"])
    assert stored == {"api_key": "[REDACTED:hex-secret]", "commit": hex40}


def test_clean_metadata_is_stored_byte_for_byte(kb_conn):
    raw = '{"extractor": "pymupdf4llm@1.27.2.1", "pages": [3]}'
    ingest._insert_chunk(
        kb_conn, content_hash="h", content="c", source_type="pdf", source_uri="/p.pdf", chunk_index=0, metadata=raw
    )
    assert kb_conn.execute("SELECT metadata FROM passages").fetchone()["metadata"] == raw


def test_metadata_urls_keep_their_query(kb_conn):
    """Ruling 2026-11-17: a stored URL is a reference; it loses its userinfo and keeps the rest."""
    meta = {
        "source_url": f"https://reader:example-pass@docs.example.test/a?sig={QUERY_VALUE}",
        "image_url": f"HTTPS://{GITHUB_TOKEN}@docs.example.test/i.png?sig={QUERY_VALUE}",
        "other_url": "Http://reader:example-pass@x.example.test/p?k=v",
        "url_with_newline": "https://reader:example-pass@x.example.test/p\n",
        "https://reader:example-pass@keys.example.test/k": "a URL used as a key",
    }
    ingest._insert_chunk(
        kb_conn,
        content_hash="h",
        content="c",
        source_type="figure",
        source_uri="https://docs.example.test/a",
        chunk_index=0,
        metadata=json.dumps(meta),
    )
    stored = json.loads(kb_conn.execute("SELECT metadata FROM passages").fetchone()["metadata"])
    assert stored["source_url"] == f"https://docs.example.test/a?sig={QUERY_VALUE}"
    assert stored["image_url"] == f"HTTPS://docs.example.test/i.png?sig={QUERY_VALUE}"
    assert stored["other_url"] == "Http://x.example.test/p?k=v"
    # Not a whole URL (a trailing newline): ordinary text, whose link keeps all but its password.
    assert stored["url_with_newline"] == "https://reader:[REDACTED:connection-string-password]@x.example.test/p\n"
    # A key is content, not a stored reference: it takes every rule, as in memory-engine, so it keeps its user name.
    key = "https://reader:[REDACTED:connection-string-password]@keys.example.test/k"
    assert stored[key] == "a URL used as a key"


def _serve_article(http_requests, fake_dns, text: str) -> None:
    fake_dns.update({"docs.example.test": ["203.0.113.12"]})
    body = (
        "<html><head><title>Docs</title></head><body><article><h1>Docs</h1><p>"
        + "The service reads its settings from the environment and logs to the journal. " * 6
        + text
        + "</p></article></body></html>"
    ).encode()
    http_requests.handlers["docs.example.test"] = lambda request: httpx.Response(
        200, content=body, headers={"content-type": "text/html"}
    )


@pytest.mark.parametrize("userinfo", ["reader:example-pass@", GITHUB_TOKEN + "@"])
def test_ingest_url_stores_the_url_without_userinfo(
    kb_conn, stub_document_embedder, http_requests, fake_dns, public_net, monkeypatch, userinfo
):
    from knowledge_base import web

    monkeypatch.delenv("KNOWLEDGE_BASE_BROWSER")
    monkeypatch.delenv("KNOWLEDGE_BASE_VISION")
    seen: list[str] = []
    monkeypatch.setattr(
        web, "_extract_html_images", lambda conn, html, *, source_url, **_kw: seen.append(source_url) or 0
    )
    _serve_article(http_requests, fake_dns, "Plain text.")
    url = f"https://{userinfo}docs.example.test/page?v=2"
    result = web.ingest_url(kb_conn, url)
    assert result["url"] == url  # the caller's own input, echoed
    assert result["source_uri"] == "https://docs.example.test/page?v=2"
    assert seen == ["https://docs.example.test/page?v=2"]
    uris = {r[0] for r in kb_conn.execute("SELECT source_uri FROM passages")}
    assert uris == {"https://docs.example.test/page?v=2"}
    again = web.ingest_url(kb_conn, url)
    assert (again["chunks_added"], again["source_uri"]) == (0, "https://docs.example.test/page?v=2")


def test_source_uris_keep_their_identity(
    kb_conn, stub_document_embedder, http_requests, fake_dns, public_net, monkeypatch, tmp_path
):
    """Ruling 2026-11-17: links are not redacted; file paths and document names are identity."""
    from knowledge_base.routes.ingestion import ingest_text
    from knowledge_base.web import ingest_url

    monkeypatch.delenv("KNOWLEDGE_BASE_BROWSER")
    monkeypatch.delenv("KNOWLEDGE_BASE_VISION")
    _serve_article(http_requests, fake_dns, "Plain text.")
    url = f"https://docs.example.test/d?id={QUERY_VALUE}"
    assert ingest_url(kb_conn, url)["source_uri"] == url
    folder = tmp_path / "sk-abcdefghijklmnopqrstuv"
    folder.mkdir()
    doc = folder / f"{QUERY_VALUE}"
    doc.write_text("ordinary notes")
    ingest.ingest_file(kb_conn, doc, source_type="markdown")
    with patch("knowledge_base.routes.ingestion._get_conn", return_value=kb_conn):
        stored = json.loads(ingest_text(f"notes/{GITHUB_TOKEN}.md", "other notes"))["source_uri"]
    uris = {r[0] for r in kb_conn.execute("SELECT source_uri FROM passages")}
    assert uris == {url, doc.resolve().as_posix(), stored}
    doc.write_text("ordinary notes, revised")
    assert ingest.reingest_file(kb_conn, doc, source_type="markdown")["chunks_added"] == 1


_VISION = {"base_url": "http://vision.example.test:11434", "model": "llava"}


def _figure_said() -> list[dict]:
    return [
        {
            "description": f"A dashboard showing the token {GITHUB_TOKEN}",
            "figure_type": "chart",
            "title": f"Key {AWS_KEY}",
        }
    ]


def _run_html_images(conn, tmp_path, http_requests):
    from knowledge_base.web import _extract_html_images
    from tests.test_ingest import _make_test_png

    http_requests.handlers["img.example.test"] = lambda request: httpx.Response(200, content=_make_test_png())
    html = '<html><body><img src="https://img.example.test/d.png" alt="diagram"></body></html>'
    return _extract_html_images(conn, html, source_url="https://docs.example.test/page")


def _run_web_figures(conn, tmp_path, _http):
    from knowledge_base.web import _extract_web_figures

    shot = tmp_path / "shot.png"
    shot.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
    return _extract_web_figures(conn, "https://docs.example.test/page", shot)


def _run_element_captures(conn, tmp_path, _http):
    from knowledge_base.web import _extract_element_captures
    from tests.test_ingest import _make_test_png

    png = tmp_path / "element_0.png"
    png.write_bytes(_make_test_png(400, 300))
    return _extract_element_captures(
        conn, "https://docs.example.test/page", [{"path": png, "tag": "canvas", "width": 400, "height": 300}]
    )


def _run_pdf_figures(conn, _tmp_path, _http):
    from knowledge_base.vision import CaptionMap, _persist_figures

    figure = {**_figure_said()[0], "entities_mentioned": [], "_ocr_text": f"terminal: export TOKEN={GITHUB_TOKEN}"}
    return _persist_figures(
        conn,
        source_uri="/papers/p.pdf",
        pages=None,
        page_results={0: [figure]},
        caption_map=CaptionMap(by_image={}, by_page={0: [f"Figure 1: key {AWS_KEY}"]}),
        model="llava",
        on_progress=None,
    )


@pytest.mark.parametrize(
    "site",
    [_run_html_images, _run_web_figures, _run_element_captures, _run_pdf_figures],
    ids=["html-images", "web-figures", "element-captures", "pdf-figures"],
)
def test_figure_text_is_neither_stored_nor_embedded(
    kb_conn, stub_document_embedder, http_requests, fake_dns, public_net, tmp_path, site
):
    fake_dns.update({"img.example.test": ["203.0.113.11"]})
    with (
        patch("knowledge_base.vision._get_vision_config", return_value=_VISION),
        patch("knowledge_base.vision._vision_call", return_value=_figure_said()),
    ):
        assert site(kb_conn, tmp_path, http_requests) == 1
    _assert_clean(kb_conn, stub_document_embedder, GITHUB_TOKEN, AWS_KEY)
    meta = kb_conn.execute("SELECT metadata FROM passages").fetchone()["metadata"]
    assert not _leaks(GITHUB_TOKEN, meta) and not _leaks(AWS_KEY, meta)


def _figure_ids(conn: sqlite3.Connection) -> list[int]:
    return [r[0] for r in conn.execute("SELECT id FROM passages WHERE source_type = 'figure' ORDER BY id")]


def _another_figure() -> list[dict]:
    return [{"description": "A bar chart of grain sizes after the opening", "figure_type": "chart", "title": "Grains"}]


@pytest.mark.parametrize(
    "site",
    [_run_html_images, _run_web_figures, _run_element_captures, "stale-cleanup"],
    ids=["html-images", "web-figures", "element-captures", "stale-cleanup"],
)
def test_a_failed_figure_write_changes_nothing(
    kb_conn, stub_document_embedder, http_requests, fake_dns, public_net, tmp_path, site
):
    """A figure writer replaces its figures in one transaction: a failure keeps the old ones, none left open (#597)."""
    from knowledge_base.web import _extract_html_images

    fake_dns.update({"img.example.test": ["203.0.113.11"]})
    seed = _run_html_images if site == "stale-cleanup" else site
    with (
        patch("knowledge_base.vision._get_vision_config", return_value=_VISION),
        patch("knowledge_base.vision._vision_call", return_value=_figure_said()),
    ):
        assert seed(kb_conn, tmp_path, http_requests) == 1
    (old,) = _figure_ids(kb_conn)
    kb_conn.execute("INSERT INTO papers (title, abstract_chunk_id) VALUES ('p', ?)", (old,))
    kb_conn.commit()

    failure = sqlite3.OperationalError("disk I/O error")
    with (
        patch("knowledge_base.vision._get_vision_config", return_value=_VISION),
        patch("knowledge_base.vision._vision_call", return_value=_another_figure()),
        patch("knowledge_base.ingest._insert_chunk", side_effect=failure),
        patch("knowledge_base.db.delete_chunk_vecs", side_effect=failure) if site == "stale-cleanup" else nullcontext(),
        pytest.raises(sqlite3.OperationalError),
    ):
        if site == "stale-cleanup":
            _extract_html_images(kb_conn, "<html></html>", "https://docs.example.test/page")
        else:
            site(kb_conn, tmp_path, http_requests)

    assert not kb_conn.in_transaction
    kb_conn.commit()
    assert _figure_ids(kb_conn) == [old]
    assert kb_conn.execute("SELECT abstract_chunk_id FROM papers").fetchone()[0] == old


@pytest.mark.parametrize("site", [_run_web_figures, _run_element_captures], ids=["web-figures", "element-captures"])
def test_a_figure_set_replaced_by_known_figures_is_committed(
    kb_conn, stub_document_embedder, http_requests, tmp_path, site
):
    """A writer whose new figures are all already stored still commits the removal of its old ones."""
    with (
        patch("knowledge_base.vision._get_vision_config", return_value=_VISION),
        patch("knowledge_base.vision._vision_call", return_value=_figure_said()),
    ):
        assert site(kb_conn, tmp_path, http_requests) == 1
    (old,) = _figure_ids(kb_conn)
    known = scrub(_another_figure()[0]["description"])
    ingest._insert_chunk(
        kb_conn,
        content_hash=content_hash(known),
        content=known,
        source_type="markdown",
        source_uri="/n.md",
        chunk_index=0,
    )
    kb_conn.commit()
    with (
        patch("knowledge_base.vision._get_vision_config", return_value=_VISION),
        patch("knowledge_base.vision._vision_call", return_value=_another_figure()),
    ):
        assert site(kb_conn, tmp_path, http_requests) == 1  # held, not stored again
    assert not kb_conn.in_transaction
    fresh = get_connection(tmp_path / "test.db")
    try:
        assert fresh.execute("SELECT COUNT(*) FROM chunks WHERE id = ?", (old,)).fetchone()[0] == 0
    finally:
        fresh.close()


def test_ingest_url_keeps_its_figures_when_their_write_fails(
    kb_conn, stub_document_embedder, http_requests, fake_dns, public_net, monkeypatch
):
    """A page's figure phase that fails is logged and skipped; the page's text commit must not store its half-done
    replacement (#597)."""
    from knowledge_base.web import ingest_url
    from tests.test_ingest import _make_test_png

    monkeypatch.delenv("KNOWLEDGE_BASE_BROWSER")
    fake_dns.update({"docs.example.test": ["203.0.113.12"], "img.example.test": ["203.0.113.11"]})
    http_requests.handlers["img.example.test"] = lambda request: httpx.Response(200, content=_make_test_png())

    def _serve(words: str) -> None:
        body = (
            "<html><head><title>Docs</title></head><body><article><h1>Docs</h1><p>"
            + words * 12
            + '</p><img src="https://img.example.test/d.png" alt="diagram"></article></body></html>'
        ).encode()
        http_requests.handlers["docs.example.test"] = lambda request: httpx.Response(
            200, content=body, headers={"content-type": "text/html"}
        )

    url = "https://docs.example.test/page"
    _serve("The service reads its settings from the environment. ")
    with (
        patch("knowledge_base.vision._get_vision_config", return_value=_VISION),
        patch("knowledge_base.vision._vision_call", return_value=_figure_said()),
    ):
        assert ingest_url(kb_conn, url)["figures_extracted"] == 1
    (old,) = _figure_ids(kb_conn)
    _serve("The service now logs to the journal instead. ")
    with (
        patch("knowledge_base.vision._get_vision_config", return_value=_VISION),
        patch("knowledge_base.vision._vision_call", return_value=_another_figure()),
        patch("knowledge_base.ingest.release_chunks", side_effect=sqlite3.OperationalError("disk I/O error")),
    ):
        result = ingest_url(kb_conn, url)
    assert result["figures_extracted"] == 0 and result["chunks_added"] > 0
    assert not kb_conn.in_transaction
    assert _figure_ids(kb_conn) == [old]


def test_folder_summary_is_a_fixpoint(kb_conn, stub_document_embedder, tmp_path):
    """A summary joins file names (kept as identity), 200-character cuts and joined lines: each can make a match."""
    from tests.conftest import machine_token

    folder = tmp_path / "notes"
    folder.mkdir()
    (folder / f"{machine_token('laptop')}.md").write_text("ordinary prose about attention")
    (folder / "keys.md").write_text("api_key:\n" + "a3f1b2c4d5e6f7a8b9c0d1e2f3a4b5c6" + "\n")
    (folder / "cut.md").write_text("word " * 36 + "Ab3dE5fG7hI9jK1lM2nO.txt and more")
    for f in sorted(folder.iterdir()):
        ingest.ingest_file(kb_conn, f)
    summary = kb_conn.execute("SELECT summary FROM folder_summaries").fetchone()["summary"]
    assert summary == scrub(summary)
    assert summary in stub_document_embedder and all(t == scrub(t) for t in stub_document_embedder)
    assert "[REDACTED:machine-token]" in summary and "[REDACTED:hex-secret]" in summary
    assert "[REDACTED:high-entropy]" in summary


#: Every function that inserts a chunk, and the test proving it redacts before it hashes or embeds.
INSERT_SITES = {
    "ingest._insert_chunks": "test_file_ingest_redacts_markdown_code_and_pdf",
    "ingest.replace_figures": "test_figure_text_is_neither_stored_nor_embedded",
}


def test_every_chunk_insert_site_is_covered():
    """A new caller of ``_insert_chunk`` (or a new raw INSERT) must scrub before it hashes and get a leak case here."""
    import ast
    import re

    package = Path(ingest.__file__).parent
    callers: set[str] = set()
    raw_inserts: list[str] = []
    for source in sorted(package.rglob("*.py")):
        text = source.read_text(encoding="utf-8")
        module = source.relative_to(package).with_suffix("").as_posix().replace("/", ".")
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                for call in ast.walk(node):
                    if isinstance(call, ast.Call) and getattr(call.func, "id", None) == "_insert_chunk":
                        callers.add(f"{module}.{node.name}")
        for line in text.splitlines():
            if re.search(r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+\[?chunks\b", line):
                raw_inserts.append(module)  # only _insert_chunk's own statement
    assert callers == set(INSERT_SITES), (
        "chunk insert sites changed: scrub the text before it is hashed or embedded and add its leak case to "
        f"INSERT_SITES (new: {sorted(callers - set(INSERT_SITES))}, gone: {sorted(set(INSERT_SITES) - callers)})"
    )
    assert raw_inserts == ["ingest"], raw_inserts
    assert all(name.split("[")[0] in globals() for name in INSERT_SITES.values())


def test_a_link_across_a_chunk_window_is_kept_whole_and_the_report_stays_clean(
    kb_conn, stub_document_embedder, tmp_path, capsys
):
    """Ruling 2026-11-17: a link is not redacted. A window cut inside one would leave a fragment, no longer a link,
    that the report flags and the rewrite redacts; so no window starts or ends inside a link."""
    from knowledge_base.chunking import chunk_text
    from knowledge_base.indexer import main

    link = "https://data.example.org/get?api_key=a3f1b2c4d5e6f7a8b9c0d1e2f3a4b5c6&set=7"
    # The second window starts at 800, which is where this link's query begins.
    query_at = len("https://data.example.org/get?")
    text = "a" * (800 - query_at - 1) + " " + link + " " + "b" * 1600
    assert text.index(link) + query_at == 800
    for chunk in chunk_text(text):
        assert link[query_at:] not in chunk.replace(link, ""), "a window cut the link"
    ingest.ingest_text(kb_conn, text, source_uri="content:///links", source_type="markdown")
    contents = [r[0] for r in kb_conn.execute("SELECT content FROM chunks")]
    assert all(c == scrub(c) for c in contents)
    assert any(link in c for c in contents)
    kb_conn.close()
    capsys.readouterr()
    with pytest.raises(SystemExit) as done:
        main(["--db", str(tmp_path / "test.db"), "redact"])
    assert done.value.code == 0


def test_every_stored_chunk_is_a_fixpoint(kb_conn, stub_document_embedder):
    """A window can start mid-word, which a rule then reads as a boundary: each chunk is scrubbed again."""
    zero = "me_" + "0" * 32
    text = "x" * 799 + "_" + zero + " " + "y" * 1500
    ingest.ingest_text(kb_conn, text, source_uri="content:///edge", source_type="markdown")
    assert all(r[0] == scrub(r[0]) for r in kb_conn.execute("SELECT content FROM chunks"))


@pytest.mark.parametrize("status", [401, 500])
def test_a_failed_fetch_names_the_url_without_userinfo(
    kb_conn, stub_document_embedder, http_requests, fake_dns, public_net, monkeypatch, status
):
    from knowledge_base.exceptions import ValidationError
    from knowledge_base.web import ingest_url

    monkeypatch.delenv("KNOWLEDGE_BASE_BROWSER")
    monkeypatch.delenv("KNOWLEDGE_BASE_VISION")
    fake_dns.update({"docs.example.test": ["203.0.113.12"]})
    http_requests.handlers["docs.example.test"] = lambda request: httpx.Response(status)
    with pytest.raises(ValidationError) as failed:
        ingest_url(kb_conn, "https://reader:example-pass@docs.example.test/page")
    assert "example-pass" not in str(failed.value) and "reader" not in str(failed.value)
    assert "https://docs.example.test/page" in str(failed.value)


def test_a_link_longer_than_four_windows_is_still_cut():
    """A link stretches its window to its end, but a 200 KB URL must not become one 200 KB chunk for the embedder."""
    from knowledge_base.chunking import CHUNK_SIZE, chunk_text

    text = "see https://data.example.org/" + "a" * (10 * CHUNK_SIZE) + " end"
    assert max(len(c) for c in chunk_text(text)) <= 4 * CHUNK_SIZE


def test_a_failed_image_download_logs_no_userinfo(kb_conn, http_requests, fake_dns, public_net, caplog):
    from knowledge_base.web import _extract_html_images

    fake_dns.update({"docs.example.test": ["203.0.113.12"]})
    http_requests.handlers["docs.example.test"] = lambda request: httpx.Response(404)
    html = '<html><body><img src="/a.png" width="400" height="400"></body></html>'
    with (
        patch("knowledge_base.vision._get_vision_config", return_value=_VISION),
        caplog.at_level("WARNING", logger="knowledge_base.web"),
    ):
        _extract_html_images(
            kb_conn,
            html,
            source_url="https://docs.example.test/p",
            base_url="https://reader:example-pass@docs.example.test/p",
        )
    assert "Image download failed" in caplog.text
    assert "example-pass" not in caplog.text


def test_a_failed_browser_render_logs_no_userinfo(caplog, monkeypatch, tmp_path):
    """#592: the failed command's text holds its argv, the URL among it."""
    import subprocess

    from knowledge_base import web

    url = "https://reader:example-pass@docs.example.test/p"

    def fail(cmd, **kw):
        raise subprocess.CalledProcessError(1, cmd)

    monkeypatch.setattr(web, "_find_venv_python", lambda venv: tmp_path / "python")
    monkeypatch.setattr(web.subprocess, "run", fail)
    with caplog.at_level("WARNING", logger="knowledge_base.web"):
        assert web._render_with_browser(url, {"venv": str(tmp_path)}) is None
    assert "Browser rendering failed" in caplog.text
    assert "example-pass" not in caplog.text
    assert web._USERINFO.sub(r"\1", "'https://reader:a pass@docs.example.test/p'") == "'https://docs.example.test/p'"


def test_a_malformed_url_error_names_no_userinfo(kb_conn):
    from knowledge_base.exceptions import ValidationError
    from knowledge_base.web import ingest_url

    with pytest.raises(ValidationError) as raised:
        ingest_url(kb_conn, "https://reader:example-pass@[::1/p")
    assert "example-pass" not in str(raised.value)


# --- the stores outside ingestion, and the log (#610) ---


def _assert_row_clean(row: sqlite3.Row, *secrets: str) -> None:
    """No column of *row* holds a piece of a secret, whatever its case, and each secret left its placeholder."""
    stored = json.dumps(dict(row)).lower()
    for secret in secrets:
        assert not _leaks(secret.lower(), stored), stored
    assert stored.count("[redacted:") >= len(secrets)


def test_a_logged_query_is_stored_redacted(kb_conn):
    """The log lowercases a query, which would hide an ``AKIA`` key from the rules: it is redacted first."""
    from knowledge_base.routes.search import search_index

    other = "AKIA" + "ZX7RT9LP2VB6NM4K"
    with patch("knowledge_base.routes.search._get_conn", return_value=kb_conn):
        for key in (AWS_KEY, other):
            search_index(f"Who Uses {key} and {GITHUB_TOKEN}", mode="fts")
    (row,) = kb_conn.execute("SELECT * FROM prediction_errors").fetchall()  # the hash is of the redacted query too
    _assert_row_clean(row, AWS_KEY, GITHUB_TOKEN)
    assert row["query"].startswith("who uses [redacted:aws-access-key]")


def test_a_logged_search_is_stored_redacted(kb_conn):
    from knowledge_base.routes.search import search_index

    with patch("knowledge_base.routes.search._get_conn", return_value=kb_conn):
        search_index(f"Who uses {AWS_KEY} and {GITHUB_TOKEN}", mode="fts")
    (row,) = kb_conn.execute("SELECT * FROM query_log").fetchall()
    _assert_row_clean(row, AWS_KEY, GITHUB_TOKEN)


def test_conclusions_are_stored_redacted(kb_conn):
    from knowledge_base.conclusions import record_conclusion, supersede_conclusion

    old = record_conclusion(kb_conn, f"The key is {GITHUB_TOKEN}", session_context=f"read {AWS_KEY}")["conclusion_id"]
    supersede_conclusion(kb_conn, old, f"It was {GITHUB_TOKEN}", session_context=f"rotated {AWS_KEY}")
    rows = kb_conn.execute("SELECT * FROM conclusions").fetchall()
    assert len(rows) == 2
    for row in rows:
        _assert_row_clean(row, GITHUB_TOKEN, AWS_KEY)


def test_papers_are_stored_redacted_and_keep_their_links(kb_conn):
    from knowledge_base.papers import register_paper

    link = f"https://papers.example.test/p.pdf?sig={QUERY_VALUE}"
    register_paper(
        kb_conn,
        f"Title {GITHUB_TOKEN}",
        authors=["Ada Lovelace", f"Bob {AWS_KEY}"],
        venue=f"Venue {GITHUB_TOKEN}",
        doi=f"10.1/{AWS_KEY}",
        bibtex=f"@inproceedings{{DBLP:conf/nips/VaswaniSPUJGKP17,\n url = {{{link}}},\n note = {{{GITHUB_TOKEN}}}\n}}",
    )
    row = kb_conn.execute("SELECT * FROM papers").fetchone()
    _assert_row_clean(row, GITHUB_TOKEN, AWS_KEY)
    assert json.loads(row["authors"]) == ["Ada Lovelace", "Bob [REDACTED:aws-access-key]"]
    assert row["bibtex"].startswith("@inproceedings{DBLP:conf/nips/VaswaniSPUJGKP17,") and link in row["bibtex"]


def test_recorded_entities_are_stored_redacted(kb_conn):
    from knowledge_base.extraction import record_dataset, record_method, record_metric
    from knowledge_base.papers import register_paper

    paper = register_paper(kb_conn, "P")["paper_id"]
    record_method(kb_conn, f"m {GITHUB_TOKEN}", paper, f"uses {AWS_KEY}")
    record_dataset(kb_conn, f"d {GITHUB_TOKEN}", paper, f"uses {AWS_KEY}")
    record_metric(kb_conn, f"x {GITHUB_TOKEN}", 1.0, paper, unit=f"per {AWS_KEY}")
    for table in ("methods", "datasets", "metrics"):
        (row,) = kb_conn.execute(f"SELECT * FROM {table}").fetchall()  # noqa: S608  # literal names
        _assert_row_clean(row, GITHUB_TOKEN, AWS_KEY)


def test_extracted_text_is_stored_redacted(kb_conn):
    """The model's answer is redacted before its lengths are cut: a cut token could be too short for the rules."""
    from knowledge_base.extraction import MAX_DESCRIPTION_LEN, _extract_single_pass
    from knowledge_base.papers import register_paper

    paper = register_paper(kb_conn, "P")["paper_id"]
    text = scrub(f"m {GITHUB_TOKEN}, d {GITHUB_TOKEN}, x {AWS_KEY}: 1")  # as every ingest path stores it
    ingest._insert_chunk(kb_conn, content_hash="h", content=text, source_type="pdf", source_uri="/p.pdf", chunk_index=0)
    (chunk,) = kb_conn.execute("SELECT id, content FROM chunks").fetchall()
    cut = "word " * ((MAX_DESCRIPTION_LEN - 15) // 5) + GITHUB_TOKEN
    answer = {
        "methods": [{"name": f"m {GITHUB_TOKEN}", "description": cut}],
        "datasets": [{"name": f"d {GITHUB_TOKEN}", "description": f"uses {AWS_KEY}"}],
        "metrics": [{"metric": f"x {AWS_KEY}", "value": 1, "method": f"m {GITHUB_TOKEN}"}],
    }
    with patch("knowledge_base.extraction._llm_call", return_value=json.dumps(answer)):
        _extract_single_pass(kb_conn, paper, [dict(chunk)])
    for table in ("methods", "datasets", "metrics", "entities", "entity_mentions"):
        rows = kb_conn.execute(f"SELECT * FROM {table}").fetchall()  # noqa: S608  # literal names
        assert rows
        for row in rows:
            assert not _leaks(GITHUB_TOKEN, json.dumps(dict(row))) and not _leaks(AWS_KEY, json.dumps(dict(row)))
    assert kb_conn.execute("SELECT method_id FROM metrics").fetchone()[0] is not None  # still linked by its name


@pytest.mark.parametrize("failure", ["extraction", "other", None])
def test_a_job_row_is_stored_redacted(kb_conn, caplog, failure):
    from knowledge_base.exceptions import ExtractionError
    from knowledge_base.jobs import _JobWorker, submit_job
    from knowledge_base.papers import register_paper

    paper = register_paper(kb_conn, "P")["paper_id"]
    with patch("knowledge_base.jobs._ensure_worker_running"):
        submit_job(kb_conn, paper, "extract_structure", {"note": f"for {AWS_KEY}"})

    def dispatch(conn, job, on_progress):
        on_progress(f"reading {AWS_KEY}")
        if failure == "extraction":
            # A model's raw JSON writes a line end as ``\n``, whose letter touches the token.
            raw = json.dumps({"description": f"line\n{GITHUB_TOKEN}"}) + " trailing"
            raise ExtractionError(f"bad {AWS_KEY}", errors=[{"error": f"bad {GITHUB_TOKEN}"}], raw=raw)
        if failure == "other":
            raise ValueError(f"bad {GITHUB_TOKEN}")
        return {"errors": [f"page 1: {GITHUB_TOKEN}"]}

    with patch.object(_JobWorker, "_dispatch", side_effect=dispatch), caplog.at_level("INFO"):
        _JobWorker()._tick(kb_conn)
    row = kb_conn.execute("SELECT * FROM jobs").fetchone()
    assert row["status"] == ("completed" if failure is None else "failed")
    _assert_row_clean(row, GITHUB_TOKEN, AWS_KEY)
    assert not _leaks(GITHUB_TOKEN, caplog.text) and not _leaks(AWS_KEY, caplog.text)


def test_the_command_line_logs_no_secret(monkeypatch, tmp_path, capsys):
    import logging

    from knowledge_base import indexer

    def warn(_args):
        logging.getLogger("knowledge_base.web").warning("page said %r", f"a\n{GITHUB_TOKEN}")

    monkeypatch.setattr(logging.getLogger(), "handlers", [])  # pytest's own would keep the command from adding its one
    monkeypatch.setattr(indexer, "cmd_status", warn)
    indexer.main(["--db", str(tmp_path / "kb.db"), "status"])
    err = capsys.readouterr().err
    assert "page said" in err and not _leaks(GITHUB_TOKEN, err)


#: Each table a module other than ``db.py`` and ``migrate.py`` (the schema) inserts free text into, and its leak case.
TEXT_STORES = {
    ("conclusions", "conclusions"): "test_conclusions_are_stored_redacted",
    ("extraction", "entities"): "test_extracted_text_is_stored_redacted",
    ("extraction", "entity_mentions"): "test_extracted_text_is_stored_redacted",
    ("extraction", "metrics"): "test_recorded_entities_are_stored_redacted",
    ("extraction", "{table}"): "test_recorded_entities_are_stored_redacted",  # methods, datasets
    ("folder_summaries", "folder_summaries"): "test_folder_summary_is_a_fixpoint",
    ("ingest", "chunks"): "test_every_chunk_insert_site_is_covered",
    ("ingest", "chunk_occurrences"): "test_a_skipped_passages_metadata_is_redacted",
    ("jobs", "jobs"): "test_a_job_row_is_stored_redacted",
    ("papers", "papers"): "test_papers_are_stored_redacted_and_keep_their_links",
    ("prediction_errors", "prediction_errors"): "test_a_logged_query_is_stored_redacted",
    ("query_log", "query_log"): "test_a_logged_search_is_stored_redacted",
}
#: Tables that hold no free text: identities (paths, session and space names), ids, numbers, vectors, configuration.
NOT_TEXT = {
    "config",
    "document_sessions",
    "embed_refusals",
    "embed_spaces",
    "embed_truncations",
    "folder_summaries_vec",
    "folder_summary_truncations",
    "paper_paths",
    "relationships",
    "{tbl}",  # a space's vectors
}


def test_every_text_store_is_covered():
    """A new table redacts its text and gets a leak case here, or is named as holding none."""
    import re

    package = Path(ingest.__file__).parent
    sites = {
        (source.relative_to(package).with_suffix("").as_posix(), table)
        for source in package.rglob("*.py")
        if source.name not in ("db.py", "migrate.py")
        for table in re.findall(r"INSERT\s+(?:OR\s+\w+\s+)?INTO\s+\[?([\w{}]+)", source.read_text(encoding="utf-8"))
    }
    assert {s for s in sites if s[1] not in NOT_TEXT} == set(TEXT_STORES)
    assert all(name in globals() for name in TEXT_STORES.values())
