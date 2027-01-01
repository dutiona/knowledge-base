# knowledge-base — Agent Instructions

> For OpenAI Codex, Devin, and other autonomous coding agents.

## What This Is

Hybrid semantic search MCP server (Python 3.12+, FastMCP). Single SQLite database combining FTS5 keyword search + sqlite-vec cosine similarity via Reciprocal Rank Fusion. Serves 50 tools over stdio, 6 over HTTP (search, reading on from a result, its verdict, a paper's links and ingest; see `docs/reference/mcp-tools.md`) to AI assistants for ingesting, searching, and analyzing research papers, code, and notes.

## Setup

```bash
uv sync                          # install all deps (never use pip)
```

## Verify

```bash
sudo apt-get update && sudo apt-get install -y tesseract-ocr  # once per host: without it the OCR tests skip instead of running
uv lock --check                        # uv.lock matches pyproject.toml; first, because uv sync rewrites a drifted lock
uv sync
uv run ruff check src/ tests/          # zero warnings
uv run ruff format --check src/ tests/ # no reformats
uv run pytest tests/ -q -m "not slow"
GOLDEN_SNAPSHOT=required uv run pytest tests/memarchbench -q -m slow  # the golden gate (#250): no judged rank moves
uv sync --all-groups                   # the type-check resolves the optional groups' imports
uv run basedpyright src/ tests/
uv run --group docs sphinx-build -W -E -q -b html docs docs/_build  # zero warnings: an orphan page or a broken link fails it
sh utils/scripts/check-shared-adrs.sh  # ADR-0015 and ADR-0017 match memory-engine's copies (#730); for a pair of changes, pass the other branch's commit
# Heavy (up to 32 GiB, 16 CPUs), only when an image input changed: builds HEAD's archive, so commit first
git diff --quiet origin/master...HEAD -- Containerfile .containerignore pyproject.toml uv.lock .python-version || (
    git archive --format=tar HEAD | podman build --pull=newer --layers=false --memory=32g \
        --cpu-period=100000 --cpu-quota=1600000 -t knowledge-base:verify - || exit
    podman run --rm --network=none knowledge-base:verify python -c \
        "import knowledge_base.server; from knowledge_base.db import get_connection; get_connection()"; rc=$?
    podman rmi knowledge-base:verify && exit $rc
)
```

This list is the merge gate: run every command, in this order, at the PR's final head with a
clean tree (an earlier `uv sync` may already have rewritten a drifted `uv.lock`), and quote the
results in the PR. GitHub also runs `.github/workflows/ci.yml` on every push and pull request: lint, format, the
fast tests and the types. A red run counts: find its cause and settle it before the merge. A green one does not
replace this list, which checks more.

The golden gate replays the judged questions on a pinned snapshot of the corpus store, offline: no model, no network,
a few seconds. A rank that moves is recorded again and explained in the PR, question by question
(`docs/reference/retrieval-baseline.md` says how). A machine without the snapshot fails this step, and the PR says so
instead of passing it (`tests/memarchbench/fixtures/README.md` says where the snapshot is placed).

The image step (#617) builds `HEAD`'s `git archive`, as the deployment builds a tag. A lock that pulls in a package
without a Linux wheel, or a Containerfile edit, passes every other step and fails only there. It is heavy: a CPU quota
bounds it to 16 CPUs (rootless podman is delegated only the cpu, memory and pids controllers, so `--cpuset-cpus` fails)
and `--memory` to 32 GiB. It keeps no intermediate layers, and it removes its image whether or not the smoke passes. Its
paths are the build inputs no other step exercises: add one when the Containerfile copies a new file.
Its check opens a database because an import does not load sqlite-vec's library, which one arm64 wheel had wrong (#773).

## Project Layout

```
src/knowledge_base/
  server.py        # entry point: stdio, or stateless HTTP behind the gate with --http
  auth.py          # machine tokens: the token-hash file, the Bearer gate, the per-call log
  store_lock.py    # the store lock: one writer process per database (#596)
  db.py            # SQLite schema, migrations, connection helpers
  documents.py     # document names: a file's place in the corpus folder, or its path; rebase-paths moves them
  ingest.py        # PDF/code/web/markdown ingestion pipeline
  pdf_parser.py    # PDF pages from bounded child processes
  page_text.py     # Another reader's text for a PDF's damaged, formula and table pages (the page file)
  html_tables.py   # The HTML tables of a supplied page as Markdown tables
  redact.py        # Secret redaction (memory-engine's rules); redact_assignment.py: its password rule; redact_store.py: the redact command
  search.py        # Hybrid search (FTS5 + sqlite-vec + RRF)
  common_words.py  # The words that half or more of the texts hold, left out of the keyword search
  search_names.py  # The names whose signs count in the keyword search (C++ is not C)
  query_log.py     # Every search_index call, and the user's verdict on it
  extraction.py    # LLM-powered structured extraction (map-reduce)
  vision.py        # Vision-based figure extraction from PDFs
  papers.py        # Paper CRUD, relationships, BibTeX export
  links.py         # Links between stored papers: citations in their text, closest papers by their vectors
  conclusions.py   # Evidence-chained conclusions with supersession
  embed_swap.py    # Atomic embedding model swap
  embeddings.py    # Embedding providers (openai_compat, ollama, onnx)
  settings.py      # The KNOWLEDGE_BASE_* declaration and egress switches
  jobs.py          # Background job queue (singleton daemon thread)
  browser/         # Playwright page renderer (subprocess)
tests/             # pytest suite, 1.35x source ratio
docs/              # Sphinx-compatible documentation
```

## Rules

1. **Never commit secrets** — no API keys, tokens, or .env files
2. **TDD** — write the failing test first, then implement
3. **Conventional Commits** — `feat:`, `fix:`, `refactor:`, `docs:`, `test:`, `chore:`
4. **Atomic commits** — one logical change per commit
5. **Thread safety** — all SQLite access via thread-local connections (`threading.local()`). Never share a connection across threads.
6. **Mock external services** — tests must not call Ollama or any LLM. Fake the embedder with the `stub_document_embedder` fixture (or `fake_embedding_provider()` in a helper): it is the provider every embedding path resolves in that test, records every text, answers through its `answer` and fails as an endpoint does while `down` is set; never patch a module's `embed` name. Input-limit tests use `bounded_embedder` (`tests/test_embed_limits.py`), a real provider over the `http_requests` fixture, which records every httpx request at the transport. Fake outbound HTTP with `http_requests`, names with `fake_dns` and public hosts with `public_net`; never patch `httpx` inside a module, since a floored call builds its own pinned client (`utils.egress_client`) and the patch would miss it.
7. **Content-hash dedup** — ingestion uses SHA-256 hashes. If adding new content types, maintain this pattern. A chunk is stored once and held by each document that contains it: a text already stored gains an occurrence through `ingest._hold`, and a document lets go of its chunks through `db.release_chunks`.
8. **Batched SQL** — use `_batched_execute`/`_batched_select` from `db.py` for any IN-clause query to stay under SQLite's 999 variable limit.
9. **Redaction** — text stored as chunk content passes `redact.scrub()` before it is hashed or embedded, and so does free text stored in any other table; a new insert site needs a leak case in `tests/test_redact_paths.py` (its tripwires fail until it has one). `tests/fixtures/redaction-cases.jsonl` is shared byte for byte with memory-engine: change it only through a linked pair of PRs, memory-engine first.

## Issue & PR Labels

Title format `type(area): description`. Every issue carries **exactly one
`type:` and one `area:`** label:

- **`type:`** bug · feature · enhancement · perf · refactor · test · docs · chore
  · research · eval · security · epic · plan
- **`area:`** ingest · search · embeddings · extraction · vision · papers · db ·
  mcp · infra · integration · docs

Additive: `priority:{critical,high,medium,low}`, `severity:{…}` (super-qa only),
`status:{blocked,needs-design}`, `super-qa`. Deferral has no label:
say it in a comment on the issue. The GitHub project boards are not used at present.
Full scheme: `docs/design/project-management.md`; scripts in `utils/scripts/` (`utils/scripts/README.md`).

## Architecture Docs

For deeper context, read these files (only when working on the relevant area):

- `docs/design/architecture-overview.md` — module responsibilities, data flow diagrams
- `docs/reference/schema.md` — ER diagram, all tables and columns
- `docs/reference/mcp-tools.md` — full tool reference
- `docs/design/project-management.md` — label taxonomy, Projects, migration
- `ROADMAP.md` — the order of the work, a mirror of #471
