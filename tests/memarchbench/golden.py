"""The golden set's data (#250): format v3 with its rules, and the query vectors with their embedder's identity.

Nothing here opens the snapshot's text or computes a rank: ``replay.py`` does. The format, the writing procedure and
how the vectors are made are described in ``fixtures/README.md``.
"""

from __future__ import annotations

import base64
import json
import math
import re
import sqlite3
import struct
from dataclasses import dataclass
from pathlib import Path

from knowledge_base import settings
from knowledge_base.db import require_active_space, space_query_instruction
from knowledge_base.embed_swap import declared_provider_config, space_embedder
from knowledge_base.embeddings import embed_query
from knowledge_base.search import search
from knowledge_base.utils import content_hash, serialize_f32

FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_SET = FIXTURES / "golden_queries.jsonl"
VECTORS = FIXTURES / "golden_vectors.jsonl"

#: The folders of published papers: the only documents a committed line may cite. Any other folder is refused
#: until someone adds it here.
PUBLIC_FOLDERS = frozenset(
    {
        "agent-memory",
        "geometric-associative-memory",
        "memory-management",
        "distributed-systems",
        "generic-programming-image-processing",
        "static-dynamic-bridge",
        "own-publications",
    }
)
TYPES = ("single_hop", "multi_hop", "comparison", "temporal")
CATEGORIES = (
    "named_terms",
    "paraphrase",
    "same_subject",
    "two_part",
    "table_or_footnote",
    "section_words",
    "unanswerable",
)
_FIELDS = {"schema", "id", "query", "source", "type", "category", "judged_by", "parts", "judgments"}
#: The sets a line may name (#811). A line that names none belongs to the first sets, whose records must stay
#: comparable: a named set is reported under a heading of its own. The field is optional, so the first sets' lines
#: do not change.
SETS = ("tables", "french-theses")
#: A longer span is the whole passage under another name.
SPAN_LIMIT = 600
_HASH = re.compile(r"[0-9a-f]{16}")
#: How close the embedder must come to a vector the store holds before its query vectors are trusted.
_SAME_EMBEDDER = 0.999


@dataclass(frozen=True)
class Judgment:
    doc: str
    content_hash: str
    relevance: int
    part: int = 1
    #: Where a full answer lies in the passage's stored text, as two offsets; None when it was given for the whole.
    span: tuple[int, int] | None = None


@dataclass(frozen=True)
class Question:
    id: str
    query: str
    type: str
    category: str
    judged_by: str
    judgments: tuple[Judgment, ...]
    #: How many facts the answer needs. Recorded, so a part whose judgments are all lost does not vanish.
    parts: int = 1
    #: The named set the question belongs to, one of ``SETS``; empty for the first sets.
    set: str = ""

    @property
    def scored(self) -> bool:
        """Every question but one the corpus cannot answer."""
        return self.category != "unanswerable"


def doc_key(uri: str) -> str:
    """A document's key: the last two components of its source URI, which survive a move of the corpus."""
    return "/".join(uri.rstrip("/").split("/")[-2:])


def _is_public(doc: object) -> bool:
    return isinstance(doc, str) and doc.count("/") == 1 and doc.split("/")[0] in PUBLIC_FOLDERS


def _judgment_faults(raw: object) -> list[str]:
    if not isinstance(raw, dict) or not {"doc", "content_hash", "relevance"} <= set(raw) <= {
        "doc",
        "content_hash",
        "relevance",
        "part",
        "span",
    }:
        return ["a judgment takes doc, content_hash, relevance, part and span"]
    faults = []
    if not _is_public(raw["doc"]):
        faults.append("a judgment's doc is not <public folder>/<file>")  # the refused document is never printed
    if not (isinstance(raw["content_hash"], str) and _HASH.fullmatch(raw["content_hash"])):
        faults.append("a content_hash is not 16 hex characters")
    if not (_is_whole(raw["relevance"]) and raw["relevance"] in (0, 1, 2)):
        faults.append("relevance is 0, 1 or 2")
    if not (_is_whole(raw.get("part", 1)) and raw.get("part", 1) >= 1):
        faults.append("part is a positive integer")
    if "span" in raw and not (raw["relevance"] == 2 and _is_span(raw["span"])):
        faults.append(
            f"a span is [start, end] on a judgment of relevance 2, 0 <= start < end, at most {SPAN_LIMIT} apart"
        )
    return faults


def _is_whole(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_span(value: object) -> bool:
    if not (isinstance(value, list) and len(value) == 2 and all(map(_is_whole, value))):
        return False
    start, end = value
    return 0 <= start < end <= start + SPAN_LIMIT


def _faults(raw: dict) -> list[str]:
    faults = []
    if unknown := sorted(set(raw) - _FIELDS - {"set"}):
        faults.append(f"unknown field {', '.join(unknown)}")
    if missing := sorted(_FIELDS - set(raw)):
        return [*faults, f"missing {', '.join(missing)}"]
    if raw["schema"] != 3:
        faults.append("schema must be 3")
    if not (_is_whole(raw["parts"]) and raw["parts"] >= 1):
        return [*faults, "parts is a positive integer"]
    if raw["source"] != "seeded":
        faults.append("source must be seeded: a real query joins once its release rule exists")
    if raw["type"] not in TYPES:
        faults.append(f"type must be one of {', '.join(TYPES)}")
    if raw["category"] not in CATEGORIES:
        faults.append(f"category must be one of {', '.join(CATEGORIES)}")
    if raw["judged_by"] not in ("model", "owner"):
        faults.append("judged_by must be model or owner")
    if not (isinstance(raw["query"], str) and raw["query"].strip()):
        faults.append("query is empty")
    judgments = raw["judgments"] if isinstance(raw["judgments"], list) else None
    if judgments is None:
        return [*faults, "judgments must be a list"]
    for judgment in judgments:
        faults.extend(fault for fault in _judgment_faults(judgment) if fault not in faults)
    if faults:
        return faults
    judged = [(judgment["content_hash"], judgment.get("part", 1)) for judgment in judgments]
    if len(set(judged)) != len(judged):
        faults.append("a passage is judged twice for one part")
    if any(part > raw["parts"] for _hash, part in judged):
        faults.append("a judgment's part is beyond the question's parts")
    if "set" in raw and raw["set"] not in SETS:
        faults.append(f"set must be one of {', '.join(SETS)}")
    if "set" in raw and raw["category"] == "unanswerable":
        faults.append("a question of a named set is a scored one")
    if raw["category"] == "unanswerable" and judgments:
        faults.append("an unanswerable question takes no judgment")
    # Not "a full answer in each": after a re-ingest a part may have lost its own, and a missed question is kept.
    two = raw["parts"] > 1 and len({judgment["doc"] for judgment in judgments}) > 1
    if raw["category"] == "same_subject" and not two:
        faults.append("same_subject needs two parts and judged passages of two documents")
    return faults


def load_questions(path: Path = GOLDEN_SET) -> list[Question]:
    """The questions of *path*, one JSON object per line; a ``ValueError`` lists every broken rule by question id."""
    questions, faults, seen = [], [], set()
    for number, line in enumerate(path.read_text().splitlines(), 1):
        if not line.strip():
            continue
        raw = json.loads(line)
        name = raw.get("id") if isinstance(raw, dict) and isinstance(raw.get("id"), str) else f"line {number}"
        found = _faults(raw) if isinstance(raw, dict) else ["not an object"]
        if name in seen:
            found.append("duplicate id")
        seen.add(name)
        faults.extend(f"{name}: {fault}" for fault in found)
        if not found:
            kept = {key: raw[key] for key in ("id", "query", "type", "category", "judged_by", "parts")}
            judgments = (Judgment(**{**j, "span": tuple(j["span"]) if "span" in j else None}) for j in raw["judgments"])
            questions.append(Question(**kept, judgments=tuple(judgments), set=raw.get("set", "")))
    if faults:
        raise ValueError("\n".join(faults))
    return questions


def vector_key(instruction: str, query: str) -> str:
    """The key of a query's vector: the hash of the embedder's exact input, so an edited question or a changed
    instruction finds no vector."""
    return content_hash(instruction + query)


def load_vectors(path: Path = VECTORS) -> tuple[dict, dict[str, list[float]]]:
    """The identity the vectors were made under, and each vector by its key."""
    header, *lines = path.read_text().splitlines()
    vectors = {}
    for line in lines:
        row = json.loads(line)
        vectors[row["key"]] = _floats(base64.b64decode(row["f32"]))
    return json.loads(header)["identity"], vectors


def _floats(raw: bytes) -> list[float]:
    return list(struct.unpack(f"{len(raw) // 4}f", raw))


def _cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True)) / (math.hypot(*a) * math.hypot(*b))


def _prove_the_embedder(conn: sqlite3.Connection, space) -> None:
    """Refuse an embedder that does not reproduce what the store holds: a declared identity is only a claim.

    Three passages of public documents are embedded again and compared with their stored vectors.
    """
    held = (
        "SELECT c.id, c.content, o.source_uri FROM chunks c JOIN chunk_occurrences o ON o.chunk_id = c.id ORDER BY c.id"
    )
    stored_vector = f"SELECT embedding FROM [{space['table_name']}] WHERE rowid = ?"  # noqa: S608  # the store's own table
    passages: list[tuple[sqlite3.Row, list[float]]] = []
    for row in conn.execute(held):
        if not _is_public(doc_key(row["source_uri"])) or row["id"] in [passage["id"] for passage, _ in passages]:
            continue
        if blob := conn.execute(stored_vector, (row["id"],)).fetchone():
            passages.append((row, _floats(blob[0])))
        if len(passages) == 3:
            break
    if len(passages) < 3:
        raise ValueError("the store holds fewer than three public passages with a vector: no embedder can be proven")
    vectors, _cuts = space_embedder(conn, space)([row["content"] for row, _ in passages])
    for (row, stored), vector in zip(passages, vectors, strict=True):
        if vector is None or _cosine(vector, stored) < _SAME_EMBEDDER:
            raise ValueError(
                f"the embedder does not reproduce the store's vector of passage {content_hash(row['content'])}:"
                " it is not the one the snapshot was built with"
            )


def embed_missing(conn: sqlite3.Connection, questions: list[Question], path: Path = VECTORS) -> int:
    """Embed the questions of *questions* that have no vector in *path*, and drop the vectors no question has.

    The one function that needs the embedder. The identity it records is the run's own declaration, never the store's
    row. Before it writes, the embedder must reproduce three stored passages, and each new vector must search as the
    live query does in ``vec`` and ``hybrid``: a wrong query input would otherwise be recorded as the baseline.
    Returns how many questions it embedded.
    """
    space = require_active_space(conn)
    instruction = space_query_instruction(space)
    identity = settings.declared_identity(settings.load_embed_settings())
    kept: dict[str, list[float]] = {}
    if path.exists():
        recorded, stored = load_vectors(path)
        if recorded == identity:
            kept = stored
    keys = {question.id: vector_key(instruction, question.query) for question in questions}
    missing = [question for question in questions if keys[question.id] not in kept]
    if missing:
        _prove_the_embedder(conn, space)
        config = declared_provider_config(conn, space)
        for question in missing:
            vector = embed_query(
                question.query,
                instruction=instruction,
                model=space["model"],
                expected_dim=space["matryoshka_base_dim"] or space["dim"],
                _provider_cfg=config,
            )
            if vector is None:
                raise ValueError(f"{question.id}: the embedder returned no usable vector")
            vector = _floats(serialize_f32(vector))
            for mode in ("vec", "hybrid"):
                live = [hit.chunk_id for hit in search(conn, question.query, mode=mode, top_k=20)]
                replayed = search(
                    conn, question.query, mode=mode, top_k=20, query_embedding=vector, query_embedding_identity=identity
                )
                if [hit.chunk_id for hit in replayed] != live:
                    raise ValueError(f"{question.id}: its vector does not search as the live query does in {mode}")
            kept[keys[question.id]] = vector
    if missing or set(kept) != set(keys.values()):
        lines = [json.dumps({"identity": identity}, sort_keys=True)]
        for key in dict.fromkeys(keys.values()):
            lines.append(json.dumps({"key": key, "f32": base64.b64encode(serialize_f32(kept[key])).decode()}))
        path.write_text("\n".join(lines) + "\n")
    return len(missing)
