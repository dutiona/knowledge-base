"""Carrying the golden set's judgments from one snapshot to another (#784), on small made-up stores."""

from __future__ import annotations

import dataclasses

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
    assert followed.counts == {
        "kept": 1,
        "by span": 0,
        "whole": 0,
        "covered": 0,
        "to grade": 0,
        "listed": 0,
        "zeros dropped": 0,
    }


def test_a_full_answer_follows_its_span_into_the_passage_that_holds_it(tmp_path):
    half = "A new cut starts here.\n\n" + ANSWER.replace(", and", ",\nand") + AFTER
    followed = _follow(tmp_path, {DOC: [BEFORE.strip(), half]}, _full())

    (judgment,) = followed.questions[0].judgments
    assert (judgment.content_hash, judgment.relevance) == (hash_of(half), 2)
    assert judgment.span is not None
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
    assert judgment.span is not None
    assert merged[judgment.span[0] : judgment.span[1]] == ANSWER


def test_a_span_that_white_space_lengthens_beyond_the_limit_leaves_a_full_answer_without_a_span(tmp_path):
    spread = BEFORE + ANSWER.replace(" ", " " * 60) + AFTER
    followed = _follow(tmp_path, {DOC: [spread]}, _full())
    (judgment,) = followed.questions[0].judgments
    assert (judgment.content_hash, judgment.relevance, judgment.span) == (hash_of(spread), 2, None)


def test_a_short_passage_that_changed_still_has_a_home_to_grade(tmp_path):
    """Ten words, one changed: no run of eight words survives, and the judgment must not vanish."""
    short = "one two three four five six seven eight nine ten"
    changed = short.replace("four", "fifth")
    old = _store(tmp_path, "old", {DOC: [short]})
    new = _store(tmp_path, "new", {DOC: [changed, "wholly unrelated words about another subject entirely"]})
    followed = carry.follow(old, new, [_question(golden.Judgment(DOC, hash_of(short), 2))])
    assert followed.to_grade == {"q1": [hash_of(changed)]} and followed.listed == []


def test_a_judgment_whose_words_are_all_gone_is_listed_and_stops_the_carry(tmp_path):
    old = _store(tmp_path, "old", {DOC: ["alpha beta gamma delta"]})
    new = _store(tmp_path, "new", {DOC: ["wholly unrelated words"]})
    questions = [_question(golden.Judgment(DOC, hash_of("alpha beta gamma delta"), 1))]
    followed = carry.follow(old, new, questions)
    assert followed.listed == ["q1: a judgment of agent-memory/a.pdf finds no new passage that holds its words"]
    assert (followed.counts["to grade"], followed.counts["listed"]) == (0, 1)

    text, said = carry.run(old, new, questions, NO_POOL, tmp_path / "golden")
    assert text is None and "nothing was written" in said[-1]


def test_a_judgment_whose_text_went_into_a_passage_already_judged_for_its_part_is_covered(tmp_path):
    """The 2 follows its span into the new passage; the 1 of the neighbouring window lost a word and went there too."""
    neighbour = "Another window of the same page. " + ANSWER + " And a few more words that follow it closely here."
    merged = OLD + " " + neighbour.replace("closely", "tightly")
    old, new = _store(tmp_path, "old", {DOC: [OLD, neighbour]}), _store(tmp_path, "new", {DOC: [merged]})
    followed = carry.follow(old, new, [_question(_full(), golden.Judgment(DOC, hash_of(neighbour), 1))])
    assert [(j.content_hash, j.relevance) for j in followed.questions[0].judgments] == [(hash_of(merged), 2)]
    assert (followed.counts["by span"], followed.counts["covered"], followed.counts["to grade"]) == (1, 1, 0)
    assert followed.to_grade == {} and followed.listed == []


def test_a_judged_text_that_ends_with_white_space_needs_white_space_there(tmp_path):
    old = _store(tmp_path, "old", {DOC: ["an answer of 42 units"]})
    new = _store(tmp_path, "new", {DOC: ["the year 1420 of our era"]})
    judgment = golden.Judgment(DOC, hash_of("an answer of 42 units"), 2, span=(12, 16))  # " 42 "
    followed = carry.follow(old, new, [_question(judgment)])
    assert followed.questions[0].judgments == () and followed.counts["by span"] == 0


def test_a_passage_cut_inside_a_word_follows_into_the_passage_that_holds_it(tmp_path):
    """A passage cut by size starts and ends mid-word; the new cut holds the same characters inside whole words."""
    window = OLD[5:-7]
    old, new = _store(tmp_path, "old", {DOC: [window]}), _store(tmp_path, "new", {DOC: [OLD]})
    followed = carry.follow(old, new, [_question(golden.Judgment(DOC, hash_of(window), 1))])
    assert [j.content_hash for j in followed.questions[0].judgments] == [hash_of(OLD)]


def test_an_empty_judged_text_matches_nowhere(tmp_path):
    old, new = _store(tmp_path, "old", {DOC: [" \n "]}), _store(tmp_path, "new", {DOC: [OLD]})
    followed = carry.follow(old, new, [_question(golden.Judgment(DOC, hash_of(" \n "), 1))])
    assert followed.questions[0].judgments == () and followed.counts["whole"] == 0


def test_a_superseded_revision_holds_nothing(tmp_path):
    """The document was ingested again: its earlier passages are history, and search no longer returns them."""
    old = _store(tmp_path, "old", {DOC: [OLD]})
    new = _store(tmp_path, "new", {DOC: [OLD]})
    new.execute("UPDATE documents SET head = head + 1")
    new.commit()
    followed = carry.follow(old, new, [_question(_full())])
    assert followed.counts["kept"] == 0 and followed.counts["listed"] == 1


def test_every_judgment_is_kept_carried_to_grade_or_listed(tmp_path):
    old = _store(tmp_path, "old", {DOC: [OLD, "kept as it is"], "agent-memory/gone.pdf": ["a passage of a paper"]})
    new = _store(tmp_path, "new", {DOC: [OLD.replace("adjoint", "adjunct"), "kept as it is"]})
    judgments = (_full(), golden.Judgment(DOC, hash_of("kept as it is"), 1))
    gone = golden.Judgment("agent-memory/gone.pdf", hash_of("a passage of a paper"), 1)
    followed = carry.follow(old, new, [_question(*judgments, gone)])
    assert followed.counts == {
        "kept": 1,
        "by span": 0,
        "whole": 0,
        "covered": 0,
        "to grade": 1,
        "listed": 1,
        "zeros dropped": 0,
    }
    assert sum(followed.counts.values()) == 3


# ---------------------------------------------------------------------------
# What goes to the readers, and their answers
# ---------------------------------------------------------------------------


def NO_POOL(_question):
    return []


NEW_TEXT = "A passage the new cut made, about the adjoint pair and its filters."
SEEN = "A passage the recorded pool already held, graded 0 when the set was made."
REJECTED = golden.Judgment(DOC, hash_of(SEEN), 0)


def _wanted(tmp_path, *judgments, parts: int = 1, category: str = "paraphrase", rejected: bool = True):
    """One question whose judged passage was read again, and whose new pool holds one new passage and one that the
    recorded snapshot held, graded 0 then unless *rejected* is false."""
    if rejected and category != "unanswerable":
        judgments = (*judgments, REJECTED)
    read_again = OLD.replace("adjoint", "adjunct")
    new = _store(tmp_path, "new", {DOC: [read_again, NEW_TEXT, SEEN], "private-notes/n.pdf": ["A private note."]})
    old = _store(tmp_path, "old", {DOC: [OLD, SEEN]})
    question = dataclasses.replace(_question(*judgments, parts=parts), category=category)
    followed = carry.follow(old, new, [question])
    pooled = [(hash_of(text), text) for text in (read_again, NEW_TEXT, SEEN, "A private note.")]
    wanted = carry.wanted(new, followed, lambda _q: pooled)
    return followed, wanted, read_again


def test_the_readers_get_what_could_not_follow_and_what_has_no_line_in_the_pool(tmp_path):
    _followed, wanted, read_again = _wanted(tmp_path, _full())
    assert wanted == {
        "q1": {hash_of(read_again): DOC, hash_of(NEW_TEXT): DOC}
    }  # not the one graded 0, not the private one


def test_a_passage_without_a_line_is_asked_for(tmp_path):
    """The pool of the day is no record of what was graded: only a line is."""
    _followed, wanted, _read_again = _wanted(tmp_path, _full(), rejected=False)
    assert hash_of(SEEN) in wanted["q1"]


def test_a_0_follows_only_an_unchanged_passage(tmp_path):
    """A larger passage that holds a 0's text may hold an answer beside it: the 0 is dropped, with no home sought."""
    rejected = "A passage about something else, graded and rejected."
    old = _store(tmp_path, "old", {DOC: [OLD, rejected]})
    zero = golden.Judgment(DOC, hash_of(rejected), 0)

    same = carry.follow(old, _store(tmp_path, "same", {DOC: [OLD, rejected]}), [_question(_full(), zero)])
    assert zero in same.questions[0].judgments and same.counts["kept"] == 2

    grown = carry.follow(
        old, _store(tmp_path, "grown", {DOC: [OLD, rejected + " " + ANSWER]}), [_question(_full(), zero)]
    )
    assert grown.questions[0].judgments == (_full(),)
    assert (grown.counts["zeros dropped"], grown.counts["whole"], grown.counts["to grade"]) == (1, 0, 0)
    assert not grown.to_grade and not grown.listed


def test_a_passage_that_lost_its_0_for_one_part_is_asked_for(tmp_path):
    """Part 1 follows its span into a larger passage; the 0 for part 2 is dropped, so the passage is read for it."""
    grown = OLD + " And here is what the second part asks for."
    old, new = _store(tmp_path, "old", {DOC: [OLD]}), _store(tmp_path, "new", {DOC: [grown]})
    question = _question(_full(), golden.Judgment(DOC, hash_of(OLD), 0, 2), parts=2)

    followed = carry.follow(old, new, [question])

    assert [(j.content_hash, j.relevance, j.part) for j in followed.questions[0].judgments] == [(hash_of(grown), 2, 1)]
    assert carry.wanted(new, followed, lambda _q: [(hash_of(grown), grown)]) == {"q1": {hash_of(grown): DOC}}
    assert carry.wanted(new, followed, NO_POOL) == {}  # only when the pool holds it


def test_a_second_run_asks_for_the_neighbours_of_a_new_answer(tmp_path):
    """One run asks once. With the lines as the only record, the next run on the same snapshot asks for the rest."""
    conn = _store(tmp_path, "new", {DOC: [OLD, NEW_TEXT, SEEN]})

    def pool(question):  # as replay.pool: the first passage, the answers and their neighbours
        answers = {judgment.content_hash for judgment in question.judgments if judgment.relevance > 0}
        texts = [OLD, NEW_TEXT, SEEN]
        near = {
            texts[j]
            for i, text in enumerate(texts)
            if hash_of(text) in answers
            for j in (i - 1, i, i + 1)
            if 0 <= j < 3
        }
        return [(hash_of(text), text) for text in {OLD, *near}]

    folder = tmp_path / "golden"
    first = [_question()]
    assert carry.run(conn, conn, first, pool, folder)[1][-1].startswith("1 passages to grade")
    grades = [[_answers(tmp_path, name, f"q1 {hash_of(OLD)} 2")] for name in ("one", "two")]
    text, _said = carry.run(conn, conn, first, pool, folder, answers=grades)
    second = [_question(golden.Judgment(DOC, hash_of(OLD), 2))]
    assert text == carry.lines(second)
    assert carry.wanted(conn, carry.follow(conn, conn, second), pool) == {"q1": {hash_of(NEW_TEXT): DOC}}


def test_a_passage_the_recorded_snapshot_held_is_no_home_and_a_carried_one_is_not_asked_again(tmp_path):
    """The judged passage was cut in two; its unchanged neighbour shares its words, and one half took a carried 2."""
    neighbour = ANSWER + " This neighbour overlapped the judged passage and was there before."
    first, second = (
        BEFORE + ANSWER,
        "Openings and closings are then built from the two, and they are idempotent, again.",
    )
    old = _store(tmp_path, "old", {DOC: [OLD, neighbour]})
    new = _store(tmp_path, "new", {DOC: [first, second, neighbour]})
    followed = carry.follow(old, new, [_question(_full(), _partial())])
    wanted = carry.wanted(new, followed, NO_POOL)
    assert wanted == {"q1": {hash_of(second): DOC}}  # not the neighbour, which is not new; not the half that took the 2


def test_one_reader_alone_writes_no_set_and_a_reader_may_not_contradict_itself(tmp_path):
    read_again = OLD.replace("adjoint", "adjunct")
    old, new = _store(tmp_path, "old", {DOC: [OLD]}), _store(tmp_path, "new", {DOC: [read_again]})
    one = _answers(tmp_path, "one", f"q1 {hash_of(read_again)} 2")
    other = _answers(tmp_path, "other", f"q1 {hash_of(read_again)} 0")

    text, said = carry.run(old, new, [_question(_full())], NO_POOL, tmp_path / "golden", answers=[[one, other]])
    assert text is None and "2 readers" in said[-1]
    with pytest.raises(ValueError, match="twice, differently"):
        carry.run(old, new, [_question(_full())], NO_POOL, tmp_path / "golden", answers=[[one, other], [one]])


def test_a_question_the_corpus_cannot_answer_is_never_pooled(tmp_path):
    _followed, wanted, _text = _wanted(tmp_path, category="unanswerable")
    assert wanted == {}


def test_batches_are_written_outside_the_repository_by_the_number_of_parts(tmp_path):
    followed, wanted, read_again = _wanted(tmp_path, _full())
    two = dataclasses.replace(followed.questions[0], id="q2", parts=2)
    followed = dataclasses.replace(followed, questions=[*followed.questions, two])
    wanted["q2"] = {hash_of(NEW_TEXT): DOC}
    new = get_connection(tmp_path / "new.db")
    folder = tmp_path / "golden" / "sha"

    with pytest.raises(ValueError, match=r"parts\.json"):
        carry.batches(new, followed, wanted, folder, {})
    assert not folder.exists()

    carry.batches(new, followed, wanted, folder, {"q2": ["the first fact", "the second fact"]})
    one, both = (folder / "one" / "pools.md").read_text(), (folder / "two" / "pools.md").read_text()
    assert one.startswith("# q1: what founds morphology\n") and f"## passage {hash_of(read_again)}\n\n" in one
    assert NEW_TEXT in one and SEEN not in one and "private" not in one
    assert "# q2: " in both and "Part a: the first fact\nPart b: the second fact\n" in both and "# q1" not in both


def _answers(tmp_path, name: str, *lines: str):
    path = tmp_path / f"{name}.txt"
    path.write_text("".join(f"{line}\n" for line in lines) + "GRADES COMPLETE\n")
    return path


def test_the_lower_grade_stands_and_a_pair_two_grades_apart_is_listed(tmp_path):
    followed, wanted, read_again = _wanted(tmp_path, _full())
    again, fresh = hash_of(read_again), hash_of(NEW_TEXT)
    first = _answers(tmp_path, "first", f"q1 {again} 2", f"q1 {fresh} 1")
    second = _answers(tmp_path, "second", f"q1 {again} 0", f"`q1 {fresh} 1`")

    taken = carry.take(followed, wanted, [[first], [second]])

    written = {(j.doc, j.content_hash, j.relevance, j.part, j.span) for j in taken.questions[0].judgments}
    assert written == {(DOC, again, 0, 1, None), (DOC, fresh, 1, 1, None), (DOC, hash_of(SEEN), 0, 1, None)}
    assert taken.for_owner == [f"q1 {again} part 1: the readers say 0 and 2"]
    assert taken.missing == 0


def test_a_carried_judgment_is_never_overwritten_by_a_grade(tmp_path):
    """Part 1 followed its span into the passage; the readers then grade that passage for both parts."""
    half = ANSWER + AFTER
    old = _store(tmp_path, "old", {DOC: [OLD]})
    new = _store(tmp_path, "new", {DOC: [half]})
    followed = carry.follow(old, new, [_question(_full(), parts=2)])
    answers = _answers(tmp_path, "one", f"q1 {hash_of(half)} 0 1")

    taken = carry.take(followed, {"q1": {hash_of(half): DOC}}, [[answers]])

    assert [(j.relevance, j.part, j.span) for j in taken.questions[0].judgments] == [
        (2, 1, (0, len(ANSWER))),
        (1, 2, None),
    ]


def test_a_missing_answer_is_counted(tmp_path):
    followed, wanted, read_again = _wanted(tmp_path, _full())
    taken = carry.take(followed, wanted, [[_answers(tmp_path, "first", f"q1 {hash_of(read_again)} 1")]])
    assert taken.missing == 1


def test_a_carried_line_keeps_its_set(tmp_path):
    """Load, follow, take and write: a question of a named set comes out with its set, another without the field."""
    import json

    old, new = _store(tmp_path, "old", {DOC: [OLD]}), _store(tmp_path, "new", {DOC: [OLD]})
    named = [dataclasses.replace(_question(_full()), id=name, set=name) for name in ("tables", "french-theses")]
    path = tmp_path / "set.jsonl"
    path.write_text(carry.lines([_question(_full()), *named]))
    loaded = golden.load_questions(path)

    followed = carry.follow(old, new, loaded)
    written = carry.lines(carry.take(followed, {}, []).questions)

    assert [json.loads(line).get("set") for line in written.splitlines()] == [None, "tables", "french-theses"]
    assert written == path.read_text()


def test_the_committed_set_is_written_as_it_is_read():
    """Writing what was loaded gives the committed file back, byte for byte: a carry changes only what it carries."""
    assert carry.lines(golden.load_questions()) == golden.GOLDEN_SET.read_text()


# ---------------------------------------------------------------------------
# The whole carry, as the command runs it
# ---------------------------------------------------------------------------


def test_a_store_that_did_not_change_gives_the_same_set_and_writes_no_batch(tmp_path):
    old, new = _store(tmp_path, "old", {DOC: [OLD]}), _store(tmp_path, "new", {DOC: [OLD]})
    questions = [_question(_full())]

    text, said = carry.run(old, new, questions, NO_POOL, tmp_path / "golden")

    assert text == carry.lines(questions)
    assert said[0] == "judgments: 1 kept, 0 by span, 0 whole, 0 covered, 0 to grade, 0 listed, 0 zeros dropped"
    assert not (tmp_path / "golden").exists()


def test_a_judgment_whose_document_is_gone_stops_everything(tmp_path):
    old, new = _store(tmp_path, "old", {DOC: [OLD]}), _store(tmp_path, "new", {"agent-memory/b.pdf": [OLD]})

    text, said = carry.run(old, new, [_question(_full())], NO_POOL, tmp_path / "golden")

    assert text is None and "--renamed" in said[-1]
    assert not (tmp_path / "golden").exists()


def test_what_is_to_grade_is_batched_first_and_written_once_every_answer_is_in(tmp_path):
    read_again = OLD.replace("adjoint", "adjunct")
    old, new = _store(tmp_path, "old", {DOC: [OLD]}), _store(tmp_path, "new", {DOC: [read_again]})
    questions, folder = [_question(_full())], tmp_path / "golden"

    text, said = carry.run(old, new, questions, NO_POOL, folder)
    assert text is None and "1 passages to grade" in said[-1]
    assert read_again in (folder / "one" / "pools.md").read_text()

    first = _answers(tmp_path, "first", f"q1 {hash_of(read_again)} 2")
    text, said = carry.run(old, new, questions, NO_POOL, folder, answers=[[first], [_answers(tmp_path, "second")]])
    assert text is None and "lack a grade" in said[-1]

    second = _answers(tmp_path, "second", f"q1 {hash_of(read_again)} 0")
    text, said = carry.run(
        old, new, questions, NO_POOL, folder, answers=[[first, _answers(tmp_path, "other-batch")], [second]]
    )
    assert text is not None
    (question,) = golden.load_questions(_written(tmp_path, text))
    assert [(j.content_hash, j.relevance) for j in question.judgments] == [(hash_of(read_again), 0)]
    assert (folder / "for-owner.md").read_text() == f"q1 {hash_of(read_again)} part 1: the readers say 0 and 2\n"


def _written(tmp_path, text: str):
    path = tmp_path / "set.jsonl"
    path.write_text(text.replace('"id": "q1"', '"id": "q0001"'))
    return path


def test_the_commands_open_the_snapshot_they_are_given(tmp_path, monkeypatch):
    from tests.memarchbench import __main__ as commands
    from tests.memarchbench import replay

    opened = []
    monkeypatch.setattr(replay, "snapshot_path", lambda sha256: tmp_path / f"{sha256}.db")
    monkeypatch.setattr(replay, "open_snapshot", lambda path, sha256: opened.append(sha256) or sha256)
    (tmp_path / "named.db").touch()
    recorded = __import__("json").loads(replay.BASELINE.read_text())["snapshot_sha256"]
    (tmp_path / f"{recorded}.db").touch()

    assert commands._snapshot("named") == ("named", "named")
    assert commands._snapshot() == (recorded, recorded)
    assert opened == ["named", recorded]
    with pytest.raises(SystemExit):
        commands._snapshot("absent")


def test_the_commands_carry_a_set_to_a_named_snapshot_and_record_adopts_it(tmp_path, monkeypatch, capsys):
    """carry, then record, as typed: on two snapshot files that hold the same passage."""
    import argparse
    import hashlib
    import json

    from tests.memarchbench import __main__ as commands
    from tests.memarchbench import replay
    from tests.memarchbench.test_replay import FOLDER, QUERY, _open, _vectors
    from tests.memarchbench.test_replay import _store as snapshot_file

    names = {}
    for name in ("recorded", "new"):
        (content_hash,) = snapshot_file(tmp_path / f"{name}.db", [f"{FOLDER}/a.pdf"])
        names[name] = hashlib.sha256((tmp_path / f"{name}.db").read_bytes()).hexdigest()
        (tmp_path / f"{name}.db").rename(tmp_path / f"{names[name]}.db")
    line = {"schema": 3, "id": "q0001", "query": QUERY, "source": "seeded", "type": "single_hop"}
    line |= {"category": "paraphrase", "judged_by": "model", "parts": 1}
    line["judgments"] = [{"doc": "agent-memory/a.pdf", "content_hash": content_hash, "relevance": 2, "part": 1}]
    committed, baseline, page = tmp_path / "set.jsonl", tmp_path / "baseline.json", tmp_path / "page.md"
    committed.write_text(json.dumps(line) + "\n")
    baseline.write_text(json.dumps({"snapshot_sha256": names["recorded"], "recorded_on": {}, "runs": {}}))
    page.write_text(f"{commands.BEGIN}old\n{commands.END}")
    vectors = _vectors(_open(tmp_path / f"{names['new']}.db"), QUERY)
    load = golden.load_questions
    monkeypatch.setattr(replay, "snapshot_path", lambda sha256: tmp_path / f"{sha256}.db")
    monkeypatch.setattr(replay, "BASELINE", baseline)
    monkeypatch.setattr(golden, "GOLDEN_SET", committed)
    monkeypatch.setattr(golden, "load_questions", lambda path=committed: load(path))
    monkeypatch.setattr(golden, "load_vectors", lambda: vectors)
    monkeypatch.setattr(commands, "GOLDEN", tmp_path / "golden")
    monkeypatch.setattr(commands, "PAGE", page)

    commands.carry(argparse.Namespace(snapshot=names["new"], renamed=[], grades=[]))
    assert (
        "judgments: 1 kept, 0 by span, 0 whole, 0 covered, 0 to grade, 0 listed, 0 zeros dropped"
        in capsys.readouterr().out
    )
    assert committed.read_text() == json.dumps(line) + "\n" and not (tmp_path / "golden").exists()

    commands.record(argparse.Namespace(snapshot=names["new"]))
    assert json.loads(baseline.read_text())["snapshot_sha256"] == names["new"]

    with pytest.raises(SystemExit):  # a judgment whose document is gone: nothing is written
        gone = line | {"judgments": [{**line["judgments"][0], "doc": "agent-memory/gone.pdf"}]}
        committed.write_text(json.dumps(gone) + "\n")
        commands.carry(argparse.Namespace(snapshot=names["new"], renamed=[], grades=[]))
    assert committed.read_text() == json.dumps(gone) + "\n" and not (tmp_path / "golden").exists()
