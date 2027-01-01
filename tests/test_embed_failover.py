"""An ordered embedder URL list with health-checked failover (#669): the health state machine, the error classes and,
over the repository's fake transport, order, failover, recovery and the one-URL path unchanged."""

from __future__ import annotations

import base64
import json
import logging
import struct

import httpx
import pytest

from knowledge_base.embeddings import _delay, _Health, _Kind, _rank, _TokenizeMissing
from knowledge_base.exceptions import ValidationError

T0 = 1000.0


def _status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://h.example.test/v1/embeddings")
    return httpx.HTTPStatusError("status", request=request, response=httpx.Response(code, request=request))


class TestHealth:
    """Pure: every method takes the instant, so no test sleeps."""

    @staticmethod
    def _down(health: _Health, i: int = 0, now: float = T0) -> None:
        """Fail URL *i* as a NORMAL attempt (the others untried)."""
        tried = [j != i for j in range(3)]
        attempt = health.next(tried, now)
        assert attempt is not None and attempt.index == i
        health.failed(attempt, now)

    def test_order_follows_list_order_while_every_url_is_up(self):
        health = _Health(["a", "b", "c"])
        tried = [False] * 3
        order = []
        while (attempt := health.next(tried, T0)) is not None:
            tried[attempt.index] = True
            order.append((attempt.index, attempt.kind))
        assert order == [(0, _Kind.NORMAL), (1, _Kind.NORMAL), (2, _Kind.NORMAL)]

    def test_a_failed_url_goes_last_until_its_cooldown_ends(self):
        health = _Health(["a", "b", "c"])
        self._down(health, 0)

        assert health.order(T0) == [1, 2, 0]
        assert health.order(T0 + 0.999) == [1, 2, 0]
        assert health.order(T0 + 1) == [0, 1, 2], "due again at the step"

    def test_a_due_url_is_given_to_one_call_only(self):
        health = _Health(["a", "b"])
        self._down(health, 0)
        one, two = [False, False], [False, False]
        first = health.next(one, T0 + 1)
        second = health.next(two, T0 + 1)
        assert (first.index, first.kind) == (0, _Kind.TRIAL)  # type: ignore[union-attr]
        assert (second.index, second.kind) == (1, _Kind.NORMAL)  # type: ignore[union-attr]  # the claim orders it last
        two[1] = True
        last = health.next(two, T0 + 1)
        assert (last.index, last.kind) == (0, _Kind.LAST_RESORT)  # type: ignore[union-attr]

    def test_a_trial_that_outlives_its_step_can_be_claimed_again(self):
        health = _Health(["a", "b"])
        self._down(health, 0)
        assert health.next([False, False], T0 + 1).kind is _Kind.TRIAL  # type: ignore[union-attr]
        assert health.next([False, False], T0 + 2).kind is _Kind.TRIAL  # type: ignore[union-attr]

    def test_failures_back_off_one_second_doubling_to_sixty(self):
        health = _Health(["a", "b"])
        self._down(health, 0)
        now, steps = T0, []
        for _ in range(8):
            due = health.retry_at(0)
            assert due is not None
            steps.append(due - now)
            now = due
            attempt = health.next([False, False], now)
            assert attempt is not None and attempt.kind is _Kind.TRIAL
            health.failed(attempt, now)
        assert steps == [1, 2, 4, 8, 16, 32, 60, 60]
        assert [_delay(f) for f in (1, 2, 7, 8, 40)] == [1, 2, 60, 60, 60]

    def test_a_last_resort_failure_keeps_the_schedule(self):
        health = _Health(["a", "b"])
        self._down(health, 0)
        before = health.retry_at(0)
        attempt = health.next([False, True], T0)
        assert attempt is not None and attempt.kind is _Kind.LAST_RESORT
        assert health.failed(attempt, T0 + 5) is False
        assert health.retry_at(0) == before

    def test_an_answer_clears_the_state_whatever_the_kind(self):
        health = _Health(["a", "b"])
        self._down(health, 0)
        assert health.answered(0) is True, "a down URL answering is reported"
        assert health.retry_at(0) is None
        assert health.answered(0) is False

    def test_a_failure_from_an_attempt_older_than_a_state_change_is_ignored(self):
        health = _Health(["a", "b"])
        # Two NORMAL attempts begin while the URL is up: the first to fail applies, the other is stale.
        a, b = health.next([False, False], T0), health.next([False, False], T0)
        assert a is not None and b is not None
        assert health.failed(a, T0 + 1) is True
        after = health.retry_at(0)
        assert health.failed(b, T0 + 9) is False
        assert health.retry_at(0) == after
        # An answer makes an older attempt's failure stale too.
        health = _Health(["a", "b"])
        old = health.next([False, False], T0)
        assert old is not None
        health.answered(0)
        assert health.failed(old, T0) is False
        assert health.retry_at(0) is None

    def test_overlapping_failed_trials_still_advance_the_backoff(self):
        health = _Health(["a", "b"])
        self._down(health, 0)  # failures 1, due at +1
        a, b = health.next([False, False], T0 + 1), health.next([False, False], T0 + 2)
        assert a is not None and b is not None and (a.kind, b.kind) == (_Kind.TRIAL, _Kind.TRIAL)
        assert a.epoch == b.epoch, "claims do not bump the epoch"
        health.failed(a, T0 + 3)
        assert health.failures(0) == 2, "the first to return applies and doubles the cooldown"
        health.failed(b, T0 + 4)
        assert health.failures(0) == 2, "the other is stale"

    def test_a_kb_local_error_on_a_due_trial_releases_the_claim(self):
        health = _Health(["a", "b"])
        self._down(health, 0)
        due = health.retry_at(0)
        trial = health.next([False, False], T0 + 1)
        assert trial is not None and trial.kind is _Kind.TRIAL
        assert health.retry_at(0) != due
        health.release(trial)
        assert health.retry_at(0) == due, "the URL stays due"
        # A claim another call made meanwhile is not undone.
        first = health.next([False, False], T0 + 1)
        second = health.next([False, False], T0 + 1 + 2)
        assert first is not None and second is not None
        claimed = health.retry_at(0)
        health.release(first)
        assert health.retry_at(0) == claimed

    def test_with_every_url_cooling_a_call_still_asks_them_all(self):
        health = _Health(["a", "b"])
        for _ in range(2):
            attempt = health.next([False, False], T0)
            assert attempt is not None
            health.failed(attempt, T0)
            attempt = health.next([False, True] if attempt.index == 0 else [True, False], T0)
            assert attempt is not None
            health.failed(attempt, T0)
        tried, asked = [False, False], []
        while (attempt := health.next(tried, T0)) is not None:
            tried[attempt.index] = True
            asked.append((attempt.index, attempt.kind))
        assert asked == [(0, _Kind.LAST_RESORT), (1, _Kind.LAST_RESORT)]


def test_rank_orders_the_errors_that_ask_most_of_a_retry():
    request = httpx.Request("POST", "https://h.example.test/")
    assert _rank(_status(401)) == _rank(_status(403)) == 3
    for exc in (
        _status(500),
        _status(404),
        _status(429),
        _status(302),
        httpx.DecodingError("x"),
        ValueError("Expected 8 dims, got 3"),
        KeyError("data"),
        TypeError("x"),
        IndexError("x"),
        _TokenizeMissing("no tokenizer"),
    ):
        assert _rank(exc) == 2, exc
    for exc in (
        httpx.ReadTimeout("x"),
        httpx.ConnectTimeout("x"),
        httpx.ReadError("x"),
        httpx.WriteError("x"),
        httpx.RemoteProtocolError("x"),
        httpx.PoolTimeout("x"),
    ):
        assert _rank(exc) == 1, exc
    assert _rank(httpx.ConnectError("refused", request=request)) == 0
    # KB-local errors never fail over: a plain ValidationError is local, _TokenizeMissing (its subclass) is not.
    for exc in (
        ValidationError("nothing fits"),
        httpx.LocalProtocolError("x"),
        httpx.UnsupportedProtocol("x"),
        httpx.ProxyError("x"),
        httpx.InvalidURL("x"),
        RuntimeError("x"),
    ):
        assert _rank(exc) is None, exc


# --- the provider over a list (#669) ---

DIM = 4
PRIMARY, BACKUP = "primary.example.test", "backup.example.test"
A, B = [1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]


def _vectors(vector: list[float], n: int = 1) -> httpx.Response:
    return httpx.Response(200, json={"data": [{"index": i, "embedding": vector} for i in range(n)]})


def _refused(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("refused", request=request)


def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


class Now:
    """The test clock the provider reads."""

    def __init__(self) -> None:
        self.value = 1000.0

    def __call__(self) -> float:
        return self.value


@pytest.fixture
def pair(monkeypatch, http_requests):
    """A declared list of two hosts, each answering its own vector; ``pair.primary`` and ``.backup`` are replaceable."""
    for name, value in {
        "KNOWLEDGE_BASE_EMBED_PROVIDER": "openai_compat",
        "KNOWLEDGE_BASE_EMBED_MODEL": "m",
        "KNOWLEDGE_BASE_EMBED_DIM": str(DIM),
        "KNOWLEDGE_BASE_EMBED_URLS": f"https://{PRIMARY},https://{BACKUP}",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("KNOWLEDGE_BASE_EMBED_URL", raising=False)
    http_requests.handlers[PRIMARY] = lambda request: _vectors(A)
    http_requests.handlers[BACKUP] = lambda request: _vectors(B)
    return http_requests


def _provider(**options):
    from knowledge_base.embeddings import OpenAICompatProvider

    provider = OpenAICompatProvider(f"https://{PRIMARY}", None, fallbacks=(f"https://{BACKUP}",), **options)
    provider._clock = Now()  # type: ignore[attr-defined]
    return provider


def _embed(provider, text: str = "x"):
    return provider.embed([text], model="m", expected_dim=DIM)[0]


def _hosts(recorder) -> list[str]:
    return recorder.hosts()


def test_the_first_url_serves_while_it_answers(pair):
    provider = _provider()
    assert [_embed(provider) for _ in range(3)] == [A, A, A]
    assert set(_hosts(pair)) == {PRIMARY}


@pytest.mark.parametrize(
    "first",
    [
        _refused,
        _timeout,
        lambda r: (_ for _ in ()).throw(httpx.RemoteProtocolError("reset", request=r)),
        *[lambda r, c=c: httpx.Response(c) for c in (302, 404, 429, 500, 502, 503, 401, 403)],
        lambda r: httpx.Response(200, text="not json"),
        lambda r: httpx.Response(200, json={}),
        lambda r: httpx.Response(200, json={"data": []}),
        lambda r: httpx.Response(200, json={"data": [{"index": 1, "embedding": A}]}),
        lambda r: httpx.Response(200, json={"data": [{"index": 0, "embedding": A}, {"index": 0, "embedding": A}]}),
        lambda r: _vectors(A, 2),
        lambda r: _vectors([1.0, 0.0, 0.0]),
        lambda r: _vectors(["a", "b", "c", "d"]),  # type: ignore[list-item]
    ],
)
def test_each_failure_moves_to_the_next_url(pair, caplog, first):
    pair.handlers[PRIMARY] = first
    with caplog.at_level(logging.WARNING, logger="knowledge_base.embeddings"):
        assert _embed(_provider()) == B
    assert _hosts(pair) == [PRIMARY, BACKUP]
    (record,) = [r for r in caplog.records if "an embedder URL failed" in r.getMessage()]
    assert f"entry 1 of 2, {PRIMARY}:443" in record.getMessage()
    assert "://" not in record.getMessage() and record.exc_info is None


@pytest.mark.parametrize("code", [400, 413, 422])
def test_an_input_rejection_ends_the_call_at_that_url(pair, code):
    pair.handlers[PRIMARY] = lambda r: httpx.Response(code)
    provider = _provider()
    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError) as error:
            _embed(provider)
        assert error.value.response.status_code == code
    assert set(_hosts(pair)) == {PRIMARY}, "the input is at fault: the backup is never asked, the primary never rests"


def test_a_trial_answered_with_an_input_rejection_leaves_the_url_up(pair):
    answers = iter([httpx.Response(503), *(httpx.Response(400) for _ in range(4))])  # a 400 is asked again as text
    pair.handlers[PRIMARY] = lambda r: next(answers)
    provider = _provider()
    assert _embed(provider) == B
    provider._clock.value += 1  # type: ignore[attr-defined]
    for _ in range(2):  # the trial's 400 is an answer: the URL leads again and is asked first
        with pytest.raises(httpx.HTTPStatusError):
            _embed(provider)
    assert _hosts(pair) == [PRIMARY, BACKUP, *[PRIMARY] * 4]


def test_a_zero_norm_answer_is_an_answer(pair):
    pair.handlers[PRIMARY] = lambda r: _vectors([0.0] * DIM)
    assert _embed(_provider()) is None
    assert set(_hosts(pair)) == {PRIMARY}


def test_a_failed_url_is_retried_after_its_cooldown_and_leads_again(pair, caplog):
    answers = iter([httpx.Response(503)])
    pair.handlers[PRIMARY] = lambda r: next(answers, None) or _vectors(A)
    provider = _provider()
    with caplog.at_level(logging.WARNING, logger="knowledge_base.embeddings"):
        assert [_embed(provider), _embed(provider)] == [B, B]  # at once: the first URL is cooling
        assert _hosts(pair) == [PRIMARY, BACKUP, BACKUP]
        provider._clock.value += 1  # type: ignore[attr-defined]
        assert [_embed(provider), _embed(provider)] == [A, A]
    assert _hosts(pair)[3:] == [PRIMARY, PRIMARY]
    messages = [r.getMessage() for r in caplog.records]
    assert sum("an embedder URL failed" in m for m in messages) == 1
    assert sum("an embedder URL answers again" in m for m in messages) == 1


@pytest.mark.parametrize("failures", [7, 8, 1024, 1025, 10**6])
def test_the_cooldown_saturates_at_sixty_seconds_however_long_the_outage(failures):
    assert _delay(failures) == 60.0


def test_the_backup_keeps_serving_through_an_outage_longer_than_the_float_exponent_range(pair):
    """1,025 failures in a row raised OverflowError (2.0 ** 1024) before the cap applied, and with it every call."""
    primary_up = False
    pair.handlers[PRIMARY] = lambda r: _vectors(A) if primary_up else _refused(r)
    provider = _provider()
    for _ in range(1101):  # past 1,100 calls, one per due trial: each fails the primary and is served by the backup
        assert _embed(provider) == B
        provider._clock.value += 60  # type: ignore[attr-defined]
    health = provider._health  # type: ignore[attr-defined]
    assert health is not None
    assert health.failures(0) > 1024 and health.retry_at(0) is not None

    primary_up = True
    assert _embed(provider) == A, "the trial finds the primary back"
    assert health.failures(0) == 0 and health.retry_at(0) is None
    assert _embed(provider) == A, "and it leads again"


def test_every_url_failing_raises_the_error_that_asks_most_of_a_retry(pair):
    def status(code):
        return lambda r: httpx.Response(code)

    cases = [
        (_refused, _refused, httpx.ConnectError),  # the tie goes to the earliest attempt
        (status(503), _refused, httpx.HTTPStatusError),
        (_refused, status(401), httpx.HTTPStatusError),
        (_timeout, _refused, httpx.ReadTimeout),
        (status(503), status(502), httpx.HTTPStatusError),
    ]
    raised = []
    for first, second, expected in cases:
        pair.handlers[PRIMARY], pair.handlers[BACKUP] = first, second
        with pytest.raises(expected) as error:
            _embed(_provider())
        raised.append(error.value)
    assert raised[0].request.url.host == PRIMARY  # type: ignore[attr-defined]
    assert [e.response.status_code for e in raised if isinstance(e, httpx.HTTPStatusError)] == [503, 401, 503]


def _tokenizer(per_word: int, then=None):
    """A llama-server: /tokenize counts *per_word* tokens a word plus the EOS; embeddings answer *then* or vector A."""

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tokenize":
            import json

            words = len(json.loads(request.content)["content"].split())
            return httpx.Response(200, json={"tokens": [0] * (per_word * words + 1)})
        return then(request) if then else _vectors(A)

    return handle


def test_a_bounded_call_counts_and_embeds_at_one_url(pair):
    """The first URL counts the text and fits it, then answers 503: the backup counts, cuts and embeds it all itself."""
    import json

    from knowledge_base.embeddings import embed_with_cuts

    pair.handlers[PRIMARY] = _tokenizer(1, then=lambda r: httpx.Response(503))
    pair.handlers[BACKUP] = _tokenizer(2, then=lambda r: _vectors(B))
    provider = _provider(max_input_tokens=8)
    vectors, cuts = embed_with_cuts(provider, ["one two three four five"], "m", DIM)
    assert vectors == [B] and list(cuts) == [0], (
        "11 tokens at the backup, 6 at the primary: it was counted at the backup"
    )
    sent = [
        json.loads(r.content)["input"]
        for r, host in zip(pair, pair.hosts(), strict=True)
        if host == BACKUP and r.url.path == "/v1/embeddings"
    ]
    assert len(sent) == 1 and len(sent[0][0].split()) < 5, "and embedded there, cut"


def test_a_split_fails_over_whole(pair):
    pair.handlers[PRIMARY] = lambda r: httpx.Response(503)
    pair.handlers[BACKUP] = _tokenizer(2)
    text = "one two three four five six seven eight nine"
    (pieces,) = _provider(max_input_tokens=8).split([text])
    assert len(pieces) > 1 and "".join(piece for _at, piece in pieces) == text
    counted = {host for r, host in zip(pair, pair.hosts(), strict=True) if r.url.path == "/tokenize"}
    assert counted == {PRIMARY, BACKUP}


def test_a_url_without_tokenize_fails_over(pair):
    pair.handlers[PRIMARY] = lambda r: httpx.Response(404)
    pair.handlers[BACKUP] = _tokenizer(1)
    assert _provider(max_input_tokens=8).split(["one two"]) == [[(0, "one two")]]
    assert PRIMARY in _hosts(pair) and BACKUP in _hosts(pair)


def test_kb_local_errors_never_fail_over(pair, caplog):
    from knowledge_base.exceptions import ValidationError

    # An embedding input nothing fits in: the same at every URL.
    pair.handlers[PRIMARY] = pair.handlers[BACKUP] = _tokenizer(1)
    provider = _provider(max_input_tokens=1)
    with (
        caplog.at_level(logging.WARNING, logger="knowledge_base.embeddings"),
        pytest.raises(ValidationError, match="not even one character"),
    ):
        _embed(provider, "one two")
    assert set(_hosts(pair)) == {PRIMARY}
    assert not [r for r in caplog.records if "embedder URL" in r.getMessage()]


def test_a_text_that_cannot_be_encoded_puts_no_url_down(pair):
    provider = _provider()
    with pytest.raises(UnicodeEncodeError):
        _embed(provider, "a lone surrogate \ud800")
    assert provider._health.retry_at(0) is None  # type: ignore[attr-defined]


def test_a_kb_local_error_on_a_due_trial_leaves_the_url_due(pair):
    from knowledge_base.exceptions import ValidationError

    refuse_once = iter([httpx.Response(503)])

    def primary(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/tokenize" and (answer := next(refuse_once, None)):
            return answer
        return _tokenizer(1)(request)

    pair.handlers[PRIMARY], pair.handlers[BACKUP] = primary, _tokenizer(1)
    provider = _provider(max_input_tokens=1)
    with pytest.raises(ValidationError):  # the primary's count fails over; nothing fits at the backup either
        _embed(provider, "one two")
    due = provider._health.retry_at(0)  # type: ignore[attr-defined]
    provider._clock.value += 1  # type: ignore[attr-defined]
    with pytest.raises(ValidationError):  # the trial at the primary: nothing fits, a KB-local error
        _embed(provider, "one two")
    assert provider._health.retry_at(0) == due, "the claim was given back"  # type: ignore[attr-defined]


def test_an_undeclared_entry_keeps_the_floor(pair, fake_dns):
    from knowledge_base.embeddings import OpenAICompatProvider
    from knowledge_base.exceptions import RequestFloorError

    fake_dns["undeclared.example.test"] = ["100.64.0.10"]
    pair.handlers[PRIMARY] = _refused
    provider = OpenAICompatProvider(f"https://{PRIMARY}", None, fallbacks=("https://undeclared.example.test",))
    with pytest.raises(RequestFloorError):
        _embed(provider)
    assert "undeclared.example.test" not in _hosts(pair)


def test_one_url_behaves_as_before(pair, caplog):
    from knowledge_base.embeddings import OpenAICompatProvider

    pair.handlers[PRIMARY] = lambda r: httpx.Response(503)
    provider = OpenAICompatProvider(f"https://{PRIMARY}")
    assert provider._health is None  # type: ignore[attr-defined]
    assert provider._http.timeout == httpx.Timeout(120)  # type: ignore[attr-defined]
    with caplog.at_level(logging.WARNING, logger="knowledge_base.embeddings"):
        for _ in range(2):
            with pytest.raises(httpx.HTTPStatusError):
                _embed(provider)
    assert _hosts(pair) == [PRIMARY, PRIMARY] and not caplog.records


def test_the_declared_list_reaches_every_embedding_path(pair, tmp_path):
    from knowledge_base.db import get_active_space, open_declared_db
    from knowledge_base.embed_swap import declared_provider_config
    from knowledge_base.embeddings import embed_query
    from knowledge_base.ingest import _embed_with_config

    pair.handlers[PRIMARY] = lambda r: httpx.Response(503)
    conn = open_declared_db(tmp_path / "kb.db")
    space = get_active_space(conn)
    assert space is not None
    cfg = declared_provider_config(conn, space)
    assert cfg.fallbacks == (f"https://{BACKUP}",)
    assert embed_query("q", "", "m", DIM, _provider_cfg=cfg) == B
    vectors, _cuts = _embed_with_config(conn, ["hello"])
    assert vectors == [B]
    from knowledge_base.search import search

    assert search(conn, "attention", mode="vec") == []  # an empty store, but the query embedded through the list
    assert _hosts(pair)[-1] == BACKUP, "the primary is cooling after its failure: the query went straight to the backup"
    conn.close()


# --- the connect bound (#669) ---


def test_a_list_bounds_the_connect_phase_and_one_url_does_not():
    from knowledge_base.embeddings import OpenAICompatProvider

    listed = OpenAICompatProvider("https://a.example.test", None, fallbacks=("https://b.example.test",))
    single = OpenAICompatProvider("https://a.example.test")
    assert listed._http.timeout == httpx.Timeout(120, connect=0.25)  # type: ignore[attr-defined]
    assert single._http.timeout == httpx.Timeout(120)  # type: ignore[attr-defined]


def test_a_silent_url_fails_over_within_the_connect_bound(monkeypatch):
    """A loopback listener that never accepts: TCP connects and the TLS handshake never completes, a deterministic
    black hole. The second URL is a closed port, so a bounded first URL ends in ConnectTimeout (no answer outranks a
    refusal)."""
    import socket
    import threading

    from knowledge_base.embeddings import OpenAICompatProvider

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)  # a proxy would answer instead of the black hole
    silent = socket.create_server(("127.0.0.1", 0))
    closed = socket.create_server(("127.0.0.1", 0))
    closed_port = closed.getsockname()[1]
    closed.close()
    provider = OpenAICompatProvider(
        f"https://127.0.0.1:{silent.getsockname()[1]}",
        None,
        fallbacks=(f"http://127.0.0.1:{closed_port}",),
        allow_loopback=True,
    )
    outcome: list[BaseException] = []

    def call() -> None:
        try:
            _embed(provider)
        except BaseException as exc:  # the test reads whatever the call raised
            outcome.append(exc)

    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    thread.join(2)
    silent.close()
    assert not thread.is_alive(), "the call is still waiting on the silent URL"
    assert isinstance(outcome[0], httpx.ConnectTimeout), outcome


# --- a non-finite vector is an unusable answer (#669, folded) ---


@pytest.mark.parametrize("bad", ["NaN", "Infinity", "-Infinity"])
def test_a_non_finite_vector_is_an_unusable_answer(pair, bad):
    """sqlite-vec would be handed it as a vector: it is the URL's failure, and a single URL raises."""
    from knowledge_base.embeddings import OpenAICompatProvider

    pair.handlers[PRIMARY] = lambda r: httpx.Response(200, text=f'{{"data":[{{"index":0,"embedding":[{bad},0,0,0]}}]}}')
    assert _embed(_provider()) == B and _hosts(pair) == [PRIMARY, BACKUP]
    with pytest.raises(ValueError, match="non-finite"):
        _embed(OpenAICompatProvider(f"https://{PRIMARY}"))


# --- calls queued on a URL that went down move on unsent (#669, folded) ---


def test_calls_queued_on_a_url_that_goes_down_move_on_without_sending(pair):
    """One request in flight per URL: while it hangs, other calls queue on the URL's turn. When it fails, the queued
    calls must not each send to the dead URL in turn (up to k x 120 s): they give it up unsent and ask the next."""
    import threading
    import time

    started, release = threading.Event(), threading.Event()
    sent: list[str] = []

    def primary(request: httpx.Request) -> httpx.Response:
        sent.append(request.url.path)
        started.set()
        release.wait(5)
        return httpx.Response(503)

    pair.handlers[PRIMARY] = primary
    provider = _provider()
    results: dict[str, list[float] | None] = {}

    def call(name: str) -> None:
        results[name] = _embed(provider, name)

    first = threading.Thread(target=call, args=("a",))
    first.start()
    assert started.wait(5)
    others = [threading.Thread(target=call, args=(name,)) for name in ("b", "c")]
    for thread in others:
        thread.start()
    deadline = time.monotonic() + 5
    while len(provider._turns[0]._queue) < 3:  # type: ignore[attr-defined]
        assert time.monotonic() < deadline, "the waiters never queued"
        time.sleep(0.001)
    release.set()
    for thread in (first, *others):
        thread.join(5)
    assert results == {"a": B, "b": B, "c": B}
    assert sent == ["/v1/embeddings"], "the queued calls never sent to the dead URL"


def test_a_due_url_is_given_to_one_call_only_over_threads(pair):
    """The call that claims a due URL's trial holds it; a concurrent call goes to the next URL at once."""
    import threading

    answers = iter([httpx.Response(503)])
    started, release = threading.Event(), threading.Event()

    def primary(request: httpx.Request) -> httpx.Response:
        if (answer := next(answers, None)) is not None:
            return answer
        started.set()
        release.wait(5)
        return _vectors(A)

    pair.handlers[PRIMARY] = primary
    provider = _provider()
    assert _embed(provider) == B  # the first URL fails once: cooling
    provider._clock.value += 1  # type: ignore[attr-defined]  # due: the next call's trial
    trial = threading.Thread(target=lambda: _embed(provider))
    trial.start()
    assert started.wait(5)  # the trial is in flight at the first URL
    assert _embed(provider) == B  # a concurrent call finds it claimed and goes to the backup
    release.set()
    trial.join(5)
    assert _hosts(pair).count(PRIMARY) == 2, "the failure and the one trial; the concurrent call never asked it first"


# --- review findings (#669) ---


def test_an_operation_that_sends_nothing_is_no_answer(pair, caplog):
    """An unchanged re-ingest splits and embeds nothing: it must not claim a due URL's trial and report it answering."""
    provider = _provider(max_input_tokens=8)
    pair.handlers[PRIMARY] = lambda r: httpx.Response(503)
    pair.handlers[BACKUP] = _tokenizer(1, then=lambda r: _vectors(B))
    assert _embed(provider) == B  # the primary fails: cooling
    provider._clock.value += 1  # type: ignore[attr-defined]  # due
    with caplog.at_level(logging.WARNING, logger="knowledge_base.embeddings"):
        assert provider.split([]) == [] and provider.embed([], model="m", expected_dim=DIM) == []
    assert not [r for r in caplog.records if "an embedder URL answers again" in r.getMessage()]
    assert provider._health.retry_at(0) is not None  # type: ignore[attr-defined]  # still down, still due


@pytest.mark.parametrize(
    "body",
    [
        '{"data": null}',
        '{"data": "x"}',
        '{"data": [1]}',
        '{"data": [{"index": "0", "embedding": [1, 0, 0, 0]}]}',
        '{"data": [{"index": 0, "embedding": null}]}',
        '{"data": [{"index": 0, "embedding": [1, 0, 0, 1' + "0" * 400 + "]}]}",
        '{"data": [{"index": 0, "embedding": ["a", 0, 0, 0]}]}',
    ],
)
def test_a_malformed_2xx_body_fails_over(pair, body):
    pair.handlers[PRIMARY] = lambda r: httpx.Response(200, text=body)
    assert _embed(_provider()) == B and _hosts(pair) == [PRIMARY, BACKUP]


def test_a_body_error_never_puts_upstream_text_in_the_log(pair, caplog):
    sentinel = "sentinel-https://leak.example.test/?k=secret"
    pair.handlers[PRIMARY] = lambda r: httpx.Response(
        200, text=f'{{"data": [{{"index": 0, "embedding": "{sentinel}"}}]}}'
    )
    with caplog.at_level(logging.WARNING, logger="knowledge_base.embeddings"):
        assert _embed(_provider()) == B
    assert "secret" not in caplog.text and "leak.example" not in caplog.text


def test_a_missing_key_source_is_kb_local_and_never_fails_over(pair, monkeypatch):
    from knowledge_base.embeddings import OpenAICompatProvider
    from knowledge_base.exceptions import ValidationError

    monkeypatch.delenv("KNOWLEDGE_BASE_EMBED_API_KEY_FILE", raising=False)
    provider = OpenAICompatProvider(
        f"https://{PRIMARY}", "file:KNOWLEDGE_BASE_EMBED_API_KEY_FILE", fallbacks=(f"https://{BACKUP}",)
    )
    with pytest.raises(ValidationError, match="KNOWLEDGE_BASE_EMBED_API_KEY_FILE"):
        _embed(provider)
    assert _hosts(pair) == []


# --- a non-finite vector is refused by every provider, and by the normalization itself (#669, review) ---


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf")])
def test_normalization_refuses_a_non_finite_vector_but_not_as_a_zero_norm(bad):
    from knowledge_base.embeddings import ZeroNormError, _l2_normalize, truncate_embedding

    with pytest.raises(ValueError, match="non-finite") as error:
        _l2_normalize([bad, 0.0, 0.0, 0.0])
    assert not isinstance(error.value, ZeroNormError), (
        "a zero norm is a per-input None; a non-finite vector is an error"
    )
    with pytest.raises(ValueError, match="non-finite"):
        truncate_embedding([1.0, bad, 1.0], 2)
    assert truncate_embedding([1.0, 1.0, bad], 2) is not None  # the prefix kept is finite


@pytest.mark.parametrize("bad", ["NaN", "Infinity"])
def test_ollama_refuses_a_non_finite_vector(http_requests, bad):
    from knowledge_base.embeddings import OllamaProvider

    http_requests.handlers["embedder.example.test"] = lambda r: httpx.Response(
        200, text=f'{{"embeddings": [[{bad}, 0, 0, 0]]}}'
    )
    with pytest.raises(ValueError, match="non-finite"):
        OllamaProvider("http://embedder.example.test:11434").embed(["x"], model="m", expected_dim=4)


def test_onnx_refuses_a_non_finite_vector(monkeypatch):
    import numpy as np

    from knowledge_base.embeddings import ONNXProvider

    class Session:
        def get_inputs(self):
            return [type("Input", (), {"name": "text"})()]

        def run(self, _outputs, _inputs):
            return [np.array([[float("nan"), 0.0, 0.0, 0.0]])]

    provider = ONNXProvider()
    monkeypatch.setattr(provider, "_get_session", lambda model: Session())
    with pytest.raises(ValueError, match="non-finite"):
        provider.embed(["x"], model="m", expected_dim=4)


# --- the failure is recorded before the turn is released (#669, review) ---


def test_the_failure_is_recorded_before_the_turn_is_released(pair, monkeypatch):
    """A call queued on the URL's turn must find the URL down when its turn comes: the failure is recorded inside the
    turn, not after it is released (else the waiter can run first, find the URL up and send to it)."""
    from contextlib import contextmanager

    pair.handlers[PRIMARY] = lambda r: httpx.Response(503)
    provider = _provider()
    turns = provider._turns[0]  # type: ignore[attr-defined]
    original = turns.turn
    seen: list[bool] = []

    @contextmanager
    def watched():
        with original():
            try:
                yield
            finally:  # the body is over, the turn is not yet released
                seen.append(provider._health.is_down(0))  # type: ignore[attr-defined]

    monkeypatch.setattr(turns, "turn", watched)  # the queue is process-wide: undone at teardown
    assert _embed(provider) == B
    assert seen == [True]


# --- the vector in base64 (#899) ---

#: Numbers that float32 rounds, so the two forms agree only when both are read as what the server computed.
SERVED = struct.unpack("<4f", struct.pack("<4f", 0.1, -0.7, 1 / 3, 2e-9))


def _in_base64(request: httpx.Request) -> httpx.Response:
    raw = base64.b64encode(struct.pack("<4f", *SERVED)).decode()
    return httpx.Response(200, json={"data": [{"index": 0, "embedding": raw}]})


def _forms(recorder, host: str = PRIMARY) -> list[str | None]:
    """The ``encoding_format`` of each request that *host* received."""
    return [json.loads(r.content).get("encoding_format") for r in recorder if r.url.host == host]


def _only_numbers(code: int = 400, vector: list[float] = A):
    """A server that refuses ``encoding_format`` with *code*."""
    return lambda r: httpx.Response(code) if "encoding_format" in json.loads(r.content) else _vectors(vector)


def _single():
    from knowledge_base.embeddings import OpenAICompatProvider

    return OpenAICompatProvider(f"https://{PRIMARY}")


def test_the_vector_is_asked_in_base64_and_is_the_same(pair):
    pair.handlers[PRIMARY] = lambda r: _vectors(list(SERVED))
    as_numbers = _embed(_single())
    pair.handlers[PRIMARY] = _in_base64
    assert _embed(_single()) == as_numbers
    assert _forms(pair) == ["base64", "base64"], "a server that ignores the field and answers numbers is served too"


@pytest.mark.parametrize("code", [400, 422])
def test_a_server_that_refuses_the_form_is_asked_for_numbers_from_then_on(pair, code):
    pair.handlers[PRIMARY] = _only_numbers(code)
    provider = _single()
    assert [_embed(provider), _embed(provider)] == [A, A]
    assert _forms(pair) == ["base64", None, None]


def test_an_input_refused_in_both_forms_is_no_refusal_of_the_form(pair):
    pair.handlers[PRIMARY] = lambda r: httpx.Response(400)
    provider = _single()
    for _ in range(2):
        with pytest.raises(httpx.HTTPStatusError):
            _embed(provider)
    assert _forms(pair) == ["base64", None] * 2


def test_each_url_is_asked_in_the_form_it_takes(pair):
    pair.handlers[PRIMARY] = _only_numbers()
    provider = _provider()
    assert _embed(provider) == A
    pair.handlers[PRIMARY] = lambda r: httpx.Response(503)
    assert _embed(provider) == B
    assert _forms(pair) == ["base64", None, None] and _forms(pair, BACKUP) == ["base64"]


@pytest.mark.parametrize("raw", ["no base64!", base64.b64encode(b"12345").decode(), ""])
def test_an_unreadable_base64_vector_fails_over(pair, raw):
    pair.handlers[PRIMARY] = lambda r: httpx.Response(200, json={"data": [{"index": 0, "embedding": raw}]})
    assert _embed(_provider()) == B and _hosts(pair) == [PRIMARY, BACKUP]
