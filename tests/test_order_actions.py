import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from order_ledger import (
    FULFILLMENT,
    LATER_PAYMENT,
    NOW,
    ORDER_ID,
    ORDER_NAME,
    OTHER_ORDER_ID,
    PAYMENT,
    PLACEMENT,
    SECOND,
    add_event,
    add_order,
    add_placement,
    open_problem,
)

from shopify_erpnext_connector.intake import (
    ORDER_GID_PREFIX,
    EventStatus,
    append_record,
    order_events,
    order_record,
)
from shopify_erpnext_connector.order_actions import (
    OrderDocument,
    find_order,
    ledger,
    order_documents,
    order_problems,
    rerun_order,
    skip_event,
    switch_refund_booking_off,
)
from shopify_erpnext_connector.problems import ProblemKind, get_problem
from shopify_erpnext_connector.store import (
    open_store,
    order_settings,
    set_refund_booking,
    transaction,
    utc_timestamp,
)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_store(tmp_path / "connector.sqlite3")
    yield connection
    connection.close()


def is_open(store: sqlite3.Connection, kind: ProblemKind) -> bool:
    problem = get_problem(store, kind, ORDER_ID)
    return problem is not None and problem.resolved_at is None


def statuses(store: sqlite3.Connection) -> dict[str, EventStatus]:
    return {e.key: e.status for e in order_events(store, ORDER_ID)}


def halted_keys(store: sqlite3.Connection) -> list[str]:
    return [e.event.key for e in ledger(store, ORDER_ID) if e.halted]


# Finding and showing an order


def test_an_order_is_found_by_its_id_or_its_name(store: sqlite3.Connection) -> None:
    add_order(store)
    add_order(store, OTHER_ORDER_ID, "#1002")

    by_id = find_order(store, ORDER_ID)
    by_name = find_order(store, ORDER_NAME)

    assert by_id is not None and by_id.order_id == ORDER_ID
    assert by_name is not None and by_name.order_id == ORDER_ID


def test_an_unknown_order_is_not_found(store: sqlite3.Connection) -> None:
    add_order(store)

    assert find_order(store, "#9999") is None
    assert find_order(store, "9999") is None


def test_the_ledger_marks_halted_events(store: sqlite3.Connection) -> None:
    add_order(store)
    add_placement(store)
    add_event(store, PAYMENT, status=EventStatus.FAILED, halted=True, at=1)

    entries = ledger(store, ORDER_ID)

    assert [(e.event.key, e.halted) for e in entries] == [
        (PLACEMENT, False),
        (PAYMENT, True),
    ]


def test_documents_come_from_the_order_and_its_booking_record(
    store: sqlite3.Connection,
) -> None:
    add_order(store, sales_order="SO-0001", sales_invoice="SI-0001")
    append_record(
        store,
        ORDER_ID,
        NOW,
        "booked",
        {"event": PLACEMENT, "sales order": "SO-0001", "sales invoice": "SI-0001"},
    )
    append_record(
        store, ORDER_ID, NOW, "paid", {"event": PAYMENT, "payment entry": "PE-1"}
    )
    append_record(
        store,
        ORDER_ID,
        NOW,
        "delivered",
        {"event": FULFILLMENT, "delivery note": "DN-1"},
    )

    append_record(
        store,
        ORDER_ID,
        NOW,
        "credited",
        {"event": REFUND_AGREEMENT, "credit note": "SI-0002"},
    )
    append_record(
        store,
        ORDER_ID,
        NOW,
        "refunded",
        {"event": REFUND_PAYMENT, "payment entry": "PE-2"},
    )

    assert order_documents(store, ORDER_ID) == [
        OrderDocument("Sales Order", "SO-0001", PLACEMENT, "Sales Order"),
        OrderDocument("Sales Invoice", "SI-0001", PLACEMENT, "Sales Invoice"),
        OrderDocument("Payment Entry", "PE-1", PAYMENT, "Payment Entry"),
        OrderDocument("Delivery Note", "DN-1", FULFILLMENT, "Delivery Note"),
        OrderDocument("Sales Invoice", "SI-0002", REFUND_AGREEMENT, "Credit Note"),
        OrderDocument("Payment Entry", "PE-2", REFUND_PAYMENT, "Payment Entry"),
    ]


def test_a_delivery_note_made_by_hand_is_not_the_connectors(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    append_record(
        store,
        ORDER_ID,
        NOW,
        "delivered",
        {"event": FULFILLMENT, "delivery note": "DN-9", "made by hand": True},
    )

    assert order_documents(store, ORDER_ID) == []


def test_an_order_without_a_booking_has_no_documents(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    append_record(store, ORDER_ID, NOW, "would book", {"event": PLACEMENT})

    assert order_documents(store, ORDER_ID) == []


def test_order_problems_are_those_of_the_order_open_or_resolved(
    store: sqlite3.Connection,
) -> None:
    open_problem(store, ProblemKind.ORDER_EVENT_FAILED)
    open_problem(store, ProblemKind.ORDER_EVENT_HALTED)
    open_problem(store, ProblemKind.ORDER_EVENT_FAILED, OTHER_ORDER_ID)
    with transaction(store):
        store.execute(
            "UPDATE problems SET resolved_at = ? WHERE kind = ?",
            (utc_timestamp(NOW), ProblemKind.ORDER_EVENT_FAILED.value),
        )

    found = order_problems(store, ORDER_ID)

    assert [(p.kind, p.resolved_at is None) for p in found] == [
        (ProblemKind.ORDER_EVENT_FAILED, False),
        (ProblemKind.ORDER_EVENT_HALTED, True),
    ]


def test_order_problems_include_those_under_its_gid(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    open_problem(store, ProblemKind.ORDER_UNREADABLE, f"{ORDER_GID_PREFIX}{ORDER_ID}")
    open_problem(store, ProblemKind.ORDER_VAT_ID, ORDER_ID, NOW + SECOND)
    open_problem(
        store, ProblemKind.ORDER_UNREADABLE, f"{ORDER_GID_PREFIX}{OTHER_ORDER_ID}"
    )

    found = order_problems(store, ORDER_ID)

    assert [(p.kind, p.subject) for p in found] == [
        (ProblemKind.ORDER_UNREADABLE, f"{ORDER_GID_PREFIX}{ORDER_ID}"),
        (ProblemKind.ORDER_VAT_ID, ORDER_ID),
    ]


# Re-running an order


def test_a_rerun_clears_the_halt_and_its_problem(store: sqlite3.Connection) -> None:
    add_order(store)
    add_placement(store)
    add_event(store, PAYMENT, status=EventStatus.FAILED, halted=True, at=1)
    open_problem(store, ProblemKind.ORDER_EVENT_HALTED)

    with transaction(store):
        rerun = rerun_order(store, ORDER_ID, NOW, "alice", dry=False)

    assert rerun.unhalted == (PAYMENT,)
    assert rerun.reset == ()
    assert halted_keys(store) == []
    # Booking retries a failed event.
    assert statuses(store)[PAYMENT] is EventStatus.FAILED
    assert not is_open(store, ProblemKind.ORDER_EVENT_HALTED)


def test_a_rerun_in_dry_run_sets_failed_events_pending(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store, EventStatus.FAILED)
    add_event(store, PAYMENT, at=1)
    add_event(
        store,
        FULFILLMENT,
        source="fulfillment",
        kind="FULFILLMENT",
        stream="fulfillment",
        state="SUCCESS",
        status=EventStatus.FAILED,
    )

    with transaction(store):
        rerun = rerun_order(store, ORDER_ID, NOW, "alice", dry=True)

    assert rerun.reset == (PLACEMENT, f"{FULFILLMENT}#SUCCESS")
    assert set(statuses(store).values()) == {EventStatus.PENDING}


def test_a_rerun_is_written_to_the_record_with_its_operator(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store, EventStatus.FAILED)
    add_event(store, PAYMENT, status=EventStatus.FAILED, halted=True, at=1)

    with transaction(store):
        rerun_order(store, ORDER_ID, NOW, "alice", dry=True)

    entry = order_record(store, ORDER_ID)[-1]
    assert (entry.operator, entry.action) == ("alice", "rerun")
    assert entry.detail == {"unhalted": [PAYMENT], "reset": [PLACEMENT, PAYMENT]}


def test_a_rerun_leaves_other_orders_alone(store: sqlite3.Connection) -> None:
    add_order(store)
    add_order(store, OTHER_ORDER_ID, "#1002")
    add_event(
        store, PAYMENT, order_id=OTHER_ORDER_ID, status=EventStatus.FAILED, halted=True
    )
    open_problem(store, ProblemKind.ORDER_EVENT_HALTED, OTHER_ORDER_ID)

    with transaction(store):
        rerun_order(store, ORDER_ID, NOW, "alice", dry=True)

    assert [e.halted for e in ledger(store, OTHER_ORDER_ID)] == [True]
    other = get_problem(store, ProblemKind.ORDER_EVENT_HALTED, OTHER_ORDER_ID)
    assert other is not None and other.resolved_at is None


# Skipping an event


def skip(
    store: sqlite3.Connection, key: str, reason: str = "Refunded by hand"
) -> tuple[str, ...]:
    (event,) = [e for e in order_events(store, ORDER_ID) if e.key == key]
    with transaction(store):
        return skip_event(store, ORDER_ID, event, reason, NOW, "alice")


def test_a_skipped_payment_resolves_its_streams_failure(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store)
    add_event(store, PAYMENT, status=EventStatus.FAILED, at=1)
    add_event(store, LATER_PAYMENT, at=2)
    open_problem(store, ProblemKind.ORDER_EVENT_FAILED)

    skipped = skip(store, PAYMENT)

    assert skipped == (PAYMENT,)
    assert statuses(store) == {
        PLACEMENT: EventStatus.APPLIED,
        PAYMENT: EventStatus.SKIPPED,
        LATER_PAYMENT: EventStatus.PENDING,
    }
    assert not is_open(store, ProblemKind.ORDER_EVENT_FAILED)


def test_a_skip_is_written_to_the_record_with_its_operator_and_reason(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store)
    add_event(store, PAYMENT, status=EventStatus.FAILED, at=1)

    skip(store, PAYMENT, "Paid by bank transfer")

    entry = order_record(store, ORDER_ID)[-1]
    assert (entry.operator, entry.action) == ("alice", "skipped")
    assert entry.detail == {
        "event": PAYMENT,
        "reason": "Paid by bank transfer",
        "skipped": [PAYMENT],
    }


def test_a_skip_keeps_the_failure_of_a_stream_still_failing(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store)
    add_event(store, PAYMENT, status=EventStatus.FAILED, at=1)
    add_event(store, LATER_PAYMENT, status=EventStatus.FAILED, at=2)
    add_event(
        store,
        FULFILLMENT,
        source="fulfillment",
        kind="FULFILLMENT",
        stream="fulfillment",
        state="SUCCESS",
        status=EventStatus.FAILED,
    )
    open_problem(store, ProblemKind.ORDER_EVENT_FAILED)
    open_problem(store, ProblemKind.ORDER_DELIVERY_FAILED)

    skip(store, PAYMENT)

    assert is_open(store, ProblemKind.ORDER_EVENT_FAILED)
    assert is_open(store, ProblemKind.ORDER_DELIVERY_FAILED)


def test_skipping_a_fulfillment_resolves_its_shortfall(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store)
    add_event(
        store,
        FULFILLMENT,
        source="fulfillment",
        kind="FULFILLMENT",
        stream="fulfillment",
        state="SUCCESS",
        status=EventStatus.FAILED,
    )
    open_problem(store, ProblemKind.ORDER_STOCK_SHORTFALL)

    skip(store, f"{FULFILLMENT}#SUCCESS")

    assert not is_open(store, ProblemKind.ORDER_STOCK_SHORTFALL)


def test_skipping_the_halted_event_clears_the_halt_and_its_problem(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store)
    add_event(store, PAYMENT, status=EventStatus.FAILED, halted=True, at=1)
    open_problem(store, ProblemKind.ORDER_EVENT_HALTED)

    skip(store, PAYMENT)

    assert halted_keys(store) == []
    assert not is_open(store, ProblemKind.ORDER_EVENT_HALTED)


def test_skipping_another_event_keeps_the_halt(store: sqlite3.Connection) -> None:
    add_order(store)
    add_placement(store)
    add_event(store, PAYMENT, status=EventStatus.FAILED, at=1)
    add_event(
        store,
        FULFILLMENT,
        source="fulfillment",
        kind="FULFILLMENT",
        stream="fulfillment",
        state="SUCCESS",
        status=EventStatus.FAILED,
        halted=True,
    )
    open_problem(store, ProblemKind.ORDER_EVENT_HALTED)

    skip(store, PAYMENT)

    assert halted_keys(store) == [f"{FULFILLMENT}#SUCCESS"]
    assert is_open(store, ProblemKind.ORDER_EVENT_HALTED)


def test_skipping_the_placement_skips_every_open_event(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store, EventStatus.FAILED)
    add_event(store, PAYMENT, at=1)
    add_event(store, LATER_PAYMENT, status=EventStatus.APPLIED, at=2)
    add_event(
        store,
        FULFILLMENT,
        source="fulfillment",
        kind="FULFILLMENT",
        stream="fulfillment",
        state="SUCCESS",
        status=EventStatus.FAILED,
        halted=True,
    )
    open_problem(store, ProblemKind.ORDER_EVENT_FAILED)
    open_problem(store, ProblemKind.ORDER_EVENT_HALTED)

    skipped = skip(store, PLACEMENT)

    fulfillment_key = f"{FULFILLMENT}#SUCCESS"
    assert skipped == (PLACEMENT, PAYMENT, fulfillment_key)
    assert statuses(store) == {
        PLACEMENT: EventStatus.SKIPPED,
        PAYMENT: EventStatus.SKIPPED,
        LATER_PAYMENT: EventStatus.APPLIED,
        fulfillment_key: EventStatus.SKIPPED,
    }
    assert halted_keys(store) == []
    assert not is_open(store, ProblemKind.ORDER_EVENT_FAILED)
    assert not is_open(store, ProblemKind.ORDER_EVENT_HALTED)
    detail = order_record(store, ORDER_ID)[-1].detail
    assert detail["skipped"] == [PLACEMENT, PAYMENT, fulfillment_key]


def test_skipping_a_later_order_agreement_is_not_a_placement(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store)
    edit = "gid://shopify/OrderEditAgreement/5"
    add_event(
        store,
        edit,
        source="agreement",
        kind="ORDER_EDIT",
        status=EventStatus.FAILED,
        at=1,
    )
    add_event(store, PAYMENT, at=2)

    assert skip(store, edit) == (edit,)
    assert statuses(store)[PAYMENT] is EventStatus.PENDING


# Switching refund booking off

REFUND = "gid://shopify/Refund/9"
REFUND_AGREEMENT = "gid://shopify/RefundAgreement/5"
REFUND_PAYMENT = "gid://shopify/OrderTransaction/6"
BOOKED_AGREEMENT = "gid://shopify/RefundAgreement/7"
BOOKED_PAYMENT = "gid://shopify/OrderTransaction/8"
EDIT = "gid://shopify/OrderEditAgreement/9"


def switch_off(store: sqlite3.Connection) -> tuple[str, ...]:
    with transaction(store):
        return switch_refund_booking_off(store, NOW, "alice")


def test_switching_off_makes_a_waiting_refund_manual_and_nothing_else(
    store: sqlite3.Connection,
) -> None:
    with transaction(store):
        set_refund_booking(store, NOW - 10 * SECOND)
    add_order(store)
    add_placement(store)
    add_event(store, PAYMENT, at=1)
    add_event(
        store,
        BOOKED_AGREEMENT,
        source="agreement",
        kind="REFUND",
        status=EventStatus.APPLIED,
        refund="gid://shopify/Refund/3",
        at=2,
    )
    add_event(
        store,
        BOOKED_PAYMENT,
        state="SUCCESS",
        kind="REFUND",
        refund="gid://shopify/Refund/3",
        at=3,
    )
    add_event(store, EDIT, source="agreement", kind="ORDER_EDIT", at=4)
    add_event(
        store, REFUND_AGREEMENT, source="agreement", kind="REFUND", refund=REFUND, at=5
    )
    add_event(
        store, REFUND_PAYMENT, state="PENDING", kind="REFUND", refund=REFUND, at=6
    )

    manual = switch_off(store)

    assert manual == (REFUND_AGREEMENT, f"{REFUND_PAYMENT}#PENDING")
    assert statuses(store) == {
        PLACEMENT: EventStatus.APPLIED,
        PAYMENT: EventStatus.PENDING,
        BOOKED_AGREEMENT: EventStatus.APPLIED,
        f"{BOOKED_PAYMENT}#SUCCESS": EventStatus.PENDING,
        EDIT: EventStatus.PENDING,
        REFUND_AGREEMENT: EventStatus.MANUAL,
        f"{REFUND_PAYMENT}#PENDING": EventStatus.MANUAL,
    }
    entry = order_record(store, ORDER_ID)[-1]
    assert (entry.operator, entry.action) == ("alice", "manual")
    assert entry.detail == {"events": list(manual)}
    assert order_settings(store).refund_booking_since is None


def test_switching_off_resolves_the_failure_of_a_waiting_refund(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store)
    add_event(
        store,
        REFUND_AGREEMENT,
        source="agreement",
        kind="REFUND",
        status=EventStatus.FAILED,
        halted=True,
        refund=REFUND,
    )
    open_problem(store, ProblemKind.ORDER_EVENT_FAILED)
    open_problem(store, ProblemKind.ORDER_EVENT_HALTED)

    switch_off(store)

    assert statuses(store)[REFUND_AGREEMENT] is EventStatus.MANUAL
    assert halted_keys(store) == []
    assert not is_open(store, ProblemKind.ORDER_EVENT_FAILED)
    assert not is_open(store, ProblemKind.ORDER_EVENT_HALTED)


def test_switching_off_with_no_waiting_refund_records_nothing(
    store: sqlite3.Connection,
) -> None:
    add_order(store)
    add_placement(store)

    assert switch_off(store) == ()
    assert order_record(store, ORDER_ID) == []
