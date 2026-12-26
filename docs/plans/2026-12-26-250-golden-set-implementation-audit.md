# Implementation audit, pre-review: golden set (#250), PR 1

- Approved plan: `docs/plans/2026-12-26-250-golden-set.md`, sha256
  `67c6d0bf0dd07b4607fad7bb1dec31b2c5eb904ed71b14bad98a4256b4c642b9` (plan issue #716). Its bytes are unchanged.
- Audited head: `6a571ebbce30cae01da492b5f2f6d44dd3587bda`, rebased on master `e15cf9c`.
- Scope: PR 1, items 1 to 8. Items 9 to 13 are PR 2 and are not started.

**Amendment, 2026-12-26 (the owner's delegate, under the autonomy run): PR 1 ships the harness, the replay gate, the
page and the 24 existing questions, without the 16 hard ones; the third trial of their writing procedure is parked for
the owner; no new plan review, this PR's Full review covers the narrower scope.**

| Item | Status | What happened |
| --- | --- | --- |
| 1. Publish the plan, place the snapshot and the 24 questions | Implemented | |
| 2. Format v2, its loader and the publication guard | Implemented | |
| 3. Query vectors, tied to their text and their embedder | Implemented | |
| 4. The harness | Implemented | The runs without the boost pass `search(folder_boost=False)`, which #715 added after the plan, instead of emptying the folder summaries in a transaction: the same intent, less state. |
| 5. Metrics and the boost comparison | Implemented | |
| 6. Forty questions: the 24 that exist and a trial of 16 hard ones | **Modified** | 24 questions. The trial ran twice and failed twice (below), so by the plan's stop rule the owner decides; the delegate ruled that the hard questions wait. |
| 7. The gate, the recorded run and the page | **Modified** | As planned, less the rare-word check of a paraphrase: no paraphrase question is committed, so the check had no subject. The quote check stays. |
| 8. PR 1, review, merge; the measurement and the sample | Incomplete | This PR. The gate is a command one runs, not a line of the Verify list (the owner's choice 2 is parked). The comment on #713 and the owner's sample follow the review. |
| 9 to 13 | Not in this PR | PR 2. |

Divergence: 2 Modified of 13 items (15%), 0 Dropped, 0 Added; of PR 1's 8 items, 25%. Under 30%.

## The two trials of item 6

The plan's four tripwires, read on each trial's 12 answerable questions:

| Tripwire | Needed | Trial 1 | Trial 2 |
| --- | --- | --- | --- |
| 1. Answered in the first 5 by one of `fts`, `vec`, `hybrid` and not by another | at least 5 | not computed | 5 |
| 2. The chosen passage is in the first 20 of `fts` or `vec` | at least 9 | not computed | 10 |
| 3. The checker, blind, grades the chosen passage of every part 2 | at least 10 | **8, failed by 2** | 11 |
| 4. Planted pools in which the checker finds an answer | at most 1 of 8 | not run | **2, failed by 1** |

- Trial 1: the questions asked for more than the chosen passage states by itself. Only the writer's instruction
  changed before trial 2, as the plan allows.
- Trial 2: in two planted pools the checker graded 2 four passages that both graders had graded 1 beside the better
  passage. A grade depends on what else is in the pool.
- Tripwire 1's figure of 5 is at the threshold and rests on the implementer's reading of "answered": any passage the
  two graders settled at 2, in the first 5. Counting only the writer's chosen passage gives 4, which fails.
- Two checks that ran after grading failed too: 3 of the 4 paraphrase questions shared a rare word with their passage,
  and one question held a run of 8 words of a stored passage.

No text of a draft question is in the repository. The fixtures' README records these figures.
