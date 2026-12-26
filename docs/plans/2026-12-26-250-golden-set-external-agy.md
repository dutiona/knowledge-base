Reviewer: agy (gemini-4-hydrogen-medium) via agy-review-round.py, round 4

~~~~~~~~
Altitude report SHA-256: c20b38db6e199145dca4e29fad157638a4b8b013039bfcb2a444e11183c58856

No earlier findings remain open (Round 3 was LGTM). Both Round 4 delta changes (`embed` checking `vec` and `hybrid` top 20, and step 5 keying on the settled grade) are consistent with the codebase and the rest of the plan.

[Antigravity Review] LGTM

REVIEW COMPLETE
~~~~~~~~

## Resolution

Four rounds; both reviewers read the final plan bytes in round 4 and both answered LGTM.

Round 1 (the first plan)
- agy HIGH, slow tests failing without the snapshot break the merge gate and the release checklist on other machines; Vibe MEDIUM 2, fail-not-skip inverts the suite's convention: fixed. The two gate tests skip without the snapshot; only the Verify line of item 10 sets `GOLDEN_SNAPSHOT=required`. What remains is approver choice 2.
- agy HIGH, exact ranks are brittle across CPUs and library versions: fixed in part. Only a host with the snapshot runs the required gate; the baseline records `recorded_on` and a failure on another platform names both. No tolerance: it would hide one-rank moves; a second gating platform gets its own recorded run when it exists.
- agy MEDIUM, the floor of 100 judged leaves two of headroom: fixed. A question whose chosen passages are not confirmed is dropped and replaced, so the 102 answerable ones are judged by construction.
- agy MEDIUM, `same_subject` paired by nearest stored vector favours the embedder: fixed. The second paper is drawn at random in the same folder and read.
- agy LOW, FTS5 escaping in `quotes`: fixed (words are runs of letters or digits, one quoted phrase a window, a test with operators).
- Vibe MEDIUM 1, `record` could print a private note's name: fixed by deleting that output; every output names passages by hash and documents only when public.
- Vibe MEDIUM 3, a real query answered by a note conflicts with the allow-list: fixed. The committed file refuses any `source` but `seeded`; the issue of item 12 defines the release rule and the private file.
- Vibe MEDIUM 4, the PoC's recall axis would stay closed: fixed by deletion; the PoC no longer reads the set, and #495 is told the provisional set may compare two spaces.
- Vibe MEDIUM 5, the stop rule could be gamed: fixed. The steps that never change are named, as is what may change after a trip; the figures are tripwires.
- Vibe LOW 6 to 10: the vectors' identity comes from the run's own declaration and the embedder check uses public passages; the `fts` cell passes no vector; the extra sentence in two instruction files is gone; the 24 existing questions are named in item 1; the gate's blind spots are a limit on the page.
- Simplicity review (Claude Sonnet, advisory), 17 cuts: 15 applied (derived `evidence`; no `released_at`, `category: real`, stored grade 0, `candidates`, `top_k` in the baseline; two tests and two outputs of `record` removed; the instruction leaves the vectors' header; one boost row per variant; planted pools only in the trial; the PoC stops reading the set; no extra sentences; one verification command less). Not applied: dropping the unanswerable questions, which the request for this set names (they now have one reader, the nearest-distance line), and removing the live-against-replay check, undone in round 2.

Round 2
- agy: LGTM.
- Vibe MEDIUM 1, the Constraints contradicted the format: fixed by a paragraph saying what this plan builds of the fixed decisions; the Outcome names both things the gate compares.
- Vibe MEDIUM 2, the live-against-replay check had left `embed`: fixed, it is back inside `embed`, with a red case.
- Vibe LOW 3, 4, 5: "the chosen passage of every part" and the scores of a missed question; the leg-separation limit on the page and its figure in PR 2; the altitude report's table and inputs.

Round 3
- agy: LGTM.
- Vibe LOW 1, the restored check compared `vec` only: fixed, `vec` and `hybrid`. Vibe LOW 2, the drop rule keyed on the checker's grade: fixed, the settled grade.

Round 4
- agy: LGTM. Vibe: LGTM.

Degradations: Codex has no quota until 2026-12-29, so agy (gemini-4-hydrogen-medium) and Vibe (mistral-5-0-flash) filled the two seats, two makers. The simplicity reviewer was Claude Sonnet, because the host of the local models is off.
