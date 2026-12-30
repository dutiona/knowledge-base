"""Supersession invariant (#360, #677): a document ingested again with changed text is searched as it is now.

Over HTTP, through the tools the agents use: what a name or a page says now is served, what it said before is not, and
history comes back when it is asked for.
"""

from __future__ import annotations

import json

import httpx
import pytest

from knowledge_base import web

PAGE = "https://page.example.test/api"

#: (what the document said, what it says now, a query the earlier text matches better)
CHANGES = [
    (
        "The export call takes two arguments. Export, export: the arguments of the export call are a path and a mode.",
        "The export call takes three arguments: a path, a mode and a timeout in seconds.",
        "arguments of the export call",
    ),
    (
        "The nightly backup of the archive runs at two. The archive backup is nightly, and the backup is kept a week.",
        "The archive is copied every hour, and each copy is kept a month.",
        "nightly backup of the archive",
    ),
]


@pytest.fixture
def call(kb_http, monkeypatch):
    """One tool call over HTTP; ``ingest_url`` finds at *PAGE* the text it is given."""

    def _call(tool: str, /, **arguments):
        if tool == "ingest_url":
            html = f"<html><head><title>T</title></head><body><article><p>{arguments.pop('text')}</p></article></body>"
            fetched = web._Fetched(bytearray(html.encode()), httpx.URL(PAGE), "utf-8", "text/html")
            monkeypatch.setattr(web, "_fetch", lambda _client, _url: fetched)
            arguments["url"] = PAGE
        answer = kb_http.rpc("tools/call", {"name": tool, "arguments": arguments}).json()["result"]
        assert not answer["isError"], answer
        return json.loads(answer["content"][0]["text"])

    return _call


@pytest.mark.parametrize("tool", ["ingest_text", "ingest_url"])
@pytest.mark.parametrize("mode", ["fts", "vec", "hybrid"])
@pytest.mark.parametrize(("before", "now", "query"), CHANGES, ids=["api", "backup"])
def test_a_changed_document_is_served_as_it_is_now(call, tool, mode, before, now, query):
    def ingest(text: str) -> dict:
        return call(tool, name="notes.md", content=text) if tool == "ingest_text" else call(tool, text=text)

    first, second = ingest(before), ingest(now)

    assert (first["revision"], first["chunks_superseded"]) == (1, 0)
    assert (second["revision"], second["chunks_superseded"]) == (2, 1)
    (hit,) = call("search_index", query=query, mode=mode)
    assert (hit["content"], hit["revision"]) == (now, 2)
    history = call("search_index", query=query, mode=mode, include_superseded=True)
    assert {(h["content"], h["revision"], h.get("superseded", False)) for h in history} == {
        (before, 1, True),
        (now, 2, False),
    }
