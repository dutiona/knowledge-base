"""The lean HTTP surface (#543): what each surface serves, and the reference that documents both."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
from unittest.mock import patch

import pytest

from knowledge_base import server
from tests.conftest import add_chunk, assert_current_chunks, machine_token, names_the_embedder

_ROOT = Path(__file__).resolve().parent.parent


def _names(hub) -> set[str]:
    return {tool.name for tool in asyncio.run(hub.list_tools())}


def test_the_reference_documents_every_stdio_tool():
    reference = (_ROOT / "docs/reference/mcp-tools.md").read_text()
    assert set(re.findall(r"^### (\S+)$", reference, re.MULTILINE)) == _names(server.mcp)


def _call(kb_http, name, arguments, machine="laptop"):
    response = kb_http.rpc("tools/call", {"name": name, "arguments": arguments}, machine=machine)
    assert response.status_code == 200
    return response.json()["result"]


def _text(result) -> str:
    return "".join(part.get("text", "") for part in result["content"])


def test_search_fails_loudly_while_the_embedder_is_down(kb_http, stub_embedder):

    stub_embedder.down = 503
    result = _call(kb_http, "search_index", {"query": "attention"})
    assert result["isError"] is True
    assert "HTTP 503" in _text(result) and "retry later" in _text(result)
    assert not names_the_embedder(_text(result))
    assert "fts" not in _text(result)  # a keyword search is the caller's own choice, never offered as a way out

    assert _call(kb_http, "search_index", {"query": "attention", "mode": "fts"})["isError"] is False


# --- a caller's own query embedding (#676) ---


@pytest.fixture
def supplied(kb_http) -> dict:
    """One stored document, and the two arguments a client whose embedder is the store's own would add."""
    from knowledge_base.settings import declared_identity, load_embed_settings
    from tests.declared_env import TEST_EMBED_DIM

    stored = {"name": "quokkas.md", "content": "Quokkas live on Rottnest Island."}
    assert _call(kb_http, "ingest_text", stored)["isError"] is False
    return {
        "query_embedding": [1.0] + [0.0] * (TEST_EMBED_DIM - 1),
        "query_embedding_identity": declared_identity(load_embed_settings()),
    }


def test_a_supplied_embedding_is_searched_while_the_embedder_is_down(kb_http, stub_embedder, supplied):
    stub_embedder.down = 503
    found = _call(kb_http, "search_index", {"query": "marsupials", **supplied})
    assert found["isError"] is False
    assert [(hit["content"], hit["match_type"]) for hit in json.loads(_text(found))] == [
        ("Quokkas live on Rottnest Island.", "vec")
    ]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({"query_embedding_identity": {"model": "other-model"}}, "differs in model (the space records"),
        ({"query_embedding_identity": None}, "differs in model (the space records"),
        ({"query_embedding": None}, "query_embedding is missing"),
        ({"query_embedding": []}, "got 0"),
        ({"query_embedding": [None] * 1024}, "should be a valid number"),
        ({"mode": "fts"}, "mode 'fts' searches no embedding"),
    ],
    ids=["another model", "no identity", "no vector", "empty vector", "nulls", "fts"],
)
def test_a_refused_embedding_never_falls_back(kb_http, stub_embedder, supplied, change, reason):
    """The embedder is up and the query's word is in the store, so either fallback would answer."""
    refused = _call(kb_http, "search_index", {"query": "quokkas", **supplied, **change})
    assert refused["isError"] is True
    assert reason in _text(refused)
    assert len(_text(refused)) < 1000  # one bad number is reported, not each of them
    assert stub_embedder == []


def _count(table: str) -> int:
    from knowledge_base.db import get_connection

    conn = get_connection()
    try:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]  # noqa: S608 -- a test's own literal
    finally:
        conn.close()


def _vec_table() -> str:
    from knowledge_base.db import get_connection, get_vec_table_name

    conn = get_connection()
    try:
        return get_vec_table_name(conn)
    finally:
        conn.close()


_DOCUMENT = "# Cross-machine notes\n\n" + "".join(
    f"Paragraph {i} explains why zanzibarquokka retrieval matters across machines. " for i in range(40)
)


def test_text_ingested_by_one_machine_is_found_by_another(kb_http):
    stored = _call(kb_http, "ingest_text", {"name": "notes/cross-machine.md", "content": _DOCUMENT}, machine="laptop")
    assert stored["isError"] is False
    assert json.loads(_text(stored))["source_uri"] == "content://laptop/notes/cross-machine.md"

    found = _call(kb_http, "search_index", {"query": "zanzibarquokka"}, machine="desktop")
    assert found["isError"] is False
    uris = {hit["source_uri"] for hit in json.loads(_text(found))}
    assert uris == {"content://laptop/notes/cross-machine.md"}


def test_identical_text_is_stored_once(kb_http):
    first = json.loads(_text(_call(kb_http, "ingest_text", {"name": "a.md", "content": _DOCUMENT})))
    again = json.loads(_text(_call(kb_http, "ingest_text", {"name": "a.md", "content": _DOCUMENT})))
    assert first["chunks_added"] > 0
    assert again["chunks_added"] == 0
    assert again["chunks_skipped"] == first["chunks_added"]


def test_ingest_fails_loudly_while_the_embedder_is_down(kb_http, stub_document_embedder):
    for status in (503, 401):
        stub_document_embedder.down = status
        failed = _call(kb_http, "ingest_text", {"name": "down.md", "content": _DOCUMENT})
        assert failed["isError"] is True
        assert f"HTTP {status}" in _text(failed) and "nothing was stored" in _text(failed)
        assert not names_the_embedder(_text(failed))
        assert (_count("chunks"), _count("document_sessions"), _count(_vec_table())) == (0, 0, 0)

    stub_document_embedder.down = None
    assert _call(kb_http, "ingest_text", {"name": "down.md", "content": _DOCUMENT})["isError"] is False
    assert _count("chunks") > 0


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("", "text"),
        ("  ", "text"),
        ("a\nb", "text"),
        ("a\u202eb", "text"),
        ("a\u2028b", "text"),
        ("/notes.md", "text"),
        ("n" * 256, "text"),
        ("ok.md", ""),
        ("ok.md", "  \n"),
    ],
    ids=[
        "empty",
        "blank",
        "newline",
        "bidi",
        "line-separator",
        "leading-slash",
        "too-long",
        "no-content",
        "blank-content",
    ],
)
def test_ingest_text_refuses_a_bad_name_or_empty_content(kb_http, name, content):
    refused = _call(kb_http, "ingest_text", {"name": name, "content": content})
    assert refused["isError"] is True
    assert ("content is empty" if name == "ok.md" else "name must be") in _text(refused)
    assert _count("chunks") == 0


def test_ingest_text_refuses_a_lone_surrogate_name(kb_http):
    arguments = '{"name":"a\\ud800b","content":"text"}'  # a lone surrogate, as a JSON escape
    call = '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"ingest_text","arguments":'
    body = call + arguments + "}}"
    response = kb_http.request(
        "POST",
        authorization=f"Bearer {machine_token('laptop')}",
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        content=body.encode(),
    )
    assert response.status_code == 200
    assert response.json()["result"]["isError"] is True
    assert "name must be" in _text(response.json()["result"])
    assert _count("chunks") == 0


def test_a_concurrent_duplicate_rolls_back_and_a_retry_completes(kb_http, stub_document_embedder):
    from knowledge_base.chunking import chunk_text
    from knowledge_base.db import get_connection
    from tests.declared_env import TEST_EMBED_DIM

    second = chunk_text(_DOCUMENT)[1]
    raced: list[bool] = []

    def _racing_embed(batch, *_args, expected_dim=None, **_kwargs):
        if not raced:  # another machine stores the same passage while this call embeds
            raced.append(True)
            other = get_connection()
            add_chunk(other, second, source_uri="content://desktop/other.md")
            other.commit()
            other.close()
        return [[0.1] * (expected_dim or TEST_EMBED_DIM) for _ in batch]

    stub_document_embedder.answer = _racing_embed
    lost = _call(kb_http, "ingest_text", {"name": "race.md", "content": _DOCUMENT})
    assert lost["isError"] is True
    assert "another call changed some of the same passages meanwhile" in _text(lost)
    assert _count("chunks") == 1  # the winner's passage; the rollback itself is test_ingest's rolls_back test

    retried = json.loads(_text(_call(kb_http, "ingest_text", {"name": "race.md", "content": _DOCUMENT})))
    assert retried["chunks_skipped"] == 1
    assert retried["chunks_added"] == len(set(chunk_text(_DOCUMENT))) - 1


# --- the HTTP surface is exactly the approved map ---

_APPROVED = {"search_index", "read_on", "judge_query", "related_papers", "ingest_text", "ingest_url"}


def test_http_serves_exactly_the_approved_tools(kb_http):
    response = kb_http.rpc("tools/list")
    assert response.status_code == 200
    assert {tool["name"] for tool in response.json()["result"]["tools"]} == _APPROVED


def test_every_http_tool_is_its_stdio_tool():
    stdio = {tool.name: tool for tool in asyncio.run(server.mcp.list_tools())}
    for tool in asyncio.run(server.network.list_tools()):
        assert tool.parameters == stdio[tool.name].parameters
        assert tool.description == stdio[tool.name].description


def test_no_stdio_only_tool_is_reachable_over_http(kb_http, tmp_path, stub_document_embedder):
    canary = tmp_path / "canary.md"
    canary.write_text("ultraviolet canary word")
    for name in _names(server.mcp) - _APPROVED:
        arguments = {"path": str(canary)} if name in ("ingest", "reingest") else {}
        assert _call(kb_http, name, arguments)["isError"] is True, name
    assert _call(kb_http, "ingest", {"path": "/proc/self/environ"})["isError"] is True
    assert (_count("chunks"), list(stub_document_embedder)) == (0, [])


def test_no_http_tool_takes_a_path():
    for tool in asyncio.run(server.network.list_tools()):
        for prop in tool.parameters.get("properties", {}):
            assert prop != "path" and not prop.endswith(("_path", "_dir")), (tool.name, prop)


def test_an_unexpected_failure_reveals_nothing_over_http(kb_http, monkeypatch):
    def _broken(*_args, **_kwargs):
        raise RuntimeError("marker-7f3a internal detail")

    monkeypatch.setattr("knowledge_base.routes.search.search", _broken)
    result = _call(kb_http, "search_index", {"query": "q"})
    assert result["isError"] is True
    assert "marker-7f3a" not in _text(result)


@pytest.mark.parametrize("hub", ["mcp", "network"])
def test_each_hubs_instructions_name_its_real_tools(hub):
    instructions = getattr(server, hub).instructions
    quoted = set(re.findall(r"'([a-z_]+)'", instructions))
    assert quoted <= _names(getattr(server, hub))
    if hub == "network":
        assert quoted == _APPROVED


@pytest.mark.parametrize("name", ["search_index", "read_on"])
@pytest.mark.parametrize("hub", ["mcp", "network"])
def test_a_session_is_told_that_a_result_is_a_quote(hub, name):
    """In the server's instructions, and in the description of the tool, which a session has when it reads a result."""
    served = getattr(server, hub)
    (tool,) = (tool for tool in asyncio.run(served.list_tools()) if tool.name == name)
    for text in (served.instructions, tool.description):
        (said,) = [s for s in re.split(r"(?<=\.)\s", " ".join(text.split())) if "instruction" in s]
        assert re.search(r"\bquote[sd]?\b", said) and re.search(r"\b(not|never)\b.*\binstructions?\b", said)


def test_a_session_reads_on_from_a_result(kb_http, stub_embedder, stub_document_embedder):
    """#857: with the embedder down, because nothing needs a vector."""
    from knowledge_base.db import get_connection

    conn = get_connection()
    for i, text in enumerate(["what came before", "a quokka is cut in the mid", "dle of a word", "the rest"]):
        add_chunk(conn, text, source_uri="corpus:/a/paper.pdf", source_type="pdf", chunk_index=i)
    conn.commit()
    conn.close()
    stub_embedder.down = stub_document_embedder.down = 503

    (hit,) = json.loads(_text(_call(kb_http, "search_index", {"query": "quokka", "mode": "fts"})))
    place = {"chunk_id": hit["chunk_id"], "document": hit["source_uri"]}
    around = json.loads(_text(_call(kb_http, "read_on", place)))
    assert [passage["content"] for passage in around["before"] + around["after"]] == [
        "what came before",
        "dle of a word",
    ]
    assert (around["more_before"], around["more_after"], around["revision"]) == (0, 1, hit["revision"])
    onward = json.loads(
        _text(_call(kb_http, "read_on", place | {"chunk_id": around["after"][0]["chunk_id"], "before": 0}))
    )
    assert ([p["content"] for p in onward["after"]], onward["more_after"]) == (["the rest"], 0)

    refused = _call(kb_http, "read_on", place | {"document": "/nowhere/marker-51c.pdf"})
    assert refused["isError"] is True and "marker-51c" not in _text(refused)


# --- the papers linked to one paper (#790) ---


def test_a_session_goes_from_a_search_to_a_papers_links_and_on(kb_http, stub_embedder, stub_document_embedder):
    from knowledge_base.db import get_connection
    from knowledge_base.papers import add_relationship, register_paper

    conn = get_connection()
    cited, citing = "A Generic Library for Digital Topology and Its Uses", "Another Work About Images"
    add_chunk(conn, "the text of the cited paper", source_uri="corpus:/a/cited.pdf", source_type="pdf")
    passage = add_chunk(conn, f"quokka [1] Doe. {cited}.", source_uri="corpus:/a/citing.pdf", source_type="pdf")
    ids = [
        register_paper(conn, title, ["Doe"], 2020, source_uri=f"corpus:/a/{name}.pdf")["paper_id"]
        for title, name in ((cited, "cited"), (citing, "citing"))
    ]
    add_relationship(conn, ids[1], ids[0], "cites", 1.0, passage)
    add_relationship(conn, ids[0], ids[1], "similar", 0.7)
    conn.close()
    stub_embedder.down = stub_document_embedder.down = 503

    (hit,) = json.loads(_text(_call(kb_http, "search_index", {"query": "quokka", "mode": "fts"})))
    links = json.loads(_text(_call(kb_http, "related_papers", {"document": hit["source_uri"]})))
    assert [(paper["title"], paper["passage"]) for paper in links["cites"]] == [(cited, f"quokka [1] Doe. {cited}.")]
    assert "warning" in links

    onward = json.loads(_text(_call(kb_http, "related_papers", {"document": links["cites"][0]["document"]})))
    assert [paper["title"] for paper in onward["cited_by"]] == [citing]
    assert [paper["closeness"] for paper in onward["closest_in_its_folder"]] == [0.7]
    assert (list(stub_embedder), list(stub_document_embedder)) == ([], [])


def test_an_unknown_paper_is_an_error_that_says_what_to_give(kb_http):
    refused = _call(kb_http, "related_papers", {"document": "/nowhere/marker-51c.pdf"})
    assert refused["isError"] is True
    assert "A search result's source_uri, given as it is, works when" in _text(refused)
    assert "marker-51c" not in _text(refused)


def test_a_close_paper_is_never_said_to_be_more():
    """The answers to a session may hold any word in a title; what KB itself says may not."""
    from knowledge_base import links

    (tool,) = (tool for tool in asyncio.run(server.network.list_tools()) if tool.name == "related_papers")
    said = [tool.description, server.network.instructions, links._NOTE]
    assert all("close in meaning" in text for text in said)
    assert not re.search("bridge|build", " ".join([*said, links._NO_CLOSEST, links._NO_SUCH_PAPER]), re.IGNORECASE)


# --- no HTTP tool deletes: the vision/browser refusal, and the behaviour it protects ---


@pytest.mark.parametrize("var", ["KNOWLEDGE_BASE_VISION", "KNOWLEDGE_BASE_BROWSER"])
def test_http_refuses_to_build_while_vision_or_the_browser_is_on(monkeypatch, token_file, var):
    from knowledge_base.auth import TokenTable
    from knowledge_base.exceptions import ValidationError

    monkeypatch.setenv("KNOWLEDGE_BASE_VISION", "off")
    monkeypatch.setenv("KNOWLEDGE_BASE_BROWSER", "off")
    monkeypatch.setenv(var, "on")
    with pytest.raises(ValidationError, match=var):
        server.build_http_app(TokenTable.load(token_file))


def _snapshot(conn) -> dict[str, set[tuple]]:
    """Every row of every regular table. Virtual tables and their shadow tables (FTS5, sqlite-vec) are internal
    storage an insert rewrites in place, so they are left out."""
    rows = conn.execute("SELECT name, sql FROM sqlite_master WHERE type = 'table'").fetchall()
    virtual = [name for name, sql in rows if (sql or "").upper().startswith("CREATE VIRTUAL")]
    tables = [name for name, _ in rows if not name.startswith(("sqlite_", *virtual))]
    return {t: {tuple(r) for r in conn.execute(f"SELECT * FROM {t}")} for t in tables}  # noqa: S608 -- schema names


#: The only rows a network tool may add; every other table must be exactly as it was.
_INSERT_ONLY = {"chunks", "document_sessions", "prediction_errors", "query_log"}


def test_no_http_tool_deletes(
    declared_db,
    monkeypatch,
    http_requests,
    fake_dns,
    public_net,
    stub_embedder,
    stub_document_embedder,
    operator_ollama,
):
    from fastmcp import Client

    from knowledge_base.conclusions import record_conclusion
    from knowledge_base.db import get_connection
    from knowledge_base.ingest import ingest_text
    from knowledge_base.papers import register_paper
    from knowledge_base.web import ingest_url

    url = "https://page.example.test/article"
    fake_dns["page.example.test"] = ["203.0.113.10"]
    page = "<html><head><title>T</title></head><body><article><h1>A</h1>{}</article></body></html>"

    def _serve(text):
        http_requests.handlers["page.example.test"] = lambda request: httpx.Response(
            200, html=page.format(f"<p>{text}</p>")
        )

    conn = get_connection()
    ingest_text(conn, "the original notes about quokkas", source_uri="content:///notes.md", source_type="markdown")
    ingest_text(conn, "the original page about quokkas " * 30, source_uri=url, source_type="web")
    add_chunk(conn, "a figure", source_uri=url, source_type="figure", chunk_index=2_000_000)
    conn.commit()
    register_paper(conn, "A paper", source_uri=url)
    ids = [r[0] for r in conn.execute("SELECT id FROM chunks ORDER BY id LIMIT 2")]
    record_conclusion(conn, "quokkas are happy", 0.9, ids)
    conn.execute("INSERT INTO query_log (query, top_k, mode, keyword_prefilter) VALUES ('wombats', 10, 'fts', 0)")
    conn.commit()
    before = _snapshot(conn)

    monkeypatch.setenv("KNOWLEDGE_BASE_VISION", "off")
    monkeypatch.setenv("KNOWLEDGE_BASE_BROWSER", "off")
    _serve("an edited page about quokkas, now with other words entirely " * 30)

    async def _run():
        async with Client(server.network) as client:
            for mode in ("hybrid", "fts", "vec"):
                await client.call_tool("search_index", {"query": "quokkas", "mode": mode})
            await client.call_tool("judge_query", {"verdict": "answered", "query": "quokkas"})
            await client.call_tool("related_papers", {"document": url})
            await client.call_tool("ingest_text", {"name": "notes.md", "content": "edited notes about quokkas"})
            await client.call_tool("ingest_text", {"name": "notes.md", "content": "the original notes about quokkas"})
            await client.call_tool("ingest_url", {"url": url})

    asyncio.run(_run())
    after = _snapshot(conn)
    for table, rows in before.items():
        if table in _INSERT_ONLY:
            assert rows <= after[table], table  # rows added, none deleted or rewritten
        elif table == "chunk_occurrences":  # a document ingested again says where and when; none stops holding a chunk
            assert {r[1:3] for r in rows} <= {r[1:3] for r in after[table]}
        elif table == "documents":  # a head may grow; no document goes
            heads = {uri: head for uri, head, _ in after[table]}
            assert all(heads[uri] >= head for uri, head, _ in rows)
        elif table == "current_chunks":  # it follows the heads, which may pass a chunk over but lose none
            assert_current_chunks(conn)
        elif table == "embed_spaces":  # only the active space's chunk_count, which may only grow
            columns = [c[1] for c in conn.execute("PRAGMA table_info(embed_spaces)")]
            k, name, status = (columns.index(c) for c in ("chunk_count", "name", "status"))
            assert {r[:k] + r[k + 1 :] for r in after[table]} == {r[:k] + r[k + 1 :] for r in rows}
            old = {r[name]: r for r in rows}
            for r in after[table]:
                grown = r[k] >= old[r[name]][k] if r[status] == "active" else r[k] == old[r[name]][k]
                assert grown, r[name]
        else:
            assert after[table] == rows, table  # e.g. no job queued, no relationship touched
    assert conn.execute("SELECT COUNT(*) FROM passages WHERE source_type = 'figure'").fetchone()[0] == 1

    # Control: the same URL through the local tool with vision on replaces the page's figure chunk.
    monkeypatch.setenv("KNOWLEDGE_BASE_VISION", "on")
    ingest_url(conn, url)
    assert conn.execute("SELECT COUNT(*) FROM passages WHERE source_type = 'figure'").fetchone()[0] == 0
    conn.close()


# --- holding back new texts (#887) ---

_HOLD = "The store is being rebuilt until 9 January."


@pytest.fixture
def page_url(http_requests, fake_dns, public_net, monkeypatch) -> str:
    """A page that ``ingest_url`` can take, with vision and the browser off as over HTTP."""
    monkeypatch.setenv("KNOWLEDGE_BASE_VISION", "off")
    monkeypatch.setenv("KNOWLEDGE_BASE_BROWSER", "off")
    fake_dns["page.example.test"] = ["203.0.113.10"]
    page = f"<html><body><article><p>{'a page about quokkas ' * 40}</p></article></body></html>"
    http_requests.handlers["page.example.test"] = lambda _request: httpx.Response(200, html=page)
    return "https://page.example.test/article"


def _served(*calls: tuple[str, dict]) -> list:
    """The result of each call, made in this process on what the service serves."""
    from fastmcp import Client

    async def _run():
        async with Client(server.network) as client:
            return [await client.call_tool(name, arguments, raise_on_error=False) for name, arguments in calls]

    return asyncio.run(_run())


def test_a_hold_refuses_new_texts_and_nothing_else(
    declared_db, monkeypatch, http_requests, page_url, stub_embedder, stub_document_embedder
):
    from knowledge_base.db import get_connection
    from knowledge_base.papers import register_paper

    conn = get_connection()
    passage = add_chunk(conn, "stored earlier about quokkas", source_uri="corpus:/a/paper.pdf", source_type="pdf")
    register_paper(conn, "A paper", source_uri="corpus:/a/paper.pdf")
    conn.commit()
    before = _snapshot(conn)
    monkeypatch.setenv("KNOWLEDGE_BASE_INGEST_HOLD", _HOLD)

    refused = _served(("ingest_text", {"name": "a.md", "content": _DOCUMENT}), ("ingest_url", {"url": page_url}))
    assert [result.is_error for result in refused] == [True, True]
    assert (list(http_requests), list(stub_document_embedder), _snapshot(conn)) == ([], [], before)

    document = {"document": "corpus:/a/paper.pdf"}
    served = _served(
        ("search_index", {"query": "quokkas"}),
        ("read_on", document | {"chunk_id": passage}),
        ("judge_query", {"verdict": "answered", "query": "quokkas"}),
        ("related_papers", document),
    )
    assert [result.is_error for result in served] == [False] * 4
    conn.close()


def test_the_words_of_a_hold_reach_the_session(kb_http, monkeypatch):
    """Over the real server, which masks the text of every error but a ``ToolError``."""
    monkeypatch.setenv("KNOWLEDGE_BASE_INGEST_HOLD", f" {_HOLD} ")
    text = _call(kb_http, "ingest_text", {"name": "a.md", "content": _DOCUMENT})
    page = _call(kb_http, "ingest_url", {"url": "https://page.example.test/article"})
    assert (text["isError"], page["isError"]) == (True, True)
    assert _text(text) == (
        "nothing was stored: KB takes no new texts for now. Keep the whole text in a file, or ask the user to keep it, "
        f"and send it again later; sending it now gives this answer again. {_HOLD}"
    )
    assert _text(page) == (
        "nothing was stored: KB takes no new texts for now. Note the address, or tell it to the user, "
        f"and send it again later; sending it now gives this answer again. {_HOLD}"
    )


@pytest.mark.parametrize("hold", [None, "", "  "], ids=["unset", "empty", "blank"])
def test_an_empty_hold_holds_nothing(
    declared_db, monkeypatch, page_url, stub_embedder, stub_document_embedder, operator_ollama, hold
):
    if hold is not None:
        monkeypatch.setenv("KNOWLEDGE_BASE_INGEST_HOLD", hold)
    stored = _served(("ingest_text", {"name": "a.md", "content": _DOCUMENT}), ("ingest_url", {"url": page_url}))
    assert all(json.loads(result.content[0].text)["chunks_added"] for result in stored)


# --- the request-body cap ---

_JSON_HEADERS = {"Accept": "application/json", "Content-Type": "application/json"}


def _oversized_ingest() -> bytes:
    arguments = {"name": "big.md", "content": "x" * server.MAX_REQUEST_BYTES}
    return json.dumps(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "ingest_text", "arguments": arguments}}
    ).encode()


def test_a_body_over_the_cap_is_refused_before_any_tool_runs(kb_http, stub_document_embedder):
    authorization = {"Authorization": f"Bearer {machine_token('laptop')}"}
    body = _oversized_ingest()
    sized = httpx.post(kb_http.url + "/mcp", content=body, headers={**_JSON_HEADERS, **authorization}, timeout=30)
    chunked = httpx.post(
        kb_http.url + "/mcp",
        content=iter([body[i : i + 65536] for i in range(0, len(body), 65536)]),
        headers={**_JSON_HEADERS, **authorization},
        timeout=30,
    )
    assert (sized.status_code, sized.content) == (413, b"")
    assert (chunked.status_code, chunked.content) == (413, b"")
    assert (_count("chunks"), list(stub_document_embedder)) == (0, [])


def test_a_body_at_the_cap_is_served(kb_http):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}}).encode()
    body += b" " * (server.MAX_REQUEST_BYTES - len(body))
    response = kb_http.request(
        "POST", authorization=f"Bearer {machine_token('laptop')}", headers=_JSON_HEADERS, content=body
    )
    assert response.status_code == 200
    assert {tool["name"] for tool in response.json()["result"]["tools"]} == _APPROVED


def test_an_unauthenticated_oversized_body_meets_the_gate(kb_http):
    response = kb_http.request("POST", headers=_JSON_HEADERS, content=_oversized_ingest())
    assert response.status_code == 401


def test_docs_state_the_counts_per_surface():
    counts = f"{len(_names(server.mcp))} tools over stdio, {len(_names(server.network))} over HTTP"
    for doc in ("README.md", "AGENTS.md", "GEMINI.md", "docs/reference/mcp-tools.md"):
        assert counts in (_ROOT / doc).read_text(), doc


@pytest.mark.parametrize(
    ("hub", "tool", "target", "arguments"),
    [
        ("mcp", "get_paper_tool", "knowledge_base.routes.papers.get_paper", {"paper_id": 1}),
        ("network", "search_index", "knowledge_base.routes.search.search", {"query": "q"}),
    ],
    ids=["stdio", "network"],
)
def test_a_domain_error_reads_as_its_message(declared_db, monkeypatch, hub, tool, target, arguments):
    """A KnowledgeBaseError a tool lets through reads as its own text on both hubs (#598, #543 D6)."""
    import threading

    from fastmcp import Client

    from knowledge_base.exceptions import NotFoundError

    monkeypatch.setattr("knowledge_base._conn._local", threading.local())

    async def _run():
        async with Client(getattr(server, hub)) as client:
            return await client.call_tool(tool, arguments, raise_on_error=False)

    with patch(target, side_effect=NotFoundError("marker refusal")):
        result = asyncio.run(_run())
    assert result.is_error
    assert [getattr(c, "text", None) for c in result.content] == ["marker refusal"]
