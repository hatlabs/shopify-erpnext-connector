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
cancelled in Shopify, which booking cancels if it is the connector's. And it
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
    BOOKED_TOTALS,
    CREDIT_NOTE,
    MADE_BY_HAND,
    RECORDED_DOCUMENTS,
    REFUNDED_RECORD_ACTION,
    cents,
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
    order_refunds,
    payments_all_failed,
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

# The order record entry of an operator's acceptance of its documents.
ACCEPTED_RECORD_ACTION = "accepted"
# How many amendments deep the document standing for a cancelled one is looked
# for.
MAX_AMENDMENTS = 10

_SUBMITTED = 1
_CANCELLED = 2
_SELLING = ("Sales Order", "Sales Invoice")
_SALES_INVOICE = "Sales Invoice"
_PAYMENT_ENTRY = "Payment Entry"
_AMENDED_FROM = "amended_from"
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
    invoice, as `RecordedDocument.kind` does; `against` is the booked name
    of the credit note a refund Payment Entry pays back from."""

    doctype: str
    kind: str
    booked: str
    name: str | None
    key: str | None
    totals: Mapping[str, Decimal]
    against: str | None = None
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
    """Flag the orders whose booked documents diverged in ERPNext."""
    record_check(
        connection,
        ProblemKind.ORDER_DIVERGED,
        _divergences(connection, erpnext, orders),
        now,
        checked={order.order_id for order in orders},
    )


def _divergences(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    orders: Sequence[StoredOrder],
) -> list[Problem]:
    booked = {
        order.order_id: [d for d in _booked(connection, order) if d.name is not None]
        for order in orders
    }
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
        names = [doc.name for doc in of_type if doc.key is None and doc.name]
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
    return found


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
    diverged as accepted; and when the invoice or credit note standing is
    not the one booked and a Payment Entry standing is not allocated to it,
    which would leave the payment off it: a payment of the order to its
    invoice, a refund payment to its refund's credit note. ErpNextError when
    ERPNext cannot be read; and ReadDeadlinePassed once the deadline has
    passed.
    """
    booked = _booked(connection, order)
    standing = [_standing(erpnext, doc, deadline) for doc in booked]
    moved = {
        (doc.kind, doc.booked): found.name
        for doc, found in zip(booked, standing, strict=True)
        if doc.doctype == _SALES_INVOICE and found.name != doc.booked
    }
    invoice = next(
        (name for (kind, _), name in moved.items() if kind == _SALES_INVOICE), None
    )
    for doc, found in zip(booked, standing, strict=True):
        if doc.doctype == _PAYMENT_ENTRY:
            target = (
                invoice
                if doc.against is None
                else moved.get((CREDIT_NOTE, doc.against))
            )
            _check_payment(erpnext, _label(doc), found, target, deadline)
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
    invoice: str | None,
    deadline: float,
) -> None:
    """Refuse a Payment Entry none stands for, and one not allocated to
    `invoice`, the accepted invoice or credit note it pays if that is not
    the one booked: the order would otherwise show the invoice outstanding
    with nothing to reopen it."""
    if payment.name is None:
        advice = (
            ""
            if invoice is None
            else f"; amend it and allocate the amendment to Sales Invoice {invoice}"
            " first"
        )
        raise AcceptRefused(f"{label}: no live document stands for it{advice}")
    if invoice is None:
        return
    _check_deadline(deadline)
    references = erpnext.get_doc(_PAYMENT_ENTRY, payment.name).get("references")
    rows = references if isinstance(references, list) else []
    if not any(
        isinstance(row, dict)
        and row.get("reference_doctype") == _SALES_INVOICE
        and row.get("reference_name") == invoice
        for row in rows
    ):
        raise AcceptRefused(
            f"Payment Entry {payment.name}: not allocated to Sales Invoice"
            f" {invoice}; allocate it to that invoice first"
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
        for recorded in RECORDED_DOCUMENTS[entry.action]:
            name = entry.detail.get(recorded.detail)
            if not isinstance(name, str):
                continue
            by_hand = entry.detail.get(MADE_BY_HAND) is True
            doctype = recorded.doctype
            against = entry.detail.get(_CREDIT_NOTE_DETAIL)
            doc = _Booked(
                doctype=doctype,
                kind=recorded.kind,
                booked=name,
                name=name,
                key=None if by_hand else document_key(event.key, recorded.kind),
                totals=totals if doctype in _SELLING else {},
                against=against
                if entry.action == REFUNDED_RECORD_ACTION and isinstance(against, str)
                else None,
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
