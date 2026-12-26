"""The golden set's metrics (#250). It opens no store: it reads questions and the ranks ``replay.run`` returned."""

from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass

from . import golden

CUTS = (5, 10, 20)


@dataclass(frozen=True)
class Score:
    coverage: dict[int, float]  # at k: 1 when every part has a grade-2 passage in the first k
    recall: dict[int, float]  # at k: the share of parts that do
    ndcg10: float
    mrr: float  # the first grade-2 passage, 0 beyond the ranks recorded


def score(question: golden.Question, ranks: dict[str, int]) -> Score:
    """*question*'s scores for the *ranks* of its judged passages (a passage not found has no rank)."""
    parts = sorted({judgment.part for judgment in question.judgments})
    full = {judgment.content_hash: judgment.part for judgment in question.judgments if judgment.relevance == 2}
    answerable = bool(parts) and set(full.values()) == set(parts)  # else a missed question: never covered
    coverage, recall = {}, {}
    for k in CUTS:
        found = {part for content_hash, part in full.items() if ranks.get(content_hash, math.inf) <= k}
        recall[k] = len(found) / len(parts) if parts else 0.0
        coverage[k] = float(answerable and len(found) == len(parts))
    grades = {judgment.content_hash: judgment.relevance for judgment in question.judgments}
    dcg = sum((2**grade - 1) / math.log2(ranks[h] + 1) for h, grade in grades.items() if ranks.get(h, math.inf) <= 10)
    ideal = sum((2**grade - 1) / math.log2(i + 2) for i, grade in enumerate(sorted(grades.values(), reverse=True)[:10]))
    first = min((ranks[h] for h in full if h in ranks), default=None)
    return Score(coverage, recall, dcg / ideal if ideal else 0.0, 1 / first if first else 0.0)


@dataclass(frozen=True)
class Paired:
    lost: list[str]  # answered in the first 10 before, not after
    gained: list[str]
    mean: float  # of nDCG@10, after minus before
    low: float  # its 95% bootstrap interval
    high: float


def paired(before: dict[str, Score], after: dict[str, Score]) -> Paired:
    """What changed between two runs of the same questions: the answers lost and gained in the first 10, and the mean
    nDCG@10 difference with a 95% bootstrap interval (10,000 resamples of the questions, fixed seed)."""
    ids = sorted(before)
    lost = [i for i in ids if before[i].coverage[10] > after[i].coverage[10]]
    gained = [i for i in ids if before[i].coverage[10] < after[i].coverage[10]]
    differences = [after[i].ndcg10 - before[i].ndcg10 for i in ids]
    rng = random.Random(250)  # a reproducible resampling
    means = sorted(sum(rng.choices(differences, k=len(ids))) / len(ids) for _ in range(10_000))
    return Paired(lost, gained, sum(differences) / len(ids), means[249], means[9749])


def _mean(values: list[float]) -> str:
    return f"{sum(values) / len(values):.3f}" if values else "n/a"


def render(questions: list[golden.Question], baseline: dict) -> str:
    """The baseline page's block: every number it shows comes from *baseline*, the recorded run."""
    runs, where = baseline["runs"], baseline["recorded_on"]
    scored = [question for question in questions if question.scored]
    table = {
        name: {question.id: score(question, ranks[question.id]) for question in scored}
        for name, ranks in runs.items()
        if name != "nearest"
    }
    owner = sum(question.judged_by == "owner" for question in questions)
    lines = [
        f"Snapshot `{baseline['snapshot_sha256']}`, recorded on {where['machine']} with SQLite {where['sqlite']}"
        f" and sqlite-vec {where['sqlite_vec']}.",
        "",
        f"**{owner} of {len(questions)} questions were judged by the owner: provisional. Use these numbers to compare"
        " two versions of search, not as its quality.**",
        "",
        f"{len(scored)} scored questions, and {len(questions) - len(scored)} that the corpus cannot answer.",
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
    lines += ["", "| Category, hybrid | Questions | Coverage@10 | nDCG@10 |", "| --- | ---: | ---: | ---: |"]
    for category in golden.CATEGORIES:
        found = [table["corpus/hybrid"][question.id] for question in scored if question.category == category]
        if found:
            covered, gain = _mean([s.coverage[10] for s in found]), _mean([s.ndcg10 for s in found])
            lines.append(f"| {category} | {len(found)} | {covered} | {gain} |")
    in_a_leg = sum(max(table["corpus/fts"][q.id].coverage[20], table["corpus/vec"][q.id].coverage[20]) for q in scored)
    lines += [
        "",
        f"Answers in the first 20 of the keyword or the vector leg: {in_a_leg:.0f} of {len(scored)}.",
        "",
        "| Folder boost, on against off | Lost with the boost | Gained with the boost | nDCG@10, on minus off |",
        "| --- | ---: | ---: | --- |",
    ]
    for mode in ("vec", "hybrid"):
        for store, variant in (
            ("the corpus as it is", "corpus"),
            ("half of the documents outside the folders", "half_moved"),
        ):
            change = paired(table[f"{variant}_no_boost/{mode}"], table[f"{variant}/{mode}"])
            lines.append(
                f"| {mode}, {store} | {len(change.lost)} | {len(change.gained)} |"
                f" {change.mean:+.3f} [{change.low:+.3f}, {change.high:+.3f}] |"
            )
    near = {question.scored: [] for question in questions}
    for question in questions:
        near[question.scored].append(runs["nearest"][question.id])
    lines.append("")
    if near.get(True) and near.get(False):
        median = statistics.median(near[True])
        closer = sum(distance < median for distance in near[False])
        lines.append(
            f"Distance to the nearest passage, median: {median:.3f} for the scored questions,"
            f" {statistics.median(near[False]):.3f} for those the corpus cannot answer, {closer} of which are nearer"
            " than the scored median."
        )
    return "\n".join(lines).rstrip() + "\n"
