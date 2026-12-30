# knowledge-base — Gemini Instructions

> For Google Gemini CLI.

## What This Is

Hybrid semantic search MCP server. Python 3.12+, FastMCP, single SQLite database with FTS5 (BM25) + sqlite-vec (cosine similarity) fused via Reciprocal Rank Fusion. Serves 50 tools over stdio, 6 over HTTP (search, reading on from a result, its verdict, a paper's links and ingest; see `docs/reference/mcp-tools.md`) to AI assistants for managing research papers, code, and notes.

## Commands

```bash
uv sync                          # install deps (never pip)
uv run knowledge-base            # start MCP server (needs the KNOWLEDGE_BASE_EMBED_* declaration)
uv run pytest tests/ -q          # run tests
ruff check src/ tests/           # lint
ruff format src/ tests/          # format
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

## Project Structure

Source lives in `src/knowledge_base/`. Each module owns its domain:

- `server.py` — FastMCP entry point, tool registration
- `db.py` — SQLite schema, migrations, batched SQL helpers
- `documents.py` — document names: a file's place in the corpus folder, or its path, and moving them
- `ingest.py` — ingestion pipeline (PDF via pymupdf4llm, Python via AST, web via trafilatura, fixed-size chunking for the rest)
- `page_text.py` — the page file: another reader's text for a PDF's damaged, formula and table pages, and the test it must pass
- `html_tables.py` — the HTML tables of a supplied page as Markdown tables
- `redact.py` — secret redaction (memory-engine's rules); `redact_store.py` — the `redact` maintenance command
- `search.py` — hybrid search: FTS5 BM25 + sqlite-vec cosine, merged via RRF (k=60)
- `search_names.py` — the names whose signs count in the keyword search (`C++` is not `C`)
- `extraction.py` — LLM extraction using map-reduce for long documents
- `vision.py` — figure extraction from PDF pages using vision models
- `papers.py` — paper metadata, typed relationships (8 types), BibTeX export
- `links.py` — links between stored papers: citations in their text, closest papers by their vectors
- `conclusions.py` — evidence-chained claims with supersession tracking
- `embed_swap.py` — atomic embedding model replacement (staging table pattern)
- `jobs.py` — background job queue, singleton daemon thread
- `store_lock.py` — the store lock: one writer process per database
- `embeddings.py` — Embedding providers (openai_compat, ollama, onnx), built only from the declared endpoint
- `settings.py` — the `KNOWLEDGE_BASE_*` declaration and egress switches

Tests in `tests/`, one file per module. Test/source ratio: 1.35x.

## Conventions

- **Package manager**: `uv` only, never `pip`
- **Testing**: pytest with `tmp_path` fixtures for DB isolation. Mock Ollama/LLM calls — tests must not hit external services. `@pytest.mark.slow` for integration tests.
- **Commits**: Conventional Commits (`feat:`, `fix:`, `refactor:`, etc.), imperative mood, atomic changes
- **Thread safety**: thread-local `sqlite3.Connection` objects. Never share connections across threads.
- **Deduplication**: SHA-256 content hash on chunk content. Maintain this for any new content types.
- **SQL safety**: use `_batched_execute`/`_batched_select` from `db.py` for IN-clause queries (SQLite 999 variable limit)
- **Redaction**: text stored as chunk content passes `redact.scrub()` before it is hashed or embedded, and so does free text stored in any other table; `tests/fixtures/redaction-cases.jsonl` is shared byte for byte with memory-engine

## Issue & PR Labels

Title format `type(area): description`. Every issue carries **exactly one
`type:`** (bug · feature · enhancement · perf · refactor · test · docs · chore ·
research · eval · security · epic · plan) and **one `area:`** (ingest · search ·
embeddings · extraction · vision · papers · db · mcp · infra · integration ·
docs). Additive: `priority:{critical,high,medium,low}`, `severity:*` (super-qa
only), `status:{blocked,needs-design}`, `super-qa`. Deferral has no label:
say it in a comment on the issue. The GitHub project boards are not used at present.
Full scheme: `docs/design/project-management.md`; scripts in `utils/scripts/`.

## Deep-Dive Docs

Read only when working on the relevant area:

| Topic                        | File                                      |
| ---------------------------- | ----------------------------------------- |
| Architecture & data flows    | `docs/design/architecture-overview.md`    |
| Database schema (ER diagram) | `docs/reference/schema.md`                |
| MCP tool reference           | `docs/reference/mcp-tools.md`             |
| Ingestion strategies         | `docs/usage/ingesting-documents.md`       |
| Search modes & tuning        | `docs/usage/searching.md`                 |
| Structured extraction        | `docs/usage/structured-extraction.md`     |
| Figure extraction            | `docs/usage/figure-extraction.md`         |
| Paper relationships          | `docs/usage/relationships-conclusions.md` |
| Project management           | `docs/design/project-management.md`       |
| Roadmap & priorities         | `ROADMAP.md`                              |
