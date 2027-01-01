# Ingesting Documents

## PDF Ingestion

Use the `ingest` tool with a path to a PDF file. PDFs are processed through pymupdf4llm, which produces structured markdown preserving headings, tables, and image references. The output is chunked using header-aware splitting: sections stay together when possible, oversized sections are split at prose/table boundaries, and tiny sections are merged with their children. A short heading with no text of its own opens the passage that follows it, if there is one. A table's title, printed above or below it, is stored with the table: "Table 3: …", "Tab. 3.3 : …", or a number alone with its text in the next paragraph. So is a short label right above it, such as "(b) Word2Vec". A running header or footer, a short line that comes back at the edge of three pages, is taken for no label.

```json
{ "name": "ingest", "arguments": { "path": "/home/user/papers/attention.pdf" } }
```

Page numbers are tracked per chunk and stored in chunk metadata. Extracted images are saved to `~/.local/share/knowledge-base/figures/<stem>_<hash>/extracted/`.

If pymupdf4llm is not installed, ingestion falls back to flat text extraction via PyMuPDF (`fitz`), which loses structural information.

The parser runs in a child process, 20 pages at a time, and each child is killed at 3 GB of memory or after 600 seconds. A slice over a limit is parsed again in two halves, down to one page; half of a slice that was too slow gets half its time, 30 seconds at least.

A page that breaks a limit alone, such as one with a figure of many thousand drawings, gives its flat text instead: no table, no figure, and no type under 2 points, which nobody reads on paper (the numbers in the cells of a heat map, for instance). The other pages are parsed as usual. The result names such a page and says how many pieces of its text were left out; the metadata of its passages names it too (`unparsed_pages`):

```json
{ "file": "/home/user/papers/heat-map.pdf", "chunks_added": 60, "unparsed_pages": { "6": { "text_left_out": 12100 } } }
```

A page whose own text the parser drops gives its flat text too, with its figures, and is named the same way: one for which the parser gives less than a tenth of the letters and digits in the page's text layer, when that has 200 or more. Type under 2 points does not count, nor does the address of a link or an image. A scan with a publisher's stamp is like that: the recognised text is hidden under the picture, and the parser gives the visible stamp alone. A document may have any number of such pages.

**A number that a search does not find may then still be in the paper:** open the PDF at that page. A [page file](#a-page-file) that gives the page's text is used by its own rules, and the page is then not named.

A PDF fails alone when more than 3 of its pages break a limit, when none of its pages can be parsed, when the slices that broke a limit have cost more than 40 minutes, or when the parser cannot read it: nothing of it is stored, the error names the file and, for a limit, the page or the first page of the slice that broke it, with the pages given up before, and an earlier ingest of it stays as it was. In a directory the next file is ingested; the failed file is listed with its `error` in `details` and counted in `files_failed`, and `knowledge-base-ingest` exits non-zero.

### Damaged PDF Text

Some PDFs carry a wrong character table for one of their fonts: the page shows a parenthesis, and the text layer gives a
control character or U+FFFD, the replacement character. KB stores such a text as it is, so a search for the formula, or
a quote taken from the page, misses it.

The result of `ingest` and `reingest` counts this for a PDF: `passages` is the number of distinct text passages the file
gave, and `damaged_passages` how many of them hold U+FFFD or a control character other than a tab or a line break.
`pages_uncertain` is there only when some passages name more pages than their own: those of the section they are part
of, when they cannot be placed in its text, or those of a very long passage that was cut again for the embedder.

`knowledge-base-ingest status --damaged` lists the PDFs of a store that hold at least one damaged passage, the largest
share first. It only reads, and runs beside a server:

```json
[
  {
    "file": "/home/user/papers/old-journal.pdf",
    "passages": 90,
    "damaged_passages": 77
  }
]
```

The list counts the current [revision](#revisions) of each PDF, not its history.

The count is a floor, not a score of quality. It does not see table rows fused into one cell, a wrong reading order, a
formula read as loose letters, or a scan with no text layer. Reading the text layer again does not repair a damaged PDF:
its pages have to be read as images. KB does not read them itself
([#108](https://github.com/dutiona/knowledge-base/issues/108),
[#534](https://github.com/dutiona/knowledge-base/issues/534)); it takes their text from a page file.

### A Page File

Whatever reads the pages of a PDF as images, an OCR model for instance, can hand KB its text in a page file beside the
PDF: `old-journal.pdf.pages.json` for `old-journal.pdf`. It repairs damaged pages, and it makes formulas and tables
searchable: the parser stores a display formula as a picture.

```json
{
  "pdf_sha256": "9f2c…",
  "reader": "some-ocr-model",
  "pages": { "3": "## 2 Method\n\nLet $x_{(1)}$ denote …", "12": "…" }
}
```

`pdf_sha256` is the SHA-256 of the PDF, `reader` a name of your choice for what read the pages, and `pages` the Markdown
of each page that was read, by its number from 1. It need not hold every page.

`ingest` and `reingest` need a supplied page when the parser's page holds a damaged character, or when the supplied text
holds a display formula (`$$…$$`; an inline `$x$` does not count) or a table: in HTML, or in Markdown with a `|` at both
ends of its rows. They use it in place of the parser's unless one of these holds, and the parser's page then stays:

- `flat text`: the parser could only read the PDF as flat text, without pages;
- `table`: an HTML table of the supplied text cannot be converted;
- `damaged`: the supplied text holds a damaged character;
- `dropped text`: the supplied text lost some of the parser's prose.

Every other page keeps the parser's text. A used page keeps the figures the parser found on it; image references of the
reader's own are dropped.

**HTML tables become Markdown tables**, which are kept whole where other text is cut every 1,000 characters; a table past
the embedding model's input limit is cut between its rows, and each piece begins with the table's title or label and its
header. That needs both to take a quarter of the limit at most, without an image, and rows that each fit beside them.
Otherwise the header alone is repeated under the same conditions, and any other table is cut where the limit falls. The first row is the header, and a merged cell is repeated in each cell it covers. A table with a hole, a
table inside it, a row or cell left open, text between its cells, or merged cells that would repeat into a million
characters cannot be converted. This is for supplied pages only: Markdown files and web pages keep their HTML.

The last condition exists because a reader of images can drop text: a model was seen to stop after the first column of
a page. KB compares each stretch of prose of the parser's page (a paragraph of 25 words or more, in windows of 60 words
when it is longer) with the supplied page, and refuses the page when under a quarter of a stretch's three-word sequences
are found there. A publisher's stamp does not count: a licence or download line, or any other paragraph of 25
words or more that stands with the same words, but for its numbers, among the first or the last two paragraphs of three
pages or more and of half of all pages. The check sees dropped prose only. It does not see an invented word, a wrong symbol in a formula, a dropped
item of under 25 words, or text the parser itself did not read as prose. It refused none of the 383 damaged pages it was
measured on, and 28 of 535 undamaged ones with a formula or a table; how many of those 28 were sound is not known.

The result says what became of the page file:

```json
{
  "file": "/home/user/papers/old-journal.pdf", "chunks_deleted": 77, "chunks_added": 80,
  "passages": 91, "damaged_passages": 2,
  "page_text": { "reader": "some-ocr-model", "used": [3, 12], "refused": { "7": "dropped text" }, "unneeded": 20 }
}
```

`used` lists the pages taken from the file, `refused` those that were needed and failed a condition, with the reason
above, and `unneeded` counts the other supplied pages.
A passage that came from a used page names the reader and the pages in its metadata, under `page_text`.

A page file of another shape, written for another file (its `pdf_sha256` is not the PDF's), or holding a page beyond the
PDF is refused with an error that names it: nothing is stored, and an earlier ingest stays as it was. KB does not read
on with the parser, which would quietly bring the damage back. In a directory the PDF fails alone, and a page file is
never ingested as a document.

**A repair is not undone quietly.** Once a page is stored from a page file, `ingest` and `reingest` refuse the PDF when
reading it now would put the parser's text back: the page file is gone, no longer holds the page, or the page is no
longer needed or is refused. The error names the pages. Put the page file back as it was; or, to go back to the parser's
text on purpose, move the PDF away, `knowledge-base-ingest remove` its document, put the PDF back and ingest it. That
second way drops every revision of the document, its figures, its links to its paper and entities, and what rests on a
passage that no other document holds.

## Markdown and Text Files

Markdown (`.md`), plain text (`.txt`), Typst (`.typ`), and reStructuredText (`.rst`) files are all read as plain text and chunked using fixed-size splitting: 1000 characters per chunk with 200-character overlap. No header-aware chunking is applied to these formats -- header-aware splitting is only used for PDFs (via pymupdf4llm's markdown output).

```json
{
  "name": "ingest",
  "arguments": { "path": "/home/user/notes/research-log.md" }
}
```

Every file but a PDF is read as UTF-8, whatever its extension. One that holds NUL bytes near its start, as a Word document, an image or UTF-16 text does, is refused, and nothing of it is stored; convert it to text or PDF first.

## Text and Markdown Content

Use the `ingest_text` tool to store a document you pass in, without a file: over HTTP it is how a document ingested
from one machine becomes searchable from another.

```json
{
  "name": "ingest_text",
  "arguments": { "name": "notes/attention.md", "content": "# Attention\n\nNotes on attention." }
}
```

The content is chunked like a markdown file and stored with `source_type` `markdown` under
`content://<machine>/<name>` (the machine is the caller's token's; `content:///<name>` over stdio). A passage already
stored is not stored again: this document [holds it too](#passages-shared-by-documents). Changed text under the same name
becomes the document's current [revision](#revisions).

## Holding Back New Texts

While a store is rebuilt from a copy, a text that a session adds to the old one is lost when the new one takes its
place. Set a sentence that says why, and until when, and restart the server:

```bash
export KNOWLEDGE_BASE_INGEST_HOLD="The store is being rebuilt until 9 January."
```

`ingest_text` and `ingest_url` then fetch and store nothing, over stdio and HTTP. The session gets an error that tells it
to keep the whole text in a file, or the address, and to send it again later, and that ends with your sentence:

> nothing was stored: KB takes no new texts for now. Keep the whole text in a file, or ask the user to keep it, and send
> it again later; sending it now gives this answer again. The store is being rebuilt until 9 January.

Searches, `read_on`, `judge_query` and `related_papers` go on. The log of the HTTP server names the machine and the tool
of every call, so it shows who was refused. A request over 4 MiB is refused as always, without these words. The hold
does not touch the other tools of the stdio server, nor the commands. Unset the variable, or leave it empty, and restart
to take texts again.

## Revisions

A document is a name and the text last ingested under it: a file, a page's URL, or the name given to `ingest_text`.
**Each ingest under a name is the whole document.**

- Ingest deletes no text.
- Text identical to the document's current revision is skipped: no new revision, only the time it was last observed.
- Any other text under the same name, a passage more or a passage less, becomes the document's current revision. Searches
  then return only that one, and the earlier ones come back with
  [`include_superseded=true`](searching.md#current-text-and-history).
- A failed ingest stored no text and leaves the current revision in place.

The answer says what happened. Here the document's second revision no longer has 7 passages of the first:

```json
{ "chunks_added": 5, "chunks_skipped": 12, "revision": 2, "chunks_superseded": 7 }
```

What follows from the rule:

| You ingest, under a name already used | Default searches then return |
| --- | --- |
| a new part of the text alone | that part alone: the others are history. Give each part its own name, or send the whole text |
| an unrelated text | that text alone. Give it its own name |
| a page that now gives less than half of its text, often a login or consent form | the text stored before: nothing changes, and the answer says so. `allow_less_text` takes the short text |
| a page that now gives another text, longer than that | the new text, a long consent form included. The answer's `words` helps to tell |
| the text of an earlier revision | that text again, as a new revision; nothing is embedded. For a page, one with less than half of the text stored now needs `allow_less_text` |

A text hidden by mistake is not lost: ingest it again under its own name, and it is found again, without being embedded.
Two texts under two names are two documents, both current, so giving each version its own name still works.

A document upgraded to schema v8 keeps everything it held as its current revision, two versions of a page included, until
it is ingested again.

Two things stay outside the promise:

- **Figures have no history.** They always belong to the current revision, and each extraction
  [replaces them](#figures-of-a-page-ingested-again), before the page's text is stored and even if storing it then fails.
  This needs vision or a browser, which the network surface never has.
- **Two names can become one**: `relocate_paper_tool` onto a path already ingested, or `redact --rewrite` dropping the
  password of a URL. The surviving name's current text stays current, and the other's becomes its history, numbered
  below its first revision. So a revision number can be zero or negative; it counts for its document only.

### Ingest or reingest a changed file

| | `ingest` | `reingest` |
| --- | --- | --- |
| Text the file no longer has | kept as history | deleted, with the conclusions that rest on it alone, unless another document holds it |
| Earlier revisions | kept | deleted |
| The paper's abstract and named entities | stay linked to the text they were read from | linked to the new text |
| Figures of a changed PDF | stay | deleted |

`reingest` changes nothing when the file now gives less than half of the letters and digits of the document's current text: a
parser can give up after the title, and a sync can cut a file. The answer holds both counts in a `warning`. When the
shorter text is right, run `knowledge-base-ingest reingest <file> --allow-less-text`; `ingest` takes it too, and keeps the
longer text as history.

A file that gives no text, emptied or read as empty, changes nothing in either: the document keeps its text, and the
answer holds a `warning`. To delete a document, delete its file or move it away, then use
[`remove`](#removing-a-document).

`ingest` keeps what you may have cited; `reingest` keeps the store small. After `configure_chunking`, a PDF ingested again
has other passages, so its first cut becomes history.

## Code Files

Python files (`.py`) use AST-aware chunking: the source is parsed with `ast.parse`, and each top-level function or class becomes its own chunk. Module-level code (imports, constants, etc.) is collected into a separate chunk. If a function or class exceeds the chunk size limit, it is split using fixed-size chunking. If `ast.parse` fails (syntax error), the file falls back to fixed-size chunking.

Other code files (`.rs`, `.cpp`, `.c`, `.h`, `.hpp`, `.toml`, `.yaml`, `.yml`, `.json`) use fixed-size chunking (1000 chars, 200 overlap).

```json
{ "name": "ingest", "arguments": { "path": "/home/user/src/model.py" } }
```

You can force a file to be treated as code (or as any other type but `figure`, which extraction stores) with the `source_type` parameter:

```json
{
  "name": "ingest",
  "arguments": { "path": "/home/user/Makefile", "source_type": "code" }
}
```

## Web Pages

Use the `ingest_url` tool. Content is extracted with trafilatura (strips boilerplate, extracts main text and tables).
Over HTTP the server stores the page's text only: `--http` refuses to run with vision or the browser fallback on.

The reader takes one block of a page. When most of an article on it was not stored, 200 words or more, `warning` says so.
When no text is found because the address gives no page, such as a PDF or an image, `warning` names what it gives.

A file that the server sends as `text/plain` or `text/markdown`, such as a README on a code host or an RFC, is stored as
it comes, without figures or a title, unless it begins as an HTML page. One that still holds NUL characters near its
start once it is read in its character set is refused as a binary file.

A page has one name, however its address is written: the host in lower case, without the usual port, without the place on
the page (`#part-2`), and with `/` for an empty path. A `#/…` or `#!…` stays, since some sites tell their pages apart by
it. A page stored earlier under another spelling goes on under that one. When several stand already, the page goes on
under the one you give, else under the plain one, else under any of them; `warning` names the others, whose text stays current until
you [remove](#removing-a-document) them.

A formula written in MathML is stored as its own LaTeX between `$`, when the page gives it, as arXiv's and Wikipedia's
pages do; else as its letters. A block of code (`<pre>`) keeps its lines and their blanks, and a figure its caption and
the text in it. The page is read with these and without them, which takes two to three times as long (0.7 s for a page
of 790 kB): when they would cost it a line of its text, they are left out, and `warning` says so.

The page is read in the character set that its `Content-Type` header names. Without one it is read as UTF-8 when all of
it is UTF-8, else in the set that the page names itself in its first 4,096 bytes (`<meta charset="windows-1252">`). A
name that Python does not know, such as `windows-31j`, counts as none, and so does a tag that says UTF-16 or
UTF-32, which could not have been read. With no set left it is read as UTF-8 all the same. Latin-1 and ASCII are read as windows-1252, as browsers do.
When the text still holds broken characters (`�`), it is stored, and the answer's `warning` counts them.

Redirects are followed, and every hop keeps the SSRF floor: its host is resolved once, refused unless every answer is
a public address outside `KNOWLEDGE_BASE_HOST_ADDRESSES`, and the request connects to the address it checked (TLS
still verifies the host name). A redirect into loopback, a private range, the tailnet's `100.64.0.0/10` or the host's
own address fails the ingest before anything is sent there. Proxy variables (`HTTP(S)_PROXY`) are not used for these
fetches, since a proxy would resolve the name itself.

Each fetch of a page or of an image is bounded by three limits, set in the server's environment (no tool can change
them) and checked at startup:

| Variable | Default | Limit |
| --- | --- | --- |
| `KNOWLEDGE_BASE_FETCH_MAX_BYTES` | `52428800` (50 MiB) | the body, counted as it streams; a redirect's body is never read |
| `KNOWLEDGE_BASE_FETCH_MAX_REDIRECTS` | `5` | redirects followed; `0` follows none |
| `KNOWLEDGE_BASE_FETCH_DEADLINE` | `60` (seconds) | the whole fetch, every hop included |

A fetch past a limit fails with an error naming it, and nothing is stored. The deadline is held at every socket
operation (connect, TLS handshake, every read and write of the headers and the body), so a server that sends one byte
at a time cannot outlast it; each request also keeps its own timeout (30 s for a page, 15 s for an image). The body is
asked for uncompressed; a server that compresses it anyway is decoded if it used one layer of gzip or deflate, and its
decoded size counts. Any other encoding is refused. Where the bound stops:

- Name lookups are outside the deadline: a lookup that starts before it can overrun it by the system resolver's own
  timeout (5 s per try, 2 tries, by default on glibc).
- A server that compresses despite the request can overshoot the cap by one 64 KiB read's expansion, about 66 MiB,
  before the fetch is refused.
- The browser fallback fetches with its own network and timeouts, and with vision on, each of a page's images has
  its own deadline after the page's.

```json
{
  "name": "ingest_url",
  "arguments": { "url": "https://arxiv.org/abs/2301.00001" }
}
```

If trafilatura extracts fewer than 200 characters (likely a JS-heavy page), `KNOWLEDGE_BASE_BROWSER=on` is set, and browser rendering is configured, the page is rendered via Playwright and re-extracted. Browser rendering also captures a screenshot that can be processed by the vision pipeline for figure extraction. See [Figure Extraction](figure-extraction.md) for vision configuration.

Browser rendering is off unless `KNOWLEDGE_BASE_BROWSER=on`, and then requires explicit configuration via `configure_browser_tool`. See the tool reference for setup instructions. The browser's own network is outside the floor: the page's JavaScript, its subresources and its redirects reach whatever the host reaches.

### Inline Image Extraction

When a vision model is configured (see [Figure Extraction](figure-extraction.md)), `ingest_url` also extracts inline `<img>` tags from the HTML. Each qualifying image is downloaded, sent to the vision model for description, and stored as a figure chunk (`source_type='figure'`, `figure_type='web_image'`).

Filtering heuristics skip non-content images:

- **Decorative patterns** -- URLs or alt text containing logo, icon, avatar, favicon, banner, sprite, spacer, tracking pixel, or badge
- **Small images** -- Width or height below 100px (checked first from HTML attributes to avoid unnecessary downloads, then verified from actual pixel dimensions after download)
- **Non-raster formats** -- SVG and data URI images are excluded
- **SSRF protection** -- Every image request and each of its redirect hops keeps the SSRF floor and connects to the address it checked

Up to 10 images per page are processed. Each download keeps the page's fetch limits (see Web Pages); an image past
one is skipped with a warning.

Only `http` and `https` URLs are accepted.

### Rendered DOM Image Extraction

When browser fallback fires, the rendered DOM is also parsed for `<img>` tags that may not appear in the static HTML (e.g., images injected by JavaScript). These are deduplicated against images found in the static HTML to avoid duplicate figure descriptions.

### Canvas and SVG Element Capture

Some pages render meaningful visualizations via `<canvas>` (D3.js charts, WebGL diagrams) or complex `<svg>` elements that cannot be extracted as `<img>` tags. During browser fallback, Playwright captures per-element screenshots for qualifying `<canvas>` and `<svg>` elements:

- **Size filter** -- Elements smaller than 80×80 pixels are skipped (likely icons or decorations)
- **Visibility filter** -- Elements outside the viewport or with zero area are skipped
- **Cap** -- Up to 10 element captures per page

Each captured element is sent individually to the vision model for description, producing focused descriptions rather than asking the model to parse a dense full-page screenshot. Captures are stored as figure chunks with `source_type='figure'` and metadata including `element_tag` (`"canvas"` or `"svg"`), element dimensions, and the vision model's `figure_type` classification.

Element capture requires both browser rendering and a vision model to be configured.

### Figures of a Page Ingested Again

Ingesting a page again replaces its figures by those it shows now. An image that is still there but could not be
downloaded, captured or described keeps the figure stored for it, and `figures_failed` in the result counts these
images: ingest the page again to replace their figures. A canvas or SVG element is recognized by its place on the page.
The figures only a rendering shows (a screenshot, an element, an image absent from the static HTML) also stay when the
run does not render the page, and all of them when it has no vision model.

## Directory Ingestion

Pass a directory path to `ingest`. It recursively walks the directory (`rglob("*")`) and ingests files with extensions: `.pdf`, `.md`, `.txt`, `.typ`, `.rst`. Code files like `.py` are not included in directory walks -- ingest them individually.

```json
{ "name": "ingest", "arguments": { "path": "/home/user/papers/" } }
```

The response includes per-file results:

```json
{
  "files_processed": 3,
  "files_failed": 0,
  "chunks_added": 47,
  "chunks_skipped": 0,
  "chunks_superseded": 0,
  "details": [
    {
      "file": "/home/user/papers/paper1.pdf",
      "chunks_added": 22,
      "chunks_skipped": 0,
      "revision": 1,
      "chunks_superseded": 0,
      "passages": 22,
      "damaged_passages": 0
    },
    {
      "file": "/home/user/papers/paper2.pdf",
      "chunks_added": 15,
      "chunks_skipped": 0,
      "revision": 1,
      "chunks_superseded": 0,
      "passages": 15,
      "damaged_passages": 3
    },
    {
      "file": "/home/user/papers/notes.md",
      "chunks_added": 10,
      "chunks_skipped": 0,
      "revision": 1,
      "chunks_superseded": 0
    }
  ]
}
```

## Re-Ingestion

`reingest` is for files that exist, over stdio. A document ingested by URL or by content is removed with
`knowledge-base-ingest remove` (see [Removing a Document](#removing-a-document)), then ingested again. `reingest` of
a file that is gone refuses and names `knowledge-base-ingest remove`, which removes its document.

Use the `reingest` tool after a file has been updated, to replace its text without keeping
[history](#ingest-or-reingest-a-changed-file). It replaces only what changed:

- a passage the file still has keeps its chunk, and so its vectors and the conclusions that rest on it. An unchanged file
  reports 0 deleted and 0 added, and nothing is embedded;
- a passage the file lost is deleted, and so is one that only an earlier [revision](#revisions) held, unless
  [another document holds it](#passages-shared-by-documents);
- a chunk stored cut to fit the embedder's [input limit](#embedding) is split;
- figures extracted from a registered paper's PDF stay while the file's bytes are unchanged; a changed PDF loses them, and
  `extract_figures_tool` finds them again.

```json
{
  "name": "reingest",
  "arguments": { "path": "/home/user/papers/attention.pdf" }
}
```

The references to a deleted chunk go with it: `papers.abstract_chunk_id`, `relationships.evidence_chunk_id` and `methods/datasets/metrics.chunk_id` become empty and its `entity_mentions` are removed; then the papers and entities left without a chunk are linked to the document's current ones. If another call changes one of the same passages meanwhile, the re-ingest changes nothing and says to retry.

## Removing a Document

`knowledge-base-ingest remove <source_uri>` removes one document stored by URL (`https://…`, matched without its
userinfo), by content (`content://<machine>/<name>`), or from a file that no longer exists (the name results cite, `corpus:/…` or its absolute path), with the server stopped (the store lock refuses otherwise). In
one transaction the document lets go of every passage of every revision, a web page's figures included. One that no other
document holds is deleted, with its vectors in every embedding space and every reference to it; one that
[another document holds](#passages-shared-by-documents) stays, with the conclusions and relationship evidence that rest on
it. It embeds nothing, so it needs no embedding declaration, and prints
`{"source_uri": …, "chunks_deleted": N, "chunks_kept": M}`. An unknown `source_uri` exits 1 and changes nothing; when the page stands under another spelling of the address, the error names it.

A file document is removed only once its file is gone, deleted or moved; while the file exists, `remove` refuses and
`reingest` replaces it. To see that a `corpus:/` file is gone, `remove` needs the corpus folder declared. A binary file stored before `ingest` refused such files is refused by `reingest` too: move the
file away, then remove its document. For a moved file, ingest the new path and remove the old one, in either order. A registered paper's file that moved is moved with
`relocate_paper_tool` instead, which keeps its chunks, also when the new path was already ingested; after a `remove`, a relocation moves only the paper's record.

What stays: papers keep their metadata and their recorded path (an abstract link to a removed chunk becomes empty),
images extracted from a removed PDF stay unsearchable under the data directory, and the removed text's
bytes stay in the database file's free pages, FTS segments and WAL until `knowledge-base-ingest redact --rewrite`,
which always purges them.

## Registering Papers from a List

`ingest` stores a paper's text. Its record, which makes it a paper to the [links](relationships-conclusions.md#citations)
and the paper tools, comes from `register_paper_tool`, one paper at a time, or from a list, with the server stopped:

```bash
knowledge-base-ingest ingest /home/user/papers           # first: the files
knowledge-base-ingest register-papers papers.json        # then: their records, and the links between all papers
```

```json
[
  {
    "file": "/home/user/papers/example.pdf",
    "sha256": "9f2c…",
    "title": "An Invented Title",
    "authors": ["Doe, Jane", "Roe, Richard"],
    "year": 2017,
    "venue": "Journal of Examples",
    "doi": "10.1000/example"
  }
]
```

- `file` is a path, or the name that a search result cites (`corpus:/…`), and `sha256` the hash of its bytes: a record
  checked against one file is never given to another.
- `title` is required too. `authors`, `year`, `venue`, `doi` and `bibtex` can be left out, and take the values that
  [`correct-papers`](#correcting-a-papers-record) takes. Any other key is ignored, so a list can carry its own notes.

The whole list is registered at once, or nothing: the command exits 1 and names the entries when a file was not ingested,
is a registered paper's already, is not there or has other bytes, or when a file or a DOI is not that entry's alone. It
embeds nothing. If only the links fail, it says so: the papers are registered, and
[`link-papers`](relationships-conclusions.md#citations) makes the rest.

## Correcting a Paper's Record

`knowledge-base-ingest correct-papers <file>` corrects the title, authors, year, venue, DOI or BibTeX of registered papers,
with the server stopped. The file is a JSON list with one entry for each paper:

```json
[
  {
    "id": 12,
    "sha256": "9f2c…",
    "before": { "title": "An ivented title", "year": 2018 },
    "after": { "title": "An Invented Title", "year": 2017 }
  }
]
```

- `id` is the paper's, as `get_paper_tool` gives it, and `sha256` the hash recorded for its file, which
  `get_paper_paths_tool` gives as `content_hash` (`null` when there is none). The file itself is not read.
- `before` and `after` name the same fields: what the record holds now, and what it must hold. `null` clears a field, except
  the title; `null` and an empty string are different values. Fields left out do not change.
- Both sides take the same values, so that every correction can be put back: a title that is not blank, authors as a list
  of strings, a year as an integer, and text for the others.
- Any other key of an entry is ignored, so a list can carry its own notes.

Every entry is compared with the store before anything is written. When one differs, or names a paper twice, or gives a DOI
that another paper has, the command exits 1, names the papers by id and the fields that differ, and changes nothing.
Otherwise the whole list is applied at once, and it prints `{"corrected": 1}`. Passages, vectors, search results and paper
ids stay as they are, and nothing is embedded.

A corrected title can show citations that the old one hid: run [`link-papers`](relationships-conclusions.md#citations) after it.

To go back, exchange `before` and `after` in each entry and run the list again. The text is stored
[redacted](#redaction), and what redaction removed does not come back.

## Names of Files

Declare the corpus folder, and each of its files is named by its place in it:

```bash
export KNOWLEDGE_BASE_CORPUS_ROOT=/home/alice/papers
knowledge-base-ingest ingest /home/alice/papers     # /home/alice/papers/memory/a.pdf is stored as corpus:/memory/a.pdf
```

The name is the same on every machine, so the corpus can move. Declare its new folder there: `ingest` and `reingest` find
the documents that are stored, and results cite the same names. Renaming or moving a file inside the corpus changes its
name. A file outside the folder is refused; to keep it, move it into the corpus or pass its text to `ingest_text`.

Without the variable a file is named by its absolute path, and a file ingested again from another folder is a second
document. A store that has absolute names is renamed once, with the server stopped:

```bash
knowledge-base-ingest rebase-paths /home/alice/papers corpus:/
```

The README's [Moving the corpus](https://github.com/dutiona/knowledge-base/blob/master/README.md#moving-the-corpus) gives
the procedure, which tries the move and the way back on a copy first, and says what to do with a store that got both
kinds of names.

A PDF gives the same passages on every machine, wherever the data folder is. One with images that was ingested before
[#728](https://github.com/dutiona/knowledge-base/issues/728) was cut by the length of that folder's path, and some of its
passages can hold a piece of the path. Its next ingest can cut it anew, once: `ingest` makes the new cut the current
[revision](#revisions) and keeps the old one as history, and `reingest` replaces it, so that no piece of a path stays.

## Chunking Strategy

Two chunking strategies are available for PDFs, selectable via the `configure_chunking` tool:

| Strategy       | Target models | PDF behavior                                              | Typical chunks/paper |
| -------------- | ------------- | --------------------------------------------------------- | -------------------- |
| **mechanical** | 8K context    | Fixed-size (1000 chars, 200 overlap), heading-aware split | 15+                  |
| **semantic**   | 32K context   | Section-level split at H1/H2 boundaries, no overlap       | 3--5                 |

**Why two strategies?** Models like Qwen3-Embedding-0.6B have 32K context windows, making 1000-char chunks unnecessarily granular. Semantic chunking produces complete sections (Abstract, Methods, Results, etc.) as individual chunks, eliminating boundary artifacts and overlap waste. See [#100](https://github.com/dutiona/knowledge-base/issues/100) for the design rationale.

**How it works:** When `chunk_strategy` is set to `'semantic'`, PDF ingestion splits at `#`/`##` heading boundaries. Oversized sections fall back to `###` sub-headings, then paragraph boundaries. A heading with no text of its own opens the chunk that follows it, and a table is not parted from its title. Abstract always gets its own chunk. References always get their own chunk. Tables are never split, unless they pass the embedding model's input limit: then they are cut as [a page file's tables](#a-page-file) are. Non-PDF content (markdown, code, web) always uses mechanical chunking regardless of this setting.

```json
{ "name": "configure_chunking", "arguments": { "strategy": "semantic" } }
```

**Default:** `'mechanical'` -- all existing behavior is preserved. Switch to `'semantic'` after configuring a 32K embedding model. After switching, use `reingest` to re-chunk existing documents.

**Per-source-type summary:**

| Source type    | Chunking method        | Details                                                                                        |
| -------------- | ---------------------- | ---------------------------------------------------------------------------------------------- |
| PDF            | Mechanical or semantic | Mechanical: heading-aware 1000-char split. Semantic: section-level H1/H2 split (configurable). |
| Python (`.py`) | AST-aware              | Each function/class = one chunk; module-level code separate; oversized nodes sub-split         |
| All other text | Fixed-size             | 1000 characters, 200-character overlap                                                         |
| Web            | Fixed-size             | Same as other text, applied to trafilatura output                                              |

## Deduplication

On normal `ingest`, each chunk is SHA-256 hashed (truncated to 16 hex chars). If a chunk with the same hash already exists in the database, it is skipped. This makes ingestion idempotent: ingesting the same file twice adds zero new chunks.

Hashes are of the redacted text (see [Redaction](#redaction)), so two documents that differ only by a secret share their chunks.

### Passages shared by documents

A passage is stored and embedded once, and every document that contains it holds it, each with its own source type,
position and metadata. So:

- a search filter finds the passage by any of its documents, and the hit cites the first one that passes the filters;
  `also_in` names the others;
- removing or re-ingesting one document leaves the passage while another holds it, and a passage that is history in one
  document stays current in the other;
- `status` counts the passage under each source type it is held as, so the types can add up to more than the total.

A revision holds a passage once, where its latest ingest found it. A figure whose words equal a passage of its own
document is held as text, and one found on two pages stays with the first.

Before schema v7, only the first document of a passage was recorded. The migration cannot recover the others: to record
them, ingest each document again. `ingest` of an unchanged file embeds nothing and adds what is missing.

## Redaction

Before KB embeds, stores or logs text it is given, it replaces token-shaped secrets with `[REDACTED:<rule>]`. The rules are memory-engine's (`crates/memory-engine/src/redact/mod.rs`), with Michaël's rulings of 2026-11-17. Private keys go first, each as one block; the others follow in priority order:

| Rule | Matches |
| --- | --- |
| `private-key` | a private key from its BEGIN marker to its END marker, whether its line breaks are real or written as `\n`, and whatever stands around its lines as long as they outweigh it; with no END marker, the runs of 40 characters or more that follow closely |
| `machine-token` | `me_` and 32 base62 characters, with no `[0-9A-Za-z_]` on either side (memory-engine ADR-0020) |
| `aws-access-key`, `github-pat`, `github-fine-pat`, `openai-key`, `google-api-key`, `slack-token`, `jwt`, `sendgrid` | a known prefix at a word boundary, 20 bytes or more; `sendgrid` (`SG.`) and `jwt` (`eyJ`) also need a `.` after the prefix |
| `huggingface-token`, `tailscale-key`, `gitlab-pat`, `github-token`, `stripe-key`, `npm-token`, `pypi-token`, `age-secret-key`, `supabase-token`, `docker-pat`, `digitalocean-token`; `slack-token` also for `xapp-` | `hf_`, `tskey-`, `glpat-`, `gho_`/`ghu_`/`ghs_`/`ghr_`, `sk_live_`/`rk_live_`, `npm_`, `pypi-`, `AGE-SECRET-KEY-1`, `xapp-`, `sbp_`, `dckr_pat_`, `dop_v1_`, at a word boundary, 20 bytes or more; the body of `hf_`, `gho_`/`ghu_`/`ghs_`/`ghr_`, `sk_live_`/`rk_live_`, `npm_`, `sbp_` and `dop_v1_` is ASCII letters and digits only |
| `connection-string-password` | the password of a URL's `user:pass@` |
| `hex-secret` | 32 or more hex digits right after a word such as `api_key`, `secret` or `token`; in a chunk's metadata, also a whole value of 32 or more hex digits under a key whose last word is such a word (`api_key`, `X-Api-Key`) |
| `high-entropy` | a token of 20 or more characters, letters, digits and `+/=_-` only, with a digit or one of `+/=_-`, at 4.3 bits per character or more |
| `password-assignment` | the value given to a password or token name: `password: v`, `PASSWORD=v`, `--password v`, `mot de passe : v`; in a chunk's metadata, also a string under such a key (`dbPassword`, `X-Api-Key`) |

- **Where it runs**: on a whole document before it is chunked (a PDF page by page), on figure descriptions, captions and OCR text, and on every string and every object key in a chunk's metadata, as memory-engine does: a key takes every rule (a URL used as a key is text, not a stored reference), and keys that redact to one text keep every member, the later ones in key order renamed `~1`, `~2`, …. Outside ingestion (#610): on a search query the prediction-error log keeps, a conclusion's claim and context, a paper's title, authors, venue, DOI and BibTeX, the names, descriptions and units of recorded or extracted methods, datasets, metrics and entities, a job's parameters, progress, result and error, and every line the server or `knowledge-base-ingest` logs.
- **Not redacted**: email addresses (they are not secrets), and links: a key in a published paper's link stays as published. Inside a link (`scheme://` and the characters a URL holds, up to a space, a quote, `<`, `>`, an apostrophe, a parenthesis, a comma or a semicolon) only four things are redacted: a private key that overlaps it, the password of a `user:pass@`, a known token shape (a provider prefix or a machine token) used as the userinfo, and a machine token anywhere in it. Only what starts after the link's `://` is its content: a token glued to a link with no separator (`AKIA…https://`, `ghp_…/https://`) is redacted, and its placeholder keeps the link, so a later pass leaves the link's content alone (only a placeholder of a rule the engine emits, or once emitted, does). Neither chunking nor the split that fits a chunk to the embedder's input limit cuts a link, so a stored chunk holds no fragment that reads as something else. Two links are the exception, cut and their pieces redacted as text: one over 4,000 characters, and one that alone counts more tokens than the embedder's input limit. A page fetched by URL is stored under its URL without `user:pass@`, its query kept (its [name](#web-pages) has one spelling); a metadata value that is a whole URL is treated the same way. File paths, `content://` names and session IDs are stored as given, since they identify the document or the session, and so are configuration values, which KB must use as they are.
- **Password assignments** (#720): the value is judged, and in doubt it stays, since a redacted variable name or sentence loses the text's meaning. References (`$VAR`, `<placeholder>`), types, masks, code and prose stay as written, and so does an unquoted plain word (`password: otterpop`). memory-engine's page holds the whole rule, its lists and its limits (`docs/reference/redaction.md`, "Password assignments"). Measured there once, on 300 invented texts by an author who had not seen the rule: 3 of 205 texts without a secret lost words, and 83 of 105 secrets were caught.
- **What it promises**: known secret formats are caught. A password is caught only when a name introduces it, and not always then. A secret broken by a space, a line end or a page break in the source reads as two words and is not guaranteed to be caught. Base64 blobs and integrity hashes read as `high-entropy`. A BEGIN line with no key after it is no secret and stays. A piece of a key without its BEGIN line is caught only by its long lines, as `high-entropy` (memory-engine's page, "Private keys").

Rows stored before redaction existed are fixed with the maintenance command, server stopped:

1. `knowledge-base-ingest redact` reads the chunks (text, metadata and source), the text ingestion stores. It does not read the other tables, so text they stored before #610 stays as it was. It reports what would change: rows per field, matches per rule, the chunk ids, and the backups, which may still hold the old text. A row stored before redaction can hold a fragment of a secret where the old chunker cut its window; the command reads such a row with the windows it overlaps, so the fragment is found and redacted with the rest. Pieces the input-limit split cut before this release do not overlap, and neither do two PDF windows where an image reference was rewritten across the cut, so each such row is read alone. A link such a row starts or ends inside is still read as text there, so a key in that piece of it is redacted: each stored chunk stays one that redaction leaves unchanged on its own. It never prints the text and exits 1 when anything needs rewriting.
2. `knowledge-base-ingest redact --rewrite` redacts those rows, merges rows that become identical, re-embeds what changed in the active space (other spaces lose those vectors: a populating space refills them at backfill; a chunk longer than the embedder's input limit is cut to fit, the cut recorded with its vector, and the output's `truncated_chunks` lists every chunk of the active space stored cut, never its text), and purges the old bytes from the FTS index, the vector tables, free pages and the WAL. It refuses to start while any other connection holds the database, and a rerun finishes an interrupted run.
3. `redact` again exits 0. Backups taken before the rewrite (`<db dir>/backups/`) still hold the old text, and a secret the report found has already reached the embedder: rotate it.

The rules are pinned by `tests/fixtures/redaction-cases.jsonl`, which memory-engine carries byte for byte; a change to the rules is a pair of PRs, memory-engine first, both quoting the same `sha256sum` of the file.

## Session Tracking (Co-occurrence)

When documents are ingested together, they share a **session ID** that captures their co-occurrence -- a behavioral signal about research context at ingestion time. This complements embedding similarity (#105): similarity finds documents that _say similar things_, while co-ingestion finds documents that _entered the system together_.

**Why:** Inspired by [DiffMem](https://github.com/Growth-Kinetics/DiffMem) (MIT). DiffMem's insight is that entity files modified in the same git commit encode contextual relationships invisible to keyword or vector search. Session tracking applies this principle to ingestion: documents researched in the same sitting share implicit context that no query on their content would surface.

**How it works:**

- **Directory ingestion** automatically generates a shared `session_id` for all files in the directory. No parameter needed.
- **File and URL ingestion** accept an optional `session_id` parameter. Pass the same ID across multiple calls in one research session to mark co-occurrence.
- **Single-file ingestion** without a `session_id` generates a unique ID per call. Single-document sessions produce no co-occurrence signal, which is correct -- no false positives.

```json
{
  "name": "ingest",
  "arguments": {
    "path": "/home/user/papers/paper1.pdf",
    "session_id": "my-session-1"
  }
}
```

```json
{
  "name": "ingest",
  "arguments": {
    "path": "/home/user/papers/paper2.pdf",
    "session_id": "my-session-1"
  }
}
```

These two papers now share a session. Query co-occurrence with the `co_occurrence` tool:

```json
{ "name": "co_occurrence", "arguments": { "min_sessions": 1 } }
```

Returns document pairs ordered by number of shared sessions. Pairs that co-occur across multiple sessions get stronger signals.

**A session belongs to a document.** `document_sessions` records each session a document was ingested in, also when every passage was already stored, and `reingest` keeps the earlier ones. A passage two documents share pairs neither with the other's sessions. A document's sessions leave with its last passage.

## Embedding

Chunks are embedded automatically during ingestion using the configured embedding provider and model. Embeddings are stored in the **active embedding space's** vec table (typically `chunks_vec` for the default space, or `chunks_vec_<name>` for named spaces). The model, dimension, and provider come from the `KNOWLEDGE_BASE_EMBED_*` declaration and can be checked with the `embed_config` tool. To switch models, declare the new one and run `knowledge-base-ingest re-embed` with the server stopped -- see [Embedding Spaces](embedding-spaces.md) for the space lifecycle.

### Embedding Providers

Pluggable embedding providers decouple the knowledge base from any single inference backend. This design was motivated by competitive analysis (NornicDB supports Ollama, OpenAI, and local ONNX inference) and aligns with the [four-layer cognitive architecture](https://github.com/dutiona/knowledge-base/blob/master/docs/insights/four-layer-cognitive-architecture.md) — embeddings sit in the Knowledge (infrastructure) layer where swappable backends enable cost/quality/latency trade-offs without touching higher layers.

The provider is declared in the environment (below). Providers are organized
by **API family**, not vendor (per [ADR-0018](../design/adr/0018-provider-abstraction.md)):

| Family            | Config value       | Endpoint                   | Covers (non-exhaustive)                                |
| ----------------- | ------------------ | -------------------------- | ------------------------------------------------------ |
| OpenAI-compatible | `openai_compat`    | `{base_url}/v1/embeddings` | OpenAI, vLLM, LM Studio, OpenRouter, Ollama-Cloud, TEI |
| Ollama            | `ollama`           | `{base_url}/api/embed`     | native Ollama at the declared URL                      |
| ONNX Runtime      | `onnx`             | local `InferenceSession`   | local ONNX models (`uv sync --group onnx`)             |

`openai_compat` is the workhorse: it reaches **any** OpenAI-compatible embedding endpoint by
`base_url` — no per-vendor code. (`anthropic_compat` is chat-only; Anthropic has no embeddings
API, so it is rejected for embeddings.) `openai` remains an alias for the OpenAI endpoint; it too
needs `KNOWLEDGE_BASE_EMBED_URL=https://api.openai.com` declared.

### Declaring the embedding provider

The environment declares the embedding configuration; KB starts only with it (see the
README's Configuration section for every variable and rule):

```bash
# A llama.cpp server serving ADR-0015 §5's model file (other OpenAI-compatible servers use openai_compat):
export KNOWLEDGE_BASE_EMBED_PROVIDER=llama.cpp
export KNOWLEDGE_BASE_EMBED_MODEL=Qwen/Qwen3-Embedding-0.6B   # the slug also selects KB's query instruction
export KNOWLEDGE_BASE_EMBED_DIM=1024
export KNOWLEDGE_BASE_EMBED_URL=https://embedder.example.test
export KNOWLEDGE_BASE_EMBED_API_KEY=...   # read per request; config records only env:KNOWLEDGE_BASE_EMBED_API_KEY
# or: export KNOWLEDGE_BASE_EMBED_API_KEY_FILE=/run/secrets/embed-key  # read once at start; never both
# or an ordered list of embedders instead of the one URL: KNOWLEDGE_BASE_EMBED_URLS=https://gateway.example.test,https://embedder.example.test
# The served artifact (ADR-0015 §1, all four or none), as the deployment measured it:
export KNOWLEDGE_BASE_EMBED_ARTIFACT_SHA256=06507c7b42688469c4e7298b0a1e16deff06caf291cf0a5b278c308249c3e439
export KNOWLEDGE_BASE_EMBED_POOLING=last
export KNOWLEDGE_BASE_EMBED_NORMALIZATION=l2
export KNOWLEDGE_BASE_EMBED_MAX_INPUT_TOKENS=2048
```

Documents are embedded as they are, without an instruction; only queries carry one (see the
searching guide). llama.cpp ignores the request's model name, so declare the slug of the file it
serves: it selects the default query instruction.

A blank database is seeded from the declaration; an existing one must agree with it, or the
server exits naming the field. There is no default endpoint: nothing falls back to
`https://api.openai.com`, and Ollama embeddings never auto-detect a host.

**Changing any identity field** (model, provider, dimension, Matryoshka base dimension or the
served artifact) is a maintenance step with the server stopped: set the new
`KNOWLEDGE_BASE_EMBED_*` values, run `knowledge-base-ingest re-embed`, start the server. A
**moved embedder** (same identity) is adopted with `knowledge-base-ingest rebind`. In a running
server, `promote_embed_space_tool` accepts only the declared identity, and every space is
embedded into or queried only when the declared endpoint can produce its vectors, unless the search
[brings its own](searching.md#when-the-embedder-is-down).

**SSRF safety.** Every `openai_compat` `base_url` is validated on each request (scheme,
private/link-local/metadata/DNS-rebinding rejected; cross-host redirects refused), with one
exception: the declared embedding hosts (the one URL's, or every entry of `KNOWLEDGE_BASE_EMBED_URLS`), by exact host match, so a tailnet embedder whose name
resolves into `100.64.0.0/10` or `fd7a:` works. A URL a tool supplies (`ingest_url`, image
fetches, `configure_llm_tool`) always keeps the floor, a declared host included.
The floor also refuses the host's own addresses listed in `KNOWLEDGE_BASE_HOST_ADDRESSES`, and
every URL a configure tool stores (LLM, vision, OmniParser, CDP) keeps it when written and on
every request, which connects to the address it checked.

The deprecated `EMBED_PROVIDER` variable is refused, and `OPENAI_API_KEY` is no longer an
embedding key source.

### Inputs longer than the embedder takes

With a served artifact declared, no input KB sends counts more than `KNOWLEDGE_BASE_EMBED_MAX_INPUT_TOKENS`
tokens as the server counts them, the end-of-sequence token it appends included. llama-server refuses a longer
one with HTTP 400 `exceed_context_size_error`, and one such input fails its whole request. KB counts inputs
with the server's own `POST /tokenize` (`add_special: true`), the same tokenizer call its embeddings handler
makes, which is why a served artifact is accepted only for `llama.cpp` or `openai_compat` (llama-server).

| Input | Over the limit |
| --- | --- |
| Chunks from file ingest (every chunker) and from stored text or a URL | split at ingest into consecutive pieces of about equal count that each fit and together are exactly the chunk, cut after a line end, else whitespace, when that keeps at least half the piece; no overlap. A piece identical to a stored chunk is stored once, as every repeated chunk is |
| Figure, image and element-capture descriptions | truncated: one chunk per figure keeps the figure's metadata, and the cut is recorded with its vector |
| Queries | truncated |
| Stored chunks during `re-embed` and `redact --rewrite` | truncated: a stored chunk is one row; the result's `truncated_chunks` names it and its document, and reingesting the document splits it |

A split PDF piece keeps its parent's pages and lists the images whose reference starts in it; a reference on its
own line is never cut, unless that line is longer than half a piece. A split Python piece keeps its function's line
range and is named `name[k]`. Each truncation is logged at INFO with the count it had and the count it kept.

The count costs one `/tokenize` request per embedded input that may pass the limit and one per new document chunk at
ingest. An input is embedded uncounted when its ASCII bytes, 11 times its other bytes and 8 add up to the limit at most:
no tokenizer measured gives more, those that normalize their input included (#707). A chunk
already stored whole is not counted, so an unchanged re-ingest of chunks that fit sends nothing; a chunk that was
split is counted and split again, and its pieces are then found stored. Each piece of an over-length input costs a
few more requests, each a few times the piece at most. The requests share
one kept-alive connection. On llama.cpp b12048 a `/tokenize` call took 0.2 to 0.9 ms at the median (up to 3.8 ms)
on loopback, and it takes no embedding slot.

### Several embedder URLs

`KNOWLEDGE_BASE_EMBED_URLS` declares an ordered list where `KNOWLEDGE_BASE_EMBED_URL` declares one (the two exclude
each other; the single URL is never split, so no existing value changes meaning). It is for `openai_compat`, `openai` and
`llama.cpp`; `ollama` and `onnx` refuse it. Every URL shares the model, the key, the served artifact and the batch
size: that the URLs serve the same vectors is the operator's declaration (dutiona/infra#201), and KB never compares
them. A search with every URL down raises, as with one URL: KB has no full-text fallback for it.

Each embedding operation (an embed with its `/tokenize` counts and cuts, or an ingest split) runs whole on one URL and
restarts whole on the next when the URL fails, so a vector or a count never mixes URLs.

| The URL answers | What happens |
| --------------- | ------------ |
| A vector, or a zero-norm vector (a per-input `None`, as with one URL) | The call ends; the URL is up |
| 400, 413 or 422 | The call ends with that answer, the input being at fault; the URL is up and no other URL is tried |
| No connection, no answer, 401 or 403, any other non-2xx, a 2xx with no usable vector (wrong width, a wrong number of results, a NaN or an infinity), or no `/tokenize` for an input that must be counted | The URL failed: the same call tries the next URL at once |

A KB-local error (the SSRF floor, a missing key source, an input nothing fits in) is the same at every URL: it ends the
call and changes no state. A failed URL is ordered after the ones that are up, never skipped, so a call fails only after
asking every URL once. It rests for 1 s, doubling to 60 s, and is retried by a real call, one claimed per step:
no request is sent only to find out. It leads again when it answers. The requests that
[keep a connection open](#the-connection-to-the-embedder) change no URL's state. A call queued behind a hung request on a URL that then fails
gives the URL up unsent and asks the next, instead of each sending to it in turn. When every URL fails, the error that
asks the most of a retry is raised unchanged: a rejected key, then an answer with no vector, then no answer, then no
connection. A client with two or more URLs gives up connecting (TCP and TLS, not the name lookup) after 250 ms, so a
black-holed URL fails over. A call that meets a failed first URL pays one round trip more (250 ms for a black hole); a
trial costs the same once per step; a pooled connection to a host that vanished, or a gateway that accepts and never
answers, holds an ingestion up to the 120 s read timeout once. Gateways in front of one embedder must route `/tokenize`,
answer 502, 503 or 504 promptly when their upstream is gone, and never answer 400, 413 or 422 for their own failures.

A search has a [deadline](searching.md#search-deadline), and a URL that has not answered within its share of it, the wait
in its queue included, failed for the searches only. They keep their own record of which URL is down, so an expired search
never makes an ingestion start a document again. A URL that an ingestion keeps busy for a whole share counts as down for
them too, for 1 s at first, and they use the next URL meanwhile.

Only state changes are logged, as a WARN: `an embedder URL failed; it is tried after the others until it answers
again` and `an embedder URL answers again`, naming the URL by its position (`entry 1 of 2`) and `host:port`, then
`searches` when the record is theirs, with the status or the exception class and never the URL. `config` records the
first URL: moving it is a `rebind` with the server stopped, while changing the fallbacks behind it needs only a restart. An older KB image given only
`KNOWLEDGE_BASE_EMBED_URLS` finds no URL and exits 78; given both variables it silently uses `KNOWLEDGE_BASE_EMBED_URL`,
so never leave both.

### The connection to the embedder

`knowledge-base --http` keeps a connection open to each URL of an `openai_compat`, `openai` or `llama.cpp` embedder, so that
a search rarely waits for a new one: with the embedder 104 ms away, 0.33 to 0.36 s before the answer, against 0.10 s. It sends
each URL a `HEAD /health` when it starts and every 60 s, without the key, and keeps a silent connection for 150 s. A URL
that does not answer within 5 s (5 s for each read behind an environment proxy) is given up until the next time. It holds up
no other, and no answer changes which URL is asked first. The commands and the stdio server
send none, and drop a silent connection after 5 s.

- **A proxy between KB and the embedder** must keep a silent connection for more than 60 s.
- **A llama-server reached directly** closes one after 5 s (b12048), so a search after a longer silence opens a new one, as
  it would without this.
- **A connection that broke** before its answer was whole: with one URL the request is sent once more, on a new connection; with several,
  the next URL is asked. A request that got no answer in time is not repeated.

Vectors are asked for in base64 (`encoding_format`), a quarter of their size as numbers, and taken in either form. A server
that answers 400 or 422 is asked again without the field. When that works, the field is left out for this URL until KB
restarts, so an input that the server refuses for itself costs two requests.

### How much KB sends at once

With `openai_compat`, `openai` or `llama.cpp`, each `/v1/embeddings` request carries
`KNOWLEDGE_BASE_EMBED_BATCH_SIZE` inputs (default `1`), and each KB process keeps one request in flight per
embedder URL: concurrent tool calls take turns, first come first served. Each other KB process using the same embedder
(a `knowledge-base-ingest` run beside the server, a stdio session beside the HTTP server) adds one more. llama-server queues a request's inputs ahead of a later
request's, so a query from another client sharing the embedder waits for the whole request in flight. Measured on a
CPU build of llama.cpp b12048 with about 600-token chunks, a concurrent one-input query waited 219 s at the 95th
percentile behind a 512-input request and 428 ms behind one input, while KB embedded the same chunks per second at
every size. Raise it only for an embedder nobody else queries, or one with a request-rate limit. Under `ollama`
and `onnx` it is refused at startup: they keep their own batches of 32.
