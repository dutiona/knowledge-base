Reviewer: gpt-6.1-terra via codex-headless-round.sh (the review copy's local path removed from its links)

~~~~
Michaël, the plan needs revision before implementation. Confidence: high.

- **[HIGH] Implementation sequence 1 — Whole-document fallback can retain a stale omission report.** A later slice can make pymupdf4llm refuse the document after an earlier page has already been added to `unparsed`. The existing refusal path discards those pages and restarts the entire document as unfiltered flat text ([pdf_parser.py:66](src/knowledge_base/pdf_parser.py:66)). The plan does not reset `unparsed`, so the result could claim that text was omitted from a page whose replacement flat text includes it. Clear the accumulated report on this restart and test a refusal after a given-up page.

- **[HIGH] Implementation sequence 2 — Deduplication can erase the warning from a stored passage.** If the same passage appears first on a normally parsed page and again on an unparsed page, `_insert_chunks` keeps only the first item’s metadata ([ingest.py:651](src/knowledge_base/ingest.py:651)). Simply naming each item before insertion therefore loses the later page’s warning. The existing repair metadata explicitly unions page numbers across identical hashes for this reason ([ingest.py:512](src/knowledge_base/ingest.py:512)). Specify equivalent aggregation for unparsed pages and test both occurrence orders.

- **[MEDIUM] Implementation sequence 1 — A limit can fire before the child reports how many pages it holds.** The child writes `held` only after opening the PDF ([pdf_parser.py:191](src/knowledge_base/pdf_parser.py:191)); the parent currently treats a missing file as zero ([pdf_parser.py:116](src/knowledge_base/pdf_parser.py:116)). A timeout or memory limit during startup or `fitz.open` therefore provides no page to split or identify. The plan should explicitly refuse this case without attributing it to a page, and test it.

- **[MEDIUM] Implementation sequence 1 — The proposed page-number assertion contradicts the fixture description.** The test says the *fifth* page is flat but expects `unparsed == {4: 0}` ([plan.md:35](.review/plan.md:35)). Existing parser page numbers are one-based ([pdf_parser.py:181](src/knowledge_base/pdf_parser.py:181)). Correct the fixture or expectation and assert that the reported number matches the flat page.

REVIEW COMPLETE
~~~~
