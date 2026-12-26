"""A private key as one block: from its BEGIN marker to its END marker, or to the last full line that follows when the
text is cut short.

A port of memory-engine's ``redact/pem.rs`` (memory-engine#1319); ``docs/reference/redaction.md`` there, "Private keys",
states the rule. Every stretch of text is read once.
"""

from __future__ import annotations

import regex

__all__ = ["detect"]

#: The shortest run that counts as a line of a key's body between its two markers.
_LINE = 16
#: The shortest that does without an END marker: a full line of a key is 64.
_FULL = 40
#: The most characters between two lines of a cut key: a break, a prefix, an escape.
_GAP = 16

_MARKER = regex.compile("-----(BEGIN|END) ([A-Za-z0-9 ]{1,64})-----")
_RUN = regex.compile("[A-Za-z0-9+/=]+")


def detect(text: str) -> list[tuple[int, int]]:
    """The private keys of ``text``, in order."""
    markers = [(m.start(), m.end(), m[1] == "BEGIN", "PRIVATE KEY" in m[2]) for m in _MARKER.finditer(text)]
    keys = []
    for i, (start, end, begin, private) in enumerate(markers):
        if not (begin and private):
            continue
        after = markers[i + 1] if i + 1 < len(markers) else None
        if after and after[3] and not after[2]:
            if _is_body(text, end, after[0]):
                keys.append((start, after[1]))
        elif (cut := _cut(text, end, after[0] if after else len(text))) is not None:
            keys.append((start, cut))
    return keys


def _is_body(text: str, start: int, end: int) -> bool:
    """Whether lines of base64 are at least half of what stands between a key's markers: prose or code that names both
    of them is no key."""
    lines = sum(len(m[0]) for m in _RUN.finditer(text, start, end) if len(m[0]) >= _LINE)
    return lines > 0 and lines * 2 >= end - start


def _cut(text: str, start: int, end: int) -> int | None:
    """Where the full lines after a BEGIN marker without its END marker end.

    A link before a line means that the marker was only named.
    """
    last = None
    for m in _RUN.finditer(text, start, end):
        since = start if last is None else last
        # Up to the run's end: a link's slashes are characters of the run.
        if m.start() - since > _GAP or text.find("://", since, m.end()) >= 0:
            break
        if len(m[0]) >= _FULL:
            last = m.end()
    return last
