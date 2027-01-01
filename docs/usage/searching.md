# Searching

## Hybrid Search (Default)

The default search mode combines two retrieval strategies and merges results using Reciprocal Rank Fusion:

1. **FTS5 BM25** -- keyword matching via SQLite's full-text search with Porter stemming and Unicode tokenization.
2. **sqlite-vec cosine** -- semantic similarity using the query's embedding against stored chunk embeddings.

Each leg fetches 3x the larger of `top_k` and, with `rerank`, `rerank_top_n`, and a hybrid search without the reranker never fewer than 30, keeping only chunks that pass `source_type` and `chunk_strategy`. RRF merges them into a single ranked list. Without the reranker, the fusion ranks the first 30 chunks of each leg (or `top_k` of each when that is more) and puts what the legs hold beyond after them: on one store and with the same options, the first results are the same for every request of up to 30 results, so asking for 20 adds results after the first 10 and changes none of them. The one exception is a tie: chunks with exactly the same score at the 30th place of a leg can be taken in another order. Beyond 30 results, and with the reranker on, the first results can still change with the number asked for. With `rerank`, fusion keeps the whole pool, the reranker scores its first `rerank_top_n`, and `top_k` is cut last.

```json
{
  "name": "search_index",
  "arguments": { "query": "attention mechanism transformer", "top_k": 10 }
}
```

## FTS-Only Mode

Keyword search only. Uses FTS5 BM25 scoring. Useful when you want term matching without semantic expansion.

```json
{
  "name": "search_index",
  "arguments": { "query": "ResNet-50 accuracy", "mode": "fts" }
}
```

The query is matched as plain terms: each distinct whitespace-separated word is matched on its own and a chunk needs only some of them, and BM25 scores the overlap (matching more terms, and rarer ones, raises a chunk's score, but term frequency and chunk length count too). FTS5 syntax has no special meaning: `AND`, `OR`, `NOT` and `NEAR` are plain words, `*`, `^` and `:` are punctuation the tokenizer drops, and double quotes do not delimit a phrase, so `attention NOT vision` searches for those three words, `"graph neural network"` for any chunk holding at least one of the three words (a phrase can no longer be required), and an unbalanced quote or a `?` cannot break the query. The tokenizer drops the punctuation inside a term too, so `ResNet-50` is searched as the phrase `resnet 50`, but the signs of a [listed name](#names-with-signs) count: `C++` does not match a chunk that only contains `C`. The [commonest words](#common-words) of the store are left out.

When the FTS leg runs, a broken full-text index (for example a missing `chunks_fts` table) is an error, not an empty result. A blank query, or one whose every keyword `keyword_prefilter` strips, never runs it.

### Names with signs

The store keeps a list of names whose signs count. It starts with `C++`, `C#` and `F#`. In the keyword search such a name is a
word of its own: `C++` finds `C++` and `C++20`, not `C`, and `C` does not find `C++`. A name inside a longer word, as in
`libstdc++`, is left alone. `C++` also finds the word `cplusplus`.

```bash
knowledge-base-ingest names list
knowledge-base-ingest names add Blitz++ --dry-run   # {"added": "Blitz++", "passages": 46, "dry_run": true}
knowledge-base-ingest names add Blitz++             # server stopped; rebuilds the keyword index
knowledge-base-ingest names remove Blitz++
```

A name is letters and digits, at least one letter, that end with `+` or `#`. Any other word is refused, and so is a common word with a sign (`the+`):
the signs inside a word, as in `ResNet-50` or `std::enable_if`, already keep its parts together. `passages` counts the stored
passages that hold the name, those of superseded revisions included.

Adding a name has a price: once `Blitz++` is listed, a search for `Blitz` no longer finds it. The list is part of the database,
so a backup or a copy carries it. A running server holds the [store lock](https://github.com/dutiona/knowledge-base/blob/master/README.md#the-store-lock), so stop it to change
the list; it uses the new one from its first search after the next start. `list` and `--dry-run` run beside it.

### Common words

A word that half or more of the stored texts hold, superseded ones included, is left out of the keyword search: BM25 gives it
next to no weight, and scoring every text that holds `the` or `in` took most of the search's time. So a text that shares only
such words with the query is no keyword hit. There is no list of them: the keyword index counts each word as the query has
it. In a small store an ordinary word can be one. When no other word of the query is in any text, all its words are searched.

The server counts a word at its first search and remembers the count. It counts again after any change of the stored texts: an
ingest, a deletion, a redaction, or another list of names. A search does not change them, nor does the vector search know of
any of this.

## Vec-Only Mode

Semantic search only. Embeds the query and finds the nearest neighbors by cosine distance. Useful when the exact terminology is unknown.

```json
{
  "name": "search_index",
  "arguments": {
    "query": "methods for reducing model size at inference time",
    "mode": "vec"
  }
}
```

## Reciprocal Rank Fusion (RRF)

RRF merges ranked lists without requiring score normalization. For each result at 1-based rank `r`, its RRF contribution is `1 / (k + r)` where `k = 60`. Results appearing in both FTS and vec lists accumulate scores from both, pushing them higher in the merged ranking.

If only one leg returns results (e.g., no chunk shares a word with the query), the other leg's results are used directly with RRF-style scoring. A broken full-text index is not such a case: whenever the FTS leg runs, the search fails, in hybrid mode too, instead of leaving a vector-only answer.

Where a document is stored does not change its rank.

## Keyword Pre-filter

By default every word of the query reaches the FTS5 leg, but for the [commonest](#common-words). When `keyword_prefilter` is set to `true`, the search engine instead extracts high-level intent keywords from the query before running that leg. This strips stopwords, context-specific filler, and query phrasing artifacts, and keeps at most 5 content terms.

This is based on research from **Agentic Plan Caching** (Zhang et al., Stanford, NeurIPS 2025, arXiv:2506.14852, §3.2): keyword-based matching on extracted intent outperforms full-query semantic similarity for identifying relevant documents. Full queries overemphasize entity names and context-specific details rather than broader intent — their Figure 3 shows lower false positive AND false negative rates with keyword extraction at all similarity thresholds.

```json
{
  "name": "search_index",
  "arguments": {
    "query": "What are the best practices for Rust error handling in async code?",
    "keyword_prefilter": true
  }
}
```

The above query extracts keywords like `rust`, `error`, `async`, `practices` and uses those for BM25 matching, while the full query is still used for semantic vector search.

**When to use:**

- Verbose natural language questions ("What methods exist for...") — keyword extraction removes question structure
- Queries mixing intent with specific entities — extraction focuses on the intent terms

**When NOT to use:**

- Short, precise queries ("ResNet-50 ImageNet accuracy") — these are already mostly keywords
- FTS-only mode where every telling word should count — the prefilter drops stopwords and keeps at most 5 terms

## Cross-Encoder Reranking

After RRF merging, an optional cross-encoder reranking stage scores each (query, candidate) pair jointly, capturing fine-grained query-document interactions that bi-encoder similarity and BM25 cannot express. This is a classic stage-2 precision pass: the bi-encoder + RRF stage retrieves a broad candidate set cheaply, and the cross-encoder re-scores them with full attention over both sequences.

**Why it helps:** Bi-encoders embed query and document independently -- they never see the interaction between the two. A cross-encoder feeds the concatenated pair through a single transformer, so it can detect subtle relevance signals (negation, qualifier scope, argument structure) that independent embeddings miss.

### Setup

1. Install the optional dependency group:

   ```bash
   uv sync --group reranker
   ```

2. Export a cross-encoder model to ONNX:

   ```bash
   optimum-cli export onnx --model cross-encoder/ms-marco-MiniLM-L-6-v2 reranker-model/
   ```

3. Set environment variables:

   ```bash
   export ONNX_RERANK_MODEL_PATH=reranker-model/model.onnx
   export ONNX_RERANK_TOKENIZER_PATH=reranker-model/
   ```

### Usage

Set `rerank: true` in the search tool call:

```json
{
  "name": "search_index",
  "arguments": {
    "query": "how does flash attention reduce memory usage",
    "top_k": 10,
    "rerank": true
  }
}
```

### Result Ordering

Cross-encoder scores (in `[0, 1]`) and RRF scores (`~1/(60 + rank)`) live on
incomparable scales, so they are never co-sorted. With `rerank: true`, results
come back in two tiers: every reranked hit first (descending cross-encoder
score, `match_type: "reranked"`), then any un-reranked tail (candidates beyond
`rerank_top_n`) in RRF order. A reranked hit always outranks a tail hit — even
when its absolute score is lower — because the tail was excluded from reranking
precisely for ranking lower in the first stage. The reranker sees the first
`rerank_top_n` eligible candidates (after filters), whatever `top_k` is.

### Latency Budget

| Stage              | Typical Latency |
| ------------------ | --------------- |
| FTS5 BM25          | ~20 ms          |
| sqlite-vec cosine  | ~30 ms          |
| RRF merge          | <5 ms           |
| Cross-encoder      | ~100 ms         |
| **Total (rerank)** | **~155 ms**     |

Without reranking the pipeline completes in ~55 ms. The cross-encoder adds ~100 ms but operates only on the first `rerank_top_n` fused candidates (20 by default, always 20 through `search_index`), not the full index.

### When to Use

- Complex natural language queries where word-level interaction matters ("methods that improve latency _without_ sacrificing accuracy")
- High-stakes retrieval where top-3 precision is critical
- Queries where initial RRF results contain near-misses that need re-scoring

### When NOT to Use

- Simple keyword lookups ("ResNet-50 ImageNet top-1") -- RRF is already precise enough
- Latency-sensitive batch pipelines where the extra ~100 ms per query matters
- When `onnxruntime` or the ONNX model is not available -- the reranker logs a warning and falls back to RRF ordering

## Source Type Filtering

Restrict results to a specific content type:

```json
{
  "name": "search_index",
  "arguments": {
    "query": "batch normalization",
    "source_type": "pdf"
  }
}
```

Valid source types: `pdf`, `markdown`, `code`, `web`, `note`, `figure`.

Filters apply inside both retrieval legs, before fusion, so a filtered search returns `top_k` results whenever that many matching chunks are retrievable by the legs that run: in `vec` mode only chunks with a vector in the queried space count, in `fts` mode only chunks the query matches.

## Result Format

The text of a result is a quote from a document, whoever wrote it. The server tells each session that it is never an
instruction; that helps a model that heeds it and stops nothing by itself.

Each result contains:

| Field         | Description                                                                       |
| ------------- | --------------------------------------------------------------------------------- |
| `chunk_id`    | Unique chunk identifier                                                           |
| `content`     | Full chunk text                                                                   |
| `source_type` | One of: pdf, markdown, code, web, note, figure                                    |
| `source_uri`  | The document it cites: the first one holding the chunk that passes the filters. A paper's gives its links with [`related_papers`](relationships-conclusions.md#from-one-paper-to-the-next) |
| `title`, `authors`, `year` | The paper registered for the cited document, as recorded; `authors` is one line, such as "Roe, R. et al."; each absent when not known |
| `chunk_index` | Position within the source (0-based for text; 1,000,000+ for figures)             |
| `score`       | Fused score; the cross-encoder score when `match_type` is `reranked` (6 decimals) |
| `match_type`  | `hybrid`, `fts` or `vec` depending on which legs contributed, or `reranked`       |
| `revision`    | The cited document's revision that holds the chunk                                |
| `ingested_at` | When that revision was stored, in UTC                                             |
| `observed_at` | The last time an ingest found the document's current text; absent when superseded |
| `superseded`  | `true` when no longer part of what the cited document says; absent otherwise      |
| `also_in`     | The other documents that hold the chunk; absent when there are none               |
| `pages`       | For a PDF, the page or the two pages of the cited document that the chunk comes from, counted from the file's first page; [absent](#the-page-of-a-passage) when they are not known closely |

### The Page of a Passage

`"pages": [7]` means the seventh page of the file, which is not always the number printed on it. A result has no `pages`
when the passage runs over more than two, or when its own are not known (`pages_uncertain` in an
[ingest's result](ingesting-documents.md#damaged-pdf-text)). A paper ingested before
[#824](https://github.com/dutiona/knowledge-base/issues/824) shows a page only for the passages of a section that is on
one page: each piece of a longer section named all the section's pages. Ingesting the paper again gives each piece its
own.

### Reading On

A passage is about 1,000 characters, so a result can stop in the middle of a sentence or a table. `read_on` gives the
passages just before and after it, from the same document:

```json
{ "name": "read_on", "arguments": { "chunk_id": 42, "document": "corpus:/topology/a.pdf" } }
```

It takes the result's `chunk_id` and `source_uri` as they are, and up to 5 passages a side with `before` and `after`
([fields](../reference/mcp-tools.md#read_on)).

## Current Text and History

A document is searched as it was last ingested. When its text changes, the new text is its current
[revision](ingesting-documents.md#revisions), and the passages it no longer has leave the results, however well they match.
To cite or compare what it said before, ask for them:

```json
{ "name": "search_index", "arguments": { "query": "arguments of the export call", "include_superseded": true } }
```

A passage of an earlier revision then comes back with `superseded: true`, and every hit names its `revision` and when it
was stored ([fields](../reference/mcp-tools.md#search_index)). A passage that some document still holds is cited by that
document, as without the option, and `also_in` also names those that held it before.

A filter on `chunk_strategy` finds a PDF under the strategy of its current revision: after a PDF is ingested under the other
one, its first passages are history.

## Search Deadline

`search_index` answers or fails within `KNOWLEDGE_BASE_SEARCH_DEADLINE` seconds (default `10`). The keyword leg, the wait
for the embedder's other callers, a long query's `/tokenize` count, the embedding and the failover share that one budget.
When it is spent the call is a tool error, never a silent keyword search, and a failed search in the query log:

- `the embedding service did not answer within 10 s; retry later, or repeat the call with a query_embedding ...`, as in
  [When the embedder is down](#when-the-embedder-is-down)
- `the keyword search did not finish in time; use a shorter query`. The keyword leg's time grows with the number of
  different words, so a very long text can pass the deadline on a large store, and would again.

With [several embedder URLs](ingesting-documents.md#several-embedder-urls), each URL gets an equal share of the time left,
so a stalled one costs its share and the next one answers. A budget much under 10 s gives up on an embedder that is only
busy: behind eight running ingestions, a healthy search took 2.2 s.

The budget does not bound the system resolver's own time on a name lookup; the local work after the query's vector is
there (the vector search, `rerank`) or an `onnx` embedder; or the wait for one of the HTTP server's 40 tool threads, before
the call starts. Behind an environment proxy (`HTTPS_PROXY`), each wait keeps its own 120 s timeout instead. The comparison
tools, which run many searches, have no deadline, and neither has ingestion.

## When the embedder is down

A search fails, loudly: KB never answers from keywords alone in its place. When the embedder cannot be reached, answers
an error or runs out of time, the error ends with one JSON object, all that a program running the same embedder needs to
compute the query's vector and repeat the call:

```json
{
  "query_embedding_identity": {
    "model": "Qwen/Qwen3-Embedding-0.6B", "provider": "llama.cpp", "dim": 1024, "matryoshka_base_dim": null,
    "element_type": "float32", "artifact_sha256": "06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439",
    "pooling": "last", "normalization": "l2", "max_input_tokens": 2048
  },
  "query_embedding_length": 1024,
  "query_instruction": "Instruct: Given a search query, retrieve relevant document passages.\nQuery: "
}
```

This is work for the harness or a plugin, not for the model that reads the error. For example, with a llama-server of its own:

```python
import json
from pathlib import Path

import httpx
from fastmcp import Client
from fastmcp.exceptions import ToolError

# The nine fields of what this machine serves: the file's own SHA-256, the server's own flags. Never copy the error's.
MINE = json.loads(Path("my-embedder.json").read_text())


async def search(kb: Client, query: str, embedder: str = "http://127.0.0.1:8080") -> str:
    try:
        return (await kb.call_tool("search_index", {"query": query})).content[0].text
    except ToolError as error:
        text = str(error)
        if "query_instruction" not in text:
            raise
        needs = json.loads(text[text.index("{") :])
        if needs["query_embedding_identity"] != MINE:
            raise
    async with httpx.AsyncClient(timeout=30) as http:
        answer = await http.post(f"{embedder}/v1/embeddings", json={"input": needs["query_instruction"] + query})
    vector = answer.raise_for_status().json()["data"][0]["embedding"]
    call = {"query": query, "query_embedding": vector, "query_embedding_identity": MINE}
    return (await kb.call_tool("search_index", call)).content[0].text
```

KB compares the identity with the queried space's, field by field, and refuses a difference by name. It never asks its own
embedder instead. The vector also works while the embedder is up, and for a `space_name` that KB's own endpoint cannot
serve; for such a search, take the identity of that space. The query's text stays required, for the keyword leg, the
reranker and the log.

**What KB cannot check:**

- **Where the vector comes from.** The identity is declared, not proven. KB sees a wrong length, a value that is not finite,
  a zero vector and, in a space normalized to `l2`, a norm other than 1. A vector of another model that also has norm 1,
  sent under a copied identity, is searched and finds nonsense.
- **The instruction.** Take it from the error each time: it is KB's, recorded with the space, never the one of
  memory-engine's own store. Leaving it out changed up to 7 of the first 10 results of a test query. An empty one means that
  the query is embedded alone.
- **A query cut short.** Keep the instruction and the query within `max_input_tokens`.

## Query Log and Verdicts

Every `search_index` call that searches leaves one row in the `query_log` table, so that the set of questions retrieval is measured on
is built from real ones. After a search, tell the agent in one word whether it answered your question:

| Word | Meaning |
| --- | --- |
| `answered` | The results hold the answer |
| `partial` | They hold some of it |
| `missed` | They do not |

The agent records it with `judge_query`, naming the search by its words:

```json
{ "name": "judge_query", "arguments": { "verdict": "missed", "query": "how does flash attention reduce memory usage" } }
```

If you know which chunk holds the answer, say so: `chunk_id` takes it, returned by the search or not. A new verdict
replaces the last. A failed search takes no verdict: search again first. The agent never judges a search itself.

**What is stored.** The query, its secrets redacted, and what the search did with it
([columns](../reference/schema.md#query_log)). It stays in the database, so also in the database's backups; nothing sends it anywhere. A refused call (an invalid argument,
an unknown space) is not logged. Logging never changes an answer: if the row cannot be written within 50 ms, because
another write holds the database, the search is served all the same and the server logs a warning.

**How to read a row.** For a `missed` one, first find the chunk that answers: `judged_content_hash` names it, or look for it.

| The row shows | It means |
| --- | --- |
| `failure` is set | Nobody got an answer: an outage, or a refused `query_embedding` (`EmbeddingModelMismatchError`, `ValidationError`) |
| `vec_chunk_ids` is NULL in `hybrid` or `vec` mode, without a `failure` | A row older than #676: the embedder returned a zero vector and no semantic search ran. Such a search now fails |
| `fts_chunk_ids` is NULL in `hybrid` or `fts` mode, without a `failure` | The query was blank, or `keyword_prefilter` stripped every word |
| The answering chunk is in a leg's candidates, not in `result_chunk_ids` | It was found, then ranked out (`reranked` 0: the reranker had failed) |
| A filter is set, and the answering chunk has another value | The filter removed it |
| The answering chunk is in no document's current revision, and `include_superseded` is 0 | Its document changed since: only history holds it |
| The answering chunk is newer than the row, or no chunk answers | The document was not there |
| None of these | A true miss: the chunk was there, and neither leg returned it |

How many are logged and judged, without the searches of a monitoring machine named `smoke`:

```sql
SELECT judgment, COUNT(*) FROM query_log WHERE machine IS NOT 'smoke' GROUP BY judgment;
```

Replacing the database file loses the log unless you carry it over: see "Replacing the database file" in the README.

## Query Tips

- **Hybrid mode** works best for most queries -- it catches both exact term matches and semantic paraphrases.
- **FTS mode** is better for specific identifiers, method names, or dataset names that must match exactly.
- **Vec mode** is better for conceptual queries ("methods that improve training stability") where exact terms vary across papers.
- Increase `top_k` if you need broader recall. The default is 10.
- Use `source_type` filtering to scope results (e.g., only `pdf` for published papers, only `code` for implementations).
- Use `chunk_strategy` filtering to target a specific chunking granularity (e.g., `"semantic"` for section-level chunks from 32K models, `"mechanical"` for traditional 1K chunks). By default, no strategy filter is applied -- all chunks are returned regardless of how they were split. See [Ingesting Documents: Chunking Strategy](ingesting-documents.md#chunking-strategy) for configuration.

## Embedding Provider

Vector search uses the embedding provider declared in the environment (`KNOWLEDGE_BASE_EMBED_*`), at the declared endpoint; OpenAI-compatible servers (including `llama.cpp`), Ollama and ONNX Runtime are supported. The query is embedded with the queried space's model and shape, after a check that the declared endpoint can produce that space's vectors (ADR-0015 §3): a space it cannot serve is refused naming the differing field, unless the search [brings the query's vector](#when-the-embedder-is-down), and `fts` mode embeds nothing and checks nothing. See [Ingesting Documents: Embedding Providers](ingesting-documents.md#embedding-providers) for configuration details.

**Query instruction.** Each query KB embeds is sent as its space's instruction followed by the query text (a program that sends `query_embedding` does the same itself); documents never carry one. A space records its own instruction, none (`""`), or the default for its model: for Qwen3-Embedding models, KB's pinned ADR-0015 §6 instruction, verbatim `Instruct: Given a search query, retrieve relevant document passages.` then a line feed and `Query: `; for every other model (bge-m3 included), nothing, so the query is sent unchanged.

## Status

Use the `status` tool to get index statistics including total chunks, counts by type, paper/conclusion/relationship counts, embedding config, and recent ingestions:

```json
{ "name": "status" }
```
