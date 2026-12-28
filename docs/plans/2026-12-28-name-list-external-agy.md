Reviewer: Gemini 4 Hydrogen, medium, via agy (three resumed headless rounds)

~~~
Michaël, here is the round 3 review of `.review/plan-delta-r3.diff`.

All four fixes settle their round 2 findings without introducing new faults:
1. **Read-only test on a plain connection (`tests/test_db.py`)**: writing `config` instead of preparing `UPDATE chunks` avoids hitting `no such function: spelled` before the read-only error, and checking the remaining plain connections in `tests/` covers any other call sites.
2. **Live subquery in view and triggers**: using `(SELECT group_concat(name, ' ') FROM search_names)` in `chunks_named` and all three `chunks` triggers keeps every write in sync with `search_names`, backed by ingest/search/integrity-check tests after `add` and `remove`.
3. **Empty list (`None` / `""`) handling in `spelled`**: handling `None` from `group_concat` on an empty `search_names` table and testing `None`, `""`, and ingest/search with all names removed covers the empty-table path.
4. **Plain `sqlite3` shell limits**: the Design and Documentation sections now state accurately what works (`PRAGMA integrity_check`, `.dump`, `VACUUM`, ranked `MATCH`, `chunks`, the way back) and what fails (`no such function: spelled` on passage writes, index rebuilds, and reading text via `chunks_fts` or `chunks_named`).

[Antigravity Review] LGTM
Altitude report SHA-256: acbb155fe61b84ef1a5f4f9a60fadfee8f1913fbf72f5218e7aea23ab13cc5c0
REVIEW COMPLETE
~~~

## Resolution

- Round 1, LOW, the redaction tripwire also matches `chunks_fts`: taken, item 5 adds it to `NOT_TEXT` beside `search_names`.
- Round 2, on the function in place of the SQL expression: LGTM.
- Round 3, a narrow read of the four fixes that answer OpenCode's round 2, allowed by the coordinator: LGTM.
- Degraded: Codex's seat went to OpenCode, because Codex was out of quota.
- The advisory simplicity pass (Claude Sonnet) replaced the recursive SQL expression by a Python function: taken after a probe.
