Reviewer: OpenCode (opencode-go/deepseek-v4.1-flash) via opencode-round.sh

~~~~
Plan SHA-256: 02a67658805fd5e2b733f7d73020a506ec6da56027b48f2c53bf74ebbff5f502

Delta review: all four open findings are settled; the changes introduce no new finding.

9. **Settled — #732 handoff (cut records, `IF EXISTS`, shape test).** `plan.md:66-67` says promotion no longer touches the cut records, so `_write_folder_summaries_vec` no longer runs `DELETE FROM folder_summary_truncations` (`src/knowledge_base/embed_swap.py:394`); promotion only drops/recreates the empty vector table (`embed_swap.py:395-401`), which works on the rolled-back schema-7 store where only `folder_summaries` exists. The comment now specifies `IF EXISTS` for the three drops (`plan.md:81-82`) and names tests that seed or expect the tables, including `test_a_v4_database_migrates_to_v5` (`plan.md:83-84`; `tests/test_embed_identity.py:138-152`). `folder_summaries` is then the only table read at open/report/rewrite when empty, consistent with `plan.md:84-85`.
10. **Settled — promotion checks and the changed-target test.** `plan.md:64-66` keeps the checks where they are, so the pre-lock snapshot (`src/knowledge_base/embed_swap.py:421`), identity refusal (`:427`), the unchanged comparison against that snapshot under the lock (`:445-447`) and both `_check_promotable` calls (`:435, :448`) remain. Moving the test's hook to the first `_check_promotable` (remove the target after that check passes, before `BEGIN IMMEDIATE`) still exercises the under-lock "changed during promotion" refusal; Resolution 14 notes the misreading was in round 3, not the code.
11. **Settled — versionless store's first open.** `plan.md:19-21` now says deletion happens when next opened **at schema 7**, and that the first open of a store with no version leaves them to the next start. That matches `init_schema`'s version-`None` path (`src/knowledge_base/db.py:1430-1461`), which builds/migrates/stamps without the current-version deletion; the next open at schema 7 (including the server's first tool connection through `_conn._get_conn`) deletes them.
12. **Settled — committed state and vector shadow storage.** `plan.md:61-63, 67-68` specifies the deletion is committed and checked through a second connection, and excludes the vector table's own storage from "every other table"; `plan.md:95-96` carries the same exception into the manual dump. That avoids both the uncommitted-delete false green and the vec0 shadow-table false failure.

LGTM

REVIEW COMPLETE
~~~~
