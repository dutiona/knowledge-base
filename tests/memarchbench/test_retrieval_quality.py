"""The ranking gate (#250): the committed questions replayed offline on the corpus snapshot.

It compares every judged passage's rank with the recorded run, ``fixtures/golden_baseline.json``, and has no threshold:
a ranking that moves, for better or for worse, is recorded again with ``python -m tests.memarchbench record``, and the
diff names the questions that moved. Without the snapshot these tests skip; the merge gate requires it
(``GOLDEN_SNAPSHOT=required``). ``fixtures/README.md`` says where the snapshot is placed.
"""

from __future__ import annotations

import json
import posixpath

import pytest

from knowledge_base.documents import rebase_paths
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
    """No text of a stored document reaches the repository through a question."""
    faults = [
        f"{question.id} quotes a stored passage: {run!r}"
        for question in golden.load_questions()
        for run in replay.quotes(corpus, question.query)
    ]
    assert not faults, "\n".join(faults)


def test_every_span_lies_inside_its_passage(corpus):
    faults = replay.span_faults(corpus, golden.load_questions())
    assert not faults, "\n".join(faults)


def _ranks(runs: dict) -> dict[tuple[str, str, str], int]:
    return {(name, i, h): rank for name, per in runs.items() for i, ranks in per.items() for h, rank in ranks.items()}


def _moved(now: dict[tuple[str, str, str], int], then: dict[tuple[str, str, str], int]) -> list[str]:
    """One line for each judged passage whose rank differs, or that only one of the two runs has."""
    return [
        f"{' '.join(key)} {then.get(key)} -> {now.get(key)}"
        for key in sorted(now.keys() | then)
        if now.get(key) != then.get(key)
    ]


def test_the_ranking_is_the_recorded_one(corpus, recorded, http_requests, monkeypatch):
    def no_embedder(*args, **kwargs):
        raise AssertionError("the replay must reach no embedder")

    monkeypatch.setattr("knowledge_base.search.embed_query", no_embedder)  # whichever provider is declared

    now, then = _ranks(replay.run(corpus, golden.load_questions(), golden.load_vectors())), _ranks(recorded["runs"])

    assert http_requests == [], "the replay must reach no network"
    moved = _moved(now, then)
    here = replay.recorded_on(corpus)
    where = "" if here == recorded["recorded_on"] else f"recorded on {recorded['recorded_on']}, this host is {here}\n"
    assert not moved, (
        f"{where}{len(moved)} judged passages are not where the recorded run has them. If the ranking was meant to"
        " change, run `python -m tests.memarchbench record` and commit the diff:\n" + "\n".join(moved)
    )


def test_portable_names_rank_as_recorded(corpus, recorded):
    """The migration to ``corpus:/`` names, on the real store: every name moves and no rank does (#724)."""
    every_file = "SELECT DISTINCT source_uri FROM passages WHERE source_uri GLOB '/*' OR source_uri GLOB 'corpus:/*'"
    files = [name for (name,) in corpus.execute(every_file)]
    folder = posixpath.commonpath([posixpath.dirname(name) for name in files])  # a private path: never printed

    counts = rebase_paths(corpus, folder, "corpus:/")

    assert counts["documents"] == len(files)
    assert counts["papers"] > 0
    assert counts["papers_left"] == 0
    names = corpus.execute(every_file).fetchall()
    assert sum(name.startswith("corpus:/") for (name,) in names) == len(files) == len(names)
    ranks = _ranks(replay.run(corpus, golden.load_questions(), golden.load_vectors()))
    moved = _moved(ranks, _ranks(recorded["runs"]))
    assert not moved, "\n".join(moved)
