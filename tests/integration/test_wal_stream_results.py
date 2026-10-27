"""Characterize streamed PG_LOGICAL_SLOT_GET_CHANGES execution."""

from __future__ import annotations

from collections.abc import Callable

import psycopg2
import pytest
import sqlalchemy as sa

pytestmark = pytest.mark.wal_integration


def _confirmed_lsn(engine: sa.Engine, slot: str) -> str:
    with engine.connect() as conn:
        return conn.execute(
            sa.text(
                "SELECT confirmed_flush_lsn::text FROM pg_replication_slots "
                "WHERE slot_name=:slot"
            ),
            {"slot": slot},
        ).scalar_one()


@pytest.mark.parametrize("fetch_mode", ["none", "one", "all"])
def test_streamed_get_executes_and_advances_without_full_fetch(
    fetch_mode: str,
    wal_pg_engine: sa.Engine,
    wal_slot_factory: Callable[[str], str],
    wal_schemas: dict[str, str],
    wal_behavior_fixture: dict,
) -> None:
    slot = wal_slot_factory(f"stream_{fetch_mode}")
    table = wal_schemas["relevant"]
    with wal_pg_engine.begin() as conn:
        conn.execute(
            sa.text(f'INSERT INTO "{table}".events VALUES (:id, :value)'),
            {
                "id": {"none": 1, "one": 2, "all": 3}[fetch_mode],
                "value": fetch_mode,
            },
        )
    before = _confirmed_lsn(wal_pg_engine, slot)

    with wal_pg_engine.connect() as conn:
        result = conn.execution_options(stream_results=True).execute(
            sa.text(
                "SELECT xid::text, data FROM "
                "pg_logical_slot_get_changes(:slot, NULL, NULL)"
            ),
            {"slot": slot},
        )
        if fetch_mode == "one":
            assert result.fetchone() is not None
        elif fetch_mode == "all":
            assert result.fetchall()
        conn.commit()

    after = _confirmed_lsn(wal_pg_engine, slot)
    with wal_pg_engine.connect() as conn:
        remaining = conn.execute(
            sa.text(
                "SELECT count(*) FROM "
                "pg_logical_slot_peek_changes(:slot, NULL, NULL)"
            ),
            {"slot": slot},
        ).scalar_one()

    assert sa.__version__ == "2.0.52"
    assert psycopg2.__version__.startswith("2.9.12")
    assert after != before
    assert remaining == 0
    expected_key = {
        "none": "streamed_get_advances_after_no_fetch",
        "one": "streamed_get_advances_after_one_fetch",
        "all": "streamed_get_advances_after_full_fetch",
    }[fetch_mode]
    assert wal_behavior_fixture["current"][expected_key] is True
