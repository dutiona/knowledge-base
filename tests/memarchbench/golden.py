"""The golden set's data (#250): format v2 with its rules, and the query vectors with their embedder's identity.

Nothing here opens the snapshot's text or computes a rank: ``replay.py`` does. The format, the writing procedure and
how the vectors are made are described in ``fixtures/README.md``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path


FIXTURES = Path(__file__).parent / "fixtures"
GOLDEN_SET = FIXTURES / "golden_queries.jsonl"
VECTORS = FIXTURES / "golden_vectors.jsonl"

#: The folders of published papers: the only documents a committed line may cite. Any other folder is refused
#: until someone adds it here.
PUBLIC_FOLDERS = frozenset(
    {
        "agent-memory",
        "geometric-associative-memory",
        "generic-programming-image-processing",
        "static-dynamic-bridge",
        "own-publications",
    }
)
TYPES = ("single_hop", "multi_hop", "comparison", "temporal")
CATEGORIES = ("named_terms", "paraphrase", "same_subject", "table_or_footnote", "unanswerable")
_FIELDS = {"schema", "id", "query", "source", "type", "category", "judged_by", "answer_note", "judgments"}
_HASH = re.compile(r"[0-9a-f]{16}")
#: How close the embedder must come to a vector the store holds before its query vectors are trusted.
_SAME_EMBEDDER = 0.999


@dataclass(frozen=True)
class Judgment:
    doc: str
    content_hash: str
    relevance: int
    part: int = 1


@dataclass(frozen=True)
class Question:
    id: str
    query: str
    type: str
    category: str
    judged_by: str
    judgments: tuple[Judgment, ...]
    answer_note: str = ""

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
    }:
        return ["a judgment takes doc, content_hash, relevance and part"]
    faults = []
    if not _is_public(raw["doc"]):
        faults.append("a judgment's doc is not <public folder>/<file>")  # the refused document is never printed
    if not (isinstance(raw["content_hash"], str) and _HASH.fullmatch(raw["content_hash"])):
        faults.append("a content_hash is not 16 hex characters")
    if raw["relevance"] not in (0, 1, 2):
        faults.append("relevance is 0, 1 or 2")
    if not (isinstance(raw.get("part", 1), int) and raw.get("part", 1) >= 1):
        faults.append("part is a positive integer")
    return faults


def _faults(raw: dict) -> list[str]:
    faults = []
    if unknown := sorted(set(raw) - _FIELDS):
        faults.append(f"unknown field {', '.join(unknown)}")
    if missing := sorted(_FIELDS - {"answer_note"} - set(raw)):
        return [*faults, f"missing {', '.join(missing)}"]
    if raw["schema"] != 2:
        faults.append("schema must be 2")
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
    hashes = [judgment["content_hash"] for judgment in judgments]
    if len(set(hashes)) != len(hashes):
        faults.append("a passage is judged twice")
    if raw["category"] == "unanswerable" and judgments:
        faults.append("an unanswerable question takes no judgment")
    if raw["category"] == "same_subject":
        full = {judgment.get("part", 1): judgment["doc"] for judgment in judgments if judgment["relevance"] == 2}
        if len(full) < 2 or len(set(full.values())) < 2:
            faults.append("same_subject needs two parts answered by two documents")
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
            judgments = tuple(
                Judgment(j["doc"], j["content_hash"], j["relevance"], j.get("part", 1)) for j in raw["judgments"]
            )
            questions.append(
                Question(
                    raw["id"],
                    raw["query"],
                    raw["type"],
                    raw["category"],
                    raw["judged_by"],
                    judgments,
                    raw.get("answer_note", ""),
                )
            )
    if faults:
        raise ValueError("\n".join(faults))
    return questions
