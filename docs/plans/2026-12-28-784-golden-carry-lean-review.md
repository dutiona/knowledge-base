Reviewer: gemini-4-hydrogen-medium via agy-review-round.py

~~~~
Michaël, here is my review of [.review/plan-784.md](.review/plan-784.md) against `tests/memarchbench/` and [retrieval-baseline.md](docs/reference/retrieval-baseline.md).

[Antigravity Review] [HIGH] `carry.take` has no rule when a carried judgment and a reader answer hit the same `(question, content_hash, part)`, which causes `golden.load_questions()` to reject the written set. On a two-part question, a passage `P` can be carried for `part=1` (Case 1, 2, or 3, possibly with a `span`) while a `part=2` judgment falls into Case 4 and pulls `P` into the batch via 8-word overlap. Because two-part batches are graded as `<question id> <passage hash> <grade a> <grade b>`, the readers return a grade for both parts on `P`: appending both fails `_faults` in [golden.py](tests/memarchbench/golden.py#L137-L139) (`"a passage is judged twice for one part"`), while overwriting drops the carried `span` or downgrades a carried `2`. `carry.take` should keep any already-carried `(content_hash, part)` and only take reader grades for uncarried parts.

[Antigravity Review] [MEDIUM] Case 2 span matching normalizes whitespace runs to a single space, which can produce a raw `[new_start, new_end]` span longer than `SPAN_LIMIT` (`600` in [golden.py](tests/memarchbench/golden.py#L46)). If the new passage has extra newlines or spaces inside the matched answer, `new_end - new_start > 600` will fail `_is_span` in `golden.load_questions()`. `carry.follow` needs to map normalized match positions back to raw `new` offsets and handle spans whose raw length exceeds `SPAN_LIMIT` (either keeping a spanless `2` or sending it to Case 4).

[Antigravity Review] [MEDIUM] `--renamed <old key>=<new key>` is not checked with `golden._is_public` before carrying judgments into `fixtures/golden_queries.jsonl`. The plan restricts batches to public documents, but if `--renamed` maps an old key to a non-public folder (one not in `PUBLIC_FOLDERS` in [golden.py](tests/memarchbench/golden.py#L28-L36)), Case 1–3 would write a private document's name into `fixtures/golden_queries.jsonl` unless `carry` rejects non-public target keys up front (and validates the output with `golden._faults` before writing).

[Antigravity Review] [MEDIUM] Two stated constraints have no test in the implementation sequence: (1) `carry` stopping and writing no batch files when a judgment's document is in neither the new snapshot nor `--renamed` (Item 1 only tests that `follow` lists it, and Item 3 only tests writing nothing on missing answers), and (2) splitting `pools.md` into separate folders for one-part and two-part questions (Item 2 does not assert the two-folder layout).

[Antigravity Review] [LOW] The CLI specification for `carry`'s snapshot argument is inconsistent across the plan: `Outcome` writes `carry <snapshot>` (positional), `Constraints` writes "`embed`, `carry` and `record` take `--snapshot <sha256>`", and `Documentation` writes `carry` with no flag. Align all three on `--snapshot <sha256>`.

REVIEW COMPLETE
~~~~
