Reviewer: gpt-6.1-terra via codex-headless-round.sh (the review copy's local path removed from its links)

~~~~
Michaël, the plan needs revision before implementation. Confidence: high.

- **[HIGH] Implementation sequence, step 1 — the semantic cut cannot recognize every adjacent label and table.** `_paragraph_split` splits only on blank lines, then classifies each whole paragraph by its first non-heading line ([chunking.py:172](src/knowledge_base/chunking.py:172)). A label immediately followed by a table row without a blank line forms one paragraph classified as prose, so passing `running` to `_join_table_titles` cannot join it. Add a semantic-cut case with no blank line and specify how that path finds the table boundary.

- **[HIGH] Implementation sequence, step 1 — page boundaries are unavailable to the proposed joining rule.** PDF pages are joined with the same blank-line separator used between paragraphs ([ingest.py:369](src/knowledge_base/ingest.py:369)), and `_join_table_titles` receives segment text without offsets ([chunking.py:246](src/knowledge_base/chunking.py:246)). A non-running label at the end of page 1 followed by a table at the start of page 2 therefore looks adjacent and can be moved, although the plan excludes labels separated from their table by a page break. Preserve enough position information to reject that join and test it.

- **[MEDIUM] Implementation sequence, step 1 — a label followed by a “Table N” title needs an explicit second join.** For `label`, `Table 1: title`, then a table, the last prose paragraph is the title, so the proposed label pass cannot take the label; the existing title pass then moves only the title ([chunking.py:262](src/knowledge_base/chunking.py:262)). The planned test requires both in the table passage. Specify how the label is found after recognizing the title, while preserving the existing title precedence.

- **[MEDIUM] Outcome and testing — chunker tests do not establish the stored-passage outcome.** After either chunker returns, ingestion can split a passage again to fit the embedding provider’s input limit ([ingest.py:587](src/knowledge_base/ingest.py:587)). A large table can consequently be stored in pieces with the label only in the first. The plan should state the intended behavior for that bound and verify it through ingestion; its current chunker-only tests can pass while the stored result differs from the outcome.

REVIEW COMPLETE
~~~~
