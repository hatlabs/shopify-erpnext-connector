"""Order reconciliation: divergences found without the `updatedAt` poll.

Run on the hourly full pass, it re-reads from Shopify every order that may
still change or was changed in ERPNext: connector-owned orders with a pending
or failed event or an open Sales Order, orders with an open problem, and
every order created in the last `RECENT_ORDERS`. A state change Shopify did
not signal through `updatedAt` so lands in the ledger, and booking applies
it. ERPNext-first orders re-read are checked against their tag's Sales Order.
It re-reads at most `ORDER_READ_LIMIT` orders per pass, those read by ID
longest ago first, so the rest are read by the next passes; the checks below
cover every one, read or not.

Outside dry-run, which writes no documents, it then checks that every event
the ledger has as applied still has its documents in ERPNext, submitted, and
that the placement's Sales Order and Sales Invoice still carry the totals
booked from Shopify, to the cent. Documents the connector asked the operator
to cancel are not checked: those of an order whose cancellation or edit was
emailed for manual handling, and the Delivery Note of a fulfillment cancelled
in Shopify. And it lists the open Sales Orders carrying
the connector's key: each must belong to an order in the ledger that Shopify
still has.

A Shopify or ERPNext failure ends reconciliation for the pass; problems are
recorded only for what was examined in full. Only reads, besides the ledger.
"""

import logging
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from shopify_erpnext_connector.booking import (
    BOOKED_TOTALS,
    MADE_BY_HAND,
    RECORDED_DOCUMENTS,
    differing_totals,
    document_key,
)
from shopify_erpnext_connector.config import Config
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
    ErpNextError,
)
from shopify_erpnext_connector.intake import (
    CANCELLED_STATE,
    ORDER_GID_PREFIX,
    ORDER_READ_LIMIT,
    Classification,
    CustomerDataWithheld,
    EventStatus,
    Reread,
    Source,
    StoredEvent,
    StoredOrder,
    check_erpnext_first,
    is_later_agreement,
    order_events,
    order_record,
    reread_order,
    stored_order,
)
from shopify_erpnext_connector.problems import (
    Problem,
    ProblemKind,
    open_problems,
    record_check,
)
from shopify_erpnext_connector.shopify import ShopifyClient, ShopifyError
from shopify_erpnext_connector.store import OrderMode, OrderSettings, utc_timestamp

RECENT_ORDERS = timedelta(days=7)
# Names per ERPNext request, keeping the `in` filter's URL short.
CHUNK_SIZE = 100
# Statuses of a Sales Order that has nothing left to deliver or bill.
FINISHED_SALES_ORDER = ["Completed", "Closed"]

_SUBMITTED = 1
_CANCELLED = 2
_SELLING = ("Sales Order", "Sales Invoice")

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Booked:
    """A document booking recorded for an applied event. `key` is None for a
    Delivery Note made by hand, found by its name; `totals` are the booked
    totals of a Sales Order or Sales Invoice, by field."""

    doctype: str
    name: str
    key: str | None
    totals: Mapping[str, Decimal]


def reconcile_orders(
    connection: sqlite3.Connection,
    shopify: ShopifyClient,
    erpnext: ErpNextClient,
    config: Config,
    settings: OrderSettings,
    now: datetime,
) -> None:
    """Re-read the orders that may have changed unseen and check the
    connector's documents in ERPNext; see the module docstring.

    Never raises for Shopify or ERPNext: a failure is logged and ends
    reconciliation until the next full pass.
    """
    if config.orders is None or settings.mode is OrderMode.OFF:
        raise ValueError("reconciliation needs an [orders] section and orders on")
    try:
        _reconcile(connection, shopify, erpnext, config, settings, now)
    except CustomerDataWithheld:
        _log.warning("order reconciliation ended: Shopify withholds customer data")
    except (ShopifyError, ErpNextError) as error:
        _log.warning("order reconciliation ended early: %s", error)


def _reconcile(
    connection: sqlite3.Connection,
    shopify: ShopifyClient,
    erpnext: ErpNextClient,
    config: Config,
    settings: OrderSettings,
    now: datetime,
) -> None:
    dry = settings.mode is OrderMode.DRY_RUN
    open_sales_orders = {} if dry else _open_sales_orders(erpnext)
    candidates = _candidates(connection, now, dry, open_sales_orders.values())
    reread = candidates[:ORDER_READ_LIMIT]
    gone: set[str] = set()
    for order_id in reread:
        if (
            reread_order(connection, shopify, config, settings, order_id, now)
            is Reread.GONE
        ):
            gone.add(order_id)
    check_erpnext_first(connection, erpnext, now)
    if dry:
        _log.info(
            "order reconciliation re-read %d of %d orders",
            len(reread),
            len(candidates),
        )
        return
    owned = [
        order
        for order in (stored_order(connection, order_id) for order_id in candidates)
        if order is not None and order.classification is Classification.CONNECTOR_OWNED
    ]
    _check_documents(connection, erpnext, owned, now)
    _check_sales_orders(connection, open_sales_orders, set(reread), gone, now)
    _log.info(
        "order reconciliation re-read %d of %d orders, checked %d orders'"
        " documents and %d open Sales Orders",
        len(reread),
        len(candidates),
        len(owned),
        len(open_sales_orders),
    )


def _open_sales_orders(erpnext: ErpNextClient) -> dict[str, str | None]:
    """The submitted, unfinished Sales Orders with the connector's key: each
    one's Shopify order ID by its name."""
    rows = erpnext.get_list(
        "Sales Order",
        fields=["name", "shopify_order_id"],
        filters=[
            (CONNECTOR_KEY_FIELD, "is", "set"),
            ("docstatus", "=", _SUBMITTED),
            ("status", "not in", FINISHED_SALES_ORDER),
        ],
    )
    found: dict[str, str | None] = {}
    for row in rows:
        name = row.get("name")
        order_id = row.get("shopify_order_id")
        if not isinstance(name, str) or not isinstance(order_id, str | None):
            raise ErpNextError("Sales Order list: unexpected row")
        found[name] = order_id or None
    return found


def _candidates(
    connection: sqlite3.Connection,
    now: datetime,
    dry: bool,
    open_orders: Collection[str | None],
) -> list[str]:
    """The ledger's orders to re-read, those read longest ago first."""
    rows = connection.execute(
        "SELECT order_id FROM orders o WHERE dry_run = ? AND (created_at >= ?"
        " OR EXISTS (SELECT 1 FROM problems WHERE resolved_at IS NULL"
        "  AND subject IN (o.order_id, ? || o.order_id))"
        " OR (classification = ? AND EXISTS (SELECT 1 FROM order_events e"
        "  WHERE e.order_id = o.order_id AND e.status IN (?, ?))))",
        (
            int(dry),
            utc_timestamp(now - RECENT_ORDERS),
            ORDER_GID_PREFIX,
            Classification.CONNECTOR_OWNED.value,
            EventStatus.PENDING.value,
            EventStatus.FAILED.value,
        ),
    ).fetchall()
    chosen = {order_id for (order_id,) in rows}
    for order_id in {o for o in open_orders if o is not None}:
        order = stored_order(connection, order_id)
        if (
            order is not None
            and order.dry_run == dry
            and order.classification is Classification.CONNECTOR_OWNED
        ):
            chosen.add(order_id)
    # Never read by ID sorts first; ties go by creation.
    rank = {
        order_id: (read_at or "", created_at, order_id)
        for order_id, read_at, created_at in connection.execute(
            "SELECT order_id, read_at, created_at FROM orders WHERE dry_run = ?",
            (int(dry),),
        )
    }
    return sorted(chosen, key=rank.__getitem__)


def _check_documents(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    orders: Sequence[StoredOrder],
    now: datetime,
) -> None:
    """Flag the orders whose booked documents diverged in ERPNext."""
    booked = {order.order_id: _booked(connection, order) for order in orders}
    every = [doc for docs in booked.values() for doc in docs]
    # A document's rows by its key, or by doctype and name if made by hand.
    by_key: dict[str, list[Document]] = {}
    by_name: dict[tuple[str, str], list[Document]] = {}
    for doctype in sorted({doc.doctype for doc in every}):
        of_type = [doc for doc in every if doc.doctype == doctype]
        fields = ["name", "docstatus", CONNECTOR_KEY_FIELD]
        fields += sorted({field for doc in of_type for field in doc.totals})
        keys = [doc.key for doc in of_type if doc.key is not None]
        for row in _rows(erpnext, doctype, fields, CONNECTOR_KEY_FIELD, keys):
            by_key.setdefault(str(row.get(CONNECTOR_KEY_FIELD)), []).append(row)
        names = [doc.name for doc in of_type if doc.key is None]
        for row in _rows(erpnext, doctype, fields, "name", names):
            by_name.setdefault((doctype, str(row.get("name"))), []).append(row)
    found: list[Problem] = []
    for order in orders:
        details = {"Order": order.name}
        for doc in booked[order.order_id]:
            rows = (
                by_name.get((doc.doctype, doc.name), [])
                if doc.key is None
                else by_key.get(doc.key, [])
            )
            divergence = _divergence(doc, rows)
            if divergence is not None:
                details[f"{doc.doctype} {doc.name}"] = divergence
        if len(details) > 1:
            found.append(Problem(ProblemKind.ORDER_DIVERGED, order.order_id, details))
    record_check(
        connection,
        ProblemKind.ORDER_DIVERGED,
        found,
        now,
        checked=set(booked),
    )


def _rows(
    erpnext: ErpNextClient,
    doctype: str,
    fields: Sequence[str],
    by: str,
    values: Sequence[str],
) -> list[Document]:
    unique = sorted(set(values))
    rows: list[Document] = []
    for start in range(0, len(unique), CHUNK_SIZE):
        rows += erpnext.get_list(
            doctype,
            fields=fields,
            filters=[(by, "in", unique[start : start + CHUNK_SIZE])],
        )
    return rows


def _booked(connection: sqlite3.Connection, order: StoredOrder) -> list[_Booked]:
    """The documents the order's applied events were booked with, as the
    order's record names them, less those the connector asked the operator
    to cancel: every document of an order whose cancellation or edit was
    emailed for manual handling, and the Delivery Note of a fulfillment
    cancelled in Shopify."""
    events = order_events(connection, order.order_id)
    if any(e.status is EventStatus.MANUAL and _changes_order(e) for e in events):
        return []
    cancelled = {
        e.source_id
        for e in events
        if e.source is Source.FULFILLMENT and e.state == CANCELLED_STATE
    }
    record = order_record(connection, order.order_id)
    booked: list[_Booked] = []
    for event in events:
        if event.status is not EventStatus.APPLIED or event.source_id in cancelled:
            continue
        entry = next(
            (
                e
                for e in reversed(record)
                if e.action in RECORDED_DOCUMENTS and e.detail.get("event") == event.key
            ),
            None,
        )
        if entry is None:
            continue
        totals = _parse_totals(entry.detail.get(BOOKED_TOTALS))
        for doctype, detail in RECORDED_DOCUMENTS[entry.action]:
            name = entry.detail.get(detail)
            if not isinstance(name, str):
                continue
            by_hand = entry.detail.get(MADE_BY_HAND) is True
            booked.append(
                _Booked(
                    doctype=doctype,
                    name=name,
                    key=None if by_hand else document_key(event.key, doctype),
                    totals=totals if doctype in _SELLING else {},
                )
            )
    return booked


def _changes_order(event: StoredEvent) -> bool:
    """A cancellation, or an agreement after the placement: an edit."""
    return event.source is Source.CANCELLATION or is_later_agreement(event)


def _parse_totals(value: object) -> dict[str, Decimal]:
    if not isinstance(value, dict):
        return {}
    try:
        return {str(field): Decimal(str(amount)) for field, amount in value.items()}
    except InvalidOperation:
        return {}


def _divergence(doc: _Booked, rows: Sequence[Document]) -> str | None:
    if not rows:
        return "missing in ERPNext"
    live = [row for row in rows if row.get("docstatus") != _CANCELLED]
    if not live:
        return "cancelled in ERPNext"
    if len(live) > 1:
        return f"{len(live)} live documents carry its key"
    (found,) = live
    if found.get("docstatus") != _SUBMITTED:
        return "not submitted in ERPNext"
    differing = differing_totals(found, doc.totals)
    if differing:
        return "ERPNext's totals differ from those booked: " + "; ".join(differing)
    return None


def _check_sales_orders(
    connection: sqlite3.Connection,
    open_sales_orders: Mapping[str, str | None],
    reread: Collection[str],
    gone: Collection[str],
    now: datetime,
) -> None:
    """Flag the open Sales Orders whose Shopify order is not the ledger's or
    no longer in Shopify. One whose order was not re-read this pass keeps
    its problem as it was; the problems of the rest resolve."""
    found: list[Problem] = []
    unexamined: set[str] = set()
    for name, order_id in sorted(open_sales_orders.items()):
        order = None if order_id is None else stored_order(connection, order_id)
        details = {"Shopify order ID": order_id or "(none)"}
        if order is None:
            reason = "The connector's ledger holds no such Shopify order"
        elif order.order_id in gone:
            details["Order"] = order.name
            reason = "The Shopify order no longer exists"
        else:
            if order.order_id not in reread:
                unexamined.add(name)
            continue
        details["Reason"] = reason
        found.append(Problem(ProblemKind.ORPHANED_SALES_ORDER, name, details))
    flagged = {
        p.subject
        for p in open_problems(connection)
        if p.kind == ProblemKind.ORPHANED_SALES_ORDER
    }
    record_check(
        connection,
        ProblemKind.ORPHANED_SALES_ORDER,
        found,
        now,
        checked=flagged - unexamined,
    )
