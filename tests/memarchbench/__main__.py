"""The golden set's commands (#250): ``python -m tests.memarchbench embed``, ``pool IDS``, ``carry`` or ``record``.

``embed`` is the one command that needs the embedder: run it under the production ``KNOWLEDGE_BASE_EMBED_*``
declaration, with the corpus snapshot in place (``fixtures/README.md``). ``pool`` prints, for each question, the
passages to grade: paper text, so its output stays out of the repository. ``record`` replays the committed set and
rewrites the recorded run and the block of ``docs/reference/retrieval-baseline.md`` that shows it. ``carry`` brings the
judgments to another snapshot after a re-ingest (#784): ``embed``, ``carry`` and ``record`` take ``--snapshot``.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

import tempfile

from knowledge_base.db import require_active_space, space_query_instruction
from knowledge_base.settings import IDENTITY_FIELDS

from . import carry as carrying
from . import golden, replay, scores

PAGE = Path(__file__).parents[2] / "docs" / "reference" / "retrieval-baseline.md"
BEGIN, END = "<!-- golden:begin -->\n", "<!-- golden:end -->\n"


#: Where the readers' batches and the wording of two-part questions live: paper text, outside the repository.
GOLDEN = Path.home() / ".local" / "share" / "knowledge-base" / "golden"


def _snapshot(named: str | None = None) -> tuple[str, sqlite3.Connection]:
    """The sha256 of the snapshot *named*, the recorded one by default, and an in-memory copy of it."""
    sha256: str = named or json.loads(replay.BASELINE.read_text())["snapshot_sha256"]
    path = replay.snapshot_path(sha256)
    if not path.exists():
        raise SystemExit(replay.NO_SNAPSHOT)
    return sha256, replay.open_snapshot(path, sha256)


def embed(args: argparse.Namespace) -> None:
    questions = golden.load_questions()
    embedded = golden.embed_missing(_snapshot(args.snapshot)[1], questions)
    print(
        f"{embedded} embedded, {len(questions)} questions; each new vector searches as the live query in vec and hybrid"
    )


def pool(args: argparse.Namespace) -> None:
    conn, vectors = _snapshot()[1], golden.load_vectors()
    questions = {question.id: question for question in golden.load_questions()}
    for name in args.ids:
        print(f"# {name}: {questions[name].query}\n")
        for content_hash, text in replay.pool(conn, questions[name], vectors):
            print(f"## passage {content_hash}\n\n{text}\n")


def dump(baseline: dict) -> str:
    """The recorded run as JSON with sorted keys and one line per question, so that a diff names what moved."""
    runs = []
    for name, per_question in sorted(baseline["runs"].items()):
        rows = [
            f"   {json.dumps(key)}: {json.dumps(value, sort_keys=True)}" for key, value in sorted(per_question.items())
        ]
        runs.append(f"  {json.dumps(name)}: {{\n" + ",\n".join(rows) + "\n  }")
    return (
        "{\n"
        f' "recorded_on": {json.dumps(baseline["recorded_on"], sort_keys=True)},\n'
        ' "runs": {\n' + ",\n".join(runs) + "\n },\n"
        f' "snapshot_sha256": {json.dumps(baseline["snapshot_sha256"])}\n'
        "}\n"
    )


def block(page: str) -> str:
    """The generated block of the baseline page, between its two markers."""
    return page[page.index(BEGIN) + len(BEGIN) : page.index(END)]


def record(args: argparse.Namespace) -> None:
    sha256, conn = _snapshot(args.snapshot)  # --snapshot adopts another one: its name is written with its run
    questions = golden.load_questions()
    baseline = {
        "snapshot_sha256": sha256,
        "recorded_on": replay.recorded_on(conn),
        "runs": replay.run(conn, questions, golden.load_vectors()),
    }
    replay.BASELINE.write_text(dump(baseline))
    page = PAGE.read_text()
    PAGE.write_text(page.replace(BEGIN + block(page), BEGIN + scores.render(questions, baseline), 1))
    print(f"recorded {len(questions)} questions on {sha256[:12]}")


def carry(args: argparse.Namespace) -> None:
    (_recorded, old), (sha256, new) = _snapshot(), _snapshot(args.snapshot)
    questions, vectors = golden.load_questions(), golden.load_vectors()
    for conn in (old, new):  # one set of query vectors searches both: a change of embedder is not carried yet
        space = require_active_space(conn)
        if {field: space[field] for field in IDENTITY_FIELDS} != vectors[0]:
            raise SystemExit("carry needs both snapshots to hold the embedder the query vectors were made with")
    if space_query_instruction(require_active_space(old)) != space_query_instruction(require_active_space(new)):
        raise SystemExit("carry needs both snapshots to ask their queries with the same instruction")
    recorded = {question.id: question for question in questions}
    pools = (lambda q: replay.pool(new, q, vectors), lambda q: replay.pool(old, recorded[q.id], vectors))
    parts = GOLDEN / "parts.json"
    text, said = carrying.run(
        old,
        new,
        questions,
        pools,
        GOLDEN / sha256,
        renamed=dict(pair.split("=", 1) for pair in args.renamed),
        answers=[[Path(path) for path in files] for files in args.grades],
        parts=json.loads(parts.read_text()) if parts.exists() else {},
    )
    print("\n".join(said))
    if text is None:
        raise SystemExit(1)
    with tempfile.TemporaryDirectory() as checked:  # the loader's rules, before the committed file changes
        (Path(checked) / "set.jsonl").write_text(text)
        golden.load_questions(Path(checked) / "set.jsonl")
    golden.GOLDEN_SET.write_text(text)
    print(f"the set is written for {sha256[:12]}: run `record --snapshot {sha256}` next")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m tests.memarchbench")
    commands = parser.add_subparsers(dest="command", required=True)
    named = argparse.ArgumentParser(add_help=False)
    named.add_argument("--snapshot", metavar="SHA256", help="the snapshot to open; the recorded one by default")
    commands.add_parser("embed", parents=[named], help="embed the questions that have no vector").set_defaults(
        run=embed
    )
    carried = commands.add_parser("carry", help="carry the judgments to another snapshot")
    carried.add_argument("--snapshot", metavar="SHA256", required=True, help="the new snapshot")
    carried.add_argument("--renamed", metavar="OLD=NEW", action="append", default=[], help="a renamed document's keys")
    carried.add_argument(
        "--grades", metavar="FILE", nargs="+", action="append", default=[], help="one reader's answers, a file a batch"
    )
    carried.set_defaults(run=carry)
    pooled = commands.add_parser("pool", help="print the passages to grade for each question")
    pooled.add_argument("ids", nargs="+", metavar="ID")
    pooled.set_defaults(run=pool)
    commands.add_parser(
        "record", parents=[named], help="replay the set and rewrite the recorded run and its page"
    ).set_defaults(run=record)
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
