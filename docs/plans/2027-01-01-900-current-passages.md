# A table of the current passages, and no scoring of the commonest words (#900)

## Outcome
A search without a filter reads which passages are current from a table, instead of working it out from the occurrences and the documents, and the keyword search no longer scores the words that half or more of the texts hold. On January's store (#812, 70,720 texts) that takes the middle search from 534 to 320 ms, its vector given. The table changes no list. The words left out changed no first 10 of 172 judged questions, but one that asked for the history too.

## Constraints
- "Both legs read it when a search has no filter, no `among` and no `include_superseded`; any other search stays as it is."
- "One migration, with backfill, and its way back."
- "The table equals the derived list after an ingest, a re-ingest, a delete, a redaction and an empty revision, and the search lists are the same as without it."
- "A word that half or more of the indexed texts hold is left out of the keyword search, counted by the index for the word as the search quotes it. If no word is left, the search is as today."
- "The counts are remembered, and made again when the indexed texts change."
- The table is kept by triggers and by nothing else: no Python code writes it. The plain `sqlite3` shell keeps it too: the triggers call no function of ours. One statement would pass them by: `REPLACE`, whose implicit deletion fires no trigger under SQLite's default. No writer uses it on the two tables, and a test keeps it so.
- Not in this change: a first pass over shortened vectors; the other readers of `passages`.

## Implementation sequence
- [ ] **The table.** Files: `src/knowledge_base/migrate.py`, `src/knowledge_base/db.py` (`init_schema`), `tests/conftest.py`, `tests/test_schema_migrate.py`, `tests/test_occurrences.py`, `tests/test_redact_store.py`, `README.md` (the upgrade to v10, its way back), `docs/reference/schema.md`.
  - Schema v10, `add_v10_current_chunks(conn)`: `CREATE TABLE current_chunks (chunk_id INTEGER PRIMARY KEY)`, filled by `INSERT INTO current_chunks SELECT DISTINCT o.chunk_id FROM chunk_occurrences o JOIN documents d ON d.source_uri = o.source_uri AND d.head = o.revision`, and six triggers, AFTER INSERT, UPDATE and DELETE of each of the two tables:
    - *held(c)*, the same condition everywhere, over every document: `EXISTS (SELECT 1 FROM chunk_occurrences o JOIN documents d ON d.source_uri = o.source_uri AND d.head = o.revision WHERE o.chunk_id = c)`.
    - on `chunk_occurrences` (UPDATE OF `chunk_id`, `source_uri`, `revision`): OLD's chunk leaves the table when it is not *held*; NEW's enters when it is.
    - on `documents` (UPDATE OF `source_uri`, `head`): each chunk of (OLD.source_uri, OLD.head) that is not *held* leaves; those of (NEW.source_uri, NEW.head) enter. Both are found by the unique index on (source_uri, revision, chunk_id), so an update of `observed_at` alone costs nothing, and a new head costs its own passages and the last one's, not the document's history.
  - Tests first:
    1. the `store` fixture of `test_occurrences.py`, which already checks each of its tests' stores at the end, also compares the table with the derived list: ingest, re-ingest, delete, empty revision, rename, figures, each in the tests that are there. `test_redact_store.py` gets the same check.
    2. a sequence of 400 random steps with a fixed seed on both tables (hold, release, a new head, a head moved back, rename onto a name that exists, a chunk shared by documents), the table compared after each step. It reaches what the writers of today do not. First among its fixed steps: A and B both hold X in their heads, A lets go, X stays; B lets go, X goes.
    3. each trigger removed in turn makes 2 fail (run once by hand, named in the pull request).
    4. a v9 store migrates to what a fresh one is (`test_every_origin_converges_to_one_shape`, extended), backfilled with a shared chunk and a superseded one.
    5. the way back to v9 changes no row that v9 has, and v10 applies again, also after the v9 build changed the store meanwhile. `roll_back_v10` becomes the first link of `tests/conftest.py`'s chain, so the older ways back are run from v10 down.
    6. no SQL in `src/` has `REPLACE INTO` either table, `INSERT OR REPLACE INTO` included, or `UPDATE OR REPLACE` of one.
  - Way back, in the README as for v9 (`sqlite3 -bail`, the unit stopped): `DROP TRIGGER` six times, `DROP TABLE current_chunks`, the stamp from 10 to 9. No passage, id, vector or log line changes, so nothing ingested since is lost.
  - Command: `uv run pytest tests/test_schema_migrate.py tests/test_occurrences.py tests/test_redact_store.py tests/test_rebase_paths.py -q`
  - Commit: `perf(db): a table of the passages that a current revision holds`
- [ ] **Both legs read it.** Files: `src/knowledge_base/search.py`, `tests/test_search.py`.
  - Tests first: with `current_chunks` emptied by hand, a default search finds nothing in either leg (so it is read), and one with `source_type`, `chunk_strategy`, `among` or `include_superseded` finds what it did (so it is not). On a store with shared, superseded and renamed passages, each leg's list with the table equals the one with `_IN_HEAD`.
  - Change: when `_eligibility` gives no condition and `include_superseded` is false, the keyword leg has `AND EXISTS (SELECT 1 FROM current_chunks WHERE chunk_id = chunks_fts.rowid)` and the vector leg `AND rowid IN (SELECT chunk_id FROM current_chunks)`. Otherwise today's SQL, letter for letter.
  - SQLite's plan for both, on the trial table of the measure (51,593 rows): the keyword leg looks each match up by the integer key, `SEARCH … EXISTS USING INTEGER PRIMARY KEY (rowid=?)`; the vector leg scans the table once into vec0's own list, as it does today with the occurrences. The pull request shows the same for the built table.
  - Commit: `perf(search): read the current passages from their table`
- [ ] **The commonest words.** Files: `src/knowledge_base/keywords.py`, `src/knowledge_base/search.py`, `tests/test_keywords.py`, `tests/test_search.py`, `docs/usage/searching.md`.
  - Rule: after `spell`, a word is kept when `0 < 2n < N`, n being what `chunks_fts MATCH` counts for it as quoted, N the indexed texts, superseded ones included. If none is kept, every word is searched, as today. A word that no text holds finds nothing either way; counting it as left would make a question of common words and one misspelt word find nothing by keywords. This is the only departure from the measured form, and it can show only where that form's keyword list was empty, which no judged question had.
  - It applies to the whole question, not to `keyword_prefilter`, which has its own list of words: as measured.
  - Counting runs under the search's deadline (`_until_deadline`), as the keyword search does.
  - Remembered per store file for the process, not per connection: the server's threads, and their connections, come and go. The counts hold while the keyword index is unchanged, which two records of the index itself say, both described in SQLite's FTS5 page under "Fts5 Data Structures": its structure (`chunks_fts_data`, rowid 10) holds a count of all that was ever written to it, which only grows until a rebuild; its averages (rowid 1) hold the number of texts and of words. Both are needed: a text of signs alone changes the second only, and with it N. `SELECT id, block FROM chunks_fts_data WHERE id IN (1, 10)` is two lookups. Not `PRAGMA data_version`: every search writes its log line, and would throw the counts away.
  - A rebuild starts that count again. Only `names add`, `names remove`, `redact --rewrite` and a migration rebuild, and a store is put back from a copy only with the server stopped: each needs the store lock, so no serving process, and no memory of one, lives through them. The list of names is part of the key all the same, for a program that holds the store and changes it itself.
  - Safe beside an ingest: the records, N and the counts are read inside one read transaction (`BEGIN` … `COMMIT`), so they are of one moment. On a connection that is in a transaction of its own already, the counts serve that search and are not remembered, since a rollback would take its writes back.
  - An in-memory store has no file and is counted each time. At most 50,000 words are remembered, then all are counted anew.
  - Tests first: a word in exactly half the texts is left out, one in fewer is kept; only common words: the same hits as today; common words and one that no text holds: the same hits as today; `C++` and `C++20`, a phrase of two words, counted by the very expression that is searched; a question of signs alone (`-- ???`), which the index drops; a store without a text, with one, with three; a word in one of two texts, left out, and in one of three once a text of signs alone is added, kept; 400 writes in a row, a different pair of records after each; a commit by another connection in the middle of the counting, which this search does not see and the next one counts; a search inside an uncommitted ingest, rolled back, which leaves nothing remembered; a second search counts nothing (the statements traced with `set_trace_callback`), one on another connection neither; an ingest, a deletion, a redaction and a change of the names each make the next search count again; a search's own log line does not; the deadline ends the counting with `KeywordSearchExpired`.
  - Change: `query_words(query) -> list[str]` taken out of `compile_fts_query`, which keeps its result; `_telling_words(conn, words, names)` in `search.py`.
  - Commit: `perf(search): leave the commonest words out of the keyword search`

## January's import (#812)
- This release is in service before the copy of the store is taken, so the copy and the new store are both at v10, as the swap asks (it carries the searches over only between stores of one schema, and wants `migrate` to have nothing to do).
- The build and the dropping of the history write through `ingest_file` and `reingest_file`, so the triggers keep the table, and `VACUUM INTO` copies it. The comparison of the store in service with its copy reads every ordinary table, this one too: equal when nothing was ingested.
- Its check of each file gets one line more: the table equals the derived list.

## Documentation
Named in each item: README, `schema.md`, `searching.md` (a section "Common words": which are left out, and that they are counted again after any change to the texts).

## Testing
Unit and store tests above. By hand, outside the suite: the 2,580 lists (172 judged questions, five kinds of request, three stores) of the built code against the measured forms: the table alone against today's code, 0 differ; with the words, against the measured form, 0 differ where that form's keyword list is not empty. Where it is empty, the built list must be today's; expected 0 such questions, and the count is shown. The time on the same stores beside the measured one. The cost of writing, before and after, on the largest document (1,464 passages over its revisions): ingest, a new revision, a rename, a deletion.

## Verification
AGENTS.md's list at the final head, the golden gate included: no judged rank moves, or each that does is recorded and explained. The image step does not apply.

## Resolution
Codex (gpt-6.1-terra, high), one review, `2027-01-01-900-current-passages-lean-review.md`.
1. **Blocker, a shared passage can leave the table.** Accepted: the condition was meant over every document and the sentence did not say so. It is given as SQL now, and the case is the first step of the sequence test.
2. **High, `REPLACE` passes the deletion triggers by.** Accepted as a limit: the promise is narrowed, and a test keeps `REPLACE` off the two tables. `recursive_triggers` is a setting of each connection, which the shell would not have.
3. **High, the structure record is no generation of the content.** Accepted in part: it holds a count of writes that only a rebuild starts again, and no serving process lives through a rebuild or a replaced file, by the store lock. Said so, with a test of 400 writes. Tried beforehand on SQLite 3.55: 30,000 commits of inserts, deletions, rewrites and merges, no record twice.
4. **High, no snapshot and no rule for a rollback.** Accepted: read before and after, and nothing remembered from inside a transaction; both are tested.
5. **High, the comparison asks for 0 differences against a form that the rule departs from.** Accepted: the exception is counted apart and has its own expected list, today's.
6. **Medium, the way back and a new upgrade under a running process.** Not taken as a test: both need the store lock, so the process is gone, and its memory with it.
7. **Medium, no check of the writes' cost and of the query plans.** Accepted: the plans are shown above, the writes are measured.
8. **Medium, words that the index splits or drops, and small stores.** Accepted: named in the tests.
9. **Medium, the chain of ways back must start at v10.** Accepted: named in the item.
Not read by the reviewer: January's programs, which are private. Checked by the plan's author against those programs: nothing there writes the two tables but KB's own commands, and the swap's comparison reads every ordinary table.

The same reviewer read the revision (`2027-01-01-900-current-passages-lean-review-2.md`):
1. **High, a write in the middle leaves one search with counts of two moments.** Accepted: one read transaction instead of two readings of the record.
2. **High, the structure record does not show a change of N.** Accepted, and seen in a trial: a text of signs alone leaves it as it was. The averages record joins the key, and the case is a test.
3. **Medium, the guard on `REPLACE` misses a spelling.** Accepted: the three spellings are named.
