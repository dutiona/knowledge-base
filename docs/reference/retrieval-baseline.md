# Retrieval baseline

Known-answer questions on the published papers of the corpus, replayed offline against one snapshot of the store
(the golden set, [#250](https://github.com/dutiona/knowledge-base/issues/250)). This page holds the numbers; the
format of the questions, how they are written and where the snapshot is placed are in
`tests/memarchbench/fixtures/README.md`.

## The recorded run

The block below is generated: `python -m tests.memarchbench record` rewrites it, and a test fails when it differs from
the recorded run.

<!-- golden:begin -->
Snapshot `72f1d57388bfaec75d6ceebc220424572afffd41f8110f3319e743fc601bc4e1`, recorded on arm64 with SQLite 3.53.1 and sqlite-vec v0.1.6.

**0 of 48 questions were judged by the owner: provisional. Use these numbers to compare two versions of search, not as its quality.**

Questions the corpus cannot answer, kept unscored: 4.

### Questions that name their paper's own terms

24 scored questions; for 5 of them no passage states the whole answer, so their Coverage is 0.

| Leg | Coverage@5 | Coverage@10 | Coverage@20 | Recall@5 | Recall@10 | Recall@20 | nDCG@10 | MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| fts | 0.500 | 0.583 | 0.667 | 0.500 | 0.583 | 0.667 | 0.578 | 0.337 |
| vec | 0.542 | 0.667 | 0.792 | 0.542 | 0.667 | 0.792 | 0.579 | 0.466 |
| hybrid | 0.542 | 0.708 | 0.792 | 0.542 | 0.708 | 0.792 | 0.618 | 0.393 |

Answers in the first 20 of the keyword or the vector leg: 19 of 24.

### Hard questions

20 scored questions; for 0 of them no passage states the whole answer, so their Coverage is 0.

| Leg | Coverage@5 | Coverage@10 | Coverage@20 | Recall@5 | Recall@10 | Recall@20 | nDCG@10 | MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| fts | 0.250 | 0.300 | 0.400 | 0.350 | 0.400 | 0.450 | 0.281 | 0.380 |
| vec | 0.350 | 0.450 | 0.500 | 0.475 | 0.550 | 0.575 | 0.395 | 0.464 |
| hybrid | 0.400 | 0.500 | 0.500 | 0.475 | 0.575 | 0.575 | 0.424 | 0.481 |

Answers in the first 20 of the keyword or the vector leg: 11 of 20.

No judged passage in the first 20 of any leg: q0101, q0103, q0108.
<!-- golden:end -->

## What the numbers mean

A question has one or several *parts*, each a fact its answer needs; a judged passage gives one part fully (grade 2) or
in part (grade 1). Every search asks for 20 results.

- **Coverage@k**: the share of questions for which every part has a grade-2 passage in the first *k* results.
- **Recall@k**: the share of a question's parts that have one, averaged over the questions.
- **nDCG@10**: the graded passages found in the first 10, weighted by rank, against the best order the question's own
  judgments allow.
- **MRR**: one over the rank of the first grade-2 passage, 0 when none is in the first 20.
- **The legs**: `fts` is the keyword search alone, `vec` the vector search alone, `hybrid` their fusion, which
  `search_index` runs by default.

## When a change moves the ranking

The gate has no threshold: any judged passage at another rank than recorded fails it, a better rank included.

1. Run `python -m tests.memarchbench record` on the host that holds the snapshot.
2. Read the diff of `tests/memarchbench/fixtures/golden_baseline.json`: it has one line per question, so it names
   every question that moved.
3. For each question that lost its answer, run `python -m tests.memarchbench pool <id>` with the new code and grade
   what is new, before believing the loss: an unjudged passage counts as irrelevant.
4. Commit the recorded run and this page with the change, and name the questions that moved in the pull request.

To run the gate: `GOLDEN_SNAPSHOT=required uv run pytest tests/memarchbench -q -m slow`. It is a step of the
repository's Verify list (`AGENTS.md`), run at the final head of every pull request. Without the variable the two
tests skip on a machine that does not hold the snapshot; with it they fail there, and the pull request says so.

## Limits

- **The gate sees judged passages of grade 1 or 2 in the first 20, and nothing else.** A wrong passage that rises, an
  unjudged one that moves, and a missed question whose answer is now found all leave it green.
- **Two small sets.** The first 24 questions name the terms of the paper they expect, which favours the keyword leg.
  The 20 hard ones that are scored have 4 of each kind (a paraphrase, two papers, two passages of one paper, a table, a
  section's own words), which says nothing of a kind taken alone. A difference of one or two questions between two
  versions is within what sets of this size can tell apart by chance.
- **The hard set is one that search mostly misses, on purpose.** Its questions were kept although two of the four checks
  set for them in advance failed (`tests/memarchbench/fixtures/README.md` says which, and why). For three of them no leg
  has a judged passage in its first 20: the gate says nothing of those until one enters.
- **The questions the corpus cannot answer are not replayed.** They wait for a rule of abstention to test.
  Do not read Coverage against the 60% and 80% thresholds of #250: that decision needs questions of every kind, judged
  by the owner.
- **Recall equals Coverage in the first table**, whose questions have one part. In the second, a question in two parts
  with one of them found counts for half in Recall and for nothing in Coverage.
- **A grade depends on what else was in the pool**: a near-answer beside a better passage was graded 1. Coverage is a
  lower bound (`tests/memarchbench/fixtures/README.md`).
- **The order depends on the number of results asked for**: each leg contributes three times that number of
  candidates to the fusion. The runs ask for 20; the tool's default of 10 fuses a shallower pool.
- **Another CPU, or another build of SQLite or sqlite-vec, may order near-equal distances differently.** Record on the
  host that gates. A dependency change that moves a rank is a ranking change, recorded like any other; a second gating
  platform gets a recorded run of its own when it exists.

## Tried and dropped: the folder boost

The search multiplied by 1.15 the fused score of each hit whose folder was among the 5 folder summaries nearest to the
query. It was removed ([#713](https://github.com/dutiona/knowledge-base/issues/713)): these questions showed a harm to
documents outside the summarised folders and no gain beyond chance. Each row compares the search with the boost against
the search without it, on the corpus as it is and on a copy where a fixed half of the file documents was moved outside
the folders.
A question is *lost with the boost* when its answer is in the first 10 without the boost and not with it, *gained* in
the reverse case; the last column is the mean change of nDCG@10 with its 95% bootstrap interval.

| Folder boost, on against off | Lost with the boost | Gained with the boost | nDCG@10, on minus off |
| --- | ---: | ---: | --- |
| vec, the corpus as it is | 0 | 0 | +0.000 [+0.000, +0.000] |
| vec, half of the file documents outside the folders | 0 | 1 | -0.018 [-0.064, +0.016] |
| hybrid, the corpus as it is | 0 | 0 | +0.000 [+0.000, +0.000] |
| hybrid, half of the file documents outside the folders | 2 | 0 | -0.029 [-0.064, -0.001] |

The moved half kept the folder summaries of the whole corpus. A judged set with questions that depend on the folder,
large enough to tell +0.02 of nDCG@10 from 0, would reopen the question.
