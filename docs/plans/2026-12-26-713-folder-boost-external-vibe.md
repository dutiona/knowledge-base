Reviewer: Vibe (mistral-5-0-flash) via vibe-round.sh, round 5

~~~~~~~~
# Round 5 review: plan for #713 (remove the folder boost)

**Method.** Read-only, as before. `.review/plan-delta-r5.diff` is empty (0 bytes) and the report's Plan SHA-256 (`75e5e3a7…`) is unchanged, consistent with the plan's bytes not changing; `.review/plan.md` remains 229 lines / 19365 bytes as read in rounds 3-4. Since the altitude report changed, I re-checked every sentence of it against the unchanged plan and the code facts verified in rounds 1-4. Nothing was run.

Altitude report SHA-256: 409d13e78734d6ae6eae2fa85ee9d4a799d3dc1c9d6d53b125e53d301fe39c97

## Status of earlier findings

- **Round-1 findings F1-F11** — settled in rounds 2-3; plan bytes unchanged since, so they remain settled.
- **Round-2 findings N1, N3, N4** — settled in round 3; plan unchanged, remain settled.
- **Round-3 finding N2** (altitude report misdescribed the plan) — settled in round 4; the three stale phrases remain fixed in this refresh ("the owner's three options and the measured settings", "(item 3)", "becomes one sentence").
- **Round-4 findings N5 and N6** (magnitude estimates "about half of the first two" and "about 250 of tests and harness") — **settled**. The report no longer estimates any line count: "No line count is estimated here: nothing is written yet." In their place it says what goes qualitatively — "In the first two the plan removes the store variants and the paired comparison and keeps the rest" — which I verified against the plan and the harness code: `replay.py` loses `VARIANTS`/`moves`/`_move_half`/the variant loop in `_hits` and keeps `open_snapshot`, `_judged`, `run`, `pool`, `quotes`, `recorded_on`; `scores.py` loses `Paired`/`paired`/render's boost table and keeps `Score`, `missed`, `score`, `_mean`, `render`. Both descriptions are accurate, and "the change is a net deletion in product code, tests and harness; the only additions are one test and a few sentences of documentation" is true (one new unit test; the searching.md, schema.md, prediction-errors.md and fixtures-README sentences plus the disclosed hand-written section).
- **Round-4's three softer nits** — addressed: the detail-budget sentence now says "the one item that changes behaviour (item 2) names its files, its failing tests by behaviour…; the others have no executable behaviour and say what they produce" (accurate — item 2 is the only behaviour-changing item, and the plan itself labels items 1 and 3 "No executable behaviour"); the documentation row now names the added sentences ("one sentence is added to the schema page and one to the low-confidence page" beside the hand-written section — matches the plan's Documentation bullets); the "about 30 lines of documentation" estimate is gone with the others.

## Whole-report re-check (the report changed, so I re-verified every sentence)

All remaining sentences check out against the unchanged plan: 229 lines / 19365 bytes; 5 tasks none inside a fence; fence markers at lines 223/226 with 2 command lines (re-verified by counting back from line 229); 12 table lines, no risk table; every target-surface line count and change description (unchanged files, verified in round 1); the harness file list matching item 2's file list; the provenance, regeneration and signals paragraphs; the "(item 3)" durable-home reference; disposition "proceed".

Two borderline compressions I judged acceptable rather than misdescriptions: the documentation row's "elsewhere a clause or a line goes" loosely covers ROADMAP.md (a row is *marked*, not deleted) and architecture-overview.md (a clause goes within the named paragraph and diagram); and "one sentence is added to the low-confidence page" reads the plan's prediction-errors bullet as one new sentence (the threshold-unchanged note) beside the extension of the existing threshold sentence — defensible. The hand-written section is disclosed in the preceding sentence, so "a few sentences of documentation" does not hide it.

## New findings

None. Every earlier finding is settled, and the refreshed report contains no sentence that misdescribes the plan.

LGTM

REVIEW COMPLETE
~~~~~~~~

## Resolution

Every finding of every round, with what was done. Full gate, Default severity: all findings addressed.

Round 1
- agy: LGTM.
- Vibe MEDIUM F1, item 3's grep contradicted its own change, and MEDIUM F2, the moved-document test kept by one item and deleted by the next: fixed by merging the fix and the harness simplification into one item, one commit and one recording; the grep is in Verification only, and the item says why the moved-document test goes.
- Vibe MEDIUM F3, a measured gain hidden: fixed. The settings table shows `vec` and `hybrid` for both arrangements, and the prose lists every gain with its size.
- Vibe MEDIUM F4, option B's "one or two places" was not measured: fixed, the cell says so.
- Vibe MEDIUM F5, `reranked` not 1 excludes NULL rows, and the judged-passage count had no direction: fixed (`reranked IS NOT 1`; in the served results and not in the recomputed ones).
- Vibe LOW F6 to F11: item 1 names the other causes of a difference and calls its counts an upper bound; `import random` goes from `scores.py` only; the new loop of `_hits` is stated; the introduction of `searching.md` is listed; every run and recording is on the recording platform; the reranker test is dropped, since `test_the_reranker_sees_min_rerank_top_n_eligible_candidates` pins the cut.
- Simplicity review (Claude Sonnet, advisory), 21 cuts: applied by removing the risk table, the restating constraints, the refused variant as a paragraph, the separate landing-gate and harness items, the reranker test, the first-five count, the separate item for the owner's second answer, the dated line in a design note, the repeated "summaries are unread" statements, the copied Verify commands and most of Testing. Kept, with the reason: what 24 questions can and cannot show (asked for), the two consequences with their figures, the worktree item (the planning rules require it), the count of first results that differ (it tells the owner how many of his searches change at the top), and the check on the moved half, as a hand check and no longer a committed recording (the one check on the real store that the boost is gone).

Round 2
- agy: LGTM.
- Vibe LOW N1, orphaned imports, a helper and a docstring sentence not listed: fixed, item 2 names them.
- Vibe LOW N2, the altitude report described the deleted risk table: fixed in the report.
- Vibe LOW N3, no red step for the two harness tests that change: fixed, they are edited first and seen red.
- Vibe LOW N4, one commit for the fix and the harness without the trade-off stated: fixed, item 2 states why and what it costs.

Round 3
- agy: LGTM.
- Vibe LOW N2 again, the altitude report still described the deleted risk table, an item 5 and two sentences: the correction of round 2 had not landed in the report's generator. Fixed, and checked in the generated file. N1, N3 and N4 settled.

Round 4
- agy: LGTM.
- Vibe LOW N5 and N6, two line-count estimates of the altitude report were off (one over, one under), and three softer points on its wording: fixed by removing every estimate (nothing is written yet) and by saying what goes and what is added.

Round 5
- agy: LGTM. Vibe: LGTM. The plan's bytes did not change in rounds 4 and 5; only the altitude report did.

Degradations: Codex has no quota until 2026-12-29, so agy (gemini-4-hydrogen-medium) and Vibe (mistral-5-0-flash) filled the two seats, two makers. The simplicity reviewer was Claude Sonnet, because the host of the local reviewer is off. The two lens drafts (mvp-first, risk-first) ran as designed. The measurements the plan states come from private replays on a snapshot that is not in the repository, so no reviewer could recompute them; the cells that the committed run of #719 also holds were checked against it.
