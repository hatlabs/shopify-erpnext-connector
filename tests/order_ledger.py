"""An order's rows in the store, written directly: an order, its ledger
events and its problems, for tests of the operator's order commands."""

import json
import sqlite3
from datetime import UTC, datetime, timedelta

from erpnext_documents import FakeDocuments

from shopify_erpnext_connector.booking import document_key
from shopify_erpnext_connector.erpnext import CONNECTOR_KEY_FIELD, Document
from shopify_erpnext_connector.intake import EventStatus, append_record
from shopify_erpnext_connector.problems import Problem, ProblemKind, record_found
from shopify_erpnext_connector.store import transaction, utc_timestamp

# When the seeded rows were written; tests compare no times against it.
NOW = datetime(2026, 11, 20, 10, 0, tzinfo=UTC)
SECOND = timedelta(seconds=1)
ORDER_ID = "5000001001"
ORDER_NAME = "#1001"
OTHER_ORDER_ID = "5000001002"
PLACEMENT = "gid://shopify/OrderAgreement/1"
PAYMENT = "gid://shopify/OrderTransaction/2"
LATER_PAYMENT = "gid://shopify/OrderTransaction/3"
FULFILLMENT = "gid://shopify/Fulfillment/4"


def add_order(
    store: sqlite3.Connection,
    order_id: str = ORDER_ID,
    name: str = ORDER_NAME,
    *,
    sales_order: str | None = None,
    sales_invoice: str | None = None,
    classification: str = "connector-owned",
    dry_run: bool = False,
) -> None:
    stamp = utc_timestamp(NOW - 10 * SECOND)
    store.execute(
        "INSERT INTO orders (order_id, name, created_at, updated_at, classification,"
        " classified_at, dry_run, sales_order, sales_invoice)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            order_id,
            name,
            stamp,
            stamp,
            classification,
            stamp,
            int(dry_run),
            sales_order,
            sales_invoice,
        ),
    )


def add_event(
    store: sqlite3.Connection,
    source_id: str,
    *,
    order_id: str = ORDER_ID,
    state: str = "",
    source: str = "transaction",
    kind: str = "SALE",
    stream: str = "accounting",
    status: EventStatus = EventStatus.PENDING,
    halted: bool = False,
    at: int = 0,
    refund: str | None = None,
) -> None:
    """An event; one with a `refund` carries that refund's ID, as a refund
    agreement or refund payment does."""
    data = {} if refund is None else {"refund": refund}
    store.execute(
        "INSERT INTO order_events (source_id, state, order_id, source, kind, stream,"
        " occurred_at, recorded_at, status, data, halted)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            source_id,
            state,
            order_id,
            source,
            kind,
            stream,
            utc_timestamp(NOW - 10 * SECOND + at * SECOND),
            utc_timestamp(NOW),
            status.value,
            json.dumps(data),
            int(halted),
        ),
    )


def add_placement(
    store: sqlite3.Connection, status: EventStatus = EventStatus.APPLIED
) -> None:
    add_event(store, PLACEMENT, source="agreement", kind="ORDER", status=status)


def add_message(
    store: sqlite3.Connection,
    message: str,
    recorded_at: datetime,
    *,
    order_id: str = ORDER_ID,
    source_id: str = PAYMENT,
    state: str = "",
) -> None:
    """An ERPNext refusal text as booking stores it."""
    store.execute(
        "INSERT INTO order_messages (order_id, source_id, state, recorded_at,"
        " message) VALUES (?, ?, ?, ?, ?)",
        (order_id, source_id, state, utc_timestamp(recorded_at), message),
    )


def open_problem(
    store: sqlite3.Connection,
    kind: ProblemKind,
    subject: str = ORDER_ID,
    now: datetime = NOW,
) -> None:
    with transaction(store):
        record_found(store, [Problem(kind, subject, {"Order": ORDER_NAME})], now)


BOOKED_TOTALS = {"grand_total": "46.00"}


def add_amended_invoice(
    store: sqlite3.Connection, documents: FakeDocuments, now: datetime = NOW
) -> None:
    """Order #1001 booked as SO-0001 and SI-0001; its invoice since cancelled
    and amended as SI-0001-1 with another total, its divergence open."""
    add_order(store, sales_order="SO-0001", sales_invoice="SI-0001")
    add_placement(store)
    append_record(
        store,
        ORDER_ID,
        NOW,
        "booked",
        {
            "event": PLACEMENT,
            "sales order": "SO-0001",
            "sales invoice": "SI-0001",
            "totals": BOOKED_TOTALS,
        },
    )

    def booked(doctype: str, name: str, docstatus: int) -> Document:
        return {
            "name": name,
            "docstatus": docstatus,
            CONNECTOR_KEY_FIELD: document_key(PLACEMENT, doctype),
            "grand_total": 46.0,
        }

    documents.docs = {
        "Sales Order": [booked("Sales Order", "SO-0001", 1)],
        "Sales Invoice": [
            booked("Sales Invoice", "SI-0001", 2),
            {
                "name": "SI-0001-1",
                "docstatus": 1,
                "amended_from": "SI-0001",
                "grand_total": 50.0,
            },
        ],
    }
    open_problem(store, ProblemKind.ORDER_DIVERGED, now=now)
