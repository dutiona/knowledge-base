"""Carrying the golden set's judgments from one snapshot to another (#784), on small made-up stores."""

from __future__ import annotations

import pytest

from knowledge_base.db import get_connection, init_schema
from tests.conftest import add_chunk, hash_of
from tests.memarchbench import carry, golden

DOC = "agent-memory/a.pdf"
ANSWER = "Erosion is the adjoint of dilation, and the pair founds the whole theory."
BEFORE = "Mathematical morphology studies shapes with a structuring element of a chosen size. "
AFTER = " Openings and closings are then built from the two, and they are idempotent filters."
OLD = BEFORE + ANSWER + AFTER


def _store(tmp_path, name: str, passages: dict[str, list[str]]):
    """A store whose documents, by key, hold the given passages in order."""
    conn = get_connection(tmp_path / f"{name}.db")
    init_schema(conn)
    for key, texts in passages.items():
        for index, text in enumerate(texts):
            add_chunk(conn, text, source_uri=f"/corpus/{key}", source_type="pdf", chunk_index=index)
    conn.commit()
    return conn


def _question(*judgments: golden.Judgment, parts: int = 1) -> golden.Question:
    return golden.Question("q1", "what founds morphology", "single_hop", "paraphrase", "model", judgments, parts)


def _full(text: str = OLD, span: bool = True, part: int = 1, doc: str = DOC) -> golden.Judgment:
    at = text.index(ANSWER)
    return golden.Judgment(doc, hash_of(text), 2, part, (at, at + len(ANSWER)) if span else None)


def _partial(text: str = OLD, doc: str = DOC) -> golden.Judgment:
    return golden.Judgment(doc, hash_of(text), 1)


def _follow(tmp_path, new_passages: dict[str, list[str]], *judgments: golden.Judgment, parts: int = 1, **options):
    old = _store(tmp_path, "old", {DOC: [OLD]})
    return carry.follow(old, _store(tmp_path, "new", new_passages), [_question(*judgments, parts=parts)], **options)


def test_an_unchanged_passage_keeps_its_judgment(tmp_path):
    followed = _follow(tmp_path, {DOC: [OLD]}, _full())
    assert followed.questions[0].judgments == (_full(),)
    assert followed.counts == {"kept": 1, "by span": 0, "whole": 0, "to grade": 0, "listed": 0}


def test_a_full_answer_follows_its_span_into_the_passage_that_holds_it(tmp_path):
    half = "A new cut starts here.\n\n" + ANSWER.replace(", and", ",\nand") + AFTER
    followed = _follow(tmp_path, {DOC: [BEFORE.strip(), half]}, _full())

    (judgment,) = followed.questions[0].judgments
    assert (judgment.content_hash, judgment.relevance) == (hash_of(half), 2)
    assert half[judgment.span[0] : judgment.span[1]].split() == ANSWER.split()  # white space aside
    assert followed.counts["by span"] == 1 and followed.to_grade == {}


def test_two_passages_that_hold_the_span_both_take_the_full_answer(tmp_path):
    windows = [BEFORE + ANSWER, ANSWER + AFTER]
    followed = _follow(tmp_path, {DOC: windows}, _full())
    assert {j.content_hash for j in followed.questions[0].judgments} == set(map(hash_of, windows))
    assert followed.counts["by span"] == 1


def test_a_span_cut_in_two_is_to_grade_with_both_halves(tmp_path):
    halves = [OLD[: OLD.index("adjoint") + 3], OLD[OLD.index("adjoint") + 3 :]]
    followed = _follow(tmp_path, {DOC: halves}, _full())
    assert followed.questions[0].judgments == ()
    assert followed.to_grade == {"q1": sorted(map(hash_of, halves))}
    assert followed.counts["to grade"] == 1


def test_a_partial_answer_follows_only_a_passage_that_holds_all_of_it(tmp_path):
    grown = "## 2 Background\n\n" + OLD.replace(". ", ".\n") + "\n\nA further sentence."
    followed = _follow(tmp_path, {DOC: [grown]}, _partial(), _full(span=False, part=2), parts=2)
    assert [(j.content_hash, j.relevance, j.part, j.span) for j in followed.questions[0].judgments] == [
        (hash_of(grown), 1, 1, None),
        (hash_of(grown), 2, 2, None),
    ]
    assert followed.counts["whole"] == 2


def test_one_changed_character_sends_a_judgment_to_grade(tmp_path):
    read_again = OLD.replace("adjoint", "adjunct")
    followed = _follow(tmp_path, {DOC: [read_again]}, _full(), _partial())
    assert followed.questions[0].judgments == ()
    assert followed.to_grade == {"q1": [hash_of(read_again)]}
    assert followed.counts["to grade"] == 2


def test_a_renamed_document_follows_when_it_is_named_and_is_listed_when_it_is_not(tmp_path):
    new = {"agent-memory/b.pdf": [OLD]}
    assert _follow(tmp_path, new, _full()).listed == ["q1: agent-memory/a.pdf holds no passage in the new snapshot"]
    (tmp_path / "new.db").unlink()
    (tmp_path / "old.db").unlink()

    followed = _follow(tmp_path, new, _full(), renamed={DOC: "agent-memory/b.pdf"})
    assert followed.questions[0].judgments == (_full(doc="agent-memory/b.pdf"),)
    assert followed.listed == []


def test_a_document_renamed_into_a_private_folder_is_refused(tmp_path):
    with pytest.raises(ValueError, match="public folder"):
        _follow(tmp_path, {DOC: [OLD]}, _full(), renamed={DOC: "private-notes/b.pdf"})


def test_two_judgments_that_reach_one_passage_keep_the_higher_grade_and_its_span(tmp_path):
    second = "Another window. " + ANSWER
    old = _store(tmp_path, "old", {DOC: [OLD, second]})
    merged = OLD + "\n\n" + second
    question = _question(_partial(), _full(second))
    followed = carry.follow(old, _store(tmp_path, "new", {DOC: [merged]}), [question])

    (judgment,) = followed.questions[0].judgments
    assert (judgment.content_hash, judgment.relevance) == (hash_of(merged), 2)
    assert merged[judgment.span[0] : judgment.span[1]] == ANSWER


def test_a_span_that_white_space_lengthens_beyond_the_limit_leaves_a_full_answer_without_a_span(tmp_path):
    spread = BEFORE + ANSWER.replace(" ", " " * 60) + AFTER
    followed = _follow(tmp_path, {DOC: [spread]}, _full())
    (judgment,) = followed.questions[0].judgments
    assert (judgment.content_hash, judgment.relevance, judgment.span) == (hash_of(spread), 2, None)


def test_every_judgment_is_kept_carried_to_grade_or_listed(tmp_path):
    old = _store(tmp_path, "old", {DOC: [OLD, "kept as it is"], "agent-memory/gone.pdf": ["a passage of a paper"]})
    new = _store(tmp_path, "new", {DOC: [OLD.replace("adjoint", "adjunct"), "kept as it is"]})
    judgments = (_full(), golden.Judgment(DOC, hash_of("kept as it is"), 1))
    gone = golden.Judgment("agent-memory/gone.pdf", hash_of("a passage of a paper"), 1)
    followed = carry.follow(old, new, [_question(*judgments, gone)])
    assert followed.counts == {"kept": 1, "by span": 0, "whole": 0, "to grade": 1, "listed": 1}
    assert sum(followed.counts.values()) == 3
