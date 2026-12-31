"""The connector's SQLite store: schema migrations, WAL mode and retention.

Connections run in autocommit mode (`isolation_level=None`); callers group
writes with `transaction`.

Connector timestamps are UTC text from `utc_timestamp`, fixed width so that
text order is time order. The Bin watermark is the exception: it holds
ERPNext's own Bin `modified` value, a naive time in the site's time zone,
written with six fractional digits.

Identifiers are text: Shopify GIDs, Shopify's numeric order IDs and ERPNext
item codes.
"""

import sqlite3
from collections.abc import Generator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

PUSH_HISTORY_RETENTION = timedelta(days=90)
# Raw Shopify order payloads and ERPNext validation messages hold personal
# data; R40 keeps them this long.
ORDER_PAYLOAD_RETENTION = timedelta(days=90)

# Applied in order; the database's `user_version` counts those applied. Never
# edit a released migration: append a new one.
MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE watermark (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        bin_modified TEXT NOT NULL
    );

    CREATE TABLE dirty_items (
        item_code TEXT PRIMARY KEY,
        marked_at TEXT NOT NULL,
        attempts INTEGER NOT NULL DEFAULT 0
    );

    CREATE TABLE bindings (
        variant_id TEXT PRIMARY KEY,
        inventory_item_id TEXT NOT NULL UNIQUE,
        item_code TEXT NOT NULL UNIQUE,
        bound_at TEXT NOT NULL
    );

    CREATE TABLE variant_quantities (
        variant_id TEXT PRIMARY KEY,
        last_read INTEGER,
        last_read_at TEXT,
        last_pushed INTEGER,
        last_pushed_at TEXT
    );

    -- One row per variant: a newer value replaces an unsent one. No idempotency
    -- key: a batch's key lives only in memory for an immediate resend, and a
    -- batch rebuilt after a restart is guarded by `change_from` instead.
    CREATE TABLE pending_pushes (
        variant_id TEXT PRIMARY KEY,
        available INTEGER NOT NULL,
        change_from INTEGER,
        queued_at TEXT NOT NULL
    );

    -- `idempotency_key` is the key of the batch the row was sent in, for diagnosis.
    CREATE TABLE push_history (
        id INTEGER PRIMARY KEY,
        variant_id TEXT NOT NULL,
        available INTEGER NOT NULL,
        change_from INTEGER,
        idempotency_key TEXT NOT NULL,
        attempted_at TEXT NOT NULL,
        outcome TEXT NOT NULL
    );
    CREATE INDEX push_history_attempted_at ON push_history (attempted_at);

    CREATE TABLE problems (
        kind TEXT NOT NULL,
        subject TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        opened_at TEXT NOT NULL,
        resolved_at TEXT,
        email_pending INTEGER NOT NULL CHECK (email_pending IN (0, 1)),
        communication_name TEXT,
        PRIMARY KEY (kind, subject)
    );

    -- The current decision per variant, overwritten; `record` is JSON.
    CREATE TABLE decisions (
        variant_id TEXT PRIMARY KEY,
        decided_at TEXT NOT NULL,
        record TEXT NOT NULL
    );

    CREATE TABLE audit_log (
        id INTEGER PRIMARY KEY,
        recorded_at TEXT NOT NULL,
        operator TEXT NOT NULL,
        action TEXT NOT NULL,
        detail TEXT
    );
    """,
    """
    -- A variant whose SKU changed since it was bound: the item it was bound
    -- to, kept while the change is reported so the variant stays unbound.
    CREATE TABLE sku_changes (
        variant_id TEXT PRIMARY KEY,
        bound_item_code TEXT NOT NULL,
        detected_at TEXT NOT NULL
    );
    """,
    """
    -- The problem's details as a JSON object, rendered into its email.
    ALTER TABLE problems ADD COLUMN details TEXT NOT NULL DEFAULT '{}';
    -- Sends of the current problem version, bounded so that a broken mail
    -- account does not repeat the email every pass.
    ALTER TABLE problems ADD COLUMN email_attempts INTEGER NOT NULL DEFAULT 0;
    ALTER TABLE problems ADD COLUMN last_email_attempt_at TEXT;
    """,
    """
    -- Operator settings. Dry-run starts on, so a fresh install pushes nothing
    -- until an operator turns it off.
    CREATE TABLE settings (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        dry_run INTEGER NOT NULL CHECK (dry_run IN (0, 1))
    );
    INSERT INTO settings (id, dry_run) VALUES (1, 1);
    """,
    """
    -- The SKU an operator accepted for a held change: the next full pass binds
    -- the variant only if its SKU is still this one.
    ALTER TABLE sku_changes ADD COLUMN accepted_sku TEXT;
    """,
    """
    -- Order intake starts off. The cutover is recorded when orders are first
    -- turned on; a dry run's start is its provisional cutover.
    ALTER TABLE settings ADD COLUMN order_mode TEXT NOT NULL DEFAULT 'off'
        CHECK (order_mode IN ('off', 'dry-run', 'on'));
    ALTER TABLE settings ADD COLUMN order_cutover_at TEXT;
    ALTER TABLE settings ADD COLUMN order_dry_run_started_at TEXT;

    -- Shopify's `updatedAt` of the newest order read.
    CREATE TABLE order_watermark (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        updated_at TEXT NOT NULL
    );

    -- `order_id` is Shopify's numeric order ID, as in Sales Orders'
    -- `shopify_order_id`. `updated_at` is the order's `updatedAt` when last
    -- read. Rows written in dry-run are deleted when orders are turned on.
    -- `erpnext_first_check_due` marks an ERPNext-first order recorded since
    -- its tag's Sales Order was last checked; `erpnext_first_tags` counts the
    -- distinct Sales Orders its tags named when last read.
    CREATE TABLE orders (
        order_id TEXT PRIMARY KEY,
        name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        classification TEXT NOT NULL
            CHECK (classification IN
                ('pre-cutover', 'erpnext-first', 'connector-owned')),
        classified_at TEXT NOT NULL,
        dry_run INTEGER NOT NULL CHECK (dry_run IN (0, 1)),
        sales_order TEXT,
        sales_invoice TEXT,
        erpnext_first_check_due INTEGER NOT NULL DEFAULT 0
            CHECK (erpnext_first_check_due IN (0, 1)),
        erpnext_first_tags INTEGER NOT NULL DEFAULT 0
    );

    -- One row per Shopify event, keyed by its source and the source's state
    -- ('' for a source without one). `data` is JSON holding identifiers and
    -- amounts only, never personal data.
    CREATE TABLE order_events (
        source_id TEXT NOT NULL,
        state TEXT NOT NULL,
        order_id TEXT NOT NULL,
        source TEXT NOT NULL
            CHECK (source IN
                ('agreement', 'transaction', 'fulfillment', 'cancellation')),
        kind TEXT NOT NULL,
        stream TEXT NOT NULL CHECK (stream IN ('accounting', 'fulfillment')),
        occurred_at TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        status TEXT NOT NULL
            CHECK (status IN ('pending', 'applied', 'failed', 'skipped', 'manual')),
        data TEXT NOT NULL,
        PRIMARY KEY (source_id, state)
    );
    CREATE INDEX order_events_order ON order_events (order_id, stream);

    -- Raw order reads, deduplicated by content; personal data, purged.
    CREATE TABLE order_payloads (
        id INTEGER PRIMARY KEY,
        order_id TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        digest TEXT NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE (order_id, digest)
    );
    CREATE INDEX order_payloads_fetched_at ON order_payloads (fetched_at);

    -- ERPNext validation messages, which can name customers: purged.
    CREATE TABLE order_messages (
        id INTEGER PRIMARY KEY,
        order_id TEXT NOT NULL,
        source_id TEXT,
        state TEXT,
        recorded_at TEXT NOT NULL,
        message TEXT NOT NULL
    );
    CREATE INDEX order_messages_recorded_at ON order_messages (recorded_at);

    -- The per-order record, append-only and never purged: what was done and
    -- why, as identifiers and decisions. `operator` names who ran a CLI action.
    CREATE TABLE order_records (
        id INTEGER PRIMARY KEY,
        order_id TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        operator TEXT,
        action TEXT NOT NULL,
        detail TEXT NOT NULL
    );
    CREATE INDEX order_records_order ON order_records (order_id);
    """,
    """
    -- A failed event the connector must not retry by itself: retrying could
    -- write a second document. Nothing clears it yet: the operator's
    -- order commands will.
    ALTER TABLE order_events ADD COLUMN halted INTEGER NOT NULL DEFAULT 0
        CHECK (halted IN (0, 1));
    """,
    """
    -- When the order was last read from Shopify by ID, whatever the read
    -- found; NULL until then. Reconciliation re-reads the oldest first.
    ALTER TABLE orders ADD COLUMN read_at TEXT;
    """,
    """
    -- The periods in which the connector owned new orders, from a cutover to
    -- when orders were turned off; `ended_at` is NULL while they are on.
    -- When orders were turned off before this table was not recorded, so such
    -- a period runs to the migration: nothing created while they were on is
    -- left unowned.
    CREATE TABLE order_periods (
        id INTEGER PRIMARY KEY,
        started_at TEXT NOT NULL,
        ended_at TEXT
    );
    INSERT INTO order_periods (started_at, ended_at)
        SELECT order_cutover_at,
            CASE WHEN order_mode = 'on' THEN NULL
                ELSE strftime('%Y-%m-%dT%H:%M:%f', 'now') || '000Z' END
        FROM settings WHERE order_cutover_at IS NOT NULL;
    ALTER TABLE settings DROP COLUMN order_cutover_at;
    """,
    """
    -- Failed and voided payments raise no notice any more, and a stored row
    -- of the kind would not parse.
    DELETE FROM problems WHERE kind = 'order_payment_failed';
    """,
    """
    -- Order edits, refunds, cancellations and cancelled fulfillments raise no
    -- notice any more, and a stored row of these kinds would not parse.
    DELETE FROM problems WHERE kind IN (
        'manual_order_event',
        'pre_cutover_order_event',
        'order_fulfillment_cancelled'
    );
    """,
    """
    -- Each refund of an order as last read, with its transactions' IDs,
    -- kinds and statuses as a JSON list. Event rows are never updated, so a
    -- refund's current state is read from here; each read of the order
    -- refreshes it.
    CREATE TABLE order_refunds (
        refund_id TEXT PRIMARY KEY,
        order_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        transactions TEXT NOT NULL
    );
    CREATE INDEX order_refunds_order ON order_refunds (order_id);

    -- The order as last read, replaced on each read and NULL until the first
    -- read after this migration: its line items' IDs, current and unfulfilled
    -- quantities and its fulfillments' IDs as JSON lists, and its net payment
    -- in shop money.
    ALTER TABLE orders ADD COLUMN line_items TEXT;
    ALTER TABLE orders ADD COLUMN fulfillment_ids TEXT;
    ALTER TABLE orders ADD COLUMN net_payment TEXT;
    """,
    """
    -- A connector-owned order whose Sales Order may need closing: one with
    -- an edit, refund or cancellation recorded, or a fulfillment booked
    -- after its Sales Order was closed. The check after booking clears it.
    ALTER TABLE orders ADD COLUMN close_check_due INTEGER NOT NULL DEFAULT 0
        CHECK (close_check_due IN (0, 1));
    UPDATE orders SET close_check_due = 1
        WHERE classification = 'connector-owned' AND EXISTS (
            SELECT 1 FROM order_events e WHERE e.order_id = orders.order_id
            AND (e.source = 'cancellation'
                OR (e.source = 'agreement' AND e.kind != 'ORDER')
                OR (e.source = 'transaction' AND e.kind = 'REFUND')));
    """,
    """
    -- When refund booking was switched on; NULL while it is off. Edits,
    -- refunds and cancellations of connector-owned orders that occur from it
    -- on wait for booking instead of being left to the operator.
    ALTER TABLE settings ADD COLUMN refund_booking_since TEXT;
    """,
    """
    -- When automatic Work Orders were switched on; NULL while they are off.
    ALTER TABLE settings ADD COLUMN work_orders_since TEXT;
    """,
)

# Every table holding rows of one order, keyed by `order_id`.
_ORDER_TABLES = (
    "order_events",
    "order_payloads",
    "order_messages",
    "order_records",
    "order_refunds",
    "orders",
)

_TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"


class StoreError(Exception):
    """The store cannot be opened or migrated."""


def open_store(path: Path) -> sqlite3.Connection:
    """Open the store file in WAL mode and apply pending migrations."""
    connection = sqlite3.connect(path, isolation_level=None)
    try:
        mode = connection.execute("PRAGMA journal_mode = WAL").fetchone()[0]
        if mode != "wal":
            raise StoreError(f"{path}: cannot enable WAL mode (got {mode!r})")
        # Purged personal data must not linger in freed pages or the backups
        # that copy them.
        connection.execute("PRAGMA secure_delete = ON")
        migrate(connection, MIGRATIONS)
    except BaseException:
        connection.close()
        raise
    return connection


def migrate(connection: sqlite3.Connection, migrations: Sequence[str]) -> None:
    """Apply the migrations past the database's version, each in a transaction."""
    current = connection.execute("PRAGMA user_version").fetchone()[0]
    if current > len(migrations):
        raise StoreError(
            f"database schema version {current} is newer than this connector "
            f"supports ({len(migrations)})"
        )
    for version, script in enumerate(migrations[current:], start=current + 1):
        try:
            connection.executescript(
                f"BEGIN; {script}\n; PRAGMA user_version = {version}; COMMIT;"
            )
        except sqlite3.Error as error:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise StoreError(f"migration {version} failed: {error}") from error


def purge_order_payloads(connection: sqlite3.Connection, now: datetime) -> int:
    """Delete raw order payloads and validation messages past retention.

    Return how many rows went. A row exactly at the cutoff is kept; the
    ledger, the orders and their records are never purged.
    """
    cutoff = utc_timestamp(now - ORDER_PAYLOAD_RETENTION)
    payloads = connection.execute(
        "DELETE FROM order_payloads WHERE fetched_at < ?", (cutoff,)
    ).rowcount
    messages = connection.execute(
        "DELETE FROM order_messages WHERE recorded_at < ?", (cutoff,)
    ).rowcount
    return payloads + messages


@dataclass(frozen=True)
class OrderMessage:
    """ERPNext's own text of a refusal, the event it refused, and how often.
    The text can name customers, so `repr` leaves it out."""

    recorded_at: str
    first_recorded_at: str
    count: int
    source_id: str
    state: str
    message: str = field(repr=False)


def order_messages(
    connection: sqlite3.Connection, order_id: str, now: datetime
) -> list[OrderMessage]:
    """The order's ERPNext messages within retention, newest first.

    A failing event is retried for as long as it fails, so an event's identical
    messages are counted as one, at the time of the last. Only a full pass purges, so
    rows past retention can still be stored.
    """
    rows = connection.execute(
        "SELECT MAX(recorded_at), MIN(recorded_at), COUNT(*), source_id, state,"
        " message FROM order_messages WHERE order_id = ? AND recorded_at >= ?"
        " GROUP BY source_id, state, message"
        " ORDER BY MAX(recorded_at) DESC, MAX(id) DESC",
        (order_id, utc_timestamp(now - ORDER_PAYLOAD_RETENTION)),
    )
    return [OrderMessage(*row) for row in rows]


def purge_push_history(connection: sqlite3.Connection, now: datetime) -> int:
    """Delete push history older than the retention period; return the count.

    A row exactly at the cutoff is kept. Decision records and the audit log
    are never purged.
    """
    cutoff = utc_timestamp(now - PUSH_HISTORY_RETENTION)
    cursor = connection.execute(
        "DELETE FROM push_history WHERE attempted_at < ?", (cutoff,)
    )
    return cursor.rowcount


@contextmanager
def transaction(connection: sqlite3.Connection) -> Generator[None]:
    """Commit the block's writes together, or roll them all back on an error.

    The write lock is taken at the start: a writer on another connection
    committing between this block's reads and its first write would make
    SQLite refuse that write instead of waiting.
    """
    connection.execute("BEGIN IMMEDIATE")
    try:
        yield
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


def dry_run(connection: sqlite3.Connection) -> bool:
    """Whether the worker computes and records without pushing to Shopify."""
    return bool(connection.execute("SELECT dry_run FROM settings").fetchone()[0])


def set_dry_run(connection: sqlite3.Connection, on: bool) -> None:
    connection.execute("UPDATE settings SET dry_run = ?", (int(on),))


class OrderMode(StrEnum):
    OFF = "off"
    DRY_RUN = "dry-run"
    ON = "on"


class OrderPeriod(NamedTuple):
    """A period in which the connector owned new orders; `end` is None while
    it lasts. It holds its start but not its end."""

    start: datetime
    end: datetime | None

    def holds(self, moment: datetime) -> bool:
        return self.start <= moment and (self.end is None or moment < self.end)


@dataclass(frozen=True)
class OrderSettings:
    mode: OrderMode
    periods: tuple[OrderPeriod, ...]
    dry_run_started_at: datetime | None
    refund_booking_since: datetime | None
    work_orders_since: datetime | None

    @property
    def cutover_at(self) -> datetime | None:
        """The latest cutover: the start of the latest period."""
        return self.periods[-1].start if self.periods else None

    @property
    def intake_periods(self) -> tuple[OrderPeriod, ...]:
        """The periods order intake works from: in dry-run, one from the dry
        run's start; with orders off, none."""
        if self.mode is OrderMode.ON:
            return self.periods
        if self.mode is OrderMode.DRY_RUN and self.dry_run_started_at is not None:
            return (OrderPeriod(self.dry_run_started_at, None),)
        return ()


def order_settings(connection: sqlite3.Connection) -> OrderSettings:
    mode, started_at, refunds_since, work_orders_since = connection.execute(
        "SELECT order_mode, order_dry_run_started_at, refund_booking_since,"
        " work_orders_since FROM settings"
    ).fetchone()
    rows = connection.execute(
        "SELECT started_at, ended_at FROM order_periods ORDER BY id"
    )
    return OrderSettings(
        mode=OrderMode(mode),
        periods=tuple(
            OrderPeriod(
                parse_utc_timestamp(start),
                None if end is None else parse_utc_timestamp(end),
            )
            for start, end in rows
        ),
        dry_run_started_at=(
            None if started_at is None else parse_utc_timestamp(started_at)
        ),
        refund_booking_since=(
            None if refunds_since is None else parse_utc_timestamp(refunds_since)
        ),
        work_orders_since=(
            None
            if work_orders_since is None
            else parse_utc_timestamp(work_orders_since)
        ),
    )


def set_order_mode(
    connection: sqlite3.Connection,
    mode: OrderMode,
    now: datetime,
    cutover: datetime | None = None,
) -> None:
    """Set the order mode; call inside the caller's transaction.

    Entering dry-run records its start unless an earlier dry run's is kept.
    Turning orders on for the first time opens the first period at the
    cutover, `cutover` or else `now`, and deletes everything order intake
    wrote in dry-run, its watermark included, so the poll starts again at
    the cutover. Turning them off closes the open period at `now`. Turning
    them on again opens a new period at `cutover`, as a re-cutover after a
    rollback does, or without one reopens the last period, as if orders had
    never been off; orders already read keep their classification and the
    poll its watermark.

    Raises ValueError for dry-run after the cutover, which would re-read
    orders the connector already owns, and for a `cutover` in the future,
    earlier than the latest one, given while orders are on, or given with
    another mode than on.
    """
    current = order_settings(connection)
    latest = current.cutover_at
    stamp = utc_timestamp(now)
    if cutover is not None:
        if mode is not OrderMode.ON:
            raise ValueError("a cutover time can be given only with on")
        if current.mode is OrderMode.ON:
            raise ValueError(
                "orders are already on; turn them off before giving a new cutover"
            )
        if cutover > now:
            raise ValueError("the cutover time is in the future")
        if latest is not None and cutover < latest:
            raise ValueError(
                "the cutover time is earlier than the current cutover at"
                f" {latest.isoformat()}"
            )
    if mode is OrderMode.DRY_RUN:
        if latest is not None:
            raise ValueError("order dry-run is not possible after the cutover")
        connection.execute(
            "UPDATE settings SET order_dry_run_started_at ="
            " coalesce(order_dry_run_started_at, ?)",
            (stamp,),
        )
    if mode is OrderMode.ON and latest is None:
        for table in _ORDER_TABLES:
            connection.execute(
                f"DELETE FROM {table} WHERE order_id IN"
                " (SELECT order_id FROM orders WHERE dry_run = 1)"
            )
        connection.execute("DELETE FROM order_watermark")
        connection.execute("UPDATE settings SET order_dry_run_started_at = NULL")
        _open_period(connection, cutover or now)
    elif mode is OrderMode.ON and current.mode is not OrderMode.ON:
        if cutover is not None:
            _open_period(connection, cutover)
        else:
            connection.execute(
                "UPDATE order_periods SET ended_at = NULL"
                " WHERE id = (SELECT max(id) FROM order_periods)"
            )
    elif mode is not OrderMode.ON and current.mode is OrderMode.ON:
        connection.execute(
            "UPDATE order_periods SET ended_at = ? WHERE ended_at IS NULL", (stamp,)
        )
    connection.execute("UPDATE settings SET order_mode = ?", (mode.value,))


def set_refund_booking(connection: sqlite3.Connection, since: datetime | None) -> None:
    """Switch refund booking on from `since`, or off with None; call inside
    the caller's transaction."""
    connection.execute(
        "UPDATE settings SET refund_booking_since = ?",
        (None if since is None else utc_timestamp(since),),
    )


def set_work_orders(connection: sqlite3.Connection, since: datetime | None) -> None:
    """Switch automatic Work Orders on from `since`, or off with None; call
    inside the caller's transaction."""
    connection.execute(
        "UPDATE settings SET work_orders_since = ?",
        (None if since is None else utc_timestamp(since),),
    )


def _open_period(connection: sqlite3.Connection, start: datetime) -> None:
    connection.execute(
        "INSERT INTO order_periods (started_at) VALUES (?)", (utc_timestamp(start),)
    )


def utc_timestamp(moment: datetime) -> str:
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError("timestamp must be timezone-aware")
    return moment.astimezone(UTC).strftime(_TIMESTAMP_FORMAT)


def parse_utc_timestamp(value: str) -> datetime:
    """The aware datetime `utc_timestamp` wrote as `value`."""
    return datetime.strptime(value, _TIMESTAMP_FORMAT).replace(tzinfo=UTC)
