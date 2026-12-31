import html
import json
import logging
import time
from collections.abc import Callable, Collection, Iterator, Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import erpnext_documents
import httpx
import pytest
from erpnext_documents import TIME_ZONE, FakeDocuments
from helpers import (
    ERPNEXT_URL,
    SHOP_DOMAIN,
    FakeWorker,
    make_config,
    make_orders_config,
)
from order_fixtures import (
    CUSTOMER_FIRST_NAME,
    CUSTOMER_LAST_NAME,
    FakeOrderShop,
    Node,
    agreement,
    fulfillment,
    line_item,
    order_gid,
    order_node,
    other_sale,
    product_sale,
    refund,
    shipping_sale,
    taxed_sale,
    transaction,
)
from refund_fixtures import REFUND_FIXTURES, RefundFixture

from shopify_erpnext_connector.api import ENVIRONMENT_HEADER, ApiServer
from shopify_erpnext_connector.booking import (
    ADDRESS_LINE_LENGTH,
    ADDRESS_TITLE_LENGTH,
    CUSTOMER_NAME_LENGTH,
    FRAPPE_DATA_LENGTH,
    HALTED_ON_CONTEXT,
    PAID_BEFORE_EDIT,
    UNANSWERED_ALERT_AFTER,
    BookBuilds,
    BookingBlocked,
    BookingPass,
    Builds,
    InvoiceRow,
    Parties,
    Placement,
    RefundUnbookable,
    Shipment,
    TaxRow,
    Totals,
    address_body,
    book_orders,
    credit_note_key,
    document_key,
    plan_credit_note,
    plan_placement,
    read_buyer,
    sales_invoice_body,
    sales_order_body,
    split_rate,
    totals_match,
)
from shopify_erpnext_connector.closing import close_finished_orders
from shopify_erpnext_connector.config import (
    ApiConfig,
    Config,
    Environment,
    OrdersConfig,
    Secret,
)
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
    ErpNextError,
    ErpNextHTTPError,
    ErpNextTransportError,
)
from shopify_erpnext_connector.intake import (
    EventStatus,
    append_record,
    is_order_change,
    order_events,
    order_record,
    poll_orders,
    stored_order,
)
from shopify_erpnext_connector.notify import render_body
from shopify_erpnext_connector.order_actions import (
    accept_order,
    skip_event,
    switch_refund_booking_off,
)
from shopify_erpnext_connector.order_report import (
    Difference,
    OrderReport,
    order_report,
)
from shopify_erpnext_connector.problems import (
    COVERED_BY_CONTEXT,
    UNCOVERED_CONTEXT,
    Problem,
    ProblemKind,
    StoredProblem,
    count_unsent_emails,
    get_problem,
    open_problems,
)
from shopify_erpnext_connector.reconcile import reconcile_orders, standing_documents
from shopify_erpnext_connector.shopify import ShopifyClient
from shopify_erpnext_connector.store import (
    OrderMode,
    open_store,
    order_settings,
    set_order_mode,
    set_refund_booking,
    utc_timestamp,
)
from shopify_erpnext_connector.store import transaction as store_transaction

CREATED = datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
ORDERS = make_orders_config()
WAREHOUSE = "Stores - TEST"
OPERATOR_TOKEN = "test-operator-token"
# Kept apart from its value so the fixture check's header pattern stays meaningful.
AUTH_HEADER = "Authorization"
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


# A free line next to a priced one, 15.94 and 4.06 VAT.
FREE_AND_PRICED = [product_sale(1, 1, "0.00"), taxed_sale(2, 1, "20.00", "4.06")]
# The price ERPNext's price list gives an item.
PRICE_LIST_RATE = 135.19


def rates_of(body: Document) -> list[tuple[object, object]]:
    """Each row's rate and price list rate, None where it has none."""
    return [(row["rate"], row.get("price_list_rate")) for row in _items(body)]


def test_only_a_zero_rate_row_carries_a_zero_price_list_rate() -> None:
    placement = plan(FREE_AND_PRICED)
    parties = Parties("Testi Asiakas", None, None, None)

    order = sales_order_body(placement, parties, POSTING_DATE, ORDERS, WAREHOUSE)
    invoice = sales_invoice_body(
        placement, parties, POSTING_DATE, ORDERS, "SO-0001", ["SOI-1", "SOI-2"]
    )

    # Without a zero price list rate ERPNext replaces a zero rate with the
    # item's price; a priced row is left for ERPNext to fill.
    assert rates_of(order) == rates_of(invoice) == [(0.0, 0), (15.94, None)]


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

    def __init__(
        self, path: Path, mode: OrderMode = OrderMode.ON, cutover: datetime = CUTOVER
    ) -> None:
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
            set_order_mode(self.store, mode, cutover)

    def bind(
        self, n: int, *, is_sales_item: int = 1, price_list_rate: float | None = None
    ) -> None:
        self.store.execute(
            "INSERT INTO bindings (variant_id, inventory_item_id, item_code,"
            " bound_at) VALUES (?, ?, ?, ?)",
            (variant(n), f"gid://shopify/InventoryItem/{n}", item(n), "x"),
        )
        self.erpnext.add_item(
            item(n), is_sales_item=is_sales_item, price_list_rate=price_list_rate
        )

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
        builds: BookBuilds | None = None,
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
            builds,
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


def test_a_free_line_of_a_priced_item_is_booked_and_delivered_at_zero(
    world: World,
) -> None:
    world.bind(1, price_list_rate=PRICE_LIST_RATE)
    world.place(
        1001,
        [product_sale(1, 1, "0.00")],
        transactions=[sale_event(1, amount="0.00")],
        fulfillments=[shipped(1, [(1, 1)])],
    )

    result = world.run()

    assert result == BookingPass(progressed=(ORDER_ID,))
    (order,) = world.erpnext.submitted("Sales Order")
    (invoice,) = world.erpnext.submitted("Sales Invoice")
    (note,) = world.erpnext.submitted("Delivery Note")
    assert order["grand_total"] == invoice["grand_total"] == 0.0
    assert rates_of(order) == rates_of(invoice) == rates_of(note) == [(0.0, 0)]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_a_free_line_beside_a_priced_one_keeps_both_rates(world: World) -> None:
    world.bind(1, price_list_rate=PRICE_LIST_RATE)
    world.bind(2, price_list_rate=PRICE_LIST_RATE)
    world.place(
        1001,
        FREE_AND_PRICED,
        transactions=[sale_event(1, amount="20.00")],
        fulfillments=[shipped(1, [(1, 1), (2, 1)])],
    )

    world.run()

    (order,) = world.erpnext.submitted("Sales Order")
    (invoice,) = world.erpnext.submitted("Sales Invoice")
    (note,) = world.erpnext.submitted("Delivery Note")
    assert order["grand_total"] == invoice["grand_total"] == 20.0
    # The priced row's price list rate is the one ERPNext filled in.
    expected = [(0.0, 0), (15.94, PRICE_LIST_RATE)]
    assert rates_of(order) == rates_of(invoice) == rates_of(note) == expected
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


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


def test_a_refusals_full_text_is_shown_only_by_the_order_route(
    world: World,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    text = "ValidationError: Testi Asiakas is disabled\nRow 1"
    monkeypatch.setitem(erpnext_documents._VALIDATION_BODY, "exception", text)
    world.bind(1)
    world.place(1001, DOMESTIC)
    world.erpnext.refusals["Sales Order"] = 1
    world.run()
    config = replace(
        world.config,
        store_path=tmp_path / "connector.sqlite3",
        api=ApiConfig(port=0),
        secrets=replace(
            world.config.secrets, operator_tokens={"alice": Secret(OPERATOR_TOKEN)}
        ),
    )
    server = ApiServer(
        config, FakeWorker(), world.erpnext_client, clock=lambda: SETTLED
    )
    server.start()
    try:
        response = httpx.get(
            f"http://127.0.0.1:{server.port}/order",
            params={"order": ORDER_ID},
            headers={
                AUTH_HEADER: f"Bearer {OPERATOR_TOKEN}",
                ENVIRONMENT_HEADER: config.environment,
            },
        )
    finally:
        server.close()

    body = response.json()
    (message,) = body.pop("messages")
    (event,) = (e for e in body["events"] if e["status"] == "failed")
    assert message == {
        "recorded_at": utc_timestamp(SETTLED),
        "first_recorded_at": utc_timestamp(SETTLED),
        "count": 1,
        "event": event["key"],
        # Frappe's `_server_messages`, "[]" from the fake, follows the exception.
        "message": f"{text}\n[]",
    }
    assert "Testi Asiakas" not in json.dumps(body)
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert "Testi Asiakas" not in render_body(problem, Environment.PRODUCTION)
    assert "Testi Asiakas" not in caplog.text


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


def test_a_shortfall_shows_the_cover_found_at_each_retry(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.shortages.add(item(1))
    asked: list[tuple[str, str, dict[str, Decimal]]] = []
    answers = [{COVERED_BY_CONTEXT: "WO-0001"}, {UNCOVERED_CONTEXT: f"{item(1)}: 1"}]

    def cover(shipment: Shipment) -> Builds:
        asked.append((shipment.event, shipment.sales_order, shipment.delivered))
        return Builds(answers[len(asked) - 1])

    world.run(builds=cover)
    (covered,) = world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL)
    world.run(AFTER, builds=cover)
    (uncovered,) = world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL)

    sales_order, _ = world.booked()
    assert asked == [(fulfillment_key(1), sales_order, {item(1): Decimal(2)})] * 2
    assert covered.details[COVERED_BY_CONTEXT] == "WO-0001"
    assert UNCOVERED_CONTEXT not in covered.details
    assert_emailed(uncovered, {UNCOVERED_CONTEXT: f"{item(1)}: 1"})
    assert COVERED_BY_CONTEXT not in uncovered.details
    assert uncovered.fingerprint == covered.fingerprint


@pytest.mark.parametrize(
    "outage",
    [
        ErpNextTransportError("connection refused"),
        ErpNextHTTPError("bad gateway", 502, None),
    ],
)
def test_an_outage_checking_a_shortfalls_cover_ends_the_pass(
    world: World, outage: ErpNextError
) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.shortages.add(item(1))

    def cover(_shipment: Shipment) -> Builds:
        raise outage

    result = world.run(builds=cover)

    assert result.unsettled == (ORDER_ID,)
    assert result.ended
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []
    assert sorted(world.statuses().values()) == sorted(
        [EventStatus.APPLIED, EventStatus.PENDING]
    )


def test_a_cover_check_unanswered_too_often_is_reported(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.shortages.add(item(1))

    def cover(_shipment: Shipment) -> Builds:
        raise ErpNextTransportError("connection refused")

    world.run(unanswered=UNANSWERED_ALERT_AFTER - 1, builds=cover)

    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    (note,) = world.erpnext.of("Delivery Note")
    assert problem.details["Reason"].startswith(
        "ERPNext gave no answer for the builds of the stock the Delivery"
        f" Note {note['name']} lacks"
    )
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []


def test_without_a_cover_a_shortfall_shows_none(world: World) -> None:
    world.bind(1)
    world.place(1001, DOMESTIC, fulfillments=[shipped(1, [(1, 2)])])
    world.erpnext.shortages.add(item(1))

    world.run()

    (problem,) = world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL)
    assert {COVERED_BY_CONTEXT, UNCOVERED_CONTEXT}.isdisjoint(problem.details)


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
        "Shopify line item 7 is not on the order's Sales Order: neither its"
        " placement nor an edit the connector booked adds it"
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


# Refund booking switched on (step B2): credit notes and refund payments

REFUNDED = SETTLED + MINUTE
CENT = Decimal("0.01")
ONE_UNIT = [
    {**taxed_sale(1, -1, "-18.00", "-3.65"), "actionType": "RETURN"},
]


def returned(sale: Node) -> Node:
    return {**sale, "actionType": "RETURN"}


def adjustment(n: int, amount: str) -> Node:
    return returned(other_sale(n, "ADJUSTMENT", amount))


def refund_event(
    n: int, at: datetime = REFUNDED, amount: str = "18.00", status: str = "SUCCESS"
) -> Node:
    node = transaction(n, "REFUND", status, at, amount)
    node["gateway"] = "shopify_payments"
    return node


class Refunds:
    """Order 1001 placed with `sales`, paid in full unless not `paid`, with
    refund booking on; refunds, edits and cancellations are added to it, and
    each change is read at the time it names. Its items take
    `price_list_rate` in ERPNext."""

    def __init__(
        self,
        world: World,
        *,
        paid: bool = True,
        sales: list[Node] = DOMESTIC,
        price_list_rate: float | None = None,
    ) -> None:
        self.world = world
        self.agreements: list[Node] = [agreement(1001, "ORDER", CREATED, sales)]
        total = sum((_shop_amount(sale["totalAmount"]) for sale in sales), Decimal(0))
        self.transactions: list[Node] = (
            [sale_event(1, amount=str(total))] if paid else []
        )
        self.refunds: list[Node] = []
        self.fulfillments: list[Node] = []
        self.line_items: list[Node] | None = None
        self.cancelled_at: datetime | None = None
        self.country = "FI"
        with store_transaction(world.store):
            set_refund_booking(world.store, CUTOVER)
        world.bind(1, price_list_rate=price_list_rate)
        world.bind(2, price_list_rate=price_list_rate)
        self.read(CREATED)

    def read(self, at: datetime) -> None:
        self.world.shop.add(
            order_node(
                1001,
                created_at=CREATED,
                updated_at=at,
                cancelled_at=self.cancelled_at,
                agreements=self.agreements,
                transactions=self.transactions,
                fulfillments=self.fulfillments,
                refunds=self.refunds,
                line_items=self.line_items,
                country=self.country,
            )
        )

    def add_refund(
        self,
        n: int,
        at: datetime,
        agreements: list[list[Node]],
        payments: list[Node],
    ) -> None:
        """Refund `n` at `at`: one agreement per list of sales, each naming
        it, and its refund payments."""
        for index, sales in enumerate(agreements):
            self.agreements.append(
                agreement(100 * n + index, "REFUND", at, sales, refund=n)
            )
        self.transactions += payments
        self.refunds.append(refund(n, at, payments))
        self.read(at)


def assert_balanced(world: World) -> None:
    """The order's invoices less its credit notes equal its agreements'
    sales, and its payments its stored net payment, within a cent per
    agreement."""
    node = world.shop.orders[order_gid(1001)]
    agreements = node["agreements"]
    assert isinstance(agreements, list)
    sales = sum(
        (
            Decimal(sale["totalAmount"]["shopMoney"]["amount"])
            for placed in agreements
            for sale in placed["sales"]
        ),
        Decimal(0),
    )
    invoiced = sum(
        (
            Decimal(str(invoice["grand_total"]))
            for invoice in world.erpnext.submitted("Sales Invoice")
        ),
        Decimal(0),
    )
    paid = sum(
        (
            Decimal(str(p["paid_amount"]))
            * (1 if p["payment_type"] == "Receive" else -1)
            for p in world.erpnext.submitted("Payment Entry")
        ),
        Decimal(0),
    )
    order = stored_order(world.store, ORDER_ID)
    assert order is not None and order.net_payment is not None
    tolerance = CENT * len(agreements)
    assert abs(invoiced - sales) <= tolerance, (invoiced, sales)
    assert abs(paid - order.net_payment) <= tolerance, (paid, order.net_payment)


def credit_notes(world: World) -> list[Document]:
    return [i for i in world.erpnext.submitted("Sales Invoice") if i.get("is_return")]


def refund_payments(world: World) -> list[Document]:
    return [
        p
        for p in world.erpnext.submitted("Payment Entry")
        if p["payment_type"] == "Pay"
    ]


def allocated(payment: Document) -> list[object]:
    references = payment["references"]
    assert isinstance(references, list)
    return [reference["allocated_amount"] for reference in references]


def _strings(value: object) -> list[str]:
    assert isinstance(value, list)
    return [str(item) for item in value]


def taxes_of(doc: Document) -> list[tuple[object, object]]:
    rows = doc["taxes"]
    assert isinstance(rows, list)
    return [(row["account_head"], row["tax_amount"]) for row in rows]


def test_a_refund_of_one_line_books_a_credit_note_and_a_refund_payment(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])

    result = world.run(REFUNDED + MINUTE)

    assert result == BookingPass(progressed=(ORDER_ID,))
    invoice, credit_note = world.erpnext.submitted("Sales Invoice")
    assert credit_note["is_return"] == 1
    assert credit_note["return_against"] == invoice["name"]
    # The returned unit is the invoice's row at 14.35, linked to it.
    (row,) = _items(credit_note)
    original = _items(invoice)[1]
    assert (row["item_code"], row["qty"], row["rate"]) == (item(1), -1, 14.35)
    assert row["sales_invoice_item"] == original["name"]
    assert row["so_detail"] == original["so_detail"]
    assert taxes_of(credit_note) == [("VAT FI - EX", -3.65)]
    assert credit_note["grand_total"] == -18.0
    assert credit_note[CONNECTOR_KEY_FIELD] == document_key(
        "gid://shopify/RefundAgreement/900", "Credit Note"
    )
    (payment,) = refund_payments(world)
    assert payment["paid_from"] == "Shopify Payments - EX"
    assert payment["paid_to"] == "Debtors - EX"
    assert payment["paid_amount"] == 18.0
    assert payment["references"] == [
        {
            "reference_doctype": "Sales Invoice",
            "reference_name": credit_note["name"],
            "allocated_amount": -18.0,
        }
    ]
    assert credit_note["outstanding_amount"] == 0
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert world.actions()[-2:] == ["credited", "refunded"]
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_credit_note_takes_the_vat_account_of_the_invoice(world: World) -> None:
    order = Refunds(world)
    world.run()
    # The buyer moves to Sweden after the order was invoiced in Finland.
    order.country = "SE"
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])

    world.run(REFUNDED + MINUTE)

    (credit_note,) = credit_notes(world)
    assert taxes_of(credit_note) == [("VAT FI - EX", -3.65)]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert_balanced(world)


def test_a_returned_free_line_is_credited_at_zero(world: World) -> None:
    order = Refunds(world, sales=FREE_AND_PRICED, price_list_rate=PRICE_LIST_RATE)
    world.run()
    back = [
        returned(product_sale(1, -1, "0.00")),
        returned(taxed_sale(2, -1, "-20.00", "-4.06")),
    ]
    order.add_refund(9, REFUNDED, [back], [refund_event(8, amount="20.00")])

    world.run(REFUNDED + MINUTE)

    invoice, credit_note = world.erpnext.submitted("Sales Invoice")
    rows = _items(credit_note)
    assert [(row["item_code"], row["qty"]) for row in rows] == [
        (item(1), -1),
        (item(2), -1),
    ]
    assert [row["sales_invoice_item"] for row in rows] == [
        row["name"] for row in _items(invoice)
    ]
    assert rates_of(credit_note) == [(0.0, 0), (15.94, PRICE_LIST_RATE)]
    assert credit_note["grand_total"] == -20.0
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_return_of_only_a_free_line_credits_it_at_zero(world: World) -> None:
    order = Refunds(world, sales=FREE_AND_PRICED, price_list_rate=PRICE_LIST_RATE)
    world.run()
    back = [returned(product_sale(1, -1, "0.00"))]
    order.add_refund(9, REFUNDED, [back], [])

    world.run(REFUNDED + MINUTE)

    _, credit_note = world.erpnext.submitted("Sales Invoice")
    (row,) = _items(credit_note)
    assert (row["item_code"], row["qty"]) == (item(1), -1)
    assert rates_of(credit_note) == [(0.0, 0)]
    assert credit_note["grand_total"] == 0.0
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def pair(lines: list[Node], cash: str) -> list[list[Node]]:
    """A Shopify Payments refund's two agreements: the returned lines with a
    positive adjustment cancelling them, then the cash as a negative one."""
    returned_total = sum(
        (_shop_amount(sale["totalAmount"]) for sale in lines), Decimal(0)
    )
    return [
        [*lines, adjustment(1, f"{-returned_total:.2f}")],
        [adjustment(2, f"-{cash}")],
    ]


def _shop_amount(money: object) -> Decimal:
    assert isinstance(money, dict)
    return Decimal(money["shopMoney"]["amount"])


EVERYTHING = [
    returned(taxed_sale(1, -2, "-36.00", "-7.31")),
    returned(shipping_sale(1, "-10.00", "-2.03")),
]


def test_a_shopify_payments_pair_books_one_credit_note_once_its_cash_is_final(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    first, second = pair(ONE_UNIT, "18.50")
    pending = refund_event(8, amount="18.50", status="PENDING")
    order.add_refund(9, REFUNDED, [first], [pending])

    world.run(REFUNDED + MINUTE)

    assert credit_notes(world) == []
    assert world.statuses()["gid://shopify/RefundAgreement/900"] is (
        EventStatus.PENDING
    )
    # A day later the cash agreement appears, carrying the refund's time.
    later = REFUNDED + timedelta(hours=24)
    order.agreements.append(agreement(901, "REFUND", REFUNDED, second, refund=9))
    succeeded = refund_event(8, amount="18.50")
    order.transactions[-1] = succeeded
    order.refunds[-1] = refund(9, REFUNDED, [succeeded])
    order.read(later)

    world.run(later + MINUTE)

    (credit_note,) = credit_notes(world)
    assert credit_note["grand_total"] == -18.5
    assert [(r["item_code"], r["qty"], r["rate"]) for r in _items(credit_note)] == [
        (item(1), -1, 14.35),
        ("ADJUSTMENT", -1, 0.5),
    ]
    assert _items(credit_note)[1]["income_account"] == "Sales - EX"
    (payment,) = refund_payments(world)
    assert allocated(payment) == [-18.5]
    assert credit_note["outstanding_amount"] == 0
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_pair_whose_lines_agreement_does_not_net_to_zero_is_credited_whole(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    # On foreign-presentment orders the first agreement nets to cents.
    first = [*ONE_UNIT, adjustment(1, "18.50")]
    second = [adjustment(2, "-18.50")]
    order.add_refund(9, REFUNDED, [first, second], [refund_event(8, amount="18.50")])

    world.run(REFUNDED + MINUTE)

    (credit_note,) = credit_notes(world)
    assert credit_note["grand_total"] == -18.5
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_cash_above_the_returned_lines_adds_an_adjustment_row(world: World) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(
        9, REFUNDED, pair(ONE_UNIT, "19.83"), [refund_event(8, amount="19.83")]
    )

    world.run(REFUNDED + MINUTE)

    (credit_note,) = credit_notes(world)
    adjustment_row = _items(credit_note)[-1]
    assert (adjustment_row["item_code"], adjustment_row["qty"]) == ("ADJUSTMENT", -1)
    assert adjustment_row["rate"] == 1.83
    assert "discount_amount" not in credit_note
    assert credit_note["grand_total"] == -19.83
    assert_balanced(world)


def test_cash_below_the_returned_lines_is_a_discount_on_the_credit_note(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(
        9, REFUNDED, pair(EVERYTHING, "42.63"), [refund_event(8, amount="42.63")]
    )

    world.run(REFUNDED + MINUTE)

    (credit_note,) = credit_notes(world)
    assert credit_note["discount_amount"] == -3.37
    assert [r["item_code"] for r in _items(credit_note)] == [
        item(1),
        item(1),
        "SHIPPING",
    ]
    assert credit_note["grand_total"] == -42.63
    (payment,) = refund_payments(world)
    assert allocated(payment) == [-42.63]
    assert_balanced(world)


def test_a_shipping_refund_is_a_shipping_item_row_with_its_tax(world: World) -> None:
    order = Refunds(world)
    world.run()
    shipping = returned(shipping_sale(1, "-10.00", "-2.03"))
    order.add_refund(9, REFUNDED, [[shipping]], [refund_event(8, amount="10.00")])

    world.run(REFUNDED + MINUTE)

    (credit_note,) = credit_notes(world)
    (row,) = _items(credit_note)
    assert (row["item_code"], row["qty"], row["rate"]) == ("SHIPPING", -1, 7.97)
    assert row["income_account"] == "Shipping Income - EX"
    assert "sales_invoice_item" not in row
    assert taxes_of(credit_note) == [("VAT FI - EX", -2.03)]
    assert_balanced(world)


def test_an_amount_only_refund_is_an_adjustment_item_row(world: World) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(
        9, REFUNDED, [[adjustment(1, "-5.00")]], [refund_event(8, amount="5.00")]
    )

    world.run(REFUNDED + MINUTE)

    (credit_note,) = credit_notes(world)
    (row,) = _items(credit_note)
    assert (row["item_code"], row["qty"], row["rate"]) == ("ADJUSTMENT", -1, 5.0)
    assert credit_note["taxes"] == []
    assert_balanced(world)


EDITED = REFUNDED


def test_an_edit_lowering_a_quantity_of_an_unpaid_order_lowers_its_invoice(
    world: World,
) -> None:
    order = Refunds(world, paid=False)
    world.run()
    order.agreements.append(agreement(500, "ORDER_EDIT", EDITED, ONE_UNIT))
    order.refunds.append(refund(5, EDITED, []))
    order.read(EDITED)

    world.run(EDITED + MINUTE)

    invoice, credit_note = world.erpnext.submitted("Sales Invoice")
    assert credit_note["update_outstanding_for_self"] == 0
    assert credit_note["grand_total"] == -18.0
    assert taxes_of(credit_note) == [("VAT FI - EX", -3.65)]
    assert invoice["outstanding_amount"] == 28.0
    assert credit_note[CONNECTOR_KEY_FIELD] == document_key(
        "gid://shopify/OrderEditAgreement/500", "Credit Note"
    )
    entry = order_record(world.store, ORDER_ID)[-1]
    assert entry.action == "credited"
    assert entry.detail["returned units"] == [[item(1), 1]]
    # The billed Sales Order keeps the unit until it is closed.
    (sales_order,) = world.erpnext.submitted("Sales Order")
    assert [row["qty"] for row in _items(sales_order)] == [1, 1]
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_an_edit_on_a_paid_order_and_its_refund_are_left_manual(world: World) -> None:
    order = Refunds(world)
    world.run()
    order.agreements.append(agreement(500, "ORDER_EDIT", EDITED, ONE_UNIT))
    order.refunds.append(refund(5, EDITED, []))
    order.read(EDITED)
    world.run(EDITED + MINUTE)
    order.add_refund(
        9,
        EDITED + MINUTE,
        [[adjustment(1, "-18.00")]],
        [refund_event(8, EDITED + MINUTE)],
    )

    world.run(EDITED + 2 * MINUTE)

    assert credit_notes(world) == []
    assert refund_payments(world) == []
    statuses = world.statuses()
    assert statuses["gid://shopify/OrderEditAgreement/500"] is EventStatus.MANUAL
    assert statuses["gid://shopify/RefundAgreement/900"] is EventStatus.MANUAL
    assert open_problems(world.store) == []


SHIPPING_SWAP = [
    returned(shipping_sale(1, "-10.00", "-2.03")),
    shipping_sale(2, "10.00", "2.03"),
]


def test_a_shipping_method_swapped_at_the_same_price_is_noted(world: World) -> None:
    order = Refunds(world)
    world.run()
    order.agreements.append(agreement(500, "ORDER_EDIT", EDITED, SHIPPING_SWAP))
    order.read(EDITED)

    world.run(EDITED + MINUTE)

    assert credit_notes(world) == []
    statuses = world.statuses()
    assert statuses["gid://shopify/OrderEditAgreement/500"] is EventStatus.APPLIED
    entry = order_record(world.store, ORDER_ID)[-1]
    assert entry.action == "noted"
    assert entry.detail["event"] == "gid://shopify/OrderEditAgreement/500"
    # A later refund of the order books as any other.
    order.add_refund(9, EDITED + MINUTE, [ONE_UNIT], [refund_event(8, EDITED + MINUTE)])

    world.run(EDITED + 2 * MINUTE)

    (credit_note,) = credit_notes(world)
    assert credit_note["grand_total"] == -18.0
    (payment,) = refund_payments(world)
    assert payment["paid_amount"] == 18.0
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_an_unpaid_cancellation_credits_every_line(world: World) -> None:
    order = Refunds(world, paid=False)
    world.run()
    order.cancelled_at = REFUNDED
    order.add_refund(9, REFUNDED, [EVERYTHING], [])

    world.run(REFUNDED + MINUTE)

    invoice, credit_note = world.erpnext.submitted("Sales Invoice")
    assert credit_note["grand_total"] == -46.0
    assert credit_note["update_outstanding_for_self"] == 0
    assert invoice["outstanding_amount"] == 0
    assert refund_payments(world) == []
    assert world.statuses()["gid://shopify/Order/1001#CANCELLED"] is (
        EventStatus.APPLIED
    )
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_cancellation_after_a_partial_refund_credits_only_the_rest(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])
    world.run(REFUNDED + MINUTE)
    cancelled = REFUNDED + 2 * MINUTE
    rest = [
        returned(taxed_sale(1, -1, "-18.00", "-3.66")),
        returned(shipping_sale(1, "-10.00", "-2.03")),
    ]
    order.cancelled_at = cancelled
    order.add_refund(10, cancelled, [rest], [refund_event(11, cancelled, "28.00")])

    world.run(cancelled + MINUTE)

    invoice, first, second = world.erpnext.submitted("Sales Invoice")
    first_row, second_row = _items(invoice)
    assert [r.get("sales_invoice_item") for r in _items(first)] == [second_row["name"]]
    assert [r.get("sales_invoice_item") for r in _items(second)] == [
        first_row["name"],
        None,
    ]
    assert second["grand_total"] == -28.0
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert_balanced(world)


def test_a_credit_note_submit_committed_unanswered_is_found_by_its_key(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    both_units = [returned(taxed_sale(1, -2, "-36.00", "-7.31"))]
    order.add_refund(9, REFUNDED, [both_units], [refund_event(8, amount="36.00")])
    world.erpnext.lost_submits["Sales Invoice"] = 1

    first = world.run(REFUNDED + MINUTE)

    assert first == BookingPass(unsettled=(ORDER_ID,))
    assert world.statuses()["gid://shopify/RefundAgreement/900"] is (
        EventStatus.PENDING
    )
    world.erpnext.commit_late()

    world.run(REFUNDED + 2 * MINUTE)

    (credit_note,) = credit_notes(world)
    assert world.erpnext.writes.count(("insert", "Sales Invoice")) == 2
    assert len(refund_payments(world)) == 1
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


SHIPPING_BACK = [returned(shipping_sale(1, "-10.00", "-2.03"))]


def test_a_waiting_refund_lets_sales_pass_and_holds_the_next_refund(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    pending = refund_event(8, status="PENDING")
    order.add_refund(9, REFUNDED, [ONE_UNIT], [pending])
    later = REFUNDED + MINUTE
    order.transactions.append(sale_event(20, later, "5.00"))
    order.add_refund(10, later, [SHIPPING_BACK], [refund_event(21, later, "10.00")])

    result = world.run(later + MINUTE)

    assert result == BookingPass(progressed=(ORDER_ID,))
    statuses = world.statuses()
    assert statuses["gid://shopify/OrderTransaction/20#SUCCESS"] is (
        EventStatus.APPLIED
    )
    assert [
        statuses[key]
        for key in (
            "gid://shopify/RefundAgreement/900",
            "gid://shopify/RefundAgreement/1000",
            "gid://shopify/OrderTransaction/21#SUCCESS",
        )
    ] == [EventStatus.PENDING] * 3
    assert credit_notes(world) == []
    waits = [
        e.detail for e in order_record(world.store, ORDER_ID) if e.action == "waits"
    ]
    assert waits == [
        {
            "event": "gid://shopify/RefundAgreement/900",
            "outcome": "waits for its refund's payments to be final",
        }
    ]

    succeeded = refund_event(8)
    order.transactions[order.transactions.index(pending)] = succeeded
    order.refunds[0] = refund(9, REFUNDED, [succeeded])
    order.read(later + 2 * MINUTE)
    world.run(later + 3 * MINUTE)

    first, second = credit_notes(world)
    assert (first["grand_total"], second["grand_total"]) == (-18.0, -10.0)
    assert len(refund_payments(world)) == 2
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def _cash_first(order: Refunds, cash: str) -> list[Node]:
    """Refund 9's lines agreement and its successful payment, read before
    its cash agreement; returns the cash agreement's sales."""
    first, second = pair(ONE_UNIT, cash)
    order.add_refund(9, REFUNDED, [first], [refund_event(8, amount=cash)])
    return second


def test_a_cash_agreement_after_its_credit_note_is_counted_in_it(world: World) -> None:
    order = Refunds(world)
    world.run()
    second = _cash_first(order, "18.50")
    world.run(REFUNDED + MINUTE)
    (credit_note,) = credit_notes(world)
    late = REFUNDED + timedelta(hours=24)
    order.agreements.append(agreement(901, "REFUND", REFUNDED, second, refund=9))
    order.read(late)

    world.run(late + MINUTE)

    assert credit_notes(world) == [credit_note]
    assert world.statuses()["gid://shopify/RefundAgreement/901"] is (
        EventStatus.APPLIED
    )
    entry = order_record(world.store, ORDER_ID)[-1]
    assert (entry.action, dict(entry.detail)) == (
        "noted",
        {
            "event": "gid://shopify/RefundAgreement/901",
            "outcome": f"counted in credit note {credit_note['name']}",
        },
    )
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_late_agreement_of_a_refund_credited_by_its_cash_is_counted(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    # On foreign-presentment orders the lines agreement nets to cents and
    # the agreements' sales do not sum to the cash paid back.
    first = [*ONE_UNIT, adjustment(1, "15.60")]
    order.add_refund(9, REFUNDED, [first], [refund_event(8, amount="18.50")])
    world.run(REFUNDED + MINUTE)
    (credit_note,) = credit_notes(world)
    assert credit_note["grand_total"] == -18.5
    late = REFUNDED + timedelta(hours=24)
    second = [adjustment(2, "-15.60")]
    order.agreements.append(agreement(901, "REFUND", REFUNDED, second, refund=9))
    order.read(late)

    world.run(late + MINUTE)

    assert credit_notes(world) == [credit_note]
    assert world.statuses()["gid://shopify/RefundAgreement/901"] is (
        EventStatus.APPLIED
    )
    entry = order_record(world.store, ORDER_ID)[-1]
    assert (entry.action, dict(entry.detail)) == (
        "noted",
        {
            "event": "gid://shopify/RefundAgreement/901",
            "outcome": f"counted in credit note {credit_note['name']}",
        },
    )
    # The order's later refunds book as any other.
    after = late + 2 * MINUTE
    order.add_refund(10, after, [SHIPPING_BACK], [refund_event(21, after, "10.00")])

    world.run(after + MINUTE)

    assert len(credit_notes(world)) == 2
    assert len(refund_payments(world)) == 2
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_a_lines_agreement_after_a_credit_note_of_its_cash_is_manual(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(
        9, REFUNDED, [[adjustment(2, "-18.00")]], [refund_event(8, amount="18.00")]
    )
    world.run(REFUNDED + MINUTE)
    (credit_note,) = credit_notes(world)
    late = REFUNDED + timedelta(hours=24)
    # The returned unit's VAT and units are not in the cash's credit note.
    lines = [*ONE_UNIT, adjustment(1, "18.00")]
    order.agreements.append(agreement(901, "REFUND", REFUNDED, lines, refund=9))
    order.read(late)

    world.run(late + MINUTE)

    assert credit_notes(world) == [credit_note]
    assert world.statuses()["gid://shopify/RefundAgreement/901"] is (EventStatus.MANUAL)
    entries = order_record(world.store, ORDER_ID)
    assert not any(
        e.action == "noted"
        and e.detail.get("event") == "gid://shopify/RefundAgreement/901"
        for e in entries
    )
    assert entries[-1].action == "manual"
    assert entries[-1].detail["events"] == ["gid://shopify/RefundAgreement/901"]
    assert open_problems(world.store) == []


def test_an_agreement_after_its_credit_note_counting_it_is_noted(
    world: World,
) -> None:
    # Without money moved the credit note totals what the agreements return.
    order = Refunds(world, paid=False)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [])
    world.run(REFUNDED + MINUTE)
    (credit_note,) = credit_notes(world)
    late = REFUNDED + timedelta(hours=24)
    order.agreements.append(
        agreement(901, "REFUND", REFUNDED, [adjustment(2, "0.00")], refund=9)
    )
    order.read(late)

    world.run(late + MINUTE)

    assert credit_notes(world) == [credit_note]
    assert world.statuses()["gid://shopify/RefundAgreement/901"] is (
        EventStatus.APPLIED
    )
    entry = order_record(world.store, ORDER_ID)[-1]
    assert (entry.action, dict(entry.detail)) == (
        "noted",
        {
            "event": "gid://shopify/RefundAgreement/901",
            "outcome": f"counted in credit note {credit_note['name']}",
        },
    )
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_an_agreement_after_its_credit_note_not_counting_it_is_manual(
    world: World,
) -> None:
    # Without money moved the credit note totals what the agreements return.
    order = Refunds(world, paid=False)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [])
    world.run(REFUNDED + MINUTE)
    late = REFUNDED + timedelta(hours=24)
    order.agreements.append(
        agreement(901, "REFUND", REFUNDED, [adjustment(2, "-20.00")], refund=9)
    )
    order.read(late)

    world.run(late + MINUTE)

    assert len(credit_notes(world)) == 1
    assert world.statuses()["gid://shopify/RefundAgreement/901"] is (EventStatus.MANUAL)
    entry = order_record(world.store, ORDER_ID)[-1]
    assert entry.action == "manual"
    assert entry.detail["events"] == ["gid://shopify/RefundAgreement/901"]
    assert open_problems(world.store) == []


def test_a_refund_not_bookable_within_48_hours_is_left_manual(world: World) -> None:
    order = Refunds(world)
    world.run()
    pending = refund_event(8, status="PENDING")
    order.add_refund(9, REFUNDED, [ONE_UNIT], [pending])
    recorded = REFUNDED + MINUTE
    world.run(recorded)
    later = REFUNDED + 2 * MINUTE
    order.add_refund(10, later, [SHIPPING_BACK], [refund_event(21, later, "10.00")])
    order.cancelled_at = later
    order.read(later)

    world.run(recorded + timedelta(hours=47, minutes=59))

    assert world.statuses()["gid://shopify/RefundAgreement/900"] is (
        EventStatus.PENDING
    )

    world.run(recorded + timedelta(hours=48))

    keys = [
        "gid://shopify/RefundAgreement/900",
        "gid://shopify/OrderTransaction/8#PENDING",
        "gid://shopify/RefundAgreement/1000",
        "gid://shopify/OrderTransaction/21#SUCCESS",
        "gid://shopify/Order/1001#CANCELLED",
    ]
    statuses = world.statuses()
    assert {key: statuses[key] for key in keys} == dict.fromkeys(
        keys, EventStatus.MANUAL
    )
    entry = order_record(world.store, ORDER_ID)[-1]
    assert entry.action == "manual"
    assert set(_strings(entry.detail["events"])) == set(keys)
    assert entry.detail["reasons"] == ["The refund could not be booked within 48 hours"]
    assert credit_notes(world) == []
    assert open_problems(world.store) == []
    # The order's later refunds are recorded manual from the start.
    after = recorded + timedelta(hours=49)
    order.add_refund(
        30, after, [[adjustment(3, "-1.00")]], [refund_event(31, after, "1.00")]
    )
    world.run(after + MINUTE)
    assert world.statuses()["gid://shopify/RefundAgreement/3000"] is (
        EventStatus.MANUAL
    )


def test_a_refused_credit_note_fails_while_a_later_sale_books(world: World) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])
    later = REFUNDED + MINUTE
    order.transactions.append(sale_event(20, later, "5.00"))
    order.read(later)
    world.erpnext.refusals["Sales Invoice"] = 1

    result = world.run(later + MINUTE)

    assert result == BookingPass(failed=(ORDER_ID,))
    statuses = world.statuses()
    assert statuses["gid://shopify/RefundAgreement/900"] is EventStatus.FAILED
    assert statuses["gid://shopify/OrderTransaction/8#SUCCESS"] is (EventStatus.PENDING)
    assert statuses["gid://shopify/OrderTransaction/20#SUCCESS"] is (
        EventStatus.APPLIED
    )
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert (
        problem.details["Reason"]
        == "ERPNext refused the Sales Invoice (417 ValidationError)"
    )

    world.run(later + 2 * MINUTE)

    assert len(credit_notes(world)) == 1
    assert len(refund_payments(world)) == 1
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    assert_balanced(world)


def test_a_credit_note_halt_holds_back_a_later_capture(world: World) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])
    later = REFUNDED + MINUTE
    capture = transaction(20, "CAPTURE", "SUCCESS", later, "5.00")
    capture["gateway"] = "shopify_payments"
    order.transactions.append(capture)
    order.read(later)
    world.erpnext.drops_key.add("Sales Invoice")

    result = world.run(later + MINUTE)

    assert result.failed == (ORDER_ID,)
    assert len(world.open_of(ProblemKind.ORDER_EVENT_HALTED)) == 1
    statuses = world.statuses()
    assert statuses["gid://shopify/RefundAgreement/900"] is EventStatus.FAILED
    assert statuses["gid://shopify/OrderTransaction/20#SUCCESS"] is (
        EventStatus.PENDING
    )
    assert len(world.erpnext.submitted("Payment Entry")) == 1


def test_a_refund_of_units_a_hand_made_return_took_back_fails(world: World) -> None:
    order = Refunds(world)
    world.run()
    (invoice,) = world.erpnext.submitted("Sales Invoice")
    # Item 1's two units are billed on two rows; the return takes both.
    world.erpnext.docs["Sales Invoice"].append(
        {
            "name": "SI-HAND",
            "docstatus": 1,
            "is_return": 1,
            "return_against": invoice["name"],
            "items": [
                {
                    "name": f"SII-HAND-{n}",
                    "item_code": item(1),
                    "qty": -1,
                    "rate": billed["rate"],
                    "sales_invoice_item": billed["name"],
                }
                for n, billed in enumerate(_items(invoice))
                if billed["item_code"] == item(1)
            ],
        }
    )
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])

    result = world.run(REFUNDED + MINUTE)

    assert result == BookingPass(failed=(ORDER_ID,))
    assert [i["name"] for i in credit_notes(world)] == ["SI-HAND"]
    assert refund_payments(world) == []
    assert world.statuses()["gid://shopify/RefundAgreement/900"] is (EventStatus.FAILED)
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["Reason"] == (
        f"Item {item(1)}: 1 returned, 0 left to return"
        f" on Sales Invoice {invoice['name']}"
    )


def _refund_then_another(order: Refunds) -> datetime:
    """Refund 9 of one unit, then a sale and refund 10 of the shipping a
    minute later; returns when the later ones happened."""
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])
    later = REFUNDED + MINUTE
    order.transactions.append(sale_event(20, later, "5.00"))
    order.add_refund(10, later, [SHIPPING_BACK], [refund_event(21, later, "10.00")])
    return later


def _paid_back(world: World) -> list[object]:
    """The credit note each refund payment is allocated to."""
    return [
        reference["reference_name"]
        for payment in refund_payments(world)
        for reference in _nodes(payment["references"])
    ]


def test_a_refused_refund_payment_fails_and_holds_the_next_refund(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    later = _refund_then_another(order)
    world.erpnext.refusals["Payment Entry"] = 1

    result = world.run(later + MINUTE)

    assert result == BookingPass(failed=(ORDER_ID,))
    (credit_note,) = credit_notes(world)
    assert refund_payments(world) == []
    statuses = world.statuses()
    assert [
        statuses[key]
        for key in (
            "gid://shopify/RefundAgreement/900",
            "gid://shopify/OrderTransaction/8#SUCCESS",
            "gid://shopify/OrderTransaction/20#SUCCESS",
            "gid://shopify/RefundAgreement/1000",
            "gid://shopify/OrderTransaction/21#SUCCESS",
        )
    ] == [
        EventStatus.APPLIED,
        EventStatus.FAILED,
        EventStatus.APPLIED,
        EventStatus.PENDING,
        EventStatus.PENDING,
    ]
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert (
        problem.details["Reason"]
        == "ERPNext refused the Payment Entry (417 ValidationError)"
    )

    world.run(later + 2 * MINUTE)

    first, second = credit_notes(world)
    assert first == credit_note
    assert _paid_back(world) == [first["name"], second["name"]]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    assert_balanced(world)


def test_a_refund_payment_submit_committed_unanswered_is_found_by_its_key(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    later = _refund_then_another(order)
    world.erpnext.lost_submits["Payment Entry"] = 1

    first_pass = world.run(later + MINUTE)

    assert first_pass == BookingPass(unsettled=(ORDER_ID,))
    (credit_note,) = credit_notes(world)
    statuses = world.statuses()
    assert [
        statuses[key]
        for key in (
            "gid://shopify/RefundAgreement/900",
            "gid://shopify/OrderTransaction/8#SUCCESS",
            "gid://shopify/RefundAgreement/1000",
        )
    ] == [EventStatus.APPLIED, EventStatus.PENDING, EventStatus.PENDING]
    world.erpnext.commit_late()

    world.run(later + 2 * MINUTE)

    first, second = credit_notes(world)
    assert first == credit_note
    assert _paid_back(world) == [first["name"], second["name"]]
    # The two sales' payments, the lost one and the next refund's: the
    # lost one was found by its key, not inserted again.
    assert world.erpnext.writes.count(("insert", "Payment Entry")) == 4
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_failed_refund_payment_books_nothing_and_raises_nothing(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    failed = refund_event(8, status="FAILURE")
    retried = refund_event(12, REFUNDED + SECOND)
    order.add_refund(9, REFUNDED, [ONE_UNIT], [failed, retried])

    world.run(REFUNDED + MINUTE)

    (payment,) = refund_payments(world)
    assert payment["paid_amount"] == 18.0
    assert world.statuses()["gid://shopify/OrderTransaction/8#FAILURE"] is (
        EventStatus.APPLIED
    )
    assert {
        "event": "gid://shopify/OrderTransaction/8#FAILURE",
        "outcome": "no document",
    } in [e.detail for e in order_record(world.store, ORDER_ID)]
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_refund_payment_no_refund_lists_is_left_manual(world: World) -> None:
    order = Refunds(world)
    world.run()
    order.transactions.append(refund_event(8))
    order.read(REFUNDED)

    world.run(REFUNDED + MINUTE)

    assert world.statuses()["gid://shopify/OrderTransaction/8#SUCCESS"] is (
        EventStatus.MANUAL
    )
    assert refund_payments(world) == []
    assert open_problems(world.store) == []


def test_a_zero_refund_payment_books_nothing(world: World) -> None:
    order = Refunds(world)
    world.run()
    zero = refund_event(12, REFUNDED + SECOND, amount="0.00")
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8), zero])

    world.run(REFUNDED + MINUTE)

    (payment,) = refund_payments(world)
    assert payment["paid_amount"] == 18.0
    assert world.statuses()["gid://shopify/OrderTransaction/12#SUCCESS"] is (
        EventStatus.APPLIED
    )
    assert {
        "event": "gid://shopify/OrderTransaction/12#SUCCESS",
        "outcome": "no document",
    } in [e.detail for e in order_record(world.store, ORDER_ID)]
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_refund_paying_back_nothing_is_booked_as_one_without_money(
    world: World,
) -> None:
    order = Refunds(world, paid=False)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8, amount="0.00")])

    world.run(REFUNDED + MINUTE)

    invoice, credit_note = world.erpnext.submitted("Sales Invoice")
    assert credit_note["grand_total"] == -18.0
    assert credit_note["update_outstanding_for_self"] == 0
    assert invoice["outstanding_amount"] == 28.0
    assert refund_payments(world) == []
    credited = next(
        e for e in order_record(world.store, ORDER_ID) if e.action == "credited"
    )
    assert "paid back" not in credited.detail
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_refund_that_also_sells_something_is_left_manual(world: World) -> None:
    order = Refunds(world)
    world.run()
    # An exchange: one unit of item 1 back, one unit of item 2 sold.
    exchange = [*ONE_UNIT, taxed_sale(2, 1, "10.00", "2.03")]
    order.add_refund(9, REFUNDED, [exchange], [refund_event(8, amount="8.00")])

    world.run(REFUNDED + MINUTE)

    assert credit_notes(world) == []
    assert refund_payments(world) == []
    keys = [
        "gid://shopify/RefundAgreement/900",
        "gid://shopify/OrderTransaction/8#SUCCESS",
    ]
    statuses = world.statuses()
    assert {key: statuses[key] for key in keys} == dict.fromkeys(
        keys, EventStatus.MANUAL
    )
    entry = order_record(world.store, ORDER_ID)[-1]
    assert entry.action == "manual"
    assert set(_strings(entry.detail["events"])) == set(keys)
    assert entry.detail["reasons"] == ["The change sells something"]
    assert open_problems(world.store) == []
    # The order's later refunds are left manual too.
    later = REFUNDED + 2 * MINUTE
    order.add_refund(10, later, [SHIPPING_BACK], [refund_event(21, later, "10.00")])

    world.run(later + MINUTE)

    assert world.statuses()["gid://shopify/RefundAgreement/1000"] is (
        EventStatus.MANUAL
    )
    assert credit_notes(world) == []
    assert open_problems(world.store) == []


PLACED = {"gid://shopify/LineItem/1": item(1)}
INVOICE_ROWS = [InvoiceRow("SII-1", item(1), Decimal("14.35"), 2, "SO-1", "SOI-1")]


def _with_money(sale: Node, key: str, amount: str, currency: str = "EUR") -> Node:
    return {**sale, key: {"shopMoney": {"amount": amount, "currencyCode": currency}}}


@pytest.mark.parametrize(
    ("sales", "vat_account", "orders", "reason"),
    [
        (
            [_with_money(adjustment(1, "-5.00"), "totalTaxAmount", "-1.00")],
            "VAT FI - EX",
            ORDERS,
            "A refund adjustment carries tax",
        ),
        (
            [taxed_sale(1, 1, "18.00", "3.65")],
            "VAT FI - EX",
            ORDERS,
            "The change sells something",
        ),
        (
            [returned(taxed_sale(5, -1, "-18.00", "-3.65"))],
            "VAT FI - EX",
            ORDERS,
            "Shopify line item 5 is not in the order's placement",
        ),
        (
            [returned(other_sale(1, "TIP", "-1.00"))],
            "VAT FI - EX",
            ORDERS,
            "The change returns a line of type TIP",
        ),
        (
            ONE_UNIT,
            None,
            ORDERS,
            "The refund carries tax on an order outside the EU",
        ),
        (
            [
                *ONE_UNIT,
                _with_money(adjustment(1, "-1.00"), "totalAmount", "-1.00", "SEK"),
            ],
            "VAT FI - EX",
            ORDERS,
            "The refund's amounts are in more than one currency",
        ),
        (
            SHIPPING_BACK,
            "VAT FI - EX",
            replace(ORDERS, shipping_item=None),
            "orders.shipping_item is not set",
        ),
        (
            [adjustment(1, "-5.00")],
            "VAT FI - EX",
            replace(ORDERS, adjustment_item=None),
            "orders.adjustment_item is not set",
        ),
        (
            ["not a sale"],
            "VAT FI - EX",
            ORDERS,
            "Shopify's sale has an unexpected shape",
        ),
        (
            [returned(taxed_sale(1, 1, "-18.00", "-3.65"))],
            "VAT FI - EX",
            ORDERS,
            "Shopify's return has an unexpected quantity",
        ),
    ],
)
def test_a_credit_note_shopify_sales_do_not_fit_is_refused(
    sales: list[object], vat_account: str | None, orders: OrdersConfig, reason: str
) -> None:
    with pytest.raises(RefundUnbookable) as caught:
        plan_credit_note(sales, None, PLACED, "SI-1", INVOICE_ROWS, vat_account, orders)

    assert caught.value.reasons == (reason,)


# Edits that add units (issue 95)

EDIT_KEY = "gid://shopify/OrderEditAgreement/500"
# One unit of item 2, a line not on the placement, 21.13 net.
NEW_LINE = [taxed_sale(2, 1, "26.52", "5.39")]


def add_edit(
    order: Refunds,
    sales: list[Node],
    *,
    n: int = 500,
    at: datetime = EDITED,
    paid: str | None = None,
) -> None:
    """Edit `n` adding `sales` at `at`, and a SALE of `paid` a minute later
    if given; the order read after both."""
    order.agreements.append(agreement(n, "ORDER_EDIT", at, sales))
    if paid is not None:
        order.transactions.append(sale_event(n, at + MINUTE, paid))
    order.read(at + MINUTE)


def sales_order_rows(world: World) -> list[tuple[object, object, object]]:
    (sales_order,) = world.erpnext.submitted("Sales Order")
    return [(row["item_code"], row["qty"], row["rate"]) for row in _items(sales_order)]


def invoices(world: World) -> list[Document]:
    return [
        i for i in world.erpnext.submitted("Sales Invoice") if not i.get("is_return")
    ]


def references(payment: Document) -> list[tuple[object, object]]:
    return [
        (reference["reference_name"], reference["allocated_amount"])
        for reference in _nodes(payment["references"])
    ]


def receipts(world: World) -> list[Document]:
    return [
        p
        for p in world.erpnext.submitted("Payment Entry")
        if p["payment_type"] == "Receive"
    ]


def entries(world: World, action: str) -> list[Mapping[str, object]]:
    return [e.detail for e in order_record(world.store, ORDER_ID) if e.action == action]


def test_an_edit_adding_a_line_adds_it_to_the_sales_order_and_bills_it(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    add_edit(order, NEW_LINE, paid="26.52")

    world.run(EDITED + 2 * MINUTE)

    (sales_order,) = world.erpnext.submitted("Sales Order")
    assert sales_order_rows(world) == [
        (item(1), 1, 14.34),
        (item(1), 1, 14.35),
        (item(2), 1, 21.13),
    ]
    # ERPNext keeps the Actual tax rows; the extra VAT is on the new invoice.
    assert totals_of(sales_order) == (49.82, 17.31, 67.13)
    placed, extra = invoices(world)
    assert extra[CONNECTOR_KEY_FIELD] == document_key(EDIT_KEY, "Sales Invoice")
    assert totals_of(extra) == (21.13, 5.39, 26.52)
    assert taxes_of(extra) == [("VAT FI - EX", 5.39)]
    (row,) = _items(extra)
    assert (row["item_code"], row["qty"], row["rate"]) == (item(2), 1, 21.13)
    assert (row["sales_order"], row["so_detail"]) == (
        sales_order["name"],
        _items(sales_order)[2]["name"],
    )
    assert (placed["outstanding_amount"], extra["outstanding_amount"]) == (0.0, 0.0)
    _, second = receipts(world)
    assert references(second) == [(extra["name"], 26.52)]
    (added,) = entries(world, "units added")
    assert added["event"] == EDIT_KEY
    assert added["totals"] == {
        "net_total": "49.82",
        "total_taxes_and_charges": "17.31",
        "grand_total": "67.13",
    }
    assert added["line items"] == {"gid://shopify/LineItem/2": item(2)}
    (billed,) = entries(world, "billed")
    assert billed["sales invoice"] == extra["name"]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_an_edit_raising_a_quantity_raises_its_sales_order_row(world: World) -> None:
    order = Refunds(world)
    world.run()
    add_edit(order, [taxed_sale(1, 1, "18.00", "3.65")], paid="18.00")

    world.run(EDITED + 2 * MINUTE)

    (sales_order,) = world.erpnext.submitted("Sales Order")
    assert sales_order_rows(world) == [(item(1), 1, 14.34), (item(1), 2, 14.35)]
    _, extra = invoices(world)
    (row,) = _items(extra)
    assert (row["qty"], row["rate"]) == (1, 14.35)
    assert row["so_detail"] == _items(sales_order)[1]["name"]
    assert extra["grand_total"] == 18.0
    (added,) = entries(world, "units added")
    assert added["line items"] == {}
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_refused_sales_order_update_fails_and_holds_the_sale(world: World) -> None:
    order = Refunds(world)
    world.run()
    add_edit(order, NEW_LINE, paid="26.52")
    world.erpnext.item_refusals = 1

    result = world.run(EDITED + 2 * MINUTE)

    assert result == BookingPass(failed=(ORDER_ID,))
    statuses = world.statuses()
    assert statuses[EDIT_KEY] is EventStatus.FAILED
    assert statuses["gid://shopify/OrderTransaction/500#SUCCESS"] is (
        EventStatus.PENDING
    )
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["Order"] == "#1001"
    assert problem.details["Reason"] == (
        "ERPNext refused the Sales Order update for Shopify line item 2"
        " (417 ValidationError)"
    )
    assert len(receipts(world)) == 1

    world.run(EDITED + 3 * MINUTE)

    _, extra = invoices(world)
    _, second = receipts(world)
    assert references(second) == [(extra["name"], 26.52)]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_sales_order_update_committed_unanswered_is_not_repeated(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    add_edit(order, NEW_LINE, paid="26.52")
    world.erpnext.lost_item_updates = 1

    world.run(EDITED + 2 * MINUTE)

    assert world.statuses()[EDIT_KEY] is EventStatus.PENDING
    assert entries(world, "units added") == []

    world.run(EDITED + 3 * MINUTE)

    assert len(world.erpnext.item_updates) == 1
    assert len(sales_order_rows(world)) == 3
    assert len(entries(world, "units added")) == 1
    assert len(invoices(world)) == 2
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert_balanced(world)


def test_an_extra_invoice_committed_unanswered_is_found_by_its_key(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    add_edit(order, NEW_LINE, paid="26.52")
    world.erpnext.lost_submits["Sales Invoice"] = 1

    world.run(EDITED + 2 * MINUTE)

    assert world.statuses()[EDIT_KEY] is EventStatus.PENDING
    world.erpnext.commit_late()
    world.run(EDITED + 3 * MINUTE)

    assert len(world.erpnext.of("Sales Invoice")) == 2
    assert len(world.erpnext.item_updates) == 1
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_reconciliation_after_the_update_and_before_the_invoice_sees_no_divergence(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    add_edit(order, NEW_LINE)
    world.erpnext.refusals["Sales Invoice"] = 1

    world.run(EDITED + 2 * MINUTE)

    assert world.statuses()[EDIT_KEY] is EventStatus.FAILED
    assert len(entries(world, "units added")) == 1
    reconcile_orders(
        world.store,
        world.shopify_client,
        world.erpnext_client,
        world.config,
        order_settings(world.store),
        EDITED + 3 * MINUTE,
    )
    assert world.open_of(ProblemKind.ORDER_DIVERGED) == []


def test_an_edit_adding_an_unbound_variant_fails_until_it_is_bound(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    add_edit(order, [product_sale(3, 1, "10.00")])

    world.run(EDITED + 2 * MINUTE)

    assert world.statuses()[EDIT_KEY] is EventStatus.FAILED
    (problem,) = world.open_of(ProblemKind.ORDER_EVENT_FAILED)
    assert problem.details["Reason"] == (
        "Shopify line item 3: SKU TEST-ITEM-003 is not bound to an ERPNext Item"
    )
    assert world.erpnext.item_updates == []

    world.bind(3)
    world.run(EDITED + 3 * MINUTE)

    assert sales_order_rows(world)[-1] == (item(3), 1, 10.0)
    assert world.statuses()[EDIT_KEY] is EventStatus.APPLIED
    assert open_problems(world.store) == []


def _close(world: World, *, by_connector: bool) -> str:
    (sales_order,) = world.erpnext.submitted("Sales Order")
    sales_order["status"] = "Closed"
    if by_connector:
        with store_transaction(world.store):
            append_record(
                world.store,
                ORDER_ID,
                REFUNDED,
                "closed",
                {"sales order": sales_order["name"]},
            )
    return str(sales_order["name"])


def test_an_edit_on_a_sales_order_the_connector_closed_reopens_it(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    name = _close(world, by_connector=True)
    add_edit(order, NEW_LINE, paid="26.52")

    world.run(EDITED + 2 * MINUTE)

    assert world.erpnext.status_updates == [(name, "Draft")]
    assert world.erpnext.doc("Sales Order", name)["status"] == "To Deliver and Bill"
    assert len(sales_order_rows(world)) == 3
    actions = world.actions()
    assert actions.index("reopened") < actions.index("units added")
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_an_edit_on_a_sales_order_closed_by_hand_is_left_manual(world: World) -> None:
    order = Refunds(world)
    world.run()
    _close(world, by_connector=False)
    add_edit(order, NEW_LINE, paid="26.52")

    world.run(EDITED + 2 * MINUTE)

    assert world.statuses()[EDIT_KEY] is EventStatus.MANUAL
    assert world.erpnext.item_updates == []
    assert world.erpnext.status_updates == []
    assert len(invoices(world)) == 1
    (manual,) = entries(world, "manual")
    assert manual["reasons"] == [
        "The order's Sales Order was closed outside the connector"
    ]
    # The sale no longer waits: it books as an advance, as before.
    assert world.statuses()["gid://shopify/OrderTransaction/500#SUCCESS"] is (
        EventStatus.APPLIED
    )
    assert open_problems(world.store) == []


def test_a_free_line_gets_a_sales_order_row_and_a_zero_invoice(world: World) -> None:
    order = Refunds(world, price_list_rate=PRICE_LIST_RATE)
    world.run()
    add_edit(order, [product_sale(2, 1, "0.00")])

    world.run(EDITED + 2 * MINUTE)

    assert sales_order_rows(world)[-1] == (item(2), 1, 0.0)
    _, extra = invoices(world)
    assert extra["grand_total"] == 0.0
    assert extra["taxes"] == []
    (row,) = _items(extra)
    assert (row["item_code"], row["qty"], row["rate"]) == (item(2), 1, 0.0)
    assert row["price_list_rate"] == 0
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_a_swap_on_an_unpaid_order_credits_then_bills_and_one_payment_settles_both(
    world: World,
) -> None:
    order = Refunds(world, paid=False)
    world.run()
    swap = [*ONE_UNIT, taxed_sale(2, 1, "25.00", "5.08")]
    order.refunds.append(refund(5, EDITED, []))
    add_edit(order, swap, paid="53.00")

    world.run(EDITED + 2 * MINUTE)

    placed, extra = invoices(world)
    (credit_note,) = credit_notes(world)
    assert credit_note["grand_total"] == -18.0
    assert credit_note["return_against"] == placed["name"]
    assert extra["grand_total"] == 25.0
    actions = world.actions()
    assert actions.index("credited") < actions.index("units added")
    assert actions.index("units added") < actions.index("billed")
    (payment,) = receipts(world)
    assert references(payment) == [(placed["name"], 28.0), (extra["name"], 25.0)]
    assert (placed["outstanding_amount"], extra["outstanding_amount"]) == (0.0, 0.0)
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


@pytest.mark.parametrize(
    "sales",
    [[*ONE_UNIT, taxed_sale(2, 1, "25.00", "5.08")], ONE_UNIT],
    ids=["swap", "removal"],
)
def test_an_unpaid_edit_after_a_capture_read_pending_then_successful_is_manual(
    world: World, sales: list[Node]
) -> None:
    order = Refunds(world, paid=False)
    capture = transaction(30, "CAPTURE", "PENDING", EDITED - MINUTE, "46.00")
    capture["gateway"] = "shopify_payments"
    order.transactions.append(capture)
    world.run()
    order.refunds.append(refund(5, EDITED, []))
    add_edit(order, sales)
    world.run(EDITED + MINUTE, due=())
    assert world.statuses()[EDIT_KEY] is EventStatus.PENDING
    capture["status"] = "SUCCESS"
    order.read(EDITED + 2 * MINUTE)

    world.run(EDITED + 2 * MINUTE)

    assert credit_notes(world) == []
    assert world.statuses()[EDIT_KEY] is EventStatus.MANUAL
    (manual,) = entries(world, "manual")
    assert manual["reasons"] == [PAID_BEFORE_EDIT]
    assert open_problems(world.store) == []


def test_a_swap_retried_after_a_refused_update_credits_its_return_once(
    world: World,
) -> None:
    order = Refunds(world, paid=False)
    world.run()
    order.refunds.append(refund(5, EDITED, []))
    add_edit(order, [*ONE_UNIT, taxed_sale(2, 1, "25.00", "5.08")])
    world.erpnext.item_refusals = 1

    world.run(EDITED + 2 * MINUTE)

    assert world.statuses()[EDIT_KEY] is EventStatus.FAILED
    (credit_note,) = credit_notes(world)
    (credited,) = entries(world, "credited")
    assert credited["credit note"] == credit_note["name"]
    assert entries(world, "units added") == []

    world.run(EDITED + 3 * MINUTE)

    assert [c["name"] for c in credit_notes(world)] == [credit_note["name"]]
    assert entries(world, "credited") == [credited]
    (added,) = entries(world, "units added")
    assert added["lines"] == [[item(2), 1, "19.92"]]
    _, extra = invoices(world)
    assert extra["grand_total"] == 25.0
    (billed,) = entries(world, "billed")
    assert billed["sales invoice"] == extra["name"]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_a_second_edit_adding_units_gets_its_own_invoice_paid_after_the_first(
    world: World,
) -> None:
    order = Refunds(world)
    world.bind(3)
    world.run()
    add_edit(order, NEW_LINE)
    add_edit(order, [product_sale(3, 1, "10.00")], n=501, at=EDITED + MINUTE)
    order.transactions.append(sale_event(20, EDITED + 2 * MINUTE, "30.00"))
    order.read(EDITED + 2 * MINUTE)

    world.run(EDITED + 3 * MINUTE)

    _, first, second = invoices(world)
    assert (first["grand_total"], second["grand_total"]) == (26.52, 10.0)
    assert sales_order_rows(world)[2:] == [(item(2), 1, 21.13), (item(3), 1, 10.0)]
    _, payment = receipts(world)
    assert references(payment) == [(first["name"], 26.52), (second["name"], 3.48)]
    assert len(entries(world, "units added")) == 2
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_skipped_edit_releases_the_sale_it_held(world: World) -> None:
    order = Refunds(world)
    world.run()
    add_edit(order, NEW_LINE, paid="26.52")
    world.erpnext.item_refusals = 1
    world.run(EDITED + 2 * MINUTE)
    sale = "gid://shopify/OrderTransaction/500#SUCCESS"
    assert world.statuses()[sale] is EventStatus.PENDING
    (edit,) = [e for e in order_events(world.store, ORDER_ID) if e.key == EDIT_KEY]

    skip_event(world.store, ORDER_ID, edit, "booked by hand", EDITED, "alice")
    world.run(EDITED + 3 * MINUTE)

    assert world.statuses()[sale] is EventStatus.APPLIED
    _, second = receipts(world)
    assert second["paid_amount"] == 26.52
    assert references(second) == []
    assert len(invoices(world)) == 1
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []


def test_dry_run_writes_nothing_for_an_edit_adding_units(tmp_path: Path) -> None:
    world = World(tmp_path / "connector.sqlite3", mode=OrderMode.DRY_RUN)
    try:
        order = Refunds(world)
        world.run()
        add_edit(order, NEW_LINE, paid="26.52")

        world.run(EDITED + 2 * MINUTE)

        assert world.erpnext.writes == []
        assert world.erpnext.item_updates == []
    finally:
        world.store.close()


# Accepting an order whose edit was billed on an extra invoice

ACCEPTED_AT = EDITED + 3 * MINUTE
PAID_AFTER = EDITED + 4 * MINUTE


def accept(world: World) -> None:
    order = stored_order(world.store, ORDER_ID)
    assert order is not None
    documents = standing_documents(
        world.store, world.erpnext_client, order, time.monotonic() + 60
    )
    with store_transaction(world.store):
        accept_order(world.store, order, documents, ACCEPTED_AT, "alice")


def unpaid_and_added(world: World) -> Refunds:
    """Order 1001 unpaid, then edit 500 adding `NEW_LINE`; both booked."""
    order = Refunds(world, paid=False)
    world.run()
    add_edit(order, NEW_LINE)
    world.run(EDITED + 2 * MINUTE)
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    return order


def pay_in_full(order: Refunds) -> None:
    order.transactions.append(sale_event(20, PAID_AFTER, "72.52"))
    order.read(PAID_AFTER)


def test_accepting_an_order_with_an_extra_invoice_keeps_its_own_invoice(
    world: World,
) -> None:
    order = unpaid_and_added(world)
    placed, extra = invoices(world)
    accept(world)
    pay_in_full(order)

    world.run(PAID_AFTER + MINUTE)

    (payment,) = receipts(world)
    assert references(payment) == [(placed["name"], 46.0), (extra["name"], 26.52)]
    assert world.booked()[1] == placed["name"]
    assert open_problems(world.store) == []


def test_an_accepted_amended_extra_invoice_is_paid_and_credited_by_its_name(
    world: World,
) -> None:
    order = unpaid_and_added(world)
    placed, extra = invoices(world)
    world.erpnext.cancel("Sales Invoice", extra["name"])
    amended = extra | {
        "name": f"{extra['name']}-1",
        "amended_from": extra["name"],
        "docstatus": 1,
        CONNECTOR_KEY_FIELD: None,
    }
    world.erpnext.docs["Sales Invoice"].append(amended)
    accept(world)
    pay_in_full(order)

    world.run(PAID_AFTER + MINUTE)

    (payment,) = receipts(world)
    assert references(payment) == [(placed["name"], 46.0), (amended["name"], 26.52)]
    assert world.booked()[1] == placed["name"]

    refunded = PAID_AFTER + 2 * MINUTE
    order.add_refund(9, refunded, [ADDED_BACK], [refund_event(8, refunded, "26.52")])
    world.run(refunded + MINUTE)

    (credit_note,) = credit_notes(world)
    assert credit_note["return_against"] == amended["name"]
    (refund_payment,) = refund_payments(world)
    assert references(refund_payment) == [(credit_note["name"], -26.52)]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    reconcile_orders(
        world.store,
        world.shopify_client,
        world.erpnext_client,
        world.config,
        order_settings(world.store),
        refunded + 60 * MINUTE,
    )
    assert open_problems(world.store) == []
    # A second acceptance reads the order as booking left it.
    accept(world)


# Crediting units an edit added: one credit note per invoice

REFUND_AGREEMENT = "gid://shopify/RefundAgreement/900"
RAISE = [taxed_sale(1, 1, "18.00", "3.65")]
ADDED_BACK = [returned(taxed_sale(2, -1, "-26.52", "-5.39"))]
ALL_BACK = [*EVERYTHING, *ADDED_BACK]
CREDITED_AT = EDITED + 3 * MINUTE


def added_then_paid(world: World, sales: list[Node], paid: str) -> Refunds:
    """Order 1001 paid, then edit 500 adding `sales`, paid by a second SALE
    of `paid`; all booked."""
    order = Refunds(world)
    world.run()
    add_edit(order, sales, paid=paid)
    world.run(EDITED + 2 * MINUTE)
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    return order


def test_a_retried_refund_payment_pays_the_accepted_amended_credit_note(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])
    world.erpnext.refusals["Payment Entry"] = 1
    world.run(REFUNDED + MINUTE)
    assert world.statuses()["gid://shopify/OrderTransaction/8#SUCCESS"] is (
        EventStatus.FAILED
    )
    (credit_note,) = credit_notes(world)
    world.erpnext.cancel("Sales Invoice", credit_note["name"])
    amended = credit_note | {
        "name": f"{credit_note['name']}-1",
        "amended_from": credit_note["name"],
        "docstatus": 1,
        CONNECTOR_KEY_FIELD: None,
    }
    world.erpnext.docs["Sales Invoice"].append(amended)
    accept(world)

    world.run(ACCEPTED_AT + 30 * MINUTE)

    (refund_payment,) = refund_payments(world)
    assert references(refund_payment) == [(amended["name"], -18.0)]
    assert world.statuses()["gid://shopify/OrderTransaction/8#SUCCESS"] is (
        EventStatus.APPLIED
    )


def test_a_refund_of_an_added_line_credits_the_invoice_that_billed_it(
    world: World,
) -> None:
    order = added_then_paid(world, NEW_LINE, "26.52")
    order.add_refund(
        9, CREDITED_AT, [ADDED_BACK], [refund_event(8, CREDITED_AT, "26.52")]
    )

    world.run(CREDITED_AT + MINUTE)

    _, extra = invoices(world)
    (credit_note,) = credit_notes(world)
    assert credit_note["return_against"] == extra["name"]
    assert credit_note[CONNECTOR_KEY_FIELD] == credit_note_key(
        REFUND_AGREEMENT, EDIT_KEY
    )
    (row,) = _items(credit_note)
    assert row["sales_invoice_item"] == _items(extra)[0]["name"]
    assert credit_note["grand_total"] == -26.52
    (payment,) = refund_payments(world)
    assert references(payment) == [(credit_note["name"], -26.52)]
    assert credit_note["outstanding_amount"] == 0
    (credited,) = entries(world, "credited")
    assert credited["billed by"] == EDIT_KEY
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_full_refund_after_an_edit_credits_both_invoices_and_closes_the_order(
    world: World,
) -> None:
    order = added_then_paid(world, NEW_LINE, "26.52")
    order.line_items = [line_item(1, 0, 0), line_item(2, 0, 0)]
    order.add_refund(
        9, CREDITED_AT, [ALL_BACK], [refund_event(8, CREDITED_AT, "72.52")]
    )

    world.run(CREDITED_AT + MINUTE)
    close_finished_orders(world.store, world.erpnext_client, CREDITED_AT + MINUTE)

    placed, extra = invoices(world)
    newest, oldest = credit_notes(world)
    assert (newest["return_against"], newest["grand_total"]) == (
        extra["name"],
        -26.52,
    )
    assert (oldest["return_against"], oldest["grand_total"]) == (
        placed["name"],
        -46.0,
    )
    assert oldest[CONNECTOR_KEY_FIELD] == document_key(REFUND_AGREEMENT, "Credit Note")
    (payment,) = refund_payments(world)
    assert references(payment) == [
        (newest["name"], -26.52),
        (oldest["name"], -46.0),
    ]
    assert (newest["outstanding_amount"], oldest["outstanding_amount"]) == (0, 0)
    assert [e["credit note"] for e in entries(world, "credited")] == [
        newest["name"],
        oldest["name"],
    ]
    (sales_order,) = world.erpnext.submitted("Sales Order")
    assert sales_order["status"] == "Closed"
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_refund_payment_found_by_its_key_records_the_notes_it_paid(
    world: World,
) -> None:
    order = added_then_paid(world, NEW_LINE, "26.52")
    order.line_items = [line_item(1, 0, 0), line_item(2, 0, 0)]
    order.add_refund(
        9, CREDITED_AT, [ALL_BACK], [refund_event(8, CREDITED_AT, "72.52")]
    )
    world.erpnext.lost_submits["Payment Entry"] = 1

    first = world.run(CREDITED_AT + MINUTE)

    assert first == BookingPass(unsettled=(ORDER_ID,))
    world.erpnext.commit_late()

    world.run(CREDITED_AT + 2 * MINUTE)

    newest, oldest = credit_notes(world)
    (payment,) = refund_payments(world)
    (refunded,) = entries(world, "refunded")
    assert refunded["payment entry"] == payment["name"]
    assert refunded["credit notes"] == [newest["name"], oldest["name"]]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_a_refund_paying_back_less_than_its_older_invoices_lines_is_manual(
    world: World,
) -> None:
    order = added_then_paid(world, NEW_LINE, "26.52")
    order.add_refund(
        9,
        CREDITED_AT,
        [[*ONE_UNIT, *ADDED_BACK]],
        [refund_event(8, CREDITED_AT, "10.00")],
    )

    world.run(CREDITED_AT + MINUTE)

    events = order_events(world.store, ORDER_ID)
    of_refund = [e.status for e in events if e.data.get("refund")]
    assert of_refund == [EventStatus.MANUAL, EventStatus.MANUAL]
    (manual,) = entries(world, "manual")
    assert manual["reasons"] == [
        "The refund pays back less than the lines it returns"
        " from the order's earlier invoices"
    ]
    assert credit_notes(world) == []
    assert refund_payments(world) == []
    assert open_problems(world.store) == []


def test_a_one_unit_refund_of_a_raised_line_credits_the_newest_invoice(
    world: World,
) -> None:
    order = added_then_paid(world, RAISE, "18.00")
    order.add_refund(9, CREDITED_AT, [ONE_UNIT], [refund_event(8, CREDITED_AT)])

    world.run(CREDITED_AT + MINUTE)

    _, extra = invoices(world)
    (credit_note,) = credit_notes(world)
    assert credit_note["return_against"] == extra["name"]
    assert credit_note["grand_total"] == -18.0
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_refunding_every_raised_unit_returns_from_the_newest_invoice_first(
    world: World,
) -> None:
    order = added_then_paid(world, RAISE, "18.00")
    three = [returned(taxed_sale(1, -3, "-54.00", "-10.96"))]
    order.add_refund(9, CREDITED_AT, [three], [refund_event(8, CREDITED_AT, "54.00")])

    world.run(CREDITED_AT + MINUTE)

    placed, extra = invoices(world)
    newest, oldest = credit_notes(world)
    assert newest["return_against"] == extra["name"]
    assert [(r["qty"], r["rate"]) for r in _items(newest)] == [(-1, 14.35)]
    assert newest["grand_total"] == -18.0
    assert oldest["return_against"] == placed["name"]
    assert sorted((r["qty"], r["rate"]) for r in _items(oldest)) == [
        (-1, 14.34),
        (-1, 14.35),
    ]
    assert oldest["grand_total"] == -36.0
    (payment,) = refund_payments(world)
    assert references(payment) == [(newest["name"], -18.0), (oldest["name"], -36.0)]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_cancelling_an_unpaid_order_after_an_edit_credits_both_invoices(
    world: World,
) -> None:
    order = Refunds(world, paid=False)
    world.run()
    add_edit(order, NEW_LINE)
    world.run(EDITED + 2 * MINUTE)
    order.cancelled_at = CREDITED_AT
    order.add_refund(9, CREDITED_AT, [ALL_BACK], [])

    world.run(CREDITED_AT + MINUTE)

    placed, extra = invoices(world)
    newest, oldest = credit_notes(world)
    assert (newest["return_against"], oldest["return_against"]) == (
        extra["name"],
        placed["name"],
    )
    assert [n["update_outstanding_for_self"] for n in (newest, oldest)] == [0, 0]
    assert (placed["outstanding_amount"], extra["outstanding_amount"]) == (0, 0)
    assert refund_payments(world) == []
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


def test_a_retry_books_only_the_credit_note_that_failed(world: World) -> None:
    order = added_then_paid(world, NEW_LINE, "26.52")
    order.add_refund(
        9, CREDITED_AT, [ALL_BACK], [refund_event(8, CREDITED_AT, "72.52")]
    )
    world.erpnext.refused_keys.add(document_key(REFUND_AGREEMENT, "Credit Note"))

    world.run(CREDITED_AT + MINUTE)

    (first,) = credit_notes(world)
    assert world.statuses()[REFUND_AGREEMENT] is EventStatus.FAILED
    assert entries(world, "credited") == []

    world.run(CREDITED_AT + 2 * MINUTE)

    newest, oldest = credit_notes(world)
    assert newest["name"] == first["name"]
    assert oldest[CONNECTOR_KEY_FIELD] == document_key(REFUND_AGREEMENT, "Credit Note")
    credit_inserts = [
        doc for doc in world.erpnext.of("Sales Invoice") if doc.get("is_return")
    ]
    assert len(credit_inserts) == 2
    assert len(entries(world, "credited")) == 2
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    assert_balanced(world)


def test_a_two_step_refund_across_invoices_puts_its_adjustment_on_the_newest(
    world: World,
) -> None:
    order = added_then_paid(world, NEW_LINE, "26.52")
    order.add_refund(
        9,
        CREDITED_AT,
        pair([*ONE_UNIT, *ADDED_BACK], "45.52"),
        [refund_event(8, CREDITED_AT, "45.52")],
    )

    world.run(CREDITED_AT + MINUTE)

    placed, extra = invoices(world)
    newest, oldest = credit_notes(world)
    assert newest["return_against"] == extra["name"]
    assert [(r["item_code"], r["qty"], r["rate"]) for r in _items(newest)] == [
        (item(2), -1, 21.13),
        ("ADJUSTMENT", -1, 1.0),
    ]
    assert newest["grand_total"] == -27.52
    assert oldest["return_against"] == placed["name"]
    assert [r["item_code"] for r in _items(oldest)] == [item(1)]
    assert oldest["grand_total"] == -18.0
    (payment,) = refund_payments(world)
    assert payment["paid_amount"] == 45.52
    assert references(payment) == [(newest["name"], -27.52), (oldest["name"], -18.0)]
    newest_entry, oldest_entry = entries(world, "credited")
    assert newest_entry["paid back"] == "45.52"
    assert "paid back" not in oldest_entry
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []
    assert_balanced(world)


# Delivering the units an edit adds

SHIPS = EDITED + MINUTE
BOTH_LINES = [(1, 2), (2, 1)]


def ship(order: Refunds, lines: list[tuple[int, int]]) -> None:
    """Fulfillment 1 of `lines` at SHIPS, read with the order's next read."""
    order.fulfillments.append(shipped(1, lines, at=SHIPS))


def custom_sale(n: int, amount: str) -> Node:
    sale = product_sale(n, 1, amount)
    line_id = f"gid://shopify/LineItem/{n}"
    sale["lineItem"] = {"id": line_id, "sku": None, "variant": None}
    return sale


def test_a_fulfillment_ships_original_and_added_lines_on_one_delivery_note(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    add_edit(order, NEW_LINE, paid="26.52")
    world.run(EDITED + 2 * MINUTE)
    ship(order, BOTH_LINES)
    order.read(EDITED + 3 * MINUTE)

    result = world.run(EDITED + 4 * MINUTE)

    assert result == BookingPass(progressed=(ORDER_ID,))
    (sales_order,) = world.erpnext.submitted("Sales Order")
    (note,) = world.erpnext.submitted("Delivery Note")
    so = sales_order["name"]
    assert rows_of(note) == [
        (item(1), 1, so, f"{so}-I1"),
        (item(1), 1, so, f"{so}-I2"),
        (item(2), 1, so, _items(sales_order)[2]["name"]),
    ]
    assert sales_order["status"] == "Completed"
    (delivered,) = entries(world, "delivered")
    assert delivered["lines"] == [[item(1), 2], [item(2), 1]]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_a_fulfillment_read_with_the_edit_adding_its_line_books_after_it(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    ship(order, BOTH_LINES)
    add_edit(order, NEW_LINE, paid="26.52")

    result = world.run(EDITED + 2 * MINUTE)

    assert result == BookingPass(progressed=(ORDER_ID,))
    (note,) = world.erpnext.submitted("Delivery Note")
    assert [row["item_code"] for row in _items(note)] == [item(1), item(1), item(2)]
    actions = world.actions()
    assert actions.index("billed") < actions.index("delivered")
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_a_fulfillment_waits_silently_for_a_failed_edit_adding_its_line(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    ship(order, BOTH_LINES)
    add_edit(order, NEW_LINE, paid="26.52")
    world.erpnext.item_refusals = 2

    world.run(EDITED + 2 * MINUTE)
    result = world.run(EDITED + 3 * MINUTE)

    assert result == BookingPass(failed=(ORDER_ID,))
    assert world.statuses()[EDIT_KEY] is EventStatus.FAILED
    assert world.statuses()[fulfillment_key(1)] is EventStatus.PENDING
    assert world.erpnext.of("Delivery Note") == []
    assert [p.kind for p in open_problems(world.store)] == [
        ProblemKind.ORDER_EVENT_FAILED
    ]
    (waits,) = entries(world, "waits")
    assert waits == {
        "event": fulfillment_key(1),
        "outcome": "waits for the edit adding its line items to be booked",
        "edits": [EDIT_KEY],
    }

    result = world.run(EDITED + 4 * MINUTE)

    assert result == BookingPass(progressed=(ORDER_ID,))
    (note,) = world.erpnext.submitted("Delivery Note")
    assert [row["item_code"] for row in _items(note)] == [item(1), item(1), item(2)]
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_a_fulfillment_of_a_raised_quantity_waits_for_its_failed_edit(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    ship(order, [(1, 3)])
    add_edit(order, [taxed_sale(1, 1, "18.00", "3.65")], paid="18.00")
    world.erpnext.item_refusals = 1

    world.run(EDITED + 2 * MINUTE)

    assert world.statuses()[fulfillment_key(1)] is EventStatus.PENDING
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []
    assert world.erpnext.of("Delivery Note") == []

    world.run(EDITED + 3 * MINUTE)

    (sales_order,) = world.erpnext.submitted("Sales Order")
    (note,) = world.erpnext.submitted("Delivery Note")
    so = sales_order["name"]
    assert rows_of(note) == [
        (item(1), 1, so, f"{so}-I1"),
        (item(1), 2, so, f"{so}-I2"),
    ]
    assert sales_order["status"] == "Completed"
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


def test_a_fulfillment_of_an_added_custom_item_fails_as_before(world: World) -> None:
    order = Refunds(world)
    world.run()
    ship(order, [(1, 2), (7, 1)])
    add_edit(order, [custom_sale(7, "5.00")], paid="5.00")

    world.run(EDITED + 2 * MINUTE)

    assert world.statuses()[EDIT_KEY] is EventStatus.MANUAL
    assert world.statuses()[fulfillment_key(1)] is EventStatus.FAILED
    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert problem.details["Reason"] == (
        "Shopify line item 7 is not on the order's Sales Order: neither its"
        " placement nor an edit the connector booked adds it"
    )


def test_a_fulfillment_of_a_line_a_skipped_edit_adds_fails_as_before(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    ship(order, BOTH_LINES)
    add_edit(order, NEW_LINE, paid="26.52")
    world.erpnext.item_refusals = 1
    world.run(EDITED + 2 * MINUTE)
    assert world.statuses()[fulfillment_key(1)] is EventStatus.PENDING
    (edit,) = [e for e in order_events(world.store, ORDER_ID) if e.key == EDIT_KEY]

    skip_event(world.store, ORDER_ID, edit, "booked by hand", EDITED, "alice")
    world.run(EDITED + 3 * MINUTE)

    assert world.statuses()[fulfillment_key(1)] is EventStatus.FAILED
    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert "Shopify line item 2 is not on" in problem.details["Reason"]
    assert world.erpnext.of("Delivery Note") == []


def test_refund_booking_off_leaves_a_failed_edit_adding_units_manual(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    ship(order, BOTH_LINES)
    add_edit(order, NEW_LINE, paid="26.52")
    world.erpnext.item_refusals = 1
    world.run(EDITED + 2 * MINUTE)
    sale = "gid://shopify/OrderTransaction/500#SUCCESS"
    statuses = world.statuses()
    assert statuses[EDIT_KEY] is EventStatus.FAILED
    assert statuses[sale] is EventStatus.PENDING
    assert statuses[fulfillment_key(1)] is EventStatus.PENDING

    with store_transaction(world.store):
        manual = switch_refund_booking_off(world.store, EDITED, "alice")

    assert manual == (EDIT_KEY,)
    assert world.statuses()[EDIT_KEY] is EventStatus.MANUAL
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    (entry,) = entries(world, "manual")
    assert entry["events"] == [EDIT_KEY]

    world.run(EDITED + 3 * MINUTE)

    # The sale books as an advance, and the added line fails to deliver, as
    # for any edit left manual.
    assert world.statuses()[sale] is EventStatus.APPLIED
    _, second = receipts(world)
    assert references(second) == []
    assert world.statuses()[fulfillment_key(1)] is EventStatus.FAILED
    (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
    assert "Shopify line item 2 is not on" in problem.details["Reason"]
    assert world.erpnext.of("Delivery Note") == []
    assert len(invoices(world)) == 1


def test_refund_booking_off_leaves_the_changes_after_an_add_edit_manual(
    world: World,
) -> None:
    order = Refunds(world, paid=False)
    world.run()
    add_edit(order, NEW_LINE)
    world.erpnext.item_refusals = 2
    world.run(EDITED + 2 * MINUTE)
    removal = "gid://shopify/OrderEditAgreement/501"
    order.agreements.append(agreement(501, "ORDER_EDIT", EDITED + 3 * MINUTE, ONE_UNIT))
    order.refunds.append(refund(5, EDITED + 3 * MINUTE, []))
    order.read(EDITED + 3 * MINUTE)
    world.run(EDITED + 4 * MINUTE)
    statuses = world.statuses()
    assert statuses[EDIT_KEY] is EventStatus.FAILED
    assert statuses[removal] is EventStatus.PENDING

    with store_transaction(world.store):
        manual = switch_refund_booking_off(world.store, EDITED, "alice")

    assert manual == (EDIT_KEY, removal)
    statuses = world.statuses()
    assert statuses[EDIT_KEY] is EventStatus.MANUAL
    assert statuses[removal] is EventStatus.MANUAL
    (entry,) = entries(world, "manual")
    assert entry["events"] == [EDIT_KEY, removal]

    world.run(EDITED + 5 * MINUTE)

    assert credit_notes(world) == []
    assert world.statuses()[removal] is EventStatus.MANUAL


def test_refund_booking_off_lists_a_waiting_refund_and_an_add_edit_in_order(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()

    def intake(at: datetime) -> None:
        """Read the order without booking, so that each change waits."""
        poll_orders(
            world.store,
            world.shopify_client,
            world.erpnext_client,
            world.config,
            order_settings(world.store),
            at,
        )

    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])
    intake(REFUNDED + MINUTE)
    add_edit(order, NEW_LINE, at=REFUNDED + 2 * MINUTE)
    intake(REFUNDED + 4 * MINUTE)
    later = REFUNDED + 5 * MINUTE
    order.add_refund(10, later, [], [refund_event(11, later, "5.00")])
    intake(later + MINUTE)

    with store_transaction(world.store):
        manual = switch_refund_booking_off(world.store, EDITED, "alice")

    expected = (
        "gid://shopify/RefundAgreement/900",
        "gid://shopify/OrderTransaction/8#SUCCESS",
        EDIT_KEY,
        "gid://shopify/OrderTransaction/11#SUCCESS",
    )
    assert manual == expected
    statuses = world.statuses()
    assert [statuses[key] for key in expected] == [EventStatus.MANUAL] * 4
    (entry,) = entries(world, "manual")
    assert entry["events"] == list(expected)


def test_dry_run_records_once_that_a_fulfillment_would_wait_for_its_edit(
    tmp_path: Path,
) -> None:
    world = World(tmp_path / "connector.sqlite3", mode=OrderMode.DRY_RUN)
    try:
        order = Refunds(world)
        world.run()
        ship(order, BOTH_LINES)
        add_edit(order, NEW_LINE, paid="26.52")

        world.run(EDITED + 2 * MINUTE)
        world.run(EDITED + 3 * MINUTE)

        assert world.statuses()[fulfillment_key(1)] is EventStatus.PENDING
        (waits,) = entries(world, "would wait")
        assert waits["event"] == fulfillment_key(1)
        assert entries(world, "would block") == []
        assert world.erpnext.writes == []
        assert open_problems(world.store) == []
    finally:
        world.store.close()


def test_an_added_line_shipped_after_a_reopen_lets_the_close_check_close_again(
    world: World,
) -> None:
    order = Refunds(world)
    world.run()
    # One unit refunded unshipped, the other shipped: Shopify has nothing
    # left to fulfil, and the Sales Order still holds the refunded unit.
    order.line_items = [line_item(1, 1, 0)]
    order.fulfillments.append(shipped(1, [(1, 1)], at=REFUNDED))
    order.add_refund(9, REFUNDED, [ONE_UNIT], [refund_event(8)])
    world.run(REFUNDED + MINUTE)
    close_finished_orders(world.store, world.erpnext_client, REFUNDED + MINUTE)
    (sales_order,) = world.erpnext.submitted("Sales Order")
    name = sales_order["name"]
    assert sales_order["status"] == "Closed"

    edited = REFUNDED + 2 * MINUTE
    order.line_items = [line_item(1, 1, 0), line_item(2, 1, 1)]
    add_edit(order, NEW_LINE, at=edited, paid="26.52")
    world.run(edited + 2 * MINUTE)
    close_finished_orders(world.store, world.erpnext_client, edited + 2 * MINUTE)
    assert world.erpnext.doc("Sales Order", name)["status"] == "To Deliver and Bill"

    order.line_items = [line_item(1, 1, 0), line_item(2, 1, 0)]
    order.fulfillments.append(shipped(2, [(2, 1)], at=edited + 3 * MINUTE))
    order.read(edited + 3 * MINUTE)
    world.run(edited + 4 * MINUTE)
    close_finished_orders(world.store, world.erpnext_client, edited + 4 * MINUTE)

    _, note = world.erpnext.submitted("Delivery Note")
    assert [row["item_code"] for row in _items(note)] == [item(2)]
    assert world.erpnext.doc("Sales Order", name)["status"] == "Closed"
    assert world.actions()[-1] == "closed"
    assert set(world.statuses().values()) == {EventStatus.APPLIED}
    assert open_problems(world.store) == []


# Real refund, edit and cancellation shapes (tests/refund_fixtures.py)

# Before every exported order, so each is connector-owned and its changes
# fall after the switch.
FIXTURE_CUTOVER = datetime(2026, 9, 1, tzinfo=UTC)
FIXTURE_NOW = datetime(2026, 12, 18, tzinfo=UTC)
# An edit adding a custom item: booking leaves it to the operator.
MANUAL_EDITS = {"edit_adds_line_after_failed_sales"}
# Edits adding product units, the swap's returned line credited first.
ADD_EDITS = {
    "edit_adds_line_paid_by_second_sale",
    "edit_adds_free_line",
    "edit_swaps_line_manual",
}
SHIPPING_SWAPS = {
    "edit_shipping_swap_paid_paypal",
    "edit_shipping_swap_paid_manual",
    "edit_shipping_swap_zero_order",
}


def _nodes(value: object) -> list[Node]:
    assert isinstance(value, list)
    return [node for node in value if isinstance(node, dict)]


def _line(node: Node, key: str = "lineItem") -> Node:
    found = node[key]
    assert isinstance(found, dict)
    return found


@pytest.fixture
def fixture_world(tmp_path: Path) -> Iterator[Callable[[RefundFixture], World]]:
    worlds: list[World] = []

    def make(fixture: RefundFixture) -> World:
        world = fixture_order_world(tmp_path / "connector.sqlite3", fixture)
        worlds.append(world)
        return world

    yield make
    for world in worlds:
        world.store.close()


def fixture_order_world(path: Path, fixture: RefundFixture) -> World:
    """The fixture's order in the fake shop, with every variant it sells
    bound to an Item of its SKU and order mode and refund booking on."""
    world = World(path, cutover=FIXTURE_CUTOVER)
    accounts = {**ORDERS.payment_accounts, "manual": "Manual - EX"}
    world.config = replace(
        world.config, orders=replace(ORDERS, payment_accounts=accounts)
    )
    with store_transaction(world.store):
        set_refund_booking(world.store, FIXTURE_CUTOVER)
    order = fixture.node()
    bound: dict[str, str] = {}
    for placed in _nodes(order["agreements"]):
        for sale in _nodes(placed["sales"]):
            line = sale.get("lineItem")
            if not isinstance(line, dict):
                continue
            found = line.get("variant")
            sku = line.get("sku")
            if isinstance(found, dict) and isinstance(sku, str):
                bound[str(found["id"])] = sku
    for variant_id, sku in bound.items():
        world.store.execute(
            "INSERT INTO bindings (variant_id, inventory_item_id, item_code,"
            " bound_at) VALUES (?, ?, ?, ?)",
            (variant_id, f"{variant_id}/inventory", sku, "x"),
        )
        world.erpnext.add_item(sku)
    world.erpnext.countries |= {
        "dk": "Denmark",
        "es": "Spain",
        "fr": "France",
        "gb": "United Kingdom",
        "it": "Italy",
    }
    world.shop.add(order)
    return world


def _shop_money(node: Node, key: str) -> Decimal:
    money = node[key]
    assert isinstance(money, dict)
    shop = money["shopMoney"]
    assert isinstance(shop, dict)
    return Decimal(str(shop["amount"]))


@pytest.mark.parametrize(
    "fixture", list(REFUND_FIXTURES.values()), ids=lambda f: f.shape
)
def test_each_real_refund_shape_books_as_intended(
    fixture_world: Callable[[RefundFixture], World], fixture: RefundFixture
) -> None:
    world = fixture_world(fixture)
    order = fixture.node()
    order_id = str(order["legacyResourceId"])

    world.run(FIXTURE_NOW)
    writes = list(world.erpnext.writes)
    world.run(FIXTURE_NOW + MINUTE)

    # The second pass books nothing more.
    assert world.erpnext.writes == writes

    statuses = world.statuses(order_id)
    changes = {
        e.key: e.status
        for e in order_events(world.store, order_id)
        if is_order_change(e)
    }
    records = order_record(world.store, order_id)
    expected: list[ProblemKind] = []
    if fixture.shape in MANUAL_EDITS:
        assert changes
        assert set(changes.values()) == {EventStatus.MANUAL}, changes
        assert credit_notes(world) == []
        assert refund_payments(world) == []
        # The fulfillment of the line the edit added is not on the Sales
        # Order: as for any order, booking flags it, and a Delivery Note
        # made by hand settles it.
        expected = [ProblemKind.ORDER_DELIVERY_FAILED]
        (problem,) = world.open_of(ProblemKind.ORDER_DELIVERY_FAILED)
        assert "is not on the order's Sales Order" in problem.details["Reason"]
    elif fixture.shape in ADD_EDITS:
        assert set(statuses.values()) == {EventStatus.APPLIED}, statuses
        edits = [
            placed
            for placed in _nodes(order["agreements"])
            if placed["__typename"] == "OrderEditAgreement"
        ]
        _, *extra = invoices(world)
        assert [Decimal(str(i["grand_total"])) for i in extra] == [
            sum(
                (
                    _shop_money(sale, "totalAmount")
                    for sale in _nodes(edit["sales"])
                    if sale["actionType"] == "ORDER"
                ),
                Decimal(0),
            )
            for edit in edits
        ]
        returns = any(
            sale["actionType"] == "RETURN"
            for edit in edits
            for sale in _nodes(edit["sales"])
        )
        assert len(credit_notes(world)) == int(returns)
        # The payments settle every invoice, the added units' included.
        assert [i["outstanding_amount"] for i in invoices(world)] == [0.0] * (
            1 + len(edits)
        )
        # Each fulfillment, the added lines' included, is delivered on its
        # own Delivery Note.
        skus = {
            str(_line(sale)["id"]): str(_line(sale)["sku"])
            for placed in _nodes(order["agreements"])
            for sale in _nodes(placed["sales"])
            if sale["lineType"] == "PRODUCT"
        }
        fulfillments = _nodes(order["fulfillments"])
        notes = world.erpnext.submitted("Delivery Note")
        assert len(notes) == len(fulfillments)
        for shipment in fulfillments:
            wanted: dict[str, int] = {}
            for node in _nodes(_line(shipment, "fulfillmentLineItems")["nodes"]):
                code = skus[str(_line(node)["id"])]
                wanted[code] = wanted.get(code, 0) + int(Decimal(str(node["quantity"])))
            (note,) = [
                n
                for n in notes
                if n["shopify_fulfillment_id"] == str(shipment["id"]).rpartition("/")[2]
            ]
            got: dict[str, int] = {}
            for row in _items(note):
                code = str(row["item_code"])
                got[code] = got.get(code, 0) + int(Decimal(str(row["qty"])))
            assert got == wanted, fixture.shape
    elif fixture.shape in SHIPPING_SWAPS:
        assert set(statuses.values()) == {EventStatus.APPLIED}, statuses
        (edit,) = changes
        assert any(
            entry.action == "noted" and entry.detail.get("event") == edit
            for entry in records
        )
        assert credit_notes(world) == []
        assert refund_payments(world) == []
    else:
        assert set(statuses.values()) == {EventStatus.APPLIED}, statuses
        agreements = _nodes(order["agreements"])
        transactions = {str(t["id"]): t for t in _nodes(order["transactions"])}
        refunds = _nodes(order["refunds"])
        assert len(credit_notes(world)) == len(refunds)
        for found in refunds:
            refund_id = str(found["id"])
            paid = [
                _shop_money(t, "amountSet")
                for t in transactions.values()
                if t["kind"] == "REFUND"
                and t["status"] == "SUCCESS"
                and t["id"] in _refund_transactions(found)
            ]
            sold = sum(
                (
                    _shop_money(sale, "totalAmount")
                    for placed in agreements
                    if _refund_of(placed) == refund_id
                    for sale in _nodes(placed["sales"])
                ),
                Decimal(0),
            )
            (credited,) = [
                entry.detail
                for entry in records
                if entry.action == "credited"
                and entry.detail.get("refund") == refund_id
            ]
            note = world.erpnext.doc("Sales Invoice", credited["credit note"])
            total = -sum(paid, Decimal(0)) if paid else sold
            assert Decimal(str(note["grand_total"])) == total, refund_id
            payments = [
                p for p in refund_payments(world) if note["name"] in _referenced(p)
            ]
            assert sorted(Decimal(str(p["paid_amount"])) for p in payments) == sorted(
                paid
            )
    problems = world.store.execute("SELECT kind FROM problems").fetchall()
    assert [ProblemKind(kind) for (kind,) in problems] == expected
    unsent = count_unsent_emails(world.store, ORDERS, FIXTURE_NOW + MINUTE)
    assert unsent == len(expected)


def _refund_of(placed: Node) -> object:
    found = placed.get("refund")
    return found.get("id") if isinstance(found, dict) else None


def _referenced(payment: Document) -> list[object]:
    return [reference["reference_name"] for reference in _nodes(payment["references"])]


def _refund_transactions(found: Node) -> set[str]:
    listed = found.get("transactions")
    nodes = listed.get("nodes") if isinstance(listed, dict) else listed
    return {str(t["id"]) for t in _nodes(nodes)}
