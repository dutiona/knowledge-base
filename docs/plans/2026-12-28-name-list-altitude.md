Plan SHA-256: ccec94a2fcd8e00436fdb0f3bf62de0fd482b7952fd0399f516cca45fc1a51d8

- Plan: `docs/plans/2026-12-28-name-list.md`, 134 lines, 15270 bytes, 5 top-level tasks (lines that begin with `- [ ]`).
- Fenced code: one verification command of two lines. No product file, validator or generated payload in the plan. One SQL statement (the way back's guard) and three function signatures are quoted inline.
- Target files: one new module of about 80 lines (estimate) and its test file; changes in `migrate.py`, `db.py`, `search.py`, `indexer.py`, the README's upgrade notes, four documentation pages and six test files. Estimate for the product code: 160 lines, uncertain by half.
- Regeneration: none. The same plan after round 2: the bounded delta is OpenCode's four findings of that round.
- Required fallback or provenance inputs: none. The ticket is given to the reviewers for context.
- Signals: none. The plan is shorter than the work it describes and names tests by behaviour. The "Design" section states decisions that the ticket does not hold (table or file, one function, name rule, running server), as the owner's decision asked.
- Disposition: proceed.
