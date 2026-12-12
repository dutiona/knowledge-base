# fix(search): compile natural-language queries into valid FTS5 and stop swallowing real FTS failures (#319, #427)

## Outcome

`search_index` and `search()` no longer pass the user's string to FTS5 `MATCH`. The default FTS leg matches a
compiled expression: every whitespace-delimited token double-quoted (a `"` doubled), joined by `OR`, built by the
existing `keywords.build_fts_query`. `C++`, `ResNet-50`, `attention?`, a verbose question and an unbalanced quote
all return their lexical match. No FTS5 operator is reachable from a query, so the FTS leg cannot raise a
malformed-expression error, and the blanket `contextlib.suppress(sqlite3.OperationalError)` is deleted: a missing
`chunks_fts` (or any other `OperationalError`) now reaches the caller instead of silently turning a hybrid search
into a vector-only one. Closes #319 and #427 (the test #427 asks for would pin the defect; its acceptance is met by
the replacement tests).

## Constraints

- Carved scope (Michaël, 2026-12-12): steps 1 and 3 of #319's re-scope only. Step 2, the identifier convention
  (`C++` vs `C`, `ResNet-50` through tokenizer `tokenchars` or index-time normalisation, a migration measured on the
  golden set #250), is OUT; it ships as a follow-up issue. `"C++"` therefore still also matches a chunk containing
  only `C`, as the issue notes.
- Reuse `keywords.build_fts_query` for the quoting and OR joining; no second compiler.
- Raw FTS5 syntax through an explicit opt-in only if a caller needs it.
- Handle only a malformed-expression error; a missing table or any other `OperationalError` propagates.
- Acceptance (real FTS5): each row of the issue's table returns the matching chunk; accents and punctuation; a
  verbose question finds a document containing only some of its words; a dropped `chunks_fts` raises; an unbalanced
  quote neither raises nor returns an unrelated empty list.
- `keyword_prefilter` keeps its behaviour (stopwords stripped, at most 5 keywords).
- KB is public: nothing host- or home-specific in the PR.

## Decisions

- **D1 No raw-FTS5 opt-in (Michaël confirms at approval).** The scope says "only if a caller needs it", and none does:
  the only callers of `search()` are `routes/search.py` (`search_index`, documented as a "natural language search
  query") and `comparison.py` (the same query against two spaces); no document or tool description ever advertised
  FTS5 operators, and any malformed raw expression already returned `[]`. The cost of this choice: an MCP client that
  typed `attention NOT vision` today now searches for the three words. The alternative, if Michaël knows of such a
  client, is a `raw_fts: bool = False` parameter on `search()` and `search_index` that skips the compiler, with the one
  narrow policy below: in raw mode only an `fts5: syntax error` becomes a `ValidationError` naming the query (loud, the
  caller's fault), a missing table or any other `OperationalError` propagates; about 10 lines, 3 tests, one doc row.
- **D2 Delete the handler instead of narrowing it.** With every token quoted, the only string the compiler could
  still turn into a malformed expression was one containing a NUL (`"x\x00y"` raises `unterminated string`, probed on
  SQLite 3.46.1); the compiler replaces NUL by a space. A probe over every BMP code point (and every 7th astral one)
  alone, inside a token and repeated, 640,000 compiled queries, raised no error, and the test repeats the BMP sweep
  against the real `chunks_fts`. A handler for an error that cannot occur is dead code, and swallowing it would
  reintroduce the silent channel loss this issue removes. If D1 flips, the raw mode's narrow policy above is the only
  handler. A lone surrogate in the query fails at parameter binding with `UnicodeEncodeError`, before and after this
  change, and is out of scope.
- **D3 `keyword_prefilter` stays.** It is a public parameter of the tool and the only way to drop stopwords; removing
  it is an API break for no gain. Its docs are reworded: the default now already keeps every token.
- **D4 Stopwords stay in the default OR.** BM25 down-weights terms present in most chunks, which a test pins on a
  stopword-heavy corpus; it is not a guarantee for every corpus, and in hybrid mode a chunk matching only a common
  word can now join the lexical list and collect an RRF contribution. That is the intended end of the lexical channel
  going silent. Whether OR, AND or a phrase weighting is best is measured with the identifier follow-up on #250, not
  guessed here.

## Implementation sequence

- [ ] **1. `compile_fts_query` in `src/knowledge_base/keywords.py`** (export it in `__all__`; tests in
  `tests/test_keywords.py`).
  Signature: `compile_fts_query(query: str) -> str`: `build_fts_query(query.replace("\x00", " ").split())`, so a blank
  query gives `""` and the FTS leg is skipped as before.
  Failing tests: `compile_fts_query('C++ ResNet-50')` is `'"C++" OR "ResNet-50"'`; `'"unbalanced quote'` is
  `'"""unbalanced" OR "quote"'`; `'AND OR NOT'` quotes all three; `'a\x00b'` has no NUL; `'  '` is `""`. Red:
  `uv run pytest tests/test_keywords.py -q` fails with an `ImportError` on `compile_fts_query`. Green: the same
  command, all passed.
  Commit: `feat(search): compile a query into one quoted OR expression`.
- [ ] **2. Use it in `search()` and delete the suppress** (`src/knowledge_base/search.py`; tests in
  `tests/test_search.py`, real FTS5 over `ingest_file`, mode `fts` unless stated; the hybrid cases use the
  `stub_document_embedder` fixture, never a patch of `embed_query`, as AGENTS.md requires).
  Change: `fts_query = compile_fts_query(query)` when `keyword_prefilter` is false (the `extract_keywords` path is
  unchanged); call `_fts_search` without `contextlib.suppress`; drop the `contextlib` import and add a
  `Raises: sqlite3.OperationalError` line to the docstring (an unusable FTS index).
  Failing tests, one document containing "C++", "ResNet-50", "attention" and "naïve Gödel":
  `C++`, `ResNet-50`, `attention?` each return the document; `what is attention` returns it; `naive godel` returns
  it; `AND OR NOT attention` returns it; a document containing "unbalanced" is returned for `"unbalanced quote`;
  hostile strings (`(`, `"`, `^`, `a*`, `col:foo`, `NEAR(a b)`, NUL, punctuation only) and every BMP code point
  (alone and inside a word) raise nothing; a stopword-heavy corpus ranks the chunk holding the rare term first for
  `what is the attention`; in `hybrid` mode the `C++` chunk is reported with a lexical `match_type` (`hybrid` or
  `fts`), not `vec`; with
  `chunks_fts` dropped, `search(conn, "attention", mode="fts")` and `mode="hybrid"` raise `sqlite3.OperationalError`
  (hybrid also proves the vector leg no longer hides it); the stopword-only prefilter test (`tests/test_search.py`,
  `test_search_keyword_prefilter_stopword_only_query`) asserts the vec leg's result (`match_type == "vec"`) instead
  of accepting any list.
  Red: `uv run pytest tests/test_search.py -q` shows the new table tests returning `[]` and the dropped-table tests
  not raising. Green: the same command, all passed, then the full suite for any test that relied on the suppress.
  Commit: `fix(search): compile queries to valid FTS5 and stop swallowing real FTS failures`.
- [ ] **3. Docs** (`docs/usage/searching.md` lines 30, 50 and 54; `docs/reference/mcp-tools.md` `query` and
  `keyword_prefilter` rows; the `search_index` docstring in `src/knowledge_base/routes/search.py`; the `query` and
  `keyword_prefilter` lines of the `search()` docstring in `src/knowledge_base/search.py`).
  No executable behaviour, so no red command; the green command below is its check.
  Text: the query is matched as plain terms, an FTS5 operator word is just a word (the tokenizer still drops
  punctuation, so `C++` matches `C`); every term is OR-joined and BM25 ranks overlap; a broken FTS index is an error, not an empty leg; `keyword_prefilter` additionally strips stopwords and
  keeps 5 keywords. Remove the two statements that a syntax error silently returns zero results.
  Green: `uv run --group docs sphinx-build -W -E -q -b html docs docs/_build` exits 0.
  Commit: `docs(search): describe the compiled FTS query and the loud FTS failure`.

## Documentation

Item 3. No new page; the three places that say the FTS leg silently drops a syntax error are corrected.

## Testing

Real FTS5 (SQLite's, through the repository's own `chunks_fts` DDL), no mocked FTS. The matrix is the issue's table
plus accents, operators-as-words, an unbalanced quote that has a matching document, hostile strings, and the
dropped-table failure in both modes. Tests assert behaviour, not the compiled string, except the unit tests of the
compiler itself (its output is the contract `build_fts_query` already has).

## Verification

Per item, the red and green commands above. At the final clean head, in a detached checkout: `uv lock --check`,
`uv sync`, `uv run ruff check src/ tests/`, `uv run ruff format --check src/ tests/`, `uv run pytest tests/ -q -m "not slow"`,
`uv sync --all-groups` then `uv run basedpyright src/ tests/`, and the docs build above. The image inputs are
unchanged, so the podman step does not apply.

## Resolution

Review: `docs/plans/2026-12-12-319-compile-fts5-queries-lean-review.md` (one independent reviewer, severity Default:
every finding gets a line).

- **[HIGH] raw opt-in dropped.** Disposition: kept out, reasoned, and raised to Michaël. Evidence: no in-repo caller
  needs it, no document or tool description advertised FTS5 operators, and a malformed raw expression already
  returned `[]`; the scope says "only if a caller needs it". The reviewer is right that a client could rely on
  operators, so D1 now states the exact cost and the exact alternative (a `raw_fts` parameter, its narrow error
  policy, its size) for Michaël to pick at approval.
- **[HIGH] D2 does not implement the error policy.** Revised. Without a raw mode no malformed expression is
  reachable, which the plan now backs with a 640,000-query probe (all BMP code points plus a sample of astral ones,
  alone, inside a token, repeated) and a BMP sweep in the test instead of a finite hostile list; with a raw mode (D1
  flipped) the narrow policy is specified. Unexpected errors propagate either way.
- **[MEDIUM] hybrid ranking change untested.** Revised: item 2 adds a stopword-heavy ranking test and a hybrid
  test that a lexical hit is reported with a lexical `match_type`; D4 no longer promises universal ordering and names
  the RRF effect.
- **[MEDIUM] embedder fixture rule.** Accepted: the new hybrid tests use `stub_document_embedder`, no patch of
  `embed_query`. The existing tests that patch it are untouched.
- **[LOW] docs and verification.** Accepted: item 3 adds the `search()` docstring, the "literal" wording is
  corrected (the tokenizer still drops punctuation), the item states it has no red command, and `uv sync` joins the
  verification list. The reviewer's count (two explicit silent-failure statements in `searching.md`, plus the "syntax
  error" clause of the RRF paragraph at line 50 that the plan already covers) changes nothing.
