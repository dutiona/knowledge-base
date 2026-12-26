"""The golden set's metrics (#250), checked against values worked by hand."""

from __future__ import annotations

import pytest

from tests.memarchbench import golden, scores

A, B, C = "a" * 16, "b" * 16, "c" * 16


def _question(*judgments: tuple[str, int, int], category: str = "paraphrase") -> golden.Question:
    made = tuple(
        golden.Judgment("agent-memory/a.pdf", content_hash, grade, part) for content_hash, grade, part in judgments
    )
    return golden.Question("q1", "a question", "multi_hop", category, "model", made)


def test_a_two_part_question_by_hand():
    """Part 1 fully at rank 1 and partly at rank 3, part 2 fully at rank 7."""
    score = scores.score(_question((A, 2, 1), (B, 1, 1), (C, 2, 2)), {A: 1, B: 3, C: 7})

    assert score.coverage == {5: 0.0, 10: 1.0, 20: 1.0}
    assert score.recall == {5: 0.5, 10: 1.0, 20: 1.0}
    assert score.mrr == 1.0
    # DCG 3/log2(2) + 1/log2(4) + 3/log2(8) = 4.5; ideal order 2, 2, 1: 3 + 3/log2(3) + 1/2 = 5.3928
    assert score.ndcg10 == pytest.approx(0.8344, abs=1e-4)


def test_a_question_with_no_judgment_scores_nothing():
    score = scores.score(_question(), {})
    assert (score.coverage, score.recall, score.mrr, score.ndcg10) == ({5: 0.0, 10: 0.0, 20: 0.0},) * 2 + (0.0, 0.0)


def test_a_question_judged_for_one_part_only_is_never_covered_and_recalls_that_part():
    """Part 2 has only a partial passage: the question is missed, whatever is found."""
    score = scores.score(_question((A, 2, 1), (B, 1, 2)), {A: 2, B: 1})
    assert score.coverage == {5: 0.0, 10: 0.0, 20: 0.0}
    assert score.recall == {5: 0.5, 10: 0.5, 20: 0.5}
    assert score.mrr == 0.5


def test_a_passage_beyond_the_tenth_rank_counts_for_coverage_at_20_only():
    score = scores.score(_question((A, 2, 1)), {A: 14})
    assert score.coverage == {5: 0.0, 10: 0.0, 20: 1.0}
    assert (score.ndcg10, score.mrr) == (0.0, pytest.approx(1 / 14))


def _scores(*ranks: int | None) -> dict[str, scores.Score]:
    question = _question((A, 2, 1))
    return {f"q{n}": scores.score(question, {} if rank is None else {A: rank}) for n, rank in enumerate(ranks)}


def test_two_equal_runs_differ_by_nothing():
    same = scores.paired(_scores(1, 4, None), _scores(1, 4, None))
    assert (same.lost, same.gained, same.mean, same.low, same.high) == ([], [], 0.0, 0.0, 0.0)


def test_losing_every_answer_is_minus_one_with_no_doubt():
    worse = scores.paired(_scores(1, 1, 1), _scores(None, None, None))
    assert (worse.lost, worse.gained) == (["q0", "q1", "q2"], [])
    assert (worse.mean, worse.low, worse.high) == (-1.0, -1.0, -1.0)


def test_a_gain_and_a_loss_are_both_named_and_the_interval_spans_zero():
    mixed = scores.paired(_scores(1, None, 2, 2), _scores(None, 1, 2, 2))
    assert (mixed.lost, mixed.gained) == (["q0"], ["q1"])
    assert mixed.low < 0 < mixed.high and mixed.mean == 0.0


def test_the_page_block_shows_what_the_recorded_run_holds():
    """Two scored questions and one the corpus cannot answer: the boost loses the first one's answer."""
    first, second = (
        golden.Question(
            i, "a question", "single_hop", "paraphrase", "model", (golden.Judgment("agent-memory/a.pdf", A, 2),)
        )
        for i in ("q1", "q2")
    )
    absent = golden.Question("q3", "another", "single_hop", "unanswerable", "owner", ())
    found, lost = {"q1": {A: 1}, "q2": {A: 3}}, {"q1": {A: 14}, "q2": {A: 3}}
    runs = dict.fromkeys(
        [
            "corpus/fts",
            "corpus/vec",
            "corpus_no_boost/vec",
            "corpus_no_boost/hybrid",
            "half_moved_no_boost/vec",
            "half_moved_no_boost/hybrid",
            "half_moved/vec",
            "half_moved/hybrid",
        ],
        found,
    )
    runs |= {"corpus/hybrid": lost, "nearest": {"q1": 0.8, "q2": 0.6, "q3": 0.65}}
    baseline = {
        "snapshot_sha256": "f" * 64,
        "recorded_on": {"machine": "arm64", "sqlite": "3.50", "sqlite_vec": "v0.1"},
        "runs": runs,
    }

    block = scores.render([first, second, absent], baseline)

    assert "**1 of 3 questions were judged by the owner: provisional." in block
    assert "2 scored questions, and 1 that the corpus cannot answer." in block
    assert "| hybrid | 0.500 | 0.500 | 1.000 |" in block and "| vec | 1.000 | 1.000 | 1.000 |" in block
    assert "| hybrid, the corpus as it is | 1 | 0 |" in block and "| vec, the corpus as it is | 0 | 0 | +0.000" in block
    assert "Answers in the first 20 of the keyword or the vector leg: 2 of 2." in block
    assert (
        "median: 0.700 for the scored questions, 0.650 for those the corpus cannot answer, 1 of which are nearer"
        in block
    )


# --- The committed files ---------------------------------------------------------------------------------------------


def test_the_recorded_run_covers_exactly_the_committed_questions():
    import json

    from tests.memarchbench import replay

    questions, runs = golden.load_questions(), json.loads(replay.BASELINE.read_text())["runs"]
    assert sorted(runs) == sorted([*replay.RUNS, "nearest"])
    assert set(runs["nearest"]) == {question.id for question in questions}
    for name in replay.RUNS:
        assert set(runs[name]) == {question.id for question in questions if question.scored}, name


def test_the_page_shows_the_recorded_run():
    import json

    from tests.memarchbench import replay
    from tests.memarchbench.__main__ import PAGE, block

    assert block(PAGE.read_text()) == scores.render(golden.load_questions(), json.loads(replay.BASELINE.read_text()))
