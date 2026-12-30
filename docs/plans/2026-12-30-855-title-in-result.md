# A result names the paper it is from

Ticket: #855.

## Outcome

A result of `search_index` whose document is a registered paper says which paper: `"title"`, `"authors"` ("Hu et al.") and `"year"`. A session cites it without guessing from the file's name.

## Constraints

From the ticket:

- "A result whose cited document is a registered paper has `title`, `authors` and `year`, as the paper's record gives them. A long list of authors is cut to the first and "et al."."
- "They are those of the paper registered for that very file. When a preprint and its published version are both stored, each result names its own."
- "What the record does not know is absent from the result, never empty or guessed. A result from a document that is no paper stays as it is."
- "The order, the scores and the other fields do not change."
- "The tool's description and `docs/reference/mcp-tools.md` say it."

Settled here:

- **The link is `paper_paths.path` = the result's `source_uri`,** which is unique: one file, one paper.
- **`authors` is one string, for reading:** one name, two joined by "and", and from three on the first and "et al.", with the names as recorded. The full list stays in the paper's record.
- **One more statement for a whole answer,** after the results are chosen, so no rank can depend on it.
- **A record that does not read** (authors that are no JSON list of names) gives no `authors`, and no error. A blank title is left out. A list with a blank name in it gives no `authors`: the first author could be the missing one.
- **A superseded passage and a figure** name their paper too: the record belongs to the file. `also_in` stays a list of names.

## Implementation sequence

- [ ] **1. The three fields.** Commit `feat(search): name the paper that a search result is from`.
  - `src/knowledge_base/search.py`: `SearchResult.paper: dict`, empty by default, filled for all results by one statement over `paper_paths` and `papers`; a small function for the authors' line.
  - `src/knowledge_base/routes/search.py`: the fields, after `source_uri`, only those that are there; in the description: "``title``, ``authors`` and ``year`` are of the paper registered for the cited document, as recorded, and are quoted too; absent when not known."
  - Tests first, `tests/test_occurrences.py`, red because a result has no `title`: a paper with one, two and three authors; no year, no authors, authors that do not read; blank titles and names, alone and among others; a document that is no paper; two PDF papers with a passage of their own each and one they share, where each result names the paper of its own `source_uri`; a passage that a paper and a web page hold, where the filter changes the cited document and with it the fields; a figure; an earlier revision; a search without results. The order, the scores and all other fields equal those of the same search before the papers are registered.

## Documentation

The table of fields in `docs/usage/searching.md`; the sample and the text in `docs/reference/mcp-tools.md`, whose sentence that KB reports no publication date now says: `year` is the year on the paper's record, and no other date of publication is stored.

## Testing

As named, through `search_index`. The golden gate must not move.

## Verification

1. The whole Verify list of `AGENTS.md` at the final head, on a clean tree. Its image step does not apply.
2. On a copy of a real store, 144 searches with and without the change: the same results but for the three fields, how many results have them, and the time a search takes.

## Resolution

One independent review: Codex (`gpt-6.1-terra`, medium), a fresh thread, 2026-12-30.

1. **Medium, the test on a shared passage cannot show two PDF papers.** Accepted: two PDF papers with own and shared passages, and the case of the filter beside it.
2. **Medium, blank names and titles.** Accepted: left out, with tests.
3. **Low, the reference says that no publication date is reported.** Accepted: the sentence is corrected.
4. **Low, no test for a figure.** Accepted: added.
