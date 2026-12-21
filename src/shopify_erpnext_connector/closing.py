"""Closing the Sales Order of an order Shopify has nothing left to fulfil on.

Intake marks a connector-owned order when it records an edit, refund or
cancellation of it, and booking marks one whose Sales Order it reopened for
a fulfillment booked or cancelled after the close. After booking, the check
looks at each marked order read from Shopify in this pass, and at each that
booking delivered, cancelled a Delivery Note of or reopened in this pass on
its last read, which its fulfillment came from, so it adds no Shopify reads;
any other order waits for its next read, by the poll or by reconciliation.

The ledger's Sales Order is closed, releasing what its undelivered lines
reserve, once Shopify shows the order cancelled or each line with a current
or unfulfilled quantity of 0, every fulfillment Shopify lists has its event
in the ledger and none of those events waits to be booked. A paid
cancellation without a refund leaves the quantities unchanged, and a refund
that does not restock leaves the unfulfilled quantity unchanged, so either
condition alone would miss orders. An order whose line items and
fulfillments no read has stored yet waits for one. A Sales Order already
Closed, Completed or cancelled has its mark cleared with nothing written.
The close is recorded before it is sent, a retry's too, so that one whose
answer is lost or whose process dies still lets booking reopen the Sales
Order. A refused close is recorded, which booking does not count as the
connector's close, opens a problem and keeps the mark, so the next read of
the order tries again; a refused retry withdraws its request, so the record
stops growing while ERPNext refuses. An ERPNext outage ends the check with
the marks kept.

Closing leaves the Sales Order's Work Orders as they are: the connector never
cancels one, and what an open one builds goes to stock, where it serves the
next order of its Item. The close records the open ones not recorded by an
earlier close, read before the close is sent.
"""

import logging
import sqlite3
from collections.abc import Mapping, Sequence
from datetime import datetime
from http import HTTPStatus

from shopify_erpnext_connector.erpnext import (
    ErpNextClient,
    ErpNextError,
    ErpNextHTTPError,
)
from shopify_erpnext_connector.intake import (
    Classification,
    EventStatus,
    Source,
    StoredEvent,
    StoredOrder,
    Stream,
    append_record,
    order_events,
    order_record,
    stored_order,
)
from shopify_erpnext_connector.problems import (
    Problem,
    ProblemKind,
    record_check,
    record_found,
)
from shopify_erpnext_connector.store import transaction, utc_timestamp

# The order record entries of a close the connector sent, written before it
# is sent so that a close whose answer is lost still counts, of a Sales Order
# it closed, of a close ERPNext refused, and of a Sales Order it reopened for
# a fulfillment booked after the close.
CLOSE_REQUESTED_RECORD_ACTION = "close requested"
CLOSED_RECORD_ACTION = "closed"
CLOSE_REFUSED_RECORD_ACTION = "close refused"
REOPENED_RECORD_ACTION = "reopened"
# The order record entry naming the open Work Orders a close left.
WORK_ORDERS_LEFT_RECORD_ACTION = "work orders left"
# Statuses of a submitted Work Order that plans and reserves nothing more.
FINISHED_WORK_ORDER_STATUSES = ["Stopped", "Completed", "Closed"]
_CLOSE_ACTIONS = (
    CLOSE_REQUESTED_RECORD_ACTION,
    CLOSED_RECORD_ACTION,
    CLOSE_REFUSED_RECORD_ACTION,
    REOPENED_RECORD_ACTION,
)
# Statuses of a submitted Sales Order with nothing left to close.
_FINISHED = ("Closed", "Completed")
_SUBMITTED = 1
_WAITING = (EventStatus.PENDING, EventStatus.FAILED)
# Order record entries of booking that can leave a marked order with nothing
# left to fulfil, so that the check takes the order in the pass they are
# written in.
_BOOKED_IN_PASS = ("delivered", "cancelled", REOPENED_RECORD_ACTION)
# Sales Order names per ERPNext request, keeping the `in` filter's URL short.
_CHUNK_SIZE = 100

_log = logging.getLogger(__name__)


def close_finished_orders(
    connection: sqlite3.Connection, erpnext: ErpNextClient, now: datetime
) -> None:
    """Close the Sales Orders of the marked orders read, delivered against,
    cancelled against or reopened at `now` that Shopify has nothing left to
    fulfil on."""
    at = utc_timestamp(now)
    rows = connection.execute(
        "SELECT order_id FROM orders WHERE close_check_due = 1"
        " AND classification = ? AND (read_at = ? OR EXISTS ("
        " SELECT 1 FROM order_records r WHERE r.order_id = orders.order_id"
        f" AND r.action IN ({', '.join('?' for _ in _BOOKED_IN_PASS)})"
        " AND r.recorded_at = ?))"
        " ORDER BY order_id",
        (Classification.CONNECTOR_OWNED.value, at, *_BOOKED_IN_PASS, at),
    ).fetchall()
    orders = [
        order
        for order in (stored_order(connection, order_id) for (order_id,) in rows)
        if order is not None and order.sales_order is not None
    ]
    if not orders:
        return
    try:
        statuses = _statuses(erpnext, [o.sales_order for o in orders if o.sales_order])
    except ErpNextError as error:
        _log.warning("closing Sales Orders waits: %s", error)
        return
    for order in orders:
        sales_order = order.sales_order
        assert sales_order is not None
        if not _open(statuses.get(sales_order)):
            _clear(connection, order, now)
        elif _nothing_left(connection, order):
            try:
                left = _open_work_orders(erpnext, sales_order)
            except ErpNextError as error:
                _ended(order, sales_order, error)
                return
            last = _last_close_action(connection, order.order_id)
            retry = last == CLOSE_REFUSED_RECORD_ACTION
            _requested(connection, order, sales_order, now)
            try:
                erpnext.close_sales_order(sales_order)
            except ErpNextError as error:
                if (
                    isinstance(error, ErpNextHTTPError)
                    and error.status < HTTPStatus.INTERNAL_SERVER_ERROR
                ):
                    _refused(connection, order, sales_order, error, now, retry=retry)
                    continue
                _ended(order, sales_order, error)
                return
            _closed(connection, order, sales_order, left, now)


def _requested(
    connection: sqlite3.Connection, order: StoredOrder, sales_order: str, now: datetime
) -> None:
    with transaction(connection):
        append_record(
            connection,
            order.order_id,
            now,
            CLOSE_REQUESTED_RECORD_ACTION,
            {"sales order": sales_order},
        )


def _ended(order: StoredOrder, sales_order: str, error: ErpNextError) -> None:
    """An outage or a close whose outcome is unknown: the order stays
    marked, and its next read finds the Sales Order's status."""
    _log.warning(
        "order %s: closing Sales Order %s ends for this pass: %s",
        order.order_id,
        sales_order,
        error,
    )


def closed_by_connector(connection: sqlite3.Connection, order_id: str) -> bool:
    """Whether the connector closed, or asked ERPNext to close, the order's
    Sales Order, ERPNext has not refused it and the connector has not reopened
    it since."""
    return _last_close_action(connection, order_id) in (
        CLOSE_REQUESTED_RECORD_ACTION,
        CLOSED_RECORD_ACTION,
    )


def _last_close_action(connection: sqlite3.Connection, order_id: str) -> str | None:
    return next(
        (
            entry.action
            for entry in reversed(order_record(connection, order_id))
            if entry.action in _CLOSE_ACTIONS
        ),
        None,
    )


def _statuses(
    erpnext: ErpNextClient, names: Sequence[str]
) -> dict[str, tuple[object, object]]:
    """Each found Sales Order's docstatus and status, by name."""
    unique = sorted(set(names))
    found: dict[str, tuple[object, object]] = {}
    for start in range(0, len(unique), _CHUNK_SIZE):
        rows = erpnext.get_list(
            "Sales Order",
            fields=("name", "docstatus", "status"),
            filters=[("name", "in", unique[start : start + _CHUNK_SIZE])],
        )
        for row in rows:
            name = row.get("name")
            if not isinstance(name, str):
                raise ErpNextError("Sales Order list: unexpected row")
            found[name] = (row.get("docstatus"), row.get("status"))
    return found


def _open(found: tuple[object, object] | None) -> bool:
    if found is None:
        return False
    docstatus, status = found
    return docstatus == _SUBMITTED and status not in _FINISHED


def _nothing_left(connection: sqlite3.Connection, order: StoredOrder) -> bool:
    # Missing on an order not read since the upgrade that added them.
    if order.line_items is None or order.fulfillment_ids is None:
        return False
    events = order_events(connection, order.order_id)
    fulfillments = [e for e in events if e.stream is Stream.FULFILLMENT]
    recorded = {e.source_id for e in fulfillments}
    if any(f not in recorded for f in order.fulfillment_ids):
        return False
    if any(e.status in _WAITING for e in fulfillments):
        return False
    return _cancelled(events) or all(
        line.current_quantity == 0 or line.unfulfilled_quantity == 0
        for line in order.line_items
    )


def _cancelled(events: Sequence[StoredEvent]) -> bool:
    return any(e.source is Source.CANCELLATION for e in events)


def cancelled_in_shopify(connection: sqlite3.Connection, order_id: str) -> bool:
    """Whether the order's ledger records a Shopify cancellation."""
    return _cancelled(order_events(connection, order_id))


def _closed(
    connection: sqlite3.Connection,
    order: StoredOrder,
    sales_order: str,
    work_orders: Sequence[str],
    now: datetime,
) -> None:
    recorded = {
        name
        for entry in order_record(connection, order.order_id)
        if entry.action == WORK_ORDERS_LEFT_RECORD_ACTION
        for name in _names(entry.detail.get("work orders"))
    }
    left = [name for name in work_orders if name not in recorded]
    cancelled = _cancelled(order_events(connection, order.order_id))
    reason = (
        "cancelled in Shopify" if cancelled else "nothing left to fulfil in Shopify"
    )
    with transaction(connection):
        append_record(
            connection,
            order.order_id,
            now,
            CLOSED_RECORD_ACTION,
            {"sales order": sales_order, "reason": reason},
        )
        if left:
            append_record(
                connection,
                order.order_id,
                now,
                WORK_ORDERS_LEFT_RECORD_ACTION,
                {"sales order": sales_order, "work orders": left},
            )
        _unmark(connection, order)
    _resolve(connection, order, now)


def _open_work_orders(erpnext: ErpNextClient, sales_order: str) -> list[str]:
    rows = erpnext.get_list(
        "Work Order",
        fields=["name"],
        filters=[
            ("sales_order", "=", sales_order),
            ("docstatus", "=", _SUBMITTED),
            ("status", "not in", FINISHED_WORK_ORDER_STATUSES),
        ],
    )
    names = [row.get("name") for row in rows]
    if not all(isinstance(name, str) for name in names):
        raise ErpNextError("Work Order list: unexpected row")
    return sorted(str(name) for name in names)


def _names(value: object) -> list[str]:
    return [str(name) for name in value] if isinstance(value, list) else []


def _clear(connection: sqlite3.Connection, order: StoredOrder, now: datetime) -> None:
    with transaction(connection):
        _unmark(connection, order)
    _resolve(connection, order, now)


def _refused(
    connection: sqlite3.Connection,
    order: StoredOrder,
    sales_order: str,
    error: ErpNextHTTPError,
    now: datetime,
    *,
    retry: bool,
) -> None:
    """A refused close, recorded once however often the retries are refused,
    so that booking does not count it as the connector's close: a refused
    retry withdraws the request it recorded, the one exception to the
    record's appending only, and leaves the earlier refusal last."""
    refused = error.detail.exc_type if error.detail is not None else None
    what = " ".join(str(part) for part in (error.status, refused) if part)
    details: Mapping[str, str] = {
        "Order": order.name,
        "Sales Order": sales_order,
        "Reason": f"ERPNext refused to close the Sales Order ({what})",
    }
    problem = Problem(ProblemKind.ORDER_CLOSE_FAILED, order.order_id, details)
    with transaction(connection):
        if retry:
            _withdraw_request(connection, order)
        else:
            append_record(
                connection,
                order.order_id,
                now,
                CLOSE_REFUSED_RECORD_ACTION,
                {"sales order": sales_order, "error": what},
            )
        record_found(connection, [problem], now)
    _log.warning(
        "order %s: ERPNext refused to close Sales Order %s (%s)",
        order.order_id,
        sales_order,
        what,
    )


def _withdraw_request(connection: sqlite3.Connection, order: StoredOrder) -> None:
    connection.execute(
        "DELETE FROM order_records WHERE id = (SELECT max(id) FROM order_records"
        " WHERE order_id = ? AND action = ?)",
        (order.order_id, CLOSE_REQUESTED_RECORD_ACTION),
    )


def _unmark(connection: sqlite3.Connection, order: StoredOrder) -> None:
    connection.execute(
        "UPDATE orders SET close_check_due = 0 WHERE order_id = ?", (order.order_id,)
    )


def _resolve(connection: sqlite3.Connection, order: StoredOrder, now: datetime) -> None:
    record_check(
        connection, ProblemKind.ORDER_CLOSE_FAILED, [], now, checked={order.order_id}
    )
