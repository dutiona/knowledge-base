Reviewer: Codex (gpt-6.1-terra, high) via codex-headless-round.sh; its citations shortened to repository-relative paths

~~~~
Michaël, the revision settles six of the nine findings. Confidence is high in the remaining trigger-test and concurrency gaps; the FTS cache key still needs a stronger correctness argument.

1. **Shared passage:** settled. The revised predicate checks all documents, and the test names the failure.
2. **REPLACE:** partially settled. The limitation is acknowledged, but the proposed guard misses an equivalent SQL spelling.
3. **FTS structure record:** not settled. The additional observations support the approach but do not establish that the key covers every change relevant to the counts.
4. **Snapshot and rollback:** partially settled. The revision prevents publishing some inconsistent counts, but still uses them for the current search.
5. **Measured-form comparison:** settled.
6. **Rollback and re-upgrade cache:** settled for the stated stopped-server workflow, conditional on that workflow being enforced.
7. **Write cost and query plans:** settled as a verification plan.
8. **Tokenization and small stores:** settled as test coverage.
9. **Rollback fixture chain:** settled.

The revised portions introduce or leave these specific problems:

- **[HIGH] A detected concurrent write still leaves the current search with mixed counts** — [plan2.md:42](store/plan2.md:42). Suppose the search counts word A, an ingest commits, and it then counts word B and reads the new total. The two structure reads differ, but the plan says those counts “serve this one search.” A and B can therefore be classified against different index states. Retry against a consistent snapshot, including the total and the keyword search, rather than merely avoiding caching the result.

- **[HIGH] An index-structure key alone may not invalidate the denominator** — [plan2.md:37](store/plan2.md:37), [plan2.md:40](store/plan2.md:40). Consider adding a text containing only punctuation: it increases the number of indexed texts, but contributes no searchable term to a segment. A word previously in one of two texts is common; after the addition it is in one of three and must be kept. The plan does not establish that row 10 changes for this case. Test that exact transition and make the cache key account for changes to **N** as well as term postings.

- **[MEDIUM] The REPLACE guard misses `INSERT OR REPLACE`** — [plan2.md:27](store/plan2.md:27). A later writer can use `INSERT OR REPLACE INTO documents`, pass a test looking only for `REPLACE INTO`, and silently retain chunks from the replaced head with default recursive-trigger settings. The guard must cover both forms; the plain-shell claim also needs to state that this operation is excluded.

REVIEW COMPLETE
~~~~
