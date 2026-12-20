import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from order_fixtures import (
    Node,
    agreement,
    line_item,
    order_gid,
    order_node,
    refund,
    shopify_time,
    transaction,
)
from refund_fixtures import REFUND_FIXTURES, RefundFixture
from test_booking import (
    AFTER,
    CREATED,
    DOMESTIC,
    EDITED,
    EVERYTHING,
    FIXTURE_NOW,
    HELSINKI,
    MANUAL_EDITS,
    MINUTE,
    NEW_LINE,
    ONE_UNIT,
    ORDER_ID,
    REFUNDED,
    SETTLED,
    SHIPPING_BACK,
    SHIPPING_SWAP,
    Refunds,
    World,
    add_edit,
    credit_notes,
    fixture_order_world,
    item,
    pair,
    refund_event,
    refund_payments,
    returned,
    rows_of,
    sale_event,
    shipped,
    taxed_sale,
)

from shopify_erpnext_connector import reconcile as reconcile_module
from shopify_erpnext_connector.booking import (
    CREDITED_RECORD_ACTION,
    REFUNDED_RECORD_ACTION,
    book_orders,
)
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextError,
)
from shopify_erpnext_connector.intake import (
    EventStatus,
    append_record,
    order_events,
    order_record,
    stored_order,
)
from shopify_erpnext_connector.order_actions import accept_order, skip_event
from shopify_erpnext_connector.problems import (
    Problem,
    ProblemKind,
    open_problems,
    record_found,
)
from shopify_erpnext_connector.reconcile import (
    ACCEPTED_RECORD_ACTION,
    RECENT_ORDERS,
    AcceptRefused,
    StandingDocument,
    reconcile_orders,
    standing_documents,
)
from shopify_erpnext_connector.store import (
    OrderMode,
    OrderSettings,
    order_settings,
    utc_timestamp,
)
from shopify_erpnext_connector.store import (
    transaction as store_transaction,
)

HOUR = timedelta(hours=1)
LATER = SETTLED + HOUR
TAG = "erpnext:SO-HAND-0001"


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    world = World(tmp_path / "connector.sqlite3")
    yield world
    world.store.close()


def reconcile(world: World, now: datetime = LATER) -> None:
    reconcile_orders(
        world.store,
        world.shopify_client,
        world.erpnext_client,
        world.config,
        order_settings(world.store),
        now,
    )


def book(world: World, now: datetime = LATER) -> None:
    book_orders(
        world.store,
        world.erpnext_client,
        world.config,
        order_settings(world.store),
        now,
        HELSINKI,
        lambda _order_id: True,
        lambda _order_id: 0,
    )


def diverged(world: World, order_id: str = ORDER_ID) -> dict[str, str] | None:
    found = [
        p for p in world.open_of(ProblemKind.ORDER_DIVERGED) if p.subject == order_id
    ]
    return dict(found[0].details) if found else None


def booked_order(
    world: World,
    *,
    transactions: list[Node] | None = None,
    fulfillments: list[Node] | None = None,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, transactions=transactions, fulfillments=fulfillments)
    world.run()


# Re-reading orders the poll did not see change


def test_a_payment_whose_success_did_not_move_updated_at_is_booked(
    world: World,
) -> None:
    pending = sale_event(1)
    pending["status"] = "PENDING"
    booked_order(world, transactions=[pending])
    success = sale_event(1)
    world.shop.orders[order_gid(1001)]["transactions"] = [success]
    world.run(LATER)
    assert world.erpnext.of("Payment Entry") == []

    reconcile(world)
    book(world)

    assert world.statuses()["gid://shopify/OrderTransaction/1#SUCCESS"] is (
        EventStatus.APPLIED
    )
    (payment,) = world.erpnext.submitted("Payment Entry")
    assert payment["paid_amount"] == 46.0


def test_an_old_order_with_nothing_open_is_not_read_again(world: World) -> None:
    booked_order(world)
    world.erpnext.doc("Sales Order", "SO-0001")["status"] = "Completed"
    world.shop.order_reads.clear()

    reconcile(world, CREATED + RECENT_ORDERS + HOUR)

    assert world.shop.order_reads == []


def test_an_old_order_with_an_open_sales_order_is_read_again(world: World) -> None:
    booked_order(world)
    world.shop.order_reads.clear()

    reconcile(world, CREATED + RECENT_ORDERS + HOUR)

    assert world.shop.order_reads == [order_gid(1001)]


def test_an_old_order_with_only_an_open_problem_is_read_and_cleared(
    world: World,
) -> None:
    booked_order(world)
    world.erpnext.doc("Sales Order", "SO-0001")["status"] = "Completed"
    invoice = world.erpnext.doc("Sales Invoice", "SI-0001")
    invoice["grand_total"] = 50.0
    reconcile(world)
    assert diverged(world) is not None
    invoice["grand_total"] = 46.0
    world.shop.order_reads.clear()

    reconcile(world, CREATED + RECENT_ORDERS + HOUR)

    assert world.shop.order_reads == [order_gid(1001)]
    assert diverged(world) is None


def test_an_old_order_left_unreadable_is_read_and_cleared(world: World) -> None:
    booked_order(world)
    world.erpnext.doc("Sales Order", "SO-0001")["status"] = "Completed"
    unreadable = Problem(ProblemKind.ORDER_UNREADABLE, order_gid(1001), {})
    with store_transaction(world.store):
        record_found(world.store, [unreadable], LATER)
    world.shop.order_reads.clear()

    reconcile(world, CREATED + RECENT_ORDERS + HOUR)

    assert world.shop.order_reads == [order_gid(1001)]
    assert world.open_of(ProblemKind.ORDER_UNREADABLE) == []


def test_an_old_order_with_a_failed_event_is_read_again(world: World) -> None:
    world.place(1001, DOMESTIC)
    world.run()
    world.shop.order_reads.clear()

    reconcile(world, CREATED + RECENT_ORDERS + HOUR)

    assert world.shop.order_reads == [order_gid(1001)]


def test_an_old_order_whose_placement_was_skipped_is_not_read_again(
    world: World,
) -> None:
    world.place(1001, DOMESTIC)
    world.run()
    (placement,) = order_events(world.store, ORDER_ID)
    with store_transaction(world.store):
        skip_event(world.store, ORDER_ID, placement, "booked by hand", LATER, "alice")
    world.shop.update(1001, LATER, fulfillments=[shipped(1, [(1, 2)], at=LATER)])
    world.run(LATER + HOUR)
    world.shop.order_reads.clear()

    reconcile(world, CREATED + RECENT_ORDERS + HOUR)

    assert world.shop.order_reads == []


@pytest.fixture
def read_limit_of_two(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reconcile_module, "ORDER_READ_LIMIT", 2)


def booked_orders(world: World, count: int) -> None:
    world.bind(1)
    for n in range(1001, 1001 + count):
        world.place(n, DOMESTIC)
    world.run()


@pytest.mark.usefixtures("read_limit_of_two")
def test_rereads_are_capped_and_the_rest_are_read_next(world: World) -> None:
    booked_orders(world, 3)
    world.erpnext.doc("Sales Invoice", "SI-0003")["grand_total"] = 50.0
    world.shop.order_reads.clear()

    reconcile(world)

    assert world.shop.order_reads == [order_gid(1001), order_gid(1002)]
    # Documents are checked for every candidate, read or not.
    assert diverged(world, "1003") is not None

    world.shop.order_reads.clear()
    reconcile(world, LATER + HOUR)

    assert world.shop.order_reads == [order_gid(1003), order_gid(1001)]


@pytest.mark.usefixtures("read_limit_of_two")
def test_an_orphan_whose_order_was_not_read_again_stays_flagged(
    world: World,
) -> None:
    booked_orders(world, 3)
    del world.shop.orders[order_gid(1002)]
    reconcile(world)
    assert set(orphans(world)) == {"SO-0002"}
    world.shop.order_reads.clear()

    # Reads 1003 and 1001, which were read longest ago, not 1002.
    reconcile(world, LATER + HOUR)

    assert world.shop.order_reads == [order_gid(1003), order_gid(1001)]
    assert set(orphans(world)) == {"SO-0002"}


# Documents checked against what was booked


def test_an_invoice_changed_by_hand_flags_the_order_until_it_is_restored(
    world: World,
) -> None:
    booked_order(world)
    invoice = world.erpnext.doc("Sales Invoice", "SI-0001")
    invoice["grand_total"] = 50.0

    reconcile(world)

    assert diverged(world) == {
        "Order": "#1001",
        "Sales Invoice SI-0001": (
            "ERPNext's totals differ from those booked: grand_total 50.00,"
            " Shopify 46.00"
        ),
    }

    invoice["grand_total"] = 46.0
    reconcile(world, LATER + HOUR)

    assert diverged(world) is None


def test_a_cancelled_payment_entry_flags_the_order(world: World) -> None:
    booked_order(world, transactions=[sale_event(1)])
    world.erpnext.cancel("Payment Entry", "PE-0001")

    reconcile(world)

    assert diverged(world) == {
        "Order": "#1001",
        "Payment Entry PE-0001": "cancelled in ERPNext",
    }


def test_a_deleted_sales_order_and_delivery_note_flag_the_order(
    world: World,
) -> None:
    booked_order(world, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.docs["Delivery Note"].clear()
    world.erpnext.docs["Sales Order"].clear()

    reconcile(world)

    assert diverged(world) == {
        "Order": "#1001",
        "Sales Order SO-0001": "missing in ERPNext",
        "Delivery Note DN-0001": "missing in ERPNext",
    }


def test_a_delivery_note_made_by_hand_is_checked_by_its_name(world: World) -> None:
    world.bind(1)
    world.erpnext.docs["Delivery Note"] = [
        {
            "name": "DN-HAND",
            "shopify_fulfillment_id": "1",
            "docstatus": 1,
            "items": [],
        }
    ]
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.run()
    reconcile(world)
    assert diverged(world) is None

    world.erpnext.doc("Delivery Note", "DN-HAND")["docstatus"] = 2
    reconcile(world, LATER + HOUR)

    assert diverged(world) == {
        "Order": "#1001",
        "Delivery Note DN-HAND": "cancelled in ERPNext",
    }


def test_a_second_live_document_with_the_key_flags_the_order(world: World) -> None:
    booked_order(world)
    invoice = world.erpnext.doc("Sales Invoice", "SI-0001")
    world.erpnext.docs["Sales Invoice"].append(invoice | {"name": "SI-0002"})

    reconcile(world)

    assert diverged(world) == {
        "Order": "#1001",
        "Sales Invoice SI-0001": "2 live documents carry its key",
    }


def test_a_draft_left_after_a_cancelled_document_flags_the_order(
    world: World,
) -> None:
    booked_order(world)
    world.erpnext.doc("Sales Order", "SO-0001")["docstatus"] = 0

    reconcile(world)

    assert diverged(world) == {
        "Order": "#1001",
        "Sales Order SO-0001": "not submitted in ERPNext",
    }


def test_a_refulfilled_orders_cancelled_delivery_note_raises_nothing(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.run()
    world.shop.update(
        1001,
        AFTER,
        fulfillments=[
            shipped(1, [(1, 2)], "CANCELLED", updated=AFTER),
            shipped(2, [(1, 2)], at=AFTER),
        ],
    )
    world.run(AFTER + MINUTE)
    assert world.erpnext.doc("Delivery Note", "DN-0001")["docstatus"] == 2

    reconcile(world, AFTER + 2 * MINUTE)

    assert diverged(world) is None


def test_cancelling_the_documents_of_an_order_cancelled_in_shopify_raises_nothing(
    world: World,
) -> None:
    booked_order(world)
    world.shop.update(1001, AFTER, cancelledAt=shopify_time(AFTER))
    world.run(AFTER + MINUTE)
    assert "manual" in world.actions()
    world.erpnext.cancel("Sales Invoice", "SI-0001")
    world.erpnext.cancel("Sales Order", "SO-0001")

    reconcile(world, AFTER + 2 * MINUTE)

    assert diverged(world) is None


def test_cancelling_an_edited_orders_invoice_raises_nothing(world: World) -> None:
    booked_order(world)
    world.shop.update(
        1001,
        AFTER,
        agreements=[
            agreement(1001, "ORDER", CREATED, DOMESTIC),
            agreement(1002, "ORDER_EDIT", AFTER),
        ],
    )
    world.run(AFTER + MINUTE)
    assert "manual" in world.actions()
    world.erpnext.cancel("Sales Invoice", "SI-0001")

    reconcile(world, AFTER + 2 * MINUTE)

    assert diverged(world) is None


def test_a_refunded_order_whose_payment_is_cancelled_is_still_flagged(
    world: World,
) -> None:
    booked_order(world, transactions=[sale_event(1)])
    world.shop.update(
        1001,
        AFTER,
        transactions=[sale_event(1), transaction(2, "REFUND", "SUCCESS", AFTER)],
    )
    world.run(AFTER + MINUTE)
    assert "manual" in world.actions()
    world.erpnext.cancel("Payment Entry", "PE-0001")

    reconcile(world, AFTER + 2 * MINUTE)

    assert diverged(world) == {
        "Order": "#1001",
        "Payment Entry PE-0001": "cancelled in ERPNext",
    }


def test_an_order_as_booked_raises_nothing(world: World) -> None:
    booked_order(
        world, transactions=[sale_event(1)], fulfillments=[shipped(1, [(1, 2)])]
    )

    reconcile(world)

    assert world.open_of(ProblemKind.ORDER_DIVERGED) == []
    assert world.open_of(ProblemKind.ORPHANED_SALES_ORDER) == []


# Sales Orders whose Shopify order is gone


def orphan(name: str = "SO-9999", order_id: str = "9999") -> dict[str, object]:
    return {
        "name": name,
        "docstatus": 1,
        "status": "To Deliver and Bill",
        CONNECTOR_KEY_FIELD: f"gid://shopify/OrderAgreement/{order_id}:sales-order",
        "shopify_order_id": order_id,
        "items": [],
    }


def orphans(world: World) -> dict[str, dict[str, str]]:
    return {
        p.subject: dict(p.details)
        for p in world.open_of(ProblemKind.ORPHANED_SALES_ORDER)
    }


def test_a_sales_order_of_an_order_unknown_to_the_ledger_is_flagged_until_closed(
    world: World,
) -> None:
    world.erpnext.docs["Sales Order"] = [orphan()]

    reconcile(world)

    assert orphans(world) == {
        "SO-9999": {
            "Shopify order ID": "9999",
            "Reason": "The connector's ledger holds no such Shopify order",
        }
    }

    world.erpnext.doc("Sales Order", "SO-9999")["status"] = "Closed"
    reconcile(world, LATER + HOUR)

    assert orphans(world) == {}


def test_a_sales_order_of_an_order_deleted_in_shopify_is_flagged(
    world: World,
) -> None:
    booked_order(world)
    del world.shop.orders[order_gid(1001)]

    reconcile(world)

    assert orphans(world) == {
        "SO-0001": {
            "Shopify order ID": ORDER_ID,
            "Order": "#1001",
            "Reason": "The Shopify order no longer exists",
        }
    }


def test_a_sales_order_without_the_connectors_key_is_not_listed(
    world: World,
) -> None:
    hand_made = orphan()
    del hand_made[CONNECTOR_KEY_FIELD]
    world.erpnext.docs["Sales Order"] = [hand_made]

    reconcile(world)

    assert orphans(world) == {}


# ERPNext-first orders


def test_an_erpnext_first_order_whose_sales_order_was_deleted_is_flagged(
    world: World,
) -> None:
    world.erpnext.docs["Sales Order"] = [
        {"name": "SO-HAND-0001", "docstatus": 1, "status": "Completed", "items": []}
    ]
    world.shop.add(order_node(1001, created_at=CREATED, tags=(TAG,)))
    world.run()
    assert world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER) == []
    world.erpnext.docs["Sales Order"].clear()

    reconcile(world)

    (problem,) = world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER)
    assert problem.subject == ORDER_ID


# Accepting a deliberate correction


def accept(world: World, now: datetime = LATER + HOUR) -> list[StandingDocument]:
    order = stored_order(world.store, ORDER_ID)
    assert order is not None
    documents = standing_documents(
        world.store, world.erpnext_client, order, time.monotonic() + HOUR.seconds
    )
    with store_transaction(world.store):
        accept_order(world.store, order, documents, now, "alice")
    return documents


def amend(
    world: World, doctype: str, name: str, suffix: int = 1, *, copy_key: bool = False
) -> Document:
    """Cancel the document and add its submitted amendment, as the desk does."""
    world.erpnext.cancel(doctype, name)
    original = world.erpnext.doc(doctype, name)
    amendment = original | {
        "name": f"{name.rsplit('-', 1)[0] if suffix > 1 else name}-{suffix}",
        "amended_from": name,
        "docstatus": 1,
        CONNECTOR_KEY_FIELD: original[CONNECTOR_KEY_FIELD] if copy_key else None,
    }
    world.erpnext.docs[doctype].append(amendment)
    return amendment


def acceptances(world: World) -> list[object]:
    return [
        e.detail
        for e in order_record(world.store, ORDER_ID)
        if e.action == ACCEPTED_RECORD_ACTION
    ]


ACCEPTED_SALES_ORDER = StandingDocument(
    "Sales Order",
    "SO-0001",
    "SO-0001",
    {
        "net_total": Decimal("28.69"),
        "total_taxes_and_charges": Decimal("17.31"),
        "grand_total": Decimal("46.00"),
    },
    "Sales Order",
)


@pytest.mark.parametrize("copy_key", [False, True])
def test_an_accepted_amended_invoice_is_compared_with_its_accepted_totals(
    world: World, copy_key: bool
) -> None:
    booked_order(world)
    amendment = amend(world, "Sales Invoice", "SI-0001", copy_key=copy_key)
    amendment["grand_total"] = 50.0
    reconcile(world)
    assert diverged(world) is not None

    accepted = accept(world)

    assert accepted == [
        ACCEPTED_SALES_ORDER,
        StandingDocument(
            "Sales Invoice",
            "SI-0001",
            "SI-0001-1",
            {
                "net_total": Decimal("28.69"),
                "total_taxes_and_charges": Decimal("17.31"),
                "grand_total": Decimal("50.00"),
            },
            "Sales Invoice",
        ),
    ]
    assert diverged(world) is None
    reconcile(world, LATER + 2 * HOUR)
    assert diverged(world) is None

    amendment["grand_total"] = 55.0
    reconcile(world, LATER + 3 * HOUR)

    assert diverged(world) == {
        "Order": "#1001",
        "Sales Invoice SI-0001-1": (
            "ERPNext's totals differ from those accepted: grand_total 55.00,"
            " accepted 50.00"
        ),
    }


def test_accepting_follows_a_chain_of_amendments(world: World) -> None:
    booked_order(world)
    amend(world, "Sales Invoice", "SI-0001")
    second = amend(world, "Sales Invoice", "SI-0001-1", 2)
    second["grand_total"] = 50.0
    reconcile(world)

    (_, invoice) = accept(world)

    assert invoice.name == "SI-0001-2"
    reconcile(world, LATER + 2 * HOUR)
    assert diverged(world) is None


def test_an_accepted_invoice_amended_again_is_accepted_from_its_amendment(
    world: World,
) -> None:
    booked_order(world)
    amend(world, "Sales Invoice", "SI-0001")
    reconcile(world)
    accept(world)
    amend(world, "Sales Invoice", "SI-0001-1", 2)
    reconcile(world, LATER + 2 * HOUR)
    assert diverged(world) == {
        "Order": "#1001",
        "Sales Invoice SI-0001-1": "cancelled in ERPNext",
    }

    (_, invoice) = accept(world, LATER + 3 * HOUR)

    assert (invoice.booked, invoice.name) == ("SI-0001", "SI-0001-2")
    reconcile(world, LATER + 4 * HOUR)
    assert diverged(world) is None


def test_a_document_accepted_as_gone_is_not_checked_again(world: World) -> None:
    booked_order(world, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.docs["Delivery Note"].clear()
    reconcile(world)
    assert diverged(world) is not None

    (_, _, note) = accept(world)

    assert note == StandingDocument(
        "Delivery Note", "DN-0001", None, {}, "Delivery Note"
    )
    world.erpnext.requests.clear()
    reconcile(world, LATER + 2 * HOUR)
    assert diverged(world) is None
    assert ("GET", "Delivery Note") not in world.erpnext.requests

    reconcile(world, LATER + 3 * HOUR)
    accept_again = accept(world, LATER + 4 * HOUR)
    assert accept_again[-1] == note


def test_a_document_left_as_it_was_booked_is_still_checked_after_accepting(
    world: World,
) -> None:
    booked_order(world, transactions=[sale_event(1)])
    amend(world, "Sales Order", "SO-0001")
    reconcile(world)
    accept(world)

    world.erpnext.cancel("Payment Entry", "PE-0001")
    reconcile(world, LATER + 2 * HOUR)

    assert diverged(world) == {
        "Order": "#1001",
        "Payment Entry PE-0001": "cancelled in ERPNext",
    }


def test_accepting_a_draft_amendment_is_refused_and_writes_nothing(
    world: World,
) -> None:
    booked_order(world)
    amend(world, "Sales Invoice", "SI-0001")["docstatus"] = 0
    reconcile(world)

    with pytest.raises(AcceptRefused, match="SI-0001-1: not submitted in ERPNext"):
        accept(world)

    assert acceptances(world) == []
    assert diverged(world) is not None


def test_a_payment_captured_after_accepting_pays_the_amended_invoice(
    world: World,
) -> None:
    pending = sale_event(1)
    pending["status"] = "PENDING"
    booked_order(world, transactions=[pending])
    amend(world, "Sales Invoice", "SI-0001")
    reconcile(world)
    accept(world)
    assert world.booked() == ("SO-0001", "SI-0001-1")

    world.shop.orders[order_gid(1001)]["transactions"] = [sale_event(1)]
    reconcile(world, LATER + 2 * HOUR)
    book(world, LATER + 2 * HOUR)

    (payment,) = world.erpnext.submitted("Payment Entry")
    assert payment["references"] == [
        {
            "reference_doctype": "Sales Invoice",
            "reference_name": "SI-0001-1",
            "allocated_amount": 46.0,
        }
    ]


def test_a_fulfillment_after_accepting_delivers_against_the_amended_sales_order(
    world: World,
) -> None:
    booked_order(world)
    amend(world, "Sales Order", "SO-0001")
    reconcile(world)
    accept(world)
    assert world.booked() == ("SO-0001-1", "SI-0001")

    world.shop.orders[order_gid(1001)]["fulfillments"] = [shipped(1, [(1, 2)])]
    reconcile(world, LATER + 2 * HOUR)
    book(world, LATER + 2 * HOUR)

    (note,) = world.erpnext.submitted("Delivery Note")
    assert {against for _, _, against, _ in rows_of(note)} == {"SO-0001-1"}


@pytest.mark.parametrize(
    ("doctype", "name"), [("Sales Order", "SO-0001"), ("Sales Invoice", "SI-0001")]
)
@pytest.mark.parametrize("deleted", [False, True])
def test_accepting_a_sales_document_none_stands_for_is_refused(
    world: World, doctype: str, name: str, deleted: bool
) -> None:
    booked_order(world)
    if deleted:
        world.erpnext.docs[doctype].clear()
    else:
        world.erpnext.cancel(doctype, name)
    reconcile(world)

    with pytest.raises(
        AcceptRefused, match=f"{doctype} {name}: no live document stands for it"
    ):
        accept(world)

    assert acceptances(world) == []
    assert diverged(world) is not None


def test_accepting_a_payment_none_stands_for_is_refused(world: World) -> None:
    booked_order(world, transactions=[sale_event(1)])
    world.erpnext.cancel("Payment Entry", "PE-0001")
    reconcile(world)

    with pytest.raises(AcceptRefused) as refused:
        accept(world)

    assert str(refused.value) == "Payment Entry PE-0001: no live document stands for it"
    assert acceptances(world) == []


def amend_paid_invoice(world: World) -> None:
    booked_order(world, transactions=[sale_event(1)])
    amend(world, "Sales Invoice", "SI-0001")
    reconcile(world)


AMENDED_INVOICE = [
    {
        "reference_doctype": "Sales Invoice",
        "reference_name": "SI-0001-1",
        "allocated_amount": 46.0,
    }
]


def test_accepting_an_amended_invoice_whose_payment_was_cancelled_is_refused(
    world: World,
) -> None:
    amend_paid_invoice(world)
    world.erpnext.cancel("Payment Entry", "PE-0001")

    with pytest.raises(AcceptRefused) as refused:
        accept(world)

    assert str(refused.value) == (
        "Payment Entry PE-0001: no live document stands for it; amend it and"
        " allocate the amendment to Sales Invoice SI-0001-1 first"
    )
    assert acceptances(world) == []


def test_accepting_an_amended_invoice_whose_payment_pays_the_old_one_is_refused(
    world: World,
) -> None:
    amend_paid_invoice(world)

    with pytest.raises(AcceptRefused) as refused:
        accept(world)

    assert str(refused.value) == (
        "Payment Entry PE-0001: not allocated to Sales Invoice SI-0001-1;"
        " allocate it to that invoice first"
    )
    assert acceptances(world) == []


@pytest.mark.parametrize("amended", [False, True])
def test_an_amended_invoice_is_accepted_once_its_payment_pays_it(
    world: World, amended: bool
) -> None:
    amend_paid_invoice(world)
    if amended:
        payment = amend(world, "Payment Entry", "PE-0001")
    else:
        payment = world.erpnext.doc("Payment Entry", "PE-0001")
    payment["references"] = AMENDED_INVOICE

    (_, invoice, accepted) = accept(world)

    assert invoice.name == "SI-0001-1"
    assert accepted.name == ("PE-0001-1" if amended else "PE-0001")
    reconcile(world, LATER + 2 * HOUR)
    assert diverged(world) is None


def test_no_payment_is_read_after_the_deadline(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    amend_paid_invoice(world)
    world.erpnext.doc("Payment Entry", "PE-0001")["references"] = AMENDED_INVOICE
    requests = world.erpnext.requests
    requests.clear()
    # The deadline passes once the Payment Entry is listed, before it is read.
    monkeypatch.setattr(
        reconcile_module.time,
        "monotonic",
        lambda: 2.0 if ("GET", "Payment Entry") in requests else 0.0,
    )
    order = stored_order(world.store, ORDER_ID)
    assert order is not None

    with pytest.raises(reconcile_module.ReadDeadlinePassed):
        standing_documents(world.store, world.erpnext_client, order, 1.0)

    assert requests.count(("GET", "Payment Entry")) == 1


def test_accepting_two_live_documents_with_the_key_is_refused(world: World) -> None:
    booked_order(world)
    invoice = world.erpnext.doc("Sales Invoice", "SI-0001")
    world.erpnext.docs["Sales Invoice"].append(invoice | {"name": "SI-0002"})
    reconcile(world)

    with pytest.raises(AcceptRefused, match="2 live documents"):
        accept(world)

    assert acceptances(world) == []


def test_accepting_while_erpnext_fails_writes_nothing(world: World) -> None:
    booked_order(world)
    amend(world, "Sales Invoice", "SI-0001")
    reconcile(world)
    world.erpnext.down = True

    with pytest.raises(ErpNextError):
        accept(world)

    assert acceptances(world) == []
    assert diverged(world) is not None


def test_the_acceptance_is_recorded_with_the_operator(world: World) -> None:
    booked_order(world)
    amend(world, "Sales Invoice", "SI-0001")
    reconcile(world)

    accept(world)

    entry = order_record(world.store, ORDER_ID)[-1]
    assert (entry.operator, entry.action) == ("alice", ACCEPTED_RECORD_ACTION)
    assert entry.detail["documents"] == [
        {
            "doctype": "Sales Order",
            "kind": "Sales Order",
            "booked": "SO-0001",
            "accepted": "SO-0001",
            "totals": {
                "grand_total": "46.00",
                "net_total": "28.69",
                "total_taxes_and_charges": "17.31",
            },
        },
        {
            "doctype": "Sales Invoice",
            "kind": "Sales Invoice",
            "booked": "SI-0001",
            "accepted": "SI-0001-1",
            "totals": {
                "grand_total": "46.00",
                "net_total": "28.69",
                "total_taxes_and_charges": "17.31",
            },
        },
    ]


OLD = CREATED + RECENT_ORDERS + HOUR


def accepted_amended_sales_order(world: World) -> Document:
    """An order whose Sales Order was amended without the key and accepted."""
    booked_order(world)
    amendment = amend(world, "Sales Order", "SO-0001")
    reconcile(world)
    accept(world)
    assert world.booked() == ("SO-0001-1", "SI-0001")
    world.shop.order_reads.clear()
    return amendment


@pytest.mark.parametrize(
    ("doctype", "name"), [("Sales Order", "SO-0001-1"), ("Sales Invoice", "SI-0001")]
)
def test_an_old_order_with_an_open_accepted_sales_order_is_still_checked(
    world: World, doctype: str, name: str
) -> None:
    accepted_amended_sales_order(world)

    reconcile(world, OLD)

    assert world.shop.order_reads == [order_gid(1001)]
    assert diverged(world) is None
    assert orphans(world) == {}

    world.erpnext.cancel(doctype, name)
    reconcile(world, OLD + HOUR)

    assert diverged(world) == {
        "Order": "#1001",
        f"{doctype} {name}": "cancelled in ERPNext",
    }


@pytest.mark.parametrize("status", ["Completed", "Closed"])
def test_an_old_order_with_a_finished_accepted_sales_order_is_not_read_again(
    world: World, status: str
) -> None:
    accepted_amended_sales_order(world)["status"] = status

    reconcile(world, OLD)

    assert world.shop.order_reads == []


def test_without_an_acceptance_no_ledger_sales_order_is_read(world: World) -> None:
    booked_order(world)
    world.erpnext.doc("Sales Order", "SO-0001")["status"] = "Completed"
    world.erpnext.requests.clear()

    reconcile(world, OLD)

    # Only the list of open Sales Orders carrying the key.
    assert world.erpnext.requests.count(("GET", "Sales Order")) == 1


# Dry-run and failures


def test_dry_run_rereads_orders_without_reading_erpnext(tmp_path: Path) -> None:
    world = World(tmp_path / "dry.sqlite3", OrderMode.DRY_RUN)
    pending = sale_event(1)
    pending["status"] = "PENDING"
    world.bind(1)
    world.place(1001, DOMESTIC, transactions=[pending])
    world.run()
    world.shop.orders[order_gid(1001)]["transactions"] = [sale_event(1)]
    world.erpnext.requests.clear()

    reconcile(world)

    assert "gid://shopify/OrderTransaction/1#SUCCESS" in world.statuses()
    assert world.erpnext.requests == []
    world.store.close()


def test_a_shopify_failure_ends_reconciliation_and_resolves_nothing(
    world: World,
) -> None:
    booked_order(world)
    world.place(1002, DOMESTIC)
    world.run()
    world.erpnext.doc("Sales Invoice", "SI-0001")["grand_total"] = 50.0
    world.erpnext.docs["Sales Order"].append(orphan())
    reconcile(world)
    assert diverged(world) is not None
    assert set(orphans(world)) == {"SO-9999"}
    world.erpnext.doc("Sales Invoice", "SI-0001")["grand_total"] = 46.0
    world.erpnext.doc("Sales Order", "SO-9999")["status"] = "Closed"
    world.shop.broken_orders.add(order_gid(1002))

    reconcile(world, LATER + HOUR)

    assert diverged(world) is not None
    assert set(orphans(world)) == {"SO-9999"}


def test_an_erpnext_failure_ends_reconciliation_quietly(world: World) -> None:
    booked_order(world)
    world.erpnext.doc("Sales Invoice", "SI-0001")["grand_total"] = 50.0
    reconcile(world)
    world.erpnext.doc("Sales Invoice", "SI-0001")["grand_total"] = 46.0
    world.erpnext.down = True
    world.shop.order_reads.clear()

    reconcile(world, LATER + HOUR)

    assert diverged(world) is not None
    assert world.shop.order_reads == []


def test_withheld_customer_data_ends_reconciliation_quietly(world: World) -> None:
    booked_order(world)
    world.shop.customers_denied = True

    reconcile(world)

    assert world.open_of(ProblemKind.ORDER_ACCESS) == []


def test_reconciliation_needs_orders_on(world: World) -> None:
    pending = transaction(1, "SALE", "PENDING", CREATED)
    world.place(1001, DOMESTIC, transactions=[pending])

    with pytest.raises(ValueError, match="orders"):
        reconcile_orders(
            world.store,
            world.shopify_client,
            world.erpnext_client,
            world.config,
            OrderSettings(OrderMode.OFF, (), None, None, None),
            LATER,
        )


# Refund booking's documents (step B2)

CREDIT_EVENT = "gid://shopify/RefundAgreement/2"
REFUND_EVENT = "gid://shopify/OrderTransaction/3#SUCCESS"


def credited_and_refunded(world: World) -> None:
    """The order's refund recorded as booked: a credit note and a refund
    Payment Entry, applied as refund booking records them."""
    stamp = utc_timestamp(AFTER)
    for source_id, state, source in (
        (CREDIT_EVENT, "", "agreement"),
        ("gid://shopify/OrderTransaction/3", "SUCCESS", "transaction"),
    ):
        world.store.execute(
            "INSERT INTO order_events (source_id, state, order_id, source, kind,"
            " stream, occurred_at, recorded_at, status, data)"
            " VALUES (?, ?, ?, ?, 'REFUND', 'accounting', ?, ?, 'applied', '{}')",
            (source_id, state, ORDER_ID, source, stamp, stamp),
        )
    with store_transaction(world.store):
        append_record(
            world.store,
            ORDER_ID,
            LATER,
            CREDITED_RECORD_ACTION,
            {"event": CREDIT_EVENT, "credit note": "SI-0009"},
        )
        append_record(
            world.store,
            ORDER_ID,
            LATER,
            REFUNDED_RECORD_ACTION,
            {"event": REFUND_EVENT, "payment entry": "PE-0009"},
        )


def test_credit_notes_and_refund_payments_are_checked_by_their_keys(
    world: World,
) -> None:
    booked_order(world)
    credited_and_refunded(world)

    reconcile(world)

    assert diverged(world) == {
        "Order": "#1001",
        "Sales Invoice SI-0009": "missing in ERPNext",
        "Payment Entry PE-0009": "missing in ERPNext",
    }

    for doctype, name, key in (
        ("Sales Invoice", "SI-0009", f"{CREDIT_EVENT}:credit-note"),
        ("Payment Entry", "PE-0009", f"{REFUND_EVENT}:payment-entry"),
    ):
        world.erpnext.docs.setdefault(doctype, []).append(
            {"name": name, "docstatus": 1, CONNECTOR_KEY_FIELD: key}
        )
    reconcile(world, LATER + HOUR)

    assert diverged(world) is None


def refunded(world: World) -> Refunds:
    """Order 1001 paid, then refund 9 of one unit booked as a credit note
    and a refund payment."""
    order = Refunds(world)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])
    world.run(REFUNDED + MINUTE)
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    return order


RECONCILED = REFUNDED + HOUR


def test_a_refunded_order_whose_documents_match_raises_nothing(world: World) -> None:
    refunded(world)

    reconcile(world, RECONCILED)

    assert world.open_of(ProblemKind.ORDER_DIVERGED) == []


def test_a_credit_note_deleted_by_hand_flags_the_order(world: World) -> None:
    refunded(world)
    (credit_note,) = credit_notes(world)
    world.erpnext.docs["Sales Invoice"].remove(credit_note)

    reconcile(world, RECONCILED)

    found = diverged(world)
    assert found is not None
    assert found[f"Sales Invoice {credit_note['name']}"] == "missing in ERPNext"


def test_each_document_of_a_refund_is_checked(world: World) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(
        9,
        REFUNDED,
        [[*ONE_UNIT, *SHIPPING_BACK]],
        [refund_event(8), refund_event(9, amount="10.00")],
    )
    world.run(REFUNDED + MINUTE)
    (credit_note,) = credit_notes(world)
    first, second = refund_payments(world)

    for doctype, doc in (
        ("Sales Invoice", credit_note),
        ("Payment Entry", first),
        ("Payment Entry", second),
    ):
        world.erpnext.cancel(doctype, doc["name"])

    reconcile(world, RECONCILED)

    found = diverged(world)
    assert found is not None
    for doctype, doc in (
        ("Sales Invoice", credit_note),
        ("Payment Entry", first),
        ("Payment Entry", second),
    ):
        assert found[f"{doctype} {doc['name']}"] == "cancelled in ERPNext"


def test_a_failed_refund_does_not_stop_the_orders_checks(world: World) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8, status="FAILURE")])
    world.run(REFUNDED + MINUTE)
    assert world.statuses()["gid://shopify/RefundAgreement/900"] is (EventStatus.MANUAL)
    (invoice,) = world.erpnext.submitted("Sales Invoice")
    world.erpnext.cancel("Sales Invoice", invoice["name"])

    reconcile(world, RECONCILED)

    found = diverged(world)
    assert found is not None
    assert found[f"Sales Invoice {invoice['name']}"] == "cancelled in ERPNext"


def reallocate(payment: Document, invoice: str) -> None:
    references = payment["references"]
    assert isinstance(references, list)
    payment["references"] = [
        {**reference, "reference_name": invoice} for reference in references
    ]


def sale_payment(world: World) -> Document:
    return next(
        p
        for p in world.erpnext.submitted("Payment Entry")
        if p["payment_type"] == "Receive"
    )


def the_invoice(world: World) -> Document:
    return next(
        i for i in world.erpnext.submitted("Sales Invoice") if not i.get("is_return")
    )


def test_accepting_an_amended_credit_note_keeps_the_orders_invoice(
    world: World,
) -> None:
    refunded(world)
    invoice = the_invoice(world)
    (credit_note,) = credit_notes(world)
    (payment,) = refund_payments(world)
    amendment = amend(world, "Sales Invoice", str(credit_note["name"]))
    reallocate(payment, str(amendment["name"]))
    reconcile(world, RECONCILED)
    assert diverged(world) is not None

    accepted = accept(world, RECONCILED + MINUTE)

    note = next(d for d in accepted if d.booked == credit_note["name"])
    assert (note.kind, note.name) == ("Credit Note", amendment["name"])
    assert world.booked()[1] == invoice["name"]
    (detail,) = acceptances(world)
    assert isinstance(detail, dict)
    assert {
        "doctype": "Sales Invoice",
        "kind": "Credit Note",
        "booked": credit_note["name"],
        "accepted": amendment["name"],
        "totals": {
            "grand_total": "-18.00",
            "net_total": "-14.35",
            "total_taxes_and_charges": "-3.65",
        },
    } in detail["documents"]
    assert diverged(world) is None
    reconcile(world, RECONCILED + HOUR)
    assert diverged(world) is None


def test_an_accepted_credit_note_with_another_total_is_not_compared_with_shopify(
    world: World,
) -> None:
    refunded(world)
    (credit_note,) = credit_notes(world)
    (payment,) = refund_payments(world)
    amendment = amend(world, "Sales Invoice", str(credit_note["name"]))
    amendment["grand_total"] = -15.0
    reallocate(payment, str(amendment["name"]))
    accept(world, RECONCILED)

    reconcile(world, RECONCILED + HOUR)

    assert diverged(world) is None


def test_accepting_an_amended_credit_note_needs_its_refund_paid_from_it(
    world: World,
) -> None:
    refunded(world)
    (credit_note,) = credit_notes(world)
    (payment,) = refund_payments(world)
    amendment = amend(world, "Sales Invoice", str(credit_note["name"]))

    with pytest.raises(AcceptRefused) as refused:
        accept(world, RECONCILED)

    assert str(refused.value) == (
        f"Payment Entry {payment['name']}: not allocated to Sales Invoice"
        f" {amendment['name']}; allocate it to that invoice first"
    )


def test_accepting_an_amended_invoice_leaves_refunds_on_their_credit_note(
    world: World,
) -> None:
    refunded(world)
    invoice = the_invoice(world)
    amendment = amend(world, "Sales Invoice", str(invoice["name"]))
    reallocate(sale_payment(world), str(amendment["name"]))

    accepted = accept(world, RECONCILED)

    assert world.booked()[1] == amendment["name"]
    assert [d.kind for d in accepted if d.name != d.booked] == ["Sales Invoice"]


# Skipping a refund

FIRST_AGREEMENT = "gid://shopify/RefundAgreement/900"
SECOND_AGREEMENT = "gid://shopify/RefundAgreement/901"
REFUND_PAYMENT = "gid://shopify/OrderTransaction/8#SUCCESS"
NEXT_AGREEMENT = "gid://shopify/RefundAgreement/1000"
NEXT_PAYMENT = "gid://shopify/OrderTransaction/21#SUCCESS"
LINES, CASH = pair(ONE_UNIT, "18.00")


def refused_refund(world: World, *, another: bool = False) -> Refunds:
    """Refund 9 of a Shopify Payments pair, read with its lines agreement
    and its payment, whose credit note ERPNext refused; with `another`,
    refund 10 a minute later, held behind it."""
    order = Refunds(world)
    world.run()
    order.add_refund(9, REFUNDED, [LINES], [refund_event(8)])
    if another:
        later = REFUNDED + MINUTE
        order.add_refund(10, later, [SHIPPING_BACK], [refund_event(21, later, "10.00")])
    world.erpnext.refusals["Sales Invoice"] = 1
    world.run(REFUNDED + 2 * MINUTE)
    statuses = world.statuses()
    assert statuses[FIRST_AGREEMENT] is EventStatus.FAILED
    assert statuses[REFUND_PAYMENT] is EventStatus.PENDING
    return order


def skip(world: World, key: str, now: datetime) -> tuple[str, ...]:
    event = next(e for e in order_events(world.store, ORDER_ID) if e.key == key)
    with store_transaction(world.store):
        return skip_event(world.store, ORDER_ID, event, "credited by hand", now, "bob")


SKIPPED_AT = REFUNDED + 10 * MINUTE


def test_skipping_a_refused_refund_skips_all_of_it_now_and_later(
    world: World,
) -> None:
    order = refused_refund(world)

    assert skip(world, FIRST_AGREEMENT, SKIPPED_AT) == (
        FIRST_AGREEMENT,
        REFUND_PAYMENT,
    )

    late = REFUNDED + timedelta(hours=24)
    order.agreements.append(agreement(901, "REFUND", REFUNDED, CASH, refund=9))
    order.read(late)
    world.run(late + MINUTE)

    statuses = world.statuses()
    assert [
        statuses[key] for key in (FIRST_AGREEMENT, REFUND_PAYMENT, SECOND_AGREEMENT)
    ] == [EventStatus.SKIPPED] * 3
    assert (
        "skipped",
        {"event": SECOND_AGREEMENT, "outcome": "the operator skipped its refund"},
    ) in [(e.action, e.detail) for e in order_record(world.store, ORDER_ID)]
    assert credit_notes(world) == []
    assert refund_payments(world) == []
    assert open_problems(world.store) == []


SECOND_PAYMENT = "gid://shopify/OrderTransaction/9#SUCCESS"


def credited_payment_skipped(world: World, sales: list[Node]) -> Refunds:
    """Refund 9 of `sales`, credited, paid back by payments 8 and 9, whose
    first payment ERPNext refuses and the operator skips before the second
    books."""
    order = Refunds(world)
    world.run()
    order.add_refund(
        9, REFUNDED, [sales], [refund_event(8), refund_event(9, amount="10.00")]
    )
    world.erpnext.refusals["Payment Entry"] = 1
    world.run(REFUNDED + MINUTE)
    statuses = world.statuses()
    assert statuses[FIRST_AGREEMENT] is EventStatus.APPLIED
    assert statuses[REFUND_PAYMENT] is EventStatus.FAILED
    assert statuses[SECOND_PAYMENT] is EventStatus.PENDING
    assert skip(world, REFUND_PAYMENT, SKIPPED_AT) == (REFUND_PAYMENT,)
    return order


def test_skipping_a_credited_refunds_payment_leaves_its_other_payments(
    world: World,
) -> None:
    credited_payment_skipped(world, [*ONE_UNIT, *SHIPPING_BACK])
    world.run(SKIPPED_AT + MINUTE)

    statuses = world.statuses()
    assert statuses[REFUND_PAYMENT] is EventStatus.SKIPPED
    assert statuses[SECOND_PAYMENT] is EventStatus.APPLIED
    (payment,) = refund_payments(world)
    assert payment["paid_amount"] == 10.0
    assert "manual" not in {e.action for e in order_record(world.store, ORDER_ID)}
    assert open_problems(world.store) == []


def test_a_late_agreement_of_a_credited_refund_lets_its_payments_book(
    world: World,
) -> None:
    lines, cash = pair([*ONE_UNIT, *SHIPPING_BACK], "28.00")
    order = credited_payment_skipped(world, lines)
    later = SKIPPED_AT + MINUTE
    order.agreements.append(agreement(901, "REFUND", REFUNDED, cash, refund=9))
    order.read(later)

    world.run(later + MINUTE)

    statuses = world.statuses()
    assert statuses[SECOND_PAYMENT] is EventStatus.APPLIED
    assert statuses[SECOND_AGREEMENT] is EventStatus.APPLIED
    (payment,) = refund_payments(world)
    assert payment["paid_amount"] == 10.0
    (credit_note,) = credit_notes(world)
    assert (
        "noted",
        {
            "event": SECOND_AGREEMENT,
            "outcome": f"counted in credit note {credit_note['name']}",
        },
    ) in [(e.action, e.detail) for e in order_record(world.store, ORDER_ID)]
    assert "manual" not in {e.action for e in order_record(world.store, ORDER_ID)}
    assert open_problems(world.store) == []


def test_a_new_payment_of_a_credited_refund_books_after_a_skip(
    world: World,
) -> None:
    order = credited_payment_skipped(world, [*ONE_UNIT, *SHIPPING_BACK])
    world.run(SKIPPED_AT + MINUTE)
    later = SKIPPED_AT + 2 * MINUTE
    payments = [refund_event(8), refund_event(9, amount="10.00")]
    extra = refund_event(22, later, "5.00")
    order.transactions.append(extra)
    order.refunds[-1] = refund(9, REFUNDED, [*payments, extra])
    order.read(later)

    world.run(later + MINUTE)

    statuses = world.statuses()
    assert statuses[EXTRA_PAYMENT] is EventStatus.APPLIED
    assert statuses[REFUND_PAYMENT] is EventStatus.SKIPPED
    assert [p["paid_amount"] for p in refund_payments(world)] == [10.0, 5.0]
    assert "manual" not in {e.action for e in order_record(world.store, ORDER_ID)}
    assert open_problems(world.store) == []


EXTRA_PAYMENT = "gid://shopify/OrderTransaction/22#SUCCESS"


def test_another_refund_after_a_skipped_credited_payment_is_manual(
    world: World,
) -> None:
    order = credited_payment_skipped(world, [*ONE_UNIT, *SHIPPING_BACK])
    later = SKIPPED_AT + MINUTE
    order.add_refund(10, later, [SHIPPING_BACK], [refund_event(21, later, "10.00")])

    world.run(later + MINUTE)

    statuses = world.statuses()
    assert statuses[NEXT_AGREEMENT] is EventStatus.MANUAL
    assert statuses[NEXT_PAYMENT] is EventStatus.MANUAL


def test_a_credited_refunds_new_payment_books_beside_a_manual_refund(
    world: World,
) -> None:
    order = credited_payment_skipped(world, [*ONE_UNIT, *SHIPPING_BACK])
    world.run(SKIPPED_AT + MINUTE)
    later = SKIPPED_AT + 2 * MINUTE
    payments = [refund_event(8), refund_event(9, amount="10.00")]
    extra = refund_event(22, later, "5.00")
    order.transactions.append(extra)
    order.refunds[-1] = refund(9, REFUNDED, [*payments, extra])
    order.add_refund(10, later, [SHIPPING_BACK], [refund_event(21, later, "10.00")])

    world.run(later + MINUTE)

    statuses = world.statuses()
    assert statuses[NEXT_AGREEMENT] is EventStatus.MANUAL
    assert statuses[NEXT_PAYMENT] is EventStatus.MANUAL
    assert statuses[EXTRA_PAYMENT] is EventStatus.APPLIED
    assert statuses[REFUND_PAYMENT] is EventStatus.SKIPPED
    (credit_note,) = credit_notes(world)
    _, payment = refund_payments(world)
    assert payment["paid_amount"] == 5.0
    references = payment["references"]
    assert isinstance(references, list)
    assert [r["reference_name"] for r in references] == [credit_note["name"]]


EDIT = "gid://shopify/OrderEditAgreement/500"
CANCELLATION = "gid://shopify/Order/1001#CANCELLED"


def test_an_edit_after_a_skipped_credited_payment_is_manual(world: World) -> None:
    order = credited_payment_skipped(world, [*ONE_UNIT, *SHIPPING_BACK])
    later = SKIPPED_AT + MINUTE
    order.agreements.append(agreement(500, "ORDER_EDIT", later, SHIPPING_SWAP))
    order.read(later)

    world.run(later + MINUTE)

    statuses = world.statuses()
    assert statuses[EDIT] is EventStatus.MANUAL
    assert statuses[SECOND_PAYMENT] is EventStatus.APPLIED
    assert open_problems(world.store) == []


def test_a_cancellation_after_a_skipped_credited_payment_is_manual(
    world: World,
) -> None:
    order = credited_payment_skipped(world, [*ONE_UNIT, *SHIPPING_BACK])
    later = SKIPPED_AT + MINUTE
    order.cancelled_at = later
    order.read(later)

    world.run(later + MINUTE)

    statuses = world.statuses()
    assert statuses[CANCELLATION] is EventStatus.MANUAL
    assert statuses[SECOND_PAYMENT] is EventStatus.APPLIED
    assert open_problems(world.store) == []


PLACEMENT = "gid://shopify/OrderAgreement/1001"
PLACEMENT_SKIPPED = "the order's placement was skipped"


def skipped_placement(world: World) -> Refunds:
    """Order 1001 whose placement ERPNext refuses, with refund 9 open
    behind it, then skipped."""
    world.erpnext.refusals["Sales Order"] = 100
    order = Refunds(world)
    world.run()
    order.add_refund(9, REFUNDED, [LINES], [refund_event(8)])
    world.run(REFUNDED + 2 * MINUTE)
    assert world.statuses()[PLACEMENT] is EventStatus.FAILED
    skip(world, PLACEMENT, SKIPPED_AT)
    assert set(world.statuses().values()) == {EventStatus.SKIPPED}
    return order


def outcomes(world: World) -> dict[object, object]:
    return {
        e.detail["event"]: e.detail.get("outcome")
        for e in order_record(world.store, ORDER_ID)
        if e.action == "skipped" and "outcome" in e.detail
    }


def test_a_later_event_of_a_refund_behind_a_skipped_placement_says_so(
    world: World,
) -> None:
    order = skipped_placement(world)
    later = SKIPPED_AT + MINUTE
    order.agreements.append(agreement(901, "REFUND", REFUNDED, CASH, refund=9))
    order.read(later)

    world.run(later + MINUTE)

    assert world.statuses()[SECOND_AGREEMENT] is EventStatus.SKIPPED
    assert outcomes(world)[SECOND_AGREEMENT] == PLACEMENT_SKIPPED


def test_a_refund_after_a_skipped_placement_is_skipped_not_manual(
    world: World,
) -> None:
    order = skipped_placement(world)
    later = SKIPPED_AT + MINUTE
    order.add_refund(10, later, [SHIPPING_BACK], [refund_event(21, later, "10.00")])

    world.run(later + MINUTE)

    statuses = world.statuses()
    assert statuses[NEXT_AGREEMENT] is EventStatus.SKIPPED
    assert statuses[NEXT_PAYMENT] is EventStatus.SKIPPED
    assert outcomes(world)[NEXT_AGREEMENT] == PLACEMENT_SKIPPED
    assert "manual" not in {e.action for e in order_record(world.store, ORDER_ID)}
    assert open_problems(world.store) == []


def test_a_refund_after_a_skipped_refund_is_manual(world: World) -> None:
    order = refused_refund(world)
    skip(world, FIRST_AGREEMENT, SKIPPED_AT)
    later = SKIPPED_AT + MINUTE
    order.add_refund(10, later, [SHIPPING_BACK], [refund_event(21, later, "10.00")])

    world.run(later + MINUTE)

    statuses = world.statuses()
    assert statuses[NEXT_AGREEMENT] is EventStatus.MANUAL
    assert statuses[NEXT_PAYMENT] is EventStatus.MANUAL
    assert credit_notes(world) == []
    assert open_problems(world.store) == []


def test_skipping_a_refund_leaves_the_refunds_held_behind_it_manual(
    world: World,
) -> None:
    refused_refund(world, another=True)
    assert world.statuses()[NEXT_AGREEMENT] is EventStatus.PENDING

    skip(world, FIRST_AGREEMENT, SKIPPED_AT)

    statuses = world.statuses()
    assert statuses[NEXT_AGREEMENT] is EventStatus.MANUAL
    assert statuses[NEXT_PAYMENT] is EventStatus.MANUAL
    entry = order_record(world.store, ORDER_ID)[-1]
    assert (entry.action, entry.operator) == ("manual", "bob")
    assert entry.detail["events"] == [NEXT_AGREEMENT, NEXT_PAYMENT]
    world.run(SKIPPED_AT + MINUTE)
    assert credit_notes(world) == []


def test_an_order_whose_refund_was_skipped_is_not_checked(world: World) -> None:
    refused_refund(world)
    skip(world, FIRST_AGREEMENT, SKIPPED_AT)
    invoice = the_invoice(world)
    world.erpnext.cancel("Sales Invoice", str(invoice["name"]))

    reconcile(world, SKIPPED_AT + HOUR)

    assert diverged(world) is None


# Comparing a refunded or edited order with Shopify


@pytest.fixture
def every_order_recent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reconcile_module, "RECENT_ORDERS", timedelta(days=3650))


@pytest.mark.usefixtures("every_order_recent")
@pytest.mark.parametrize(
    "fixture", list(REFUND_FIXTURES.values()), ids=lambda f: f.shape
)
def test_each_real_shape_reconciles_as_booked(
    tmp_path: Path, fixture: RefundFixture
) -> None:
    world = fixture_order_world(tmp_path / "connector.sqlite3", fixture)
    try:
        order_id = str(fixture.order["legacyResourceId"])
        world.run(FIXTURE_NOW)
        world.run(FIXTURE_NOW + MINUTE)

        reconcile(world, FIXTURE_NOW + HOUR)

        assert diverged(world, order_id) is None
        # The order was checked, unless an edit left it to the operator.
        invoice = str(the_invoice(world)["name"])
        world.erpnext.cancel("Sales Invoice", invoice)
        reconcile(world, FIXTURE_NOW + 2 * HOUR)
        expected = (
            None
            if fixture.shape in MANUAL_EDITS
            else {
                "Order": str(fixture.order["name"]),
                f"Sales Invoice {invoice}": "cancelled in ERPNext",
            }
        )
        assert diverged(world, order_id) == expected
    finally:
        world.store.close()


def test_cash_above_the_returned_lines_is_no_divergence(world: World) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8, amount="18.50")])
    world.run(REFUNDED + MINUTE)

    reconcile(world, RECONCILED)

    assert diverged(world) is None


def edited(world: World) -> None:
    """Order 1001, unpaid, with one unit of item 1 removed by an edit."""
    order = Refunds(world, paid=False)
    world.run()
    order.agreements.append(agreement(500, "ORDER_EDIT", REFUNDED, ONE_UNIT))
    order.refunds.append(refund(5, REFUNDED, []))
    order.read(REFUNDED)
    world.run(REFUNDED + MINUTE)
    assert len(credit_notes(world)) == 1


def test_an_edited_orders_sales_order_is_compared_by_its_quantities(
    world: World,
) -> None:
    edited(world)

    reconcile(world, RECONCILED)

    # The billed Sales Order keeps the removed unit and its total.
    assert diverged(world) is None

    (sales_order,) = world.erpnext.submitted("Sales Order")
    rows = sales_order["items"]
    assert isinstance(rows, list)
    rows[0]["qty"] = 2
    reconcile(world, RECONCILED + HOUR)

    assert diverged(world) == {
        "Order": "#1001",
        f"Sales Order {sales_order['name']} quantities": (
            f"Item {item(1)}: 3 on the Sales Order, 2 in Shopify and its credit notes"
        ),
    }


def test_invoices_that_differ_from_shopifys_sales_flag_the_order(
    world: World,
) -> None:
    edited(world)
    world.store.execute(
        "UPDATE order_events SET data = json_set(data,"
        " '$.sales[0].totalAmount.shopMoney.amount', '-19.00')"
        " WHERE source_id = 'gid://shopify/OrderEditAgreement/500'"
    )

    reconcile(world, RECONCILED)

    assert diverged(world) == {
        "Order": "#1001",
        "Invoices": (
            "ERPNext's invoices less credit notes total 28.00, Shopify's sales 27.00"
        ),
    }


def test_a_refund_payment_changed_by_hand_flags_the_order(world: World) -> None:
    refunded(world)
    (payment,) = refund_payments(world)
    payment["paid_amount"] = 17.0

    reconcile(world, RECONCILED)

    assert diverged(world) == {
        "Order": "#1001",
        "Payments": (
            "ERPNext's payments less refund payments total 29.00, Shopify's net"
            " payment 28.00"
        ),
    }


def test_an_order_with_an_event_still_to_book_is_not_compared(
    world: World,
) -> None:
    order = refunded(world)
    later = REFUNDED + 2 * MINUTE
    unknown = sale_event(20, later, "5.00")
    unknown["gateway"] = "unknown_gateway"
    order.transactions.append(unknown)
    order.read(later)
    world.run(later + MINUTE)
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) != []

    reconcile(world, RECONCILED)

    assert diverged(world) is None


def test_a_shopify_divergence_stays_open_while_an_event_waits(
    world: World,
) -> None:
    order = refunded(world)
    (payment,) = refund_payments(world)
    payment["paid_amount"] = 17.0
    reconcile(world, RECONCILED)
    found = diverged(world)
    assert found is not None
    world.store.execute("UPDATE problems SET email_pending = 0")
    later = RECONCILED + MINUTE
    order.add_refund(10, later, [ONE_UNIT], [refund_event(11, later, status="PENDING")])
    world.run(later + MINUTE)
    assert world.statuses()["gid://shopify/RefundAgreement/1000"] is (
        EventStatus.PENDING
    )

    reconcile(world, RECONCILED + HOUR)

    (problem,) = world.open_of(ProblemKind.ORDER_DIVERGED)
    assert dict(problem.details) == found
    assert not problem.email_pending


# Orders with units an edit added: an extra invoice and credit notes per invoice

CREDITED = EDITED + 3 * MINUTE


def added_and_paid(world: World) -> Refunds:
    """Order 1001 paid, then edit 500 adding a line of item 2, paid by a
    second SALE; all booked."""
    order = Refunds(world)
    world.run()
    order.line_items = [line_item(1, 2, 2), line_item(2, 1, 1)]
    add_edit(order, NEW_LINE, paid="26.52")
    world.run(EDITED + 2 * MINUTE)
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    return order


def test_an_order_with_an_added_line_as_booked_raises_nothing(world: World) -> None:
    order = added_and_paid(world)

    reconcile(world, RECONCILED)

    assert diverged(world) is None

    # Shopify now shows a second unit of the added line.
    order.line_items = [line_item(1, 2, 2), line_item(2, 2, 2)]
    order.read(RECONCILED + MINUTE)
    reconcile(world, RECONCILED + HOUR)

    (sales_order,) = world.erpnext.submitted("Sales Order")
    assert diverged(world) == {
        "Order": "#1001",
        f"Sales Order {sales_order['name']} quantities": (
            f"Item {item(2)}: 1 on the Sales Order, 2 in Shopify and its credit notes"
        ),
    }


def test_each_credit_note_of_a_refund_across_invoices_is_checked(
    world: World,
) -> None:
    order = added_and_paid(world)
    every = [*EVERYTHING, returned(taxed_sale(2, -1, "-26.52", "-5.39"))]
    order.line_items = [line_item(1, 0, 0), line_item(2, 0, 0)]
    order.add_refund(9, CREDITED, [every], [refund_event(8, CREDITED, "72.52")])
    world.run(CREDITED + MINUTE)
    assert len(credit_notes(world)) == 2

    reconcile(world, RECONCILED)

    assert diverged(world) is None

    newest, _ = credit_notes(world)
    world.erpnext.cancel("Sales Invoice", newest["name"])
    reconcile(world, RECONCILED + HOUR)

    assert diverged(world) == {
        "Order": "#1001",
        f"Sales Invoice {newest['name']}": "cancelled in ERPNext",
    }


def test_accepting_an_amended_extra_invoice_takes_the_payment_allocated_to_it(
    world: World,
) -> None:
    added_and_paid(world)
    _, extra = [
        i for i in world.erpnext.submitted("Sales Invoice") if not i.get("is_return")
    ]
    amendment = amend(world, "Sales Invoice", str(extra["name"]))
    _, second = [
        p
        for p in world.erpnext.submitted("Payment Entry")
        if p["payment_type"] == "Receive"
    ]
    reallocate(second, str(amendment["name"]))
    reconcile(world, RECONCILED)
    assert diverged(world) is not None

    accepted = accept(world, RECONCILED + MINUTE)

    invoice = next(d for d in accepted if d.booked == extra["name"])
    assert invoice.name == amendment["name"]
    reconcile(world, RECONCILED + HOUR)
    assert diverged(world) is None
