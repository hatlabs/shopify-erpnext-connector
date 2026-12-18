import html
from collections.abc import Collection, Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest
from erpnext_documents import TIME_ZONE, FakeDocuments
from helpers import ERPNEXT_URL, SHOP_DOMAIN, make_config, make_orders_config
from order_fixtures import (
    CUSTOMER_FIRST_NAME,
    CUSTOMER_LAST_NAME,
    FakeOrderShop,
    Node,
    agreement,
    fulfillment,
    order_gid,
    order_node,
    other_sale,
    product_sale,
    refund,
    shipping_sale,
    taxed_sale,
    transaction,
)

from shopify_erpnext_connector.booking import (
    ADDRESS_LINE_LENGTH,
    ADDRESS_TITLE_LENGTH,
    CUSTOMER_NAME_LENGTH,
    FRAPPE_DATA_LENGTH,
    HALTED_ON_CONTEXT,
    UNANSWERED_ALERT_AFTER,
    BookingBlocked,
    BookingPass,
    Parties,
    Placement,
    TaxRow,
    Totals,
    address_body,
    book_orders,
    document_key,
    plan_placement,
    read_buyer,
    sales_invoice_body,
    sales_order_body,
    split_rate,
    totals_match,
)
from shopify_erpnext_connector.config import Config, Environment
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
)
from shopify_erpnext_connector.intake import (
    EventStatus,
    order_events,
    order_record,
    poll_orders,
)
from shopify_erpnext_connector.notify import render_body
from shopify_erpnext_connector.order_actions import skip_event
from shopify_erpnext_connector.order_report import (
    Difference,
    OrderReport,
    order_report,
)
from shopify_erpnext_connector.problems import (
    Problem,
    ProblemKind,
    StoredProblem,
    count_unsent_emails,
    get_problem,
    open_problems,
)
from shopify_erpnext_connector.shopify import ShopifyClient
from shopify_erpnext_connector.store import (
    OrderMode,
    open_store,
    order_settings,
    set_order_mode,
    set_refund_booking,
)
from shopify_erpnext_connector.store import transaction as store_transaction

CREATED = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
ORDERS = make_orders_config()
WAREHOUSE = "Stores - TEST"
POSTING_DATE = "2026-12-01"
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)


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
        TaxRow("VAT FI - EX", f"VAT 25.5%: {item(1)}", Decimal("7.31")),
        TaxRow("Shipping Income - EX", "Shipping: Standard", Decimal("7.97")),
        TaxRow("VAT FI - EX", "VAT 25.5%: shipping", Decimal("2.03")),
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
    long_street = "Example Road " * 25
    for key in ("billingAddress", "shippingAddress"):
        address = payload[key]
        assert isinstance(address, dict)
        address["address1"] = long_street
        address["city"] = "Example City " * 15
    billing = payload["billingAddress"]
    assert isinstance(billing, dict)
    billing["company"] = "Example Company " * 10
    customer = payload["customer"]
    assert isinstance(customer, dict)
    customer["lastName"] = "Example" * 30

    buyer = read_buyer(payload)

    assert len(buyer.name) == CUSTOMER_NAME_LENGTH
    assert buyer.billing is not None
    assert len(buyer.billing.title) == ADDRESS_TITLE_LENGTH
    assert len(buyer.billing.line1) == ADDRESS_LINE_LENGTH
    assert buyer.billing.line1 == long_street.strip()[:ADDRESS_LINE_LENGTH]
    assert len(buyer.billing.city) == FRAPPE_DATA_LENGTH
    assert buyer.truncated == (
        "customer name",
        "billing address title",
        "billing address line 1",
        "billing address city",
        "shipping address line 1",
        "shipping address city",
    )


def test_an_address_titled_by_a_long_customer_name_keeps_its_name_short() -> None:
    placement = plan(DOMESTIC)
    assert placement.buyer.billing is not None
    untitled = replace(placement.buyer.billing, title="")

    body = address_body(untitled, "Shipping", "C" * FRAPPE_DATA_LENGTH, "Finland")

    assert body["address_title"] == "C" * ADDRESS_TITLE_LENGTH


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
    # ERPNext keeps an Actual row's amount anyway; without the flag it also
    # fills the item-wise tax breakdown.
    assert all("dont_recompute_tax" not in t for t in taxes)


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


# Booking in ERPNext


CUTOVER = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SETTLED = CREATED + ORDERS.settle_time
HELSINKI = ZoneInfo(TIME_ZONE)
ORDER_ID = "1001"
# Shopify's transaction kind; kept off the call line, which check-fixtures
# would read as a header value.
AUTHORIZE = "AUTHORIZATION"


class World:
    """Order intake and booking against fakes of Shopify and ERPNext."""

    def __init__(self, path: Path, mode: OrderMode = OrderMode.ON) -> None:
        self.store = open_store(path)
        self.config: Config = replace(make_config(), orders=ORDERS)
        self.shop = FakeOrderShop()
        self.erpnext = FakeDocuments()
        self.shopify_client = ShopifyClient(
            self.config,
            httpx.Client(
                base_url=f"https://{SHOP_DOMAIN}",
                transport=httpx.MockTransport(self.shop),
            ),
            sleep=lambda _: None,
        )
        self.erpnext_client = ErpNextClient.from_config(
            self.config,
            httpx.Client(
                base_url=ERPNEXT_URL, transport=httpx.MockTransport(self.erpnext)
            ),
            sleep=lambda _: None,
        )
        with store_transaction(self.store):
            set_order_mode(self.store, mode, CUTOVER)

    def bind(self, n: int, *, is_sales_item: int = 1) -> None:
        self.store.execute(
            "INSERT INTO bindings (variant_id, inventory_item_id, item_code,"
            " bound_at) VALUES (?, ?, ?, ?)",
            (variant(n), f"gid://shopify/InventoryItem/{n}", item(n), "x"),
        )
        self.erpnext.add_item(item(n), is_sales_item=is_sales_item)

    def place(
        self,
        n: int,
        sales: list[Node],
        *,
        transactions: list[Node] | None = None,
        fulfillments: list[Node] | None = None,
        country: str = "FI",
        tax_id: str | None = None,
        guest: bool = False,
    ) -> None:
        """An order placed at CREATED whose placement holds `sales`."""
        self.shop.add(
            order_node(
                n,
                created_at=CREATED,
                agreements=[agreement(n, "ORDER", CREATED, sales)],
                transactions=transactions,
                fulfillments=fulfillments,
                country=country,
                tax_id=tax_id,
                guest=guest,
            )
        )

    def run(
        self,
        now: datetime = SETTLED,
        due: Collection[str] | None = None,
        unanswered: int = 0,
    ) -> BookingPass:
        poll_orders(
            self.store,
            self.shopify_client,
            self.erpnext_client,
            self.config,
            order_settings(self.store),
            now,
        )
        return book_orders(
            self.store,
            self.erpnext_client,
            self.config,
            order_settings(self.store),
            now,
            HELSINKI,
            lambda order_id: due is None or order_id in due,
            lambda _order_id: unanswered,
        )

    def statuses(self, order_id: str = ORDER_ID) -> dict[str, EventStatus]:
        return {e.key: e.status for e in order_events(self.store, order_id)}

    def open_of(self, kind: ProblemKind) -> list[StoredProblem]:
        return [p for p in open_problems(self.store) if p.kind == kind]

    def actions(self, order_id: str = ORDER_ID) -> list[str]:
        return [entry.action for entry in order_record(self.store, order_id)]

    def booked(self, order_id: str = ORDER_ID) -> tuple[str | None, str | None]:
        return self.store.execute(
            "SELECT sales_order, sales_invoice FROM orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    world = World(tmp_path / "connector.sqlite3")
    yield world
    world.store.close()


def sale_event(n: int, at: datetime = CREATED, amount: str = "46.00") -> Node:
    node = transaction(n, "SALE", "SUCCESS", at, amount)
    node["gateway"] = "shopify_payments"
    return node


def totals_of(doc: Document) -> tuple[object, object, object]:
    return (doc["net_total"], doc["total_taxes_and_charges"], doc["grand_total"])


def test_a_placement_books_customer_address_sales_order_and_invoice(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)

    result = world.run()

    assert result == BookingPass(failed=(), progressed=(ORDER_ID,))
    (customer,) = world.erpnext.of("Customer")
    assert customer["customer_name"] == f"{CUSTOMER_FIRST_NAME} {CUSTOMER_LAST_NAME}"
    assert customer["shopify_customer_id"] == "1"
    # Billing and shipping are the same place: one Address.
    (address,) = world.erpnext.of("Address")
    assert address["country"] == "Finland"
    (order,) = world.erpnext.submitted("Sales Order")
    (invoice,) = world.erpnext.submitted("Sales Invoice")
    assert totals_of(order) == totals_of(invoice) == (28.69, 17.31, 46.0)
    assert order["customer"] == invoice["customer"] == customer["name"]
    assert order["customer_address"] == order["shipping_address_name"]
    assert order["transaction_date"] == invoice["posting_date"] == "2026-12-01"
    assert [i["so_detail"] for i in _items(invoice)] == [
        i["name"] for i in _items(order)
    ]
    assert world.booked() == (order["name"], invoice["name"])
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert world.actions() == ["classified", "booked"]
    detail = order_record(world.store, ORDER_ID)[-1].detail
    assert detail["totals"] == {
        "net_total": "28.69",
        "total_taxes_and_charges": "17.31",
        "grand_total": "46.00",
    }
    assert world.open_of(ProblemKind.ORDER_VAT_ID) == []


def test_nothing_is_written_before_the_settle_time(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)

    world.run(SETTLED - SECOND)

    assert world.erpnext.writes == []
    assert set(world.statuses().values()) == {EventStatus.PENDING}


def test_the_posting_date_is_the_events_date_in_erpnexts_time_zone(
    world: World,
) -> None:
    world.bind(1)
    late = datetime(2026, 12, 1, 22, 30, tzinfo=UTC)
    world.shop.add(
        order_node(
            1001,
            created_at=late,
            agreements=[agreement(1001, "ORDER", late, DOMESTIC)],
            transactions=[sale_event(1, late)],
        )
    )

    world.run(late + ORDERS.settle_time)

    (order,) = world.erpnext.of("Sales Order")
    (payment,) = world.erpnext.of("Payment Entry")
    assert order["transaction_date"] == payment["posting_date"] == "2026-12-02"


def test_a_successful_sale_pays_the_invoice(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, transactions=[sale_event(1)])

    world.run()

    (invoice,) = world.erpnext.submitted("Sales Invoice")
    (payment,) = world.erpnext.submitted("Payment Entry")
    assert payment["party"] == invoice["customer"]
    assert payment["paid_to"] == "Shopify Payments - EX"
    assert payment["paid_amount"] == 46.0
    assert payment["references"] == [
        {
            "reference_doctype": "Sales Invoice",
            "reference_name": invoice["name"],
            "allocated_amount": 46.0,
        }
    ]
    assert invoice["status"] == "Paid"
    assert world.actions() == ["classified", "booked", "paid"]


def test_a_payment_timed_before_its_order_waits_for_the_invoice(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, transactions=[sale_event(1, CREATED - 43 * SECOND)])

    world.run()

    (invoice,) = world.erpnext.submitted("Sales Invoice")
    assert invoice["status"] == "Paid"


def test_an_authorized_order_is_unpaid_until_the_capture(world: World) -> None:
    world.bind(1)
    authorized = transaction(1, AUTHORIZE, "SUCCESS", CREATED, "46.00")
    world.place(1001, DOMESTIC, transactions=[authorized])
    world.run()
    (invoice,) = world.erpnext.submitted("Sales Invoice")
    assert invoice["status"] == "Unpaid"
    assert world.erpnext.of("Payment Entry") == []

    capture = transaction(2, "CAPTURE", "SUCCESS", CREATED + MINUTE, "46.00")
    capture["gateway"] = "paypal"
    world.shop.update(1001, SETTLED + MINUTE, transactions=[authorized, capture])
    world.run(SETTLED + 2 * MINUTE)

    (payment,) = world.erpnext.submitted("Payment Entry")
    assert payment["paid_to"] == "PayPal - EX"
    assert world.erpnext.doc("Sales Invoice", invoice["name"])["status"] == "Paid"


def test_a_pending_payment_waits_for_its_final_state(world: World) -> None:
    world.bind(1)
    pending = sale_event(1)
    pending["status"] = "PENDING"
    world.place(1001, DOMESTIC, transactions=[pending])

    world.run()

    assert world.erpnext.of("Payment Entry") == []
    assert open_problems(world.store) == []
    assert set(world.statuses().values()) == {EventStatus.APPLIED}


@pytest.mark.parametrize(
    ("kind", "status"), [("SALE", "FAILURE"), ("SALE", "ERROR"), ("VOID", "SUCCESS")]
)
def test_a_failed_or_voided_payment_books_nothing_and_raises_nothing(
    world: World, kind: str, status: str
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, transactions=[transaction(1, kind, status, CREATED)])

    world.run()

    assert world.erpnext.of("Payment Entry") == []
    assert open_problems(world.store) == []
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    last = order_record(world.store, ORDER_ID)[-1]
    assert last.action == "noted"
    assert last.detail["outcome"] == "no document"


def test_a_gateway_without_an_account_fails_the_payment(world: World) -> None:
    world.bind(1)
    payment = sale_event(1)
    payment["gateway"] = "gift_card"
    world.place(1001, DOMESTIC, transactions=[payment])

    result = world.run()

    assert result.failed == (ORDER_ID,)
    assert len(world.erpnext.submitted("Sales Invoice")) == 1
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["Reason"] == (
        "Payment gateway gift_card has no account in the configuration"
    )


def test_a_zero_total_order_is_booked_without_payment_or_vat_flag(
    world: World,
) -> None:
    world.bind(1)
    world.place(
        1001,
        [product_sale(1, 1, "0.00")],
        country="DE",
        transactions=[sale_event(1, amount="0.00")],
    )

    world.run()

    assert len(world.erpnext.submitted("Sales Invoice")) == 1
    assert world.erpnext.of("Payment Entry") == []
    assert world.open_of(ProblemKind.ORDER_VAT_ID) == []


def test_an_eu_b2b_vat_id_reaches_customer_sales_order_and_invoice(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, [product_sale(1, 1, "10.00")], country="DE", tax_id="DE123456789")

    world.run()

    (customer,) = world.erpnext.of("Customer")
    (order,) = world.erpnext.of("Sales Order")
    (invoice,) = world.erpnext.of("Sales Invoice")
    assert customer["tax_id"] == order["tax_id"] == invoice["tax_id"] == "DE123456789"
    assert world.open_of(ProblemKind.ORDER_VAT_ID) == []


def test_a_zero_vat_eu_order_without_a_vat_id_is_flagged_and_booked(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, [product_sale(1, 1, "10.00")], country="DE")

    world.run()

    assert len(world.erpnext.submitted("Sales Invoice")) == 1
    (notice,) = world.open_of(ProblemKind.ORDER_VAT_ID)
    assert notice.subject == ORDER_ID
    assert notice.details["Reason"] == "The order has no VAT ID"
    (invoice,) = world.erpnext.submitted("Sales Invoice")
    assert_emailed(
        notice, {"Sales Order": "SO-0001", "Sales Invoice": str(invoice["name"])}
    )


def test_a_returning_customer_keeps_the_customer_and_address(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.place(1002, DOMESTIC)

    world.run()

    assert len(world.erpnext.of("Customer")) == 1
    assert len(world.erpnext.of("Address")) == 1
    orders = world.erpnext.submitted("Sales Order")
    assert {o["customer"] for o in orders} == {"CUST-0001"}


def test_a_returning_customer_gets_a_new_address_only_if_it_differs(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.run()
    node = order_node(
        1002,
        created_at=CREATED,
        agreements=[agreement(1002, "ORDER", CREATED, DOMESTIC)],
    )
    shipping = node["shippingAddress"]
    assert isinstance(shipping, dict)
    shipping["address1"] = "2 Other Street"
    world.shop.add(node)

    world.run(SETTLED + MINUTE)

    billing, moved = world.erpnext.of("Address")
    (second,) = [
        o for o in world.erpnext.of("Sales Order") if o["shopify_order_id"] == "1002"
    ]
    assert second["customer_address"] == billing["name"]
    assert second["shipping_address_name"] == moved["name"]
    assert moved["address_type"] == "Shipping"


def _in_states(n: int, billing: str, shipping: str) -> Node:
    """A domestic order whose billing and shipping addresses carry these
    province codes and are otherwise the same."""
    node = order_node(
        n, created_at=CREATED, agreements=[agreement(n, "ORDER", CREATED, DOMESTIC)]
    )
    for key, state in (("billingAddress", billing), ("shippingAddress", shipping)):
        place = node[key]
        assert isinstance(place, dict)
        place["provinceCode"] = state
    return node


def test_a_shipping_address_in_another_state_gets_its_own_address(
    world: World,
) -> None:
    world.bind(1)
    world.shop.add(_in_states(1001, "18", "19"))

    world.run()

    billing, shipping = world.erpnext.of("Address")
    assert (billing["state"], shipping["state"]) == ("18", "19")
    (order,) = world.erpnext.submitted("Sales Order")
    assert order["customer_address"] == billing["name"]
    assert order["shipping_address_name"] == shipping["name"]


@pytest.mark.parametrize(("state", "states"), [("18", ["18"]), ("19", ["18", "19"])])
def test_a_returning_customers_address_is_reused_only_in_the_same_state(
    world: World, state: str, states: list[str]
) -> None:
    world.bind(1)
    world.shop.add(_in_states(1001, "18", "18"))
    world.run()
    world.shop.add(_in_states(1002, state, state))

    world.run(SETTLED + MINUTE)

    assert [a["state"] for a in world.erpnext.of("Address")] == states
    (second,) = [
        o for o in world.erpnext.of("Sales Order") if o["shopify_order_id"] == "1002"
    ]
    assert second["customer_address"] == world.erpnext.of("Address")[-1]["name"]


def test_a_returning_customers_vat_id_is_set_only_when_empty(world: World) -> None:
    world.bind(1)
    world.place(1001, [product_sale(1, 1, "10.00")], country="DE")
    world.place(1002, [product_sale(1, 1, "10.00")], country="DE", tax_id="DE123456789")

    world.run()

    (customer,) = world.erpnext.of("Customer")
    assert customer["tax_id"] == "DE123456789"
    assert len(world.erpnext.set_values) == 1


def test_a_guest_order_is_booked_on_the_default_customer(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, guest=True)

    world.run()

    assert world.erpnext.of("Customer") == []
    assert world.erpnext.of("Address") == []
    (order,) = world.erpnext.submitted("Sales Order")
    assert order["customer"] == ORDERS.default_customer


def test_truncated_text_is_recorded_by_field(world: World) -> None:
    world.bind(1)
    node = order_node(
        1001,
        created_at=CREATED,
        agreements=[agreement(1001, "ORDER", CREATED, DOMESTIC)],
    )
    customer = node["customer"]
    assert isinstance(customer, dict)
    customer["lastName"] = "Example" * 30
    world.shop.add(node)

    world.run()

    (stored,) = world.erpnext.of("Customer")
    customer_name = stored["customer_name"]
    assert isinstance(customer_name, str)
    assert len(customer_name) == CUSTOMER_NAME_LENGTH
    detail = order_record(world.store, ORDER_ID)[-1].detail
    assert detail["truncated"] == ["customer name"]


def test_an_unbound_sku_blocks_the_order_and_its_payments_wait(
    world: World,
) -> None:
    world.place(1001, DOMESTIC, transactions=[sale_event(1)])

    result = world.run()

    assert result.failed == (ORDER_ID,)
    assert world.erpnext.writes == []
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.subject == ORDER_ID
    assert problem.details["Reason"] == (
        "SKU TEST-ITEM-001 is not bound to an ERPNext Item"
    )
    assert sorted(world.statuses().values()) == [
        EventStatus.FAILED,
        EventStatus.PENDING,
    ]


def test_a_blocked_order_is_booked_once_its_sku_is_bound(world: World) -> None:
    world.place(1001, DOMESTIC, transactions=[sale_event(1)])
    world.run()

    world.bind(1)
    result = world.run(SETTLED + MINUTE)

    assert result.progressed == (ORDER_ID,)
    assert len(world.erpnext.submitted("Payment Entry")) == 1
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    assert world.actions() == ["classified", "failed", "booked", "paid"]


def test_a_failed_order_waits_while_it_is_not_due(world: World) -> None:
    world.place(1001, DOMESTIC)
    world.run()
    world.bind(1)

    result = world.run(SETTLED + MINUTE, due=())

    assert result == BookingPass(failed=(), progressed=())
    assert world.erpnext.writes == []


def test_a_refused_order_fails_alone(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.place(1002, DOMESTIC)
    world.erpnext.refusals["Sales Order"] = 1

    result = world.run()

    assert result == BookingPass(failed=(ORDER_ID,), progressed=("1002",))
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["Reason"] == (
        "ERPNext refused the Sales Order (417 ValidationError)"
    )
    (order,) = world.erpnext.submitted("Sales Order")
    assert order["shopify_order_id"] == "1002"
    messages = world.store.execute("SELECT order_id FROM order_messages").fetchall()
    assert messages == [(ORDER_ID,)]


def test_a_refused_invoice_names_the_documents_before_it(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.refusals["Sales Invoice"] = 2

    world.run()
    world.run(SETTLED + MINUTE)

    documents = [
        "Customer for Shopify customer 1",
        "Billing Address",
        "Sales Order SO-0001",
    ]
    # The retry finds what the first try wrote; the problem stays the same.
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["In ERPNext so far"] == ", ".join(documents)
    assert order_record(world.store, ORDER_ID)[-1].detail["in ERPNext"] == documents


def test_totals_a_cent_off_submit_nothing(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.drift = Decimal("0.01")

    result = world.run()

    assert result.failed == (ORDER_ID,)
    (draft,) = world.erpnext.of("Sales Order")
    assert draft["docstatus"] == 0
    assert world.erpnext.of("Sales Invoice") == []
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["Reason"] == (
        "The Sales Order draft SO-0001 has totals other than Shopify's"
        " (grand_total 46.01, Shopify 46.00)"
    )


def test_a_held_draft_names_each_total_that_differs(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.shift = Decimal("0.01")

    world.run()

    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["Reason"] == (
        "The Sales Order draft SO-0001 has totals other than Shopify's"
        " (net_total 28.70, Shopify 28.69;"
        " total_taxes_and_charges 17.30, Shopify 17.31)"
    )


def test_a_sales_order_already_made_for_the_order_blocks_it(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.docs["Sales Order"] = [
        {"name": "SAL-ORD-OLD", "shopify_order_id": ORDER_ID, "docstatus": 1}
    ]

    world.run()

    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["Reason"] == (
        "Sales Order SAL-ORD-OLD already carries this Shopify order"
    )
    assert [d["name"] for d in world.erpnext.docs["Sales Order"]] == ["SAL-ORD-OLD"]
    assert world.erpnext.of("Customer") == []


def test_an_insert_stored_without_its_key_halts_the_order(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.drops_key.add("Sales Order")

    first = world.run()
    second = world.run(SETTLED + MINUTE)

    assert first.failed == (ORDER_ID,)
    assert second == BookingPass(failed=(), progressed=())
    assert len(world.erpnext.of("Sales Order")) == 1
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_HALTED)
    assert "will not retry" in problem.details["Reason"]
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []


def test_a_halted_problem_names_its_event_without_fingerprinting_it(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.drops_key.add("Sales Order")

    world.run()

    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_HALTED)
    assert problem.details["Event key"] == "gid://shopify/OrderAgreement/1001"
    assert_emailed(problem, {HALTED_ON_CONTEXT: "Sales Order SO-0001"})
    assert_identifiers_not_fingerprinted(problem)


def test_a_halt_on_a_cancelled_document_names_it_in_the_email(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    key = document_key("gid://shopify/OrderAgreement/1001", "Sales Order")
    world.erpnext.docs["Sales Order"] = [
        {"name": "SO-CANCELLED", CONNECTOR_KEY_FIELD: key, "docstatus": 2}
    ]

    world.run()

    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_HALTED)
    assert_emailed(problem, {HALTED_ON_CONTEXT: "Sales Order SO-CANCELLED"})
    assert_identifiers_not_fingerprinted(problem)


def test_a_halt_on_a_customer_names_no_document(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.drops_key.add("Customer")

    world.run()

    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_HALTED)
    (customer,) = world.erpnext.of("Customer")
    body = render_body(problem, Environment.PRODUCTION)
    assert HALTED_ON_CONTEXT not in problem.details
    assert HALTED_ON_CONTEXT not in body
    assert str(customer["name"]) not in body


# The details an order event's problem is fingerprinted by; the identifiers
# shown after them are context, so adding one re-sends no open problem.
FINGERPRINTED = ("Order", "Event", "Reason", "In ERPNext so far")


def assert_identifiers_not_fingerprinted(problem: StoredProblem) -> None:
    kept = {k: v for k, v in problem.details.items() if k in FINGERPRINTED}
    assert problem.fingerprint == Problem(problem.kind, ORDER_ID, kept).fingerprint


def assert_emailed(problem: StoredProblem, identifiers: dict[str, str]) -> None:
    body = render_body(problem, Environment.PRODUCTION)
    for label, value in identifiers.items():
        assert problem.details[label] == value
        assert f'<th align="left">{label}</th><td>{html.escape(value)}</td>' in body


def failed_event(world: World) -> str:
    (key,) = (
        e.key
        for e in order_events(world.store, ORDER_ID)
        if e.status is EventStatus.FAILED
    )
    return key


def test_a_failed_payment_email_names_its_event_and_documents(world: World) -> None:
    world.bind(1)
    payment = sale_event(1)
    payment["gateway"] = "gift_card"
    world.place(1001, DOMESTIC, transactions=[payment])

    world.run()

    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    (invoice,) = world.erpnext.submitted("Sales Invoice")
    assert_emailed(
        problem,
        {
            "Event key": failed_event(world),
            "Sales Order": "SO-0001",
            "Sales Invoice": str(invoice["name"]),
        },
    )
    assert_identifiers_not_fingerprinted(problem)


def test_a_failed_payment_names_no_delivery_note_of_an_earlier_order(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    payment = sale_event(2)
    payment["gateway"] = "gift_card"
    world.place(1002, DOMESTIC, transactions=[payment])

    result = world.run()

    assert result.failed == ("1002",)
    assert len(world.erpnext.submitted("Delivery Note")) == 1
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.subject == "1002"
    assert "Delivery Note" not in problem.details


def test_a_repeated_failure_is_recorded_and_reported_once(world: World) -> None:
    world.place(1001, DOMESTIC)

    world.run()
    world.run(SETTLED + MINUTE)

    assert world.actions() == ["classified", "failed"]
    assert len(world.open_of(ProblemKind.ORDER_EVENT_FAILED)) == 1


def test_a_halt_after_a_failure_is_recorded(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.refusals["Sales Order"] = 1
    world.run()
    world.erpnext.drops_key.add("Sales Order")

    world.run(SETTLED + MINUTE)

    assert world.actions() == ["classified", "failed", "failed"]
    last = order_record(world.store, ORDER_ID)[-1].detail
    assert last["halted"] is True
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_HALTED)
    assert "will not retry" in problem.details["Reason"]
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []


def test_an_unknown_outcome_is_left_to_the_next_pass(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.lost["Sales Order"] = 1

    first = world.run()

    assert first == BookingPass(unsettled=(ORDER_ID,))
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    assert set(world.statuses().values()) == {EventStatus.PENDING}

    world.run(SETTLED + MINUTE)

    assert len(world.erpnext.submitted("Sales Invoice")) == 1


def test_an_outcome_unknown_too_often_is_reported_and_retried(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.place(1002, DOMESTIC)
    world.erpnext.lost["Sales Order"] = 1

    result = world.run(unanswered=UNANSWERED_ALERT_AFTER - 1)

    assert result == BookingPass(progressed=("1002",), unsettled=(ORDER_ID,))
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["Reason"] == (
        f"ERPNext gave no answer for the Sales Order {UNANSWERED_ALERT_AFTER}"
        " times in a row, so the outcome stays unknown; the connector keeps trying"
    )
    assert set(world.statuses().values()) == {EventStatus.PENDING}

    world.run(SETTLED + MINUTE)

    assert len(world.erpnext.submitted("Sales Invoice")) == 2
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []


def test_an_unanswered_alert_names_the_documents_before_it(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.lost["Sales Invoice"] = 1

    world.run(unanswered=UNANSWERED_ALERT_AFTER - 1)

    documents = [
        "Customer for Shopify customer 1",
        "Billing Address",
        "Sales Order SO-0001",
    ]
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["In ERPNext so far"] == ", ".join(documents)
    last = order_record(world.store, ORDER_ID)[-1]
    assert last.action == "unanswered"
    assert last.detail["in ERPNext"] == documents


def test_an_unexpected_answer_fails_only_its_order(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.place(1002, DOMESTIC)
    world.erpnext.nameless["Customer"] = 1

    result = world.run()

    assert result == BookingPass(failed=(ORDER_ID,), progressed=("1002",))
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["Reason"] == (
        "ERPNext answered the Customer unexpectedly (Customer document without a name)"
    )


def test_a_server_error_ends_the_booking_pass_and_keeps_its_result(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, [product_sale(2, 1, "10.00")])
    world.place(1002, DOMESTIC)
    world.place(1003, DOMESTIC)
    world.run(SETTLED - SECOND)

    def down(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={})

    erpnext = ErpNextClient.from_config(
        world.config,
        httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(down)),
        sleep=lambda _: None,
    )
    settings = order_settings(world.store)
    result = book_orders(
        world.store,
        erpnext,
        world.config,
        settings,
        SETTLED,
        HELSINKI,
        bool,
        lambda _order_id: 0,
    )

    assert result == BookingPass(
        failed=(ORDER_ID,), progressed=(), unsettled=("1002",), ended=True
    )
    assert set(world.statuses("1002").values()) == {EventStatus.PENDING}
    assert set(world.statuses("1003").values()) == {EventStatus.PENDING}
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.subject == ORDER_ID


def test_a_transport_error_ends_the_booking_pass_without_failing(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.place(1002, DOMESTIC)
    world.run(SETTLED - SECOND)
    requests: list[httpx.Request] = []

    def unreachable(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ConnectError("connection refused", request=request)

    erpnext = ErpNextClient.from_config(
        world.config,
        httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(unreachable)),
        sleep=lambda _: None,
    )
    result = book_orders(
        world.store,
        erpnext,
        world.config,
        order_settings(world.store),
        SETTLED,
        HELSINKI,
        bool,
        lambda _order_id: 0,
    )

    assert result == BookingPass(unsettled=(ORDER_ID,), ended=True)
    assert requests
    assert all(request.method == "GET" for request in requests)
    assert set(world.statuses().values()) == {EventStatus.PENDING}
    assert set(world.statuses("1002").values()) == {EventStatus.PENDING}
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    assert world.actions("1002") == ["classified"]


def test_dry_run_books_nothing_and_records_what_it_would(tmp_path: Path) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.place(1001, DOMESTIC, transactions=[sale_event(1)])

    world.run()

    assert world.erpnext.writes == []
    assert world.actions() == ["classified", "would book", "would pay"]
    record = order_record(world.store, ORDER_ID)
    assert record[1].detail["totals"] == {
        "net_total": "28.69",
        "total_taxes_and_charges": "17.31",
        "grand_total": "46.00",
    }
    assert record[2].detail["amount"] == "46.00"
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    world.store.close()


def test_dry_run_records_shopifys_totals_beside_the_built_ones(
    tmp_path: Path,
) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.place(1001, DOMESTIC)

    world.run()

    entry = order_record(world.store, ORDER_ID)[1]
    assert entry.action == "would book"
    assert entry.detail["tax"] == "9.34"
    assert entry.detail["shopify totals"] == {"grand_total": "46.00", "tax": "9.34"}
    world.store.close()


def test_the_order_report_compares_a_dry_run_with_shopify(tmp_path: Path) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.place(1002, DOMESTIC)
    world.shop.orders[order_gid(1002)]["originalTotalPriceSet"] = {
        "shopMoney": {"amount": "46.10", "currencyCode": "EUR"}
    }
    world.place(1003, [taxed_sale(2, 1, "10.00", "2.03")])

    world.run()

    assert order_report(world.store) == OrderReport(
        compared=2,
        matching=1,
        differing=(Difference("#1002", "46.00", "46.10", "9.34", "9.34"),),
        not_comparable=0,
        blocked=1,
    )
    world.store.close()


def test_booking_records_shopifys_totals(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)

    world.run()

    entry = order_record(world.store, ORDER_ID)[1]
    assert entry.action == "booked"
    assert entry.detail["tax"] == "9.34"
    assert entry.detail["shopify totals"] == {"grand_total": "46.00", "tax": "9.34"}


def test_an_order_read_without_shopifys_totals_records_none(tmp_path: Path) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.place(1001, DOMESTIC)
    node = world.shop.orders[order_gid(1001)]
    del node["originalTotalPriceSet"], node["totalTaxSet"]

    world.run()

    entry = order_record(world.store, ORDER_ID)[1]
    assert entry.action == "would book"
    assert "shopify totals" not in entry.detail
    world.store.close()


def test_shopifys_tax_is_not_recorded_once_the_order_was_edited(
    tmp_path: Path,
) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.shop.add(
        order_node(
            1001,
            created_at=CREATED,
            agreements=[
                agreement(1001, "ORDER", CREATED, DOMESTIC),
                agreement(1002, "ORDER_EDIT", CREATED + MINUTE, []),
            ],
        )
    )

    world.run()

    (entry,) = [
        e for e in order_record(world.store, ORDER_ID) if e.action == "would book"
    ]
    assert entry.detail["shopify totals"] == {"grand_total": "46.00"}
    world.store.close()


def test_dry_run_records_a_block_without_a_problem(tmp_path: Path) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.place(1001, DOMESTIC)

    world.run()
    world.run(SETTLED + MINUTE)

    assert world.actions() == ["classified", "would block"]
    assert open_problems(world.store) == []
    world.store.close()


def _items(doc: Document) -> list[Document]:
    rows = doc["items"]
    assert isinstance(rows, list)
    return rows


# Fulfillments to Delivery Notes


FULFILLED = CREATED + MINUTE
AFTER = SETTLED + MINUTE
TWO_LINES = [product_sale(1, 1, "10.00"), product_sale(2, 1, "20.00")]


def shipped(
    n: int,
    lines: list[tuple[int, int]],
    status: str = "SUCCESS",
    at: datetime = FULFILLED,
    updated: datetime | None = None,
) -> Node:
    """Fulfillment `n` of (line item, quantity) `lines`."""
    return fulfillment(n, status, at, updated, lines)


def fulfillment_key(n: int, status: str = "SUCCESS") -> str:
    return f"gid://shopify/Fulfillment/{n}#{status}"


def hand_made_note(name: str = "DN-HAND", docstatus: int = 1) -> Document:
    """A Delivery Note for fulfillment 1 made in ERPNext, not by the connector."""
    return {"name": name, "shopify_fulfillment_id": "1", "docstatus": docstatus}


def rows_of(note: Document) -> list[tuple[object, object, object, object]]:
    return [
        (row["item_code"], row["qty"], row["against_sales_order"], row["so_detail"])
        for row in _items(note)
    ]


def test_a_fulfillment_becomes_a_delivery_note_against_the_sales_order(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])

    result = world.run()

    assert result == BookingPass(progressed=(ORDER_ID,))
    (order,) = world.erpnext.submitted("Sales Order")
    (note,) = world.erpnext.submitted("Delivery Note")
    so = order["name"]
    # One Shopify line became two rows a cent apart; both are delivered.
    assert rows_of(note) == [
        (item(1), 1, so, f"{so}-I1"),
        (item(1), 1, so, f"{so}-I2"),
    ]
    assert [row["rate"] for row in _items(note)] == [14.34, 14.35]
    assert note["connector_key"] == f"{fulfillment_key(1)}:delivery-note"
    assert note["shopify_fulfillment_id"] == "1"
    assert note["shopify_order_id"] == ORDER_ID
    assert note["shopify_order_number"] == "#1001"
    assert note["customer"] == order["customer"]
    assert note["set_warehouse"] == WAREHOUSE
    assert note["naming_series"] == ORDERS.naming_series.delivery_note
    # ERPNext dates a Delivery Note when it is submitted, so one that waited
    # for stock is not dated before the stock arrived.
    assert "posting_date" not in note
    assert "taxes" not in note
    assert order["status"] == "Completed"
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert world.actions() == ["classified", "booked", "delivered"]
    detail = order_record(world.store, ORDER_ID)[-1].detail
    assert detail["delivery note"] == note["name"]
    assert detail["lines"] == [[item(1), 2]]


def test_two_fulfillments_make_two_delivery_notes(world: World) -> None:
    world.bind(1)
    world.bind(2)
    world.place(
        1001,
        TWO_LINES,
        fulfillments=[
            shipped(1, [(1, 1)]),
            shipped(2, [(2, 1)], at=FULFILLED + MINUTE),
        ],
    )

    world.run()

    first, second = world.erpnext.submitted("Delivery Note")
    assert rows_of(first) == [(item(1), 1, "SO-0001", "SO-0001-I1")]
    assert rows_of(second) == [(item(2), 1, "SO-0001", "SO-0001-I2")]
    assert (first["shopify_fulfillment_id"], second["shopify_fulfillment_id"]) == (
        "1",
        "2",
    )
    assert world.erpnext.doc("Sales Order", "SO-0001")["status"] == "Completed"


def test_fulfillments_of_one_line_deliver_its_rows_in_turn(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 1)])])
    world.run()
    world.shop.update(
        1001,
        AFTER,
        fulfillments=[shipped(1, [(1, 1)]), shipped(2, [(1, 1)], at=AFTER)],
    )

    world.run(AFTER + MINUTE)

    first, second = world.erpnext.submitted("Delivery Note")
    assert rows_of(first) == [(item(1), 1, "SO-0001", "SO-0001-I1")]
    assert rows_of(second) == [(item(1), 1, "SO-0001", "SO-0001-I2")]


def test_a_fulfillment_delivers_the_item_bound_when_the_order_was_placed(
    world: World,
) -> None:
    world.bind(1)
    world.bind(2)
    world.place(1001, TWO_LINES)
    world.run()
    # An accepted SKU change binds variant 1 to item 2 after the placement.
    world.store.execute("DELETE FROM bindings WHERE variant_id = ?", (variant(2),))
    world.store.execute(
        "UPDATE bindings SET item_code = ? WHERE variant_id = ?",
        (item(2), variant(1)),
    )
    world.shop.update(1001, AFTER, fulfillments=[shipped(1, [(1, 1)], at=AFTER)])

    world.run(AFTER + MINUTE)

    (note,) = world.erpnext.submitted("Delivery Note")
    assert rows_of(note) == [(item(1), 1, "SO-0001", "SO-0001-I1")]


def test_a_fulfillment_waits_for_its_orders_placement(world: World) -> None:
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])

    world.run()

    assert world.erpnext.writes == []
    assert world.statuses()[fulfillment_key(1)] is EventStatus.PENDING
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []

    world.bind(1)
    world.run(AFTER)

    assert len(world.erpnext.submitted("Delivery Note")) == 1


@pytest.mark.parametrize("status", ["OPEN", "PENDING", "ERROR", "FAILURE"])
def test_a_fulfillment_that_did_not_ship_makes_no_delivery_note(
    world: World, status: str
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)], status)])

    result = world.run()

    assert result.progressed == (ORDER_ID,)
    assert world.erpnext.of("Delivery Note") == []
    assert world.statuses()[fulfillment_key(1, status)] is EventStatus.SKIPPED


def test_a_shortfall_keeps_the_draft_until_stock_is_booked(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.shortages.add(item(1))

    first = world.run()
    world.run(AFTER)

    assert first.failed == (ORDER_ID,)
    (draft,) = world.erpnext.of("Delivery Note")
    assert draft["docstatus"] == 0
    assert world.statuses()[fulfillment_key(1)] is EventStatus.FAILED
    (problem,) = world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL)
    assert problem.subject == ORDER_ID
    assert problem.details["Reason"] == (
        "ERPNext has too little stock to submit the Delivery Note"
        f" {draft['name']} (NegativeStockError)"
    )
    assert_emailed(
        problem,
        {
            "Event key": fulfillment_key(1),
            "Delivery Note": str(draft["name"]),
            "Warehouse": WAREHOUSE,
        },
    )
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    assert world.actions() == ["classified", "booked", "failed"]

    world.erpnext.shortages.clear()
    result = world.run(AFTER + MINUTE)

    assert result.progressed == (ORDER_ID,)
    (note,) = world.erpnext.submitted("Delivery Note")
    assert note["name"] == draft["name"]
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []
    assert world.actions()[-1] == "delivered"


def test_a_payment_halt_stops_the_fulfillments_of_the_same_pass(
    world: World,
) -> None:
    world.bind(1)
    world.place(
        1001,
        DOMESTIC,
        transactions=[sale_event(1)],
        fulfillments=[shipped(1, [(1, 2)])],
    )
    world.erpnext.drops_key.add("Payment Entry")

    result = world.run()

    assert result.failed == (ORDER_ID,)
    assert len(world.open_of(ProblemKind.ORDER_EVENT_HALTED)) == 1
    assert world.erpnext.of("Delivery Note") == []
    assert world.statuses()[fulfillment_key(1)] is EventStatus.PENDING


def test_cancellations_are_applied_before_a_delivery_halt(world: World) -> None:
    world.bind(1)
    world.bind(2)
    world.bind(3)
    world.place(
        1001,
        [*TWO_LINES, product_sale(3, 1, "30.00")],
        fulfillments=[
            shipped(1, [(1, 1)]),
            shipped(2, [(2, 1)], "CANCELLED", at=FULFILLED + MINUTE),
            shipped(3, [(3, 1)], at=FULFILLED + 2 * MINUTE),
        ],
    )
    world.erpnext.drops_key.add("Delivery Note")

    world.run()

    assert len(world.open_of(ProblemKind.ORDER_EVENT_HALTED)) == 1
    statuses = world.statuses()
    assert statuses[fulfillment_key(2, "CANCELLED")] is EventStatus.SKIPPED
    assert statuses[fulfillment_key(3)] is EventStatus.PENDING


def test_a_shortfall_holds_back_later_fulfillments_but_not_payments(
    world: World,
) -> None:
    world.bind(1)
    world.bind(2)
    world.place(
        1001,
        TWO_LINES,
        transactions=[sale_event(1, amount="30.00")],
        fulfillments=[
            shipped(1, [(1, 1)]),
            shipped(2, [(2, 1)], at=FULFILLED + MINUTE),
        ],
    )
    world.erpnext.shortages.add(item(1))

    world.run()

    assert len(world.erpnext.submitted("Payment Entry")) == 1
    (draft,) = world.erpnext.of("Delivery Note")
    assert rows_of(draft)[0][0] == item(1)
    assert world.statuses()[fulfillment_key(2)] is EventStatus.PENDING


def test_a_hand_made_delivery_note_resolves_a_shortfall(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.shortages.add(item(1))
    world.run()
    hand_made = hand_made_note()
    world.erpnext.docs["Delivery Note"].append(hand_made)

    result = world.run(AFTER)

    assert result.progressed == (ORDER_ID,)
    assert world.erpnext.of("Delivery Note") == [hand_made]
    assert world.statuses()[fulfillment_key(1)] is EventStatus.APPLIED
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []
    last = order_record(world.store, ORDER_ID)[-1]
    assert last.action == "delivered"
    assert last.detail["delivery note"] == "DN-HAND"
    assert last.detail["made by hand"] is True


def test_a_hand_made_delivery_note_found_first_is_not_doubled(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    hand_made = hand_made_note()
    world.erpnext.docs["Delivery Note"] = [hand_made]

    world.run()

    assert world.erpnext.of("Delivery Note") == [hand_made]
    assert ("insert", "Delivery Note") not in world.erpnext.writes
    assert world.statuses()[fulfillment_key(1)] is EventStatus.APPLIED


def test_two_delivery_notes_for_one_fulfillment_block_it(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.docs["Delivery Note"] = [
        hand_made_note(name) for name in ("DN-HAND-1", "DN-HAND-2")
    ]

    result = world.run()

    assert result.failed == (ORDER_ID,)
    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert problem.details["Reason"] == (
        "Delivery Notes DN-HAND-1, DN-HAND-2 already carry this fulfillment"
    )
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []


def test_a_draft_not_the_connectors_blocks_the_fulfillment(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.docs["Delivery Note"] = [hand_made_note(docstatus=0)]

    world.run()

    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert problem.details["Reason"] == (
        "Delivery Note DN-HAND already carries this fulfillment"
    )
    assert ("insert", "Delivery Note") not in world.erpnext.writes


def test_a_fulfilled_line_not_on_the_sales_order_is_flagged(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2), (7, 1)])])

    result = world.run()

    assert result.failed == (ORDER_ID,)
    assert world.erpnext.of("Delivery Note") == []
    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert problem.details["Reason"] == (
        "Shopify line item 7 is not in the order's placement, so not on its Sales Order"
    )


def test_a_hand_made_delivery_note_settles_a_line_not_on_the_sales_order(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2), (7, 1)])])
    world.run()
    world.erpnext.docs["Delivery Note"] = [hand_made_note()]

    result = world.run(AFTER)

    assert result.progressed == (ORDER_ID,)
    assert world.statuses()[fulfillment_key(1)] is EventStatus.APPLIED
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []


def test_a_fulfillment_beyond_the_undelivered_quantity_is_flagged(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 3)])])

    world.run()

    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert problem.details["Reason"] == (
        f"Item {item(1)}: 3 fulfilled, 2 left to deliver on Sales Order SO-0001"
    )


def cancel_first(world: World, *, also: list[Node] | None = None) -> None:
    """Fulfillment 1 of both units of DOMESTIC shipped, then cancelled at
    AFTER, with `also` beside it."""
    world.shop.update(
        1001,
        AFTER,
        fulfillments=[
            shipped(1, [(1, 2)], "CANCELLED", updated=AFTER),
            *(also or []),
        ],
    )


def test_a_fulfillment_cancelled_after_its_delivery_note_cancels_it(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.run()
    (note,) = world.erpnext.submitted("Delivery Note")
    cancel_first(world)

    result = world.run(AFTER + MINUTE)

    assert result.progressed == (ORDER_ID,)
    assert world.erpnext.of("Delivery Note") == [note]
    assert note["docstatus"] == 2
    order = world.erpnext.doc("Sales Order", "SO-0001")
    assert [row["delivered_qty"] for row in _items(order)] == [0, 0]
    assert order["status"] == "To Deliver and Bill"
    assert world.statuses()[fulfillment_key(1, "CANCELLED")] is EventStatus.APPLIED
    cancelled = order_record(world.store, ORDER_ID)[-1]
    assert cancelled.action == "cancelled"
    assert cancelled.detail == {
        "event": fulfillment_key(1, "CANCELLED"),
        "delivery note": note["name"],
    }
    assert open_problems(world.store) == []


def test_a_refulfillment_read_with_the_cancellation_is_delivered(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.run()
    (old,) = world.erpnext.submitted("Delivery Note")
    cancel_first(world, also=[shipped(2, [(1, 2)], at=AFTER)])

    result = world.run(AFTER + MINUTE)

    assert result.progressed == (ORDER_ID,)
    assert old["docstatus"] == 2
    (new,) = world.erpnext.submitted("Delivery Note")
    assert new["shopify_fulfillment_id"] == "2"
    assert rows_of(new) == rows_of(old)
    assert world.erpnext.doc("Sales Order", "SO-0001")["status"] == "Completed"
    assert world.statuses()[fulfillment_key(2)] is EventStatus.APPLIED
    assert open_problems(world.store) == []


@pytest.mark.parametrize("same_pass", [True, False])
def test_a_unit_shipped_again_after_a_cancellation_is_deducted_once(
    world: World, same_pass: bool
) -> None:
    world.bind(1)
    first = shipped(1, [(1, 1)])
    world.place(1001, DOMESTIC, fulfillments=[first])
    world.run()
    cancelled = shipped(1, [(1, 1)], "CANCELLED", updated=AFTER)
    again = shipped(2, [(1, 1)], at=AFTER + MINUTE)
    if not same_pass:
        world.shop.update(1001, AFTER, fulfillments=[cancelled])
        world.run(AFTER + MINUTE)
    world.shop.update(1001, AFTER + MINUTE, fulfillments=[cancelled, again])

    world.run(AFTER + 2 * MINUTE)

    (note,) = world.erpnext.submitted("Delivery Note")
    assert note["shopify_fulfillment_id"] == "2"
    order = world.erpnext.doc("Sales Order", "SO-0001")
    assert [row["delivered_qty"] for row in _items(order)] == [1, 0]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_a_hand_made_delivery_note_of_a_cancelled_fulfillment_is_left(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    hand_made = hand_made_note()
    world.erpnext.docs["Delivery Note"] = [hand_made]
    world.run()
    cancel_first(world)

    result = world.run(AFTER + MINUTE)

    assert result.progressed == (ORDER_ID,)
    assert hand_made["docstatus"] == 1
    assert ("cancel", "Delivery Note") not in world.erpnext.writes
    assert world.statuses()[fulfillment_key(1, "CANCELLED")] is EventStatus.APPLIED
    noted = order_record(world.store, ORDER_ID)[-1]
    assert noted.action == "noted"
    assert noted.detail["delivery notes left"] == ["DN-HAND"]
    assert open_problems(world.store) == []


def test_a_refulfillment_names_a_cancelled_fulfillments_note_left_submitted(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.run()
    (old,) = world.erpnext.submitted("Delivery Note")
    # Not the connector's any more, so the connector leaves it.
    del old["connector_key"]
    cancel_first(world, also=[shipped(2, [(1, 2)], at=AFTER)])

    result = world.run(AFTER + MINUTE)

    assert result.failed == (ORDER_ID,)
    assert old["docstatus"] == 1
    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert problem.details["Reason"] == (
        f"Item {item(1)}: 2 fulfilled, 0 left to deliver on Sales Order SO-0001;"
        f" Delivery Note {old['name']} still delivers cancelled fulfillment 1:"
        " if this fulfillment replaces it, the connector makes this"
        f" fulfillment's Delivery Note once {old['name']} is cancelled"
    )

    world.erpnext.cancel("Delivery Note", old["name"])
    result = world.run(AFTER + 2 * MINUTE)

    assert result.progressed == (ORDER_ID,)
    (new,) = world.erpnext.submitted("Delivery Note")
    assert new["shopify_fulfillment_id"] == "2"
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []


def test_a_refused_delivery_note_cancel_fails_and_holds_back_fulfillments(
    world: World,
) -> None:
    world.bind(1)
    world.bind(2)
    world.place(1001, TWO_LINES, fulfillments=[shipped(1, [(1, 1)])])
    world.run()
    (note,) = world.erpnext.submitted("Delivery Note")
    order = world.erpnext.doc("Sales Order", "SO-0001")
    order["status"] = "Closed"
    world.shop.update(
        1001,
        AFTER,
        fulfillments=[
            shipped(1, [(1, 1)], "CANCELLED", updated=AFTER),
            shipped(2, [(2, 1)], at=AFTER),
        ],
    )

    result = world.run(AFTER + MINUTE)

    assert result.failed == (ORDER_ID,)
    assert note["docstatus"] == 1
    statuses = world.statuses()
    assert statuses[fulfillment_key(1, "CANCELLED")] is EventStatus.FAILED
    assert statuses[fulfillment_key(2)] is EventStatus.PENDING
    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert problem.details["Reason"] == (
        "ERPNext refused the Delivery Note cancel (417 InvalidStatusError)"
    )
    assert_emailed(
        problem,
        {
            "Event key": fulfillment_key(1, "CANCELLED"),
            "Shopify fulfillment ID": "1",
            "Delivery Note": str(note["name"]),
            "Sales Order": "SO-0001",
            "Warehouse": WAREHOUSE,
        },
    )
    assert_identifiers_not_fingerprinted(problem)

    order["status"] = "To Deliver and Bill"
    result = world.run(AFTER + 60 * MINUTE)

    assert result.progressed == (ORDER_ID,)
    assert note["docstatus"] == 2
    (delivered,) = world.erpnext.submitted("Delivery Note")
    assert delivered["shopify_fulfillment_id"] == "2"
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []


def test_a_delivery_note_cancel_committed_unanswered_is_recorded_next_pass(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.run()
    (note,) = world.erpnext.submitted("Delivery Note")
    cancel_first(world)
    world.erpnext.lost_cancels["Delivery Note"] = 1

    first = world.run(AFTER + MINUTE)

    assert first.ended
    assert note["docstatus"] == 2
    assert world.statuses()[fulfillment_key(1, "CANCELLED")] is EventStatus.PENDING

    result = world.run(AFTER + 2 * MINUTE)

    assert result.progressed == (ORDER_ID,)
    assert world.erpnext.writes.count(("cancel", "Delivery Note")) == 1
    assert world.statuses()[fulfillment_key(1, "CANCELLED")] is EventStatus.APPLIED
    last = order_record(world.store, ORDER_ID)[-1]
    assert last.action == "cancelled"
    assert last.detail["delivery note"] == note["name"]
    assert open_problems(world.store) == []


def test_a_fulfillment_cancelled_while_short_withdraws_its_draft(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.shortages.add(item(1))
    world.run()
    world.shop.update(
        1001, AFTER, fulfillments=[shipped(1, [(1, 2)], "CANCELLED", updated=AFTER)]
    )

    result = world.run(AFTER + MINUTE)

    assert result.progressed == (ORDER_ID,)
    assert world.erpnext.of("Delivery Note") == []
    statuses = world.statuses()
    assert statuses[fulfillment_key(1)] is EventStatus.SKIPPED
    assert statuses[fulfillment_key(1, "CANCELLED")] is EventStatus.SKIPPED
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []
    assert open_problems(world.store) == []
    withdrawn = order_record(world.store, ORDER_ID)[-2]
    assert withdrawn.action == "skipped"
    assert withdrawn.detail["deleted draft"] == "DN-0001"


def test_a_cancellation_behind_a_shortfall_is_cancelled_at_once(
    world: World,
) -> None:
    world.bind(1)
    world.bind(2)
    delivered = shipped(1, [(1, 1)])
    short = shipped(2, [(2, 1)], at=FULFILLED + MINUTE)
    world.place(1001, TWO_LINES, fulfillments=[delivered, short])
    world.erpnext.shortages.add(item(2))
    world.run()
    world.shop.update(
        1001,
        AFTER,
        fulfillments=[shipped(1, [(1, 1)], "CANCELLED", updated=AFTER), short],
    )

    result = world.run(AFTER + MINUTE)

    assert result.failed == (ORDER_ID,)
    statuses = world.statuses()
    assert statuses[fulfillment_key(2)] is EventStatus.FAILED
    assert statuses[fulfillment_key(1, "CANCELLED")] is EventStatus.APPLIED
    assert world.erpnext.doc("Delivery Note", "DN-0001")["docstatus"] == 2
    (cancelled,) = [
        e for e in order_record(world.store, ORDER_ID) if e.action == "cancelled"
    ]
    assert cancelled.detail["event"] == fulfillment_key(1, "CANCELLED")
    assert len(world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL)) == 1


def test_a_fulfillment_held_back_then_cancelled_is_withdrawn(world: World) -> None:
    world.bind(1)
    world.bind(2)
    short = shipped(1, [(1, 1)])
    held = shipped(2, [(2, 1)], at=FULFILLED + MINUTE)
    world.place(1001, TWO_LINES, fulfillments=[short, held])
    world.erpnext.shortages.add(item(1))
    world.run()
    assert world.statuses()[fulfillment_key(2)] is EventStatus.PENDING
    world.shop.update(
        1001,
        AFTER,
        fulfillments=[short, shipped(2, [(2, 1)], "CANCELLED", updated=AFTER)],
    )

    world.run(AFTER + MINUTE)

    statuses = world.statuses()
    assert statuses[fulfillment_key(1)] is EventStatus.FAILED
    assert statuses[fulfillment_key(2)] is EventStatus.SKIPPED
    assert statuses[fulfillment_key(2, "CANCELLED")] is EventStatus.SKIPPED
    (draft,) = world.erpnext.of("Delivery Note")
    assert draft["shopify_fulfillment_id"] == "1"


def test_a_short_fulfillment_settled_by_hand_then_cancelled_is_delivered(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.shortages.add(item(1))
    world.run()
    hand_made = hand_made_note()
    world.erpnext.docs["Delivery Note"].append(hand_made)
    world.shop.update(
        1001, AFTER, fulfillments=[shipped(1, [(1, 2)], "CANCELLED", updated=AFTER)]
    )

    result = world.run(AFTER + MINUTE)

    assert result.progressed == (ORDER_ID,)
    assert world.erpnext.of("Delivery Note") == [hand_made]
    statuses = world.statuses()
    assert statuses[fulfillment_key(1)] is EventStatus.APPLIED
    assert statuses[fulfillment_key(1, "CANCELLED")] is EventStatus.APPLIED
    delivered = order_record(world.store, ORDER_ID)[-2]
    assert delivered.action == "delivered"
    assert delivered.detail["delivery note"] == "DN-HAND"
    assert delivered.detail["made by hand"] is True
    assert delivered.detail["deleted draft"] == "DN-0001"
    noted = order_record(world.store, ORDER_ID)[-1]
    assert noted.detail["delivery notes left"] == ["DN-HAND"]
    assert open_problems(world.store) == []


def test_a_hand_made_draft_after_a_shortfall_replaces_it_with_a_failure(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.shortages.add(item(1))
    world.run()
    world.erpnext.docs["Delivery Note"].append(hand_made_note(docstatus=0))

    result = world.run(AFTER)

    assert result.failed == (ORDER_ID,)
    (problem,) = open_problems(world.store)
    assert problem.kind is ProblemKind.ORDER_DELIVERY_FAILED
    assert problem.details["Reason"] == (
        "Delivery Notes DN-0001, DN-HAND already carry this fulfillment"
    )
    shortfall = get_problem(world.store, ProblemKind.ORDER_STOCK_SHORTFALL, ORDER_ID)
    assert shortfall is not None
    assert shortfall.resolved_at is not None


def test_a_refused_delivery_note_fails_only_the_fulfillment(world: World) -> None:
    world.bind(1)
    world.place(
        1001,
        DOMESTIC,
        transactions=[sale_event(1)],
        fulfillments=[shipped(1, [(1, 2)])],
    )
    world.erpnext.refusals["Delivery Note"] = 1

    result = world.run()

    assert result.failed == (ORDER_ID,)
    assert len(world.erpnext.submitted("Payment Entry")) == 1
    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert problem.details["Reason"] == (
        "ERPNext refused the Delivery Note (417 ValidationError)"
    )
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []

    world.run(AFTER)

    assert len(world.erpnext.submitted("Delivery Note")) == 1
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []


def test_a_delivery_note_submit_refused_for_another_reason_is_emailed_at_once(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.submit_refusals["Delivery Note"] = 1

    result = world.run()

    assert result.failed == (ORDER_ID,)
    (draft,) = world.erpnext.of("Delivery Note")
    assert draft["docstatus"] == 0
    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert problem.details["Reason"] == (
        "ERPNext refused the Delivery Note (417 ValidationError)"
    )
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []
    assert count_unsent_emails(world.store, ORDERS, SETTLED) == 1
    assert_emailed(
        problem,
        {
            "Event key": fulfillment_key(1),
            "Shopify fulfillment ID": "1",
            "Delivery Note": str(draft["name"]),
            "Sales Order": "SO-0001",
            "Warehouse": WAREHOUSE,
        },
    )


def test_a_delivery_note_submit_committed_unanswered_is_delivered_next_pass(
    world: World,
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.lost_submits["Delivery Note"] = 1

    first = world.run()

    assert first == BookingPass(unsettled=(ORDER_ID,))
    assert world.statuses()[fulfillment_key(1)] is EventStatus.PENDING

    world.erpnext.commit_late()
    result = world.run(AFTER)

    assert result.progressed == (ORDER_ID,)
    (note,) = world.erpnext.submitted("Delivery Note")
    assert world.erpnext.of("Delivery Note") == [note]
    assert world.erpnext.writes.count(("submit", "Delivery Note")) == 1
    assert world.statuses()[fulfillment_key(1)] is EventStatus.APPLIED
    assert open_problems(world.store) == []
    last = order_record(world.store, ORDER_ID)[-1]
    assert last.action == "delivered"
    assert last.detail["delivery note"] == note["name"]


def test_a_lost_delivery_note_insert_is_left_to_the_next_pass(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.lost["Delivery Note"] = 1

    first = world.run()

    assert first == BookingPass(unsettled=(ORDER_ID,))
    assert world.statuses()[fulfillment_key(1)] is EventStatus.PENDING

    world.run(AFTER)

    assert len(world.erpnext.submitted("Delivery Note")) == 1


def test_a_server_error_on_a_delivery_read_ends_the_pass(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.run()
    world.shop.update(1001, AFTER, fulfillments=[shipped(1, [(1, 2)], at=AFTER)])
    poll_orders(
        world.store,
        world.shopify_client,
        world.erpnext_client,
        world.config,
        order_settings(world.store),
        AFTER,
    )

    def down(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/resource/Delivery"):
            return httpx.Response(503, json={})
        return world.erpnext(request)

    erpnext = ErpNextClient.from_config(
        world.config,
        httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(down)),
        sleep=lambda _: None,
    )
    result = book_orders(
        world.store,
        erpnext,
        world.config,
        order_settings(world.store),
        AFTER,
        HELSINKI,
        bool,
        lambda _order_id: 0,
    )

    assert result == BookingPass(unsettled=(ORDER_ID,), ended=True)
    assert world.statuses()[fulfillment_key(1)] is EventStatus.PENDING
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []


def test_dry_run_records_what_it_would_deliver(tmp_path: Path) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])

    world.run()

    assert world.erpnext.writes == []
    assert world.actions() == ["classified", "would book", "would deliver"]
    detail = order_record(world.store, ORDER_ID)[-1].detail
    assert detail["lines"] == [[item(1), 2]]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    world.store.close()


def test_dry_run_records_what_it_would_cancel(tmp_path: Path) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.run()
    cancel_first(world)

    world.run(AFTER + MINUTE)

    assert world.erpnext.writes == []
    assert world.actions()[-2:] == ["would deliver", "would cancel"]
    assert world.statuses()[fulfillment_key(1, "CANCELLED")] is EventStatus.APPLIED
    world.store.close()


@pytest.mark.parametrize(("first", "again"), [(2, 2), (1, 2)])
def test_dry_run_delivers_a_refulfillment_of_a_cancelled_fulfillment(
    tmp_path: Path, first: int, again: int
) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, first)])])
    world.run()
    world.shop.update(
        1001,
        AFTER,
        fulfillments=[
            shipped(1, [(1, first)], "CANCELLED", updated=AFTER),
            shipped(2, [(1, again)], at=AFTER),
        ],
    )

    world.run(AFTER + MINUTE)

    assert world.erpnext.writes == []
    assert world.actions()[-2:] == ["would cancel", "would deliver"]
    delivered = order_record(world.store, ORDER_ID)[-1].detail
    assert delivered["event"] == fulfillment_key(2)
    assert delivered["lines"] == [[item(1), again]]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    world.store.close()


def test_dry_run_blocks_a_fulfillment_beyond_the_placed_quantity(
    tmp_path: Path,
) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 3)])])

    world.run()

    assert world.actions() == ["classified", "would book", "would block"]
    assert order_record(world.store, ORDER_ID)[-1].detail["reasons"] == [
        f"Item {item(1)}: 3 fulfilled, 2 left to deliver on the order's Sales Order"
    ]
    world.store.close()


def test_dry_run_counts_what_earlier_fulfillments_would_deliver(
    tmp_path: Path,
) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.place(
        1001,
        DOMESTIC,
        fulfillments=[
            shipped(1, [(1, 1)]),
            shipped(2, [(1, 1)], at=FULFILLED + MINUTE),
            shipped(3, [(1, 1)], at=FULFILLED + 2 * MINUTE),
        ],
    )

    world.run()

    assert world.actions() == [
        "classified",
        "would book",
        "would deliver",
        "would deliver",
        "would block",
    ]
    assert order_record(world.store, ORDER_ID)[-1].detail["reasons"] == [
        f"Item {item(1)}: 1 fulfilled, 0 left to deliver on the order's Sales Order"
    ]
    world.store.close()


def test_dry_run_records_a_blocked_fulfillment_once(tmp_path: Path) -> None:
    world = World(tmp_path / "connector.sqlite3", OrderMode.DRY_RUN)
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(7, 1)])])

    world.run()
    world.run(AFTER)

    assert world.actions() == ["classified", "would book", "would block"]
    assert open_problems(world.store) == []
    world.store.close()


def test_events_after_a_skipped_placement_are_skipped_quietly(world: World) -> None:
    world.place(1001, DOMESTIC)
    world.run()
    (placement,) = order_events(world.store, ORDER_ID)
    with store_transaction(world.store):
        skip_event(world.store, ORDER_ID, placement, "booked by hand", AFTER, "alice")
    world.shop.update(
        1001,
        AFTER,
        transactions=[sale_event(1, AFTER)],
        fulfillments=[shipped(1, [(1, 2)], at=AFTER)],
    )

    result = world.run(AFTER + MINUTE)

    assert result == BookingPass(progressed=(ORDER_ID,))
    assert set(world.statuses().values()) == {EventStatus.SKIPPED}
    entries = order_record(world.store, ORDER_ID)[-2:]
    assert [(e.action, dict(e.detail)) for e in entries] == [
        ("skipped", {"event": key, "outcome": "the order's placement was skipped"})
        for key in ("gid://shopify/OrderTransaction/1#SUCCESS", fulfillment_key(1))
    ]
    assert open_problems(world.store) == []
    assert world.erpnext.of("Payment Entry") == []
    assert world.erpnext.of("Delivery Note") == []
    assert world.run(AFTER + 2 * MINUTE) == BookingPass()


# Refund booking switched on (step B2): not built yet


def test_refund_events_wait_not_built_while_payments_still_book(
    world: World,
) -> None:
    with store_transaction(world.store):
        set_refund_booking(world.store, CREATED)
    world.bind(1)
    refunded_at = CREATED + MINUTE
    returned = transaction(8, "REFUND", "SUCCESS", refunded_at, "-10.00")
    later_sale = sale_event(7, refunded_at + MINUTE, "5.00")
    world.shop.add(
        order_node(
            1001,
            created_at=CREATED,
            updated_at=refunded_at + MINUTE,
            cancelled_at=refunded_at,
            agreements=[
                agreement(1001, "ORDER", CREATED, DOMESTIC),
                agreement(
                    2,
                    "REFUND",
                    refunded_at,
                    [product_sale(1, -1, "-10.00", "RETURN")],
                    refund=9,
                ),
            ],
            transactions=[sale_event(1001), returned, later_sale],
            refunds=[refund(9, refunded_at, [returned])],
        )
    )

    world.run()
    world.run(SETTLED + MINUTE)

    waiting = [
        "gid://shopify/RefundAgreement/2",
        "gid://shopify/OrderTransaction/8#SUCCESS",
        "gid://shopify/Order/1001#CANCELLED",
    ]
    statuses = world.statuses()
    assert [statuses[key] for key in waiting] == [EventStatus.PENDING] * 3
    assert statuses["gid://shopify/OrderTransaction/7#SUCCESS"] is (
        EventStatus.APPLIED
    )
    assert len(world.erpnext.submitted("Payment Entry")) == 2
    assert len(world.erpnext.submitted("Sales Invoice")) == 1
    entries = [
        e.detail for e in order_record(world.store, ORDER_ID) if e.action == "waits"
    ]
    assert entries == [{"event": key, "outcome": "not built"} for key in waiting]
    assert open_problems(world.store) == []
