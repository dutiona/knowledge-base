Reviewer: gpt-6.1-terra via codex-headless-round.sh

~~~~
[Codex Review] [HIGH] Michaël, the acceptance rule conflicts with the two-passage questions. It requires *the passage* a question was written from to score 2 for **every** part, while `same_subject`, `two_part` and multi-hop `paraphrase` call for separate passages answering separate facts. Applied literally, it rejects a valid question when each chosen passage fully answers its own part. State that each chosen passage must score 2 for its corresponding part.

[Codex Review] [HIGH] The no-zero decision is safe with `carry.py` only if the readers grade the **final reconstructed pool**, including neighbors of every committed positive judgment. `replay.pool` adds neighbors of all named judgments; after grading adds a positive found by search, its neighbors can enlarge the pool. On a later carry, `wanted()` treats everything in that enlarged recorded pool as already graded, including those newly introduced neighbors. Iterate pooling and grading until the pool stops growing, retaining the zero-free format.

[Codex Review] [HIGH] The plan omits the private `parts.json` entries required for new multi-part questions. When a later carry needs to grade a passage for one of them, `carry.batches` refuses to write batches without exactly one wording per part. Preserve those wordings outside the repository alongside the existing entries.

[Codex Review] [MEDIUM] The draw cannot be continued as specified from the committed account: the README records neither the third trial’s random-generator state nor the sequence and population needed to reconstruct it. Obtain that state or draw log before claiming `random.Random(250)` continues where the trial stopped.

[Codex Review] [MEDIUM] “No text of a paper” is stronger than the eight-word guard. The planned `section_words` questions deliberately copy passage words, and a copied seven-word phrase passes `replay.quotes`. The plan must reconcile that literal claim with the chosen procedure; the test does not establish it.

[Codex Review] [MEDIUM] The floors test needs an explicit denominator and category enumeration. The committed set has 40 `single_hop`, 4 `multi_hop`, 4 `comparison` and 0 `temporal`; the planned additions yield **72, 22, 14 and 12**, respectively. Thus `single_hop` is exactly **60% of all 120**, but 68 of 108 scored questions exceed 60%. The final kind counts are 24, 22, 22, 14, 14, 12 and 12 in the plan’s order. The 39 currently judged plus 64 new scored, fully answered questions give **103 judged**. All stated floors pass using all questions as the type-share denominator; make the test enforce that interpretation and every named kind and type, including absent ones.

REVIEW COMPLETE
~~~~

Second review, of the amendment after approval (2026-12-28). Reviewer: gpt-6.1-terra via codex-headless-round.sh

~~~~
[Codex Review] [HIGH] item 2 leaves `take` and `lines` incompatible with the proposed loader. `take` writes one judgment **per part**, including zeros; `lines` always writes `part`. A two-part reader response of `0 2` therefore produces a zero beside a positive judgment, and `0 0` produces two zeros. Even a single-part zero is serialized with `part: 1`. The amended loader rejects all three, so the `carry` command fails its validation before writing the set. Update `take` to write one passage-wide zero only when all parts are zero, retain only positive part judgments otherwise, and update `lines` to omit `part` on zeros. Cover mixed grades and both-zero grades as well as a round trip through the loader. Confidence: high.

[Codex Review] [HIGH] Dropping a changed zero and asking only for passages in the new pool loses a guarantee `follow` has today. If a previously judged passage is recut into a changed passage outside the new top ten and outside positive judgments’ neighbours, `follow` currently identifies its new home by shared text and sends it to grading, or lists it when no home exists. The proposed drop silently loses it. Keep the existing home-finding and listing path for changed zeros, without carrying the zero itself; `wanted` must ask for those homes even when they are outside the pool. Test a changed zero outside the pool and one with no identifiable home. Exact-hash retention is sound for an unchanged passage; dropping everything else is insufficient. Confidence: high.

[Codex Review] [HIGH] Item 1 does not by itself end the **carry** grading loop. `carry.run` calculates `wanted` once, takes the answers, and returns the set without rebuilding the pool. If a newly graded passage receives a 1 or 2, its neighbours enter `replay.pool` only after that grade is added; they can remain ungraded when the command writes the set. Repeat pooling and grading until no passage is newly wanted, while retaining earlier answers across rounds. Excluding zero neighbours prevents zero-driven expansion, but a finite snapshot already bounds the authoring loop; positive grades can still expand it. Confidence: high.

[Codex Review] [MEDIUM] The stated commit sequence goes red at item 3 unless item 2 also changes the existing serialization test. The 594 zeros must omit `part`, but `carry.lines` currently adds it, so `test_the_committed_set_is_written_as_it_is_read` fails on the first such fixture. Item 2 must update serialization and test a zero round trip **before** the fixture commit. Its planned `counts["0 dropped"]` also changes the exact count dictionaries and command output asserted in `test_carry.py`; those assertions need updating in the same commit. Confidence: high.

[Codex Review] [MEDIUM] The 594 zeros do not change scores or recorded ranks **if** their hashes and public document holders resolve, the positive judgments stay unchanged, and the same search environment is used. `replay.run` records only grades above zero, and zero contributes no gain to `scores.score`. However, `_judged` validates zeros too: a wrong document or absent hash makes replay and the golden gate fail. `record` also rewrites `recorded_on`, so it can change the baseline file on a different platform or SQLite version even with identical ranks. Verify holder resolution and compare the recorded metadata as well as ranks; do not assume a clean `record` solely from zero scores. Confidence: high.

[Codex Review] [LOW] The simpler sufficient change is to retain `follow`’s existing treatment of unresolved judgments, special-case zero only at the exact-hash carry decision, and remove the recorded-pool exclusion from `wanted`. The written lines then distinguish graded from ungraded passages without a second historical-pool mechanism, while changed judgments still receive the existing home-or-list handling. Update the old test that explicitly excludes a passage solely because the recorded pool held it. Confidence: high.

REVIEW COMPLETE
~~~~
