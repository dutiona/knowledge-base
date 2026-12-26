# Roadmap

The order of the work, for a reader of the repository. The source is the body of the master epic,
[#471](https://github.com/dutiona/knowledge-base/issues/471), with its reasons and risks. When the order
changes there, change this page with it. Live status is in the issues, not here.

**What this is for.** The papers come first, and the owner's own research practice second. A tool for others is
not a goal at present. When two items compete, the one that real use calls for goes first.

## Tracks

An epic groups work by theme; a track says when it can start.

```mermaid
graph LR
    T0["T0 #528<br/>corpus and daily use"] --> T1["T1 #529<br/>evaluation"]
    T1 --> T2["T2 #472<br/>search"]
    T1 --> T3["T3 #475, #481, #476<br/>ingestion fidelity"]
    T0 -->|code in the corpus| T5["T5 #107<br/>code as corpus"]
    T1 -->|about 10,000 chunks and a golden set| T6["T6 #494<br/>geometric retrieval"]
    T4["T4 #478<br/>trust and provenance"]
```

| Track | Epics | What it answers | Starts when |
| --- | --- | --- | --- |
| **T0** | #528 | Does the pipeline survive real documents? | now |
| **T1** | #529 | Where does search lose the right passage? | T0 gives it a corpus and real questions |
| **T2** | #472, with #474 and #473 | Which search changes help on this corpus? | T1, for each change |
| **T3** | #475, #481, #476 | Can a loss at parsing be recovered later? | the parser comparison (#534) decides, T1 measures |
| **T4** | #478, its first tier | Can a stored document inject instructions? | now: security waits for nothing |
| **T5** | #107 | What do links between papers, code and notes give? | code is in the corpus |
| **T6** | #494 | Does correcting the embedding space help here? | the corpus has about 10,000 chunks, and a golden set exists |

Beside the tracks: the memory-engine integration (#477) and the parked research (#479), as occasions come.

## Rules

- **Measured first.** A change meant to improve search (T2, T3, T6) merges only with its effect measured on T1. A
  gain reported elsewhere is a reason to try it, never to ship it.
- **Parked with a trigger.** What waits says what would start it, in its own epic: scale and serving (#530), the
  second tier of #478, and the later geometric epics (#496, #497, #498).

The phases that ordered the work before (1 to 4, 3A to 3I), with their issue index, are in this file as of commit
`a1712fc`: `git show a1712fc:ROADMAP.md`.
