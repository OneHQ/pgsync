"""Fixtures for isolated PostgreSQL logical-decoding integration tests."""

from __future__ import annotations

import json
import os
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from sqlalchemy.pool import NullPool

WAL_TEST_DSN_ENV = "PGSYNC_WAL_TEST_DSN"


def _autocommit(engine: sa.Engine) -> sa.Connection:
    return engine.connect().execution_options(isolation_level="AUTOCOMMIT")


@pytest.fixture(scope="session")
def wal_behavior_fixture() -> dict:
    """Load the versioned before/after WAL correctness expectations."""
    path = Path(__file__).parents[1] / "fixtures" / "wal_current_behavior.json"
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


@pytest.fixture(scope="session")
def wal_pg_engine() -> Iterator[sa.Engine]:
    """Connect only to an explicitly supplied disposable PostgreSQL 16 DB."""
    dsn = os.environ.get(WAL_TEST_DSN_ENV)
    if not dsn:
        pytest.skip(
            f"set {WAL_TEST_DSN_ENV} to an isolated PostgreSQL 16 database"
        )

    engine = sa.create_engine(dsn, poolclass=NullPool)
    try:
        with engine.connect() as conn:
            version_num = int(
                conn.execute(sa.text("SHOW server_version_num")).scalar_one()
            )
            wal_level = conn.execute(sa.text("SHOW wal_level")).scalar_one()
    except Exception as exc:
        engine.dispose()
        pytest.fail(f"cannot connect to {WAL_TEST_DSN_ENV}: {exc}")

    if not 160000 <= version_num < 170000:
        engine.dispose()
        pytest.skip(
            f"PostgreSQL 16 required, found server_version_num={version_num}"
        )
    if wal_level != "logical":
        engine.dispose()
        pytest.skip(f"wal_level=logical required, found {wal_level!r}")

    probe_slot = f"pgsync_probe_{uuid.uuid4().hex[:16]}"
    try:
        with _autocommit(engine) as conn:
            conn.execute(
                sa.text(
                    "SELECT * FROM pg_create_logical_replication_slot("
                    ":slot, 'test_decoding')"
                ),
                {"slot": probe_slot},
            ).fetchone()
            conn.execute(
                sa.text("SELECT pg_drop_replication_slot(:slot)"),
                {"slot": probe_slot},
            ).fetchone()
    except Exception as exc:
        engine.dispose()
        pytest.skip(f"test_decoding logical slots unavailable: {exc}")

    yield engine
    engine.dispose()


@pytest.fixture
def wal_slot_factory(
    wal_pg_engine: sa.Engine,
) -> Iterator[Callable[[str], str]]:
    """Create unique test_decoding slots and always drop only those slots."""
    slots: list[str] = []

    def create(label: str = "slot") -> str:
        slot = f"pgsync_{label}_{uuid.uuid4().hex[:16]}"[:63]
        with _autocommit(wal_pg_engine) as conn:
            conn.execute(
                sa.text(
                    "SELECT * FROM pg_create_logical_replication_slot("
                    ":slot, 'test_decoding')"
                ),
                {"slot": slot},
            ).fetchone()
        slots.append(slot)
        return slot

    yield create

    for slot in reversed(slots):
        with _autocommit(wal_pg_engine) as conn:
            exists = conn.execute(
                sa.text(
                    "SELECT EXISTS (SELECT 1 FROM pg_replication_slots "
                    "WHERE slot_name = :slot)"
                ),
                {"slot": slot},
            ).scalar_one()
            if exists:
                conn.execute(
                    sa.text("SELECT pg_drop_replication_slot(:slot)"),
                    {"slot": slot},
                ).fetchone()


@pytest.fixture
def wal_schemas(wal_pg_engine: sa.Engine) -> Iterator[dict[str, str]]:
    """Create isolated relevant and irrelevant schemas with one table each."""
    suffix = uuid.uuid4().hex[:12]
    schemas = {
        "relevant": f"wal_relevant_{suffix}",
        "irrelevant": f"wal_irrelevant_{suffix}",
    }
    with wal_pg_engine.begin() as conn:
        for schema in schemas.values():
            conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
            conn.execute(
                sa.text(
                    f'CREATE TABLE "{schema}".events ('
                    "id integer PRIMARY KEY, value text NOT NULL)"
                )
            )

    yield schemas

    with wal_pg_engine.begin() as conn:
        for schema in schemas.values():
            conn.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
