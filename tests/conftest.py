"""Shared fixtures: a PostgreSQL schema for the relational database tests.

The tests that need PostgreSQL run only when FUEL_PRICES_TEST_DATABASE_URL
names a server the tests may write to, e.g.

    FUEL_PRICES_TEST_DATABASE_URL=postgresql://user@localhost/fuel_test python -m pytest

Each test gets its own schema (test_<random>), dropped afterwards with its
<schema>_part; nothing else in the database is touched.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

TEST_URL_ENV = "FUEL_PRICES_TEST_DATABASE_URL"


@dataclass(frozen=True)
class PgTarget:
    """Where a test writes: connection string and schema name."""

    url: str
    schema: str


@pytest.fixture
def pg() -> Iterator[PgTarget]:
    """A fresh schema name on the test server (the schema itself is not created)."""
    url = os.environ.get(TEST_URL_ENV)
    if not url:
        pytest.skip(f"set {TEST_URL_ENV} to run the PostgreSQL tests")
    import build_relational_db as brd

    target = PgTarget(url, f"test_{uuid.uuid4().hex[:12]}")
    yield target
    with brd.connect(url) as conn:
        brd.drop_schema(conn, target.schema)
        brd.drop_schema(conn, target.schema + "_part")
