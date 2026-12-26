# test(search): judge search on 24 hard questions too (#250)

One pull request, `Refs #250`. It adds to #716, whose format, vectors, gate and page it uses, and replaces only what
#716 says of the trial of hard questions (its item 6). The second pull request of #716, 76 more questions, is not decided
here.

## Outcome

The golden set holds 48 questions: the first 24, and 24 hard ones, of which the gate replays 20 and keeps 4 that the corpus
cannot answer, unscored. A change of search is compared with the recorded run on both, and the baseline page shows each
set in a table of its own. The first set's lines, vectors, ranks and figures do not change.

## Constraints

- **The rule was changed after the result, and the repository says so.** The third trial's four tripwires: (1) answered in
  the first 5 by one leg and not by another, at least 5 of 12: **4, failed**; (2) every chosen passage in the first 20 of
  a leg, at least 9: **5, failed**; (3) the checker, blind, grades the chosen passage of every part 2, at least 10: 11;
  (4) an answer found in a planted pool, at most 1 of 8: 0. By #716 the trial stopped there. The owner, asked whether to
  keep the questions that search misses, answered "yes". Tripwire 2 is dropped: with no rare word shared between a
  question and its passage, it measured the search and not the questions. Tripwire 1's miss stays on record.
- The 24 questions are 4 of each kind: `paraphrase`; `same_subject` (two papers); `table_or_footnote`; two facts from one
  paper; a section's own words; `unanswerable` (the first of the three wordings that were graded). None is rewritten,
  regraded or dropped. Each keeps the lower of two blind grades, and is `judged_by: model`.
- No text of a paper: passages by document and hash. The longest run of words a hard question shares with a stored passage
  is 6; in the first set it is 7, and 8 is refused.
- No minimum score. The gate's rule is unchanged: each judged passage in the first 20 of a leg keeps its recorded rank. A
  hard question whose judged passages are all outside the first 20 (q0101, q0103, q0108) stays: the gate reports it the
  day a passage enters.

**Why today's ranks are the ones to record.** The trial's log has the passage of q0124 at rank 6 of the vector leg, and
master has it at 2. Same snapshot, same vectors: the trial ran on code that still had the folder boost, which #733 removed.
Checked by replaying all 20 scored questions: with the code just before #733, 3 of 172 judged ranks differ from master
(q0104, q0124); with that same code and the folder summaries deleted, none; from #733 on, none.

**Ties need no new rule.** In the hard set no judged passage has the score of its neighbour in a leg; the closest pair of
distances differs by 4 parts in 100,000, hundreds of times the rounding of a 32-bit number. In `hybrid` equal scores are
common, since they come from ranks, and `_rrf_merge` settles them by a fixed order: the keyword leg's passages in that
leg's order, then the vector leg's others in theirs. The snapshot is refused
unless its sha256 is the recorded one, and a failure on another platform names both (`recorded_on`).

## Implementation sequence

- [ ] **Two kinds of question.** `tests/memarchbench/golden.py`, `test_golden.py`.
  - Test first: a `two_part` line and a `section_words` line load. Red: `category must be one of`.
  - Change: `CATEGORIES` gains `two_part` (two facts, two passages, one paper) and `section_words` (a query typed with a
    section's own words). They keep the first set's `named_terms` figures apart from the hard ones.
  - Green: `uv run pytest tests/memarchbench -q -k golden`. Commit: `test(search): name two more kinds of golden question`
- [ ] **A table for each set.** `scores.py`, `test_scores.py`, the block of `docs/reference/retrieval-baseline.md`.
  - Test first: `render`, given a `named_terms` question, two of other kinds and an unanswerable one, shows two tables with
    each set's own figures, names the scored questions with no judged passage in the first 20 of any leg, and counts the
    unanswerable ones as not scored. Red: one table.
  - Change: what `render` writes for the scored questions moves to a function called twice, for `named_terms` and for
    every other category; a set with no scored question gets no table. No table per category: 4 questions cannot carry a figure, and the baseline's diff already names
    each question that moves.
  - Green: `record`, then `uv run pytest tests/memarchbench -q -k scores`. `git diff` of the page shows no changed table
    row, here and in the next item. Commit: `test(search): show the hard questions in a table of their own`
- [ ] **The 24 questions.** `fixtures/golden_queries.jsonl`, `golden_vectors.jsonl`, `golden_baseline.json`, the page's block.
  - Red: with the 24 lines added, the tests that every question has its vector and that the recorded run covers the set
    fail.
  - Change: the lines `q0101` to `q0124` from the trial's settled grades; the vectors made during the trial, under the
    same embedder identity, so nothing is embedded again; then `python -m tests.memarchbench record`.
  - Green: `GOLDEN_SNAPSHOT=required uv run pytest tests/memarchbench -q`. Every line, vector and recorded rank of
    the first 24 stays as it is. By hand: moving one recorded rank of a hard question makes the gate fail and name it; revert.
  - Commit: `test(search): add 24 hard questions to the golden set`
- [ ] **The documentation**, below. Commit: `docs(search): say what the hard questions are and what they cost`

About 160 KB is added, 132 KB of it vectors.

## Documentation

- `tests/memarchbench/fixtures/README.md`: the two kinds. The section "The hard categories have no question yet" gives way
  to how the 24 were written and graded: who drafted, wrote and graded, each passage graded as if alone, the four
  tripwires, the two failures and the owner's change of rule. The present account of grading, and its caveat that a grade
  depends on the pool, is marked as the first set's.
- `docs/reference/retrieval-baseline.md`: the limits. No longer "24 questions of one kind"; 4 questions of a kind say
  nothing of that kind; Recall and Coverage now differ on two-part questions; the hard set is one that search mostly
  misses, on purpose, and three of its questions have no judged passage in the first 20.
- `AGENTS.md` and its copies `CLAUDE.md` and `GEMINI.md`: the gate replays 44 questions.
- #716: one comment that names this plan and what it changes, and says that its totals (40, then 116) and its table of
  categories were written before these 24: its second pull request sets its own mix from the 48 that are there.

## Testing

The fast tests above on small data, and the two `slow` gate tests on the snapshot. Not added: a loader rule for `two_part`,
and a standing test for rare words shared with a passage. Both would guard 24 fixed lines, whose ranks are recorded; the
rare-word check is run once on the 16 written questions and quoted in the pull request.

## Verification

The Verify list of `AGENTS.md` at the final head, the golden gate included; no image input changes. The trial's leak check
on the 16 written questions. Then every added question read once, for a private title or name.

## Resolution

The first version was reviewed by Codex and by agy; this text is what they read next.

1. **High, the gate replays 44 questions, not 48.** Accepted: the outcome and the instruction files say so.
2. **High, the README would give the hard set the first set's way of grading.** Accepted: each set's account is its own.
3. **High, no test holds the first table's figures.** Accepted as a check, refused as a test: `git diff` must show no
   changed row of the first table in this pull request. A test with the figures copied into it would be a second home for
   them, and would fail at every ranking change that is recorded on purpose.
4. **Medium, the rule for equal hybrid scores was too short.** Accepted: the order is described as the code has it.
5. **Medium, the totals of #716 no longer add up.** Accepted: the comment on #716 says so. New floors are for the pull
   request that writes those questions.
6. **Low, the second item changes the page and did not name it.** Accepted.
