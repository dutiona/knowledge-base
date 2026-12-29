# Register papers from a checked list

Ticket: #815.

## Outcome

`knowledge-base-ingest register-papers FILE` gives the papers of a JSON list their records, all of them or none, once their files are ingested. It is the sister of `correct-papers`: the same kind of list, the same care, for papers that have no record yet.

## Constraints

From the ticket:

- "It registers the whole list in one transaction, or nothing."
- "It refuses the list, naming the entries, when a file has no current passage in the store; the message says to run `ingest` first."
- "It refuses it when a file already belongs to a paper, when a file or a DOI is in the list twice, when a DOI belongs to another paper, and when the file is not there or its bytes have another sha256."
- "The links between papers are made once, after the whole list, as an ingest does."
- "No ingest of the files, no record guessed from a PDF or a `.bib`, no change of a registered paper, no tool over HTTP."

Settled here:

- **An entry:** `file`, `sha256` and `title` are required; `authors`, `year`, `venue`, `doi` and `bibtex` are optional, with the values that `correct-papers` accepts. Another key is ignored, so that a list can carry its notes. `file` is a path or a `corpus:/` name, as `ingest` and the search results write it; two spellings of one file count as the same file.
- **The order of the checks:** the form of every entry, a file listed twice included; then the files on disk (there, with these bytes), read before the transaction so that it stays short; then, under `BEGIN IMMEDIATE`, what only the store can say: each file has a current passage and no paper, each DOI, as it will be stored, is free and in the list once. Nothing is inserted before every check has passed, so another connection cannot change the answer in between.
- **A link to a file** is stored by `ingest` under the name of the file it leads to. A list that gives the link's `corpus:/` name is therefore refused as not ingested.
- **A refusal names every faulty entry of the check that failed, by its file,** and never quotes a title, an author or a DOI. For files without a passage it says: `run knowledge-base-ingest ingest on them first`.
- **The links come after the commit.** If they fail, the papers stay registered and some citations may be stored; the command says that the links are not complete, names `link-papers`, which makes the rest, and exits 1.
- **`register_paper` does not change** for its callers: it still commits, and still registers a paper whose file is absent.
- The command needs no embedder declaration, like `correct-papers`: it embeds nothing.

## Implementation sequence

- [ ] **1. A list of papers can be registered.** Commit `feat(papers): register a list of papers, or none of it`.
  - Files: `src/knowledge_base/papers.py`, `tests/test_papers.py`.
  - The insertion of `register_paper` moves to `_insert_paper`, which commits nothing and is given the file's hash; both functions use it.
  - `register_papers(conn, records: list[dict]) -> int` raises `ValidationError` for every refusal above. `_check_fields` serves both lists; its messages say "paper 12: year must be …" today, so it takes the words that name the entry.
  - Tests first, `uv run pytest -q tests/test_papers.py`; red: the function does not exist.
    - Two ingested files: both papers hold what the list says, their first passage as abstract and the hash of their file; the list's own notes are ignored; a secret in a venue is stored redacted; no table changes but the papers, their files and the title index.
    - `corpus:/a.pdf` and the absolute path of the same file, in a store with a declared corpus folder, are one file.
    - One good entry and one bad: the store is as it was, no transaction is left open, and the message names the file and no title. The bad ones: a file never ingested (the message holds `ingest`), one whose only passages are history, one that a paper has, one listed twice, one deleted since its ingest, one with other bytes, a DOI of another paper, a DOI twice in the list, a missing `file`, `sha256` or `title`, a blank title, a year as text, an entry that is no object.
    - Two files never ingested are both named; so are two entries whose DOIs belong to other papers.
    - A file that another connection registers after the files were read is refused: the test makes that call while the hash is computed.
- [ ] **2. The command.** Commit `feat(cli): register-papers`.
  - Files: `src/knowledge_base/indexer.py`, `tests/test_indexer.py`, and the pages below.
  - `cmd_register_papers` reads the list as `cmd_correct_papers` does, through one function that both use, registers it, then makes the links with `link_papers`. It prints `{"registered": 2, "links": {…}}`, `links` being what `link-papers` prints.
  - Tests first, `uv run pytest -q tests/test_indexer.py`; red: argparse knows no such command.
    - Two papers, one of which names the other's title: the command prints 2, and the citation is stored. `link_papers` is called once, when both papers are there.
    - The same list again: exit 1, the store's bytes are unchanged.
    - The links fail: exit 1, the papers are registered, and the message names `link-papers`.
    - The command joins the lists of commands that take the store lock and that refuse an older store.

## Documentation

- `docs/usage/ingesting-documents.md`: a section "Registering Papers from a List" before "Correcting a Paper's Record", with a sample, the order (`ingest`, then `register-papers`), and what is refused.
- `docs/reference/mcp-tools.md`: `register_paper_tool` names the command, for many papers.
- `docs/usage/relationships-conclusions.md`: the list of when the links are made names the command.
- `README.md`: the list of commands that take the store lock.

## Testing

Unit tests as named, through a real store file; the command's tests through `main`. No embedder, model or network. The golden gate must not move.

## Verification

1. The whole Verify list of `AGENTS.md` at the final head, on a clean tree. Its image step does not apply: no image input changes.
2. On a copy of a real store, ingest three papers of the corpus that it lacks and register them from their checked records: `related_papers` finds each of them by its name.

## Resolution

One independent review: Codex (`gpt-6.1-terra`, medium), a fresh thread, 2026-12-29.

1. **High, two names of one file can pass as two.** Refuted for a stored file: `ingest` resolves a link and stores its target's name (`documents.document_name`), so the link's own `corpus:/` name has no passage and is refused. The rule is written down under Constraints.
2. **High, the table's uniqueness reports one DOI at a time.** Accepted: the DOIs are looked up before anything is inserted, as they will be stored, and every conflict is named. A test has two.
3. **Medium, the store can change between the checks and the insertion.** Accepted: every question to the store is asked in the transaction that inserts. A test registers one of the files in between.
4. **Medium, the test does not show that the links are made once, nor what a failure leaves.** Accepted: the test counts the calls, and the message says that the links are not complete.
5. **Low, the title index changes too.** Accepted: the test's wording follows.
