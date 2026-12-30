# knowledge-base

Hybrid semantic search MCP server for research papers, code, and notes.
Single SQLite database with FTS5 (BM25) + sqlite-vec (cosine) merged via Reciprocal Rank Fusion.

## Stack

- Python 3.12+, hatchling build, uv (never pip)
- FastMCP server (`src/knowledge_base/server.py` entry point)
- SQLite with FTS5, sqlite-vec, WAL mode — DB at `~/.local/share/knowledge-base/knowledge.db`
- Embeddings from the endpoint declared by `KNOWLEDGE_BASE_EMBED_*` (required to start; e.g. Ollama bge-m3); LLM
  extraction, vision and the browser fallback are off unless `KNOWLEDGE_BASE_{LLM,VISION,BROWSER}=on`
- pymupdf4llm for PDF ingestion, trafilatura for web content

## Commands

```bash
uv sync                          # install deps
uv run knowledge-base            # start MCP server (needs the KNOWLEDGE_BASE_EMBED_* declaration)
uv run pytest tests/ -q          # run all tests
uv run pytest tests/test_X.py -v # run one test file
ruff check src/ tests/           # lint (strict select: E,F,W,B,SIM,UP,C4,PTH,RUF,S)
ruff format src/ tests/          # format (120 cols)
uv sync --all-groups             # install optional deps (browser, reranker, …) for type-check
uv run basedpyright src/ tests/  # type-check (basedpyright; needs --all-groups synced)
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

## Architecture

`server.py` builds two hubs from the same route functions: the stdio hub mounts the 6 route sub-modules via `FastMCP.mount()` (every tool), and the network hub `--http` serves is built from `NETWORK_TOOLS` (`search_index`, `read_on`, `judge_query`, `related_papers`, `ingest_text`, `ingest_url`). Each route registers its own tools; domain logic lives in dedicated modules. All share a single SQLite file via thread-local connections (`_conn.py`) with double-checked locking for schema init.

Read these when the task touches the corresponding area:

**Route modules** (MCP tool definitions):

| Route      | Tools                                                                    | Module                                    |
| ---------- | ------------------------------------------------------------------------ | ----------------------------------------- |
| Ingestion  | ingest, reingest, ingest_text, ingest_url, configure_chunking, configure_browser_tool | `src/knowledge_base/routes/ingestion.py`  |
| Search     | search_index, co_occurrence, status                                      | `src/knowledge_base/routes/search.py`     |
| Embeddings | embed_config, space lifecycle, compare                                   | `src/knowledge_base/routes/embeddings.py` |
| Papers     | paper CRUD, relationships, conclusions, bibtex                           | `src/knowledge_base/routes/papers.py`     |
| Extraction | LLM extraction, vision, entity recording                                 | `src/knowledge_base/routes/extraction.py` |
| Operations | jobs, prediction errors                                                  | `src/knowledge_base/routes/operations.py` |

**Domain modules** (business logic):

| Area                                                            | Module                                    | Deep-dive doc                             |
| --------------------------------------------------------------- | ----------------------------------------- | ----------------------------------------- |
| Thread-local DB connections                                     | `src/knowledge_base/_conn.py`             | `docs/design/architecture-overview.md`    |
| Chunking (text, markdown, Python AST)                           | `src/knowledge_base/chunking.py`          | `docs/usage/ingesting-documents.md`       |
| Ingestion (PDF, code, markdown)                                 | `src/knowledge_base/ingest.py`            | `docs/usage/ingesting-documents.md`       |
| Page file (another reader's text), its HTML tables             | `src/knowledge_base/page_text.py`         | `docs/usage/ingesting-documents.md`       |
| Document names (place in the corpus folder, or path)            | `src/knowledge_base/documents.py`         | `docs/usage/ingesting-documents.md`       |
| Redaction (secrets before storage and embedding)                | `src/knowledge_base/redact.py`            | `docs/usage/ingesting-documents.md`       |
| Web ingestion (URL, SSRF, browser)                              | `src/knowledge_base/web.py`               | `docs/usage/ingesting-documents.md`       |
| SSRF floor and pinned client (`egress_client`)                  | `src/knowledge_base/utils.py`             | `docs/usage/ingesting-documents.md`       |
| Hybrid search (FTS5 + vec + RRF)                                | `src/knowledge_base/search.py`            | `docs/usage/searching.md`                 |
| Keyword intent extraction                                       | `src/knowledge_base/keywords.py`          | `docs/usage/searching.md`                 |
| Names whose signs count (`C++` is not `C`)                      | `src/knowledge_base/search_names.py`      | `docs/usage/searching.md`                 |
| LLM config, calling & connectivity                              | `src/knowledge_base/llm.py`               | `docs/usage/structured-extraction.md`     |
| LLM extraction (map-reduce)                                     | `src/knowledge_base/extraction.py`        | `docs/usage/structured-extraction.md`     |
| Vision/figure extraction                                        | `src/knowledge_base/vision.py`            | `docs/usage/figure-extraction.md`         |
| Paper metadata & relationships                                  | `src/knowledge_base/papers.py`            | `docs/usage/relationships-conclusions.md` |
| BibTeX export & sync                                            | `src/knowledge_base/bibtex.py`            | `docs/usage/bibtex-export.md`             |
| Background jobs                                                 | `src/knowledge_base/jobs.py`              | `docs/design/architecture-overview.md`    |
| Store lock (one writer process per database)                    | `src/knowledge_base/store_lock.py`        | `README.md`                               |
| Embedding providers (openai_compat/ollama/onnx; ProviderConfig) | `src/knowledge_base/embeddings.py`        | `docs/usage/ingesting-documents.md`       |
| Embedding model swap                                            | `src/knowledge_base/embed_swap.py`        | `docs/design/architecture-overview.md`    |
| Prediction-error detection                                      | `src/knowledge_base/prediction_errors.py` | `docs/usage/prediction-errors.md`         |
| Query log and verdicts                                          | `src/knowledge_base/query_log.py`         | `docs/usage/searching.md`                 |
| Citations between stored papers                                 | `src/knowledge_base/links.py`             | `docs/usage/relationships-conclusions.md` |
| Each paper's closest papers                                     | `src/knowledge_base/links.py`             | `docs/usage/auto-relationships.md`        |
| Cross-encoder reranking                                         | `src/knowledge_base/reranker.py`          | `docs/usage/searching.md`                 |
| DB schema & migrations                                          | `src/knowledge_base/db.py`                | `docs/reference/schema.md`                |

## Testing Conventions

- Every module has a corresponding `tests/test_<module>.py`
- Tests use temporary SQLite databases via `tmp_path` fixtures — never touch the real DB
- Fake embeddings with the `stub_document_embedder` fixture (the provider every embedding path resolves); mock LLM calls with `unittest.mock.patch`
- `@pytest.mark.slow` for tests requiring real LLM/network access
- Test/source ratio is 1.35x — maintain or improve it

## Key Patterns

- **Content-hash deduplication**: SHA-256 on chunk content prevents duplicate ingestion
- **Thread-local connections**: each thread gets its own `sqlite3.Connection`, never shared
- **Batched SQL**: IN-clause queries batched to stay under SQLite's 999 variable limit (`db.py:_batched_execute`)
- **Redaction**: text stored as chunk content passes `redact.scrub()` before it is hashed or embedded, and so does free text stored in any other table; a new insert site needs a leak case in `tests/test_redact_paths.py`. `tests/fixtures/redaction-cases.jsonl` is shared byte for byte with memory-engine: change it only through a linked pair of PRs
- **Map-reduce extraction**: short docs (<8000 chars) get single LLM call; longer docs split into per-chunk extraction then entity resolution

## Roadmap

`ROADMAP.md` gives the order of the work, a mirror of the master epic #471.
**The open issues are the live tracker** — see Project Management below.

## Project Management

Issues and PRs are tracked with a `prefix:value` label taxonomy. The four GitHub
project boards are not used at present. Design:
`docs/design/project-management.md`. The label/project/migration scripts live in `utils/scripts/` (`sync-labels.sh`, `setup-projects.sh`,
`gen-mapping.sh`, `migrate-issues.sh` — all idempotent, all `--dry-run`-aware;
see `utils/scripts/README.md`).

**Title convention:** `type(area): description` (Conventional-Commits style),
e.g. `feat(search): query-type classifier`.

**Required labels — every issue carries exactly one `type:` and one `area:`:**

- **`type:`** — bug · feature · enhancement · perf · refactor · test · docs ·
  chore · research · eval · security · epic · plan
- **`area:`** — ingest · search · embeddings · extraction · vision · papers ·
  db · mcp · infra · integration · docs (the subsystem the code lands in)

**Additive (optional):**

- **`priority:`** critical · high · medium · low — scheduling urgency.
  (KB-P0→critical, P1→high, P2→medium, P3/P4→low.)
- **`severity:`** critical · high · medium · low · info — `/super-qa` findings
  only; intrinsic technical impact (distinct from priority).
- **`status:`** blocked · needs-design — only when non-default.
- **`super-qa`** — provenance marker for audit findings.

> Deferral is **not** a priority and has no label: say it in a comment on the issue.

**Epics:** reserve `type:epic` + native sub-issues for large decomposable
features (e.g. #107 code indexing, #124 build/serve). The order
of the work is in `ROADMAP.md`, not in epics. Link a child to its epic via GraphQL:

```bash
PARENT=$(gh api graphql -f query='{ repository(owner:"dutiona",name:"knowledge-base"){ issue(number:EPIC){ id }}}' --jq '.data.repository.issue.id')
CHILD=$(gh api graphql -f query='{ repository(owner:"dutiona",name:"knowledge-base"){ issue(number:NEW){ id }}}' --jq '.data.repository.issue.id')
gh api graphql -f query="mutation { addSubIssue(input:{issueId:\"$PARENT\", subIssueId:\"$CHILD\"}){ subIssue { number }}}"
```
