import sqlite3
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from helpers import SHOP_DOMAIN, make_config, make_orders_config
from order_fixtures import FakeOrderShop
from refund_fixtures import REFUND_FIXTURES, RefundFixture

from shopify_erpnext_connector.intake import (
    EventStatus,
    Reread,
    is_order_change,
    order_events,
    order_refunds,
    reread_order,
    stored_order,
)
from shopify_erpnext_connector.shopify import ShopifyClient
from shopify_erpnext_connector.store import (
    OrderMode,
    open_store,
    order_settings,
    set_order_mode,
    set_refund_booking,
    transaction,
)

# Before every exported order, so each reads as connector-owned.
CUTOVER = datetime(2026, 9, 1, tzinfo=UTC)
NOW = datetime(2026, 12, 18, tzinfo=UTC)

FIXTURES = list(REFUND_FIXTURES.values())

# How intake records each shape's edits, refunds and cancellations once
# refund booking is on: pending for what booking follows (refund pairs,
# cancellations and net-zero shipping swaps), manual otherwise.
EDIT_MANUAL = {
    "edit_adds_line_paid_by_second_sale",
    "edit_adds_line_after_failed_sales",
    "edit_adds_free_line",
    "edit_swaps_line_manual",
}
_PAID = {"SALE", "CAPTURE"}


def _amount(money: object) -> Decimal:
    assert isinstance(money, dict)
    shop_money = money["shopMoney"]
    assert isinstance(shop_money, dict)
    return Decimal(str(shop_money["amount"]))


def _list(value: object) -> list[object]:
    assert isinstance(value, list)
    return value


def _dict(value: object) -> dict[str, object]:
    assert isinstance(value, dict)
    return value


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f.shape)
def test_a_fixture_carries_its_own_totals(fixture: RefundFixture) -> None:
    order = fixture.node()
    sales = sum(
        (
            _amount(_dict(sale)["totalAmount"])
            for agreement in _list(order["agreements"])
            for sale in _list(_dict(agreement)["sales"])
        ),
        Decimal(0),
    )
    assert sales == fixture.agreement_sales
    assert _amount(order["netPaymentSet"]) == fixture.net_payment
    paid = Decimal(0)
    for node in _list(order["transactions"]):
        transaction_node = _dict(node)
        if transaction_node["status"] != "SUCCESS":
            continue
        amount = _amount(transaction_node["amountSet"])
        if transaction_node["kind"] in _PAID:
            paid += amount
        elif transaction_node["kind"] == "REFUND":
            paid -= amount
    assert paid == fixture.net_payment


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f.shape)
def test_intake_reads_a_fixture_whole(fixture: RefundFixture, tmp_path: Path) -> None:
    store = _read(fixture, tmp_path, refund_booking=False)
    try:
        order = fixture.node()
        order_id = str(order["legacyResourceId"])
        stored = stored_order(store, order_id)
        assert stored is not None
        assert stored.net_payment == fixture.net_payment
        assert len(order_refunds(store, order_id)) == len(_list(order["refunds"]))
    finally:
        store.close()


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f.shape)
def test_refund_booking_holds_the_shapes_it_books(
    fixture: RefundFixture, tmp_path: Path
) -> None:
    store = _read(fixture, tmp_path, refund_booking=True)
    try:
        order_id = str(fixture.node()["legacyResourceId"])
        statuses = {
            event.status
            for event in order_events(store, order_id)
            if is_order_change(event)
        }
        expected = (
            EventStatus.MANUAL if fixture.shape in EDIT_MANUAL else EventStatus.PENDING
        )
        assert statuses == {expected}
    finally:
        store.close()


def _read(
    fixture: RefundFixture, tmp_path: Path, *, refund_booking: bool
) -> sqlite3.Connection:
    fake = FakeOrderShop()
    config = replace(make_config(), orders=make_orders_config())
    client = ShopifyClient(
        config,
        httpx.Client(
            base_url=f"https://{SHOP_DOMAIN}", transport=httpx.MockTransport(fake)
        ),
        sleep=lambda _: None,
    )
    store = open_store(tmp_path / "connector.sqlite3")
    try:
        with transaction(store):
            set_order_mode(store, OrderMode.ON, CUTOVER)
            if refund_booking:
                set_refund_booking(store, CUTOVER)
        order = fixture.node()
        fake.add(order)
        outcome = reread_order(
            store,
            client,
            config,
            order_settings(store),
            str(order["legacyResourceId"]),
            NOW,
        )
        assert outcome is Reread.RECORDED
    except BaseException:
        store.close()
        raise
    return store
