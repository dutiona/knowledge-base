Reviewer: gpt-6.1-terra via codex-headless-round.sh

~~~~
[Codex Review] [HIGH] The fill guarantee fails under concurrent deletion. With `top_k=100`, one leg empty and the other holding 101 eligible passages, the new depth retrieves 100. If one is deleted before the final fetch, the loop returns 99 even though 100 remain; today’s depth of 300 retrieves the replacement. The same applies with filters or `among`. Add this case to the test and decide whether to retain refill headroom or qualify the guarantee.

[Codex Review] [HIGH] A default request with reranking changes depth from 60 to 30: `rerank_top_n` defaults to 20, and today’s multiplier applies to it. A passage ranked 31st in both legs can enter today’s fused top 20 and be scored by the reranker, but the proposed search never sees it. Qualify “no default search changes” and test the reranked path.

[Codex Review] [MEDIUM] The proposed regression fixture cannot have 40 passages between ranks 31 and 60 in either leg: those ranks contain only 30 positions. Use a realizable ranking and verify that it fails under the current formula before implementing the change.

[Codex Review] [MEDIUM] Commit 1 leaves the golden gate red until commit 2. The plan expects judged ranks to move, and `test_the_ranking_is_the_recorded_one` fails on any move. Commit the implementation, recorded baseline and generated page together if each commit must pass the gate.

[Codex Review] [MEDIUM] The replay does not establish that the recorded first 10 are identical to a default search: `replay.run` records only judged grade-1 or grade-2 passages, not the complete result lists. Compare the full lists directly on the snapshot before making that claim. The checked-in baseline page also reports 44 scored questions, whereas the plan claims 108; verify which snapshot and question set produced the supplied measurements before attributing them to this run.

[Codex Review] [LOW] Scope the prefix guarantee to unchanged data, search options and successful, consistent reranker behavior. FTS orders only by score; sqlite-vec selects its limited set before Python breaks equal-distance ties by ID. Fixed depth removes the request-size difference for otherwise identical calls, but neither establishes a stable ordering across changes to the store or execution environment. The existing claim that single-leg prefixes already never depend on request size is also too strong for equal-distance vectors at a changing KNN cutoff.

[Codex Review] [LOW] `tests/test_search.py` depends on the multiplier to place filter decoys beyond the retrieval limit. Its replacement must still exceed the new depth of 30 for the tested requests; simply removing the multiplier would weaken that test. The proposed maximum depth is 500, below sqlite-vec’s documented 4096-row KNN limit, so no limit increase is needed.

REVIEW COMPLETE
~~~~
