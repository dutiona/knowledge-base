"""The connection to each embedder URL kept open between searches, and a broken one replaced (#899).

Over real loopback sockets: ``http_requests`` replaces the layer whose connections are counted here.
"""

from __future__ import annotations

import json
import socket
import struct
import threading
import time
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import pytest

from knowledge_base import embeddings
from knowledge_base.embeddings import _TURNS, OpenAICompatProvider, _provider_cache
from knowledge_base.utils import egress_deadline

#: The server's idle limit and the interval under it, shrunk from minutes.
IDLE, TICK = 1.5, 0.5


class Embedder:
    """An embedder on a loopback port that closes a connection silent for *idle*, and after any answer but 200."""

    def __init__(self, idle: float = IDLE) -> None:
        self.requests: list[tuple[str, int, str | None]] = []  # method and path, client port, Authorization
        self.forms: list[str | None] = []  # the form each embedding asked for
        self.silent = False  # takes a request and never answers it
        self.drips = False  # answers a header byte by byte, without an end
        self.refuses_base64 = False  # answers 400 to a request that asks for it
        self.breaks = 0  # so many of the next embeddings end in a reset, unanswered
        self._ended = threading.Event()
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"
            timeout = idle

            def log_message(self, format: str, *args: Any) -> None:
                pass

            def do_HEAD(self) -> None:
                self._note()
                self._answer(200 if self.path == "/health" else 404, b"")

            def do_POST(self) -> None:
                self._note()
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                texts = body["input"]
                outer.forms.append(body.get("encoding_format"))
                if outer.refuses_base64 and "encoding_format" in body:
                    self._answer(400, b"")
                    return
                if outer.breaks:
                    outer.breaks -= 1
                    self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
                    self.connection.close()
                    self.close_connection = True
                    return
                data = [{"index": i, "embedding": [1.0, 0.0]} for i in range(len(texts))]
                self._answer(200, json.dumps({"data": data}).encode())

            def _note(self) -> None:
                asked = f"{self.command} {self.path}"
                outer.requests.append((asked, self.client_address[1], self.headers["Authorization"]))

            def _answer(self, status: int, body: bytes) -> None:
                if outer.silent:
                    outer._ended.wait(20)
                    self.close_connection = True
                    return
                self.send_response(status)
                if status != 200:
                    self.send_header("Connection", "close")  # said, as llama-server does; http.server then closes
                while outer.drips and not outer._ended.wait(0.02):
                    self.flush_headers()
                    self.wfile.write(b"x")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._server.handle_error = lambda *_: None  # type: ignore[method-assign]  # a reset is this server's own
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        threading.Thread(target=self._server.serve_forever, args=(0.01,), daemon=True).start()

    def ports(self, method: str) -> list[int]:
        """The client port of each request of *method*, in arrival order: one port is one connection."""
        return [port for asked, port, _ in self.requests if asked.startswith(method)]

    def close(self) -> None:
        self._ended.set()
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch) -> None:
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def start() -> Iterator[Callable[..., Embedder]]:
    """Start an embedder; every one started ends with the test."""
    started: list[Embedder] = []

    def _start(**options) -> Embedder:
        started.append(Embedder(**options))
        return started[-1]

    _provider_cache.clear()
    _TURNS.clear()
    yield _start
    for embedder in started:
        embedder.close()
    _provider_cache.clear()
    _TURNS.clear()


@pytest.fixture
def warm() -> Iterator[Callable[[OpenAICompatProvider], threading.Event]]:
    """Keep a provider warm at ``TICK``; every warm-up ends with the test."""
    stops: list[threading.Event] = []

    def _warm(provider: OpenAICompatProvider) -> threading.Event:
        stops.append(provider.keep_warm(TICK))
        return stops[-1]

    yield _warm
    for stop in stops:
        stop.set()


def _provider(*embedders: Embedder, **options) -> OpenAICompatProvider:
    first, *others = (e.url for e in embedders)
    return OpenAICompatProvider(first, fallbacks=tuple(others), allow_loopback=True, **options)


def _embed(provider: OpenAICompatProvider) -> None:
    assert provider.embed(["x"], "m", 2) == [[1.0, 0.0]]


def _embeds_on(provider: OpenAICompatProvider, embedder: Embedder, ports: list[int]) -> None:
    """Embed until an embedding goes out on one of *ports*: one that comes during a ``HEAD`` rightly opens its own."""

    def _embedded() -> bool:
        with egress_deadline(5):  # one that hangs is a failure, not a wait
            _embed(provider)
        return embedder.ports("POST")[-1] in ports

    _until(_embedded)


def _until(condition: Callable[[], object]) -> None:
    """Wait until *condition* holds; the test fails if it never does."""
    end = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < end, "the condition never held"
        time.sleep(0.005)


def _threads(*embedders: Embedder) -> list[threading.Thread]:
    """The warm-up's threads for *embedders*, each named by its URL's host and port."""
    names = {f"embedder-warm {e.url.removeprefix('http://')}" for e in embedders}
    return [t for t in threading.enumerate() if t.name in names]


# --- the connection kept open ---


def test_searches_around_a_silence_use_the_connection_that_the_warm_up_opened(start, warm):
    embedder = start()
    provider = _provider(embedder)
    warm(provider)
    _until(lambda: embedder.requests)
    opened = embedder.ports("HEAD")[:1]
    _embeds_on(provider, embedder, opened)
    time.sleep(3 * IDLE)
    _embeds_on(provider, embedder, opened)
    assert {asked for asked, _, _ in embedder.requests} == {"HEAD /health", "POST /v1/embeddings"}


def test_without_the_warm_up_a_silence_costs_a_connection(start):
    embedder = start()
    provider = _provider(embedder)
    _embed(provider)
    time.sleep(2 * IDLE)
    _embed(provider)
    assert len(set(embedder.ports("POST"))) == 2


def test_a_connection_that_the_server_closed_is_opened_again_off_the_searches_path(start, warm):
    embedder = start(idle=TICK / 3)  # closes it between any two requests
    provider = _provider(embedder)
    warm(provider)
    _until(lambda: len(embedder.requests) >= 3)
    assert len(set(embedder.ports("HEAD"))) >= 3
    _embed(provider)


def test_the_head_carries_no_key(start, warm):
    embedder = start()
    provider = _provider(embedder, api_key="sk-test-only")
    warm(provider)
    _until(lambda: embedder.requests)
    _embed(provider)
    keys = {asked: key for asked, _, key in embedder.requests}
    assert keys == {"HEAD /health": None, "POST /v1/embeddings": "Bearer sk-test-only"}


def test_a_silent_url_holds_up_no_other_and_no_record_changes(start, warm, caplog):
    silent, other = start(), start()
    silent.silent = True
    provider = _provider(silent, other)
    warm(provider)
    _until(lambda: silent.requests and len(other.requests) >= 3)
    for health in (provider._health, provider._search_health):
        assert health is not None
        assert health.order(0) == [0, 1] and not health.is_down(0) and not health.is_down(1)
    assert not caplog.records


@pytest.mark.parametrize("fault", ["silent", "drips"])
def test_a_url_that_gives_no_answer_ends_no_warm_up(start, warm, monkeypatch, fault):
    monkeypatch.setattr(embeddings, "_WARM_LIMIT", 0.1)
    embedder = start()
    setattr(embedder, fault, True)
    provider = _provider(embedder)
    warm(provider)
    _until(lambda: len(embedder.requests) >= 2)  # the first HEAD was given up
    setattr(embedder, fault, False)
    asked = len(embedder.requests)
    _until(lambda: len(embedder.requests) >= asked + 2)
    _embeds_on(provider, embedder, embedder.ports("HEAD")[-1:])


def test_the_stop_ends_every_thread(start, warm):
    urls = start(), start()
    stop = warm(_provider(*urls))
    assert len(_threads(*urls)) == 2
    stop.set()
    _until(lambda: not _threads(*urls))


def test_only_a_warmed_client_keeps_a_connection_longer(start, warm):
    """The commands and the stdio server meet no dead connection that they would not have met before."""

    def kept(provider: OpenAICompatProvider) -> float | None:
        return provider._http._transport._pool._keepalive_expiry  # type: ignore[attr-defined]

    provider = _provider(start())
    assert kept(provider) == 5
    warm(provider)
    assert kept(provider) == 2.5 * TICK
    assert provider._http.timeout == httpx.Timeout(120)


# --- a connection that breaks without an answer ---


def test_a_request_whose_connection_breaks_is_sent_once_more(start):
    embedder = start()
    provider = _provider(embedder)
    _embed(provider)
    embedder.breaks = 1
    _embed(provider)
    ports = embedder.ports("POST")
    assert len(ports) == 3 and ports[0] == ports[1] != ports[2]


def test_a_request_without_the_form_that_breaks_is_sent_once_more_as_it_was(start):
    embedder = start()
    embedder.refuses_base64, embedder.breaks = True, 1
    provider = _provider(embedder)
    _embed(provider)
    _embed(provider)
    assert embedder.forms == ["base64", None, None, None]


def test_a_connection_that_breaks_twice_is_the_call_s_error(start):
    embedder = start()
    embedder.breaks = 2
    with pytest.raises(httpx.TransportError):
        _embed(_provider(embedder))
    assert len(embedder.requests) == 2


def test_with_several_urls_the_next_one_is_asked_instead(start):
    primary, backup = start(), start()
    primary.breaks = 1
    _embed(_provider(primary, backup))
    assert (len(primary.requests), len(backup.requests)) == (1, 1)


def test_a_request_that_times_out_is_not_sent_again(http_requests, fake_dns, public_net):
    def slow(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    fake_dns["embedder.example.test"] = ["192.0.2.1"]
    http_requests.handlers["embedder.example.test"] = slow
    with pytest.raises(httpx.ReadTimeout):
        _embed(OpenAICompatProvider("https://embedder.example.test"))
    assert len(http_requests) == 1
