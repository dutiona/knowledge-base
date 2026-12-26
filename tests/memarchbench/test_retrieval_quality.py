"""The ranking gate (#250): the committed questions replayed offline on the corpus snapshot.

It compares every judged passage's rank with the recorded run, ``fixtures/golden_baseline.json``, and has no threshold:
a ranking that moves, for better or for worse, is recorded again with ``python -m tests.memarchbench record``, and the
diff names the questions that moved. Without the snapshot these tests skip; the merge gate requires it
(``GOLDEN_SNAPSHOT=required``). ``fixtures/README.md`` says where the snapshot is placed.
"""

from __future__ import annotations

import json

import pytest

from tests.memarchbench import golden, replay

pytestmark = pytest.mark.slow


@pytest.fixture(scope="module")
def recorded() -> dict:
    baseline = json.loads(replay.BASELINE.read_text())
    replay.require_snapshot(replay.snapshot_path(baseline["snapshot_sha256"]))
    return baseline


@pytest.fixture
def corpus(recorded):
    conn = replay.open_snapshot(replay.snapshot_path(recorded["snapshot_sha256"]), recorded["snapshot_sha256"])
    yield conn
    conn.close()


def test_no_question_quotes_a_stored_passage(corpus):
    """No text of a stored document reaches the repository through a question or its note."""
    faults = []
    for question in golden.load_questions():
        for text in (question.query, question.answer_note):
            faults += [f"{question.id} quotes a stored passage: {run!r}" for run in replay.quotes(corpus, text)]
    assert not faults, "\n".join(faults)


def test_the_ranking_is_the_recorded_one(corpus, recorded, http_requests):
    runs = replay.run(corpus, golden.load_questions(), golden.load_vectors())

    assert http_requests == [], "the replay must reach no embedder and no network"
    moved = []
    for name in sorted(runs):
        for question_id in sorted(set(runs[name]) | set(recorded["runs"].get(name, {}))):
            now, then = runs[name].get(question_id), recorded["runs"].get(name, {}).get(question_id)
            if name == "nearest":
                if now != then:
                    moved.append(f"nearest {question_id} {then} -> {now}")
                continue
            for content_hash in sorted(set(now or {}) | set(then or {})):
                old, new = (then or {}).get(content_hash), (now or {}).get(content_hash)
                if old != new:
                    moved.append(f"{name} {question_id} {content_hash} {old} -> {new}")
    here = replay.recorded_on(corpus)
    where = "" if here == recorded["recorded_on"] else f"recorded on {recorded['recorded_on']}, this host is {here}\n"
    assert not moved, (
        f"{where}{len(moved)} judged passages are not where the recorded run has them. If the ranking was meant to"
        " change, run `python -m tests.memarchbench record` and commit the diff:\n" + "\n".join(moved)
    )
