# Implementation audit, pre-review: bring the golden set to 120 questions (#250)

Plan: `2026-12-28-250-more-questions.md`, sha256 `648fb61891581d8c3659d8b6e07e59b22449eb8a1612197ed632e4f8b51d493b`.
Head audited: `3ea66226178d974d19e1477eb2dbfeaf2c11ae6a`.

| Item | Status | Where |
| --- | --- | --- |
| 1. A 0 brings no neighbours | Implemented | `5a35471` |
| 2. `carry` reads the written grades | Implemented | `3a233ec` |
| 3. The first 48's recorded 0s | Implemented | `51dc4cf` |
| 4. The floors, as a test | Implemented | with the last questions, `f03c4b9` |
| 5. The 72 questions | Implemented | `197f55b`, `10f8b61`, `773cc47`, `91cbeca`, `6a0c354`, `f03c4b9` |
| 6. The account | Implemented | `894a6d3`, `3ea6622` |

6 of 6 implemented; none modified, dropped or added: divergence 0%.

Variations that keep the intent:

- Item 2: the count is named `zeros dropped`; the plan wrote `0 dropped`, which reads badly after a number. The test of a
  passage with no line is `test_a_passage_without_a_line_is_asked_for`; the existing tests model a passage that was
  graded before as a written 0.
- Item 5, the grading loop: after 12 rounds, three questions kept bringing one neighbour a round, in papers that are on
  their subject throughout. Their readers were given the rest of those documents at once (684 passages) rather than one
  round a passage. The pool is graded to its end, as the plan asks; some grades are of passages outside the final pool.
- Item 5, the writing: a question that still shared a rare word with its passage was written again up to four times;
  one French question kept one such word after that, and the word was replaced by hand, by someone who had not read
  the passage. 8 questions were dropped by the keep rule or the leak check and replaced by the next draw, as planned.
- Item 5, the vectors: made by the repository's `embed_missing` on a private copy of the lines, under the declared
  embedder, and copied into the committed file key by key; `embed` in the repository then finds nothing to embed.
- Item 6: the three agent files name no number of questions, so they did not change. The baseline page also says that
  the cost of `carry` measured in #784 predates the written 0s.

Not done here, by the approval: the 344 passages of the first 48 questions' pools that were never graded (#793).
