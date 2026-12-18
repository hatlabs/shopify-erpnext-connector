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
    Reread,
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
    transaction,
)

# Before every exported order, so each reads as connector-owned.
CUTOVER = datetime(2026, 9, 1, tzinfo=UTC)
NOW = datetime(2026, 12, 18, tzinfo=UTC)

FIXTURES = list(REFUND_FIXTURES.values())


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


@pytest.mark.parametrize("fixture", FIXTURES, ids=lambda f: f.shape)
def test_intake_reads_a_fixture_whole(fixture: RefundFixture, tmp_path: Path) -> None:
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
        order = fixture.node()
        fake.add(order)
        order_id = str(order["legacyResourceId"])

        outcome = reread_order(
            store, client, config, order_settings(store), order_id, NOW
        )

        assert outcome is Reread.RECORDED
        stored = stored_order(store, order_id)
        assert stored is not None
        assert stored.net_payment == fixture.net_payment
        assert len(order_refunds(store, order_id)) == len(_list(order["refunds"]))
    finally:
        store.close()
