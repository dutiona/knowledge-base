# test(search): bring the golden set to 120 questions (#250)

## Outcome

The golden set holds 120 known-answer questions: the 48 that are there and 72 new ones, written and graded by the
procedure of the 24 hard ones. 108 are scored and 12 are questions the corpus cannot answer; at least 100 are judged,
meaning that every part has a full answer. A test holds the set to its floors. The baseline page and the recorded run
cover the 120. Nothing under `src/` changes. It closes #250.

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
    a new full or partial answer brings its neighbours in, and what is new is graded, until the pool no longer grows: the
    passages graded are then exactly the recorded pool;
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
- **A passage graded 0 gets no line here.** The card said it would. It is not needed: `carry` treats a passage that the
  recorded snapshot's own pool held as graded (#784), and the passages graded here are exactly that pool, by the loop
  above; the lines would add about 2,500 judgments of relevance 0 to the file.
- **The first 48 do not move**: their lines, vectors and recorded ranks stay, unless master's ranks moved first (#684 is
  being built and moves four): whichever of the two lands second records the run again on the merged state, and says so.
- Working files hold paper text (pools, the readers' answers, the owner's sheet): they stay outside the repository.
- No paid service.

## Implementation sequence

- [ ] **1. The floors, as a test.** Files: `tests/memarchbench/test_golden.py`. Red: `uv run pytest
  tests/memarchbench/test_golden.py -q -k floors` fails on 48 questions (39 judged, no `temporal`). Change:
  `test_the_set_meets_its_floors` reads the committed set and asserts the five floors above, naming every kind and every
  type, an absent one included, with all the questions as the denominator of the `single_hop` share. It is committed with the last
  questions (item 2), so that no commit leaves the suite red. Green: the same command on 120.
- [ ] **2. The 72 questions.** Files: `tests/memarchbench/fixtures/golden_queries.jsonl`, `golden_vectors.jsonl`,
  `golden_baseline.json`, the generated block of `docs/reference/retrieval-baseline.md`. No new executable behaviour: the
  loader, the vector test, the span test and the gate check the data. Change: the lines `q0125` to `q0196`, one commit
  for each kind, each with its vectors (`python -m tests.memarchbench embed`, the declared embedder) and the run recorded
  again (`record`); the floors test with the last. Green after each commit: `uv run pytest tests/memarchbench -q` and
  `GOLDEN_SNAPSHOT=required uv run pytest tests/memarchbench -q -m slow`; `git diff` of the recorded run shows no changed
  rank of an earlier question. Commits: `test(search): add <kind> questions to the golden set`.
- [ ] **3. The account.** Files: `tests/memarchbench/fixtures/README.md`, `docs/reference/retrieval-baseline.md` (its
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
   it no longer grows.
3. **High, the wording of the new questions' parts.** Accepted: it is kept in the private `parts.json` that `carry` reads,
   for the 8 existing questions of two parts too.
4. **Medium, the draw cannot be continued from the committed account.** Accepted: a new seeded sequence, said as new, and
   every draw logged.
5. **Medium, "no text of a paper" says more than the test.** Accepted: the claim is the test's, no run of 8 words, and
   `section_words` queries stay under it.
6. **Medium, the floors test's denominator and lists.** Accepted: all questions as the denominator, every kind and type
   named; the plan's arithmetic is stated.
