"""Fixtures for the MemArch-Bench KB slice (#360).

The hermetic suites (supersession, entity stability, prediction errors) build their own tmp-path DB via ``mb_conn``
and run on every PR. The golden set (#250) has its own modules: ``golden.py`` (the questions and their vectors),
``replay.py`` (the corpus snapshot and the searches) and ``scores.py`` (the metrics); see ``fixtures/README.md``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator

import pytest

from knowledge_base.db import get_connection, init_schema


@pytest.fixture
def mb_conn(tmp_path) -> Iterator[sqlite3.Connection]:
    """Fresh schema-initialized tmp DB for the hermetic suites."""
    conn = get_connection(tmp_path / "memarchbench.db")
    try:
        init_schema(conn)
        yield conn
    finally:
        conn.close()
