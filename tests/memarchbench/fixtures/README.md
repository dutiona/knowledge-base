# Golden set fixtures (#250)

Known-answer questions on the published papers of the corpus, replayed offline against one snapshot of the store.
The numbers they give are on one page, [the retrieval baseline](../../../docs/reference/retrieval-baseline.md); this
file holds the format and the procedures, and repeats none of those numbers.

| File | Holds |
| --- | --- |
| `golden_queries.jsonl` | the questions and their judgments, format v3 below |
| `golden_vectors.jsonl` | one query vector per question, and the identity of the embedder that made them |
| `golden_baseline.json` | the snapshot's sha256, where the run was recorded, and the recorded ranks |

## Format v3

One JSON object per line. An unknown field is refused, and so is anything that could publish private text: the loader
(`golden.load_questions`) lists every broken rule by question id.

```json
{"schema": 3, "id": "q0031", "query": "…", "source": "seeded", "type": "comparison", "category": "same_subject",
 "judged_by": "model", "parts": 2,
 "judgments": [{"doc": "agent-memory/gavish2014optimal.pdf", "content_hash": "0123456789abcdef", "relevance": 2, "part": 1,
                "span": [212, 431]}]}
```

- `type`: `single_hop`, `multi_hop`, `comparison` or `temporal`.
- `category`: `named_terms` (the question names its paper's own terms), `paraphrase`, `same_subject` (two papers, one
  part each), `two_part` (one paper, two passages, a fact in each), `table_or_footnote`, `section_words` (a query typed
  with a section's own words), `unanswerable`.
- `judgments`: the passages that answer, never their text. `doc` is the last two components of the passage's source
  URI and must be in a folder of published papers (`golden.PUBLIC_FOLDERS`); `content_hash` is the store's 16-character
  hash of the passage; `relevance` is 2 (answers the part fully), 1 (in part) or 0 (rejected); `part` (default 1) is
  the fact the passage gives. Passages of one part are alternatives; an answer needs every part. One passage may be
  judged once for each part.
- `parts`: how many facts the answer needs. It is recorded, and not read off the judgments, so that a part whose
  judgments are all lost stays a part of the question.
- `span`, on a judgment of relevance 2 only: where the answer lies in the passage's stored text, as two character
  offsets, at most 600 apart. Offsets are not text. It is the shortest stretch that states the part's answer; a 2
  without a span was given for the passage as a whole, as every 1 is: so it is when the answer is spread, as over the
  rows of a table. The loader checks a span's shape, and the
  snapshot-side test that it lies inside its passage. Spans are there to follow a full answer over a new cut of its
  paper ([#250](https://github.com/dutiona/knowledge-base/issues/250)); `carry` reads them
  (`docs/reference/retrieval-baseline.md`, "When the store changes").
- An `unanswerable` question has no judgment and is not scored. Any other question is scored: *judged* when every part
  has a grade-2 passage, *missed* otherwise (it can never be covered, and it is kept). A draft is not committed.
- `judged_by`: `model` or `owner`. A line judged by a model is **provisional**: the set may compare two versions of
  search, never state how good search is.
- `set`, on some questions only: `tables` or `french-theses` (`golden.SETS`). A question that names a set is scored
  under that set's own heading and in no other table; a question without the field belongs to the first sets.
  The format stays v3, and a reader older than this field refuses a line that holds it: the fixture and its reader
  change together.
- `source`: `seeded`. Queries from the query log are the set's first source, and they are not here yet: a `query_log`
  line is refused until its release rule exists, so that no real query is published by accident.

No text of a paper is committed: a `slow` test refuses a question that holds a run of 8 words of a stored passage.

## How the questions were judged

### The first 24

They are the questions #250 started from (q0001 to q0024), all `named_terms`. They had expected
papers and no passage. Their passages were graded on 2026-12-26:

1. **The pool.** `python -m tests.memarchbench pool <id>` prints the passages to grade: the first 10 of every run, the
   passages the question already names and their neighbours in the document, shuffled, each under its hash. The output
   holds paper text: it stays out of the repository. The pools graded on 2026-12-26 came from the seven runs of #719,
   four of which are gone.
2. **Two graders, blind.** Claude (Sonnet) and a model of another maker (Gemini 4 Hydrogen, medium, through agy) each
   graded the same pool, neither seeing the other's grades. The second received the question and passages of public
   documents, nothing else.
3. **The lower grade stands.** Grades 1 and 2 were committed then, and the grades of 0 in December 2026 (below); a
   passage both did not grade is simply not listed. 19
   questions had a grade-2 passage. Of the 5 others, q0022 got one and q0024 two when the rest of their pools was graded
   (below); q0006, q0010 and q0018 are kept as missed questions: no passage of their pool states the answer, so their
   Coverage is 0 until a passage that does is found and judged.

**What these grades are worth.** A grade depends on what else is in the pool. On 8 pools of other questions, from
which every passage graded 2 had been removed, the second grader gave a 2 in 2 of them, to 4 passages that both graders
had graded 1 beside the better passage. So the line between 1 and 2 is soft, and Coverage is a lower bound where a
near-answer was graded 1.

### The 24 hard ones

They come from the third trial of a procedure to write questions that search cannot find by a rare word (q0101 to q0124,
2026-12-26), 4 in each category but `named_terms`. #716 holds the procedure, #719 the first two trials, which failed.

1. **Draw, then write blind.** A passage is drawn at random. A Claude model states its fact in other words, and
   another that sees only that sentence writes the question. Neither text may share with the passage a word that fewer
   than 1% of the stored passages hold, nor hold 8 words in a row of any stored passage. The four `section_words`
   queries skip this: they are the passage's words on purpose.
2. **Grade blind**, with the same two graders and the lower grade standing, but each passage graded as if it were the
   only one. An `unanswerable` question stays when both grade every passage 0, over three wordings; the first is here.
3. **Four tripwires, set before the draw and read on 12 of the questions**: 4 `paraphrase`, 4 `same_subject`, 4
   `table_or_footnote`.

   | Tripwire | Needed | Found |
   | --- | --- | --- |
   | answered in the first 5 by one leg and not by another | at least 5 | **4, failed** |
   | every chosen passage in the first 20 of the keyword or the vector leg | at least 9 | **5, failed** |
   | the chosen passage of every part graded 2 by the second grader | at least 10 | 11 |
   | an answer found in a pool from which the graded passages were removed | at most 1 of 8 | 0 |

**The trial failed by its own rule, and the rule was changed afterwards.** The owner was asked whether to keep the
questions that search misses, and answered yes. The second tripwire was dropped: once a question shares no rare word with
its passage, it measures the search and not the question. The first one's miss stands. The other two bear on the
questions themselves: their passages answer them, and the grader does not invent answers.

Every question of these two sets is `judged_by: model`: provisional until the owner has judged it.

### The spans

Of the 85 judgments of relevance 2 that these two sets were made with, 67 have a span (the 33 added since are counted
below). A model reader was shown the question, the part and the passage,
and quoted the shortest stretch that answers; the quote became a span only when it stands in the passage character for
character and is at most 600 characters long (2 gave none: the answer is spread over more than that). A second
model reader was then shown the question, the part and the quote alone, and said whether it answers: for 16 it
said no. Those judgments keep their grade and have no span; they are listed for the next grading. No grade was changed.

### The 72 of December 2026

They bring the set to 120 questions (q0125 to q0196), by the procedure of the 24 hard ones, in a mix the owner chose:
18 `paraphrase`, 18 `same_subject` (8 comparisons, 10 that ask what an earlier and a later work did), 10
`table_or_footnote`, 10 `two_part`, 8 `section_words` and 8 `unanswerable`. `test_the_set_meets_its_floors` holds the
set to the floors of #716.

1. **The draw.** A new seeded sequence, `random.Random(2501)`, among the passages of at least 400 characters of the
   public folders, taken folder by folder in proportion to their papers (31, 21, 10 and 10 questions; none for the folder
   of one paper), without the 2,339 passages that hold a damaged character. It is not the trial's sequence continued.
   80 draws were used and about 110 skipped: reference lists, figure text, tables of contents, code, and for a question
   on two papers a drawn passage with no subject in common with the papers drawn beside it.
2. **Written blind.** As before, by two Claude models, the second seeing the restated fact only. 42 of the 64 written
   questions shared a rare word with their passage at the first writing and were written again with those words refused,
   up to four times; one French question kept one such word, which was replaced by hand. None holds 8 words in a row of
   a stored passage.
3. **Graded to the end of the pool.** The same two readers, blind, each passage as if alone, the lower grade standing.
   The pool was made again with each round's grades, since an answer brings its neighbours in, until it held no ungraded
   passage: 12 rounds, then, for three questions that kept bringing one neighbour a round in papers that are on their
   subject from end to end, the rest of the document at once. In all 3,146 passages were graded. The two
   readers gave the same grade 4,051 times of 4,496, were one grade apart 442 times and two apart 3 times. When names
   with signs entered the keyword search (#684), the pools of two questions gained 8 passages; they are among these,
   and both readers graded them 0.
4. **What stayed.** A question stays when each passage it was written from is a full answer to its own part for both
   readers. 8 did not and were replaced by the next draw of their kind and folder: 5 of the 8 `section_words` queries,
   since a few key words seldom make a passage a full answer; one `same_subject`, one `table_or_footnote`, and one French
   `paraphrase` that could not be worded without a rare word of its passage. The 8 `unanswerable` ones had every passage
   graded 0 over three wordings.
5. **Every grade is written**, a 0 too: 223 full answers, 583 partial ones and 3,354 grades of 0. A line is the only
   record that a passage was read, which `carry` relies on. The first 48 questions received the 811 grades of 0 that
   their readers had given, then the grades of the passages of their pools that nobody had read (next section).
6. **Spans.** Of the 223 full answers, 166 have a span, by the method above: 4 had no stretch of 600 characters that
   answers, and for 53 the second reader said that the quote alone does not answer.
7. **6 questions are in French**, on French passages, all from the one public folder that holds French text.

**What these grades are worth.** On 8 questions, fresh readers were given 200 passages graded 0 and nothing else.
Neither gave a 2. One gave a 1 to 24 of them and the other to 31; by the rule of the lower grade, 16 would be a 1. So
no full answer was found among those 200, and the line between 0 and 1 is soft: about one grade of 0 in twelve could
be a partial answer. All 72 are `judged_by: model`. The owner was given 20 of them to judge, with passages of every grade and
without the models' grades.

### The passages of the first 48 that nobody had graded

When every grade was written, 354 passages of the pools of 41 of the first questions lacked one: neighbours of an answer,
which the first trials did not grade, and a few that entered a run's first 10 since. (#793 counted 344. Of the 10
more, 9 came into the pools of questions about `C++` with the names whose signs count, #684, and one had a grade for
one of its question's two parts only.) On 2026-12-29 the same two
readers graded them, blind, each passage as if alone, the lower grade standing, and then what the new answers brought
in, until every passage of a published paper in a scored question's pool had a grade for each of its parts: nine
rounds, 746 passages. After the fifth round, the 5 or 6 passages of the
document on each side of an ungraded one were given with it, so that a chain of partial answers ended sooner; so the set
holds some grades of passages outside the pools. The two readers gave the same grade 707 times of 822, were one
grade apart 115 times, and never two. (3 of the 746 came with their grades from other work by the same readers, #808.)

The set gained 827 lines: 821 of those grades, one part having had its own already, and the 6 of the 3 passages. They are
33 full answers, 351 partial ones and 443 grades of 0. No earlier grade was changed. Of the 33,
19 have a span, by the method above: 3 had no stretch of 600 characters that answers, and for 11 the second reader said
that the quote alone does not answer.

**The first 24 questions hold grades of two kinds.** The passages graded on 2026-12-26 keep those grades: each was read
beside the others of its pool. The passages graded on 2026-12-29 were each read as if alone, which gives a 2 more easily.
So a passage that comes close to an answer may be a 1 among the first and a 2 among the second.

### The third set: tables, and French on three theses

32 questions (q0201 to q0232), each with its `set`, made to ask two things the 120 could not: how search finds an
answer that sits in a table, and how a question in French finds a French answer. They are scored apart, and
`test_the_set_meets_its_floors` counts only the questions without a set, so nothing of the 120 moves.

1. **The draw.** A new seeded sequence, `random.Random(2503)`. For `tables`: 20 public papers that hold an undamaged
   table passage of 400 characters or more, without the papers of the 120's table questions, drawn in proportion to
   their folders; then each paper's table passages in a seeded order of their own, the first usable one taken (the
   first for 16 papers, the second for 3, the third for one). For `french-theses`: the three theses written in French
   that the public folders hold, four passages each, drawn among their French passages. One question a table paper,
   and every table question is `table_or_footnote`.
2. **Written blind**, as before: one model restates the fact, another writes the question from that sentence alone.
   17 of the 20 table facts shared a rare word with their passage at first and were written again. The French
   questions follow a rule of their own: a word counts as rare when few of the store's *French* passages hold it,
   not few of all passages. Under the rule of the 120, any ordinary French word is rare in a store that is mostly in
   English, and the six French questions of the 120 read unnaturally for it; these 12 are in plain French. Two
   questions were corrected by hand: numbers written as riddles became numbers in words, and one word was replaced.
3. **One question was replaced.** The table passage of q0216 holds its values and not the name of what they
   measure: that name was a line of its own, cut from the table (#819, fixed since for new cuts). Its place was taken
   by another table of the same paper, whose header row names it. That one question was not written blind: the fact
   and the question were written after reading the passage, and the check for shared rare words passes.
4. **Graded to the end of the pool**, by the same two readers, blind, the lower grade standing: 7 rounds, 803 passages.
   The readers gave the same grade 723 times and were one grade apart 80 times, never two. All 32 stayed: each
   passage a question was written from is a full answer for both readers. Another 17 passages were read for the
   first q0216 and are not counted.
5. **Every grade is written**: 43 full answers, 61 partial ones, 699 grades of 0. 24 of the 43 full answers have a
   span; for a table the row alone seldom answers without its header row, and the second reader said so 10 times.

**What this set can and cannot say.** The table questions ask in plain words what a row says in abbreviations, by the
rule that a question may not use its passage's rare words: someone who types a table's own labels is served better
than these figures. The French questions are on three documents of one folder, by authors who share a subject, and
12 questions cannot tell two versions of search apart; they show whether French is found at all. All 32 are
`judged_by: model`. No model that re-reads results was shown this set before its rule was written.

## The query vectors

`python -m tests.memarchbench embed` embeds the questions that have no vector, under the production
`KNOWLEDGE_BASE_EMBED_*` declaration and with that embedder running. It is the only command that needs an embedder.
It refuses an embedder that does not reproduce three passages of the snapshot, and writes nothing unless each new
vector searches as the live query does, in `vec` and in `hybrid`.

## The snapshot

The store the questions are replayed on is not in the repository: it holds the text of the papers. It is the file
whose sha256 is `snapshot_sha256` in `golden_baseline.json`, placed at

    ~/.local/share/knowledge-base/snapshots/<sha256>.db

read-only, with no `-wal` or `-shm` beside it. The harness hashes it, copies it into memory, brings the copy to the
current schema and never writes to the file. On a machine without it, the tests of `test_retrieval_quality.py` skip;
under `GOLDEN_SNAPSHOT=required`, which the Verify list of `AGENTS.md` sets, they fail.

Keep every snapshot a committed set was judged on: it is the text behind the hashes, and the only way to carry the
judgments over to a store that cuts the papers differently. `python -m tests.memarchbench carry` does it
(`docs/reference/retrieval-baseline.md`, "When the store changes").

Two more things stay outside the repository, under `~/.local/share/knowledge-base/golden/`: the batches `carry` writes
for the readers, in a folder named after the new snapshot, which hold the text of passages; and `parts.json`, the
wording of the two facts of each two-part question (`{"q0105": ["…", "…"]}`), which the readers are shown.

A judgment of relevance 0 is a passage that was graded and rejected, for that part. Every one is written: a line is
the only record that a passage was graded, and `carry` asks the readers for every passage of a pool that has none. They
count for nothing in the scores, and a passage graded 0 brings no neighbour into the pool.

**Rebuilding it.** The corpus is private, so only its holder can rebuild: its folder holds a `manifest.csv` that names
every PDF by sha256 and stays beside the snapshot. At the release that built the snapshot (v0.2.0-rc.5), under the
identity recorded in the first line of `golden_vectors.jsonl`:

    uv run knowledge-base-ingest --db rebuilt.db ingest <corpus root>

A rebuild holds the same passages in other bytes. It is adopted with `python -m tests.memarchbench record --snapshot
<sha256>`, which writes its name with the run, once every judgment resolves on it and no rank changes.
