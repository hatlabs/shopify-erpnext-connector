"""Planning and creating Work Orders for build-to-order order lines."""

import json
import sqlite3
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from erpnext_documents import FakeDocuments, fake_erpnext
from helpers import ERPNEXT_URL, WAREHOUSE, make_config
from order_ledger import NOW, add_event, add_order

from shopify_erpnext_connector.availability import BinQuantities
from shopify_erpnext_connector.booking import (
    UNANSWERED_ALERT_AFTER,
    OrderRow,
    Shipment,
)
from shopify_erpnext_connector.demand import OpenLine
from shopify_erpnext_connector.erpnext import (
    Document,
    ErpNextClient,
    ErpNextError,
    ErpNextHTTPError,
    ErpNextTransportError,
)
from shopify_erpnext_connector.intake import EventStatus, order_record
from shopify_erpnext_connector.manufacture import book_builds
from shopify_erpnext_connector.problems import (
    COVERED_BY_CONTEXT,
    IN_STOCK,
    IN_STOCK_CONTEXT,
    SHORT_ITEMS_CONTEXT,
    UNCOVERED_CONTEXT,
    ProblemKind,
    get_problem,
    record_delivered,
)
from shopify_erpnext_connector.reconcile import ReadDeadlinePassed
from shopify_erpnext_connector.store import open_store, transaction
from shopify_erpnext_connector.work_orders import (
    AT_CAP,
    CANCELLED_IN_SHOPIFY,
    COVERED_BY_STOCK,
    COVERED_BY_WORK_ORDER,
    CREATED_RECORD_ACTION,
    MAX_WORK_ORDERS_PER_PASS,
    REMOVED_OR_REFUNDED,
    WORK_ORDER_CHUNK_SIZE,
    WOULD_CREATE_RECORD_ACTION,
    Attempt,
    AttemptEnd,
    LinePlan,
    Plan,
    ShortfallCover,
    WorkOrder,
    WorkOrderUnits,
    cover_shortfall,
    fetch_work_orders,
    make_work_orders,
    plan_from_erpnext,
    plan_work_orders,
)

X = "TEST-BTO-X"
Y = "TEST-BTO-Y"
BOM_X = "BOM-TEST-BTO-X-001"
BOM_Y = "BOM-TEST-BTO-Y-001"
BOMS = {X: BOM_X}
BODY_FIELDS = (
    "production_item",
    "bom_no",
    "qty",
    "company",
    "sales_order",
    "sales_order_item",
    "use_multi_level_bom",
    "skip_transfer",
    "source_warehouse",
    "fg_warehouse",
)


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


def rows(*found: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"data": list(found)})


def line(
    order: int,
    qty: float = 1,
    *,
    demand: float | None = None,
    delivered: float = 0,
    position: int = 1,
    item: str = X,
    shopify: bool = True,
) -> OpenLine:
    """Line `position` of Sales Order `order`; higher orders are newer."""
    undelivered = max(0, qty - delivered)
    return OpenLine(
        sales_order=f"SO-{order:04}",
        line=f"SO-{order:04}-I{position}",
        position=position,
        created=f"2026-12-20 10:00:{order:02}.000000",
        shopify_order_id=f"500000{order:04}" if shopify else None,
        item_code=item,
        qty=Decimal(str(qty)),
        delivered=Decimal(str(delivered)),
        demand=Decimal(str(undelivered if demand is None else demand)),
    )


def work_order(
    order: int,
    qty: float = 1,
    *,
    position: int | None = 1,
    status: str = "Not Started",
    produced: float = 0,
    docstatus: int = 1,
    key: str | None = None,
    item: str = X,
    name: str = "WO-0001",
) -> WorkOrder:
    return WorkOrder(
        name=name,
        docstatus=docstatus,
        status=status,
        item_code=item,
        qty=Decimal(str(qty)),
        produced=Decimal(str(produced)),
        sales_order=f"SO-{order:04}",
        line=None if position is None else f"SO-{order:04}-I{position}",
        bom=BOM_X,
        key=key,
    )


def bins(
    actual: float = 0, planned: float = 0, reserved_for_production: float = 0
) -> dict[str, BinQuantities]:
    return {X: BinQuantities(actual, 0, reserved_for_production, planned)}


def plan(
    lines: list[OpenLine],
    work_orders: list[WorkOrder] | None = None,
    bin_quantities: dict[str, BinQuantities] | None = None,
    boms: Mapping[str, str] = BOMS,
) -> Plan:
    return plan_work_orders(
        boms,
        lines,
        work_orders or [],
        bins() if bin_quantities is None else bin_quantities,
    )


def made(found: Plan) -> dict[str, Decimal]:
    return {p.line.line: p.quantity for p in found.lines if p.quantity}


def reasons(found: Plan) -> dict[str, str | None]:
    return {p.line.line: p.reason for p in found.lines}


def test_a_line_without_finished_stock_gets_a_work_order_for_it() -> None:
    found = plan([line(1)])

    assert found.lines == (LinePlan(line(1), Decimal(1), None),)
    assert found.unassigned == {}


def test_finished_stock_covers_the_oldest_orders_first() -> None:
    found = plan([line(1), line(2), line(3)], bin_quantities=bins(actual=2))

    assert made(found) == {"SO-0003-I1": 1}
    assert reasons(found)["SO-0001-I1"] == COVERED_BY_STOCK


def test_a_lines_completed_work_order_does_not_cover_what_is_left() -> None:
    # Two of three built and delivered: the Work Order's output is gone.
    found = plan(
        [line(1, 3, delivered=2)],
        [work_order(1, 2, status="Completed", produced=2)],
    )

    assert made(found) == {"SO-0001-I1": 1}


def test_a_line_at_erpnexts_cap_gets_none_and_says_so() -> None:
    # Order 1's Work Order completed, and its unit went to order 2 instead.
    found = plan(
        [line(1), line(2, delivered=1)],
        [work_order(1, status="Completed", produced=1)],
    )

    assert made(found) == {}
    assert reasons(found) == {"SO-0001-I1": AT_CAP}
    assert found.unassigned == {X: 1}


def test_units_an_edit_removed_get_no_work_order() -> None:
    # Order 2's line of 2 has 1 left in Shopify; stock covers order 1.
    found = plan(
        [line(1), line(2, 2, demand=1)],
        bin_quantities=bins(actual=1),
    )

    assert made(found) == {"SO-0002-I1": 1}


def test_a_line_whose_units_were_all_removed_says_so() -> None:
    found = plan([line(1, demand=0)])

    assert reasons(found) == {"SO-0001-I1": REMOVED_OR_REFUNDED}


def test_a_hand_made_work_order_without_a_line_covers_its_order() -> None:
    found = plan(
        [line(1), line(2)],
        [work_order(2, position=None)],
        bins(planned=1),
    )

    assert made(found) == {"SO-0001-I1": 1}
    assert reasons(found)["SO-0002-I1"] == COVERED_BY_WORK_ORDER


def test_a_work_order_naming_only_its_order_covers_its_lines_in_order() -> None:
    lines = [line(1, position=1), line(1, position=2)]
    found = plan(lines, [work_order(1, position=None)], bins(planned=1))

    assert made(found) == {"SO-0001-I2": 1}
    assert reasons(found)["SO-0001-I1"] == COVERED_BY_WORK_ORDER


def test_a_lines_own_open_work_order_covers_it() -> None:
    found = plan([line(1, 2)], [work_order(1)], bins(planned=1))

    assert made(found) == {"SO-0001-I1": 1}


def test_two_lines_of_one_item_get_one_work_order_each() -> None:
    found = plan([line(1, position=1), line(1, position=2)])

    assert made(found) == {"SO-0001-I1": 1, "SO-0001-I2": 1}


def test_a_hand_made_order_gets_none_but_its_demand_counts() -> None:
    found = plan([line(1, shopify=False), line(2)], bin_quantities=bins(actual=1))

    assert made(found) == {"SO-0002-I1": 1}
    assert [p.line.line for p in found.lines] == ["SO-0002-I1"]
    assert found.unassigned == {}


def test_hand_made_demand_beyond_stock_is_left_unassigned() -> None:
    found = plan([line(1, shopify=False)])

    assert found.lines == ()
    assert found.unassigned == {X: 1}


def test_a_closed_orders_work_order_covers_the_next_order() -> None:
    # The closed order's lines are not open; its Work Order is still planned.
    found = plan([line(2)], bin_quantities=bins(planned=1))

    assert made(found) == {}
    assert reasons(found) == {"SO-0002-I1": COVERED_BY_STOCK}


def test_production_reservations_of_the_item_add_to_its_shortfall() -> None:
    found = plan([line(1)], bin_quantities=bins(actual=1, reserved_for_production=1))

    assert made(found) == {"SO-0001-I1": 1}


def test_a_closed_work_order_counts_only_what_it_produced_at_the_cap() -> None:
    found = plan([line(1)], [work_order(1, status="Closed")])

    assert made(found) == {"SO-0001-I1": 1}


def test_a_cancelled_or_draft_work_order_counts_nowhere() -> None:
    found = plan(
        [line(1, 2)],
        [
            work_order(1, docstatus=2, status="Cancelled"),
            work_order(1, docstatus=0, status="Draft", name="WO-0002"),
        ],
    )

    assert made(found) == {"SO-0001-I1": 2}


def test_a_fully_delivered_line_is_no_candidate() -> None:
    found = plan([line(1, delivered=1)])

    assert found.lines == ()


def test_items_are_planned_apart() -> None:
    found = plan_work_orders(
        {X: BOM_X, Y: "BOM-Y"},
        [line(1), line(2, item=Y)],
        [],
        {X: BinQuantities(1, 0, 0, 0), Y: BinQuantities(0, 0, 0, 0)},
    )

    assert made(found) == {"SO-0002-I1": 1}


# Reading Work Orders


def wo_row(**fields: object) -> dict[str, object]:
    return {
        "name": "WO-0001",
        "docstatus": 1,
        "status": "Not Started",
        "production_item": X,
        "qty": 2,
        "produced_qty": 1,
        "sales_order": "SO-0001",
        "sales_order_item": "SO-0001-I1",
        "bom_no": BOM_X,
        "connector_key": None,
        **fields,
    }


def test_work_orders_are_read_for_the_orders_and_items() -> None:
    recorder = Recorder(rows(wo_row()))

    (found,) = fetch_work_orders(client(recorder), ["SO-0002", "SO-0001"], [X])

    assert found == work_order(1, 2, produced=1)
    assert recorder.requests[0].url.path == "/api/resource/Work Order"
    assert recorder.filters(0) == [
        ["sales_order", "in", ["SO-0001", "SO-0002"]],
        ["production_item", "in", [X]],
    ]


def test_work_orders_are_read_in_chunks_of_orders() -> None:
    names = [f"SO-{n:04}" for n in range(WORK_ORDER_CHUNK_SIZE + 1)]
    recorder = Recorder(rows(), rows())

    fetch_work_orders(client(recorder), names, [X])

    assert recorder.filters(1)[0] == ["sales_order", "in", names[-1:]]


def test_an_empty_line_on_a_work_order_is_none() -> None:
    (found,) = fetch_work_orders(
        client(Recorder(rows(wo_row(sales_order_item="")))), ["SO-0001"], [X]
    )

    assert found.line is None


@pytest.mark.parametrize(
    "row", [wo_row(qty="2"), wo_row(docstatus=3), wo_row(name=None)]
)
def test_an_unexpected_work_order_row_raises_an_erpnext_error(
    row: dict[str, object],
) -> None:
    with pytest.raises(ErpNextError):
        fetch_work_orders(client(Recorder(rows(row))), ["SO-0001"], [X])


def test_a_read_past_the_deadline_is_not_started() -> None:
    recorder = Recorder()

    with pytest.raises(ReadDeadlinePassed):
        fetch_work_orders(client(recorder), ["SO-0001"], [X], time.monotonic())

    assert recorder.requests == []


# Making Work Orders


PART = "TEST-PART"
COMPANY = "Example Company"


@pytest.fixture
def store(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_store(tmp_path / "connector.sqlite3")
    yield connection
    connection.close()


@pytest.fixture
def documents() -> FakeDocuments:
    return FakeDocuments(boms={BOM_X: {PART: 2}})


@pytest.fixture
def erpnext(documents: FakeDocuments) -> ErpNextClient:
    return fake_erpnext(make_config(), documents)


def orders(erpnext: ErpNextClient, *quantities: Sequence[int]) -> None:
    """Sales Orders SO-0001 on, one per entry, with a row of X per quantity."""
    for n, rows_ in enumerate(quantities, start=1):
        body: Document = {
            "items": [{"item_code": X, "qty": q, "rate": 10.0} for q in rows_]
        }
        erpnext.insert_and_submit("Sales Order", f"order {n}", body, lambda _: True)


def read(documents: FakeDocuments) -> list[WorkOrder]:
    erpnext = fake_erpnext(make_config(), documents)
    names = [d["name"] for d in documents.of("Sales Order")]
    return fetch_work_orders(erpnext, [str(n) for n in names], [X])


def run(
    store: sqlite3.Connection,
    documents: FakeDocuments,
    lines: list[OpenLine],
    bin_quantities: dict[str, BinQuantities] | None = None,
    *,
    dry_run: bool = False,
    unanswered: dict[str, int] | None = None,
    boms: Mapping[str, str] = BOMS,
) -> Attempt:
    work_orders = read(documents)
    planned = plan(lines, work_orders, bin_quantities, boms)
    return make_work_orders(
        store,
        fake_erpnext(make_config(), documents),
        planned,
        work_orders,
        boms,
        company=COMPANY,
        warehouse=WAREHOUSE,
        now=NOW,
        dry_run=dry_run,
        unanswered=unanswered or {},
    )


def record(store: sqlite3.Connection, order: int = 1) -> list[tuple[str, object]]:
    return [
        (e.action, dict(e.detail)) for e in order_record(store, f"500000{order:04}")
    ]


def submitted(documents: FakeDocuments) -> list[Document]:
    return documents.submitted("Work Order")


def test_an_order_cancelled_in_shopify_gets_no_work_order(
    store: sqlite3.Connection, erpnext: ErpNextClient
) -> None:
    # Cancelled without a refund: Shopify keeps its quantities until the
    # Sales Order is closed.
    for n in (1, 2):
        row = {"item_code": X, "qty": 1, "rate": 10.0, "warehouse": WAREHOUSE}
        body: Document = {"shopify_order_id": f"500000{n:04}", "items": [row]}
        erpnext.insert_and_submit("Sales Order", f"order {n}", body, lambda _: True)
    with transaction(store):
        add_order(store, "5000000002")
        add_event(
            store,
            "gid://shopify/Order/5000000002",
            order_id="5000000002",
            state="CANCELLED",
            source="cancellation",
            kind="CANCELLATION",
            status=EventStatus.MANUAL,
        )

    found, _ = plan_from_erpnext(store, erpnext, BOMS, WAREHOUSE)

    assert made(found) == {"SO-0001-I1": 1}
    assert reasons(found)["SO-0002-I1"] == CANCELLED_IN_SHOPIFY


def test_a_line_gets_a_submitted_work_order_recorded_on_its_order(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1])

    assert run(store, documents, [line(1)]).settled

    (made_,) = submitted(documents)
    assert {k: made_[k] for k in (*BODY_FIELDS, "connector_key")} == {
        "production_item": X,
        "bom_no": BOM_X,
        "qty": 1,
        "company": COMPANY,
        "sales_order": "SO-0001",
        "sales_order_item": "SO-0001-I1",
        "use_multi_level_bom": 1,
        "skip_transfer": 1,
        "source_warehouse": WAREHOUSE,
        "fg_warehouse": WAREHOUSE,
        "connector_key": "SO-0001-I1:work-order:0",
    }
    assert record(store) == [
        (
            CREATED_RECORD_ACTION,
            {
                "work order": made_["name"],
                "sales order": "SO-0001",
                "line": "SO-0001-I1",
                "item": X,
                "qty": 1,
            },
        )
    ]


def test_a_refused_line_opens_a_problem_and_the_next_line_still_gets_one(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1], [1])
    documents.refused_keys.add("SO-0002-I1:work-order:0")

    assert run(store, documents, [line(1), line(2)]).settled

    assert [w["sales_order"] for w in submitted(documents)] == ["SO-0001"]
    problem = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0002")
    assert problem is not None and problem.resolved_at is None
    assert problem.details == {
        "Sales Order": "SO-0002",
        "Shopify order": "5000000002",
        "Line SO-0002-I1": f"{X}: ERPNext refused the Work Order (417 ValidationError)",
    }


def test_the_problem_resolves_once_the_line_gets_its_work_order(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1])
    documents.refused_keys.add("SO-0001-I1:work-order:0")
    run(store, documents, [line(1)])

    run(store, documents, [line(1)])

    problem = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0001")
    assert problem is not None and problem.resolved_at is not None
    assert len(submitted(documents)) == 1


def test_the_problem_resolves_once_the_line_needs_no_work_order(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1])
    documents.refused_keys.add("SO-0001-I1:work-order:0")
    run(store, documents, [line(1)])

    run(store, documents, [line(1)], bins(actual=1))

    problem = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0001")
    assert problem is not None and problem.resolved_at is not None
    assert submitted(documents) == []


def test_a_draft_left_by_a_failed_submit_is_submitted_under_its_key(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1])
    documents.lost_submits["Work Order"] = 1

    assert not run(store, documents, [line(1)]).settled
    assert run(store, documents, [line(1)]).settled

    (made_,) = documents.of("Work Order")
    assert made_["docstatus"] == 1
    assert made_["connector_key"] == "SO-0001-I1:work-order:0"


def test_a_submit_found_done_later_is_recorded_once(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1])
    documents.lost_submits["Work Order"] = 1
    assert not run(store, documents, [line(1)]).settled
    documents.commit_late()

    assert run(store, documents, [line(1)]).settled
    assert run(store, documents, [line(1)]).settled

    assert record(store) == [
        (
            CREATED_RECORD_ACTION,
            {
                "work order": "WO-0001",
                "sales order": "SO-0001",
                "line": "SO-0001-I1",
                "item": X,
                "qty": 1,
            },
        )
    ]


def test_a_draft_larger_than_the_line_now_needs_is_replaced(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [2])
    documents.lost_submits["Work Order"] = 1
    run(store, documents, [line(1, 2)])

    run(store, documents, [line(1, 2)], bins(actual=1))

    (made_,) = documents.of("Work Order")
    assert (made_["docstatus"], made_["qty"]) == (1, 1)
    assert made_["connector_key"] == "SO-0001-I1:work-order:0"


def test_a_draft_no_longer_needed_is_deleted(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1])
    documents.lost_submits["Work Order"] = 1
    run(store, documents, [line(1)])

    assert run(store, documents, [line(1)], bins(actual=1)).settled

    assert documents.of("Work Order") == []
    assert record(store) == []


def test_a_draft_of_a_line_no_longer_planned_is_deleted(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    # Lines 1 and 2 were delivered, closed or put on hold since.
    orders(erpnext, [1], [1], [1])
    run(store, documents, [line(1)])
    documents.lost_submits["Work Order"] = 1
    run(store, documents, [line(2)])

    assert run(store, documents, [line(3)]).settled

    assert [(w["sales_order"], w["docstatus"]) for w in documents.of("Work Order")] == [
        ("SO-0001", 1),
        ("SO-0003", 1),
    ]


def test_an_outage_reading_drafts_ends_the_attempt_before_any_line(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1])
    work_orders = read(documents)
    planned = plan([line(1)], work_orders)
    documents.failing_lists.add("Work Order")

    attempt = make_work_orders(
        store,
        fake_erpnext(make_config(), documents),
        planned,
        work_orders,
        BOMS,
        company=COMPANY,
        warehouse=WAREHOUSE,
        now=NOW,
        dry_run=False,
        unanswered={},
    )

    assert attempt.end is AttemptEnd.UNSETTLED
    assert (attempt.answered, attempt.unanswered) == (set(), set())
    assert documents.of("Work Order") == []


def test_an_outage_deleting_a_stray_draft_ends_the_attempt_before_any_line(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1], [1])
    documents.lost_submits["Work Order"] = 1
    run(store, documents, [line(1)])
    documents.delete_answers.append(500)

    attempt = run(store, documents, [line(2)])

    assert attempt.end is AttemptEnd.UNSETTLED
    assert (attempt.answered, attempt.unanswered) == (set(), set())
    assert [(w["sales_order"], w["docstatus"]) for w in documents.of("Work Order")] == [
        ("SO-0001", 0)
    ]


def test_a_refused_stray_draft_delete_is_logged_and_the_lines_go_on(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    caplog: pytest.LogCaptureFixture,
) -> None:
    orders(erpnext, [1], [1])
    documents.lost_submits["Work Order"] = 1
    run(store, documents, [line(1)])
    (draft,) = documents.of("Work Order")
    documents.delete_answers.append(417)

    assert run(store, documents, [line(2)]).settled

    assert [(w["sales_order"], w["docstatus"]) for w in documents.of("Work Order")] == [
        ("SO-0001", 0),
        ("SO-0002", 1),
    ]
    assert f"Work Order draft {draft['name']} not deleted" in caplog.text


def test_a_dry_run_deletes_no_stray_draft(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1], [1])
    documents.lost_submits["Work Order"] = 1
    run(store, documents, [line(1)])

    run(store, documents, [line(2)], dry_run=True)

    assert [(w["sales_order"], w["docstatus"]) for w in documents.of("Work Order")] == [
        ("SO-0001", 0)
    ]
    assert ("delete", "Work Order") not in documents.writes


def test_a_draft_of_part_of_the_need_is_submitted_and_the_rest_made(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [2])
    documents.lost_submits["Work Order"] = 1
    run(store, documents, [line(1, 2)], bins(actual=1))

    run(store, documents, [line(1, 2)])

    assert [(w["qty"], w["connector_key"]) for w in submitted(documents)] == [
        (1, "SO-0001-I1:work-order:0"),
        (1, "SO-0001-I1:work-order:1"),
    ]


def test_a_key_counts_the_lines_cancelled_connector_work_orders(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1])
    run(store, documents, [line(1)])
    documents.cancel("Work Order", "WO-0001")

    run(store, documents, [line(1)])

    assert [w["connector_key"] for w in submitted(documents)] == [
        "SO-0001-I1:work-order:1"
    ]


def test_a_deleted_cancelled_work_orders_key_is_never_reused(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [2])
    run(store, documents, [line(1, 2)], bins(actual=1))
    documents.cancel("Work Order", "WO-0001")
    run(store, documents, [line(1, 2)], bins(actual=1))
    documents.docs["Work Order"].remove(documents.doc("Work Order", "WO-0001"))
    documents.set_work_order("WO-0002", status="Closed")

    run(store, documents, [line(1, 2)])

    assert [
        (w["name"], w["qty"], w["connector_key"]) for w in submitted(documents)
    ] == [
        ("WO-0002", 1, "SO-0001-I1:work-order:1"),
        ("WO-0003", 2, "SO-0001-I1:work-order:2"),
    ]
    made_ = [
        e.detail["work order"]
        for e in order_record(store, "5000000001")
        if e.action == CREATED_RECORD_ACTION
    ]
    assert made_ == ["WO-0001", "WO-0002", "WO-0003"]


def test_a_key_naming_a_known_work_order_is_a_problem_not_a_new_one(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    # The list answers no keys, as when the key field is not readable.
    orders(erpnext, [2])
    run(store, documents, [line(1, 2)], bins(actual=1))
    work_orders = [replace(w, key=None) for w in read(documents)]

    assert make_work_orders(
        store,
        erpnext,
        plan([line(1, 2)], work_orders, bins(planned=1)),
        work_orders,
        BOMS,
        company=COMPANY,
        warehouse=WAREHOUSE,
        now=NOW,
        dry_run=False,
        unanswered={},
    ).settled

    assert len(documents.of("Work Order")) == 1
    assert [a for a, _ in record(store)] == [CREATED_RECORD_ACTION]
    problem = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0001")
    assert problem is not None
    assert problem.details["Line SO-0001-I1"] == (
        f"{X}: its next connector key names WO-0001, an earlier Work Order"
    )


@pytest.mark.parametrize(
    ("drops_key", "cause"),
    [
        (True, "Work Order insert did not store connector_key (WO-0001)"),
        (False, "2 live Work Order documents share a key (A, B)"),
    ],
)
def test_a_key_error_halts_work_orders_with_the_problem_open(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    drops_key: bool,
    cause: str,
) -> None:
    orders(erpnext, [1], [1])
    if drops_key:
        documents.drops_key.add("Work Order")
    else:
        for name in ("A", "B"):
            documents.docs.setdefault("Work Order", []).append(
                wo_row(
                    name=name,
                    docstatus=0,
                    status="Draft",
                    qty=1,
                    produced_qty=0,
                    sales_order="SO-0002",
                    sales_order_item="SO-0002-I1",
                    connector_key="SO-0002-I1:work-order:0",
                )
            )

    attempt = run(store, documents, [line(1), line(2)])

    assert attempt.end is AttemptEnd.HALTED
    assert len(
        [w for w in documents.of("Work Order") if str(w["name"]).startswith("WO")]
    ) == (1 if drops_key else 0)
    problem = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0002")
    assert problem is not None and problem.resolved_at is None
    assert problem.details["Line SO-0002-I1"] == (
        f"{X}: {cause}; automatic Work Orders stopped until the connector"
        " restarts or they are switched off and on"
    )


def test_a_draft_refused_at_submit_is_a_problem_of_its_order(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1])
    documents.submit_refusals["Work Order"] = 1

    assert run(store, documents, [line(1)]).settled

    assert get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0001") is not None
    assert [w["docstatus"] for w in documents.of("Work Order")] == [0]


def test_an_outage_ends_the_attempt_and_keeps_problems_open(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1], [1])
    documents.refused_keys.add("SO-0002-I1:work-order:0")
    run(store, documents, [line(1), line(2)], bins(actual=1))
    documents.lost["Work Order"] = 5

    assert not run(store, documents, [line(1), line(2)]).settled

    problem = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0002")
    assert problem is not None and problem.resolved_at is None


def test_a_line_erpnext_gives_no_answer_ends_the_attempt(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1], [1])
    documents.lost["Work Order"] = 1

    attempt = run(store, documents, [line(1), line(2)])

    assert attempt.end is AttemptEnd.UNSETTLED
    assert attempt.unanswered == {"SO-0002-I1"}
    assert submitted(documents) == []


def test_a_line_unanswered_too_often_is_reported_and_ends_the_attempt(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    # Finished stock covers SO-0001, so SO-0002 alone gets a Work Order.
    orders(erpnext, [1], [1])
    documents.lost["Work Order"] = 1

    attempt = run(
        store,
        documents,
        [line(1), line(2)],
        bins(actual=1),
        unanswered={"SO-0002-I1": UNANSWERED_ALERT_AFTER - 1},
    )

    assert attempt.end is AttemptEnd.UNSETTLED
    assert (attempt.answered, attempt.unanswered) == ({"SO-0001-I1"}, {"SO-0002-I1"})
    problem = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0002")
    assert problem is not None and problem.resolved_at is None
    assert problem.details["Line SO-0002-I1"] == (
        f"{X}: ERPNext gave no answer for its Work Order"
        f" {UNANSWERED_ALERT_AFTER} times in a row; the connector keeps trying"
    )


def test_lines_with_fewer_unanswered_writes_go_first(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1], [1], [1])

    run(
        store,
        documents,
        [line(1), line(2), line(3)],
        unanswered={"SO-0003-I1": 1, "SO-0001-I1": 2},
    )

    made = [w["sales_order"] for w in documents.of("Work Order")]
    assert made == ["SO-0002", "SO-0003", "SO-0001"]


@pytest.mark.parametrize("after", ["made", "no open line"])
def test_a_problem_closes_while_another_item_gets_no_answer(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    after: str,
) -> None:
    """SO-0001's line is refused once, then gets its Work Order or leaves
    the plan, while ERPNext never answers for SO-0002's line of Y."""
    orders(erpnext, [1])
    documents.refused_keys.add("SO-0001-I1:work-order:0")
    documents.lost_items.add(Y)
    silent = line(2, item=Y)
    boms = {**BOMS, Y: BOM_Y}
    unanswered = {silent.line: UNANSWERED_ALERT_AFTER}
    run(store, documents, [line(1), silent], unanswered=unanswered, boms=boms)
    lines = [line(1), silent] if after == "made" else [silent]

    attempt = run(store, documents, lines, unanswered=unanswered, boms=boms)

    assert attempt.end is AttemptEnd.UNSETTLED
    closed = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0001")
    assert closed is not None and closed.resolved_at is not None
    still = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0002")
    assert still is not None and still.resolved_at is None


def test_two_silent_lines_of_an_order_keep_one_problem_emailed_once(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    """The lines take turns, each attempt ending at the one it tries."""
    orders(erpnext, [1, 1])
    documents.lost_items.add(X)
    lines = [line(1, position=1), line(1, position=2)]
    unanswered = {p.line: UNANSWERED_ALERT_AFTER - 1 for p in lines}

    def attempt() -> None:
        tried = run(store, documents, lines, unanswered=unanswered)
        for name in tried.unanswered:
            unanswered[name] += 1

    attempt()
    attempt()
    problem = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0001")
    assert problem is not None
    assert {k for k in problem.details if k.startswith("Line ")} == {
        "Line SO-0001-I1",
        "Line SO-0001-I2",
    }
    record_delivered(store, problem)
    for _ in range(4):
        attempt()

    after = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0001")
    assert after is not None and after.resolved_at is None
    assert after.details == problem.details
    assert not after.email_pending


def test_a_refusal_stays_while_an_attempt_ends_before_its_line(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    """SO-0002, the newer order, goes first and gets no answer."""
    orders(erpnext, [1], [1])
    documents.refused_keys.add("SO-0001-I1:work-order:0")
    run(store, documents, [line(1)])
    refused = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0001")
    documents.lost["Work Order"] = 1

    attempt = run(store, documents, [line(1), line(2)])

    assert attempt.unanswered == {"SO-0002-I1"}
    problem = get_problem(store, ProblemKind.WORK_ORDER_FAILED, "SO-0001")
    assert refused is not None and problem == refused


def test_a_pass_makes_at_most_its_cap_and_the_next_goes_on(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    count = MAX_WORK_ORDERS_PER_PASS + 1
    orders(erpnext, *[[1]] * count)
    lines = [line(n) for n in range(1, count + 1)]

    first = run(store, documents, lines)
    second = run(store, documents, lines)

    assert first.end is AttemptEnd.CAPPED
    assert len(first.answered) == MAX_WORK_ORDERS_PER_PASS
    assert second.settled
    assert len(submitted(documents)) == count


def test_a_dry_run_records_what_it_would_make_once(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [1])

    run(store, documents, [line(1)], dry_run=True)
    run(store, documents, [line(1)], dry_run=True)

    assert documents.of("Work Order") == []
    assert record(store) == [
        (
            WOULD_CREATE_RECORD_ACTION,
            {"sales order": "SO-0001", "line": "SO-0001-I1", "item": X, "qty": 1},
        )
    ]


def test_a_dry_run_records_again_when_the_quantity_changes(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    orders(erpnext, [2])

    run(store, documents, [line(1, 2)], bins(actual=1), dry_run=True)
    run(store, documents, [line(1, 2)], dry_run=True)
    run(store, documents, [line(1, 2)], dry_run=True)

    assert [(e.action, e.detail["qty"]) for e in order_record(store, "5000000001")] == [
        (WOULD_CREATE_RECORD_ACTION, 1),
        (WOULD_CREATE_RECORD_ACTION, 2),
    ]


# Whether open Work Orders cover a Delivery Note's stock shortfall


OWN = "SO-0001"


def cover(
    short: dict[str, float],
    work_orders: list[WorkOrder],
    lines: list[OpenLine] | None = None,
    cancelled: tuple[str, ...] = (),
) -> ShortfallCover:
    """The cover of a Delivery Note against SO-0001 short of `short`."""
    missing = {code: Decimal(str(qty)) for code, qty in short.items()}
    return cover_shortfall(OWN, missing, work_orders, lines or [], cancelled)


def test_a_work_order_on_the_delivery_notes_own_line_covers_it() -> None:
    found = cover({X: 1}, [work_order(1)], [line(1)])

    assert found.uncovered == {}
    assert found.covering == ("WO-0001",)


def test_a_hand_made_work_order_naming_only_the_own_order_covers_it() -> None:
    found = cover({X: 1}, [work_order(1, position=None)], [line(1)])

    assert found.uncovered == {}


def test_a_work_order_another_open_order_needs_does_not_cover_it() -> None:
    found = cover({X: 1}, [work_order(2)], [line(1), line(2)])

    assert found.uncovered == {X: Decimal(1)}
    assert found.covering == ()


def test_a_work_order_left_on_a_cancelled_order_covers_it() -> None:
    found = cover(
        {X: 1}, [work_order(2)], [line(1), line(2)], cancelled=("5000000002",)
    )

    assert found.uncovered == {}
    assert found.covering == ("WO-0001",)


def test_a_work_order_left_on_a_closed_order_covers_it() -> None:
    found = cover({X: 1}, [work_order(2)], [line(1)])

    assert found.uncovered == {}


def test_a_work_order_naming_no_order_covers_it() -> None:
    stock = replace(work_order(2), sales_order=None, line=None)

    found = cover({X: 1}, [stock], [line(1)])

    assert found.uncovered == {}


def test_what_another_lines_work_order_makes_beyond_its_need_covers_it() -> None:
    found = cover({X: 1}, [work_order(2, 2)], [line(1), line(2)])

    assert found.uncovered == {}


def test_a_work_order_a_sibling_line_needs_does_not_cover_it() -> None:
    # Line 1 of SO-0002 needs nothing more, but its Work Order's output is
    # what line 2 of the same order is waiting for.
    found = cover(
        {X: 1},
        [work_order(2)],
        [line(1), line(2, demand=0), line(2, position=2)],
    )

    assert found.uncovered == {X: Decimal(1)}
    assert found.covering == ()


def test_a_shortfall_beyond_the_open_work_orders_is_uncovered() -> None:
    found = cover({X: 2}, [work_order(1)], [line(1, 2)])

    assert found.uncovered == {X: Decimal(1)}


def test_only_what_a_work_order_has_left_to_produce_covers_it() -> None:
    found = cover({X: 2}, [work_order(1, 2, produced=1)], [line(1, 2)])

    assert found.uncovered == {X: Decimal(1)}


@pytest.mark.parametrize(("short", "uncovered"), [(2, {}), (3, {X: Decimal(1)})])
def test_the_own_and_a_stock_work_order_cover_together(
    short: float, uncovered: dict[str, Decimal]
) -> None:
    own = work_order(1, 2, produced=1)
    stock = replace(work_order(2, name="WO-0002"), sales_order=None, line=None)

    found = cover({X: short}, [own, stock], [line(1, 2)])

    assert found.uncovered == uncovered
    assert found.covering == ("WO-0001", "WO-0002")


@pytest.mark.parametrize(
    "finished",
    [
        work_order(1, status="Stopped"),
        work_order(1, status="Completed", produced=1),
        work_order(1, status="Closed"),
        work_order(1, status="Cancelled", docstatus=2),
        work_order(1, status="Draft", docstatus=0),
    ],
)
def test_a_work_order_that_is_not_open_covers_nothing(finished: WorkOrder) -> None:
    found = cover({X: 1}, [finished], [line(1)])

    assert found.uncovered == {X: Decimal(1)}


def test_every_short_item_must_be_covered() -> None:
    found = cover({X: 1, Y: 1}, [work_order(1)], [line(1), line(1, item=Y, position=2)])

    assert found.uncovered == {Y: Decimal(1)}


def own(order: int, qty: float = 1, name: str = "WO-0001") -> WorkOrder:
    """A Work Order the connector made."""
    return work_order(order, qty, name=name, key=f"key of {name}")


def units(found: Sequence[WorkOrderUnits]) -> list[tuple[str, Decimal]]:
    return [(u.work_order.name, u.units) for u in found]


def test_the_connectors_work_orders_cover_before_hand_made_ones() -> None:
    by_hand = work_order(1, name="WO-0001")
    spare = own(2, name="WO-0002")

    found = cover({X: 2}, [by_hand, spare], [line(1, 2)])

    assert units(found.builds) == [("WO-0002", 1)]
    assert units(found.by_hand) == [("WO-0001", 1)]
    assert found.uncovered == {}


def test_a_shared_need_of_another_order_is_left_of_both_kinds() -> None:
    # SO-0002 needs one of the two units its Work Orders make.
    found = cover(
        {X: 2},
        [own(2, name="WO-0001"), work_order(2, name="WO-0002")],
        [line(1, 2), line(2)],
    )

    assert units(found.builds) == [("WO-0001", 1)]
    assert units(found.by_hand) == []
    assert found.uncovered == {X: Decimal(1)}


def test_taken_units_are_not_available_and_name_their_work_order() -> None:
    found = cover_shortfall(
        OWN, {X: Decimal(3)}, [own(1, 3)], [], taken={"WO-0001": Decimal(1)}
    )

    assert units(found.builds) == [("WO-0001", 2)]
    assert found.uncovered == {X: Decimal(1)}
    assert [w.name for w in found.blocked] == ["WO-0001"]


def test_a_taken_work_order_another_order_needs_blocks_nothing() -> None:
    found = cover_shortfall(
        OWN, {X: Decimal(1)}, [own(2)], [line(2)], taken={"WO-0001": Decimal(1)}
    )

    assert found.uncovered == {X: Decimal(1)}
    assert found.blocked == ()


def test_the_connectors_work_orders_give_no_more_than_is_bookable() -> None:
    found = cover_shortfall(
        OWN, {X: Decimal(2)}, [own(1, 2)], [], bookable={X: Decimal(1)}
    )

    assert units(found.builds) == [("WO-0001", 1)]
    assert found.uncovered == {X: Decimal(1)}


def test_the_cover_is_stored_as_the_problems_context() -> None:
    covered = cover(
        {X: 1, Y: 2}, [work_order(1), work_order(1, 2, item=Y, name="WO-0002")]
    )
    uncovered = cover({X: 1, Y: 2}, [work_order(1, item=Y)])

    assert covered.context() == {
        SHORT_ITEMS_CONTEXT: f"{X}: 1, {Y}: 2",
        COVERED_BY_CONTEXT: "WO-0001, WO-0002",
    }
    assert uncovered.context() == {
        SHORT_ITEMS_CONTEXT: f"{X}: 1, {Y}: 2",
        COVERED_BY_CONTEXT: "WO-0001",
        UNCOVERED_CONTEXT: f"{X}: 1, {Y}: 1",
    }


def lines_of(erpnext: ErpNextClient, *quantities: int) -> list[str]:
    """Sales Orders SO-0001 on, each a line of X in the warehouse; their
    lines' names."""
    names: list[str] = []
    for n, qty in enumerate(quantities, start=1):
        row = {"item_code": X, "qty": qty, "rate": 10.0, "warehouse": WAREHOUSE}
        body: Document = {"shopify_order_id": f"500000{n:04}", "items": [row]}
        made_ = erpnext.insert_and_submit(
            "Sales Order", f"order {n}", body, lambda _: True
        )
        (line_,) = rows_of(made_.document)
        names.append(str(line_["name"]))
    return names


def rows_of(document: Document) -> list[Document]:
    rows_ = document["items"]
    assert isinstance(rows_, list)
    return rows_


def submit_work_order(erpnext: ErpNextClient, sales_order: str, line_: str) -> None:
    body: Document = {
        "production_item": X,
        "bom_no": BOM_X,
        "qty": 1,
        "sales_order": sales_order,
        "sales_order_item": line_,
        "fg_warehouse": WAREHOUSE,
    }
    erpnext.insert_and_submit("Work Order", f"{line_}:wo", body, lambda _: True)


def stock_work_order(documents: FakeDocuments, fg_warehouse: str) -> None:
    """A submitted Work Order of one X for no Sales Order, made by hand, which
    the fake's Sales Order checks would refuse to insert."""
    documents.docs.setdefault("Work Order", []).append(
        {
            "name": "WO-0099",
            "docstatus": 1,
            "status": "Not Started",
            "production_item": X,
            "bom_no": BOM_X,
            "qty": 1,
            "produced_qty": 0,
            "sales_order": None,
            "sales_order_item": None,
            "fg_warehouse": fg_warehouse,
            "required_items": [],
        }
    )


def context(
    store: sqlite3.Connection, erpnext: ErpNextClient, delivered: float
) -> dict[str, str]:
    row = OrderRow("SO-0001-I1", X, 10.0, Decimal(str(delivered)))
    shipment = Shipment("5000000001", "shipped", OWN, ((row, Decimal(str(delivered))),))
    builds = book_builds(
        store, erpnext, shipment, warehouse=WAREHOUSE, now=NOW, dry_run=True
    )
    return dict(builds.context)


def test_a_shortfall_is_what_the_delivery_needs_beyond_stock(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    (own,) = lines_of(erpnext, 2)
    submit_work_order(erpnext, OWN, own)
    documents.bins[X] = 1

    assert context(store, erpnext, 2) == {
        SHORT_ITEMS_CONTEXT: f"{X}: 1",
        COVERED_BY_CONTEXT: "WO-0001",
    }


def test_a_work_order_another_order_needs_is_read_with_its_line(
    store: sqlite3.Connection, erpnext: ErpNextClient
) -> None:
    _, other = lines_of(erpnext, 1, 1)
    submit_work_order(erpnext, "SO-0002", other)

    assert context(store, erpnext, 1)[UNCOVERED_CONTEXT] == f"{X}: 1"


@pytest.mark.parametrize(
    ("fg_warehouse", "expected"),
    [
        (WAREHOUSE, {COVERED_BY_CONTEXT: "WO-0099"}),
        ("Other Stores - T", {UNCOVERED_CONTEXT: f"{X}: 1"}),
    ],
)
def test_only_a_work_order_into_the_warehouse_covers_it(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    fg_warehouse: str,
    expected: dict[str, str],
) -> None:
    lines_of(erpnext, 1)
    stock_work_order(documents, fg_warehouse)

    assert context(store, erpnext, 1) == {SHORT_ITEMS_CONTEXT: f"{X}: 1", **expected}


def test_a_build_booked_between_the_cover_reads_is_not_uncovered(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    (own,) = lines_of(erpnext, 1)
    submit_work_order(erpnext, OWN, own)
    reads: list[str] = []

    def book_the_build() -> None:
        method, doctype = documents.requests[-1]
        if method == "GET" and doctype in ("Bin", "Work Order"):
            reads.append(doctype)
        # The Manufacture entry lands after the first read is answered.
        if len(reads) == 2:
            documents.set_work_order("WO-0001", status="Completed", produced=1)
            documents.bins[X] = 1

    documents.hold = book_the_build

    assert context(store, erpnext, 1) == {IN_STOCK_CONTEXT: IN_STOCK}


def test_a_refused_delivery_stock_covers_says_so(
    store: sqlite3.Connection, erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    lines_of(erpnext, 1)
    documents.bins[X] = 1

    assert context(store, erpnext, 1) == {IN_STOCK_CONTEXT: IN_STOCK}


COVER_READS = ["Bin", "Work Order", "Sales Order"]


@pytest.mark.parametrize("refused", COVER_READS)
def test_a_cover_erpnext_refuses_to_read_is_uncovered(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    refused: str,
) -> None:
    _, other = lines_of(erpnext, 1, 1)
    submit_work_order(erpnext, "SO-0002", other)
    documents.refused_lists.add(refused)

    found = context(store, erpnext, 1)

    assert found == {
        UNCOVERED_CONTEXT: "unknown: ERPNext could not be read (ErpNextPermissionError)"
    }


def test_a_cover_erpnext_answers_unexpectedly_is_uncovered(
    store: sqlite3.Connection,
) -> None:
    unexpected = client(Recorder(rows({"name": "WO-0001"})))

    found = context(store, unexpected, 1)

    assert found == {
        UNCOVERED_CONTEXT: "unknown: ERPNext could not be read (ErpNextError)"
    }


@pytest.mark.parametrize("failing", COVER_READS)
@pytest.mark.parametrize(
    ("outage", "raised"),
    [("failing_lists", ErpNextHTTPError), ("unreachable_lists", ErpNextTransportError)],
)
def test_an_outage_reading_the_cover_is_raised(
    store: sqlite3.Connection,
    erpnext: ErpNextClient,
    documents: FakeDocuments,
    failing: str,
    outage: str,
    raised: type[ErpNextError],
) -> None:
    _, other = lines_of(erpnext, 1, 1)
    submit_work_order(erpnext, "SO-0002", other)
    lists = {
        "failing_lists": documents.failing_lists,
        "unreachable_lists": documents.unreachable_lists,
    }
    lists[outage].add(failing)

    with pytest.raises(raised):
        context(store, erpnext, 1)
