Plan SHA-256: 75e5e3a783160a32b9283dd413ba00e69cc6e6adfa2c3a1ae9e6a2cde6089669

# Altitude report: remove the folder boost (#713)

## The candidate

- Plan: `docs/plans/2026-12-26-713-folder-boost.md`, 229 physical lines, 19365 bytes (`wc -l -c`).
- Top-level implementation tasks: 5 (`grep -c '^- \[ \] '`; none sits inside a fence), in one PR.
- Fenced bodies: 2 lines in 1 fence(s) (fence markers at lines 223 226): the verification commands. No
  complete file, validator or generated payload.
- Other literal or tabular content: 12 table lines (lines starting with a pipe): the owner's three options and the
  measured settings. They state decisions and measurements; none restates code.

## Target surface

Existing files the plan changes on this branch, measured with `wc -l`:

| File | Lines today | Change |
| --- | ---: | --- |
| `src/knowledge_base/search.py` | 505 | loses `_folder_boost` (56 lines), four constants, one parameter, one call |
| `src/knowledge_base/comparison.py`, `routes/embeddings.py` | 180, 305 | one argument and three docstring clauses |
| `src/knowledge_base/folder_summaries.py`, `db.py` | 144, 1559 | one docstring and one comment |
| `tests/test_search.py` | 767 | one test replaced, one deleted |
| `tests/test_folder_summaries.py`, `tests/test_occurrences.py`, `tests/test_comparison.py` | 444, 519, 327 | four tests deleted, one helper loses an argument |
| `docs/usage/searching.md` and ten other documentation files | 362 | one section becomes one sentence; elsewhere a clause or a line goes, one sentence is added to the schema page and one to the low-confidence page |

Files of the golden harness, which are on master only once #719 is merged (not measured here: they are not on this
branch): `tests/memarchbench/replay.py`, `scores.py`, `test_replay.py`, `test_scores.py`, the recorded run, its
README and `docs/reference/retrieval-baseline.md`. In the first two the plan removes the store variants and the
paired comparison and keeps the rest; it adds one hand-written section to the page.

The change is a net deletion in product code, tests and harness; the only additions are one test and a few sentences
of documentation. No line count is estimated here: nothing is written yet. The plan is longer than the product code
it removes because most of it is the decision put to the owner and the proof that nothing else moves, neither of
which the code can carry.

## Regeneration

Not a regeneration: there is no predecessor plan. The two lens drafts (mvp-first, risk-first) were working artifacts;
the plan copies neither whole.

## Required fallback and provenance inputs

None for the review: the plan depends on no file outside itself and the repository at the reviewed commit. It states
the measurements it uses; they come from private replays of the 24 questions of #719 on a snapshot of the store that
is not in the repository, so a reviewer cannot recompute them. One thing a reviewer needs and this branch lacks: the
harness of #719. The review tree carries a copy of its files under `.review/harness-719/` for reading; they are not
an input of the plan's digest.

## Calibration and disposition

Purpose: assign one bug fix that removes a ranking step, and put its two decisions to the owner. Detail budget: the one
item that changes behaviour (item 2) names its files, its failing tests by behaviour, the change as a rule, the
expected recorded diff and its commit; the others have no executable behaviour and say what they produce.
The longest part is the decision section, which an implementer cannot derive from the issue.

Signals looked for and not found: no complete product file or canonical literal; no second validator or generator; no
frozen manifest or transcript; no near-copy of a predecessor. One signal weighed: the plan carries measurement tables.
They stay because the approval is asked on them, and their durable home after the fix is the baseline page (item 3).

Disposition: **proceed**.
