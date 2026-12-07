from datetime import UTC, datetime
from decimal import Decimal

import pytest
from helpers import make_orders_config
from order_fixtures import (
    CUSTOMER_FIRST_NAME,
    CUSTOMER_LAST_NAME,
    Node,
    order_node,
    other_sale,
    product_sale,
    shipping_sale,
    taxed_sale,
)

from shopify_erpnext_connector.booking import (
    FRAPPE_DATA_LENGTH,
    BookingBlocked,
    Parties,
    Placement,
    TaxRow,
    Totals,
    plan_placement,
    read_buyer,
    sales_invoice_body,
    sales_order_body,
    split_rate,
    totals_match,
)

CREATED = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
ORDERS = make_orders_config()
WAREHOUSE = "Stores - TEST"
POSTING_DATE = "2026-12-01"


def item(n: int) -> str:
    return f"TEST-ITEM-{n:03}"


def variant(n: int) -> str:
    return f"gid://shopify/ProductVariant/{n}"


BOUND = {variant(n): item(n) for n in range(1, 10)}
SALES_ITEMS = frozenset(BOUND.values())


def plan(
    sales: list[Node],
    *,
    country: str = "FI",
    tax_id: str | None = None,
    guest: bool = False,
    bound: dict[str, str] = BOUND,
    sales_items: frozenset[str] = SALES_ITEMS,
) -> Placement:
    payload = order_node(
        1001, created_at=CREATED, country=country, tax_id=tax_id, guest=guest
    )
    return plan_placement(
        "1001",
        "#1001",
        sales,
        read_buyer(payload),
        bound,
        sales_items,
        ORDERS,
    )


def blocked(
    sales: list[Node],
    *,
    country: str = "FI",
    bound: dict[str, str] = BOUND,
    sales_items: frozenset[str] = SALES_ITEMS,
) -> list[str]:
    with pytest.raises(BookingBlocked) as caught:
        plan(sales, country=country, bound=bound, sales_items=sales_items)
    return list(caught.value.reasons)


# A domestic order: two units at 20.00 with 10 % off, and 10.00 shipping,
# 25.5 % VAT included, as Shopify allocates it.
DOMESTIC = [taxed_sale(1, 2, "36.00", "7.31"), shipping_sale(1, "10.00", "2.03")]


def test_a_domestic_order_with_discount_and_shipping_matches_shopify() -> None:
    placement = plan(DOMESTIC)

    # 28.69 net over two units does not divide into cents: two rows.
    assert [(line.item_code, line.qty, line.rate) for line in placement.lines] == [
        (item(1), 1, Decimal("14.34")),
        (item(1), 1, Decimal("14.35")),
    ]
    assert placement.taxes == (
        TaxRow("VAT FI - EX", f"VAT 25.5%: {item(1)}", Decimal("7.31"), vat=True),
        TaxRow("Shipping Income - EX", "Shipping: Standard", Decimal("7.97")),
        TaxRow("VAT FI - EX", "VAT 25.5%: shipping", Decimal("2.03"), vat=True),
    )
    assert placement.totals == Totals(
        net_total=Decimal("28.69"),
        taxes=Decimal("17.31"),
        grand_total=Decimal("46.00"),
    )
    assert placement.vat_notice is None


def test_another_eu_country_takes_its_own_vat_account() -> None:
    placement = plan([taxed_sale(1, 1, "12.50", "2.50", rate="0.25")], country="SE")

    assert [row.account for row in placement.taxes] == ["VAT SE - EX"]


def test_a_non_eu_order_without_tax_has_no_vat_row() -> None:
    placement = plan([product_sale(1, 1, "10.00")], country="US")

    assert placement.taxes == ()
    assert placement.totals.grand_total == Decimal("10.00")
    assert placement.vat_notice is None


def test_a_non_eu_order_with_tax_is_blocked() -> None:
    reasons = blocked([taxed_sale(1, 1, "12.00", "2.00")], country="US")

    assert reasons == ["The order goes to US, outside the EU, but carries tax"]


def test_an_eu_b2b_order_with_a_vat_id_and_no_tax_carries_the_id() -> None:
    placement = plan([product_sale(1, 1, "10.00")], country="DE", tax_id="de 123456789")
    parties = Parties("Example GmbH", None, None, placement.buyer.vat_id)

    assert placement.buyer.vat_id == "DE123456789"
    assert placement.vat_notice is None
    order = sales_order_body(placement, parties, POSTING_DATE, ORDERS, WAREHOUSE)
    invoice = sales_invoice_body(
        placement, parties, POSTING_DATE, ORDERS, "SO-0001", ["SOI-1"]
    )
    assert order["tax_id"] == invoice["tax_id"] == "DE123456789"


def test_a_zero_vat_eu_order_without_a_vat_id_is_flagged() -> None:
    placement = plan([product_sale(1, 1, "10.00")], country="DE")

    assert placement.vat_notice == "The order has no VAT ID"


def test_a_zero_vat_eu_order_with_an_invalid_vat_id_is_flagged_without_it() -> None:
    placement = plan([product_sale(1, 1, "10.00")], country="DE", tax_id="not an id")

    assert placement.buyer.vat_id is None
    assert placement.vat_notice == "The order's VAT ID fails validation"


def test_a_zero_total_order_raises_no_vat_flag() -> None:
    placement = plan([product_sale(1, 1, "0.00")], country="DE")

    assert placement.totals.grand_total == 0
    assert placement.vat_notice is None


def test_an_unbound_sku_blocks_the_order() -> None:
    reasons = blocked([product_sale(1, 1, "10.00")], bound={})

    assert reasons == ["SKU TEST-ITEM-001 is not bound to an ERPNext Item"]


def test_a_bound_item_that_is_no_sales_item_blocks_the_order() -> None:
    reasons = blocked([product_sale(1, 1, "10.00")], sales_items=frozenset())

    assert reasons == ["Item TEST-ITEM-001 is not an enabled sales item"]


def test_a_line_without_a_variant_blocks_the_order() -> None:
    sale = product_sale(1, 1, "10.00")
    sale["lineItem"] = {"id": "gid://shopify/LineItem/1", "sku": None, "variant": None}

    assert blocked([sale]) == ["A line has no Shopify variant (a custom item)"]


@pytest.mark.parametrize(
    ("line_type", "reason"),
    [
        ("GIFT_CARD", "The order sells a gift card"),
        ("TIP", "The order carries a tip"),
        ("DUTY", "The order carries a duty"),
        ("ADDITIONAL_FEE", "The order has a line of type ADDITIONAL_FEE"),
    ],
)
def test_unsupported_lines_block_the_order(line_type: str, reason: str) -> None:
    sales = [product_sale(1, 1, "10.00"), other_sale(2, line_type, "5.00")]

    assert blocked(sales) == [reason]


def test_every_reason_is_listed() -> None:
    sales = [product_sale(1, 1, "10.00"), other_sale(2, "TIP", "1.00")]

    assert blocked(sales, bound={}) == [
        "SKU TEST-ITEM-001 is not bound to an ERPNext Item",
        "The order carries a tip",
    ]


def test_a_long_name_and_address_are_truncated_and_recorded() -> None:
    payload = order_node(1001, created_at=CREATED)
    long_street = "Long Street " * 20
    for key in ("billingAddress", "shippingAddress"):
        address = payload[key]
        assert isinstance(address, dict)
        address["address1"] = long_street
    customer = payload["customer"]
    assert isinstance(customer, dict)
    customer["lastName"] = "Example" * 30

    buyer = read_buyer(payload)

    assert len(buyer.name) == FRAPPE_DATA_LENGTH
    assert buyer.billing is not None
    assert len(buyer.billing.line1) == FRAPPE_DATA_LENGTH
    assert buyer.billing.line1 == long_street.strip()[:FRAPPE_DATA_LENGTH]
    assert buyer.truncated == (
        "customer name",
        "billing address line 1",
        "shipping address line 1",
    )


def test_control_characters_and_runs_of_spaces_are_cleaned() -> None:
    payload = order_node(1001, created_at=CREATED)
    customer = payload["customer"]
    assert isinstance(customer, dict)
    customer["firstName"] = f" {CUSTOMER_FIRST_NAME}\x00\t \n"

    buyer = read_buyer(payload)

    assert buyer.name == f"{CUSTOMER_FIRST_NAME} {CUSTOMER_LAST_NAME}"
    assert buyer.truncated == ()


def test_a_guest_order_has_no_customer_id() -> None:
    placement = plan([product_sale(1, 1, "10.00")], guest=True)

    assert placement.buyer.customer_id is None


@pytest.mark.parametrize(
    ("net", "qty", "rows"),
    [
        ("10.00", 1, [(1, "10.00")]),
        ("10.00", 2, [(2, "5.00")]),
        ("10.00", 3, [(2, "3.33"), (1, "3.34")]),
        ("0.00", 2, [(2, "0.00")]),
    ],
)
def test_split_rate_keeps_the_line_amount_to_the_cent(
    net: str, qty: int, rows: list[tuple[int, str]]
) -> None:
    assert split_rate(Decimal(net), qty) == [(q, Decimal(r)) for q, r in rows]


def test_sales_order_carries_the_shopify_order_and_ordered_lines() -> None:
    placement = plan(DOMESTIC)
    parties = Parties("Testi Asiakas", "ADDR-B", "ADDR-S", None)

    body = sales_order_body(placement, parties, POSTING_DATE, ORDERS, WAREHOUSE)

    assert body["shopify_order_id"] == "1001"
    assert body["shopify_order_number"] == "#1001"
    assert body["customer"] == "Testi Asiakas"
    assert body["customer_address"] == "ADDR-B"
    assert body["shipping_address_name"] == "ADDR-S"
    assert body["transaction_date"] == body["delivery_date"] == POSTING_DATE
    assert body["set_warehouse"] == WAREHOUSE
    assert body["currency"] == "EUR"
    assert "tax_id" not in body
    assert body["items"] == [
        {
            "item_code": item(1),
            "qty": 1,
            "rate": 14.34,
            "warehouse": WAREHOUSE,
            "delivery_date": POSTING_DATE,
        },
        {
            "item_code": item(1),
            "qty": 1,
            "rate": 14.35,
            "warehouse": WAREHOUSE,
            "delivery_date": POSTING_DATE,
        },
    ]
    taxes = body["taxes"]
    assert isinstance(taxes, list)
    assert [(t["account_head"], t["tax_amount"]) for t in taxes] == [
        ("VAT FI - EX", 7.31),
        ("Shipping Income - EX", 7.97),
        ("VAT FI - EX", 2.03),
    ]
    assert all(t["charge_type"] == "Actual" for t in taxes)


def test_sales_invoice_links_each_line_to_its_sales_order_line() -> None:
    placement = plan(DOMESTIC)
    parties = Parties("Testi Asiakas", None, None, None)

    body = sales_invoice_body(
        placement, parties, POSTING_DATE, ORDERS, "SO-0001", ["SOI-1", "SOI-2"]
    )

    items = body["items"]
    assert isinstance(items, list)
    assert [(i["sales_order"], i["so_detail"]) for i in items] == [
        ("SO-0001", "SOI-1"),
        ("SO-0001", "SOI-2"),
    ]
    assert all(i["income_account"] == "Sales - EX" for i in items)
    assert body["debit_to"] == "Debtors - EX"
    assert body["posting_date"] == POSTING_DATE
    assert body["update_stock"] == 0


@pytest.mark.parametrize(
    ("field", "value", "matches"),
    [
        ("grand_total", 46.0, True),
        ("grand_total", 46.01, False),
        ("net_total", 28.68, False),
        ("total_taxes_and_charges", 17.3, False),
    ],
)
def test_totals_must_equal_shopifys_to_the_cent(
    field: str, value: float, matches: bool
) -> None:
    computed: dict[str, object] = {
        "net_total": 28.69,
        "total_taxes_and_charges": 17.31,
        "grand_total": 46.0,
    }
    computed[field] = value

    assert totals_match(plan(DOMESTIC).totals)(computed) is matches
