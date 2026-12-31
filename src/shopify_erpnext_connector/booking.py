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
its quantity is spread over the Sales Order's rows of that item, in row order,
against what each has left to deliver. A Delivery Note already submitted by
hand for the fulfillment stands in for the connector's. A Delivery Note refused
for too little stock keeps its draft, has the units missing built by the
caller's `BookBuilds`, if given, and is submitted once more if that booked any.
Refused still, it is retried with the order's backoff, as a stock shortfall
whose email waits, with `BookBuilds` given, only while hand-made Work Orders
alone would cover it; it holds back the order's later fulfillments, never its
payments, and never a cancellation, which makes no Delivery Note. A fulfillment
cancelled after its Delivery Note has the connector's Delivery Note cancelled,
which returns its quantities to the Sales Order, before the order's other
fulfillments are booked; one made by hand is left. Cancelled while its Delivery
Note waits for stock, the draft is deleted. The Manufacture drafts of a
shipment tried before are deleted once it is delivered or withdrawn. A
fulfillment beyond what is left to deliver names the submitted Delivery Notes
of the order's cancelled fulfillments, which a replacement fulfillment needs
cancelled. A fulfillment booked, or a Delivery Note cancelled, after the
connector closed the Sales Order reopens it first, since ERPNext neither takes
nor cancels a Delivery Note against a Closed Sales Order, and marks the order
so that the close check closes it again; no other Sales Order is reopened.

With refund booking on, each refund, once its refund payments are final,
becomes one credit note against the order's invoice, holding every agreement
that names the refund: returned lines as rows linked to the invoice's, with
their tax, returned shipping as a row of the shipping item, and a row of the
adjustment item or a discount bringing its total to the cash refunded; with
no money moved it totals what the agreements return and lowers the unpaid
invoice's outstanding. Each successful refund payment becomes a Pay Payment
Entry allocated to it, and an edit that only removes units from an unpaid
order its own credit note. A cancellation makes no document. While a refund
waits, or after its credit note failed, only sales and captures pass it;
after `REFUND_WAIT` it is left manual, as is anything refund booking cannot
book, raising no problem, and so are the order's later changes.

An edit adding product units, as a new line or a raised quantity, has them
added to the Sales Order through `update_child_qty_rate`, its Actual tax
rows left as they are, and billed by an invoice of its own at the edit's
amounts and tax, its rows linked to the Sales Order's; on an unpaid order
its returns are credited first. A Sales Order the connector closed is
reopened first; one closed outside it leaves the edit manual. Sales and
captures wait behind an open edit adding units, and a payment settles the
order's invoices oldest first.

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
from datetime import datetime, timedelta, tzinfo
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
    refusal_code,
)
from shopify_erpnext_connector.intake import (
    ACCEPTED_RECORD_ACTION,
    CANCELLED_STATE,
    CREDITED_RECORD_ACTION,
    ORDER_REASON,
    PLACEMENT_SKIPPED,
    REFUND_KIND,
    STREAM_FAILURES,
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
    order_refunds,
    stored_order,
    swaps_shipping,
)
from shopify_erpnext_connector.problems import (
    EVENT_KEY_DETAIL,
    HELD_UP_DETAIL,
    IN_STOCK_CONTEXT,
    SHORT_ITEMS_CONTEXT,
    STOCK_GONE,
    STOCK_GONE_DETAIL,
    Problem,
    ProblemKind,
    StoredProblem,
    get_problem,
    record_check,
    record_found,
)
from shopify_erpnext_connector.store import (
    OrderMode,
    OrderSettings,
    parse_utc_timestamp,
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
_ADJUSTMENT = "ADJUSTMENT"
_ORDER_ACTION = "ORDER"
_RETURN_ACTION = "RETURN"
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
_SALES_ORDER_ITEM = "Sales Order Item"
# A record entry's line: item code, quantity, rate.
_LINE_FIELDS = 3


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


def _rate_fields(rate: Decimal | float) -> Document:
    """An item row's rate. ERPNext replaces a zero rate with the item's
    price list rate unless the row's price list rate is zero."""
    return {"rate": float(rate)} | ({} if rate else {"price_list_rate": 0})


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
                **_rate_fields(line.rate),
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
                **_rate_fields(line.rate),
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
    allocations: Sequence[tuple[str, Decimal]],
    account: str,
    reference: str,
    posting_date: str,
    orders: OrdersConfig,
) -> Document:
    """A received payment settling each invoice of `allocations` by its
    amount; what is left is an advance."""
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
        "references": [
            {
                "reference_doctype": "Sales Invoice",
                "reference_name": invoice,
                "allocated_amount": float(allocated),
            }
            for invoice, allocated in allocations
            if allocated > 0
        ],
    }
    return body


def refund_payment_body(
    *,
    customer: str,
    amount: Decimal,
    allocations: Sequence[tuple[str, Decimal]],
    account: str,
    reference: str,
    posting_date: str,
    orders: OrdersConfig,
) -> Document:
    """A payment back to the customer settling each credit note of
    `allocations` by its amount, which ERPNext takes only as a negative
    allocation."""
    body: Document = {
        "naming_series": orders.naming_series.payment_entry,
        "payment_type": "Pay",
        "company": orders.company,
        "posting_date": posting_date,
        "party_type": "Customer",
        "party": customer,
        "paid_from": account,
        "paid_to": orders.debtors_account,
        "paid_amount": float(amount),
        "received_amount": float(amount),
        "reference_no": reference,
        "reference_date": posting_date,
        "cost_center": orders.cost_center,
        "references": [
            {
                "reference_doctype": "Sales Invoice",
                "reference_name": credit_note,
                "allocated_amount": float(-allocated),
            }
            for credit_note, allocated in allocations
            if allocated > 0
        ],
    }
    return body


class RefundUnbookable(Exception):
    """A refund or edit the connector cannot book as Shopify recorded it; it
    is left to the operator as manual. `reasons` hold identifiers only."""

    def __init__(self, reasons: Sequence[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = tuple(reasons)


@dataclass(frozen=True)
class InvoiceRow:
    """A row of the invoice a credit note returns against, and the units
    of it that returns have not yet taken back."""

    name: str
    item_code: str
    rate: Decimal
    left: int
    sales_order: str | None
    so_detail: str | None


@dataclass(frozen=True)
class ReturnRow:
    """A credit note row of `qty` units back at `rate`, both positive; a
    product row is linked to the invoice row it returns."""

    item_code: str
    qty: int
    rate: Decimal
    income_account: str
    invoice_row: InvoiceRow | None = None


@dataclass(frozen=True)
class CreditNote:
    """A credit note's content, its amounts positive: ERPNext keeps a
    return's amounts negative. `discount` lowers the total to `total`."""

    rows: tuple[ReturnRow, ...]
    taxes: tuple[TaxRow, ...]
    discount: Decimal
    total: Decimal
    # The units of each item returned, which stay on the billed Sales Order.
    returned: tuple[tuple[str, int], ...]

    def wanted(self) -> dict[str, Decimal]:
        """The totals ERPNext must compute: with a discount, which ERPNext
        spreads over the rows' net amounts, only the grand total."""
        if self.discount:
            return {_GRAND_TOTAL: -self.total}
        net = sum((row.rate * row.qty for row in self.rows), Decimal(0))
        taxes = sum((row.amount for row in self.taxes), Decimal(0))
        return {_NET_TOTAL: -net, _TAXES_TOTAL: -taxes, _GRAND_TOTAL: -self.total}


def plan_credit_note(
    sales: Sequence[object],
    cash: Decimal | None,
    placed: Mapping[str, str],
    invoice: str,
    invoice_rows: Sequence[InvoiceRow],
    vat_account: str | None,
    orders: OrdersConfig,
) -> CreditNote:
    """The credit note of a refund's or edit's return sales.

    Returned lines become rows linked to the invoice's, returned shipping a
    row of the shipping item, and the tax of each its own row. Its total is
    `cash`, what the refund paid back, or with no money moved what the
    sales return. A total above the rows' is made up by a row of the
    adjustment item, one below them by a discount. `placed` maps the
    placement's line item IDs to the item codes booked. Raises
    `RefundUnbookable` for sales it cannot book, and `BookingBlocked` for
    more units than the invoice has left to return.
    """
    reasons: list[str] = []
    currencies: set[str] = set()
    units: dict[str, list[Decimal]] = {}
    rows: list[ReturnRow] = []
    taxes: list[TaxRow] = []
    returned = Decimal(0)
    sold = Decimal(0)

    def vat_row(sale: Mapping[str, object], tax: Decimal, what: str) -> None:
        if tax == 0:
            return
        if vat_account is None:
            reasons.append("The refund carries tax on an order outside the EU")
            return
        taxes.append(TaxRow(vat_account, f"{_tax_title(sale)}: {what}", -tax))

    for sale in sales:
        if not isinstance(sale, dict):
            raise RefundUnbookable(["Shopify's sale has an unexpected shape"])
        total, currency = _money(sale, "totalAmount")
        tax, tax_currency = _money(sale, "totalTaxAmount")
        currencies |= {currency, tax_currency}
        sold += total
        line_type = sale.get("lineType")
        if line_type == _ADJUSTMENT:
            if tax != 0:
                reasons.append("A refund adjustment carries tax")
            continue
        if sale.get("actionType") != _RETURN_ACTION:
            reasons.append("The change sells something")
            continue
        if line_type == _SHIPPING:
            returned -= total
            net = tax - total
            if net != 0:
                if orders.shipping_item is None:
                    reasons.append("orders.shipping_item is not set")
                    continue
                rows.append(
                    ReturnRow(
                        orders.shipping_item, 1, net, orders.shipping_income_account
                    )
                )
            vat_row(sale, tax, "shipping")
            continue
        if line_type != _PRODUCT:
            reasons.append(f"The change returns a line of type {line_type}")
            continue
        line = sale.get("lineItem")
        line_id = line.get("id") if isinstance(line, dict) else None
        code = placed.get(line_id) if isinstance(line_id, str) else None
        qty = sale.get("quantity")
        if code is None:
            reasons.append(
                f"Shopify line item {str(line_id).rpartition('/')[2]} is not in"
                " the order's placement"
            )
            continue
        if not isinstance(qty, int) or isinstance(qty, bool) or qty >= 0:
            raise RefundUnbookable(["Shopify's return has an unexpected quantity"])
        returned -= total
        units.setdefault(code, []).extend(
            rate for q, rate in split_rate(tax - total, -qty) for _ in range(q)
        )
        vat_row(sale, tax, code)
    if len(currencies) > 1:
        reasons.append("The refund's amounts are in more than one currency")
    if reasons:
        raise RefundUnbookable(reasons)
    target = -sold if cash is None else cash
    lost = Decimal(0)
    product_rows: list[ReturnRow] = []
    over: list[str] = []
    for code, rates in units.items():
        slots = sorted(
            (
                row
                for row in invoice_rows
                if row.item_code == code
                for _ in range(row.left)
            ),
            key=lambda row: row.rate,
            reverse=True,
        )
        if len(rates) > len(slots):
            over.append(
                f"Item {code}: {len(rates)} returned, {len(slots)} left to return"
                f" on Sales Invoice {invoice}"
            )
            continue
        counted: dict[tuple[str, Decimal], int] = {}
        by_name = {row.name: row for row in slots}
        for rate, slot in zip(sorted(rates, reverse=True), slots, strict=False):
            # ERPNext refuses a linked row above the invoice row's rate.
            kept = min(rate, slot.rate)
            lost += rate - kept
            counted[(slot.name, kept)] = counted.get((slot.name, kept), 0) + 1
        product_rows += [
            ReturnRow(code, qty, rate, orders.income_account, by_name[name])
            for (name, rate), qty in counted.items()
        ]
    if over:
        raise BookingBlocked(over)
    rows = product_rows + rows
    difference = target - returned + lost
    discount = Decimal(0)
    if difference > 0 or not rows:
        if orders.adjustment_item is None:
            raise RefundUnbookable(["orders.adjustment_item is not set"])
        rows.append(
            ReturnRow(
                orders.adjustment_item,
                1,
                max(difference, Decimal(0)),
                orders.income_account,
            )
        )
    if difference < 0:
        discount = -difference
    return CreditNote(
        rows=tuple(rows),
        taxes=tuple(taxes),
        discount=discount,
        total=target,
        returned=tuple((code, len(rates)) for code, rates in units.items()),
    )


def credit_note_body(
    note: CreditNote,
    invoice: Document,
    posting_date: str,
    orders: OrdersConfig,
    *,
    for_self: bool,
) -> Document:
    """A return against `invoice`, the original Sales Invoice as ERPNext
    holds it, whose parties and currency it takes. Without `for_self` the
    return lowers the original's outstanding instead of owing its own."""
    body: Document = {
        "naming_series": orders.naming_series.sales_invoice,
        "company": orders.company,
        "is_return": 1,
        "return_against": invoice.get("name"),
        "update_outstanding_for_self": int(for_self),
        "posting_date": posting_date,
        "set_posting_time": 1,
        "due_date": posting_date,
        "debit_to": orders.debtors_account,
        "update_stock": 0,
        "ignore_pricing_rule": 1,
        "disable_rounded_total": 1,
        "items": [
            {
                "item_code": row.item_code,
                "qty": -row.qty,
                **_rate_fields(row.rate),
                "income_account": row.income_account,
                "cost_center": orders.cost_center,
            }
            | (
                {}
                if row.invoice_row is None
                else {
                    "sales_invoice_item": row.invoice_row.name,
                    "sales_order": row.invoice_row.sales_order,
                    "so_detail": row.invoice_row.so_detail,
                }
            )
            for row in note.rows
        ],
        "taxes": [
            {
                "charge_type": "Actual",
                "account_head": row.account,
                "description": row.description,
                "tax_amount": float(-row.amount),
                "cost_center": orders.cost_center,
            }
            for row in note.taxes
        ],
    }
    for field in (
        "customer",
        "currency",
        "shopify_order_id",
        "shopify_order_number",
        "customer_address",
        "shipping_address_name",
        "tax_id",
    ):
        value = invoice.get(field)
        if value is not None:
            body[field] = value
    if note.discount:
        # On a return the discount takes the sign of the amounts.
        body |= {
            "apply_discount_on": "Net Total",
            "discount_amount": float(-note.discount),
        }
    return body


@dataclass(frozen=True)
class BilledInvoice:
    """An invoice of the order: `billed_by` is the key of the edit whose
    added units it bills, None for the order's own; `lines` are the line
    item and shipping line IDs its sales billed."""

    name: str
    billed_by: str | None
    lines: frozenset[str]


def split_returns(
    sales: Sequence[object],
    invoices: Sequence[BilledInvoice],
    left: Mapping[tuple[str, str], int],
    known: Mapping[str, str],
) -> list[tuple[BilledInvoice, list[object]]]:
    """The return sales each invoice credits, newest invoice first, those
    crediting nothing left out; `invoices` are the order's, oldest first.

    A line's units go back to the invoices that billed its line item,
    newest first, each taking at most the units of the item it has `left`
    by invoice name and item code, and the oldest the rest; a line split so
    has its amount and tax split with its units. Returned shipping goes to
    the newest invoice that billed its shipping line. Either goes to the
    order's own invoice when none billed it. Adjustments and any other sale
    go with the newest invoice credited. `known` maps the order's line items
    to their item codes. Each invoice keeps the sales' order."""
    newest_first = list(reversed(invoices))
    room = dict(left)
    parts: dict[str, list[tuple[int, object]]] = {}
    rest: list[tuple[int, object]] = []
    for index, sale in enumerate(sales):
        if not isinstance(sale, dict) or sale.get("actionType") != _RETURN_ACTION:
            rest.append((index, sale))
            continue
        line_type = sale.get("lineType")
        if line_type == _SHIPPING:
            line = sale.get("shippingLine")
            line_id = line.get("id") if isinstance(line, dict) else None
            target = next((i for i in newest_first if line_id in i.lines), invoices[0])
            parts.setdefault(target.name, []).append((index, sale))
            continue
        line_id = _line_item_id(sale)
        code = None if line_id is None else known.get(line_id)
        qty = sale.get("quantity")
        if (
            line_type != _PRODUCT
            or code is None
            or not isinstance(qty, int)
            or isinstance(qty, bool)
            or qty >= 0
        ):
            rest.append((index, sale))
            continue
        candidates = [i for i in newest_first if line_id in i.lines] or [invoices[0]]
        units = -qty
        shares: list[tuple[BilledInvoice, int]] = []
        for position, invoice in enumerate(candidates):
            last = position == len(candidates) - 1
            has = max(room.get((invoice.name, code), 0), 0)
            take = units if last else min(units, has)
            if take:
                shares.append((invoice, take))
                room[(invoice.name, code)] = room.get((invoice.name, code), 0) - take
                units -= take
            if not units:
                break
        if len(shares) == 1:
            parts.setdefault(shares[0][0].name, []).append((index, sale))
            continue
        for (invoice, _), part in zip(
            shares, _split_sale(sale, [count for _, count in shares]), strict=True
        ):
            parts.setdefault(invoice.name, []).append((index, part))
    newest = next((i for i in newest_first if i.name in parts), invoices[0])
    parts.setdefault(newest.name, []).extend(rest)
    return [
        (invoice, [sale for _, sale in sorted(parts[invoice.name], key=_first)])
        for invoice in newest_first
        if invoice.name in parts
    ]


def _first(pair: tuple[int, object]) -> int:
    return pair[0]


def _split_sale(sale: Mapping[str, object], counts: Sequence[int]) -> list[Document]:
    """The return sale as one sale per count of its units: the highest unit
    rates go first, as a credit note returns them, and the tax is split
    by units, the last part taking what rounding leaves."""
    total, currency = _money(sale, "totalAmount")
    tax, _ = _money(sale, "totalTaxAmount")
    units = sum(counts)
    rates = sorted(
        (rate for qty, rate in split_rate(tax - total, units) for _ in range(qty)),
        reverse=True,
    )
    parts: list[Document] = []
    start = 0
    taxed = Decimal(0)
    for position, count in enumerate(counts):
        net = sum(rates[start : start + count], Decimal(0))
        start += count
        part_tax = (
            tax - taxed
            if position == len(counts) - 1
            else (tax * count / units).quantize(CENT)
        )
        taxed += part_tax
        parts.append(
            {
                **sale,
                "quantity": -count,
                "totalAmount": _shop_money(part_tax - net, currency),
                "totalTaxAmount": _shop_money(part_tax, currency),
            }
        )
    return parts


def _shop_money(amount: Decimal, currency: str) -> Document:
    return {"shopMoney": {"amount": str(amount), "currencyCode": currency}}


def adds_units(sales: Sequence[object]) -> bool:
    """Whether an edit's sales add product units: a new line or a raised
    quantity."""
    return any(_adds(sale) for sale in sales)


def _adds(sale: object) -> bool:
    return (
        isinstance(sale, dict)
        and sale.get("actionType") == _ORDER_ACTION
        and sale.get("lineType") == _PRODUCT
    )


@dataclass(frozen=True)
class Addition:
    """What an edit adds: its sales planned as a placement would be, whose
    lines go on the Sales Order and a new invoice. `raises` holds, per
    line, whether its line item was already on the order; `line_items`
    maps each new line item to the item code it is booked as."""

    planned: Placement
    raises: tuple[bool, ...]
    line_items: Mapping[str, str]


def added_bindings(
    sales: Sequence[Mapping[str, object]],
    bound: Mapping[str, str],
    known: Mapping[str, str],
) -> dict[str, str]:
    """The item code each added product sale's variant is booked as, by
    variant ID: a line item already on the order keeps the code it was
    booked as, in `known`; a new one takes its variant's binding in
    `bound`. Raises `BookingBlocked` naming each new line item whose
    variant is unbound."""
    resolved: dict[str, str] = {}
    reasons: list[str] = []
    for sale in sales:
        if not _adds(sale):
            continue
        line_id, variant = _line_item_id(sale), _variant_id(sale)
        if line_id is None or variant is None:
            raise BookingBlocked(["Shopify's sale has an unexpected shape"])
        code = known.get(line_id) or bound.get(variant)
        if code is None:
            sku = _sku(sale) or "(none)"
            reasons.append(
                f"Shopify line item {line_id.rpartition('/')[2]}: SKU {sku} is not"
                " bound to an ERPNext Item"
            )
            continue
        resolved[variant] = code
    if reasons:
        raise BookingBlocked(reasons)
    return resolved


def plan_addition(
    order_id: str,
    order_name: str,
    sales: Sequence[Mapping[str, object]],
    buyer: Buyer,
    resolved: Mapping[str, str],
    known: Collection[str],
    sales_items: Collection[str],
    orders: OrdersConfig,
) -> Addition:
    """The edit's added sales, products and shipping, planned as placement
    plans an order's: `resolved` as `added_bindings` gives it, `known` the
    line items already on the order. Raises `BookingBlocked` as placement
    does."""
    planned = plan_placement(
        order_id, order_name, sales, buyer, resolved, sales_items, orders
    )
    raises: list[bool] = []
    line_items: dict[str, str] = {}
    for sale in sales:
        line_id, variant = _line_item_id(sale), _variant_id(sale)
        if not _adds(sale) or line_id is None or variant is None:
            continue
        total, _ = _money(sale, "totalAmount")
        tax, _ = _money(sale, "totalTaxAmount")
        qty = sale.get("quantity")
        if not isinstance(qty, int):
            raise BookingBlocked(["Shopify's sale has an unexpected quantity"])
        # As many lines as placement planned for the sale.
        raises += [line_id in known] * len(split_rate(total - tax, qty))
        if line_id not in known:
            line_items[line_id] = resolved[variant]
    return Addition(planned, tuple(raises), line_items)


def _line_item_id(sale: Mapping[str, object]) -> str | None:
    line = sale.get("lineItem")
    found = line.get("id") if isinstance(line, dict) else None
    return found if isinstance(found, str) else None


def sales_order_update(
    rows: Sequence[Mapping[str, object]], addition: Addition, delivery_date: str
) -> list[Document]:
    """`update_child_qty_rate`'s rows: every row of the Sales Order as it
    is, an added line of a line item already on the order raising a row of
    its item at its rate if there is one, and a new row for each other."""
    items: list[Document] = [
        {
            "docname": row.get("name"),
            "item_code": row.get("item_code"),
            "qty": float(_number(row, "qty", _SALES_ORDER_ITEM)),
            "rate": float(_number(row, "rate", _SALES_ORDER_ITEM)),
            "delivery_date": row.get("delivery_date"),
            "conversion_factor": float(
                _number(row, "conversion_factor", _SALES_ORDER_ITEM) or 1
            ),
            "uom": row.get("uom"),
        }
        for row in _by_index(rows)
    ]
    for line, raises in zip(addition.planned.lines, addition.raises, strict=True):
        raised = next(
            (
                item
                for item in items
                if raises
                and "docname" in item
                and item["item_code"] == line.item_code
                and cents(item["rate"]) == line.rate
            ),
            None,
        )
        if raised is not None:
            raised["qty"] = float(Decimal(str(raised["qty"])) + line.qty)
            continue
        items.append(
            {
                "item_code": line.item_code,
                "qty": float(line.qty),
                "rate": float(line.rate),
                "delivery_date": delivery_date,
                "conversion_factor": 1.0,
            }
        )
    return items


def held_units(rows: Sequence[Mapping[str, object]]) -> dict[tuple[str, Decimal], int]:
    """The Sales Order rows' units by item code and rate."""
    held: dict[tuple[str, Decimal], int] = {}
    for row in rows:
        key = (
            _text(row.get("item_code"), "Item"),
            _number(row, "rate", _SALES_ORDER_ITEM).quantize(CENT),
        )
        held[key] = held.get(key, 0) + int(_number(row, "qty", _SALES_ORDER_ITEM))
    return {key: qty for key, qty in held.items() if qty}


def billed_rows(
    sales_order: str, rows: Sequence[Mapping[str, object]], lines: Sequence[Line]
) -> list[str]:
    """The Sales Order row each added line bills: one of its item at its
    rate with that much left to bill, the last first, since rows are added
    at the end. Raises `BookingBlocked` for a line no row has left."""
    left = {
        _text(row.get("name"), _SALES_ORDER_ITEM): (
            cents(row.get("amount")) or Decimal(0)
        )
        - (cents(row.get("billed_amt")) or Decimal(0))
        for row in rows
    }
    ordered = list(reversed(_by_index(rows)))
    picked: list[str] = []
    for line in lines:
        wanted = line.rate * line.qty
        found = next(
            (
                str(row.get("name"))
                for row in ordered
                if row.get("item_code") == line.item_code
                and cents(row.get("rate")) == line.rate
                and left[str(row.get("name"))] >= wanted
            ),
            None,
        )
        if found is None:
            raise BookingBlocked(
                [
                    f"Sales Order {sales_order} has no row of item {line.item_code}"
                    f" at {line.rate} with {line.qty} left to bill"
                ]
            )
        left[found] -= wanted
        picked.append(found)
    return picked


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
    booked: Mapping[str, str], fulfilled: Mapping[str, object]
) -> list[tuple[str, int]]:
    """The item codes a fulfillment ships with their quantities, each once.

    `booked` maps the line item IDs of the placement and of the edits that
    added units to the Sales Order to the item codes they were booked as;
    `fulfilled` is the fulfillment as order intake stored it. Raises
    `BookingBlocked` for a line item none of them booked.
    """
    reasons: list[str] = []
    quantities: dict[str, int] = {}
    for line_id, qty in _fulfillment_lines(fulfilled):
        code = booked.get(line_id)
        if code is None:
            reasons.append(
                f"Shopify line item {line_id.rpartition('/')[2]} is not on the"
                " order's Sales Order: neither its placement nor an edit the"
                " connector booked adds it"
            )
            continue
        quantities[code] = quantities.get(code, 0) + qty
    if reasons:
        raise BookingBlocked(reasons)
    return list(quantities.items())


def _fulfillment_lines(fulfilled: Mapping[str, object]) -> list[tuple[str, int]]:
    """The fulfillment's line item IDs with their quantities, as listed."""
    items = fulfilled.get("fulfillmentLineItems")
    nodes = items.get("nodes") if isinstance(items, dict) else None
    if not isinstance(nodes, list) or not nodes:
        raise BookingBlocked(["Shopify's fulfillment has an unexpected shape"])
    lines: list[tuple[str, int]] = []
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
        lines.append((line_id, qty))
    return lines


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
                **_rate_fields(row.rate),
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
    # Entries of the same action recorded before `detail`.
    earlier: tuple[Mapping[str, object], ...] = ()


@dataclass(frozen=True)
class Shipment:
    """What the Delivery Note of the fulfillment event `event` delivers: rows
    of `sales_order` with their quantities. Without rows it delivers nothing
    more: it is delivered or cancelled."""

    order_id: str
    event: str
    sales_order: str = ""
    rows: tuple[tuple[OrderRow, Decimal], ...] = ()

    @property
    def delivered(self) -> dict[str, Decimal]:
        """The quantity of each item."""
        delivered: dict[str, Decimal] = {}
        for row, qty in self.rows:
            delivered[row.item_code] = delivered.get(row.item_code, Decimal(0)) + qty
        return delivered


@dataclass(frozen=True)
class Builds:
    """What booking a shipment's missing units came to: the context its stock
    shortfall shows, the Manufacture entries booked, ERPNext's texts on those
    it refused, whether the shipment has a draft left, the drafts deleted,
    each Work Order whose entry is refused, blocked or cancelled, with which,
    and whether the Delivery Note was found submitted, so that none is missing."""

    context: Mapping[str, str]
    booked: tuple[str, ...] = ()
    refusals: tuple[FrappeErrorDetail, ...] = ()
    draft_left: bool = False
    deleted: tuple[str, ...] = ()
    held_up: tuple[str, ...] = ()
    delivered: bool = False


# Books the Manufacture entries for the units a shipment refused for too
# little stock misses; for a shipment without rows it deletes the drafts left.
# An ERPNext error it raises is handled as one from the Delivery Note's own
# requests.
BookBuilds = Callable[[Shipment], Builds]


class _Shortfall(BookingBlocked):
    """ERPNext refused to submit a Delivery Note for too little stock."""

    def __init__(
        self,
        reasons: Sequence[str],
        details: Sequence[FrappeErrorDetail],
        context: Mapping[str, str],
        held_up: Collection[str],
    ) -> None:
        super().__init__(reasons)
        self.details = details
        self.context = context
        self.held_up = held_up


_OPEN = (EventStatus.PENDING, EventStatus.FAILED)
# How Frappe names the exception for a stock ledger that would go negative
# (`NegativeStockError` in erpnext/stock/stock_ledger.py, a ValidationError).
_NEGATIVE_STOCK = "NegativeStockError"
_DELIVERY_NOTE = "Delivery Note"
_SUBMITTED = 1
_SALE_KINDS = ("SALE", "CAPTURE")
_VOID = "VOID"
_SUCCESS = "SUCCESS"
_FAILED_STATES = ("FAILURE", "ERROR")
PAID_BEFORE_EDIT = (
    "A payment made before the edit succeeded after the edit was recorded"
    " as one on an unpaid order"
)
# Errors after which a retry could write a second document.
_HALTS = (ErpNextKeyNotStoredError, ErpNextKeyCancelledError, ErpNextDuplicateKeyError)
# Doctypes whose names a halted event's email may show: Customer and Address
# names are personal.
_NAMED_ON_HALT = frozenset(
    {"Sales Order", "Sales Invoice", "Payment Entry", _DELIVERY_NOTE, "Stock Entry"}
)
HALTED_ON_CONTEXT = "Halted on"
_HELD_UP_SEPARATOR = "; "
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
BOOKED_RECORD_ACTION = "booked"
_PLACED = (BOOKED_RECORD_ACTION, "would book")
PLACED_LINE_ITEMS = "line items"
# What dry-run names the Sales Order it has not made.
_DRY_RUN_SALES_ORDER = "the order's Sales Order"
REFUNDED_RECORD_ACTION = "refunded"
# The record entries of an edit adding units: the Sales Order's update, with
# its totals as booked, the lines added and the new line items' item codes,
# written as soon as ERPNext answers; then the invoice billing them.
UNITS_ADDED_RECORD_ACTION = "units added"
BILLED_RECORD_ACTION = "billed"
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
    BILLED_RECORD_ACTION: (
        RecordedDocument("Sales Invoice", "sales invoice", "Sales Invoice"),
    ),
}
MADE_BY_HAND = "made by hand"
# The record entry of a refund that waits until its payments are final.
_WAITS = "waits"
_WAITS_FOR_REFUND = "waits for its refund's payments to be final"
# The record entry of a fulfillment that waits for the edits adding the
# units it ships to be booked: `_WAITS`, and this in dry-run.
_WOULD_WAIT = "would wait"
_WAITS_FOR_EDIT = "waits for the edit adding its line items to be booked"
# How long after the connector recorded a refund it may wait to be booked,
# twice the day Shopify Payments was seen to take; then it is left manual.
REFUND_WAIT = timedelta(hours=48)
# The record entry of events left to the operator, raising no problem.
MANUAL_RECORD_ACTION = "manual"
_EDIT_AGREEMENT = "OrderEditAgreement"
# The record entry of an event that needs no document.
_NOTED = "noted"
_NO_DOCUMENT = "no document"
# The detail of a credit note's entry holding the cash its total follows.
PAID_BACK = "paid back"
# The detail of a credit note's entry holding the units of each item it
# returns.
RETURNED_UNITS = "returned units"
# The detail of a credit note's entry naming the edit whose invoice it
# returns against, absent for the order's own invoice.
BILLED_BY = "billed by"
# The detail of a refund payment's entry listing the credit notes it is
# allocated to, when its refund has more than one.
CREDIT_NOTES = "credit notes"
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
    doctype, or `CREDIT_NOTE`. An event makes at most one of each, but for
    credit notes: see `credit_note_key`."""
    return f"{event_key}:{_KEY_SUFFIXES[kind]}"


def credit_note_key(event_key: str, billed_by: str | None) -> str:
    """The connector key of the event's credit note against the invoice
    billing the units the edit `billed_by` added, or, with None, against
    the order's own invoice."""
    key = document_key(event_key, CREDIT_NOTE)
    return key if billed_by is None else f"{key}:{billed_by.rpartition('/')[2]}"


def book_orders(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    config: Config,
    settings: OrderSettings,
    now: datetime,
    zone: tzinfo,
    due: Callable[[str], bool],
    unanswered: Callable[[str], int],
    book_builds: BookBuilds | None = None,
) -> BookingPass:
    """Apply the pending events of connector-owned orders: accounting
    events first, then fulfillments once the placement is booked.

    `book_builds`, if given, books the units a Delivery Note short of stock
    misses, at each try, and adds to its problem. Order dry-run never calls it.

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
        book_builds,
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
        book_builds: BookBuilds | None,
        *,
        dry: bool,
    ) -> None:
        self._connection = connection
        self._book_builds = book_builds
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
                    detail = {"event": event.key, "outcome": PLACEMENT_SKIPPED}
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
        # A refund that waits for its payments or failed holds back every
        # later event but sales and captures, and a halt holds back those
        # too; an open edit adding units holds them, so that they pay its
        # invoice.
        held = False
        sales_held = False
        result = _Outcome.APPLIED
        for event in events:
            if self._status(event.source_id, event.state) not in _OPEN:
                continue
            change = is_order_change(event)
            if change and (held or self._dry):
                # Refund booking needs order mode on: none is open in dry-run.
                sales_held = sales_held or edit_adds_units(event)
                continue
            if change:
                outcome = self._book_change(order, event, placement)
                sales_held = sales_held or (
                    edit_adds_units(event)
                    and self._status(event.source_id, event.state) in _OPEN
                )
            elif event.source is Source.TRANSACTION:
                if sales_held or (held and event.kind not in _SALE_KINDS):
                    continue
                outcome = self._apply(order, event, self._pay)
            else:
                continue
            if outcome in (_Outcome.UNSETTLED, _Outcome.ENDED) or (
                outcome is _Outcome.FAILED and (not change or self._halted(order))
            ):
                return _worse(result, outcome)
            if outcome in (_Outcome.FAILED, _Outcome.WAITING):
                held = True
                result = _worse(result, outcome)
        return result

    def _book_change(
        self, order: StoredOrder, event: StoredEvent, placement: StoredEvent
    ) -> _Outcome:
        """An edit, refund or cancellation. A cancellation makes no document,
        nor does a failed refund payment or a shipping method changed at the
        same price; a refund agreement or payment books its whole refund."""
        if event.source is Source.CANCELLATION or (
            event.source is Source.TRANSACTION and event.state in _FAILED_STATES
        ):
            return self._apply(order, event, _no_document)
        if event.data.get("type") == _EDIT_AGREEMENT:
            sales = event.data.get("sales")
            if isinstance(sales, list) and swaps_shipping(sales):
                return self._apply(order, event, _no_document)
            if edit_adds_units(event):

                def add(order: StoredOrder, event: StoredEvent) -> _Done:
                    return self._add_units(order, event, placement)

                return self._apply(order, event, add)

            def credit_edit(order: StoredOrder, event: StoredEvent) -> _Done:
                self._require_unpaid_before(order, event)
                return self._credit(order, event, [event], None, placement)

            return self._apply(order, event, credit_edit)
        refund = event.data.get("refund")
        if isinstance(refund, str):
            return self._book_refund(order, refund, placement)
        self._make_manual(order, [event], ["No refund lists the refund payment"])
        return _Outcome.APPLIED

    def _book_refund(
        self, order: StoredOrder, refund: str, placement: StoredEvent
    ) -> _Outcome:
        """Book the refund once its payments are final: one credit note for
        all its agreements, then a Payment Entry for each successful refund
        payment. An agreement recorded after the credit note is applied
        without a document if the credit note counts its sales."""
        members = [
            e
            for e in order_events(self._connection, order.order_id)
            if e.stream is Stream.ACCOUNTING and e.data.get("refund") == refund
        ]
        open_events = [e for e in members if e.status in _OPEN]
        agreements = [e for e in open_events if e.source is Source.AGREEMENT]
        credited = self._credited(order, refund)
        if not credited:
            state = self._refund_state(order, refund)
            if state is _RefundState.FAILED:
                self._make_manual(
                    order, open_events, ["Every payment of the refund failed"]
                )
                return _Outcome.APPLIED
            if state is _RefundState.WAITING or not agreements:
                return self._wait(order, open_events)
            cash = _refund_cash(members)

            def credit(order: StoredOrder, event: StoredEvent) -> _Done:
                return self._credit(order, event, agreements, cash, placement)

            first = agreements[0]
            outcome = self._apply(order, first, credit)
            if outcome is not _Outcome.APPLIED or not self._applied(first):
                return outcome
            credited = self._credited(order, refund)
            if not credited:
                raise ValueError("the credit note's record entry is missing")
            for other in agreements[1:]:
                self._done(order, other, _counted(other, credited))
            late: list[StoredEvent] = []
        else:
            late = agreements
        for payment in open_events:
            if payment.source is not Source.TRANSACTION:
                continue
            note = credited

            def pay_back(order: StoredOrder, event: StoredEvent) -> _Done:
                return self._pay_back(order, event, note)

            outcome = self._apply(order, payment, pay_back)
            if outcome is not _Outcome.APPLIED:
                return outcome
        for agreement in late:
            if _counts(credited, members, agreement):
                self._done(order, agreement, _counted(agreement, credited))
            else:
                self._make_manual(
                    order,
                    [agreement],
                    [
                        "The refund's agreement came after its credit note,"
                        " which does not count its sales"
                    ],
                )
        return _Outcome.APPLIED

    def _credited(self, order: StoredOrder, refund: str) -> list[Mapping[str, object]]:
        """The record entries of the refund's credit notes, newest invoice's
        first; none before they are booked."""
        return [
            entry.detail
            for entry in order_record(self._connection, order.order_id)
            if entry.action == CREDITED_RECORD_ACTION
            and entry.detail.get("refund") == refund
        ]

    def _refund_state(self, order: StoredOrder, refund: str) -> "_RefundState":
        """Whether the refund, as last read, can be booked: its refund
        payments are all final and one succeeded, or it has none."""
        found = next(
            (
                r
                for r in order_refunds(self._connection, order.order_id)
                if r.refund_id == refund
            ),
            None,
        )
        if found is None:
            return _RefundState.WAITING
        payments = [t for t in found.transactions if t.kind == REFUND_KIND]
        if any(t.status not in (_SUCCESS, *_FAILED_STATES) for t in payments):
            return _RefundState.WAITING
        if payments and all(t.status in _FAILED_STATES for t in payments):
            return _RefundState.FAILED
        return _RefundState.BOOKABLE

    def _wait(self, order: StoredOrder, events: Sequence[StoredEvent]) -> _Outcome:
        """Leave a refund that cannot be booked yet pending, saying so once on
        the order's record, or after `REFUND_WAIT` from when the connector
        recorded it, manual."""
        recorded = min(self._recorded_at(event) for event in events)
        if self._now >= recorded + REFUND_WAIT:
            self._make_manual(
                order,
                events,
                [f"The refund could not be booked within {_hours(REFUND_WAIT)} hours"],
            )
            return _Outcome.APPLIED
        first = events[0]
        noted = any(
            entry.action == _WAITS and entry.detail.get("event") == first.key
            for entry in order_record(self._connection, order.order_id)
        )
        if not noted:
            with transaction(self._connection):
                append_record(
                    self._connection,
                    order.order_id,
                    self._now,
                    _WAITS,
                    {"event": first.key, "outcome": _WAITS_FOR_REFUND},
                )
        return _Outcome.WAITING

    def _recorded_at(self, event: StoredEvent) -> datetime:
        row = self._connection.execute(
            "SELECT recorded_at FROM order_events WHERE source_id = ? AND state = ?",
            (event.source_id, event.state),
        ).fetchone()
        return parse_utc_timestamp(row[0])

    def _make_manual(
        self, order: StoredOrder, events: Sequence[StoredEvent], reasons: Sequence[str]
    ) -> None:
        """Leave the events to the operator as manual, raising no problem,
        with the open events of their refunds, so that none is booked
        partly, and every open edit, refund and cancellation after them: an
        order with a manual one has its later ones manual."""
        refunds = {e.data.get("refund") for e in events} - {None}
        keys = {e.key for e in events}
        found = False
        manual: list[StoredEvent] = []
        for event in order_events(self._connection, order.order_id):
            if event.stream is not Stream.ACCOUNTING or event.status not in _OPEN:
                continue
            found = found or event.key in keys
            if (
                event.key in keys
                or event.data.get("refund") in refunds
                or (found and is_order_change(event))
            ):
                manual.append(event)
        with transaction(self._connection):
            for event in manual:
                _set_status(self._connection, event, EventStatus.MANUAL, halted=False)
            append_record(
                self._connection,
                order.order_id,
                self._now,
                MANUAL_RECORD_ACTION,
                {"events": [e.key for e in manual], "reasons": list(reasons)},
            )
        self._settle_failures(order, Stream.ACCOUNTING)

    def _credit(
        self,
        order: StoredOrder,
        event: StoredEvent,
        agreements: Sequence[StoredEvent],
        cash: Decimal | None,
        placement: StoredEvent,
    ) -> _Done:
        """The credit notes of the agreements' return sales, against the
        order's invoices; `cash` is what the refund paid back, None if no
        money moved."""
        sales: list[object] = []
        for agreement in agreements:
            found = agreement.data.get("sales")
            if not isinstance(found, list):
                raise RefundUnbookable(["Shopify's agreement has an unexpected shape"])
            sales += found
        details = self._credit_notes(order, event, sales, cash, placement)
        refund = event.data.get("refund")
        if isinstance(refund, str):
            for detail in details:
                detail["refund"] = refund
                detail["agreements"] = [agreement.key for agreement in agreements]
        *earlier, last = details
        return _Done(CREDITED_RECORD_ACTION, last, earlier=tuple(earlier))

    def _credit_notes(
        self,
        order: StoredOrder,
        event: StoredEvent,
        sales: Sequence[object],
        cash: Decimal | None,
        placement: StoredEvent,
    ) -> list[dict[str, object]]:
        """Submit a credit note of the return sales against each invoice
        they return from, as `split_returns` splits them, newest invoice
        first; their record entries. Each note totals what its sales return
        but the newest, which totals the cash paid back less the others: the
        refund's adjustment or discount is on it."""
        known = self._known_line_items(order, placement)
        billed = self._billed_invoices(order, placement)
        if not billed:
            raise BookingBlocked(["The order has no Sales Invoice to credit"])
        read: dict[str, tuple[Document, str, list[InvoiceRow]]] = {}
        left: dict[tuple[str, str], int] = {}
        for invoice in billed:
            self._doing = "Sales Invoice"
            document = self._erpnext.get_doc("Sales Invoice", invoice.name)
            key = credit_note_key(event.key, invoice.billed_by)
            rows = self._invoice_rows(document, key)
            read[invoice.name] = (document, key, rows)
            for row in rows:
                code = (invoice.name, row.item_code)
                left[code] = left.get(code, 0) + row.left
        parts = split_returns(sales, billed, left, known)
        notes: list[CreditNote] = []
        older = Decimal(0)
        # The newest invoice's note is planned last, from what the rest total.
        for position in reversed(range(len(parts))):
            invoice, returned = parts[position]
            document, _, rows = read[invoice.name]
            follows = None if cash is None or position else cash - older
            if follows is not None and follows < 0:
                raise RefundUnbookable(
                    [
                        "The refund pays back less than the lines it returns"
                        " from the order's earlier invoices"
                    ]
                )
            note = plan_credit_note(
                returned,
                follows,
                known,
                invoice.name,
                rows,
                self._vat_account(document),
                self._orders,
            )
            older += note.total
            notes.insert(0, note)
        date = self._date(event.occurred_at)
        details: list[dict[str, object]] = []
        for position, ((invoice, _), note) in enumerate(zip(parts, notes, strict=True)):
            document, key, _ = read[invoice.name]
            wanted = note.wanted()
            name = self._submit(
                "Sales Invoice",
                key,
                credit_note_body(
                    note, document, date, self._orders, for_self=cash is not None
                ),
                wanted,
            )
            self._documents.append(f"Credit note {name}")
            detail: dict[str, object] = {
                "event": event.key,
                "credit note": name,
                "total": str(note.total),
                BOOKED_TOTALS: {field: str(value) for field, value in wanted.items()},
                RETURNED_UNITS: [[code, qty] for code, qty in note.returned],
            }
            if invoice.billed_by is not None:
                detail[BILLED_BY] = invoice.billed_by
            if cash is not None and not position:
                detail[PAID_BACK] = str(cash)
            details.append(detail)
        return details

    def _require_unpaid_before(self, order: StoredOrder, edit: StoredEvent) -> None:
        """Leave the edit manual if a successful sale or capture processed
        before it is now known: intake took its returns as from an unpaid
        order while that payment was pending, and crediting them would
        lower an invoice already paid. A sale after the edit pays it."""
        if any(
            e.source is Source.TRANSACTION
            and e.kind in _SALE_KINDS
            and e.state == _SUCCESS
            and e.occurred_at < edit.occurred_at
            for e in order_events(self._connection, order.order_id)
        ):
            raise RefundUnbookable([PAID_BEFORE_EDIT])

    def _billed_invoices(
        self, order: StoredOrder, placement: StoredEvent
    ) -> list[BilledInvoice]:
        """The order's invoices, oldest first, with what each billed: its
        own, then each billing an edit's added units."""
        found: list[BilledInvoice] = []
        invoice = self._sales_invoice(order.order_id)
        if invoice is not None:
            found.append(BilledInvoice(invoice, None, _billed_lines(placement)))
        events = {e.key: e for e in order_events(self._connection, order.order_id)}
        for name, key in self._edit_invoices(order.order_id):
            edit = events.get(key)
            found.append(
                BilledInvoice(
                    name, key, frozenset() if edit is None else _billed_lines(edit)
                )
            )
        return found

    def _add_units(
        self, order: StoredOrder, event: StoredEvent, placement: StoredEvent
    ) -> _Done:
        """An edit adding units: its returns, on an order not paid, credited
        first; the units added to the Sales Order, reopened first if the
        connector closed it; then an invoice billing them at the edit's
        amounts. Each step is recorded as it is done, so a retry resumes
        after it, and the Sales Order is re-read so that an update whose
        answer was lost is not sent again. Left manual on a Sales Order
        closed outside the connector."""
        sales = event.data.get("sales")
        if not isinstance(sales, list) or not all(isinstance(s, dict) for s in sales):
            raise RefundUnbookable(["Shopify's agreement has an unexpected shape"])
        added = [s for s in sales if s.get("actionType") == _ORDER_ACTION]
        returned = [s for s in sales if s.get("actionType") != _ORDER_ACTION]
        if any(_adds(s) and _variant_id(s) is None for s in added):
            raise RefundUnbookable(["The edit adds a custom item"])
        known = self._known_line_items(order, placement, event)
        resolved = added_bindings(added, self._bound, known)
        addition = plan_addition(
            order.order_id,
            order.name,
            added,
            read_buyer(self._payload(order.order_id)),
            resolved,
            known,
            self._sales_items(list(dict.fromkeys(resolved.values()))),
            self._orders,
        )
        booked = stored_order(self._connection, order.order_id)
        invoice_name = self._sales_invoice(order.order_id)
        if booked is None or booked.sales_order is None or invoice_name is None:
            raise BookingBlocked(["The order has no Sales Order to add units to"])
        sales_order = booked.sales_order
        self._doing = "Sales Order"
        document = self._erpnext.get_doc("Sales Order", sales_order)
        closed = document.get("status") == _CLOSED
        if closed and not closed_by_connector(self._connection, order.order_id):
            raise RefundUnbookable(
                ["The order's Sales Order was closed outside the connector"]
            )
        credited = [
            entry.detail
            for entry in order_record(self._connection, order.order_id)
            if entry.action == CREDITED_RECORD_ACTION
            and entry.detail.get("event") == event.key
        ]
        if returned and not credited:
            self._require_unpaid_before(order, event)
            details = self._credit_notes(order, event, returned, None, placement)
            with transaction(self._connection):
                for detail in details:
                    append_record(
                        self._connection,
                        order.order_id,
                        self._now,
                        CREDITED_RECORD_ACTION,
                        detail,
                    )
        else:
            self._documents += [f"Credit note {c.get('credit note')}" for c in credited]
        if closed:
            self._reopen(order, event, sales_order)
        date = self._date(event.occurred_at)
        if self._entry(order, UNITS_ADDED_RECORD_ACTION, event) is None:
            self._update_sales_order(order, event, document, addition, placement, date)
        self._documents.append(f"Sales Order {sales_order}")
        key = document_key(event.key, "Sales Invoice")
        self._doing = "Sales Invoice"
        body: Document = {}
        if self._erpnext.find_by_key("Sales Invoice", key) is None:
            invoice = self._erpnext.get_doc("Sales Invoice", invoice_name)
            self._doing = "Sales Order"
            rows = _child_rows(
                self._erpnext.get_doc("Sales Order", sales_order), "Sales Order"
            )
            body = sales_invoice_body(
                addition.planned,
                Parties(
                    customer=_text(invoice.get("customer"), "Customer"),
                    billing_address=_optional_text(invoice.get("customer_address")),
                    shipping_address=_optional_text(
                        invoice.get("shipping_address_name")
                    ),
                    tax_id=_optional_text(invoice.get("tax_id")),
                ),
                date,
                self._orders,
                sales_order,
                billed_rows(sales_order, rows, addition.planned.lines),
            )
        totals = addition.planned.totals
        name = self._submit("Sales Invoice", key, body, totals.fields())
        detail = {
            "event": event.key,
            "sales invoice": name,
            BOOKED_TOTALS: totals.as_record(),
        }
        return _Done(BILLED_RECORD_ACTION, detail)

    def _update_sales_order(
        self,
        order: StoredOrder,
        event: StoredEvent,
        document: Document,
        addition: Addition,
        placement: StoredEvent,
        date: str,
    ) -> None:
        """Add the units to the Sales Order unless its rows already hold
        them, then record its totals: those booked so far with the added
        units' net, its Actual tax rows unchanged."""
        sales_order = _text(document.get("name"), "Sales Order")
        rows = _child_rows(document, "Sales Order")
        lines = [
            [line.item_code, line.qty, str(line.rate)]
            for line in addition.planned.lines
        ]
        record = order_record(self._connection, order.order_id)
        updates = [e.detail for e in record if e.action == UNITS_ADDED_RECORD_ACTION]
        placed = self._placed(order, placement)
        booked = [placed.get("lines"), *(u.get("lines") for u in updates), lines]
        if held_units(rows) != _recorded_units(booked):
            ids = list(dict.fromkeys(_added_line_items(event)))
            plural = "s" if len(ids) > 1 else ""
            self._doing = (
                f"Sales Order update for Shopify line item{plural} {', '.join(ids)}"
            )
            self._erpnext.update_sales_order_items(
                sales_order, sales_order_update(rows, addition, date)
            )
        previous = _recorded_totals((updates[-1] if updates else placed))
        net = addition.planned.totals.net_total
        totals = Totals(
            previous.net_total + net, previous.taxes, previous.grand_total + net
        )
        self._record(
            order,
            UNITS_ADDED_RECORD_ACTION,
            {
                "event": event.key,
                "sales order": sales_order,
                BOOKED_TOTALS: totals.as_record(),
                "lines": lines,
                PLACED_LINE_ITEMS: dict(addition.line_items),
            },
        )

    def _known_line_items(
        self,
        order: StoredOrder,
        placement: StoredEvent,
        besides: StoredEvent | None = None,
    ) -> dict[str, str]:
        """The item code each of the order's line items on its Sales Order
        was booked as: the placement's and those the edits other than
        `besides` added."""
        placed = self._placed(order, placement).get(PLACED_LINE_ITEMS)
        if not isinstance(placed, dict):
            raise BookingBlocked(["The order's record names no placed line items"])
        known = {str(k): str(v) for k, v in placed.items()}
        for entry in order_record(self._connection, order.order_id):
            if entry.action == UNITS_ADDED_RECORD_ACTION and (
                besides is None or entry.detail.get("event") != besides.key
            ):
                added = entry.detail.get(PLACED_LINE_ITEMS)
                if isinstance(added, dict):
                    known |= {str(k): str(v) for k, v in added.items()}
        return known

    def _record(
        self, order: StoredOrder, action: str, detail: Mapping[str, object]
    ) -> None:
        """Record a step of an event's booking at once, in its own
        transaction, so that a later failure of the event keeps it."""
        with transaction(self._connection):
            append_record(self._connection, order.order_id, self._now, action, detail)

    def _vat_account(self, invoice: Document) -> str | None:
        """The VAT account the invoice booked its tax to, None if it has
        none: the buyer's address may have moved since."""
        rows = invoice.get("taxes")
        accounts = set(self._orders.vat_accounts.values())
        for row in rows if isinstance(rows, list) else []:
            account = row.get("account_head") if isinstance(row, dict) else None
            if isinstance(account, str) and account in accounts:
                return account
        return None

    def _invoice_rows(self, invoice: Document, key: str) -> list[InvoiceRow]:
        """The invoice's rows with the units its submitted returns have not
        yet taken back, those of the credit note keyed `key` aside: one
        submitted by an earlier pass whose answer was lost."""
        name = _text(invoice.get("name"), "Sales Invoice")
        returns = self._erpnext.get_list(
            "Sales Invoice",
            fields=["name", CONNECTOR_KEY_FIELD],
            filters=[("return_against", "=", name), ("docstatus", "=", _SUBMITTED)],
        )
        taken: dict[str, Decimal] = {}
        for found in returns:
            if found.get(CONNECTOR_KEY_FIELD) == key:
                continue
            doc = self._erpnext.get_doc(
                "Sales Invoice", _text(found.get("name"), "Sales Invoice")
            )
            for row in _child_rows(doc):
                linked = row.get("sales_invoice_item")
                if isinstance(linked, str):
                    taken[linked] = taken.get(linked, Decimal(0)) - _number(row, "qty")
        return [
            InvoiceRow(
                name=_text(row.get("name"), "Sales Invoice Item"),
                item_code=_text(row.get("item_code"), "Item"),
                rate=_number(row, "rate").quantize(CENT),
                left=int(
                    _number(row, "qty") - taken.get(str(row.get("name")), Decimal(0))
                ),
                sales_order=_optional_text(row.get("sales_order")),
                so_detail=_optional_text(row.get("so_detail")),
            )
            for row in _child_rows(invoice)
        ]

    def _pay_back(
        self,
        order: StoredOrder,
        event: StoredEvent,
        credited: Sequence[Mapping[str, object]],
    ) -> _Done:
        """A refund payment: a failed one makes no document, a pending one
        waits for its final state, a successful one becomes a Pay Payment
        Entry allocated to the refund's credit notes in the order they were
        booked, each by the name the order's latest acceptance gives it, up
        to what it owes."""
        detail: dict[str, object] = {"event": event.key}
        if event.state in _FAILED_STATES:
            return _no_document(order, event)
        if event.state != _SUCCESS:
            detail["outcome"] = "waits for the payment's final state"
            return _Done(_NOTED, detail)
        amount = _amount(event)
        if amount == 0:
            return _no_document(order, event)
        gateway = event.data.get("gateway")
        account = self._orders.payment_accounts.get(str(gateway))
        if account is None:
            raise BookingBlocked(
                [f"Payment gateway {gateway} has no account in the configuration"]
            )
        accepted = _latest_acceptance(order_record(self._connection, order.order_id))
        notes = [
            accepted.get(name, name)
            for name in (_text(c.get("credit note"), "Sales Invoice") for c in credited)
        ]
        customer: str | None = None
        allocations: list[tuple[str, Decimal]] = []
        left = amount
        for credit_note in notes:
            if customer is not None and left == 0:
                break
            self._documents.append(f"Credit note {credit_note}")
            self._doing = "Sales Invoice"
            found = self._erpnext.get_doc("Sales Invoice", credit_note)
            if customer is None:
                found_customer = found.get("customer")
                if not isinstance(found_customer, str):
                    raise ErpNextError("Sales Invoice without a customer")
                customer = found_customer
            owed = -(cents(found.get("outstanding_amount")) or Decimal(0))
            allocated = max(Decimal(0), min(left, owed))
            allocations.append((credit_note, allocated))
            left -= allocated
        if customer is None:
            raise ErpNextError("Sales Invoice without a customer")
        body = refund_payment_body(
            customer=customer,
            amount=amount,
            allocations=allocations,
            account=account,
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
        detail |= {
            "amount": str(amount),
            "gateway": str(gateway),
            "credit note": notes[0],
            "payment entry": payment,
        }
        if len(notes) > 1:
            detail[CREDIT_NOTES] = self._paid_notes(payment)
        return _Done(REFUNDED_RECORD_ACTION, detail)

    def _paid_notes(self, payment: str) -> list[str]:
        """The Sales Invoices the submitted Payment Entry references: read
        back, since one found by its key after a lost answer comes without
        its references and its notes no longer owe what it paid."""
        self._doing = "Payment Entry"
        rows = self._erpnext.get_doc("Payment Entry", payment).get("references")
        if not isinstance(rows, list):
            raise ErpNextError("Payment Entry without references")
        notes = [
            row["reference_name"]
            for row in rows
            if isinstance(row, dict)
            and row.get("reference_doctype") == "Sales Invoice"
            and isinstance(row.get("reference_name"), str)
        ]
        return list(dict.fromkeys(notes))

    def _book_fulfillments(
        self, order: StoredOrder, events: Sequence[StoredEvent], placement: StoredEvent
    ) -> _Outcome:
        """A successful fulfillment cancelled since is withdrawn instead of
        delivered. The events of cancelled fulfillments come first, each
        fulfillment's in their order, so that a replacement fulfillment read
        in the same pass finds the cancelled one's quantities back on the
        Sales Order. A failed event holds back the later ones, except those
        of cancelled fulfillments: a withdrawal or a cancel makes no new
        Delivery Note, so it does not depend on the stream's order. So does
        a fulfillment shipping a line item an open edit adds units to, which
        waits for the edit without failing."""
        if self._dry and any(e.status is EventStatus.FAILED for e in events):
            return _Outcome.WAITING
        cancelled = {e.source_id for e in events if e.state == CANCELLED_STATE}
        events = sorted(events, key=lambda e: e.source_id not in cancelled)

        def deliver(order: StoredOrder, event: StoredEvent) -> _Done:
            return self._deliver(order, event, placement)

        def withdraw(order: StoredOrder, event: StoredEvent) -> _Done:
            return self._withdraw(order, event, placement)

        held = False
        waited = False
        for event in events:
            if event.status not in _OPEN or (
                (held or waited) and event.source_id not in cancelled
            ):
                continue
            if event.state == _SUCCESS and event.source_id not in cancelled:
                edits = self._edits_awaited(order, event)
                if edits:
                    self._await_edits(order, event, edits)
                    waited = True
                    continue
                action = deliver
            elif event.state == _SUCCESS:
                action = withdraw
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
        if held:
            return _Outcome.FAILED
        return _Outcome.WAITING if waited else _Outcome.APPLIED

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
        tried = _tried(event, ours)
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
            if tried:
                detail |= self._clear_builds(event, order)
            return _Done("delivered", detail | self._delete_drafts(ours))
        # Submitted by an earlier pass whose answer was lost: what it
        # delivered is no longer left on the Sales Order.
        for note in ours:
            if _submitted(note):
                name = _text(note.get("name"), _DELIVERY_NOTE)
                detail |= {"delivery note": name}
                return _Done("delivered", detail | self._clear_builds(event, order))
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
        detail["delivery note"] = name
        short = self._submit_delivery(key, body)
        if short is not None:
            builds = Builds({})
            if self._book_builds is not None:
                self._doing = f"builds of the stock the Delivery Note {name} lacks"
                builds = self._book_builds(
                    Shipment(
                        order.order_id, event.key, sales_order.name, tuple(allocated)
                    )
                )
            if builds.booked or builds.delivered:
                short = self._submit_delivery(key, body)
            if short is not None:
                reason = (
                    "ERPNext has too little stock to submit the Delivery Note"
                    f" {name} ({_NEGATIVE_STOCK})"
                )
                raise _Shortfall(
                    [reason],
                    [short, *builds.refusals],
                    builds.context,
                    builds.held_up,
                )
            tried = builds.draft_left
        if tried:
            detail |= self._clear_builds(event, order)
        return _Done("delivered", detail)

    def _submit_delivery(self, key: str, body: Document) -> FrappeErrorDetail | None:
        """Submit the keyed Delivery Note; ERPNext's texts if it refuses it
        for too little stock."""
        try:
            self._submit(_DELIVERY_NOTE, key, body, {})
        except ErpNextValidationError as error:
            if error.detail is None or error.detail.exc_type != _NEGATIVE_STOCK:
                raise
            return error.detail
        return None

    def _clear_builds(self, event: StoredEvent, order: StoredOrder) -> dict[str, str]:
        """Delete the Manufacture drafts left for the event's shipment, which
        needs none any more; the record's entry."""
        if self._book_builds is None:
            return {}
        self._doing = "Manufacture drafts of the shipment"
        deleted = self._book_builds(Shipment(order.order_id, event.key)).deleted
        return {"deleted manufacture drafts": ", ".join(deleted)} if deleted else {}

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
        # Before the Delivery Note's draft, which shows the shipment was tried.
        if _tried(event, ours):
            detail |= self._clear_builds(event, order)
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
        return fulfilled_lines(self._known_line_items(order, placement), event.data)

    def _edits_awaited(self, order: StoredOrder, event: StoredEvent) -> list[str]:
        """The keys of the order's open edits adding units to a line item
        the fulfillment ships, new or already on the order."""
        try:
            shipped = {line_id for line_id, _ in _fulfillment_lines(event.data)}
        except BookingBlocked:
            # Delivering it fails it for its shape.
            return []
        numbers = {line_id.rpartition("/")[2] for line_id in shipped}
        return [
            edit.key
            for edit in order_events(self._connection, order.order_id)
            if edit.stream is Stream.ACCOUNTING
            and edit.status in _OPEN
            and edit_adds_units(edit)
            and numbers & set(_added_line_items(edit))
        ]

    def _await_edits(
        self, order: StoredOrder, event: StoredEvent, edits: Sequence[str]
    ) -> None:
        """Leave the fulfillment pending behind the edits adding its line
        items, saying so once on the order's record, raising no problem."""
        action = _WOULD_WAIT if self._dry else _WAITS
        noted = any(
            entry.action == action and entry.detail.get("event") == event.key
            for entry in order_record(self._connection, order.order_id)
        )
        if not noted:
            self._record(
                order,
                action,
                {"event": event.key, "outcome": _WAITS_FOR_EDIT, "edits": list(edits)},
            )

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
            self._fail(
                order,
                event,
                short.reasons,
                details=short.details,
                short=True,
                context=short.context,
                held_up=short.held_up,
            )
            return _Outcome.FAILED
        except BookingBlocked as blocked:
            self._fail(order, event, blocked.reasons)
            return _Outcome.FAILED
        except RefundUnbookable as unbookable:
            self._make_manual(order, [event], unbookable.reasons)
            return _Outcome.APPLIED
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
            what = self._doing or "request"
            reason = f"ERPNext refused the {what} ({refusal_code(error)})"
            details = [] if error.detail is None else [error.detail]
            self._fail(order, event, [reason], details=details)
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
            PLACED_LINE_ITEMS: placed_line_items(sales, self._bound),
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
        return _Done(BOOKED_RECORD_ACTION, detail, sales_order, invoice, notices)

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
        amount = _amount(event)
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
        invoices = self._invoices(order.order_id)
        if not invoices:
            raise BookingBlocked(["The order has no Sales Invoice to pay"])
        customer: str | None = None
        allocations: list[tuple[str, Decimal]] = []
        left = amount
        for invoice in invoices:
            if customer is not None and left == 0:
                break
            self._doing = "Sales Invoice"
            found = self._erpnext.get_doc("Sales Invoice", invoice)
            if customer is None:
                found_customer = found.get("customer")
                if not isinstance(found_customer, str):
                    raise ErpNextError("Sales Invoice without a customer")
                customer = found_customer
            outstanding = cents(found.get("outstanding_amount")) or Decimal(0)
            allocated = max(Decimal(0), min(left, outstanding))
            allocations.append((invoice, allocated))
            left -= allocated
        if customer is None:
            raise ErpNextError("Sales Invoice without a customer")
        body = payment_entry_body(
            customer=customer,
            amount=amount,
            allocations=allocations,
            account=account,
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
        invoices = self._invoices(order.order_id)
        if invoices:
            identifiers["Sales Invoice"] = ", ".join(invoices)
        if fulfillment:
            identifiers["Warehouse"] = self._warehouse
        return identifiers

    def _sales_invoice(self, order_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT sales_invoice FROM orders WHERE order_id = ?", (order_id,)
        ).fetchone()
        return None if row is None else row[0]

    def _invoices(self, order_id: str) -> list[str]:
        """The order's invoices, oldest first: the placement's, then each
        that billed an edit's added units."""
        placed = self._sales_invoice(order_id)
        billed = [name for name, _ in self._edit_invoices(order_id)]
        return ([] if placed is None else [placed]) + billed

    def _edit_invoices(self, order_id: str) -> list[tuple[str, str]]:
        """Each invoice that billed an edit's added units, oldest first, and
        the edit's key: by the name the order's latest acceptance gives it,
        else as booked. The ledger names the order's own invoice."""
        record = order_record(self._connection, order_id)
        accepted = _latest_acceptance(record)
        found: list[tuple[str, str]] = []
        for entry in record:
            if entry.action != BILLED_RECORD_ACTION:
                continue
            name = _text(entry.detail.get("sales invoice"), "Sales Invoice")
            key = _text(entry.detail.get("event"), "Sales Invoice")
            found.append((accepted.get(name, name), key))
        return found

    def _entry(
        self, order: StoredOrder, action: str, event: StoredEvent
    ) -> Mapping[str, object] | None:
        """The detail of the event's latest record entry of `action`."""
        return next(
            (
                entry.detail
                for entry in reversed(order_record(self._connection, order.order_id))
                if entry.action == action and entry.detail.get("event") == event.key
            ),
            None,
        )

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
        details: Sequence[FrappeErrorDetail] = (),
        halted_on: str = "",
        context: Mapping[str, str] | None = None,
        held_up: Collection[str] = (),
    ) -> None:
        """Fail the event. A halt replaces every failure the order had, which
        said the connector would retry; another failure replaces its stream's
        failure of the other kind. `halted_on` names the documents a halt is
        about; `context` is added to its problem's, and `held_up` to the
        builds a shortfall names as held up."""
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
            message = _message(details)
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
            identifiers |= context or {}
            problem = _problem(
                order,
                event,
                reasons,
                self._documents,
                identifiers,
                halt=halt,
                short=short,
                held_up=self._held_up_so_far(order, held_up) if short else (),
                stock_gone=short and self._stock_gone(order, identifiers),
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

    def _held_up_so_far(
        self, order: StoredOrder, held_up: Collection[str]
    ) -> list[str]:
        """`held_up` and what the order's open shortfall already names. None
        is dropped while the problem is open: its fingerprint then changes
        only for a new one, and not when a try that could not read the entries
        is followed by one that could."""
        stored = self._open_shortfall(order)
        named = stored.details.get(HELD_UP_DETAIL) if stored is not None else None
        before = named.split(_HELD_UP_SEPARATOR) if named else []
        return sorted({*before, *held_up})

    def _stock_gone(self, order: StoredOrder, context: Mapping[str, str]) -> bool:
        """Whether the order's open shortfall was refused with its units in
        stock, and it or `context` has since shown them missing."""
        stored = self._open_shortfall(order)
        return stored is not None and (
            STOCK_GONE_DETAIL in stored.details
            or (IN_STOCK_CONTEXT in stored.details and SHORT_ITEMS_CONTEXT in context)
        )

    def _open_shortfall(self, order: StoredOrder) -> StoredProblem | None:
        stored = get_problem(
            self._connection, ProblemKind.ORDER_STOCK_SHORTFALL, order.order_id
        )
        return stored if stored is not None and stored.resolved_at is None else None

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
            for detail in done.earlier:
                append_record(
                    self._connection, order.order_id, self._now, done.action, detail
                )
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
        self._settle_failures(order, event.stream)

    def _settle_failures(self, order: StoredOrder, stream: Stream) -> None:
        """Resolve the stream's failure problems once none of its events
        has failed."""
        failed = self._connection.execute(
            "SELECT 1 FROM order_events WHERE order_id = ? AND stream = ?"
            " AND status = ?",
            (order.order_id, stream.value, EventStatus.FAILED.value),
        ).fetchone()
        if failed is None:
            for kind in STREAM_FAILURES[stream]:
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
    held_up: Sequence[str] = (),
    stock_gone: bool = False,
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
    if held_up:
        details[HELD_UP_DETAIL] = _HELD_UP_SEPARATOR.join(held_up)
    if stock_gone:
        details[STOCK_GONE_DETAIL] = STOCK_GONE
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


class _RefundState(Enum):
    BOOKABLE = "bookable"
    WAITING = "waiting"
    # Every refund payment failed: nothing says how to book the refund.
    FAILED = "failed"


def _refund_cash(members: Sequence[StoredEvent]) -> Decimal | None:
    """What the refund's successful payments paid back, None if they paid
    back nothing."""
    paid = sum(
        (
            _amount(e)
            for e in members
            if e.source is Source.TRANSACTION
            and e.kind == REFUND_KIND
            and e.state == _SUCCESS
        ),
        Decimal(0),
    )
    return paid or None


def _counts(
    credited: Sequence[Mapping[str, object]],
    members: Sequence[StoredEvent],
    late: StoredEvent,
) -> bool:
    """Whether the refund's credit notes count `late`, an agreement of its
    refund recorded after them. Never when `late` returns a line or shipping, whose
    units and tax the credit note cannot hold. Its adjustments are counted
    when the total follows the refund's cash, which they cannot change, or
    is what the refund's agreements return, within a cent per agreement."""
    sales = late.data.get("sales")
    if not isinstance(sales, list) or not all(
        isinstance(sale, dict) and sale.get("lineType") == _ADJUSTMENT for sale in sales
    ):
        return False
    if any(PAID_BACK in entry for entry in credited):
        return True
    agreements = [
        e
        for e in members
        if e.source is Source.AGREEMENT
        and e.status not in (EventStatus.MANUAL, EventStatus.SKIPPED)
    ]
    sold = Decimal(0)
    for agreement in agreements:
        sales = agreement.data.get("sales")
        for sale in sales if isinstance(sales, list) else []:
            if isinstance(sale, dict):
                sold += _money(sale, "totalAmount")[0]
    total = sum((parse_amount(entry.get("total")) for entry in credited), Decimal(0))
    return abs(total + sold) <= CENT * len(agreements)


def _latest_acceptance(record: Sequence[RecordEntry]) -> dict[str, str]:
    """The Sales Invoices the order's latest acceptance names, by the name
    booked, to the name accepted."""
    return next(
        (
            _accepted_invoices(e.detail)
            for e in reversed(record)
            if e.action == ACCEPTED_RECORD_ACTION
        ),
        {},
    )


def _accepted_invoices(detail: Mapping[str, object]) -> dict[str, str]:
    """The Sales Invoices an acceptance entry names, by the name booked, to
    the name accepted; none accepted as gone, which acceptance refuses."""
    documents = detail.get("documents")
    found: dict[str, str] = {}
    for doc in documents if isinstance(documents, list) else []:
        if not isinstance(doc, dict) or doc.get("doctype") != "Sales Invoice":
            continue
        booked, accepted = doc.get("booked"), doc.get("accepted")
        if isinstance(booked, str) and isinstance(accepted, str):
            found[booked] = accepted
    return found


def _billed_lines(event: StoredEvent) -> frozenset[str]:
    """The line item and shipping line IDs the agreement's sales bill."""
    sales = event.data.get("sales")
    found: set[str] = set()
    for sale in sales if isinstance(sales, list) else []:
        if not isinstance(sale, dict) or sale.get("actionType") != _ORDER_ACTION:
            continue
        line = sale.get("shippingLine") if sale.get("lineType") == _SHIPPING else None
        line_id = line.get("id") if isinstance(line, dict) else _line_item_id(sale)
        if isinstance(line_id, str):
            found.add(line_id)
    return frozenset(found)


def edit_adds_units(event: StoredEvent) -> bool:
    """Whether the event is an edit whose sales add product units."""
    sales = event.data.get("sales")
    return (
        event.data.get("type") == _EDIT_AGREEMENT
        and isinstance(sales, list)
        and adds_units(sales)
    )


def _added_line_items(event: StoredEvent) -> list[str]:
    """The numeric IDs of the line items the edit adds units to."""
    sales = event.data.get("sales")
    found = (
        _line_item_id(sale)
        for sale in (sales if isinstance(sales, list) else [])
        if isinstance(sale, dict) and _adds(sale)
    )
    return [line_id.rpartition("/")[2] for line_id in found if line_id is not None]


def _recorded_units(entries: Sequence[object]) -> dict[tuple[str, Decimal], int]:
    """The units of record entries' lines, each [item code, quantity, rate],
    by item code and rate, as `held_units` counts a Sales Order's."""
    units: dict[tuple[str, Decimal], int] = {}
    for lines in entries:
        for line in lines if isinstance(lines, list) else []:
            if not isinstance(line, list) or len(line) != _LINE_FIELDS:
                raise BookingBlocked(["The order's record has an unexpected line"])
            code, qty, rate = line
            key = (str(code), Decimal(str(rate)).quantize(CENT))
            units[key] = units.get(key, 0) + int(qty)
    return {key: qty for key, qty in units.items() if qty}


def _recorded_totals(detail: Mapping[str, object]) -> Totals:
    """The totals a record entry holds as booked."""
    found = detail.get(BOOKED_TOTALS)
    if not isinstance(found, dict):
        raise BookingBlocked(["The order's record names no booked totals"])
    try:
        return Totals(
            Decimal(str(found[_NET_TOTAL])),
            Decimal(str(found[_TAXES_TOTAL])),
            Decimal(str(found[_GRAND_TOTAL])),
        )
    except (KeyError, InvalidOperation):
        raise BookingBlocked(["The order's record names no booked totals"]) from None


def _counted(event: StoredEvent, credited: Sequence[Mapping[str, object]]) -> _Done:
    names = ", ".join(str(entry.get("credit note")) for entry in credited)
    plural = "s" if len(credited) > 1 else ""
    outcome = f"counted in credit note{plural} {names}"
    return _Done(_NOTED, {"event": event.key, "outcome": outcome})


def _no_document(_order: StoredOrder, event: StoredEvent) -> _Done:
    return _Done(_NOTED, {"event": event.key, "outcome": _NO_DOCUMENT})


def _amount(event: StoredEvent) -> Decimal:
    money = event.data.get("amountSet")
    shop = money.get("shopMoney") if isinstance(money, dict) else None
    return parse_amount(shop.get("amount") if isinstance(shop, dict) else None)


def _hours(span: timedelta) -> int:
    return int(span.total_seconds() // 3600)


def _child_rows(doc: Document, doctype: str = "Sales Invoice") -> list[Document]:
    rows = doc.get("items")
    if not isinstance(rows, list):
        raise ErpNextError(f"{doctype} without items")
    return [row for row in rows if isinstance(row, dict)]


def _number(
    row: Mapping[str, object], field: str, doctype: str = "Sales Invoice Item"
) -> Decimal:
    value = row.get(field) or 0
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ErpNextError(f"{doctype} without a numeric {field}")
    return Decimal(str(value))


def _by_index(rows: Sequence[Mapping[str, object]]) -> list[Mapping[str, object]]:
    """A document's child rows in their order."""

    def index(row: Mapping[str, object]) -> int:
        found = row.get("idx")
        return found if isinstance(found, int) else 0

    return sorted(rows, key=index)


def _optional_text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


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


def _tried(event: StoredEvent, ours: Sequence[Document]) -> bool:
    """Whether an earlier pass tried the shipment, failing it or ending on a
    request without an answer, so that Manufacture entries for it may exist:
    those are booked only once its Delivery Note has a draft."""
    return event.status is EventStatus.FAILED or bool(ours)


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


def _message(details: Sequence[FrappeErrorDetail]) -> str | None:
    """ERPNext's own texts of the refusals, which can name customers."""
    kept = [
        text
        for detail in details
        for text in (detail.exception, detail.server_messages)
        if text
    ]
    return "\n".join(kept) or None
