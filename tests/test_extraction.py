"""Tests for structured extraction (methods, datasets, metrics)."""

import json
import logging
import re
from unittest.mock import patch

import httpx

from knowledge_base.db import get_connection, init_schema
from knowledge_base.exceptions import ExtractionError, NotFoundError
import pytest

from knowledge_base.extraction import (
    _clear_previous_extraction,
    _collect_entity_mentions,
    _extract_map_reduce,
    _extract_single_pass,
    _get_paper_chunks,
    _map_extract,
    _record_entity,
    _resolve_entities,
    _sanitize_str,
    _store_resolved,
    get_entities,
    record_method,
    record_dataset,
    record_metric,
    get_methods,
    get_datasets,
    get_metrics,
    compare_papers,
    extract_structure,
)
from knowledge_base.ingest import ingest_file
from knowledge_base.papers import register_paper
from tests.conftest import add_chunk, fake_embedding_provider


def _setup(tmp_path):
    db_path = tmp_path / "test.db"
    conn = get_connection(db_path)
    init_schema(conn)
    return conn


# --- record_method / get_methods ---


def test_record_and_get_method(tmp_path):
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test Paper")["paper_id"]

    result = record_method(conn, "Transformer", p, "Self-attention based architecture")
    assert "method_id" in result

    methods = get_methods(conn, p)
    assert len(methods) == 1
    assert methods[0]["name"] == "Transformer"
    assert methods[0]["description"] == "Self-attention based architecture"


def test_record_method_upsert(tmp_path):
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test Paper")["paper_id"]

    record_method(conn, "Transformer", p, "V1 description")
    record_method(conn, "Transformer", p, "V2 description")

    methods = get_methods(conn, p)
    assert len(methods) == 1
    assert methods[0]["description"] == "V2 description"


# --- record_dataset / get_datasets ---


def test_record_and_get_dataset(tmp_path):
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test Paper")["paper_id"]

    result = record_dataset(conn, "ImageNet", p, "1M images, 1000 classes")
    assert "dataset_id" in result

    datasets = get_datasets(conn, p)
    assert len(datasets) == 1
    assert datasets[0]["name"] == "ImageNet"


# --- record_metric / get_metrics ---


def test_record_and_get_metric(tmp_path):
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test Paper")["paper_id"]
    m = record_method(conn, "ResNet", p)["method_id"]
    d = record_dataset(conn, "ImageNet", p)["dataset_id"]

    result = record_metric(conn, "accuracy", 76.1, p, method_id=m, dataset_id=d, unit="%")
    assert "metric_id" in result

    metrics = get_metrics(conn, p)
    assert len(metrics) == 1
    assert metrics[0]["name"] == "accuracy"
    assert metrics[0]["value"] == 76.1
    assert metrics[0]["unit"] == "%"
    assert metrics[0]["method_name"] == "ResNet"
    assert metrics[0]["dataset_name"] == "ImageNet"


# --- compare_papers ---


def test_compare_papers_shared_dataset(tmp_path):
    conn = _setup(tmp_path)
    p1 = register_paper(conn, "ResNet Paper")["paper_id"]
    p2 = register_paper(conn, "ViT Paper")["paper_id"]

    m1 = record_method(conn, "ResNet", p1)["method_id"]
    m2 = record_method(conn, "ViT", p2)["method_id"]

    d1 = record_dataset(conn, "ImageNet", p1)["dataset_id"]
    d2 = record_dataset(conn, "ImageNet", p2)["dataset_id"]

    record_metric(conn, "top-1 accuracy", 76.1, p1, method_id=m1, dataset_id=d1, unit="%")
    record_metric(conn, "top-1 accuracy", 81.3, p2, method_id=m2, dataset_id=d2, unit="%")

    comparison = compare_papers(conn, [p1, p2])
    assert len(comparison) >= 1

    # Should find ImageNet as shared dataset with both metrics
    imagenet = next(c for c in comparison if c["dataset"] == "ImageNet")
    assert len(imagenet["results"]) == 2


def test_compare_papers_no_shared(tmp_path):
    conn = _setup(tmp_path)
    p1 = register_paper(conn, "Paper A")["paper_id"]
    p2 = register_paper(conn, "Paper B")["paper_id"]

    m1 = record_method(conn, "Method A", p1)["method_id"]
    d1 = record_dataset(conn, "Dataset A", p1)["dataset_id"]
    record_metric(conn, "accuracy", 90.0, p1, method_id=m1, dataset_id=d1)

    comparison = compare_papers(conn, [p1, p2])
    # No shared datasets
    assert comparison == []


@pytest.mark.parametrize("paper_ids", [[], [1]], ids=["empty", "single"])
def test_compare_papers_fewer_than_two_returns_empty(tmp_path, paper_ids):
    """compare_papers early-returns [] when given fewer than two paper_ids."""
    conn = _setup(tmp_path)
    assert compare_papers(conn, paper_ids) == []


# --- extract_structure ---

FAKE_LLM_RESPONSE = json.dumps(
    {
        "methods": [{"name": "BERT", "description": "Bidirectional encoder"}],
        "datasets": [{"name": "GLUE", "description": "NLU benchmark"}],
        "metrics": [
            {
                "metric": "accuracy",
                "value": 88.5,
                "unit": "%",
                "method": "BERT",
                "dataset": "GLUE",
            }
        ],
    }
)


@pytest.mark.usefixtures("stub_document_embedder")
def test_extract_structure_basic(tmp_path):
    conn = _setup(tmp_path)

    md = tmp_path / "paper.md"
    md.write_text("BERT achieves 88.5% accuracy on GLUE benchmark.\n")
    ingest_file(conn, md)

    p = register_paper(conn, "BERT Paper", source_uri=str(md.resolve()))["paper_id"]

    def _mock_llm_call(prompt, *, conn=None, cfg=None, client=None):
        return FAKE_LLM_RESPONSE

    with patch("knowledge_base.extraction._llm_call", _mock_llm_call):
        result = extract_structure(conn, p)

    assert result["methods_added"] == 1
    assert result["datasets_added"] == 1
    assert result["metrics_added"] == 1

    methods = get_methods(conn, p)
    assert methods[0]["name"] == "BERT"

    datasets = get_datasets(conn, p)
    assert datasets[0]["name"] == "GLUE"

    metrics = get_metrics(conn, p)
    assert metrics[0]["value"] == 88.5


@pytest.mark.usefixtures("stub_document_embedder")
def test_extract_structure_no_chunks(tmp_path):
    conn = _setup(tmp_path)
    p = register_paper(conn, "Empty Paper")["paper_id"]

    with pytest.raises(NotFoundError, match="No chunks found"):
        extract_structure(conn, p)


def test_entity_tables_exist(tmp_path):
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test")["paper_id"]
    conn.execute(
        "INSERT INTO entities (canonical_name, entity_type, paper_id) VALUES (?, ?, ?)",
        ("CNN-LSTM", "method", p),
    )
    row = conn.execute("SELECT * FROM entities WHERE canonical_name = 'CNN-LSTM'").fetchone()
    assert row is not None
    assert row["entity_type"] == "method"

    # entity_mentions table — need a real chunk for FK
    from knowledge_base.ingest import ingest_file

    md = tmp_path / "doc.md"
    md.write_text("test content")
    with fake_embedding_provider():
        ingest_file(conn, md)
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]
    conn.execute(
        "INSERT INTO entity_mentions (entity_id, surface_form, chunk_id, confidence) VALUES (?, ?, ?, ?)",
        (row["id"], "our method", chunk_id, 0.9),
    )


def test_map_extract_single_chunk(tmp_path):
    _setup(tmp_path)

    fake_response = json.dumps(
        {
            "methods": [
                {
                    "name": "BERT",
                    "description": "Encoder",
                    "surface_forms": ["BERT", "our model"],
                }
            ],
            "datasets": [
                {
                    "name": "GLUE",
                    "description": "NLU benchmark",
                    "surface_forms": ["GLUE"],
                }
            ],
            "metrics": [
                {
                    "metric": "accuracy",
                    "value": 88.5,
                    "unit": "%",
                    "method": "BERT",
                    "dataset": "GLUE",
                }
            ],
        }
    )

    cfg = {"provider": "ollama", "model": "test", "base_url": "http://localhost:11434"}
    with patch("knowledge_base.extraction._llm_call", return_value=fake_response):
        result = _map_extract(
            chunk_id=1,
            chunk_text="Our model BERT achieves 88.5% on GLUE.",
            chunk_index=0,
            total_chunks=1,
            cfg=cfg,
        )

    assert len(result["methods"]) == 1
    assert result["methods"][0]["chunk_id"] == 1
    assert result["methods"][0]["surface_forms"] == ["BERT", "our model"]
    assert len(result["metrics"]) == 1
    assert result["metrics"][0]["chunk_id"] == 1


def test_resolve_entities_merges_aliases(tmp_path):
    _setup(tmp_path)

    map_results = [
        {
            "methods": [
                {
                    "name": "CNN-LSTM",
                    "description": "Proposed arch",
                    "surface_forms": ["CNN-LSTM", "our method"],
                    "chunk_id": 1,
                }
            ],
            "datasets": [],
            "metrics": [],
        },
        {
            "methods": [
                {
                    "name": "the proposed approach",
                    "description": "See section 3",
                    "surface_forms": ["the proposed approach"],
                    "chunk_id": 5,
                }
            ],
            "datasets": [],
            "metrics": [],
        },
    ]

    resolve_response = json.dumps(
        {
            "groups": [
                {
                    "canonical": "CNN-LSTM",
                    "type": "method",
                    "members": ["CNN-LSTM", "our method", "the proposed approach"],
                },
            ],
        }
    )

    cfg = {"provider": "ollama", "model": "test", "base_url": "http://localhost:11434"}
    with patch("knowledge_base.extraction._llm_call", return_value=resolve_response):
        resolution = _resolve_entities(map_results, cfg)

    assert len(resolution["groups"]) == 1
    assert resolution["groups"][0]["canonical"] == "CNN-LSTM"
    assert "the proposed approach" in resolution["groups"][0]["members"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_store_resolved_writes_entities_and_methods(tmp_path):
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("CNN-LSTM achieves 92% accuracy on CIFAR-10.\n")
    ingest_file(conn, md)
    p = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))["paper_id"]

    # Get actual chunk_id from the DB
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    map_results = [
        {
            "methods": [
                {
                    "name": "CNN-LSTM",
                    "description": "Hybrid arch",
                    "surface_forms": ["CNN-LSTM", "our method"],
                    "chunk_id": chunk_id,
                }
            ],
            "datasets": [
                {
                    "name": "CIFAR-10",
                    "description": "Image dataset",
                    "surface_forms": ["CIFAR-10"],
                    "chunk_id": chunk_id,
                }
            ],
            "metrics": [
                {
                    "metric": "accuracy",
                    "value": 92.0,
                    "unit": "%",
                    "method": "CNN-LSTM",
                    "dataset": "CIFAR-10",
                    "chunk_id": chunk_id,
                }
            ],
        },
    ]
    resolution = {
        "groups": [
            {
                "canonical": "CNN-LSTM",
                "type": "method",
                "members": ["CNN-LSTM", "our method"],
            },
            {"canonical": "CIFAR-10", "type": "dataset", "members": ["CIFAR-10"]},
        ],
    }

    result = _store_resolved(conn, p, map_results, resolution)
    assert result["methods_added"] >= 1
    assert result["datasets_added"] >= 1
    assert result["metrics_added"] >= 1

    # Check entities table
    entities = conn.execute("SELECT * FROM entities WHERE paper_id = ?", (p,)).fetchall()
    assert len(entities) == 2

    # Check entity_mentions
    mentions = conn.execute(
        "SELECT em.* FROM entity_mentions em JOIN entities e ON em.entity_id = e.id WHERE e.paper_id = ?",
        (p,),
    ).fetchall()
    assert len(mentions) >= 2  # "CNN-LSTM" + "our method" at minimum


def test_clear_previous_extraction_idempotent(tmp_path):
    """Running extraction twice produces same result, not duplicates."""
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test")["paper_id"]
    record_method(conn, "OldMethod", p, "should be removed", source="llm_extraction")
    assert len(get_methods(conn, p)) == 1

    _clear_previous_extraction(conn, p)
    assert len(get_methods(conn, p)) == 0


def _found(methods, metrics):
    return {
        "methods": [{"name": n, "description": d} for n, d in methods.items()],
        "datasets": [{"name": "WMT", "description": "found"}],
        "metrics": list(metrics),
    }


def _single_pass_run(conn, paper_id, methods, metrics=()):
    text = " ".join([*methods, "WMT", *(str(m["value"]) for m in metrics)])
    with patch("knowledge_base.extraction._llm_call", return_value=json.dumps(_found(methods, metrics))):
        _extract_single_pass(conn, paper_id, [{"id": None, "content": text}])


def _map_reduce_run(conn, paper_id, methods, metrics=()):
    _store_resolved(conn, paper_id, [_found(methods, metrics)], {"groups": []})


@pytest.mark.parametrize("extract", [_single_pass_run, _map_reduce_run])
def test_an_extraction_run_again_keeps_what_the_user_recorded(tmp_path, extract):
    """Only what an extraction stored is replaced (#321)."""
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test")["paper_id"]
    extract(conn, p, {"Gone": "found", "Edited": "found", "Again": "found"}, [{"metric": "F1", "value": 0.5}])
    record_method(conn, "Edited", p, "the user's words")
    record_method(conn, "Added", p, "the user's own")
    record_dataset(conn, "Own set", p, "the user's own")
    record_metric(conn, "BLEU", 28.4, p)

    extract(conn, p, {"Edited": "found again", "Again": "found again"}, [{"metric": "F1", "value": 0.6}])

    assert {m["name"]: (m["description"], m["source"]) for m in get_methods(conn, p)} == {
        "Edited": ("the user's words", "user"),
        "Added": ("the user's own", "user"),
        "Again": ("found again", "llm_extraction"),
    }
    assert {d["name"]: d["source"] for d in get_datasets(conn, p)} == {"Own set": "user", "WMT": "llm_extraction"}
    assert {(m["name"], m["value"], m["source"]) for m in get_metrics(conn, p)} == {
        ("BLEU", 28.4, "user"),
        ("F1", 0.6, "llm_extraction"),
    }
    assert {e["canonical_name"] for e in get_entities(conn, p)} == {"Edited", "Again", "WMT"}


@pytest.mark.parametrize("kind", ["methods", "datasets"])
@pytest.mark.parametrize(("second", "kept"), [(None, "first"), ("second", "second")])
def test_a_name_the_single_pass_finds_twice_is_one_finding(tmp_path, kind, second, kept):
    """It is counted once, and its two rows say the same: the last description the model gave (#213)."""
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test")["paper_id"]
    answer = json.dumps({kind: [{"name": "GLUE", "description": "first"}, {"name": "GLUE", "description": second}]})
    with patch("knowledge_base.extraction._llm_call", return_value=answer):
        result = _extract_single_pass(conn, p, [{"id": None, "content": "GLUE"}])

    assert result == {
        "paper_id": p,
        "methods_added": int(kind == "methods"),
        "datasets_added": int(kind == "datasets"),
        "metrics_added": 0,
        "ungrounded_dropped": 0,
    }
    (row,) = (get_methods if kind == "methods" else get_datasets)(conn, p)
    (entity,) = get_entities(conn, p)
    assert (row["description"], entity["description"]) == (kept, kept)


def test_a_metric_the_user_recorded_keeps_its_extracted_method_and_dataset(tmp_path):
    """The metric refers to rows of an earlier extraction, which the next one may not find again (#321)."""
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test")["paper_id"]
    _map_reduce_run(conn, p, {"Gone": "found"})
    other = register_paper(conn, "Other")["paper_id"]
    method, dataset = get_methods(conn, p)[0]["id"], get_datasets(conn, p)[0]["id"]
    record_metric(conn, "BLEU", 28.4, other, method_id=method, dataset_id=dataset)

    _map_reduce_run(conn, p, {"New": "found"})

    (metric,) = get_metrics(conn, other)
    assert (metric["method_name"], metric["dataset_name"]) == ("Gone", "WMT")


@pytest.mark.usefixtures("stub_document_embedder")
def test_extract_structure_fast_path_short_doc(tmp_path):
    """Short docs (<8000 chars) use single LLM call, no entity resolution."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("BERT achieves 88.5% accuracy on GLUE benchmark.\n")
    ingest_file(conn, md)
    p = register_paper(conn, "BERT Paper", source_uri=str(md.resolve()))["paper_id"]

    def _mock_llm_call(prompt, *, conn=None, cfg=None, client=None):
        return FAKE_LLM_RESPONSE

    with patch("knowledge_base.extraction._llm_call", _mock_llm_call):
        result = extract_structure(conn, p)

    assert result["methods_added"] == 1
    assert result["datasets_added"] == 1
    assert result["metrics_added"] == 1


@pytest.mark.usefixtures("stub_document_embedder")
def test_estimate_extraction_time_long_doc(tmp_path):
    """estimate_extraction_time reports is_long for large documents."""
    from knowledge_base.extraction import estimate_extraction_time

    conn = _setup(tmp_path)
    md = tmp_path / "long.md"
    md.write_text("\n".join(f"Section {i}: " + f"content-{i} " * 100 for i in range(50)))
    ingest_file(conn, md)
    p = register_paper(conn, "Long Paper", source_uri=str(md.resolve()))["paper_id"]

    est = estimate_extraction_time(conn, p)
    assert est["is_long"] is True
    assert "estimated_seconds" in est
    assert est["chunk_count"] > 0


@pytest.mark.usefixtures("stub_document_embedder")
def test_extract_structure_map_reduce(tmp_path):
    """Long docs run the full pipeline."""
    conn = _setup(tmp_path)
    md = tmp_path / "long.md"
    md.write_text("\n".join(f"Section {i} on ResNet: " + f"content-{i} " * 100 for i in range(20)))
    ingest_file(conn, md)
    p = register_paper(conn, "Long Paper", source_uri=str(md.resolve()))["paper_id"]

    map_response = json.dumps(
        {
            "methods": [
                {
                    "name": "ResNet",
                    "description": "Deep residual",
                    "surface_forms": ["ResNet"],
                }
            ],
            "datasets": [],
            "metrics": [],
        }
    )
    resolve_response = json.dumps(
        {
            "groups": [{"canonical": "ResNet", "type": "method", "members": ["ResNet"]}],
        }
    )
    call_count = {"n": 0}

    def _mock_llm(prompt, *, conn=None, cfg=None, client=None):
        call_count["n"] += 1
        if "Group mentions" in prompt or "canonical" in prompt.lower():
            return resolve_response
        return map_response

    with patch("knowledge_base.extraction._llm_call", _mock_llm):
        result = extract_structure(conn, p)

    assert "confirm_required" not in result
    assert result["methods_added"] >= 1


@pytest.mark.usefixtures("stub_document_embedder")
def test_get_entities(tmp_path):
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test")["paper_id"]

    conn.execute(
        "INSERT INTO entities (canonical_name, entity_type, paper_id, description) VALUES (?, ?, ?, ?)",
        ("CNN-LSTM", "method", p, "Hybrid architecture"),
    )
    eid = conn.execute("SELECT last_insert_rowid()").fetchone()[0]

    md = tmp_path / "doc.md"
    md.write_text("test content")
    ingest_file(conn, md)
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    conn.execute(
        "INSERT INTO entity_mentions (entity_id, surface_form, chunk_id, confidence) VALUES (?, ?, ?, ?)",
        (eid, "our method", chunk_id, 0.9),
    )
    conn.commit()

    entities = get_entities(conn, p)
    assert len(entities) == 1
    assert entities[0]["canonical_name"] == "CNN-LSTM"
    assert len(entities[0]["mentions"]) == 1
    assert entities[0]["mentions"] == [{"surface_form": "our method", "chunk_id": chunk_id, "confidence": 0.9}]


def test_an_unknown_entity_table_never_reaches_the_sql(kb_conn):
    with pytest.raises(ValueError, match="Invalid entity table"):
        _record_entity(kb_conn, "papers", "BERT", 1)


def test_a_stored_text_keeps_its_line_breaks_and_loses_its_control_characters():
    assert _sanitize_str("one\ttwo\r\nthree\x07\x00", 100) == "one\ttwo\r\nthree"


# --- map-reduce error visibility ---


@pytest.mark.usefixtures("stub_document_embedder")
def test_map_reduce_all_chunks_fail_reports_errors(tmp_path):
    """When all chunks return empty, the error list is populated."""
    conn = _setup(tmp_path)
    md = tmp_path / "long.md"
    md.write_text("\n".join(f"Section {i}: " + f"content-{i} " * 100 for i in range(20)))
    ingest_file(conn, md)
    p = register_paper(conn, "Fail Paper", source_uri=str(md.resolve()))["paper_id"]

    def _mock_llm_empty(prompt, *, conn=None, cfg=None, client=None):
        raise ValueError("LLM returned empty response (possible thinking-mode issue)")

    with (
        patch("knowledge_base.extraction._llm_call", _mock_llm_empty),
        pytest.raises(ExtractionError, match="All chunks failed extraction") as exc_info,
    ):
        extract_structure(conn, p)

    assert exc_info.value.errors is not None
    assert len(exc_info.value.errors) > 0
    assert "empty response" in exc_info.value.errors[0]["error"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_store_resolved_passes_chunk_id_to_metrics(tmp_path):
    """Map-reduce path: record_metric receives chunk_id from per-chunk extraction."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("ResNet gets 95% on ImageNet.\n")
    ingest_file(conn, md)
    p = register_paper(conn, "Test", source_uri=str(md.resolve()))["paper_id"]
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    map_results = [
        {
            "methods": [
                {
                    "name": "ResNet",
                    "description": "Deep residual net",
                    "chunk_id": chunk_id,
                }
            ],
            "datasets": [
                {
                    "name": "ImageNet",
                    "description": "Image dataset",
                    "chunk_id": chunk_id,
                }
            ],
            "metrics": [
                {
                    "metric": "accuracy",
                    "value": 95.0,
                    "unit": "%",
                    "method": "ResNet",
                    "dataset": "ImageNet",
                    "chunk_id": chunk_id,
                }
            ],
        }
    ]
    resolution = {"groups": []}

    _store_resolved(conn, p, map_results, resolution)

    row = conn.execute("SELECT chunk_id FROM metrics WHERE paper_id = ?", (p,)).fetchone()
    assert row is not None
    assert row["chunk_id"] == chunk_id


@pytest.mark.usefixtures("stub_document_embedder")
def test_single_pass_passes_first_chunk_id_to_metrics(tmp_path):
    """Single-pass path: record_metric receives first_chunk_id as approximate provenance."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("BERT achieves 88.5% accuracy on GLUE.\n")
    ingest_file(conn, md)
    p = register_paper(conn, "BERT Paper", source_uri=str(md.resolve()))["paper_id"]

    first_chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    def _mock_llm_call(prompt, *, conn=None, cfg=None, client=None):
        return FAKE_LLM_RESPONSE

    with patch("knowledge_base.extraction._llm_call", _mock_llm_call):
        result = extract_structure(conn, p)

    assert result["metrics_added"] == 1
    row = conn.execute("SELECT chunk_id FROM metrics WHERE paper_id = ?", (p,)).fetchone()
    assert row is not None
    assert row["chunk_id"] == first_chunk_id


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("table", ["methods", "datasets"])
def test_store_resolved_passes_chunk_id_to_methods_and_datasets(tmp_path, table):
    """Map-reduce path: record_method/record_dataset receive chunk_id from mentions."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("ResNet gets 95% on ImageNet.\n")
    ingest_file(conn, md)
    p = register_paper(conn, "Test", source_uri=str(md.resolve()))["paper_id"]
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    map_results = [
        {
            "methods": [
                {
                    "name": "ResNet",
                    "description": "Deep residual net",
                    "chunk_id": chunk_id,
                }
            ],
            "datasets": [
                {
                    "name": "ImageNet",
                    "description": "Image dataset",
                    "chunk_id": chunk_id,
                }
            ],
            "metrics": [],
        }
    ]
    resolution = {"groups": []}

    _store_resolved(conn, p, map_results, resolution)

    row = conn.execute(f"SELECT chunk_id FROM {table} WHERE paper_id = ?", (p,)).fetchone()  # noqa: S608  # trusted internal identifier, not user input
    assert row is not None
    assert row["chunk_id"] == chunk_id


@pytest.mark.parametrize("table,entity_type", [("methods", "methods"), ("datasets", "datasets")])
def test_store_resolved_description_and_chunk_id_same_provenance(tmp_path, table, entity_type):
    """Description and chunk_id must originate from the same chunk (#39).

    When an entity is mentioned across multiple chunks but only the second
    chunk provides a description, the stored chunk_id must be the chunk
    that supplied the description — not the first-mention chunk.
    """
    conn = _setup(tmp_path)
    source_uri = str((tmp_path / "paper.md").resolve())
    p = register_paper(conn, "Provenance Test", source_uri=source_uri)["paper_id"]

    # Create two chunks directly — this test targets _store_resolved,
    # not the chunking logic.
    add_chunk(conn, "chunk one", source_uri=source_uri, metadata="{}")
    add_chunk(conn, "chunk two", source_uri=source_uri, chunk_index=1, metadata="{}")
    conn.commit()
    chunks = conn.execute("SELECT id FROM passages ORDER BY chunk_index").fetchall()
    chunk_1 = chunks[0]["id"]
    chunk_2 = chunks[1]["id"]

    entity_name = "ResNet" if table == "methods" else "ImageNet"
    map_results = [
        {
            entity_type: [
                {
                    "name": entity_name,
                    "chunk_id": chunk_1,
                },  # mention without description
            ],
            "metrics": [],
            # ensure both entity type keys are present
            "methods" if entity_type == "datasets" else "datasets": [],
        },
        {
            entity_type: [
                {
                    "name": entity_name,
                    "description": "Detailed description from chunk 2",
                    "chunk_id": chunk_2,
                },
            ],
            "metrics": [],
            "methods" if entity_type == "datasets" else "datasets": [],
        },
    ]
    resolution = {"groups": []}

    _store_resolved(conn, p, map_results, resolution)

    row = conn.execute(f"SELECT description, chunk_id FROM {table} WHERE paper_id = ?", (p,)).fetchone()  # noqa: S608  # trusted internal identifier, not user input
    assert row is not None
    assert row["description"] == "Detailed description from chunk 2"
    # chunk_id must match the chunk that provided the description
    assert row["chunk_id"] == chunk_2, f"chunk_id should be {chunk_2} (description source) but got {row['chunk_id']}"


@pytest.mark.usefixtures("stub_document_embedder")
@pytest.mark.parametrize("table", ["methods", "datasets"])
def test_single_pass_passes_first_chunk_id_to_methods_and_datasets(tmp_path, table):
    """Single-pass path: record_method/record_dataset receive first_chunk_id."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("BERT achieves 88.5% accuracy on GLUE.\n")
    ingest_file(conn, md)
    p = register_paper(conn, "BERT Paper", source_uri=str(md.resolve()))["paper_id"]

    first_chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    def _mock_llm_call(prompt, *, conn=None, cfg=None, client=None):
        return FAKE_LLM_RESPONSE

    with patch("knowledge_base.extraction._llm_call", _mock_llm_call):
        result = extract_structure(conn, p)

    assert result["methods_added"] >= 1
    row = conn.execute(f"SELECT chunk_id FROM {table} WHERE paper_id = ?", (p,)).fetchone()  # noqa: S608  # trusted internal identifier, not user input
    assert row is not None
    assert row["chunk_id"] == first_chunk_id


# --- commit=False batching (issue #18) ---


@pytest.mark.parametrize(
    "record_func, get_func, record_args",
    [
        (record_method, get_methods, ("Transformer",)),
        (record_dataset, get_datasets, ("ImageNet",)),
        (record_metric, get_metrics, ("accuracy", 0.95)),
    ],
    ids=["method", "dataset", "metric"],
)
def test_record_commit_false_does_not_persist(tmp_path, record_func, get_func, record_args):
    """When commit=False, data is visible in-transaction but not persisted."""
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test Paper")["paper_id"]
    record_func(conn, *record_args, p, commit=False)
    # Visible within same connection (uncommitted read)
    assert len(get_func(conn, p)) == 1
    # Rollback should discard the uncommitted write
    conn.rollback()
    assert len(get_func(conn, p)) == 0


def test_record_method_default_commit_persists(tmp_path):
    """Default commit=True still auto-commits (backward compat)."""
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test Paper")["paper_id"]
    record_method(conn, "ResNet", p)
    conn.rollback()  # Should have no effect — already committed
    assert len(get_methods(conn, p)) == 1


def test_batch_commit_atomicity(tmp_path):
    """Multiple commit=False calls followed by one conn.commit() is atomic."""
    conn = _setup(tmp_path)
    p = register_paper(conn, "Test Paper")["paper_id"]
    record_method(conn, "BERT", p, commit=False)
    record_dataset(conn, "GLUE", p, commit=False)
    m = record_method(conn, "BERT", p, commit=False)  # upsert
    record_metric(conn, "F1", 0.88, p, method_id=m["method_id"], commit=False)
    # All visible pre-commit
    assert len(get_methods(conn, p)) == 1
    assert len(get_datasets(conn, p)) == 1
    assert len(get_metrics(conn, p)) == 1
    # Single commit persists everything
    conn.commit()
    conn.rollback()  # No effect
    assert len(get_methods(conn, p)) == 1
    assert len(get_datasets(conn, p)) == 1
    assert len(get_metrics(conn, p)) == 1


# ── _store_resolved: malformed resolution groups ──────────────────────


@pytest.mark.usefixtures("stub_document_embedder")
def test_store_resolved_skips_group_missing_canonical(tmp_path, caplog):
    """Groups without 'canonical' key are skipped with a warning, not KeyError."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Some method described here.\n")
    ingest_file(conn, md)
    p = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))["paper_id"]
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    map_results = [
        {
            "methods": [
                {
                    "name": "MethodA",
                    "description": "A method",
                    "surface_forms": ["MethodA"],
                    "chunk_id": chunk_id,
                }
            ],
            "datasets": [],
            "metrics": [],
        },
    ]
    # One valid group, one missing "canonical"
    resolution = {
        "groups": [
            {"canonical": "MethodA", "type": "method", "members": ["MethodA"]},
            {"type": "method", "members": ["OrphanMethod"]},  # no canonical
        ],
    }

    with caplog.at_level(logging.WARNING, logger="knowledge_base.extraction"):
        result = _store_resolved(conn, p, map_results, resolution)

    assert result["methods_added"] >= 1
    assert any("missing 'canonical'" in msg for msg in caplog.messages)


@pytest.mark.usefixtures("stub_document_embedder")
def test_store_resolved_skips_group_with_empty_canonical(tmp_path, caplog):
    """Groups with empty-string canonical are skipped like missing ones."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Some content.\n")
    ingest_file(conn, md)
    p = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))["paper_id"]

    map_results = [{"methods": [], "datasets": [], "metrics": []}]
    resolution = {
        "groups": [
            {"canonical": "", "type": "method", "members": ["Ghost"]},
        ],
    }

    with caplog.at_level(logging.WARNING, logger="knowledge_base.extraction"):
        result = _store_resolved(conn, p, map_results, resolution)

    assert result["methods_added"] == 0
    assert any("missing 'canonical'" in msg for msg in caplog.messages)


@pytest.mark.usefixtures("stub_document_embedder")
def test_store_resolved_all_groups_malformed(tmp_path, caplog):
    """All groups malformed — function completes without crash, 0 entities."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content.\n")
    ingest_file(conn, md)
    p = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))["paper_id"]

    map_results = [{"methods": [], "datasets": [], "metrics": []}]
    resolution = {
        "groups": [
            {"type": "method", "members": ["A"]},
            {"members": ["B"]},
            {},
        ],
    }

    with caplog.at_level(logging.WARNING, logger="knowledge_base.extraction"):
        result = _store_resolved(conn, p, map_results, resolution)

    assert result["methods_added"] == 0
    assert result["datasets_added"] == 0
    # All 3 groups should have triggered warnings
    canonical_warnings = [m for m in caplog.messages if "missing 'canonical'" in m]
    assert len(canonical_warnings) == 3


# --- rollback guard tests ---


def test_store_resolved_rollback_on_error(tmp_path):
    """Verify _store_resolved rolls back all writes when an exception occurs mid-transaction."""
    conn = _setup(tmp_path)
    md = tmp_path / "doc.md"
    md.write_text("# Test\nSome content")
    with fake_embedding_provider():
        ingest_file(conn, md)
    p = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))["paper_id"]

    # Pre-populate a method so we can verify rollback restores clean state
    record_method(conn, "PreExisting", p, "should survive", source="llm_extraction")

    map_results = [
        {
            "methods": [{"name": "MethodA", "description": "desc"}],
            "datasets": [{"name": "DatasetA", "description": "desc"}],
            "metrics": [
                {
                    "metric": "F1",
                    "value": "0.9",
                    "method": "MethodA",
                    "dataset": "DatasetA",
                }
            ],
        }
    ]
    resolution = {"groups": []}

    # Patch record_metric to raise after methods/datasets have been written
    with (
        patch(
            "knowledge_base.extraction.record_metric",
            side_effect=RuntimeError("simulated failure"),
        ),
        pytest.raises(RuntimeError, match="simulated failure"),
    ):
        _store_resolved(conn, p, map_results, resolution)

    # Verify rollback: no new methods or datasets from the failed transaction
    methods = get_methods(conn, p)
    method_names = [m["name"] for m in methods]
    assert "MethodA" not in method_names
    # _clear_previous_extraction deletes PreExisting, but rollback should restore it
    assert "PreExisting" in method_names

    datasets = get_datasets(conn, p)
    assert len([d for d in datasets if d["name"] == "DatasetA"]) == 0


def test_extract_single_pass_rollback_on_error(tmp_path):
    """Verify _extract_single_pass rolls back all writes when an exception occurs mid-transaction."""
    conn = _setup(tmp_path)
    md = tmp_path / "doc.md"
    md.write_text("# Test\nSome content")
    with fake_embedding_provider():
        ingest_file(conn, md)
    p = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))["paper_id"]

    record_method(conn, "PreExisting", p, "should survive", source="llm_extraction")

    chunks = [{"id": 1, "content": "NewMethod has an Acc of 0.95"}]

    llm_response = json.dumps(
        {
            "methods": [{"name": "NewMethod", "description": "desc"}],
            "datasets": [],
            "metrics": [{"metric": "Acc", "value": "0.95", "method": "NewMethod"}],
        }
    )

    with (
        patch("knowledge_base.extraction._llm_call", return_value=llm_response),
        patch(
            "knowledge_base.extraction.record_metric",
            side_effect=RuntimeError("simulated failure"),
        ),
        pytest.raises(RuntimeError, match="simulated failure"),
    ):
        _extract_single_pass(conn, p, chunks)

    methods = get_methods(conn, p)
    method_names = [m["name"] for m in methods]
    assert "NewMethod" not in method_names
    assert "PreExisting" in method_names


# --- Null-safety: LLM returning None for fields (issue #49) ---


def test_collect_entity_mentions_skips_none_name(tmp_path):
    """_collect_entity_mentions must not crash when LLM returns 'name': null."""
    extractions = [
        {
            "methods": [
                {"name": None, "description": "ghost method"},
                {"name": "RealMethod", "description": "valid"},
            ],
            "datasets": [
                {"name": None},
                {"name": "RealDataset", "description": "valid"},
            ],
        }
    ]
    mentions = _collect_entity_mentions(extractions)
    names = {m["name"] for m in mentions}
    assert "RealMethod" in names
    assert "RealDataset" in names
    assert len(mentions) == 2  # None-named items skipped


def test_store_resolved_handles_none_method_and_dataset(tmp_path):
    """_store_resolved must not crash when metric has 'method': null or 'dataset': null."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Some content about models.\n")
    with fake_embedding_provider():
        ingest_file(conn, md)
    p = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))["paper_id"]
    chunk_id = conn.execute("SELECT id FROM chunks LIMIT 1").fetchone()["id"]

    map_results = [
        {
            "methods": [
                {
                    "name": "BERT",
                    "description": "encoder",
                    "surface_forms": ["BERT"],
                    "chunk_id": chunk_id,
                }
            ],
            "datasets": [],
            "metrics": [
                {
                    "metric": "F1",
                    "value": 91.0,
                    "method": None,
                    "dataset": None,
                    "chunk_id": chunk_id,
                },
            ],
        }
    ]
    resolution = {
        "groups": [{"canonical": "BERT", "type": "method", "members": ["BERT"]}],
    }
    # Should not raise AttributeError: 'NoneType' has no attribute 'lower'
    result = _store_resolved(conn, p, map_results, resolution)
    assert result["metrics_added"] >= 1


def test_extract_single_pass_handles_none_fields(tmp_path):
    """_extract_single_pass must not crash when LLM returns null for name/metric fields."""
    conn = _setup(tmp_path)
    md = tmp_path / "doc.md"
    md.write_text("# Test\nSome content about methods.")
    with fake_embedding_provider():
        ingest_file(conn, md)
    p = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))["paper_id"]

    chunks = [{"id": 1, "content": "ValidMethod on ValidDataset"}]
    llm_response = json.dumps(
        {
            "methods": [
                {"name": None, "description": "ghost"},
                {"name": "ValidMethod", "description": "real"},
            ],
            "datasets": [
                {"name": None},
                {"name": "ValidDataset", "description": "real"},
            ],
            "metrics": [
                {"metric": None, "value": 0.5},
                {"metric": "Accuracy", "value": 0.95, "method": None, "dataset": None},
            ],
        }
    )
    with patch("knowledge_base.extraction._llm_call", return_value=llm_response):
        result = _extract_single_pass(conn, p, chunks)

    assert "error" not in result
    assert result["methods_added"] == 1  # Only ValidMethod
    assert result["datasets_added"] == 1  # Only ValidDataset


def test_collect_entity_mentions_handles_null_containers():
    """_collect_entity_mentions must not crash when 'methods' or 'datasets' is null."""
    extractions = [
        {"methods": None, "datasets": [{"name": "Valid", "description": "ok"}]},
        {"methods": [{"name": "Also Valid"}], "datasets": None},
    ]
    mentions = _collect_entity_mentions(extractions)
    names = {m["name"] for m in mentions}
    assert names == {"Valid", "Also Valid"}


def test_store_resolved_handles_null_containers(tmp_path):
    """_store_resolved must not crash when 'groups', 'methods', or 'metrics' is null."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content.\n")
    with fake_embedding_provider():
        ingest_file(conn, md)
    p = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))["paper_id"]

    map_results = [{"methods": None, "datasets": None, "metrics": None}]
    resolution = {"groups": None}
    result = _store_resolved(conn, p, map_results, resolution)
    assert result["methods_added"] == 0
    assert result["datasets_added"] == 0
    assert result["metrics_added"] == 0


def test_extract_single_pass_handles_null_containers(tmp_path):
    """_extract_single_pass must not crash when LLM returns null for methods/datasets/metrics."""
    conn = _setup(tmp_path)
    md = tmp_path / "doc.md"
    md.write_text("# Test\nContent.")
    with fake_embedding_provider():
        ingest_file(conn, md)
    p = register_paper(conn, "Test Paper", source_uri=str(md.resolve()))["paper_id"]

    chunks = [{"id": 1, "content": "some text"}]
    llm_response = json.dumps({"methods": None, "datasets": None, "metrics": None})
    with patch("knowledge_base.extraction._llm_call", return_value=llm_response):
        result = _extract_single_pass(conn, p, chunks)

    assert "error" not in result
    assert result["methods_added"] == 0
    assert result["datasets_added"] == 0


# --- Progress logging tests (#50) ---


def _make_chunks(n: int) -> list[dict]:
    """Create a list of fake chunk dicts for progress logging tests."""
    return [{"id": i + 1, "content": f"Chunk {i} content"} for i in range(n)]


_MAP_RESPONSE = json.dumps(
    {
        "methods": [
            {
                "name": "ResNet",
                "description": "Deep residual",
                "surface_forms": ["ResNet"],
            }
        ],
        "datasets": [
            {
                "name": "ImageNet",
                "description": "Image dataset",
                "surface_forms": ["ImageNet"],
            }
        ],
        "metrics": [
            {
                "metric": "accuracy",
                "value": 95.0,
                "unit": "%",
                "method": "ResNet",
                "dataset": "ImageNet",
            }
        ],
    }
)

_RESOLVE_RESPONSE = json.dumps(
    {
        "groups": [
            {"canonical": "ResNet", "type": "method", "members": ["ResNet"]},
            {"canonical": "ImageNet", "type": "dataset", "members": ["ImageNet"]},
        ]
    }
)


def _mock_llm_for_progress(prompt, *, conn=None, cfg=None, client=None):
    if "Group mentions" in prompt or "canonical" in prompt.lower():
        return _RESOLVE_RESPONSE
    return _MAP_RESPONSE


@pytest.mark.usefixtures("stub_document_embedder")
def test_map_reduce_logs_per_chunk_progress(tmp_path, caplog):
    """Each chunk emits an INFO log with chunk number, percentage, timing, and entity counts."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content " * 200)
    ingest_file(conn, md)
    p = register_paper(conn, "Test", source_uri=str(md.resolve()))["paper_id"]
    chunks = [
        {"id": row["id"], "content": row["content"]}
        for row in conn.execute(
            "SELECT id, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
            (str(md.resolve()),),
        ).fetchall()
    ]

    with (
        caplog.at_level(logging.INFO, logger="knowledge_base.extraction"),
        patch("knowledge_base.extraction._llm_call", _mock_llm_for_progress),
    ):
        _extract_map_reduce(conn, p, chunks)

    chunk_logs = [m for m in caplog.messages if "Chunk" in m and "/" in m]
    assert len(chunk_logs) == len(chunks)
    # First chunk log should contain entity counts
    assert "methods=" in chunk_logs[0]
    assert "datasets=" in chunk_logs[0]
    assert "metrics=" in chunk_logs[0]


@pytest.mark.usefixtures("stub_document_embedder")
def test_map_reduce_logs_revised_eta_every_5_chunks(tmp_path, caplog):
    """Revised ETA is logged every 5 chunks."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    # Need enough content for >5 chunks
    md.write_text("\n".join(f"Section {i}: " + f"content-{i} " * 100 for i in range(10)))
    ingest_file(conn, md)
    p = register_paper(conn, "Test", source_uri=str(md.resolve()))["paper_id"]
    chunks = [
        {"id": row["id"], "content": row["content"]}
        for row in conn.execute(
            "SELECT id, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
            (str(md.resolve()),),
        ).fetchall()
    ]
    assert len(chunks) >= 5, f"Need >= 5 chunks for ETA test, got {len(chunks)}"

    with (
        caplog.at_level(logging.INFO, logger="knowledge_base.extraction"),
        patch("knowledge_base.extraction._llm_call", _mock_llm_for_progress),
    ):
        _extract_map_reduce(conn, p, chunks)

    eta_logs = [m for m in caplog.messages if "revised ETA" in m]
    # ETA logged every 5 chunks + on the last chunk (if not already a multiple of 5)
    expected_eta_count = len(chunks) // 5
    if len(chunks) % 5 != 0:
        expected_eta_count += 1  # final chunk also logs ETA
    assert len(eta_logs) == expected_eta_count


@pytest.mark.usefixtures("stub_document_embedder")
def test_map_reduce_logs_failed_chunk(tmp_path, caplog):
    """Failed chunks log 'FAILED' instead of entity counts."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content " * 200)
    ingest_file(conn, md)
    p = register_paper(conn, "Test", source_uri=str(md.resolve()))["paper_id"]
    chunks = [
        {"id": row["id"], "content": row["content"]}
        for row in conn.execute(
            "SELECT id, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
            (str(md.resolve()),),
        ).fetchall()
    ]

    call_count = {"n": 0}

    def _mock_llm_fail_first(prompt, *, conn=None, cfg=None, client=None):
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise ValueError("simulated LLM failure")
        return _mock_llm_for_progress(prompt, conn=conn, cfg=cfg, client=client)

    with (
        caplog.at_level(logging.INFO, logger="knowledge_base.extraction"),
        patch("knowledge_base.extraction._llm_call", _mock_llm_fail_first),
    ):
        _extract_map_reduce(conn, p, chunks)

    chunk_logs = [m for m in caplog.messages if "Chunk" in m and "/" in m]
    assert "FAILED" in chunk_logs[0]
    # Subsequent chunks should have entity counts, not FAILED
    if len(chunk_logs) > 1:
        assert "methods=" in chunk_logs[1]


@pytest.mark.usefixtures("stub_document_embedder")
def test_map_reduce_logs_entity_resolution(tmp_path, caplog):
    """Map phase completion and entity resolution are logged."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content " * 200)
    ingest_file(conn, md)
    p = register_paper(conn, "Test", source_uri=str(md.resolve()))["paper_id"]
    chunks = [
        {"id": row["id"], "content": row["content"]}
        for row in conn.execute(
            "SELECT id, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
            (str(md.resolve()),),
        ).fetchall()
    ]

    with (
        caplog.at_level(logging.INFO, logger="knowledge_base.extraction"),
        patch("knowledge_base.extraction._llm_call", _mock_llm_for_progress),
    ):
        _extract_map_reduce(conn, p, chunks)

    assert any("Map phase complete" in m for m in caplog.messages)
    assert any("Starting entity resolution" in m for m in caplog.messages)
    assert any("Entity resolution complete" in m for m in caplog.messages)


@pytest.mark.usefixtures("stub_document_embedder")
def test_map_reduce_result_includes_timing(tmp_path):
    """Result dict includes extraction_seconds and resolution_seconds."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content " * 200)
    ingest_file(conn, md)
    p = register_paper(conn, "Test", source_uri=str(md.resolve()))["paper_id"]
    chunks = [
        {"id": row["id"], "content": row["content"]}
        for row in conn.execute(
            "SELECT id, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
            (str(md.resolve()),),
        ).fetchall()
    ]

    with patch("knowledge_base.extraction._llm_call", _mock_llm_for_progress):
        result = _extract_map_reduce(conn, p, chunks)

    assert "extraction_seconds" in result
    assert "resolution_seconds" in result
    assert isinstance(result["extraction_seconds"], float)
    assert isinstance(result["resolution_seconds"], float)
    assert result["extraction_seconds"] >= 0
    assert result["resolution_seconds"] >= 0


# --- Parallel map phase (issue #15) ---


@pytest.mark.usefixtures("stub_document_embedder")
def test_parallel_map_phase_produces_same_results(tmp_path):
    """Parallel extraction (max_workers>1) produces identical results to sequential."""
    conn = _setup(tmp_path)
    md = tmp_path / "long.md"
    md.write_text("\n".join(f"Section {i} on ResNet: " + f"content-{i} " * 100 for i in range(20)))
    ingest_file(conn, md)
    p = register_paper(conn, "Parallel Paper", source_uri=str(md.resolve()))["paper_id"]

    map_response = json.dumps(
        {
            "methods": [
                {
                    "name": "ResNet",
                    "description": "Deep residual",
                    "surface_forms": ["ResNet"],
                }
            ],
            "datasets": [],
            "metrics": [],
        }
    )
    resolve_response = json.dumps(
        {
            "groups": [{"canonical": "ResNet", "type": "method", "members": ["ResNet"]}],
        }
    )

    def _mock_llm(prompt, *, conn=None, cfg=None, client=None):
        if "Group mentions" in prompt or "canonical" in prompt.lower():
            return resolve_response
        return map_response

    # Run sequential
    with patch("knowledge_base.extraction._llm_call", _mock_llm):
        seq_result = extract_structure(conn, p, max_workers=1)

    # Clear and re-run parallel
    with patch("knowledge_base.extraction._llm_call", _mock_llm):
        par_result = extract_structure(conn, p, max_workers=4)

    assert seq_result["methods_added"] == par_result["methods_added"]
    assert seq_result["datasets_added"] == par_result["datasets_added"]
    assert seq_result["metrics_added"] == par_result["metrics_added"]


@pytest.mark.usefixtures("stub_document_embedder")
def test_parallel_map_handles_partial_failures(tmp_path):
    """Parallel map phase continues past per-chunk failures."""
    conn = _setup(tmp_path)
    md = tmp_path / "long.md"
    md.write_text("\n".join(f"Section {i}: " + f"content-{i} " * 100 for i in range(20)))
    ingest_file(conn, md)
    p = register_paper(conn, "Fail Paper", source_uri=str(md.resolve()))["paper_id"]

    call_count = {"n": 0}

    def _mock_llm(prompt, *, conn=None, cfg=None, client=None):
        if "Group mentions" in prompt or "canonical" in prompt.lower():
            return json.dumps({"groups": []})
        call_count["n"] += 1
        if call_count["n"] % 3 == 0:
            raise RuntimeError("Simulated LLM failure")
        return json.dumps({"methods": [], "datasets": [], "metrics": []})

    with patch("knowledge_base.extraction._llm_call", _mock_llm):
        result = extract_structure(conn, p, max_workers=4)

    assert result.get("chunks_failed", 0) > 0
    assert result.get("chunks_processed", 0) > 0
    assert "errors" in result


@pytest.mark.usefixtures("stub_document_embedder")
def test_parallel_map_calls_with_cfg_not_conn(tmp_path):
    """Parallel path passes pre-read cfg dict, not conn, to _map_extract."""
    conn = _setup(tmp_path)
    md = tmp_path / "long.md"
    md.write_text("\n".join(f"Section {i}: " + f"content-{i} " * 100 for i in range(20)))
    ingest_file(conn, md)
    p = register_paper(conn, "CFG Paper", source_uri=str(md.resolve()))["paper_id"]

    received_args = []

    def _spy_map_extract(chunk_id, chunk_text, chunk_index, total_chunks, cfg, *, client=None):
        received_args.append(("cfg", type(cfg).__name__, "client", type(client).__name__))
        return {"methods": [], "datasets": [], "metrics": [], "ungrounded": 0}

    resolve_response = json.dumps({"groups": []})

    def _mock_llm(prompt, *, conn=None, cfg=None, client=None):
        return resolve_response

    with (
        patch("knowledge_base.extraction._map_extract", _spy_map_extract),
        patch("knowledge_base.extraction._llm_call", _mock_llm),
    ):
        extract_structure(conn, p, max_workers=2)

    # All calls should receive a cfg dict and a shared httpx.Client
    assert all(t[1] == "dict" for t in received_args), f"Expected all cfg dicts, got: {received_args}"
    assert all(t[3] == "Client" for t in received_args), f"Expected shared httpx.Client, got: {received_args}"


@pytest.mark.usefixtures("stub_document_embedder")
def test_parallel_map_progress_callback(tmp_path):
    """Progress callback fires for each chunk in parallel mode."""
    conn = _setup(tmp_path)
    md = tmp_path / "long.md"
    md.write_text("\n".join(f"Section {i}: " + f"content-{i} " * 100 for i in range(20)))
    ingest_file(conn, md)
    p = register_paper(conn, "Progress Paper", source_uri=str(md.resolve()))["paper_id"]

    progress_calls = []

    def _mock_llm(prompt, *, conn=None, cfg=None, client=None):
        if "Group mentions" in prompt or "canonical" in prompt.lower():
            return json.dumps({"groups": []})
        return json.dumps({"methods": [], "datasets": [], "metrics": []})

    with patch("knowledge_base.extraction._llm_call", _mock_llm):
        chunks = _get_paper_chunks(conn, p)
        _extract_map_reduce(conn, p, chunks, on_progress=progress_calls.append, max_workers=2)

    # Should have at least one progress call per chunk + resolve + store
    assert len(progress_calls) >= len(chunks)


@pytest.mark.usefixtures("stub_document_embedder")
def test_max_workers_clamped_to_chunk_count(tmp_path):
    """max_workers is clamped to the number of chunks (no idle threads)."""
    conn = _setup(tmp_path)
    md = tmp_path / "long.md"
    md.write_text("\n".join(f"Section {i}: " + f"content-{i} " * 100 for i in range(20)))
    ingest_file(conn, md)
    p = register_paper(conn, "Clamp Paper", source_uri=str(md.resolve()))["paper_id"]

    def _mock_llm(prompt, *, conn=None, cfg=None, client=None):
        if "Group mentions" in prompt or "canonical" in prompt.lower():
            return json.dumps({"groups": []})
        return json.dumps({"methods": [], "datasets": [], "metrics": []})

    # max_workers=999 should be clamped silently; no error expected
    with patch("knowledge_base.extraction._llm_call", _mock_llm):
        result = extract_structure(conn, p, max_workers=999)

    assert "error" not in result


@pytest.mark.usefixtures("stub_document_embedder")
def test_max_workers_defaults_to_sequential(tmp_path):
    """Default max_workers=1 preserves sequential behavior."""
    conn = _setup(tmp_path)
    md = tmp_path / "long.md"
    md.write_text("\n".join(f"Section {i}: " + f"content-{i} " * 100 for i in range(20)))
    ingest_file(conn, md)
    p = register_paper(conn, "Seq Paper", source_uri=str(md.resolve()))["paper_id"]

    call_order = []

    def _mock_llm(prompt, *, conn=None, cfg=None, client=None):
        if "Group mentions" in prompt or "canonical" in prompt.lower():
            return json.dumps({"groups": []})
        # Extract chunk index from prompt to verify ordering
        m = re.search(r"\((\d+)/\d+\)", prompt)
        if m:
            call_order.append(int(m.group(1)))
        return json.dumps({"methods": [], "datasets": [], "metrics": []})

    with patch("knowledge_base.extraction._llm_call", _mock_llm):
        extract_structure(conn, p, max_workers=1)

    # Sequential: calls should be in order
    assert call_order == sorted(call_order)


# --- Schema validation (integration) + Output validation & sanitization ---


class TestValidateExtractionSchemaIntegration:
    """Integration tests: validation via _map_extract / _extract_single_pass."""

    def test_map_extract_rejects_non_dict(self, tmp_path):
        _setup(tmp_path)
        cfg = {"provider": "ollama", "model": "t", "base_url": "http://localhost:11434"}
        with (
            patch(
                "knowledge_base.extraction._llm_call",
                return_value=json.dumps([{"name": "X"}]),
            ),
            pytest.raises(ValueError, match="expected dict"),
        ):
            _map_extract(1, "text", 0, 1, cfg)

    def test_map_extract_rejects_methods_not_list(self, tmp_path):
        _setup(tmp_path)
        cfg = {"provider": "ollama", "model": "t", "base_url": "http://localhost:11434"}
        with (
            patch(
                "knowledge_base.extraction._llm_call",
                return_value=json.dumps({"methods": "BERT", "datasets": [], "metrics": []}),
            ),
            pytest.raises(ValueError, match="expected list"),
        ):
            _map_extract(1, "text", 0, 1, cfg)

    def test_map_extract_drops_non_dict_item(self, tmp_path):
        """Non-dict items in methods are silently dropped (permissive validation)."""
        _setup(tmp_path)
        cfg = {"provider": "ollama", "model": "t", "base_url": "http://localhost:11434"}
        with patch(
            "knowledge_base.extraction._llm_call",
            return_value=json.dumps({"methods": ["BERT", {"name": "ok"}], "datasets": [], "metrics": []}),
        ):
            result = _map_extract(1, "ok", 0, 1, cfg)
        assert len(result["methods"]) == 1
        assert result["methods"][0]["name"] == "ok"

    def test_map_extract_accepts_valid_response(self, tmp_path):
        _setup(tmp_path)
        cfg = {"provider": "ollama", "model": "t", "base_url": "http://localhost:11434"}
        valid = {
            "methods": [{"name": "BERT", "description": "encoder"}],
            "datasets": [],
            "metrics": [
                {
                    "metric": "acc",
                    "value": 0.9,
                    "unit": "%",
                    "method": "BERT",
                    "dataset": "",
                }
            ],
        }
        with patch("knowledge_base.extraction._llm_call", return_value=json.dumps(valid)):
            result = _map_extract(1, "BERT: 0.9", 0, 1, cfg)
        assert len(result["methods"]) == 1

    def test_map_extract_drops_non_string_name(self, tmp_path):
        """Items with non-string names are silently dropped."""
        _setup(tmp_path)
        cfg = {"provider": "ollama", "model": "t", "base_url": "http://localhost:11434"}
        with patch(
            "knowledge_base.extraction._llm_call",
            return_value=json.dumps({"methods": [{"name": 42}], "datasets": [], "metrics": []}),
        ):
            result = _map_extract(1, "text", 0, 1, cfg)
        assert len(result["methods"]) == 0

    def test_single_pass_rejects_non_dict(self, tmp_path):
        conn = _setup(tmp_path)
        p = register_paper(conn, "P")["paper_id"]
        chunks = [{"id": 1, "content": "short text"}]
        with (
            patch(
                "knowledge_base.extraction._llm_call",
                return_value=json.dumps("just a string"),
            ),
            pytest.raises(ExtractionError),
        ):
            _extract_single_pass(conn, p, chunks)


class TestValidateResolutionSchemaIntegration:
    """Integration tests: resolution validation via _resolve_entities."""

    def test_resolve_records_a_non_dict_answer_as_an_error(self, tmp_path):
        _setup(tmp_path)
        map_results = [{"methods": [{"name": "X", "surface_forms": ["X"]}], "datasets": []}]
        cfg = {"provider": "ollama", "model": "t", "base_url": "http://localhost:11434"}
        with patch("knowledge_base.extraction._llm_call", return_value=json.dumps([{"canonical": "X"}])):
            result = _resolve_entities(map_results, cfg)
        assert result["groups"] == []
        assert "expected dict" in result["errors"][0]["error"]

    def test_resolve_drops_non_dict_group(self, tmp_path):
        """Non-dict groups are silently dropped."""
        _setup(tmp_path)
        map_results = [{"methods": [{"name": "X", "surface_forms": ["X"]}], "datasets": []}]
        cfg = {"provider": "ollama", "model": "t", "base_url": "http://localhost:11434"}
        with patch(
            "knowledge_base.extraction._llm_call",
            return_value=json.dumps(
                {
                    "groups": [
                        "not a dict",
                        {"canonical": "X", "type": "method", "members": ["X"]},
                    ]
                }
            ),
        ):
            result = _resolve_entities(map_results, cfg)
        assert len(result["groups"]) == 1

    def test_resolve_accepts_valid(self, tmp_path):
        _setup(tmp_path)
        map_results = [{"methods": [{"name": "X", "surface_forms": ["X"]}], "datasets": []}]
        cfg = {"provider": "ollama", "model": "t", "base_url": "http://localhost:11434"}
        with patch(
            "knowledge_base.extraction._llm_call",
            return_value=json.dumps({"groups": [{"canonical": "X", "type": "method", "members": ["X"]}]}),
        ):
            result = _resolve_entities(map_results, cfg)
        assert len(result["groups"]) == 1


# --- Output validation & sanitization (unit tests) ---


class TestValidateExtraction:
    """Tests for _validate_extraction — LLM output schema guard."""

    def test_valid_extraction_passes(self):
        from knowledge_base.extraction import _validate_extraction

        data = {
            "methods": [{"name": "CNN", "description": "A model"}],
            "datasets": [{"name": "MNIST", "description": "Digits"}],
            "metrics": [
                {
                    "metric": "accuracy",
                    "value": 0.99,
                    "unit": "%",
                    "method": "CNN",
                    "dataset": "MNIST",
                }
            ],
        }
        result = _validate_extraction(data)
        assert result["methods"][0]["name"] == "CNN"

    def test_rejects_non_dict(self):
        from knowledge_base.extraction import _validate_extraction

        with pytest.raises(ValueError, match="expected dict"):
            _validate_extraction([1, 2, 3])

    def test_rejects_non_list_methods(self):
        from knowledge_base.extraction import _validate_extraction

        with pytest.raises(ValueError, match="expected list"):
            _validate_extraction({"methods": "not a list", "datasets": [], "metrics": []})

    def test_truncates_long_entity_name(self):
        from knowledge_base.extraction import _validate_extraction

        data = {
            "methods": [{"name": "x" * 500, "description": "ok"}],
            "datasets": [],
            "metrics": [],
        }
        result = _validate_extraction(data)
        assert len(result["methods"][0]["name"]) <= 200

    def test_truncates_long_description(self):
        from knowledge_base.extraction import _validate_extraction

        data = {
            "methods": [{"name": "ok", "description": "d" * 5000}],
            "datasets": [],
            "metrics": [],
        }
        result = _validate_extraction(data)
        assert len(result["methods"][0]["description"]) <= 2000

    def test_strips_control_characters(self):
        from knowledge_base.extraction import _validate_extraction

        data = {
            "methods": [{"name": "CN\x00N\x01", "description": "ok"}],
            "datasets": [],
            "metrics": [],
        }
        result = _validate_extraction(data)
        assert "\x00" not in result["methods"][0]["name"]
        assert result["methods"][0]["name"] == "CNN"

    def test_caps_entity_count(self):
        from knowledge_base.extraction import (
            _validate_extraction,
            MAX_ENTITIES_PER_EXTRACTION,
        )

        data = {
            "methods": [{"name": f"m{i}"} for i in range(200)],
            "datasets": [],
            "metrics": [],
        }
        result = _validate_extraction(data)
        assert len(result["methods"]) <= MAX_ENTITIES_PER_EXTRACTION

    def test_caps_metric_count(self):
        from knowledge_base.extraction import (
            _validate_extraction,
            MAX_METRICS_PER_EXTRACTION,
        )

        data = {
            "methods": [],
            "datasets": [],
            "metrics": [{"metric": f"m{i}", "value": i} for i in range(500)],
        }
        result = _validate_extraction(data)
        assert len(result["metrics"]) <= MAX_METRICS_PER_EXTRACTION

    def test_drops_entity_with_non_string_name(self):
        from knowledge_base.extraction import _validate_extraction

        data = {
            "methods": [{"name": 123}, {"name": "ok"}],
            "datasets": [],
            "metrics": [],
        }
        result = _validate_extraction(data)
        assert len(result["methods"]) == 1
        assert result["methods"][0]["name"] == "ok"

    def test_drops_metric_with_non_numeric_value(self):
        from knowledge_base.extraction import _validate_extraction

        data = {
            "methods": [],
            "datasets": [],
            "metrics": [
                {"metric": "acc", "value": "high"},
                {"metric": "f1", "value": 0.9},
            ],
        }
        result = _validate_extraction(data)
        assert len(result["metrics"]) == 1
        assert result["metrics"][0]["metric"] == "f1"

    @pytest.mark.parametrize("value", ["0.95", 95, 95.0], ids=["numeric-string", "int", "float"])
    def test_metric_value_coerced_to_float(self, value):
        from knowledge_base.extraction import _validate_extraction

        data = {
            "methods": [],
            "datasets": [],
            "metrics": [{"metric": "acc", "value": value}],
        }
        result = _validate_extraction(data)
        assert len(result["metrics"]) == 1
        assert isinstance(result["metrics"][0]["value"], float)

    def test_missing_keys_default_to_empty(self):
        from knowledge_base.extraction import _validate_extraction

        result = _validate_extraction({})
        assert result["methods"] == []
        assert result["datasets"] == []
        assert result["metrics"] == []

    def test_rejects_nan_metric_value(self):
        from knowledge_base.extraction import _validate_extraction

        data = {
            "methods": [],
            "datasets": [],
            "metrics": [{"metric": "acc", "value": float("nan")}],
        }
        result = _validate_extraction(data)
        assert len(result["metrics"]) == 0

    def test_rejects_inf_metric_value(self):
        from knowledge_base.extraction import _validate_extraction

        data = {
            "methods": [],
            "datasets": [],
            "metrics": [{"metric": "acc", "value": float("inf")}],
        }
        result = _validate_extraction(data)
        assert len(result["metrics"]) == 0

    def test_caps_surface_forms(self):
        from knowledge_base.extraction import _validate_extraction, MAX_SURFACE_FORMS

        data = {
            "methods": [{"name": "CNN", "surface_forms": [f"alias{i}" for i in range(100)]}],
            "datasets": [],
            "metrics": [],
        }
        result = _validate_extraction(data)
        assert len(result["methods"][0]["surface_forms"]) <= MAX_SURFACE_FORMS


class TestValidateResolution:
    """Tests for _validate_resolution — entity resolution output guard."""

    def test_valid_resolution_passes(self):
        from knowledge_base.extraction import _validate_resolution

        data = {"groups": [{"canonical": "CNN", "type": "method", "members": ["CNN", "ConvNet"]}]}
        result = _validate_resolution(data)
        assert len(result["groups"]) == 1

    def test_rejects_non_dict(self):
        from knowledge_base.extraction import _validate_resolution

        with pytest.raises(ValueError, match="expected dict"):
            _validate_resolution("not a dict")

    def test_drops_group_without_canonical(self):
        from knowledge_base.extraction import _validate_resolution

        data = {"groups": [{"members": ["a", "b"]}, {"canonical": "ok", "members": ["ok"]}]}
        result = _validate_resolution(data)
        assert len(result["groups"]) == 1
        assert result["groups"][0]["canonical"] == "ok"

    def test_missing_groups_defaults_empty(self):
        from knowledge_base.extraction import _validate_resolution

        result = _validate_resolution({})
        assert result["groups"] == []

    def test_caps_group_count(self):
        from knowledge_base.extraction import (
            MAX_RESOLUTION_GROUPS,
            _validate_resolution,
        )

        data = {"groups": [{"canonical": f"e{i}", "type": "method", "members": [f"e{i}"]} for i in range(200)]}
        result = _validate_resolution(data)
        assert len(result["groups"]) <= MAX_RESOLUTION_GROUPS

    def test_caps_members_per_group(self):
        from knowledge_base.extraction import (
            MAX_MEMBERS_PER_GROUP,
            _validate_resolution,
        )

        data = {
            "groups": [
                {
                    "canonical": "CNN",
                    "type": "method",
                    "members": [f"alias{i}" for i in range(200)],
                }
            ]
        }
        result = _validate_resolution(data)
        assert len(result["groups"][0]["members"]) <= MAX_MEMBERS_PER_GROUP

    def test_drops_invalid_entity_type(self):
        from knowledge_base.extraction import _validate_resolution

        data = {
            "groups": [
                {"canonical": "CNN", "type": "invalid_type", "members": ["CNN"]},
                {"canonical": "MNIST", "type": "dataset", "members": ["MNIST"]},
            ]
        }
        result = _validate_resolution(data)
        # First group should NOT have type (invalid was dropped)
        assert "type" not in result["groups"][0]
        assert result["groups"][1]["type"] == "dataset"


class TestProvenanceColumn:
    """Tests for source provenance tracking on extraction tables."""

    def test_record_method_default_source_is_user(self, tmp_path):
        conn = _setup(tmp_path)
        p = register_paper(conn, "Test")["paper_id"]
        record_method(conn, "Transformer", p)
        row = conn.execute("SELECT source FROM methods WHERE paper_id = ?", (p,)).fetchone()
        assert row["source"] == "user"

    def test_record_method_explicit_source(self, tmp_path):
        conn = _setup(tmp_path)
        p = register_paper(conn, "Test")["paper_id"]
        record_method(conn, "Transformer", p, source="llm_extraction")
        row = conn.execute("SELECT source FROM methods WHERE paper_id = ?", (p,)).fetchone()
        assert row["source"] == "llm_extraction"

    def test_record_dataset_default_source_is_user(self, tmp_path):
        conn = _setup(tmp_path)
        p = register_paper(conn, "Test")["paper_id"]
        record_dataset(conn, "MNIST", p)
        row = conn.execute("SELECT source FROM datasets WHERE paper_id = ?", (p,)).fetchone()
        assert row["source"] == "user"

    def test_record_metric_default_source_is_user(self, tmp_path):
        conn = _setup(tmp_path)
        p = register_paper(conn, "Test")["paper_id"]
        record_metric(conn, "accuracy", 0.95, p)
        row = conn.execute("SELECT source FROM metrics WHERE paper_id = ?", (p,)).fetchone()
        assert row["source"] == "user"

    def test_entities_table_has_source(self, tmp_path):
        conn = _setup(tmp_path)
        p = register_paper(conn, "Test")["paper_id"]
        conn.execute(
            "INSERT INTO entities (canonical_name, entity_type, paper_id, source) VALUES (?, ?, ?, ?)",
            ("CNN", "method", p, "llm_extraction"),
        )
        conn.commit()
        row = conn.execute("SELECT source FROM entities WHERE paper_id = ?", (p,)).fetchone()
        assert row["source"] == "llm_extraction"

    def test_extract_single_pass_sets_llm_source(self, tmp_path):
        """Single-pass extraction should mark all stored entities with source='llm_extraction'."""
        conn = _setup(tmp_path)
        p = register_paper(conn, "Test Paper")["paper_id"]
        # Create a chunk linked to the paper
        chunk_id = add_chunk(conn, "Some research text about Transformers.", source_uri="test.pdf", source_type="pdf")
        conn.execute("INSERT INTO paper_paths (paper_id, path) VALUES (?, ?)", (p, "test.pdf"))
        conn.commit()

        llm_response = json.dumps(
            {
                "methods": [{"name": "Transformer", "description": "Attention model"}],
                "datasets": [{"name": "WMT14", "description": "Translation"}],
                "metrics": [
                    {
                        "metric": "BLEU",
                        "value": 28.4,
                        "unit": "points",
                        "method": "Transformer",
                        "dataset": "WMT14",
                    }
                ],
            }
        )

        def _mock_llm(prompt, *, conn=None, cfg=None, client=None):
            return llm_response

        with (
            patch("knowledge_base.extraction._llm_call", _mock_llm),
            patch(
                "knowledge_base.extraction._get_paper_chunks",
                return_value=[{"id": chunk_id, "content": "Transformer, 28.4 BLEU on WMT14"}],
            ),
        ):
            _extract_single_pass(conn, p, [{"id": chunk_id, "content": "Transformer, 28.4 BLEU on WMT14"}])

        # All stored entities should have source='llm_extraction'
        for table in ("methods", "datasets", "metrics"):
            row = conn.execute(f"SELECT source FROM {table} WHERE paper_id = ?", (p,)).fetchone()  # noqa: S608  # trusted internal identifier, not user input
            assert row is not None, f"No {table} row found"
            assert row["source"] == "llm_extraction", f"{table} source should be llm_extraction"

        entity_row = conn.execute("SELECT source FROM entities WHERE paper_id = ?", (p,)).fetchone()
        assert entity_row["source"] == "llm_extraction"


def test_the_map_phase_client_is_floored(tmp_path, http_requests, fake_dns, public_net):
    """#572: the pooled map-phase client floors and pins a stored LLM URL like a single call does."""
    import httpx

    from knowledge_base.extraction import _extract_map_reduce

    conn = get_connection(tmp_path / "test.db")
    init_schema(conn)
    conn.executemany(
        "INSERT OR REPLACE INTO config (key, value) VALUES (?, ?)",
        [("llm_provider", "openai_compat"), ("llm_base_url", "https://llm.example.test"), ("llm_model", "m")],
    )
    conn.commit()
    fake_dns["llm.example.test"] = ["203.0.113.20"]
    http_requests.handlers["llm.example.test"] = lambda _r: httpx.Response(200)

    def _spy(_chunk_id, _content, _i, _n, cfg, *, client):
        client.get(f"{cfg['base_url']}/probe")
        return {"methods": [], "datasets": [], "metrics": [], "ungrounded": 0}

    with (
        patch("knowledge_base.extraction._map_extract", _spy),
        patch("knowledge_base.extraction._resolve_entities", return_value={"errors": []}),
        patch("knowledge_base.extraction._store_resolved", return_value={}),
    ):
        _extract_map_reduce(conn, 1, [{"id": 1, "content": "a" * 100}, {"id": 2, "content": "b" * 100}])

    assert http_requests.targets() == ["203.0.113.20", "203.0.113.20"]


# --- #662: a failed LLM call names no endpoint in its message, its chunks or the log ---

_EXTRACTION_LLM_URL = "http://llm.example.test:1234/v1/chat/completions"


def _llm_status_error() -> httpx.HTTPStatusError:
    request = httpx.Request("POST", _EXTRACTION_LLM_URL)
    response = httpx.Response(503, request=request)
    return httpx.HTTPStatusError(f"Server error '503' for url '{request.url}'", request=request, response=response)


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_failed_single_pass_call_names_no_endpoint(tmp_path):
    """The composed ExtractionError renders the httpx class and status, never its own text (#662)."""
    from knowledge_base.extraction import _extract_single_pass

    conn = _setup(tmp_path)
    md = tmp_path / "short.md"
    md.write_text("A short paper about morphological operators.\n")
    ingest_file(conn, md)
    p = register_paper(conn, "Short", source_uri=str(md.resolve()))["paper_id"]
    chunks = [{"id": 1, "content": "text"}]

    with (
        patch("knowledge_base.extraction._llm_call", side_effect=_llm_status_error()),
        pytest.raises(ExtractionError) as exc_info,
    ):
        _extract_single_pass(conn, p, chunks)

    assert "HTTPStatusError (HTTP 503)" in str(exc_info.value)
    assert "llm.example.test" not in str(exc_info.value)


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_failed_chunk_is_recorded_without_the_endpoint(tmp_path, caplog):
    """Each failed chunk's stored message renders the class and status, and the FAILED log carries no host (#662)."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content " * 200)
    ingest_file(conn, md)
    p = register_paper(conn, "Test", source_uri=str(md.resolve()))["paper_id"]
    chunks = [
        {"id": row["id"], "content": row["content"]}
        for row in conn.execute(
            "SELECT id, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
            (str(md.resolve()),),
        ).fetchall()
    ]

    with (
        caplog.at_level(logging.INFO, logger="knowledge_base.extraction"),
        patch("knowledge_base.extraction._llm_call", side_effect=_llm_status_error()),
        pytest.raises(ExtractionError) as exc_info,
    ):
        _extract_map_reduce(conn, p, chunks)

    assert exc_info.value.errors is not None
    rendered = json.dumps(exc_info.value.errors)
    assert exc_info.value.errors[0]["error"] == "HTTPStatusError (HTTP 503)"
    assert "llm.example.test" not in rendered
    assert "llm.example.test" not in caplog.text


@pytest.mark.usefixtures("stub_document_embedder")
def test_a_request_floor_failure_in_a_chunk_names_no_host(tmp_path, caplog, fake_dns):
    """Every chunk failing at the request floor reports the reason; the LLM hostname stays out (#662)."""
    conn = _setup(tmp_path)
    md = tmp_path / "paper.md"
    md.write_text("Content " * 200)
    ingest_file(conn, md)
    p = register_paper(conn, "Test", source_uri=str(md.resolve()))["paper_id"]
    conn.execute(
        "INSERT OR REPLACE INTO config (key, value) VALUES "
        "('llm_provider', 'openai_compat'), ('llm_base_url', 'https://llm.example.test'), ('llm_model', 'm')"
    )
    conn.commit()
    chunks = [
        {"id": row["id"], "content": row["content"]}
        for row in conn.execute(
            "SELECT id, content FROM passages WHERE source_uri = ? ORDER BY chunk_index",
            (str(md.resolve()),),
        ).fetchall()
    ]

    with (
        caplog.at_level(logging.INFO, logger="knowledge_base.extraction"),
        pytest.raises(ExtractionError) as exc_info,
    ):
        _extract_map_reduce(conn, p, chunks)

    assert exc_info.value.errors is not None
    rendered = json.dumps(exc_info.value.errors)
    assert "did not resolve" in rendered
    assert "llm.example.test" not in rendered
    assert "llm.example.test" not in caplog.text


# --- #695: what is stored comes from the paper, and a failure is reported as one ---

_CFG = {"provider": "ollama", "model": "t", "base_url": "http://localhost:11434"}
_FILLER = "The section compares the two implementations on the same machine and discusses why one of them is slower. "


def _map_with(response: dict, text: str) -> dict:
    with patch("knowledge_base.extraction._llm_call", return_value=json.dumps(response)):
        return _map_extract(7, text, 0, 1, _CFG)


def _paper_of(conn, texts: list[str]) -> tuple[int, list[dict]]:
    return register_paper(conn, "Paper")["paper_id"], [{"id": None, "content": text} for text in texts]


def test_a_finding_absent_from_its_chunk_is_dropped_and_counted():
    result = _map_with(
        {
            "methods": [
                {"name": "CNN-LSTM", "surface_forms": ["CNN-LSTM", "our method"]},
                {"name": "Boost.SIMD", "surface_forms": ["Boost.SIMD", "the library"]},
            ],
            "datasets": [{"name": "UCI Machine Learning Repository"}, {"name": "EPL"}],
            "metrics": [
                {"metric": "accuracy", "value": 0.95, "method": "CNN-LSTM"},
                {"metric": "speedup", "value": 4.7, "method": "Boost.SIMD"},
            ],
        },
        "Boost.SIMD replaces the hand-written loop and reaches a speedup of 4.70.",
    )
    assert [(m["name"], m["surface_forms"]) for m in result["methods"]] == [("Boost.SIMD", ["Boost.SIMD"])]
    assert result["datasets"] == []  # "replaces" holds the letters of EPL, not the name
    assert [(m["metric"], m["value"]) for m in result["metrics"]] == [("speedup", 4.7)]
    assert result["ungrounded"] == 4


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("Sigma-Delta", "the SigmaDelta algorithm"),
        ("Mem0g", "We call it `Mem0` _[g]_ in the tables"),
        ("autovectorizer", "Autovectorizers fail on this loop"),
        ("efficient fold", "an e\ufb03cient fold"),
        ("expression templates", "expression tem-\nplates avoid temporaries"),
        ("C++", "a C++11 library"),
    ],
)
def test_a_name_the_chunk_writes_another_way_is_kept(name, text):
    assert [m["name"] for m in _map_with({"methods": [{"name": name}]}, text)["methods"]] == [name]


@pytest.mark.parametrize("name", ["C++", "A*", "ET"])
def test_a_short_name_must_be_a_whole_word(name):
    assert _map_with({"methods": [{"name": name}]}, "We compare algorithms, etc.")["methods"] == []


def test_a_paraphrased_name_becomes_the_form_the_chunk_uses():
    result = _map_with(
        {
            "methods": [{"name": "expression template technique", "surface_forms": ["ET", "expression templates"]}],
            "metrics": [{"metric": "speed", "value": 2, "method": "expression template technique"}],
        },
        "With expression templates the speed is 2 times higher.",
    )
    assert result["methods"][0]["name"] == "expression templates"
    assert result["metrics"][0]["method"] == "expression templates"


@pytest.mark.parametrize(
    ("value", "text"),
    [
        (88.5, "reaches 88.5% on it"),
        (0.95, "95-99.5% of the speed of C"),
        (26000, "roughly 26k tokens"),
        (1.5e9, "a model of 1.5B parameters"),
        (15300, "15,300 operations"),
        (-22.7, "an overhead of -22.7%"),
        (0.05, "significant at p < .05"),
        (3e-4, "a learning rate of 3e-4"),
    ],
)
def test_a_metric_value_the_chunk_reports_is_kept(value, text):
    assert len(_map_with({"metrics": [{"metric": "anything", "value": value}]}, text)["metrics"]) == 1


def test_a_fraction_is_no_percentage_where_the_text_has_none():
    response = {"metrics": [{"metric": "accuracy", "value": 0.5}]}
    assert _map_with(response, "We trained for 50 epochs on 3 GPUs.")["metrics"] == []


def test_a_metric_that_cites_a_surface_form_is_linked_to_its_method():
    result = _map_with(
        {
            "methods": [{"name": "Convolutional Network", "surface_forms": ["CNN"]}, {"name": "LSTM"}],
            "metrics": [{"metric": "accuracy", "value": 90, "method": m} for m in ("CNN", "LSTM")],
        },
        "A Convolutional Network (CNN) and an LSTM both reach an accuracy of 90.",
    )
    assert [m["method"] for m in result["metrics"]] == ["Convolutional Network", "LSTM"]


def test_a_metric_named_after_the_prompt_is_dropped():
    result = _map_with({"metrics": [{"metric": "metric name", "value": 4}]}, "It takes 4 passes.")
    assert result["metrics"] == []


def test_single_pass_drops_a_finding_absent_from_the_paper(tmp_path):
    conn = _setup(tmp_path)
    p, chunks = _paper_of(conn, [_FILLER + "We train BERT."])
    response = {"methods": [{"name": "BERT"}, {"name": "CNN-LSTM"}], "metrics": [{"metric": "accuracy", "value": 0.95}]}
    with patch("knowledge_base.extraction._llm_call", return_value=json.dumps(response)):
        result = _extract_single_pass(conn, p, chunks)
    assert [m["name"] for m in get_methods(conn, p)] == ["BERT"]
    assert get_metrics(conn, p) == []
    assert result["ungrounded_dropped"] == 2


def test_a_chunk_too_short_for_a_finding_is_not_sent_and_is_counted(tmp_path):
    conn = _setup(tmp_path)
    image = "![](store/data/figures/a_very_long_folder_name/extracted/a_very_long_file_name.pdf-0007-01.png)"
    p, chunks = _paper_of(conn, ["## **Appendix**", f"## Figure\n\n{image}\n\n{image}", _FILLER])
    sent = []

    def _mock_llm(prompt, *, conn=None, cfg=None, client=None):
        sent.append(prompt)
        return json.dumps({"methods": []})

    with patch("knowledge_base.extraction._llm_call", _mock_llm):
        result = _extract_map_reduce(conn, p, chunks, max_workers=4)
    assert len(sent) == 1
    assert _FILLER in sent[0]
    assert (result["chunks_processed"], result["chunks_skipped"], result["chunks_failed"]) == (1, 2, 0)


def test_a_paper_of_headings_makes_no_call_and_is_no_failure(tmp_path):
    conn = _setup(tmp_path)
    p, chunks = _paper_of(conn, ["## **Appendix**", "## References"])
    with patch("knowledge_base.extraction._llm_call", side_effect=AssertionError("sent")):
        result = _extract_map_reduce(conn, p, chunks)
    assert (result["methods_added"], result["chunks_skipped"]) == (0, 2)


def _many_methods(n: int) -> list[dict]:
    return [
        {"methods": [{"name": name, "description": "d" * 80, "surface_forms": [name], "chunk_id": i}]}
        for i, name in enumerate(f"method{i:04d}" for i in range(n))
    ]


def _merge_all(prompt, *, conn=None, cfg=None, client=None):
    names = re.findall(r"method\d{4}", prompt)
    return json.dumps({"groups": [{"canonical": names[0], "type": "method", "members": sorted(set(names))}]})


def test_resolution_splits_a_large_paper_into_bounded_calls():
    with patch("knowledge_base.extraction._llm_call", side_effect=_merge_all) as call:
        resolution = _resolve_entities(_many_methods(200), _CFG)
    prompts = [c.args[0] for c in call.call_args_list]
    assert len(prompts) > 1
    assert max(map(len, prompts)) < 10_000
    assert {m for g in resolution["groups"] for m in g["members"]} == {f"method{i:04d}" for i in range(200)}
    assert resolution["errors"] == []


def test_one_much_discussed_method_keeps_its_resolution_call_bounded():
    extractions = [{"methods": [{"name": "Mem0", "surface_forms": [f"{i:04d}" * 50]}]} for i in range(100)]
    with patch("knowledge_base.extraction._llm_call", return_value='{"groups": []}') as call:
        _resolve_entities(extractions, _CFG)
    assert len(call.call_args.args[0]) < 10_000


def test_a_resolution_call_cannot_rename_a_name_of_another_call():
    """A mention's surface forms often hold another mention's name; only the call that has that name groups it."""
    extractions = _many_methods(200)
    extractions[-1]["methods"][0]["surface_forms"].append("method0000")

    with patch("knowledge_base.extraction._llm_call", side_effect=_merge_all) as call:
        resolution = _resolve_entities(extractions, _CFG)
    assert call.call_count > 1
    owners = [g for g in resolution["groups"] if "method0000" in g["members"]]
    assert owners == [resolution["groups"][0]]


def test_one_failed_resolution_call_keeps_the_merges_of_the_others():
    failures = iter([httpx.ReadTimeout("slow")])

    def _first_fails(prompt, **kwargs):
        for exc in failures:
            raise exc
        return _merge_all(prompt, **kwargs)

    with patch("knowledge_base.extraction._llm_call", side_effect=_first_fails) as call:
        resolution = _resolve_entities(_many_methods(200), _CFG)
    assert len(resolution["errors"]) == 1
    assert len(resolution["groups"]) == call.call_count - 1 > 0


def test_a_canonical_name_the_paper_never_uses_is_not_taken():
    mentions = [{"methods": [{"name": "B.SIMD", "surface_forms": ["B.SIMD"]}, {"name": "Boost.SIMD"}]}]
    groups = [
        {"canonical": "best name for this entity", "type": "method", "members": ["B.SIMD", "Boost.SIMD"]},
        {"canonical": "name1", "type": "method", "members": ["alias1"]},
    ]
    with patch("knowledge_base.extraction._llm_call", return_value=json.dumps({"groups": groups})):
        resolution = _resolve_entities(mentions, _CFG)
    assert [g["canonical"] for g in resolution["groups"]] == ["B.SIMD"]
