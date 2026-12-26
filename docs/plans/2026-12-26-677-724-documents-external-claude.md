Reviewer: Claude (claude-fable-5-2), a clean-slate agent with no context of the author's session, via the Agent tool, round 5 (one local path of the review tree is redacted in its text)

~~~~~~~~
**Verdict: LGTM. No BLOCKER, no HIGH; one MEDIUM (a round-5 change that cannot do what it was added for) and ten LOW.** Confidence is high for everything checked against the code. Three things could not be checked from the review tree: item 1's measurements (the snapshot is not there), the content of #728, and how pymupdf4llm names image files (no installed package in the tree).

Paths below are relative to `<the review tree>`.

## Altitude and duplication

Altitude report SHA-256: 6c583296dde91f41d3ccc94402a979a0866944044b521d913b39b3f7f20001ea

- **The report is accurate.** I recomputed it: the plan's digest is the one on the report's first line (`18c15d34…`), with 742 lines, 64102 bytes, 19 open tasks, 45 fenced lines in 5 fences and 43 table lines. Every line count in its target table matches the tree.
- **Both overrides are justified, and I acknowledge them.**
  - The v8 SQL and the way back are what Michaël approves, and the tests run the README's SQL verbatim (`tests/conftest.py:52-56`).
  - The promise's wording is the contract sessions read (`src/knowledge_base/server.py:70-72`, `src/knowledge_base/routes/ingestion.py:114-116`).
- **Disposition "proceed" is right.** There is no product file, validator or predecessor copy. Items 12 and 14 go down to statement level, but each such line is a trap found in review, not derivable from the tickets.
- **11 [LOW] The merge rule has three homes** ("Rules: A merge", item 13, decision (c)). They agree now, but that duplication is how round 4 lost the figures. Keep the rule in "Rules" and point to it from the other two. The report's target row for `ingest.py` also omits item 15b's change to `_extract_pdf_markdown`.

## Round-5 changes

- **T1, sound.** The chunkers measure the text before they shorten references (`src/knowledge_base/chunking.py:299,312-321`), so shortening per page in `_extract_pdf_markdown` (`src/knowledge_base/ingest.py:349-355`) fixes the cut. The two tests named do assert `ref.parent == image_dir` (`tests/test_pymupdf4llm_eval.py:343-344`, `tests/test_pymupdf4llm_integration.py:163-164`).
- **T2 and fresh 1, sound.** One `UPDATE` of name and number cannot meet the unique index: moved rows land below the survivor's lowest revision. The trigger design is feasible: `tests/test_papers.py:656-668` already shows `RAISE(ABORT)` stopping `rename_document`'s `UPDATE OR IGNORE`.
- **T3, T4, fresh 4, 5, 7, 8, 9 and the cosmetic one, sound** and consistent across "What refuses", item 5 and item 10.
- **Fresh 2, sound**, with findings 2 and 7.
- **Fresh 3, sound**, with finding 8.
- **Fresh 6, sound**, with finding 3.
- **Fresh 10, not sound as written**: finding 1.

## Findings

**1 [MEDIUM] Item 14: the timing of the third form cannot decide.**
- The third form exists because the `EXISTS` form reads superseded rows. The gate's replay has none (item 1 says so), so both forms read the same rows there and the comparison measures something else.
- The existing comment at `src/knowledge_base/search.py:154` (8 ms against 5.9 s for an `IN (SELECT …)` in the keyword leg) suggests the third form loses on that data for a reason unrelated to history.
- Item 17 says a clean timing needs a quiet host and is off this PR's path, yet item 14 puts a timing-based choice on it.
- Fix, one of two:
  - Time both on a copy with synthetic history: each document's rows copied into a revision below its head. That doubles occurrence rows and moves no rank. Keep the third form only if the gap is large.
  - Or drop the sentence and keep the measured `EXISTS` form until a store with real history shows a cost.
- Impact is bounded: performance only, no rank.

**2 [LOW] Item 8 does not carry the limit that PR 2 is said to document.** Decision (g) says "#724 closes with PR 2 and this limit documented", and item 10 relies on it. Add to item 8: until #728, a PDF with images is cut by the data folder's path, so re-ingest under the same `KNOWLEDGE_BASE_DATA_DIR`.

**3 [LOW] Item 10: the way back refuses in the very state its recovery describes.** If an older install added `<old folder>/…` names after the window, `rebase-paths corpus:/ <old folder>` meets "any name already stored at or under `NEW`". Say in item 10 and the README that the recovery comes first.

**4 [LOW] Items 12 and 15: an ingest that brings no passage can leave a `documents` row with no rows.**
- Item 15 makes `INSERT INTO documents` the first statement of `_insert_chunks`.
- A PDF with no extractable text returns no items (`src/knowledge_base/ingest.py:446-447`) and still reaches `_store_document` (`:617-620`).
- `remove` cannot clear such a row, because it reads `chunk_occurrences` (`:777-779`).
- State the invariant (a `documents` row exists only with at least one row) and add a new-name case to "text that extracts to nothing".

**5 [LOW] Item 6: say what a refusal does inside `ingest_directory`.**
- Only `PdfParseError` is per-file (`src/knowledge_base/ingest.py:809`).
- A refused link to outside the folder would stop the run midway: earlier files stay stored and the summaries of `:818-819` are not updated.
- Suggest checking the store-level refusals once before the loop, and recording "outside the folder" as that file's error.

**6 [LOW] Item 18: the candidate list will be mostly noise on this store.** Schema 7 copied each chunk's own `created_at` (`src/knowledge_base/migrate.py:190-193`, default per row at `src/knowledge_base/db.py:1159`). Any document whose single ingest straddled a second is therefore listed. Add a spread threshold, for example more than 60 s between the oldest and newest row, and list URL and `content://` documents first.

**7 [LOW] #728 is closed by PR 3 but is not among the review inputs.** `.review/issues.md` holds only #724 and #677, and the Outcome and Constraints do not state "the same cut on every machine". Confirm the ticket exists with one `type:` and one `area:` label (`AGENTS.md:87-93`) and add the outcome line.

**8 [LOW] Item 10's rehearsal needs the build machine's data path to exist on the other machine.** The image fixes it (`Containerfile:44`). Say "run it through the image, or create that path", and that the run writes figure folders there.

**9 [LOW] Decision (g) omits one consequence for the golden set.** Judgments are bound to passage hashes (`tests/memarchbench/replay.py:137-151`). The gate stays green because it pins the snapshot by digest (`:60-74`), but the next snapshot taken after PDFs are cut anew loses the judgments on those passages. One line for Michaël in (g).

**10 [LOW] Item 15b needs the same release as revisions, not the same PR.** A small fourth PR that closes #728 would keep PR 3 on #677 and make the cut fix revertible alone. The plan's choice keeps the README note in step; either is defensible.

## The five review questions

- **Gaps:** findings 2 to 7.
- **Risks:** nothing new beyond the register. The session-visible changes are fully laid out in decision (c). `test_no_http_tool_deletes` needs the `documents` branch the plan already names (`tests/test_lean_surface.py:367-381`).
- **Over-engineering:** finding 1 only.
- **Structure:** Documentation, Testing and Verification are all present. The `documents` insert site is covered by the listed `tests/test_redact_paths.py` (`NOT_TEXT`, `:805-816`).
- **Feasibility:** the order holds.
  - `migrate()` on the in-memory copy takes no backup (`src/knowledge_base/migrate.py:264-270,399-402`).
  - `add_chunk` goes through `_hold` (`tests/conftest.py:59-81`).
  - The only raw inserts are the two the plan names (`tests/test_redact_store.py:688`, `tests/test_schema_migrate.py:365`).
  - The gate has two slow tests today, so "three pass" after item 7 is right.

REVIEW COMPLETE
~~~~~~~~

## Resolution

Five rounds, 2026-12-26, on the plan's bytes of each round. Seats: OpenCode (`opencode-go/deepseek-v4.1-flash`, one
session resumed across the rounds) and a clean-slate Claude (`claude-fable-5-2`, a new agent each round, given the plan,
its altitude report, the two tickets and the repository, not the author's conclusions).

Review degraded: agy — quota (out since 08:20Z). Review degraded: vibe — quota (out until 2027-01-01). Codex has no
quota until 2026-12-29. A clean-slate Claude therefore holds the second seat.

| Round | OpenCode | Clean-slate Claude |
| --- | --- | --- |
| 1 | 1 HIGH, 4 MEDIUM, 4 LOW | 1 HIGH, 5 MEDIUM, 9 LOW |
| 2 | 1 MEDIUM, 3 LOW | 2 MEDIUM, 11 LOW |
| 3 | 1 LOW | 3 MEDIUM, 8 LOW |
| 4 | 1 MEDIUM, 3 LOW | 3 MEDIUM, 7 LOW |
| 5 | 1 LOW | LGTM, with 1 MEDIUM and 10 LOW |

No blocker in any round, and no HIGH after round 1. Every finding of rounds 1 to 4 changed the plan and was checked as
settled by the next round. The two HIGH: the rule that decides when an ingest publishes a revision was underdetermined
(now: the set of text passages against the head's); the promise "ingest deletes nothing" was false for a page's figures
(now worded for text). One finding was a defect of the code, reproduced and filed as #728 (a PDF's passages depend on
the data folder's path), which this plan fixes in item 15b.

The review ends on round 5 by the protocol's soft exit: an LGTM, and no new load-bearing finding. Round 5's findings are
arbitrated here and do not change the reviewed bytes. Each accepted one is an amendment the implementer applies with
the item it names:

- Clean 1 [MEDIUM], item 14: accepted. Item 14 does not time a third form of the head condition: the gate's replay
  holds no superseded row, so the timing cannot decide. The measured `EXISTS` form stays until a store with real
  history shows a cost.
- OpenCode U1 [LOW], item 10: accepted. When the place already holds a document, the move refuses: `remove` the
  absolute one, then ingest the file again under its `corpus:/` name. The passages the two share stay; a passage the
  absolute one alone held goes with what rested on it, and the ingest brings the text back.
- Clean 2 [LOW], item 8: accepted. The documentation of names carries the limit: until #728, a PDF with images is cut
  by the data folder's path, so it is ingested again under the same `KNOWLEDGE_BASE_DATA_DIR`.
- Clean 3 [LOW], item 10: accepted. If an older install added absolute names after the window, the recovery comes
  before the way back, which would otherwise refuse.
- Clean 4 [LOW], items 12 and 15: accepted. A `documents` row exists only with at least one row: an ingest that brings
  no passage writes none, with a test for a new name.
- Clean 5 [LOW], item 6: accepted. `ingest_directory` checks the refusals that concern the whole store once, before
  its loop, and records a file outside the folder as that file's error.
- Clean 6 [LOW], item 18: accepted. The list of candidates keeps a document only when more than 60 s separate its
  oldest and newest row, and lists URL and `content://` documents first.
- Clean 7 [LOW]: #728 exists, open, with `type:bug` and `area:ingest`. Accepted: the Outcome also reads "a PDF is cut
  the same on every machine".
- Clean 8 [LOW], item 10: accepted. The rehearsal runs through the image, or the build machine's data path is created
  on the other machine; the run writes figure folders there.
- Clean 9 [LOW], decision (g): accepted, and said to the owner with the plan: the gate stays green because it pins its
  snapshot, but a snapshot taken after PDFs are cut anew loses the judgments on the passages cut anew.
- Clean 10 [LOW]: not taken. Item 15b stays in PR 3: one release, one window and one upgrade note; the reviewer calls
  either choice defensible.
- Clean 11 [LOW]: not taken for the plan's bytes. The merge rule is stated in three places that agree; the product's
  documentation states it once.
