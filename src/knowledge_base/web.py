"""Web ingestion: URL fetching, SSRF protection, browser rendering, and inline image extraction."""

from __future__ import annotations

import codecs
import html.parser
import ipaddress
import json
import logging
import re
import shutil
import sqlite3
import subprocess
import tempfile
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlparse, urlunparse

import httpx
import trafilatura

from .documents import document_name, other_spellings
from .exceptions import ValidationError
from .settings import (
    BROWSER_VAR,
    FETCH_DEADLINE_VAR,
    FETCH_MAX_BYTES_VAR,
    FETCH_MAX_REDIRECTS_VAR,
    fetch_limits,
    switch_on,
)
from .utils import (
    DeadlineExceeded,
    _is_allowed_loopback,
    deadline_left,
    egress_client,
    egress_deadline,
    is_private_ip,
    without_userinfo,
    loopback_opt_in,
    validate_base_url,
)
from .ingest import (
    _BINARY_PROBE_BYTES,
    Figure,
    _embed_with_config,
    ingest_text,
    less_than_stored,
    replace_figures,
    stored_letters,
)
from .redact import scrub

logger = logging.getLogger(__name__)

__all__ = [
    "configure_browser",
    "ingest_url",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_ALLOWED_URL_SCHEMES = {"http", "https"}

_BROWSER_FALLBACK_MIN_CHARS = 200
"""Below this character count, trafilatura output is likely boilerplate/nav-only."""

_PARTIAL_MIN_WORDS = 200  # on a shorter page, a line or two around the text make half of it

_WEB_FIGURE_CHUNK_INDEX_START = 1_000_000
"""Chunk index offset for web figure chunks (avoids collision with text chunks)."""

_WEB_IMAGE_CHUNK_INDEX_START = 2_000_000
"""Chunk index offset for inline web image figures (avoids collision with screenshot figures)."""

_WEB_ELEMENT_CAPTURE_CHUNK_INDEX_START = 3_000_000
"""Chunk index offset for per-element canvas/SVG captures (avoids collision with inline images)."""

_MIN_IMAGE_DIMENSION = 100
"""Minimum width/height in pixels for an image to be considered non-decorative."""

_MAX_IMAGES_PER_PAGE = 10
"""Maximum number of inline images to extract per web page."""

_DECORATIVE_URL_PATTERNS = re.compile(
    r"[/\-_](logo|favicon|avatar|banner|sprite|spacer|badge)[/\-_.]"
    r"|[/\-_]ads?[/\-_]"
    r"|[/\-_](tracking[_\-]?pixel|1x1)[/\-_.]",
    re.IGNORECASE,
)

_DECORATIVE_ALT_PATTERNS = re.compile(
    r"\b(logo|icon|avatar|banner|advertisement|ad|spacer)\b",
    re.IGNORECASE,
)

_RENDER_SCRIPT = Path(__file__).parent / "browser" / "render_page.py"


# ---------------------------------------------------------------------------
# SSRF protection
# ---------------------------------------------------------------------------


def _parse_srcset(srcset: str, *, current_src: str = "") -> str | None:
    """Pick the highest-resolution URL from an ``srcset`` attribute value.

    Applies fail-soft parsing: malformed entries, data-URI entries, and SVG
    URLs are silently skipped.  *current_src* participates as an implicit
    ``1x`` candidate when the set uses pixel-density descriptors.

    Returns the best URL, or ``None`` when no valid candidate survives.
    """
    candidates: list[tuple[str, float, str]] = []  # (url, value, kind)
    for raw in srcset.split(","):
        parts = raw.strip().split()
        if not parts:
            continue
        url = parts[0]
        if not url or url.startswith("data:"):
            continue
        if url.lower().endswith((".svg", ".svgz")):
            continue
        if len(parts) >= 2:
            desc = parts[1]
            if desc.endswith("w"):
                try:
                    candidates.append((url, float(desc[:-1]), "w"))
                except ValueError:
                    continue
            elif desc.endswith("x"):
                try:
                    candidates.append((url, float(desc[:-1]), "x"))
                except ValueError:
                    continue
            else:
                # Unknown descriptor — treat as no-descriptor
                candidates.append((url, 0.0, "none"))
        else:
            candidates.append((url, 0.0, "none"))

    if not candidates:
        return None

    # Determine dominant descriptor kind
    kinds = {k for _, _, k in candidates}
    if "w" in kinds:
        w_candidates = [(u, v) for u, v, k in candidates if k == "w"]
        return max(w_candidates, key=lambda t: t[1])[0]
    if "x" in kinds:
        x_candidates = [(u, v) for u, v, k in candidates if k == "x"]
        best_url, best_x = max(x_candidates, key=lambda t: t[1])
        # src is implicit 1x — keep it if it ties or beats srcset
        if current_src and best_x <= 1.0:
            return current_src
        return best_url
    # No descriptors — pick last (convention: ascending quality)
    return candidates[-1][0]


class _ImgTagParser(html.parser.HTMLParser):
    """Extract ``<img>`` (and ``<picture>``) tag attributes from HTML."""

    def __init__(self) -> None:
        super().__init__()
        self.images: list[dict[str, str]] = []
        self._in_picture: bool = False
        self._picture_best_src: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "picture":
            self._in_picture = True
            self._picture_best_src = None
            return

        if tag == "source" and self._in_picture and self._picture_best_src is None:
            d = {k: v for k, v in attrs if v is not None}
            # Skip SVG sources entirely
            if d.get("type", "").lower() == "image/svg+xml":
                return
            # Skip sources with media queries — we can't evaluate them
            # server-side (no viewport context). Only unconditional sources
            # are reliable for a content indexer.
            if "media" in d:
                return
            srcset = d.get("srcset", "")
            if srcset:
                best = _parse_srcset(srcset)
                if best:
                    self._picture_best_src = best
            return

        if tag == "img":
            d = {k: v for k, v in attrs if v is not None}
            src = d.get("src", "")
            if self._in_picture:
                # Use picture source if available, else try img srcset, else img src
                if self._picture_best_src:
                    d["src"] = self._picture_best_src
                elif "srcset" in d:
                    best = _parse_srcset(d["srcset"], current_src=src)
                    if best:
                        d["src"] = best
                if d.get("src"):
                    self.images.append(d)
            else:
                # Standalone <img> — resolve srcset if present
                if "srcset" in d:
                    best = _parse_srcset(d["srcset"], current_src=src)
                    if best:
                        d["src"] = best
                if d.get("src"):
                    self.images.append(d)

    def handle_endtag(self, tag: str) -> None:
        if tag == "picture":
            self._in_picture = False
            self._picture_best_src = None


def _validate_image_url(url: str) -> bool:
    """Validate an image URL is safe to fetch (scheme + SSRF check)."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    if not parsed.hostname:
        return False
    return not is_private_ip(parsed.hostname)


# ---------------------------------------------------------------------------
# Figure FK cleanup
# ---------------------------------------------------------------------------


def _parse_image_candidates(
    html_content: str,
    base_url: str,
    *,
    exclude_urls: set[str] | frozenset[str] = frozenset(),
) -> list[tuple[str, str]] | None:
    """Parse ``<img>`` tags from *html_content* and return qualifying ``(url, alt)`` pairs.

    Applies all filtering: data URIs, SVGs, decorative patterns,
    HTML dimension pre-filter, and URL dedup.  *exclude_urls* skips images
    already collected from another HTML source (Phase 2 cross-source dedup).

    Returns ``None`` on parse failure (caller should not trigger stale cleanup),
    or an empty list when parsing succeeded but no images qualify.
    """
    parser = _ImgTagParser()
    try:
        parser.feed(html_content)
    except Exception:
        logger.warning("HTML parsing failed for %s", without_userinfo(base_url), exc_info=True)
        return None

    if not parser.images:
        return []

    seen_urls: set[str] = set(exclude_urls)
    candidates: list[tuple[str, str]] = []

    for img in parser.images:
        src = img["src"]

        if src.startswith("data:"):
            continue
        if src.lower().endswith((".svg", ".svgz")):
            continue

        resolved = urljoin(base_url, src)

        if not _validate_image_url(resolved):
            continue

        if _DECORATIVE_URL_PATTERNS.search(resolved):
            continue

        alt = img.get("alt", "")
        if alt and _DECORATIVE_ALT_PATTERNS.search(alt):
            continue

        w_str = img.get("width", "")
        h_str = img.get("height", "")
        try:
            w = int(w_str) if w_str else None
            h = int(h_str) if h_str else None
        except ValueError:
            w, h = None, None
        if w is not None and h is not None and (w < _MIN_IMAGE_DIMENSION or h < _MIN_IMAGE_DIMENSION):
            continue

        if resolved in seen_urls:
            continue
        seen_urls.add(resolved)

        candidates.append((resolved, alt))

    return candidates


def _extract_html_images(
    conn: sqlite3.Connection,
    html_content: str,
    source_url: str,
    base_url: str | None = None,
    *,
    extra_html_sources: list[tuple[str, str]] | None = None,
    failed: list[str] | None = None,
) -> int:
    """Extract inline ``<img>`` tags from HTML, describe via vision, store as figure chunks.

    *source_url* is used as ``source_uri`` for storage and stale cleanup (must
    match the key used for text chunks — typically the original requested URL).

    *base_url* is used for resolving relative ``<img src>`` attributes via
    ``urljoin``.  Defaults to *source_url* when not provided.  Pass
    the fetched page's final URL when it redirected so relative paths resolve
    against the final location.

    *extra_html_sources* is an optional list of ``(html, base_url)`` pairs
    (e.g. rendered DOM HTML from Playwright).  Images from these sources are
    merged with the primary HTML candidates and URL-deduplicated — images
    already found in the primary HTML are not re-downloaded.

    An image whose download, decoding or description fails keeps the figure stored
    for it, and its URL is added to *failed*; the others are replaced (#702).  An
    image only a rendering showed keeps it too when this run did not render the page.

    Returns the number of figure chunks added.  Returns 0 if vision is not
    configured or no qualifying images are found.
    """
    if base_url is None:
        base_url = source_url
    import base64
    import io

    from PIL import Image

    from .vision import _get_vision_config, _vision_call

    try:
        vision_config = _get_vision_config(conn)
    except Exception:
        return 0

    vis_model = vision_config["model"]

    # --- Parse <img> tags ---
    candidates = _parse_image_candidates(html_content, base_url)

    if candidates is None:
        # Parse failure — do NOT trigger stale cleanup (non-destructive)
        return 0

    # Phase 2 (#131): merge candidates from rendered DOM (or other extra sources)
    static_urls = {url for url, _alt in candidates}
    any_parse_failed = False
    if extra_html_sources:
        seen_urls: set[str] = {url for url, _alt in candidates}
        for extra_html, extra_base in extra_html_sources:
            extra = _parse_image_candidates(extra_html, extra_base, exclude_urls=seen_urls)
            if extra is None:
                any_parse_failed = True
                break
            elif extra:
                candidates.extend(extra)
                seen_urls.update(url for url, _alt in extra)

    if any_parse_failed:
        # Abort: proceeding with partial candidates would delete-then-reinsert,
        # losing figures previously extracted from the failed source.
        return 0

    # Cap
    candidates = candidates[:_MAX_IMAGES_PER_PAGE]

    # --- Download, convert, describe ---
    collected: list[tuple[str, dict]] = []  # (description, metadata_dict)
    seen = {without_userinfo(url) for url, _alt in candidates}  # as the metadata stores them, like the next
    failed_urls: set[str] = set()

    # Every request and redirect hop is floored and pinned by the client (#572), and each download keeps the
    # page's fetch limits (#588).
    with egress_client(floor=True, timeout=15.0) as image_client:
        for image_url, alt_text in candidates:
            try:
                image_bytes = bytes(_fetch(image_client, image_url).body)  # BytesIO would copy a bytearray again
            except Exception as e:  # its text can name the URL, userinfo included: no traceback, the text cleaned
                logger.warning(
                    "Image download failed: %s: %s", without_userinfo(image_url), _USERINFO.sub(r"\1", str(e))
                )
                failed_urls.add(without_userinfo(image_url))
                continue

            # Open with Pillow, check dimensions, convert to PNG
            try:
                img_obj = Image.open(io.BytesIO(image_bytes))
                w, h = img_obj.size
                if w < _MIN_IMAGE_DIMENSION or h < _MIN_IMAGE_DIMENSION:
                    continue

                buf = io.BytesIO()
                img_obj.convert("RGB").save(buf, format="PNG")
                b64 = base64.b64encode(buf.getvalue()).decode("ascii")
            except Exception:
                logger.warning("Image decode failed: %s", without_userinfo(image_url), exc_info=True)
                failed_urls.add(without_userinfo(image_url))
                continue

            # Vision call
            prompt = (
                "Describe this image from a web page. Identify what it shows — "
                "diagrams, charts, schematics, photographs, or other visual content. "
                "Respond with a JSON list of objects with keys: "
                '"description", "figure_type", "title".'
            )
            try:
                figures = _vision_call(b64, prompt, **vision_config)
            except Exception:
                logger.warning("Vision call failed for image %s", without_userinfo(image_url), exc_info=True)
                failed_urls.add(without_userinfo(image_url))
                continue

            for fig in figures:
                desc = scrub(fig.get("description", ""))
                if not desc:
                    continue
                meta = {
                    "figure_type": "web_image",
                    "image_url": image_url,
                    "alt_text": alt_text,
                    "original_source_type": "web",
                    "source_url": source_url,
                    "vision_model": vis_model,
                    "title": fig.get("title", ""),
                    "rendered_only": image_url not in static_urls,
                }
                collected.append((desc, meta))

    if failed is not None:
        failed.extend(failed_urls)

    # --- Compute embeddings (last fallible step) ---
    texts = [desc for desc, _ in collected]
    embeddings, cuts = _embed_with_config(conn, texts)

    def keep(row: sqlite3.Row) -> bool:
        meta = json.loads(row["metadata"])
        url = meta.get("image_url")
        return url in failed_urls or (not extra_html_sources and meta.get("rendered_only", False) and url not in seen)

    # --- Replace the page's inline image figures (only after embeddings succeed) ---
    added, _ = _replace_figures(
        conn,
        source_url,
        (_WEB_IMAGE_CHUNK_INDEX_START, _WEB_ELEMENT_CAPTURE_CHUNK_INDEX_START),
        [
            (_WEB_IMAGE_CHUNK_INDEX_START + idx, desc, json.dumps(meta), emb_vec, cuts.get(idx))
            for idx, ((desc, meta), emb_vec) in enumerate(zip(collected, embeddings, strict=True))
        ],
        keep=keep,
    )
    return added


# ---------------------------------------------------------------------------
# Browser rendering configuration
# ---------------------------------------------------------------------------


def _find_venv_python(venv_path: str | Path) -> Path | None:
    """Locate the Python executable in a venv (cross-platform)."""
    venv = Path(venv_path)
    for candidate in (venv / "bin" / "python", venv / "Scripts" / "python.exe"):
        if candidate.is_file():
            return candidate
    return None


def _check_cdp_endpoint(endpoint: str, *, allow_loopback: bool) -> str:
    """The CDP endpoint keeps the SSRF floor (#572); returns the canonical form to store and use.

    Playwright connects to it out of process and would resolve a name again after this check, so the host
    must be an IP literal, or ``localhost`` under the loopback opt-in: there is then no lookup to rebind.
    The browser also parses the URL itself (WHATWG rules), so any form two parsers could read differently
    (userinfo, a backslash, whitespace) is refused, and the endpoint is rebuilt from the checked parts.
    """
    if "\\" in endpoint or any(c.isspace() or not c.isprintable() for c in endpoint):
        raise ValidationError("the CDP endpoint must not contain backslashes, whitespace or control characters")
    parsed = urlparse(endpoint)
    scheme = parsed.scheme.lower()
    if scheme not in ("ws", "wss"):
        raise ValidationError(f"CDP endpoint must use ws:// or wss://, got {parsed.scheme}://")
    if "@" in parsed.netloc:
        raise ValidationError("the CDP endpoint must not carry userinfo")
    host = parsed.hostname or ""
    if "%" in host:  # an IPv6 zone id: Python accepts it, a browser's URL parser does not
        raise ValidationError("the CDP endpoint must not carry an IPv6 zone id")
    if not (allow_loopback and _is_allowed_loopback(host)):
        try:
            ipaddress.ip_address(host)
        except ValueError:
            raise ValidationError(
                "the CDP endpoint must be an IP address (or localhost with allow_loopback_base_url)"
            ) from None
    try:
        port = parsed.port
    except ValueError:
        raise ValidationError("the CDP endpoint has an invalid port") from None
    authority = (f"[{host}]" if ":" in host else host) + (f":{port}" if port is not None else "")
    validate_base_url(f"{'https' if scheme == 'wss' else 'http'}://{authority}", allow_loopback=allow_loopback)
    return urlunparse((scheme, authority, parsed.path, parsed.params, parsed.query, ""))


def _get_browser_config(conn: sqlite3.Connection) -> dict | None:
    """Read browser rendering configuration from config table.

    Returns a dict with mode and venv keys, and endpoint in cdp mode, or None when unconfigured,
    when the stored endpoint is refused, or while the browser fallback is off: Playwright runs
    page JavaScript, so it runs only when switched on (#569).
    """
    if not switch_on(BROWSER_VAR):
        return None
    rows = conn.execute(
        "SELECT key, value FROM config WHERE key IN ('browser_mode', 'browser_venv', 'browser_endpoint')"
    ).fetchall()
    config_map = {row["key"]: row["value"] for row in rows}

    mode = config_map.get("browser_mode")
    venv = config_map.get("browser_venv")
    if not mode or not venv:
        return None

    config: dict = {"mode": mode, "venv": venv}
    if mode == "cdp":
        endpoint = config_map.get("browser_endpoint")
        if endpoint:
            try:
                config["endpoint"] = _check_cdp_endpoint(endpoint, allow_loopback=loopback_opt_in(conn))
            except ValidationError as exc:
                logger.warning("Stored CDP endpoint refused, browser fallback disabled: %s", exc)
                return None

    return config


def configure_browser(
    conn: sqlite3.Connection,
    cdp_endpoint: str | None = None,
    venv_path: str | None = None,
) -> dict:
    """Configure browser rendering for JS-heavy web pages, and return the configuration as ``browser``.

    Pass both arguments as an empty string to disable it, neither to query it.

    Args:
        conn: Open connection to the knowledge-base database, which holds the configuration.
        cdp_endpoint: WebSocket CDP endpoint (ws:// or wss://); requires venv_path too. Without it, a local browser.
        venv_path: Absolute path to a Python venv with playwright installed.

    Raises ValidationError while the browser fallback is off, for a venv that is missing, relative or
    without a Python executable, and for an endpoint ``_check_cdp_endpoint`` refuses.
    """
    if not switch_on(BROWSER_VAR):
        raise ValidationError(f"the browser fallback is off; set {BROWSER_VAR}=on to enable it")
    # Query mode
    if cdp_endpoint is None and venv_path is None:
        cfg = _get_browser_config(conn)
        return {"browser": cfg}

    # Disable mode
    if cdp_endpoint == "" and venv_path == "":
        for key in ("browser_mode", "browser_endpoint", "browser_venv"):
            conn.execute("DELETE FROM config WHERE key = ?", (key,))
        conn.commit()
        return {"browser": None}

    if not venv_path:
        raise ValidationError("venv_path is required (playwright Python client must be installed)")
    if not Path(venv_path).is_absolute():
        raise ValidationError("venv_path must be an absolute path")
    if not _find_venv_python(venv_path):
        raise ValidationError(f"Python executable not found in venv at {venv_path}")

    # Determine mode
    if cdp_endpoint:
        cdp_endpoint = _check_cdp_endpoint(cdp_endpoint, allow_loopback=loopback_opt_in(conn))
        mode = "cdp"
        conn.execute(
            "INSERT OR REPLACE INTO config (key, value) VALUES ('browser_endpoint', ?)",
            (cdp_endpoint,),
        )
    else:
        mode = "local"
        # Clear any stale CDP endpoint
        conn.execute("DELETE FROM config WHERE key = 'browser_endpoint'")

    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('browser_mode', ?)",
        (mode,),
    )
    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES ('browser_venv', ?)",
        (venv_path,),
    )
    conn.commit()
    return {"browser": _get_browser_config(conn)}


def _render_with_browser(
    url: str,
    browser_config: dict,
    timeout: int = 60,
) -> dict | None:
    """Render a URL via Playwright subprocess.

    Returns ``None`` on failure, else a dict of ``html``, ``screenshot_path`` (None without
    a screenshot), ``final_url`` (None when unknown), ``element_captures`` (the dicts
    ``_extract_element_captures`` takes, or None when their list is unreadable) and
    ``tmpdir``, which holds the files.  Caller owns tmpdir cleanup on success; tmpdir is
    cleaned on failure.
    """
    tmpdir = Path(tempfile.mkdtemp(prefix="ri-browser-"))
    venv_python_path = _find_venv_python(browser_config["venv"])
    if not venv_python_path:
        logger.warning(
            "Python executable not found in configured venv: %s",
            browser_config["venv"],
        )
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None
    venv_python = str(venv_python_path)

    cmd = [venv_python, str(_RENDER_SCRIPT), url, str(tmpdir)]
    if browser_config.get("mode") == "cdp" and browser_config.get("endpoint"):
        cmd.extend(["--cdp", browser_config["endpoint"]])

    try:
        subprocess.run(  # noqa: S603  # trusted argv, no shell; url passed as single argv element, scheme validated in render script
            cmd,
            timeout=timeout,
            capture_output=True,
            check=True,
        )
    except (
        subprocess.TimeoutExpired,
        subprocess.CalledProcessError,
        OSError,
    ) as exc:  # the argv in its text holds the URL
        logger.warning("Browser rendering failed for %s: %s", without_userinfo(url), _USERINFO.sub(r"\1", str(exc)))
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None

    html_path = tmpdir / "page.html"
    screenshot_path = tmpdir / "screenshot.png"

    if not html_path.exists():
        logger.warning("Browser produced no HTML for %s", without_userinfo(url))
        shutil.rmtree(tmpdir, ignore_errors=True)
        return None

    html = html_path.read_text(encoding="utf-8")
    # Final URL may differ from input after redirects or client-side navigation
    final_url_path = tmpdir / "final_url.txt"
    final_url = final_url_path.read_text(encoding="utf-8").strip() if final_url_path.exists() else None
    # Per-element captures (Phase 3, #132)
    element_captures: list[dict] | None = []
    elements_json_path = tmpdir / "elements.json"
    if elements_json_path.exists():
        try:
            raw = json.loads(elements_json_path.read_text(encoding="utf-8"))
            element_captures = [
                {
                    "path": tmpdir / entry["file"],
                    "tag": entry["tag"],
                    "width": entry.get("width", 0),
                    "height": entry.get("height", 0),
                }
                for entry in raw
            ]
        except (ValueError, KeyError, TypeError):  # ValueError: neither UTF-8 nor JSON
            logger.warning("Failed to parse elements.json for %s", without_userinfo(url))
            element_captures = None  # unknown, which is not none: the stored ones stay

    return {
        "html": html,
        "screenshot_path": screenshot_path if screenshot_path.exists() else None,
        "final_url": final_url,
        "element_captures": element_captures,
        "tmpdir": tmpdir,
    }


# ---------------------------------------------------------------------------
# Web figure extraction (screenshot-based)
# ---------------------------------------------------------------------------


def _extract_web_figures(
    conn: sqlite3.Connection,
    source_url: str,
    screenshot_path: Path,
    failed: list[str] | None = None,
) -> int:
    """Extract figures from a browser-rendered web page screenshot.

    Feeds the screenshot through the existing vision pipeline:
    - Vision model describes the page screenshot
    - OmniParser segments into text/icon regions (if configured)
    Stores as figure chunks with ``source_type='figure'`` and metadata
    indicating web origin.  Returns number of figures added.

    Returns 0 if vision is not configured or on any failure.  A failed vision
    call keeps the stored figures and adds the page's URL to *failed*; an answer
    without a figure removes them (#275).
    """
    import base64

    from .vision import (
        _get_omniparser_config,
        _get_vision_config,
        _merge_omniparser_elements,
        _resolve_omniparser_server_url,
        _run_omniparser,
        _vision_call,
    )

    try:
        vision_config = _get_vision_config(conn)
    except Exception:
        return 0  # Vision not configured or misconfigured

    model = vision_config["model"]

    # Describe the screenshot via the vision model
    png_bytes = screenshot_path.read_bytes()
    b64 = base64.b64encode(png_bytes).decode("ascii")

    prompt = (
        "Describe this web page screenshot. Identify any figures, diagrams, "
        "charts, or schematics visible. Respond with a JSON list of objects "
        'with keys: "description", "figure_type", "title".'
    )

    try:
        figures = _vision_call(b64, prompt, **vision_config)
    except Exception:
        logger.warning("Vision call failed for web screenshot %s", source_url, exc_info=True)
        if failed is not None:
            failed.append(source_url)
        return 0

    # Optional: OmniParser enrichment (uses server mode when available, #334)
    omniparser_path = _get_omniparser_config(conn)
    omni_elements: list[dict] | None = None
    if omniparser_path and figures:
        server = _resolve_omniparser_server_url(conn, omniparser_path)
        omni_result = _run_omniparser(screenshot_path, omniparser_path, server=server)
        if omni_result and omni_result.get("elements"):
            omni_elements = omni_result["elements"]

    # Embed and store figure chunks
    texts: list[str] = []
    valid_figures: list[dict] = []
    for fig in figures:
        desc = fig.get("description", "")
        if not desc:
            continue
        # Enrich with OmniParser if available and single figure
        if omni_elements and len(figures) == 1:
            enriched = _merge_omniparser_elements(fig, omni_elements)
            desc = enriched.get("description", desc)
        texts.append(scrub(desc))
        valid_figures.append(fig)

    embeddings, cuts = _embed_with_config(conn, texts)

    # Replace the screenshot figures only: inline images and element captures keep their own index ranges.
    figures_added, _ = _replace_figures(
        conn,
        source_url,
        (0, _WEB_IMAGE_CHUNK_INDEX_START),
        [
            (
                _WEB_FIGURE_CHUNK_INDEX_START + idx,
                desc,
                json.dumps(
                    {
                        "figure_type": fig.get("figure_type", "web_screenshot"),
                        "title": fig.get("title", ""),
                        "original_source_type": "web",
                        "source_url": source_url,
                        "vision_model": model,
                    }
                ),
                emb_vec,
                cuts.get(idx),
            )
            for idx, (fig, desc, emb_vec) in enumerate(zip(valid_figures, texts, embeddings, strict=True))
        ],
    )
    return figures_added


# ---------------------------------------------------------------------------
# Per-element canvas/SVG capture extraction (Phase 3, #132)
# ---------------------------------------------------------------------------


def _extract_element_captures(
    conn: sqlite3.Connection,
    source_url: str,
    captures: list[dict],
    failed: list[str] | None = None,
) -> int:
    """Extract figures from per-element browser captures.

    Each capture dict has ``{"path": Path, "tag": str, "width": int, "height": int}``.
    Sends each PNG to the vision model and stores as a figure chunk with
    ``chunk_index >= _WEB_ELEMENT_CAPTURE_CHUNK_INDEX_START``.

    A capture without its PNG, or whose description fails, keeps the figure stored at
    its place on the page and is added to *failed*; the others are replaced (#702).

    Returns number of figure chunks added.
    """
    import base64

    from .vision import _get_vision_config, _vision_call

    try:
        vision_config = _get_vision_config(conn)
    except Exception:
        return 0

    model = vision_config["model"]

    # --- Phase 1: Collect descriptions (fallible: vision calls) ---
    collected: list[tuple[str, dict, int]] = []  # (desc, metadata_dict, capture_idx)
    failed_at: set[int] = set()  # chunk indices
    for idx, capture in enumerate(captures):
        png_path: Path = capture["path"]
        tag: str = capture["tag"]
        if not png_path.exists():  # its screenshot failed
            failed_at.add(_WEB_ELEMENT_CAPTURE_CHUNK_INDEX_START + idx)
            continue

        b64 = base64.b64encode(png_path.read_bytes()).decode("ascii")
        prompt = (
            f"Describe this {tag} element captured from a web page. "
            "What does it show? Respond with a JSON list of objects "
            'with keys: "description", "figure_type", "title".'
        )

        try:
            figures = _vision_call(b64, prompt, **vision_config)
        except Exception:
            logger.warning(
                "Vision call failed for element capture %s/%s",
                source_url,
                png_path.name,
                exc_info=True,
            )
            failed_at.add(_WEB_ELEMENT_CAPTURE_CHUNK_INDEX_START + idx)
            continue

        if not figures:
            continue

        fig = figures[0]
        desc = scrub(fig.get("description", ""))
        if not desc:
            continue

        fig_type_raw = fig.get("figure_type", "unknown")
        fig_type = f"{tag}_capture" if fig_type_raw in ("unknown", "") else fig_type_raw

        meta = {
            "figure_type": fig_type,
            "element_tag": tag,
            "element_width": capture.get("width", 0),
            "element_height": capture.get("height", 0),
            "title": fig.get("title", ""),
            "original_source_type": "web",
            "source_url": source_url,
            "vision_model": model,
        }
        collected.append((desc, meta, idx))

    if failed is not None:
        failed.extend(f"{source_url} element {index}" for index in failed_at)

    # --- Phase 2: Batch embed (fallible: embedding calls) ---
    texts = [desc for desc, _, _ in collected]
    embeddings, cuts = _embed_with_config(conn, texts)

    # --- Phase 3: replace the element captures in one transaction ---
    figures_added, _ = _replace_figures(
        conn,
        source_url,
        (_WEB_ELEMENT_CAPTURE_CHUNK_INDEX_START, None),
        [
            # A cut is keyed by the text's position in the batch; cap_idx skips the captures that gave no text.
            (_WEB_ELEMENT_CAPTURE_CHUNK_INDEX_START + cap_idx, desc, json.dumps(meta), emb_vec, cuts.get(pos))
            for pos, ((desc, meta, cap_idx), emb_vec) in enumerate(zip(collected, embeddings, strict=True))
        ],
        keep=lambda row: row["chunk_index"] in failed_at,
    )
    return figures_added


def _replace_figures(
    conn: sqlite3.Connection,
    source_url: str,
    index_range: tuple[int, int | None],
    figures: list[Figure],
    keep: Callable[[sqlite3.Row], bool] = lambda _row: False,
) -> tuple[int, int]:
    """Replace *source_url*'s figures whose index is in *index_range* by *figures* (:func:`replace_figures`).

    Those *keep* accepts, by their ``chunk_index`` and ``metadata``, stay; an index only orders the figures, so a new
    one may repeat a kept one's.

    Each writer owns its own index range, so the screenshot, inline-image and element-capture figures of a page are
    replaced independently.
    """
    lo, hi = index_range
    old = conn.execute(
        "SELECT id, chunk_index, metadata FROM passages WHERE source_uri = ? AND source_type = 'figure'"
        " AND chunk_index >= ? AND (? IS NULL OR chunk_index < ?)",
        (source_url, lo, hi, hi),
    )
    return replace_figures(conn, source_url, [r["id"] for r in old if not keep(r)], figures)


# ---------------------------------------------------------------------------
# Fetching a tool-supplied URL under the fetch limits (#588)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Fetched:
    body: bytearray
    url: httpx.URL
    charset: str | None
    """What the ``Content-Type`` header names, if anything."""
    kind: str
    """The type and subtype of that header, in lower case."""


#: The userinfo of an http(s) URL inside a message, up to the authority's last "@".
_USERINFO = re.compile(r"(?i)(https?://)[^/?#]*@")  # as without_userinfo: a password can hold a space


def _fetch(client: httpx.Client, url: str) -> _Fetched:
    """GET *url* with *client* (a floored client) under the fetch limits.

    Redirects are followed here, so a redirect's body is never read: httpx's own follower reads each one in full.
    The body is asked for uncompressed and counted as it streams; a server that compresses anyway is decoded
    (gzip or deflate, one layer) and its decoded bytes count. The deadline covers every hop and socket operation.
    A limit raises ``ValidationError``; any other failure is the ``httpx.HTTPError`` it was.
    """
    shown = without_userinfo(url)  # an error is returned and logged, never with the URL's credentials
    limits = fetch_limits()
    request = client.build_request("GET", url, headers={"Accept-Encoding": "identity"})
    redirects = 0
    try:
        with egress_deadline(limits.deadline):
            while True:
                response = client.send(request, stream=True, follow_redirects=False)
                try:
                    if response.next_request is not None:
                        redirects += 1
                        if redirects > limits.max_redirects:
                            raise ValidationError(
                                f"Failed to fetch {shown}: more than {limits.max_redirects} redirects "
                                f"({FETCH_MAX_REDIRECTS_VAR})"
                            )
                        request = response.next_request
                        continue
                    response.raise_for_status()
                    encoding = response.headers.get("content-encoding", "")
                    codings = [c for c in (part.strip().lower() for part in encoding.split(",")) if c]
                    if codings not in ([], ["identity"], ["gzip"], ["deflate"]):
                        raise ValidationError(f"Failed to fetch {shown}: unsupported Content-Encoding {encoding!r}")
                    body = bytearray()  # one buffer: a list of many tiny chunks costs far more than their bytes
                    for chunk in response.iter_bytes():
                        if len(body) + len(chunk) > limits.max_bytes:
                            raise ValidationError(
                                f"Failed to fetch {shown}: the response is over the {limits.max_bytes}-byte cap "
                                f"({FETCH_MAX_BYTES_VAR})"
                            )
                        body += chunk
                        deadline_left()
                    deadline_left()
                    kind = response.headers.get("content-type", "").partition(";")[0].strip().lower()
                    return _Fetched(body, response.url, response.charset_encoding, kind)
                finally:
                    response.close()
    except DeadlineExceeded:
        raise ValidationError(
            f"Failed to fetch {shown}: not done within the {limits.deadline} s deadline ({FETCH_DEADLINE_VAR})"
        ) from None


def _broken_text_warning(text: str) -> str | None:
    """That *text* holds broken characters, or None (#882)."""
    if not (broken := text.count("\ufffd")):
        return None
    return (
        f"the text taken from this page holds {broken:,} broken characters (\ufffd), most often because the page names "
        "no character set, or a wrong one. Words that hold one are not found by a search. ingest_text stores a text "
        "that you pass in."
    )


_META_WITHIN = 4096  # a page names its character set before its text; browsers look at 1,024 bytes


class _MetaCharsets(html.parser.HTMLParser):
    """The character sets that the ``<meta>`` tags of a page name, in their order."""

    def __init__(self) -> None:
        super().__init__()
        self.names: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "meta":
            return
        said = {name: value or "" for name, value in attrs}
        if "charset" in said:
            self.names.append(said["charset"].strip())
        elif said.get("http-equiv", "").strip().lower() == "content-type":
            self.names.extend(re.findall(r"(?i)charset\s*=\s*[\"']?\s*([^\s;\"']+)", said.get("content", "")))


def _named_inside(body: bytearray) -> list[str]:
    """The character sets that the page *body* names in its first bytes."""
    parser = _MetaCharsets()
    try:
        parser.feed(body[:_META_WITHIN].decode("latin-1"))  # a tag that these bytes cut, or a comment, stays unread
    except Exception:  # as for the page's images: malformed HTML names what was read so far
        logger.warning("The first bytes of a page could not be read as HTML", exc_info=True)
    return parser.names


def _codec(name: str) -> str | None:
    """The codec for a page said to be in *name*, or None. As in browsers, Latin-1 and ASCII are read as windows-1252,
    in which most pages that say so are written."""
    try:
        codec = codecs.lookup(name).name
        b"a".decode(codec, errors="replace")  # base64 and rot13 are of no text, idna and undefined refuse this
    except (LookupError, ValueError):  # a UnicodeError, or a NUL in the name
        return None
    if codec == "punycode":  # a hostname codec that decodes a run of digits in quadratic time, after the deadline
        return None
    return "cp1252" if codec in ("iso8859-1", "ascii") else codec


def _decoded(page: _Fetched) -> str:
    """The HTML of *page*: in the character set of its header, else in UTF-8 when all of it is, else in the one that the
    page names itself (#882). A page saved again as UTF-8 often keeps its old tag, or keeps it in a comment."""
    if page.charset and (codec := _codec(page.charset)):
        return page.body.decode(codec, errors="replace")
    try:
        return page.body.decode("utf-8")
    except UnicodeDecodeError:
        named = map(_codec, _named_inside(page.body))
        codec = next((c for c in named if c and not c.startswith(("utf-16", "utf-32"))), "utf-8")
        return page.body.decode(codec, errors="replace")


_TEXT_KINDS = {"text/plain", "text/markdown", "text/x-markdown"}
# Atomic and possessive: a file of comments alone would take exponential time to refuse.
_PAGE_START = re.compile(
    r"(?>\s|<!--.*?-->|<\?xml.*?\?>)*+<(?:!doctype\s+html|html|head|body)\b", re.IGNORECASE | re.DOTALL
)


# ---------------------------------------------------------------------------
# URL ingestion
# ---------------------------------------------------------------------------


#: The encoding of a MathML annotation that holds LaTeX: ``application/x-tex``, ``TeX``; not ``text/plain``.
_LATEX_ENCODING = re.compile(r"(?i)\b(la)?tex\b")


#: Elements whose words are no part of the caption or the code that they stand in.
_NO_TEXT = ("button", "script", "style", "svg")


def _is_hidden(element) -> bool:
    style = (element.get("style") or "").replace(" ", "").lower()
    return element.get("hidden") is not None or element.get("aria-hidden") == "true" or "display:none" in style


def _drop_unseen(element) -> None:
    for part in list(element.iterdescendants()):
        if (part.tag in _NO_TEXT or _is_hidden(part)) and part.getparent() is not None:
            part.drop_tree()


def _as_text(text: str) -> str:
    """*text* without the control characters that lxml takes from a page and does not take back."""
    return re.sub(r"[\x00-\x08\x0b-\x1f\ufffe\uffff]", "", text)


def _write_formulas(tree, sign: str) -> None:
    """Put the LaTeX of each MathML formula, or else its letters, in its place, between two *sign*s."""
    for formula in list(tree.iter("math")):
        given = [n.text_content() for n in formula.iter("annotation") if _LATEX_ENCODING.search(n.get("encoding", ""))]
        tex = next(filter(str.strip, [*given, formula.get("alttext", "")]), "")
        letters = "".join(formula.xpath(".//text()[not(ancestor::annotation or ancestor::annotation-xml)]"))
        said = _as_text(f"${' '.join(tex.split())}$" if tex else " ".join(letters.split()))
        apart, tail, parent = formula.get("display") == "block", formula.tail, formula.getparent()
        in_line = (
            next(formula.iterancestors("p", "li", "td", "th", "dd", "dt", "h1", "h2", "h3", "h4"), None) is not None
        )
        formula.clear()
        # As the page shows it: on a line of its own, or, when it is letters alone, apart from the words around it.
        formula.tag = "p" if apart and not in_line else "span"
        said = f"{sign}{said}{sign}"
        formula.text, formula.tail = f" {said} " if apart or not tex else said, tail
        # A wiki shows a picture of it instead.
        alone = formula.getprevious() is None and formula.getnext() is None and not (parent.text or tail)
        if "math" in parent.get("class", "") and _is_hidden(parent) and alone:
            parent.attrib.clear()


def _write_captions(tree, sign: str) -> None:
    """Make each caption a paragraph, between two *sign*s when it is new, and keep the figure.

    trafilatura drops a figure whole, unless it holds a table.
    """
    with_table = set(tree.xpath(".//figure[descendant::table]"))
    for figure in tree.iter("figure"):
        if not _is_hidden(figure):
            figure.tag = "div"
            figure.attrib.clear()  # trafilatura drops an element whose class says "caption"
    for caption in list(tree.iter("figcaption")):
        _drop_unseen(caption)
        for block in caption.iterdescendants("div", "p", "li", "br", "h1", "h2", "h3", "h4", "h5", "h6"):
            block.text, block.tail = f" {block.text or ''}", f" {block.tail or ''}"
        said, tail = _as_text(" ".join(caption.text_content().replace(sign, "").split())), caption.tail
        said = "" if _is_hidden(caption) else said
        if said and with_table.isdisjoint(caption.iterancestors("figure", "div")):
            said = f"{sign}{said}{sign}"
        caption.clear()
        caption.tag, caption.text, caption.tail = "p", said, tail


def _mark_code(tree, signs: list[str]) -> Callable[[str], str]:
    """Put five *signs* for the blanks and line ends of code, which trafilatura drops; returns what takes them back."""
    blank, tab, line_end, indented, edge = signs
    for block in tree.xpath(".//pre[not(ancestor::pre)]"):
        _drop_unseen(block)
        for broken in block.iter("br"):
            broken.text = "\n"
        for line in block.iter("div", "li", "p"):  # a line that is an element begins and ends one
            empty = blank if all(text in ("", "\n") for text in line.itertext()) else ""
            line.text, line.tail = edge + empty + (line.text or ""), edge + (line.tail or "")
        code = _as_text(block.text_content()).replace("\xa0", " ")
        code = re.sub(f"(?:\n?{edge})+\n?", "\n", code).replace(f"{blank}\n", "\n").strip("\n")
        # The reader weighs a block by its words, so one blank stays between two of them: the last of several, or one
        # more after the end of a line whose next one is not indented.
        code = re.sub(" +(?= )", lambda blanks: blank * len(blanks[0]), code)
        code = code.replace(f"\n{blank}", indented + blank).replace("\n ", f"{indented} ").replace("\n", f"{line_end} ")
        code = blank + code[1:] if code.startswith(" ") else code
        del block[:]
        block.text = code.replace("\t", tab)
    back = {ord(blank): " ", ord(tab): "\t", ord(line_end): "\n", ord(indented): "\n"}
    return lambda text: text.replace(f"{line_end} ", "\n").translate(back)


def _keeps(text: str, alone: str) -> bool:
    """Whether *text* has every word of *alone*, in their order, blanks and signs aside.

    A line that is gone is not found by chance: its words would be taken from the lines after it, and those are then
    missing.
    """
    letters, place = "".join(filter(str.isalnum, text)), 0
    for word in re.findall(r"[^\W_]+", alone):
        found = letters.find(word, place)
        if found < 0:
            return False
        place = found + len(word)
    return True


def _page_text(html: str) -> tuple[str, str | None]:
    """The main text of a page, by trafilatura, with the formulas, the form of code and the captions it drops (#893).

    It weighs the parts of a page by their text, so what is added can cost a line that it took without. Then, or when
    the page cannot be prepared, the text is trafilatura's alone, and a second value says so. What is added stands
    beside signs meanwhile: Braille patterns that the page does not hold.
    """
    alone = trafilatura.extract(html, include_links=False, include_tables=True) or ""
    try:
        tree = trafilatura.load_html(html)
        if tree is None:
            return alone, None
        used = set(tree.text_content())
        added, *signs = [sign for sign in map(chr, range(0x2800, 0x2900)) if sign not in used][:6]
        _write_formulas(tree, added)
        _write_captions(tree, added)
        code_back = _mark_code(tree, signs)
        text = code_back(trafilatura.extract(tree, include_links=False, include_tables=True) or "")
        if _keeps(re.sub(f"{added}.*?{added}", "", text), alone):
            return text.replace(added, ""), None
    except Exception:
        logger.warning("The formulas, code and captions of a page could not be read", exc_info=True)
    return (
        alone,
        "formulas, captions and the form of code may be missing from the stored text: compare it with the page.",
    )


def _partial_text_warning(html: str, text: str) -> str | None:
    """Why *text*, taken from *html*, may be a part of the page, or None (#869).

    trafilatura keeps one block of a page. Its plainer reading keeps every paragraph, comments and menus included: on 70
    pages, three gave less than half of that, one a post cut after its first section, one an article above its readers'
    comments. So the difference is told, and that reading is never stored.
    """
    try:
        taken, found = len(text.split()), len(trafilatura.baseline(html)[1].split())
    except Exception:  # it only adds a sentence: the page is stored all the same
        logger.warning("The plainer reading of a page failed", exc_info=True)
        return "whether the text taken from this page is all of it could not be checked: compare it with the page."
    if found < _PARTIAL_MIN_WORDS or 2 * taken >= found:
        return None
    return (
        f"the text taken from this page has {taken:,} words, and a plainer reading of the page finds about {found:,} "
        "words. The others can be comments and lists around the text, or a part of the text that was not taken: "
        "compare the stored text with the page. ingest_text stores a text that you pass in."
    )


def _words(text: str) -> list[str]:
    """The words of *text* without its signs, one way of writing an accent, and no invisible place to break a word."""
    return re.findall(r"\w+", unicodedata.normalize("NFC", re.sub("[\u00ad\u200b]", "", text)))


#: The words of an article, but for its formulas and what it keeps from readers aloud: the stored text differs there.
_OWN_WORDS = (
    ".//text()[not(ancestor::script or ancestor::style or ancestor::math"
    " or ancestor::*[@aria-hidden='true'][ancestor::article])]"
)


def _left_articles_warning(html: str, text: str) -> str | None:
    """How many articles of the page *html* are not in *text*, taken from it, or None (#897).

    An article counts from 200 words on, when more than half of them are missing: a teaser has the same tag. Its words
    are looked for five at a time, so what two articles have in common, or a formula written otherwise, weighs little.
    """
    tree = trafilatura.load_html(html)
    articles = [] if tree is None else tree.xpath("//article[not(ancestor::article)]")
    # With the formulas and without them: what stands between two dollar signs can be two prices, too.
    taken = set()
    for some in (text, re.sub(r"\$[^$\n]*\$", " ", text)) if articles else ():
        stored = _words(some)
        taken.update(hash(tuple(stored[n : n + 5])) for n in range(len(stored)))
    left = 0
    for article in articles:
        own = article.xpath(_OWN_WORDS)
        words = _words(" ".join(own))
        gone = 5 * sum(hash(tuple(words[n : n + 5])) not in taken for n in range(0, len(words) - 4, 5))
        left += gone >= _PARTIAL_MIN_WORDS and 2 * gone > len(words)
    if not left:
        return None
    return (
        f"for the most part, {left} of the {len(articles)} articles on this page were not stored: compare the stored "
        "text with the page."
    )


def _no_page_warning(kind: str) -> str | None:
    """What an address gives whose content type is *kind*, when that is no page, or None (#897)."""
    if kind in ("", "text/html", *_TEXT_KINDS) or (kind.endswith("xml") and not kind.startswith("image/")):
        return None
    # A server's words, shown to a session: only what a type can be.
    known = re.fullmatch(r"(application|audio|font|image|model|text|video)/[\w.+-]{1,80}", kind)
    return f"no text was stored: this address gives {f'{kind}, not a' if known else 'no'} web page."


def ingest_url(
    conn: sqlite3.Connection,
    url: str,
    session_id: str | None = None,
    *,
    allow_less_text: bool = False,
) -> dict:
    """Fetch a web page, extract content, and ingest as chunks.

    Uses trafilatura for content extraction (strips boilerplate, extracts main content), but for a file sent as plain
    text or Markdown, which is stored as it comes, without figures or a title.
    Falls back to browser rendering when trafilatura extracts insufficient content.

    The document is stored under :func:`document_name`, in *session_id* when one is given. Its text is stored as
    ``ingest_text`` does, which deletes none; its figures are replaced, but one whose new description fails stays and
    is counted in ``figures_failed``. A page that gives less than half of the letters and digits of its current text
    changes nothing, unless *allow_less_text*: a login or consent form often answers with status 200 (#881).

    Returns ``url``, ``source_uri``, ``source_type``, ``browser_rendered``, ``figures_extracted``, ``figures_failed``,
    ``words`` of the text taken from the page, ``chunks_added`` and ``chunks_skipped``, ``revision`` and
    ``chunks_superseded`` when that text was stored, and ``title`` when a chunk was added. A ``warning`` says that the
    page has no text, that it was refused for its little text, that much less was stored than it holds, or that it also
    stands under other spellings of its address. Raises
    ValidationError for a URL that is refused or cannot be fetched.
    """
    url = url.strip(" ")
    if re.search(r"[\x00-\x1f\x7f]", url):  # urlparse passes over some, and then no userinfo would be found
        raise ValidationError("URL must hold no control characters")
    try:
        parsed = urlparse(url)
    except ValueError as e:  # an unclosed IPv6 bracket
        raise ValidationError(f"Invalid URL {without_userinfo(url)!r}: {e}") from e
    if parsed.scheme not in _ALLOWED_URL_SCHEMES:
        raise ValidationError(f"URL scheme must be http or https, got: {parsed.scheme!r}")
    if not parsed.hostname:
        raise ValidationError("URL must include a hostname")
    # The page is stored and logged under its URL without userinfo; it is fetched with all of it (#592).
    source_uri = document_name(conn, url)
    also = ""
    if others := other_spellings(conn, source_uri):
        also = (
            " This page is also stored under another spelling of its address, and that text stays as it was: "
            + ", ".join(others)
        )
    # The client floors and pins the first request and every redirect hop, so a refused hop is never sent and
    # raises ValidationError (#572); _fetch bounds the fetch's size, redirects and time (#588).
    try:
        with egress_client(floor=True, timeout=30.0) as client:
            fetched = _fetch(client, url)
    except (httpx.HTTPError, httpx.InvalidURL) as e:  # InvalidURL (a bad port, a control character) is no HTTPError
        raise ValidationError(f"Failed to fetch {source_uri}: {_USERINFO.sub(r'\1', str(e))}") from e

    html = _decoded(fetched).removeprefix("\ufeff")
    # A README or an RFC by its address is its own text (#885); a server may send a page under that type, too.
    is_pdf = html.startswith("%PDF-")
    is_text = fetched.kind in _TEXT_KINDS and not _PAGE_START.match(html) and not is_pdf
    if is_text and "\0" in html[:_BINARY_PROBE_BYTES]:
        raise ValidationError(
            f"Failed to read {source_uri}: it is sent as text and holds NUL bytes, as a binary file does"
        )
    extracted_title = left_out = None
    if is_text or is_pdf:
        text = html if is_text else ""
    else:
        text, left_out = _page_text(html)
        metadata = trafilatura.extract_metadata(html)
        if metadata and metadata.title:
            extracted_title = metadata.title
    read_html = html

    browser_rendered = False
    figures_extracted = 0
    failed: list[str] = []  # the images without a new description
    rendered_html_for_phase2: str | None = None
    rendered_base_url: str = str(fetched.url)

    less: tuple[int, int] | None = None

    def refused() -> tuple[int, int] | None:
        # A page without any text never says that its article is gone, whatever is allowed.
        return None if allow_less_text and text.strip() else less_than_stored(conn, source_uri, text)

    # Browser fallback: if trafilatura got insufficient content, try rendering
    if len(text.strip()) < _BROWSER_FALLBACK_MIN_CHARS and not is_text and not is_pdf:
        browser_config = _get_browser_config(conn)
        if browser_config:
            render_result = _render_with_browser(url, browser_config)
            if render_result:
                try:
                    rendered_text, rendered_left_out = _page_text(render_result["html"])
                    meta2 = trafilatura.extract_metadata(render_result["html"])
                    if meta2 and meta2.title and not extracted_title:
                        extracted_title = meta2.title
                    # Only use rendered content if it's actually better
                    if len(rendered_text.strip()) > len(text.strip()):
                        text, read_html, left_out = rendered_text, render_result["html"], rendered_left_out
                        browser_rendered = True

                    # Capture rendered HTML for Phase 2 image extraction (#131).
                    # Intentionally unconditional: the rendered DOM may contain
                    # JS-injected images even when the rendered *text* was not
                    # better than static (browser_rendered stays False).
                    rendered_html_for_phase2 = render_result["html"]
                    # Use browser's final URL for resolving relative <img src>
                    # (may differ from the fetched URL after client-side nav).
                    final = render_result.get("final_url") or ""
                    if final and urlparse(final).scheme in ("http", "https"):
                        rendered_base_url = final
                    else:
                        rendered_base_url = str(fetched.url)

                    # Extract figures from screenshot (isolated from text ingest)
                    screenshot = render_result.get("screenshot_path")
                    less = refused()
                    if screenshot and screenshot.exists() and not less:
                        try:
                            figures_extracted = _extract_web_figures(conn, source_uri, screenshot, failed)
                        except Exception:
                            logger.warning(
                                "Figure extraction failed for %s",
                                source_uri,
                                exc_info=True,
                            )
                            figures_extracted = 0

                    # Extract per-element captures (Phase 3, #132)
                    element_captures = render_result.get("element_captures")
                    if element_captures is not None and not less:
                        try:
                            figures_extracted += _extract_element_captures(conn, source_uri, element_captures, failed)
                        except Exception:
                            logger.warning(
                                "Element capture extraction failed for %s",
                                source_uri,
                                exc_info=True,
                            )
                finally:
                    tmpdir = render_result.get("tmpdir")
                    if tmpdir:
                        shutil.rmtree(tmpdir, ignore_errors=True)

    if rendered_html_for_phase2 is None:  # else weighed above: figures were replaced by that answer, so it stands
        less = refused()
    # Before the text is stored.
    said = [_broken_text_warning(text)] if text.strip() and not less else []
    if said and not is_text:  # a text file is stored whole
        said += [left_out, _partial_text_warning(read_html, text), _left_articles_warning(read_html, text)]
    warning = " ".join(filter(None, said))

    # Extract inline images from HTML.
    # Phase 1: always parse static HTML.
    # Phase 2 (#131): when browser fallback fired, also parse rendered DOM.
    extra_sources: list[tuple[str, str]] | None = None
    if rendered_html_for_phase2 is not None:
        extra_sources = [(rendered_html_for_phase2, rendered_base_url)]

    try:
        if not less and not is_text:  # its images are the page's figures only when its text is the page's
            figures_extracted += _extract_html_images(
                conn,
                html,
                source_url=source_uri,
                base_url=str(fetched.url),
                extra_html_sources=extra_sources,
                failed=failed,
            )
    except Exception:
        logger.warning("Inline image extraction failed for %s", source_uri, exc_info=True)

    _base_result: dict = {
        "url": url,
        "source_uri": source_uri,
        "source_type": "web",
        "browser_rendered": browser_rendered,
        "figures_extracted": figures_extracted,
        "figures_failed": len(failed),
        "words": len(text.split()),
    }

    if not text.strip():
        warning = "the page's text was not stored: no text was found in this page."
        if rendered_html_for_phase2 is None and not is_text:
            warning += " A page that builds its text with a script needs browser rendering."
        if is_pdf:
            warning = "no text was stored: this address gives a PDF, not a web page: download it and ingest the file."
        elif not _PAGE_START.match(html) and (no_page := _no_page_warning(fetched.kind)):
            warning = no_page
        if stored_letters(conn, source_uri):
            warning += " The text stored from it earlier stays."
        return {**_base_result, "chunks_added": 0, "chunks_skipped": 0, "warning": warning + also}

    if less:
        warning = (
            f"nothing was changed: this page now gives {less[0]:,} letters and digits, less than half of the "
            f"{less[1]:,} stored from it, so the text stored earlier stays. It may have answered with a login or "
            "consent form, or a notice. If the shorter text is right, ingest it again with allow_less_text "
            "(knowledge-base-ingest ingest-url --allow-less-text)."
        )
        return {**_base_result, "chunks_added": 0, "chunks_skipped": 0, "warning": warning + also}

    stored = ingest_text(
        conn,
        text,
        source_uri=source_uri,
        source_type="web",
        session_id=session_id,
        metadata={"title": extracted_title} if extracted_title else None,
    )
    if is_text:  # stored now; an earlier answer of this address may have been a page with figures
        try:
            _replace_figures(conn, source_uri, (0, None), [])
        except sqlite3.Error:  # not raised: a failed ingest stored nothing
            logger.warning("Removing the earlier figures failed for %s", source_uri, exc_info=True)
            left = (
                "the text was stored, but the figures of the page that was at this address before could not be "
                "removed: ingest it again to remove them."
            )
            warning = f"{warning} {left}".strip()
    warning = (warning + also).strip()
    answer = {**_base_result, **stored} | ({"warning": warning} if warning else {})
    return answer | ({"title": extracted_title} if stored["chunks_added"] else {})
