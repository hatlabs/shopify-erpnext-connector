import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from shopify_erpnext_connector.store import (
    MIGRATIONS,
    ORDER_PAYLOAD_RETENTION,
    PUSH_HISTORY_RETENTION,
    OrderMode,
    OrderPeriod,
    StoreError,
    dry_run,
    migrate,
    open_store,
    order_settings,
    purge_order_payloads,
    purge_push_history,
    set_dry_run,
    set_order_mode,
    set_refund_booking,
    set_work_orders,
    transaction,
    utc_timestamp,
)

NOW = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
VARIANT_ID = "gid://shopify/ProductVariant/1001"

PHASE_A_TABLES = {
    "watermark",
    "dirty_items",
    "bindings",
    "variant_quantities",
    "pending_pushes",
    "push_history",
    "problems",
    "decisions",
    "audit_log",
    "sku_changes",
    "settings",
}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "connector.sqlite3"


@pytest.fixture
def store(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_store(db_path)
    yield connection
    connection.close()


def user_version(connection: sqlite3.Connection) -> int:
    return connection.execute("PRAGMA user_version").fetchone()[0]


def tables(connection: sqlite3.Connection) -> set[str]:
    rows = connection.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
    return {name for (name,) in rows}


def add_push(connection: sqlite3.Connection, attempted_at: datetime) -> None:
    connection.execute(
        "INSERT INTO push_history"
        " (variant_id, available, change_from, idempotency_key, attempted_at,"
        " outcome) VALUES (?, 5, 4, 'key', ?, 'ok')",
        (VARIANT_ID, utc_timestamp(attempted_at)),
    )


def push_times(connection: sqlite3.Connection) -> list[str]:
    rows = connection.execute(
        "SELECT attempted_at FROM push_history ORDER BY attempted_at"
    )
    return [attempted_at for (attempted_at,) in rows]


def test_open_creates_phase_a_tables_on_an_empty_file(
    store: sqlite3.Connection,
) -> None:
    assert tables(store) >= PHASE_A_TABLES
    assert user_version(store) == len(MIGRATIONS)


def test_reopening_a_current_database_is_a_no_op(db_path: Path) -> None:
    first = open_store(db_path)
    add_push(first, NOW)
    first.close()

    # The migrations use plain CREATE TABLE, so re-running one would raise.
    second = open_store(db_path)

    assert user_version(second) == len(MIGRATIONS)
    assert push_times(second) == [utc_timestamp(NOW)]
    second.close()


def test_file_database_uses_wal(store: sqlite3.Connection) -> None:
    assert store.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_database_newer_than_the_code_is_refused(db_path: Path) -> None:
    newer = sqlite3.connect(db_path)
    newer.execute(f"PRAGMA user_version = {len(MIGRATIONS) + 1}")
    newer.close()

    with pytest.raises(StoreError, match="newer"):
        open_store(db_path)


def test_failing_migration_leaves_version_and_schema_unchanged(
    db_path: Path,
) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrations = (
        "CREATE TABLE first (id INTEGER PRIMARY KEY);",
        "CREATE TABLE second (id INTEGER PRIMARY KEY); CREATE TABLE first (id);",
    )

    with pytest.raises(StoreError, match="migration 2"):
        migrate(connection, migrations)

    assert user_version(connection) == 1
    assert tables(connection) == {"first"}
    assert not connection.in_transaction
    connection.close()


def test_pending_migrations_apply_in_order(db_path: Path) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, ("CREATE TABLE first (id INTEGER PRIMARY KEY);",))

    migrate(
        connection,
        (
            "CREATE TABLE first (id INTEGER PRIMARY KEY);",
            "ALTER TABLE first ADD COLUMN name TEXT;",
        ),
    )

    assert user_version(connection) == 2
    columns = {row[1] for row in connection.execute("PRAGMA table_info(first)")}
    assert columns == {"id", "name"}
    connection.close()


def test_problem_rows_from_version_1_survive_the_problem_details_migration(
    db_path: Path,
) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:1])
    connection.execute(
        "INSERT INTO problems (kind, subject, fingerprint, opened_at, email_pending) "
        "VALUES ('unbound_sku', ?, 'abc', '2026-11-12T10:00:00.000000Z', 1)",
        (VARIANT_ID,),
    )

    migrate(connection, MIGRATIONS)

    row = connection.execute(
        "SELECT subject, details, email_attempts, last_email_attempt_at FROM problems"
    ).fetchone()
    assert row == (VARIANT_ID, "{}", 0, None)
    connection.close()


def test_purge_deletes_push_history_past_retention(
    store: sqlite3.Connection,
) -> None:
    cutoff = NOW - PUSH_HISTORY_RETENTION
    add_push(store, cutoff - timedelta(microseconds=1))
    add_push(store, cutoff - timedelta(days=30))
    add_push(store, cutoff)
    add_push(store, NOW - timedelta(days=1))

    deleted = purge_push_history(store, NOW)

    assert deleted == 2
    assert push_times(store) == [
        utc_timestamp(cutoff),
        utc_timestamp(NOW - timedelta(days=1)),
    ]


def test_retention_is_ninety_days() -> None:
    assert PUSH_HISTORY_RETENTION == timedelta(days=90)


def test_purge_keeps_decision_records_and_audit_log(
    store: sqlite3.Connection,
) -> None:
    long_ago = utc_timestamp(NOW - timedelta(days=400))
    store.execute(
        "INSERT INTO decisions (variant_id, decided_at, record) VALUES (?, ?, '{}')",
        (VARIANT_ID, long_ago),
    )
    store.execute(
        "INSERT INTO audit_log (recorded_at, operator, action) VALUES (?, ?, ?)",
        (long_ago, "alice", "push"),
    )

    purge_push_history(store, NOW)

    assert store.execute("SELECT count(*) FROM decisions").fetchone()[0] == 1
    assert store.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 1


def test_utc_timestamp_converts_to_utc_with_fixed_width() -> None:
    helsinki_winter = timezone(timedelta(hours=2))
    moment = datetime(2026, 11, 12, 12, 0, tzinfo=helsinki_winter)

    assert utc_timestamp(moment) == "2026-11-12T10:00:00.000000Z"


def test_utc_timestamp_refuses_a_naive_datetime() -> None:
    with pytest.raises(ValueError):
        utc_timestamp(datetime(2026, 11, 12, 10, 0))


def test_pending_pushes_hold_no_idempotency_key(store: sqlite3.Connection) -> None:
    # A batch key is in-memory only; a rebuilt batch relies on change_from.
    columns = {row[1] for row in store.execute("PRAGMA table_info(pending_pushes)")}
    assert columns == {"variant_id", "available", "change_from", "queued_at"}


def test_a_fresh_store_is_in_dry_run(store: sqlite3.Connection) -> None:
    assert dry_run(store) is True


def test_dry_run_can_be_turned_off_and_on(store: sqlite3.Connection) -> None:
    set_dry_run(store, False)
    assert dry_run(store) is False

    set_dry_run(store, True)
    assert dry_run(store) is True


def test_dry_run_setting_survives_a_restart(db_path: Path) -> None:
    first = open_store(db_path)
    set_dry_run(first, False)
    first.close()

    second = open_store(db_path)
    assert dry_run(second) is False
    second.close()


def test_a_store_from_before_the_settings_migration_starts_in_dry_run(
    db_path: Path,
) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:3])

    migrate(connection, MIGRATIONS)

    assert dry_run(connection) is True
    connection.close()


def test_held_sku_changes_survive_the_accepted_sku_migration(db_path: Path) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:4])
    connection.execute(
        "INSERT INTO sku_changes (variant_id, bound_item_code, detected_at)"
        " VALUES (?, 'TEST-OLD', '2026-11-12T10:00:00.000000Z')",
        (VARIANT_ID,),
    )

    migrate(connection, MIGRATIONS)

    row = connection.execute(
        "SELECT variant_id, bound_item_code, accepted_sku FROM sku_changes"
    ).fetchone()
    assert row == (VARIANT_ID, "TEST-OLD", None)
    connection.close()


ORDER_ID = "1001"
OTHER_ORDER_ID = "1002"
ORDER_TABLES = (
    "orders",
    "order_events",
    "order_payloads",
    "order_messages",
    "order_records",
    "order_refunds",
)


def add_order(connection: sqlite3.Connection, order_id: str, *, dry: bool) -> None:
    stamp = utc_timestamp(NOW)
    connection.execute(
        "INSERT INTO orders (order_id, name, created_at, updated_at,"
        " classification, classified_at, dry_run)"
        " VALUES (?, ?, ?, ?, 'connector-owned', ?, ?)",
        (order_id, f"#{order_id}", stamp, stamp, stamp, int(dry)),
    )
    connection.execute(
        "INSERT INTO order_events (source_id, state, order_id, source, kind,"
        " stream, occurred_at, recorded_at, status, data)"
        " VALUES (?, '', ?, 'agreement', 'ORDER', 'accounting', ?, ?,"
        " 'pending', '{}')",
        (f"gid://shopify/OrderAgreement/{order_id}", order_id, stamp, stamp),
    )
    add_payload(connection, order_id, NOW)
    add_message(connection, order_id, NOW)
    connection.execute(
        "INSERT INTO order_records (order_id, recorded_at, action, detail)"
        " VALUES (?, ?, 'classified', '{}')",
        (order_id, stamp),
    )
    connection.execute(
        "INSERT INTO order_refunds (refund_id, order_id, created_at, transactions)"
        " VALUES (?, ?, ?, '[]')",
        (f"gid://shopify/Refund/{order_id}", order_id, stamp),
    )


def add_payload(
    connection: sqlite3.Connection, order_id: str, fetched_at: datetime
) -> None:
    connection.execute(
        "INSERT INTO order_payloads (order_id, fetched_at, digest, payload)"
        " VALUES (?, ?, ?, '{}')",
        (order_id, utc_timestamp(fetched_at), utc_timestamp(fetched_at)),
    )


def add_message(
    connection: sqlite3.Connection, order_id: str, recorded_at: datetime
) -> None:
    connection.execute(
        "INSERT INTO order_messages (order_id, recorded_at, message)"
        " VALUES (?, ?, 'synthetic validation message')",
        (order_id, utc_timestamp(recorded_at)),
    )


def order_ids(connection: sqlite3.Connection, table: str) -> list[str]:
    rows = connection.execute(f"SELECT order_id FROM {table} ORDER BY order_id")
    return [order_id for (order_id,) in rows]


def test_order_events_survive_the_halted_migration_not_halted(
    db_path: Path,
) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:6])
    connection.execute(
        "INSERT INTO order_events (source_id, state, order_id, source, kind,"
        " stream, occurred_at, recorded_at, status, data) VALUES"
        " ('gid://shopify/OrderAgreement/1', '', '1001', 'agreement', 'ORDER',"
        " 'accounting', '2026-11-12T10:00:00.000000Z',"
        " '2026-11-12T10:00:00.000000Z', 'failed', '{}')"
    )

    migrate(connection, MIGRATIONS)

    row = connection.execute("SELECT status, halted FROM order_events").fetchone()
    assert row == ("failed", 0)
    connection.close()


STORES_WITH_PAYMENT_NOTICES = 9
STORES_WITH_ORDER_CHANGE_NOTICES = 10
STORES_BEFORE_REFUNDS = 11


def test_the_payment_notice_migration_deletes_only_payment_notices(
    db_path: Path,
) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:STORES_WITH_PAYMENT_NOTICES])
    for kind, subject in (
        ("order_payment_failed", "gid://shopify/OrderTransaction/1#FAILURE"),
        ("order_vat_id", "1001"),
    ):
        connection.execute(
            "INSERT INTO problems (kind, subject, fingerprint, opened_at,"
            " resolved_at, email_pending) VALUES (?, ?, 'abc',"
            " '2026-11-12T10:00:00.000000Z', '2026-11-12T10:05:00.000000Z', 0)",
            (kind, subject),
        )

    migrate(connection, MIGRATIONS)

    rows = connection.execute("SELECT kind, subject FROM problems").fetchall()
    assert rows == [("order_vat_id", "1001")]
    connection.close()


def test_the_order_change_notice_migration_deletes_only_those_notices(
    db_path: Path,
) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:STORES_WITH_ORDER_CHANGE_NOTICES])
    for kind, subject in (
        ("manual_order_event", "gid://shopify/Order/1001#CANCELLED"),
        ("pre_cutover_order_event", "gid://shopify/RefundAgreement/2"),
        ("order_fulfillment_cancelled", "gid://shopify/Fulfillment/5#CANCELLED"),
        ("order_vat_id", "1001"),
    ):
        connection.execute(
            "INSERT INTO problems (kind, subject, fingerprint, opened_at,"
            " resolved_at, email_pending) VALUES (?, ?, 'abc',"
            " '2026-11-12T10:00:00.000000Z', NULL, 1)",
            (kind, subject),
        )

    migrate(connection, MIGRATIONS)

    rows = connection.execute("SELECT kind, subject FROM problems").fetchall()
    assert rows == [("order_vat_id", "1001")]
    connection.close()


def test_orders_from_before_the_refunds_migration_have_no_order_state(
    db_path: Path,
) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:STORES_BEFORE_REFUNDS])
    stamp = utc_timestamp(NOW)
    connection.execute(
        "INSERT INTO orders (order_id, name, created_at, updated_at,"
        " classification, classified_at, dry_run)"
        " VALUES (?, '#1001', ?, ?, 'connector-owned', ?, 0)",
        (ORDER_ID, stamp, stamp, stamp),
    )
    connection.execute(
        "INSERT INTO order_events (source_id, state, order_id, source, kind,"
        " stream, occurred_at, recorded_at, status, data)"
        " VALUES ('gid://shopify/RefundAgreement/2', '', ?, 'agreement', 'REFUND',"
        " 'accounting', ?, ?, 'manual', '{}')",
        (ORDER_ID, stamp, stamp),
    )

    migrate(connection, MIGRATIONS)

    row = connection.execute(
        "SELECT line_items, fulfillment_ids, net_payment FROM orders"
    ).fetchone()
    assert row == (None, None, None)
    assert connection.execute("SELECT data FROM order_events").fetchall() == [("{}",)]
    assert connection.execute("SELECT count(*) FROM order_refunds").fetchone() == (0,)
    connection.close()


STORES_BEFORE_CLOSE_CHECKS = 12
STORES_BEFORE_REFUND_BOOKING = 13
STORES_BEFORE_WORK_ORDERS = 14


@pytest.mark.parametrize(
    ("classification", "source", "kind", "marked"),
    [
        ("connector-owned", "agreement", "REFUND", True),
        ("connector-owned", "agreement", "ORDER_EDIT", True),
        ("connector-owned", "cancellation", "CANCELLATION", True),
        ("connector-owned", "transaction", "REFUND", True),
        ("connector-owned", "agreement", "ORDER", False),
        ("connector-owned", "transaction", "SALE", False),
        ("connector-owned", "fulfillment", "FULFILLMENT", False),
        ("pre-cutover", "cancellation", "CANCELLATION", False),
        ("erpnext-first", "agreement", "REFUND", False),
    ],
)
def test_the_close_check_migration_marks_owned_orders_with_a_change(
    db_path: Path, classification: str, source: str, kind: str, marked: bool
) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:STORES_BEFORE_CLOSE_CHECKS])
    stamp = utc_timestamp(NOW)
    connection.execute(
        "INSERT INTO orders (order_id, name, created_at, updated_at,"
        " classification, classified_at, dry_run)"
        " VALUES (?, '#1001', ?, ?, ?, ?, 0)",
        (ORDER_ID, stamp, stamp, classification, stamp),
    )
    stream = "fulfillment" if source == "fulfillment" else "accounting"
    connection.execute(
        "INSERT INTO order_events (source_id, state, order_id, source, kind,"
        " stream, occurred_at, recorded_at, status, data)"
        " VALUES ('gid://shopify/Event/2', '', ?, ?, ?, ?, ?, ?, 'manual', '{}')",
        (ORDER_ID, source, kind, stream, stamp, stamp),
    )

    migrate(connection, MIGRATIONS)

    row = connection.execute("SELECT close_check_due FROM orders").fetchone()
    assert row == (int(marked),)
    connection.close()


def test_a_fresh_store_reads_no_orders(store: sqlite3.Connection) -> None:
    settings = order_settings(store)

    assert settings.refund_booking_since is None
    assert settings.work_orders_since is None

    assert settings.mode is OrderMode.OFF
    assert settings.cutover_at is None
    assert settings.dry_run_started_at is None
    assert settings.periods == ()
    assert settings.intake_periods == ()


def test_dry_run_takes_its_start_as_a_provisional_cutover(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.DRY_RUN, NOW)
    with transaction(store):
        set_order_mode(store, OrderMode.OFF, NOW + timedelta(hours=1))
    with transaction(store):
        set_order_mode(store, OrderMode.DRY_RUN, NOW + timedelta(hours=2))

    settings = order_settings(store)
    assert settings.mode is OrderMode.DRY_RUN
    assert settings.dry_run_started_at == NOW
    assert settings.intake_periods == (OrderPeriod(NOW, None),)
    assert settings.cutover_at is None


def test_turning_orders_on_records_the_cutover_and_drops_dry_run_rows(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.DRY_RUN, NOW)
    add_order(store, ORDER_ID, dry=True)
    add_order(store, OTHER_ORDER_ID, dry=False)
    store.execute(
        "INSERT INTO order_watermark (id, updated_at) VALUES (1, ?)",
        (utc_timestamp(NOW),),
    )
    cutover = NOW + timedelta(days=1)

    with transaction(store):
        set_order_mode(store, OrderMode.ON, cutover)

    settings = order_settings(store)
    assert settings.mode is OrderMode.ON
    assert settings.cutover_at == cutover
    assert settings.intake_periods == (OrderPeriod(cutover, None),)
    assert settings.dry_run_started_at is None
    for table in ORDER_TABLES:
        assert order_ids(store, table) == [OTHER_ORDER_ID]
    assert store.execute("SELECT count(*) FROM order_watermark").fetchone() == (0,)


def test_turning_orders_on_again_keeps_the_cutover_and_the_ledger(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW)
    add_order(store, ORDER_ID, dry=False)
    with transaction(store):
        set_order_mode(store, OrderMode.OFF, NOW + timedelta(hours=1))
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW + timedelta(hours=2))

    assert order_settings(store).cutover_at == NOW
    assert order_ids(store, "orders") == [ORDER_ID]


def test_turning_orders_on_with_a_past_cutover_records_it(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.DRY_RUN, NOW)
    add_order(store, ORDER_ID, dry=True)
    given = NOW + timedelta(hours=1)

    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW + timedelta(hours=2), cutover=given)

    settings = order_settings(store)
    assert settings.mode is OrderMode.ON
    assert settings.cutover_at == given
    assert order_ids(store, "orders") == []


def test_a_cutover_in_the_future_is_refused(store: sqlite3.Connection) -> None:
    with pytest.raises(ValueError, match="future"), transaction(store):
        set_order_mode(store, OrderMode.ON, NOW, cutover=NOW + timedelta(seconds=1))

    assert order_settings(store).mode is OrderMode.OFF
    assert order_settings(store).cutover_at is None


def test_turning_orders_on_again_with_a_later_cutover_records_it(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW)
    add_order(store, ORDER_ID, dry=False)
    store.execute(
        "INSERT INTO order_watermark (id, updated_at) VALUES (1, ?)",
        (utc_timestamp(NOW + timedelta(minutes=30)),),
    )
    with transaction(store):
        set_order_mode(store, OrderMode.OFF, NOW + timedelta(hours=1))
    recutover = NOW + timedelta(hours=2)

    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW + timedelta(hours=3), cutover=recutover)

    assert order_settings(store).cutover_at == recutover
    assert order_ids(store, "orders") == [ORDER_ID]
    assert store.execute("SELECT updated_at FROM order_watermark").fetchone() == (
        utc_timestamp(NOW + timedelta(minutes=30)),
    )


def test_a_new_cutover_earlier_than_the_current_one_is_refused(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW)
    with transaction(store):
        set_order_mode(store, OrderMode.OFF, NOW + timedelta(hours=1))

    with pytest.raises(ValueError, match="earlier"), transaction(store):
        set_order_mode(
            store,
            OrderMode.ON,
            NOW + timedelta(hours=2),
            cutover=NOW - timedelta(seconds=1),
        )

    assert order_settings(store).mode is OrderMode.OFF
    assert order_settings(store).cutover_at == NOW


def test_a_cutover_is_refused_while_orders_are_on(store: sqlite3.Connection) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW)

    with pytest.raises(ValueError, match="already on"), transaction(store):
        set_order_mode(
            store,
            OrderMode.ON,
            NOW + timedelta(hours=2),
            cutover=NOW + timedelta(hours=1),
        )

    assert order_settings(store).cutover_at == NOW


@pytest.mark.parametrize("mode", [OrderMode.OFF, OrderMode.DRY_RUN])
def test_a_cutover_is_refused_unless_orders_are_turned_on(
    store: sqlite3.Connection, mode: OrderMode
) -> None:
    with pytest.raises(ValueError, match="only with on"), transaction(store):
        set_order_mode(store, mode, NOW, cutover=NOW - timedelta(hours=1))

    settings = order_settings(store)
    assert settings.mode is OrderMode.OFF
    assert settings.dry_run_started_at is None


def test_turning_orders_off_closes_their_period(store: sqlite3.Connection) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW)
    with transaction(store):
        set_order_mode(store, OrderMode.OFF, NOW + timedelta(hours=1))

    settings = order_settings(store)
    assert settings.periods == (OrderPeriod(NOW, NOW + timedelta(hours=1)),)
    assert settings.cutover_at == NOW
    assert settings.intake_periods == ()


def test_turning_orders_on_again_reopens_their_last_period(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW)
    with transaction(store):
        set_order_mode(store, OrderMode.OFF, NOW + timedelta(hours=1))
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW + timedelta(hours=2))

    settings = order_settings(store)
    assert settings.periods == (OrderPeriod(NOW, None),)
    assert settings.intake_periods == settings.periods


def test_a_re_cutover_opens_a_new_period(store: sqlite3.Connection) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW)
    with transaction(store):
        set_order_mode(store, OrderMode.OFF, NOW + timedelta(hours=1))
    with transaction(store):
        set_order_mode(
            store,
            OrderMode.ON,
            NOW + timedelta(hours=3),
            cutover=NOW + timedelta(hours=2),
        )

    settings = order_settings(store)
    assert settings.periods == (
        OrderPeriod(NOW, NOW + timedelta(hours=1)),
        OrderPeriod(NOW + timedelta(hours=2), None),
    )
    assert settings.cutover_at == NOW + timedelta(hours=2)


def test_a_re_cutover_earlier_than_the_latest_period_is_refused(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW)
    with transaction(store):
        set_order_mode(store, OrderMode.OFF, NOW + timedelta(hours=1))
    with transaction(store):
        set_order_mode(
            store,
            OrderMode.ON,
            NOW + timedelta(hours=3),
            cutover=NOW + timedelta(hours=2),
        )
    with transaction(store):
        set_order_mode(store, OrderMode.OFF, NOW + timedelta(hours=4))

    with pytest.raises(ValueError, match="earlier"), transaction(store):
        set_order_mode(
            store,
            OrderMode.ON,
            NOW + timedelta(hours=5),
            cutover=NOW + timedelta(hours=2) - timedelta(seconds=1),
        )

    assert len(order_settings(store).periods) == 2


def test_a_dry_run_is_one_open_period_from_its_start(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.DRY_RUN, NOW)

    settings = order_settings(store)
    assert settings.periods == ()
    assert settings.intake_periods == (OrderPeriod(NOW, None),)


def test_a_period_holds_its_start_but_not_its_end() -> None:
    period = OrderPeriod(NOW, NOW + timedelta(hours=1))

    assert period.holds(NOW)
    assert not period.holds(NOW - timedelta(microseconds=1))
    assert not period.holds(NOW + timedelta(hours=1))
    assert OrderPeriod(NOW, None).holds(NOW + timedelta(days=365))


def store_before_periods(db_path: Path, mode: str, cutover: str | None) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:STORES_BEFORE_PERIODS])
    connection.execute(
        "UPDATE settings SET order_mode = ?, order_cutover_at = ?", (mode, cutover)
    )
    connection.close()


STORES_BEFORE_PERIODS = 8


def test_a_store_with_orders_on_gets_one_open_period(db_path: Path) -> None:
    store_before_periods(db_path, "on", utc_timestamp(NOW))

    connection = open_store(db_path)

    settings = order_settings(connection)
    assert settings.mode is OrderMode.ON
    assert settings.periods == (OrderPeriod(NOW, None),)
    connection.close()


def test_a_store_with_orders_turned_off_gets_a_period_closed_at_migration(
    db_path: Path,
) -> None:
    """When orders were turned off is not recorded: the period runs to the
    migration, so nothing created while orders were on is left unowned."""
    store_before_periods(db_path, "off", utc_timestamp(NOW))
    before = datetime.now(UTC)

    connection = open_store(db_path)

    ((start, end),) = order_settings(connection).periods
    assert start == NOW
    assert end is not None
    assert before - timedelta(seconds=1) <= end <= datetime.now(UTC)
    connection.close()


def test_a_store_before_the_cutover_gets_no_period(db_path: Path) -> None:
    store_before_periods(db_path, "dry-run", None)

    connection = open_store(db_path)

    assert order_settings(connection).periods == ()
    assert order_settings(connection).mode is OrderMode.DRY_RUN
    connection.close()


def test_dry_run_is_refused_after_the_cutover(store: sqlite3.Connection) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW)

    with pytest.raises(ValueError, match="cutover"), transaction(store):
        set_order_mode(store, OrderMode.DRY_RUN, NOW)

    assert order_settings(store).mode is OrderMode.ON


def test_purge_deletes_order_payloads_and_messages_past_retention(
    store: sqlite3.Connection,
) -> None:
    add_order(store, ORDER_ID, dry=False)
    old = NOW - ORDER_PAYLOAD_RETENTION - timedelta(microseconds=1)
    at_cutoff = NOW - ORDER_PAYLOAD_RETENTION
    for moment in (old, at_cutoff):
        add_payload(store, OTHER_ORDER_ID, moment)
        add_message(store, OTHER_ORDER_ID, moment)

    purged = purge_order_payloads(store, NOW)

    assert purged == 2
    assert order_ids(store, "order_payloads") == [ORDER_ID, OTHER_ORDER_ID]
    assert order_ids(store, "order_messages") == [ORDER_ID, OTHER_ORDER_ID]
    for table in ("orders", "order_events", "order_records"):
        assert order_ids(store, table) == [ORDER_ID]


def test_purged_payloads_leave_no_trace_in_the_store_file(
    store: sqlite3.Connection, db_path: Path
) -> None:
    marker = "purged-marker-7f3a"
    old = NOW - ORDER_PAYLOAD_RETENTION - timedelta(days=1)
    for digest in range(50):
        store.execute(
            "INSERT INTO order_payloads (order_id, fetched_at, digest, payload)"
            " VALUES (?, ?, ?, ?)",
            (ORDER_ID, utc_timestamp(old), str(digest), marker * 20),
        )
    store.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    purge_order_payloads(store, NOW)
    store.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    assert marker.encode() not in db_path.read_bytes()


def test_order_payload_retention_is_ninety_days() -> None:
    assert timedelta(days=90) == ORDER_PAYLOAD_RETENTION


def test_a_store_from_before_order_intake_keeps_its_settings(db_path: Path) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:5])
    set_dry_run(connection, False)

    migrate(connection, MIGRATIONS)

    assert dry_run(connection) is False
    assert order_settings(connection).mode is OrderMode.OFF
    connection.close()


def test_refund_booking_is_set_from_a_time_and_cleared(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_refund_booking(store, NOW)

    assert order_settings(store).refund_booking_since == NOW

    with transaction(store):
        set_refund_booking(store, None)

    assert order_settings(store).refund_booking_since is None


def test_a_store_from_before_the_refund_booking_migration_has_it_off(
    db_path: Path,
) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:STORES_BEFORE_REFUND_BOOKING])

    migrate(connection, MIGRATIONS)

    assert order_settings(connection).refund_booking_since is None
    connection.close()


def test_work_orders_are_switched_on_from_a_time_and_off(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_work_orders(store, NOW)

    assert order_settings(store).work_orders_since == NOW

    with transaction(store):
        set_work_orders(store, None)

    assert order_settings(store).work_orders_since is None


def test_a_store_from_before_the_work_order_migration_has_them_off(
    db_path: Path,
) -> None:
    connection = sqlite3.connect(db_path, isolation_level=None)
    migrate(connection, MIGRATIONS[:STORES_BEFORE_WORK_ORDERS])

    migrate(connection, MIGRATIONS)

    assert order_settings(connection).work_orders_since is None
    connection.close()


# Short enough that a writer refused the lock fails the test quickly.
BUSY_TIMEOUT_SECONDS = 0.05


def test_a_transaction_holds_the_write_lock_from_its_start(db_path: Path) -> None:
    """A write committed elsewhere between a transaction's read and its write
    would make SQLite refuse the transaction's write; holding the lock from
    BEGIN keeps other writers out instead."""
    worker = open_store(db_path)
    other = sqlite3.connect(db_path, isolation_level=None, timeout=BUSY_TIMEOUT_SECONDS)

    with transaction(worker):
        dry_run(worker)
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            other.execute("BEGIN IMMEDIATE")
        set_dry_run(worker, False)

    assert dry_run(other) is False
    other.close()
    worker.close()
