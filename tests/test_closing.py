import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import datetime
from pathlib import Path

import pytest
from erpnext_documents import FakeDocuments, fake_erpnext
from helpers import make_config, make_orders_config
from order_ledger import (
    FULFILLMENT,
    NOW,
    ORDER_ID,
    ORDER_NAME,
    OTHER_ORDER_ID,
    SECOND,
    add_event,
    add_order,
    add_placement,
)

from shopify_erpnext_connector.closing import (
    WORK_ORDERS_LEFT_RECORD_ACTION,
    close_finished_orders,
    closed_by_connector,
)
from shopify_erpnext_connector.erpnext import ErpNextClient
from shopify_erpnext_connector.intake import EventStatus, append_record, order_record
from shopify_erpnext_connector.problems import ProblemKind, get_problem
from shopify_erpnext_connector.store import open_store, utc_timestamp

SALES_ORDER = "SO-0001"
CANCELLATION = f"gid://shopify/Order/{ORDER_ID}"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_store(tmp_path / "connector.sqlite3")
    yield connection
    connection.close()


@pytest.fixture
def documents() -> FakeDocuments:
    return FakeDocuments(
        docs={
            "Sales Order": [
                {
                    "name": SALES_ORDER,
                    "docstatus": 1,
                    "status": "To Deliver and Bill",
                    "items": [],
                }
            ]
        }
    )


@pytest.fixture
def erpnext(documents: FakeDocuments) -> ErpNextClient:
    config = replace(make_config(), orders=make_orders_config())
    return fake_erpnext(config, documents)


def seed(
    store: sqlite3.Connection,
    *,
    lines: list[tuple[int, int]],
    fulfillments: tuple[str, ...] = (),
    read_at: datetime = NOW,
    marked: bool = True,
) -> None:
    """Order #1001, booked as SO-0001, read at `read_at` with line items of
    (current, unfulfilled) quantities and the listed fulfillment IDs."""
    add_order(store, sales_order=SALES_ORDER, sales_invoice="SI-0001")
    add_placement(store)
    line_items = [
        {
            "id": f"gid://shopify/LineItem/{n}",
            "current_quantity": c,
            "unfulfilled_quantity": u,
        }
        for n, (c, u) in enumerate(lines, start=1)
    ]
    store.execute(
        "UPDATE orders SET line_items = ?, fulfillment_ids = ?, read_at = ?,"
        " close_check_due = ?",
        (
            json.dumps(line_items),
            json.dumps(list(fulfillments)),
            utc_timestamp(read_at),
            int(marked),
        ),
    )


def cancel(store: sqlite3.Connection) -> None:
    add_event(
        store,
        CANCELLATION,
        state="CANCELLED",
        source="cancellation",
        kind="CANCELLATION",
        status=EventStatus.MANUAL,
        at=1,
    )


def ship(store: sqlite3.Connection, status: EventStatus) -> None:
    add_event(
        store,
        FULFILLMENT,
        state="SUCCESS",
        source="fulfillment",
        kind="FULFILLMENT",
        stream="fulfillment",
        status=status,
    )


def marked(store: sqlite3.Connection) -> bool:
    row = store.execute("SELECT close_check_due FROM orders").fetchone()
    return bool(row[0])


def status(documents: FakeDocuments) -> object:
    return documents.doc("Sales Order", SALES_ORDER)["status"]


def close_problem(store: sqlite3.Connection) -> dict[str, str] | None:
    found = get_problem(store, ProblemKind.ORDER_CLOSE_FAILED, ORDER_ID)
    if found is None or found.resolved_at is not None:
        return None
    return dict(found.details)


def test_a_cancelled_order_read_in_the_pass_is_closed(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)

    close_finished_orders(store, erpnext, NOW)

    assert status(documents) == "Closed"
    assert not marked(store)
    (entry,) = [e for e in order_record(store, ORDER_ID) if e.action == "closed"]
    assert entry.detail == {
        "sales order": SALES_ORDER,
        "reason": "cancelled in Shopify",
    }


@pytest.mark.parametrize(
    "line", [(0, 1), (1, 0), (0, 0)], ids=["refunded", "shipped", "both"]
)
def test_lines_with_nothing_left_to_fulfil_close_the_order(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    line: tuple[int, int],
) -> None:
    seed(store, lines=[line, (0, 2)])

    close_finished_orders(store, erpnext, NOW)

    assert status(documents) == "Closed"
    (entry,) = [e for e in order_record(store, ORDER_ID) if e.action == "closed"]
    assert entry.detail["reason"] == "nothing left to fulfil in Shopify"


def test_a_line_left_to_fulfil_keeps_the_order_open_and_marked(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(0, 1), (1, 1)])

    close_finished_orders(store, erpnext, NOW)

    assert documents.status_updates == []
    assert marked(store)


def test_a_listed_fulfillment_without_its_event_holds_the_close(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 0)], fulfillments=(FULFILLMENT,))

    close_finished_orders(store, erpnext, NOW)

    assert documents.status_updates == []
    assert marked(store)


@pytest.mark.parametrize("held", [EventStatus.PENDING, EventStatus.FAILED])
def test_a_fulfillment_not_yet_booked_holds_the_close(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    held: EventStatus,
) -> None:
    seed(store, lines=[(1, 0)], fulfillments=(FULFILLMENT,))
    cancel(store)
    ship(store, held)

    close_finished_orders(store, erpnext, NOW)

    assert documents.status_updates == []
    assert marked(store)


def test_a_booked_fulfillment_lets_the_close_go_ahead(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 0)], fulfillments=(FULFILLMENT,))
    ship(store, EventStatus.APPLIED)

    close_finished_orders(store, erpnext, NOW)

    assert status(documents) == "Closed"


def test_an_order_not_read_in_the_pass_is_not_checked(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(0, 1)], read_at=NOW - SECOND)

    close_finished_orders(store, erpnext, NOW)

    assert documents.requests == []
    assert marked(store)


def test_an_order_reopened_in_the_pass_is_checked_on_its_last_read(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(0, 1)], read_at=NOW - 2 * SECOND)
    append_record(store, ORDER_ID, NOW - SECOND, "reopened", {})
    close_finished_orders(store, erpnext, NOW)
    assert documents.requests == []

    later = NOW + SECOND
    append_record(store, ORDER_ID, later, "reopened", {})
    close_finished_orders(store, erpnext, later)

    assert status(documents) == "Closed"
    assert not marked(store)


def test_an_unmarked_order_is_not_checked(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(0, 1)], marked=False)

    close_finished_orders(store, erpnext, NOW)

    assert documents.requests == []


@pytest.mark.parametrize(
    ("docstatus", "so_status"),
    [(1, "Closed"), (1, "Completed"), (2, "Cancelled")],
)
def test_a_sales_order_no_longer_open_clears_the_mark_and_writes_nothing(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    docstatus: int,
    so_status: str,
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.doc("Sales Order", SALES_ORDER).update(
        docstatus=docstatus, status=so_status
    )

    close_finished_orders(store, erpnext, NOW)

    assert documents.writes == []
    assert not marked(store)
    assert [e.action for e in order_record(store, ORDER_ID)] == []


def test_a_sales_order_no_longer_open_clears_the_mark_with_lines_left(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    documents.doc("Sales Order", SALES_ORDER)["status"] = "Closed"

    close_finished_orders(store, erpnext, NOW)

    assert documents.writes == []
    assert not marked(store)


def test_a_refused_close_opens_a_problem_and_keeps_the_mark(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.status_refusals = 1
    documents.status_refusal_type = "PermissionError"

    close_finished_orders(store, erpnext, NOW)

    assert status(documents) == "To Deliver and Bill"
    assert marked(store)
    assert close_problem(store) == {
        "Order": ORDER_NAME,
        "Sales Order": SALES_ORDER,
        "Reason": "ERPNext refused to close the Sales Order (417 PermissionError)",
    }
    assert [e.action for e in order_record(store, ORDER_ID)] == [
        "close requested",
        "close refused",
    ]
    assert not closed_by_connector(store, ORDER_ID)


def read_again(store: sqlite3.Connection, at: datetime) -> None:
    store.execute("UPDATE orders SET read_at = ?", (utc_timestamp(at),))


def test_repeated_refusals_leave_one_entry_of_each(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.status_refusals = 3
    close_finished_orders(store, erpnext, NOW)
    for n in (1, 2):
        read_again(store, NOW + n * SECOND)
        close_finished_orders(store, erpnext, NOW + n * SECOND)

    assert documents.status_refusals == 0
    assert [e.action for e in order_record(store, ORDER_ID)] == [
        "close requested",
        "close refused",
    ]
    assert close_problem(store) is not None


def test_a_retry_after_a_refusal_whose_answer_is_lost_counts_as_closed(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.status_refusals = 1
    close_finished_orders(store, erpnext, NOW)
    documents.lost_statuses = 1
    read_again(store, NOW + SECOND)

    close_finished_orders(store, erpnext, NOW + SECOND)

    assert [e.action for e in order_record(store, ORDER_ID)] == [
        "close requested",
        "close refused",
        "close requested",
    ]
    assert closed_by_connector(store, ORDER_ID)


class Killed(BaseException):
    """The process dying while a request is in flight."""


def test_a_retry_applied_before_the_process_dies_counts_as_closed(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.status_refusals = 1
    close_finished_orders(store, erpnext, NOW)
    close = erpnext.close_sales_order

    def applied_then_killed(name: str) -> None:
        close(name)
        raise Killed

    monkeypatch.setattr(erpnext, "close_sales_order", applied_then_killed)
    read_again(store, NOW + SECOND)

    with pytest.raises(Killed):
        close_finished_orders(store, erpnext, NOW + SECOND)

    assert status(documents) == "Closed"
    assert closed_by_connector(store, ORDER_ID)


def test_a_refused_close_is_tried_again_and_its_problem_resolves(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.status_refusals = 1
    close_finished_orders(store, erpnext, NOW)
    later = NOW + SECOND
    store.execute("UPDATE orders SET read_at = ?", (utc_timestamp(later),))

    close_finished_orders(store, erpnext, later)

    assert status(documents) == "Closed"
    assert not marked(store)
    assert close_problem(store) is None
    assert [e.action for e in order_record(store, ORDER_ID)] == [
        "close requested",
        "close refused",
        "close requested",
        "closed",
    ]
    assert closed_by_connector(store, ORDER_ID)


def test_a_problem_of_a_sales_order_closed_since_resolves(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.status_refusals = 1
    close_finished_orders(store, erpnext, NOW)
    documents.doc("Sales Order", SALES_ORDER)["status"] = "Closed"
    later = NOW + SECOND
    store.execute("UPDATE orders SET read_at = ?", (utc_timestamp(later),))

    close_finished_orders(store, erpnext, later)

    assert not marked(store)
    assert close_problem(store) is None


def test_erpnext_down_leaves_the_mark_without_a_problem(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.down = True

    close_finished_orders(store, erpnext, NOW)

    assert marked(store)
    assert close_problem(store) is None


def test_a_close_with_a_lost_answer_is_not_resent_and_keeps_the_mark(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.lost_statuses = 1

    close_finished_orders(store, erpnext, NOW)

    assert documents.status_updates == [(SALES_ORDER, "Closed")]
    assert marked(store)
    assert close_problem(store) is None


def test_a_close_with_a_lost_answer_counts_as_closed_by_the_connector(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.lost_statuses = 1
    close_finished_orders(store, erpnext, NOW)
    later = NOW + SECOND
    store.execute("UPDATE orders SET read_at = ?", (utc_timestamp(later),))

    close_finished_orders(store, erpnext, later)

    assert not marked(store)
    assert closed_by_connector(store, ORDER_ID)


@pytest.mark.parametrize("column", ["line_items", "fulfillment_ids"])
def test_an_order_not_read_since_the_upgrade_is_not_closed(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    column: str,
) -> None:
    seed(store, lines=[(0, 0)])
    cancel(store)
    store.execute(f"UPDATE orders SET {column} = NULL")

    close_finished_orders(store, erpnext, NOW)

    assert documents.status_updates == []
    assert marked(store)


def test_an_order_without_a_sales_order_waits_for_one(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    store.execute("UPDATE orders SET sales_order = NULL")

    close_finished_orders(store, erpnext, NOW)

    assert documents.requests == []
    assert marked(store)

    store.execute(
        "UPDATE orders SET sales_order = ?, read_at = ?",
        (SALES_ORDER, utc_timestamp(NOW + SECOND)),
    )
    close_finished_orders(store, erpnext, NOW + SECOND)

    assert status(documents) == "Closed"
    assert not marked(store)


OTHER_SALES_ORDER = "SO-0002"


def seed_two(store: sqlite3.Connection, documents: FakeDocuments) -> None:
    """Orders #1001 and #1002, both cancelled, marked and read in the pass."""
    add_order(store, OTHER_ORDER_ID, "#1002", sales_order=OTHER_SALES_ORDER)
    seed(store, lines=[(1, 1)])
    cancel(store)
    add_event(
        store,
        f"gid://shopify/Order/{OTHER_ORDER_ID}",
        order_id=OTHER_ORDER_ID,
        state="CANCELLED",
        source="cancellation",
        kind="CANCELLATION",
        status=EventStatus.MANUAL,
    )
    documents.docs["Sales Order"].append(
        {
            "name": OTHER_SALES_ORDER,
            "docstatus": 1,
            "status": "To Deliver and Bill",
            "items": [],
        }
    )


def marked_order(store: sqlite3.Connection, order_id: str) -> bool:
    row = store.execute(
        "SELECT close_check_due FROM orders WHERE order_id = ?", (order_id,)
    ).fetchone()
    return bool(row[0])


def test_a_refused_close_does_not_hold_the_next_order(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed_two(store, documents)
    documents.status_refusals = 1

    close_finished_orders(store, erpnext, NOW)

    assert close_problem(store) is not None
    assert marked_order(store, ORDER_ID)
    assert documents.doc("Sales Order", OTHER_SALES_ORDER)["status"] == "Closed"
    assert not marked_order(store, OTHER_ORDER_ID)


def test_a_close_with_a_lost_answer_ends_the_check(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed_two(store, documents)
    documents.lost_statuses = 1

    close_finished_orders(store, erpnext, NOW)

    assert documents.status_updates == [(SALES_ORDER, "Closed")]
    assert close_problem(store) is None
    assert marked_order(store, ORDER_ID)
    assert marked_order(store, OTHER_ORDER_ID)


# Work Orders of a closed order


def work_order(
    documents: FakeDocuments,
    name: str,
    status: str = "Not Started",
    *,
    docstatus: int = 1,
    sales_order: str = SALES_ORDER,
) -> None:
    documents.docs.setdefault("Work Order", []).append(
        {
            "name": name,
            "docstatus": docstatus,
            "status": status,
            "production_item": "TEST-BTO-X",
            "qty": 1,
            "produced_qty": 0,
            "sales_order": sales_order,
            "sales_order_item": None,
            "bom_no": "BOM-TEST-BTO-X-001",
            "connector_key": None,
        }
    )


def left_entries(store: sqlite3.Connection) -> list[dict[str, object]]:
    return [
        dict(e.detail)
        for e in order_record(store, ORDER_ID)
        if e.action == WORK_ORDERS_LEFT_RECORD_ACTION
    ]


def test_closing_leaves_the_orders_open_work_orders_and_records_them(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    work_order(documents, "WO-0002")
    work_order(documents, "WO-0001", "In Process")
    work_order(documents, "WO-0003", "Completed")
    work_order(documents, "WO-0004", docstatus=0)
    work_order(documents, "WO-0005", sales_order="SO-0002")

    close_finished_orders(store, erpnext, NOW)

    assert status(documents) == "Closed"
    assert left_entries(store) == [
        {"sales order": SALES_ORDER, "work orders": ["WO-0001", "WO-0002"]}
    ]
    assert [w["docstatus"] for w in documents.of("Work Order")] == [1, 1, 1, 0, 1]
    assert ("cancel", "Work Order") not in documents.writes


def test_closing_without_open_work_orders_records_none(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    work_order(documents, "WO-0001", "Stopped")

    close_finished_orders(store, erpnext, NOW)

    assert status(documents) == "Closed"
    assert left_entries(store) == []


def test_closing_again_records_only_work_orders_not_yet_recorded(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    work_order(documents, "WO-0001")
    append_record(
        store,
        ORDER_ID,
        NOW,
        WORK_ORDERS_LEFT_RECORD_ACTION,
        {"sales order": SALES_ORDER, "work orders": ["WO-0001"]},
    )
    work_order(documents, "WO-0002")

    close_finished_orders(store, erpnext, NOW)

    assert left_entries(store)[1:] == [
        {"sales order": SALES_ORDER, "work orders": ["WO-0002"]}
    ]


def test_an_unreadable_work_order_list_holds_the_close(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    seed(store, lines=[(1, 1)])
    cancel(store)
    documents.failing_lists.add("Work Order")

    close_finished_orders(store, erpnext, NOW)

    assert status(documents) == "To Deliver and Bill"
    assert marked(store)
    assert left_entries(store) == []
