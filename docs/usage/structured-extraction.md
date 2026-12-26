# Structured Extraction

## What Gets Extracted

The extraction pipeline identifies three types of structured information from paper text:

- **Methods** -- algorithms, models, and techniques (e.g., "Transformer", "ResNet-50", "Adam optimizer")
- **Datasets** -- evaluation benchmarks and training data (e.g., "ImageNet", "GLUE", "WMT14")
- **Metrics** -- quantitative results with values, units, and links to methods and datasets (e.g., accuracy = 76.3%)

Additionally, the pipeline creates **entities** -- resolved canonical names with their surface forms and chunk mentions. This enables tracking how the same method/dataset is referred to across different sections of a paper.

## Map-Reduce Architecture

Document length determines the extraction strategy:

**Short documents (<8000 total chars):** A single LLM call extracts all methods, datasets, and metrics at once.
What it returns passes the same [grounding](#grounding) as a chunk's findings.

**Long documents (>= 8000 total chars):** Three-phase map-reduce:

1. **Map** -- Each chunk is sent to the LLM independently. The prompt asks for methods (with surface_forms/aliases), datasets (with surface_forms), and metrics. Each extraction result is tagged with its source chunk_id for provenance. The map phase supports **parallel execution** via a configurable `max_workers` parameter (default 1 = sequential). When `max_workers > 1`, chunks are dispatched to a `ThreadPoolExecutor`. The effective worker count is clamped to `min(max_workers, chunk_count, 32)` — the hard cap of 32 prevents resource exhaustion on large papers. Each worker receives a pre-read LLM config snapshot to avoid thread-safety issues with SQLite connections. A chunk with fewer than 100 characters of text, image references aside (a heading, a caption, a page header), is not sent: `chunks_skipped` in the result counts them.

2. **Resolve** -- All extracted entity mentions are sorted by type and name, then sent to the LLM in calls of at most 8,000 characters of mentions, so neither the prompt nor the answer grows with the paper. Two aliases in different calls stay separate entities, unless a group of each takes the same canonical name. The resolution prompt asks the LLM to group mentions that refer to the same real-world entity, choosing the most specific/formal name as canonical; a canonical name the paper does not use is replaced with the group's first member. Entity resolution applies to **methods and datasets only**; metrics bypass resolution and are attributed to their resolved method/dataset via surface form lookup.

3. **Store** -- Resolved entities are written atomically. What an earlier extraction stored for the paper is cleared first (idempotent); [what you recorded](#manual-recording) stays. Methods and datasets are inserted into their respective tables, entity mentions are recorded with chunk provenance, and metrics are linked to their resolved method and dataset IDs.

The entire store phase is wrapped in a transaction with rollback on failure.

When a resolution call fails (a timeout, an invalid answer), the findings are still stored, with that call's aliases
unmerged, and the extraction fails: the job's status is `failed`, its `error` says how many calls failed and what was
stored, and `result.errors` holds one message per failed call. Submit the extraction again to replace them.

### Grounding

A finding is stored only when its text holds it:

- a **method or dataset** needs its name or one of its surface forms in the text, from the start of a word, whatever
  the case, spacing and punctuation ("Sigma-Delta" matches "SigmaDelta"); a name of one or two letters must be a whole
  word. The first form found there becomes its name, and only the forms found there are stored.
- a **metric** needs its value in the text, as written, as a percentage (0.95 for "95" in a text that has a "%") or
  with a k, M or B suffix. Its name may be a paraphrase, since papers often write "91% lower response times", but not a
  name from the prompt.

`ungrounded_dropped` in the result counts the findings that were dropped. Grounding removes inventions, not
misreadings: a number read under the wrong table heading is still stored.

## Parallel Extraction

Pass `max_workers` to `extract_structure_tool` to parallelize the map phase:

```json
{
  "name": "extract_structure_tool",
  "arguments": { "paper_id": 1, "confirmed": true, "max_workers": 8 }
}
```

The effective concurrency is clamped to `min(max_workers, chunk_count, 32)`. Tune based on your LLM endpoint's capacity -- Ollama's default concurrent request limit is 1, so parallelism only helps with endpoints that support concurrent inference (e.g., vLLM, TGI, or OpenAI-compatible APIs with connection pooling).

The ETA warning adjusts for the effective worker count:

```json
{
  "warning": "Extraction will take ~2min for 78 chunks (8 workers)",
  "estimated_seconds": 156,
  "chunk_count": 78,
  "max_workers": 8,
  "confirm_required": true
}
```

## ETA and Background Jobs

Before running extraction, the tool estimates processing time based on chunk count (approximately 4 seconds per chunk). With `max_workers > 1`, the wall-clock estimate is divided by the effective worker count. If the estimate exceeds 2 minutes, the tool returns a warning:

```json
{
  "warning": "Extraction will take ~5min for 78 chunks",
  "estimated_seconds": 312,
  "chunk_count": 78,
  "confirm_required": true
}
```

Call again with `confirmed: true` to submit a background job:

```json
{
  "name": "extract_structure_tool",
  "arguments": { "paper_id": 1, "confirmed": true }
}
```

The job runs on a background worker thread. Poll progress with:

```json
{ "name": "get_job_status_tool", "arguments": { "job_id": 42 } }
```

Short documents run inline (no background job).

## Manual Recording

You can record methods, datasets, and metrics manually without LLM extraction:

```json
{
  "name": "record_method_tool",
  "arguments": {
    "name": "Vision Transformer",
    "paper_id": 1,
    "description": "Applies transformer architecture to image patches"
  }
}
```

```json
{
  "name": "record_dataset_tool",
  "arguments": {
    "name": "ImageNet-1K",
    "paper_id": 1,
    "description": "1000-class image classification benchmark"
  }
}
```

```json
{
  "name": "record_metric_tool",
  "arguments": {
    "name": "top-1 accuracy",
    "value": 86.4,
    "paper_id": 1,
    "method_id": 3,
    "dataset_id": 5,
    "unit": "%"
  }
}
```

Methods and datasets upsert on `(name, paper_id)` conflict -- re-recording the same name updates the description. Metrics always insert (no upsert).

What you record is marked `source: "user"`, and extracting the paper again never deletes or rewrites it. An extraction
that finds a method or dataset you recorded keeps your description, and one that no longer finds a method or dataset your
metric refers to leaves it in place. A metric you recorded stays beside the extracted ones, even when they disagree.

## Cross-Paper Comparison

Compare metrics across papers that share datasets:

```json
{
  "name": "compare_papers_tool",
  "arguments": { "paper_ids": [1, 2, 3] }
}
```

Returns results grouped by dataset, showing each paper's metrics on that dataset. Only datasets appearing in 2+ of the requested papers are included.

## Entity Inspection

View resolved entities for a paper, including all surface forms and the chunks where each was mentioned:

```json
{
  "name": "get_entities_tool",
  "arguments": { "paper_id": 1 }
}
```

Returns a list of entities with their canonical name, type (method/dataset/metric), description, and mentions (surface_form, chunk_id, confidence).

## LLM Configuration

LLM extraction is off unless the server runs with `KNOWLEDGE_BASE_LLM=on`: until then `configure_llm_tool` and every
extraction refuse. An LLM `api_key` is an inline value or exactly `env:KNOWLEDGE_BASE_LLM_API_KEY`; any other `env:`
spec is refused, so no tool call can send another secret of the server (such as the embedder key) to a host it names.
For `openai_compat` or `anthropic_compat` the key is one token of visible ASCII: a padded, multi-line or non-ASCII
value is refused naming the field, and never echoed, instead of failing inside the HTTP client.
With it on, configure the LLM used for structured extraction:

```json
{
  "name": "configure_llm_tool",
  "arguments": {
    "provider": "ollama",
    "model": "qwen3.5:27b"
  }
}
```

Three chat API families are supported (organized by family, not vendor —
[ADR-0018](../design/adr/0018-provider-abstraction.md)):

- **`ollama`** -- native Ollama `/api/generate`. Base URL auto-detected (OLLAMA_HOST env, WSL2 gateway, or localhost:11434) when none is given; that operator endpoint is not floored. A `base_url` given to the tool keeps the SSRF floor like the other families, so a LAN or tailnet Ollama is declared with `OLLAMA_HOST` instead.
- **`openai_compat`** -- OpenAI-compatible `{base_url}/v1/chat/completions` (OpenAI, vLLM, LM Studio, OpenRouter, …). Requires `base_url`; optional `api_key`.
- **`anthropic_compat`** -- Anthropic Messages API `{base_url}/v1/messages` (`x-api-key` + `anthropic-version` headers, `system` as a top-level field, content-block responses). Requires `base_url`; **chat-only** (Anthropic has no embeddings API, so it is no embedding provider).

```json
{
  "name": "configure_llm_tool",
  "arguments": {
    "provider": "anthropic_compat",
    "base_url": "https://api.anthropic.com",
    "model": "claude-...",
    "api_key": "env:KNOWLEDGE_BASE_LLM_API_KEY"
  }
}
```

A local `openai_compat` LLM on `localhost` requires `allow_loopback_base_url: true` (the same
opt-in the embedding path uses; it is a **shared** config flag — omit it to preserve the current
setting rather than clobber the embedding side).

Configuration is saved to the database first, then an advisory connectivity probe runs. A
private/loopback `base_url` without the loopback opt-in is **hard-rejected before persisting**
(SSRF primary gate, every family); a reachable-but-down endpoint returns a warning without rolling
back the saved settings. Every request to a stored `base_url` keeps the floor again and connects to
the address it checked, so a name that later resolves to a private address is refused at use.

The API key, if provided inline, is stored as plain text in the SQLite config table (acceptable
for local use, not for network-exposed deployments). Prefer the `env:KNOWLEDGE_BASE_LLM_API_KEY` indirection, the only `env:` spec an LLM key may name —
the secret is resolved at call time and never written to the DB. A stored value that is not one token is refused
at every read, so re-run `configure_llm` if an older build accepted a padded key. No vendor SDK is added; all three
families use `httpx` directly. Streaming, tool-calling, and multi-turn are out of scope.
