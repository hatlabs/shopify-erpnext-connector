"""Open demand for items: what open Sales Orders still need of them.

A line of a Sales Order without a Shopify order needs its undelivered
quantity. For a Shopify order the connector booked, the order's need is
Shopify's current quantity, from the connector's stored copy of the order,
less what ERPNext has delivered. Units an edit removed or a refund returned,
which the Sales Order keeps reserved, so need nothing, while a unit Shopify
has shipped before its Delivery Note is booked still does. The current
quantity counts only up to the Sales Order's own quantity: units Shopify has
beyond it are unmirrored and counted as such. An order the connector did not
book, or has no stored copy of, needs its undelivered quantity. An order's
need of an item goes to its lines of the item in line order, each taking up
to its undelivered quantity.
"""

import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import Decimal

from shopify_erpnext_connector.availability import quantity
from shopify_erpnext_connector.booking import (
    BOOKED_RECORD_ACTION,
    PLACED_LINE_ITEMS,
    UNITS_ADDED_RECORD_ACTION,
)
from shopify_erpnext_connector.erpnext import ErpNextClient, ErpNextError
from shopify_erpnext_connector.intake import order_record, stored_order
from shopify_erpnext_connector.numeric import is_number
from shopify_erpnext_connector.orders import SALES_ORDER_FIELDS, UNRESERVED_STATUSES
from shopify_erpnext_connector.reconcile import check_deadline

# Item codes per Sales Order request, keeping the `in` filter's URL short.
DEMAND_CHUNK_SIZE = 100

# The row's own name and position, aliased since the parent has both fields.
_LINE_FIELDS = (
    "creation",
    "`tabSales Order Item`.name as sales_order_item",
    "`tabSales Order Item`.idx as sales_order_item_idx",
)


@dataclass(frozen=True)
class OpenLine:
    """A Sales Order row of an item in the warehouse and its share of its
    order's demand; `created` is the Sales Order's creation time as ERPNext
    gives it, and `position` the row's place in the order."""

    sales_order: str
    line: str
    position: int
    created: str
    shopify_order_id: str | None
    item_code: str
    qty: Decimal
    delivered: Decimal
    demand: Decimal

    @property
    def undelivered(self) -> Decimal:
        return max(Decimal(0), self.qty - self.delivered)


def fetch_open_demand(
    connection: sqlite3.Connection,
    client: ErpNextClient,
    item_codes: Sequence[str],
    warehouse: str,
) -> dict[str, Decimal]:
    """Each item's open demand in `warehouse`; items with none are absent."""
    demand: defaultdict[str, Decimal] = defaultdict(Decimal)
    for line in fetch_open_lines(connection, client, item_codes, warehouse):
        demand[line.item_code] += line.demand
    return {code: total for code, total in demand.items() if total > 0}


def fetch_open_lines(
    connection: sqlite3.Connection,
    client: ErpNextClient,
    item_codes: Sequence[str],
    warehouse: str,
    deadline: float | None = None,
) -> list[OpenLine]:
    """The open lines of the items in `warehouse`, each with its demand.

    The lines are those ERPNext counts in a Bin's reserved quantity: of a
    submitted Sales Order not Closed or On Hold, in the warehouse and not
    delivered by the supplier. Starts no read after `deadline`, a
    `time.monotonic` value, raising `ReadDeadlinePassed`.
    """
    codes = list(dict.fromkeys(item_codes))
    lines: list[OpenLine] = []
    for start in range(0, len(codes), DEMAND_CHUNK_SIZE):
        chunk = codes[start : start + DEMAND_CHUNK_SIZE]
        check_deadline(deadline)
        rows = client.get_list(
            "Sales Order",
            fields=(*SALES_ORDER_FIELDS, *_LINE_FIELDS),
            filters=[
                ("docstatus", "=", 1),
                ("status", "not in", UNRESERVED_STATUSES),
                ("Sales Order Item", "item_code", "in", chunk),
            ],
        )
        for row in rows:
            parsed = _parse(row, warehouse)
            if parsed is not None and parsed.item_code in chunk:
                lines.append(parsed)
    return _with_demand(connection, lines)


def _with_demand(
    connection: sqlite3.Connection, lines: Sequence[OpenLine]
) -> list[OpenLine]:
    # A Shopify order's lines share its current quantity, whichever Sales
    # Order holds them.
    orders: defaultdict[tuple[str, bool, str], list[OpenLine]] = defaultdict(list)
    for line in lines:
        shopify = line.shopify_order_id is not None
        order = line.shopify_order_id if shopify else line.sales_order
        orders[str(order), shopify, line.item_code].append(line)
    current: dict[str, Mapping[str, int] | None] = {}
    found: list[OpenLine] = []
    for order_lines in orders.values():
        order_lines.sort(
            key=lambda line: (line.created, line.sales_order, line.position)
        )
        order_id = order_lines[0].shopify_order_id
        shopify_qty = None
        if order_id is not None:
            if order_id not in current:
                current[order_id] = _current_quantities(connection, order_id)
            shopify_qty = (current[order_id] or {}).get(order_lines[0].item_code)
        if shopify_qty is None:
            needed = sum((line.undelivered for line in order_lines), Decimal(0))
        else:
            qty = sum((line.qty for line in order_lines), Decimal(0))
            delivered = sum((line.delivered for line in order_lines), Decimal(0))
            needed = max(Decimal(0), min(Decimal(shopify_qty), qty) - delivered)
        for line in order_lines:
            share = min(needed, line.undelivered)
            needed -= share
            found.append(replace(line, demand=share))
    return found


def _current_quantities(
    connection: sqlite3.Connection, order_id: str
) -> dict[str, int] | None:
    """Shopify's current quantity per item code of the line items the
    connector booked on the order's Sales Order; None without a stored copy
    or a booking."""
    order = stored_order(connection, order_id)
    if order is None or order.line_items is None:
        return None
    booked: dict[str, str] = {}
    placed = False
    for entry in order_record(connection, order_id):
        items = entry.detail.get(PLACED_LINE_ITEMS)
        if entry.action == BOOKED_RECORD_ACTION and isinstance(items, dict):
            placed = True
        elif entry.action != UNITS_ADDED_RECORD_ACTION or not isinstance(items, dict):
            continue
        booked |= {str(line_id): str(code) for line_id, code in items.items()}
    if not placed:
        return None
    quantities: defaultdict[str, int] = defaultdict(int)
    for line in order.line_items:
        code = booked.get(line.line_item_id)
        if code is not None:
            quantities[code] += line.current_quantity
    return dict(quantities)


def _parse(row: Mapping[str, object], warehouse: str) -> OpenLine | None:
    sales_order = row.get("name")
    line_name = row.get("sales_order_item")
    position = row.get("sales_order_item_idx")
    created = row.get("creation")
    order_id = row.get("shopify_order_id")
    code = row.get("item_code")
    line_warehouse = row.get("warehouse")
    by_supplier = row.get("delivered_by_supplier")
    numbers: list[Decimal] = []
    for field in ("stock_qty", "delivered_qty", "conversion_factor"):
        value = row.get(field)
        if not is_number(value):
            raise _unexpected()
        numbers.append(quantity(value))
    if (
        not isinstance(sales_order, str)
        or not isinstance(line_name, str)
        or not isinstance(position, int)
        or not isinstance(created, str)
        or not (order_id is None or isinstance(order_id, str))
        or not isinstance(code, str)
        or not (line_warehouse is None or isinstance(line_warehouse, str))
        or by_supplier not in (0, 1, None)
    ):
        raise _unexpected()
    if line_warehouse != warehouse or by_supplier == 1:
        return None
    stock_qty, delivered_qty, conversion_factor = numbers
    return OpenLine(
        sales_order=sales_order,
        line=line_name,
        position=position,
        created=created,
        shopify_order_id=order_id or None,
        item_code=code,
        qty=stock_qty,
        delivered=delivered_qty * conversion_factor,
        demand=Decimal(0),
    )


def _unexpected() -> ErpNextError:
    return ErpNextError("Sales Order list: unexpected row")
