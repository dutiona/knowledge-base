# MCP Tools Reference

Complete reference for the knowledge-base MCP tools: 50 tools over stdio, 6 over HTTP.

## Surfaces

- **stdio** (`knowledge-base`) serves every tool: the local and maintenance surface. It refuses to start (exit 78)
  while another KB process, the HTTP server included, holds the database's store lock.
- **HTTP** (`knowledge-base --http`) serves only `search_index`, `read_on`, `judge_query`, `related_papers`, `ingest_text` and `ingest_url`, the same tools
  with the same names and schemas. No HTTP tool takes or writes a server path, configures the server, or removes
  or replaces a document. The server refuses to start while `KNOWLEDGE_BASE_VISION` or `KNOWLEDGE_BASE_BROWSER` is
  on, logs the machine of every call, and refuses a request body over 4 MiB. Search results still name a file
  ingested over stdio, by its place in the corpus folder or by its server path (its `source_uri`): a document name no
  HTTP caller can make KB read.

Every failure of `search_index`, `read_on`, `judge_query`, `related_papers`, `ingest_text` and `ingest_url` is an MCP tool error (`isError: true`) whose text KB
wrote: a refusal gives its reason, an embedder failure gives its kind (`HTTP 503`, `ConnectError`, for a search `did not
answer within 10 s`) and never the endpoint, with "retry later" only when a retry can help. A failed ingest stored no text. Over HTTP, any other
exception reads `Error calling tool '<name>'`; its detail goes only to the server log. Every other tool reports a
failure the same way, as a tool error whose text says why; a successful result is never an `{"error": ...}` object
(a benchmark's per-space `error` entry belongs to a successful result). A failed call leaves no transaction open:
what it had not yet committed is rolled back; a step it had already committed (a paper registered before its
links job failed to queue) stays.

A document's `source_uri` names it in every result. It is an opaque identifier, never parsed as a URL:

| Ingested by | `source_uri` |
| --- | --- |
| file (`ingest`, stdio), with a [corpus folder](../usage/ingesting-documents.md#names-of-files) declared | its place in that folder, `corpus:/<theme>/<file>` |
| file (`ingest`, stdio), without one | the absolute path, `/...` |
| web page (`ingest_url`) | the URL without its `user:pass@`, [in one spelling](../usage/ingesting-documents.md#web-pages), `https://...` |
| content (`ingest_text`) | `content://<machine>/<name>` over HTTP, `content:///<name>` over stdio |

Return values are JSON strings unless noted otherwise.

## Ingest

Tools for adding content to the index.

### ingest

Ingest a file or directory into the research index.

| Parameter     | Type          | Required | Default              | Description                                                                                                                         |
| ------------- | ------------- | -------- | -------------------- | ----------------------------------------------------------------------------------------------------------------------------------- |
| `path`        | `str`         | yes      | --                   | Absolute path to a file or directory                                                                                                |
| `source_type` | `str \| None` | no       | `None` (auto-detect) | Override auto-detection. One of: `pdf`, `markdown`, `code`, `web`, `note`                                                 |
| `session_id`  | `str \| None` | no       | `None`               | Session ID for co-occurrence tracking. Directories auto-generate one; for files, pass the same ID across calls to mark co-ingestion |

**Returns (file):**

```json
{ "file": "/path/to/file.pdf", "chunks_added": 12, "chunks_skipped": 0, "passages": 12, "damaged_passages": 1 }
```

`passages` and `damaged_passages` are there for a PDF only, and `pages_uncertain` when it is not 0: see
[Damaged PDF Text](../usage/ingesting-documents.md#damaged-pdf-text). A PDF with a page file beside it also returns
`page_text`, what became of the file's pages: see
[A Page File](../usage/ingesting-documents.md#a-page-file). A PDF with a page that breaks the parser's limits, or
whose text the parser drops, also returns `unparsed_pages`: see [PDF Ingestion](../usage/ingesting-documents.md#pdf-ingestion).

A file that gives no text, a scan for example, never takes the place of stored text: every count is 0 and `warning` says
why. A new PDF of images alone stores those, for its figures, and its `warning` says so. That is no
failure, and running it again gives the same answer. In a directory, the file's entry in `details` carries the `warning`,
and `files_failed` does not count it.

`duplicate_of_paper_id` is there when every passage was stored already and another paper is registered with the same
bytes: its number. It never names the paper that the file belongs to.

A `warning` can also say that a PDF's text was stored and its extracted images were not, on a full disk for example: the
earlier images stay, and running it again puts that right.

When a file is a registered paper's, a background job finds the
[links](../usage/auto-relationships.md) between papers again.

**Returns (directory):**

```json
{
  "files_processed": 3,
  "files_failed": 0,
  "chunks_added": 42,
  "chunks_skipped": 0,
  "chunks_superseded": 0,
  "details": [
    {
      "file": "/path/to/file.pdf", "chunks_added": 12, "chunks_skipped": 0, "revision": 1, "chunks_superseded": 0,
      "passages": 12, "damaged_passages": 1
    }
  ]
}
```

Uses content-hash deduplication -- unchanged chunks are skipped. A file whose text changed becomes its document's current
[revision](../usage/ingesting-documents.md#revisions), and the earlier one is kept as history. A file is stored in one transaction: one that fails
stores nothing of itself, and a directory ingest stops at the first such file, keeping the files stored before it.
A PDF the parser cannot read, or that breaks its memory or time limit, does not stop the directory, nor does a text
file that holds NUL bytes (a binary file, or UTF-16): it is listed in `details` with an `error` and counted in
`files_failed`.

### reingest

Re-ingest a previously ingested file: replace the passages that changed. A passage the file still has keeps its id, so
conclusions keep their evidence; one it lost is deleted with the document's history, unless another document holds it. Figures extracted from a PDF
stay only while the file is unchanged. See [Re-Ingestion](../usage/ingesting-documents.md#re-ingestion).

| Parameter     | Type          | Required | Default              | Description                                                                         |
| ------------- | ------------- | -------- | -------------------- | ----------------------------------------------------------------------------------- |
| `path`        | `str`         | yes      | --                   | Absolute path to the file to re-ingest                                              |
| `source_type` | `str \| None` | no       | `None` (auto-detect) | Override auto-detection. One of: `pdf`, `markdown`, `code`, `web`, `note` |
| `session_id`  | `str \| None` | no       | `None`               | Optional session ID for co-occurrence tracking                                      |

**Returns:**

```json
{ "file": "/path/to/file.pdf", "chunks_deleted": 8, "chunks_added": 12, "passages": 20, "damaged_passages": 1 }
```

An unchanged file reports 0 deleted and 0 added. So does a file that gives no text, or less than half of the letters and digits of
the document's current text: nothing changes, the document keeps its text, history and images, and `warning` says so. When
the shorter text is right, `knowledge-base-ingest reingest --allow-less-text` replaces it; the tool has no such option. `passages`, `damaged_passages`, `page_text` and `unparsed_pages` are
`ingest`'s, for a PDF only.

### ingest_url

Ingest a web page by URL. Fetches the page, extracts main content, and indexes it. Served over stdio and HTTP; over
HTTP it stores the page's text only (no rendering, no figures).

Redirects are followed. Every hop keeps the SSRF floor and connects to the address it checked, so a redirect into a
private, loopback, tailnet or host-owned address (`KNOWLEDGE_BASE_HOST_ADDRESSES`) fails the call before anything is
sent there.

The fetch keeps three operator limits (see [Ingesting Documents](../usage/ingesting-documents.md#web-pages)); past
one, the call fails with one of these texts and stores nothing:

- `Failed to fetch <url>: the response is over the <n>-byte cap (KNOWLEDGE_BASE_FETCH_MAX_BYTES)`
- `Failed to fetch <url>: more than <n> redirects (KNOWLEDGE_BASE_FETCH_MAX_REDIRECTS)`
- `Failed to fetch <url>: not done within the <n> s deadline (KNOWLEDGE_BASE_FETCH_DEADLINE)`
- `Failed to fetch <url>: unsupported Content-Encoding '<value>'`

While the operator [holds back new texts](../usage/ingesting-documents.md#holding-back-new-texts), the call fails and
fetches nothing.

Ingest deletes no text. A page whose text is that of its current revision is skipped; any other text becomes its current
[revision](../usage/ingesting-documents.md#revisions), unless it has less than half of the letters and digits of the
stored one: then nothing changes, its figures included, and `warning` says so, since such a page is often a login or
consent form. `allow_less_text` lets it in. Failures are tool errors (see Surfaces), and leave the current revision in
place.
Token-shaped secrets and URL passwords are stored as `[REDACTED:<rule>]`, and the page is stored under its URL without
its userinfo (see [Redaction](../usage/ingesting-documents.md#redaction)), in [one spelling](../usage/ingesting-documents.md#web-pages).
`source_uri` is that name; when the page also stands under other spellings, `warning` names them.

| Parameter         | Type          | Required | Default | Description                                                      |
| ----------------- | ------------- | -------- | ------- | ---------------------------------------------------------------- |
| `url`             | `str`         | yes      | --      | The URL to fetch and ingest                                      |
| `session_id`      | `str \| None` | no       | `None`  | Optional session ID for co-occurrence tracking                   |
| `allow_less_text` | `bool`        | no       | `False` | Take the page's text even when it is less than half of the stored one |

**Returns:** `words` counts the text taken from the page: a few dozen where an article was expected are a login or
consent form, or a notice.

```json
{
  "url": "https://example.com/page",
  "source_uri": "https://example.com/page",
  "source_type": "web",
  "browser_rendered": false,
  "figures_extracted": 0,
  "figures_failed": 0,
  "words": 640,
  "chunks_added": 5,
  "chunks_skipped": 0,
  "revision": 2,
  "chunks_superseded": 4,
  "title": "Example Page Title"
}
```

A page that gives no text keeps the text stored from it earlier, and `warning` says so. It also counts
the broken characters (`�`) of the text, most often those of a page that names no character set, or a wrong one.

A `warning` also says when the text taken from an HTML page has fewer than half the words that a plainer reading of it finds, when
that finds 200 or more. The others can be readers' comments and lists around the text, or a part of the text: the reader keeps one block of a page, and some
pages hold each section in a block of its own. Compare the stored text with the page; `ingest_text` takes a text that you
pass in.

Falls back to browser rendering (if configured) when trafilatura extracts insufficient content (< 200 chars). When browser rendering is active, figures may also be extracted from a viewport screenshot. `figures_failed` counts the images that could not be downloaded, captured or described; the [figures stored for them](../usage/ingesting-documents.md#figures-of-a-page-ingested-again) stay.

### ingest_text

Ingest a text or markdown document passed in by the caller, under a name search results cite. Served over stdio and
HTTP.

| Parameter | Type  | Required | Default | Description                                                                         |
| --------- | ----- | -------- | ------- | ----------------------------------------------------------------------------------- |
| `name`    | `str` | yes      | --      | The document's name, for example `notes/attention.md`: an opaque label, never a path |
| `content` | `str` | yes      | --      | The text or markdown to store                                                        |

Token-shaped secrets and URL passwords in `content` are stored as `[REDACTED:<rule>]` (see
[Redaction](../usage/ingesting-documents.md#redaction)).

The document is stored with `source_type` `markdown` and `source_uri` `content://<machine>/<name>`, the machine being
the caller's token's (`content:///<name>` over stdio). A `name` is stripped and must hold 1 to 255 characters, with no
control, format or surrogate characters and no line or paragraph separators, and must not start with `/`.

Ingest deletes no text. Text identical to the document's current revision is skipped. Any other text under the same name
becomes the document's current [revision](../usage/ingesting-documents.md#revisions): searches then return only that one,
and the earlier ones come back with `include_superseded=true`. Each ingest under a name is the whole document, so give a
part or an unrelated text its own name. Chunks are fixed 1000-character windows, so one edit shifts every later window. No
tool removes a content document yet.

While the operator [holds back new texts](../usage/ingesting-documents.md#holding-back-new-texts), the call fails and
stores nothing.

**Request** (MCP `tools/call`):

```json
{
  "jsonrpc": "2.0",
  "id": 1,
  "method": "tools/call",
  "params": { "name": "ingest_text", "arguments": { "name": "notes/attention.md", "content": "# Attention\n\n..." } }
}
```

**Returns:**

```json
{
  "source_uri": "content://laptop/notes/attention.md",
  "source_type": "markdown",
  "chunks_added": 3,
  "chunks_skipped": 0,
  "revision": 1,
  "chunks_superseded": 0
}
```

`revision` is the document's current one, and `chunks_superseded` how many passages of the one before it no longer has.

Failures are tool errors (`isError: true`): a refused name or empty content, an embedder failure ("the embedding
service failed (HTTP 503); nothing was stored, retry later"), or a lost race with a concurrent ingest of the same
passages. A failed call stored nothing and leaves the current revision in place.

### co_occurrence

Find document pairs that were ingested together in the same session. Co-ingestion is a behavioral signal: documents ingested together share research context at ingestion time, complementing embedding similarity.

| Parameter      | Type  | Required | Default | Description                                         |
| -------------- | ----- | -------- | ------- | --------------------------------------------------- |
| `min_sessions` | `int` | no       | `1`     | Minimum number of shared sessions to include a pair |

**Returns:**

```json
[
  {
    "source_uri_a": "/path/to/paper1.pdf",
    "source_uri_b": "/path/to/paper2.pdf",
    "co_sessions": 3
  }
]
```

Pairs are ordered by `co_sessions` descending. URIs are alphabetically ordered within each pair.

---

## Search

Tools for querying the index.

### search_index

Search the research index using hybrid semantic + keyword search. Served over stdio and HTTP. Failures are tool
errors (see Surfaces). While the embedder is down, a search fails unless the call brings the query's vector; it never
turns into a keyword search, which stays yours to ask for with `mode="fts"`. When the call runs the FTS leg
(`fts` or `hybrid` mode, a query with terms), a missing full-text index fails it with "the full-text index is unusable",
and a query so long that the leg passes the [search deadline](../usage/searching.md#search-deadline) with "the keyword
search did not finish in time; use a shorter query".

| Parameter        | Type          | Required | Default    | Description                                                                  |
| ---------------- | ------------- | -------- | ---------- | ---------------------------------------------------------------------------- |
| `query`          | `str`         | yes      | --         | Natural language search query; its words are matched as plain terms (FTS5 operators have no special meaning) |
| `top_k`          | `int`         | no       | `10`       | Number of results to return                                                  |
| `source_type`    | `str \| None` | no       | `None`     | Filter results by type (`pdf`, `markdown`, `code`, `web`, `note`, `figure`)  |
| `mode`           | `str`         | no       | `"hybrid"` | Search mode: `hybrid`, `fts` (keyword only), `vec` (semantic only)           |
| `keyword_prefilter` | `bool`     | no       | `false`    | Match FTS on at most 5 intent keywords extracted from the query, with stopwords and filler stripped, instead of every word of the query |
| `chunk_strategy` | `str \| None` | no       | `None`     | Filter by chunking strategy (`mechanical` or `semantic`). None returns all.  |
| `space_name`     | `str \| None` | no       | `None`     | Search a specific embedding space instead of the active one; one the declared endpoint cannot serve is refused naming the field, unless the call brings the query's vector. |
| `rerank`         | `bool`        | no       | `false`    | Enable cross-encoder reranking. Needs the reranker installed on the server; without it, results come back in fused order (`match_type` is not `reranked`). |
| `query_embedding` | `list[float] \| None` | no | `None`     | The query's vector, computed by a program that ran the queried space's own embedder; searched instead of asking the server's. Never made up. Refused in `fts` mode, for a length that embedder does not return, for a value that is not finite, for a zero vector and, in a space normalized to `l2`, for a norm other than 1. See [When the embedder is down](../usage/searching.md#when-the-embedder-is-down). |
| `query_embedding_identity` | `dict \| None` | with `query_embedding` | `None` | The ADR-0015 identity of the embedder that made it: `model`, `provider`, `dim`, `matryoshka_base_dim`, `element_type`, `artifact_sha256`, `pooling`, `normalization`, `max_input_tokens`. A field that differs from the queried space's is refused by name; one left out equals only null. |
| `include_superseded` | `bool`    | no       | `false`    | Also return the text a document held before it changed, marked `superseded: true`. See [Current text and history](../usage/searching.md#current-text-and-history). |

**Returns:** Array of result objects:

```json
[
  {
    "chunk_id": 42,
    "content": "The transformer architecture...",
    "source_type": "pdf",
    "source_uri": "/path/to/paper.pdf",
    "title": "On Borders",
    "authors": "Roe, R. et al.",
    "year": 2002,
    "chunk_index": 3,
    "score": 0.891234,
    "match_type": "hybrid",
    "revision": 2,
    "ingested_at": "2026-12-20 08:31:07",
    "observed_at": "2026-12-27 21:02:44",
    "also_in": ["/path/to/draft.pdf"],
    "pages": [3]
  }
]
```

A passage is returned once, cited by the first document holding it that passes the filters. `also_in` names the other
documents that hold it, and is absent when there are none. Both filters must hold for one document. `pages` are the
cited PDF's, and are absent when [they are not known closely](../usage/searching.md#the-page-of-a-passage), as for many
passages of a paper ingested before [#824](https://github.com/dutiona/knowledge-base/issues/824), until it is ingested
again.

`title`, `authors` and `year` are those of the paper registered for the cited file: a preprint and its published version
each name their own. `authors` is a line to cite by, with the names as recorded: one, two joined by "and", or the first
and "et al.". What the record does not know is absent. A result from a document that is no registered paper has none of the
three.

`revision` is the cited document's revision that holds the passage: a number that counts for that document only, and can
be zero or negative after two names became one. `ingested_at` is when the passage's row was stored: the publication of
its revision, or a figure's extraction. `observed_at` is the last time an ingest found the document's current text. A
passage that only earlier revisions hold comes back with `include_superseded` alone: it has `superseded: true` and no
`observed_at`. All times are in UTC. `year` is the year on the paper's record; KB stores no other
date of publication.

`match_type` is one of `fts`, `vec`, or `hybrid`. Hybrid mode combines BM25 and cosine similarity via {term}`Reciprocal Rank Fusion (RRF)`.

Every call that searches leaves one row in the [query log](../usage/searching.md#query-log-and-verdicts).

### read_on

Read on from a search result: the passages just before and after it in its own document. A lookup of stored text: it
embeds nothing, calls no service and leaves no row in the query log. Served over stdio and HTTP.

| Parameter  | Type  | Required | Default | Description                                                                  |
| ---------- | ----- | -------- | ------- | ---------------------------------------------------------------------------- |
| `chunk_id` | `int` | yes      | --      | The result's `chunk_id`, or that of a passage this tool gave                 |
| `document` | `str` | yes      | --      | The result's `source_uri`, as given: a passage can stand in several documents |
| `before`   | `int` | no       | `1`     | How many passages before it, 0 to 5                                          |
| `after`    | `int` | no       | `1`     | How many passages after it, 0 to 5                                           |

**Returns:**

```json
{
  "document": "corpus:/topology/a.pdf",
  "revision": 2,
  "before": [{ "chunk_id": 41, "chunk_index": 2, "content": "...", "pages": [3] }],
  "after": [{ "chunk_id": 43, "chunk_index": 4, "content": "...", "pages": [3, 4] }],
  "more_before": 2,
  "more_after": 0
}
```

- `before` and `after` are in the document's order, without the passage asked about. Neighbours can repeat a few lines of
  each other, because the text is cut with an overlap.
- `more_before` and `more_after` count the passages left beyond those given: 0 is the document's beginning or end.
- The text is the document's current one. When `revision` is not the result's, the document changed since the search.
- `chunk_index` can skip a number: a text that a document holds twice is stored once.
- `pages` are as in a [search result](#search_index). Figures are left out.

A passage that the document's current text does not hold is an error: a superseded one, a figure, another document's. The
name is compared with the stored ones as it is, and the error does not repeat it.

### judge_query

Record the user's one-word verdict on a search. Served over stdio and HTTP. The agent calls it when the user gives the
verdict, never on its own judgment. The verdict lands on the calling machine's latest search with the same words (ASCII
case and outer blanks aside) and replaces an earlier one. A failed search takes none.

| Parameter  | Type          | Required | Default | Description                                                              |
| ---------- | ------------- | -------- | ------- | ------------------------------------------------------------------------ |
| `verdict`  | `str`         | yes      | --      | `answered`, `partial` or `missed`                                        |
| `query`    | `str`         | yes      | --      | The exact query passed to `search_index`                                 |
| `chunk_id` | `int \| None` | no       | `None`  | The chunk that holds the answer, returned by the search or not, when the user names it |

**Returns:** the verdict, the query as stored (redacted) and when it was searched:

```json
{ "judged": "partial", "query": "flash attention memory", "searched_at": "2026-12-28 09:14:02" }
```

### status

Get index statistics: chunk counts by type, recent ingestions, DB size.

| Parameter | Type | Required | Default | Description |
| --------- | ---- | -------- | ------- | ----------- |
| _(none)_  | --   | --       | --      | --          |

**Returns:**

```json
{
  "total_chunks": 1500,
  "by_type": { "pdf": 800, "markdown": 400, "code": 300 },
  "papers": 25,
  "conclusions": 12,
  "relationships": 30,
  "methods": 40,
  "datasets": 15,
  "metrics": 60,
  "prediction_errors": 3,
  "jobs": { "completed": 5, "pending": 1 },
  "embed_config": { "model": "bge-m3", "dim": 1024 },
  "recent_ingestions": [],
  "db_size_mb": 42.5,
  "db_path": "/home/user/.local/share/knowledge-base/knowledge.db"
}
```

`total_chunks` counts every stored text, those of superseded revisions included. `by_type` and `recent_ingestions` count
what documents say now, so they can add up to less; a passage counts under each source type it is held as, so `by_type`
can also add up to more.

---

## Papers

Tools for managing paper metadata and relationships.

### register_paper_tool

Register a research paper. Optionally link to already-ingested chunks via `source_uri`.

| Parameter          | Type                | Required | Default | Description                                                      |
| ------------------ | ------------------- | -------- | ------- | ---------------------------------------------------------------- |
| `title`            | `str`               | yes      | --      | Paper title                                                      |
| `authors`          | `list[str] \| None` | no       | `None`  | List of author names                                             |
| `year`             | `int \| None`       | no       | `None`  | Publication year                                                 |
| `venue`            | `str \| None`       | no       | `None`  | Conference or journal name                                       |
| `doi`              | `str \| None`       | no       | `None`  | Digital Object Identifier                                        |
| `bibtex`           | `str \| None`       | no       | `None`  | Raw BibTeX entry, stored redacted for export                     |
| `source_uri`       | `str \| None`       | no       | `None`  | An already-ingested file, by its path or by the `source_uri` that results cite: links its chunks to this paper |
| `skip_links`       | `bool`              | no       | `False` | If true, skip the job that links papers (for bulk imports; run `knowledge-base-ingest link-papers` after them) |

**Returns:**

```json
{ "paper_id": 1 }
```

When `source_uri` is provided and `skip_links` is false (default), an `auto_relate` background job is automatically scheduled. It finds the [citations](../usage/relationships-conclusions.md#citations) between all stored papers, and each one's [closest papers](../usage/auto-relationships.md).

To register many papers at once, use
[`knowledge-base-ingest register-papers`](../usage/ingesting-documents.md#registering-papers-from-a-list).

Registering the same file again makes a second record. To correct the record of a registered paper, use
[`knowledge-base-ingest correct-papers`](../usage/ingesting-documents.md#correcting-a-papers-record).

### get_paper_tool

Retrieve paper metadata, related chunks, and relationships. At least one lookup parameter must be provided.

| Parameter       | Type          | Required | Default | Description                     |
| --------------- | ------------- | -------- | ------- | ------------------------------- |
| `paper_id`      | `int \| None` | no       | `None`  | Lookup by paper ID              |
| `title_pattern` | `str \| None` | no       | `None`  | Lookup by title substring match |
| `doi`           | `str \| None` | no       | `None`  | Lookup by DOI                   |

**Returns:** Paper metadata dict with linked chunks and relationships.

### add_relationship_tool

Add a typed relationship between two papers. Upserts on conflict (same source, target, and type).

| Parameter           | Type          | Required | Default | Description                                                                                  |
| ------------------- | ------------- | -------- | ------- | -------------------------------------------------------------------------------------------- |
| `source_paper_id`   | `int`         | yes      | --      | ID of the source paper                                                                       |
| `target_paper_id`   | `int`         | yes      | --      | ID of the target paper                                                                       |
| `relation_type`     | `str`         | yes      | --      | One of: `extends`, `contradicts`, `replicates`, `cites`, `compares`, `applies`, `implements` |
| `confidence`        | `float`       | no       | `1.0`   | Confidence score 0.0--1.0                                                                    |
| `evidence_chunk_id` | `int \| None` | no       | `None`  | Chunk ID containing evidence for this relationship                                           |

**Returns:**

```json
{ "source_paper_id": 1, "target_paper_id": 2, "relation_type": "extends", "confidence": 0.9 }
```

### get_relationships_tool

Get relationships for a paper.

| Parameter       | Type          | Required | Default  | Description                                                                                           |
| --------------- | ------------- | -------- | -------- | ----------------------------------------------------------------------------------------------------- |
| `paper_id`      | `int`         | yes      | --       | Paper ID to query relationships for                                                                   |
| `relation_type` | `str \| None` | no       | `None`   | Filter by type (`extends`, `contradicts`, `replicates`, `cites`, `compares`, `applies`, `implements`) |
| `direction`     | `str`         | no       | `"both"` | `outgoing`, `incoming`, or `both`                                                                     |

**Returns:** Array of relationship objects.

### related_papers

List the stored papers linked to one paper, by the name search results give it. A lookup of stored
[links](../usage/relationships-conclusions.md): it embeds nothing and calls no service. Served over HTTP too.

| Parameter  | Type  | Required | Default | Description                                                                                       |
| ---------- | ----- | -------- | ------- | ------------------------------------------------------------------------------------------------- |
| `document` | `str` | yes      | --      | The paper's document name: a search result's `source_uri`, or the `document` of a paper listed here |

**Returns:**

```json
{
  "paper": { "title": "Cells and Complexes", "year": 2009, "document": "corpus:/topology/a.pdf" },
  "cites": [
    { "title": "On Borders", "year": 2002, "document": "corpus:/topology/b.pdf", "passage": "…[4] R. Roe. On Borders. 2002. In…" }
  ],
  "cited_by": [],
  "closest_in_its_folder": [{ "title": "Meshes", "year": 2021, "document": "corpus:/topology/c.pdf", "closeness": 0.79 }],
  "closest_in_other_folders": [],
  "not_shown": { "cites": 35 },
  "note": "..."
}
```

- `cites` and `cited_by`: the [citations](../usage/relationships-conclusions.md#citations) between stored papers, newest
  first. `passage` quotes the citing paper around the cited title, or its DOI, with 150 characters on each side. It is
  `null` when the link has no evidence, or when that passage left the paper's text or does not hold the whole title or DOI.
- `closest_in_its_folder` and `closest_in_other_folders`: its [closest papers](../usage/auto-relationships.md), nearest
  first: papers close in meaning as whole texts, and nothing more.
- `document` is the name of a paper's primary file, and any name of a paper finds it. It is `null` for a paper without a
  file, whose links cannot be asked for.
- A list holds at most 20 papers. `not_shown` says how many were left out of which list, and is absent when none was.
- `warning` is there when no closest paper is stored: the [pass](../usage/auto-relationships.md#when-it-runs) may not
  have run yet, or the paper has no usable text.

A name that is no registered paper's is an error. The name is compared with the stored ones as it is: no path is resolved
or opened, and the error does not repeat it.

### export_bibtex_tool

Export papers as BibTeX for Typst citation workflow.

| Parameter       | Type                | Required | Default | Description                                                 |
| --------------- | ------------------- | -------- | ------- | ----------------------------------------------------------- |
| `paper_ids`     | `list[int] \| None` | no       | `None`  | Export specific papers by ID                                |
| `title_pattern` | `str \| None`       | no       | `None`  | Export papers matching title substring                      |
| `output_path`   | `str \| None`       | no       | `None`  | File path to write `.bib` file (returns content if omitted) |

`output_path` must have a `.bib` or `.bibtex` extension and resolve under the user's home directory or current working directory.

**Returns (no output_path):**

```json
{ "bibtex": "@article{...}\n", "entries": 3 }
```

**Returns (with output_path):**

```json
{ "written_to": "/home/user/refs.bib", "entries": 3 }
```

### sync_bibtex_tool

Append only new papers to an existing `.bib` file, skipping duplicates.

| Parameter       | Type                | Required | Default | Description                                           |
| --------------- | ------------------- | -------- | ------- | ----------------------------------------------------- |
| `output_path`   | `str`               | yes      | --      | Path to the `.bib` file (created if it doesn't exist) |
| `paper_ids`     | `list[int] \| None` | no       | `None`  | Sync specific papers by ID                            |
| `title_pattern` | `str \| None`       | no       | `None`  | Sync papers matching title substring                  |

**Returns:**

```json
{ "synced": 2, "skipped": 5, "output_path": "/home/user/refs.bib" }
```

### suggest_relationships_tool

Suggest citation relationships by matching DOIs, title words, and author+year in paper text.

| Parameter  | Type  | Required | Default | Description                                 |
| ---------- | ----- | -------- | ------- | ------------------------------------------- |
| `paper_id` | `int` | yes      | --      | Paper ID to analyze for citation references |

**Returns:** Object with `suggestions` (candidate relationships with confidence scores) and `unmatched` (DOIs found in text that don't match any registered paper).

### scan_relationships

Make the links between stored papers again: the [citations](../usage/relationships-conclusions.md#citations), and each
paper's [closest papers](../usage/auto-relationships.md). Queues one background job, which covers all papers whatever
paper is given.

| Parameter  | Type          | Required | Default | Description                                               |
| ---------- | ------------- | -------- | ------- | --------------------------------------------------------- |
| `paper_id` | `int \| None` | no       | `None`  | The paper to file the job under; the first one if omitted |

**Returns:**

```json
{ "job_id": 42 }
```

An unknown paper, or a store without papers, is an error.

### relocate_paper_tool

Update a paper's filesystem path after moving/renaming the file. Updates all internal references so lookups continue to work.

| Parameter  | Type  | Required | Default | Description                       |
| ---------- | ----- | -------- | ------- | --------------------------------- |
| `paper_id` | `int` | yes      | --      | The paper to update               |
| `new_path` | `str` | yes      | --      | The new absolute path to the file, inside the corpus folder if one is declared |

**Returns:** Confirmation dict with updated path info.

### get_paper_paths_tool

List all registered filesystem paths for a paper.

| Parameter  | Type  | Required | Default | Description          |
| ---------- | ----- | -------- | ------- | -------------------- |
| `paper_id` | `int` | yes      | --      | The paper to look up |

**Returns:** Array of path records with `path`, `is_primary`, and `content_hash`.

---

## Conclusions

Tools for recording and querying evidence-chained analytical conclusions.

### record_conclusion_tool

Record an analytical conclusion with evidence links to source chunks.

| Parameter          | Type                | Required | Default | Description                                 |
| ------------------ | ------------------- | -------- | ------- | ------------------------------------------- |
| `claim`            | `str`               | yes      | --      | The conclusion claim text                   |
| `confidence`       | `float`             | no       | `1.0`   | Confidence score 0.0--1.0                   |
| `source_chunk_ids` | `list[int] \| None` | no       | `None`  | List of chunk IDs serving as evidence       |
| `session_context`  | `str \| None`       | no       | `None`  | Context about why this conclusion was drawn |

**Returns:**

```json
{ "conclusion_id": 1 }
```

### get_conclusions_tool

Search conclusions by keyword and confidence threshold.

| Parameter            | Type          | Required | Default | Description                                   |
| -------------------- | ------------- | -------- | ------- | --------------------------------------------- |
| `keyword`            | `str \| None` | no       | `None`  | Search term for claim text                    |
| `min_confidence`     | `float`       | no       | `0.0`   | Minimum confidence threshold                  |
| `include_superseded` | `bool`        | no       | `False` | Include superseded and withdrawn conclusions  |

**Returns:** Array of conclusion objects with `id`, `claim`, `confidence`, `source_chunk_ids`, `session_context`, `created_at`, `superseded_by`, `withdrawn` (every chunk it cites is deleted), and `source_chunks`.

### supersede_conclusion_tool

Supersede an old conclusion with a new one, maintaining the {term}`supersession` chain.

| Parameter           | Type                | Required | Default | Description                             |
| ------------------- | ------------------- | -------- | ------- | --------------------------------------- |
| `old_conclusion_id` | `int`               | yes      | --      | ID of the conclusion to supersede       |
| `new_claim`         | `str`               | yes      | --      | The updated conclusion claim            |
| `confidence`        | `float`             | no       | `1.0`   | Confidence score for the new conclusion |
| `source_chunk_ids`  | `list[int] \| None` | no       | `None`  | Updated evidence chunk IDs              |
| `session_context`   | `str \| None`       | no       | `None`  | Context for why the conclusion changed  |

**Returns:**

```json
{ "old_conclusion_id": 1, "new_conclusion_id": 2 }
```

### get_conclusion_chain_tool

Follow the {term}`supersession` chain for a conclusion (oldest to newest).

| Parameter       | Type  | Required | Default | Description                    |
| --------------- | ----- | -------- | ------- | ------------------------------ |
| `conclusion_id` | `int` | yes      | --      | Any conclusion ID in the chain |

**Returns:** Ordered array of conclusion objects from oldest to newest in the chain, with the fields of `get_conclusions_tool` but `source_chunks`.

---

## Extraction

Tools for structured extraction of methods, datasets, metrics, and entities from papers.

### record_method_tool

Record a method used in a paper. Upserts on conflict (same name + paper).

| Parameter     | Type          | Required | Default | Description                                   |
| ------------- | ------------- | -------- | ------- | --------------------------------------------- |
| `name`        | `str`         | yes      | --      | Method name (e.g. `Transformer`, `ResNet-50`) |
| `paper_id`    | `int`         | yes      | --      | Paper that uses this method                   |
| `description` | `str \| None` | no       | `None`  | Brief description of the method               |

**Returns:**

```json
{ "method_id": 1 }
```

### record_dataset_tool

Record a dataset used in a paper. Upserts on conflict (same name + paper).

| Parameter     | Type          | Required | Default | Description                            |
| ------------- | ------------- | -------- | ------- | -------------------------------------- |
| `name`        | `str`         | yes      | --      | Dataset name (e.g. `ImageNet`, `GLUE`) |
| `paper_id`    | `int`         | yes      | --      | Paper that uses this dataset           |
| `description` | `str \| None` | no       | `None`  | Brief description of the dataset       |

**Returns:**

```json
{ "dataset_id": 1 }
```

### record_metric_tool

Record a metric value from a paper.

| Parameter    | Type          | Required | Default | Description                                 |
| ------------ | ------------- | -------- | ------- | ------------------------------------------- |
| `name`       | `str`         | yes      | --      | Metric name (e.g. `accuracy`, `F1`, `BLEU`) |
| `value`      | `float`       | yes      | --      | Numeric value of the metric                 |
| `paper_id`   | `int`         | yes      | --      | Paper reporting this metric                 |
| `method_id`  | `int \| None` | no       | `None`  | Method that achieved this metric            |
| `dataset_id` | `int \| None` | no       | `None`  | Dataset the metric was measured on          |
| `unit`       | `str \| None` | no       | `None`  | Unit of measurement (e.g. `%`, `ms`)        |

**Returns:**

```json
{ "metric_id": 1 }
```

### compare_papers_tool

Compare metrics across papers on shared datasets. Shows side-by-side results for papers that report metrics on the same datasets.

| Parameter   | Type        | Required | Default | Description                     |
| ----------- | ----------- | -------- | ------- | ------------------------------- |
| `paper_ids` | `list[int]` | yes      | --      | List of 2+ paper IDs to compare |

**Returns:** Object keyed by dataset name, with metric comparisons across papers.

### extract_structure_tool

Extract methods, datasets, and metrics from a paper using LLM ({term}`map-reduce extraction`).

For short papers, runs inline. For long papers (>2 min estimated), returns a warning with ETA -- call again with `confirmed=True` to queue a background job.

| Parameter     | Type   | Required | Default | Description                                                                  |
| ------------- | ------ | -------- | ------- | ---------------------------------------------------------------------------- |
| `paper_id`    | `int`  | yes      | --      | Paper ID to extract structure from                                           |
| `confirmed`   | `bool` | no       | `False` | Set `True` to skip the ETA warning for long documents                        |
| `max_workers` | `int`  | no       | `1`     | Concurrent LLM calls for a long document, as many as your server can take    |

**Returns (short document):** Extraction results inline. A failed inline extraction raises a `ToolError` whose JSON
carries the failure class and, for an HTTP failure, its status (`LLM extraction failed: HTTPStatusError (HTTP 503)`);
it never carries the endpoint's URL or an httpx error's own text.

**Returns (long document, not confirmed):**

```json
{
  "warning": "Extraction will take ~5min for 30 chunks",
  "estimated_seconds": 300,
  "chunk_count": 30,
  "confirm_required": true
}
```

**Returns (long document, confirmed):**

```json
{
  "deferred": true,
  "job_id": 1,
  "status": "pending",
  "message": "Use get_job_status(job_id) to poll progress."
}
```

### get_entities_tool

List resolved entities for a paper with their {term}`surface form`s and chunk mentions.

| Parameter  | Type  | Required | Default | Description                  |
| ---------- | ----- | -------- | ------- | ---------------------------- |
| `paper_id` | `int` | yes      | --      | Paper ID to get entities for |

**Returns:** Array of entity objects with `canonical_name`, `type`, `description`, and `mentions` (each with `surface_form`, `chunk_id`, `confidence`).

---

## Figures

Tools for vision-based figure extraction from PDFs.

### extract_figures_tool

Extract figures from a paper's PDF using a vision model. Renders candidate pages as images, sends them to the configured vision model, and stores figure descriptions as searchable `figure` chunks. Refuses, and queues nothing, unless the server runs with `KNOWLEDGE_BASE_VISION=on`.

Always queues a background job (figure extraction involves PDF rendering + vision API calls). Returns an ETA warning first; call with `confirmed=True` to submit the job.

| Parameter   | Type                | Required | Default | Description                                               |
| ----------- | ------------------- | -------- | ------- | --------------------------------------------------------- |
| `paper_id`  | `int`               | yes      | --      | Paper ID                                                  |
| `pages`     | `list[int] \| None` | no       | `None`  | 1-based page numbers to process (auto-detects if omitted) |
| `confirmed` | `bool`              | no       | `False` | Skip ETA warning for long documents                       |

Pages are **1-based** in the API (converted to 0-based internally). Auto-detection uses a heuristic filter that checks for embedded images, vector drawings, low text density, and caption cues.

**Returns (not confirmed, >2 min):**

```json
{
  "confirm_required": true,
  "estimated_seconds": 180,
  "candidate_pages": 12
}
```

**Returns (confirmed):**

```json
{
  "deferred": true,
  "job_id": 1,
  "status": "pending",
  "message": "Use get_job_status(job_id) to poll progress."
}
```

---

## Configuration

Tools for configuring embedding models, LLM providers, vision models, and browser rendering.

### embed_config

Get current embedding model configuration (model name and dimension).

| Parameter | Type | Required | Default | Description |
| --------- | ---- | -------- | ------- | ----------- |
| _(none)_  | --   | --       | --      | --          |

**Returns:**

```json
{ "model": "bge-m3", "dim": 1024 }
```

### configure_chunking

Configure the chunking strategy for PDF ingestion.

| Parameter  | Type          | Required | Default | Description                                                                      |
| ---------- | ------------- | -------- | ------- | -------------------------------------------------------------------------------- |
| `strategy` | `str \| None` | no       | `None`  | `mechanical` (8K, fixed-size) or `semantic` (32K, section-level). Omit to query. |

With no arguments, returns the current strategy. Non-PDF content always uses mechanical chunking regardless of this setting.

**Returns:**

```json
{ "chunk_strategy": "mechanical" }
```

### configure_llm_tool

Configure the LLM used for structured extraction. Runs a connectivity test after saving. Refuses unless the server runs with `KNOWLEDGE_BASE_LLM=on`; `api_key` is an inline value or exactly `env:KNOWLEDGE_BASE_LLM_API_KEY`; a key for an HTTP family is one Bearer token of visible ASCII, refused naming the field otherwise.

| Parameter                 | Type           | Required | Default         | Description                                                                                       |
| ------------------------- | -------------- | -------- | --------------- | ------------------------------------------------------------------------------------------------- |
| `provider`                | `str`          | no       | `"ollama"`      | `ollama` (native API), `openai_compat` or `anthropic_compat`                                      |
| `base_url`                | `str \| None`  | no       | `None`          | Base URL (e.g. `https://llm.example.test`). Required for `openai_compat` and `anthropic_compat`   |
| `model`                   | `str`          | no       | `"qwen3.5:27b"` | Model name                                                                                        |
| `api_key`                 | `str \| None`  | no       | `None`          | Optional API key for authenticated endpoints                                                      |
| `allow_loopback_base_url` | `bool \| None` | no       | `None`          | The shared opt-in for a loopback/`localhost` URL; `None` preserves the stored value               |

**Returns:** Saved config (api_key redacted) plus connectivity test result.

### configure_vision_tool

Configure the vision model used for figure extraction. Refuses, even a query, unless the server runs with `KNOWLEDGE_BASE_VISION=on`.

| Parameter  | Type          | Required | Default | Description                                                 |
| ---------- | ------------- | -------- | ------- | ----------------------------------------------------------- |
| `model`    | `str \| None` | no       | `None`  | Vision model name (e.g. `gemma3:27b`, `llava:13b`)          |
| `base_url` | `str \| None` | no       | `None`  | Base URL for the vision API (e.g. `https://vision.example.test`); `""` clears it |

With no arguments, returns current configuration. Default vision model is `gemma3:27b`; the default base URL is the
auto-detected Ollama. A given `base_url` keeps the SSRF floor when stored and on every request (a `localhost` URL
needs `allow_loopback_base_url`, set through `configure_llm_tool`).

**Returns:**

```json
{ "model": "gemma3:27b", "base_url": "http://localhost:11434" }
```

### configure_omniparser_tool

Configure {term}`OmniParser` for figure enrichment. OmniParser adds OCR text and icon detection to figure descriptions. Refuses, even a query, unless the server runs with `KNOWLEDGE_BASE_VISION=on`.

| Parameter    | Type          | Required | Default | Description                                                                         |
| ------------ | ------------- | -------- | ------- | ----------------------------------------------------------------------------------- |
| `path`       | `str \| None` | no       | `None`  | Absolute path to OmniParser directory. `None` to query, empty string to disable     |
| `server_url` | `str \| None` | no       | `None`  | OmniParser HTTP server URL. `None` leaves it, `""` clears it (back to the auto-start) |

Requires a local OmniParser installation with `parse.py` and a `.venv/bin/python` in the specified directory. KB
auto-starts its own server on `127.0.0.1:7862`; a `server_url` given instead keeps the SSRF floor when stored and on
every request, and a refused server falls back to the subprocess.

**Returns:**

```json
{ "omniparser_path": "/path/to/OmniParser", "omniparser_server_url": null }
```

### configure_browser_tool

Configure browser rendering for JS-heavy web pages. Enables fallback rendering when trafilatura extracts insufficient content from a URL (< 200 chars). Refuses, even a query, unless the server runs with `KNOWLEDGE_BASE_BROWSER=on`, without which no browser is launched.

| Parameter      | Type          | Required | Default | Description                                                                                  |
| -------------- | ------------- | -------- | ------- | -------------------------------------------------------------------------------------------- |
| `cdp_endpoint` | `str \| None` | no       | `None`  | WebSocket CDP endpoint (`ws://` or `wss://`). Requires `venv_path` too                       |
| `venv_path`    | `str \| None` | no       | `None`  | Absolute path to Python venv with playwright installed. Pass both as empty string to disable |

Two modes (both require a venv with `playwright` installed):

- **CDP**: Connect to a running Playwright browser. Provide both `cdp_endpoint` and `venv_path`. The endpoint keeps the SSRF floor: a public IP address, or `localhost` with `allow_loopback_base_url` (set through `configure_llm_tool`; the `ws://localhost:3000` example below needs it). A host name is refused, since the browser would resolve it again after KB's check.
- **Local**: Launch headless Chromium from the venv. Provide `venv_path` only.

With no arguments, returns current configuration.

**Returns:**

```json
{
  "browser": {
    "mode": "cdp",
    "endpoint": "ws://localhost:3000",
    "venv": "/path/to/venv"
  }
}
```

---

## Embedding Spaces

Tools for managing embedding spaces -- multiple embedding models coexisting with independent vec tables. See [Embedding Spaces](../usage/embedding-spaces.md) for the full workflow.

### list_embed_spaces_tool

List all embedding spaces with status, progress, and chunk strategy.

| Parameter | Type | Required | Default | Description |
| --------- | ---- | -------- | ------- | ----------- |
| _(none)_  | --   | --       | --      | --          |

**Returns:** Array of space objects with `name`, `model`, `provider`, `dim`, `chunk_strategy`, `status`, `table_name`, `created_at`, `chunk_count`, `total_chunks`.

### create_embed_space_tool

Create a new embedding space in `populating` status, filled by the declared endpoint: it records the declared provider and served artifact, and the shape given here. A space of another model than the declared one is accepted only when the endpoint serves the model a request names (`ollama`, or `openai` at exactly `https://api.openai.com`, neither of which takes a served artifact); otherwise it is refused with the differing field.

| Parameter             | Type          | Required | Default        | Description                                                                                                                                                                                                      |
| --------------------- | ------------- | -------- | -------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`                | `str`         | yes      | --             | Unique space name (alphanumeric + underscores only)                                                                                                                                                              |
| `model`               | `str`         | yes      | --             | Embedding model name (e.g. `bge-m3`, `qwen3-embedding`)                                                                                                                                                          |
| `dim`                 | `int`         | yes      | --             | Embedding dimension (e.g. 768, 1024)                                                                                                                                                                             |
| `chunk_strategy`      | `str`         | no       | `"mechanical"` | Which chunks to embed: `mechanical` or `semantic` (from #100)                                                                                                                                                    |
| `matryoshka_base_dim` | `int \| None` | no       | `None`         | Native model dimension for Matryoshka truncation. Embeds at this dim, truncates to `dim`, L2 re-normalizes. Must be > `dim`. MRL models only (e.g. Qwen3-Embedding, nomic-embed-text-v2-moe, mxbai-embed-large). |
| `query_instruction`   | `str \| None` | no       | `None`         | Text put before every query into this space. `None`: the model's default (KB's ADR-0015 instruction for Qwen3-Embedding models, none otherwise); `""`: none                                                     |

**Returns:**

```json
{
  "space": "bge_m3_1024",
  "table_name": "chunks_vec_bge_m3_1024",
  "status": "populating",
  "total_chunks": 1500
}
```

### backfill_embed_space_tool

Backfill an embedding space with chunk embeddings. Resumable -- interrupted backfills pick up where they left off. Only a space of the declared provider can be backfilled.

| Parameter    | Type  | Required | Default | Description                                             |
| ------------ | ----- | -------- | ------- | ------------------------------------------------------- |
| `name`       | `str` | yes      | --      | Name of the space to backfill (must be in `populating`) |
| `batch_size` | `int` | no       | `32`    | Chunks read and embedded per step; each `/v1/embeddings` request carries `KNOWLEDGE_BASE_EMBED_BATCH_SIZE` of them |

**Returns:**

```json
{ "space": "bge_m3_1024", "chunks_processed": 1500, "chunks_refused": 0, "truncated_chunks": [], "total_chunks": 1500 }
```

`truncated_chunks` lists every chunk of the space stored cut to fit `KNOWLEDGE_BASE_EMBED_MAX_INPUT_TOKENS`, as
`{"chunk_id", "source_uri", "tokens_before", "tokens_after"}`, never its text; reingesting such a document splits it.

### promote_embed_space_tool

Promote an embedding space to active. Deprecates the current active space and syncs config, all or nothing. Only a space of the declared identity (`KNOWLEDGE_BASE_EMBED_*`) can be promoted, and only when every chunk of the store, whatever its strategy, has a vector or a recorded refusal in it.

| Parameter | Type  | Required | Default | Description                  |
| --------- | ----- | -------- | ------- | ---------------------------- |
| `name`    | `str` | yes      | --      | Name of the space to promote |

**Returns:**

```json
{
  "promoted": "bge_m3_1024",
  "deprecated": "default",
  "note": "All 'similar' relationships removed (embedding space changed). scan_relationships() makes them again."
}
```

### deprecate_embed_space_tool

Mark an embedding space as deprecated.

| Parameter | Type  | Required | Default | Description                                             |
| --------- | ----- | -------- | ------- | ------------------------------------------------------- |
| `name`    | `str` | yes      | --      | Name of the space to deprecate (cannot be active space) |

**Returns:**

```json
{ "deprecated": "experimental_model" }
```

### cleanup_embed_space_tool

Drop a deprecated space's vec table and remove its registry entry.

| Parameter | Type  | Required | Default | Description                              |
| --------- | ----- | -------- | ------- | ---------------------------------------- |
| `name`    | `str` | yes      | --      | Name of the deprecated space to clean up |

**Returns:**

```json
{ "cleaned": "old_model_768" }
```

---

## Comparison

Tools for A/B comparison of embedding spaces. See [Embedding Spaces: Comparing spaces](../usage/embedding-spaces.md#comparing-spaces) for usage guidance.

### compare_spaces_tool

Compare search results for a query across two embedding spaces. Returns side-by-side results with overlap metrics and rank correlation.

| Parameter | Type  | Required | Default | Description                                                     |
| --------- | ----- | -------- | ------- | --------------------------------------------------------------- |
| `query`   | `str` | yes      | --      | Search query to compare                                         |
| `space_a` | `str` | yes      | --      | Name of the first embedding space                               |
| `space_b` | `str` | yes      | --      | Name of the second embedding space                              |
| `top_k`   | `int` | no       | `10`    | Number of results per space                                     |
| `mode`    | `str` | no       | `"vec"` | Search mode: `vec` (default for comparison), `hybrid`, or `fts` |

**Returns:**

```json
{
  "query": "attention mechanism",
  "space_a": {
    "name": "bge_m3_1024",
    "model": "bge-m3",
    "dim": 1024,
    "result_count": 10,
    "results": []
  },
  "space_b": {
    "name": "qwen3_512",
    "model": "qwen3-embedding",
    "dim": 512,
    "result_count": 10,
    "results": []
  },
  "metrics": {
    "overlap_count": 7,
    "overlap_at_k": 0.7,
    "jaccard": 0.5385,
    "rank_correlation": 0.8214
  },
  "uninformative": false,
  "coverage": { "chunks": 1200, "compared": 1200, "missing_a": 0, "missing_b": 0 },
  "warnings": []
}
```

Both spaces rank the chunks they both hold. `coverage` counts the chunks of the store, those compared, and those each
space has no vector for; a warning says when the two spaces hold different chunks.
`uninformative` is `true`, and the metrics are `null`, when the spaces have no chunk in common or `mode` is `fts`, which
reads no embedding.

### batch_compare_spaces_tool

Batch-compare two embedding spaces with multiple queries. Returns aggregated statistics.

| Parameter | Type        | Required | Default | Description                           |
| --------- | ----------- | -------- | ------- | ------------------------------------- |
| `space_a` | `str`       | yes      | --      | Name of the first embedding space     |
| `space_b` | `str`       | yes      | --      | Name of the second embedding space    |
| `queries` | `list[str]` | yes      | --      | List of search queries to compare     |
| `top_k`   | `int`       | no       | `10`    | Number of results per space per query |
| `mode`    | `str`       | no       | `"vec"` | Search mode (default `vec`)           |

**Returns:**

```json
{
  "space_a": "bge_m3_1024",
  "space_b": "qwen3_512",
  "queries_analyzed": 5,
  "overlap_at_k": { "mean": 0.72, "std": 0.15, "min": 0.5, "max": 0.9 },
  "jaccard": { "mean": 0.55, "std": 0.12, "min": 0.38, "max": 0.7 },
  "rank_correlation": {
    "mean": 0.81,
    "std": 0.1,
    "min": 0.65,
    "max": 0.95,
    "valid_count": 4
  },
  "uninformative": false,
  "coverage": { "chunks": 1200, "compared": 1200, "missing_a": 0, "missing_b": 0 },
  "warnings": []
}
```

`uninformative`, `coverage` and `warnings` read as in `compare_spaces_tool`.

### benchmark_spaces_tool

Benchmark every non-deprecated space against a baseline: samples stored chunk texts as queries, runs
`batch_compare_spaces_tool` for each other space and adds a storage estimate.

| Parameter        | Type          | Required | Default              | Description                                  |
| ---------------- | ------------- | -------- | -------------------- | -------------------------------------------- |
| `baseline_space` | `str \| None` | no       | `None` (active space) | The space every other space is compared with |
| `sample_queries` | `int`         | no       | `50`                 | Number of random chunk texts used as queries |
| `top_k`          | `int`         | no       | `10`                 | Number of results per space per query        |

**Returns:**

```json
{
  "baseline": "bge_m3_1024",
  "baseline_element_type": "float32",
  "queries_sampled": 50,
  "top_k": 10,
  "comparisons": [
    {
      "space": "qwen3_512",
      "element_type": "float32",
      "dim": 512,
      "status": "populating",
      "chunk_count": 1200,
      "storage_ratio_vs_baseline": 0.5,
      "metrics": { "overlap_at_k": {}, "jaccard": {}, "rank_correlation": {} },
      "uninformative": false,
      "coverage": { "chunks": 1200, "compared": 1200, "missing_a": 0, "missing_b": 0 },
      "warnings": []
    }
  ]
}
```

A space whose comparison fails appears as `{"space": ..., "error": ...}`.

---

## Jobs

Tools for monitoring background extraction jobs.

### get_job_status_tool

Get the status and progress of a background extraction job.

| Parameter | Type  | Required | Default | Description                                                           |
| --------- | ----- | -------- | ------- | --------------------------------------------------------------------- |
| `job_id`  | `int` | yes      | --      | Job ID returned by `extract_structure_tool` or `extract_figures_tool` |

**Returns:**

```json
{
  "id": 1,
  "paper_id": 5,
  "job_type": "extract_figures",
  "status": "running",
  "progress": "vision 12 pages...",
  "created_at": "2025-01-15 10:30:00",
  "started_at": "2025-01-15 10:30:01"
}
```

A failed job's `error` names the failure class and, for an HTTP failure, its status
(`HTTPStatusError (HTTP 503)`); it never carries the endpoint's URL or an httpx error's own text. `result.errors`
holds one such message per failed chunk, entity-resolution call or vision call. An `extract_structure` job whose entity
resolution failed is `failed`, with its findings stored and their aliases unmerged. An `extract_figures` job whose every
vision call failed is `failed`, with the stored figures kept.

### list_jobs_tool

List background extraction jobs.

| Parameter  | Type          | Required | Default | Description                                                   |
| ---------- | ------------- | -------- | ------- | ------------------------------------------------------------- |
| `status`   | `str \| None` | no       | `None`  | Filter by status: `pending`, `running`, `completed`, `failed` |
| `paper_id` | `int \| None` | no       | `None`  | Filter by paper ID                                            |

**Returns:** Array of job objects.

---

## Prediction Errors

Tools for monitoring and resolving search quality issues. Prediction errors are logged automatically when `search_index` returns poor or empty results.

### list_prediction_errors_tool

List prediction errors (queries with low-confidence or missing results).

| Parameter         | Type          | Required | Default | Description                               |
| ----------------- | ------------- | -------- | ------- | ----------------------------------------- |
| `since`           | `str \| None` | no       | `None`  | ISO 8601 timestamp to filter errors after |
| `unresolved_only` | `bool`        | no       | `True`  | Only show unresolved errors               |

**Returns:** Array of prediction error objects:

```json
[
  {
    "id": 1,
    "query": "quantum error correction",
    "query_hash": "a1b2c3...",
    "top_score": null,
    "top_chunk_id": null,
    "error_type": "no_results",
    "source_type_filter": null,
    "detected_at": "2025-01-15 10:30:00",
    "resolved_at": null
  }
]
```

Rate-limited: at most 1 error per (query, error_type, source_type_filter) per hour. Configurable threshold via `prediction_error_threshold` config key (default `0.025`).

### resolve_prediction_error_tool

Mark a prediction error as resolved (e.g. after ingesting content that fills the gap).

| Parameter  | Type  | Required | Default | Description                           |
| ---------- | ----- | -------- | ------- | ------------------------------------- |
| `error_id` | `int` | yes      | --      | ID of the prediction error to resolve |

**Returns:**

```json
{ "resolved": 1 }
```
