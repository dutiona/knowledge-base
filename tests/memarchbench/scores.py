"""The golden set's metrics (#250). It opens no store: it reads questions and the ranks ``replay.run`` returned."""

from __future__ import annotations

import math
from dataclasses import dataclass

from . import golden

CUTS = (5, 10, 20)


@dataclass(frozen=True)
class Score:
    coverage: dict[int, float]  # at k: 1 when every part has a grade-2 passage in the first k
    recall: dict[int, float]  # at k: the share of parts that do
    ndcg10: float
    mrr: float  # the first grade-2 passage, 0 beyond the ranks recorded


def missed(question: golden.Question) -> bool:
    """Whether a part of *question* has no passage that answers it fully: such a question is never covered."""
    full = {judgment.part for judgment in question.judgments if judgment.relevance == 2}
    return full != set(range(1, question.parts + 1))


def score(question: golden.Question, ranks: dict[str, int]) -> Score:
    """*question*'s scores for the *ranks* of its judged passages (a passage not found has no rank)."""
    full = [(judgment.content_hash, judgment.part) for judgment in question.judgments if judgment.relevance == 2]
    coverage, recall = {}, {}
    for k in CUTS:
        found = {part for content_hash, part in full if ranks.get(content_hash, math.inf) <= k}
        recall[k] = len(found) / question.parts
        coverage[k] = float(len(found) == question.parts)  # a part no passage answers is never found
    grades: dict[str, int] = {}  # a passage judged for two parts counts once, with the higher grade
    for judgment in question.judgments:
        grades[judgment.content_hash] = max(judgment.relevance, grades.get(judgment.content_hash, 0))
    dcg = sum((2**grade - 1) / math.log2(ranks[h] + 1) for h, grade in grades.items() if ranks.get(h, math.inf) <= 10)
    ideal = sum((2**grade - 1) / math.log2(i + 2) for i, grade in enumerate(sorted(grades.values(), reverse=True)[:10]))
    first = min((ranks[h] for h, _part in full if h in ranks), default=None)
    return Score(coverage, recall, dcg / ideal if ideal else 0.0, 1 / first if first else 0.0)


#: The heading of each named set. The French questions are on three documents: the heading says so wherever they
#: are reported.
SET_TITLES = {"tables": "Tables, one question a paper", "french-theses": "French, on three theses"}


def _mean(values: list[float]) -> str:
    return f"{sum(values) / len(values):.3f}"


def _legs(questions: list[golden.Question], runs: dict) -> list[str]:
    """What the page says of one set of scored *questions*: the metrics of each leg, and what no leg finds."""
    table = {
        name: {question.id: score(question, ranks[question.id]) for question in questions}
        for name, ranks in runs.items()
    }
    lines = [
        f"{len(questions)} scored questions; for {sum(map(missed, questions))} of them no passage states the whole"
        " answer, so their Coverage is 0.",
        "",
        "| Leg | Coverage@5 | Coverage@10 | Coverage@20 | Recall@5 | Recall@10 | Recall@20 | nDCG@10 | MRR |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for leg in ("fts", "vec", "hybrid"):
        found = list(table[f"corpus/{leg}"].values())
        cells = [_mean([s.coverage[k] for s in found]) for k in CUTS] + [
            _mean([s.recall[k] for s in found]) for k in CUTS
        ]
        lines.append(
            f"| {leg} | {' | '.join(cells)} | {_mean([s.ndcg10 for s in found])} | {_mean([s.mrr for s in found])} |"
        )
    in_a_leg = sum(
        max(table["corpus/fts"][q.id].coverage[20], table["corpus/vec"][q.id].coverage[20]) for q in questions
    )
    lines += ["", f"Answers in the first 20 of the keyword or the vector leg: {in_a_leg:.0f} of {len(questions)}."]
    if unseen := [q.id for q in questions if not any(ranks[q.id] for ranks in runs.values())]:
        lines += ["", f"No judged passage in the first 20 of any leg: {', '.join(unseen)}."]
    return lines


def render(questions: list[golden.Question], baseline: dict) -> str:
    """The baseline page's block: every number it shows comes from *baseline*, the recorded run."""
    where = baseline["recorded_on"]
    owner = sum(question.judged_by == "owner" for question in questions)
    lines = [
        f"Snapshot `{baseline['snapshot_sha256']}`, recorded on {where['machine']} with SQLite {where['sqlite']}"
        f" and sqlite-vec {where['sqlite_vec']}.",
        "",
        f"**{owner} of {len(questions)} questions were judged by the owner: provisional. Use these numbers to compare"
        " two versions of search, not as its quality.**",
    ]
    if unscored := sum(not question.scored for question in questions):
        lines += ["", f"Questions the corpus cannot answer, kept unscored: {unscored}."]
    scored = [question for question in questions if question.scored]
    first = [q for q in scored if not q.set]  # a named set is reported apart, so that these two stay comparable (#811)
    for title, group in (
        ("Questions that name their paper's own terms", [q for q in first if q.category == "named_terms"]),
        ("Hard questions", [q for q in first if q.category != "named_terms"]),
        *((SET_TITLES[name], [q for q in scored if q.set == name]) for name in golden.SETS),
    ):
        if group:
            lines += ["", f"### {title}", "", *_legs(group, baseline["runs"])]
    return "\n".join(lines).rstrip() + "\n"
