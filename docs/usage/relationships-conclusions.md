# Relationships and Conclusions

## Relationship Types

Eight typed edges connect papers:

| Type          | Meaning                                             |
| ------------- | --------------------------------------------------- |
| `extends`     | Builds upon the target paper's work                 |
| `contradicts` | Presents conflicting findings                       |
| `replicates`  | Reproduces or validates results                     |
| `cites`       | References the target paper ([found in its text](#citations)) |
| `compares`    | Evaluates against the target paper's approach       |
| `applies`     | Uses the target paper's method in a new domain      |
| `implements`  | Provides an implementation of the target paper      |
| `similar`     | Close in meaning as a whole ([made by the store](auto-relationships.md)) |

`cites` links are found in the papers' text, and can be added by hand too. `similar` links go from a paper to its [closest papers](auto-relationships.md), and each pass makes them anew. The other types are added by hand.

## Citations

The store finds which of its papers cite which, from their stored text, with no model and no request to a service. A paper cites a stored paper when that paper's title stands in one of its passages, or failing that its DOI. Each link made this way has the passage that shows it as evidence: the last one of the paper that does, since the reference list stands at the end.

When it runs, for all registered papers at once:

- after `register_paper_tool` with a `source_uri`, and after an `ingest` or a `reingest` of a paper's file, as a background job; the `ingest` and `reingest` commands wait for it;
- in `knowledge-base-ingest register-papers`, once, after the whole list;
- when you run `knowledge-base-ingest link-papers`, with the server stopped. Do so after registering many papers with `skip_links`, or after `correct-papers`.

```console
$ knowledge-base-ingest link-papers
{
  "citations": 529,
  "citations_added": 12,
  "citations_unsupported": 0,
  "closest_links": 2075
}
```

The same pass makes the closest papers. It reads first, and holds no lock meanwhile; the writing takes a fraction of a second.

The rule:

- Titles and passages are compared by their letters and digits only, so case, hyphens, line breaks and markup do not count.
- A title under 30 letters and digits also needs its first author's surname close by. One under 12 is never matched, only its DOI is.
- The cited paper is at most one year younger than the citing one, when the store knows both years. A paper whose title contains the other's, such as an extended version, is not taken as cited.

**What it misses:** a reference whose title is printed otherwise than the store has it, such as a preprint's earlier title or an abbreviation. How many it misses has not been counted.

**What it can get wrong:** a title that stands whole inside another work's title counts as named, and so does a DOI that goes on after a hyphen or another sign, as `10.1000/abc` in `10.1000/abc-2`. Readers who saw only the passage and the cited work found no wrong citation among the last 40 and 52 they read.

**No citation is deleted.** The store does not record whether a person or the pass made a link, so for citations the pass only adds. `citations_unsupported` counts the stored citations that the text does not show today: those that a person added for another reason, and those that a corrected title or a new text no longer supports. No tool removes a citation; with the server stopped, SQL does: `DELETE FROM relationships WHERE id = ...`, the id being the one `get_relationships_tool` gives.

A link that is there keeps its confidence. Its evidence changes only when it has none, or when that passage has left the paper's current text.

## From One Paper to the Next

`related_papers` takes the `source_uri` of a search result and lists the papers linked to that paper: those it cites, those that cite it, and its closest papers. Each has its own `document` name, to ask with in turn. Sessions on other machines have it too, over HTTP.

```json
{ "name": "related_papers", "arguments": { "document": "corpus:/topology/a.pdf" } }
```

- **Closeness is an order, not a percentage.** On a store of 260 papers, half of the pairs from two different folders are above 0.50. The closest papers are listed however far they are.
- **An empty list proves nothing.** A citation can be missed, and the links are made only by a pass that follows an ingest: `warning` says when none may have run.

## Adding Relationships

```json
{
  "name": "add_relationship_tool",
  "arguments": {
    "source_paper_id": 1,
    "target_paper_id": 2,
    "relation_type": "extends",
    "confidence": 0.9,
    "evidence_chunk_id": 42
  }
}
```

Relationships upsert on `(source_paper_id, target_paper_id, relation_type)` -- adding the same relationship again updates the confidence and evidence_chunk_id rather than creating a duplicate.

`confidence` must be between 0.0 and 1.0.

## Querying Relationships

```json
{
  "name": "get_relationships_tool",
  "arguments": {
    "paper_id": 1,
    "direction": "outgoing"
  }
}
```

Three direction modes:

- **`outgoing`** -- Relationships where this paper is the source
- **`incoming`** -- Relationships where this paper is the target
- **`both`** (default) -- Both directions

Filter by type:

```json
{
  "name": "get_relationships_tool",
  "arguments": {
    "paper_id": 1,
    "relation_type": "cites",
    "direction": "outgoing"
  }
}
```

Results include both paper titles and, when an evidence_chunk_id is set, the evidence chunk's content.

## Auto-Suggestion

The `suggest_relationships_tool` analyzes a paper's text to suggest citation relationships with other registered papers. It stores nothing, and its rules are looser than those of the [citations](#citations) above: read a suggestion before you add it.

```json
{
  "name": "suggest_relationships_tool",
  "arguments": { "paper_id": 1 }
}
```

Three matching strategies (applied in order):

1. **DOI matching** (confidence 0.9) -- Extracts DOIs from the paper text and matches against registered papers' DOIs. Highest precision.
2. **Title word-ratio** (confidence 0.3-0.6) -- Compares other papers' title words (excluding stopwords and short words) against the paper text. Requires >= 60% match ratio and at least 2 meaningful words.
3. **Author+year heuristic** (confidence 0.4) -- Extracts parenthetical and narrative citations (e.g., "(Vaswani et al., 2017)", "Vaswani (2017)") and matches surname+year against registered papers' author lists.

The response includes:

- `suggestions` -- Candidate relationships with target paper, confidence, and match method
- `unmatched` -- DOIs found in text that don't match any registered paper (useful for identifying papers to register)

Existing `cites` relationships are excluded from suggestions.

## Recording Conclusions

Conclusions are evidence-chained claims linked to source chunks:

```json
{
  "name": "record_conclusion_tool",
  "arguments": {
    "claim": "ViT outperforms ResNet on ImageNet when pretrained on JFT-300M",
    "confidence": 0.85,
    "source_chunk_ids": [12, 45, 67],
    "session_context": "Comparing Table 2 results across papers"
  }
}
```

All referenced chunk IDs are validated before insertion -- missing IDs return an error.

## Supersession

When a conclusion is revised, supersede it rather than deleting:

```json
{
  "name": "supersede_conclusion_tool",
  "arguments": {
    "old_conclusion_id": 5,
    "new_claim": "ViT outperforms ResNet on ImageNet with sufficient pretraining data (>100M images)",
    "confidence": 0.92,
    "source_chunk_ids": [12, 45, 67, 89]
  }
}
```

This atomically creates a new conclusion and marks the old one's `superseded_by` field. A conclusion that is already superseded cannot be superseded again -- you must supersede the latest in the chain.

### When the evidence is deleted

Re-ingesting a document, even an unchanged one, or removing it deletes its chunks, and a conclusion loses the evidence it had there. It stays current while it has other evidence. One left with none is never returned by default again:

- if it had superseded a conclusion that is still stored, it is kept as **withdrawn** (`"withdrawn": true`), so the older claim stays superseded. When it was the latest of its chain, the chain has no current conclusion until you supersede the withdrawn one with a new claim;
- otherwise it is deleted, as is a withdrawn one once every conclusion it had superseded is gone.

## Evidence Chains

Follow the full supersession chain for any conclusion (oldest to newest):

```json
{
  "name": "get_conclusion_chain_tool",
  "arguments": { "conclusion_id": 5 }
}
```

The chain traversal works from any conclusion in the chain -- it walks backward to find the root, then forward to the latest version. Each entry includes the claim, confidence, evidence chunk IDs, session context, timestamp, and whether it is withdrawn.

## Filtering Conclusions

```json
{
  "name": "get_conclusions_tool",
  "arguments": {
    "keyword": "transformer",
    "min_confidence": 0.7,
    "include_superseded": false
  }
}
```

- **`keyword`** -- Substring match on the claim text
- **`min_confidence`** -- Minimum confidence threshold (default 0.0)
- **`include_superseded`** -- Whether to include superseded and withdrawn conclusions (default false)

Results are ordered by creation date (newest first) and include resolved source chunk content.
