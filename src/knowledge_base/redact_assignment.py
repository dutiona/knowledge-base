"""The value given to a password or token name: memory-engine's ``password-assignment`` rule, ported (#720).

The rule in words, its measured rate and what it leaves out by choice are on memory-engine's page
(``docs/reference/redaction.md``, "Password assignments"); the shared fixture's ``assign-`` cases pin its clauses.
Digits, letter case and the characters of a name are ASCII there, so nothing here uses ``\\w``, ``\\s``,
``str.isdigit`` or ``str.lower``, which are Unicode's.
"""

from __future__ import annotations

from typing import Literal, NamedTuple

import regex

__all__ = ["detect", "is_secret_member"]

#: A longer value is not read: it bounds every scan, so ``password=password=…`` stays linear.
_MAX_VALUE = 512
#: How far a scan reads: the longest value, and what may be cut from its end.
_MAX_SCAN = _MAX_VALUE + 8

#: Any of these where a word starts makes the value a placeholder; ``redacted`` keeps every rule's own out.
_PLACEHOLDER = regex.compile("(?<![a-z])(?:your|votre|change|example|exemple|placeholder|replace|todo|redacted)")
#: A value that is one of these says what the value is, or that there is none.
_NOT_A_VALUE = frozenset(
    [
        "true",
        "false",
        "null",
        "none",
        "undefined",
        "required",
        "optional",
        "string",
        "text",
        "boolean",
        "number",
        "integer",
        "unknown",
        "hidden",
        "disabled",
        "enabled",
        "empty",
        "prompt",
        "sha256",
        "sha512",
        "bcrypt",
        "scrypt",
        "argon2id",
        "pbkdf2",
    ]
)
#: A value that names a key itself: a variable, a label, a path to the secret.
_KEYS_IN_VALUE = ("passw", "secret", "token", "de passe")

_Name = Literal["password", "passphrase", "pass", "token"]


class _Form(NamedTuple):
    """How a value is written after its name; none of these is a bare value."""

    env: bool = False  # NAME=value: an upper-case name and nothing around the ``=``
    quoted: bool = False
    flag: bool = False  # --name value, or --name=value


_ASCII_LOWER = {c: c + 32 for c in range(ord("A"), ord("Z") + 1)}
_NAME = regex.compile(r"[A-Za-z0-9_\-]+")
#: ``API`` in ``APIToken``, a lower-case word with at most one upper-case letter before it, or digits.
_WORD = regex.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|[0-9]+")
#: One or two whole runs of letters before a name, each a space away.
_WORDS_BEFORE = regex.compile(r"(?:(?<![A-Za-z])([A-Za-z]+) )?(?<![A-Za-z])([A-Za-z]+) \Z")
_BLANKS = "[ \t\u00a0\u202f]*+"
#: What closes the name, blanks, then a separator or, for a flag, none.
_SEPARATOR = regex.compile(rf"([\\\"'`*\]]*+)({_BLANKS})(:=|=>|=(?!=)|:(?!:)|(?!==|::))")
#: Markdown's ``**Password:** value``, blanks, then an opening quote and its escapes.
_OPENING = regex.compile(rf"(?:\*\*(?=[ \t]))?{_BLANKS}(\\*+)([\"'`]?)")
_UNQUOTED = regex.compile(rf"[^\p{{White_Space}}\"'`\\]{{0,{_MAX_SCAN + 1}}}+")
_DELIMITER = regex.compile("[,;&|]")
#: The next assignment of a list, ``name=`` or ``User Id:``, read in the 40 characters after a delimiter.
_ASSIGNMENT = regex.compile(r"[ \t]*+[A-Za-z_][A-Za-z0-9_\-. ]*+[=:]")
_CLOSING = regex.compile(r"(?<!\\)\\*+[\"'`\n]")

_WHITE_SPACE = regex.compile(r"\p{White_Space}")
_ESCAPED_WHITE_SPACE = regex.compile(r"\\[nrt]")
_LETTER = regex.compile(r"[A-Za-z]|[^\x00-\x7f\p{White_Space}]")
_LETTERS = regex.compile(r"(?:[A-Za-z]|[^\x00-\x7f\p{White_Space}])++")
_DIGIT = regex.compile("[0-9]")
_DIGITS = regex.compile("[0-9]+")
_SYMBOL = regex.compile(r"[!@#$%^&*+?~]")
_REFERENCE = regex.compile(r"[$%<{\[(/]|\.\.?/|~/|[A-Za-z][A-Za-z0-9+.\-]*+://|[a-z]{2,}+:\P{White_Space}")
_HEAD = regex.compile("[a-z0-9-]*")
_IDENTIFIER = regex.compile("(?=[A-Za-z0-9]*_)[A-Za-z0-9_]+")
#: Lower-case words with at most three digits at their ends, joined: ``auth-token-2``, ``color.accent.500``.
_COMPOUND = regex.compile(r"[a-z]*+[0-9]{0,3}+(?:[-._][a-z]*+[0-9]{0,3}+)++")


def detect(text: str) -> list[tuple[int, int]]:
    """The value spans of the text's password and token assignments, in order."""
    found: list[tuple[int, int]] = []
    for run in _NAME.finditer(text):
        start, end = run.span()
        if found and start < found[-1][1]:
            continue
        name = _classify(text, start, end)
        if name is None:
            continue
        value = _value(text, start, end)
        if value is not None and _is_secret(text[value[0] : value[1]], name, value[2]):
            found.append(value[:2])
    return found


def is_secret_member(key: str, value: str) -> bool:
    """Whether a JSON string under *key* is a password or a token: *value* read as a quoted value."""
    start = len(key)
    while start and _NAME.match(key[start - 1]):
        start -= 1
    name = _classify(key, start, len(key))
    return name is not None and _is_secret(value, name, _Form(quoted=True))


def _classify(text: str, start: int, end: int) -> _Name | None:
    """The name ``text[start:end]``, read by its last word; a placeholder's rule is no name."""
    if text.endswith("[REDACTED:", 0, start):
        return None
    words = [w.translate(_ASCII_LOWER) for w in _WORD.findall(text, start, end)]
    while words and _DIGIT.match(words[-1]):
        words.pop()
    if not words:
        return None
    last = words[-1]
    if last == "passphrase":
        return "passphrase"
    if last in ("pwd", "mdp") or last.endswith(("password", "passwd")):
        return "password"
    if last in ("pass", "sshpass"):
        return "pass"
    if last in ("token", "secret", "apikey"):
        return "token"
    if last == "key" and _before(text, start, end, words, 1) in (["api"], ["secret"], ["access"]):
        return "token"
    if last == "passe" and _before(text, start, end, words, 2) == ["mot", "de"]:
        return "password"
    return None


def _before(text: str, start: int, end: int, words: list[str], count: int) -> list[str]:
    """The *count* words before a run's last one: the run's own, then those one space before it."""
    if len(words) <= count and text[start] not in "_-":
        outside = _WORDS_BEFORE.search(text, max(0, start - 64), start)
        if outside:
            words = [w.translate(_ASCII_LOWER) for w in outside.groups() if w] + words
    return words[-count - 1 : -1]


def _value(text: str, start: int, end: int) -> tuple[int, int, _Form] | None:
    """The span and form of the value assigned to the name ``text[start:end]``, if one is."""
    separator = _SEPARATOR.match(text, end)
    if separator is None:
        return None
    closers, blanks, sign = separator.groups()
    flag = text.startswith("--", start)
    if not sign and not (flag and blanks and not closers):
        return None
    opening = _OPENING.match(text, separator.end())
    if opening is None:  # it can match nothing at all
        return None
    escapes, quote = opening.groups()
    env = (
        sign == "="
        and not closers
        and not blanks
        and opening.start(1) == separator.end()
        and not any("a" <= c <= "z" for c in text[start:end])
    )
    if quote not in ("'", '"') and ('"' in closers or "'" in closers):
        return None  # `"password": 864000`: JSON, where only a string is text
    if quote:
        first = opening.end()
        last = _closing_quote(text, first, quote, len(escapes))
        quoted = quote != "`"
        if last is None or (env and not quoted):  # after an environment name, a command's output
            return None
        return first, last, _Form(env=env, quoted=quoted)
    first = opening.start(1)
    last = _unquoted_end(text, first)
    return None if last is None else (first, last, _Form(env=env, flag=flag))


def _closing_quote(text: str, first: int, quote: str, escapes: int) -> int | None:
    """The start of the closing quote's escape: the same quote after as many backslashes.

    The value may end in backslashes of its own, which that level of quoting doubles.
    """
    for mark in _CLOSING.finditer(text, first, first + _MAX_SCAN + escapes):
        if mark[0][-1] == "\n":
            return None
        if mark[0][-1] == quote and (len(mark[0]) - 1) % (2 * (escapes + 1)) == escapes:
            return mark.end() - 1 - escapes
    return None


def _unquoted_end(text: str, first: int) -> int | None:
    """Where an unquoted value ends: at white space, a quote or a backslash, or before the next assignment.

    A run longer than the scan is no value.
    """
    run = _UNQUOTED.match(text, first)
    last = run.end() if run else first
    for mark in _DELIMITER.finditer(text, first, last):
        if _ASSIGNMENT.match(text, mark.end(), mark.end() + 40):
            last = mark.start()
            break
    if last - first > _MAX_SCAN:
        return None
    return first + len(text[first:last].rstrip(",;.:)}]*>|"))


def _is_secret(v: str, name: _Name, form: _Form) -> bool:
    """Whether *v*, given to a *name* in a *form*, is a literal secret. In doubt it is not.

    A redacted variable name or sentence loses the text's meaning.
    """
    env, quoted, flag = form
    password = name in ("password", "passphrase") or (name == "pass" and env)
    if not 4 <= len(v) <= _MAX_VALUE:
        return False
    low = v.translate(_ASCII_LOWER)
    digit = _DIGIT.search(v) is not None
    letter = _LETTER.search(v) is not None
    symbol = _SYMBOL.search(v) is not None
    if not (digit or letter) or len(set(low)) <= 2 or _REFERENCE.match(v) or _says_what_it_is(low):
        return False
    if any(k in low for k in _KEYS_IN_VALUE) and not (digit and (quoted or (symbol and password))):
        return False
    if _WHITE_SPACE.search(v) or (quoted and _ESCAPED_WHITE_SPACE.search(v)):
        return quoted and password and (env or name == "passphrase")
    if _DIGITS.fullmatch(v):
        return password and len(v) >= 6
    if not quoted and (any(c in v for c in "([<") or (not env and v[0] in "&*!@~-=:|?>")):
        return False  # code
    identifier = _IDENTIFIER.fullmatch(v) is not None
    compound = _COMPOUND.fullmatch(v) is not None
    if not password:
        return letter and digit and len(v) >= 8 and not identifier and not compound
    if env:
        return True
    if quoted:
        return digit or symbol or _LETTERS.fullmatch(v) is not None
    doubtful = identifier or (compound and ("." in v or _DIGIT.match(v) is not None))
    return len(v) >= 6 and letter and (digit or symbol) and (flag or not doubtful)


def _says_what_it_is(low: str) -> bool:
    """A placeholder, an ellipsis, a type, a state or an algorithm."""
    head = _HEAD.match(low)
    return (
        low.endswith(("...", "…"))
        or (head is not None and head[0].replace("-", "") in _NOT_A_VALUE)
        or _PLACEHOLDER.search(low) is not None
    )
