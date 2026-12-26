"""The golden set's metrics (#250). It opens no store: it reads questions and the ranks ``replay.run`` returned."""

from __future__ import annotations

import math
import random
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
