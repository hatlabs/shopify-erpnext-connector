"""Booking connector-owned Shopify orders in ERPNext.

An order's placement agreement becomes a Customer and its addresses, a
submitted Sales Order and its first submitted Sales Invoice; each successful
sale or capture becomes a Payment Entry against that invoice. Amounts are
Shopify's: net item rates, Shopify's tax amounts as Actual rows on the
destination country's VAT account, shipping as an Actual row on the shipping
income account. A draft whose ERPNext-computed totals differ from Shopify's
by a cent is not submitted.

Each successful Shopify fulfillment becomes a submitted Delivery Note against
the Sales Order, with the fulfilled quantities: a fulfilled line item has the
item code the placement was booked with, as the order's record keeps it, and
its quantity is spread over the Sales Order's rows of that item, in row
order, against what each has left to deliver. A Delivery Note already
submitted by hand for the fulfillment stands in for the connector's. A
Delivery Note refused for too little stock keeps its draft and is retried
with the order's backoff, as a stock shortfall whose email waits; it holds
back the order's later fulfillments, never its payments, and never a
cancellation, which makes no Delivery Note. A fulfillment cancelled after its
Delivery Note has the connector's Delivery Note cancelled, which returns its
quantities to the Sales Order, before the order's other fulfillments are
booked; one made by hand is left. Cancelled while its Delivery Note waits for
stock, the draft is deleted. A fulfillment beyond what is left to deliver
names the submitted Delivery Notes of the order's cancelled fulfillments,
which a replacement fulfillment needs cancelled. A fulfillment booked, or a
Delivery Note cancelled, after the connector closed the Sales Order reopens
it first, since ERPNext neither takes nor cancels a Delivery Note against a
Closed Sales Order, and marks the order so that the close check closes it
again; no other Sales Order is reopened.

Building the documents from Shopify's data is kept apart from the I/O
that looks up and writes them. Every write is keyed (`insert_once`), so a
placement that fails halfway resumes where it stopped. Problems and the
per-order record hold identifiers and amounts; ERPNext's own refusal texts,
which can name customers, go to the purged order messages.
"""

import json
import logging
import re
import sqlite3
import unicodedata
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from decimal import Decimal, InvalidOperation
from enum import Enum
from http import HTTPStatus

from shopify_erpnext_connector.bindings import load_bindings
from shopify_erpnext_connector.closing import (
    REOPENED_RECORD_ACTION,
    closed_by_connector,
)
from shopify_erpnext_connector.config import EU_MEMBER_STATES, Config, OrdersConfig
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
    ErpNextDuplicateKeyError,
    ErpNextError,
    ErpNextHTTPError,
    ErpNextKeyCancelledError,
    ErpNextKeyNotStoredError,
    ErpNextOutcomeUnknownError,
    ErpNextTransportError,
    ErpNextValidationError,
    FrappeErrorDetail,
    HeldDraft,
    TotalsCheck,
)
from shopify_erpnext_connector.intake import (
    CANCELLED_STATE,
    ORDER_REASON,
    Classification,
    EventStatus,
    RecordEntry,
    Source,
    StoredEvent,
    StoredOrder,
    Stream,
    append_record,
    is_order_change,
    mark_close_check,
    order_events,
    order_record,
    stored_order,
)
from shopify_erpnext_connector.problems import (
    EVENT_KEY_DETAIL,
    Problem,
    ProblemKind,
    record_check,
    record_found,
)
from shopify_erpnext_connector.store import (
    OrderMode,
    OrderSettings,
    transaction,
    utc_timestamp,
)

_log = logging.getLogger(__name__)

# Frappe's default length of a Data field, and of a document's name.
FRAPPE_DATA_LENGTH = 140
ADDRESS_LINE_LENGTH = 240
# ERPNext names an Address "<title>-<type>" and a Customer by its name, adding
# "-N" or " - N" on a clash; the generated name must fit the name column.
_CLASH_ROOM = 99999
ADDRESS_TITLE_LENGTH = FRAPPE_DATA_LENGTH - len(f"-Shipping-{_CLASH_ROOM}")
CUSTOMER_NAME_LENGTH = FRAPPE_DATA_LENGTH - len(f" - {_CLASH_ROOM}")
CENT = Decimal("0.01")
_PERCENT = 100

# VAT ID prefixes of the EU member states: Greece uses EL, Northern Ireland XI.
_VAT_PREFIXES = (EU_MEMBER_STATES - {"GR"}) | {"EL", "XI"}
_VAT_ID = re.compile(r"([A-Z]{2})([0-9A-Z]{2,12})")
_VAT_ID_NOISE = re.compile(r"[\s.\-]")
_SPACES = re.compile(r"\s+")

_PRODUCT = "PRODUCT"
_SHIPPING = "SHIPPING"
_ORDER_ACTION = "ORDER"
_UNSUPPORTED_LINES = {
    "GIFT_CARD": "The order sells a gift card",
    "TIP": "The order carries a tip",
    "DUTY": "The order carries a duty",
}

# Passes in a row without an ERPNext answer for an order (an unknown write
# outcome, a server or transport error) after which the operator is told.
UNANSWERED_ALERT_AFTER = 8

# The ERPNext totals checked against Shopify's before a draft is submitted.
_NET_TOTAL = "net_total"
_TAXES_TOTAL = "total_taxes_and_charges"
_GRAND_TOTAL = "grand_total"


class BookingBlocked(Exception):
    """The order cannot be booked as Shopify recorded it; `reasons` say why.

    Reasons hold identifiers only, never names or addresses.
    """

    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = tuple(reasons)


@dataclass(frozen=True)
class Address:
    title: str
    line1: str
    line2: str
    city: str
    pincode: str
    state: str
    country_code: str

    def same_place(self, other: "Address") -> bool:
        return self._place() == other._place()

    def _place(self) -> tuple[str, ...]:
        return (
            self.line1,
            self.line2,
            self.city,
            self.pincode,
            self.state,
            self.country_code,
        )


@dataclass(frozen=True)
class Buyer:
    """Who placed the order, as cleaned for ERPNext.

    `customer_id` is the numeric Shopify customer ID, None for a guest.
    `vat_id` is None when missing or invalid; `vat_id_invalid` tells which.
    `truncated` names the fields cut to ERPNext's length.
    """

    customer_id: str | None
    name: str
    vat_id: str | None
    vat_id_invalid: bool
    billing: Address | None
    shipping: Address | None
    truncated: tuple[str, ...]

    @property
    def destination(self) -> str | None:
        """The country the order goes to: shipping's, else billing's."""
        for address in (self.shipping, self.billing):
            if address is not None and address.country_code:
                return address.country_code
        return None


@dataclass(frozen=True)
class Line:
    item_code: str
    qty: int
    rate: Decimal


@dataclass(frozen=True)
class TaxRow:
    """An Actual row: ERPNext keeps its amount as entered."""

    account: str
    description: str
    amount: Decimal


@dataclass(frozen=True)
class Totals:
    net_total: Decimal
    taxes: Decimal
    grand_total: Decimal

    def fields(self) -> dict[str, Decimal]:
        """The totals by the name of ERPNext's field."""
        return {
            _NET_TOTAL: self.net_total,
            _TAXES_TOTAL: self.taxes,
            _GRAND_TOTAL: self.grand_total,
        }

    def as_record(self) -> dict[str, str]:
        return {field: str(value) for field, value in self.fields().items()}


@dataclass(frozen=True)
class Placement:
    """The documents' content for an order's placement agreement."""

    order_id: str
    order_name: str
    currency: str
    buyer: Buyer
    lines: tuple[Line, ...]
    taxes: tuple[TaxRow, ...]
    totals: Totals
    # The tax Shopify charged on the sales, shipping's included.
    tax: Decimal
    # Why the order is flagged under R25, if it is.
    vat_notice: str | None


@dataclass(frozen=True)
class Parties:
    """The ERPNext names the order's documents point to."""

    customer: str
    billing_address: str | None
    shipping_address: str | None
    tax_id: str | None


def shopify_totals(payload: Mapping[str, object]) -> dict[str, str]:
    """Shopify's totals of the order at its placement, in shop money, as far
    as the payload holds them: the original grand total, and the tax total
    unless a later agreement may have changed it."""
    totals: dict[str, str] = {}
    grand_total = _shop_amount(payload.get("originalTotalPriceSet"))
    if grand_total is not None:
        totals[SHOPIFY_GRAND_TOTAL] = grand_total
    agreements = payload.get("agreements")
    tax = _shop_amount(payload.get("totalTaxSet"))
    if tax is not None and isinstance(agreements, list) and len(agreements) == 1:
        totals[SHOPIFY_TAX] = tax
    return totals


def _shop_amount(value: object) -> str | None:
    shop = value.get("shopMoney") if isinstance(value, dict) else None
    amount = shop.get("amount") if isinstance(shop, dict) else None
    return amount if isinstance(amount, str) else None


def read_buyer(payload: Mapping[str, object]) -> Buyer:
    """The buyer of an order payload as order intake stored it."""
    truncated: list[str] = []
    customer = payload.get("customer")
    customer_id: str | None = None
    name = ""
    raw_vat: object = None
    if isinstance(customer, dict):
        gid = customer.get("id")
        if isinstance(gid, str) and gid.rpartition("/")[2].isdigit():
            customer_id = gid.rpartition("/")[2]
        full = f"{_raw(customer, 'firstName')} {_raw(customer, 'lastName')}"
        name = _bounded(full, "customer name", truncated, CUSTOMER_NAME_LENGTH)
        settings = customer.get("taxSettings")
        if isinstance(settings, dict):
            raw_vat = settings.get("taxId")
    billing = _address(payload.get("billingAddress"), "billing", truncated)
    shipping = _address(payload.get("shippingAddress"), "shipping", truncated)
    if not name:
        company = billing.title if billing is not None else ""
        name = company or f"Shopify customer {customer_id or 'guest'}"
    vat_id = _vat_id(raw_vat)
    return Buyer(
        customer_id=customer_id,
        name=name,
        vat_id=vat_id,
        vat_id_invalid=vat_id is None and isinstance(raw_vat, str) and bool(raw_vat),
        billing=billing,
        shipping=shipping,
        truncated=tuple(truncated),
    )


def product_item_codes(sales: Sequence[object], bound: Mapping[str, str]) -> list[str]:
    """The item codes the order's product sales are bound to, each once."""
    codes: list[str] = []
    for sale in sales:
        if isinstance(sale, dict) and sale.get("lineType") == _PRODUCT:
            code = bound.get(_variant_id(sale) or "")
            if code is not None and code not in codes:
                codes.append(code)
    return codes


def plan_placement(
    order_id: str,
    order_name: str,
    sales: Sequence[object],
    buyer: Buyer,
    bound: Mapping[str, str],
    sales_items: Collection[str],
    orders: OrdersConfig,
) -> Placement:
    """The documents' content for the placement's sales.

    `bound` maps variant ID to item code; `sales_items` are the item codes
    that are enabled sales items. Raises `BookingBlocked` listing every
    reason the order cannot be booked.
    """
    reasons: list[str] = []
    currencies: set[str] = set()
    lines: list[Line] = []
    taxes: list[TaxRow] = []
    country = buyer.destination
    eu = country in EU_MEMBER_STATES
    vat_account = orders.vat_accounts.get(country or "")
    net_total = Decimal(0)
    tax_total = Decimal(0)
    grand_total = Decimal(0)

    def vat_row(sale: Mapping[str, object], tax: Decimal, what: str) -> None:
        if tax == 0:
            return
        if vat_account is None:
            where = country or "an unknown country"
            reason = f"The order goes to {where}, outside the EU, but carries tax"
            if reason not in reasons:
                reasons.append(reason)
            return
        taxes.append(TaxRow(vat_account, f"{_tax_title(sale)}: {what}", tax))

    for sale in sales:
        if not isinstance(sale, dict):
            raise BookingBlocked(["Shopify's sale has an unexpected shape"])
        line_type = sale.get("lineType")
        if line_type not in (_PRODUCT, _SHIPPING):
            reasons.append(
                _UNSUPPORTED_LINES.get(
                    str(line_type), f"The order has a line of type {line_type}"
                )
            )
            continue
        if sale.get("actionType") != _ORDER_ACTION:
            reasons.append("The order's placement holds a return")
            continue
        total, currency = _money(sale, "totalAmount")
        tax, tax_currency = _money(sale, "totalTaxAmount")
        currencies |= {currency, tax_currency}
        net = total - tax
        grand_total += total
        tax_total += tax
        if line_type == _SHIPPING:
            if net != 0:
                taxes.append(
                    TaxRow(
                        orders.shipping_income_account,
                        _bounded_plain(f"Shipping: {_shipping_title(sale)}"),
                        net,
                    )
                )
            vat_row(sale, tax, "shipping")
            continue
        variant = _variant_id(sale)
        if variant is None:
            reasons.append("A line has no Shopify variant (a custom item)")
            continue
        code = bound.get(variant)
        if code is None:
            sku = _sku(sale) or "(none)"
            reasons.append(f"SKU {sku} is not bound to an ERPNext Item")
            continue
        if code not in sales_items:
            reasons.append(f"Item {code} is not an enabled sales item")
            continue
        qty = sale.get("quantity")
        if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
            raise BookingBlocked(["Shopify's sale has an unexpected quantity"])
        net_total += net
        lines.extend(Line(code, q, rate) for q, rate in split_rate(net, qty))
        vat_row(sale, tax, code)
    if len(currencies) > 1:
        reasons.append("The order's amounts are in more than one currency")
    if reasons:
        raise BookingBlocked(reasons)
    taxes_total = grand_total - net_total
    notice = None
    if eu and tax_total == 0 and grand_total != 0 and buyer.vat_id is None:
        notice = (
            "The order's VAT ID fails validation"
            if buyer.vat_id_invalid
            else "The order has no VAT ID"
        )
    return Placement(
        order_id=order_id,
        order_name=order_name,
        currency=currencies.pop() if currencies else "",
        buyer=buyer,
        lines=tuple(lines),
        taxes=tuple(taxes),
        totals=Totals(net_total, taxes_total, grand_total),
        tax=tax_total,
        vat_notice=notice,
    )


def split_rate(net: Decimal, qty: int) -> list[tuple[int, Decimal]]:
    """Rows of (quantity, unit rate) whose amounts add up to `net` exactly.

    ERPNext keeps rates to the cent; a net that does not divide by the
    quantity becomes two rows a cent apart.
    """
    cents = int(net / CENT)
    base, extra = divmod(cents, qty)
    rows = [(qty - extra, base * CENT)]
    if extra:
        rows.append((extra, (base + 1) * CENT))
    return [(q, rate) for q, rate in rows if q > 0]


def customer_body(buyer: Buyer, orders: OrdersConfig) -> Document:
    body: Document = {
        "customer_name": buyer.name,
        "customer_type": "Individual",
        "customer_group": orders.customer_group,
        "shopify_customer_id": buyer.customer_id,
    }
    if buyer.vat_id is not None:
        body["tax_id"] = buyer.vat_id
    return body


def address_body(
    address: Address, address_type: str, customer: str, country: str
) -> Document:
    """`country` is the name of ERPNext's Country, not Shopify's code."""
    return {
        "address_title": address.title or customer[:ADDRESS_TITLE_LENGTH].rstrip(),
        "address_type": address_type,
        "address_line1": address.line1,
        "address_line2": address.line2,
        "city": address.city,
        "pincode": address.pincode,
        "state": address.state,
        "country": country,
        "links": [{"link_doctype": "Customer", "link_name": customer}],
    }


def sales_order_body(
    placement: Placement,
    parties: Parties,
    posting_date: str,
    orders: OrdersConfig,
    warehouse: str,
) -> Document:
    body = _selling_body(placement, parties, orders)
    body |= {
        "naming_series": orders.naming_series.sales_order,
        "transaction_date": posting_date,
        "delivery_date": posting_date,
        "order_type": "Sales",
        "set_warehouse": warehouse,
        "items": [
            {
                "item_code": line.item_code,
                "qty": line.qty,
                "rate": float(line.rate),
                "warehouse": warehouse,
                "delivery_date": posting_date,
            }
            for line in placement.lines
        ],
    }
    return body


def sales_invoice_body(
    placement: Placement,
    parties: Parties,
    posting_date: str,
    orders: OrdersConfig,
    sales_order: str,
    sales_order_items: Sequence[str],
) -> Document:
    """`sales_order_items` name the Sales Order's rows, in line order."""
    if len(sales_order_items) != len(placement.lines):
        raise ValueError("the Sales Order's rows do not match the order's lines")
    body = _selling_body(placement, parties, orders)
    body |= {
        "naming_series": orders.naming_series.sales_invoice,
        "posting_date": posting_date,
        "set_posting_time": 1,
        "due_date": posting_date,
        "debit_to": orders.debtors_account,
        "update_stock": 0,
        "items": [
            {
                "item_code": line.item_code,
                "qty": line.qty,
                "rate": float(line.rate),
                "income_account": orders.income_account,
                "cost_center": orders.cost_center,
                "sales_order": sales_order,
                "so_detail": so_detail,
            }
            for line, so_detail in zip(placement.lines, sales_order_items, strict=True)
        ],
    }
    return body


def payment_entry_body(
    *,
    customer: str,
    amount: Decimal,
    allocated: Decimal,
    account: str,
    invoice: str,
    reference: str,
    posting_date: str,
    orders: OrdersConfig,
) -> Document:
    """A received payment; `allocated` of it settles the invoice."""
    body: Document = {
        "naming_series": orders.naming_series.payment_entry,
        "payment_type": "Receive",
        "company": orders.company,
        "posting_date": posting_date,
        "party_type": "Customer",
        "party": customer,
        "paid_from": orders.debtors_account,
        "paid_to": account,
        "paid_amount": float(amount),
        "received_amount": float(amount),
        "reference_no": reference,
        "reference_date": posting_date,
        "cost_center": orders.cost_center,
        "references": [],
    }
    if allocated > 0:
        body["references"] = [
            {
                "reference_doctype": "Sales Invoice",
                "reference_name": invoice,
                "allocated_amount": float(allocated),
            }
        ]
    return body


@dataclass(frozen=True)
class OrderRow:
    """A Sales Order row and the quantity it has left to deliver."""

    name: str
    item_code: str
    rate: float
    undelivered: Decimal


@dataclass(frozen=True)
class SalesOrder:
    """What a Delivery Note copies from its Sales Order."""

    name: str
    customer: str
    currency: str
    billing_address: str | None
    shipping_address: str | None
    rows: tuple[OrderRow, ...]


def placed_line_items(
    sales: Sequence[object], bound: Mapping[str, str]
) -> dict[str, str]:
    """The item code each of the placement's product line items is bound to,
    by Shopify line item ID."""
    placed: dict[str, str] = {}
    for sale in sales:
        if isinstance(sale, dict) and sale.get("lineType") == _PRODUCT:
            line = sale.get("lineItem")
            line_id = line.get("id") if isinstance(line, dict) else None
            code = bound.get(_variant_id(sale) or "")
            if isinstance(line_id, str) and code is not None:
                placed[line_id] = code
    return placed


def fulfilled_lines(
    placed: Mapping[str, str], fulfilled: Mapping[str, object]
) -> list[tuple[str, int]]:
    """The item codes a fulfillment ships with their quantities, each once.

    `placed` maps the placement's line item IDs to the item codes they were
    booked as; `fulfilled` is the fulfillment as order intake stored it.
    Raises `BookingBlocked` for a line item outside the placement.
    """
    items = fulfilled.get("fulfillmentLineItems")
    nodes = items.get("nodes") if isinstance(items, dict) else None
    if not isinstance(nodes, list) or not nodes:
        raise BookingBlocked(["Shopify's fulfillment has an unexpected shape"])
    reasons: list[str] = []
    quantities: dict[str, int] = {}
    for node in nodes:
        line = node.get("lineItem") if isinstance(node, dict) else None
        line_id = line.get("id") if isinstance(line, dict) else None
        qty = node.get("quantity") if isinstance(node, dict) else None
        if (
            not isinstance(line_id, str)
            or not isinstance(qty, int)
            or isinstance(qty, bool)
            or qty <= 0
        ):
            raise BookingBlocked(["Shopify's fulfillment has an unexpected shape"])
        code = placed.get(line_id)
        if code is None:
            reasons.append(
                f"Shopify line item {line_id.rpartition('/')[2]} is not in the"
                " order's placement, so not on its Sales Order"
            )
            continue
        quantities[code] = quantities.get(code, 0) + qty
    if reasons:
        raise BookingBlocked(reasons)
    return list(quantities.items())


def allocate_delivery(
    lines: Sequence[tuple[str, int]], sales_order: SalesOrder
) -> list[tuple[OrderRow, Decimal]]:
    """Each item's fulfilled quantity spread over the Sales Order's rows of
    that item, in row order, against what each has left to deliver.

    Raises `BookingBlocked` for an item fulfilled beyond what is left.
    """
    allocated: list[tuple[OrderRow, Decimal]] = []
    reasons: list[str] = []
    for code, qty in lines:
        left = Decimal(qty)
        rows = [row for row in sales_order.rows if row.item_code == code]
        for row in rows:
            taken = min(left, row.undelivered)
            if taken > 0:
                allocated.append((row, taken))
                left -= taken
        if left > 0:
            undelivered = sum((row.undelivered for row in rows), Decimal(0))
            reasons.append(
                _beyond(code, qty, undelivered, f"Sales Order {sales_order.name}")
            )
    if reasons:
        raise BookingBlocked(reasons)
    return allocated


def _beyond(code: str, qty: int, left: Decimal, sales_order: str) -> str:
    return (
        f"Item {code}: {qty} fulfilled, {_quantity(left)} left to deliver"
        f" on {sales_order}"
    )


def delivery_note_body(
    *,
    order_id: str,
    order_name: str,
    fulfillment_id: str,
    sales_order: SalesOrder,
    allocated: Sequence[tuple[OrderRow, Decimal]],
    orders: OrdersConfig,
    warehouse: str,
) -> Document:
    """A Delivery Note without a posting date: ERPNext dates it when it is
    submitted, so one that waited for stock is not dated before the stock.
    Without tax rows, which post nothing on a Delivery Note; the rates are
    the Sales Order's, which ERPNext can be set to require."""
    body: Document = {
        "naming_series": orders.naming_series.delivery_note,
        "company": orders.company,
        "customer": sales_order.customer,
        "currency": sales_order.currency,
        "ignore_pricing_rule": 1,
        "disable_rounded_total": 1,
        "shopify_order_id": order_id,
        "shopify_order_number": order_name,
        "shopify_fulfillment_id": fulfillment_id,
        "set_warehouse": warehouse,
        "items": [
            {
                "item_code": row.item_code,
                "qty": float(qty),
                "rate": row.rate,
                "warehouse": warehouse,
                "against_sales_order": sales_order.name,
                "so_detail": row.name,
            }
            for row, qty in allocated
        ],
    }
    if sales_order.billing_address is not None:
        body["customer_address"] = sales_order.billing_address
    if sales_order.shipping_address is not None:
        body["shipping_address_name"] = sales_order.shipping_address
    return body


def totals_match(expected: Totals) -> TotalsCheck:
    """Whether a draft's computed totals equal Shopify's to the cent."""
    return _fields_match(expected.fields())


def _fields_match(wanted: Mapping[str, Decimal]) -> TotalsCheck:
    def check(doc: Document) -> bool:
        return not differing_totals(doc, wanted)

    return check


def differing_totals(
    doc: Document, wanted: Mapping[str, Decimal], source: str = "Shopify"
) -> list[str]:
    """Each field whose value differs, with ERPNext's value and the wanted
    one, named by its `source`."""
    found = ((field, cents(doc.get(field)), value) for field, value in wanted.items())
    return [
        f"{field} {computed}, {source} {value}"
        for field, computed, value in found
        if computed != value
    ]


def cents(value: object) -> Decimal | None:
    """ERPNext's float as a decimal to the cent, None if it is no number."""
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    return Decimal(str(value)).quantize(CENT)


def parse_amount(text: object) -> Decimal:
    """A Shopify money amount to the cent; raises BookingBlocked otherwise."""
    if not isinstance(text, str):
        raise BookingBlocked(["Shopify's amount has an unexpected shape"])
    try:
        value = Decimal(text)
    except InvalidOperation:
        raise BookingBlocked(["Shopify's amount has an unexpected shape"]) from None
    if not value.is_finite() or value != value.quantize(CENT):
        raise BookingBlocked(["Shopify's amount is not in whole cents"])
    return value.quantize(CENT)


def _selling_body(
    placement: Placement, parties: Parties, orders: OrdersConfig
) -> Document:
    body: Document = {
        "company": orders.company,
        "customer": parties.customer,
        "currency": placement.currency,
        "ignore_pricing_rule": 1,
        "disable_rounded_total": 1,
        "shopify_order_id": placement.order_id,
        "shopify_order_number": placement.order_name,
        "taxes": [
            {
                "charge_type": "Actual",
                "account_head": row.account,
                "description": row.description,
                "tax_amount": float(row.amount),
                "cost_center": orders.cost_center,
            }
            for row in placement.taxes
        ],
    }
    if parties.billing_address is not None:
        body["customer_address"] = parties.billing_address
    if parties.shipping_address is not None:
        body["shipping_address_name"] = parties.shipping_address
    if parties.tax_id is not None:
        body["tax_id"] = parties.tax_id
    return body


def _money(sale: Mapping[str, object], key: str) -> tuple[Decimal, str]:
    node = sale.get(key)
    shop = node.get("shopMoney") if isinstance(node, dict) else None
    if not isinstance(shop, dict):
        raise BookingBlocked(["Shopify's sale has an unexpected shape"])
    currency = shop.get("currencyCode")
    if not isinstance(currency, str):
        raise BookingBlocked(["Shopify's sale has an unexpected shape"])
    return parse_amount(shop.get("amount")), currency


def _quantity(value: Decimal) -> str:
    """A quantity without trailing zeros: ERPNext's 2.0 as 2."""
    return f"{value.normalize():f}"


def _variant_id(sale: Mapping[str, object]) -> str | None:
    line_item = sale.get("lineItem")
    variant = line_item.get("variant") if isinstance(line_item, dict) else None
    found = variant.get("id") if isinstance(variant, dict) else None
    return found if isinstance(found, str) else None


def _sku(sale: Mapping[str, object]) -> str | None:
    line_item = sale.get("lineItem")
    sku = line_item.get("sku") if isinstance(line_item, dict) else None
    return _bounded_plain(sku) if isinstance(sku, str) and sku.strip() else None


def _shipping_title(sale: Mapping[str, object]) -> str:
    line = sale.get("shippingLine")
    title = line.get("title") if isinstance(line, dict) else None
    return title if isinstance(title, str) and title.strip() else "shipping"


def _tax_title(sale: Mapping[str, object]) -> str:
    """The first tax line's title and rate, such as 'VAT 25.5%'."""
    taxes = sale.get("taxes")
    first = taxes[0] if isinstance(taxes, list) and taxes else None
    line = first.get("taxLine") if isinstance(first, dict) else None
    if not isinstance(line, dict):
        return "VAT"
    title = line.get("title")
    rate = line.get("rate")
    words = [_clean(title) if isinstance(title, str) else "VAT"]
    if isinstance(rate, int | float) and not isinstance(rate, bool):
        percent = (Decimal(str(rate)) * _PERCENT).normalize()
        words.append(f"{percent:f}%")
    return " ".join(word for word in words if word)


def _address(node: object, kind: str, truncated: list[str]) -> Address | None:
    if not isinstance(node, dict):
        return None
    title = f"{_raw(node, 'firstName')} {_raw(node, 'lastName')}"
    company = _raw(node, "company")
    country = _raw(node, "countryCodeV2").strip().upper()
    return Address(
        title=_bounded(
            company or title, f"{kind} address title", truncated, ADDRESS_TITLE_LENGTH
        ),
        line1=_bounded(
            _raw(node, "address1"),
            f"{kind} address line 1",
            truncated,
            ADDRESS_LINE_LENGTH,
        ),
        line2=_bounded(
            _raw(node, "address2"),
            f"{kind} address line 2",
            truncated,
            ADDRESS_LINE_LENGTH,
        ),
        city=_bounded(_raw(node, "city"), f"{kind} address city", truncated),
        pincode=_bounded(_raw(node, "zip"), f"{kind} address postal code", truncated),
        state=_bounded(_raw(node, "provinceCode"), f"{kind} address state", truncated),
        country_code=country if len(country) == 2 and country.isalpha() else "",
    )


def _raw(node: Mapping[str, object], key: str) -> str:
    value = node.get(key)
    return value if isinstance(value, str) else ""


def _bounded(
    value: str, label: str, truncated: list[str], length: int = FRAPPE_DATA_LENGTH
) -> str:
    """Text cleaned and cut to `length`; a cut is noted by `label`."""
    cleaned = _clean(value)
    if len(cleaned) > length:
        truncated.append(label)
        return cleaned[:length].rstrip()
    return cleaned


def _bounded_plain(value: str) -> str:
    return _clean(value)[:FRAPPE_DATA_LENGTH].rstrip()


def _clean(value: str) -> str:
    """Without control and format characters, whitespace runs as one space."""
    kept = "".join(
        " " if ch.isspace() else ch
        for ch in value
        if ch.isspace() or unicodedata.category(ch)[0] != "C"
    )
    return _SPACES.sub(" ", kept).strip()


def _vat_id(value: object) -> str | None:
    """The VAT ID in its canonical form, or None if it is not a valid one."""
    if not isinstance(value, str):
        return None
    candidate = _VAT_ID_NOISE.sub("", value).upper()
    match = _VAT_ID.fullmatch(candidate)
    if (
        match is None
        or match.group(1) not in _VAT_PREFIXES
        or not any(ch.isdigit() for ch in match.group(2))
    ):
        return None
    return candidate


# Applying the ledger's events in ERPNext.


@dataclass(frozen=True)
class BookingPass:
    """The orders whose event failed in this pass, those that moved on
    without a failure, and those ERPNext gave no answer for. `ended` is set
    when a server or transport error stopped the pass before later orders."""

    failed: tuple[str, ...] = ()
    progressed: tuple[str, ...] = ()
    unsettled: tuple[str, ...] = ()
    ended: bool = False


class _Outcome(Enum):
    APPLIED = "applied"
    FAILED = "failed"
    # Nothing to do yet: before the settle time.
    WAITING = "waiting"
    # A write's outcome is unknown; later orders go on.
    UNSETTLED = "unsettled"
    # A server or transport error, which later orders would hit too.
    ENDED = "ended"


# Of an order's two streams, the outcome reported is the earlier one here.
_OUTCOME_RANK = (
    _Outcome.ENDED,
    _Outcome.UNSETTLED,
    _Outcome.FAILED,
    _Outcome.APPLIED,
    _Outcome.WAITING,
)


@dataclass(frozen=True)
class _Done:
    """A settled event: its record entry and what it found or wrote.
    `status` is APPLIED, or SKIPPED for an event that needs no document."""

    action: str
    detail: Mapping[str, object]
    sales_order: str | None = None
    sales_invoice: str | None = None
    notices: tuple[Problem, ...] = ()
    status: EventStatus = EventStatus.APPLIED


class _Shortfall(BookingBlocked):
    """ERPNext refused to submit a Delivery Note for too little stock."""

    def __init__(self, reasons: Sequence[str], detail: FrappeErrorDetail) -> None:
        super().__init__(reasons)
        self.detail = detail


_OPEN = (EventStatus.PENDING, EventStatus.FAILED)
# The problems a failed event of each stream opens, the first unless it is a
# stock shortfall; once none of the stream's events has failed, all resolve.
STREAM_FAILURES = {
    Stream.ACCOUNTING: (ProblemKind.ORDER_EVENT_FAILED,),
    Stream.FULFILLMENT: (
        ProblemKind.ORDER_DELIVERY_FAILED,
        ProblemKind.ORDER_STOCK_SHORTFALL,
    ),
}
# How Frappe names the exception for a stock ledger that would go negative
# (`NegativeStockError` in erpnext/stock/stock_ledger.py, a ValidationError).
_NEGATIVE_STOCK = "NegativeStockError"
_DELIVERY_NOTE = "Delivery Note"
_SUBMITTED = 1
_SALE_KINDS = ("SALE", "CAPTURE")
_VOID = "VOID"
_SUCCESS = "SUCCESS"
_FAILED_STATES = ("FAILURE", "ERROR")
# Errors after which a retry could write a second document.
_HALTS = (ErpNextKeyNotStoredError, ErpNextKeyCancelledError, ErpNextDuplicateKeyError)
# Doctypes whose names a halted event's email may show: Customer and Address
# names are personal.
_NAMED_ON_HALT = frozenset(
    {"Sales Order", "Sales Invoice", "Payment Entry", _DELIVERY_NOTE}
)
HALTED_ON_CONTEXT = "Halted on"
# An Address's identity first, then the fields that say where it is.
_ADDRESS_FIELDS = (
    "name",
    "address_line1",
    "address_line2",
    "city",
    "pincode",
    "state",
    "country",
)
# Frappe's docstatus of a cancelled document.
_CANCELLED = 2
_CLOSED = "Closed"
_SET_VALUE = "frappe.client.set_value"
# The record entries of a placement's booking, and the key of their map of
# line item ID to the item code booked.
_PLACED = ("booked", "would book")
_LINE_ITEMS = "line items"
_PLACEMENT_SKIPPED = "the order's placement was skipped"
# What dry-run names the Sales Order it has not made.
_DRY_RUN_SALES_ORDER = "the order's Sales Order"
CREDITED_RECORD_ACTION = "credited"
REFUNDED_RECORD_ACTION = "refunded"
# What a credit note's connector key names it: a return Sales Invoice.
CREDIT_NOTE = "Credit Note"


@dataclass(frozen=True)
class RecordedDocument:
    """A document a record entry names: its ERPNext doctype, the entry's
    detail naming it, and what its connector key names it, `document_key`'s
    `kind`."""

    doctype: str
    detail: str
    kind: str


# The record entries of applied events that made documents, with the
# documents each names; a Delivery Note made by hand carries no key of ours.
RECORDED_DOCUMENTS: Mapping[str, tuple[RecordedDocument, ...]] = {
    "booked": (
        RecordedDocument("Sales Order", "sales order", "Sales Order"),
        RecordedDocument("Sales Invoice", "sales invoice", "Sales Invoice"),
    ),
    "paid": (RecordedDocument("Payment Entry", "payment entry", "Payment Entry"),),
    "delivered": (RecordedDocument(_DELIVERY_NOTE, "delivery note", _DELIVERY_NOTE),),
    CREDITED_RECORD_ACTION: (
        RecordedDocument("Sales Invoice", "credit note", CREDIT_NOTE),
    ),
    REFUNDED_RECORD_ACTION: (
        RecordedDocument("Payment Entry", "payment entry", "Payment Entry"),
    ),
}
MADE_BY_HAND = "made by hand"
# The record entry of an event refund booking has yet to book: booking its
# documents is not built.
_WAITS = "waits"
_NOT_BUILT = "not built"
# The detail of a placement's entry holding the totals booked, by field.
BOOKED_TOTALS = "totals"
# The details of a placement's entry holding the tax on its sales, and
# Shopify's own totals of the order: its grand total, and its tax while the
# order has no later agreement, since Shopify's tax total follows edits.
BUILT_TAX = "tax"
SHOPIFY_TOTALS = "shopify totals"
SHOPIFY_GRAND_TOTAL = "grand_total"
SHOPIFY_TAX = "tax"
_KEY_SUFFIXES = {
    "Sales Order": "sales-order",
    "Sales Invoice": "sales-invoice",
    "Payment Entry": "payment-entry",
    _DELIVERY_NOTE: "delivery-note",
    CREDIT_NOTE: "credit-note",
}


def document_key(event_key: str, kind: str) -> str:
    """The connector key of the document booking makes for the event: a
    doctype, or `CREDIT_NOTE`. An event makes at most one of each."""
    return f"{event_key}:{_KEY_SUFFIXES[kind]}"


def book_orders(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    config: Config,
    settings: OrderSettings,
    now: datetime,
    zone: tzinfo,
    due: Callable[[str], bool],
    unanswered: Callable[[str], int],
) -> BookingPass:
    """Apply the pending events of connector-owned orders: accounting
    events first, then fulfillments once the placement is booked.

    `due` says whether an order may be tried now; the caller backs off the
    orders that failed or got no answer. `unanswered` says for how many
    passes in a row ERPNext gave an order no answer; at
    `UNANSWERED_ALERT_AFTER` the operator is told, and the order is still
    retried. In dry-run nothing is written to ERPNext: what would be booked
    is recorded, and a blocked event is recorded once and not retried. A
    refused write or an unexpected answer fails only its event; an ERPNext
    transport or server error ends the pass, leaving its event pending.
    """
    orders = config.orders
    if orders is None or settings.mode is OrderMode.OFF:
        raise ValueError("booking needs an [orders] section and orders not off")
    booking = _Booking(
        connection,
        erpnext,
        orders,
        config.warehouse,
        now,
        zone,
        unanswered,
        dry=settings.mode is OrderMode.DRY_RUN,
    )
    failed: list[str] = []
    progressed: list[str] = []
    unsettled: list[str] = []
    for order in booking.open_orders():
        if not due(order.order_id):
            continue
        outcome = booking.book(order)
        if outcome is _Outcome.FAILED:
            failed.append(order.order_id)
        elif outcome is _Outcome.APPLIED:
            progressed.append(order.order_id)
        elif outcome is _Outcome.UNSETTLED:
            unsettled.append(order.order_id)
        elif outcome is _Outcome.ENDED:
            unsettled.append(order.order_id)
            return BookingPass(tuple(failed), tuple(progressed), tuple(unsettled), True)
    return BookingPass(tuple(failed), tuple(progressed), tuple(unsettled))


class _Booking:
    def __init__(
        self,
        connection: sqlite3.Connection,
        erpnext: ErpNextClient,
        orders: OrdersConfig,
        warehouse: str,
        now: datetime,
        zone: tzinfo,
        unanswered: Callable[[str], int],
        *,
        dry: bool,
    ) -> None:
        self._connection = connection
        self._erpnext = erpnext
        self._orders = orders
        self._warehouse = warehouse
        self._now = now
        self._zone = zone
        self._dry = dry
        self._unanswered = unanswered
        self._bound = {b.variant_id: b.item_code for b in load_bindings(connection)}
        self._countries: dict[str, str | None] = {}
        # The document the current write is for, named in a refusal.
        self._doing = ""
        # The documents the current event has in ERPNext so far, named in its
        # failure. Customer and Address names are personal, so those go by
        # what they are.
        self._documents: list[str] = []
        # The Delivery Note the current fulfillment event submits or cancels.
        self._delivery_note: str | None = None

    def open_orders(self) -> list[StoredOrder]:
        """Connector-owned orders with events to apply.

        An order with a halted event waits for the operator; in dry-run so
        does a stream with a failed event.
        """
        stuck_stream = (
            " AND NOT EXISTS (SELECT 1 FROM order_events f"
            "  WHERE f.order_id = e.order_id AND f.stream = e.stream"
            "  AND f.status = 'failed')"
            if self._dry
            else ""
        )
        rows = self._connection.execute(
            "SELECT order_id FROM orders o WHERE classification = ?"
            " AND dry_run = ? AND EXISTS (SELECT 1 FROM order_events e"
            f"  WHERE e.order_id = o.order_id AND status IN (?, ?){stuck_stream})"
            " AND NOT EXISTS (SELECT 1 FROM order_events e"
            "  WHERE e.order_id = o.order_id AND halted = 1)"
            " ORDER BY created_at, order_id",
            (
                Classification.CONNECTOR_OWNED.value,
                int(self._dry),
                *(status.value for status in _OPEN),
            ),
        ).fetchall()
        found = [stored_order(self._connection, order_id) for (order_id,) in rows]
        return [order for order in found if order is not None]

    def book(self, order: StoredOrder) -> _Outcome:
        """Apply the order's open accounting events, then its fulfillments
        once its placement is applied. A failure in one stream holds back
        only that stream's later events; a halt holds back the whole order.
        Every open event of an order whose placement was skipped is skipped."""
        events = order_events(self._connection, order.order_id)
        accounting = [e for e in events if e.stream is Stream.ACCOUNTING]
        placement = next(
            (
                e
                for e in accounting
                if e.source is Source.AGREEMENT and e.kind == ORDER_REASON
            ),
            None,
        )
        if placement is None:
            return _Outcome.WAITING
        if placement.status is EventStatus.SKIPPED:
            # Without the connector's Sales Order none can be booked; the
            # operator who skipped the placement books the order by hand.
            for event in events:
                if event.status in _OPEN:
                    detail = {"event": event.key, "outcome": _PLACEMENT_SKIPPED}
                    self._done(
                        order,
                        event,
                        _Done("skipped", detail, status=EventStatus.SKIPPED),
                    )
            return _Outcome.APPLIED
        outcome = self._book_accounting(order, accounting, placement)
        if (
            outcome is _Outcome.ENDED
            or not self._applied(placement)
            or self._halted(order)
        ):
            return outcome
        fulfillments = [e for e in events if e.stream is Stream.FULFILLMENT]
        return _worse(outcome, self._book_fulfillments(order, fulfillments, placement))

    def _book_accounting(
        self, order: StoredOrder, events: Sequence[StoredEvent], placement: StoredEvent
    ) -> _Outcome:
        """The placement first, since a payment can be timed before the order
        it pays."""
        if self._dry and any(e.status is EventStatus.FAILED for e in events):
            return _Outcome.WAITING
        if placement.status in _OPEN:
            if self._now < order.created_at + self._orders.settle_time:
                return _Outcome.WAITING
            outcome = self._apply(order, placement, self._place)
            if outcome is not _Outcome.APPLIED:
                return outcome
        for event in events:
            if event.status not in _OPEN:
                continue
            if is_order_change(event):
                self._wait_not_built(order, event)
            elif event.source is Source.TRANSACTION:
                outcome = self._apply(order, event, self._pay)
                if outcome is not _Outcome.APPLIED:
                    return outcome
        return _Outcome.APPLIED

    def _wait_not_built(self, order: StoredOrder, event: StoredEvent) -> None:
        """Leave an edit, refund or cancellation that refund booking will
        book pending, saying so once on the order's record."""
        noted = any(
            entry.action == _WAITS and entry.detail.get("event") == event.key
            for entry in order_record(self._connection, order.order_id)
        )
        if not noted:
            with transaction(self._connection):
                append_record(
                    self._connection,
                    order.order_id,
                    self._now,
                    _WAITS,
                    {"event": event.key, "outcome": _NOT_BUILT},
                )

    def _book_fulfillments(
        self, order: StoredOrder, events: Sequence[StoredEvent], placement: StoredEvent
    ) -> _Outcome:
        """A successful fulfillment cancelled since is withdrawn instead of
        delivered. The events of cancelled fulfillments come first, each
        fulfillment's in their order, so that a replacement fulfillment read
        in the same pass finds the cancelled one's quantities back on the
        Sales Order. A failed event holds back the later ones, except those
        of cancelled fulfillments: a withdrawal or a cancel makes no new
        Delivery Note, so it does not depend on the stream's order."""
        if self._dry and any(e.status is EventStatus.FAILED for e in events):
            return _Outcome.WAITING
        cancelled = {e.source_id for e in events if e.state == CANCELLED_STATE}
        events = sorted(events, key=lambda e: e.source_id not in cancelled)

        def deliver(order: StoredOrder, event: StoredEvent) -> _Done:
            return self._deliver(order, event, placement)

        def withdraw(order: StoredOrder, event: StoredEvent) -> _Done:
            return self._withdraw(order, event, placement)

        held = False
        for event in events:
            if event.status not in _OPEN or (held and event.source_id not in cancelled):
                continue
            if event.state == _SUCCESS:
                action = withdraw if event.source_id in cancelled else deliver
            elif event.state == CANCELLED_STATE:
                action = self._cancel_delivery
            else:
                action = _not_shipped
            outcome = self._apply(order, event, action)
            if outcome is _Outcome.FAILED and self._halted(order):
                return outcome
            if outcome is _Outcome.FAILED:
                held = True
            elif outcome is not _Outcome.APPLIED:
                return outcome
        return _Outcome.FAILED if held else _Outcome.APPLIED

    def _deliver(
        self, order: StoredOrder, event: StoredEvent, placement: StoredEvent
    ) -> _Done:
        """A Delivery Note made by hand settles the fulfillment before its
        lines are checked: it is how the operator settles one that cannot be
        delivered against the Sales Order."""
        detail: dict[str, object] = {"event": event.key}
        if self._dry:
            lines = self._fulfilled_lines(order, event, placement)
            left = self._dry_run_left(order, placement)
            beyond = [
                _beyond(code, qty, left.get(code, Decimal(0)), _DRY_RUN_SALES_ORDER)
                for code, qty in lines
                if qty > left.get(code, Decimal(0))
            ]
            if beyond:
                raise BookingBlocked(beyond)
            detail["lines"] = [[code, qty] for code, qty in lines]
            return _Done("would deliver", detail)
        key = _delivery_key(event)
        notes = self._delivery_notes(event)
        ours = [note for note in notes if note.get(CONNECTOR_KEY_FIELD) == key]
        others = [note for note in notes if note.get(CONNECTOR_KEY_FIELD) != key]
        if others:
            shipped_by_hand = len(others) == 1 and _submitted(others[0])
            if not shipped_by_hand or any(_submitted(note) for note in ours):
                names = ", ".join(_text(n.get("name"), _DELIVERY_NOTE) for n in notes)
                plural = len(notes) > 1
                raise BookingBlocked(
                    [
                        f"Delivery Note{'s' if plural else ''} {names} already"
                        f" carr{'y' if plural else 'ies'} this fulfillment"
                    ]
                )
            detail |= {
                "delivery note": _text(others[0].get("name"), _DELIVERY_NOTE),
                MADE_BY_HAND: True,
            }
            return _Done("delivered", detail | self._delete_drafts(ours))
        # Submitted by an earlier pass whose answer was lost: what it
        # delivered is no longer left on the Sales Order.
        for note in ours:
            if _submitted(note):
                name = _text(note.get("name"), _DELIVERY_NOTE)
                return _Done("delivered", detail | {"delivery note": name})
        lines = self._fulfilled_lines(order, event, placement)
        detail["lines"] = [[code, qty] for code, qty in lines]
        # Read afresh: the placement may have been booked earlier in this pass.
        booked = stored_order(self._connection, order.order_id)
        if booked is None or booked.sales_order is None:
            raise BookingBlocked(["The order has no Sales Order to deliver against"])
        self._doing = "Sales Order"
        document = self._erpnext.get_doc("Sales Order", booked.sales_order)
        sales_order = _read_sales_order(document)
        try:
            allocated = allocate_delivery(lines, sales_order)
        except BookingBlocked as blocked:
            raise BookingBlocked(
                [*blocked.reasons, *self._replaced_notes(order)]
            ) from None
        body = delivery_note_body(
            order_id=order.order_id,
            order_name=order.name,
            fulfillment_id=_fulfillment_id(event),
            sales_order=sales_order,
            allocated=allocated,
            orders=self._orders,
            warehouse=self._warehouse,
        )
        if document.get("status") == _CLOSED and closed_by_connector(
            self._connection, order.order_id
        ):
            self._reopen(order, event, sales_order.name)
        self._doing = _DELIVERY_NOTE
        draft = self._erpnext.insert_once(_DELIVERY_NOTE, key, body)
        name = _text(draft.get("name"), _DELIVERY_NOTE)
        self._delivery_note = name
        try:
            self._submit(_DELIVERY_NOTE, key, body, {})
        except ErpNextValidationError as error:
            if error.detail is None or error.detail.exc_type != _NEGATIVE_STOCK:
                raise
            reason = (
                f"ERPNext has too little stock to submit the Delivery Note {name}"
                f" ({_NEGATIVE_STOCK})"
            )
            raise _Shortfall([reason], error.detail) from None
        return _Done("delivered", detail | {"delivery note": name})

    def _reopen(self, order: StoredOrder, event: StoredEvent, sales_order: str) -> None:
        """Reopen the Sales Order the connector closed, which takes no
        Delivery Note while Closed. The order is marked first, so that the
        close check closes it again even if the answer is lost."""
        with transaction(self._connection):
            mark_close_check(self._connection, order.order_id)
        self._doing = "Sales Order reopen"
        self._erpnext.reopen_sales_order(sales_order)
        with transaction(self._connection):
            append_record(
                self._connection,
                order.order_id,
                self._now,
                REOPENED_RECORD_ACTION,
                {"event": event.key, "sales order": sales_order},
            )

    def _reopen_closed(self, order: StoredOrder, event: StoredEvent) -> None:
        """Reopen the Sales Order the connector closed, which lets no
        Delivery Note against it be cancelled while Closed."""
        if order.sales_order is None or not closed_by_connector(
            self._connection, order.order_id
        ):
            return
        self._doing = "Sales Order"
        document = self._erpnext.get_doc("Sales Order", order.sales_order)
        if document.get("status") == _CLOSED:
            self._reopen(order, event, order.sales_order)

    def _withdraw(
        self, order: StoredOrder, event: StoredEvent, placement: StoredEvent
    ) -> _Done:
        """A cancelled fulfillment's success: delivered if a Delivery Note was
        submitted for it, else skipped with the connector's draft deleted."""
        detail: dict[str, object] = {
            "event": event.key,
            "outcome": "cancelled in Shopify before its Delivery Note was submitted",
        }
        if self._dry:
            return _Done("skipped", detail, status=EventStatus.SKIPPED)
        notes = self._delivery_notes(event)
        if any(_submitted(note) for note in notes):
            return self._deliver(order, event, placement)
        key = _delivery_key(event)
        ours = [note for note in notes if note.get(CONNECTOR_KEY_FIELD) == key]
        return _Done(
            "skipped", detail | self._delete_drafts(ours), status=EventStatus.SKIPPED
        )

    def _cancel_delivery(self, order: StoredOrder, event: StoredEvent) -> _Done:
        """A fulfillment cancelled after its Delivery Note: the connector's
        own Delivery Note is cancelled, which returns its quantities to the
        Sales Order. One made by hand is left as it is."""
        detail: dict[str, object] = {"event": event.key}
        if self._dry:
            if self._status(event.source_id, _SUCCESS) is EventStatus.APPLIED:
                return _Done("would cancel", detail)
            return _Done("skipped", detail, status=EventStatus.SKIPPED)
        key = document_key(f"{event.source_id}#{_SUCCESS}", _DELIVERY_NOTE)
        self._doing = _DELIVERY_NOTE
        # Cancelled ones too: a cancel whose answer was lost shows as one.
        notes = self._erpnext.get_list(
            _DELIVERY_NOTE,
            fields=["name", "docstatus", CONNECTOR_KEY_FIELD],
            filters=[("shopify_fulfillment_id", "=", _fulfillment_id(event))],
        )
        ours = [note for note in notes if note.get(CONNECTOR_KEY_FIELD) == key]
        left = [
            _text(note.get("name"), _DELIVERY_NOTE)
            for note in notes
            if _submitted(note) and note.get(CONNECTOR_KEY_FIELD) != key
        ]
        if left:
            detail["delivery notes left"] = left
        for note in ours:
            name = _text(note.get("name"), _DELIVERY_NOTE)
            if _submitted(note):
                self._reopen_closed(order, event)
                self._doing = "Delivery Note cancel"
                self._delivery_note = name
                self._erpnext.cancel(_DELIVERY_NOTE, name)
                return _Done("cancelled", detail | {"delivery note": name})
            if note.get("docstatus") == _CANCELLED:
                return _Done("cancelled", detail | {"delivery note": name})
        if left:
            return _Done("noted", detail)
        detail["outcome"] = "no Delivery Note was submitted for it"
        return _Done("skipped", detail, status=EventStatus.SKIPPED)

    def _fulfilled_lines(
        self, order: StoredOrder, event: StoredEvent, placement: StoredEvent
    ) -> list[tuple[str, int]]:
        placed = self._placed(order, placement).get(_LINE_ITEMS)
        if not isinstance(placed, dict):
            raise BookingBlocked(["The order's record names no placed line items"])
        return fulfilled_lines(placed, event.data)

    def _dry_run_left(
        self, order: StoredOrder, placement: StoredEvent
    ) -> dict[str, Decimal]:
        """What dry-run would leave to deliver of each item: the placed
        quantities less those its earlier fulfillments would deliver, those
        it would cancel given back."""
        left: dict[str, Decimal] = {}

        def count(lines: object, sign: int) -> None:
            for line in lines if isinstance(lines, list) else []:
                code, qty = line[0], line[1]
                left[code] = left.get(code, Decimal(0)) + sign * Decimal(qty)

        def source_id(entry: RecordEntry) -> str:
            return str(entry.detail.get("event")).rpartition("#")[0]

        record = order_record(self._connection, order.order_id)
        cancelled = {source_id(e) for e in record if e.action == "would cancel"}
        count(self._placed(order, placement).get("lines"), 1)
        for entry in record:
            if entry.action == "would deliver":
                count(entry.detail.get("lines"), -1)
                if source_id(entry) in cancelled:
                    count(entry.detail.get("lines"), 1)
        return left

    def _placed(
        self, order: StoredOrder, placement: StoredEvent
    ) -> Mapping[str, object]:
        """The record entry of the placement's booking, live or dry-run."""
        record = order_record(self._connection, order.order_id)
        return next(
            (
                entry.detail
                for entry in reversed(record)
                if entry.action in _PLACED
                and entry.detail.get("event") == placement.key
            ),
            {},
        )

    def _delivery_notes(self, event: StoredEvent) -> list[Document]:
        """The live Delivery Notes carrying the event's fulfillment."""
        self._doing = _DELIVERY_NOTE
        return self._erpnext.get_list(
            _DELIVERY_NOTE,
            fields=["name", "docstatus", CONNECTOR_KEY_FIELD],
            filters=[
                ("shopify_fulfillment_id", "=", _fulfillment_id(event)),
                ("docstatus", "!=", _CANCELLED),
            ],
        )

    def _replaced_notes(self, order: StoredOrder) -> list[str]:
        """The reasons naming the submitted Delivery Notes of the order's
        cancelled fulfillments, which may hold the goods a replacement
        fulfillment ships: those made by hand, and the connector's own while
        its cancellation's event is skipped. Cancelling one returns its
        quantities to the Sales Order; amending it instead would copy its
        connector key, which the key's unique index refuses."""
        cancelled = sorted(
            {
                _fulfillment_id(e)
                for e in order_events(self._connection, order.order_id)
                if e.stream is Stream.FULFILLMENT and e.state == CANCELLED_STATE
            }
        )
        if not cancelled:
            return []
        self._doing = _DELIVERY_NOTE
        notes = self._erpnext.get_list(
            _DELIVERY_NOTE,
            fields=["name", "shopify_fulfillment_id"],
            filters=[
                ("shopify_fulfillment_id", "in", cancelled),
                ("docstatus", "=", _SUBMITTED),
            ],
        )
        reasons: list[str] = []
        for note in notes:
            name = _text(note.get("name"), _DELIVERY_NOTE)
            reasons.append(
                f"Delivery Note {name} still delivers cancelled fulfillment"
                f" {note.get('shopify_fulfillment_id')}: if this fulfillment"
                " replaces it, the connector makes this fulfillment's Delivery"
                f" Note once {name} is cancelled"
            )
        return reasons

    def _delete_drafts(self, notes: Sequence[Document]) -> dict[str, object]:
        """Delete the connector's drafts among `notes`; the record's entry."""
        deleted: list[str] = []
        for note in notes:
            if not _submitted(note):
                name = _text(note.get("name"), _DELIVERY_NOTE)
                self._doing = _DELIVERY_NOTE
                self._erpnext.delete(_DELIVERY_NOTE, name)
                deleted.append(name)
        return {"deleted draft": ", ".join(deleted)} if deleted else {}

    def _applied(self, event: StoredEvent) -> bool:
        return self._status(event.source_id, event.state) is EventStatus.APPLIED

    def _halted(self, order: StoredOrder) -> bool:
        row = self._connection.execute(
            "SELECT 1 FROM order_events WHERE order_id = ? AND halted = 1",
            (order.order_id,),
        ).fetchone()
        return row is not None

    def _status(self, source_id: str, state: str) -> EventStatus | None:
        row = self._connection.execute(
            "SELECT status FROM order_events WHERE source_id = ? AND state = ?",
            (source_id, state),
        ).fetchone()
        return None if row is None else EventStatus(row[0])

    def _apply(
        self,
        order: StoredOrder,
        event: StoredEvent,
        action: Callable[[StoredOrder, StoredEvent], _Done],
    ) -> _Outcome:
        self._doing = ""
        self._documents = []
        self._delivery_note = None
        try:
            done = action(order, event)
        except _Shortfall as short:
            self._fail(order, event, short.reasons, detail=short.detail, short=True)
            return _Outcome.FAILED
        except BookingBlocked as blocked:
            self._fail(order, event, blocked.reasons)
            return _Outcome.FAILED
        except _HALTS as error:
            reason = f"{error}; the connector stopped and will not retry"
            halted_on = (
                ", ".join(f"{error.doctype} {name}" for name in error.names)
                if error.doctype in _NAMED_ON_HALT
                else ""
            )
            self._fail(order, event, [reason], halt=True, halted_on=halted_on)
            return _Outcome.FAILED
        except ErpNextOutcomeUnknownError:
            _log.warning(
                "order %s: %s outcome unknown, left to a later pass",
                order.order_id,
                self._doing,
            )
            self._report_unanswered(order, event)
            return _Outcome.UNSETTLED
        except ErpNextHTTPError as error:
            if error.status >= HTTPStatus.INTERNAL_SERVER_ERROR:
                return self._ended(order, event, error)
            refused = error.detail.exc_type if error.detail is not None else None
            what = " ".join(str(part) for part in (error.status, refused) if part)
            reason = f"ERPNext refused the {self._doing or 'request'} ({what})"
            self._fail(order, event, [reason], detail=error.detail)
            return _Outcome.FAILED
        except ErpNextTransportError as error:
            return self._ended(order, event, error)
        except ErpNextError as error:
            reason = f"ERPNext answered the {self._doing or 'request'} unexpectedly"
            self._fail(order, event, [f"{reason} ({error})"])
            return _Outcome.FAILED
        self._done(order, event, done)
        return _Outcome.APPLIED

    def _ended(
        self, order: StoredOrder, event: StoredEvent, error: ErpNextError
    ) -> _Outcome:
        _log.warning(
            "order %s: ERPNext failed on the %s, booking ends for this pass: %s",
            order.order_id,
            self._doing or "request",
            error,
        )
        self._report_unanswered(order, event)
        return _Outcome.ENDED

    def _report_unanswered(self, order: StoredOrder, event: StoredEvent) -> None:
        """Tell the operator once the order's run of passes without an answer
        reaches the bound. The event stays open: a later pass still settles it,
        and its keyed writes do not book it twice."""
        if self._dry or self._unanswered(order.order_id) + 1 != UNANSWERED_ALERT_AFTER:
            return
        reason = (
            f"ERPNext gave no answer for the {self._doing or 'request'}"
            f" {UNANSWERED_ALERT_AFTER} times in a row, so the outcome stays"
            " unknown; the connector keeps trying"
        )
        entry: dict[str, object] = {"event": event.key, "reasons": [reason]}
        if self._documents:
            entry["in ERPNext"] = list(self._documents)
        problem = _problem(
            order, event, [reason], self._documents, self._identifiers(order, event)
        )
        with transaction(self._connection):
            append_record(
                self._connection, order.order_id, self._now, "unanswered", entry
            )
            record_found(self._connection, [problem], self._now)

    def _place(self, order: StoredOrder, event: StoredEvent) -> _Done:
        payload = self._payload(order.order_id)
        buyer = read_buyer(payload)
        sales = event.data.get("sales")
        if not isinstance(sales, list):
            raise BookingBlocked(["Shopify's agreement has an unexpected shape"])
        codes = product_item_codes(sales, self._bound)
        placement = plan_placement(
            order.order_id,
            order.name,
            sales,
            buyer,
            self._bound,
            self._sales_items(codes),
            self._orders,
        )
        detail: dict[str, object] = {
            "event": event.key,
            BOOKED_TOTALS: placement.totals.as_record(),
            BUILT_TAX: str(placement.tax),
            "lines": [
                [line.item_code, line.qty, str(line.rate)] for line in placement.lines
            ],
            # What fulfillments deliver, whatever the bindings become.
            _LINE_ITEMS: placed_line_items(sales, self._bound),
        }
        shopify = shopify_totals(payload)
        if shopify:
            detail[SHOPIFY_TOTALS] = shopify
        if buyer.truncated:
            detail["truncated"] = list(buyer.truncated)
        if placement.vat_notice is not None:
            detail["flagged"] = placement.vat_notice
        if self._dry:
            return _Done("would book", detail)
        so_key = document_key(event.key, "Sales Order")
        self._refuse_other_sales_orders(order, so_key)
        parties = self._parties(placement, event)
        date = self._date(event.occurred_at)
        sales_order = self._submit(
            "Sales Order",
            so_key,
            sales_order_body(placement, parties, date, self._orders, self._warehouse),
            placement.totals.fields(),
        )
        self._documents.append(f"Sales Order {sales_order}")
        self._doing = "Sales Order"
        rows = self._erpnext.get_doc("Sales Order", sales_order).get("items")
        invoice = self._submit(
            "Sales Invoice",
            document_key(event.key, "Sales Invoice"),
            sales_invoice_body(
                placement,
                parties,
                date,
                self._orders,
                sales_order,
                _row_names(rows, len(placement.lines)),
            ),
            placement.totals.fields(),
        )
        notices: tuple[Problem, ...] = ()
        if placement.vat_notice is not None:
            details = {
                "Order": order.name,
                "Country": buyer.destination or "",
                "Reason": placement.vat_notice,
            }
            documents = {"Sales Order": sales_order, "Sales Invoice": invoice}
            notices = (
                Problem(ProblemKind.ORDER_VAT_ID, order.order_id, details, documents),
            )
        detail |= {"sales order": sales_order, "sales invoice": invoice}
        return _Done("booked", detail, sales_order, invoice, notices)

    def _pay(self, order: StoredOrder, event: StoredEvent) -> _Done:
        kind, status = event.kind, event.state
        detail: dict[str, object] = {"event": event.key}
        # A failed or voided payment is between the buyer and Shopify.
        if status in _FAILED_STATES or (kind == _VOID and status == _SUCCESS):
            detail["outcome"] = "no document"
            return _Done("noted", detail)
        if status != _SUCCESS or kind not in _SALE_KINDS:
            detail["outcome"] = (
                "waits for the payment's final state"
                if status != _SUCCESS
                else "no document"
            )
            return _Done("noted", detail)
        money = event.data.get("amountSet")
        shop = money.get("shopMoney") if isinstance(money, dict) else None
        amount = parse_amount(shop.get("amount") if isinstance(shop, dict) else None)
        if amount == 0:
            return _Done("noted", detail | {"outcome": "no document: zero amount"})
        gateway = event.data.get("gateway")
        account = self._orders.payment_accounts.get(str(gateway))
        if account is None:
            raise BookingBlocked(
                [f"Payment gateway {gateway} has no account in the configuration"]
            )
        detail |= {"amount": str(amount), "gateway": str(gateway)}
        if self._dry:
            return _Done("would pay", detail)
        invoice = self._sales_invoice(order.order_id)
        if invoice is None:
            raise BookingBlocked(["The order has no Sales Invoice to pay"])
        self._doing = "Sales Invoice"
        found = self._erpnext.get_doc("Sales Invoice", invoice)
        customer = found.get("customer")
        if not isinstance(customer, str):
            raise ErpNextError("Sales Invoice without a customer")
        outstanding = cents(found.get("outstanding_amount")) or Decimal(0)
        body = payment_entry_body(
            customer=customer,
            amount=amount,
            allocated=max(Decimal(0), min(amount, outstanding)),
            account=account,
            invoice=invoice,
            reference=event.source_id.rpartition("/")[2],
            posting_date=self._date(event.occurred_at),
            orders=self._orders,
        )
        payment = self._submit(
            "Payment Entry",
            document_key(event.key, "Payment Entry"),
            body,
            {"paid_amount": amount},
        )
        return _Done("paid", detail | {"payment entry": payment})

    def _submit(
        self,
        doctype: str,
        key: str,
        body: Document,
        wanted: Mapping[str, Decimal],
    ) -> str:
        """Insert and submit the keyed document; its name.

        A draft whose `wanted` fields differ from Shopify's amounts stays
        unsubmitted and blocks the event.
        """
        self._doing = doctype
        result = self._erpnext.insert_and_submit(
            doctype, key, body, _fields_match(wanted)
        )
        name = result.document.get("name")
        if not isinstance(name, str):
            raise ErpNextError(f"{doctype} document without a name")
        if isinstance(result, HeldDraft):
            differing = "; ".join(differing_totals(result.document, wanted))
            raise BookingBlocked(
                [
                    f"The {doctype} draft {name} has totals other than Shopify's"
                    f" ({differing})"
                ]
            )
        return name

    def _parties(self, placement: Placement, event: StoredEvent) -> Parties:
        buyer = placement.buyer
        if buyer.customer_id is None:
            return Parties(self._orders.default_customer, None, None, buyer.vat_id)
        customer = self._customer(buyer, event)
        self._doing = "Address"
        existing = self._erpnext.get_list(
            "Address",
            fields=list(_ADDRESS_FIELDS),
            filters=[
                ("Dynamic Link", "link_doctype", "=", "Customer"),
                ("Dynamic Link", "link_name", "=", customer),
            ],
        )
        billing = self._address(
            buyer.billing, "Billing", customer, existing, f"{event.key}:billing-address"
        )
        if (
            buyer.shipping is not None
            and buyer.billing is not None
            and buyer.shipping.same_place(buyer.billing)
        ):
            shipping = billing
        else:
            shipping = self._address(
                buyer.shipping,
                "Shipping",
                customer,
                existing,
                f"{event.key}:shipping-address",
            )
        return Parties(customer, billing, shipping, buyer.vat_id)

    def _customer(self, buyer: Buyer, event: StoredEvent) -> str:
        """The Customer carrying the buyer's Shopify ID, created if none does.

        A returning customer is not changed, except that a VAT ID is set
        where the Customer has none.
        """
        name = self._find_or_create_customer(buyer, event)
        self._documents.append(f"Customer for Shopify customer {buyer.customer_id}")
        return name

    def _find_or_create_customer(self, buyer: Buyer, event: StoredEvent) -> str:
        self._doing = "Customer"
        rows = self._erpnext.get_list(
            "Customer",
            fields=["name", "tax_id"],
            filters=[("shopify_customer_id", "=", buyer.customer_id or "")],
        )
        if len(rows) > 1:
            raise BookingBlocked(
                [
                    f"{len(rows)} ERPNext Customers carry Shopify customer"
                    f" {buyer.customer_id}"
                ]
            )
        if rows:
            name = _text(rows[0].get("name"), "Customer")
            if buyer.vat_id is not None and not rows[0].get("tax_id"):
                self._erpnext.call_method(
                    _SET_VALUE,
                    {
                        "doctype": "Customer",
                        "name": name,
                        "fieldname": "tax_id",
                        "value": buyer.vat_id,
                    },
                )
            return name
        doc = self._erpnext.insert_once(
            "Customer", f"{event.key}:customer", customer_body(buyer, self._orders)
        )
        return _text(doc.get("name"), "Customer")

    def _address(
        self,
        address: Address | None,
        address_type: str,
        customer: str,
        existing: Sequence[Document],
        key: str,
    ) -> str | None:
        """The Customer's Address for the place, created if it has none.

        An address without a street or city is not written.
        """
        if address is None or not address.line1 or not address.city:
            return None
        country = self._country(address.country_code)
        for row in existing:
            place = tuple(str(row.get(f) or "") for f in _ADDRESS_FIELDS[1:])
            wanted = (
                address.line1,
                address.line2,
                address.city,
                address.pincode,
                address.state,
                country,
            )
            if place == wanted:
                self._documents.append(f"{address_type} Address")
                return _text(row.get("name"), "Address")
        self._doing = "Address"
        doc = self._erpnext.insert_once(
            "Address", key, address_body(address, address_type, customer, country)
        )
        self._documents.append(f"{address_type} Address")
        return _text(doc.get("name"), "Address")

    def _country(self, code: str) -> str:
        if code not in self._countries:
            self._doing = "Country"
            rows = self._erpnext.get_list(
                "Country", fields=["name"], filters=[("code", "=", code.lower())]
            )
            name = rows[0].get("name") if len(rows) == 1 else None
            self._countries[code] = name if isinstance(name, str) else None
        found = self._countries[code]
        if found is None:
            raise BookingBlocked([f"ERPNext has no Country with code {code}"])
        return found

    def _sales_items(self, codes: Sequence[str]) -> set[str]:
        if not codes:
            return set()
        self._doing = "Item"
        rows = self._erpnext.get_list(
            "Item",
            fields=["item_code", "is_sales_item", "disabled"],
            filters=[("item_code", "in", list(codes))],
        )
        return {
            str(row.get("item_code"))
            for row in rows
            if row.get("is_sales_item") and not row.get("disabled")
        }

    def _refuse_other_sales_orders(self, order: StoredOrder, key: str) -> None:
        """Block the order if a Sales Order not the connector's carries it:
        one made by hand or by the old connector, or kept after a rollback."""
        self._doing = "Sales Order"
        rows = self._erpnext.get_list(
            "Sales Order",
            fields=["name", CONNECTOR_KEY_FIELD],
            filters=[
                ("shopify_order_id", "=", order.order_id),
                ("docstatus", "!=", _CANCELLED),
            ],
        )
        others = [str(r.get("name")) for r in rows if r.get(CONNECTOR_KEY_FIELD) != key]
        if others:
            raise BookingBlocked(
                [f"Sales Order {', '.join(others)} already carries this Shopify order"]
            )

    def _payload(self, order_id: str) -> Mapping[str, object]:
        row = self._connection.execute(
            "SELECT payload FROM order_payloads WHERE order_id = ?"
            " ORDER BY id DESC LIMIT 1",
            (order_id,),
        ).fetchone()
        if row is None:
            raise BookingBlocked(["The order's Shopify data is no longer stored"])
        payload = json.loads(row[0])
        if not isinstance(payload, dict):
            raise BookingBlocked(["The order's Shopify data has an unexpected shape"])
        return payload

    def _identifiers(self, order: StoredOrder, event: StoredEvent) -> dict[str, str]:
        """What names the failed event and the documents it concerns."""
        identifiers = {EVENT_KEY_DETAIL: event.key}
        fulfillment = event.stream is Stream.FULFILLMENT
        if fulfillment:
            identifiers["Shopify fulfillment ID"] = _fulfillment_id(event)
        if self._delivery_note is not None:
            identifiers[_DELIVERY_NOTE] = self._delivery_note
        booked = stored_order(self._connection, order.order_id)
        if booked is not None and booked.sales_order is not None:
            identifiers["Sales Order"] = booked.sales_order
        invoice = self._sales_invoice(order.order_id)
        if invoice is not None:
            identifiers["Sales Invoice"] = invoice
        if fulfillment:
            identifiers["Warehouse"] = self._warehouse
        return identifiers

    def _sales_invoice(self, order_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT sales_invoice FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        return None if row is None else row[0]

    def _date(self, moment: datetime) -> str:
        return moment.astimezone(self._zone).date().isoformat()

    def _fail(
        self,
        order: StoredOrder,
        event: StoredEvent,
        reasons: Sequence[str],
        *,
        halt: bool = False,
        short: bool = False,
        detail: FrappeErrorDetail | None = None,
        halted_on: str = "",
    ) -> None:
        """Fail the event. A halt replaces every failure the order had, which
        said the connector would retry; another failure replaces its stream's
        failure of the other kind. `halted_on` names the documents a halt is
        about."""
        action = "would block" if self._dry else "failed"
        entry: dict[str, object] = {
            "event": event.key,
            "reasons": list(reasons),
            "halted": halt,
        }
        if self._documents:
            entry["in ERPNext"] = list(self._documents)
        with transaction(self._connection):
            _set_status(self._connection, event, EventStatus.FAILED, halted=halt)
            if not self._recorded(order, event, action, entry):
                append_record(
                    self._connection, order.order_id, self._now, action, entry
                )
            message = _message(detail)
            if message is not None:
                self._connection.execute(
                    "INSERT INTO order_messages (order_id, source_id, state,"
                    " recorded_at, message) VALUES (?, ?, ?, ?, ?)",
                    (
                        order.order_id,
                        event.source_id,
                        event.state,
                        utc_timestamp(self._now),
                        message,
                    ),
                )
            identifiers = self._identifiers(order, event)
            if halted_on:
                identifiers[HALTED_ON_CONTEXT] = halted_on
            problem = _problem(
                order,
                event,
                reasons,
                self._documents,
                identifiers,
                halt=halt,
                short=short,
            )
            if not self._dry:
                record_found(self._connection, [problem], self._now)
        if not self._dry:
            replaced = (
                [kind for kinds in STREAM_FAILURES.values() for kind in kinds]
                if halt
                else STREAM_FAILURES[event.stream]
            )
            for kind in replaced:
                if kind is not problem.kind:
                    record_check(
                        self._connection, kind, [], self._now, checked={order.order_id}
                    )
        _log.warning("order %s: %s %s", order.order_id, event.key, "; ".join(reasons))

    def _recorded(
        self,
        order: StoredOrder,
        event: StoredEvent,
        action: str,
        entry: Mapping[str, object],
    ) -> bool:
        """Whether the failed event's last record entry says the same."""
        if event.status is not EventStatus.FAILED:
            return False
        last = next(
            (
                e
                for e in reversed(order_record(self._connection, order.order_id))
                if e.action == action and e.detail.get("event") == event.key
            ),
            None,
        )
        return last is not None and last.detail == entry

    def _done(self, order: StoredOrder, event: StoredEvent, done: _Done) -> None:
        with transaction(self._connection):
            _set_status(self._connection, event, done.status, halted=False)
            append_record(
                self._connection, order.order_id, self._now, done.action, done.detail
            )
            if done.sales_order is not None:
                self._connection.execute(
                    "UPDATE orders SET sales_order = ?, sales_invoice = ?"
                    " WHERE order_id = ?",
                    (done.sales_order, done.sales_invoice, order.order_id),
                )
            if not self._dry:
                record_found(self._connection, done.notices, self._now)
        failed = self._connection.execute(
            "SELECT 1 FROM order_events WHERE order_id = ? AND stream = ?"
            " AND status = ?",
            (order.order_id, event.stream.value, EventStatus.FAILED.value),
        ).fetchone()
        if failed is None:
            for kind in STREAM_FAILURES[event.stream]:
                record_check(
                    self._connection, kind, [], self._now, checked={order.order_id}
                )


def _problem(
    order: StoredOrder,
    event: StoredEvent,
    reasons: Sequence[str],
    documents: Sequence[str],
    identifiers: Mapping[str, str],
    *,
    halt: bool = False,
    short: bool = False,
) -> Problem:
    """The failed event's problem. `identifiers` are shown, for the skip
    command and the reader, but not fingerprinted: adding one emails no
    problem again."""
    details = {
        "Order": order.name,
        "Event": event.describe(),
        "Reason": "; ".join(reasons),
    }
    if documents:
        details["In ERPNext so far"] = ", ".join(documents)
    if halt:
        kind = ProblemKind.ORDER_EVENT_HALTED
    elif short:
        kind = ProblemKind.ORDER_STOCK_SHORTFALL
    else:
        kind = STREAM_FAILURES[event.stream][0]
    return Problem(kind, order.order_id, details, identifiers)


def _worse(first: _Outcome, second: _Outcome) -> _Outcome:
    """The outcome that says more about the order: an unknown write over a
    failure, a failure over progress, progress over waiting."""
    return min(first, second, key=_OUTCOME_RANK.index)


def _not_shipped(_order: StoredOrder, event: StoredEvent) -> _Done:
    detail = {
        "event": event.key,
        "outcome": f"no Delivery Note for a fulfillment in status {event.state}",
    }
    return _Done("skipped", detail, status=EventStatus.SKIPPED)


def _delivery_key(event: StoredEvent) -> str:
    return document_key(event.key, _DELIVERY_NOTE)


def _fulfillment_id(event: StoredEvent) -> str:
    """The numeric Shopify fulfillment ID, as `shopify_fulfillment_id` holds."""
    return event.source_id.rpartition("/")[2]


def _submitted(doc: Document) -> bool:
    return doc.get("docstatus") == _SUBMITTED


def _read_sales_order(doc: Document) -> SalesOrder:
    rows = doc.get("items")
    if not isinstance(rows, list):
        raise ErpNextError("Sales Order without items")
    ordered = sorted(
        (row for row in rows if isinstance(row, dict)),
        key=lambda row: row.get("idx") if isinstance(row.get("idx"), int) else 0,
    )

    def number(row: Mapping[str, object], field: str) -> Decimal:
        value = row.get(field) or 0
        if isinstance(value, bool) or not isinstance(value, int | float):
            raise ErpNextError(f"Sales Order Item without a numeric {field}")
        return Decimal(str(value))

    def optional(field: str) -> str | None:
        value = doc.get(field)
        return value if isinstance(value, str) and value else None

    return SalesOrder(
        name=_text(doc.get("name"), "Sales Order"),
        customer=_text(doc.get("customer"), "Customer"),
        currency=_text(doc.get("currency"), "Currency"),
        billing_address=optional("customer_address"),
        shipping_address=optional("shipping_address_name"),
        rows=tuple(
            OrderRow(
                name=_text(row.get("name"), "Sales Order Item"),
                item_code=_text(row.get("item_code"), "Item"),
                rate=float(number(row, "rate")),
                undelivered=max(
                    Decimal(0), number(row, "qty") - number(row, "delivered_qty")
                ),
            )
            for row in ordered
        ),
    )


def _set_status(
    connection: sqlite3.Connection,
    event: StoredEvent,
    status: EventStatus,
    *,
    halted: bool,
) -> None:
    connection.execute(
        "UPDATE order_events SET status = ?, halted = ?"
        " WHERE source_id = ? AND state = ?",
        (status.value, int(halted), event.source_id, event.state),
    )


def _row_names(rows: object, count: int) -> list[str]:
    """The names of a document's child rows in their order."""
    if not isinstance(rows, list) or len(rows) != count:
        raise ErpNextError("Sales Order rows do not match the order's lines")
    ordered = sorted(
        (row for row in rows if isinstance(row, dict)),
        key=lambda row: row.get("idx") if isinstance(row.get("idx"), int) else 0,
    )
    return [_text(row.get("name"), "Sales Order Item") for row in ordered]


def _text(value: object, doctype: str) -> str:
    if not isinstance(value, str) or not value:
        raise ErpNextError(f"{doctype} document without a name")
    return value


def _message(detail: FrappeErrorDetail | None) -> str | None:
    """ERPNext's own texts of a refusal, which can name customers."""
    if detail is None:
        return None
    kept = [text for text in (detail.exception, detail.server_messages) if text]
    return "\n".join(kept) or None
