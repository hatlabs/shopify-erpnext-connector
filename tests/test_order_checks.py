import json
import time
from collections.abc import Callable
from dataclasses import replace

import httpx
import pytest
from helpers import ERPNEXT_URL, FakeErpNext, make_config, make_orders_config

from shopify_erpnext_connector.config import OrdersConfig
from shopify_erpnext_connector.custom_fields import BUILD_TO_ORDER_FIELD, ORDER_FIELDS
from shopify_erpnext_connector.erpnext import (
    ErpNextClient,
    ErpNextHTTPError,
    ErpNextTransportError,
)
from shopify_erpnext_connector.order_checks import (
    CONNECTOR_KEY_FIELD,
    OrderSetupError,
    check_order_setup,
    check_refund_setup,
    check_work_order_setup,
)
from shopify_erpnext_connector.reconcile import ReadDeadlinePassed

ORDERS = make_orders_config()
# Company, Cost Center, Customer Group, Customer, Account and Item.
MASTER_DOCTYPES = 6
# One metadata read per doctype carrying connector_key.
KEYED_DOCTYPES = 8


def client_of(erpnext: FakeErpNext) -> ErpNextClient:
    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(erpnext))
    return ErpNextClient.from_config(make_config(), http, sleep=lambda _seconds: None)


def check(
    erpnext: FakeErpNext,
    orders: OrdersConfig = ORDERS,
    *,
    refund_booking: bool = False,
    work_orders: bool = False,
) -> None:
    check_order_setup(
        client_of(erpnext),
        orders,
        refund_booking=refund_booking,
        work_orders=work_orders,
    )


def refusal(
    erpnext: FakeErpNext,
    orders: OrdersConfig = ORDERS,
    *,
    refund_booking: bool = False,
    work_orders: bool = False,
) -> str:
    with pytest.raises(OrderSetupError) as raised:
        check(erpnext, orders, refund_booking=refund_booking, work_orders=work_orders)
    return str(raised.value)


def test_complete_setup_passes_without_probing_fields_one_by_one() -> None:
    erpnext = FakeErpNext(ORDERS)

    check(erpnext)

    assert len(erpnext.requests) == len(ORDER_FIELDS) + KEYED_DOCTYPES + MASTER_DOCTYPES


def test_custom_fields_cover_every_document_the_connector_writes() -> None:
    assert {
        doctype
        for doctype, fields in ORDER_FIELDS.items()
        if CONNECTOR_KEY_FIELD in fields
    } == {
        "Work Order",
        "Stock Entry",
        "Sales Order",
        "Sales Invoice",
        "Payment Entry",
        "Delivery Note",
        "Customer",
        "Address",
    }
    assert "shopify_fulfillment_id" in ORDER_FIELDS["Delivery Note"]
    assert "shopify_customer_id" in ORDER_FIELDS["Customer"]
    for doctype in ["Sales Order", "Sales Invoice", "Delivery Note"]:
        assert {"shopify_order_id", "shopify_order_number"} <= set(
            ORDER_FIELDS[doctype]
        )


@pytest.mark.parametrize(
    ("doctype", "field"),
    [
        ("Sales Order", CONNECTOR_KEY_FIELD),
        ("Address", CONNECTOR_KEY_FIELD),
        ("Work Order", CONNECTOR_KEY_FIELD),
        ("Stock Entry", CONNECTOR_KEY_FIELD),
        ("Delivery Note", "shopify_fulfillment_id"),
        ("Customer", "shopify_customer_id"),
    ],
)
def test_missing_custom_field_is_named_with_its_doctype(
    doctype: str, field: str
) -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.fields[doctype].remove(field)

    message = refusal(erpnext)

    assert f"field {field} on {doctype}" in message
    assert "create-fields" in message
    assert message.count("field ") == 1


def test_build_to_order_is_left_to_the_inventory_checks() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.fields["Item"].remove(BUILD_TO_ORDER_FIELD)

    check(erpnext)


def test_every_missing_field_is_named() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.fields["Sales Invoice"].remove(CONNECTOR_KEY_FIELD)
    erpnext.fields["Sales Invoice"].remove("shopify_order_number")

    message = refusal(erpnext)

    assert f"field {CONNECTOR_KEY_FIELD} on Sales Invoice" in message
    assert "field shopify_order_number on Sales Invoice" in message
    assert all("create-fields creates it" in part for part in message.split("; "))


def test_field_dropped_from_a_returned_row_is_named() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.unknown_field_status = None
    erpnext.records["Sales Order"] = {"SO-SHOP-1": {}}
    erpnext.fields["Sales Order"].remove(CONNECTOR_KEY_FIELD)

    message = refusal(erpnext)

    assert f"field {CONNECTOR_KEY_FIELD} on Sales Order" in message
    assert message.count("field ") == 1


def test_field_refused_with_417_is_named() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.unknown_field_status = 417
    erpnext.fields["Customer"].remove("shopify_customer_id")

    message = refusal(erpnext)

    assert "field shopify_customer_id on Customer" in message
    assert message.count("field ") == 1


def test_unreadable_doctype_is_named_without_probing_its_fields() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.unreadable.add("Payment Entry")

    message = refusal(erpnext)

    assert "cannot read Payment Entry" in message
    assert "field" not in message


def test_every_key_field_property_that_fails_is_named() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.key_field["Sales Order"]["unique"] = 0
    erpnext.key_field["Address"]["no_copy"] = 0
    erpnext.key_field["Customer"]["permlevel"] = 1
    erpnext.key_field["Payment Entry"] = {}

    message = refusal(erpnext)

    assert f"{CONNECTOR_KEY_FIELD} on Sales Order is not unique" in message
    assert f"{CONNECTOR_KEY_FIELD} on Address is not no_copy" in message
    assert f"{CONNECTOR_KEY_FIELD} on Customer has permission level 1, not 0" in message
    assert f"{CONNECTOR_KEY_FIELD} on Payment Entry is not unique" in message
    assert f"{CONNECTOR_KEY_FIELD} on Payment Entry is not no_copy" in message
    assert message.count("is not unique") == 2
    assert message.count("is not no_copy") == 2
    assert message.count("permission level") == 1


def test_key_field_missing_only_from_the_metadata_is_named() -> None:
    erpnext = FakeErpNext(ORDERS)
    # A list over a doctype without rows cannot tell a dropped field.
    erpnext.unknown_field_status = None
    erpnext.fields["Payment Entry"].remove(CONNECTOR_KEY_FIELD)

    message = refusal(erpnext)

    assert f"field {CONNECTOR_KEY_FIELD} on Payment Entry" in message
    assert message.count("field ") == 1


def test_unreadable_metadata_is_named() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.meta_status["Delivery Note"] = 403

    assert "cannot read the metadata of Delivery Note" in refusal(erpnext)


def test_server_error_reading_metadata_is_not_a_setup_refusal() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.meta_status["Delivery Note"] = 503

    with pytest.raises(ErpNextHTTPError) as raised:
        check(erpnext)

    assert raised.value.status == 503


def test_network_failure_reading_metadata_is_not_a_setup_refusal() -> None:
    erpnext = FakeErpNext(ORDERS)

    def unreachable_meta(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/method/"):
            raise httpx.ConnectError("connection refused", request=request)
        return erpnext(request)

    http = httpx.Client(
        base_url=ERPNEXT_URL, transport=httpx.MockTransport(unreachable_meta)
    )
    client = ErpNextClient.from_config(make_config(), http, sleep=lambda _seconds: None)

    with pytest.raises(ErpNextTransportError):
        check_order_setup(client, ORDERS, refund_booking=False, work_orders=False)


def test_journal_entry_is_not_checked() -> None:
    erpnext = FakeErpNext(ORDERS)

    check(erpnext)

    assert not any("Journal" in str(request.url) for request in erpnext.requests)


def item_requests(erpnext: FakeErpNext) -> list[httpx.Request]:
    return [r for r in erpnext.requests if r.url.path == "/api/resource/Item"]


def test_setup_without_refund_items_passes_without_reading_items() -> None:
    orders = replace(ORDERS, shipping_item=None, adjustment_item=None)
    erpnext = FakeErpNext(orders)
    erpnext.records["Item"] = {}

    check(erpnext, orders)

    assert item_requests(erpnext) == []


@pytest.mark.parametrize(
    ("unset", "kept"),
    [("shipping_item", "ADJUSTMENT"), ("adjustment_item", "SHIPPING")],
)
def test_only_the_refund_item_that_is_set_is_checked(unset: str, kept: str) -> None:
    orders = replace(ORDERS, **{unset: None})
    erpnext = FakeErpNext(orders)

    check(erpnext, orders)

    (request,) = item_requests(erpnext)
    assert json.loads(request.url.params["filters"]) == [["name", "in", [kept]]]

    del erpnext.records["Item"][kept]
    assert f"Item '{kept}' does not exist in ERPNext" in refusal(erpnext, orders)


REFUND_ITEM_KEYS = ("shipping_item", "adjustment_item")


@pytest.mark.parametrize("unset", REFUND_ITEM_KEYS)
def test_refund_booking_on_requires_both_refund_items(unset: str) -> None:
    orders = replace(ORDERS, **{unset: None})

    message = refusal(FakeErpNext(orders), orders, refund_booking=True)

    assert f"orders.{unset} is not set; refund booking needs it" in message


def test_refund_booking_on_fails_start_when_the_adjustment_item_is_missing() -> None:
    erpnext = FakeErpNext(ORDERS)
    del erpnext.records["Item"]["ADJUSTMENT"]

    message = refusal(erpnext, refund_booking=True)

    assert "Item 'ADJUSTMENT' does not exist in ERPNext" in message


def test_refund_booking_on_passes_with_both_refund_items() -> None:
    check(FakeErpNext(ORDERS), refund_booking=True)


def refund_refusal(erpnext: FakeErpNext, orders: OrdersConfig = ORDERS) -> str:
    with pytest.raises(OrderSetupError) as raised:
        check_refund_setup(client_of(erpnext), orders)
    return str(raised.value)


def test_refund_setup_reads_only_the_refund_items() -> None:
    erpnext = FakeErpNext(ORDERS)

    check_refund_setup(client_of(erpnext), ORDERS)

    (request,) = erpnext.requests
    assert request.url.path == "/api/resource/Item"
    filters = json.loads(request.url.params["filters"])
    assert filters == [["name", "in", ["SHIPPING", "ADJUSTMENT"]]]


def test_refund_setup_names_every_unset_refund_item_without_reading() -> None:
    orders = replace(ORDERS, shipping_item=None, adjustment_item=None)
    erpnext = FakeErpNext(orders)

    message = refund_refusal(erpnext, orders)

    assert "orders.shipping_item is not set" in message
    assert "orders.adjustment_item is not set" in message
    assert erpnext.requests == []


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        (None, "does not exist in ERPNext"),
        ({"disabled": 1}, "is disabled"),
        ({"is_stock_item": 1}, "is a stock item"),
    ],
)
def test_refund_setup_names_an_unusable_adjustment_item(
    change: dict[str, object] | None, expected: str
) -> None:
    erpnext = FakeErpNext(ORDERS)
    if change is None:
        del erpnext.records["Item"]["ADJUSTMENT"]
    else:
        erpnext.records["Item"]["ADJUSTMENT"].update(change)

    assert f"Item 'ADJUSTMENT' {expected}" in refund_refusal(erpnext)


@pytest.mark.parametrize(
    ("doctype", "name"),
    [
        ("Company", "Example Company"),
        ("Cost Center", "Main - EX"),
        ("Customer Group", "Shopify Customers"),
        ("Customer", "Shopify Guest"),
        ("Account", "VAT DE - EX"),
        ("Account", "Shipping Income - EX"),
        ("Account", "PayPal - EX"),
        ("Item", "SHIPPING"),
    ],
)
def test_missing_master_or_account_is_named(doctype: str, name: str) -> None:
    erpnext = FakeErpNext(ORDERS)
    del erpnext.records[doctype][name]

    message = refusal(erpnext)

    assert f"{doctype} '{name}' does not exist in ERPNext" in message


def test_every_missing_account_is_named() -> None:
    erpnext = FakeErpNext(ORDERS)
    del erpnext.records["Account"]["VAT DE - EX"]
    del erpnext.records["Account"]["VAT FI - EX"]

    message = refusal(erpnext)

    assert "Account 'VAT DE - EX'" in message
    assert "Account 'VAT FI - EX'" in message


@pytest.mark.parametrize(
    ("doctype", "name", "change", "expected"),
    [
        ("Account", "Debtors - EX", {"disabled": 1}, "is disabled"),
        ("Account", "Sales - EX", {"is_group": 1}, "is a group"),
        (
            "Account",
            "VAT SE - EX",
            {"company": "Other Company"},
            "belongs to company 'Other Company', not 'Example Company'",
        ),
        (
            "Cost Center",
            "Main - EX",
            {"company": "Other Company"},
            "belongs to company 'Other Company'",
        ),
        ("Cost Center", "Main - EX", {"is_group": 1}, "is a group"),
        ("Customer Group", "Shopify Customers", {"is_group": 1}, "is a group"),
        ("Customer", "Shopify Guest", {"disabled": 1}, "is disabled"),
        ("Item", "ADJUSTMENT", {"disabled": 1}, "is disabled"),
        ("Item", "SHIPPING", {"is_stock_item": 1}, "is a stock item"),
    ],
)
def test_unusable_master_or_account_is_named_with_the_reason(
    doctype: str, name: str, change: dict[str, object], expected: str
) -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.records[doctype][name].update(change)

    message = refusal(erpnext)

    assert f"{doctype} '{name}' {expected}" in message


@pytest.mark.parametrize(
    ("account", "change", "expected"),
    [
        (
            "VAT DE - EX",
            {"account_type": "Income Account"},
            "the VAT account for DE, has account type 'Income Account', expected 'Tax'",
        ),
        (
            "Debtors - EX",
            {"account_type": "Payable"},
            "the debtors account, has account type 'Payable', expected 'Receivable'",
        ),
        (
            "Sales - EX",
            {"root_type": "Asset"},
            "the income account, has root type 'Asset', expected 'Income'",
        ),
        (
            "Shipping Income - EX",
            {"root_type": "Liability"},
            "the shipping income account, has root type 'Liability', expected 'Income'",
        ),
        (
            "PayPal - EX",
            {"account_type": "Receivable"},
            "the payment account for paypal, has account type 'Receivable', "
            "expected 'Bank' or 'Cash'",
        ),
        (
            "PayPal - EX",
            {"account_type": ""},
            "the payment account for paypal, has no account type, "
            "expected 'Bank' or 'Cash'",
        ),
    ],
)
def test_account_of_the_wrong_type_is_named_with_its_role(
    account: str, change: dict[str, object], expected: str
) -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.records["Account"][account].update(change)

    message = refusal(erpnext)

    assert f"Account '{account}', {expected}" in message
    assert message.count("Account '") == 1


def test_cash_account_takes_payments() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.records["Account"]["PayPal - EX"]["account_type"] = "Cash"

    check(erpnext)


def test_account_in_two_roles_must_fit_both() -> None:
    orders = replace(ORDERS, shipping_income_account="VAT DE - EX")
    erpnext = FakeErpNext(orders)
    erpnext.records["Account"]["VAT DE - EX"].update(
        {"account_type": "Tax", "root_type": "Liability"}
    )

    message = refusal(erpnext, orders)

    assert (
        "Account 'VAT DE - EX', the shipping income account, has root type "
        "'Liability', expected 'Income'"
    ) in message
    assert "the VAT account for DE" not in message


def test_unreadable_master_doctype_is_named() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.unreadable.add("Account")

    assert "cannot read Account" in refusal(erpnext)


def test_server_error_is_not_a_setup_refusal() -> None:
    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(failing))
    client = ErpNextClient.from_config(make_config(), http, sleep=lambda _seconds: None)

    with pytest.raises(ErpNextHTTPError) as raised:
        check_order_setup(client, ORDERS, refund_booking=False, work_orders=False)

    assert not isinstance(raised.value, OrderSetupError)


# Work Orders


WORK_ORDER = "MFG-WO-2026-00001"
STOCK_ENTRY = "MAT-STE-2026-00001"
MANUFACTURING_USER = "Manufacturing User"
COST_ACCOUNT_FIELD = "default_operating_cost_account"
GRANTED = {
    (doctype, perm)
    for doctype in ("Work Order", "Stock Entry")
    for perm in ("create", "submit")
}
HAS_PERMISSION = "frappe.client.has_permission"
GET_ROLES = "frappe.core.doctype.user.user.get_current_user_roles"
# Long enough that no test reaches it.
NO_DEADLINE = 3600.0


def work_orders(*, existing: bool = True) -> FakeErpNext:
    """A site that passes, but without the role if it has no documents."""
    erpnext = FakeErpNext(ORDERS)
    erpnext.records["Company"][ORDERS.company][COST_ACCOUNT_FIELD] = "Costs - EX"
    if existing:
        erpnext.records["Work Order"] = {WORK_ORDER: {}}
        erpnext.records["Stock Entry"] = {STOCK_ENTRY: {}}
        erpnext.granted = set(GRANTED)
    return erpnext


def check_work_orders(erpnext: FakeErpNext, within: float = NO_DEADLINE) -> None:
    check_work_order_setup(client_of(erpnext), ORDERS, time.monotonic() + within)


def work_order_refusal(erpnext: FakeErpNext) -> str:
    with pytest.raises(OrderSetupError) as raised:
        check_work_orders(erpnext)
    return str(raised.value)


def asked(erpnext: FakeErpNext) -> list[tuple[str, str]]:
    return [
        (r.url.path.rsplit("/", 1)[-1], r.url.params.get("perm_type", ""))
        for r in erpnext.requests
    ]


def client_through(
    handler: Callable[[httpx.Request], httpx.Response],
) -> ErpNextClient:
    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(handler))
    return ErpNextClient.from_config(make_config(), http, sleep=lambda _seconds: None)


def test_work_orders_pass_when_create_and_submit_are_granted() -> None:
    erpnext = work_orders()

    check_work_orders(erpnext)

    assert asked(erpnext) == [
        ("Work Order", ""),
        (HAS_PERMISSION, "create"),
        (HAS_PERMISSION, "submit"),
        ("Stock Entry", ""),
        (HAS_PERMISSION, "create"),
        (HAS_PERMISSION, "submit"),
        ("Company", ""),
    ]
    assert [
        (r.url.params["doctype"], r.url.params["docname"])
        for r in erpnext.requests
        if r.url.path.endswith(HAS_PERMISSION)
    ] == [("Work Order", WORK_ORDER)] * 2 + [("Stock Entry", STOCK_ENTRY)] * 2


@pytest.mark.parametrize(
    ("doctype", "plural"),
    [("Work Order", "Work Orders"), ("Stock Entry", "Stock Entries")],
)
@pytest.mark.parametrize(
    ("granted", "missing"),
    [
        ({"submit"}, "create"),
        ({"create"}, "submit"),
        (set(), "create or submit"),
    ],
)
def test_work_orders_name_each_missing_permission(
    doctype: str, plural: str, granted: set[str], missing: str
) -> None:
    erpnext = work_orders()
    erpnext.granted -= {(doctype, "create"), (doctype, "submit")}
    erpnext.granted |= {(doctype, perm) for perm in granted}

    assert work_order_refusal(erpnext) == (
        f"the connector's ERPNext user may not {missing} {plural};"
        f" grant it the {MANUFACTURING_USER} role"
    )


@pytest.mark.parametrize(
    ("doctype", "plural"),
    [("Work Order", "Work Orders"), ("Stock Entry", "Stock Entries")],
)
def test_work_orders_on_a_site_without_one_need_the_manufacturing_role(
    doctype: str, plural: str
) -> None:
    erpnext = work_orders()
    del erpnext.records[doctype]

    assert work_order_refusal(erpnext) == (
        f"the connector's ERPNext user lacks the {MANUFACTURING_USER} role,"
        f" which creating and submitting {plural} needs"
    )
    assert asked(erpnext).count((GET_ROLES, "")) == 1


def test_work_orders_on_a_site_without_one_pass_with_the_manufacturing_role() -> None:
    erpnext = work_orders(existing=False)
    erpnext.roles.append(MANUFACTURING_USER)

    check_work_orders(erpnext)


@pytest.mark.parametrize("doctype", ["Work Order", "Stock Entry", "Company"])
def test_work_orders_name_an_unreadable_doctype(doctype: str) -> None:
    erpnext = work_orders()
    erpnext.unreadable.add(doctype)

    assert work_order_refusal(erpnext) == (
        f"the connector's ERPNext user cannot read {doctype}"
    )


@pytest.mark.parametrize("account", [None, ""])
def test_work_orders_need_the_companys_operating_cost_account(
    account: str | None,
) -> None:
    erpnext = work_orders()
    erpnext.records["Company"][ORDERS.company][COST_ACCOUNT_FIELD] = account

    message = work_order_refusal(erpnext)

    assert f"Company '{ORDERS.company}' has no Default Operating Cost Account" in (
        message
    )
    assert COST_ACCOUNT_FIELD in message


def test_work_orders_need_the_company() -> None:
    erpnext = work_orders()
    del erpnext.records["Company"][ORDERS.company]

    assert work_order_refusal(erpnext) == (
        f"Company '{ORDERS.company}' does not exist in ERPNext"
    )


def test_work_orders_name_every_problem_at_once() -> None:
    erpnext = work_orders()
    erpnext.granted = set()
    erpnext.records["Company"][ORDERS.company][COST_ACCOUNT_FIELD] = None

    message = work_order_refusal(erpnext)

    assert "create or submit Work Orders" in message
    assert "create or submit Stock Entries" in message
    assert COST_ACCOUNT_FIELD in message


def test_work_orders_check_starts_no_read_past_its_deadline() -> None:
    erpnext = work_orders()

    with pytest.raises(ReadDeadlinePassed):
        check_work_orders(erpnext, within=0)

    assert erpnext.requests == []


# A site with documents takes seven reads, one without takes five.
@pytest.mark.parametrize(
    ("existing", "answered"),
    [*((True, n) for n in range(1, 7)), *((False, n) for n in range(1, 5))],
)
def test_work_orders_check_starts_no_read_once_the_deadline_passes(
    monkeypatch: pytest.MonkeyPatch, existing: bool, answered: int
) -> None:
    erpnext = work_orders(existing=existing)
    erpnext.roles.append(MANUFACTURING_USER)
    monkeypatch.setattr(time, "monotonic", lambda: float(len(erpnext.requests)))

    with pytest.raises(ReadDeadlinePassed):
        check_work_order_setup(client_of(erpnext), ORDERS, float(answered))

    assert len(erpnext.requests) == answered


@pytest.mark.parametrize("failing", range(7))
def test_work_orders_server_error_is_not_a_setup_refusal(failing: int) -> None:
    erpnext = work_orders()
    reads = 0

    def fails_from(request: httpx.Request) -> httpx.Response:
        nonlocal reads
        reads += 1
        return erpnext(request) if reads <= failing else httpx.Response(500)

    with pytest.raises(ErpNextHTTPError) as raised:
        check_work_order_setup(
            client_through(fails_from), ORDERS, time.monotonic() + NO_DEADLINE
        )

    assert raised.value.status == 500


@pytest.mark.parametrize("doctype", ["Work Order", "Stock Entry"])
def test_work_orders_lost_permission_answer_is_not_a_setup_refusal(
    doctype: str,
) -> None:
    erpnext = work_orders()

    def loses_the_answer(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("doctype") == doctype:
            raise httpx.ReadTimeout("timed out", request=request)
        return erpnext(request)

    with pytest.raises(ErpNextTransportError):
        check_work_order_setup(
            client_through(loses_the_answer), ORDERS, time.monotonic() + NO_DEADLINE
        )


# Work Orders at start-up


def test_work_orders_off_need_no_account_or_permission() -> None:
    erpnext = FakeErpNext(ORDERS)

    check(erpnext, work_orders=False)

    assert (HAS_PERMISSION, "create") not in asked(erpnext)


def test_work_orders_on_with_everything_in_place_pass() -> None:
    check(work_orders(), work_orders=True)


def test_work_orders_on_are_checked_with_the_rest_of_the_setup() -> None:
    erpnext = work_orders()
    erpnext.granted.remove(("Stock Entry", "submit"))
    erpnext.records["Company"][ORDERS.company][COST_ACCOUNT_FIELD] = None
    erpnext.fields["Sales Order"].remove(CONNECTOR_KEY_FIELD)

    message = refusal(erpnext, work_orders=True)

    assert f"field {CONNECTOR_KEY_FIELD} on Sales Order" in message
    assert "may not submit Stock Entries" in message
    assert COST_ACCOUNT_FIELD in message


def test_a_problem_two_checks_find_is_named_once() -> None:
    erpnext = work_orders()
    erpnext.unreadable |= {"Stock Entry", "Company"}

    message = refusal(erpnext, work_orders=True)

    assert message.count("cannot read Stock Entry") == 1
    assert message.count("cannot read Company") == 1
