"""Embedding provider abstraction.

Pluggable backends by API family (ADR-0018): any OpenAI-compatible server, Ollama, ONNX
Runtime. Embedding always goes to the declared ``KNOWLEDGE_BASE_EMBED_URL``, or the ordered list
``KNOWLEDGE_BASE_EMBED_URLS`` with failover (#569, #669); the
Ollama URL auto-detection below serves only the LLM and vision defaults.
"""

from __future__ import annotations

import base64
import enum
import logging
import math
import os
import struct
import subprocess
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from urllib.parse import urlparse
from typing import TYPE_CHECKING, NamedTuple, Protocol, cast, runtime_checkable

if TYPE_CHECKING:
    from onnxruntime import InferenceSession

import httpx

from .chunking import IMAGE_REF_RE, only_headings, titled_tables
from .exceptions import ValidationError
from .redact import link_extents
from .settings import VARIABLES, declared_embed_hosts
from .utils import (
    DeadlineExceeded,
    _resolve_api_key,
    _sanitize_url,
    bound_by_deadline,
    deadline_left,
    egress_deadline,
    validate_base_url,
)

logger = logging.getLogger(__name__)

#: KB's query instruction, verbatim from ADR-0015 §6; ``default_query_instruction`` gives it to Qwen3-Embedding spaces.
QUERY_INSTRUCTION = "Instruct: Given a search query, retrieve relevant document passages.\nQuery: "


def default_query_instruction(model: str) -> str:
    """A space's instruction when it records none (Michaël, #573): KB's pinned one for Qwen3-Embedding, else none."""
    return QUERY_INSTRUCTION if "qwen3-embedding" in model.lower() else ""


class ZeroNormError(ValueError):
    """Raised when a vector has zero norm and cannot be L2-normalized."""


_OLLAMA_URL: str | None = None


def _get_ollama_url() -> str:
    global _OLLAMA_URL
    if _OLLAMA_URL is not None:
        return _OLLAMA_URL

    # 1. Explicit env override
    env_host = os.environ.get("OLLAMA_HOST")
    if env_host:
        _OLLAMA_URL = env_host if env_host.startswith("http") else f"http://{env_host}"
        return _OLLAMA_URL

    # 2. WSL2: try Windows host via default gateway
    if os.environ.get("WSL_DISTRO_NAME"):
        try:
            result = subprocess.run(
                ["ip", "route", "show", "default"],  # noqa: S607  # trusted argv, no shell
                capture_output=True,
                text=True,
                timeout=5,
            )
            gateway = result.stdout.split()[2]
            url = f"http://{gateway}:11434"
            resp = httpx.get(f"{url}/api/tags", timeout=3)
            if resp.status_code == 200:
                _OLLAMA_URL = url
                return _OLLAMA_URL
        except Exception as err:
            logger.debug("WSL2 Ollama gateway probe failed, falling back to localhost: %s", err)

    # 3. Localhost (baremetal Linux or WSL2 fallback)
    _OLLAMA_URL = "http://localhost:11434"
    return _OLLAMA_URL


def _finite(vector: list[float]) -> bool:
    """Whether every component is a finite number; anything else (a string, an integer past float range) is not."""
    try:
        return all(isinstance(x, int | float) and math.isfinite(x) for x in vector)
    except OverflowError:
        return False


def _l2_normalize(vec: list[float]) -> list[float]:
    """L2-normalize a vector to unit length.

    Raises ZeroNormError if the vector has zero norm (all zeros),
    since zero vectors produce undefined cosine similarity, and a plain ValueError for a NaN or an infinity: that is
    no vector at all, and the norm check alone lets it through (NaN != 0), to be stored as a NaN embedding.
    """
    if not _finite(vec):
        raise ValueError("the embedder answered a non-finite vector")
    norm = math.sqrt(sum(x * x for x in vec))
    if norm == 0:
        raise ZeroNormError("Zero-norm embedding vector — upstream model returned all zeros")
    return [x / norm for x in vec]


def _normalize_or_none(emb: list[float], provider_name: str) -> list[float] | None:
    """L2-normalize an embedding, returning None on zero norm."""
    try:
        return _l2_normalize(emb)
    except ZeroNormError:
        logger.warning(
            "%s returned zero-norm embedding — skipping vector storage",
            provider_name,
        )
        return None


def truncate_embedding(vec: list[float], target_dim: int) -> list[float] | None:
    """Truncate a Matryoshka embedding and L2 re-normalize; None for a zero-norm prefix, as for a zero-norm vector.

    Matryoshka models produce embeddings where prefix subsets retain
    semantic meaning. After truncation, re-normalization is required
    because the truncated prefix is not unit-length.
    """
    return _normalize_or_none(vec[:target_dim], "Matryoshka truncation")


@runtime_checkable
class EmbeddingProvider(Protocol):
    """Interface for embedding backends."""

    def embed(
        self,
        texts: list[str],
        model: str,
        expected_dim: int | None = None,
    ) -> list[list[float] | None]:
        """Embed a batch of texts. Returns L2-normalized vectors, or None for zero-norm."""
        ...


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """A resolved, hashable embedding-provider identity (ADR-0018 §2).

    The frozen tuple ``(family, base_url, api_key, allow_loopback, max_input_tokens, batch_size, fallbacks)`` is the
    provider *cache key*, so two ``openai_compat`` configs with different ``base_url`` never
    collide. ``api_key`` holds the **raw** config
    spec (inline value, ``env:VARNAME`` or the declared ``file:`` source, never a resolved secret); it is
    omitted from ``__repr__`` so no key reaches a log line.
    """

    family: str
    base_url: str | None = None
    api_key: str | None = None
    allow_loopback: bool = False
    max_input_tokens: int | None = None
    batch_size: int = 1
    #: The URLs tried after ``base_url``, in order (#669); part of the cache key, so two lists never share a provider.
    fallbacks: tuple[str, ...] = ()

    def __repr__(self) -> str:
        bu = _sanitize_url(self.base_url) if self.base_url else None
        fallbacks = f", fallbacks={[_sanitize_url(u) for u in self.fallbacks]!r}" if self.fallbacks else ""
        return (
            f"ProviderConfig(family={self.family!r}, base_url={bu!r}{fallbacks}, allow_loopback={self.allow_loopback}, "
            f"max_input_tokens={self.max_input_tokens}, batch_size={self.batch_size})"
        )


class OllamaProvider:
    """Embedding provider using Ollama's /api/embed endpoint.

    Built only from the declared ``base_url`` (#569), never auto-detected. Ollama is
    localhost-trusted by family, so it is not SSRF-validated.
    """

    def __init__(self, base_url: str) -> None:
        self._base_url = base_url.rstrip("/")

    def embed(
        self,
        texts: list[str],
        model: str,
        expected_dim: int | None = None,
    ) -> list[list[float] | None]:
        results = []
        for i in range(0, len(texts), 32):
            batch = texts[i : i + 32]
            with bound_by_deadline(httpx.Client(timeout=120)) as client:
                resp = client.post(f"{self._base_url}/api/embed", json={"model": model, "input": batch})
            resp.raise_for_status()
            data = resp.json()
            embeddings = data["embeddings"]
            for emb in embeddings:
                if expected_dim is not None and len(emb) != expected_dim:
                    raise ValueError(f"Expected {expected_dim} dims, got {len(emb)}")
                results.append(_normalize_or_none(emb, "Ollama"))
        return results


_LIMIT_VAR = VARIABLES["max_input_tokens"]

#: An embedding call's inputs cut to fit ``max_input_tokens``, by position: (tokens counted, tokens kept).
Cuts = dict[int, tuple[int, int]]


def _nothing_fits(limit: int) -> ValidationError:
    return ValidationError(f"{_LIMIT_VAR}: not even one character of an embedding input fits in {limit} tokens")


def _most_tokens(text: str) -> int:
    """The most tokens the server can count in *text*: within the limit, it need not be asked (#707).

    A tokenizer gives at most one token per byte it reads, and it may read more than KB sends: Unicode normalization
    makes a character up to 11 times longer (U+FDFA under NFKC), though never an ASCII one. The last 8 are for what
    the server adds, 3 at most in the seven tokenizers measured: its special tokens and a leading space.
    """
    ascii_bytes = len(text.encode("ascii", "ignore"))
    return ascii_bytes + 11 * (len(text.encode()) - ascii_bytes) + 8


def _fit(text: str, limit: int, count: Callable[[str], int]) -> int:
    """The length of a prefix of *text* that counts at most *limit*: all of it when it fits, 0 when nothing does.

    It gallops from *limit* characters (doubling), then bisects. It only returns a length it counted: a count that
    does not grow with length can shorten a piece, never overfill one. The cut moves back to just after the last line
    end, else the last whitespace, when that keeps at least half of it, so a line shorter than half a piece (an image
    reference on its own line) is never cut (#604).
    """
    best, probe = 0, max(limit, 1)
    while True:
        probe = min(probe, len(text))
        if count(text[:probe]) > limit:
            break
        best = probe
        if probe == len(text):
            return best
        probe *= 2
    lo, hi = best + 1, probe - 1
    while lo <= hi:
        mid = (lo + hi) // 2
        if count(text[:mid]) <= limit:
            best, lo = mid, mid + 1
        else:
            hi = mid - 1
    if not best:
        return 0
    half = range(best - 1, best // 2 - 1, -1)
    line_end = next((i + 1 for i in half if text[i] == "\n"), None)
    space = line_end or next((i + 1 for i in half if text[i].isspace()), best)
    return space if space == best or count(text[:space]) <= limit else best


#: How far past a cut the link scan reads to see whether the cut falls inside a link.
_LINK_LOOKAHEAD = 4096


def _cuts_outside_link(text: str, cut: int) -> list[int]:
    """Where to cut instead when *cut* falls inside a link, best first: before the link or after it.

    A link is not redacted (#592), but a cut fragment of one would be read as text. Cutting before the link is
    preferred while it keeps at least half the piece, so a piece is not a stray ``(``.
    """
    window = text[: cut + _LINK_LOOKAHEAD]
    for start, end in link_extents(window):
        if start < cut < end:
            after = [end] if end < len(window) or len(window) == len(text) else []
            before = [start] if start else []
            return before + after if start >= cut // 2 else after + before
    return []


def _uncut_rows(text: str, limit: int, count: Callable[[str], int]) -> dict[int, tuple[int, str]]:
    """The rows that no cut may enter: where each starts, its end, and what a piece that starts there repeats.

    That is the table's title and header (#841), or its header alone. A table is decided as a whole (#330): what is
    repeated takes at most a quarter of *limit*, holds no image, which only one piece would list, and fits with each
    single row. The first row and the header above it are one.
    """
    rows: dict[int, tuple[int, str]] = {}
    for start, lines, title, above in titled_tables(text):
        header = "".join(lines[:2])
        for repeated in dict.fromkeys((f"{title}\n\n{header}" if title else header, header)):
            if IMAGE_REF_RE.search(repeated) or count(repeated) > limit // 4:
                continue
            # A row whose size proves that it fits is not counted: each count is a request (#839).
            if all(_most_tokens(repeated + row) <= limit or count(repeated + row) <= limit for row in lines[2:]):
                at = start + len(header) + len(lines[2])
                before = repeated.removesuffix(header)
                # Its section's heading opens the same piece.
                opened = before and not above and only_headings(text[:start]) and count(before + text[:at]) <= limit
                rows[0 if opened else start] = (at, before)
                for row in lines[3:]:
                    rows[at] = (at + len(row), repeated)
                    at += len(row)
                break
    return rows


def split_to_limit(text: str, limit: int, count: Callable[[str], int]) -> list[tuple[int, str]]:
    """*text* as pieces that each count at most *limit*, each with the place in *text* where its own part starts.

    A piece that starts at a row of a table repeats the table's title and header before its own part (``_uncut_rows``).
    The own parts, joined, are *text* again.

    The pieces but the last aim at an even share of the content, each with the tokens the server adds to every input
    (``count("")``, its EOS) and the header it repeats, so the last one is not a stray word;
    the last aims at the limit to take what the cuts left over.
    """
    total = count(text)
    if total <= limit:
        return [(0, text)]
    overhead = count("")
    if limit <= overhead:
        raise _nothing_fits(limit)
    rows = _uncut_rows(text, limit, count)
    pieces: list[tuple[int, str]] = []
    at = planned = share = 0
    left = total - overhead
    while at < len(text):
        row_end, header = rows.get(at, (at, ""))
        rest = header + text[at:]
        if header or not pieces:
            # In every piece from here on: the server's own tokens, and the header.
            fixed = count(header) if header else overhead
            if header and left <= 2 * limit:  # the parts do not count exactly as the whole: near the end, count it
                left = count(rest) - fixed
            planned = max(1, math.ceil(left / (limit - fixed)))
            share = math.ceil(left / planned) + fixed
        cut = _fit(rest, share if planned > 1 else limit, count) or _fit(rest, limit, count)
        if not cut:
            raise _nothing_fits(limit)
        # A count is not monotone, so a moved cut is counted again, as _fit does.
        cut = next((c for c in _cuts_outside_link(rest, cut) if count(rest[:c]) <= limit), cut)
        end = max(at + cut - len(header), row_end)
        if any(start < end < stop for start, (stop, _) in rows.items()):
            starts = (start for start in reversed(rows) if at < start < end)
            fits = (start for start in starts if count(header + text[at:start]) <= limit)
            end = next(fits, row_end if row_end > at else end)
        pieces.append((at, header + text[at:end]))
        if rows:  # the share is worked out again: what is left is told from each piece, not by counting it all (#839)
            left -= count(text[at:end]) - overhead
        at, planned = end, planned - 1
    return pieces


class _Turns:
    """One holder at a time, the others served in arrival order (#614).

    ``threading.Lock`` does not define which waiter proceeds on release; the queue makes it arrival order by
    construction, so a waiter is never served after a later one, whatever the scheduler does. A waiter under an
    ``egress_deadline`` leaves the queue when it passes (#675).
    """

    def __init__(self) -> None:
        self._cv = threading.Condition()
        self._queue: deque[object] = deque()

    @contextmanager
    def turn(self) -> Iterator[None]:
        me = object()
        try:
            with self._cv:
                self._queue.append(me)
                if not self._cv.wait_for(lambda: self._queue[0] is me, timeout=deadline_left()):
                    raise DeadlineExceeded
            yield
        finally:  # whatever raised, and wherever: the token leaves the queue, so it cannot block the next waiter
            with self._cv:
                if me in self._queue:
                    self._queue.remove(me)
                self._cv.notify_all()


#: How long a list's client waits to connect (TCP and TLS; httpx's connect timeout does not cover the name lookup)
#: before the call moves on. dutiona is about 104 ms from the home gateways (infra docs/inventory.md), so a fresh
#: connection costs one RTT or more: 250 ms is 2.4 RTT, far enough from a healthy connect not to flap. Without it a
#: black-holed URL holds a call for the whole 120 s. memory-engine#1182 (its Decision 2) derives the same figure.
_CONNECT_TIMEOUT = 0.25


#: httpx's own limits, a silent connection's 5 s included.
_PLAIN_LIMITS = httpx.Limits(max_connections=100, max_keepalive_connections=20)

#: How often :meth:`OpenAICompatProvider.keep_warm` asks each URL. The proxy in front of KB's own embedder keeps a
#: connection silent for 300 s and more (measured 2027-01-01, #899). llama-server itself closes one after 5 s, so one
#: reached directly gets a new connection, as without this.
WARM_INTERVAL = 60.0

#: How long a warm-up request may take in all, its connection included.
_WARM_LIMIT = 5.0


class _GaveUp(Exception):  # a signal inside a call, not an error: nothing was sent
    """A call queued on a URL's turn found the URL marked down when its turn came, and gave it up unsent."""


class _TokenizeMissing(ValidationError):
    """A server without llama-server's ``/tokenize``: with an ordered URL list, that URL's failure, not KB's (#669)."""


def _delay(failures: int) -> float:
    """The cooldown after *failures* in a row: 1 s doubling to 60 s, the embedding queues' own schedule.

    Saturates before exponentiating: ``2.0 ** 1024`` raises OverflowError, and the cap must hold for any outage length.
    """
    return 60.0 if failures >= 7 else 2.0 ** (failures - 1)


class _Kind(enum.Enum):
    NORMAL = "the URL was up"
    TRIAL = "the URL was due: this call claimed its retry"
    LAST_RESORT = "the URL was cooling: asked only because every other one failed"


class _Attempt(NamedTuple):
    index: int
    kind: _Kind
    #: The URL's epoch when the attempt began: a failure applies only while it is unchanged.
    epoch: int
    #: A trial's claim: the ``retry_at`` it set and the one it replaced, for ``release``.
    claimed: float | None = None
    previous: float | None = None


class _Health:
    """The per-URL health of an ordered embedder list (#669; the rule is memory-engine#1182's).

    A failed URL is ordered after the ones that are up or due, never skipped, so a call fails only after asking every
    URL once. A due URL is retried passively: the call that reaches it claims the trial, which pushes ``retry_at``
    out by the current step so concurrent callers find it cooling. An answer clears the state. ``epoch`` counts
    recorded failures and answers (not claims): a failure applies only if the URL's epoch is what its attempt saw, so
    a late failure from an older attempt never resets a later cooldown, and overlapping trials cannot make every
    failure stale. Every method takes the instant, so the unit tests need no sleeps; one lock covers bookkeeping only.
    """

    def __init__(self, labels: Sequence[str]) -> None:
        self._labels = tuple(labels)
        n = len(self._labels)
        self._failures = [0] * n
        self._retry_at: list[float | None] = [None] * n
        self._epoch = [0] * n
        self._lock = threading.Lock()

    def label(self, i: int) -> str:
        return self._labels[i]

    def failures(self, i: int) -> int:
        return self._failures[i]

    def retry_at(self, i: int) -> float | None:
        return self._retry_at[i]

    def is_down(self, i: int) -> bool:
        with self._lock:
            return self._retry_at[i] is not None

    def order(self, now: float) -> list[int]:
        """The URLs that are up or due, in list order, then the cooling ones, in list order."""
        with self._lock:
            return self._order(now)

    def _order(self, now: float) -> list[int]:
        ready = [i for i, at in enumerate(self._retry_at) if at is None or at <= now]
        return ready + [i for i in range(len(self._labels)) if i not in ready]

    def next(self, tried: Sequence[bool], now: float) -> _Attempt | None:
        """The next URL a call that has tried *tried* should ask, claimed under the same lock."""
        with self._lock:
            i = next((i for i in self._order(now) if not tried[i]), None)
            if i is None:
                return None
            at = self._retry_at[i]
            if at is None:
                return _Attempt(i, _Kind.NORMAL, self._epoch[i])
            if at > now:
                return _Attempt(i, _Kind.LAST_RESORT, self._epoch[i])
            claimed = now + _delay(self._failures[i])
            self._retry_at[i] = claimed
            return _Attempt(i, _Kind.TRIAL, self._epoch[i], claimed, at)

    def answered(self, i: int) -> bool:
        """URL *i* answered: its state clears. True when it was down."""
        with self._lock:
            was_down = self._retry_at[i] is not None
            self._failures[i], self._retry_at[i] = 0, None
            self._epoch[i] += 1
            return was_down

    def failed(self, attempt: _Attempt, now: float) -> bool:
        """An attempt failed. True when this took the URL from up to down (the one transition that is logged)."""
        i = attempt.index
        with self._lock:
            if attempt.kind is _Kind.LAST_RESORT or self._epoch[i] != attempt.epoch:
                return False
            was_up = self._retry_at[i] is None
            self._failures[i] = 1 if attempt.kind is _Kind.NORMAL else self._failures[i] + 1
            self._retry_at[i] = now + _delay(self._failures[i])
            self._epoch[i] += 1
            return was_up

    def release(self, attempt: _Attempt) -> None:
        """A KB-local error ended a trial: give the claim back, unless another call has claimed the URL since."""
        i = attempt.index
        with self._lock:
            if attempt.kind is _Kind.TRIAL and self._retry_at[i] == attempt.claimed:
                self._retry_at[i] = attempt.previous


def _is_input_rejection(exc: Exception) -> bool:
    """400, 413 or 422: the server will not embed this input as sent, whichever URL it asks."""
    return isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (400, 413, 422)


def _label(url: str) -> str:
    """``host:port`` of *url*, the name a log line gives a URL (never the URL: it may hold a path or a key)."""
    parsed = urlparse(url)
    host = parsed.hostname or "unknown"
    host = f"[{host}]" if ":" in host else host
    return f"{host}:{parsed.port or {'http': 80, 'https': 443}.get(parsed.scheme, 0)}"


def _failure_text(exc: Exception) -> str:
    """What a log line says of a failure: its status or class, never ``str(exc)`` (a body error may quote upstream)."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTPStatusError (HTTP {exc.response.status_code})"
    return type(exc).__name__


def _rank(exc: Exception) -> int | None:
    """How much a failure asks of a retry, for the error a list returns when every URL fails; None: KB-local.

    3: a rejected key (needs an operator). 2: an answer with no usable vector. 1: no answer (the input may have
    arrived), a spent share of a search's deadline included. 0: no connection. A KB-local error (the floor, a missing
    key source, an input nothing fits or UTF-8 cannot encode) is the same at every URL: it never fails over.
    ``_TokenizeMissing`` is a ``ValidationError`` that does fail over, so it is tested first; ``ConnectError`` is
    tested before the wider ``TransportError``.
    """
    if isinstance(exc, _TokenizeMissing):
        return 2
    if isinstance(
        exc,
        ValidationError
        | UnicodeEncodeError
        | httpx.LocalProtocolError
        | httpx.UnsupportedProtocol
        | httpx.ProxyError
        | httpx.InvalidURL,
    ):
        return None
    if isinstance(exc, httpx.HTTPStatusError):
        return 3 if exc.response.status_code in (401, 403) else 2
    if isinstance(exc, httpx.ConnectError):
        return 0
    # Timeouts (a connect timeout too), resets, broken bodies.
    if isinstance(exc, httpx.TransportError | DeadlineExceeded):
        return 1
    if isinstance(exc, httpx.DecodingError | ValueError | KeyError | TypeError | IndexError):
        return 2
    return None


def _numbers(embedding: object) -> list[float]:
    """An answer's vector as numbers: the list it is, or the little-endian float32 that its base64 holds (#899)."""
    if isinstance(embedding, list):
        return embedding
    if not isinstance(embedding, str):
        raise ValueError("the embedder's answer is not a list of indexed embeddings")
    raw = base64.b64decode(embedding, validate=True)
    if not raw or len(raw) % 4:
        raise ValueError("the embedder's base64 vector is not a whole number of float32")
    return list(struct.unpack(f"<{len(raw) // 4}f", raw))


#: One turn queue per endpoint: every provider of an embedder shares it, whatever else its configuration says.
_TURNS: dict[str, _Turns] = {}


class OpenAICompatProvider:
    """Embedding provider for ANY OpenAI-compatible ``/v1/embeddings`` endpoint.

    One class reaches OpenAI, vLLM, LM Studio, OpenRouter, Ollama-Cloud, HuggingFace
    TEI — selected purely by ``base_url`` (ADR-0018 §2), no per-vendor code. Uses
    ``httpx`` directly to avoid a hard dependency on the openai package.

    ``base_url`` is normalized FIRST (``rstrip('/').removesuffix('/v1')``) and that
    same normalized value is what ``validate_base_url`` checks and what the request
    targets — closing the suffix-strip smuggle gap (ADR-0018 §4/§5). ``api_key`` is
    the raw spec (inline, ``env:VARNAME`` or the declared ``file:`` source), resolved at call time, never logged.

    **Failover (#669).** With ``fallbacks`` the URLs are ordered: each embedding operation or split runs whole on one
    URL and restarts on the next when it fails (``_failover``); the rule, its schedule and the error returned when
    every URL fails are in the ingesting guide's "Several embedder URLs". One URL has no state, no logs and today's
    client.
    """

    def __init__(
        self,
        base_url: str | None,
        api_key: str | None = None,
        *,
        fallbacks: tuple[str, ...] = (),
        allow_loopback: bool = False,
        max_input_tokens: int | None = None,
        batch_size: int = 1,
    ) -> None:
        if not base_url:
            raise ValidationError(
                "an openai_compat embedding provider needs a base URL (KNOWLEDGE_BASE_EMBED_URL); "
                "KB never defaults to https://api.openai.com"
            )
        self._base_url = base_url.rstrip("/").removesuffix("/v1")
        self._urls = tuple(u.rstrip("/").removesuffix("/v1") for u in (base_url, *fallbacks))
        # Only a list has state: one URL is today's plain call, with no logs (#669).
        self._health = _Health([_label(u) for u in self._urls]) if fallbacks else None
        # A search gives a URL up after its share of the deadline, however healthy an ingest finds that URL. Sharing the
        # record would make a running ingest drop its vectors and start again on the next URL (#675).
        self._search_health = _Health([f"{_label(u)}, searches" for u in self._urls]) if fallbacks else None
        self._clock = time.monotonic
        self._api_key = api_key  # raw spec; never logged
        self._allow_loopback = allow_loopback
        self._max_input_tokens = max_input_tokens
        self._batch_size = batch_size
        #: The URLs that refused ``encoding_format``: asked for plain numbers from then on.
        self._as_numbers: set[int] = set()
        # FastMCP runs every sync tool in a thread pool, so concurrent tool calls would each put a request in flight.
        self._turns = tuple(_TURNS.setdefault(url, _Turns()) for url in self._urls)
        # Kept alive for the per-input counts and the embedding requests: one input per request (#614) would
        # otherwise pay a new connection, and its TLS handshake, per input.
        # A list gives up connecting after _CONNECT_TIMEOUT, so a black-holed URL fails over (#669); reads stay 120 s.
        self._timeout = httpx.Timeout(120, connect=_CONNECT_TIMEOUT) if fallbacks else httpx.Timeout(120)
        self._http = self._client()

    def _client(self, limits: httpx.Limits = _PLAIN_LIMITS) -> httpx.Client:
        return bound_by_deadline(httpx.Client(timeout=self._timeout, follow_redirects=False, limits=limits))

    def keep_warm(self, interval: float = WARM_INTERVAL) -> threading.Event:
        """Keep a connection open to every URL, so that a search rarely pays for a new one (#899).

        Call it before the provider serves: its client is replaced by one that keeps a silent connection for two and a
        half intervals, where httpx drops it after 5 s. One thread a URL then sends ``HEAD /health`` at once and every
        *interval*, outside the turns and without the key. What comes of it changes no URL's health: only a real call
        judges a URL. Returns the event that ends the threads, each at its next wait.
        """
        self._http.close()
        self._http = self._client(httpx.Limits(max_connections=100, keepalive_expiry=2.5 * interval))
        stop = threading.Event()
        for url in self._urls:
            threading.Thread(
                target=self._warm, args=(url, interval, stop), name=f"embedder-warm {_label(url)}", daemon=True
            ).start()
        return stop

    def _warm(self, url: str, interval: float, stop: threading.Event) -> None:
        while not stop.is_set():
            with suppress(httpx.HTTPError, DeadlineExceeded, ValidationError, OSError), egress_deadline(_WARM_LIMIT):
                validate_base_url(url, allow_loopback=self._allow_loopback, exempt_hosts=declared_embed_hosts())
                self._http.head(f"{url}/health", timeout=_WARM_LIMIT)
            stop.wait(interval)

    def _post(self, url: str, headers: dict[str, str], body: dict) -> httpx.Response:
        """POST *body*; with one URL, once more when the connection breaks before its answer is whole (#899).

        A kept connection may have died since its last use, and nothing is stored by a request sent twice. A timeout is
        not repeated, and with several URLs the next one is asked instead.
        """
        try:
            return self._http.post(url, headers=headers, json=body)
        except (httpx.ReadError, httpx.WriteError, httpx.RemoteProtocolError):
            if self._health is not None:
                raise
            return self._http.post(url, headers=headers, json=body)

    def __repr__(self) -> str:
        return f"OpenAICompatProvider(base_url={_sanitize_url(self._base_url)!r})"

    def _failover[T](self, op: Callable[[int, Callable[[], bool] | None, Callable[[Exception], None]], T]) -> T:
        """Run *op* whole on the URLs in health order until one answers (the rule is memory-engine#1182's).

        An answer ends the call: a result, or an input the server rejects (400, 413, 422: the input is at fault, every
        URL fronts the same model). A failure moves the call to the next URL at once; when every URL failed, the one
        that asks the most of a retry is raised, unchanged. A KB-local error (``_rank`` None) is the same at every URL:
        it ends the call and a trial's claim is given back. One embeddings request is in flight per URL, so calls queue
        on a URL's turn: a call that began while the URL was up and finds it marked down when its turn comes gives it up
        unsent (once per URL per call, no state change) and asks the next URL, instead of each sending to a dead URL in
        turn.
        For that, a failure is recorded by *op* itself (its ``record``) while it still holds the turn: recorded after
        the turn is released, the next call in the queue could run first and still find the URL up. Only the embeddings
        requests take the turn: the ``/tokenize`` counts of ``max_input_tokens`` do not, so a hung URL still costs a
        queued call that must count its count there, once per call.

        Under an ``egress_deadline``, a search's, each URL gets an equal share of the time left, in the queue and on
        the wire alike, and a spent share is that URL's failure, in the searches' own health (#675).
        """
        left = deadline_left()
        health = self._health if left is None else self._search_health
        if health is None:
            return op(0, None, lambda _: None)
        tried = [False] * len(self._urls)
        gave_up: set[int] = set()
        worst: tuple[int, Exception] | None = None
        while True:
            try:
                left = deadline_left()
            except DeadlineExceeded:
                if worst is None:
                    raise
                break
            attempt: _Attempt | None = health.next(tried, self._clock())  # after that check: it claims a trial
            if attempt is None:
                break
            share = nullcontext() if left is None else egress_deadline(left / tried.count(False))
            i = attempt.index
            tried[i] = True
            may_give_up = attempt.kind is _Kind.NORMAL and i not in gave_up
            recorded: list[Exception] = []

            def record(exc: Exception, attempt: _Attempt = attempt, recorded: list[Exception] = recorded) -> None:
                if not _is_input_rejection(exc) and _rank(exc) is not None and not recorded:
                    recorded.append(exc)
                    self._record_failure(health, attempt, exc)

            try:
                with share:
                    result = op(i, (lambda i=i: health.is_down(i)) if may_give_up else None, record)
            except _GaveUp:
                gave_up.add(i)
                tried[i] = False  # ordered after the URLs that are up, it is asked again at the end
                continue
            except Exception as exc:
                if _is_input_rejection(exc):
                    self._answered(health, i)
                    raise
                rank = _rank(exc)
                if rank is None:
                    health.release(attempt)
                    raise
                record(exc)  # a no-op when *op* recorded it inside its turn
                if worst is None or rank > worst[0]:
                    worst = (rank, exc)
                continue
            self._answered(health, i)
            return result
        if worst is None:  # no URL at all: unreachable, the constructor takes one
            raise ValidationError("the embedder URL list is empty")
        raise worst[1]

    def _record_failure(self, health: _Health, attempt: _Attempt, exc: Exception) -> None:
        if health.failed(attempt, self._clock()):
            logger.warning(
                "an embedder URL failed; it is tried after the others until it answers again (entry %d of %d, %s): %s",
                attempt.index + 1,
                len(self._urls),
                health.label(attempt.index),
                _failure_text(exc),
            )

    def _answered(self, health: _Health, i: int) -> None:
        if health.answered(i):
            logger.warning(
                "an embedder URL answers again (entry %d of %d, %s)", i + 1, len(self._urls), health.label(i)
            )

    def _headers(self, i: int = 0) -> dict[str, str]:
        # The floor on every call; the declared endpoints alone are exempt (#569, #669), so a
        # tailnet embedder works while any other private host is still refused.
        validate_base_url(self._urls[i], allow_loopback=self._allow_loopback, exempt_hosts=declared_embed_hosts())
        api_key = _resolve_api_key(self._api_key)
        return {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def token_counter(self, i: int = 0) -> Callable[[str], int]:
        """Count a text's tokens as llama-server's embeddings call does: its ``/tokenize`` with ``add_special``.

        Both tokenize a string input with the same call (special tokens added and parsed), so the count
        includes the EOS the server appends (llama.cpp b12048, measured 2026-11-17 against the served model, #604).
        """
        headers = self._headers(i)
        body = {"add_special": True, "parse_special": True}

        def count(text: str) -> int:
            resp = self._post(f"{self._urls[i]}/tokenize", headers, {**body, "content": text})
            if resp.status_code not in (400, 404, 405, 422):  # what a server without llama-server's /tokenize answers
                resp.raise_for_status()
                try:
                    data = resp.json()
                except ValueError:  # an HTML fallback page, say
                    data = None
                tokens = data.get("tokens") if isinstance(data, dict) else None
                if isinstance(tokens, list):
                    return len(tokens)
            raise _TokenizeMissing(f"{_LIMIT_VAR} needs an embedder that counts tokens at /tokenize (llama-server)")

        return count

    def _bounded(self, i: int, texts: list[str]) -> tuple[list[str], Cuts]:
        limit = self._max_input_tokens
        if limit is None:
            return texts, {}
        count = self.token_counter(i)
        bounded, cuts = [], {}
        for pos, text in enumerate(texts):
            if _most_tokens(text) > limit and (tokens := count(text)) > limit:
                cut = _fit(text, limit, count)
                if not cut:
                    raise _nothing_fits(limit)
                text = text[:cut]
                cuts[pos] = (tokens, count(text))
                logger.info(
                    "an embedding input of %d tokens is truncated to %d tokens to fit %s=%d",
                    tokens,
                    cuts[pos][1],
                    _LIMIT_VAR,
                    limit,
                )
            bounded.append(text)
        return bounded, cuts

    def embed(
        self,
        texts: list[str],
        model: str,
        expected_dim: int | None = None,
    ) -> list[list[float] | None]:
        return self._embed_with_cuts(texts, model, expected_dim)[0]

    def _embed_with_cuts(
        self, texts: list[str], model: str, expected_dim: int | None
    ) -> tuple[list[list[float] | None], Cuts]:
        if not texts:  # nothing is sent, so nothing answered: no state may change
            return [], {}
        return self._failover(lambda i, give_up, record: self._embed_at(i, texts, model, expected_dim, give_up, record))

    def _embed_at(
        self,
        i: int,
        texts: list[str],
        model: str,
        expected_dim: int | None,
        give_up: Callable[[], bool] | None = None,
        record: Callable[[Exception], None] = lambda _: None,
    ) -> tuple[list[list[float] | None], Cuts]:
        """One whole embedding call against URL *i*: its counts, its cuts, every batch."""
        texts, cuts = self._bounded(i, texts)
        results = []
        for start in range(0, len(texts), self._batch_size):
            batch = texts[start : start + self._batch_size]
            headers = self._headers(i)  # the floor's check before every request, as it was when a call was one request
            with self._turns[i].turn():
                if give_up is not None and give_up():
                    raise _GaveUp
                try:
                    raw_embeddings = self._call_api(i, headers, batch, model, expected_dim)
                    for emb in raw_embeddings:
                        if expected_dim is not None and len(emb) != expected_dim:
                            raise ValueError(f"Expected {expected_dim} dims, got {len(emb)}")
                        results.append(_normalize_or_none(emb, "OpenAI-compat"))
                except Exception as exc:
                    record(exc)  # still holding the turn: the next call in the queue must see the URL down
                    raise
        return results, cuts

    def split(self, texts: list[str]) -> list[list[tuple[int, str]]]:
        """Each text as ``split_to_limit`` cuts it to ``max_input_tokens``, counted at the server (#604)."""
        limit = self._max_input_tokens
        if limit is None or not texts:  # nothing to count: nothing is sent, so nothing answered
            return [[(0, text)] for text in texts]
        return self._failover(lambda i, *_: [split_to_limit(text, limit, self.token_counter(i)) for text in texts])

    def _call_api(
        self,
        i: int,
        headers: dict[str, str],
        texts: list[str],
        model: str,
        dimensions: int | None,
    ) -> list[list[float]]:
        body: dict = {"model": model, "input": texts}
        if dimensions is not None:
            body["dimensions"] = dimensions
        url = f"{self._urls[i]}/v1/embeddings"
        # In base64 a vector is a quarter of its size as text, which spares a far embedder's answer a round trip (#899).
        asked = {} if i in self._as_numbers else {"encoding_format": "base64"}
        resp = self._post(url, headers, body | asked)
        if asked and resp.status_code in (400, 422):  # the form refused, or the input: the same without the form tells
            resp = self._post(url, headers, body)
            if resp.is_success:
                self._as_numbers.add(i)
        resp.raise_for_status()
        data = resp.json()["data"]
        # An answer is usable only with exactly one result per input, indexed 0..n-1, each a list of numbers: a short,
        # duplicated or extra list, or a body of another shape, fails inside the call (and so fails over) instead of
        # later, where the vectors are zipped to the inputs.
        if not isinstance(data, list) or not all(
            isinstance(item, dict) and type(item.get("index")) is int and "embedding" in item for item in data
        ):
            raise ValueError("the embedder's answer is not a list of indexed embeddings")
        data.sort(key=lambda x: x["index"])
        if [item["index"] for item in data] != list(range(len(texts))):
            raise ValueError(f"Expected {len(texts)} results indexed 0..{len(texts) - 1}, got {len(data)}")
        return [_numbers(item["embedding"]) for item in data]


class ONNXProvider:
    """Embedding provider using ONNX Runtime for local inference.

    Expects the model path in ONNX_EMBED_MODEL_PATH env var.
    The ONNX model must accept raw string inputs as its first input node
    (i.e., models exported with an embedded tokenizer, such as those
    produced by ``optimum-cli export onnx`` with SentenceTransformers).
    Standard HuggingFace ONNX exports that expect pre-tokenized
    ``input_ids``/``attention_mask`` tensors are NOT supported.
    """

    def __init__(self) -> None:
        self._sessions: dict[tuple[str, str], InferenceSession] = {}

    def embed(
        self,
        texts: list[str],
        model: str,
        expected_dim: int | None = None,
    ) -> list[list[float] | None]:
        import numpy as np

        session = self._get_session(model)
        results = []
        for i in range(0, len(texts), 32):
            batch = texts[i : i + 32]
            inputs = {session.get_inputs()[0].name: np.array(batch)}
            outputs = session.run(None, inputs)  # type: ignore[arg-type]
            embeddings: list[list[float]] = outputs[0].tolist()  # type: ignore[union-attr]
            for emb in embeddings:
                if expected_dim is not None and len(emb) != expected_dim:
                    raise ValueError(f"Expected {expected_dim} dims, got {len(emb)}")
                results.append(_normalize_or_none(emb, "ONNX"))
        return results

    def _get_session(self, model: str) -> InferenceSession:
        model_path = os.environ.get("ONNX_EMBED_MODEL_PATH", "")
        cache_key = (model, model_path)
        if cache_key not in self._sessions:
            try:
                import onnxruntime as ort
            except ImportError:
                raise ImportError(
                    "onnxruntime is required for ONNX embeddings. Install with: uv sync --group onnx"
                ) from None
            if not model_path:
                raise RuntimeError(
                    "ONNX_EMBED_MODEL_PATH environment variable required "
                    "for ONNX embeddings. Point it to the .onnx model file."
                )
            self._sessions[cache_key] = ort.InferenceSession(model_path)
        return self._sessions[cache_key]


#: One provider per frozen ``ProviderConfig``: two ``openai_compat`` base URLs never share one (ADR-0018 §2).
_provider_cache: dict[ProviderConfig, EmbeddingProvider] = {}
#: Concurrent first calls build one provider, not one each.
_provider_lock = threading.Lock()


def _build_provider(cfg: ProviderConfig) -> EmbeddingProvider:
    """Construct a provider from a resolved :class:`ProviderConfig`."""
    family = cfg.family.lower()
    if family == "onnx":
        return ONNXProvider()
    if family not in ("ollama", "openai_compat", "openai", "llama.cpp"):
        raise ValueError(
            f"'{cfg.family}' is not an embedding provider "
            "(anthropic_compat is chat-only; valid: openai_compat, llama.cpp, ollama, onnx)."
        )
    if not cfg.base_url:
        raise ValidationError(
            f"the {family} embedding provider needs a base URL (KNOWLEDGE_BASE_EMBED_URL); "
            "KB has no default embedding endpoint"
        )
    if family == "ollama":
        return OllamaProvider(cfg.base_url)
    return OpenAICompatProvider(
        cfg.base_url,
        cfg.api_key,
        fallbacks=cfg.fallbacks,
        allow_loopback=cfg.allow_loopback,
        max_input_tokens=cfg.max_input_tokens,
        batch_size=cfg.batch_size,
    )


def get_provider(*, cfg: ProviderConfig) -> EmbeddingProvider:
    """The provider for *cfg*'s resolved identity, built once and cached by it."""
    with _provider_lock:
        cached = _provider_cache.get(cfg)
        if cached is None:
            cached = _provider_cache[cfg] = _build_provider(cfg)
        return cached


def embed_with_cuts(
    provider: EmbeddingProvider, texts: list[str], model: str, expected_dim: int | None = None
) -> tuple[list[list[float] | None], Cuts]:
    """*provider*'s vectors for *texts*, and the inputs it cut to fit (#620); only a counting provider cuts any."""
    if isinstance(provider, OpenAICompatProvider):
        return provider._embed_with_cuts(texts, model, expected_dim)
    return provider.embed(texts, model=model, expected_dim=expected_dim), {}


def keep_warm(cfg: ProviderConfig) -> threading.Event | None:
    """Keep *cfg*'s embedder connections open (#899); None for a family that holds none."""
    provider = get_provider(cfg=cfg)
    return provider.keep_warm() if isinstance(provider, OpenAICompatProvider) else None


def split_inputs(texts: list[str], cfg: ProviderConfig) -> list[list[tuple[int, str]]]:
    """Each text as ``split_to_limit`` cuts it to *cfg*'s ``max_input_tokens``; one piece when it has none (#604)."""
    if cfg.max_input_tokens is None:
        return [[(0, text)] for text in texts]
    # Settings declare a limit only for an endpoint that counts, which _build_provider makes an OpenAICompatProvider.
    return cast("OpenAICompatProvider", get_provider(cfg=cfg)).split(texts)


def embed_query(
    text: str,
    instruction: str,
    model: str,
    expected_dim: int | None = None,
    *,
    _provider_cfg: ProviderConfig,
) -> list[float] | None:
    """Embed a search query as its space's *instruction* followed by *text*; None for zero-norm.

    The only place a query input is built (ADR-0015 §6): stored texts go through ``embed_swap.space_embedder``,
    which never adds one.
    """
    provider = get_provider(cfg=_provider_cfg)
    return provider.embed([instruction + text], model=model, expected_dim=expected_dim)[0]
