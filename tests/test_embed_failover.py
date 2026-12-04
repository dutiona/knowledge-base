"""An ordered embedder URL list with health-checked failover (#669): the health state machine, the error classes and,
over the repository's fake transport, order, failover, recovery and the one-URL path unchanged."""

from __future__ import annotations

import httpx

from knowledge_base.embeddings import _delay, _Health, _Kind, _rank, _TokenizeMissing
from knowledge_base.exceptions import ValidationError

T0 = 1000.0


def _status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "https://h.example.test/v1/embeddings")
    return httpx.HTTPStatusError("status", request=request, response=httpx.Response(code, request=request))


class TestHealth:
    """Pure: every method takes the instant, so no test sleeps."""

    @staticmethod
    def _down(health: _Health, i: int, now: float = T0) -> None:
        attempt = health.next([False] * 3, now) if i == 0 else None
        assert attempt is not None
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
