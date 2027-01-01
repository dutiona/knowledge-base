"""One deadline over a whole search (#675).

Over real loopback sockets: ``http_requests`` replaces exactly the layer the deadline bounds.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from fastmcp.exceptions import ToolError

from knowledge_base import utils
from knowledge_base.db import open_declared_db
from knowledge_base.embeddings import _TURNS, OllamaProvider, OpenAICompatProvider, _provider_cache, _Turns
from knowledge_base.ingest import ingest_text
from knowledge_base.routes.search import search_index
from knowledge_base.search import KeywordSearchExpired, _fts_search
from knowledge_base.utils import DeadlineExceeded, bound_by_deadline, egress_deadline
from tests.conftest import add_chunk
from tests.declared_env import TEST_EMBED_DIM

#: How long a stalled request is held: far beyond every budget here, so a call that waits for it fails its test.
_HOLD = 20


class Embedder:
    """An embedder on a loopback port that answers, stalls, or sends a byte every 50 ms, as ``mode`` says.

    ``only`` limits a bad mode to the requests that hold that text, and ``gates`` hold one until their event.
    A vector's first two components are the length of its text and 1, so a caller can tell its own answer.
    """

    def __init__(self) -> None:
        self.mode = "answer"
        self.only = ""
        self.refuses_base64 = False  # answers 400 to a request that asks for it, whatever the mode
        self.gates: dict[str, threading.Event] = {}
        self.embedded: list[str] = []  # the inputs of the embedding requests, in arrival order
        self.clients: list[int] = []  # the client port of every request
        self.tunnels: list[str] = []  # the targets asked of it as a proxy
        self._ended = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_CONNECT(self) -> None:
                outer.tunnels.append(self.path)
                self.send_error(502)

            def do_POST(self) -> None:
                outer._serve(self)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()

    def _serve(self, request: BaseHTTPRequestHandler) -> None:
        body = json.loads(request.rfile.read(int(request.headers["Content-Length"])))
        self.clients.append(request.client_address[1])
        texts = body.get("input", [body.get("content", "")])
        vectors = [[float(len(text)), 1.0] + [0.0] * (TEST_EMBED_DIM - 2) for text in texts]
        if request.path == "/tokenize":
            answer: dict = {"tokens": [0]}
        else:
            self.embedded += texts
            answer = {"data": [{"index": i, "embedding": v} for i, v in enumerate(vectors)]}
            if request.path == "/api/embed":
                answer = {"embeddings": vectors}
        if self.refuses_base64 and "encoding_format" in body:
            request.send_error(400)
            return
        for text in texts:
            if text in self.gates:
                self.gates[text].wait(_HOLD)
        mode = self.mode if any(self.only in text for text in texts) else "answer"
        if mode == "stall":
            self._ended.wait(_HOLD)
            request.close_connection = True
            return
        raw = json.dumps(answer).encode()
        if mode == "drip":
            raw = raw.ljust(_HOLD * 20)  # else a short answer ends in time and its connection closes under a call
        request.send_response(200)
        request.send_header("Content-Length", str(len(raw)))
        request.end_headers()
        if mode == "answer":
            request.wfile.write(raw)
            return
        for byte in raw[: _HOLD * 20]:
            if self._ended.wait(0.05):
                break
            request.wfile.write(bytes([byte]))
        request.close_connection = True

    def release(self) -> None:
        """End the requests it holds, and every later bad one at once."""
        self._ended.set()

    def close(self) -> None:
        self.release()
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def start() -> Iterator[Callable[[], Embedder]]:
    """Start an embedder; every one started ends with the test."""
    started: list[Embedder] = []

    def _start() -> Embedder:
        started.append(Embedder())
        return started[-1]

    _provider_cache.clear()
    _TURNS.clear()
    yield _start
    for embedder in started:
        embedder.close()
    _provider_cache.clear()
    _TURNS.clear()


def _provider(*embedders: Embedder, **options) -> OpenAICompatProvider:
    first, *others = (e.url for e in embedders)
    return OpenAICompatProvider(first, fallbacks=tuple(others), allow_loopback=True, **options)


def _embed(provider, *texts: str) -> None:
    """Embed *texts* and check that each got the answer to its own text."""
    vectors = provider.embed(list(texts), "m", TEST_EMBED_DIM)
    assert [round(v[0] / v[1]) for v in vectors] == [len(text) for text in texts]


@contextmanager
def _within(seconds: float) -> Iterator[None]:
    started = time.monotonic()
    yield
    assert time.monotonic() - started < seconds


def _until(condition: Callable[[], object]) -> None:
    """Wait until *condition* holds; the test fails if it never does."""
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end, "the condition never held"
        time.sleep(0.005)


# --- the embedder's sockets and queue ---


@pytest.mark.parametrize("mode", ["stall", "drip"])
@pytest.mark.parametrize("build", [_provider, lambda e: OllamaProvider(e.url)], ids=["openai_compat", "ollama"])
def test_an_expired_call_closes_its_connection(start, build, mode):
    """The answer it no longer waits for would otherwise reach the next call on that connection."""
    embedder = start()
    provider = build(embedder)
    embedder.mode = mode
    with _within(2), pytest.raises(DeadlineExceeded), egress_deadline(1):
        provider.embed(["expired"], "m", TEST_EMBED_DIM)

    embedder.mode = "answer"
    _embed(provider, "a longer text")
    assert embedder.clients[1] != embedder.clients[0]


def test_a_queued_call_leaves_at_its_deadline():
    turns = _Turns()
    release, served = threading.Event(), threading.Event()

    def hold() -> None:
        with turns.turn():
            release.wait(_HOLD)

    def wait_without_a_deadline() -> None:
        with turns.turn():
            served.set()

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    _until(lambda: len(turns._queue) == 1)

    def expire() -> None:
        with pytest.raises(DeadlineExceeded), egress_deadline(0.5), turns.turn():
            pytest.fail("the turn is still held")
        expired.set()

    expired = threading.Event()
    threading.Thread(target=expire, daemon=True).start()
    _until(lambda: len(turns._queue) == 2)
    later = threading.Thread(target=wait_without_a_deadline, daemon=True)
    later.start()
    _until(lambda: len(turns._queue) == 3)

    assert expired.wait(2)
    assert len(turns._queue) == 2 and not served.is_set()
    release.set()
    assert served.wait(2)
    later.join(2)
    assert not turns._queue


def test_calls_without_a_deadline_share_one_connection(start):
    embedder = start()
    provider = _provider(embedder)
    _embed(provider, "one")
    _embed(provider, "three")
    assert embedder.clients[1] == embedder.clients[0]


def test_an_embedder_is_still_reached_through_the_environment_proxy(start, monkeypatch):
    proxy = start()
    for name in ("https_proxy", "NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HTTPS_PROXY", proxy.url)
    with pytest.raises(httpx.ProxyError):  # the declared test host, which the floor lets through
        OpenAICompatProvider("https://embedder.example.test").embed(["x"], "m")
    assert proxy.tunnels == ["embedder.example.test:443"]


@pytest.mark.parametrize("missing", ["httpx's pool", "httpcore's backend"])
def test_a_client_the_deadline_cannot_reach_is_refused(missing):
    client = httpx.Client()
    transport: Any = client._transport
    if missing == "httpx's pool":
        del transport._pool
    else:
        del transport._pool._network_backend
    with pytest.raises(RuntimeError, match="_pool"):
        bound_by_deadline(client)


# --- each URL's share of the deadline ---


@pytest.mark.parametrize("options", [{}, {"max_input_tokens": 8}], ids=["uncounted", "counted"])
@pytest.mark.parametrize("mode", ["stall", "drip"])
def test_a_stalled_primary_is_answered_by_the_backup(start, caplog, mode, options):
    primary, backup = start(), start()
    provider = _provider(primary, backup, **options)
    provider._clock = lambda: 1000.0  # the primary stays down between the two searches, however slow the host
    primary.mode = mode
    with _within(2), egress_deadline(2):
        _embed(provider, "first")
    asked = len(primary.clients)
    with egress_deadline(2):
        _embed(provider, "second")

    assert backup.embedded == ["first", "second"]
    assert len(backup.clients) == (4 if options else 2)
    assert len(primary.clients) == asked, "the next search goes straight to the backup"
    (warning,) = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warning.endswith(f"(entry 1 of 2, {primary.url.removeprefix('http://')}, searches): DeadlineExceeded")


def test_a_url_that_refuses_the_form_and_then_stalls_costs_one_share(start, caplog):
    primary, backup = start(), start()
    provider = _provider(primary, backup)
    primary.refuses_base64, primary.mode = True, "stall"

    def search(text: str) -> None:
        with _within(2.5), egress_deadline(2):
            _embed(provider, text)

    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(search, "first")
        _until(lambda: primary.embedded == ["first"] * 2)
        queued = pool.submit(search, "queued")
        _until(lambda: len(provider._turns[0]._queue) == 2)
        first.result(5)
        queued.result(5)

    assert primary.embedded == ["first"] * 2, "the turn is held through both requests, and the queued call gives up"
    assert sorted(backup.embedded) == ["first", "queued"]
    assert len([r for r in caplog.records if r.levelname == "WARNING"]) == 1


def test_an_expired_search_does_not_restart_an_ingest(start):
    """The ingest, which has no deadline, keeps the vectors it has and goes on at the URL the search gave up."""
    primary, backup = start(), start()
    provider = _provider(primary, backup)
    primary.mode, primary.only = "stall", "search"
    primary.gates["ingest 1"] = threading.Event()
    with ThreadPoolExecutor(2) as pool:
        ingest = pool.submit(_embed, provider, "ingest 1", "ingest 2", "ingest 3")
        _until(lambda: primary.embedded == ["ingest 1"])

        def search() -> None:
            with egress_deadline(2):
                _embed(provider, "search")

        searched = pool.submit(search)
        _until(lambda: len(provider._turns[0]._queue) == 2)
        primary.gates["ingest 1"].set()
        searched.result(5)
        ingest.result(5)

    assert primary.embedded == ["ingest 1", "search", "ingest 2", "ingest 3"]
    assert backup.embedded == ["search"]


@pytest.mark.parametrize("urls", [1, 2])
def test_searches_behind_a_hung_ingest_end_in_the_budget(start, caplog, urls):
    embedders = [start() for _ in range(urls)]
    primary = embedders[0]
    provider = _provider(*embedders)
    primary.mode, primary.only = "stall", "ingest"

    def search(_: int) -> Exception | None:
        try:
            with _within(2.5), egress_deadline(2):
                _embed(provider, "search")
        except DeadlineExceeded as exc:
            return exc
        return None

    with ThreadPoolExecutor(9) as pool:
        ingest = pool.submit(provider.embed, ["ingest"], "m")
        _until(lambda: primary.embedded == ["ingest"])
        ended = list(pool.map(search, range(8)))
        assert not ingest.done()
        primary.release()
        ingest.exception(5)

    if urls == 2:
        assert ended == [None] * 8
        assert embedders[1].embedded[:8] == ["search"] * 8
    else:
        assert all(isinstance(exc, DeadlineExceeded) for exc in ended)
        assert not caplog.records, "one URL keeps no state and logs nothing"


@pytest.mark.parametrize("first_answers", [True, False], ids=["a rejected key", "nothing asked"])
def test_a_spent_deadline_claims_no_trial(monkeypatch, first_answers):
    now = [1000.0]
    monkeypatch.setattr(utils, "monotonic", lambda: now[0])
    provider = OpenAICompatProvider("http://first.test", fallbacks=("http://second.test",))
    provider._clock = lambda: now[0]
    health = provider._search_health
    assert health is not None
    failed = health.next([True, False], now[0])
    assert failed is not None
    health.failed(failed, now[0])
    now[0] += 1  # the second URL is due
    due = health.retry_at(1)
    rejected = httpx.HTTPStatusError("401", request=httpx.Request("POST", "http://x"), response=httpx.Response(401))

    def op(i: int, *_: object) -> None:
        now[0] += 10
        raise rejected

    with egress_deadline(5):
        if not first_answers:
            now[0] += 10
        with pytest.raises(httpx.HTTPStatusError if first_answers else DeadlineExceeded):
            provider._failover(op)
    assert health.retry_at(1) == due


# --- the keyword leg ---


def _add_quokkas(conn: sqlite3.Connection) -> None:
    """Add 2,000 chunks that all match ``quokkas``, so the keyword leg outlasts the progress handler's period."""
    for i in range(2000):
        add_chunk(conn, "quokkas", source_uri="content:///n", source_type="note", chunk_index=i, content_hash=f"h{i}")
    conn.commit()


@pytest.fixture
def quokkas(kb_conn) -> sqlite3.Connection:
    _add_quokkas(kb_conn)
    return kb_conn


@pytest.mark.parametrize("when", ["before the leg", "as its statement runs"])
def test_a_keyword_leg_past_the_deadline_is_refused(quokkas, monkeypatch, when):
    now = [1000.0]
    monkeypatch.setattr(utils, "monotonic", lambda: now[0])

    def pass_the_deadline(_statement: str = "") -> None:
        now[0] += 100

    with egress_deadline(10):
        if when == "before the leg":
            pass_the_deadline()
        else:
            quokkas.set_trace_callback(pass_the_deadline)
        with pytest.raises(KeywordSearchExpired, match="did not finish in time; use a shorter query"):
            _fts_search(quokkas, "quokkas", 10)
        quokkas.set_trace_callback(None)
        assert quokkas.execute("SELECT sum(length(content)) FROM chunks").fetchone()[0] == 14_000, "it goes on working"
    assert len(_fts_search(quokkas, "quokkas", 10)) == 10


# --- the tool ---


@pytest.fixture
def store(start, monkeypatch, tmp_path) -> Iterator[tuple[sqlite3.Connection, Embedder]]:
    """A store of one document and the one embedder it declares, with a deadline of 1 s."""
    embedder = start()
    monkeypatch.setenv("KNOWLEDGE_BASE_EMBED_PROVIDER", "openai_compat")
    monkeypatch.setenv("KNOWLEDGE_BASE_EMBED_URL", embedder.url)
    monkeypatch.setenv("KNOWLEDGE_BASE_SEARCH_DEADLINE", "1")
    conn = open_declared_db(tmp_path / "test.db")
    ingest_text(conn, "Quokkas live on Rottnest Island.", source_uri="content:///q.md", source_type="markdown")
    with patch("knowledge_base.routes.search._get_conn", return_value=conn):
        yield conn, embedder
    conn.close()


def _rows(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(row) for row in conn.execute("SELECT failure, fts_chunk_ids, result_chunk_ids FROM query_log")]


def test_an_expired_search_index_is_a_retryable_error_and_a_failed_row(store):
    conn, embedder = store
    embedder.mode = "stall"
    with _within(2), pytest.raises(ToolError) as error:
        search_index("quokkas")
    kind = "the embedding service did not answer within 1 s"
    assert str(error.value).startswith(f"{kind}; retry later, or repeat the call with a query_embedding ")
    assert _rows(conn) == [(kind, "[1]", None)]
    assert len(json.loads(search_index("quokkas", mode="fts"))) == 1


@pytest.mark.parametrize("mode", ["fts", "hybrid"])
def test_an_expired_keyword_leg_is_a_failed_row(store, monkeypatch, mode):
    conn, embedder = store
    _add_quokkas(conn)
    now = [1000.0]
    monkeypatch.setattr(utils, "monotonic", lambda: now[0])
    asked = len(embedder.clients)

    def pass_the_deadline(statement: str) -> None:
        now[0] += 100 if "bm25" in statement else 0

    conn.set_trace_callback(pass_the_deadline)
    with pytest.raises(ToolError) as error:
        search_index("quokkas", mode=mode)
    conn.set_trace_callback(None)
    refusal = "the keyword search did not finish in time; use a shorter query"
    assert str(error.value) == refusal
    assert _rows(conn) == [(refusal, None, None)]
    assert len(embedder.clients) == asked
    assert json.loads(search_index("quokkas", mode=mode))
