# Implementation audit, pre-review (#776)

Plan: `docs/plans/2026-12-28-776-page-text.md`, sha256 `8c438e7f681dd66f716a6c56c8c765184b2096bda8aa83704b14b239bdd1370a`.
Implementation head audited: `6aa167e` (the commit before this file).

| Item | Status | Where |
| --- | --- | --- |
| 1. The test for dropped prose | Implemented | `page_text.keeps_prose`, `tests/test_page_text.py` |
| 2. The page file | Implemented | `page_text.read_page_file`, `exceptions.PageTextError` |
| 3. Ingest uses a supplied page | Implemented | `page_text.choose`, `ingest._extract_pdf_markdown`, `_extract_pdf`, `_file_chunks` |
| 4. Metadata and result | Implemented | `ingest._name_repairs`, `ingest_file`, `reingest_file` |
| 5. A repair is not undone quietly | Implemented | `ingest._keep_repairs`, called while the pages are taken and under the write lock |
| 6. A folder ingest | Implemented | `ingest.ingest_directory` |
| 7. Documentation | Implemented | the usage page, the tools reference, the three agent files |

Implemented 7, Modified 0, Dropped 0, Incomplete 0, Added 0: divergence 0%.

Variations that keep the intent:

- `read_page_file` takes the PDF alone. The page count is only known after the parser ran, and the Resolution moved the
  shape and hash check before the parser, so a page beyond the PDF is refused by `choose`.
- The tests at the ingest seam are in `tests/test_page_text.py`, beside the unit tests, not in `tests/test_ingest.py`
  (4,368 lines): one file for the feature.
- Items 3 to 6 are one commit: the use of a supplied page is not safe to land without its refusal.
- `_extract_pdf_markdown` now returns what became of the page file as a third value, so nine places in five test files
  that stub or call it were adapted. No behaviour of theirs changed.
- A fourth reason is given when a repair would be undone because the parser's page is no longer damaged.

Checked beyond the plan's tests: on the 2,546 pages the numbers were chosen on, `keeps_prose` gives the measured verdict
on every page; on the 45 damaged papers, `choose` uses 347 pages, refuses none and leaves no damaged page.
