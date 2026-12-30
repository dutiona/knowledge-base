Reviewer: Codex (gpt-6.1-terra, medium) via codex-headless-round.sh, a fresh thread

~~~~
Michaël, the plan needs changes before implementation. Confidence: high.

- **[HIGH] The arguments cannot identify the revision of the result.** Search returns `revision` with every hit ([routes/search.py](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/857-read-on/src/knowledge_base/routes/search.py:150)), but the plan passes only `chunk_id` and `source_uri`. If a session finds passage A in revision 1, the document changes to revision 2 while retaining A, and the session then calls `read_on`, the planned query returns revision 2’s neighbours beside a revision 1 result. The current view deliberately hides the old occurrence ([migrate.py](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/857-read-on/src/knowledge_base/migrate.py:248)). Require the result’s revision and compare it with the document head in the same statement; test a retained passage whose neighbours change.

- **[MEDIUM] The stdio test plan misses a hard-coded count.** Adding the tool makes the assertion at [test_server.py](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/857-read-on/tests/test_server.py:797) fail: it expects 49, independently of the tool-name list the plan mentions. Update that assertion as well.

- **[LOW] The documentation scope leaves a stale network-tool list.** Both [CLAUDE.md](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/857-read-on/CLAUDE.md:72) and [architecture-overview.md](/Users/michael-roynard/dev/knowledge-base/.worktrees/feat/857-read-on/docs/design/architecture-overview.md:44) enumerate the five network tools. The plan says to update one *or* the other where it gives a number; both lists need updating.

REVIEW COMPLETE
~~~~
