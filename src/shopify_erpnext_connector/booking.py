"""Booking connector-owned Shopify orders in ERPNext.

An order's placement agreement becomes a Customer and its addresses, a
submitted Sales Order and its first submitted Sales Invoice; each successful
sale or capture becomes a Payment Entry against that invoice. Amounts are
Shopify's: net item rates, Shopify's tax amounts as Actual rows on the
destination country's VAT account, shipping as an Actual row on the shipping
income account. A draft whose ERPNext-computed totals differ from Shopify's
by a cent is not submitted.

This half builds documents from Shopify's data without I/O.
"""

import re
import unicodedata
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from shopify_erpnext_connector.config import EU_MEMBER_STATES, OrdersConfig
from shopify_erpnext_connector.erpnext import Document, TotalsCheck

# Frappe's length of a Data field, such as names and address lines.
FRAPPE_DATA_LENGTH = 140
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
        return (self.line1, self.line2, self.city, self.pincode, self.country_code)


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
    """An Actual row; `vat` rows keep Shopify's amount as entered."""

    account: str
    description: str
    amount: Decimal
    vat: bool = False


@dataclass(frozen=True)
class Totals:
    net_total: Decimal
    taxes: Decimal
    grand_total: Decimal

    def as_record(self) -> dict[str, str]:
        return {
            _NET_TOTAL: str(self.net_total),
            _TAXES_TOTAL: str(self.taxes),
            _GRAND_TOTAL: str(self.grand_total),
        }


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
    # Why the order is flagged under R25, if it is.
    vat_notice: str | None


@dataclass(frozen=True)
class Parties:
    """The ERPNext names the order's documents point to."""

    customer: str
    billing_address: str | None
    shipping_address: str | None
    tax_id: str | None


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
        name = _bounded(full, "customer name", truncated)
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
        taxes.append(TaxRow(vat_account, f"{_tax_title(sale)}: {what}", tax, True))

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
        "address_title": address.title or customer,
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


def totals_match(expected: Totals) -> TotalsCheck:
    """Whether a draft's computed totals equal Shopify's to the cent."""
    wanted = {
        _NET_TOTAL: expected.net_total,
        _TAXES_TOTAL: expected.taxes,
        _GRAND_TOTAL: expected.grand_total,
    }

    def check(doc: Document) -> bool:
        return all(cents(doc.get(field)) == value for field, value in wanted.items())

    return check


def paid_amount_matches(amount: Decimal) -> TotalsCheck:
    def check(doc: Document) -> bool:
        return cents(doc.get("paid_amount")) == amount

    return check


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
                "dont_recompute_tax": int(row.vat),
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
        title=_bounded(company or title, f"{kind} address title", truncated),
        line1=_bounded(_raw(node, "address1"), f"{kind} address line 1", truncated),
        line2=_bounded(_raw(node, "address2"), f"{kind} address line 2", truncated),
        city=_bounded(_raw(node, "city"), f"{kind} address city", truncated),
        pincode=_bounded(_raw(node, "zip"), f"{kind} address postal code", truncated),
        state=_bounded(_raw(node, "provinceCode"), f"{kind} address state", truncated),
        country_code=country if len(country) == 2 and country.isalpha() else "",
    )


def _raw(node: Mapping[str, object], key: str) -> str:
    value = node.get(key)
    return value if isinstance(value, str) else ""


def _bounded(value: str, label: str, truncated: list[str]) -> str:
    """Text cleaned and cut to ERPNext's length; a cut is noted by `label`."""
    cleaned = _clean(value)
    if len(cleaned) > FRAPPE_DATA_LENGTH:
        truncated.append(label)
        return cleaned[:FRAPPE_DATA_LENGTH].rstrip()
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
