"""The redaction engine against the cases it shares with memory-engine.

``tests/fixtures/redaction-cases.jsonl`` is carried byte for byte by dutiona/knowledge-base and
dutiona/memory-engine (memory-engine#1024). Its outputs were produced by memory-engine's own code at
97c8e77 (``crates/memory-engine/src/bootstrap/redact.rs``) with Michaël's rulings of 2026-11-17 applied: no
email detector, the ADR-0020 machine-token detector first, and links exempt from every rule but
url-credential. memory-engine#1024 then added sixteen provider prefixes (the ``new-prefix-`` cases) and made
SendGrid's ``SG.`` and ``eyJ`` need a dot past the prefix. Only ``url-authority-ends-at-multibyte-space`` is
written by hand: memory-engine panics on it.
The ``json-`` cases (memory-engine's ``test(redact): share JSON-key hex cases with knowledge-base``, for #626, and its
key-redaction cases, for #652) hold JSON documents: each is also its own one-pass text output, and the JSON walk must
turn its input into its output too. Keys that redact to one text cannot be such a case (one text pass leaves two equal
keys where the walk renames the later one), so each repository tests them itself.
Change the file only through a linked pair of PRs, memory-engine first, both quoting the same ``sha256sum``.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import time
from pathlib import Path

import pytest

from knowledge_base.redact import TOKEN_SHAPE, redact, redact_json, scrub, scrub_quoted

FIXTURE = Path(__file__).parent / "fixtures" / "redaction-cases.jsonl"
FIXTURE_SHA256 = "319ff3ed78b94384ac5cb6d94e0675652d5b4e627fe0b75fdcabb7cb0a871f25"
_LINES = FIXTURE.read_text(encoding="utf-8").split("\n")
HEADER = json.loads(_LINES[0])
STORED = [json.loads(line) for line in _LINES[1:] if line]
#: A line that a secret scanner reads a token in holds its strings in pieces: the cases are the joined ones.
CASES = [{**c, "input": "".join(c["input"]), "output": "".join(c["output"])} for c in STORED]
_PIECE = 8
# Example shapes built at run time, so no token literal is committed.
AWS_KEY = "AKIA" + "IOSFODNN7EXAMPLE"
GITHUB_TOKEN = "ghp_" + "0123456789abcdefghij" * 2
OPENAI_KEY = "sk-" + "abcdefghijklmnopqrstuvwxyz0123"
_SHORT = {'"': '\\"', "\\": "\\\\", "\b": "\\b", "\f": "\\f", "\n": "\\n", "\r": "\\r", "\t": "\\t"}


def _string(value: str, *, hide: bool) -> str:
    """JSON string as both serializers write it; ``hide`` escapes ``@`` and each ASCII-alphanumeric run's first char."""
    out = []
    for i, c in enumerate(value):
        prev = value[i - 1] if i else ""
        starts_run = c.isascii() and c.isalnum() and not (prev.isascii() and prev.isalnum())
        if c in _SHORT:
            out.append(_SHORT[c])
        elif ord(c) < 0x20 or (hide and (c == "@" or starts_run)):
            out.append(f"\\u{ord(c):04x}")
        else:
            out.append(c)
    return '"' + "".join(out) + '"'


def _text(value: str | list[str]) -> str:
    """A case's string, whole or in pieces, as it is stored."""
    if isinstance(value, str):
        return _string(value, hide=True)
    whole = "".join(value)
    return "[" + ",".join(_string(whole[i : i + _PIECE], hide=True) for i in range(0, len(whole), _PIECE)) + "]"


def encode_line(case: dict) -> str:
    """One stored line in its canonical form (the header when ``case`` has only ``about``)."""
    if set(case) == {"about"}:
        return '{"about":' + _string(case["about"], hide=False) + "}"
    rules = ",".join(_string(r, hide=False) for r in case["rules"])
    return (
        f'{{"name":{_string(case["name"], hide=False)},"input":{_text(case["input"])},'
        f'"output":{_text(case["output"])},"rules":[{rules}]}}'
    )


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_redact_matches_the_shared_case(case):
    assert redact(case["input"]) == (case["output"], case["rules"])


def test_fixture_is_the_pinned_one():
    digest = hashlib.sha256(FIXTURE.read_bytes()).hexdigest()
    assert digest == FIXTURE_SHA256, (
        "the fixture changed: that is a linked PR pair, memory-engine first, then this repo"
    )


def test_fixture_is_canonical():
    names = [c["name"] for c in CASES]
    assert len(names) == len(set(names))
    assert all(re.fullmatch(r"[a-z0-9]+(?:[-.][a-z0-9]+)*", n) for n in names)
    expected = "\n".join([encode_line(HEADER), *(encode_line(c) for c in STORED)]) + "\n"
    assert FIXTURE.read_text(encoding="utf-8") == expected


def test_fixture_holds_no_secret():
    for line in _LINES:
        assert scrub(line) == line


def test_no_email_case_and_no_email_rule():
    """Owner ruling, 2026-11-17: an email address is not a secret."""
    assert not any("@" in c["input"] and "://" not in c["input"] for c in CASES)
    for text in ("contact craig@example.com please", '{"email":"a@b.com"}', f"aws {AWS_KEY} and a@b.com"):
        out, rules = redact(text)
        assert "@b.com" in out or "@example.com" in out
        assert "email" not in rules


def test_url_authority_ending_at_a_multibyte_space_does_not_crash():
    for space in (" ", "　"):
        out, rules = redact(f"see https://u:pw@example.com{space}more https://v:pw2@example.org")
        assert rules == ["connection-string-password", "connection-string-password"]
        assert "pw" not in out.replace("[REDACTED:connection-string-password]", "")


JSON_CASES = [c for c in CASES if c["name"].startswith("json-")]


@pytest.mark.parametrize("case", JSON_CASES, ids=[c["name"] for c in JSON_CASES])
def test_the_json_walk_matches_the_shared_json_cases(case):
    assert redact_json(json.loads(case["input"])) == json.loads(case["output"])


HEX = "0123456789abcdef" * 2
HEX_PLACEHOLDER = "[REDACTED:hex-secret]"


@pytest.mark.parametrize(
    ("key", "redacted"),
    [
        ("api_key", True),
        ("access-token", True),
        ("X-Api-Key", True),
        ("secret", True),
        ("client_secret_v2", True),
        ("clé_token", True),
        ("sha", False),
        ("commit", False),
        ("monkey", False),
        ("keyboard", False),
        ("tokené", False),
        ("api_key:", False),
    ],
)
def test_a_hex_value_is_redacted_when_its_key_is_a_context_word(key, redacted):
    """memory-engine's rule (decision 11 of its plan #1103): the key's last word, split on `_`, holds a context key."""
    assert redact_json({key: HEX}) == {key: HEX_PLACEHOLDER if redacted else HEX}


def test_the_key_rule_reads_no_array_element_and_only_its_own_member():
    assert redact_json({"api_key": [HEX]}) == {"api_key": [HEX]}
    assert redact_json({"api_key": {"v": HEX}}) == {"api_key": {"v": HEX}}
    assert redact_json({"auth": {"token": HEX}}) == {"auth": {"token": HEX_PLACEHOLDER}}


def test_the_key_rule_needs_a_whole_hex_value():
    # `auth` is a context word of the hex rule alone; `api_key` would name a token (#720).
    assert redact_json({"auth": HEX[:31]}) == {"auth": HEX[:31]}
    assert redact_json({"auth": HEX + " rotated"}) == {"auth": HEX + " rotated"}


@pytest.mark.parametrize("key", ["dbPassword", "X-Api-Key", "mot de passe", "PGPASSWORD", "password_2", "mdp"])
def test_a_metadata_key_names_its_password(key):
    """#720: a member's key is the name, its string a quoted value; no other shape under it is read."""
    assert redact_json({key: "Zx9kkLm2"}) == {key: "[REDACTED:password-assignment]"}
    assert redact_json({key: ["Zx9kkLm2"], "note": "Zx9kkLm2"}) == {key: ["Zx9kkLm2"], "note": "Zx9kkLm2"}
    assert redact_json({key: 86400000}) == {key: 86400000}


def test_a_password_name_reads_what_the_leaf_left():
    assert redact_json({"password": "kept-1"}, lambda _: "[REDACTED:denylist]-1") == {
        "password": "[REDACTED:denylist]-1"
    }


def test_the_key_rule_runs_before_a_custom_leaf():
    seen: list[str] = []

    def leaf(value: str) -> str:
        seen.append(value)
        return value

    assert redact_json({"api_key": HEX, "url": "https://example.test/a"}, leaf) == {
        "api_key": HEX_PLACEHOLDER,
        "url": "https://example.test/a",
    }
    assert seen == ["https://example.test/a"]
    assert redact_json({AWS_KEY: "x"}, leaf) == {"[REDACTED:aws-access-key]": "x"}  # a key never reaches the leaf
    assert seen == ["https://example.test/a", "x"]


def test_redact_json_redacts_keys_and_keeps_every_member():
    """memory-engine's ``scrub_json_redacts_keys_and_keeps_every_member``, without its denylist (#652).

    Keys that redact to one text keep every member, the later ones in key order renamed ``~1``, ``~2``: the two AWS
    keys are inserted against key order, so only the order of the keys gives ``AWS_KEY`` the bare placeholder.
    """
    other = "AKIA" + "IOSFODNN7EXAMPLF"
    value = {GITHUB_TOKEN: 1, other: 4, AWS_KEY: 3, "plain": {AWS_KEY: 5}}
    assert redact_json(value) == {
        "[REDACTED:aws-access-key]": 3,
        "[REDACTED:aws-access-key]~1": 4,
        "[REDACTED:github-pat]": 1,
        "plain": {"[REDACTED:aws-access-key]": 5},
    }


def test_a_renamed_key_never_takes_a_literal_key_s_name():
    """Literal placeholder keys collide too; the expected value is memory-engine's own ``scrub_json`` output."""
    p = "[REDACTED:aws-access-key]"
    value = {AWS_KEY: 1, "AKIA" + "IOSFODNN7EXAMPLF": 4, p: 2, f"{p}~1": 3}
    assert redact_json(value) == {p: 1, f"{p}~1": 4, f"{p}~2": 2, f"{p}~1~1": 3}


def test_redact_json_keeps_clean_keys_and_non_strings():
    value = {
        "description": f"leaked {AWS_KEY} here",
        "nested": {"note": f"token {GITHUB_TOKEN}"},
        "list": [OPENAI_KEY, "harmless"],
        "count": 7,
        "flag": True,
    }
    out = redact_json(value)
    assert set(out) == set(value)
    assert "AKIA" not in json.dumps(out)
    assert out["list"][1] == "harmless"
    assert out["count"] == 7
    assert out["flag"] is True
    clean = {"a": "nothing secret", "b": [1, 2, 3]}
    assert redact_json(clean) == clean


def test_scrub_reaches_the_fixpoint_one_pass_misses():
    text = "api_key=a3f1b2c4d5e6f7a8b9c0d1e2f3a4b5c6qWeRtYuIoPaSdFgHjKl9876"
    once, _ = redact(text)
    assert once != scrub(text)
    assert scrub(text) == "api_key=[REDACTED:hex-secret][REDACTED:high-entropy]"
    assert scrub(scrub(text)) == scrub(text)


def test_token_shape_is_the_adr_shape():
    assert re.fullmatch(TOKEN_SHAPE, "me_" + "0" * 32)
    assert not re.fullmatch(TOKEN_SHAPE, "me_types")


#: The smaller size the linearity check reads. N + 2N is less scrub work than the single 2 MiB run it replaces.
_SMALL = 2**19
#: t(2N)/t(N) = 2 + 2Q/(Q+L) for a quadratic term Q and a linear one L at N, so this bound fires exactly when Q > L.
#: Measured: linear shapes 1.72-2.30 over 42 pairs (idle, and 40 competing loops on one core); the #592 regression,
#: run at this N from the pre-fix module, 3.52; a pure quadratic double 3.85+.
_MAX_GROWTH = 2.8


def _marker(which: str) -> str:
    return f"-----{which} RSA PRIVATE " + "KEY-----"


_HOSTILE = {  # the hostile shapes, each a builder of n bytes; the ids are the contract
    "jwt-prefix": lambda n: "=eyJ" * (n // 4),
    "url-authority": lambda n: "://u:p@" * (n // 7),
    "hex-context": lambda n: "token=a3f1b2c4d5e6f7a8b9c0d1e2f3a4b5c6 " * (n // 39),
    "pem-line": lambda n: "-----BEGIN " * (n // 11),
    # One marker and as many lines as fit, then markers alone, each stretch between two read once (#742).
    "pem-cut": lambda n: _marker("BEGIN") + ("\n" + "aB3" * 20) * (n // 61),
    "pem-begins": lambda n: (_marker("BEGIN") + "\n") * (n // 32),
    "hex-words": lambda n: "_a3f1b2c4d5e6f7a8b9c0d1e2f3a4b5c6" * (n // 33),
    # One word, one underscore: a copied context-word tail made this quadratic (15 s at 8 MiB, now 0.6 s).
    "one-long-word": lambda n: "_" + ("g" + "0" * 32) * (n // 33),
    "interleaved": lambda n: ("me_" + "0" * 32 + " Ab3dE5fG7hI9jK1lM2nO ") * (n // 57),
    "assignment-run": lambda n: "password=" * (n // 9),
    "open-quotes": lambda n: 'password="' * (n // 10),
    # The opening escapes set how far the closing quote is looked for, over a run that never closes (#720).
    "escape-run": lambda n: "password=" + "\\" * (n // 2) + '"' + "\\" * (n // 2) + "x",
    "one-long-name": lambda n: "a-" * (n // 2) + "password: hunter2",
}


def _cpu_seconds(run, text: str) -> float:
    started = time.process_time()
    run(text)
    return time.process_time() - started


def _assert_linear(run, make, *, small: int = _SMALL, runs: int = 1) -> None:
    """Assert *run* over *make*'s shape grows about linearly: t(2N)/t(N) < ``_MAX_GROWTH``.

    A ratio of the same work at two sizes is a property of the algorithm; the absolute bound this replaces was a
    property of the runner (8.2 s against 6 s on a shared runner, #664). CPU time keeps a noisy neighbour's
    descheduling out, and each shape is built outside the clock. A shape read in a few milliseconds needs the fastest
    of several *runs*: one run of it measures the machine's load as much as the work. A busy machine slows single runs
    of any shape, so one over the limit is looked at twice more, and then judged by the fastest times of the three.
    """
    short, long = make(small), make(small * 2)

    def look() -> list[tuple[float, float]]:
        return [(_cpu_seconds(run, short), _cpu_seconds(run, long)) for _ in range(runs)]

    def growth(pairs: list[tuple[float, float]]) -> float:
        t_small, t_large = (min(times) for times in zip(*pairs, strict=True))
        return t_large / max(t_small, 1e-6)

    pairs = look()
    if growth(pairs) >= _MAX_GROWTH:
        pairs += look() + look()
    ratio = growth(pairs)
    assert ratio < _MAX_GROWTH, f"t(2N)/t(N) = {ratio:.2f} at N = {small} bytes: a linear pass doubles"


def _rescan(text: str) -> None:
    """A deliberately quadratic detector: one full scan per character."""
    for _ in range(len(text)):
        text.count("x")


scrub("warm")  # the regex module builds its caches lazily; one warm-up keeps them out of the first timed run


@pytest.mark.parametrize("make", list(_HOSTILE.values()), ids=list(_HOSTILE))
def test_redaction_is_linear_on_hostile_input(make):
    """The ids are #664's contract: ``[url-authority]`` was the shape that failed on a shared runner."""
    _assert_linear(scrub, make)


def test_quoted_text_is_read_in_linear_time():
    """A log line is a caller's text: a run of backslashes once cost its square, 8.5 s for 20,000 (#742).

    The size stays small because the old pattern needs a hundred times longer, so the fastest of 20 runs counts.
    """
    _assert_linear(scrub_quoted, lambda n: "\\" * n + " not found", small=2**11, runs=20)


def test_the_linearity_check_rejects_a_quadratic_shape():
    """The check is the deliverable: a quadratic detector must raise, not merely be slow, at each of the three looks."""
    sizes = []

    def rescan(text: str) -> None:
        sizes.append(len(text))
        _rescan(text)

    with pytest.raises(AssertionError, match=r"t\(2N\)/t\(N\)"):
        _assert_linear(rescan, lambda n: "x" * n, small=2**13)
    assert sizes == [2**13, 2**14] * 3


@pytest.mark.parametrize(
    ("runs", "seconds", "linear"),
    [
        (1, [1.0, 2.0], True),
        (1, [1.0, 3.0, 1.0, 2.0, 1.0, 3.0], True),
        (1, [1.0, 3.0, 1.0, 3.0, 1.0, 2.0], True),
        (1, [1.0, 3.0] * 3, False),
        # A quadratic shape: a slow small run beside a fast large one does not make it linear.
        (1, [1.0, 4.0, 1.2, 2.7, 0.7, 2.7], False),
        (2, [1.0, 3.0, 1.0, 2.0], True),
        (2, [1.0, 3.0] * 5 + [1.0, 2.0], True),
    ],
    ids=["at once", "the second look", "the third", "never", "a slow small run", "two runs", "two runs, three looks"],
)
def test_a_shape_over_the_limit_is_looked_at_again(monkeypatch, runs, seconds, linear):
    """#891: a busy machine can make one run of a linear shape look slow."""
    left = list(seconds)
    monkeypatch.setattr(f"{__name__}._cpu_seconds", lambda _run, _text: left.pop(0))
    with contextlib.nullcontext() if linear else pytest.raises(AssertionError):
        _assert_linear(scrub, lambda n: "x" * n, small=1, runs=runs)
    assert left == []


def test_a_text_is_read_between_its_neighbours():
    """#592: a fragment no rule matches alone, or a secret whose context word precedes it, is redacted in context."""
    from knowledge_base.redact import redact_in_context

    token = "ghp_" + "Zq7Xw3Rt9Lp2Vb6Nm4Kc8Hd1Fs5Gj0Ay"
    assert redact_in_context("see " + token[:12], [("", token[12:] + " end")]) == (
        "see [REDACTED:github-pat]",
        ["github-pat"],
    )
    hexed = "0123456789abcdef" * 2
    assert redact_in_context(hexed + " ok", [("the api_key=", "")]) == ("[REDACTED:hex-secret] ok", ["hex-secret"])
    assert redact_in_context("hunter2 ok", [("the password: ", "")]) == (
        "[REDACTED:password-assignment] ok",
        ["password-assignment"],
    )
    assert redact_in_context("plain words", [("before ", " after")]) == ("plain words", [])
    # A row two revisions share: each context finds its own continuation's secret.
    assert (
        redact_in_context("tail " + token[:12], [("", "x plain"), ("", token[12:])])[0] == "tail [REDACTED:github-pat]"
    )


def test_a_glued_token_settles_with_its_link_intact() -> None:
    """A glued token's placeholder stands where the link's scheme was: it keeps the link, so a
    second pass leaves the link's content alone and ``scrub`` settles where one pass did."""
    ghp = "ghp_" + "Ex4mpleTok3nBody0123456789abcdefABCD"
    for glued, rule in [("AKIA" + "IOSFODNN7EXAMPLE" + "https", "aws-access-key"), (ghp + "/https", "github-pat")]:
        text = f"key {glued}://example.com/x?k={ghp} end"
        want = f"key [REDACTED:{rule}]://example.com/x?k={ghp} end"
        assert redact(text)[0] == want
        assert scrub(text) == want
