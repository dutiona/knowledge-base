Reviewer: DeepSeek V4.1 Flash via OpenCode (three resumed headless rounds)

~~~
Earlier findings from round 2:

- Plain-connection write test — settled: `tests/test_db.py` now writes `config`, which has no triggers, so it tests read-only refusal without resolving `spelled`; no other plain connection in `tests/` writes a table with the new triggers.
- Trigger names binding and post-change writes — settled: `plan.md:77-78` fixes the names as a live `(SELECT group_concat(name, ' ') FROM search_names)` subquery, never inlined, and `plan.md:101` tests ingesting after both `add` and `remove` plus FTS5 integrity-check.
- Empty-list/NULL handling — settled: `spelled` accepts `None` or empty names for `group_concat`'s empty result, and `plan.md:72,101` covers `None`, empty list, and ingest/search with all three names removed.
- Plain-shell boundary — settled: `plan.md:8-9` and the README item (`plan.md:116`) state exactly what a plain connection can and cannot do, including `chunks_fts`/`chunks_named` text reads and index rebuilds.

Altitude report SHA-256: acbb155fe61b84ef1a5f4f9a60fadfee8f1913fbf72f5218e7aea23ab13cc5c0

No new findings. LGTM.

REVIEW COMPLETE
~~~

## Resolution

- Round 1, MEDIUM, the redaction tripwire: taken, item 5.
- Round 1, MEDIUM, the rollback helpers on a v9 store: taken, item 3 adds `roll_back_v9` and the literal versions.
- Round 1, MEDIUM, no current-store guard on `names`: taken, item 5, with tests on a missing and on a v8 store.
- Round 1, LOW, the README's rollback chain: taken, item 2. The v6 block keeps its own check, since it is one `UPDATE` that changes nothing on another version.
- Round 1, LOW, Docker in the verification: taken, podman with docker as the alternative.
- Round 2, MEDIUM, a plain connection in `tests/test_db.py`: taken, item 3.
- Round 2, MEDIUM, how the triggers read the names: taken, a live subquery, with tests of a write after an `add` and after a `remove`.
- Round 2, LOW, an empty list: taken, items 3 and 5.
- Round 2, LOW, the plain shell's limit: taken, stated exactly after a check on a v9 copy.
- Round 3, a narrow read of these four fixes, allowed by the coordinator: LGTM.
- Degraded: Codex's seat went to OpenCode, because Codex was out of quota.
- The advisory simplicity pass (Claude Sonnet) replaced the recursive SQL expression by a Python function: taken after a probe.
