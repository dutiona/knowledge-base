Reviewer: OpenCode (opencode-go/deepseek-v4.1-flash) via opencode-round.sh, round 5

~~~~~~~~
# Round 5 review — plan for #724 + #677

## Altitude

Refreshed report: 742 lines, 19 tasks, same two justified overrides (both SQL blocks, the promise sentence); the added length is the decision (g) option set moved to PR 3 with its new ticket, item 15b, and the rehearsal wording. Decision (g)'s reproduced fact is explicitly stated as reviewer-checkable. I concur with "proceed".

## Disposition of my earlier findings

- **T1 [MEDIUM] — item 6b broke two tests asserting absolute image refs: settled.** It is now item 15b (plan 664–676) in PR 3, lists `tests/test_pymupdf4llm_eval.py` and `tests/test_pymupdf4llm_integration.py`, says both now assert `image_dir / <name>` is a file, runs the slow `-k image_refs` test in its green command, and puts `_extract_pdf_markdown`'s docstring in the change. `sanitize_image_refs(page, image_dir)` is the right call: the child writes the slice's images before returning its pages (`pdf_parser.py:155–178, 200`), so extracted refs are shortened and a PDF's own text reference is left alone; the stub writes its two image files.
- **T2 [LOW] — merge renumbering can be ≤ 0 and stale collision note: settled.** Rules: A merge (331–338) and "What a result reports" (342–343) state zero/negative and that the documentation says not to assume ≥ 1; item 13 (592–597) says the absorbed rows take the new name and new number in one statement (same shift, below the survivor's lowest), which is collision-free because the new numbers are disjoint from the survivor's existing ones and an updated row's `(source_uri=new, revision)` cannot match a not-yet-updated absorbed row (`source_uri=old`).
- **T3 [LOW] — "absolute folder" vs whole file name: settled** ("an absolute path nor a `corpus:/` name", 220–221; item 3 says absolute paths, 453).
- **T4 [LOW] — recovery "loses nothing but embedding": settled as a move** (528–533); the `remove` fallback now names conclusions, figures and paper links. One residual in that fallback's wording is U1 below.
- All round-1 through round-3 findings remain settled (merge figures restored, `ingested_at` wording, trigger ordering, `status`, way back with revisions, etc.); nothing in this delta undoes them.

## New finding

### [LOW] U1 — The `remove` fallback of the mixed-names recovery assumes the other document holds the same passages, which is false when the file changed

Plan **item 10** (528–533): "When that place already holds the same file, the move refuses: then `remove` the absolute one on a machine where its path does not exist. Its passages are also held by the other, so only what rested on a passage it alone held goes (a conclusion, a figure, a paper's link), as with any `remove`."

"that place already holds the same file" means a `corpus:/…` document exists at that relative path; it does not mean the same content. Concrete: the corpus document `corpus:/theme/x.pdf` was ingested before the window; the file was then edited; an older install (the very case this recovery covers) ingested the changed file under `/old/theme/x.pdf`, storing its new passages under the absolute name (schema 7 is append-only). The recovery move refuses (target stored), and `remove` of the absolute document deletes those new passages — the other document holds the older text, not them — so the newer text leaves the store until the file is ingested again under `corpus:/`. The sentence names only conclusions, figures and paper links; the text itself is also at stake. Fix: say "the passages the two share stay; a passage it alone held goes (a changed file's newer text, a conclusion resting on it, a figure, a paper's link), so ingest the file again under its `corpus:/` name" — the file is still in the corpus, so nothing is unrecoverable, but the operator should know to re-ingest.

Altitude report SHA-256: 6c583296dde91f41d3ccc94402a979a0866944044b521d913b39b3f7f20001ea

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
