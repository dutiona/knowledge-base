"""The golden set's data (#250): format v2 and its publication guard, the query vectors, and the committed files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.memarchbench import golden

HASH = "0123456789abcdef"


def _line(**changes) -> dict:
    line = {
        "schema": 2,
        "id": "q0001",
        "query": "how do expression templates avoid temporaries",
        "source": "seeded",
        "type": "single_hop",
        "category": "paraphrase",
        "judged_by": "model",
        "answer_note": "they build the expression's type and evaluate it once",
        "judgments": [{"doc": "agent-memory/a.pdf", "content_hash": HASH, "relevance": 2}],
    }
    line.update(changes)
    return line


def _write(tmp_path: Path, *lines: dict) -> Path:
    path = tmp_path / "set.jsonl"
    path.write_text("".join(json.dumps(line) + "\n" for line in lines))
    return path


def test_a_valid_line_loads(tmp_path):
    (question,) = golden.load_questions(_write(tmp_path, _line()))
    assert (question.id, question.category, question.judged_by) == ("q0001", "paraphrase", "model")
    assert question.judgments == (golden.Judgment("agent-memory/a.pdf", HASH, 2, 1),)
    assert question.scored


def test_an_unanswerable_question_has_no_judgment_and_is_not_scored(tmp_path):
    (question,) = golden.load_questions(_write(tmp_path, _line(category="unanswerable", judgments=[])))
    assert not question.scored


PRIVATE = "private-notes/a-title-nobody-may-read.pdf"
TWO_PARTS = [
    {"doc": "agent-memory/a.pdf", "content_hash": HASH, "relevance": 2, "part": 1},
    {"doc": "agent-memory/a.pdf", "content_hash": "f" * 16, "relevance": 2, "part": 2},
]


@pytest.mark.parametrize(
    ("changes", "rule"),
    [
        ({"schema": 1}, "schema"),
        ({"quote": "a verbatim span"}, "unknown field"),
        ({"judgments": [{"doc": PRIVATE, "content_hash": HASH, "relevance": 2}]}, "public folder"),
        ({"judgments": [{"doc": "agent-memory/a.pdf", "content_hash": "0123", "relevance": 2}]}, "content_hash"),
        ({"judgments": [{"doc": "agent-memory/a.pdf", "content_hash": HASH, "relevance": 2}] * 2}, "twice"),
        ({"category": "same_subject", "judgments": TWO_PARTS}, "two documents"),
        ({"category": "unanswerable"}, "no judgment"),
        ({"source": "query_log"}, "source"),
        ({"type": "lookup"}, "type"),
        ({"judged_by": "worker"}, "judged_by"),
        ({"judgments": [{"doc": "agent-memory/a.pdf", "content_hash": HASH, "relevance": 3}]}, "relevance"),
    ],
)
def test_a_broken_line_is_refused_by_its_id_and_rule(tmp_path, changes, rule):
    with pytest.raises(ValueError, match=rf"q0001: .*{rule}") as refused:
        golden.load_questions(_write(tmp_path, _line(**changes)))
    assert PRIVATE not in str(refused.value)  # a refused document is never printed


def test_every_broken_rule_is_listed_at_once(tmp_path):
    path = _write(tmp_path, _line(schema=1), _line(), _line(id="q0002", source="query_log"))
    with pytest.raises(ValueError) as refused:
        golden.load_questions(path)
    assert [line.split(":")[0] for line in str(refused.value).splitlines()] == ["q0001", "q0001", "q0002"]
    assert "duplicate id" in str(refused.value)


def test_a_document_key_is_the_last_two_components():
    assert golden.doc_key("/any/where/agent-memory/a.pdf") == "agent-memory/a.pdf"
    assert golden.doc_key("content://moved/agent-memory/a.pdf") == "agent-memory/a.pdf"
