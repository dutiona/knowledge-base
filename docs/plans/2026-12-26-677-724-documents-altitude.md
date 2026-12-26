Plan SHA-256: 18c15d348b3c7a859547fe6baa32d19eab818dd55a8bff97241e48b276f20a1d

# Altitude report: documents that keep their name, and searches that return the current text (#724, #677)

## The candidate

- Plan: `docs/plans/2026-12-26-677-724-documents.md`, 742 physical lines, 64102 bytes (`wc -l -c`).
- Top-level implementation tasks: 19 (`grep -c '^- \[ \] '`; none sits inside a fence), in three pull requests
  and two operator's windows.
- Fenced bodies: 45 lines in 5 fence(s) (fence markers at lines 239 246 280 298 359 377 693 698 740 742): the rehearsal's commands, the SQL of
  schema v8, the SQL that goes back to v7, one query and the gate's command. No complete product file, validator or
  generated payload.
- Other literal or tabular content: 43 table lines (lines starting with a pipe): the owner's options, the pull
  requests, the risk register and what each release does with each state of a store. They state decisions and
  consequences; none restates code.

## Target surface

Existing files the plan changes, measured with `wc -l` at the commit the plan starts from:

| File | Lines today | Change |
| --- | ---: | --- |
| `src/knowledge_base/ingest.py` | 821 | names computed by one function; `_insert_chunks` publishes a revision; `reingest_file` and `remove_document` read every revision |
| `src/knowledge_base/db.py`, `migrate.py` | 1559, 472 | schema v8 (one table, one column, two triggers, two views); `rename_document` moves the head |
| `src/knowledge_base/search.py`, `routes/search.py`, `query_log.py`, `comparison.py` | 505, 215, 105, 180 | one condition in both legs, one parameter, four result fields; a comparison searches with history on |
| `src/knowledge_base/indexer.py`, `settings.py` | 492, 485 | one command, one variable |
| `src/knowledge_base/papers.py`, `vision.py`, `redact_store.py`, `auto_relate.py`, `web.py`, `routes/ingestion.py`, `server.py` | 528, 2289, 325, 150, 1161, 232, 248 | each reader or writer of a name or of a document's passages, a few lines each; the promise's wording |
| `tests/memarchbench/replay.py`, `test_supersession.py` | 208, 17 | the harness migrates its copy; the skipped fixture becomes real |
| `README.md`, `docs/reference/schema.md`, `docs/reference/mcp-tools.md`, `docs/usage/ingesting-documents.md` | 550, 786, 1127, 499 | the two procedures with their ways back, the schema, the tools' contract |

The table lists the main product files and documents. Tests, the other documents and the three layout lists are
named in the items and are not repeated here.

New files: `src/knowledge_base/documents.py` (what a document is called: the move of names, the naming of a file and
its inverse), `tests/test_rebase_paths.py`, `tests/test_document_names.py`. No line count is estimated: nothing is
written yet.

The plan is longer than a plan for one pull request because it is three, each with its items, and because about a
third of it is not derivable from the tickets or the code: the choices put to the owner with their consequences,
the states a release can meet, and the two procedures with their ways back.

## Regeneration

Not a regeneration: there is no predecessor plan. Four lens drafts (mvp-first, risk-first, architecture-first,
migration-first) were working artifacts. The plan starts from the risk-first one and takes the single home of names
from the architecture-first one, the table of states from the migration-first one, and records the lighter revision
models of the other two as rejected, with the reason.

## Required fallback and provenance inputs

None for the review: the plan depends on no file outside itself and the repository at the reviewed commit. It states
one measurement (item 1) made on a snapshot of a store that is not in the repository, so a reviewer cannot recompute
it; the golden gate repeats it at each commit that touches search or the schema. Decision (g) states a second fact a
reviewer can recompute: the cut of a text with image references depends on the length of the image folder's path
(`chunking.chunk_markdown` measures the text before `sanitize_image_refs` shortens it).

## Calibration and disposition

Purpose: assign three pull requests that change what a document is called and which of its texts a search returns,
and put the choices that are the owner's to them before any code. Detail budget: each item that changes behaviour
names its files, its failing test by behaviour, the red command, the change as a rule or a signature, the green
command and the commit; items without executable behaviour say what they produce.

Signals looked for and not found: no complete product file; no second validator or generator; no frozen manifest or
transcript; no near-copy of a predecessor. Two signals weighed, and kept as justified overrides:

- The plan carries the SQL of schema v8 and the SQL that goes back to v7. They stay because the approval is asked on
  the schema, and because the way back is the safety of a migration of data that cannot be made again: a reviewer must
  be able to break it before it is written. Their durable home is the README and `migrate.py`.
- The plan carries the wording of the ingest tools' new promise. It stays because that sentence is what the owner's
  sessions will rely on, and it is his to approve.

Disposition: **proceed**.
