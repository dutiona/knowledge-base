# The page of a passage in a search result

Ticket: #825. It stands on #824, which gives a passage its own pages.

## Outcome

A result of `search_index` that comes from a PDF says on which page it stands: `"pages": [7]`, or `[7, 8]`. A person or a session opens the paper there, and a quote can be checked at once.

## Constraints

From the ticket:

- "A result of `search_index` from a PDF has a field `pages`: the pages that the passage comes from, counted from 1 as the PDF has them."
- "The field is left out when the passage names more than two pages. That is the case of many passages stored before #824, until their paper is ingested again."
- "The field is left out for a document that has no pages."
- "No page in `related_papers`, no position inside a page, no page number as printed on the paper, no change of the database."

Settled here:

- **Also left out** when the passage carries `pages_uncertain` (#824): its pages are those of a longer text it was cut from, its section or a very long passage cut again for the embedder, so they would claim more than is known, even when they are one or two.
- **The pages are the cited document's.** A passage held by several documents is cited by one; `also_in` names the others without their pages.
- **A figure has no `pages`:** its own metadata is of another kind, and nobody asked.
- **The rule has one home,** a function in `search.py` that reads a passage's metadata; `SearchResult.pages` is None when the field is to be left out.
- A wrong page is worse than none: metadata that does not hold a list of one or two whole numbers from 1 up (`true` is none) gives no field, and no error.

## Implementation sequence

- [ ] **1. The field.** Commit `feat(search): show the page of a passage in a search result`.
  - Files: `src/knowledge_base/search.py` (the metadata is read with the row, `SearchResult.pages`), `src/knowledge_base/routes/search.py` (the field, only when it is there, and one sentence in the tool's description), `tests/test_occurrences.py`, `docs/usage/searching.md`, `docs/reference/mcp-tools.md`.
  - The sentence: "``pages`` are a PDF passage's pages, counted from the file's first; absent when they are not known closely."
  - Tests first, `uv run pytest -q tests/test_occurrences.py`; red: a result has no `pages`.
    - Through a real ingest of a PDF whose parsed pages are given: a passage of page 2 says `[2]`, one over two pages says both.
    - No field: a passage that names three pages, one marked `pages_uncertain`, a text without pages, a figure, and metadata with no list, with `[0]` or with `[true]`.
    - A passage that a text and a PDF both hold: `pages` is there when the PDF is cited, not when the text is.
    - With `include_superseded`, an earlier revision's passage has its own pages.

## Documentation

The table of fields in `docs/usage/searching.md` and the sample and text in `docs/reference/mcp-tools.md`, which say that a paper stored before #824 may show no page until it is ingested again.

## Testing

As named, through `ingest_file` and `search_index`. The golden gate must not move: no rank depends on the field.

## Verification

1. The whole Verify list of `AGENTS.md` at the final head, on a clean tree. Its image step does not apply.
2. On a copy of a real store: how many PDF passages would show their page today, and after #824. The release's text needs it: it says when the field appears.

## Resolution

One independent review: Codex (`gpt-6.1-terra`, medium), a fresh thread, 2026-12-29.

1. **High, a passage cut again for the embedder keeps the pages of the whole.** Accepted, at its source: #824 now marks and counts such a passage as `pages_uncertain`, with a test, and this plan leaves its field out.
2. **Medium, 0 and `true` would pass as pages.** Accepted: from 1 up, no booleans, both tested.
3. **Low, two of the measures decide nothing.** Accepted for the size of an answer, which is gone. The count on a real store stays, with its reason.
