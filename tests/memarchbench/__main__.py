"""The golden set's commands (#250): ``python -m tests.memarchbench embed``.

``embed`` is the one command that needs the embedder: run it under the production ``KNOWLEDGE_BASE_EMBED_*``
declaration, with the corpus snapshot in place (``fixtures/README.md``).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import golden, replay


def _snapshot():
    sha256 = json.loads(replay.BASELINE.read_text())["snapshot_sha256"]
    return replay.open_snapshot(replay.snapshot_path(sha256), sha256)


def embed(args: argparse.Namespace) -> None:
    questions = golden.load_questions(args.set)
    embedded = golden.embed_missing(_snapshot(), questions, args.vectors)
    print(
        f"{embedded} embedded, {len(questions)} questions; each new vector searches as the live query in vec and hybrid"
    )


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
    args = parser.parse_args()
    args.run(args)


if __name__ == "__main__":
    main()
