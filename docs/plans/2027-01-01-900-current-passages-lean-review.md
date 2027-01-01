Reviewer: Codex (gpt-6.1-terra, high) via codex-headless-round.sh; its citations shortened to repository-relative paths

~~~~
Michaël, the plan needs revision before implementation. Confidence is high in the trigger, cache-concurrency and test-coverage findings; I could not verify the proposed SQLite query plans or January’s import procedure from the material inspected.

- **[BLOCKER] Shared passages can disappear from the table** — [plan.md:18](store/plan.md:18). If documents A and B both hold chunk X in their heads, then A releases X, the stated occurrence rule removes X unless another row in **A’s** head holds it. B still holds X, so the derived list contains it but both default search legs would omit it. The retention check must consider every document’s head.

- **[HIGH] REPLACE bypasses a required deletion trigger** — [plan.md:17](store/plan.md:17). With SQLite’s default `recursive_triggers=OFF`, `INSERT OR REPLACE` of an existing document fires its insert trigger but not the implicit delete trigger. Replacing a document at head 1 with head 2 can leave its head-1-only chunks in `current_chunks`. That contradicts the plan’s promise that later writers and the plain shell cannot make the table stale. The proposed random test does not name REPLACE or this pragma state.

- **[HIGH] The FTS structure record is not a content generation** — [plan.md:37](store/plan.md:37). Row 10 describes FTS segment structure; it is not a hash of the indexed terms and does not establish a unique version across rebuilds or database replacement. A rebuilt or replaced store at the same path can have the same structure record and names but different word counts, causing stale counts to be reused. The proposed tests check that particular writes invalidate the cache; they do not establish this invariant.

- **[HIGH] The cache lacks a consistent snapshot and rollback rule** — [plan.md:36](store/plan.md:36). If an ingest commits between reading the cache key and counting words, a search can publish counts under the wrong key; concurrent searches can then reuse them. Counts made inside a writer’s uncommitted transaction can likewise survive a rollback in the process-wide cache. The plan needs a snapshot-consistent read and a rule preventing uncommitted counts from being shared, with tests for both interleavings.

- **[HIGH] The comparison gate conflicts with the specified word rule** — [plan.md:34](store/plan.md:34), [plan.md:51](store/plan.md:51). For a query containing a common word and a word absent from the index, the planned rule falls back to the full query. The measured form can return no keyword hits. The plan acknowledges this difference but then requires zero differences against that form. The comparison needs an explicit expected exception and a separate test of the ticket’s fallback criterion.

- **[MEDIUM] Rollback and re-upgrade need cache coverage** — [plan.md:25](store/plan.md:25). A store can go v10 → v9, change indexed text under the old build, and return to v10 at the same path. The row-data migration test alone does not check whether a still-running process reuses counts from the earlier incarnation. Include this cycle in the cache invalidation design and test.

- **[MEDIUM] The performance claim lacks write-side and query-plan checks** — [plan.md:17](store/plan.md:17), [plan.md:31](store/plan.md:31). A large document changes many occurrences and then its head; the six row triggers can add substantial work to ingest, re-ingest, rename and deletion. The plan measures search time but sets no check on those writes or on whether SQLite and vec0 use the intended access paths. Capture the query plans and measure representative large-document writes as well.

- **[MEDIUM] The word tests omit tokenization and small-store boundaries** — [plan.md:38](store/plan.md:38). `C++20` is quoted as a phrase after spelling, while punctuation-only input can yield no FTS token. A `C++` case alone does not show that counts use exactly the expression searched in these cases. Also test empty, one-text and odd-sized stores, including the all-common fallback.

- **[MEDIUM] The rollback fixture chain must start at v10** — [plan.md:16](store/plan.md:16), [tests/conftest.py:60](tests/conftest.py:60). Existing helpers start by applying the README’s v9-to-v8 block. Once fresh stores are v10, that block’s version guard rejects them unless the new v10-to-v9 block runs first. The plan names the fixture file but should explicitly require updating the chain and exercising rollback through older versions.

NOT REVIEWED: January’s import and swap implementation outside the attached paragraph; actual SQLite and vec0 query plans.

REVIEW COMPLETE
~~~~
