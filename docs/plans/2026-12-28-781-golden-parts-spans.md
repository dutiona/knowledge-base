# feat(eval): record a question's parts and where a full answer lies in its passage (#781)

## Outcome

The golden set is at schema 3. A question records how many parts its answer has, a judgment of relevance 2 may record
where the answer lies in its passage as two offsets, and one passage may be judged once for each part. The scores read the
parts from the question. No grade, no recorded rank, no score and no line of the baseline page changes. A later ticket
uses the spans to carry judgments over a re-ingest; nothing here carries anything.

## Constraints

- `"parts"`: a positive integer on every question, required. A judgment's `part` is within it. For the committed set it
  is the number of distinct parts its judgments name today, so no score moves; a question the corpus cannot answer has 1.
- `"span": [start, end]`: optional, on a judgment of relevance 2 only. Two integers, `0 <= start < end`,
  `end - start <= 600`. Offsets count characters of the passage's stored text. No paper text enters the repository.
- The loader has no snapshot: it checks the shape only. With the snapshot, a test checks that `end` is within the passage.
- A question may hold two judgments of one passage when their parts differ; two for one part are refused.
- Scores: the parts of a question are `1..parts`. Coverage and Recall read, for each part, the passages judged 2 for it.
  In nDCG a passage counts once, with the highest of its grades, in the ranking and in the best possible order. MRR
  reads the first passage judged 2 for any part.
- How a span is established: a model reader is shown the question, the part and the passage, and quotes the words that
  answer. The quote becomes a span only if it stands in the passage character for character and is at most 600
  characters long. A second model reader is shown the question, the part and the quote alone, and says whether it
  answers. A 2 whose quote does not answer keeps its grade, gets no span, and is listed for the next grading. No grade
  changes here.
- The recorded run (`golden_baseline.json`) and the generated block of `docs/reference/retrieval-baseline.md` do not change.

## Implementation sequence

- [ ] **1. Schema 3 in the loader.** Files: `tests/memarchbench/golden.py`, `tests/memarchbench/test_golden.py`,
  `tests/memarchbench/fixtures/golden_queries.jsonl`, and the tests that build a `Question` (`test_replay.py`,
  `test_scores.py`). Red: `uv run pytest tests/memarchbench/test_golden.py -q` fails on the new cases. Tests: a line with
  `parts` and a span loads; a missing or non-positive `parts`, a `part` beyond `parts`, a span that is not two integers,
  that is empty, reversed, negative or longer than 600, a span on a judgment of relevance 1, and a passage judged twice for
  one part are each refused by their rule; a passage judged for two parts loads. Change: `Question.parts: int`,
  `Judgment.span: tuple[int, int] | None`, `schema must be 3`; the committed lines rewritten with `"schema": 3` and
  `"parts"`, by a script that changes nothing else. Green: the same command, and `uv run pytest tests/memarchbench -q`.
  Commit: `feat(eval): record a question's parts and a full answer's span (schema 3)`.
- [ ] **2. The scores read the question's parts.** Files: `tests/memarchbench/scores.py`,
  `tests/memarchbench/test_scores.py`. Red: `uv run pytest tests/memarchbench/test_scores.py -q` fails on the new cases.
  Tests: a question of two parts whose second part has no judgment is not covered and has Recall 0.5 when the first is
  found; a passage judged 2 for both parts covers both; a passage judged 2 and 1 counts as 2, once, in nDCG and in its
  ideal. Change: `missed` and `score` as the Constraints say. Green: the same command. Commit: `feat(eval): score a
  question by the parts it records`.
- [ ] **3. A span lies inside its passage.** Files: `tests/memarchbench/replay.py`,
  `tests/memarchbench/test_replay.py`, `tests/memarchbench/test_retrieval_quality.py`. Red: `uv run pytest
  tests/memarchbench/test_replay.py -q` fails (no such name). Tests, on the made-up store of `test_replay.py`: a span that
  ends within the passage gives no fault, one that ends beyond it is named by question and passage; the snapshot-side test
  asserts no fault on the committed set. Change: `replay.span_faults(conn, questions) -> list[str]`. Green: the same
  command, and `GOLDEN_SNAPSHOT=required uv run pytest tests/memarchbench -q -m slow`. Commit: `test(eval): check that a
  span lies inside its passage`.
- [ ] **4. The spans of the committed set.** Files: `tests/memarchbench/fixtures/golden_queries.jsonl`,
  `tests/memarchbench/fixtures/README.md`. No new executable behaviour: items 1 and 3 check the data. Change: the spans
  established as the Constraints say; the README's format section at v3, with `parts`, `span`, how a span is established
  and how many of the 85 judgments of relevance 2 have one. Green: `uv run pytest tests/memarchbench -q`, the golden gate,
  and `uv run python -m tests.memarchbench record` leaving `git status` clean. Commit: `feat(eval): the spans of the
  committed set's full answers`.

## Documentation

`tests/memarchbench/fixtures/README.md`: the format at v3 with a sample line holding `parts` and a `span`; what a span is
and is not (offsets, not text; shortest stretch that states the part's answer; absent when the answer is spread, as in a
table); how the spans were established and the counts. `docs/reference/retrieval-baseline.md`: its "What the numbers
mean" says that a question records its parts; the generated block does not change.

## Testing

Unit tests of the loader and of the scores on made-up lines; a test of the span check on the made-up store; the
snapshot-side tests on the committed set, which run where the snapshot is. No test opens a network or an embedder.

## Verification

Every command of `AGENTS.md`'s Verify, in order, at the final head with a clean tree, the golden gate included
(`GOLDEN_SNAPSHOT=required uv run pytest tests/memarchbench -q -m slow`). Then `uv run python -m tests.memarchbench
record` must leave the tree clean: the recorded run and the baseline page are the same bytes. The image step does not
run: no image input changes.

## Resolution

The one independent review (agy, `gemini-4-hydrogen-medium`; Codex was out of quota) read the plan and the code it names and
reported no finding: nothing to resolve.
