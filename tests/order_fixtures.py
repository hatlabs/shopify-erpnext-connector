"""Synthetic Shopify orders and a fake of the queries order intake sends.

Customer data here is invented: made-up names, an example.com address.
"""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal

import httpx

ORDER_GID_PREFIX = "gid://shopify/Order/"
# The page size the fake uses when a query names none.
_FAKE_PAGE = 250

CUSTOMER_FIRST_NAME = "Testi"
CUSTOMER_LAST_NAME = "Asiakas"
CUSTOMER_EMAIL = "buyer@example.com"
CUSTOMER_STREET = "1 Example Street"

_AGREEMENT_TYPES = {
    "ORDER": "OrderAgreement",
    "ORDER_EDIT": "OrderEditAgreement",
    "REFUND": "RefundAgreement",
    "RETURN": "ReturnAgreement",
}
# Order fields the fake returns only to a query that names them.
_QUERIED_FIELDS = ("refunds", "lineItems", "netPaymentSet")
_OPERATIONS = ("OrderChanges", "IntakeOrder", "OrderAgreements", "AgreementSales")

Node = dict[str, object]


def order_gid(n: int) -> str:
    return f"{ORDER_GID_PREFIX}{n}"


def shopify_time(moment: datetime) -> str:
    """A time as Shopify writes it: UTC, whole seconds, a trailing Z."""
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def money(amount: str) -> Node:
    return {"shopMoney": {"amount": amount, "currencyCode": "EUR"}}


def product_sale(n: int, quantity: int, amount: str, action: str = "ORDER") -> Node:
    return {
        "__typename": "ProductSale",
        "id": f"gid://shopify/ProductSale/{n}",
        "actionType": action,
        "lineType": "PRODUCT",
        "quantity": quantity,
        "totalAmount": money(amount),
        "totalTaxAmount": money("0.00"),
        "taxes": [],
        "lineItem": {
            "id": f"gid://shopify/LineItem/{n}",
            "sku": f"TEST-ITEM-{n:03}",
            "variant": {"id": f"gid://shopify/ProductVariant/{n}"},
        },
    }


def taxed_sale(
    n: int, quantity: int, amount: str, tax: str, rate: str = "0.255"
) -> Node:
    """A product sale of `quantity` units of variant `n`, `amount` with tax."""
    sale = product_sale(n, quantity, amount)
    sale["totalTaxAmount"] = money(tax)
    sale["taxes"] = _taxes(tax, rate)
    return sale


def shipping_sale(n: int, amount: str, tax: str, rate: str = "0.255") -> Node:
    return {
        "__typename": "ShippingLineSale",
        "id": f"gid://shopify/ShippingLineSale/{n}",
        "actionType": "ORDER",
        "lineType": "SHIPPING",
        "quantity": None,
        "totalAmount": money(amount),
        "totalTaxAmount": money(tax),
        "taxes": _taxes(tax, rate),
        "shippingLine": {"id": f"gid://shopify/ShippingLine/{n}", "title": "Standard"},
    }


def other_sale(n: int, line_type: str, amount: str) -> Node:
    """A sale of a line type the connector does not book, such as TIP."""
    typename = "".join(word.title() for word in line_type.split("_")) + "Sale"
    return {
        "__typename": typename,
        "id": f"gid://shopify/{typename}/{n}",
        "actionType": "ORDER",
        "lineType": line_type,
        "quantity": None,
        "totalAmount": money(amount),
        "totalTaxAmount": money("0.00"),
        "taxes": [],
    }


def _taxes(tax: str, rate: str) -> list[Node]:
    if Decimal(tax) == 0:
        return []
    return [{"amount": money(tax), "taxLine": {"title": "VAT", "rate": float(rate)}}]


def agreement(
    n: int,
    reason: str,
    happened_at: datetime,
    sales: list[Node] | None = None,
    refund: int | None = None,
) -> Node:
    """Agreement `n`; a refund agreement names Refund `refund`, or none."""
    typename = _AGREEMENT_TYPES[reason]
    node: Node = {
        "__typename": typename,
        "id": f"gid://shopify/{typename}/{n}",
        "happenedAt": shopify_time(happened_at),
        "reason": reason,
        "sales": [product_sale(n, 1, "10.00")] if sales is None else sales,
    }
    if reason == "REFUND":
        node["refund"] = None if refund is None else {"id": refund_gid(refund)}
    return node


def refund_gid(n: int) -> str:
    return f"gid://shopify/Refund/{n}"


def refund(n: int, created_at: datetime, transactions: list[Node]) -> Node:
    """Refund `n` listing the given `transaction` nodes."""
    return {
        "id": refund_gid(n),
        "createdAt": shopify_time(created_at),
        "transactions": {
            "nodes": [
                {"id": t["id"], "kind": t["kind"], "status": t["status"]}
                for t in transactions
            ],
            "pageInfo": {"hasNextPage": False},
        },
    }


def line_item(n: int, current: int, unfulfilled: int) -> Node:
    return {
        "id": f"gid://shopify/LineItem/{n}",
        "currentQuantity": current,
        "unfulfilledQuantity": unfulfilled,
    }


def transaction(
    n: int, kind: str, status: str, processed_at: datetime, amount: str = "10.00"
) -> Node:
    return {
        "id": f"gid://shopify/OrderTransaction/{n}",
        "kind": kind,
        "status": status,
        "gateway": "manual",
        "processedAt": shopify_time(processed_at),
        "createdAt": shopify_time(processed_at),
        "amountSet": money(amount),
        "parentTransaction": None,
    }


def fulfillment(
    n: int,
    status: str,
    created_at: datetime,
    updated_at: datetime | None = None,
    lines: list[tuple[int, int]] | None = None,
) -> Node:
    """Fulfillment `n` of (line item, quantity) `lines`; without them, one
    unit of line item `n`."""
    shipped = [(n, 1)] if lines is None else lines
    return {
        "id": f"gid://shopify/Fulfillment/{n}",
        "name": f"#{n}-F1",
        "status": status,
        "createdAt": shopify_time(created_at),
        "updatedAt": shopify_time(updated_at or created_at),
        "fulfillmentLineItems": {
            "nodes": [
                {"lineItem": {"id": f"gid://shopify/LineItem/{line}"}, "quantity": qty}
                for line, qty in shipped
            ],
            "pageInfo": {"hasNextPage": False},
        },
    }


def _placed_sum(agreements: list[Node], key: str) -> str:
    """The sum of `key` amounts over the order agreements' sales."""
    total = Decimal(0)
    for placed in agreements:
        sales = placed["sales"] if placed.get("reason") == "ORDER" else []
        assert isinstance(sales, list)
        for sale in sales:
            amount = sale[key]["shopMoney"]["amount"]
            total += Decimal(amount)
    return f"{total:.2f}"


def _placed_lines(agreements: list[Node]) -> list[Node]:
    """The order agreements' product sales as unfulfilled line items, less
    the units later agreements return, as Shopify lowers both quantities on
    a refund or edit of unfulfilled units."""
    quantities: dict[str, int] = {}
    for placed in agreements:
        sales = placed["sales"]
        assert isinstance(sales, list)
        placement = placed.get("reason") == "ORDER"
        for sale in sales:
            if sale["lineType"] != "PRODUCT":
                continue
            line_id = sale["lineItem"]["id"]
            if placement:
                quantities[line_id] = sale["quantity"]
            elif sale.get("actionType") == "RETURN" and line_id in quantities:
                quantities[line_id] += sale["quantity"]
    return [
        {"id": line_id, "currentQuantity": left, "unfulfilledQuantity": left}
        for line_id, left in quantities.items()
    ]


_PAID = {"SALE": 1, "CAPTURE": 1, "REFUND": -1}


def _net_payment(transactions: list[Node]) -> str:
    """Successful sales and captures less successful refunds."""
    total = Decimal(0)
    for t in transactions:
        if t["status"] == "SUCCESS" and t["kind"] in _PAID:
            amount = _dict(_dict(t["amountSet"])["shopMoney"])["amount"]
            total += _PAID[str(t["kind"])] * Decimal(str(amount))
    return f"{total:.2f}"


def address(country: str = "FI") -> Node:
    return {
        "firstName": CUSTOMER_FIRST_NAME,
        "lastName": CUSTOMER_LAST_NAME,
        "company": None,
        "address1": CUSTOMER_STREET,
        "address2": None,
        "city": "Testville",
        "zip": "00000",
        "provinceCode": None,
        "countryCodeV2": country,
    }


def order_node(
    n: int,
    *,
    created_at: datetime,
    updated_at: datetime | None = None,
    tags: tuple[str, ...] = (),
    cancelled_at: datetime | None = None,
    agreements: list[Node] | None = None,
    transactions: list[Node] | None = None,
    fulfillments: list[Node] | None = None,
    refunds: list[Node] | None = None,
    line_items: list[Node] | None = None,
    net_payment: str | None = None,
    country: str = "FI",
    tax_id: str | None = None,
    guest: bool = False,
) -> Node:
    """An order as intake reads it; agreements hold their sales as plain lists.

    Without `agreements` the order has one order agreement at `created_at`.
    A `guest` order has no customer. Shopify's original total and tax are
    those of the order agreement's sales. Without `line_items` each product
    sale of the order agreement is a line item with nothing fulfilled, and
    without `net_payment` it is what the successful transactions moved.
    """
    agreements = (
        [agreement(n, "ORDER", created_at)] if agreements is None else agreements
    )
    transactions = [] if transactions is None else transactions
    customer: Node | None = (
        None
        if guest
        else {
            "id": "gid://shopify/Customer/1",
            "firstName": CUSTOMER_FIRST_NAME,
            "lastName": CUSTOMER_LAST_NAME,
            "email": CUSTOMER_EMAIL,
            "taxSettings": {"taxId": tax_id},
        }
    )
    return {
        "id": order_gid(n),
        "legacyResourceId": str(n),
        "name": f"#{n}",
        "createdAt": shopify_time(created_at),
        "updatedAt": shopify_time(updated_at or created_at),
        "cancelledAt": None if cancelled_at is None else shopify_time(cancelled_at),
        "cancelReason": None if cancelled_at is None else "CUSTOMER",
        "tags": list(tags),
        "email": CUSTOMER_EMAIL,
        "customer": customer,
        "billingAddress": address(country),
        "shippingAddress": address(country),
        "originalTotalPriceSet": money(_placed_sum(agreements, "totalAmount")),
        "totalTaxSet": money(_placed_sum(agreements, "totalTaxAmount")),
        "netPaymentSet": money(
            _net_payment(transactions) if net_payment is None else net_payment
        ),
        "agreements": agreements,
        "transactions": transactions,
        "fulfillments": [] if fulfillments is None else fulfillments,
        "refunds": [] if refunds is None else refunds,
        "lineItems": {
            "nodes": _placed_lines(agreements) if line_items is None else line_items,
            "pageInfo": {"hasNextPage": False},
        },
    }


@dataclass
class FakeOrderShop:
    """Shopify answering order intake's queries, for a mock transport.

    `orders` maps an order GID to its `order_node`. The search filters on
    `updated_at:>=` and sorts by `updatedAt`; connections page by the
    `first` each query sends, with list indices as cursors. With
    `customers_denied` customer fields come back null beside ACCESS_DENIED
    errors, as without protected customer data access, for every order or
    for those in `denied_orders`; with `down` every query answers 500, and
    reads of the orders in `broken_orders` do.
    """

    orders: dict[str, Node] = field(default_factory=dict)
    searches: list[str] = field(default_factory=list)
    order_reads: list[str] = field(default_factory=list)
    customers_denied: bool = False
    denied_orders: set[str] = field(default_factory=set)
    down: bool = False
    broken_orders: set[str] = field(default_factory=set)

    def add(self, node: Node) -> None:
        self.orders[str(node["id"])] = node

    def update(self, n: int, updated_at: datetime, **changes: object) -> None:
        node = self.orders[order_gid(n)]
        node.update(changes)
        node["updatedAt"] = shopify_time(updated_at)

    @staticmethod
    def handles(query: str) -> bool:
        return any(f"query {name}" in query for name in _OPERATIONS)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(500, json={})
        body = json.loads(request.content)
        query: str = body["query"]
        variables: Node = body["variables"]
        if "query OrderChanges" in query:
            return self._changes(variables)
        node = self.orders.get(str(variables["id"]))
        if node is None:
            # A deleted order, or one that never existed, reads as null.
            return _data({"order": None})
        if node["id"] in self.broken_orders:
            return httpx.Response(500, json={})
        if "query IntakeOrder" in query:
            self.order_reads.append(str(node["id"]))
            return self._order(node, variables, query)
        if "query OrderAgreements" in query:
            agreements = self._agreements(node, variables, variables["after"])
            return _data({"order": {"agreements": agreements}})
        if "query AgreementSales" in query:
            chosen = _dict(_list(node["agreements"])[_start(variables["after"])])
            sales = _page(
                _list(chosen["sales"]), variables["salesFirst"], variables["salesAfter"]
            )
            return _data(
                {
                    "order": {
                        "agreements": {"nodes": [{"id": chosen["id"], "sales": sales}]}
                    }
                }
            )
        raise AssertionError(f"unexpected query: {query}")

    def _changes(self, variables: Node) -> httpx.Response:
        search = str(variables["query"])
        self.searches.append(search)
        since = search.removeprefix("updated_at:>='").removesuffix("'")
        found = sorted(
            (n for n in self.orders.values() if str(n["updatedAt"]) >= since),
            key=lambda n: str(n["updatedAt"]),
        )
        rows: list[object] = [
            {
                "id": n["id"],
                "legacyResourceId": n["legacyResourceId"],
                "updatedAt": n["updatedAt"],
            }
            for n in found
        ]
        return _data({"orders": _page(rows, variables["first"], variables["after"])})

    def _order(self, node: Node, variables: Node, query: str) -> httpx.Response:
        # Fields a query does not name are left out, as Shopify does.
        rendered = {
            key: value
            for key, value in node.items()
            if key not in ("agreements", "fulfillments")
            and (key not in _QUERIED_FIELDS or f" {key}" in query)
        }
        agreements = self._agreements(node, variables, None)
        if "on RefundAgreement { refund { id } }" not in query:
            for edge in _list(agreements["edges"]):
                _dict(_dict(edge)["node"]).pop("refund", None)
        rendered["agreements"] = agreements
        rendered["fulfillments"] = node["fulfillments"]
        errors: list[Node] = []
        if self.customers_denied or node["id"] in self.denied_orders:
            for key in ("customer", "billingAddress", "shippingAddress"):
                rendered[key] = None
                errors.append(
                    {
                        "message": "Access denied",
                        "path": ["order", key],
                        "extensions": {"code": "ACCESS_DENIED"},
                    }
                )
        body: Node = {"data": {"order": rendered}}
        if errors:
            body["errors"] = errors
        return httpx.Response(200, json=body)

    @staticmethod
    def _agreements(node: Node, variables: Node, after: object) -> Node:
        agreements = _list(node["agreements"])
        start = _start(after)
        first = _int(variables["agreementsFirst"])
        chosen = agreements[start : start + first]
        edges = [
            {
                "cursor": str(start + i),
                "node": {
                    **_dict(a),
                    "sales": _page(_list(_dict(a)["sales"]), variables["salesFirst"]),
                },
            }
            for i, a in enumerate(chosen)
        ]
        return {
            "edges": edges,
            "pageInfo": {
                "hasNextPage": start + first < len(agreements),
                "endCursor": str(start + len(chosen) - 1) if chosen else after,
            },
        }


def _data(data: Node) -> httpx.Response:
    return httpx.Response(200, json={"data": data})


def _page(rows: list[object], first: object, after: object = None) -> Node:
    start = _start(after)
    size = _FAKE_PAGE if first is None else _int(first)
    chosen = rows[start : start + size]
    return {
        "nodes": chosen,
        "pageInfo": {
            "hasNextPage": start + size < len(rows),
            "endCursor": str(start + len(chosen) - 1) if chosen else after,
        },
    }


def _start(after: object) -> int:
    return 0 if after is None else int(str(after)) + 1


def _int(value: object) -> int:
    assert isinstance(value, int)
    return value


def _list(value: object) -> list[object]:
    assert isinstance(value, list)
    return value


def _dict(value: object) -> Node:
    assert isinstance(value, dict)
    return value
