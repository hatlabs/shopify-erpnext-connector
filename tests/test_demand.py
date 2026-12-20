import json
import sqlite3
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from helpers import ERPNEXT_URL, make_config
from order_ledger import NOW, ORDER_ID, add_order

from shopify_erpnext_connector.booking import (
    BOOKED_RECORD_ACTION,
    PLACED_LINE_ITEMS,
    UNITS_ADDED_RECORD_ACTION,
)
from shopify_erpnext_connector.demand import (
    DEMAND_CHUNK_SIZE,
    OpenLine,
    fetch_open_demand,
    fetch_open_lines,
)
from shopify_erpnext_connector.erpnext import ErpNextClient, ErpNextError
from shopify_erpnext_connector.intake import append_record
from shopify_erpnext_connector.store import open_store

WAREHOUSE = "Stores - TEST"
X, Y = "TEST-BTO-X", "TEST-BTO-Y"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_store(tmp_path / "connector.sqlite3")
    yield connection
    connection.close()


class Recorder:
    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)

    def filters(self, index: int) -> list[list[object]]:
        return json.loads(self.requests[index].url.params["filters"])


def client(recorder: Recorder) -> ErpNextClient:
    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(recorder))
    return ErpNextClient.from_config(make_config(), http, sleep=lambda _: None)


def line(
    code: str,
    qty: float,
    *,
    delivered: float = 0,
    shopify_order_id: str | None = ORDER_ID,
    name: str = "SO-0001",
    warehouse: str = WAREHOUSE,
    conversion_factor: float = 1,
    delivered_by_supplier: int = 0,
    line_name: str = "SO-0001-I1",
    idx: int = 1,
    creation: str = "2026-11-20 09:00:00.000000",
) -> dict[str, object]:
    return {
        "name": name,
        "creation": creation,
        "shopify_order_id": shopify_order_id,
        "sales_order_item": line_name,
        "sales_order_item_idx": idx,
        "item_code": code,
        "stock_qty": qty,
        "delivered_qty": delivered,
        "conversion_factor": conversion_factor,
        "warehouse": warehouse,
        "delivered_by_supplier": delivered_by_supplier,
    }


def rows(*lines: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"data": list(lines)})


def demand(
    store: sqlite3.Connection, *lines: dict[str, object], codes: tuple[str, ...] = (X,)
) -> dict[str, Decimal]:
    return fetch_open_demand(store, client(Recorder(rows(*lines))), codes, WAREHOUSE)


def booked(
    store: sqlite3.Connection,
    current: dict[str, int],
    items: dict[str, str],
    order_id: str = ORDER_ID,
) -> None:
    """The order as last read, with each line item's current quantity, and
    the item code its placement booked each line item as."""
    add_order(store, order_id, sales_order="SO-0001")
    line_items = [
        {"id": line_id, "current_quantity": qty, "unfulfilled_quantity": qty}
        for line_id, qty in current.items()
    ]
    store.execute(
        "UPDATE orders SET line_items = ? WHERE order_id = ?",
        (json.dumps(line_items), order_id),
    )
    append_record(
        store, order_id, NOW, BOOKED_RECORD_ACTION, {PLACED_LINE_ITEMS: items}
    )


LINE_1 = "gid://shopify/LineItem/1"
LINE_2 = "gid://shopify/LineItem/2"


def test_demand_reads_open_sales_order_lines_of_the_items(
    store: sqlite3.Connection,
) -> None:
    recorder = Recorder(rows())

    fetch_open_demand(store, client(recorder), [X, Y], WAREHOUSE)

    assert recorder.requests[0].url.path == "/api/resource/Sales Order"
    fields = json.loads(recorder.requests[0].url.params["fields"])
    assert "`tabSales Order Item`.name as sales_order_item" in fields
    assert "`tabSales Order Item`.idx as sales_order_item_idx" in fields
    assert recorder.filters(0) == [
        ["docstatus", "=", 1],
        ["status", "not in", ["Closed", "On Hold"]],
        ["Sales Order Item", "item_code", "in", [X, Y]],
    ]


def test_demand_of_no_items_sends_no_request(store: sqlite3.Connection) -> None:
    recorder = Recorder()

    assert fetch_open_demand(store, client(recorder), [], WAREHOUSE) == {}
    assert recorder.requests == []


def test_demand_splits_a_long_item_list_into_chunks(
    store: sqlite3.Connection,
) -> None:
    codes = [f"TEST-BTO-{n:03}" for n in range(DEMAND_CHUNK_SIZE + 1)]
    recorder = Recorder(rows(line(codes[0], 1)), rows(line(codes[-1], 2)))

    found = fetch_open_demand(store, client(recorder), codes, WAREHOUSE)

    assert recorder.filters(1)[2] == ["Sales Order Item", "item_code", "in", codes[-1:]]
    assert found == {codes[0]: 1, codes[-1]: 2}


def test_a_hand_made_orders_demand_is_its_undelivered_quantity(
    store: sqlite3.Connection,
) -> None:
    found = demand(
        store,
        line(X, 3, delivered=1, shopify_order_id=None),
        line(X, 2, shopify_order_id=None, name="SO-0002"),
    )

    assert found == {X: 4}


def test_delivered_units_count_in_the_stock_unit(store: sqlite3.Connection) -> None:
    found = demand(
        store, line(X, 6, delivered=1, conversion_factor=2, shopify_order_id=None)
    )

    assert found == {X: 4}


def test_lines_outside_the_warehouse_or_of_other_items_are_no_demand(
    store: sqlite3.Connection,
) -> None:
    found = demand(
        store,
        line(X, 1, warehouse="Elsewhere - TEST"),
        line(X, 1, delivered_by_supplier=1),
        line(Y, 1),
    )

    assert found == {}


def test_a_shopify_order_without_a_stored_copy_counts_what_is_undelivered(
    store: sqlite3.Connection,
) -> None:
    assert demand(store, line(X, 2, delivered=1)) == {X: 1}


def test_a_booked_orders_demand_is_its_current_quantity_less_delivered(
    store: sqlite3.Connection,
) -> None:
    booked(store, {LINE_1: 2}, {LINE_1: X})

    assert demand(store, line(X, 2, delivered=1)) == {X: 1}


def test_units_an_edit_removed_are_no_demand(store: sqlite3.Connection) -> None:
    # The Sales Order still reserves both units after the edit.
    booked(store, {LINE_1: 1}, {LINE_1: X})

    assert demand(store, line(X, 2)) == {X: 1}


def test_a_unit_shipped_in_shopify_but_not_delivered_in_erpnext_still_counts(
    store: sqlite3.Connection,
) -> None:
    # Shopify's current quantity keeps a fulfilled unit; only a Delivery Note
    # takes it out of the warehouse.
    booked(store, {LINE_1: 1}, {LINE_1: X})

    assert demand(store, line(X, 1)) == {X: 1}


def test_units_shopify_added_beyond_the_sales_order_are_left_to_unmirrored(
    store: sqlite3.Connection,
) -> None:
    booked(store, {LINE_1: 3}, {LINE_1: X})

    assert demand(store, line(X, 2)) == {X: 2}


def test_units_added_to_the_sales_order_by_an_edit_count(
    store: sqlite3.Connection,
) -> None:
    booked(store, {LINE_1: 1, LINE_2: 2}, {LINE_1: X})
    append_record(
        store,
        ORDER_ID,
        NOW,
        UNITS_ADDED_RECORD_ACTION,
        {PLACED_LINE_ITEMS: {LINE_2: X}},
    )

    assert demand(store, line(X, 1), line(X, 2)) == {X: 3}


def test_an_order_whose_record_books_no_line_of_the_item_counts_undelivered(
    store: sqlite3.Connection,
) -> None:
    # A row added in ERPNext by hand: Shopify knows nothing of it.
    booked(store, {LINE_1: 0}, {LINE_1: Y})

    assert demand(store, line(X, 2)) == {X: 2}


def test_more_delivered_than_shopify_has_left_is_no_demand(
    store: sqlite3.Connection,
) -> None:
    booked(store, {LINE_1: 1}, {LINE_1: X})

    assert demand(store, line(X, 2, delivered=2)) == {}


@pytest.mark.parametrize(
    "row",
    [
        {**line(X, 1), "item_code": None},
        {**line(X, 1), "stock_qty": "1"},
        {**line(X, 1), "shopify_order_id": 5},
    ],
)
def test_an_unexpected_row_raises_an_erpnext_error(
    store: sqlite3.Connection, row: dict[str, object]
) -> None:
    with pytest.raises(ErpNextError):
        demand(store, row)


def lines(store: sqlite3.Connection, *rows_: dict[str, object]) -> list[OpenLine]:
    return fetch_open_lines(store, client(Recorder(rows(*rows_))), (X,), WAREHOUSE)


def test_each_line_names_its_sales_order_row_and_order(
    store: sqlite3.Connection,
) -> None:
    (found,) = lines(store, line(X, 2, delivered=1, name="SO-0007", line_name="r7"))

    assert found == OpenLine(
        sales_order="SO-0007",
        line="r7",
        position=1,
        created="2026-11-20 09:00:00.000000",
        shopify_order_id=ORDER_ID,
        item_code=X,
        qty=Decimal(2),
        delivered=Decimal(1),
        demand=Decimal(1),
    )


def test_a_booked_orders_demand_goes_to_its_lines_in_line_order(
    store: sqlite3.Connection,
) -> None:
    # Shopify has 3 of the 4 units left; the rows arrive out of order.
    booked(store, {LINE_1: 3}, {LINE_1: X})

    found = lines(
        store,
        line(X, 2, line_name="r2", idx=2),
        line(X, 2, delivered=1, line_name="r1", idx=1),
    )

    assert [(f.line, f.demand) for f in found] == [
        ("r1", Decimal(1)),
        ("r2", Decimal(1)),
    ]


def test_a_hand_made_orders_lines_need_their_undelivered_quantities(
    store: sqlite3.Connection,
) -> None:
    found = lines(
        store,
        line(X, 3, delivered=1, shopify_order_id=None, line_name="r1"),
        line(X, 2, shopify_order_id=None, line_name="r2", idx=2),
    )

    assert [(f.line, f.demand) for f in found] == [
        ("r1", Decimal(2)),
        ("r2", Decimal(2)),
    ]


def test_a_line_without_its_row_name_is_unexpected(
    store: sqlite3.Connection,
) -> None:
    with pytest.raises(ErpNextError):
        lines(store, {**line(X, 1), "sales_order_item": None})
