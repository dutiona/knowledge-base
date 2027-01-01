# knowledge-base

Hybrid semantic search MCP server for research papers, code, and notes. Ingests documents into a local SQLite database with FTS5 full-text search and sqlite-vec vector similarity, then exposes them as MCP tools for AI assistants.

Part of a [four-layer cognitive architecture](https://dutiona.github.io/papers/missing-knowledge-layer/) research project. Companion to [memory-engine](https://github.com/dutiona/memory-engine) (Rust crate, Memory layer).

## What it solves

- **Persistent knowledge base** — ingest PDFs, markdown, code, and web pages into a single searchable index that persists across sessions
- **Hybrid search** — combines BM25 keyword search (FTS5) with cosine vector similarity (sqlite-vec), merged via Reciprocal Rank Fusion, with stage-2 reranking
- **Paper management** — register papers with metadata, track relationships (extends, contradicts, replicates), export/sync BibTeX
- **Structured extraction** — LLM-powered extraction of methods, datasets, metrics, and entities from paper text; cross-paper comparison on shared datasets
- **Map-reduce for long documents** — structured extraction handles documents of any size by splitting into chunks, extracting per-chunk, then merging with entity resolution
- **Multi-space embeddings** — maintain multiple embedding spaces simultaneously, compare retrieval quality, promote/deprecate spaces without data loss
- **Dual chunking** — 8K + 32K chunk strategies for fine-grained and broad-context retrieval
- **Links between papers** — who cites whom, and each paper's closest papers, made by the store itself
- **Keyword intent extraction** — pre-filter search queries for better precision
- **Ingestion session tracking** — co-occurrence signals for retrieval ranking
- **Configurable LLM backend** — use Ollama natively or any OpenAI-compatible endpoint (e.g. LM Studio, vLLM)
- **Embedding model flexibility** — swap embedding models and re-embed all chunks without data loss

## What it does not solve

- No cloud sync — the index is a local SQLite database
- No automatic paper discovery — you ingest documents manually or via URL
- Structured extraction depends on an LLM (Ollama or OpenAI-compatible) — quality varies with model capability

## Architecture

```
┌─────────────────────────────────────────────┐
│              MCP Client (Claude, etc.)       │
└──────────────────┬──────────────────────────┘
                   │ MCP protocol
┌──────────────────▼──────────────────────────┐
│  FastMCP Server (stdio: all tools; HTTP: 5)   │
├──────────────────────────────────────────────┤
│  ingestion.py  │ search.py    │ papers.py    │
│  embeddings.py │ extraction.py│ operations.py│
├──────────────────────────────────────────────┤
│  embeddings.py (pluggable: Ollama, OpenAI)   │
├──────────────────────────────────────────────┤
│  SQLite + FTS5 + sqlite-vec                  │
└──────────────────────────────────────────────┘
```

## Getting started

### Prerequisites

- Python 3.12+
- [uv](https://docs.astral.sh/uv/) package manager
- [Ollama](https://ollama.ai/) running locally (or on a Windows host for WSL2)
  - `ollama pull bge-m3` for embeddings
  - `ollama pull qwen3.5:27b` for structured extraction (optional, or use any OpenAI-compatible endpoint)

### Install

```bash
git clone https://github.com/dutiona/knowledge-base.git
cd knowledge-base
uv sync
```

### Run the server

KB starts only with an explicit embedding declaration (see [Configuration](#configuration)):

```bash
export KNOWLEDGE_BASE_EMBED_PROVIDER=ollama KNOWLEDGE_BASE_EMBED_MODEL=bge-m3 \
       KNOWLEDGE_BASE_EMBED_DIM=1024 KNOWLEDGE_BASE_EMBED_URL=http://localhost:11434
uv run knowledge-base
```

Or register as an MCP server in your client's config (e.g. Claude Code `settings.json`). The
`env` block carries the declaration; this one points at an OpenAI-compatible embedder:

```json
{
  "mcpServers": {
    "knowledge-base": {
      "command": "uv",
      "args": [
        "run",
        "--directory",
        "/path/to/knowledge-base",
        "knowledge-base"
      ],
      "env": {
        "KNOWLEDGE_BASE_EMBED_PROVIDER": "openai_compat",
        "KNOWLEDGE_BASE_EMBED_MODEL": "qwen3-embedding",
        "KNOWLEDGE_BASE_EMBED_DIM": "1024",
        "KNOWLEDGE_BASE_EMBED_URL": "https://embedder.example.test",
        "KNOWLEDGE_BASE_EMBED_API_KEY": "<the embedder's key>"
      }
    }
  }
}
```

Or serve stateless MCP over HTTP, with the same declaration exported, behind per-machine tokens (see
[HTTP transport and machine tokens](#http-transport-and-machine-tokens)):

```bash
uv run knowledge-base --http 127.0.0.1:<port> --token-file /path/to/token-hashes
```

Plain `knowledge-base` serves stdio: the local and maintenance surface, with every tool. `--http` serves only the
six network tools, `search_index`, `read_on`, `judge_query`, `related_papers`, `ingest_text` and `ingest_url`. Either way one `knowledge-base` process serves a
database at a time: it holds the [store lock](#the-store-lock) for its whole life, so a second one, a second Claude
Code session's stdio server included, exits 78 at start. Several clients share one database through one `--http`
server.

### Configuration

The environment is authoritative for the embedding configuration. A missing or invalid
variable, or a database that disagrees with the declaration, stops the server before it
serves: it prints the reason (naming the variable or the `config` field) and exits 78
(`EX_CONFIG`). Empty values count as unset. So do a bad command line, `--http` without `--token-file`, and a
missing, unreadable or malformed token-hash file (named by path and line), and `--http` while
`KNOWLEDGE_BASE_VISION` or `KNOWLEDGE_BASE_BROWSER` is on, all checked before the database is opened, and a
database whose store lock another process holds.

| Variable | Required | Value |
| --- | --- | --- |
| `KNOWLEDGE_BASE_EMBED_PROVIDER` | always | `openai_compat`, `openai`, `llama.cpp` (the `openai_compat` wire), `ollama` or `onnx` |
| `KNOWLEDGE_BASE_EMBED_MODEL` | always | the model slug; it also selects the default query instruction (KB's ADR-0015 one when it contains `qwen3-embedding`) |
| `KNOWLEDGE_BASE_EMBED_DIM` | always | the stored dimension (after any Matryoshka truncation) |
| `KNOWLEDGE_BASE_EMBED_MATRYOSHKA_BASE_DIM` | optional | the native dimension the server embeds at before truncation to `_DIM`; greater than `_DIM` |
| `KNOWLEDGE_BASE_EMBED_ARTIFACT_SHA256`, `_POOLING`, `_NORMALIZATION`, `_MAX_INPUT_TOKENS` | optional, all four or none; only for `llama.cpp` or `openai_compat` | the served artifact (ADR-0015 §1): the model file's sha256 (64 lowercase hex digits), the server's pooling and normalization, and its maximum input in tokens as llama-server counts it, EOS included (`2048` for ADR-0015 §5). Every input is kept within it: chunks are split, everything else truncated (see the ingesting guide) |
| `KNOWLEDGE_BASE_EMBED_BATCH_SIZE` | optional; only for `openai_compat`, `openai`, `llama.cpp` | inputs per `/v1/embeddings` request, a whole number of at least 1 (default `1`), so a query from another client sharing the embedder waits for one input, not a batch; each KB process keeps one request in flight per embedder (see the ingesting guide) |
| `KNOWLEDGE_BASE_EMBED_URL` | for `openai_compat`, `openai`, `llama.cpp`, `ollama` (the first three may use `_URLS` instead); refused for `onnx` | `http(s)://host[:port][/path]`, no userinfo, query or fragment, a malformed port refused; one URL, never split; refused beside `_URLS` |
| `KNOWLEDGE_BASE_EMBED_URLS` | optional; only for `openai_compat`, `openai`, `llama.cpp`; refused beside `_URL` | an ordered list of the above, comma-separated (spaces around a comma ignored; a literal comma is `%2C`), tried first to last with failover (see the ingesting guide). Each entry follows `_URL`'s rules and a bad one is refused by position, never quoted. Every URL shares the model, key and served artifact: that they serve the same vectors is your declaration. `config` records the first URL |
| `ONNX_EMBED_MODEL_PATH` | for `onnx` | an existing model file |
| `KNOWLEDGE_BASE_EMBED_API_KEY` | optional | the embedder's key, visible ASCII, no whitespace; refused beside `_API_KEY_FILE`; `config` records only `env:KNOWLEDGE_BASE_EMBED_API_KEY` |
| `KNOWLEDGE_BASE_EMBED_API_KEY_FILE` | optional; refused beside `_API_KEY` | a file holding the embedder's key, read once at start with surrounding whitespace trimmed. It must hold one token of visible ASCII; an unreadable or empty file, or any other content, stops the start naming the variable. `config` records only `file:KNOWLEDGE_BASE_EMBED_API_KEY_FILE`. A new key takes a restart. |
| `KNOWLEDGE_BASE_VISION`, `KNOWLEDGE_BASE_BROWSER`, `KNOWLEDGE_BASE_LLM` | optional | `on` or `off` (default `off`): figure extraction, the Playwright fallback, LLM extraction |
| `KNOWLEDGE_BASE_LLM_API_KEY` | optional | the only `env:` source an LLM key may name; one Bearer token of visible ASCII (as the embedder key since #660) |
| `KNOWLEDGE_BASE_HOST_ADDRESSES` | optional | this host's own IP addresses or CIDR networks, comma-separated (e.g. `203.0.113.7,2001:db8:7::/64`); the SSRF floor refuses them though they are public |
| `KNOWLEDGE_BASE_FETCH_MAX_BYTES` | optional | the byte cap on a fetched page or image body (default `52428800`, 50 MiB) |
| `KNOWLEDGE_BASE_FETCH_MAX_REDIRECTS` | optional | redirects a fetch follows (default `5`; `0` follows none) |
| `KNOWLEDGE_BASE_FETCH_DEADLINE` | optional | seconds a whole fetch may take, every hop included (default `60`) |
| `KNOWLEDGE_BASE_SEARCH_DEADLINE` | optional | seconds a `search_index` call may take, its wait for the embedder and the failover included, a whole number of at least 1 (default `10`; see "Search deadline" in the searching guide) |
| `KNOWLEDGE_BASE_CORPUS_ROOT` | optional | the absolute path of the corpus folder: its files are then named `corpus:/<place in it>`, the same on every machine; needed only where the files themselves are used (see [Moving the corpus](#moving-the-corpus)) |
| `KNOWLEDGE_BASE_INGEST_HOLD` | optional | a sentence for the sessions: while it is set, `ingest_text` and `ingest_url` store nothing and answer with it (see "Holding back new texts" in the guide on ingesting documents) |

`EMBED_PROVIDER` is no longer read and is refused when set. No embedding provider has a
default endpoint: nothing falls back to `https://api.openai.com` or to an auto-detected
Ollama. The declared hosts (the one URL's, or every entry of the list) are the one exception to the SSRF floor, on the embedding request
only; every URL a tool supplies keeps the floor. The floor refuses every non-global address and
the listed host addresses. It is checked on every request, redirect hops included, and each request
connects to the address it checked. Endpoints the operator's environment declares (the embedder,
`OLLAMA_HOST` or the auto-detected Ollama, KB's own OmniParser server) are not floored.

- **A blank database** is seeded from the declaration (its vector tables take the declared
  dimension).
- **An existing database** must agree with it: the URL and the active space's whole ADR-0015
  identity (model, provider, dimension, Matryoshka base dimension, element type and served
  artifact); every differing field is named with its variable. A database from before this
  check records its URL on its first start. The
  key row always follows the declaration (an inline key the old configure tool stored is
  replaced; rotate that key, since its bytes may survive in free pages, the WAL and earlier
  backups).
- **Changing any identity field** (server stopped), adopting a served artifact included: set
  the new `KNOWLEDGE_BASE_EMBED_*` values, run `knowledge-base-ingest re-embed` (`rebind`
  refuses an identity change), start the server. A failed run removes the
  space it created and can be rerun; a killed one leaves a `populating` space to remove with
  `deprecate_embed_space_tool` then `cleanup_embed_space_tool`. Rolling back a model is a
  re-embed too. A failed or killed run has already recorded the new URL: to go back to the
  previous declaration instead of rerunning, restore it and run `knowledge-base-ingest rebind`.
- **Moving the embedder** (server stopped): set the new `KNOWLEDGE_BASE_EMBED_URL` (or a new first entry of
  `KNOWLEDGE_BASE_EMBED_URLS`), run `knowledge-base-ingest rebind`, start the server. Adding, removing or reordering the
  fallbacks behind an unchanged first URL needs only a restart. Every process that opens the store (the server, each
  `knowledge-base-ingest` run or timer, a stdio session) must carry the same declaration.
- **Removing a document** (server stopped): `knowledge-base-ingest remove <source_uri>` deletes a URL or content
  document, or a file document whose file is gone, with its passages and every reference to them; a passage that another document holds stays. See
  [Removing a Document](docs/usage/ingesting-documents.md#removing-a-document).
- **Redacting rows stored before redaction existed** (server stopped): `knowledge-base-ingest redact` reports them
  (exit 1 if any, never printing the text), `knowledge-base-ingest redact --rewrite` redacts them, re-embeds and
  purges the old bytes from the file. Backups taken earlier still hold that text. See
  [Redaction](docs/usage/ingesting-documents.md#redaction).
- "Server stopped" is enforced by the store lock below. `redact --rewrite` also refuses to start while any other
  connection holds the database.

### Moving the corpus

A file document is named by its absolute path, unless the corpus folder is declared:

```bash
export KNOWLEDGE_BASE_CORPUS_ROOT=<corpus folder>   # only where the files themselves are used
```

A file in that folder is then named by its place in it, `corpus:/<theme>/<file>.pdf`, which is the same on every machine.
Results cite that name, and a copy of the corpus on another machine or in another folder finds its documents again: declare
the folder there and ingest. A machine without the variable still serves, searches and cites these documents, and
registers a paper by its cited name. It cannot ingest, re-ingest or remove a file of the corpus, nor extract its figures.

A store holds one kind of file names. So these are refused before a file is read:

- a file outside the declared folder: move it there, or pass its text to `ingest_text`;
- any file, when the store has `corpus:/` names and no folder is declared;
- any file, when a folder is declared and the store still has absolute names: rename the store first, as below.

**Renaming a store.** `knowledge-base-ingest rebase-paths OLD NEW` (server stopped) renames, in one transaction, every stored
file name that is `OLD` or lies under it, so that it starts with `NEW` instead. Each is an absolute path or a
`corpus:/` name. For a folder, `NEW` is `corpus:/` for portable names, or the new folder for a store that keeps absolute
names. `OLD` may also be one file's whole name, and `NEW` is then its whole new name. Documents keep their passages,
sessions and paper paths. No file is read or moved, nothing is embedded, and it prints `{"documents": N, "papers": M}`. A
move to or from `corpus:/` also prints `papers_left`: the paper paths that lie outside `OLD` and stay as they are.

It refuses, before it writes anything, two names that are equal or one under the other, an `OLD` under which nothing is
stored, a `NEW` under which something already is, and a move after which some files would have `corpus:/` names and others
absolute ones. Neither name is looked up on disk, so give an absolute `NEW` as its real path: `ingest` stores a file under
its resolved path, and a name that goes through a symlink would not be found.

Try both directions on a copy first. `<new name>` is `corpus:/`, or the new folder:

```bash
sqlite3 <knowledge.db> "VACUUM INTO 'copy.db'"
sqlite3 copy.db .dump | sha256sum                             # A
knowledge-base-ingest --db copy.db rebase-paths <old folder> <new name>
sqlite3 copy.db .dump | grep -cF -e "'<old folder>/" -e "'<old folder>'"  # 0, or read each line: only free text may remain
knowledge-base-ingest --db copy.db rebase-paths <new name> <old folder>
sqlite3 copy.db .dump | sha256sum                             # equals A: every row of every table is back
```

The way back is the same command with its arguments swapped, and it works while nothing is stored under the folder it
goes back to. Documents ingested under the new name meanwhile move back too.

**Upgrade every install first.** An install older than v0.2.0-rc.7 does not know `corpus:/` names. It can serve and search a
renamed store, but run no command of it that works on files there: `ingest` adds absolute names, and `remove` deletes a
document whose file is still in place.

**A store with both kinds of names.** If an older install added absolute names all the same, every ingest of a file is refused until
the absolute names are gone. For each document that has one:

1. Give it its place: `rebase-paths <its absolute name> corpus:/<its place>`. Nothing is lost.
2. When that place already holds a document, the command refuses. Then run `remove <its absolute name>` on a machine
   where that path does not exist, and ingest the file of the corpus again. Passages that both documents hold stay;
   what rested on a passage that the removed one alone held goes with it.

Do this before you rename the store back, which would refuse otherwise.

### The store lock

Every KB process that writes a database holds one exclusive advisory lock on `<database>.store-lock`, beside the
database (memory-engine's ADR-0020 §8): `knowledge-base`, stdio or `--http`, for its whole life, and every writing
`knowledge-base-ingest` command (`ingest`, `reingest`, `ingest-url`, `remove`, `rebase-paths`, `register-papers`,
`correct-papers`, `link-papers`, `names add`, `names remove`, `re-embed`, `rebind`, `migrate`, `redact --rewrite`) for
its run. A second taker refuses before it reads the database, naming the holder (its role, PID and start time, which the
holder writes into the lock file) and the lock file: a server exits 78, a command exits 1 with its JSON error. A process releases the
lock only after its background job worker has stopped. The read-only commands (`status`, `schema`, `migrate --check`,
`redact` without `--rewrite`, `names list` and `names … --dry-run`) take no lock and run beside a server. Every command
but `ingest`, `ingest-url` and `migrate` exits 1 on a missing database, or one that is not at this build's schema, and
leaves it as it was.

The kernel releases the lock when its holder exits, however it exits, so a killed server leaves nothing to clean up.
Never delete the lock file: deleting a held one lets a second writer in. The lock holds between processes of one host,
containers sharing the database's volume included, never across hosts or on a network filesystem.

**Upgrading to schema v10** (#900, the table of the current passages): stop the unit and run
`knowledge-base-ingest migrate` once; it backs the database up first, adds the table `current_chunks`, the passages that a
document's current revision holds, and six triggers that keep it. A search reads it instead of working the passages out each
time, unless it has a filter or asks for the history. Until then the server exits 78 naming that command. The table changes
no result, and no passage, chunk id or vector changes. The same release leaves the
[commonest words](docs/usage/searching.md#common-words) out of the keyword search, so a text that shares only such words
with the query is no keyword hit any more.

A build on schema v9 refuses the store from then on. To roll back, stop the unit, run this on the database with
`sqlite3 -bail <knowledge.db>`, then start the previous build on the same file. Nothing that was ingested meanwhile is lost.

```sql
BEGIN IMMEDIATE;
INSERT INTO config SELECT key, value FROM config WHERE key = 'schema_version' AND value <> '10';
DROP TRIGGER current_chunks_chunk_occurrences_ai;
DROP TRIGGER current_chunks_chunk_occurrences_ad;
DROP TRIGGER current_chunks_chunk_occurrences_au;
DROP TRIGGER current_chunks_documents_ai;
DROP TRIGGER current_chunks_documents_ad;
DROP TRIGGER current_chunks_documents_au;
DROP TABLE current_chunks;
UPDATE config SET value = '9' WHERE key = 'schema_version' AND value = '10';
COMMIT;
```

**Upgrading to schema v9** (#684, the names whose signs count in the keyword search): stop the unit and run
`knowledge-base-ingest migrate` once; it backs the database up first, adds the table `search_names`, which
holds `C++`, `C#` and `F#`, and the view `chunks_named`, and rebuilds the keyword index: `C++` then no longer finds what only
holds a `C` ([names with signs](docs/usage/searching.md#names-with-signs)). Until then the server exits 78 naming that command. No passage, chunk id or
vector changes.

The triggers of `chunks` now call a function that only knowledge-base gives SQLite. So the plain `sqlite3` shell still
counts and ranks matches, reads `chunks`, and runs `PRAGMA integrity_check`, `.dump`, `VACUUM` and the block below. It can
no longer write a passage, rebuild the index or read text through `chunks_fts` and `chunks_named`: `no such function:
spelled`.

A build on schema v8 refuses the store from then on. To roll back, stop the unit, run this on the database with
`sqlite3 -bail <knowledge.db>`, then start the previous build on the same file. It drops the list of names: print it first
(`knowledge-base-ingest names list`), since a new upgrade starts again from `C++`, `C#` and `F#`.

```sql
BEGIN IMMEDIATE;
INSERT INTO config SELECT key, value FROM config WHERE key = 'schema_version' AND value <> '9';
DROP TRIGGER chunks_ai;
DROP TRIGGER chunks_ad;
DROP TRIGGER chunks_au;
DROP TABLE chunks_fts;
DROP VIEW chunks_named;
DROP TABLE search_names;
CREATE VIRTUAL TABLE chunks_fts USING fts5(
  content,
  content='chunks',
  content_rowid='id',
  tokenize='porter unicode61'
);
CREATE TRIGGER chunks_ai AFTER INSERT ON chunks BEGIN
  INSERT INTO chunks_fts(rowid, content) VALUES (new.id, new.content);
END;
CREATE TRIGGER chunks_ad AFTER DELETE ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, content) VALUES ('delete', old.id, old.content);
END;
CREATE TRIGGER chunks_au AFTER UPDATE ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, content) VALUES ('delete', old.id, old.content);
  INSERT INTO chunks_fts(rowid, content) VALUES (new.id, new.content);
END;
INSERT INTO chunks_fts(chunks_fts) VALUES ('rebuild');
UPDATE config SET value = '8' WHERE key = 'schema_version' AND value = '9';
COMMIT;
```

`UNIQUE constraint failed: config.key` means that the store is not at the schema version the block is for, and nothing has
changed: to go back several versions, run the blocks newest first.

**Upgrading to schema v8** (#677, a document's revisions): stop the unit and run `knowledge-base-ingest migrate` once; it
backs the database up first. It gives each document a current revision, adds the table `documents` and the view
`all_passages`, and drops the folder summaries, which no search read any more (#723). Until then the server exits 78
naming that command. Everything a document holds is its current revision at the upgrade, so no search changes, no chunk id
changes and nothing is embedded again. From then on, changed text ingested under a name already used
[replaces the earlier text in searches](docs/usage/ingesting-documents.md#revisions), also for a document that already
holds two versions. When a dropped summary held a secret, `redact` asks for a `--rewrite`, which purges
its bytes from the file. Some results lose a key: `status` its `folder_summaries`, `re-embed` its `folders_processed`,
`rebase-paths` its `folders` and `folders_left`, `redact` its `folder_summaries_to_rebuild`, and `redact --rewrite` its
`folders_rebuilt`.

A PDF is also cut the same on every machine from this release on (#728). Before, the cut of one with images followed the
length of the data folder's path, and a passage could keep a piece of that path. Nothing changes for a stored PDF until it
is ingested again. Then it is cut anew, once: most PDFs are, because a heading now stays with the text under it, and a
table's title with its table (#745, #764). `ingest` keeps the old passages as history, `reingest` drops them, with the
conclusions that rest on them. Every new passage is embedded.

A build on schema v7 refuses the store from then on. To roll back, stop the unit, run this on the database with
`sqlite3 -bail <knowledge.db>`, then start the previous build on the same file:

```sql
BEGIN IMMEDIATE;
INSERT INTO config SELECT key, value FROM config WHERE key = 'schema_version' AND value <> '8';
DROP VIEW passages;
DROP VIEW all_passages;
DROP TRIGGER chunk_occurrences_document_insert;
DROP TRIGGER chunk_occurrences_document_update;
DELETE FROM chunk_occurrences WHERE EXISTS (SELECT 1 FROM chunk_occurrences n WHERE n.source_uri =
  chunk_occurrences.source_uri AND n.chunk_id = chunk_occurrences.chunk_id AND n.revision > chunk_occurrences.revision);
DROP INDEX idx_chunk_occurrences_document;
ALTER TABLE chunk_occurrences DROP COLUMN revision;
CREATE UNIQUE INDEX idx_chunk_occurrences_document ON chunk_occurrences(source_uri, chunk_id);
DROP TABLE documents;
ALTER TABLE query_log DROP COLUMN include_superseded;
CREATE VIEW passages AS SELECT c.id, c.content_hash, c.content, o.id AS occurrence_id, o.source_uri,
  o.source_type, o.chunk_index, o.chunk_strategy, o.metadata, o.ingested_at
  FROM chunk_occurrences o JOIN chunks c ON c.id = o.chunk_id;
CREATE TABLE folder_summaries (folder_path TEXT PRIMARY KEY, summary TEXT NOT NULL, content_hash TEXT NOT NULL,
  updated_at TEXT NOT NULL DEFAULT (datetime('now')));
CREATE TABLE folder_summaries_vec (embedding, folder_path TEXT);
CREATE TABLE folder_summary_truncations (folder_path TEXT PRIMARY KEY REFERENCES folder_summaries(folder_path)
  ON DELETE CASCADE, space_name TEXT NOT NULL REFERENCES embed_spaces(name) ON DELETE CASCADE,
  tokens_before INTEGER NOT NULL, tokens_after INTEGER NOT NULL);
UPDATE config SET value = '7' WHERE key = 'schema_version' AND value = '8';
COMMIT;
```

Every text, vector, document, session and logged search stays. Four things are lost: the revision numbers, so superseded
text is served beside the current one again; where and when an earlier revision held a passage that a later one also
holds; the last time each document was observed; and the mark that a logged search asked for history. The three
`folder_summ…` tables come back empty, for v0.2.0-rc.7, which still writes to them; the one with the vectors is an
ordinary table, since the plain `sqlite3` shell cannot make a vector table. The other way back is the backup `migrate`
wrote, which loses everything written since.

**Upgrading to schema v3** (#579, the chunks each space's embedder refused): stop the unit and run
`knowledge-base-ingest migrate` once; it backs the database up first, adds `embed_refusals` and sets every space's
`chunk_count` to the vectors it stores. Until then the server exits 78 naming that command. A space holding a chunk an
earlier backfill counted but could not embed is backfilled once more before it can be promoted.

**Upgrading to schema v4** (#620, the chunks each space stored cut to fit `KNOWLEDGE_BASE_EMBED_MAX_INPUT_TOKENS`): stop
the unit and run `knowledge-base-ingest migrate` once; it backs the database up first and adds `embed_truncations`.
Until then the server exits 78 naming that command. Cuts stored before v4 are not recorded; a `re-embed` records them.

**Upgrading to schema v7** (#611, the documents that hold each chunk): stop the unit and run
`knowledge-base-ingest migrate` once; it backs the database up first, records the document of each chunk in
`chunk_occurrences` and its sessions in `document_sessions`, and drops those columns from `chunks`. Until then the server
exits 78 naming that command. No chunk id changes and nothing is embedded again. A passage that an older build found in
several documents still names only the first: ingest the others again to
[record them](docs/usage/ingesting-documents.md#passages-shared-by-documents).

To roll back, stop the unit, run this on the database with `sqlite3 -bail <knowledge.db>` (without `-bail`, the shell goes
on after an error and commits the rest), then start the previous build on the same file (from a later schema, run the
statements of each later version first, newest first; for a build on v5, also run the v6 statement below):

```sql
BEGIN IMMEDIATE;
INSERT INTO config SELECT key, value FROM config WHERE key = 'schema_version' AND value <> '7';
DROP VIEW passages;
ALTER TABLE chunks ADD COLUMN source_type TEXT NOT NULL DEFAULT 'note'
  CHECK(source_type IN ('pdf', 'markdown', 'code', 'web', 'note', 'figure'));
ALTER TABLE chunks ADD COLUMN source_uri TEXT NOT NULL DEFAULT '';
ALTER TABLE chunks ADD COLUMN chunk_index INTEGER NOT NULL DEFAULT 0;
ALTER TABLE chunks ADD COLUMN session_id TEXT;
ALTER TABLE chunks ADD COLUMN chunk_strategy TEXT NOT NULL DEFAULT 'mechanical';
ALTER TABLE chunks ADD COLUMN metadata TEXT DEFAULT '{}';
UPDATE chunks SET (source_type, source_uri, chunk_index, chunk_strategy, metadata) = (SELECT source_type, source_uri,
  chunk_index, chunk_strategy, metadata FROM chunk_occurrences WHERE chunk_id = chunks.id ORDER BY id LIMIT 1);
CREATE TABLE chunk_sessions (chunk_id INTEGER NOT NULL REFERENCES chunks(id) ON DELETE CASCADE, session_id TEXT NOT NULL,
  UNIQUE(chunk_id, session_id));
INSERT INTO chunk_sessions SELECT DISTINCT o.chunk_id, d.session_id
  FROM chunk_occurrences o JOIN document_sessions d USING (source_uri);
CREATE INDEX idx_chunk_sessions_session ON chunk_sessions(session_id);
CREATE INDEX idx_chunks_session_id ON chunks(session_id);
DROP TABLE chunk_occurrences;
DROP TABLE document_sessions;
UPDATE config SET value = '6' WHERE key = 'schema_version' AND value = '7';
COMMIT;
```

Documents, logged searches and verdicts all stay, but every passage keeps only the first document that held it. The other
way back is the backup `migrate` wrote, which loses everything written since.

**Upgrading to schema v6** (#533, the [query log](docs/usage/searching.md#query-log-and-verdicts)): stop the unit and run
`knowledge-base-ingest migrate` once; it backs the database up first and adds `query_log`. Until then the server exits 78
naming that command. To roll back, stop the unit, run this on the database (it must change exactly one row), and start the
previous build on the same file:

```sql
UPDATE config SET value = '5' WHERE key = 'schema_version' AND value = '6';
```

Documents, logged searches and verdicts all stay: v5 code ignores the extra table, and `migrate` keeps its rows when you
upgrade again. The backup `migrate` wrote is only for a damaged file: restoring it loses everything written since.

**Replacing the database file** (from v6 on), for example with one built on another machine: the query log is in the file
you replace, and nothing can rebuild it, so carry it over. Stop the unit. Move the old `knowledge.db` aside **with** its
`-wal` and `-shm`: after an unclean stop, the last rows are still in the `-wal`. Put the new file in place, run
`knowledge-base-ingest migrate` on it, then, before the first start:

```bash
python3 - <new knowledge.db> <old knowledge.db> <<'PY'
import sqlite3, sys

db = sqlite3.connect(sys.argv[1])
db.execute("ATTACH ? AS old", (sys.argv[2],))
with db:  # all or nothing: on an error, the new file keeps its own log
    db.execute("DELETE FROM query_log")
    rows = db.execute("INSERT INTO query_log SELECT * FROM old.query_log").rowcount
print(rows, "searches carried over")
PY
```

Both files must be at the same schema version. The log replaces the new file's own. The queries, the verdicts and the
answering chunks' content hashes stay valid; the chunk ids mean something only if the new file began as a copy of the old.

**Upgrading to schema v5** (#656, the folder summaries whose vector was cut to fit `KNOWLEDGE_BASE_EMBED_MAX_INPUT_TOKENS`):
stop the unit and run `knowledge-base-ingest migrate` once; it backs the database up first and adds
`folder_summary_truncations`, which nothing fills any more (#723). Until then the server exits 78 naming that command.

**Upgrading to schema v2** (the served artifact and each space's query instruction): stop the
unit and run `knowledge-base-ingest migrate`, which backs the database up first; until then the
server exits 78 naming that command. The migrated spaces record no served artifact, so they
start under a declaration without one; a store whose active space uses Matryoshka declares
`KNOWLEDGE_BASE_EMBED_MATRYOSHKA_BASE_DIM`, and one whose active space is `int8` is re-embedded.
To roll back, restore the backup `migrate` wrote: an older build refuses the newer schema.

**Queries carry their space's instruction.** A space records its own query instruction, or none
(`""`), or the default for its model: KB's pinned ADR-0015 §6 instruction for Qwen3-Embedding
models, nothing for others, so a bge-m3 quickstart sends exactly the query text. Documents never
carry one. This also applies to an existing Qwen3-Embedding store after the upgrade: its spaces
record no instruction, so its queries start carrying the pinned one and rankings shift.

**Upgrading an existing install.** Declare what the database already holds: for the
historical default, `ollama`, `bge-m3`, `1024` and the Ollama URL (on WSL2, the Windows host
address auto-detection used to find). A database created with `EMBED_PROVIDER=openai`
declares `KNOWLEDGE_BASE_EMBED_PROVIDER=openai`, `KNOWLEDGE_BASE_EMBED_URL=https://api.openai.com`
and moves the key from `OPENAI_API_KEY` to `KNOWLEDGE_BASE_EMBED_API_KEY`. Set
`KNOWLEDGE_BASE_VISION=on` / `KNOWLEDGE_BASE_LLM=on` to keep figure or structured extraction.
An LLM, vision, OmniParser or CDP URL a configure tool stored keeps the floor when it is used: a
LAN or tailnet one is refused. Clear it to use the default (`configure_llm_tool` with no
`base_url`, `configure_vision_tool(base_url="")`, `configure_omniparser_tool(server_url="")`),
declare a LAN or tailnet Ollama with `OLLAMA_HOST`, or set `allow_loopback_base_url` (through
`configure_llm_tool`) for a localhost server.

### HTTP transport and machine tokens

`knowledge-base --http IP:PORT --token-file PATH` serves MCP's streamable HTTP on `POST /mcp`, stateless with JSON
responses, so a restart needs no client session recovery. `IP` is an address (IPv6 in brackets), never a host name.

Every request carries exactly one `Authorization: Bearer <token>` header. Tokens and the token-hash file are
memory-engine's ([ADR-0020 §4](https://github.com/dutiona/memory-engine/blob/main/docs/design/adr/0020-harness-neutral-lifecycle-api.md#4-machine-tokens)):
one token per machine, serving both services; one `<machine> <sha256-hex>` line per machine, for example
`laptop <64 lowercase hex digits>`, read at startup only; a malformed line stops the server. Mint a line without
putting the token on a command line or hashing a line feed:

```bash
printf '%s %s\n' laptop "$(printf '%s' "$token" | sha256sum | cut -d' ' -f1)" >> token-hashes
```

| Status | When |
| --- | --- |
| 401 | Any request, on any method or path, without exactly one valid token |
| 404 | An unknown path, with a token |
| 405 | `GET` or `DELETE` on `/mcp` (stateless mode serves `POST` only) |
| 413 | A request body over 4 MiB, with a valid token (read up to the cap, before any tool runs) |
| other 4xx | A `POST` the MCP SDK refuses (`Accept`, `Content-Type`, body) |

KB never sends 403 and has no unauthenticated route, so a liveness probe expects 401. Every `Host` is served, and the
transport is plain HTTP: keep the port reachable from the host only (a loopback bind, or for a container the
[published-port setup](docs/getting-started/installation.md#container-image)) behind a TLS proxy such as
`tailscale serve`. Each tool call writes one stderr line naming the machine and the tool, and any token shape in any
log line is written `me_[redacted]`, any other secret the [redaction rules](docs/usage/ingesting-documents.md#redaction)
match `[REDACTED:<rule>]` (stdio logs the same way). A stop lets calls already started finish, bounded by the unit's
stop timeout.
Only `knowledge-base --http` serves HTTP through the token check; any other HTTP server of either hub (the full stdio
hub or the network hub) runs no tool.

Over HTTP the model sees exactly six tools: `search_index`, `read_on` (the passages before and after a result), `judge_query` (the user's verdict on a search),
`related_papers` (the papers linked to one paper), `ingest_text` (a text or markdown document passed in, stored as `content://<machine>/<name>`) and `ingest_url` (a web
page's text). None takes a server path, configures the
server, or removes or replaces a document; every failure is a tool error that never names the embedder. A document
ingested by content from one machine is found by a search from any other. With the header read from standard input
as in the check below, the call's body is:

```json
{"jsonrpc": "2.0", "id": 1, "method": "tools/call",
 "params": {"name": "ingest_text", "arguments": {"name": "notes/attention.md", "content": "# Attention\n\nNotes."}}}
```

A client sends the header itself (the Claude Code plugin's `headersHelper`, ADR-0020 §12), never in `.mcp.json` or on
a command line. A manual check reads the header from standard input:

```bash
printf 'Authorization: Bearer %s\n' "$(cat ~/.config/memory-engine/secrets/token)" | curl -sS -H @- \
  -H 'Accept: application/json' -H 'Content-Type: application/json' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/list","params":{}}' https://kb.example-tailnet.ts.net/mcp
```

### Run tests

```bash
uv run pytest tests/ -q
```

## MCP Tools

50 tools over stdio, 6 over HTTP (`search_index`, `read_on`, `judge_query`, `related_papers`, `ingest_text`, `ingest_url`). The tables below list the stdio
tools; [the tool reference](docs/reference/mcp-tools.md) documents both surfaces.

### Ingest (6)

| Tool                     | Description                                                                       |
| ------------------------ | --------------------------------------------------------------------------------- |
| `ingest`                 | Ingest a local file (PDF, markdown, code)                                         |
| `reingest`               | Re-ingest a previously ingested file (replaces the passages that changed)        |
| `ingest_url`             | Fetch and ingest a web page via trafilatura (with SSRF protection)                |
| `ingest_text`            | Ingest a text or markdown document passed in, as `content://<machine>/<name>`      |
| `configure_chunking`     | Configure chunking strategy parameters                                            |
| `configure_browser_tool` | Configure browser-based web ingestion (needs `KNOWLEDGE_BASE_BROWSER=on`)        |

### Search (6)

| Tool                 | Description                                                                    |
| -------------------- | ------------------------------------------------------------------------------ |
| `search_index`       | Hybrid search (FTS5 + vector + stage-2 reranking), returns ranked chunks       |
| `read_on`            | The passages just before and after a search result, in its own document       |
| `judge_query`        | Record the user's one-word verdict on a search                                 |
| `status`             | Database statistics (chunks, papers, methods, datasets, metrics, embed config) |
| `scan_relationships` | Make the links between papers again: citations and closest papers               |
| `co_occurrence`      | Find papers that co-occur in ingestion sessions                                |

### Papers (10)

| Tool                         | Description                                                      |
| ---------------------------- | ---------------------------------------------------------------- |
| `register_paper_tool`        | Register a paper with title, authors, year, venue, DOI           |
| `get_paper_tool`             | Look up papers by ID, title, or DOI                              |
| `add_relationship_tool`      | Record relationships between papers (extends, contradicts, etc.) |
| `get_relationships_tool`     | Get all relationships for a paper                                |
| `related_papers`             | The papers one paper cites, those that cite it, and its closest  |
| `export_bibtex_tool`         | Export BibTeX for one or all papers                              |
| `sync_bibtex_tool`           | Sync paper metadata from a .bib file                             |
| `suggest_relationships_tool` | Suggest citations from DOIs, title words, authors with years     |
| `relocate_paper_tool`        | Move a paper's associated file to a new path                     |
| `get_paper_paths_tool`       | List file paths associated with papers                           |

### Structured Extraction (10)

| Tool                        | Description                                                                                                                                                    |
| --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `extract_structure_tool`    | LLM-powered extraction of methods, datasets, and metrics via map-reduce (handles any document size; pass `confirmed=True` to skip ETA warning for long papers) |
| `record_method_tool`        | Record a method for a paper                                                                                                                                    |
| `record_dataset_tool`       | Record a dataset for a paper                                                                                                                                   |
| `record_metric_tool`        | Record a metric value (links to method + dataset)                                                                                                              |
| `compare_papers_tool`       | Compare metrics across papers on shared datasets                                                                                                               |
| `get_entities_tool`         | List resolved entities for a paper with their surface forms and chunk mentions                                                                                 |
| `record_conclusion_tool`    | Record a research conclusion with confidence and source chunks                                                                                                 |
| `get_conclusions_tool`      | List conclusions, optionally filtered by active-only                                                                                                           |
| `supersede_conclusion_tool` | Mark a conclusion as superseded by a new one                                                                                                                   |
| `get_conclusion_chain_tool` | Trace a conclusion's supersession chain                                                                                                                        |

### Embedding Management (10)

| Tool                         | Description                                                         |
| ---------------------------- | ------------------------------------------------------------------- |
| `embed_config`               | Show current embedding model and dimension                          |
| `create_embed_space_tool`    | Create a space the declared endpoint can fill (model, dim, Matryoshka, query instruction) |
| `backfill_embed_space_tool`  | Backfill an embedding space for existing chunks                     |
| `list_embed_spaces_tool`     | List all embedding spaces with statistics                           |
| `cleanup_embed_space_tool`   | Remove an embedding space                                           |
| `deprecate_embed_space_tool` | Mark an embedding space as deprecated                               |
| `promote_embed_space_tool`   | Promote an embedding space of the declared identity to primary       |
| `batch_compare_spaces_tool`  | Compare retrieval quality across embedding spaces                   |
| `compare_spaces_tool`        | Compare two embedding spaces on specific queries                    |
| `benchmark_spaces_tool`      | Benchmark non-deprecated spaces against a baseline on sampled queries |

### Operations (4)

| Tool                        | Description                                                                 |
| --------------------------- | --------------------------------------------------------------------------- |
| `configure_llm_tool`        | Set the LLM backend for structured extraction (needs `KNOWLEDGE_BASE_LLM=on`) |
| `configure_vision_tool`     | Configure the vision model (needs `KNOWLEDGE_BASE_VISION=on`)               |
| `configure_omniparser_tool` | Configure OmniParser for UI element detection                               |
| `extract_figures_tool`      | Extract figures from PDF pages using the vision pipeline                    |

### Background Jobs (2)

| Tool             | Description                            |
| ---------------- | -------------------------------------- |
| `get_job_status_tool` | Check status of a background operation |
| `list_jobs_tool`      | List all background jobs               |

### Prediction Errors (2)

| Tool                            | Description                                     |
| ------------------------------- | ----------------------------------------------- |
| `list_prediction_errors_tool`   | List detected prediction errors (stale results) |
| `resolve_prediction_error_tool` | Mark a prediction error as resolved             |

## Current Status

**Phase 2 complete** (338+ tests, ~11K lines Python, 34 source files). Phase 2.5 stabilization (bug fixes + module decomposition) done.

| Phase   | Focus                                   | Status |
| ------- | --------------------------------------- | ------ |
| **0**   | Finish pending work                     | Done   |
| **1**   | Documentation & rename                  | Done   |
| **2**   | Embedding architecture + search (13/13) | Done   |
| **2.5** | Stabilization (bugs + refactors)        | Done   |
| **3**   | Integration (ME hooks, wisdom pipeline) | Next   |

## Database

The index is stored at `~/.local/share/knowledge-base/knowledge.db` by default. Override
the location with (highest precedence first) the `--db-path` CLI flag, the
`KNOWLEDGE_BASE_DB` environment variable, or fall back to the default — the MCP server
reads `KNOWLEDGE_BASE_DB`. Key tables:

- `chunks` — the passages, each stored once by content hash
- `documents` — each document's current revision (schema v8)
- `chunk_occurrences` — the documents that hold each passage, where and in which revision (schema v7); the view `passages`
  joins the two for the current revisions, and `all_passages` for every revision
- `chunks_fts` — FTS5 full-text index (auto-synced via triggers), which reads the names of `search_names` as words
- `search_names` — the names whose signs count in the keyword search (schema v9)
- `current_chunks` — the chunks that a document's current revision holds, kept by triggers (schema v10)
- `chunks_vec` — sqlite-vec vector index
- `papers` / `papers_fts` — paper metadata with full-text search
- `relationships` — inter-paper relationships
- `conclusions` — research conclusions with supersession chains
- `methods` / `datasets` / `metrics` — structured extraction results
- `entities` / `entity_mentions` — resolved entities and surface forms
- `embed_spaces` — multiple embedding space configurations
- `embed_refusals` — the chunks each space's embedder answered with no usable vector (schema v3)
- `embed_truncations` — the chunks each space stored cut to fit `max_input_tokens` (schema v4)
- `document_sessions` — the sessions each document was ingested in (schema v7)
- `prediction_errors` — stale result detection
- `query_log` — every search, and the verdict given on it (schema v6)
- `jobs` — background job tracking
- `config` — key-value store (embedding model, LLM settings, **schema version**)

### Upgrading / migrating the database

The database carries a `schema_version` (a `config` row). On open, the code
**validates** the version and refuses to operate on a DB that is newer than the
running build or behind it (telling you to migrate). Two operator commands —
both offline, embedding-free, and safe to use in a CI/release gate:

```bash
# Report live vs current schema version. Exit code 0 = match, non-zero = mismatch.
knowledge-base-ingest --db <path> schema

# Dry run: list pending migrations without touching the DB (non-zero unless current).
knowledge-base-ingest --db <path> migrate --check

# Apply pending migrations. A fresh DB is initialized to the current version;
# an existing DB is BACKED UP first (see below), then migrated.
knowledge-base-ingest --db <path> migrate
```

- **Stop the MCP server before `migrate`.** `migrate` refuses while a server holds
  the [store lock](#the-store-lock). `schema` / `migrate --check` are read-only and
  safe against a running server.
- **Backups.** `migrate` writes a timestamped copy to `<db dir>/backups/` (or
  `--backup-dir`) via `VACUUM INTO` before mutating. If a migration fails, the
  backup is **restored automatically** and the command aborts non-zero. Backups
  are not auto-pruned — clean them up yourself.

### Config keys

The `embed_*` rows (`embed_provider`, `embed_model`, `embed_dim`, `embed_base_url`,
`embed_api_key`) record the `KNOWLEDGE_BASE_EMBED_*` declaration: seeded on a blank
database and checked at every start (see [Configuration](#configuration)).

| Key              | Default       | Description                                                                |
| ---------------- | ------------- | -------------------------------------------------------------------------- |
| `llm_provider`   | `ollama`      | LLM provider: `ollama` (native API) or `openai_compat` (OpenAI-compatible) |
| `llm_model`      | `qwen3.5:27b` | Model name passed to the provider                                          |
| `llm_base_url`   | _(unset)_     | Base URL for `openai_compat` provider (e.g. `http://192.168.1.41:1234`)    |
| `schema_version` | `10`          | Applied DB schema version (managed by `migrate`; see Upgrading above)      |

## Limitations

- One process (SQLite WAL mode, no concurrent writers), shared over HTTP by every machine holding a token; each
  reaches only the six network tools
- Only the maintenance command `knowledge-base-ingest remove` removes a document ingested by URL or by content, or a
  file document whose file is gone; ingest keeps the earlier text of a changed document as
  [history](docs/usage/ingesting-documents.md#revisions), which only `reingest` (files) or `remove` drops
- AST-aware chunking only for Python files; other code uses fixed-size chunks
- Embedding model swap re-embeds all chunks sequentially (can be slow for large indexes)
