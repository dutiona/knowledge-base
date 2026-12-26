# Auto-Relationship Discovery

Automatic discovery of `"similar"` relationships between papers via chunk embedding similarity.

> **Off by default.** The threshold below is on the raw cosine of the embeddings, which is biased: unrelated papers can
> pass it. The scan comes back once the experiments on corrected vectors pass and #494 replaces that threshold. Until
> then no `similar` relationship is created: a queued job ends with `{"status": "disabled"}`, and `scan_relationships`
> says so and submits nothing. To run it anyway, add this row to the store's `config` table; without it, or with any
> other value, the scan is off:
>
> ```sql
> INSERT OR REPLACE INTO config (key, value) VALUES ('auto_relate_enabled', 'true');
> ```
>
> The rest of this page describes the scan when it is on.

## How It Works

For a given paper, the system:

1. Fetches all chunk embeddings for that paper
2. Fetches chunk embeddings for every other paper in the corpus
3. Computes pairwise cosine similarities between all chunk pairs
4. Takes the **top-3 highest similarities** and averages them (top-k average)
5. If the average exceeds the **propose threshold** (default 0.82), creates a `"similar"` relationship with the score as confidence

The top-3 average is robust against single-chunk outliers (boilerplate, bibliography) while still capturing strong local similarity signals.

## Automatic Trigger

When you register a paper with `register_paper_tool` and provide a `source_uri`, an `auto_relate` background job is automatically scheduled. This compares the new paper against all existing papers.

```json
{
  "name": "register_paper_tool",
  "arguments": {
    "title": "Attention Is All You Need",
    "source_uri": "/path/to/attention.pdf"
  }
}
```

To skip the automatic scan (useful for bulk imports), set `skip_auto_relate: true`:

```json
{
  "name": "register_paper_tool",
  "arguments": {
    "title": "Paper Title",
    "source_uri": "/path/to/paper.pdf",
    "skip_auto_relate": true
  }
}
```

## Manual Scanning

### Single paper (1×M)

```json
{
  "name": "scan_relationships",
  "arguments": { "paper_id": 42 }
}
```

### Full corpus (N×M)

```json
{
  "name": "scan_relationships",
  "arguments": {}
}
```

Full scan submits one background job per paper. Direction normalization (source < target for `"similar"`) prevents duplicate edges. Job deduplication prevents re-queuing papers that already have a pending scan.

## Configuration

Thresholds are stored in the `config` table and tuned for the default `bge-m3` embedding model:

| Key                             | Default | Description                                                      |
| ------------------------------- | ------- | ---------------------------------------------------------------- |
| `auto_relate_enabled`           | no row  | The scan runs only when this is `true`                           |
| `auto_relate_propose_threshold` | `0.82`  | Minimum top-3 average cosine similarity to create a relationship |
| `auto_relate_accept_threshold`  | `0.95`  | Reserved for future `status` column (proposed vs auto-accepted)  |

Different embedding models have different cosine similarity distributions. If you switch models (`knowledge-base-ingest re-embed`), adjust these thresholds accordingly.

Two papers are compared on the passages they do not share, so a common footer neither links them nor keeps them apart. A pair with no other passage, such as two registrations of one file, is skipped.

## Stale Relationship Cleanup

- **On reingest:** All `"similar"` relationships for papers linked to the reingested file are deleted, and new `auto_relate` jobs are scheduled automatically.
- **On re-embed:** All `"similar"` relationships corpus-wide are deleted (the embedding space changed). `scan_relationships()` recomputes them.
- Other relationship types (`cites`, `extends`, etc.) are never affected.

## Relationship to `suggest_relationships`

These are complementary tools:

| Tool                                | Signal                                            | Strength                 |
| ----------------------------------- | ------------------------------------------------- | ------------------------ |
| `suggest_relationships`             | DOI matching, title words, author+year heuristics | Precise for citations    |
| `scan_relationships` / auto-trigger | Chunk embedding cosine similarity                 | Broad content similarity |

A paper can have both a `"cites"` relationship (from `suggest_relationships`) and a `"similar"` relationship (from auto-discovery) with the same target.

## Direction Semantics

`"similar"` relationships are stored with the lower paper ID as source. Since similarity is symmetric, always query with `direction="both"` (the default) to see all similar edges for a paper.
