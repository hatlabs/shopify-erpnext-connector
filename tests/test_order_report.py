import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest
from order_ledger import NOW, add_event, add_order

from shopify_erpnext_connector.intake import EventStatus, append_record
from shopify_erpnext_connector.order_report import (
    Difference,
    OrderReport,
    order_report,
)
from shopify_erpnext_connector.store import open_store


@pytest.fixture
def store(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_store(tmp_path / "connector.sqlite3")
    yield connection
    connection.close()


def placement(n: int) -> str:
    return f"gid://shopify/OrderAgreement/{n}"


def placed(
    store: sqlite3.Connection,
    n: int,
    action: str = "would book",
    *,
    status: EventStatus = EventStatus.APPLIED,
    dry_run: bool = True,
    total: str = "46.00",
    tax: str = "9.34",
    shopify: dict[str, str] | None = None,
) -> None:
    """Order #n with its placement recorded as `action`."""
    order_id = str(n)
    add_order(store, order_id, f"#{n}", dry_run=dry_run)
    add_event(
        store,
        placement(n),
        order_id=order_id,
        source="agreement",
        kind="ORDER",
        status=status,
    )
    detail: dict[str, object] = {"event": placement(n)}
    if action == "would block":
        detail["reasons"] = ["SKU TEST-ITEM-001 is not bound to an ERPNext Item"]
    else:
        detail |= {
            "totals": {
                "net_total": "28.69",
                "total_taxes_and_charges": "17.31",
                "grand_total": total,
            },
            "tax": tax,
        }
        if shopify is not None:
            detail["shopify totals"] = shopify
    append_record(store, order_id, NOW, action, detail)


MATCHING = {"grand_total": "46.0", "tax": "9.34"}


def test_an_empty_store_reports_nothing(store: sqlite3.Connection) -> None:
    assert order_report(store) == OrderReport(0, 0, (), 0, 0)


def test_the_report_counts_each_kind_of_dry_run_placement(
    store: sqlite3.Connection,
) -> None:
    placed(store, 1001, shopify=MATCHING)
    placed(store, 1002, total="46.01", shopify=MATCHING)
    placed(store, 1003)
    placed(store, 1004, "would block", status=EventStatus.FAILED)

    report = order_report(store)

    assert report == OrderReport(
        compared=2,
        matching=1,
        differing=(Difference("#1002", "46.01", "46.0", "9.34", "9.34"),),
        not_comparable=1,
        blocked=1,
    )


def test_a_tax_difference_alone_makes_the_order_differ(
    store: sqlite3.Connection,
) -> None:
    placed(store, 1001, tax="9.33", shopify=MATCHING)

    assert order_report(store).differing == (
        Difference("#1001", "46.00", "46.0", "9.33", "9.34"),
    )


def test_without_shopifys_tax_only_the_grand_total_is_compared(
    store: sqlite3.Connection,
) -> None:
    placed(store, 1001, tax="9.33", shopify={"grand_total": "46.00"})

    report = order_report(store)

    assert (report.compared, report.matching, report.differing) == (1, 1, ())


def test_a_block_cleared_by_a_later_placement_is_not_blocked(
    store: sqlite3.Connection,
) -> None:
    placed(store, 1001, "would block", status=EventStatus.APPLIED)
    append_record(
        store,
        "1001",
        NOW,
        "would book",
        {
            "event": placement(1001),
            "totals": {"grand_total": "46.00"},
            "tax": "9.34",
            "shopify totals": MATCHING,
        },
    )

    report = order_report(store)

    assert (report.compared, report.matching, report.blocked) == (1, 1, 0)


def test_orders_booked_outside_dry_run_and_waiting_ones_are_left_out(
    store: sqlite3.Connection,
) -> None:
    placed(store, 1001, "booked", dry_run=False, total="1.00", shopify=MATCHING)
    add_order(store, "1002", "#1002", dry_run=True)
    add_event(store, placement(1002), order_id="1002", source="agreement", kind="ORDER")

    assert order_report(store) == OrderReport(0, 0, (), 0, 0)


def test_an_unreadable_amount_makes_the_order_differ(
    store: sqlite3.Connection,
) -> None:
    placed(store, 1001, total="46,00", shopify=MATCHING)

    report = order_report(store)

    assert (report.compared, report.matching) == (1, 0)
    assert report.differing == (Difference("#1001", "46,00", "46.0", "9.34", "9.34"),)


def test_an_applied_placement_without_a_would_book_entry_is_counted_nowhere(
    store: sqlite3.Connection,
) -> None:
    """Only a "would book" entry holds totals to compare, and the placement
    is no longer blocked."""
    placed(store, 1001, "would block", status=EventStatus.APPLIED)

    assert order_report(store) == OrderReport(0, 0, (), 0, 0)
