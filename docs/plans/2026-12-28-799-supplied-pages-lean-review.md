Reviewer: gemini-4-hydrogen-medium via agy-review-round.py ask (the review copy's local path removed from its links)

~~~~
Michaël, here is my review of [.review/plan.md](.review/plan.md) against the codebase. There are no blockers, high-severity, or medium-severity issues; I found two low-severity edge cases to account for during implementation.

- **[LOW] Case-sensitive and prefix-matching leftover-tag check in `markdown_tables` (Section: Implementation sequence, Item 1)**
  In [.review/measured-converter.py](.review/measured-converter.py#L41-L44), `re.finditer(r"<table\b.*?</table>", text, re.S)` and `"<table" in new or "</table" in new` are case-sensitive and match any `<table` prefix. When rewriting this into `html_tables.py` with case-insensitive `<TABLE>` support as Item 1 specifies, carrying over the substring check would let an unclosed `<TABLE>` pass as converted text (leaving raw HTML in the stored passage) and would falsely refuse a page whose prose contains `<tablet>`. Use `re.I` on `finditer` and `re.search(r"</?table\b", new, re.I)` for the leftover-tag check.

- **[LOW] Markdown separator row detection in `choose` (Section: Constraints / Implementation sequence, Item 2)**
  The plan defines a table as "a Markdown separator row (`| --- |`), looked for after the conversion". A literal `"| --- |"` substring check in [page_text.py](src/knowledge_base/page_text.py#L123-L148) (`choose`) would miss valid Markdown separator rows without spaces or with alignment colons (such as `|---|---|` or `| :--- | ---: |`), causing an undamaged supplied page with such a table to be counted as `unneeded`. Matching a multiline separator-row regex (e.g. `^\|(?:\s*:?-{3,}:?\s*\|)+\s*$`) covers both `html_tables` output and reader-emitted Markdown tables.

Everything else in the plan aligns with [page_text.py](src/knowledge_base/page_text.py), [ingest.py](src/knowledge_base/ingest.py), [chunking.py](src/knowledge_base/chunking.py), [test_page_text.py](tests/test_page_text.py), [ingesting-documents.md](docs/usage/ingesting-documents.md), and [mcp-tools.md](docs/reference/mcp-tools.md): `_keep_repairs` continues to protect previously repaired pages (including if a formerly accepted HTML table is now refused as `table`), `test_a_parser_page_that_is_no_longer_damaged_does_not_undo_a_repair_quietly` keeps its inline-formula fixture (`_REPAIRED`), and the `1..1000` span bound prevents the `ValueError` and unbounded loop present in [.review/measured-converter.py](.review/measured-converter.py#L10).

REVIEW COMPLETE
~~~~
