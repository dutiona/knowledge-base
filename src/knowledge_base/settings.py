"""The operator's embedding declaration, egress switches, host addresses and fetch limits, read from the environment.

#569 declared the embedder and the switches, #572 the host addresses, #588 the fetch limits.

The environment is authoritative for the embedding configuration: KB starts only with an
explicit declaration, and the database records it (``db.bind_embed_config``). Every reader
looks at ``os.environ`` at call time. This module imports nothing from the package but its
exceptions, so any module may depend on it.
"""

from __future__ import annotations

import contextlib
import functools
import ipaddress
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from .exceptions import EmbeddingModelMismatchError, ValidationError

__all__ = [
    "API_KEY_FILE_VAR",
    "API_KEY_VAR",
    "BROWSER_VAR",
    "CORPUS_ROOT_VAR",
    "EMBED_PROVIDERS",
    "FETCH_DEADLINE_VAR",
    "FETCH_MAX_BYTES_VAR",
    "FETCH_MAX_REDIRECTS_VAR",
    "HOST_ADDRESSES_VAR",
    "IDENTITY_FIELDS",
    "INGEST_HOLD_VAR",
    "LLM_API_KEY_VAR",
    "LLM_VAR",
    "SEARCH_DEADLINE_VAR",
    "URLS_VAR",
    "VARIABLES",
    "VISION_VAR",
    "EmbedSettings",
    "FetchLimits",
    "check_environment",
    "corpus_root",
    "declared_embed_hosts",
    "declared_identity",
    "embed_key_from_file",
    "fetch_limits",
    "host_networks",
    "identity_mismatch",
    "ingest_hold",
    "load_embed_settings",
    "normalize_embed_url",
    "require_identity",
    "require_key",
    "routes_by_model",
    "search_deadline",
    "serving_identity",
    "switch_on",
]

#: Embedding field -> the variable that declares it. ``element_type`` has none: KB declares float32 (ADR-0015 §1
#: reserves int8, ADR-0017 §7 allows it only after whitening).
VARIABLES = {
    "provider": "KNOWLEDGE_BASE_EMBED_PROVIDER",
    "model": "KNOWLEDGE_BASE_EMBED_MODEL",
    "dim": "KNOWLEDGE_BASE_EMBED_DIM",
    "base_url": "KNOWLEDGE_BASE_EMBED_URL",
    "matryoshka_base_dim": "KNOWLEDGE_BASE_EMBED_MATRYOSHKA_BASE_DIM",
    "artifact_sha256": "KNOWLEDGE_BASE_EMBED_ARTIFACT_SHA256",
    "pooling": "KNOWLEDGE_BASE_EMBED_POOLING",
    "normalization": "KNOWLEDGE_BASE_EMBED_NORMALIZATION",
    "max_input_tokens": "KNOWLEDGE_BASE_EMBED_MAX_INPUT_TOKENS",
    "batch_size": "KNOWLEDGE_BASE_EMBED_BATCH_SIZE",
}
#: ADR-0015 §1's identity tuple, names and order normative; the last four are the served artifact.
IDENTITY_FIELDS = (
    "model",
    "provider",
    "dim",
    "matryoshka_base_dim",
    "element_type",
    "artifact_sha256",
    "pooling",
    "normalization",
    "max_input_tokens",
)
_SERVED_FIELDS = IDENTITY_FIELDS[5:]
#: The ordered list of embedder URLs (#669), beside ``KNOWLEDGE_BASE_EMBED_URL``: comma-separated, never both.
URLS_VAR = "KNOWLEDGE_BASE_EMBED_URLS"
API_KEY_VAR = "KNOWLEDGE_BASE_EMBED_API_KEY"
API_KEY_FILE_VAR = "KNOWLEDGE_BASE_EMBED_API_KEY_FILE"
LLM_API_KEY_VAR = "KNOWLEDGE_BASE_LLM_API_KEY"
VISION_VAR = "KNOWLEDGE_BASE_VISION"
BROWSER_VAR = "KNOWLEDGE_BASE_BROWSER"
LLM_VAR = "KNOWLEDGE_BASE_LLM"
HOST_ADDRESSES_VAR = "KNOWLEDGE_BASE_HOST_ADDRESSES"
FETCH_MAX_BYTES_VAR = "KNOWLEDGE_BASE_FETCH_MAX_BYTES"
FETCH_MAX_REDIRECTS_VAR = "KNOWLEDGE_BASE_FETCH_MAX_REDIRECTS"
FETCH_DEADLINE_VAR = "KNOWLEDGE_BASE_FETCH_DEADLINE"
SEARCH_DEADLINE_VAR = "KNOWLEDGE_BASE_SEARCH_DEADLINE"
CORPUS_ROOT_VAR = "KNOWLEDGE_BASE_CORPUS_ROOT"
INGEST_HOLD_VAR = "KNOWLEDGE_BASE_INGEST_HOLD"
_ONNX_MODEL_VAR = "ONNX_EMBED_MODEL_PATH"
_DEPRECATED_VAR = "EMBED_PROVIDER"

#: ``llama.cpp`` is ADR-0015 §5's provider; it speaks the openai_compat wire (``/v1/embeddings``).
EMBED_PROVIDERS = ("openai_compat", "openai", "llama.cpp", "ollama", "onnx")
_OPENAI_FAMILIES = ("openai_compat", "openai", "llama.cpp")
#: The providers whose endpoint can count tokens as it embeds them (llama-server's ``/tokenize``), which bounding every
#: input by the served artifact's ``max_input_tokens`` needs (#604).
_COUNTING_PROVIDERS = ("llama.cpp", "openai_compat")
_DIM_RE = re.compile(r"[1-9][0-9]*")
_SHA256_RE = re.compile(r"[0-9a-f]{64}")
#: A key as one Bearer token: h11 echoes a header value with surrounding whitespace or a line break in its error, and
#: httpx cannot encode a non-ASCII one, so anything else is refused at start rather than leaked by a request (#660).
_KEY_RE = re.compile(r"[!-~]+")
#: The only endpoint besides Ollama known to serve the model a request names (Decision 4 of the #573 plan).
_OPENAI_ORIGIN = "https://api.openai.com"


@dataclass(frozen=True, slots=True)
class EmbedSettings:
    """A parsed declaration. ``api_key_source`` is the ``env:`` or ``file:`` spec naming the variable, never the
    path or the secret."""

    provider: str
    model: str
    dim: int
    base_url: str | None
    api_key_source: str | None = None
    matryoshka_base_dim: int | None = None
    element_type: str = "float32"
    artifact_sha256: str | None = None
    pooling: str | None = None
    normalization: str | None = None
    max_input_tokens: int | None = None
    #: Inputs per ``/v1/embeddings`` request. One lets another client's query wait for one input, not a batch (#614).
    batch_size: int = 1
    #: The URLs tried after ``base_url``, in order: empty for the single URL and for a one-entry list (#669).
    fallbacks: tuple[str, ...] = ()


def _get(name: str) -> str | None:
    value = os.environ.get(name, "").strip()
    return value or None


def normalize_embed_url(provider: str, url: str) -> str:
    """The stored form of a base URL: the pre-#569 ``configure_embeddings`` rule, so legacy rows compare equal."""
    url = url.rstrip("/")
    return url.removesuffix("/v1") if provider in _OPENAI_FAMILIES else url


def _parse_url(provider: str, raw: str, label: str | None = None) -> str:
    """The stored form of one declared URL; *label* names a list entry (``... entry N``), which is never quoted."""
    var = label or VARIABLES["base_url"]
    try:
        parsed = urlparse(raw)
    except ValueError:  # an unclosed IPv6 bracket, say: urlparse itself refuses it
        raise ValidationError(f"{var} must be an http or https URL with a host") from None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        got = "" if label else f" (got scheme {parsed.scheme!r})"
        raise ValidationError(f"{var} must be an http or https URL with a host{got}")
    if parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValidationError(f"{var} must not carry userinfo, a query or a fragment; put the key in {API_KEY_VAR}")
    try:
        parsed.port  # noqa: B018  # a malformed or out-of-range port raises here, not in the request
    except ValueError:
        raise ValidationError(f"{var} has a port that is not a number from 0 to 65535") from None
    return normalize_embed_url(provider, raw)


def _endpoint_key(url: str) -> tuple[str, str, int | None, str]:
    """What makes two list entries one endpoint: scheme, host (lowercased, no trailing dot), effective port, path."""
    parsed = urlparse(url)
    port = parsed.port or {"http": 80, "https": 443}.get(parsed.scheme)
    return parsed.scheme, (parsed.hostname or "").rstrip(".").lower(), port, parsed.path.rstrip("/")


def _declared_urls(provider: str) -> list[str]:
    """The parsed declared URLs, the first first: ``_URL`` is one, ``_URLS`` an ordered list; both set is refused."""
    single, listed = _get(VARIABLES["base_url"]), _get(URLS_VAR)
    if single is not None and listed is not None:
        raise ValidationError(f"{VARIABLES['base_url']} and {URLS_VAR} are both set; set one")
    if single is not None:
        return [_parse_url(provider, single)]
    if listed is None:
        return []
    if provider not in _OPENAI_FAMILIES:
        raise ValidationError(
            f"{URLS_VAR} applies to {', '.join(_OPENAI_FAMILIES)}; got {VARIABLES['provider']}={provider}"
        )
    urls: list[str] = []
    for n, raw in enumerate(listed.split(","), 1):
        entry = raw.strip()
        if not entry:
            raise ValidationError(f"{URLS_VAR} entry {n} is empty")
        urls.append(_parse_url(provider, entry, f"{URLS_VAR} entry {n}"))
    keys = [_endpoint_key(u) for u in urls]
    for n, key in enumerate(keys, 1):
        first = keys.index(key) + 1
        if first != n:
            raise ValidationError(f"{URLS_VAR} entries {first} and {n} name the same endpoint")
    return urls


def _positive_int(field: str) -> int | None:
    raw = _get(VARIABLES[field])
    if raw is None:
        return None
    if not _DIM_RE.fullmatch(raw) or not raw.isascii():
        raise ValidationError(f"{VARIABLES[field]} must be a positive integer, got {raw!r}")
    return int(raw)


def _served_artifact() -> dict[str, str | int | None]:
    """ADR-0015's served artifact: all four declared or none (ME ``ServedArtifact::from_parts``)."""
    declared = {field: _get(VARIABLES[field]) for field in _SERVED_FIELDS}
    missing = [VARIABLES[field] for field, value in declared.items() if value is None]
    if not missing:
        sha = declared["artifact_sha256"]
        if not _SHA256_RE.fullmatch(sha or ""):
            raise ValidationError(f"{VARIABLES['artifact_sha256']} must be 64 lowercase hex digits, got {sha!r}")
        return {**declared, "max_input_tokens": _positive_int("max_input_tokens")}
    if len(missing) < len(_SERVED_FIELDS):
        every = ", ".join(VARIABLES[field] for field in _SERVED_FIELDS)
        raise ValidationError(f"{', '.join(missing)} not set: the served artifact is all of {every} or none")
    return dict.fromkeys(_SERVED_FIELDS)


@functools.cache
def _read_key_file(path: str) -> str:
    """The key in *path*, read once per process (#660). No message names the path or the content: an operator who
    swapped the two variables put the key where the path belongs, and ``OSError`` text quotes the path."""
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise ValidationError(f"{API_KEY_FILE_VAR} names a file KB cannot read ({type(exc).__name__})") from None
    key = raw.strip().decode("latin-1")  # total, so no decode error can quote a byte; the rule refuses non-ASCII
    if not key:
        raise ValidationError(f"{API_KEY_FILE_VAR} names an empty file")
    if not _KEY_RE.fullmatch(key):
        raise ValidationError(
            f"{API_KEY_FILE_VAR} names a file that does not hold the key alone: one line of visible ASCII characters"
        )
    return key


def embed_key_from_file() -> str:
    """The key the ``file:`` source declares; refused when the variable is gone, so no request goes out without it."""
    path = _get(API_KEY_FILE_VAR)
    if path is None:
        raise ValidationError(f"{API_KEY_FILE_VAR} is not set but the declared key source names it")
    return _read_key_file(path)


def require_key(var: str, raw: str) -> str:
    """*raw* as the key it holds alone: one Bearer token of visible ASCII, or a refusal naming *var*.

    h11 echoes a header value it refuses and httpx cannot encode a non-ASCII one, so a value that is not one token
    must not reach a request (#660 for the embedder key, #662 for the LLM key). The refusal names *var* and never
    quotes *raw*.
    """
    if not _KEY_RE.fullmatch(raw):
        raise ValidationError(f"{var} must hold the key alone: visible ASCII characters, no whitespace")
    return raw


def _key_source(provider: str) -> str | None:
    """The declared key's spec, naming its variable; a request resolves the key (``utils._resolve_api_key``)."""
    if _get(API_KEY_FILE_VAR) is not None:
        if _get(API_KEY_VAR) is not None:
            raise ValidationError(f"{API_KEY_FILE_VAR} and {API_KEY_VAR} are both set; set one")
        embed_key_from_file()  # the start-up read; every later one is the cache
        return f"file:{API_KEY_FILE_VAR}"
    if _get(API_KEY_VAR) is None:
        return None
    # The raw value is what a request sends; ollama and onnx never send it.
    if provider in _OPENAI_FAMILIES:
        require_key(API_KEY_VAR, os.environ[API_KEY_VAR])
    return f"env:{API_KEY_VAR}"


def load_embed_settings() -> EmbedSettings:
    """Parse the declaration; the first failing rule raises, its message starting with the variable."""
    if _get(_DEPRECATED_VAR):
        raise ValidationError(f"{_DEPRECATED_VAR} is no longer read; use {VARIABLES['provider']}")
    provider = _get(VARIABLES["provider"])
    if provider is None:
        raise ValidationError(f"{VARIABLES['provider']} is not set; KB starts only with an explicit embedding endpoint")
    if provider not in EMBED_PROVIDERS:
        raise ValidationError(f"{VARIABLES['provider']} must be one of {', '.join(EMBED_PROVIDERS)}, got {provider!r}")
    model = _get(VARIABLES["model"])
    if model is None:
        raise ValidationError(f"{VARIABLES['model']} is not set")
    dim_raw = _get(VARIABLES["dim"])
    if dim_raw is None:
        raise ValidationError(f"{VARIABLES['dim']} is not set")
    if not _DIM_RE.fullmatch(dim_raw) or not dim_raw.isascii():
        raise ValidationError(f"{VARIABLES['dim']} must be a positive integer, got {dim_raw!r}")
    if provider == "onnx":
        for var in (VARIABLES["base_url"], URLS_VAR):
            if _get(var) is not None:
                raise ValidationError(f"{var} must be unset for onnx, which embeds locally")
        model_path = _get(_ONNX_MODEL_VAR)
        if model_path is None or not Path(model_path).is_file():
            raise ValidationError(f"{_ONNX_MODEL_VAR} must name an existing model file for the onnx provider")
        base_url, fallbacks = None, ()
    else:
        urls = _declared_urls(provider)
        if not urls:
            raise ValidationError(
                f"{VARIABLES['base_url']} or {URLS_VAR} is not set; the {provider} provider has no default endpoint"
            )
        base_url, fallbacks = urls[0], tuple(urls[1:])
    dim = int(dim_raw)
    base_dim = _positive_int("matryoshka_base_dim")
    if base_dim is not None and base_dim <= dim:
        raise ValidationError(
            f"{VARIABLES['matryoshka_base_dim']} must be greater than {VARIABLES['dim']} ({dim}), got {base_dim}"
        )
    served = _served_artifact()
    if served["max_input_tokens"] is not None and provider not in _COUNTING_PROVIDERS:
        raise ValidationError(
            f"{VARIABLES['max_input_tokens']} needs an embedder that counts tokens at /tokenize (llama-server): "
            f"{VARIABLES['provider']} must be llama.cpp or openai_compat with a served artifact, got {provider!r}"
        )
    batch_size = _positive_int("batch_size")
    if batch_size is not None and provider not in _OPENAI_FAMILIES:
        raise ValidationError(
            f"{VARIABLES['batch_size']} applies to {', '.join(_OPENAI_FAMILIES)}; "
            f"got {VARIABLES['provider']}={provider}"
        )
    api_key_source = _key_source(provider)
    return EmbedSettings(
        provider=provider,
        model=model,
        dim=dim,
        base_url=base_url,
        fallbacks=fallbacks,
        api_key_source=api_key_source,
        matryoshka_base_dim=base_dim,
        batch_size=batch_size or 1,
        **served,  # pyright: ignore[reportArgumentType]  # typed per field above
    )


def declared_identity(declared: EmbedSettings) -> dict[str, object]:
    """The declaration's ADR-0015 tuple, in §1 order: the store's own identity."""
    return {field: getattr(declared, field) for field in IDENTITY_FIELDS}


def routes_by_model(declared: EmbedSettings) -> bool:
    """Whether the declared endpoint serves the model a request names, so a space of another model can be served.

    Only Ollama, and OpenAI at exactly its canonical origin and alone (a fallback may ignore the model name), are
    known to; ``llama.cpp`` serves one file, ``onnx`` loads one, and an ``openai_compat`` (or another ``openai``)
    backend may ignore the name. A served artifact, declared only for ``llama.cpp`` or ``openai_compat``, so pins its
    model. Anything else fails closed.
    """
    return declared.provider == "ollama" or (
        declared.provider == "openai" and declared.base_url == _OPENAI_ORIGIN and not declared.fallbacks
    )


def serving_identity(declared: EmbedSettings, space: Mapping[str, object]) -> dict[str, object]:
    """The identity the declared endpoint produces for *space*: its own shape, the endpoint's own fields."""
    identity = declared_identity(declared)
    identity["dim"] = space["dim"]
    identity["matryoshka_base_dim"] = space["matryoshka_base_dim"]
    if routes_by_model(declared):
        identity["model"] = space["model"]
    return identity


def identity_mismatch(recorded: Mapping[str, object], expected: Mapping[str, object]) -> list[str]:
    """The ADR-0015 fields where *recorded* differs from *expected*, in §1 order; absent equals only absent."""
    return [field for field in IDENTITY_FIELDS if recorded[field] != expected[field]]


def require_identity(
    recorded: Mapping[str, object], expected: Mapping[str, object], *, subject: str, remedy: str
) -> None:
    """Refuse (ADR-0015 §3) unless *recorded* equals *expected* field by field, naming each difference."""
    fields = identity_mismatch(recorded, expected)
    if fields:
        clauses = ", ".join(
            f"{field} {recorded[field]!r} ({VARIABLES.get(field, 'KB')} declares {expected[field]!r})"
            for field in fields
        )
        raise EmbeddingModelMismatchError(f"{subject} records {clauses}; {remedy}")


def declared_embed_hosts() -> frozenset[str]:
    """The declared endpoints' hosts, lowercased without a trailing dot: the one URL's, or every entry's of the list.

    Read from the environment at call time, as the declaration is; empty when undeclared. The SSRF floor exempts
    exactly these (#569, #669), so nothing but the operator's own declaration can widen it.
    """
    single, listed = _get(VARIABLES["base_url"]), _get(URLS_VAR)
    if single is not None and listed is not None:
        raise ValidationError(f"{VARIABLES['base_url']} and {URLS_VAR} are both set; set one")
    entries = listed.split(",") if listed is not None else [single or ""]
    hosts = set()
    for entry in entries:
        with contextlib.suppress(ValueError):  # the loader refuses such an entry; nothing here may raise on it
            if host := urlparse(entry.strip()).hostname:
                hosts.add(host.rstrip(".").lower())
    return frozenset(hosts)


def switch_on(var: str) -> bool:
    """An egress switch: unset or ``off`` is off, ``on`` is on, anything else is refused."""
    value = _get(var)
    if value in (None, "off"):
        return False
    if value == "on":
        return True
    raise ValidationError(f"{var} must be on or off, got {value!r}")


def host_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    """This host's own addresses or networks, which the SSRF floor refuses though they are public (#572).

    Comma-separated, strict: a name, an empty entry or host bits set is refused rather than silently matching
    nothing. An IPv4-mapped entry is refused too, because the floor judges mapped answers as their IPv4 form.
    """
    value = _get(HOST_ADDRESSES_VAR)
    if value is None:
        return ()
    networks = []
    for entry in (part.strip() for part in value.split(",")):
        try:
            network = ipaddress.ip_network(entry, strict=True)
        except ValueError:
            raise ValidationError(
                f"{HOST_ADDRESSES_VAR} must list IP addresses or networks separated by commas, got {entry!r}"
            ) from None
        if isinstance(network, ipaddress.IPv6Network) and network.network_address.ipv4_mapped is not None:
            raise ValidationError(f"{HOST_ADDRESSES_VAR}: write the IPv4-mapped entry {entry!r} in its IPv4 form")
        networks.append(network)
    return tuple(networks)


@dataclass(frozen=True, slots=True)
class FetchLimits:
    """What one fetch of a tool-supplied URL may take: body bytes, redirects followed, and seconds in all."""

    max_bytes: int
    max_redirects: int
    deadline: int


def _count(var: str, default: int, *, minimum: int) -> int:
    raw = _get(var)
    if raw is None:
        return default
    if not (raw.isascii() and raw.isdecimal()) or int(raw) < minimum:
        raise ValidationError(f"{var} must be a whole number of at least {minimum}, got {raw!r}")
    return int(raw)


def fetch_limits() -> FetchLimits:
    """The URL-fetch limits (#588); unset or empty means the default."""
    return FetchLimits(
        max_bytes=_count(FETCH_MAX_BYTES_VAR, 50 * 1024 * 1024, minimum=1),
        max_redirects=_count(FETCH_MAX_REDIRECTS_VAR, 5, minimum=0),
        deadline=_count(FETCH_DEADLINE_VAR, 60, minimum=1),
    )


def search_deadline() -> int:
    """Seconds one search may take, its keyword leg and every wait for the embedder included (#675)."""
    return _count(SEARCH_DEADLINE_VAR, 10, minimum=1)


def ingest_hold() -> str | None:
    """The operator's sentence while ``ingest_text`` and ``ingest_url`` take nothing (#887), else ``None``."""
    return _get(INGEST_HOLD_VAR)


def corpus_root() -> Path | None:
    """The folder whose files are named by their place in it (#724), or None; whether it exists is not looked up."""
    value = os.environ.get(CORPUS_ROOT_VAR, "").strip()
    if not value:
        return None
    root = Path(value).expanduser()
    if not root.is_absolute():
        raise ValidationError(f"{CORPUS_ROOT_VAR} must be the absolute path of a folder, got {value!r}")
    return root


def check_environment() -> EmbedSettings:
    """The whole startup check: the declaration, the switches, the host addresses, the fetch limits, the deadline and
    the corpus folder.

    Touches nothing on disk.
    """
    settings = load_embed_settings()
    for var in (VISION_VAR, BROWSER_VAR, LLM_VAR):
        switch_on(var)
    host_networks()
    fetch_limits()
    search_deadline()
    corpus_root()
    return settings
