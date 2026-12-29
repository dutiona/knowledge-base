# Retrieval baseline

Known-answer questions on the published papers of the corpus, replayed offline against one snapshot of the store
(the golden set, [#250](https://github.com/dutiona/knowledge-base/issues/250)). This page holds the numbers; the
format of the questions, how they are written and where the snapshot is placed are in
`tests/memarchbench/fixtures/README.md`.

## The recorded run

The block below is generated: `python -m tests.memarchbench record` rewrites it, and a test fails when it differs from
the recorded run.

<!-- golden:begin -->
Snapshot `72f1d57388bfaec75d6ceebc220424572afffd41f8110f3319e743fc601bc4e1`, recorded on arm64 with SQLite 3.53.1 and sqlite-vec v0.1.9.

**0 of 152 questions were judged by the owner: provisional. Use these numbers to compare two versions of search, not as its quality.**

Questions the corpus cannot answer, kept unscored: 12.

### Questions that name their paper's own terms

24 scored questions; for 3 of them no passage states the whole answer, so their Coverage is 0.

| Leg | Coverage@5 | Coverage@10 | Coverage@20 | Recall@5 | Recall@10 | Recall@20 | nDCG@10 | MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| fts | 0.500 | 0.583 | 0.708 | 0.500 | 0.583 | 0.708 | 0.455 | 0.339 |
| vec | 0.542 | 0.667 | 0.792 | 0.542 | 0.667 | 0.792 | 0.478 | 0.466 |
| hybrid | 0.542 | 0.708 | 0.792 | 0.542 | 0.708 | 0.792 | 0.489 | 0.391 |

Answers in the first 20 of the keyword or the vector leg: 19 of 24.

### Hard questions

84 scored questions; for 0 of them no passage states the whole answer, so their Coverage is 0.

| Leg | Coverage@5 | Coverage@10 | Coverage@20 | Recall@5 | Recall@10 | Recall@20 | nDCG@10 | MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| fts | 0.250 | 0.298 | 0.345 | 0.363 | 0.423 | 0.476 | 0.264 | 0.384 |
| vec | 0.298 | 0.345 | 0.440 | 0.399 | 0.482 | 0.560 | 0.322 | 0.368 |
| hybrid | 0.310 | 0.345 | 0.452 | 0.446 | 0.482 | 0.577 | 0.328 | 0.414 |

Answers in the first 20 of the keyword or the vector leg: 41 of 84.

No judged passage in the first 20 of any leg: q0101, q0103, q0108, q0129, q0141, q0162, q0168.

### Tables, one question a paper

20 scored questions; for 0 of them no passage states the whole answer, so their Coverage is 0.

| Leg | Coverage@5 | Coverage@10 | Coverage@20 | Recall@5 | Recall@10 | Recall@20 | nDCG@10 | MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| fts | 0.050 | 0.050 | 0.150 | 0.050 | 0.050 | 0.150 | 0.100 | 0.058 |
| vec | 0.300 | 0.350 | 0.450 | 0.300 | 0.350 | 0.450 | 0.260 | 0.219 |
| hybrid | 0.100 | 0.150 | 0.350 | 0.100 | 0.150 | 0.350 | 0.159 | 0.087 |

Answers in the first 20 of the keyword or the vector leg: 9 of 20.

No judged passage in the first 20 of any leg: q0203, q0204, q0220.

### French, on three theses

12 scored questions; for 0 of them no passage states the whole answer, so their Coverage is 0.

| Leg | Coverage@5 | Coverage@10 | Coverage@20 | Recall@5 | Recall@10 | Recall@20 | nDCG@10 | MRR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| fts | 0.167 | 0.417 | 0.583 | 0.167 | 0.417 | 0.583 | 0.167 | 0.078 |
| vec | 0.500 | 0.667 | 0.833 | 0.500 | 0.667 | 0.833 | 0.376 | 0.358 |
| hybrid | 0.417 | 0.583 | 0.750 | 0.417 | 0.583 | 0.750 | 0.394 | 0.348 |

Answers in the first 20 of the keyword or the vector leg: 10 of 12.

No judged passage in the first 20 of any leg: q0226.
<!-- golden:end -->

## What the numbers mean

A question has one or several *parts*, each a fact its answer needs, and records how many; a judged passage gives one
part fully (grade 2) or in part (grade 1). Every search asks for 20 results.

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

## When the store changes

A re-ingest gives every changed passage a new hash, so the judgments, which name passages by their hash, have to be
carried to the new store before a baseline can be recorded on it
([#784](https://github.com/dutiona/knowledge-base/issues/784)).

1. Place the new snapshot beside the recorded one (`tests/memarchbench/fixtures/README.md`) and keep the recorded one.
2. `python -m tests.memarchbench carry --snapshot <sha256>`. It prints how many judgments it kept, carried by their
   span, carried whole, covered, sent to grading and listed. A listed judgment stops it, with nothing written: its
   document is no longer in the store (name a renamed one with `--renamed <old folder/file>=<new folder/file>`), or no
   new passage of its document shares a word with it (its text is gone: take the judgment out of the set by hand).
3. Have the two readers grade the batches it wrote under `~/.local/share/knowledge-base/golden/<sha256>/`, with the
   prompts of the set, and keep each reader's answer in a file.
4. `python -m tests.memarchbench carry --snapshot <sha256> --grades <reader 1's files> --grades <reader 2's files>`
   writes the set for the new store: `--grades` once for each reader, with that reader's file for each batch. A pair of grades two apart is written with the lower one and listed in `for-owner.md`, for the owner. One reader
   alone writes no set.
5. `python -m tests.memarchbench record --snapshot <sha256>`, then commit the set, the recorded run and this page.

Both stores must hold the embedder the query vectors were made with: `carry` refuses another one. A change of
embedder is not carried yet; `embed --snapshot` makes the vectors for a new one, and the pools then have to be graded
as for a new set.

**What is carried.** Only what is certain: a judgment follows when its judged text is still in a passage of the same
document, character for character but for runs of white space. A full answer (grade 2) follows its span, into every
passage that holds it; any other judgment follows only a passage that holds the whole judged passage. Nothing else is
guessed: it is graded again, in the new passages of its document that share its words, unless a carried judgment
already speaks for those passages and that part (it is then counted as covered). So is every passage of a question's
pool that has no judgment: a written judgment, a 0 too, is the only record that a passage was graded, since the pool is
made by the search of the day. A 0 follows only a passage that did not change; else it is dropped and counted, because
a passage that holds its text may hold an answer beside it. One run asks once: when its readers find an answer, run
`carry` again on the same snapshot, until it asks nothing, so that the answer's neighbours are graded too.

**What it costs.** On a re-cut of 45 of the 260 papers, 281 of the 288 judgments were carried, 7 went to grading, and
the readers were given 95 passages in all, and no pair of their grades was two apart. That was measured when `carry`
still took the recorded pool as graded. It reads the written grades alone since then. In the recorded pools of the scored
questions, every passage of a published paper has a grade for each part of its question (#793). The count on a re-cut was not made again.

A new store's baseline is a new baseline: it is not compared with the old one. Two overlapping passages that both
hold an answer both take its grade, so the best possible order of nDCG can change with the cut alone.

## Limits

- **The gate sees judged passages of grade 1 or 2 in the first 20, and nothing else.** A wrong passage that
  rises, or an answer nobody has judged, shows only when it moves one of them.
- **Two sets, still small by kind.** The first 24 questions name the terms of the paper they expect, which favours the
  keyword leg. The 84 hard ones hold 12 to 22 of each kind: enough to see that a kind is found far more or far less
  often than another, not to tell apart two versions of search on one kind, where a difference of two or three
  questions is within chance. Do not read Coverage against the 60% and 80% thresholds of #250: that decision needs
  questions judged by the owner.
- **A grade of 0 is softer than a grade of 2.** Fresh readers given only passages graded 0 found no full answer among
  200, and a partial one in about one of twelve. Coverage and Recall count full answers only; nDCG also counts the
  partial ones, so it moves with that line. It can also fall when more answers are known, because its best order then
  holds more of them: grading 746 passages more took the first set from 0.611 to 0.495 in `hybrid`, although search ranks
  every passage as before.
- **The hard set is one that search often misses, on purpose.** It was kept although two of
  the checks set for it in advance failed: `tests/memarchbench/fixtures/README.md` says which, and why. The gate says
  nothing of a question for which no leg finds a judged passage, until one enters.
- **The third set is two small sets, scored apart.** 20 questions on tables, one a paper, asked in plain words where
  the rows speak in abbreviations; 12 questions in French on three theses of one folder. They show where search is
  weak, on purpose, and are too few to compare two versions of search on their own
  (`tests/memarchbench/fixtures/README.md`). The other tables do not count them.
- **On the table questions the vector leg alone finds more than the fusion**: Coverage@5 of 0.300 against 0.100. For
  four questions (q0202, q0210, q0213, q0219) the full answer stands at rank 1 to 4 of the vector leg and at rank 10 to
  14 of the fused list; for three of them the keyword leg does not hold it in its first 20 at all. No question goes
  the other way. Why the keyword leg misses is not shown here: tables speak in abbreviations and these questions in
  plain words, which is a likely reason and no more. This is 20 questions: it says where to look, and decides nothing
  about how to fuse.
- **The questions the corpus cannot answer are not replayed.** They wait for a rule of abstention to test.
- **Recall equals Coverage in the first table**, whose questions have one part. They differ in the second, where
  some have two.
- **In the first set, a grade depends on what else was in the pool**: a near-answer beside a better passage was graded
  1, so Coverage is a lower bound (`tests/memarchbench/fixtures/README.md`). The passages graded since, and the hard set's,
  were graded one by one.
- **The runs ask for 20 results, and their first 10 are what the tool's default of 10 returns**: the fusion ranks the
  first 30 passages of each leg whatever the number asked for, up to 30 (#810). Before that the order depended on the
  number asked for, and the runs recorded a deeper fusion than a default search made.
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
