Plan SHA-256: 67c6d0bf0dd07b4607fad7bb1dec31b2c5eb904ed71b14bad98a4256b4c642b9

# Altitude report: golden set and offline ranking gate (#250)

## The candidate

- Plan: `docs/plans/2026-12-26-250-golden-set.md`, 454 physical lines, 37387 bytes (`wc -l -c`).
- Top-level implementation tasks: 13 (`grep -c '^- \[ \] '`; none sits inside a fence), in two PRs.
- Fenced bodies: 10 lines in 3 fences (fence markers at lines 90 94 348 353 447 451): one example line of the fixture format,
  the Verify-list addition, the verification commands. Each is a command or an example, none a complete file,
  validator or generated payload.
- Other literal or tabular content: 52 table lines (lines starting with a pipe): the acceptance mapping, the module
  table, the one-home table, what fails, what is left out, the question mix and the verdict mapping for real queries.
  They state decisions; none restates code.

## Target surface

Existing files the plan changes, measured with `wc -l`:

| File | Lines today | Change |
| --- | ---: | --- |
| `tests/memarchbench/conftest.py` | 87 | loses three fixtures and one environment variable |
| `tests/memarchbench/test_retrieval_quality.py` | 27 | replaced: two tests |
| `tests/memarchbench/fixtures/README.md` | 38 | rewritten for format v2 and the procedures |
| `tests/memarchbench/__init__.py` | 13 | one stale reference removed |
| `utils/poc/poc1_anisotropy_audit.py` | 183 | stops reading the set |
| `AGENTS.md`, `CLAUDE.md`, `GEMINI.md` | 109, 181, 108 | one Verify line each |
| `ROADMAP.md`, `docs/index.md`, `docs/usage/searching.md` | 1028, 59, 362 | one status line, one toctree entry, one sentence |

New files, estimates only (nothing is written yet): `golden.py` about 200 lines, `replay.py` about 200,
`scores.py` about 150, `__main__.py` about 100, three hermetic test files about 500 together,
`docs/reference/retrieval-baseline.md` about 80 plus its generated block. Data, not product code:
`golden_queries.jsonl` (116 lines), `golden_vectors.jsonl` (117 lines, about 640 KB), `golden_baseline.json`
(generated). The plan is about a third of the hand-written code it describes; the uncertainty on those estimates is
large, and a factor of two either way would not change the reading.

## Regeneration

Not a regeneration: there is no predecessor plan. The three lens drafts under
`docs/plans/2026-12-26-250-golden-set-drafts/` are working artifacts; the plan copies none of them whole.

## Required fallback and provenance inputs

None for the review: the plan depends on no file outside itself and the repository at the reviewed commit, and it
states the facts it uses from private material (the snapshot's sha256, the measured results). The implementation needs
two private inputs that a reviewer does not: the snapshot and the file of the 24 existing questions, both placed by
item 1.

## Calibration and disposition

Purpose: assign the work of one feature issue over two PRs: a fixture format, a harness of three small test-side
modules, a recorded baseline with its page, 116 curated questions, and the procedure that writes and checks them.
Detail budget: each item names its files, its failing tests by behaviour, the change as signatures and rules, and its
commit. The longest parts are the writing procedure of item 6 and the tables of decisions; both are decisions that an
implementer cannot derive from the issue, not code.

Signals looked for and not found: no complete product file or canonical literal (the one JSON example is one line); no
second validator or generator (the format's rules live in `load_questions` and are listed once, as test cases); no
frozen manifest, transcript or mutant catalogue; no near-copy of a predecessor. One signal weighed: the plan carries a
written procedure for curating data (item 6). It stays in the plan because the procedure is the acceptance of the data
and must be reviewed before 76 questions are written by it; its durable home, named in the item, is the fixtures README.

Disposition: **proceed**.
