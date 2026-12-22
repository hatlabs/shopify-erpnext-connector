"""Open demand for items: what open Sales Orders still need of them.

A line of a Sales Order without a Shopify order needs its undelivered
quantity. For a Shopify order the connector booked, the order's need is
Shopify's current quantity, from the connector's stored copy of the order,
less what ERPNext has delivered. Units an edit removed or a refund returned,
which the Sales Order keeps reserved, so need nothing, while a unit Shopify
has shipped before its Delivery Note is booked still does. The current
quantity counts only up to the Sales Order's own quantity: units Shopify has
beyond it are unmirrored and counted as such. An order the connector did not
book, or has no stored copy of, needs its undelivered quantity.
"""

import sqlite3
from collections import defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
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

# Item codes per Sales Order request, keeping the `in` filter's URL short.
DEMAND_CHUNK_SIZE = 100


@dataclass(frozen=True)
class _Line:
    shopify_order_id: str | None
    item_code: str
    qty: Decimal
    delivered: Decimal


def fetch_open_demand(
    connection: sqlite3.Connection,
    client: ErpNextClient,
    item_codes: Sequence[str],
    warehouse: str,
) -> dict[str, Decimal]:
    """Each item's open demand in `warehouse`; items with none are absent.

    The lines counted are those ERPNext counts in a Bin's reserved quantity:
    of a submitted Sales Order not Closed or On Hold, in the warehouse and
    not delivered by the supplier.
    """
    codes = list(dict.fromkeys(item_codes))
    lines: list[_Line] = []
    for start in range(0, len(codes), DEMAND_CHUNK_SIZE):
        chunk = codes[start : start + DEMAND_CHUNK_SIZE]
        rows = client.get_list(
            "Sales Order",
            fields=SALES_ORDER_FIELDS,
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
    return _demand(connection, lines)


def _demand(
    connection: sqlite3.Connection, lines: Sequence[_Line]
) -> dict[str, Decimal]:
    demand: defaultdict[str, Decimal] = defaultdict(Decimal)
    shopify: defaultdict[tuple[str, str], list[_Line]] = defaultdict(list)
    for line in lines:
        if line.shopify_order_id is None:
            demand[line.item_code] += max(Decimal(0), line.qty - line.delivered)
        else:
            shopify[line.shopify_order_id, line.item_code].append(line)
    current: dict[str, Mapping[str, int] | None] = {}
    for (order_id, code), order_lines in shopify.items():
        if order_id not in current:
            current[order_id] = _current_quantities(connection, order_id)
        qty = sum((line.qty for line in order_lines), Decimal(0))
        delivered = sum((line.delivered for line in order_lines), Decimal(0))
        shopify_qty = (current[order_id] or {}).get(code)
        if shopify_qty is None:
            needed = sum(
                (max(Decimal(0), line.qty - line.delivered) for line in order_lines),
                Decimal(0),
            )
        else:
            needed = max(Decimal(0), min(Decimal(shopify_qty), qty) - delivered)
        demand[code] += needed
    return {code: total for code, total in demand.items() if total > 0}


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


def _parse(row: Mapping[str, object], warehouse: str) -> _Line | None:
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
        not (order_id is None or isinstance(order_id, str))
        or not isinstance(code, str)
        or not (line_warehouse is None or isinstance(line_warehouse, str))
        or by_supplier not in (0, 1, None)
    ):
        raise _unexpected()
    if line_warehouse != warehouse or by_supplier == 1:
        return None
    stock_qty, delivered_qty, conversion_factor = numbers
    return _Line(order_id or None, code, stock_qty, delivered_qty * conversion_factor)


def _unexpected() -> ErpNextError:
    return ErpNextError("Sales Order list: unexpected row")
