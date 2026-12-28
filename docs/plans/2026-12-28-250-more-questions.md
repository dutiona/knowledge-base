# test(search): bring the golden set to 120 questions (#250)

## Outcome

The golden set holds 120 known-answer questions: the 48 that are there and 72 new ones, written and graded by the
procedure of the 24 hard ones. 108 are scored and 12 are questions the corpus cannot answer; at least 100 are judged,
meaning that every part has a full answer. A test holds the set to its floors. The baseline page and the recorded run
cover the 120. Every grade the readers gave is written, a 0 too, and `carry` reads the written grades alone. Nothing
under `src/` changes. It closes #250.

## Constraints

- **The mix** (the owner's choice, 2026-12-28): the added questions, by kind and type.

  | Kind | today | added | then | the added, by type |
  | --- | ---: | ---: | ---: | --- |
  | `named_terms` | 24 | 0 | 24 | |
  | `paraphrase` | 4 | 18 | 22 | 10 `single_hop`, 8 `multi_hop` |
  | `same_subject` | 4 | 18 | 22 | 8 `comparison`, 10 `temporal` |
  | `table_or_footnote` | 4 | 10 | 14 | 10 `single_hop` |
  | `two_part` | 4 | 10 | 14 | 10 `multi_hop` |
  | `section_words` | 4 | 8 | 12 | 8 `single_hop` |
  | `unanswerable` | 4 | 8 | 12 | 4 `single_hop`, 2 `comparison`, 2 `temporal` |

- **The floors** (#716): at least 100 judged questions; at least 10 `unanswerable`; each of the four types (`single_hop`,
  `multi_hop`, `comparison`, `temporal`) at least 10; `single_hop` at most 60% of all the questions, the unanswerable ones
  included; each of the six kinds other than `named_terms` at least 12. They are minimums, so that real queries can join
  later. With the mix above: 103 judged, 12 unanswerable, types 72, 22, 14 and 12, `single_hop` exactly 60% of 120.
- **The procedure** is the third trial's, as the fixtures' README tells it, with these fixed points:
  - the draw: a new sequence, `random.Random(2501)`, among passages of at least 400 characters that a public document
    holds; never from search results. It is not the trial's sequence continued: the population is not the same. The draw
    takes each folder in turn in proportion to its papers in the snapshot, and skips a passage that holds a damaged
    character (U+FFFD or a control character). Every draw is logged, kept or skipped, with the reason;
  - a model states the drawn passage's fact in its own words; another, which sees only that sentence and the kind, writes
    the question. Neither text may share with the passage a word that fewer than 1% of the stored passages hold, nor hold
    8 words in a row of any stored passage. `section_words` queries are a few of the passage's own words on purpose, and
    stay under that same limit of 8 in a row;
  - a `temporal` question asks which of two papers' results came first, or what was known at a date; its two parts are
    the two papers' passages. A `multi_hop` `paraphrase` needs two passages of one paper;
  - the pool is `replay.pool` as it is; two readers (a Claude Sonnet agent, Gemini through agy) grade it blind, each
    passage as if alone, for each part; the lower grade stands. The pool is made again with the grades just given, since
    a new full or partial answer brings its neighbours in, and what is new is graded, until the pool no longer grows. A
    passage graded 0 brings no neighbour in (item 1), so the pool grows around answers only;
  - a question stays only when each passage it was written from is a 2 for its own part; else it is dropped, counted, and
    the next draw of its kind and folder takes its place. An `unanswerable` one stays only when both readers grade its
    whole pool 0, over three wordings; the first wording is committed;
  - at least 6 of the 72 are in French, on French documents, if the snapshot's public folders hold enough French passages
    to draw 6 that pass; if not, the README says how many it gave.
- **What is committed**: for each question its line at schema 3 (`parts`; grades 1 and 2 by document and hash; a `span`
  on each 2 where the method of #781 gives one), its query vector, its recorded ranks. `judged_by` is `model`. No run of 8
  words of a stored passage is committed: the test that refuses one in a question runs on all 120.
- **The wording of the parts** of every question of two parts, the 8 that exist and the new ones, is kept outside the
  repository in `~/.local/share/knowledge-base/golden/parts.json`, where `carry` reads it (#784).
- **A passage graded 0 gets its line**, as the card says: an ordinary judgment of relevance 0 for each part it does not
  answer, which is what `carry` already writes for what its readers grade; about 3,500 for the 72 questions. No rule of
  the loader and no schema change. The reason: `carry` took a passage
  that the recorded snapshot's own pool held as graded (#784), but that pool is today's search run on the recorded
  snapshot, and it moves when search does. A written 0 says what was graded. An `unanswerable` question still takes no
  judgment: `carry` asks nothing for it.
- **`carry` reads the written grades alone** (item 2): the recorded pool leaves it. A passage of the new pool with no
  line is asked of the readers. A 0 follows only a passage that did not change: a larger passage that holds a 0's text
  may hold an answer beside it. Else the 0 is dropped and counted, and the pool asks for what took its place if it holds
  it. No home is sought for a 0 and none is listed for the owner: a passage outside the pool is ungraded like every
  other, and after a re-cut the homes of some thousands of 0s would bury the few answers to grade. One run asks once:
  the neighbours of an answer its readers find are asked by the next run on the same snapshot, until a run asks nothing.
- **The first 48 get the 0s that were recorded** (item 3). Measured on the recorded snapshot with master's search, over
  their 44 scored questions: today's pools hold 1,185 passages; 288 have a line; 553 were graded 0 by both readers; 344,
  in 41 questions, were never graded, and `carry` counts them as graded today. 342 of the 344 are neighbours of an
  answer, which the first trials did not grade; 2 entered a run's first 10 after the grading. The private grade records
  hold 0s for 594 passages (41 no longer in the pool), 811 by passage and part: all are written, each with a public
  document that holds its passage. They change no score and no recorded rank: a 0 has no gain and no recorded rank.
  One passage holds a 1 for the part that is not its line's; it stays unwritten, as the trial left it.
  The 344 are not graded here: a grade above 0 among them would change the first set's scores, which is a ticket of its
  own, after #534's measure on these 48 questions. Until then the next `carry` asks for those the new pool still holds.
- **The first 48 move in nothing else**: their grades 1 and 2, vectors and recorded ranks stay, unless master's ranks moved
  first (#684 is being built and moves four): whichever of the two lands second records the run again on the merged
  state, and says so.
- Working files hold paper text (pools, the readers' answers, the owner's sheet): they stay outside the repository.
- No paid service.

## Implementation sequence

- [ ] **1. A 0 brings no neighbours.** Files: `tests/memarchbench/replay.py`, `test_replay.py`. Red:
  `test_a_passage_graded_0_brings_no_neighbours`: a question with a 0 on a passage gets, from `replay.pool`, that passage
  and not the two beside it. Change: `pool` takes the neighbours of the passages graded 1 or 2 only. Green: `uv run pytest
  tests/memarchbench/test_replay.py -q`. Commit: `fix(eval): keep the neighbours of a passage graded 0 out of the pool`.
- [ ] **2. `carry` reads the written grades.** Files: `tests/memarchbench/carry.py`, `__main__.py`, `golden.py`,
  `test_carry.py`, the fixtures' README. Red: `test_a_passage_without_a_line_is_asked_for` (a passage the recorded pool
  held, with no line, is in the readers' batch; it replaces the test that leaves such a passage out),
  `test_a_0_follows_only_an_unchanged_passage` (kept when the passage is the same; dropped and counted, with no home
  asked or listed, when its text went into another), `test_a_second_run_asks_for_the_neighbours_of_a_new_answer`.
  Change: `wanted` and `run` lose the recorded pool, and the command no longer builds it; `follow` drops a 0 whose
  passage changed, under the count `0 dropped`, which the tests' exact counts and the command's line gain. `take` and
  `lines` do not change. Green: `uv run pytest tests/memarchbench -q`. Commit:
  `fix(eval): let carry trust written grades, not the pool of the day`.
- [ ] **3. The first 48's recorded 0s.** Files: `tests/memarchbench/fixtures/golden_queries.jsonl`. No new behaviour.
  Change: the 811 judgments of relevance 0 that the private grade records hold for the 44 scored questions, written by
  `carry.lines`. Green: the suite and the golden gate, which refuses a line whose document does not hold its passage;
  `python -m tests.memarchbench record` on the machine that recorded the run leaves the tree clean. Commit: `test(search): write the first 48 questions' recorded 0s`.
- [ ] **4. The floors, as a test.** Files: `tests/memarchbench/test_golden.py`. Red: `uv run pytest
  tests/memarchbench/test_golden.py -q -k floors` fails on 48 questions (39 judged, no `temporal`). Change:
  `test_the_set_meets_its_floors` reads the committed set and asserts the five floors above, naming every kind and every
  type, an absent one included, with all the questions as the denominator of the `single_hop` share. It is committed with the last
  questions (item 5), so that no commit leaves the suite red. Green: the same command on 120.
- [ ] **5. The 72 questions.** Files: `tests/memarchbench/fixtures/golden_queries.jsonl`, `golden_vectors.jsonl`,
  `golden_baseline.json`, the generated block of `docs/reference/retrieval-baseline.md`. No new executable behaviour: the
  loader, the vector test, the span test and the gate check the data. Change: the lines `q0125` to `q0196`, one commit
  for each kind, each with its vectors (`python -m tests.memarchbench embed`, the declared embedder) and the run recorded
  again (`record`); the floors test with the last. Green after each commit: `uv run pytest tests/memarchbench -q` and
  `GOLDEN_SNAPSHOT=required uv run pytest tests/memarchbench -q -m slow`; `git diff` of the recorded run shows no changed
  rank of an earlier question. Commits: `test(search): add <kind> questions to the golden set`.
- [ ] **6. The account.** Files: `tests/memarchbench/fixtures/README.md`, `docs/reference/retrieval-baseline.md` (its
  limits), `AGENTS.md`, `CLAUDE.md`, `GEMINI.md` (the gate replays 108 questions). No executable behaviour; the
  documentation build is its check. Commit: `docs(search): say how the 72 questions were written and what they cost`.

## Documentation

`tests/memarchbench/fixtures/README.md`, a section "The 72 of December 2026": the mix; the draw by folder and without
damaged passages; how many draws were skipped and how many questions dropped, by kind; the leak checks' counts; how often
the two readers agreed; how many full answers have a span; how many questions are in French; that all are `judged_by:
model`. `docs/reference/retrieval-baseline.md`: the limits no longer say that 4 questions of a kind say nothing of that
kind; they say what 12 to 22 can and cannot. The three agent files: the number of questions the gate replays.

## Testing

The floors test, on the committed set. The existing loader, vector, span and gate tests cover the new data. Run once and
quoted in the pull request, not kept as tests: the two leak checks on the 72 questions and their fact sentences; the
readers' agreement; a check on 8 pools from which every graded passage was removed (a reader must find no answer there),
as in the third trial. They guard a writing procedure, not code.

## Verification

Every command of `AGENTS.md`'s Verify at the final head with a clean tree, the golden gate included; no image input
changes. `python -m tests.memarchbench record` leaves the tree clean. Every added question read once for a private name
or title. The owner's sample, 20 questions drawn at random across the kinds, is prepared as a private page without the
models' grades; the pull request does not wait for it.

## Resolution

1. **High, "the passage is a 2 for every part" refuses questions of two passages.** Accepted: each passage a question was
   written from must be a 2 for its own part.
2. **High, no line for a 0 is safe only if the final pool was graded.** Accepted: the pool is made again and graded until
   it no longer grows. Superseded by the amendment below: a 0 gets its line.
3. **High, the wording of the new questions' parts.** Accepted: it is kept in the private `parts.json` that `carry` reads,
   for the 8 existing questions of two parts too.
4. **Medium, the draw cannot be continued from the committed account.** Accepted: a new seeded sequence, said as new, and
   every draw logged.
5. **Medium, "no text of a paper" says more than the test.** Accepted: the claim is the test's, no run of 8 words, and
   `section_words` queries stay under it.
6. **Medium, the floors test's denominator and lists.** Accepted: all questions as the denominator, every kind and type
   named; the plan's arithmetic is stated.

### Amendment after approval (2026-12-28)

The approval asked for one change: a passage graded 0 gets its line, as the owner's card says. The reviewed plan's reason
against it does not hold: the recorded pool is not a record of what was graded, since it is made by the search of the
day. Three things follow, and are items 1 to 3: a 0 must not bring its neighbours into the pool, or the grading loop
would grow around passages that answer nothing; `carry` must read the lines and no longer the pool, or the lines would
close nothing; and the first 48 get the 0s their readers gave, or `carry` would ask for 594 passages already graded.
The 344 passages of their pools that were never graded are stated, not graded here.

A second review, of the amendment alone (same reviewer):

1. **High, a 0 for the whole passage does not fit `take` and `lines`.** Accepted, the other way: a 0 is written for each
   part, as `take` already does. No loader rule is added.
2. **High, a dropped 0 loses the search for its new home.** Rejected: a home matters for an answer, which must not be
   lost. A 0 says that a pooled passage answers nothing; the passage that took its place is graded when the new pool
   holds it and is ungraded otherwise, like every passage outside a pool. Seeking homes for some thousands of 0s after
   a re-cut would send the readers hundreds of passages no search returns. The drop is counted.
3. **High, `carry` asks once and does not grade the neighbours of an answer its readers find.** True before this plan.
   Accepted without a loop in the code: with the lines as the only record, a second run on the same snapshot asks for
   them; a test and the README say so.
4. **Medium, the commit order and the exact counts in `test_carry.py`.** Accepted: `lines` does not change, and item 2
   updates the counts.
5. **Medium, `record` can rewrite the baseline's platform lines.** Accepted: it is run on the machine that recorded the
   run, and the 811 lines' documents were checked against the snapshot (none without a public holder).
6. **Low, a simpler change.** Taken in part: the recorded pool leaves `wanted`; a changed 0 is dropped at once.
