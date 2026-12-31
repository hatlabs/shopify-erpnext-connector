"""Booking the Manufacture entries a shipment short of finished stock needs,
through order booking, with Work Orders the connector made."""

from collections.abc import Iterator
from datetime import timedelta
from functools import partial
from pathlib import Path

import pytest
from order_fixtures import Node, product_sale
from test_booking import (
    AFTER,
    MINUTE,
    ORDERS,
    WAREHOUSE,
    World,
    fulfillment_key,
    hand_made_note,
    item,
    shipped,
    variant,
)

from shopify_erpnext_connector.booking import BookingPass
from shopify_erpnext_connector.erpnext import CONNECTOR_KEY_FIELD, Document
from shopify_erpnext_connector.intake import EventStatus, order_record
from shopify_erpnext_connector.manufacture import (
    BUILT_RECORD_ACTION,
    book_builds,
    named_part,
)
from shopify_erpnext_connector.problems import (
    COVERED_BY_CONTEXT,
    ENTRIES_CONTEXT,
    HELD_UP_DETAIL,
    IN_STOCK,
    IN_STOCK_CONTEXT,
    SHORT_ITEMS_CONTEXT,
    STOCK_GONE_DETAIL,
    UNCOVERED_CONTEXT,
    Problem,
    ProblemKind,
    StoredProblem,
    email_due_at,
    record_delivered,
)
from shopify_erpnext_connector.work_orders import make_work_orders, plan_from_erpnext

X, Y = item(1), item(2)
PART = "TEST-PART-1"
OTHER_PART = "TEST-PART-2"
SUBSTITUTE = "TEST-PART-9"
BOMS = {X: "BOM-X", Y: "BOM-Y"}
ENTRY = "Stock Entry"
NOTE = "Delivery Note"
ORDER = 1001
OTHER = 1002


class Shop(World):
    """Orders for build-to-order items 1 and 2, of which none is in stock."""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.at = AFTER
        self.erpnext.moves_stock = True
        self.erpnext.boms = {"BOM-X": {PART: 2}, "BOM-Y": {OTHER_PART: 1}}
        self.bind(1)
        self.bind(2)

    def order(self, n: int, *sales: tuple[int, int]) -> None:
        """Order `n` of (item, quantity) `sales`, booked with its Work Orders."""
        self.place(n, [product_sale(i, qty, f"{qty}0.00") for i, qty in sales])
        self.step()
        self.make_work_orders()

    def make_work_orders(self) -> None:
        plan, found = plan_from_erpnext(
            self.store, self.erpnext_client, BOMS, WAREHOUSE
        )
        make_work_orders(
            self.store,
            self.erpnext_client,
            plan,
            found,
            BOMS,
            company="Example Oy",
            warehouse=WAREHOUSE,
            now=self.at,
            dry_run=False,
            unanswered={},
        )

    def ship(self, n: int, *fulfillments: Node) -> BookingPass:
        """Order `n` with `fulfillments`, all it has, and the next pass."""
        self.shop.update(n, self.at, fulfillments=list(fulfillments))
        return self.step()

    def step(self, *, dry_run: bool = False) -> BookingPass:
        """The next pass, a minute later."""
        self.at += MINUTE
        builds = partial(
            book_builds,
            self.store,
            self.erpnext_client,
            warehouse=WAREHOUSE,
            now=self.at,
            dry_run=dry_run,
        )
        return self.run(self.at, builds=builds)

    def cancelled_in_shopify(self, n: int) -> None:
        self.shop.update(n, self.at, cancelledAt=f"{self.at:%Y-%m-%dT%H:%M:%SZ}")
        self.step()

    def work_order(self, line: str) -> Document:
        (found,) = [
            w
            for w in self.erpnext.of("Work Order")
            if w["sales_order_item"] == line and w["docstatus"] == 1
        ]
        return found

    def entries(self, docstatus: int = 1) -> list[tuple[object, object]]:
        """The Work Order and quantity of each Stock Entry in `docstatus`."""
        return [
            (e["work_order"], e["fg_completed_qty"])
            for e in self.erpnext.of(ENTRY)
            if e["docstatus"] == docstatus
        ]

    def delivered(self) -> int:
        return len(self.erpnext.submitted(NOTE))

    def shortfall(self) -> StoredProblem:
        (problem,) = self.open_of(ProblemKind.ORDER_STOCK_SHORTFALL)
        return problem

    def built(self, n: int = ORDER) -> list[object]:
        """The entries on order `n`'s record."""
        return [
            e.detail["stock entry"]
            for e in order_record(self.store, str(n))
            if e.action == BUILT_RECORD_ACTION
        ]

    def entry_requests(self) -> int:
        asked = [r for r in self.erpnext.requests if r[1] == ENTRY]
        return len(asked) + len(self.erpnext.made_entries)


@pytest.fixture
def shop(tmp_path: Path) -> Iterator[Shop]:
    shop = Shop(tmp_path / "connector.sqlite3")
    yield shop
    shop.store.close()


def second_line(qty: int = 1) -> Node:
    """A line item of its own, number 3, for the variant of line item 1."""
    sale = product_sale(3, qty, f"{qty * 20}.00")
    line = sale["lineItem"]
    assert isinstance(line, dict)
    line["variant"] = {"id": variant(1)}
    return sale


# What a shipment books


def test_a_short_shipment_books_its_build_and_is_delivered(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    made = shop.work_order("SO-0001-I1")

    result = shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert result.progressed == (str(ORDER),)
    (entry,) = shop.erpnext.submitted(ENTRY)
    assert (entry["work_order"], entry["fg_completed_qty"]) == (made["name"], 1)
    assert entry[CONNECTOR_KEY_FIELD] == (
        f"{fulfillment_key(1)}:stock-entry:{made['name']}"
    )
    # As ERPNext made it: parts, finished item and cost rows.
    expected = shop.erpnext.stock_entry(made, 1)
    assert entry["items"] == expected["items"]
    assert entry["additional_costs"] == expected["additional_costs"]
    assert made["status"] == "Completed"
    assert shop.delivered() == 1
    assert shop.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []
    record = order_record(shop.store, str(ORDER))[-2:]
    assert [e.action for e in record] == [BUILT_RECORD_ACTION, "delivered"]
    assert record[0].detail == {
        "event": fulfillment_key(1),
        "stock entry": entry["name"],
        "work order": made["name"],
        "item": X,
        "qty": 1,
    }


def test_a_shipment_stock_covers_books_nothing(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    shop.erpnext.bins[X] = 1
    before = shop.entry_requests()

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert shop.delivered() == 1
    assert shop.entry_requests() == before == 0


def test_only_the_units_stock_lacks_are_built(shop: Shop) -> None:
    shop.order(ORDER, (1, 3))
    shop.erpnext.bins[X] = 1

    shop.ship(ORDER, shipped(1, [(1, 3)], at=shop.at))

    assert [qty for _, qty in shop.entries()] == [2]
    assert shop.delivered() == 1


def test_partial_shipments_book_their_share_of_one_work_order(shop: Shop) -> None:
    shop.order(ORDER, (1, 3))
    name = shop.work_order("SO-0001-I1")["name"]
    first = shipped(1, [(1, 1)], at=shop.at)
    shop.ship(ORDER, first)

    shop.ship(ORDER, first, shipped(2, [(1, 2)], at=shop.at))

    assert shop.entries() == [(name, 1), (name, 2)]
    assert shop.delivered() == 2


def test_a_cancelled_orders_output_serves_after_the_orders_own(shop: Shop) -> None:
    shop.order(OTHER, (1, 1))
    shop.order(ORDER, (1, 1))
    shop.cancelled_in_shopify(OTHER)
    # The order's second unit is what the cancelled order's Work Order makes.
    order = shop.erpnext.doc("Sales Order", "SO-0002")
    rows = order["items"]
    assert isinstance(rows, list)
    rows[0]["qty"] = 2
    own, spare = shop.work_order("SO-0002-I1"), shop.work_order("SO-0001-I1")

    shop.ship(ORDER, shipped(1, [(1, 2)], at=shop.at))

    assert shop.entries() == [(own["name"], 1), (spare["name"], 1)]
    assert shop.delivered() == 1
    assert len(shop.built()) == 2


def test_a_work_order_another_open_order_needs_is_left_to_it(shop: Shop) -> None:
    shop.order(OTHER, (1, 1))
    shop.order(ORDER, (1, 1))
    shop.erpnext.cancel("Work Order", shop.work_order("SO-0002-I1")["name"])

    result = shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert result.failed == (str(ORDER),)
    assert shop.erpnext.of(ENTRY) == []
    details = shop.shortfall().details
    assert details[SHORT_ITEMS_CONTEXT] == f"{X}: 1"
    assert details[UNCOVERED_CONTEXT] == f"{X}: 1"


def test_the_shipped_lines_work_order_is_used(shop: Shop) -> None:
    # The first line ships from stock, which leaves its Work Order open.
    shop.place(ORDER, [product_sale(1, 1, "10.00"), second_line()])
    shop.step()
    shop.make_work_orders()
    shop.erpnext.bins[X] = 1
    first = shipped(1, [(1, 1)], at=shop.at)
    shop.ship(ORDER, first)
    assert shop.erpnext.of(ENTRY) == []

    shop.ship(ORDER, first, shipped(2, [(3, 1)], at=shop.at))

    assert shop.entries() == [(shop.work_order("SO-0001-I2")["name"], 1)]


def test_the_orders_other_lines_work_order_serves_when_its_own_is_gone(
    shop: Shop,
) -> None:
    shop.place(ORDER, [product_sale(1, 1, "10.00"), second_line()])
    shop.step()
    shop.make_work_orders()
    shop.erpnext.cancel("Work Order", shop.work_order("SO-0001-I1")["name"])

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert shop.entries() == [(shop.work_order("SO-0001-I2")["name"], 1)]


def test_a_hand_made_work_order_is_never_booked(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    made = shop.work_order("SO-0001-I1")
    made[CONNECTOR_KEY_FIELD] = None

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert shop.erpnext.of(ENTRY) == []
    details = shop.shortfall().details
    assert details[COVERED_BY_CONTEXT] == made["name"]
    assert UNCOVERED_CONTEXT not in details
    assert email_due_at(shop.shortfall(), ORDERS) == (
        shop.at + ORDERS.shortfall_email_delay
    )


def test_a_shortfall_covered_by_hand_in_part_is_due_at_once(shop: Shop) -> None:
    shop.order(ORDER, (1, 1), (2, 1))
    made = shop.work_order("SO-0001-I1")
    made[CONNECTOR_KEY_FIELD] = None
    shop.erpnext.cancel("Work Order", shop.work_order("SO-0001-I2")["name"])

    shop.ship(ORDER, shipped(1, [(1, 1), (2, 1)], at=shop.at))

    details = shop.shortfall().details
    assert details[SHORT_ITEMS_CONTEXT] == f"{X}: 1, {Y}: 1"
    assert details[COVERED_BY_CONTEXT] == made["name"]
    assert details[UNCOVERED_CONTEXT] == f"{Y}: 1"
    assert email_due_at(shop.shortfall(), ORDERS) is None


def test_a_booked_build_keeps_the_delay_of_units_covered_by_hand(shop: Shop) -> None:
    shop.order(ORDER, (1, 2))
    made = shop.work_order("SO-0001-I1")
    made["qty"] = 1
    by_hand = {**made, "name": "WO-0099", CONNECTOR_KEY_FIELD: None}
    shop.erpnext.docs["Work Order"].append(by_hand)
    opened = shop.at + MINUTE
    shop.ship(ORDER, shipped(1, [(1, 2)], at=shop.at))
    assert shop.entries() == [(made["name"], 1)]

    # The next try finds the build booked, and the other unit still short.
    for _ in range(2):
        details = shop.shortfall().details
        assert details[SHORT_ITEMS_CONTEXT] == f"{X}: 1"
        assert details[COVERED_BY_CONTEXT] == "WO-0099"
        assert email_due_at(shop.shortfall(), ORDERS) == (
            opened + ORDERS.shortfall_email_delay
        )
        shop.step()


def test_a_build_is_booked_beside_an_item_nothing_covers(shop: Shop) -> None:
    shop.order(ORDER, (1, 1), (2, 1))
    shop.erpnext.cancel("Work Order", shop.work_order("SO-0001-I2")["name"])

    shop.ship(ORDER, shipped(1, [(1, 1), (2, 1)], at=shop.at))

    (entry,) = shop.erpnext.submitted(ENTRY)
    assert shop.built() == [entry["name"]]
    assert shop.delivered() == 0
    details = shop.shortfall().details
    assert details[SHORT_ITEMS_CONTEXT] == f"{Y}: 1"
    assert details[UNCOVERED_CONTEXT] == f"{Y}: 1"

    # The next try has X in stock and books it no second time.
    shop.step()
    assert len(shop.erpnext.of(ENTRY)) == 1
    shop.erpnext.bins[Y] = 1
    shop.step()
    assert shop.delivered() == 1
    assert len(shop.built()) == 1


def test_a_delivery_note_refused_again_is_tried_no_third_time(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    shop.erpnext.shortages.add(X)

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert shop.erpnext.writes.count(("submit", NOTE)) == 2
    assert len(shop.built()) == 1
    assert shop.shortfall().details["Reason"].startswith("ERPNext has too little")
    # The unit is booked, so only a reservation can keep the note from it.
    assert shop.shortfall().details[IN_STOCK_CONTEXT] == IN_STOCK
    assert email_due_at(shop.shortfall(), ORDERS) is None


def test_a_shipment_refused_with_its_units_in_stock_is_due_at_once(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 1))
    shop.erpnext.bins[X] = 1
    shop.erpnext.shortages.add(X)

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    details = shop.shortfall().details
    assert details[IN_STOCK_CONTEXT] == IN_STOCK
    assert {SHORT_ITEMS_CONTEXT, UNCOVERED_CONTEXT, ENTRIES_CONTEXT}.isdisjoint(details)
    assert email_due_at(shop.shortfall(), ORDERS) is None
    assert shop.erpnext.of(ENTRY) == []

    shop.erpnext.shortages.clear()
    shop.step()
    assert shop.delivered() == 1


def test_in_dry_run_no_stock_entry_is_asked_for(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    made = shop.work_order("SO-0001-I1")
    shop.shop.update(ORDER, shop.at, fulfillments=[shipped(1, [(1, 1)], at=shop.at)])

    shop.step(dry_run=True)
    shop.step(dry_run=True)

    assert shop.entry_requests() == 0
    assert shop.shortfall().details[COVERED_BY_CONTEXT] == made["name"]


# Entries ERPNext refuses


def refused_draft(shop: Shop) -> Document:
    """The draft of order 1001's shipment, refused for a part out of stock."""
    shop.order(ORDER, (1, 1))
    shop.erpnext.shortages.add(PART)
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    (draft,) = shop.erpnext.of(ENTRY)
    assert draft["docstatus"] == 0
    return draft


def test_a_part_out_of_stock_names_the_draft_and_keeps_the_reason(
    shop: Shop,
) -> None:
    draft = refused_draft(shop)

    details = shop.shortfall().details
    assert details[UNCOVERED_CONTEXT] == f"{X}: 1"
    assert details[ENTRIES_CONTEXT] == (
        f"{draft['name']} for {draft['work_order']} ({X}: 1): refused"
        f" (417 NegativeStockError), short of part {PART}"
    )
    assert email_due_at(shop.shortfall(), ORDERS) is None
    assert shop.built() == []
    (message,) = shop.store.execute("SELECT message FROM order_messages").fetchone()
    assert f"units of Item {PART} needed" in message
    assert not any("needed in" in value for value in details.values())


def test_the_short_part_of_an_edited_draft_is_named(shop: Shop) -> None:
    draft = refused_draft(shop)
    rows = draft["items"]
    assert isinstance(rows, list)
    rows[0]["item_code"] = SUBSTITUTE
    shop.erpnext.shortages.add(SUBSTITUTE)

    shop.step()

    entries = shop.shortfall().details[ENTRIES_CONTEXT]
    assert entries.endswith(f"short of part {SUBSTITUTE}")


def test_a_refusal_whose_draft_cannot_be_read_names_no_part(shop: Shop) -> None:
    refused_draft(shop)
    shop.erpnext.refused_docs.add(ENTRY)

    result = shop.step()

    assert result.failed == (str(ORDER),)
    entries = shop.shortfall().details[ENTRIES_CONTEXT]
    assert entries.endswith("refused (417 NegativeStockError)")


@pytest.mark.parametrize(
    ("text", "codes", "part"),
    [
        ("1.0 units of Item P-1 needed in Warehouse Stores - T", ["P-1", "P-2"], "P-1"),
        ("units of <a href='/app/item/P%201'>Item P 1</a> needed", ["P 1"], "P 1"),
        ("units of Item A&amp;B: Bolt needed", ["A&B"], "A&B"),
        # The longest code that fits, and never a piece of another one.
        ("units of Item P-1-L needed", ["P-1", "P-1-L"], "P-1-L"),
        ("units of Item P-10 needed", ["P-1"], ""),
        ("units of Item P-1.5 needed", ["P-1"], ""),
        # A quantity reads like a numeric code: which is the part is unsure.
        ("2 units of Item 77 needed", ["2", "77"], ""),
        ("Customer Jane Doe is over the credit limit", ["P-1"], ""),
        (None, ["P-1"], ""),
        ("units of Item P-1 needed", [], ""),
    ],
)
def test_only_a_known_item_code_is_taken_from_a_refusal(
    text: str | None, codes: list[str], part: str
) -> None:
    assert named_part(text, codes) == part


def test_a_refused_draft_is_submitted_once_the_part_is_there(shop: Shop) -> None:
    draft = refused_draft(shop)
    shop.step()
    assert shop.erpnext.of(ENTRY) == [draft]
    shop.erpnext.shortages.clear()

    shop.step()

    assert draft["docstatus"] == 1
    assert shop.delivered() == 1
    assert shop.built() == [draft["name"]]
    # The entry's own draft stands, so ERPNext is asked for no second one.
    assert len(shop.erpnext.made_entries) == 1


def test_a_draft_a_person_edited_is_submitted_with_the_edit(shop: Shop) -> None:
    draft = refused_draft(shop)
    rows = draft["items"]
    assert isinstance(rows, list)
    rows[0]["item_code"] = SUBSTITUTE

    shop.step()

    (entry,) = shop.erpnext.submitted(ENTRY)
    assert entry["items"] == rows
    assert rows[0]["item_code"] == SUBSTITUTE
    assert shop.delivered() == 1


def test_a_missing_cost_account_leaves_a_named_draft(shop: Shop) -> None:
    shop.erpnext.operating_cost_account = None
    shop.order(ORDER, (1, 1))

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert (
        shop.shortfall()
        .details[ENTRIES_CONTEXT]
        .endswith(": refused (417 ValidationError)")
    )
    (message,) = shop.store.execute("SELECT message FROM order_messages").fetchone()
    assert "Account is required" in message


def test_a_draft_for_another_quantity_is_replaced(shop: Shop) -> None:
    shop.order(ORDER, (1, 2))
    shop.erpnext.shortages.add(PART)
    shop.ship(ORDER, shipped(1, [(1, 2)], at=shop.at))
    assert [qty for _, qty in shop.entries(0)] == [2]
    shop.erpnext.shortages.clear()
    shop.erpnext.bins[X] = 1

    shop.step()

    assert shop.entries(0) == []
    assert [qty for _, qty in shop.entries()] == [1]
    assert shop.delivered() == 1


def test_a_refused_draft_of_a_stopped_work_order_is_deleted(shop: Shop) -> None:
    draft = refused_draft(shop)
    shop.erpnext.set_work_order(draft["work_order"], status="Stopped")

    shop.step()

    assert shop.erpnext.of(ENTRY) == []
    details = shop.shortfall().details
    assert details[UNCOVERED_CONTEXT] == f"{X}: 1"
    assert ENTRIES_CONTEXT not in details
    assert shop.delivered() == 0


@pytest.mark.parametrize("status", [400, 417])
def test_a_draft_erpnext_will_not_delete_stops_the_bookings(
    shop: Shop, status: int
) -> None:
    shop.order(ORDER, (1, 2))
    shop.erpnext.shortages.add(PART)
    shop.ship(ORDER, shipped(1, [(1, 2)], at=shop.at))
    (draft,) = shop.erpnext.of(ENTRY)
    shop.erpnext.shortages.clear()
    shop.erpnext.bins[X] = 1
    shop.erpnext.delete_answers = [status]

    shop.step()

    assert shop.erpnext.of(ENTRY) == [draft]
    assert draft["docstatus"] == 0
    details = shop.shortfall().details
    assert details[UNCOVERED_CONTEXT] == f"{X}: 1"
    assert str(draft["name"]) in details[ENTRIES_CONTEXT]


@pytest.mark.parametrize(
    "change",
    [
        {"work_order": "WO-0099"},
        {"fg_completed_qty": 2},
        {"purpose": "Material Transfer for Manufacture"},
        {"items": []},
        {"items": [{"item_code": Y, "qty": 1, "is_finished_item": 1}]},
        {"items": [{"item_code": X, "qty": 2, "is_finished_item": 1}]},
    ],
)
def test_an_answer_for_something_else_is_not_inserted(
    shop: Shop, change: Document
) -> None:
    shop.order(ORDER, (1, 1))
    shop.erpnext.made_changes = change

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert ("insert", ENTRY) not in shop.erpnext.writes
    details = shop.shortfall().details
    assert details[UNCOVERED_CONTEXT] == f"{X}: 1"
    assert f"no draft for WO-0001 ({X}: 1): refused" in details[ENTRIES_CONTEXT]


def test_an_answer_with_two_finished_items_is_not_inserted(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    made = shop.erpnext.stock_entry(shop.work_order("SO-0001-I1"), 1)
    rows = made["items"]
    assert isinstance(rows, list)
    shop.erpnext.made_changes = {"items": [*rows, rows[-1]]}

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert ("insert", ENTRY) not in shop.erpnext.writes


# When a held-up build is emailed


def emailed(shop: Shop) -> StoredProblem:
    """The shortfall, whose pending email is now delivered."""
    problem = shop.shortfall()
    assert problem.email_pending
    record_delivered(shop.store, problem)
    return problem


def shipped_before_its_work_order(shop: Shop) -> None:
    """Order 1001's shipment, emailed as short before its Work Order exists."""
    shop.place(ORDER, [product_sale(1, 1, "10.00")])
    shop.step()
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    assert HELD_UP_DETAIL not in emailed(shop).details
    shop.make_work_orders()


def test_a_build_refused_after_the_shortfalls_email_is_emailed_once(
    shop: Shop,
) -> None:
    shipped_before_its_work_order(shop)
    shop.erpnext.shortages.add(PART)

    shop.step()

    name = shop.work_order("SO-0001-I1")["name"]
    assert email_due_at(shop.shortfall(), ORDERS) is None
    assert emailed(shop).details[HELD_UP_DETAIL] == f"{name}: refused"

    shop.step()
    assert not shop.shortfall().email_pending


def test_a_draft_blocking_after_the_shortfalls_email_is_emailed_once(
    shop: Shop,
) -> None:
    shipped_before_its_work_order(shop)
    name = shop.work_order("SO-0001-I1")["name"]
    shop.erpnext.book_by_hand(name, submit=False)

    shop.step()

    assert emailed(shop).details[HELD_UP_DETAIL] == f"{name}: another draft"
    shop.step()
    assert not shop.shortfall().email_pending


def test_an_entry_cancelled_after_the_shortfalls_email_is_emailed_once(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 1), (2, 1))
    shop.erpnext.cancel("Work Order", shop.work_order("SO-0001-I2")["name"])
    shop.ship(ORDER, shipped(1, [(1, 1), (2, 1)], at=shop.at))
    emailed(shop)
    (entry,) = shop.erpnext.submitted(ENTRY)
    shop.erpnext.cancel(ENTRY, entry["name"])

    shop.step()

    held_up = emailed(shop).details[HELD_UP_DETAIL]
    assert held_up == f"{entry['work_order']}: cancelled"
    shop.step()
    assert not shop.shortfall().email_pending


def test_a_try_that_cannot_read_the_entries_repeats_no_email(shop: Shop) -> None:
    refused_draft(shop)
    held_up = emailed(shop).details[HELD_UP_DETAIL]

    for refused in (True, False, True, False):
        lists = shop.erpnext.refused_lists
        (lists.add if refused else lists.discard)(ENTRY)
        shop.step()

        problem = shop.shortfall()
        assert problem.details[UNCOVERED_CONTEXT].startswith("unknown") is refused
        assert problem.details[HELD_UP_DETAIL] == held_up
        assert not problem.email_pending


def test_a_changed_reason_or_draft_of_a_refusal_repeats_no_email(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 2))
    shop.erpnext.shortages.add(PART)
    shop.ship(ORDER, shipped(1, [(1, 2)], at=shop.at))
    before = emailed(shop).details[ENTRIES_CONTEXT]
    # Another quantity in a new draft, refused for another reason.
    shop.erpnext.bins[X] = 1
    shop.erpnext.operating_cost_account = None

    shop.step()

    problem = shop.shortfall()
    assert problem.details[ENTRIES_CONTEXT] != before
    assert not problem.email_pending


def test_each_new_state_of_a_build_is_emailed_once(shop: Shop) -> None:
    draft = refused_draft(shop)
    emailed(shop)
    name = draft["work_order"]
    # A person deletes the draft and makes one of their own.
    shop.erpnext.docs[ENTRY].remove(draft)
    own = shop.erpnext.book_by_hand(name, submit=False)
    shop.step()
    held_up = emailed(shop).details[HELD_UP_DETAIL]
    assert held_up == f"{name}: another draft; {name}: refused"

    # Without theirs, the connector's is refused as before.
    shop.erpnext.docs[ENTRY].remove(own)
    shop.step()

    problem = shop.shortfall()
    assert ": refused" in problem.details[ENTRIES_CONTEXT]
    assert not problem.email_pending


def test_a_unit_booked_before_is_no_new_email(shop: Shop) -> None:
    shop.order(ORDER, (1, 1), (2, 1))
    shop.erpnext.cancel("Work Order", shop.work_order("SO-0001-I2")["name"])
    shop.ship(ORDER, shipped(1, [(1, 1), (2, 1)], at=shop.at))
    emailed(shop)
    shop.erpnext.bins[X] = 0

    shop.step()

    problem = shop.shortfall()
    assert "booked before" in problem.details[ENTRIES_CONTEXT]
    assert HELD_UP_DETAIL not in problem.details
    assert not problem.email_pending


def test_a_second_shortfall_of_an_order_starts_a_new_list_of_builds(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 1), (2, 1))
    shop.erpnext.shortages.add(PART)
    first = shipped(1, [(1, 1)], at=shop.at)
    shop.ship(ORDER, first)
    emailed(shop)
    shop.erpnext.shortages.clear()
    shop.step()
    assert shop.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []
    shop.erpnext.shortages.add(OTHER_PART)

    shop.ship(ORDER, first, shipped(2, [(2, 1)], at=shop.at))

    name = shop.work_order("SO-0001-I2")["name"]
    assert emailed(shop).details[HELD_UP_DETAIL] == f"{name}: refused"


def test_a_shortfall_without_a_held_up_build_keeps_its_fingerprint(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 1))
    shop.erpnext.cancel("Work Order", shop.work_order("SO-0001-I1")["name"])
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    problem = shop.shortfall()

    details = {k: problem.details[k] for k in ("Order", "Event", "Reason")}
    expected = Problem(problem.kind, problem.subject, details)
    assert problem.fingerprint == expected.fingerprint


@pytest.mark.parametrize("hand_made", [False, True])
def test_a_shortfall_whose_units_come_but_are_reserved(
    shop: Shop, hand_made: bool
) -> None:
    shop.order(ORDER, (1, 1))
    made = shop.work_order("SO-0001-I1")
    if hand_made:
        made[CONNECTOR_KEY_FIELD] = None
    else:
        shop.erpnext.cancel("Work Order", made["name"])
    shop.erpnext.shortages.add(X)
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    if hand_made:
        assert email_due_at(shop.shortfall(), ORDERS) is not None
    else:
        emailed(shop)
    shop.erpnext.bins[X] = 1

    shop.step()

    problem = shop.shortfall()
    assert problem.details[IN_STOCK_CONTEXT] == IN_STOCK
    # One emailed as short is not emailed again; a waiting one no longer waits.
    assert problem.email_pending is hand_made
    assert email_due_at(problem, ORDERS) is None


def test_reserved_units_shipped_elsewhere_are_emailed_once_more(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    shop.erpnext.cancel("Work Order", shop.work_order("SO-0001-I1")["name"])
    shop.erpnext.bins[X] = 1
    shop.erpnext.shortages.add(X)
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    assert STOCK_GONE_DETAIL not in emailed(shop).details
    shop.erpnext.bins[X] = 0

    shop.step()

    details = emailed(shop).details
    assert details[UNCOVERED_CONTEXT] == f"{X}: 1"
    assert STOCK_GONE_DETAIL in details
    assert email_due_at(shop.shortfall(), ORDERS) is None
    for stock in (1, 0):
        shop.erpnext.bins[X] = stock
        shop.step()
        assert not shop.shortfall().email_pending


# Other people's entries


def book_just_before(shop: Shop, action: str, name: object, qty: float) -> None:
    """A person books `qty` units of Work Order `name` in the moment before
    the connector's next `action` on a Stock Entry."""

    def book(before: str, doctype: str) -> None:
        if (before, doctype) == (action, ENTRY):
            shop.erpnext.before_write = None
            shop.erpnext.book_by_hand(name, qty)

    shop.erpnext.before_write = book


def test_a_person_booking_at_the_same_moment_makes_no_second_build(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 1))
    name = shop.work_order("SO-0001-I1")["name"]
    book_just_before(shop, "insert", name, 1)

    first = shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert first.failed == (str(ORDER),)
    assert (
        "DuplicateEntryForWorkOrderError" in (shop.shortfall().details[ENTRIES_CONTEXT])
    )

    shop.step()

    assert shop.delivered() == 1
    assert shop.entries() == [(name, 1)]
    assert shop.entries(0) == []
    assert shop.built() == []


@pytest.mark.parametrize(
    ("qty", "error"),
    [(2, "StockOverProductionError"), (3, "DuplicateEntryForWorkOrderError")],
)
def test_a_person_booking_beside_a_partial_draft_makes_no_second_build(
    shop: Shop, qty: float, error: str
) -> None:
    shop.order(ORDER, (1, 3))
    name = shop.work_order("SO-0001-I1")["name"]
    book_just_before(shop, "submit", name, qty)

    shop.ship(ORDER, shipped(1, [(1, 2)], at=shop.at))

    assert shop.entries(0) == [(name, 2)]
    assert error in shop.shortfall().details[ENTRIES_CONTEXT]

    shop.step()

    assert shop.delivered() == 1
    assert shop.entries() == [(name, qty)]
    assert shop.entries(0) == []
    assert shop.built() == []


def test_a_person_taking_part_of_the_work_order_first_is_not_overbooked(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 3))
    name = shop.work_order("SO-0001-I1")["name"]
    book_just_before(shop, "insert", name, 1)
    shop.ship(ORDER, shipped(1, [(1, 3)], at=shop.at))
    assert "StockOverProductionError" in shop.shortfall().details[ENTRIES_CONTEXT]

    shop.step()

    assert [qty for _, qty in shop.entries()] in ([1, 2], [2, 1])
    assert shop.entries(0) == []
    assert shop.delivered() == 1


def test_a_persons_draft_for_the_whole_work_order_is_named(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    name = shop.work_order("SO-0001-I1")["name"]
    draft = shop.erpnext.book_by_hand(name, submit=False)

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert shop.erpnext.of(ENTRY) == [draft]
    assert shop.erpnext.made_entries == []
    details = shop.shortfall().details
    assert details[UNCOVERED_CONTEXT] == f"{X}: 1"
    assert details[ENTRIES_CONTEXT] == (
        f"{draft['name']} for {name} ({X}: 1): another draft"
    )
    assert email_due_at(shop.shortfall(), ORDERS) is None


def test_the_units_of_a_persons_partial_draft_are_taken(shop: Shop) -> None:
    shop.order(ORDER, (1, 3))
    name = shop.work_order("SO-0001-I1")["name"]
    shop.erpnext.book_by_hand(name, 1, submit=False)

    shop.ship(ORDER, shipped(1, [(1, 3)], at=shop.at))

    assert shop.entries() == [(name, 2)]
    details = shop.shortfall().details
    assert details[SHORT_ITEMS_CONTEXT] == f"{X}: 1"
    assert "another draft" in details[ENTRIES_CONTEXT]


def test_another_shipments_refused_draft_holds_its_units(shop: Shop) -> None:
    """Orders 1002 and 1001 both short, one spare Work Order between them."""
    shop.order(1003, (1, 1))
    shop.cancelled_in_shopify(1003)
    shop.order(ORDER, (1, 1))
    shop.order(OTHER, (1, 1))
    for doc in shop.erpnext.submitted("Work Order")[1:]:
        shop.erpnext.cancel("Work Order", doc["name"])
    shop.erpnext.shortages.add(PART)
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    (draft,) = shop.erpnext.of(ENTRY)

    shop.ship(OTHER, shipped(2, [(1, 1)], at=shop.at))

    assert shop.erpnext.of(ENTRY) == [draft]
    problems = shop.open_of(ProblemKind.ORDER_STOCK_SHORTFALL)
    (other,) = [p for p in problems if p.subject == str(OTHER)]
    assert other.details[ENTRIES_CONTEXT] == (
        f"{draft['name']} for {draft['work_order']} ({X}: 1): another draft"
    )


def test_a_later_fulfillment_waits_behind_a_refused_draft(shop: Shop) -> None:
    shop.order(ORDER, (1, 2))
    shop.erpnext.shortages.add(PART)
    first = shipped(1, [(1, 1)], at=shop.at)
    second = shipped(2, [(1, 1)], at=shop.at + timedelta(seconds=1))

    shop.ship(ORDER, first, second)
    shop.step()

    assert [qty for _, qty in shop.entries(0)] == [1]
    shop.erpnext.shortages.clear()
    shop.step()
    assert [qty for _, qty in shop.entries()] == [1, 1]
    assert shop.delivered() == 2


# Entries a person cancelled


@pytest.mark.parametrize("deleted", [False, True])
def test_a_cancelled_entry_is_not_booked_again(shop: Shop, deleted: bool) -> None:
    shop.order(ORDER, (1, 1), (2, 1))
    shop.erpnext.shortages.add(OTHER_PART)
    shop.ship(ORDER, shipped(1, [(1, 1), (2, 1)], at=shop.at))
    (entry,) = shop.erpnext.submitted(ENTRY)
    shop.erpnext.cancel(ENTRY, entry["name"])
    if deleted:
        shop.erpnext.docs[ENTRY].remove(entry)
    shop.erpnext.shortages.clear()

    shop.step()

    # The other item is built; the cancelled one is left to the person.
    assert [e["work_order"] for e in shop.erpnext.submitted(ENTRY)] == [
        shop.work_order("SO-0001-I2")["name"]
    ]
    details = shop.shortfall().details
    assert shop.open_of(ProblemKind.ORDER_EVENT_HALTED) == []
    assert details[UNCOVERED_CONTEXT] == f"{X}: 1"
    assert details[ENTRIES_CONTEXT] == (
        f"{entry['name']} for {entry['work_order']} ({X}: 1): cancelled"
    )
    assert email_due_at(shop.shortfall(), ORDERS) is None

    shop.erpnext.bins[X] = 1
    shop.step()
    assert shop.delivered() == 1


def test_a_cancelled_entry_a_hand_made_work_order_covers_is_due_at_once(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 1))
    shop.erpnext.shortages.add(X)
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    (entry,) = shop.erpnext.submitted(ENTRY)
    shop.erpnext.cancel(ENTRY, entry["name"])
    by_hand = {**shop.work_order("SO-0001-I1"), "name": "WO-0099"}
    by_hand[CONNECTOR_KEY_FIELD] = None
    shop.erpnext.docs["Work Order"].append(by_hand)

    shop.step()

    details = shop.shortfall().details
    assert details[COVERED_BY_CONTEXT] == "WO-0099"
    assert UNCOVERED_CONTEXT not in details
    assert details[ENTRIES_CONTEXT].endswith(": cancelled")
    assert email_due_at(shop.shortfall(), ORDERS) is None


def test_a_cancelled_entry_sends_its_units_to_no_other_work_order(
    shop: Shop,
) -> None:
    shop.order(OTHER, (1, 1))
    shop.order(ORDER, (1, 1))
    shop.cancelled_in_shopify(OTHER)
    shop.erpnext.shortages.add(X)
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    (entry,) = shop.erpnext.submitted(ENTRY)
    shop.erpnext.cancel(ENTRY, entry["name"])
    shop.erpnext.shortages.clear()

    shop.step()

    assert shop.erpnext.submitted(ENTRY) == []
    assert "cancelled" in shop.shortfall().details[ENTRIES_CONTEXT]


@pytest.mark.parametrize("in_stock", [False, True])
def test_a_cancelled_entry_beside_a_unit_at_hand_is_not_built_elsewhere(
    shop: Shop, in_stock: bool
) -> None:
    shop.order(OTHER, (1, 1))
    if in_stock:
        sales = [product_sale(1, 2, "20.00"), product_sale(2, 1, "10.00")]
        rows = [(1, 2), (2, 1)]
    else:
        sales = [
            product_sale(1, 1, "10.00"),
            second_line(),
            product_sale(2, 1, "10.00"),
        ]
        rows = [(1, 1), (3, 1), (2, 1)]
    shop.place(ORDER, sales)
    shop.step()
    shop.make_work_orders()
    # The other order's Work Order is left with nothing that needs it.
    shop.cancelled_in_shopify(OTHER)
    shop.erpnext.bins[X] = 1 if in_stock else 0
    shop.erpnext.shortages.add(OTHER_PART)
    shop.ship(ORDER, shipped(1, rows, at=shop.at))
    entry = shop.erpnext.submitted(ENTRY)[-1]
    shop.erpnext.cancel(ENTRY, entry["name"])
    shop.erpnext.bins[X] = 1
    booked = shop.entries()

    shop.step()

    assert shop.entries() == booked
    details = shop.shortfall().details
    assert f"{X}: 1" in details[UNCOVERED_CONTEXT]
    assert f"{entry['name']} for {entry['work_order']}" in details[ENTRIES_CONTEXT]


def test_a_missing_unit_is_built_beside_a_cancelled_one(shop: Shop) -> None:
    shop.order(OTHER, (1, 1))
    shop.place(ORDER, [product_sale(1, 1, "10.00"), second_line()])
    shop.step()
    shop.make_work_orders()
    # The other order's Work Order is left with nothing that needs it.
    shop.cancelled_in_shopify(OTHER)
    shop.erpnext.shortages.add(X)
    shop.ship(ORDER, shipped(1, [(1, 1), (3, 1)], at=shop.at))
    kept, cancelled = shop.erpnext.submitted(ENTRY)
    shop.erpnext.cancel(ENTRY, cancelled["name"])
    # Another delivery took the unit of the entry that stands.
    shop.erpnext.bins[X] = 0

    shop.step()

    spare = shop.work_order("SO-0001-I1")["name"]
    assert shop.entries() == [(kept["work_order"], 1), (spare, 1)]
    details = shop.shortfall().details
    assert details[UNCOVERED_CONTEXT] == f"{X}: 1"
    named = f"{cancelled['name']} for {cancelled['work_order']}"
    assert named in details[ENTRIES_CONTEXT]


@pytest.mark.parametrize("qty", [1, 2])
def test_a_refused_draft_stays_when_a_cancelled_entry_is_replaced_by_hand(
    shop: Shop, qty: int
) -> None:
    shop.place(ORDER, [product_sale(1, 1, "10.00"), second_line(qty)])
    shop.step()
    shop.make_work_orders()
    shop.erpnext.shortages.add(PART)
    shop.ship(ORDER, shipped(1, [(1, 1), (3, qty)], at=shop.at))
    entry, draft = shop.erpnext.of(ENTRY)
    rows = entry["items"]
    assert isinstance(rows, list)
    rows[0]["item_code"] = SUBSTITUTE
    shop.step()
    assert (entry["docstatus"], draft["docstatus"]) == (1, 0)
    shop.erpnext.cancel(ENTRY, entry["name"])
    shop.erpnext.shortages.clear()
    shop.erpnext.book_by_hand(entry["work_order"])

    shop.step()

    # The missing units may be those the person replaces, so the connector
    # leaves the draft to them.
    assert draft in shop.erpnext.of(ENTRY)
    assert draft["docstatus"] == 0
    assert shop.delivered() == 0
    details = shop.shortfall().details
    assert details[UNCOVERED_CONTEXT] == f"{X}: {qty}"
    assert details[ENTRIES_CONTEXT].split("; ") == [
        f"{draft['name']} for {draft['work_order']} ({X}: {qty}): refused",
        f"{entry['name']} for {entry['work_order']} ({X}: 1): cancelled",
    ]

    draft["docstatus"] = 1
    shop.erpnext.bins[X] = 1 + qty
    shop.step()
    assert shop.delivered() == 1


# Lost answers


def booked_once(shop: Shop) -> None:
    """One entry for the one unit, on the record once, and one delivery."""
    assert [qty for _, qty in shop.entries()] == [1]
    assert shop.entries(0) == []
    assert len(shop.built()) == 1
    assert shop.delivered() == 1
    assert shop.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []


def lost(shop: Shop, action: str, doctype: str, *, late: bool) -> None:
    """Order 1001 with a spare Work Order beside its own, its shipment's next
    `action` unanswered and, with `late`, committed before the next pass."""
    shop.order(OTHER, (1, 1))
    shop.order(ORDER, (1, 1))
    shop.cancelled_in_shopify(OTHER)
    flags = {
        "insert": shop.erpnext.lost_inserts,
        "submit": shop.erpnext.lost_submits,
    }
    flags[action][doctype] = 1

    result = shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert result.unsettled == (str(ORDER),)
    assert shop.statuses()[fulfillment_key(1)] is EventStatus.PENDING
    if late:
        shop.erpnext.commit_late()


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize(
    ("action", "doctype"), [("insert", ENTRY), ("submit", ENTRY), ("submit", NOTE)]
)
def test_a_lost_answer_books_no_second_build(
    shop: Shop, action: str, doctype: str, late: bool
) -> None:
    lost(shop, action, doctype, late=late)

    shop.step()

    booked_once(shop)


def test_an_insert_committed_during_the_next_try_is_used(shop: Shop) -> None:
    lost(shop, "insert", ENTRY, late=False)

    def commit(before: str, doctype: str) -> None:
        if (before, doctype) == ("insert", ENTRY):
            shop.erpnext.before_write = None
            shop.erpnext.commit_late()

    shop.erpnext.before_write = commit

    shop.step()

    booked_once(shop)


def test_a_late_insert_for_another_quantity_is_not_submitted(shop: Shop) -> None:
    shop.order(ORDER, (1, 2))
    shop.erpnext.lost_inserts[ENTRY] = 1
    shop.ship(ORDER, shipped(1, [(1, 2)], at=shop.at))
    shop.erpnext.bins[X] = 1

    def commit(before: str, doctype: str) -> None:
        if (before, doctype) == ("insert", ENTRY):
            shop.erpnext.before_write = None
            shop.erpnext.commit_late()

    shop.erpnext.before_write = commit
    shop.step()
    assert shop.entries() == []

    shop.step()

    assert [qty for _, qty in shop.entries()] == [1]
    assert shop.entries(0) == []
    assert shop.delivered() == 1


def test_a_submit_committed_during_the_next_try_is_not_repeated(shop: Shop) -> None:
    lost(shop, "submit", ENTRY, late=False)

    def commit() -> None:
        # After the refused Delivery Note, once the draft was read.
        if shop.erpnext.requests[-1] == ("GET", "Bin"):
            shop.erpnext.hold = None
            shop.erpnext.commit_late()

    shop.erpnext.hold = commit

    shop.step()
    shop.step()

    booked_once(shop)


def test_a_submit_committed_just_before_it_is_sent_again_counts_once(
    shop: Shop,
) -> None:
    lost(shop, "submit", ENTRY, late=False)

    def commit(before: str, doctype: str) -> None:
        if (before, doctype) == ("submit", ENTRY):
            shop.erpnext.before_write = None
            shop.erpnext.commit_late()

    shop.erpnext.before_write = commit

    shop.step()

    booked_once(shop)
    assert shop.work_order("SO-0002-I1")["produced_qty"] == 1


def test_an_unrecorded_entry_of_a_still_short_shipment_is_recorded(
    shop: Shop,
) -> None:
    lost(shop, "submit", ENTRY, late=True)
    # Another order took the unit before the next try, and none is spare.
    shop.erpnext.bins[X] = 0
    shop.erpnext.cancel("Work Order", shop.work_order("SO-0001-I1")["name"])

    shop.step()

    assert [qty for _, qty in shop.entries()] == [1]
    assert len(shop.built()) == 1
    assert shop.delivered() == 0


def test_an_unrecorded_entry_of_a_withdrawn_shipment_is_recorded(
    shop: Shop,
) -> None:
    lost(shop, "submit", ENTRY, late=True)

    shop.ship(ORDER, shipped(1, [(1, 1)], "CANCELLED", updated=shop.at))

    assert len(shop.built()) == 1
    assert shop.erpnext.bins[X] == 1
    assert shop.delivered() == 0


def test_a_built_unit_another_order_took_is_replaced_from_a_spare_work_order(
    shop: Shop,
) -> None:
    lost(shop, "submit", NOTE, late=False)
    shop.erpnext.bins[X] = 0

    shop.step()

    own, spare = shop.work_order("SO-0002-I1"), shop.work_order("SO-0001-I1")
    assert shop.entries() == [(own["name"], 1), (spare["name"], 1)]
    assert len(shop.built()) == 2
    assert shop.delivered() == 1
    assert shop.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []


def test_a_built_unit_another_order_took_leaves_a_needed_work_order_alone(
    shop: Shop,
) -> None:
    shop.order(OTHER, (1, 1))
    shop.order(ORDER, (1, 1))
    own = shop.work_order("SO-0002-I1")["name"]
    shop.erpnext.lost_submits[NOTE] = 1
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    shop.erpnext.bins[X] = 0

    shop.step()

    assert shop.entries() == [(own, 1)]
    details = shop.shortfall().details
    assert details[UNCOVERED_CONTEXT] == f"{X}: 1"
    assert details[ENTRIES_CONTEXT].endswith(": booked before")


def test_an_order_that_shipped_a_waiting_orders_unit_gives_it_its_work_order(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 1), (2, 1))
    shop.order(OTHER, (1, 1))
    shop.erpnext.shortages.add(OTHER_PART)
    shop.ship(ORDER, shipped(1, [(1, 1), (2, 1)], at=shop.at))
    first, second = shop.work_order("SO-0001-I1"), shop.work_order("SO-0002-I1")
    assert shop.entries() == [(first["name"], 1)]
    # The other order ships that unit, and leaves its own Work Order open.
    shop.ship(OTHER, shipped(2, [(1, 1)], at=shop.at))
    assert shop.delivered() == 1
    assert shop.entries() == [(first["name"], 1)]
    shop.erpnext.shortages.clear()

    shop.step()

    third = shop.work_order("SO-0001-I2")
    assert sorted(map(str, (w for w, _ in shop.entries()))) == sorted(
        str(w["name"]) for w in (first, second, third)
    )
    assert shop.delivered() == 2
    assert shop.erpnext.bins[X] == shop.erpnext.bins[Y] == 0


@pytest.mark.parametrize(
    ("entry_at", "note_at"),
    [
        ("Work Order", "Work Order"),
        ("Work Order", "Stock Entry"),
        ("Work Order", "Bin"),
        # The entry is read as a draft, and found submitted once delivered.
        ("Bin", "Bin"),
    ],
)
def test_a_delivery_note_committed_during_the_reads_gets_no_second_build(
    shop: Shop, entry_at: str, note_at: str
) -> None:
    """The submits of the entry and then of the Delivery Note, each unanswered
    in an earlier try, commit while the next try reads what is missing."""
    shop.order(OTHER, (1, 1))
    shop.order(ORDER, (1, 1))
    shop.cancelled_in_shopify(OTHER)
    shop.erpnext.bins[X] = 1
    shop.erpnext.lost_submits[NOTE] = 1
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    # Another order takes the unit.
    shop.erpnext.bins[X] = 0
    shop.erpnext.lost_submits[ENTRY] = 1
    shop.step()
    refused = shop.erpnext.writes.count(("submit", NOTE))

    def commit() -> None:
        if shop.erpnext.writes.count(("submit", NOTE)) == refused:
            return
        last = shop.erpnext.requests[-1]
        if last == ("GET", entry_at):
            shop.erpnext.commit_late_submits(ENTRY)
        if last == ("GET", note_at):
            shop.erpnext.hold = None
            shop.erpnext.commit_late_submits(NOTE)

    shop.erpnext.hold = commit

    shop.step()

    booked_once(shop)
    assert shop.erpnext.bins[X] == 0


def test_a_shortfall_nothing_can_be_booked_for_reads_no_delivery_note(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 1))
    shop.erpnext.cancel("Work Order", shop.work_order("SO-0001-I1")["name"])

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    after_the_bins = []
    for request in reversed(shop.erpnext.requests):
        if request == ("GET", "Bin"):
            break
        after_the_bins.append(request)
    assert ("GET", NOTE) not in after_the_bins


def test_a_work_order_booked_for_a_shipment_gives_it_no_second_entry(
    shop: Shop,
) -> None:
    shop.order(ORDER, (1, 2))
    shop.erpnext.bins[X] = 1
    shop.erpnext.shortages.add(X)
    shop.ship(ORDER, shipped(1, [(1, 2)], at=shop.at))
    assert [qty for _, qty in shop.entries()] == [1]
    # The unit from stock is gone, and the Work Order has one left to make.
    shop.erpnext.shortages.clear()
    shop.erpnext.bins[X] = 1

    shop.step()

    assert [qty for _, qty in shop.entries()] == [1]
    assert len(shop.built()) == 1
    assert shop.shortfall().details[UNCOVERED_CONTEXT] == f"{X}: 1"


def test_a_later_work_orders_lost_insert_books_only_its_own_units(
    shop: Shop,
) -> None:
    shop.place(ORDER, [product_sale(1, 1, "10.00"), second_line()])
    shop.step()
    shop.make_work_orders()
    calls = 0

    def lose_the_second(before: str, doctype: str) -> None:
        nonlocal calls
        if (before, doctype) == ("insert", ENTRY):
            calls += 1
            if calls == 2:
                shop.erpnext.lost_inserts[ENTRY] = 1

    shop.erpnext.before_write = lose_the_second
    shop.ship(ORDER, shipped(1, [(1, 1), (3, 1)], at=shop.at))
    assert len(shop.entries()) == len(shop.built()) == 1

    shop.step()

    assert [qty for _, qty in shop.entries()] == [1, 1]
    assert len(shop.built()) == 2
    assert shop.delivered() == 1


@pytest.mark.parametrize("outage", ["failing_lists", "unreachable_lists"])
def test_an_outage_reading_entries_leaves_the_shipment_pending(
    shop: Shop, outage: str
) -> None:
    shop.order(ORDER, (1, 1))
    lists: dict[str, set[str]] = {
        "failing_lists": shop.erpnext.failing_lists,
        "unreachable_lists": shop.erpnext.unreachable_lists,
    }
    lists[outage].add(ENTRY)

    result = shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert result.ended
    assert shop.erpnext.of(ENTRY) == []
    assert shop.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []


@pytest.mark.parametrize("outage", ["make_fails", "make_unreachable"])
def test_an_outage_making_the_entry_leaves_the_shipment_pending(
    shop: Shop, outage: str
) -> None:
    shop.order(ORDER, (1, 1))
    setattr(shop.erpnext, outage, True)

    result = shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert result.ended
    assert shop.statuses()[fulfillment_key(1)] is EventStatus.PENDING
    assert shop.erpnext.of(ENTRY) == []
    assert shop.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []

    setattr(shop.erpnext, outage, False)
    shop.step()

    booked_once(shop)


def test_entries_erpnext_refuses_to_list_book_nothing(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    shop.erpnext.refused_lists.add(ENTRY)

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))

    assert shop.erpnext.of(ENTRY) == []
    assert shop.shortfall().details[UNCOVERED_CONTEXT].startswith("unknown")


def test_an_entry_stored_without_its_key_halts_the_order(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    shop.erpnext.drops_key.add(ENTRY)

    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    shop.step()

    assert len(shop.erpnext.of(ENTRY)) == 1
    (halted,) = shop.open_of(ProblemKind.ORDER_EVENT_HALTED)
    assert "Stock Entry STE-0001" in halted.details["Halted on"]


# Drafts nothing needs any more


def test_a_shipment_delivered_from_stock_deletes_its_draft(shop: Shop) -> None:
    draft = refused_draft(shop)
    shop.erpnext.bins[X] = 1

    shop.step()

    assert shop.delivered() == 1
    assert shop.erpnext.of(ENTRY) == []
    last = order_record(shop.store, str(ORDER))[-1]
    assert last.detail["deleted manufacture drafts"] == draft["name"]


def test_a_draft_refused_in_the_pass_that_delivers_is_deleted(shop: Shop) -> None:
    shop.order(ORDER, (1, 1), (2, 1))
    shop.erpnext.shortages.add(PART)
    submits = 0

    def restock(before: str, doctype: str) -> None:
        nonlocal submits
        if (before, doctype) == ("submit", NOTE):
            submits += 1
            if submits == 2:
                shop.erpnext.bins[X] = 1

    shop.erpnext.before_write = restock

    shop.ship(ORDER, shipped(1, [(1, 1), (2, 1)], at=shop.at))

    assert shop.delivered() == 1
    assert shop.entries(0) == []
    assert shop.entries() == [(shop.work_order("SO-0001-I2")["name"], 1)]


def test_a_hand_made_delivery_note_deletes_the_draft(shop: Shop) -> None:
    refused_draft(shop)
    shop.erpnext.docs[NOTE].append(hand_made_note())

    shop.step()

    assert shop.erpnext.of(ENTRY) == []
    assert shop.statuses()[fulfillment_key(1)] is EventStatus.APPLIED


def test_a_shipment_cancelled_while_short_deletes_the_draft(shop: Shop) -> None:
    refused_draft(shop)

    shop.ship(ORDER, shipped(1, [(1, 1)], "CANCELLED", updated=shop.at))

    assert shop.erpnext.of(ENTRY) == []
    assert shop.erpnext.of(NOTE) == []
    assert shop.statuses()[fulfillment_key(1)] is EventStatus.SKIPPED


def test_a_draft_left_after_an_outage_deleting_it_is_deleted_later(
    shop: Shop,
) -> None:
    refused_draft(shop)
    shop.erpnext.bins[X] = 1
    shop.erpnext.delete_answers = [503]

    result = shop.step()
    assert result.ended
    assert shop.delivered() == 1

    shop.step()

    assert shop.erpnext.of(ENTRY) == []
    assert shop.statuses()[fulfillment_key(1)] is EventStatus.APPLIED


def test_a_draft_erpnext_will_not_delete_does_not_hold_the_delivery(
    shop: Shop,
) -> None:
    refused_draft(shop)
    shop.erpnext.bins[X] = 1
    shop.erpnext.delete_answers = [417]

    result = shop.step()

    assert result.progressed == (str(ORDER),)
    assert shop.delivered() == 1


def test_a_build_outlives_its_cancelled_shipment(shop: Shop) -> None:
    shop.order(ORDER, (1, 1))
    shop.ship(ORDER, shipped(1, [(1, 1)], at=shop.at))
    cancelled = shipped(1, [(1, 1)], "CANCELLED", updated=shop.at)

    shop.ship(ORDER, cancelled, shipped(2, [(1, 1)], at=shop.at))

    assert [n["docstatus"] for n in shop.erpnext.of(NOTE)] == [2, 1]
    booked_once(shop)


def test_a_name_used_again_after_a_deleted_draft_is_another_entry(
    shop: Shop,
) -> None:
    draft = refused_draft(shop)
    shop.erpnext.bins[X] = 1
    shop.step()
    shop.erpnext.shortages.clear()
    shop.order(OTHER, (1, 1))

    shop.ship(OTHER, shipped(2, [(1, 1)], at=shop.at))

    (entry,) = shop.erpnext.submitted(ENTRY)
    assert entry["name"] == draft["name"]
    assert shop.built(ORDER) == []
    assert shop.built(OTHER) == [entry["name"]]
