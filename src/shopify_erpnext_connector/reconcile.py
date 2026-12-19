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
booked from Shopify, to the cent. Documents meant to be cancelled are not
checked: those of an order whose cancellation or edit was recorded as manual
or skipped, which the operator corrects by hand (a refund whose payments all
failed aside: it changed nothing), and the Delivery Note of a fulfillment
cancelled in Shopify, which booking cancels if it is the connector's. An
order with a booked edit, refund or cancellation whose documents are as
booked is also compared with Shopify (`_against_shopify`). And it
lists the open Sales Orders carrying the connector's key: each must belong to
an order in the ledger that Shopify still has.

An operator who corrected an order's documents on purpose accepts their
state (`standing_documents`): the order's record then names, for each
document booked, the live document that stands for it, found by its key or
name or through its amendments, with its totals, or that none does. An
accepted invoice other than the one booked needs each payment booked for the
order allocated to it, and an accepted credit note other than the one booked
each refund payment booked from it.
Reconciliation checks an accepted document by that name against the
accepted totals, and no longer checks one accepted as gone.

A Shopify or ERPNext failure ends reconciliation for the pass; problems are
recorded only for what was examined in full. Only reads, besides the ledger.
"""

import logging
import sqlite3
import time
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

from shopify_erpnext_connector.booking import (
    BILLED_BY,
    BOOKED_TOTALS,
    CENT,
    CREDIT_NOTE,
    CREDIT_NOTES,
    CREDITED_RECORD_ACTION,
    MADE_BY_HAND,
    PAID_BACK,
    PLACED_LINE_ITEMS,
    RECORDED_DOCUMENTS,
    REFUNDED_RECORD_ACTION,
    RETURNED_UNITS,
    UNITS_ADDED_RECORD_ACTION,
    cents,
    credit_note_key,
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
    ACCEPTED_RECORD_ACTION,
    CANCELLED_STATE,
    ORDER_GID_PREFIX,
    ORDER_READ_LIMIT,
    Classification,
    CustomerDataWithheld,
    EventStatus,
    LineItem,
    RecordEntry,
    Reread,
    Source,
    StoredEvent,
    StoredOrder,
    Stream,
    check_erpnext_first,
    is_later_agreement,
    is_order_change,
    order_events,
    order_record,
    order_refunds,
    payments_all_failed,
    reread_order,
    sale_amount,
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

# How many amendments deep the document standing for a cancelled one is looked
# for.
MAX_AMENDMENTS = 10

_SUBMITTED = 1
_CANCELLED = 2
_SELLING = ("Sales Order", "Sales Invoice")
_SALES_INVOICE = "Sales Invoice"
_PAYMENT_ENTRY = "Payment Entry"
_AMENDED_FROM = "amended_from"
_SALES_ORDER = "Sales Order"
# The fields summed against Shopify's figures, by doctype.
_SUMMED = {_SALES_INVOICE: ("grand_total",), _PAYMENT_ENTRY: ("paid_amount",)}
# A credit note's returned units are (item code, units) pairs.
_PAIR = 2
# The detail of a refund payment's record entry naming its credit note.
_CREDIT_NOTE_DETAIL = "credit note"

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Booked:
    """A document booking recorded for an applied event, as reconciliation
    compares it. `booked` is the name booking recorded; `name` is the one
    compared: another if the operator accepted another, None if the operator
    accepted that none stands for it. `key` is None for a document found by
    its name: a Delivery Note made by hand, or an accepted document.
    `totals` are a Sales Order's or Sales Invoice's totals by field, as
    booked or as accepted. `kind` tells a credit note from the order's
    invoices, as `RecordedDocument.kind` does; `against` are the booked
    names of the credit notes a refund Payment Entry pays back from."""

    doctype: str
    kind: str
    booked: str
    name: str | None
    key: str | None
    totals: Mapping[str, Decimal]
    against: tuple[str, ...] = ()
    accepted: bool = False


@dataclass(frozen=True)
class StandingDocument:
    """What stands in ERPNext for the document booked as `booked`: the live
    document `name` with its totals, or None if none does. `kind` is what
    the document is to the order, as `RecordedDocument.kind` names it."""

    doctype: str
    booked: str
    name: str | None
    totals: Mapping[str, Decimal]
    kind: str


class AcceptRefused(Exception):
    """The order's documents cannot be accepted as they stand in ERPNext."""


class ReadDeadlinePassed(Exception):
    """Reading the order's documents from ERPNext took past its deadline."""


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
    accepted = (
        [] if dry else _accepted_unfinished(connection, erpnext, open_sales_orders)
    )
    candidates = _candidates(
        connection, now, dry, [*open_sales_orders.values(), *accepted]
    )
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


def _accepted_unfinished(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    keyed: Collection[str],
) -> list[str]:
    """The orders with an acceptance whose ledger Sales Order, not among the
    `keyed` open ones, is not found submitted and finished in ERPNext. An
    accepted amendment need not carry the key, so the list of keyed open
    Sales Orders misses it; one cancelled or gone stays a candidate."""
    ledger = dict(
        connection.execute(
            "SELECT sales_order, order_id FROM orders o WHERE dry_run = 0"
            " AND classification = ? AND sales_order IS NOT NULL"
            " AND EXISTS (SELECT 1 FROM order_records r"
            "  WHERE r.order_id = o.order_id AND r.action = ?)",
            (Classification.CONNECTOR_OWNED.value, ACCEPTED_RECORD_ACTION),
        ).fetchall()
    )
    names = [name for name in ledger if name not in keyed]
    rows = _rows(erpnext, "Sales Order", ["name", "docstatus", "status"], "name", names)
    finished = {
        row.get("name")
        for row in rows
        if row.get("docstatus") == _SUBMITTED
        and row.get("status") in FINISHED_SALES_ORDER
    }
    return [ledger[name] for name in names if name not in finished]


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
    """Flag the orders whose booked documents diverged in ERPNext. An
    order whose comparison with Shopify waits for an event keeps its
    problem, which may have come from that comparison."""
    found, deferred = _divergences(connection, erpnext, orders)
    record_check(
        connection,
        ProblemKind.ORDER_DIVERGED,
        found,
        now,
        checked={order.order_id for order in orders} - deferred,
    )


def _divergences(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    orders: Sequence[StoredOrder],
) -> tuple[list[Problem], set[str]]:
    """The orders that diverged, and those without a divergence in ERPNext
    whose comparison with Shopify was deferred."""
    recorded = {order.order_id: _booked(connection, order) for order in orders}
    booked = {
        order_id: [d for d in docs if d.name is not None]
        for order_id, docs in recorded.items()
    }
    every = [doc for docs in booked.values() for doc in docs]
    # A document's rows by its key, or by doctype and name if made by hand.
    by_key: dict[str, list[Document]] = {}
    by_name: dict[tuple[str, str], list[Document]] = {}
    for doctype in sorted({doc.doctype for doc in every}):
        of_type = [doc for doc in every if doc.doctype == doctype]
        fields = ["name", "docstatus", CONNECTOR_KEY_FIELD]
        fields += sorted(
            {field for doc in of_type for field in doc.totals}
            | set(_SUMMED.get(doctype, ()))
        )
        keys = [doc.key for doc in of_type if doc.key is not None]
        for row in _rows(erpnext, doctype, fields, CONNECTOR_KEY_FIELD, keys):
            by_key.setdefault(str(row.get(CONNECTOR_KEY_FIELD)), []).append(row)
        names = [doc.name for doc in of_type if doc.key is None and doc.name]
        for row in _rows(erpnext, doctype, fields, "name", names):
            by_name.setdefault((doctype, str(row.get("name"))), []).append(row)
    found: list[Problem] = []
    deferred: set[str] = set()
    for order in orders:
        details = {"Order": order.name}
        live: list[tuple[_Booked, Document]] = []
        for doc in booked[order.order_id]:
            rows = (
                by_name.get((doc.doctype, doc.name), [])
                if doc.key is None
                else by_key.get(doc.key, [])
            )
            divergence = _divergence(doc, rows)
            if divergence is not None:
                details[f"{doc.doctype} {doc.name}"] = divergence
            else:
                submitted = [r for r in rows if r.get("docstatus") == _SUBMITTED]
                live += [(doc, row) for row in submitted]
        docs = recorded[order.order_id]
        if len(details) == 1 and docs and not any(doc.accepted for doc in docs):
            against = _against_shopify(connection, erpnext, order, live)
            if against is None:
                deferred.add(order.order_id)
            else:
                details |= against
        if len(details) > 1:
            found.append(Problem(ProblemKind.ORDER_DIVERGED, order.order_id, details))
    return found, deferred


def _against_shopify(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    order: StoredOrder,
    live: Sequence[tuple[_Booked, Document]],
) -> dict[str, str] | None:
    """How the order's documents, each found `live` as booked, differ from
    what Shopify last showed of an order with an edit, refund or
    cancellation booked: its invoices less its credit notes from its
    agreements' sales, its payments less its refund payments from its net
    payment, each within a cent per agreement, and its Sales Order's
    quantities from each line's current quantity and the units its credit
    notes return, which stay on the billed Sales Order. A refund that paid
    back cash is counted at that cash, which its credit note follows, not at
    its sales. Nothing is compared, and None returned, while an accounting
    event of the order is not applied: Shopify then shows what is not booked
    yet."""
    accounting = [
        e
        for e in order_events(connection, order.order_id)
        if e.stream is Stream.ACCOUNTING
    ]
    if any(e.status is not EventStatus.APPLIED for e in accounting):
        return None
    if (
        order.net_payment is None
        or order.line_items is None
        or not any(is_order_change(e) for e in accounting)
    ):
        return {}
    agreements = [e for e in accounting if e.source is Source.AGREEMENT]
    sold = {e.key: _sales(e) for e in agreements}
    record = order_record(connection, order.order_id)
    credited = [e.detail for e in record if e.action == CREDITED_RECORD_ACTION]
    placed = next(
        (e.detail.get(PLACED_LINE_ITEMS) for e in record if e.action == "booked"),
        None,
    )
    if any(total is None for total in sold.values()) or not isinstance(placed, dict):
        return {}
    for entry in record:
        added = entry.detail.get(PLACED_LINE_ITEMS)
        if entry.action == UNITS_ADDED_RECORD_ACTION and isinstance(added, dict):
            placed = placed | added
    sales = sum((total or Decimal(0) for total in sold.values()), Decimal(0))
    tolerance = CENT * len(agreements)
    found: dict[str, str] = {}
    invoiced = sum(
        (
            _amount(row, "grand_total")
            for doc, row in live
            if doc.doctype == _SALES_INVOICE
        ),
        Decimal(0),
    )
    beyond = sum(
        (_beyond_sales(entry, agreements, sold) for entry in credited), Decimal(0)
    )
    if abs(invoiced - sales - beyond) > tolerance:
        found["Invoices"] = (
            f"ERPNext's invoices less credit notes total {invoiced:.2f},"
            f" Shopify's sales {sales:.2f}"
            + (
                f", {sales + beyond:.2f} counting each refund at the cash it paid back"
                if beyond
                else ""
            )
        )
    paid = sum(
        (
            # A refund payment, which pays back from a credit note, counts negative.
            _amount(row, "paid_amount") * (-1 if doc.against else 1)
            for doc, row in live
            if doc.doctype == _PAYMENT_ENTRY
        ),
        Decimal(0),
    )
    if abs(paid - order.net_payment) > tolerance:
        found["Payments"] = (
            f"ERPNext's payments less refund payments total {paid:.2f},"
            f" Shopify's net payment {order.net_payment:.2f}"
        )
    sales_order = next((doc for doc, _ in live if doc.kind == _SALES_ORDER), None)
    if sales_order is not None and sales_order.name is not None:
        differing = _quantities_differ(
            erpnext.get_doc(_SALES_ORDER, sales_order.name),
            _expected_units(order.line_items, placed, credited),
        )
        if differing:
            found[f"Sales Order {sales_order.name} quantities"] = "; ".join(differing)
    return found


def _sales(event: StoredEvent) -> Decimal | None:
    """The total of the agreement's sales; None if one cannot be read."""
    sales = event.data.get("sales")
    if not isinstance(sales, list):
        return None
    amounts = [sale_amount(sale) if isinstance(sale, dict) else None for sale in sales]
    if any(amount is None for amount in amounts):
        return None
    return sum((amount or Decimal(0) for amount in amounts), Decimal(0))


def _beyond_sales(
    entry: Mapping[str, object],
    agreements: Sequence[StoredEvent],
    sold: Mapping[str, Decimal | None],
) -> Decimal:
    """How far the credit note of a refund that paid back cash, totalling
    that cash, is from the sales of every agreement of its refund."""
    cash, refund = entry.get(PAID_BACK), entry.get("refund")
    if not isinstance(cash, str) or not isinstance(refund, str):
        return Decimal(0)
    refund_sales = sum(
        (
            sold[e.key] or Decimal(0)
            for e in agreements
            if e.data.get("refund") == refund
        ),
        Decimal(0),
    )
    return -Decimal(cash) - refund_sales


def _expected_units(
    lines: Sequence[LineItem],
    placed: Mapping[object, object],
    credited: Sequence[Mapping[str, object]],
) -> dict[str, Decimal]:
    """The units of each item the billed Sales Order should hold: those
    Shopify still shows on the order's lines and those its credit notes
    return."""
    units: dict[str, Decimal] = {}
    for line in lines:
        code = placed.get(line.line_item_id)
        if isinstance(code, str):
            units[code] = units.get(code, Decimal(0)) + line.current_quantity
    for entry in credited:
        returned = entry.get(RETURNED_UNITS)
        for pair in returned if isinstance(returned, list) else []:
            if isinstance(pair, list) and len(pair) == _PAIR:
                code, qty = pair
                if isinstance(code, str) and isinstance(qty, int):
                    units[code] = units.get(code, Decimal(0)) + qty
    return units


def _quantities_differ(
    sales_order: Document, expected: Mapping[str, Decimal]
) -> list[str]:
    """Each item whose units on the Sales Order are not `expected`."""
    rows = sales_order.get("items")
    held: dict[str, Decimal] = {}
    for row in rows if isinstance(rows, list) else []:
        code = row.get("item_code") if isinstance(row, dict) else None
        if isinstance(code, str):
            held[code] = held.get(code, Decimal(0)) + _amount(row, "qty")
    return [
        f"Item {code}: {_units(held.get(code, Decimal(0)))} on the Sales Order,"
        f" {_units(expected.get(code, Decimal(0)))} in Shopify and its credit notes"
        for code in sorted(held.keys() | expected.keys())
        if held.get(code, Decimal(0)) != expected.get(code, Decimal(0))
    ]


def _amount(row: Mapping[str, object], field: str) -> Decimal:
    amount = cents(row.get(field))
    if amount is None:
        raise ErpNextError(f"ERPNext's {field} is no number")
    return amount


def _units(quantity: Decimal) -> str:
    return f"{quantity.normalize():f}"


def standing_documents(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    order: StoredOrder,
    deadline: float,
) -> list[StandingDocument]:
    """What now stands in ERPNext for each document reconciliation checks for
    the order: the one live document carrying its key, or by its name; else
    the live document whose amendments lead back to it; else none. One
    accepted before as gone stays gone. Reads ERPNext only before
    `deadline`, a `time.monotonic` value.

    Raises AcceptRefused when more than one live document could stand for
    one, none stands for a Sales Order, Sales Invoice or Payment Entry, or
    one is not submitted, so reconciliation would find the order still
    diverged as accepted; and when an invoice or credit note standing is
    not the one booked and a Payment Entry standing is not allocated where
    it must be, which would leave the payment off it: a payment of the
    order to one of the order's invoices as they stand, a refund payment
    to each credit note it pays back from. ErpNextError when ERPNext cannot
    be read; and ReadDeadlinePassed once the deadline has passed.
    """
    booked = _booked(connection, order)
    standing = [_standing(erpnext, doc, deadline) for doc in booked]
    pairs = list(zip(booked, standing, strict=True))
    moved = {
        (doc.kind, doc.booked): found.name
        for doc, found in pairs
        if doc.doctype == _SALES_INVOICE and found.name != doc.booked
    }
    # A payment of the order may pay any of its invoices as they stand.
    invoices = [
        found.name
        for doc, found in pairs
        if doc.kind == _SALES_INVOICE and found.name is not None
    ]
    if not any(kind == _SALES_INVOICE for kind, _ in moved):
        invoices = []
    for doc, found in pairs:
        if doc.doctype != _PAYMENT_ENTRY:
            continue
        if not doc.against:
            _check_payment(erpnext, _label(doc), found, invoices, deadline)
            continue
        # A refund payment must pay each credit note it paid as it stands.
        notes = [
            [name]
            for note in doc.against
            if (name := moved.get((CREDIT_NOTE, note))) is not None
        ]
        for paid in notes or [[]]:
            _check_payment(erpnext, _label(doc), found, paid, deadline)
    return standing


def acceptance_detail(documents: Sequence[StandingDocument]) -> dict[str, object]:
    """The order record detail accepting `documents` as they stand."""
    return {
        "documents": [
            {
                "doctype": doc.doctype,
                "kind": doc.kind,
                "booked": doc.booked,
                "accepted": doc.name,
                "totals": {field: str(value) for field, value in doc.totals.items()},
            }
            for doc in documents
        ]
    }


def _label(doc: _Booked) -> str:
    return f"{doc.doctype} {doc.booked if doc.name is None else doc.name}"


def _standing(
    erpnext: ErpNextClient, doc: _Booked, deadline: float
) -> StandingDocument:
    label = _label(doc)
    found = (
        None if doc.name is None else _live_for(erpnext, doc, doc.name, label, deadline)
    )
    if found is None:
        # Later bookings pay and deliver against the Sales Order and Invoice.
        if doc.doctype in _SELLING:
            raise AcceptRefused(f"{label}: no live document stands for it")
        return StandingDocument(doc.doctype, doc.booked, None, {}, doc.kind)
    # The one way a document accepted by name would still diverge: compared
    # as accepted it is found live, by its name, with the totals read here.
    if found.get("docstatus") != _SUBMITTED:
        raise AcceptRefused(
            "the documents would still diverge:"
            f" {doc.doctype} {found.get('name')}: not submitted in ERPNext"
        )
    totals: dict[str, Decimal] = {}
    for field in doc.totals:
        amount = cents(found.get(field))
        if amount is None:
            raise AcceptRefused(f"{label}: ERPNext's {field} is no number")
        totals[field] = amount
    return StandingDocument(
        doc.doctype, doc.booked, str(found.get("name")), totals, doc.kind
    )


def _check_payment(
    erpnext: ErpNextClient,
    label: str,
    payment: StandingDocument,
    invoices: Sequence[str],
    deadline: float,
) -> None:
    """Refuse a Payment Entry none stands for, and one allocated to none
    of `invoices`, the invoices or the credit note it may pay as accepted,
    given when one is not the one booked: the order would otherwise show
    the invoice outstanding with nothing to reopen it."""
    named = (
        f"Sales Invoice {invoices[0]}"
        if len(invoices) == 1
        else f"one of Sales Invoices {', '.join(invoices)}"
    )
    if payment.name is None:
        advice = (
            f"; amend it and allocate the amendment to {named} first"
            if invoices
            else ""
        )
        raise AcceptRefused(f"{label}: no live document stands for it{advice}")
    if not invoices:
        return
    _check_deadline(deadline)
    references = erpnext.get_doc(_PAYMENT_ENTRY, payment.name).get("references")
    rows = references if isinstance(references, list) else []
    if not any(
        isinstance(row, dict)
        and row.get("reference_doctype") == _SALES_INVOICE
        and row.get("reference_name") in invoices
        for row in rows
    ):
        target = "that invoice" if len(invoices) == 1 else "one of them"
        raise AcceptRefused(
            f"Payment Entry {payment.name}: not allocated to {named};"
            f" allocate it to {target} first"
        )


def _check_deadline(deadline: float | None) -> None:
    if deadline is not None and time.monotonic() >= deadline:
        raise ReadDeadlinePassed


def _live_for(
    erpnext: ErpNextClient, doc: _Booked, name: str, label: str, deadline: float
) -> Document | None:
    """The one live document standing for `doc`, compared as `name`: by its
    key or name, else through its amendments; None if there is none."""
    fields = ["name", "docstatus", *sorted(doc.totals)]
    by, value = ("name", name) if doc.key is None else (CONNECTOR_KEY_FIELD, doc.key)
    rows = _rows(erpnext, doc.doctype, fields, by, [value], deadline)
    found = _one_live(rows, label)
    if found is not None:
        return found
    cancelled = [str(row.get("name")) for row in rows]
    return _amendment(erpnext, doc.doctype, fields, [name, *cancelled], label, deadline)


def _amendment(
    erpnext: ErpNextClient,
    doctype: str,
    fields: Sequence[str],
    names: Sequence[str],
    label: str,
    deadline: float,
) -> Document | None:
    """The live document amended from one of the cancelled `names`, through
    at most `MAX_AMENDMENTS` amendments; None if there is none."""
    for _ in range(MAX_AMENDMENTS):
        rows = _rows(erpnext, doctype, fields, _AMENDED_FROM, names, deadline)
        found = _one_live(rows, label)
        if found is not None or not rows:
            return found
        names = [str(row.get("name")) for row in rows]
    raise AcceptRefused(f"{label}: amended more than {MAX_AMENDMENTS} times")


def _one_live(rows: Sequence[Document], label: str) -> Document | None:
    live = [row for row in rows if row.get("docstatus") != _CANCELLED]
    if len(live) > 1:
        names = ", ".join(sorted(str(row.get("name")) for row in live))
        raise AcceptRefused(
            f"{label}: {len(live)} live documents stand for it: {names}"
        )
    return live[0] if live else None


def _rows(
    erpnext: ErpNextClient,
    doctype: str,
    fields: Sequence[str],
    by: str,
    values: Sequence[str],
    deadline: float | None = None,
) -> list[Document]:
    """The rows whose `by` is one of `values`, read before `deadline`, a
    `time.monotonic` value, if one is given."""
    unique = sorted(set(values))
    rows: list[Document] = []
    for start in range(0, len(unique), CHUNK_SIZE):
        _check_deadline(deadline)
        rows += erpnext.get_list(
            doctype,
            fields=fields,
            filters=[(by, "in", unique[start : start + CHUNK_SIZE])],
        )
    return rows


def _booked(connection: sqlite3.Connection, order: StoredOrder) -> list[_Booked]:
    """The documents the order's applied events were booked with, as the
    order's record names them, less those meant to be cancelled: every
    document of an order whose cancellation or edit was recorded as manual,
    and the Delivery Note of a fulfillment cancelled in Shopify. Each as the
    order's latest acceptance names it, if one does."""
    events = order_events(connection, order.order_id)
    if _handled_by_hand(connection, order.order_id, events):
        return []
    cancelled = {
        e.source_id
        for e in events
        if e.source is Source.FULFILLMENT and e.state == CANCELLED_STATE
    }
    record = order_record(connection, order.order_id)
    accepted = next(
        (
            _parse_acceptance(e.detail)
            for e in reversed(record)
            if e.action == ACCEPTED_RECORD_ACTION
        ),
        {},
    )
    # The Sales Order's totals follow the last edit that added units to it.
    sales_order_totals = next(
        (
            _parse_totals(e.detail.get(BOOKED_TOTALS))
            for e in reversed(record)
            if e.action == UNITS_ADDED_RECORD_ACTION
        ),
        None,
    )
    booked: list[_Booked] = []
    for event in events:
        if event.status is not EventStatus.APPLIED or event.source_id in cancelled:
            continue
        # The latest entry of each action, and of each credit note by the
        # invoice it returns against: an edit adding units to an unpaid order
        # is credited and billed, a refund credits each invoice it returns
        # units from.
        latest = {
            (e.action, e.detail.get(BILLED_BY)): e
            for e in record
            if e.action in RECORDED_DOCUMENTS and e.detail.get("event") == event.key
        }
        for entry in latest.values():
            booked += _booked_by(entry, event, accepted, sales_order_totals)
    return booked


def _booked_by(
    entry: RecordEntry,
    event: StoredEvent,
    accepted: Mapping[tuple[str, str], StandingDocument],
    sales_order_totals: Mapping[str, Decimal] | None,
) -> list[_Booked]:
    """The documents the record entry of the applied event names."""
    booked: list[_Booked] = []
    totals = _parse_totals(entry.detail.get(BOOKED_TOTALS))
    for recorded in RECORDED_DOCUMENTS[entry.action]:
        name = entry.detail.get(recorded.detail)
        if not isinstance(name, str):
            continue
        by_hand = entry.detail.get(MADE_BY_HAND) is True
        doctype = recorded.doctype
        billed_by = entry.detail.get(BILLED_BY)
        key = (
            credit_note_key(event.key, str(billed_by) if billed_by else None)
            if recorded.kind == CREDIT_NOTE
            else document_key(event.key, recorded.kind)
        )
        doc_totals = (
            sales_order_totals
            if recorded.kind == _SALES_ORDER and sales_order_totals is not None
            else totals
        )
        doc = _Booked(
            doctype=doctype,
            kind=recorded.kind,
            booked=name,
            name=name,
            key=None if by_hand else key,
            totals=doc_totals if doctype in _SELLING else {},
            against=_paid_back_from(entry.detail)
            if entry.action == REFUNDED_RECORD_ACTION
            else (),
        )
        acceptance = accepted.get((doctype, name))
        if acceptance is not None:
            doc = replace(
                doc,
                name=acceptance.name,
                key=None,
                totals=acceptance.totals,
                accepted=True,
            )
        booked.append(doc)
    return booked


def _paid_back_from(detail: Mapping[str, object]) -> tuple[str, ...]:
    """The credit notes a refund payment's record entry names."""
    listed = detail.get(CREDIT_NOTES)
    if isinstance(listed, list) and listed:
        return tuple(str(note) for note in listed)
    note = detail.get(_CREDIT_NOTE_DETAIL)
    return (note,) if isinstance(note, str) else ()


def _parse_acceptance(
    detail: Mapping[str, object],
) -> dict[tuple[str, str], StandingDocument]:
    """An acceptance entry's documents by doctype and the name booked."""
    documents = detail.get("documents")
    found: dict[tuple[str, str], StandingDocument] = {}
    for doc in documents if isinstance(documents, list) else []:
        if not isinstance(doc, dict):
            continue
        doctype, booked = doc.get("doctype"), doc.get("booked")
        name, kind = doc.get("accepted"), doc.get("kind")
        if isinstance(doctype, str) and isinstance(booked, str):
            found[(doctype, booked)] = StandingDocument(
                doctype,
                booked,
                name if isinstance(name, str) else None,
                _parse_totals(doc.get("totals")),
                kind if isinstance(kind, str) else doctype,
            )
    return found


def _handled_by_hand(
    connection: sqlite3.Connection, order_id: str, events: Sequence[StoredEvent]
) -> bool:
    """Whether a cancellation or edit of the order was left to the operator,
    as manual or skipped, other than the agreement of a refund whose
    payments all failed: that refund moved no money and changed no
    document."""
    failed = {
        refund.refund_id
        for refund in order_refunds(connection, order_id)
        if payments_all_failed(refund)
    }
    return any(
        e.status in (EventStatus.MANUAL, EventStatus.SKIPPED)
        and _changes_order(e)
        and e.data.get("refund") not in failed
        for e in events
    )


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
    if doc.accepted:
        source, differing = "accepted", differing_totals(found, doc.totals, "accepted")
    else:
        source, differing = "booked", differing_totals(found, doc.totals)
    if differing:
        return f"ERPNext's totals differ from those {source}: " + "; ".join(differing)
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
