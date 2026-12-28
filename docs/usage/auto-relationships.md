# Closest Papers

For each registered paper, the store links the 5 papers closest to it in its folder, and the 3 closest in other folders. They are `similar` links, with the closeness as their confidence. No model runs for it: it compares the vectors that the ingest stored.

**What a closest paper is.** A paper whose text, taken as a whole, is close in meaning to this one's. It does not say that one builds on the other, that they agree, or that either cites the other: [citations](relationships-conclusions.md#citations) say that. They are linked however far they are, so a paper with nothing near it has closest papers too. There are fewer than 5 or 3 when its folder, or the other folders, hold fewer other papers with usable text.

## The rule

- A paper's vector is the mean of its passages' vectors, each taken by its direction alone. The passages are those of its files' current text; figures do not count, and a passage that two of its files hold counts once.
- The closeness of two papers is the cosine of the angle between their vectors. It is stored from 0 to 1: a negative one is stored as 0.
- A paper's folder is the folder of its primary file, by its whole path: two folders of the same name in different places are two.
- A link goes one way, from a paper to its neighbour. B can be among A's closest without A being among B's. To read a paper's closest papers, take the `similar` links that leave it: `get_relationships_tool` with `direction: "outgoing"`.
- A paper without a file, or whose passages have no vector, has no closest paper and is nobody's.

There is no bar to pass: the closeness only ranks. The raw cosine of an embedding model is biased, so a value means little by itself, and it cannot be compared between two models. [ADR-0017](../design/adr/0017-cross-layer-faithful-metric-and-derived-structure-parity-policy.md) asks for corrected vectors here as elsewhere, which is dutiona/knowledge-base#494.

## When it runs

In the same pass as the [citations](relationships-conclusions.md#citations), for all papers at once: after a paper is registered with a `source_uri`, after a paper's file is ingested again, when `scan_relationships` asks for it, and with `knowledge-base-ingest link-papers` while the server is stopped.

```json
{
  "name": "register_paper_tool",
  "arguments": {
    "title": "Paper Title",
    "source_uri": "/path/to/paper.pdf",
    "skip_links": true
  }
}
```

`skip_links` leaves the pass out, for bulk imports. Run `scan_relationships` or `link-papers` after them.

**Each pass replaces every `similar` link**, those added by hand included. It leaves the other types as they are.

**After a change of embedding model** (`promote_embed_space_tool`, `knowledge-base-ingest re-embed`), the store has no `similar` link until the next pass.

**What it costs.** One pass reads every stored vector once, whatever the number of papers that changed: 11 to 16 seconds of processor time for 260 papers and 40,000 passages on a Mac mini, nearly all of it spent by sqlite-vec on the reading. It holds no lock meanwhile, and the writing takes some milliseconds. Requests that wait share one pass.

## Beside `suggest_relationships_tool`

That tool reads one paper's text and proposes links from DOIs, title words, and authors with years; it stores nothing. The pass stores what it finds.
