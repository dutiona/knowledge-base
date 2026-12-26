# refactor(ingest): stop building folder summaries (#723)

One pull request, `Closes #723`, cut from master 83d7ad5. It comes before the third pull request of #732.

## Outcome

Nothing builds, embeds or searches folder summaries any more: an ingest sends the embedder its passages and nothing
else. No schema step is needed. A release cut after this one and before the third pull request of #732 opens today's
stores as they are, and a store migrates once, to schema 8, with that pull request. No judged rank moves.

## Constraints

- **The three tables stay in schema 7, empty, until #732's schema 8 drops them.** That is the smallest way: no
  migration, no maintenance window, and the previous release can take the store back. Two other ways were weighed:
  - Drop them now, as schema 8, and give #732 the number 9. `migrate` runs both steps in one window, but any release in
    between then needs a window of its own, and the previous release refuses the store.
  - Leave the old rows where they are. A summary holds the first 200 characters of each document, so the text of a
    removed document would stay in the store.
- **So a store's old summaries are deleted when it is next opened at schema 7** by the server or by a command that
  embeds, both under the store lock. They are derived from the passages, and nothing has read them since #733. The other
  commands, and the first open of a store that has no version yet, leave them to the next start of the server.
- **`redact` goes on looking at them** until schema 8. A summary can hold a secret that no passage holds (a file name, a
  rule added since, a refresh that failed), so the report keeps its key `folder_summaries_to_rebuild`, and `--rewrite`
  still deletes such a summary. Only the rebuild goes.
- **The way back** is the previous release on the same file: it finds the tables it knows and builds a folder's summary
  again at the folder's next ingest. For that, a promotion still recreates the vector table, empty, at the new
  dimension.
- No table, view or column changes, and neither do the stored passages, their hashes and their vectors. #511 (centroids
  for folders) stays open: it would build on the passages' vectors, not on this text.

What each command loses:

| Command | Loses |
| --- | --- |
| `ingest`, `reingest` | one more embedding per folder touched, and the warning when it fails |
| `remove` | nothing to see: it dropped the folder's summary |
| `status` (MCP) | the key `folder_summaries` |
| `re-embed`, promotion | the embedding of every summary before the switch, and the key `folders_processed` |
| `redact --rewrite` | the rebuild of the summaries, and the key `folders_rebuilt` |
| `rebase-paths` | the keys `folders` and `folders_left`, and the refusal when only a summary stands under `NEW` |

## Implementation sequence

Each item ends with the whole suite green; its tests are the ones that name what it removes (`grep -rniE
"folder.?summar|folders_|_rebuild_summaries" tests`).

- [ ] **No command counts, moves or rebuilds them.** `documents.py`, `redact_store.py`, `db.py` (`IndexStats`),
  `routes/search.py`, the help texts of `rebase-paths` and `redact` in `indexer.py`.
  - Tests first: `rebase_paths` returns `documents` and `papers` only (and `papers_left` between two kinds of names);
    `status` has no key on folders; `rewrite` deletes a summary that alone holds a secret, builds none and calls no
    embedder for it. Red: the extra keys, and a summary built again.
  - Change: three rows leave `NAME_COLUMNS`, with the filter and the deferred foreign keys that served them.
    `_rebuild_summaries` goes; the pending marker stays, for the purge, and the tests that interrupt a rewrite there
    interrupt it at the purge.
  - Commit: `refactor(db): stop counting, moving and rebuilding folder summaries`
- [ ] **Nothing builds them, and old ones go.** `ingest.py`, `embed_swap.py`, `db.py` (`init_schema`), the help text of
  `remove`; `folder_summaries.py` is deleted, with its tests but the one on slashes in a document's name, which moves to
  `tests/test_ingest.py`.
  - Tests first: the texts the embedder receives from `ingest_file`, `ingest_directory` and `reingest_file` are exactly
    the passages stored (red: one more per folder). `promote_space` on a store with a summary calls no provider, and
    leaves an empty vector table at the new dimension (red: it embeds). A store at the current schema that holds a
    summary, its vector and its cut record has none of the three after `init_schema`, read through a second connection,
    and every other table is as before, the vector table's own storage aside (red: they are still there).
  - Change: the calls in `ingest.py`, `_skip_folder_summary` and `record_folder_truncation` go. `promote_space` loses
    the embedding and keeps every check where it is; the test of a target that changes before the lock changes it from
    the first completeness check, since no embedder is called there any more. The promotion no longer touches the cut
    records. Where `init_schema` finds the current version and a summary, it deletes the summaries and their vectors in
    one transaction and commits it; the cut records follow by their foreign key.
  - Commit: `refactor(ingest): stop building folder summaries`
- [ ] **The documentation**, below. Commit: `docs: folder summaries are gone`

## Documentation

- `README.md`: the lists of tables, the renaming of a store and the notes on schemas v5 and v7 lose their summaries. One
  short upgrade note: nothing to run, the first start deletes them, and the keys that went.
- `docs/reference/schema.md`: the three sections and their lines in the diagram become one sentence: three tables that
  no code fills, dropped by the next schema step.
- `docs/usage/ingesting-documents.md`, `docs/usage/embedding-spaces.md`, `docs/design/architecture-overview.md`,
  `docs/design/project-management.md`, `CLAUDE.md`, `utils/scripts/sync-labels.sh`, and the docstrings and comments of
  the modules above. The ADRs and the two design notes that discuss the summaries as they were stay as written.
- #732: one comment for its item 12. The step to schema 8 drops the three tables, with `IF EXISTS`; older stores still
  pass through their creation. The deletion at open, the empty vector table of a promotion and `redact`'s look at the
  summaries go with them, and so do the tests that seed the tables or expect them (`test_a_v4_database_migrates_to_v5`
  among them). Its SQL back to schema 7 creates `folder_summaries` again, empty: the one table this release reads. It
  need not create the vector table, which the plain `sqlite3` shell could not do.

## Testing

As above, on real SQLite stores with the recording embedder of `tests/conftest.py`. A test that uses a summary only as
one more text (redaction, renaming, identity) loses that case.

## Verification

The Verify list of `AGENTS.md` at the final head, the golden gate included: it moves no rank, since `search.py` does not
change. By hand, on a copy of a real store of 259 PDFs: opening it empties the three tables, and a dump of every other
table is the same before and after, the vector table's own storage aside. Then the previous release opens that copy and
builds a folder's summary again, also after a promotion to another dimension.

## Resolution

agy and OpenCode reviewed each version, but for the first, which only agy did. Codex stopped at its usage limit in the
first round and gave no finding; OpenCode takes its seat.

First version (agy):

1. **High, the list of text stores in `tests/test_redact_paths.py` is not named.** Accepted: each item now takes every
   test that names what it removes, found by one search, and ends with the whole suite.
2. **High, before the first start `redact` can call a store clean and `remove` leaves text behind.** Accepted for
   `redact`, see 7. For `remove`, the server is stopped then, and its next start deletes the rest.
3. **High, the help texts of three commands still speak of summaries.** Accepted.
4. **Medium, the deletion must bear a missing table and a vector without its summary.** Refused: every store at schema 7
   has the three tables, and a missing one should fail loudly. The two deletions are one transaction, and a vector alone
   holds no text.
5. **Medium, the refusal of an open transaction must stay before the lock.** Accepted.
6. **Low, the previous release suffers from a change of dimension.** Accepted, see 10.

Second version (OpenCode):

7. **Blocker, a summary can hold a secret that no stored passage holds.** Accepted: the second version claimed the
   opposite, and was wrong. `redact` keeps its look at the summaries.
8. **High, three findings: commits that are not green alone, and tests not named.** Accepted: two code items instead of
   three, the search above, the whole suite after each. Only one of the two tests said to move can move.
9. **High, the note on schema v5 and prose in the modules.** Accepted.
10. **High, the remedy named for the way back after a change of dimension does not work.** Accepted: a promotion goes on
    recreating the vector table, so no remedy is needed.
11. **Medium, what schema 8 then has to do was incomplete, and its SQL back could not create a vector table.** Accepted:
    the comment on #732 says it in full.
12. **Low, a command that is refused has already deleted the summaries.** Kept: they are derived and unread, and the
    deletion is the same whatever follows.

Third version (agy: no finding; OpenCode: its earlier findings settled, but for the first below):

13. **Medium, the comment on #732 leaves out the cut records, `IF EXISTS` and one test, and a promotion after its way
    back would miss a table.** Accepted: the promotion leaves the cut records alone, and the comment names the rest.
14. **Medium, the check that the space is unchanged compares with the row read before the lock, and its test hangs on
    the embedding.** Accepted: `promote_space` keeps its checks as they are, and the test gets another hook. The third
    version had misread that code.
15. **Low, a store without a version is not cleaned at its first open.** Accepted in words: the next start does it.
16. **Low, the deletion's test could pass on an uncommitted state, and the vector table's storage changes too.**
    Accepted.
