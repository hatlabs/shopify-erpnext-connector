"""What the operator's order commands read and change.

An order is named by Shopify's numeric order ID or by its name, such as
`#1001`. The changes run inside the caller's transaction and write the
order's record with the operator's name; the caller writes the audit row.
They resolve the order's problems in that transaction too, since booking's
checks would not resolve them: a halted order is never booked again, and a
skipped event is never booked at all. Accepting an order's documents
records what the caller read from ERPNext (`standing_documents`), outside
the transaction, and resolves its divergence at once.
"""

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from shopify_erpnext_connector.booking import (
    MADE_BY_HAND,
    RECORDED_DOCUMENTS,
    STREAM_FAILURES,
)
from shopify_erpnext_connector.intake import (
    ORDER_GID_PREFIX,
    ORDER_REASON,
    EventStatus,
    Source,
    StoredEvent,
    StoredOrder,
    append_record,
    order_events,
    order_record,
    stored_order,
)
from shopify_erpnext_connector.problems import (
    ProblemKind,
    StoredProblem,
    get_problem,
)
from shopify_erpnext_connector.reconcile import (
    ACCEPTED_RECORD_ACTION,
    StandingDocument,
    acceptance_detail,
)
from shopify_erpnext_connector.store import set_refund_booking, utc_timestamp

RERUN_RECORD_ACTION = "rerun"
SKIP_RECORD_ACTION = "skipped"
# Intake's record entry of events left to the operator.
MANUAL_RECORD_ACTION = "manual"
_OPEN_STATUSES = (EventStatus.PENDING.value, EventStatus.FAILED.value)
# The order's ledger column naming each document later bookings use.
_LEDGER_COLUMNS = {"Sales Order": "sales_order", "Sales Invoice": "sales_invoice"}


@dataclass(frozen=True)
class LedgerEvent:
    event: StoredEvent
    halted: bool


@dataclass(frozen=True)
class OrderDocument:
    """An ERPNext document the connector wrote for the order, and the event
    it was written for; None for one only the order's row names."""

    doctype: str
    name: str
    event: str | None


@dataclass(frozen=True)
class Rerun:
    """The event keys a re-run un-halted, and those it set back to pending."""

    unhalted: tuple[str, ...]
    reset: tuple[str, ...]


def find_order(connection: sqlite3.Connection, reference: str) -> StoredOrder | None:
    """The order whose ID or name is `reference`."""
    row = connection.execute(
        "SELECT order_id FROM orders WHERE order_id = ? OR name = ?",
        (reference, reference),
    ).fetchone()
    return None if row is None else stored_order(connection, row[0])


def sales_invoice(connection: sqlite3.Connection, order_id: str) -> str | None:
    row = connection.execute(
        "SELECT sales_invoice FROM orders WHERE order_id = ?", (order_id,)
    ).fetchone()
    return None if row is None else row[0]


def ledger(connection: sqlite3.Connection, order_id: str) -> list[LedgerEvent]:
    """The order's events in `order_events`'s order, with their halts."""
    halted = set(
        connection.execute(
            "SELECT source_id, state FROM order_events"
            " WHERE order_id = ? AND halted = 1",
            (order_id,),
        ).fetchall()
    )
    return [
        LedgerEvent(event, (event.source_id, event.state) in halted)
        for event in order_events(connection, order_id)
    ]


def order_documents(
    connection: sqlite3.Connection, order_id: str
) -> list[OrderDocument]:
    """The documents booking's record entries name, then any the order's row
    names that no entry does."""
    found: dict[tuple[str, str], OrderDocument] = {}
    for entry in order_record(connection, order_id):
        if entry.detail.get(MADE_BY_HAND):
            continue
        event = entry.detail.get("event")
        for recorded in RECORDED_DOCUMENTS.get(entry.action, ()):
            name = entry.detail.get(recorded.detail)
            if isinstance(name, str) and name:
                found.setdefault(
                    (recorded.doctype, name),
                    OrderDocument(
                        recorded.doctype,
                        name,
                        event if isinstance(event, str) else None,
                    ),
                )
    order = stored_order(connection, order_id)
    for doctype, name in (
        ("Sales Order", None if order is None else order.sales_order),
        ("Sales Invoice", sales_invoice(connection, order_id)),
    ):
        if name is not None:
            found.setdefault((doctype, name), OrderDocument(doctype, name, None))
    return list(found.values())


def order_problems(
    connection: sqlite3.Connection, order_id: str
) -> list[StoredProblem]:
    """Every problem, open or resolved, of the order: those whose subject is
    its ID or its GID (an unreadable order)."""
    rows = connection.execute(
        "SELECT kind, subject FROM problems WHERE subject IN (?, ?)"
        " ORDER BY opened_at, kind, subject",
        (order_id, f"{ORDER_GID_PREFIX}{order_id}"),
    ).fetchall()
    found = (
        get_problem(connection, ProblemKind(kind), subject) for kind, subject in rows
    )
    return [problem for problem in found if problem is not None]


def rerun_order(
    connection: sqlite3.Connection,
    order_id: str,
    now: datetime,
    operator: str,
    *,
    dry: bool,
) -> Rerun:
    """Let booking try the order's failed events again.

    Halts are cleared and the halt's problem resolved; the events stay
    failed, which booking retries. In dry-run, which never retries a
    stream with a failed event, failed events go back to pending.
    """
    events = ledger(connection, order_id)
    unhalted = tuple(e.event.key for e in events if e.halted)
    reset = (
        tuple(e.event.key for e in events if e.event.status is EventStatus.FAILED)
        if dry
        else ()
    )
    connection.execute(
        "UPDATE order_events SET halted = 0 WHERE order_id = ?", (order_id,)
    )
    if dry:
        connection.execute(
            "UPDATE order_events SET status = ? WHERE order_id = ? AND status = ?",
            (EventStatus.PENDING.value, order_id, EventStatus.FAILED.value),
        )
    _resolve(connection, ProblemKind.ORDER_EVENT_HALTED, order_id, now)
    append_record(
        connection,
        order_id,
        now,
        RERUN_RECORD_ACTION,
        {"unhalted": list(unhalted), "reset": list(reset)},
        operator=operator,
    )
    return Rerun(unhalted, reset)


def skip_event(
    connection: sqlite3.Connection,
    order_id: str,
    event: StoredEvent,
    reason: str,
    now: datetime,
    operator: str,
) -> tuple[str, ...]:
    """Mark a failed event skipped; return the keys of the events skipped.

    Skipping the placement skips every open event of the order too: none
    can be booked without the connector's Sales Order, and booking skips
    those recorded later. The failures of a
    stream left with no failed event are resolved, and the halt's problem
    once no event is halted.
    """
    skipped = [event]
    if _is_placement(event):
        skipped += [
            e
            for e in order_events(connection, order_id)
            if e.key != event.key
            and e.status in (EventStatus.PENDING, EventStatus.FAILED)
        ]
    for e in skipped:
        connection.execute(
            "UPDATE order_events SET status = ?, halted = 0"
            " WHERE source_id = ? AND state = ?",
            (EventStatus.SKIPPED.value, e.source_id, e.state),
        )
    _resolve_settled(connection, order_id, now)
    keys = tuple(e.key for e in skipped)
    append_record(
        connection,
        order_id,
        now,
        SKIP_RECORD_ACTION,
        {"event": event.key, "reason": reason, "skipped": list(keys)},
        operator=operator,
    )
    return keys


def switch_refund_booking_off(
    connection: sqlite3.Connection, now: datetime, operator: str
) -> tuple[str, ...]:
    """Switch refund booking off and record as manual the open events of
    each refund waiting for booking, one with an open agreement, so that no
    refund is booked partly; return their keys. Other events keep their
    status. Failures and halts left without a failed or halted event are
    resolved, as a skip resolves them."""
    set_refund_booking(connection, None)
    rows = connection.execute(
        "SELECT order_id, source_id, state FROM order_events e"
        " WHERE status IN (?, ?) AND json_extract(data, '$.refund') IN ("
        "  SELECT json_extract(data, '$.refund') FROM order_events"
        "  WHERE source = ? AND status IN (?, ?)"
        "  AND json_extract(data, '$.refund') IS NOT NULL)"
        " ORDER BY order_id, occurred_at, source_id, state",
        (*_OPEN_STATUSES, Source.AGREEMENT.value, *_OPEN_STATUSES),
    ).fetchall()
    keys: dict[str, list[str]] = {}
    for order_id, source_id, state in rows:
        connection.execute(
            "UPDATE order_events SET status = ?, halted = 0"
            " WHERE source_id = ? AND state = ?",
            (EventStatus.MANUAL.value, source_id, state),
        )
        keys.setdefault(order_id, []).append(
            f"{source_id}#{state}" if state else source_id
        )
    for order_id, manual in keys.items():
        _resolve_settled(connection, order_id, now)
        append_record(
            connection,
            order_id,
            now,
            MANUAL_RECORD_ACTION,
            {"events": manual},
            operator=operator,
        )
    return tuple(key for manual in keys.values() for key in manual)


def _resolve_settled(
    connection: sqlite3.Connection, order_id: str, now: datetime
) -> None:
    """Resolve the order's stream failures left without a failed event, and
    its halt once no event is halted."""
    remaining = ledger(connection, order_id)
    for stream, kinds in STREAM_FAILURES.items():
        if not any(
            e.event.stream is stream and e.event.status is EventStatus.FAILED
            for e in remaining
        ):
            for kind in kinds:
                _resolve(connection, kind, order_id, now)
    if not any(e.halted for e in remaining):
        _resolve(connection, ProblemKind.ORDER_EVENT_HALTED, order_id, now)


def accept_order(
    connection: sqlite3.Connection,
    order: StoredOrder,
    documents: Sequence[StandingDocument],
    now: datetime,
    operator: str,
) -> None:
    """Accept the order's `documents` as `standing_documents` read them, name
    the accepted Sales Order and Sales Invoice in its ledger row, and
    resolve its divergence."""
    append_record(
        connection,
        order.order_id,
        now,
        ACCEPTED_RECORD_ACTION,
        acceptance_detail(documents),
        operator=operator,
    )
    # Later payments and deliveries are booked against the ledger's names.
    for doc in documents:
        column = _LEDGER_COLUMNS.get(doc.doctype)
        if column is not None and doc.name is not None:
            connection.execute(
                f"UPDATE orders SET {column} = ? WHERE order_id = ?",
                (doc.name, order.order_id),
            )
    _resolve(connection, ProblemKind.ORDER_DIVERGED, order.order_id, now)


def _is_placement(event: StoredEvent) -> bool:
    return event.source is Source.AGREEMENT and event.kind == ORDER_REASON


def _resolve(
    connection: sqlite3.Connection, kind: ProblemKind, order_id: str, now: datetime
) -> None:
    """Resolve the order's open problem of `kind`, as `record_check` would,
    inside the caller's transaction."""
    connection.execute(
        "UPDATE problems SET resolved_at = ?, email_pending = 0"
        " WHERE kind = ? AND subject = ? AND resolved_at IS NULL",
        (utc_timestamp(now), kind.value, order_id),
    )
