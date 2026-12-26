"""The golden set's commands (#250): ``python -m tests.memarchbench embed``, ``pool IDS`` or ``record``.

``embed`` is the one command that needs the embedder: run it under the production ``KNOWLEDGE_BASE_EMBED_*``
declaration, with the corpus snapshot in place (``fixtures/README.md``). ``pool`` prints, for each question, the
passages to grade: paper text, so its output stays out of the repository. ``record`` replays the committed set and
rewrites the recorded run and the block of ``docs/reference/retrieval-baseline.md`` that shows it.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import golden, replay, scores

PAGE = Path(__file__).parents[2] / "docs" / "reference" / "retrieval-baseline.md"
BEGIN, END = "<!-- golden:begin -->\n", "<!-- golden:end -->\n"


def _snapshot():
    sha256 = json.loads(replay.BASELINE.read_text())["snapshot_sha256"]
    return replay.open_snapshot(replay.snapshot_path(sha256), sha256)


def embed(args: argparse.Namespace) -> None:
    questions = golden.load_questions(args.set)
    embedded = golden.embed_missing(_snapshot(), questions, args.vectors)
    print(
        f"{embedded} embedded, {len(questions)} questions; each new vector searches as the live query in vec and hybrid"
    )


def pool(args: argparse.Namespace) -> None:
    conn, vectors = _snapshot(), golden.load_vectors(args.vectors)
    questions = {question.id: question for question in golden.load_questions(args.set)}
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
    sha256 = json.loads(replay.BASELINE.read_text())["snapshot_sha256"]  # adopting another snapshot is a hand edit
    conn = replay.open_snapshot(replay.snapshot_path(sha256), sha256)
    questions = golden.load_questions(args.set)
    baseline = {
        "snapshot_sha256": sha256,
        "recorded_on": replay.recorded_on(conn),
        "runs": replay.run(conn, questions, golden.load_vectors(args.vectors)),
    }
    replay.BASELINE.write_text(dump(baseline))
    page = PAGE.read_text()
    start, end = page.index(BEGIN) + len(BEGIN), page.index(END)
    PAGE.write_text(page[:start] + scores.render(questions, baseline) + page[end:])
    print(f"recorded {len(questions)} questions on {sha256[:12]}")


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m tests.memarchbench")
    parser.add_argument(
        "--set", type=Path, default=golden.GOLDEN_SET, help="the questions (default: the committed set)"
    )
    parser.add_argument(
        "--vectors", type=Path, default=golden.VECTORS, help="their vectors (default: the committed file)"
    )
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("embed", help="embed the questions that have no vector").set_defaults(run=embed)
    pooled = commands.add_parser("pool", help="print the passages to grade for each question")
    pooled.add_argument("ids", nargs="+", metavar="ID")
    pooled.set_defaults(run=pool)
    commands.add_parser("record", help="replay the set and rewrite the recorded run and its page").set_defaults(
        run=record
    )
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
