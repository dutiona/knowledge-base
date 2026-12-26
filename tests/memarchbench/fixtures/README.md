# Golden set fixtures (#250)

Known-answer questions on the published papers of the corpus, replayed offline against one snapshot of the store.
The numbers they give are on one page, [the retrieval baseline](../../../docs/reference/retrieval-baseline.md); this
file holds the format and the procedures, and repeats none of those numbers.

| File | Holds |
| --- | --- |
| `golden_queries.jsonl` | the questions and their judgments, format v2 below |
| `golden_vectors.jsonl` | one query vector per question, and the identity of the embedder that made them |
| `golden_baseline.json` | the snapshot's sha256, where the run was recorded, and the recorded ranks |

## Format v2

One JSON object per line. An unknown field is refused, and so is anything that could publish private text: the loader
(`golden.load_questions`) lists every broken rule by question id.

```json
{"schema": 2, "id": "q0031", "query": "…", "source": "seeded", "type": "comparison", "category": "same_subject",
 "judged_by": "model", "answer_note": "one sentence, in our own words",
 "judgments": [{"doc": "agent-memory/gavish2014optimal.pdf", "content_hash": "0123456789abcdef", "relevance": 2, "part": 1}]}
```

- `type`: `single_hop`, `multi_hop`, `comparison` or `temporal`.
- `category`: `named_terms` (the question names its paper's own terms), `paraphrase`, `same_subject` (two papers, one
  part each), `table_or_footnote`, `unanswerable`.
- `judgments`: the passages that answer, never their text. `doc` is the last two components of the passage's source
  URI and must be in a folder of published papers (`golden.PUBLIC_FOLDERS`); `content_hash` is the store's 16-character
  hash of the passage; `relevance` is 2 (answers the part fully), 1 (in part) or 0 (rejected); `part` (default 1) is
  the fact the passage gives. Passages of one part are alternatives; an answer needs every part.
- An `unanswerable` question has no judgment and is not scored. Any other question is scored: *judged* when every part
  has a grade-2 passage, *missed* otherwise (it can never be covered, and it is kept). A draft is not committed.
- `judged_by`: `model` or `owner`. A line judged by a model is **provisional**: the set may compare two versions of
  search, never state how good search is.
- `source`: `seeded`. Queries from the query log are the set's first source, and they are not here yet: a `query_log`
  line is refused until its release rule exists, so that no real query is published by accident.
- `answer_note`: the expected answer in our own words. No verbatim text of a paper is ever committed.
