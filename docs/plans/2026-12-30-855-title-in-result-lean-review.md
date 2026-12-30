Reviewer: Codex (gpt-6.1-terra, medium) via codex-headless-round.sh, a fresh thread

~~~~
Michaël, the plan needs revision before implementation. Confidence: high.

- **[MEDIUM] The shared-passage test cannot establish both PDF results as described.** `search` chooses the first eligible holder, and its filters distinguish source type and chunk strategy—not document path ([search.py](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/855-title-in-result/src/knowledge_base/search.py:467)). The existing filter test switches between a web document and a Markdown document ([test_occurrences.py](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/855-title-in-result/tests/test_occurrences.py:655)). For a preprint and a published version both stored as PDFs, the same filter may continue to cite the first holder. Add a case with two PDF papers and shared **and distinct** passages: assert that each distinct passage gets its own paper and that the shared passage gets the paper of its actual `source_uri`. Keep the cross-type filter case to check that changing the cited holder changes the metadata.

- **[MEDIUM] Empty recorded names are not covered by the omission rule.** Paper registration does not call `_check_fields` ([papers.py](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/855-title-in-result/src/knowledge_base/papers.py:181)), and correction accepts a list containing empty strings ([papers.py](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/855-title-in-result/src/knowledge_base/papers.py:210)). Thus `[""]` is a JSON list of strings but could produce an empty `authors`, contrary to the ticket. An empty title can also be registered. Specify and test omission for blank title and author data, including mixed blank and nonblank names, without guessing a name.

- **[LOW] The documentation update leaves a contradictory statement unless it explicitly revises it.** The reference currently says the KB stores no publication date and reports none ([mcp-tools.md](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/855-title-in-result/docs/reference/mcp-tools.md:305)). A paper’s recorded `year` will now be reported. Update that statement to distinguish the recorded publication year from the document’s ingest and observation times.

- **[LOW] Figure behavior is promised but has no planned test.** The plan says figures name their paper, yet its test list contains no figure. Add a `source_type="figure"` result linked to a registered paper, asserting its metadata comes from its cited file. Figures are stored and selected by `source_uri` ([vision.py](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/855-title-in-result/src/knowledge_base/vision.py:1904)).

REVIEW COMPLETE
~~~~
