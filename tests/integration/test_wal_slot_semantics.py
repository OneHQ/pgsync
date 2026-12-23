"""Characterize current PostgreSQL 16 logical-slot behavior."""

from __future__ import annotations

from collections.abc import Callable

import pytest
import sqlalchemy as sa

pytestmark = pytest.mark.wal_integration


def _slot_lsn(engine: sa.Engine, slot: str) -> str:
    with engine.connect() as conn:
        return conn.execute(
            sa.text(
                "SELECT confirmed_flush_lsn::text FROM pg_replication_slots "
                "WHERE slot_name = :slot"
            ),
            {"slot": slot},
        ).scalar_one()


def _peek(engine: sa.Engine, slot: str) -> list[sa.Row]:
    with engine.connect() as conn:
        return list(
            conn.execute(
                sa.text(
                    "SELECT xid::text, data FROM "
                    "pg_logical_slot_peek_changes(:slot, NULL, NULL)"
                ),
                {"slot": slot},
            ).fetchall()
        )


def _transaction(
    engine: sa.Engine,
    statements: list[tuple[str, dict]],
) -> tuple[int, str]:
    with engine.begin() as conn:
        xid = int(conn.execute(sa.text("SELECT txid_current()")).scalar_one())
        for sql, values in statements:
            conn.execute(sa.text(sql), values)
    with engine.connect() as conn:
        lsn = conn.execute(
            sa.text("SELECT pg_current_wal_lsn()::text")
        ).scalar_one()
    return xid, lsn


def test_peek_preserves_order_operations_messages_and_slot_position(
    wal_pg_engine: sa.Engine,
    wal_slot_factory: Callable[[str], str],
    wal_schemas: dict[str, str],
    wal_behavior_fixture: dict,
) -> None:
    slot = wal_slot_factory("ordered")
    before = _slot_lsn(wal_pg_engine, slot)
    relevant = wal_schemas["relevant"]
    irrelevant = wal_schemas["irrelevant"]

    first_xid, _ = _transaction(
        wal_pg_engine,
        [
            (
                f'INSERT INTO "{relevant}".events VALUES (:id, :value)',
                {"id": 1, "value": "first"},
            ),
            (
                f'UPDATE "{relevant}".events SET value=:value WHERE id=:id',
                {"id": 1, "value": "updated"},
            ),
            (
                "SELECT pg_logical_emit_message(true, :prefix, :content)",
                {"prefix": "pgsync", "content": "heartbeat"},
            ),
        ],
    )
    irrelevant_xid, _ = _transaction(
        wal_pg_engine,
        [
            (
                f'INSERT INTO "{irrelevant}".events VALUES (:id, :value)',
                {"id": 2, "value": "ignored-by-app"},
            )
        ],
    )
    delete_xid, _ = _transaction(
        wal_pg_engine,
        [
            (
                f'DELETE FROM "{relevant}".events WHERE id=:id',
                {"id": 1},
            )
        ],
    )

    rows = _peek(wal_pg_engine, slot)
    data = [row.data for row in rows]
    xids = [int(row.xid) for row in rows]

    assert xids == sorted(xids)
    assert {first_xid, irrelevant_xid, delete_xid}.issubset(set(xids))
    assert sum(item.startswith("BEGIN") for item in data) == 3
    assert sum(item.startswith("COMMIT") for item in data) == 3
    assert any(f"table {relevant}.events: INSERT:" in item for item in data)
    assert any(f"table {relevant}.events: UPDATE:" in item for item in data)
    assert any(f"table {relevant}.events: DELETE:" in item for item in data)
    assert any(f"table {irrelevant}.events: INSERT:" in item for item in data)
    assert any(item.startswith("message: transactional: 1") for item in data)
    assert _slot_lsn(wal_pg_engine, slot) == before
    assert (
        wal_behavior_fixture["current"]["peek_advances_confirmed_flush_lsn"]
        is False
    )


def test_outer_xid_filter_hides_rows_but_does_not_bound_consumption(
    wal_pg_engine: sa.Engine,
    wal_slot_factory: Callable[[str], str],
    wal_schemas: dict[str, str],
    wal_behavior_fixture: dict,
) -> None:
    slot = wal_slot_factory("xid")
    relevant = wal_schemas["relevant"]
    first_xid, _ = _transaction(
        wal_pg_engine,
        [
            (
                f'INSERT INTO "{relevant}".events VALUES (:id, :value)',
                {"id": 10, "value": "inside-bound"},
            )
        ],
    )
    beyond_xid, beyond_lsn = _transaction(
        wal_pg_engine,
        [
            (
                f'INSERT INTO "{relevant}".events VALUES (:id, :value)',
                {"id": 20, "value": "beyond-bound"},
            )
        ],
    )
    before = _slot_lsn(wal_pg_engine, slot)

    query = (
        "SELECT xid::text, data FROM {function}(:slot, NULL, NULL) "
        "WHERE xid::text::bigint < :txmax"
    )
    with wal_pg_engine.connect() as conn:
        visible = conn.execute(
            sa.text(query.format(function="pg_logical_slot_peek_changes")),
            {"slot": slot, "txmax": beyond_xid},
        ).fetchall()
    assert {int(row.xid) for row in visible} == {first_xid}
    assert _slot_lsn(wal_pg_engine, slot) == before

    with wal_pg_engine.connect() as conn:
        conn.execution_options(stream_results=True).execute(
            sa.text(query.format(function="pg_logical_slot_get_changes")),
            {"slot": slot, "txmax": beyond_xid},
        )
        conn.commit()

    after = _slot_lsn(wal_pg_engine, slot)
    with wal_pg_engine.connect() as conn:
        advanced_past_beyond = conn.execute(
            sa.text("SELECT pg_wal_lsn_diff(:after, :beyond) >= 0"),
            {"after": after, "beyond": beyond_lsn},
        ).scalar_one()
    assert after != before
    assert advanced_past_beyond is True
    assert _peek(wal_pg_engine, slot) == []
    assert (
        wal_behavior_fixture["current"][
            "outer_xid_filter_limits_slot_consumption"
        ]
        is False
    )


def test_internal_upto_lsn_leaves_later_transaction_pending(
    wal_pg_engine: sa.Engine,
    wal_slot_factory: Callable[[str], str],
    wal_schemas: dict[str, str],
) -> None:
    slot = wal_slot_factory("lsn")
    relevant = wal_schemas["relevant"]
    first_xid, first_lsn = _transaction(
        wal_pg_engine,
        [
            (
                f'INSERT INTO "{relevant}".events VALUES (:id, :value)',
                {"id": 100, "value": "first"},
            )
        ],
    )
    later_xid, _ = _transaction(
        wal_pg_engine,
        [
            (
                f'INSERT INTO "{relevant}".events VALUES (:id, :value)',
                {"id": 200, "value": "later"},
            )
        ],
    )

    with wal_pg_engine.connect() as conn:
        consumed = conn.execute(
            sa.text(
                "SELECT xid::text, data FROM "
                "pg_logical_slot_get_changes(:slot, :upto_lsn, NULL)"
            ),
            {"slot": slot, "upto_lsn": first_lsn},
        ).fetchall()
        conn.commit()

    remaining = _peek(wal_pg_engine, slot)
    assert {int(row.xid) for row in consumed} == {first_xid}
    assert {int(row.xid) for row in remaining} == {later_xid}


def test_internal_nchanges_returns_complete_transaction(
    wal_pg_engine: sa.Engine,
    wal_slot_factory: Callable[[str], str],
    wal_schemas: dict[str, str],
) -> None:
    slot = wal_slot_factory("transaction")
    relevant = wal_schemas["relevant"]
    first_xid, _ = _transaction(
        wal_pg_engine,
        [
            (
                f'INSERT INTO "{relevant}".events VALUES (:id, :value)',
                {"id": 300, "value": "first"},
            ),
            (
                f'UPDATE "{relevant}".events SET value=:value WHERE id=:id',
                {"id": 300, "value": "second"},
            ),
        ],
    )
    later_xid, _ = _transaction(
        wal_pg_engine,
        [
            (
                f'INSERT INTO "{relevant}".events VALUES (:id, :value)',
                {"id": 400, "value": "later"},
            )
        ],
    )

    with wal_pg_engine.connect() as conn:
        consumed = conn.execute(
            sa.text(
                "SELECT xid::text, data FROM "
                "pg_logical_slot_get_changes(:slot, NULL, 1)"
            ),
            {"slot": slot},
        ).fetchall()
        conn.commit()

    consumed_data = [row.data for row in consumed]
    remaining = _peek(wal_pg_engine, slot)
    assert {int(row.xid) for row in consumed} == {first_xid}
    assert consumed_data[0].startswith("BEGIN")
    assert consumed_data[-1].startswith("COMMIT")
    assert sum("events: " in item for item in consumed_data) == 2
    assert {int(row.xid) for row in remaining} == {later_xid}
