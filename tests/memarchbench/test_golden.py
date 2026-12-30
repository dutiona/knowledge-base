"""The golden set's data (#250): format v3 and its publication guard, the query vectors, and the committed files."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from knowledge_base.db import get_connection, init_schema, insert_chunk_vec
from knowledge_base.search import search
from tests.conftest import add_chunk
from tests.declared_env import TEST_EMBED_DIM
from tests.memarchbench import golden

HASH = "0123456789abcdef"


def _line(**changes) -> dict:
    line = {
        "schema": 3,
        "id": "q0001",
        "query": "how do expression templates avoid temporaries",
        "source": "seeded",
        "type": "single_hop",
        "category": "paraphrase",
        "judged_by": "model",
        "parts": 1,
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
    assert question.parts == 1
    assert question.scored


def test_a_line_may_name_its_set_and_no_other(tmp_path):
    """A set of its own keeps the first sets' records comparable (#811): the field is optional, its values are two."""
    plain, tables, french = golden.load_questions(
        _write(tmp_path, _line(), _line(id="q0201", set="tables"), _line(id="q0221", set="french-theses"))
    )
    assert (plain.set, tables.set, french.set) == ("", "tables", "french-theses")

    for changes, rule in (
        ({"set": "other"}, "set must be one of"),
        ({"set": ""}, "set must be one of"),
        ({"set": "tables", "category": "unanswerable", "judgments": []}, "a question of a named set is a scored one"),
    ):
        with pytest.raises(ValueError, match=f"q0001: .*{rule}"):
            golden.load_questions(_write(tmp_path, _line(**changes)))


def test_a_full_answer_may_say_where_it_lies_and_a_passage_may_answer_two_parts(tmp_path):
    both = [
        {"doc": "agent-memory/a.pdf", "content_hash": HASH, "relevance": 2, "part": 1, "span": [12, 240]},
        {"doc": "agent-memory/a.pdf", "content_hash": HASH, "relevance": 1, "part": 2},
    ]
    (question,) = golden.load_questions(_write(tmp_path, _line(parts=2, judgments=both)))
    assert question.parts == 2
    assert [(judgment.part, judgment.span) for judgment in question.judgments] == [(1, (12, 240)), (2, None)]


@pytest.mark.parametrize("folder", ["memory-management", "distributed-systems"])
def test_the_papers_of_a_later_folder_can_be_judged(tmp_path, folder):
    """They came with #760 and #566, after the list of public folders: a passage of theirs could not be graded."""
    doc = f"{folder}/a.pdf"
    (question,) = golden.load_questions(
        _write(tmp_path, _line(judgments=[{"doc": doc, "content_hash": HASH, "relevance": 2}]))
    )
    assert question.judgments == (golden.Judgment(doc, HASH, 2, 1),)


def test_an_unanswerable_question_has_no_judgment_and_is_not_scored(tmp_path):
    (question,) = golden.load_questions(_write(tmp_path, _line(category="unanswerable", judgments=[])))
    assert not question.scored


PRIVATE = "private-notes/a-title-nobody-may-read.pdf"
FULL = {"doc": "agent-memory/a.pdf", "content_hash": HASH, "relevance": 2}
TWO_PARTS = [
    {"doc": "agent-memory/a.pdf", "content_hash": HASH, "relevance": 2, "part": 1},
    {"doc": "agent-memory/a.pdf", "content_hash": "f" * 16, "relevance": 2, "part": 2},
]


@pytest.mark.parametrize(
    ("changes", "rule"),
    [
        ({"schema": 2}, "schema"),
        ({"parts": 0}, "parts"),
        ({"judgments": [{**FULL, "part": True}]}, "part is a positive integer"),
        ({"judgments": [{**FULL, "relevance": True}]}, "relevance"),
        ({"judgments": [{**FULL, "relevance": 2.0}]}, "relevance"),
        ({"judgments": [{**FULL, "relevance": 0, "span": [0, 3]}]}, "span"),
        ({"parts": "two"}, "parts"),
        ({"parts": True}, "parts"),
        ({"judgments": [{**FULL, "part": 2}]}, "part is beyond"),
        ({"judgments": [{**FULL, "span": [3]}]}, "span"),
        ({"judgments": [{**FULL, "span": [3, 3]}]}, "span"),
        ({"judgments": [{**FULL, "span": [9, 3]}]}, "span"),
        ({"judgments": [{**FULL, "span": [-1, 3]}]}, "span"),
        ({"judgments": [{**FULL, "span": [0, 601]}]}, "span"),
        ({"judgments": [{**FULL, "span": [0.0, 3]}]}, "span"),
        ({"judgments": [{**FULL, "relevance": 1, "span": [0, 3]}]}, "span"),
        ({"parts": 2, "judgments": [{**FULL, "part": 2}, {**FULL, "part": 2, "relevance": 1}]}, "twice"),
        ({"quote": "a verbatim span"}, "unknown field"),
        ({"judgments": [{"doc": PRIVATE, "content_hash": HASH, "relevance": 2}]}, "public folder"),
        ({"judgments": [{"doc": "agent-memory/a.pdf", "content_hash": "0123", "relevance": 2}]}, "content_hash"),
        ({"judgments": [{"doc": "agent-memory/a.pdf", "content_hash": HASH, "relevance": 2}] * 2}, "twice"),
        ({"category": "same_subject", "parts": 2, "judgments": TWO_PARTS}, "two documents"),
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


def test_a_line_without_its_parts_is_refused(tmp_path):
    line = _line()
    del line["parts"]
    with pytest.raises(ValueError, match="q0001: missing parts"):
        golden.load_questions(_write(tmp_path, line))


def test_same_subject_is_judged_whatever_the_order_of_its_judgments(tmp_path):
    """Part 2 is answered by b.pdf and also by a.pdf's passage: two documents still answer the two parts."""
    other = {"doc": "agent-memory/b.pdf", "content_hash": "f" * 16, "relevance": 2, "part": 2}
    judgments = [{**FULL, "part": 1}, other, {**FULL, "part": 2}]
    for order in (judgments, [judgments[0], judgments[2], judgments[1]]):
        (question,) = golden.load_questions(_write(tmp_path, _line(category="same_subject", parts=2, judgments=order)))
        assert question.parts == 2


def test_same_subject_is_kept_when_a_new_cut_loses_the_answer_to_one_part(tmp_path):
    """A carry grades again what a re-ingest changed: the lower grades may leave a part, or a paper, without a full
    answer. That is a missed question, which the set keeps, and no reason to refuse every grade of the day."""
    lost = {"doc": "agent-memory/b.pdf", "content_hash": "f" * 16, "relevance": 0, "part": 2}
    for judgments in ([{**FULL, "part": 1}, lost], [{**FULL, "part": 1}, lost, {**FULL, "part": 2}]):
        line = _line(category="same_subject", parts=2, judgments=judgments)
        (question,) = golden.load_questions(_write(tmp_path, line))
        assert len(question.judgments) == len(judgments)


def test_every_broken_rule_is_listed_at_once(tmp_path):
    path = _write(tmp_path, _line(schema=2), _line(), _line(id="q0002", source="query_log"))
    with pytest.raises(ValueError) as refused:
        golden.load_questions(path)
    assert [line.split(":")[0] for line in str(refused.value).splitlines()] == ["q0001", "q0001", "q0002"]
    assert "duplicate id" in str(refused.value)


def test_a_document_key_is_the_last_two_components():
    assert golden.doc_key("/any/where/agent-memory/a.pdf") == "agent-memory/a.pdf"
    assert golden.doc_key("content://moved/agent-memory/a.pdf") == "agent-memory/a.pdf"
    assert golden.doc_key("corpus:/agent-memory/a.pdf") == "agent-memory/a.pdf"


def _unit(first: float, second: float) -> list[float]:
    norm = (first * first + second * second) ** 0.5
    return [first / norm, second / norm] + [0.0] * (TEST_EMBED_DIM - 2)


def _by_text(texts, model=None, expected_dim=None):
    """One distinct unit vector per text, stable across calls: what a real embedder gives."""
    return [_unit(1.0, (sum(text.encode()) % 97 + 1) / 50) for text in texts]


@pytest.fixture
def store(tmp_path, stub_document_embedder):
    """Six passages of two public documents and one private one, each stored with its embedder's vector."""
    stub_document_embedder.answer = staticmethod(_by_text)
    conn = get_connection(tmp_path / "store.db")
    init_schema(conn)
    conn.execute("UPDATE embed_spaces SET query_instruction = 'Query: '")
    for i in range(6):
        folder = "private-notes" if i == 0 else "agent-memory"
        text = f"passage number {i} about attention and memory"
        chunk_id = add_chunk(
            conn, text, source_uri=f"/corpus/{folder}/doc{i % 3}.pdf", source_type="pdf", chunk_index=i
        )
        insert_chunk_vec(conn, chunk_id, _by_text([text])[0])
    conn.commit()
    del stub_document_embedder[:]
    return conn


def _questions(tmp_path, *queries: str) -> list[golden.Question]:
    lines = [_line(id=f"q{n:04d}", query=query) for n, query in enumerate(queries, 1)]
    return golden.load_questions(_write(tmp_path, *lines))


def test_embed_missing_stores_one_vector_per_question_under_the_declared_identity(
    tmp_path, store, stub_document_embedder
):
    path = tmp_path / "vectors.jsonl"
    questions = _questions(tmp_path, "what is attention", "what is memory")

    assert golden.embed_missing(store, questions, path) == 2

    identity, vectors = golden.load_vectors(path)
    assert identity["model"] == "bge-m3"
    assert set(vectors) == {golden.vector_key("Query: ", q.query) for q in questions}
    # The embedder received each query behind the space's instruction, never the bare text.
    assert {"Query: what is attention", "Query: what is memory"} <= set(stub_document_embedder)
    assert "what is attention" not in stub_document_embedder


def test_a_store_with_fewer_than_three_public_passages_proves_no_embedder(tmp_path, store):
    store.execute("DELETE FROM chunk_occurrences WHERE chunk_index > 2")  # one private passage and two public ones
    path = tmp_path / "vectors.jsonl"

    with pytest.raises(ValueError, match="fewer than three public passages"):
        golden.embed_missing(store, _questions(tmp_path, "what is attention"), path)

    assert not path.exists()


def test_a_stored_vector_reads_back_bit_for_bit_and_searches_as_the_live_one(tmp_path, store):
    path = tmp_path / "vectors.jsonl"
    (question,) = _questions(tmp_path, "what is attention")
    golden.embed_missing(store, [question], path)

    identity, vectors = golden.load_vectors(path)
    vector = vectors[golden.vector_key("Query: ", question.query)]
    live = [hit.chunk_id for hit in search(store, question.query, mode="vec", top_k=5)]
    replayed = search(
        store, question.query, mode="vec", top_k=5, query_embedding=vector, query_embedding_identity=identity
    )
    assert [hit.chunk_id for hit in replayed] == live


def test_a_second_call_embeds_nothing_and_an_edit_embeds_only_the_edited_question(
    tmp_path, store, stub_document_embedder
):
    path = tmp_path / "vectors.jsonl"
    golden.embed_missing(store, _questions(tmp_path, "what is attention", "what is memory"), path)
    del stub_document_embedder[:]

    assert golden.embed_missing(store, _questions(tmp_path, "what is attention", "what is memory"), path) == 0
    assert stub_document_embedder == []

    edited = _questions(tmp_path, "what is attention", "what is forgetting")
    assert golden.embed_missing(store, edited, path) == 1
    assert set(golden.load_vectors(path)[1]) == {golden.vector_key("Query: ", q.query) for q in edited}


def test_another_declared_identity_embeds_everything_again(tmp_path, store):
    path = tmp_path / "vectors.jsonl"
    questions = _questions(tmp_path, "what is attention")
    golden.embed_missing(store, questions, path)
    header, *rest = path.read_text().splitlines()
    other = json.loads(header)
    other["identity"]["model"] = "another-model"
    path.write_text("\n".join([json.dumps(other), *rest]) + "\n")

    assert golden.embed_missing(store, questions, path) == 1
    assert golden.load_vectors(path)[0]["model"] == "bge-m3"


def test_an_embedder_that_does_not_reproduce_the_store_is_refused_before_anything_is_written(
    tmp_path, store, stub_document_embedder
):
    stub_document_embedder.answer = staticmethod(lambda texts, **_: [_unit(0.0, 1.0)] * len(texts))
    path = tmp_path / "vectors.jsonl"

    with pytest.raises(ValueError, match="does not reproduce"):
        golden.embed_missing(store, _questions(tmp_path, "what is attention"), path)

    assert not path.exists()
    # The passages it re-embedded for the check all belong to public documents.
    assert stub_document_embedder and all("number 0" not in text for text in stub_document_embedder)


def test_a_vector_that_does_not_search_as_the_live_query_is_refused(tmp_path, store, stub_document_embedder):
    seen: list[str] = []

    def drifting(texts, model=None, expected_dim=None):
        """The query is one passage's vector when it is first embedded and another's afterwards: the stored vector
        cannot be the live one."""
        vectors = []
        for text in texts:
            if text.startswith("Query: "):
                passage = 5 if text in seen else 1
                vectors.append(_by_text([f"passage number {passage} about attention and memory"])[0])
            else:
                vectors.append(_by_text([text])[0])
            seen.append(text)
        return vectors

    stub_document_embedder.answer = staticmethod(drifting)
    path = tmp_path / "vectors.jsonl"

    with pytest.raises(ValueError, match="live"):
        golden.embed_missing(store, _questions(tmp_path, "what is attention"), path)

    assert not path.exists()


def test_every_question_has_its_vector_and_no_vector_is_orphan():
    from knowledge_base.db import default_query_instruction

    identity, vectors = golden.load_vectors()
    instruction = default_query_instruction(identity["model"])  # the snapshot's space records none of its own
    assert set(vectors) == {golden.vector_key(instruction, question.query) for question in golden.load_questions()}


def test_the_set_meets_its_floors():
    """The floors of #716 are minimums, so that real queries can join: enough of every kind to say something of it."""
    from collections import Counter

    from tests.memarchbench import scores

    questions = [question for question in golden.load_questions() if not question.set]  # the first sets only (#811)
    kinds = Counter(question.category for question in questions)
    types = Counter(question.type for question in questions)

    assert sum(question.scored and not scores.missed(question) for question in questions) >= 100
    assert kinds["unanswerable"] >= 10
    assert {name: types[name] for name in golden.TYPES if types[name] < 10} == {}
    assert types["single_hop"] <= 0.6 * len(questions)
    assert {name: kinds[name] for name in golden.CATEGORIES if name != "named_terms" and kinds[name] < 12} == {}
