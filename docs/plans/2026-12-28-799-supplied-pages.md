# Supplied pages for formulas and tables

Ticket: #799, from the measure of #534.

## Outcome

A page file may now improve a sound PDF, not only repair a damaged one. `ingest` and `reingest` take a supplied page where its text holds a display formula or a table, and store its HTML tables as Markdown ones, so that a table stays whole and each row keeps its header. Without a page file, nothing changes.

## Constraints

From the ticket:

- "HTML tables of a supplied page become Markdown tables, whatever program wrote the page. A merged cell is repeated in each cell it covers, so that each row keeps its header."
- "A page with a table that cannot be converted leaves the parser's page in place, and the result says so."
- "Only supplied pages: Markdown documents and web pages keep their text, since nobody measured a change there."
- "The other conditions of #776 stay: no damaged character in it, no prose lost, and a page once used is not undone quietly."
- "No schema change, no new dependency. Without a page file nothing changes, passage for passage."
- "Not in this ticket: undamaged two-column pages whose columns the parser merges."

Settled here:

- **A display formula** is `$$…$$` with text between. **A table** is a line that is a Markdown separator row, whatever its spaces, dashes and colons (`|---|:-:|` too), looked for after the conversion, or an HTML table that cannot be converted: that page is refused with its reason, never passed over as "not needed". An inline `$x$` does not count: only display formulas and tables were measured.
- **The order of the tests on a supplied page:** not needed, `flat text`, `table`, `damaged`, `dropped text`. The last two read the converted text, which is what would be stored: a character reference can decode to a damaged character.
- **A page file comes from outside**, so the converter must not fail or grow on it: a `rowspan` or `colspan` that is not a whole number from 1 to 1000 is refused like any table that cannot be converted.
- **Conversion comes before redaction**, which already runs on every page after the choice: a secret written with character references is seen decoded.
- **A very long table is still cut** at the embedder's input limit, as every Markdown table is today; the later pieces then have no header. "Stored whole" in the ticket means up to that limit.

## Implementation sequence

- [ ] **1. HTML tables become Markdown tables.** Commit `feat(ingest): store the HTML tables of a supplied page as Markdown`.
  - Files: `src/knowledge_base/html_tables.py` (new), `src/knowledge_base/page_text.py`, `tests/test_html_tables.py` (new), `tests/test_page_text.py`.
  - `markdown_tables(text: str) -> str | None`: *text* with each `<table>…</table>` (any case) as a Markdown table between blank lines, or None when one cannot be converted. Built on the standard library's `html.parser`. The first row is the header. A cell's text is on one line, `<br>` a space, `|` escaped, character references decoded, other tags inside a cell kept. A row with no cell of its own is dropped.
  - A `<table` or `</table` tag left in the result, in any case, gives None; a longer name such as `<tablet>` is text.
  - None for: a hole in the grid, two cells on one place, a table inside a table, a tag left open, text between the cells, a table without cells, a span outside 1 to 1000.
  - `choose` converts each supplied page it needs before its other tests, and refuses it with the reason `table` on None.
  - Tests first, `uv run pytest -q tests/test_html_tables.py tests/test_page_text.py`; red: the module does not exist, and the stored text holds `<table>`.
    - The converter: a cell over two rows beside one over two columns; `a|b`; `1 &lt; 2`; `<TABLE>`, closed and unclosed; `<tablet>` in prose; a row without cells; text without a table returned as it is; each case of None above, `colspan="x"`, `"0"` and `"1000000000"` among them.
    - Through ingest, on a damaged page: a table with merged cells, over 1,000 characters long, gives one passage that holds its header and its last row, and no `<td`; an unclosed table leaves the parser's page and answers `"refused": {"2": "table"}`; `&#xFFFD;` in a cell answers `damaged`; a secret with one letter as a character reference is not stored.
- [ ] **2. A formula or a table is a reason to use a supplied page.** Commit `feat(ingest): use a supplied page that holds a formula or a table`.
  - Files: `src/knowledge_base/page_text.py`, `src/knowledge_base/ingest.py`, `tests/test_page_text.py`, `docs/usage/ingesting-documents.md`, `docs/reference/mcp-tools.md`.
  - `choose` needs a supplied page when the parser's page is damaged, or the supplied text holds a display formula or a table as defined above. `unneeded` counts the rest. The docstrings of the module and of `choose` say so.
  - `_keep_repairs` says for a page now unneeded: "the parser's page is no longer damaged, and the page file has no formula or table for it".
  - Tests first, `uv run pytest -q tests/test_page_text.py`; red: these pages are counted as unneeded.
    - An undamaged page is replaced by a supplied one with `$$…$$`, with a Markdown table (separators `| --- |` and `|:--|--:|`), and with an HTML table; it is left alone by one with neither, with an inline `$x$` only, or with an empty `$$$$`.
    - On an undamaged page: a supplied formula page that drops a paragraph is refused as `dropped text`, and one with an unclosed table as `table`.
    - A used formula page whose page file loses the formula, or is deleted, refuses the next ingest and leaves the passages as they were.
    - `test_without_a_page_file_the_passages_are_the_same` stays as it is. `test_a_parser_page_that_is_no_longer_damaged_does_not_undo_a_repair_quietly` keeps its assertion: its supplied text has an inline formula only.

## Documentation

In `docs/usage/ingesting-documents.md`, the section becomes "A Page File" (its one link, in `docs/reference/mcp-tools.md`, follows):

- the conditions: needed (the parser's page is damaged, or the supplied text holds a display formula between `$$` or a table), then the refusals with their four reasons;
- what becomes of an HTML table, and that a very long one is still cut;
- two sentences that stop being true: that a page file changes nothing for a sound PDF, and that the refusal rate on undamaged pages is not known. In the measure of #534, 505 undamaged pages were replaced and 32 refused, 30 of them for dropped prose;
- the meaning of `unneeded`.

## Testing

The tests are named in each item and go through `ingest_file` and `reingest_file` wherever a stored passage is the claim. The golden gate must not move: its store has no page file.

## Verification

1. The whole Verify list of `AGENTS.md` at the final head, on a clean tree. Its image step does not apply: no image input changes.
2. **Against the measure:** on the copy of the corpus and the page files that the measure of #534 used, the new code cuts its 134 papers without storing them. It must use the same undamaged pages (505) and refuse the same (32), and each paper must give the measured passages, hash for hash. Papers whose *damaged* pages hold an HTML table are the one expected difference, since the measure left those tables in HTML; they are listed and read.
3. The converter on every page that MinerU read (1,103, of which 129 hold an HTML table): none refused, no exception.
4. The pull request says what an operator must know: a store changes only where a PDF has a page file and is ingested again.

## Resolution

One independent review: agy (`gemini-4-hydrogen-medium`), a fresh conversation, 2026-12-28. No Blocker, High or Medium.

1. **Low, the leftover-tag check of the measured converter is case-sensitive and matches a prefix.** Accepted: item 1 states the rule and tests `<TABLE>` unclosed and `<tablet>` in prose.
2. **Low, a literal `| --- |` would miss other separator rows.** Accepted: the definition covers any spaces, dashes and colons, and item 2 tests two forms.
