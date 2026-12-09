"""What the operator's order commands read and change.

An order is named by Shopify's numeric order ID or by its name, such as
`#1001`. The changes run inside the caller's transaction and write the
order's record with the operator's name; the caller writes the audit row.
They resolve the order's problems in that transaction too, since booking's
checks would not resolve them: a halted order is never booked again, and a
skipped event is never booked at all. Accepting an order's documents checks
them as reconciliation does, and resolves its divergence at once.
"""

import sqlite3
from dataclasses import dataclass
from datetime import datetime

from shopify_erpnext_connector.booking import (
    MADE_BY_HAND,
    RECORDED_DOCUMENTS,
    STREAM_FAILURES,
)
from shopify_erpnext_connector.erpnext import ErpNextClient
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
    AcceptRefused,
    StandingDocument,
    acceptance_detail,
    order_divergence,
    standing_documents,
)
from shopify_erpnext_connector.store import utc_timestamp

RERUN_RECORD_ACTION = "rerun"
SKIP_RECORD_ACTION = "skipped"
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
        for doctype, key in RECORDED_DOCUMENTS.get(entry.action, ()):
            name = entry.detail.get(key)
            if isinstance(name, str) and name:
                found.setdefault(
                    (doctype, name),
                    OrderDocument(
                        doctype, name, event if isinstance(event, str) else None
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
    its ID, its GID (an unreadable order) or one of its events' keys (a
    notice)."""
    subjects = [order_id, f"{ORDER_GID_PREFIX}{order_id}"]
    subjects += [event.key for event in order_events(connection, order_id)]
    placeholders = ", ".join("?" * len(subjects))
    rows = connection.execute(
        f"SELECT kind, subject FROM problems WHERE subject IN ({placeholders})"
        " ORDER BY opened_at, kind, subject",
        subjects,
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


def accept_order(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    order: StoredOrder,
    now: datetime,
    operator: str,
) -> list[StandingDocument]:
    """Accept the order's documents as they now stand in ERPNext, name the
    accepted Sales Order and Sales Invoice in its ledger row, and resolve
    its divergence; return what was accepted.

    Raises AcceptRefused if they cannot be accepted, or still diverge once
    accepted, such as an amendment left a draft; and ErpNextError if ERPNext
    cannot be read. Either leaves the record written: the caller rolls back.
    """
    documents = standing_documents(connection, erpnext, order)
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
    divergence = order_divergence(connection, erpnext, order)
    if divergence is not None:
        found = "; ".join(
            f"{document}: {why}"
            for document, why in divergence.details.items()
            if document != "Order"
        )
        raise AcceptRefused(f"the documents would still diverge: {found}")
    _resolve(connection, ProblemKind.ORDER_DIVERGED, order.order_id, now)
    return documents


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
