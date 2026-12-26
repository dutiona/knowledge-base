Plan SHA-256: 87983204fbc91769cfd0dcb74e4793ab2f5bfaa2b060151494d2476f5c18ce4d

# Altitude report: remove the folder boost (#713)

## The candidate

- Plan: `docs/plans/2026-12-26-713-folder-boost.md`, 278 physical lines, 22290 bytes (`wc -l -c`).
- Top-level implementation tasks: 8 (`grep -c '^- \[ \] '`; none sits inside a fence), in one PR.
- Fenced bodies: 11 lines in 1 fence(s) (fence markers at lines 262 274): the verification commands. No
  complete file, validator or generated payload.
- Other literal or tabular content: 22 table lines (lines starting with a pipe): the owner's three options, the
  measured settings, and the risks with the item that retires each. They state decisions and measurements; none
  restates code.

## Target surface

Existing files the plan changes on this branch, measured with `wc -l`:

| File | Lines today | Change |
| --- | ---: | --- |
| `src/knowledge_base/search.py` | 505 | loses `_folder_boost` (56 lines), four constants, one parameter, one call |
| `src/knowledge_base/comparison.py`, `routes/embeddings.py` | 180, 305 | one argument and three docstring clauses |
| `src/knowledge_base/folder_summaries.py`, `db.py` | 144, 1559 | one docstring and one comment |
| `tests/test_search.py` | 767 | one test replaced by two, one deleted |
| `tests/test_folder_summaries.py`, `tests/test_occurrences.py`, `tests/test_comparison.py` | 444, 519, 327 | four tests deleted, one helper loses an argument |
| `docs/usage/searching.md` and ten other documentation files | 362 | one section replaced by two sentences; one clause or line each elsewhere |

Files of the golden harness, which are on master only once #719 is merged (not measured here: they are not on this
branch): `tests/memarchbench/replay.py`, `scores.py`, `test_replay.py`, `test_scores.py`, the recorded run, its
README and `docs/reference/retrieval-baseline.md`. The plan removes about half of the first two and adds one
hand-written section to the page.

The change is a net deletion: about 70 lines of product code and about 250 of tests and harness go, about 40 lines of
tests and 30 of documentation come. The plan is longer than the code it removes because most of it is the decision put
to the owner and the proof that nothing else moves, neither of which the code can carry.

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

Purpose: assign one bug fix that removes a ranking step, and put its two decisions to the owner. Detail budget: each
item names its files, its failing tests by behaviour, the change as a rule, the expected recorded diff and its commit.
The longest part is the decision section, which an implementer cannot derive from the issue.

Signals looked for and not found: no complete product file or canonical literal; no second validator or generator; no
frozen manifest or transcript; no near-copy of a predecessor. One signal weighed: the plan carries measurement tables.
They stay because the approval is asked on them, and their durable home after the fix is the baseline page (item 5).

Disposition: **proceed**.
