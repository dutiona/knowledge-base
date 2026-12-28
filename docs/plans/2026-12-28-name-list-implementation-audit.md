# Implementation audit, pre-review (#684)

Plan: `docs/plans/2026-12-28-name-list.md`, sha256 `ccec94a2fcd8e00436fdb0f3bf62de0fd482b7952fd0399f516cca45fc1a51d8`.
Implementation head audited: `d99bd5f` (the commit before this file).

| Item | Status | Where |
| --- | --- | --- |
| 1. The purge test sees the index's terms | Implemented | `tests/test_redact_store.py`, `_shows`: 10 tests fail without the rebuild |
| 2. Each way back refuses another version | Implemented | `README.md`, `tests/conftest.py`, `tests/test_schema_migrate.py` |
| 3. The index through a view, schema v9 | Implemented | `search_names.py`, `migrate.add_v9_search_names`, `db.get_connection`: 3,078 tests passed and no golden rank moved with an empty list |
| 4. The three names count | Implemented | `search_names.spell`, `search.search`, `replay.quotes`: q0014, q0016, q0022 and q0105 move, no answer won or lost |
| 5. The command | Implemented | `indexer.cmd_names`, `search_names.change` |

Implemented 5, Modified 0, Dropped 0, Incomplete 0, Added 0: divergence 0%.

Variations that keep the intent:

- `change` rebuilds through `with conn:`; the test that list and index change together drops `chunks_fts` first, as planned.
- The three agent files name the new module, not `AGENTS.md` alone: master's last change does the same.
- Rebased on #791, which added `link-papers`: both commands stand in the lists that both changes extend.

Checked beyond the plan's tests, on a copy of a real store of 40,304 passages: `migrate`, the list, a dry run and a change with the same count four times (54), the way back with the plain
shell (`c` 9,212 matches again), the same block refused a second time, `migrate` again. On the image's SQLite 3.46.1 the three new or changed test files pass (121 tests).
