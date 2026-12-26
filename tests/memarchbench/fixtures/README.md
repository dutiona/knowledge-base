# Golden set fixtures (#250)

Known-answer questions on the published papers of the corpus, replayed offline against one snapshot of the store.
The numbers they give are on one page, [the retrieval baseline](../../../docs/reference/retrieval-baseline.md); this
file holds the format and the procedures, and repeats none of those numbers.

| File | Holds |
| --- | --- |
| `golden_queries.jsonl` | the questions and their judgments, format v2 below |
| `golden_vectors.jsonl` | one query vector per question, and the identity of the embedder that made them |
| `golden_baseline.json` | the snapshot's sha256, where the run was recorded, and the recorded ranks |

## Format v2

One JSON object per line. An unknown field is refused, and so is anything that could publish private text: the loader
(`golden.load_questions`) lists every broken rule by question id.

```json
{"schema": 2, "id": "q0031", "query": "…", "source": "seeded", "type": "comparison", "category": "same_subject",
 "judged_by": "model", "answer_note": "one sentence, in our own words",
 "judgments": [{"doc": "agent-memory/gavish2014optimal.pdf", "content_hash": "0123456789abcdef", "relevance": 2, "part": 1}]}
```

- `type`: `single_hop`, `multi_hop`, `comparison` or `temporal`.
- `category`: `named_terms` (the question names its paper's own terms), `paraphrase`, `same_subject` (two papers, one
  part each), `table_or_footnote`, `unanswerable`.
- `judgments`: the passages that answer, never their text. `doc` is the last two components of the passage's source
  URI and must be in a folder of published papers (`golden.PUBLIC_FOLDERS`); `content_hash` is the store's 16-character
  hash of the passage; `relevance` is 2 (answers the part fully), 1 (in part) or 0 (rejected); `part` (default 1) is
  the fact the passage gives. Passages of one part are alternatives; an answer needs every part.
- An `unanswerable` question has no judgment and is not scored. Any other question is scored: *judged* when every part
  has a grade-2 passage, *missed* otherwise (it can never be covered, and it is kept). A draft is not committed.
- `judged_by`: `model` or `owner`. A line judged by a model is **provisional**: the set may compare two versions of
  search, never state how good search is.
- `source`: `seeded`. Queries from the query log are the set's first source, and they are not here yet: a `query_log`
  line is refused until its release rule exists, so that no real query is published by accident.
- `answer_note`: the expected answer in our own words. No verbatim text of a paper is ever committed.

## How the questions were judged

The 24 questions are the ones #250 started from, all `named_terms`: each names the terms of the paper it expects. They
had expected papers and no passage. Their passages were graded on 2026-12-26:

1. **The pool.** `python -m tests.memarchbench pool <id>` prints the passages to grade: the first 10 of every run, the
   passages the question already names and their neighbours in the document, shuffled, each under its hash. The output
   holds paper text: it stays out of the repository.
2. **Two graders, blind.** Claude (Sonnet) and a model of another maker (Gemini 4 Hydrogen, medium, through agy) each
   graded the same pool, neither seeing the other's grades. The second received the question and passages of public
   documents, nothing else.
3. **The lower grade stands.** Grades 1 and 2 are committed; a passage both did not grade is simply not listed. 19
   questions have a grade-2 passage. The 5 others (q0006, q0010, q0018, q0022, q0024) are kept as missed questions: no
   passage of their pool states the answer, so they score 0 until a search finds one that does.

Every question is `judged_by: model`: the set is provisional until its owner has judged it.

**What these grades are worth.** A grade depends on what else is in the pool. Given 8 pools from which every passage
graded 2 had been removed, the second grader gave a 2 in 2 of them, to 4 passages that both graders had graded 1 beside
the better passage. So the line between 1 and 2 is soft, and Coverage is a lower bound where a near-answer was
graded 1.

## The hard categories have no question yet

The format knows four more categories (`paraphrase`, `same_subject`, `table_or_footnote`, `unanswerable`). A procedure
to write them was tried twice, on 16 questions each time, against four tripwires set before the first trial, and failed
both times. Nothing of those trials is committed. The procedure: draw the passage first from a seeded sequence, never
from a search result; state its fact in one's own words; have a fresh agent that sees only that sentence write the
question; pool, grade blind twice, keep the lower grade.

| Tripwire, on the trial's 12 answerable questions | Needed | Trial 1 | Trial 2 |
| --- | --- | --- | --- |
| Answered in the first 5 by one of `fts`, `vec`, `hybrid` and not by another | at least 5 | not computed | 5 |
| The chosen passage is in the first 20 of `fts` or `vec` | at least 9 | not computed | 10 |
| The second grader, blind, grades the chosen passage of every part 2 | at least 10 | **8** | 11 |
| Planted pools, the answer removed, in which the second grader finds an answer | at most 1 of 8 | not run | **2** |

- Trial 1 failed the third: the questions asked for more than the chosen passage states by itself. Trial 2 told the
  writer to state one fact the passage states completely, and passed it.
- Trial 2 failed the fourth, as described above. Its first figure is at the threshold, and rests on a reading: a
  question counts as answered when any passage the two graders settled at 2 is in the first 5. Counting only the
  passage the writer chose, it is 4, which fails.
- Two checks that ran only after grading failed too: 3 of the 4 paraphrase questions shared with their passage a word
  that fewer than 1% of the passages hold, and one question held a run of 8 words of a stored passage.

A third trial changes the instructions after two failures: that is the owner's decision, and it is not taken.

## The query vectors

`python -m tests.memarchbench embed` embeds the questions that have no vector, under the production
`KNOWLEDGE_BASE_EMBED_*` declaration and with that embedder running. It is the only command that needs an embedder.
It refuses an embedder that does not reproduce three passages of the snapshot, and writes nothing unless each new
vector searches as the live query does, in `vec` and in `hybrid`.

## The snapshot

The store the questions are replayed on is not in the repository: it holds the text of the papers. It is the file
whose sha256 is `snapshot_sha256` in `golden_baseline.json`, placed at

    ~/.local/share/knowledge-base/snapshots/<sha256>.db

read-only, with no `-wal` or `-shm` beside it. The harness hashes it, copies it into memory and never writes to it.
On a machine without it, the two tests of `test_retrieval_quality.py` skip; under `GOLDEN_SNAPSHOT=required` they fail.

Keep every snapshot a committed set was judged on: it is the text behind the hashes, and the only way to carry the
judgments over to a store that cuts the papers differently.

**Rebuilding it.** The corpus is private, so only its holder can rebuild: its folder holds a `manifest.csv` that names
every PDF by sha256 and stays beside the snapshot. At the release that built the snapshot (v0.2.0-rc.5), under the
identity recorded in the first line of `golden_vectors.jsonl`:

    uv run knowledge-base-ingest --db rebuilt.db ingest <corpus root>

A rebuild holds the same passages in other bytes. It is adopted by writing its sha256 in `golden_baseline.json` by
hand, once every judgment resolves on it and `python -m tests.memarchbench record` changes no rank.
