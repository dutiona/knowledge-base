# Architecture Overview

This page describes what is built. Why knowledge has a store of its own, apart from an agent's memory, is argued in
[The Missing Knowledge Layer in Cognitive Architectures for AI Agents](https://dutiona.github.io/papers/missing-knowledge-layer/):
knowledge, memory and wisdom each persist in their own way, while intelligence, the model at work, keeps nothing. This
project is the knowledge layer.

## High-Level Architecture

```{mermaid}
graph LR
    Client["MCP Client<br/>(Claude, IDE)"] -->|stdio or HTTP + Bearer| Server["FastMCP Server<br/>server.py"]
    Server --> Ingest["ingest.py"]
    Server --> Search["search.py"]
    Server --> Extract["extraction.py"]
    Server --> Vision["vision.py"]
    Server --> Papers["papers.py"]
    Server --> Conclusions["conclusions.py"]
    Server --> EmbedSwap["embed_swap.py"]
    Server --> Jobs["jobs.py"]
    Jobs --> Links["links.py"]

    Ingest --> DB["SQLite<br/>FTS5 + sqlite-vec"]
    Search --> DB
    Extract --> DB
    Vision --> DB
    Papers --> DB
    Conclusions --> DB
    EmbedSwap --> DB
    Jobs --> DB
    Links --> DB

    Ingest --> Ollama["Ollama<br/>Embedding API"]
    Search --> Ollama
    EmbedSwap --> Ollama
    Vision --> Ollama

    Extract --> LLM["LLM<br/>Ollama / OpenAI-compat"]
    Vision --> LLM
```

## Module Responsibilities

**`server.py`** -- FastMCP entry point. Builds two hubs from the same tool functions: the stdio hub mounts the six `routes/` modules, which register the MCP tools, validate their arguments and serialize their responses; the network hub is built from `NETWORK_TOOLS` alone (`search_index`, `read_on`, `judge_query`, `related_papers`, `ingest_text`, `ingest_url`), masks unexpected exceptions, and is what `--http` serves, behind a 4 MiB request-body cap, and only while vision and the browser fallback are off. `main()` takes the store lock (`store_lock.py`), runs the startup gate (the embedding declaration the database must agree with) and then serves stdio, or with `--http` the stateless streamable-HTTP app behind `auth.py`'s gate under uvicorn. Thread-local database connections and the double-checked schema initialization live in `_conn.py`.

**`redact.py`** -- The redaction engine: memory-engine's rule set ported detector for detector (no email rule, private keys first, then the ADR-0020 machine-token shape, links exempt but for their userinfo, machine tokens and private keys); the first, a private key taken as one block, is in `redact_pem.py`, and the last, the value given to a password or token name, is in `redact_assignment.py`. `scrub()` redacts to a fixpoint; every text KB stores as a chunk, embeds or keeps in chunk metadata (its object keys included) passes it first, and so does free text in every other table. `scrub_quoted()` is the same for text that quotes other text, such as a log line. `tests/fixtures/redaction-cases.jsonl`, shared byte for byte with memory-engine, is its contract.

**`redact_store.py`** -- `knowledge-base-ingest redact`: the report of stored rows that hold a secret, and `--rewrite`, which redacts them with the database held exclusively, merges rows that become identical, re-embeds and purges the old bytes from the file.

**`store_lock.py`** -- The store lock (memory-engine ADR-0020 §8): an exclusive `flock` on `<database>.store-lock` that every writing process holds (`knowledge-base` for its life, a writing `knowledge-base-ingest` command for its run), so a database has one writer process. The kernel releases it when its holder dies; read-only commands never take it.

**`auth.py`** -- Machine tokens (memory-engine ADR-0020 §4). Parses the token-hash file, fail-closed; the ASGI gate answers 401 to any request without exactly one valid `Bearer` token and hands the machine on; `calling_machine()` gives a tool its caller's machine; a hub middleware logs the machine of every tool call and refuses an HTTP call without one; the log formatter of the server (stdio and HTTP) and of `knowledge-base-ingest` redacts token shapes and every secret `redact.py` knows, and keeps one record per line.

**`db.py`** -- Database schema creation, migrations, and shared SQL helpers. Defines the complete schema (chunks, papers, relationships, conclusions, methods, datasets, metrics, entities, jobs, config tables) along with FTS5 virtual tables and sqlite-vec vector tables. Provides `get_connection()` which loads the sqlite-vec extension and enables WAL mode. Includes `_batched_execute` and `_batched_select` helpers that batch IN-clause queries to stay under SQLite's 999 variable limit.

**`ingest.py`** -- Ingestion pipeline for PDF, markdown, code, and web content. PDFs go through pymupdf4llm (in `pdf_parser.py`) for header-aware markdown extraction with page tracking; Python files use AST-aware chunking (functions/classes as units); all other text uses fixed-size chunking (1000 chars, 200 overlap). Web ingestion uses trafilatura with browser fallback for JS-heavy pages. Computes SHA-256 content hashes for deduplication and calls the embedding API for each new chunk. One function, `_store_document`, stores every new document (a file of any type, text by content, a page's text): it embeds every new chunk before the first write and commits once, and any failure rolls the whole document back. A document whose text changed gets a new revision: the rows of the earlier one stay, and the last write of the transaction moves the document's head (`documents`) to the new one. Each web figure writer replaces its own figures the same way, in one transaction.

**`pdf_parser.py`** -- The bounded PDF parser (#687). `parse_pdf()` runs pymupdf4llm, or its flat-text fallback, in child processes of 20 pages each, one at a time, and kills a child at a memory ceiling or a time limit. A slice over the ceiling is parsed again in two halves, down to one page (#696).

**`search.py`** -- Hybrid search combining FTS5 BM25 keyword search with sqlite-vec cosine similarity, merged via Reciprocal Rank Fusion (k=60). Supports three modes: `hybrid` (default), `fts` (keyword only), and `vec` (semantic only). Over-fetches 3x the requested results before RRF merging, then fetches chunk details for the top-k. Both legs keep only passages of a document's current revision, unless history is asked for.

**`query_log.py`** -- The query log. The `search_index` route stores one row per search, outages included: the redacted query, its arguments, the queried space, each leg's candidates and the served chunks. `judge_query` adds the user's one-word verdict. It feeds the retrieval golden set; internal `search()` callers are not logged.

**`extraction.py`** -- LLM-powered structured extraction of methods, datasets, and metrics from paper chunks. Short documents (<8000 chars) use a single LLM call. Longer documents use map-reduce: per-chunk extraction followed by LLM-based entity resolution (for methods and datasets only; metrics bypass resolution) and atomic storage. Also provides `configure_llm` for switching between Ollama and OpenAI-compatible providers, with an advisory connectivity probe after saving config.

**`vision.py`** -- Figure extraction from PDF pages using vision models. Renders candidate pages as PNG (2x resolution via PyMuPDF), sends to a vision API (OpenAI-compatible chat completions format), validates and stores figure descriptions as searchable `figure` chunks. Optional OmniParser enrichment adds OCR text and icon detection. Uses ThreadPoolExecutor for parallel vision API calls while keeping all SQLite access on the main thread.

**`papers.py`** -- Paper CRUD, relationship management, BibTeX export, and citation suggestion. Manages the `papers`, `relationships`, and `paper_paths` tables. Generates BibTeX keys from first-author surname + year with collision avoidance. Citation suggestion uses three strategies: DOI matching (highest precision), title word-ratio overlap, and author+year heuristic matching.

**`links.py`** -- Citations between stored papers, found in their stored text (#557): a paper's title, or failing that its DOI, in a passage of another; and each paper's closest papers by the mean of its passages' vectors (#181). `related_papers` reads them back (#790). One pass covers every paper; it reads without a lock, and each of the two rules writes in one short transaction of its own. The links job and `knowledge-base-ingest link-papers` run it.

**`conclusions.py`** -- Evidence-chained conclusions with supersession. Each conclusion links to source chunk IDs as evidence. Supersession creates a new conclusion and atomically marks the old one, forming traceable chains. Chain traversal walks both backward (predecessors) and forward (successors).

**`embed_swap.py`** -- Embedding space lifecycle management. Manages multiple embedding spaces (each with its own sqlite-vec virtual table) via a registry (`embed_spaces`). Supports create, backfill, promote, deprecate, and cleanup operations for zero-downtime model migration, A/B comparison, and rollback. `space_embedder()` is the one path that embeds stored texts (chunks at ingest, backfill and rewrite), returning the vectors and the inputs the provider cut to fit. The `re_embed()` convenience wrapper orchestrates the full lifecycle (create -> backfill -> promote). Promotion atomically swaps the active space and syncs the config table.

**`embeddings.py`** -- Pluggable embedding provider abstraction (ADR-0018). Defines an `EmbeddingProvider` Protocol implemented by `OpenAICompatProvider` (any OpenAI-compatible `/v1/embeddings`), `OllamaProvider` (`/api/embed`) and `ONNXProvider` (local inference via onnxruntime, `ONNX_EMBED_MODEL_PATH`). `get_provider(cfg=ProviderConfig(...))` builds and caches a provider per resolved identity, and no HTTP family is built without an explicit base URL. `embed_query()` (the space's query instruction, then the query text; ADR-0015 §6) dispatches a query through its provider; stored texts go through `embed_swap.space_embedder`. `llama.cpp` is a provider name on the `openai_compat` wire. All providers L2-normalize output vectors.

**`settings.py`** -- The operator's declaration, read from the environment at call time (#569): `KNOWLEDGE_BASE_EMBED_{PROVIDER,MODEL,DIM,URL,URLS,API_KEY}` (`_URLS`: an ordered list with failover, #669), the rest of the ADR-0015 identity (`_MATRYOSHKA_BASE_DIM` and the served artifact `_ARTIFACT_SHA256`, `_POOLING`, `_NORMALIZATION`, `_MAX_INPUT_TOKENS`, #573) and the `KNOWLEDGE_BASE_{VISION,BROWSER,LLM}` egress switches. It owns the one identity comparison (`identity_mismatch` / `require_identity`, raising `EmbeddingModelMismatchError`) and `serving_identity`, what the declared endpoint can produce for a space. `db.open_declared_db()` seeds a blank database from it and binds an existing one to it (the active space's whole identity); `server.main()` and the CLI's embedding commands start through it, and `embed_swap.declared_provider_config()` builds every embedding provider from the process's own declaration after checking the space being embedded into or queried.

**`jobs.py`** -- Background job queue for long-running tasks. A singleton daemon thread (`_JobWorker`) processes jobs sequentially from the `jobs` table. Supports `extract_structure`, `extract_figures`, and `auto_relate` job types. The worker owns what a job leaves uncommitted: it commits with `completed`, it is rolled back before `failed` is recorded, and a progress report never commits it (#643). Includes crash recovery (resets stale `running` jobs to `pending` on startup) and deduplication (reuses existing pending/running jobs for the same paper+type+params, `auto_relate` apart). `auto_relate` is the first auto-triggered job -- scheduled when a paper is registered with a `source_uri` or its file is ingested. It makes the links between all papers; one pass answers all the jobs that wait as it begins, and each request is a new job, since the pass under way may have read before it. Each pass replaces the `similar` links, and a change of embedding space removes them.

**`browser/render_page.py`** -- Playwright-based page renderer for JS-heavy web content. Launched as a subprocess from `ingest.py` with the configured venv's Python. Supports both local Chromium and CDP (Chrome DevTools Protocol) modes. Outputs rendered HTML and a viewport screenshot (1280x8000 max). Uses ephemeral browser contexts for isolation.

## Data Flow

### Ingestion

```{mermaid}
flowchart TD
    Input["File / URL / Directory"] --> Detect{"Detect type"}
    Detect -->|PDF| PyMuPDF4LLM["pymupdf4llm<br/>header-aware markdown"]
    Detect -->|Python| AST["ast.parse<br/>function/class chunks"]
    Detect -->|Other text| Fixed["Fixed-size chunking<br/>1000 chars / 200 overlap"]
    Detect -->|URL| Trafilatura["trafilatura extract"]
    Detect -->|Directory| Walk["rglob *.pdf,*.md,*.txt,*.typ,*.rst"]

    Trafilatura -->|< 200 chars| Browser["Browser fallback<br/>(if configured)"]
    Trafilatura -->|>= 200 chars| Fixed
    Browser --> Fixed

    PyMuPDF4LLM --> Chunks["Chunk list"]
    AST --> Chunks
    Fixed --> Chunks
    Walk -->|per file| Detect

    Chunks --> Hash["SHA-256 content hash"]
    Hash --> Dedup{"Exists?"}
    Dedup -->|Yes| Skip["Skip"]
    Dedup -->|No| Embed["Ollama embed"]
    Embed --> Store["INSERT chunks + chunks_vec"]
```

### Search

```{mermaid}
flowchart TD
    Query["Query string"] --> Mode{"Mode?"}

    Mode -->|hybrid / fts| FTS["FTS5 BM25<br/>chunks_fts MATCH<br/>source_type, chunk_strategy"]
    Mode -->|hybrid / vec| Vec["Embed query<br/>→ chunks_vec MATCH<br/>source_type, chunk_strategy"]

    FTS --> RRF["RRF merge<br/>k=60"]
    Vec --> RRF

    RRF --> TopK["Take top-k"]
    TopK --> Fetch["Fetch chunk details<br/>from chunks table"]
    Fetch --> Results["SearchResult list<br/>(chunk_id, content, score,<br/>source_type, source_uri,<br/>chunk_index, match_type, also_in)"]
```

### Structured Extraction

```{mermaid}
flowchart TD
    Paper["paper_id"] --> Chunks["Fetch paper chunks<br/>via paper_paths"]
    Chunks --> Size{"Total chars<br/>> 8000?"}

    Size -->|No| Single["Single LLM call<br/>extract methods/datasets/metrics"]
    Size -->|Yes| Map["Map phase<br/>per-chunk LLM extraction"]

    Map --> Resolve["Entity resolution<br/>(methods + datasets only)<br/>LLM groups aliases → canonical names"]
    Resolve --> Store["Store resolved entities,<br/>methods, datasets, metrics"]

    Single --> Store
    Store --> DB["SQLite tables:<br/>methods, datasets, metrics,<br/>entities, entity_mentions"]
```

## Thread Safety Model

The server uses three mechanisms for thread safety:

**Thread-local connections.** Each thread gets its own `sqlite3.Connection` via `threading.local()`. SQLite connections are not thread-safe, so sharing is avoided entirely. Every tool is registered through `routes.tool(mcp)`, a call boundary that runs on the tool's own thread: a call that fails rolls back its connection's open transaction, and one that returns with a transaction open is logged and rolled back, so no call leaves a partial write for the thread's next commit or holds the write lock against other threads.

**Double-checked locking for schema init.** A module-level `threading.Lock` with a `_schema_ready` boolean flag ensures `init_schema()` runs exactly once, even when multiple threads call `_get_conn()` concurrently. The outer check avoids lock acquisition on the hot path.

**WAL mode for read concurrency.** `PRAGMA journal_mode=WAL` is set on every connection, allowing concurrent readers while a single writer holds the lock. This is critical for the background job worker thread, which writes extraction results while the main thread may be serving search queries.

## Design Choices

**Single SQLite file.** The entire index lives in one file (`~/.local/share/knowledge-base/knowledge.db`). Zero configuration, trivially portable, no external database process.

**Content-hash deduplication.** Each chunk is hashed (truncated SHA-256) before insertion. On normal `ingest`, unchanged chunks are skipped. A chunk is stored once and held by every document that contains it (`chunk_occurrences`); it is deleted with its last document. On `reingest`, only the passages that changed are replaced.

**A head for each document.** A document's rows carry a revision number, and `documents` names the current one. Two rows could both be marked current; one pointer cannot, and it moves in the transaction that stores the text, so a reader sees the old revision whole or the new one whole. The view `passages` is what documents say now, which nearly every reader wants; `all_passages` is for those that must see history: `redact`, `reingest` and a search that asks for it.

**RRF over learned fusion.** Reciprocal Rank Fusion (k=60) merges FTS5 and vector results without any training data. The fixed k=60 parameter follows the original Cormack et al. recommendation and works well across domains without tuning.

**Map-reduce for unbounded documents.** Papers can have hundreds of chunks. Rather than concatenating (context window limits) or sampling (information loss), map-reduce extracts facts per-chunk and then resolves entities across chunks in separate LLM calls of bounded size. This scales linearly with document length.
