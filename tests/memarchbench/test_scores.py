"""The golden set's metrics (#250), checked against values worked by hand."""

from __future__ import annotations

import pytest

from tests.memarchbench import golden, scores

A, B, C = "a" * 16, "b" * 16, "c" * 16


def _question(*judgments: tuple[str, int, int], category: str = "paraphrase", parts: int = 0) -> golden.Question:
    """A question of *parts* parts; by default as many as its judgments name, one when it has none."""
    made = tuple(
        golden.Judgment("agent-memory/a.pdf", content_hash, grade, part) for content_hash, grade, part in judgments
    )
    parts = parts or max((part for _hash, _grade, part in judgments), default=1)
    return golden.Question("q1", "a question", "multi_hop", category, "model", made, parts)


def test_a_part_without_any_judgment_is_still_a_part():
    """The second part lost its judgments: the question is not covered, and half of it is recalled."""
    question = _question((A, 2, 1), parts=2)
    score = scores.score(question, {A: 1})

    assert scores.missed(question)
    assert score.coverage == {5: 0.0, 10: 0.0, 20: 0.0}
    assert score.recall == {5: 0.5, 10: 0.5, 20: 0.5}


def test_a_passage_that_answers_both_parts_covers_both():
    question = _question((A, 2, 1), (A, 2, 2))
    score = scores.score(question, {A: 3})

    assert not scores.missed(question)
    assert (score.coverage[5], score.recall[5], score.mrr) == (1.0, 1.0, pytest.approx(1 / 3))
    assert score.ndcg10 == pytest.approx((3 / 2) / 3)  # one passage of grade 2 at rank 3; the ideal has it once, first


def test_a_passage_with_two_grades_counts_once_with_the_higher_one():
    """A at rank 1 is 2 for part 1 and 1 for part 2; B at rank 2 is 2 for part 2."""
    question = _question((A, 2, 1), (A, 1, 2), (B, 2, 2))
    score = scores.score(question, {A: 1, B: 2})

    assert score.coverage[5] == 1.0
    assert score.ndcg10 == pytest.approx(1.0)  # two passages of grade 2 in the two first ranks: the ideal order


def test_a_two_part_question_by_hand():
    """Part 1 fully at rank 1 and partly at rank 3, part 2 fully at rank 7."""
    question = _question((A, 2, 1), (B, 1, 1), (C, 2, 2))
    score = scores.score(question, {A: 1, B: 3, C: 7})

    assert not scores.missed(question)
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
    question = _question((A, 2, 1), (B, 1, 2))
    score = scores.score(question, {A: 2, B: 1})
    assert scores.missed(question)
    assert score.coverage == {5: 0.0, 10: 0.0, 20: 0.0}
    assert score.recall == {5: 0.5, 10: 0.5, 20: 0.5}
    assert score.mrr == 0.5


def test_a_passage_beyond_the_tenth_rank_counts_for_coverage_at_20_only():
    score = scores.score(_question((A, 2, 1)), {A: 14})
    assert score.coverage == {5: 0.0, 10: 0.0, 20: 1.0}
    assert (score.ndcg10, score.mrr) == (0.0, pytest.approx(1 / 14))


def test_the_page_block_shows_what_the_recorded_run_holds():
    """Two scored questions and one the corpus cannot answer: hybrid ranks the first one's answer 14th."""
    first, second = (
        golden.Question(
            i, "a question", "single_hop", "paraphrase", "model", (golden.Judgment("agent-memory/a.pdf", A, 2),)
        )
        for i in ("q1", "q2")
    )
    absent = golden.Question("q3", "another", "single_hop", "unanswerable", "owner", ())
    found, lost = {"q1": {A: 1}, "q2": {A: 3}}, {"q1": {A: 14}, "q2": {A: 3}}
    runs = {"corpus/fts": found, "corpus/vec": found, "corpus/hybrid": lost}
    baseline = {
        "snapshot_sha256": "f" * 64,
        "recorded_on": {"machine": "arm64", "sqlite": "3.50", "sqlite_vec": "v0.1"},
        "runs": runs,
    }

    block = scores.render([first, second, absent], baseline)

    assert "**1 of 3 questions were judged by the owner: provisional." in block
    assert "2 scored questions; for 0 of them no passage states the whole answer" in block
    assert "| hybrid | 0.500 | 0.500 | 1.000 |" in block and "| vec | 1.000 | 1.000 | 1.000 |" in block
    assert "Answers in the first 20 of the keyword or the vector leg: 2 of 2." in block


def test_the_page_block_shows_the_hard_questions_in_a_table_of_their_own():
    """One question names its paper's terms; of two others, one is found by no leg, and one more has no answer."""
    judged = (golden.Judgment("agent-memory/a.pdf", A, 2),)
    questions = [
        golden.Question("q1", "a question", "single_hop", "named_terms", "model", judged),
        golden.Question("q2", "a second", "single_hop", "table_or_footnote", "model", judged),
        golden.Question("q3", "a third", "single_hop", "paraphrase", "model", judged),
        golden.Question("q4", "a fourth", "single_hop", "unanswerable", "model", ()),
    ]
    run = {"q1": {A: 1}, "q2": {A: 7}, "q3": {}}
    baseline = {
        "snapshot_sha256": "f" * 64,
        "recorded_on": {"machine": "arm64", "sqlite": "3.50", "sqlite_vec": "v0.1"},
        "runs": dict.fromkeys(("corpus/fts", "corpus/vec", "corpus/hybrid"), run),
    }

    block = scores.render(questions, baseline)

    assert "Questions the corpus cannot answer, kept unscored: 1." in block
    first, hard = block.split("### Hard questions")
    assert "1 scored questions" in first and "| hybrid | 1.000 | 1.000 | 1.000 |" in first
    assert "2 scored questions" in hard and "| hybrid | 0.000 | 0.500 | 0.500 |" in hard
    assert "No judged passage in the first 20 of any leg: q3." in hard and "of any leg" not in first


def test_a_named_set_has_its_own_heading_and_leaves_the_others_as_they_were():
    """Questions of a named set are reported apart: the two first headings read as if those questions were not there."""
    judged = (golden.Judgment("agent-memory/a.pdf", A, 2),)
    first = [
        golden.Question("q1", "a question", "single_hop", "named_terms", "model", judged),
        golden.Question("q2", "a second", "single_hop", "table_or_footnote", "model", judged),
    ]
    named = [
        golden.Question("q3", "a third", "single_hop", "table_or_footnote", "model", judged, set="tables"),
        golden.Question("q4", "un quatrième", "single_hop", "named_terms", "model", judged, set="french-theses"),
    ]
    run = {"q1": {A: 1}, "q2": {A: 7}, "q3": {}, "q4": {A: 2}}
    baseline = {
        "snapshot_sha256": "f" * 64,
        "recorded_on": {"machine": "arm64", "sqlite": "3.50", "sqlite_vec": "v0.1"},
        "runs": dict.fromkeys(("corpus/fts", "corpus/vec", "corpus/hybrid"), run),
    }

    def headings(block: str) -> dict[str, str]:
        _intro, *parts = block.split("\n### ")
        return {part.split("\n", 1)[0]: part for part in parts}

    alone, with_sets = headings(scores.render(first, baseline)), headings(scores.render(first + named, baseline))

    assert list(with_sets) == [*alone, "Tables, one question a paper", "French, on three theses"]
    assert {title: with_sets[title].rstrip() for title in alone} == {
        title: part.rstrip() for title, part in alone.items()
    }
    assert "1 scored questions" in with_sets["Tables, one question a paper"]
    assert "No judged passage in the first 20 of any leg: q3." in with_sets["Tables, one question a paper"]
    assert "| hybrid | 1.000 | 1.000 | 1.000 |" in with_sets["French, on three theses"]
    assert "French, on three theses" not in scores.render(first + named[:1], baseline)  # no heading for an empty set


def test_the_recorded_run_covers_exactly_the_committed_questions():
    import json

    from tests.memarchbench import replay

    questions, runs = golden.load_questions(), json.loads(replay.BASELINE.read_text())["runs"]
    assert sorted(runs) == sorted(replay.RUNS)
    for name in replay.RUNS:
        assert set(runs[name]) == {question.id for question in questions if question.scored}, name


def test_the_page_shows_the_recorded_run():
    import json

    from tests.memarchbench import replay
    from tests.memarchbench.__main__ import PAGE, block

    assert block(PAGE.read_text()) == scores.render(golden.load_questions(), json.loads(replay.BASELINE.read_text()))
