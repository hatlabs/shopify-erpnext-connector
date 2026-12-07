import httpx
import pytest
from helpers import ERPNEXT_URL, FakeErpNext, make_config, make_orders_config

from shopify_erpnext_connector.erpnext import ErpNextClient, ErpNextHTTPError
from shopify_erpnext_connector.order_checks import (
    CONNECTOR_KEY_FIELD,
    CUSTOM_FIELDS,
    OrderSetupError,
    check_order_setup,
)

ORDERS = make_orders_config()
# Company, Cost Center, Customer Group, Customer, Account and Item.
MASTER_DOCTYPES = 6


def check(erpnext: FakeErpNext) -> None:
    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(erpnext))
    client = ErpNextClient(make_config(), http, sleep=lambda _seconds: None)
    check_order_setup(client, ORDERS)


def refusal(erpnext: FakeErpNext) -> str:
    with pytest.raises(OrderSetupError) as raised:
        check(erpnext)
    return str(raised.value)


def test_complete_setup_passes_without_probing_fields_one_by_one() -> None:
    erpnext = FakeErpNext(ORDERS)

    check(erpnext)

    assert len(erpnext.requests) == len(CUSTOM_FIELDS) + MASTER_DOCTYPES


def test_custom_fields_cover_every_document_the_connector_writes() -> None:
    assert {
        doctype
        for doctype, fields in CUSTOM_FIELDS.items()
        if CONNECTOR_KEY_FIELD in fields
    } == {
        "Sales Order",
        "Sales Invoice",
        "Payment Entry",
        "Journal Entry",
        "Delivery Note",
        "Customer",
        "Address",
    }
    assert "shopify_fulfillment_id" in CUSTOM_FIELDS["Delivery Note"]
    assert "shopify_customer_id" in CUSTOM_FIELDS["Customer"]
    for doctype in ["Sales Order", "Sales Invoice", "Delivery Note"]:
        assert {"shopify_order_id", "shopify_order_number"} <= set(
            CUSTOM_FIELDS[doctype]
        )


@pytest.mark.parametrize(
    ("doctype", "field"),
    [
        ("Sales Order", CONNECTOR_KEY_FIELD),
        ("Address", CONNECTOR_KEY_FIELD),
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
    assert message.count("field ") == 1


def test_every_missing_field_is_named() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.fields["Sales Invoice"].remove(CONNECTOR_KEY_FIELD)
    erpnext.fields["Sales Invoice"].remove("shopify_order_number")

    message = refusal(erpnext)

    assert f"field {CONNECTOR_KEY_FIELD} on Sales Invoice" in message
    assert "field shopify_order_number on Sales Invoice" in message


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
    erpnext.unreadable.add("Journal Entry")

    message = refusal(erpnext)

    assert "cannot read Journal Entry" in message
    assert "field" not in message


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


def test_unreadable_master_doctype_is_named() -> None:
    erpnext = FakeErpNext(ORDERS)
    erpnext.unreadable.add("Account")

    assert "cannot read Account" in refusal(erpnext)


def test_server_error_is_not_a_setup_refusal() -> None:
    def failing(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(failing))
    client = ErpNextClient(make_config(), http, sleep=lambda _seconds: None)

    with pytest.raises(ErpNextHTTPError) as raised:
        check_order_setup(client, ORDERS)

    assert not isinstance(raised.value, OrderSetupError)
