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
