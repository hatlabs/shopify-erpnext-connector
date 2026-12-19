"""Real refund, cancellation and edit shapes, as Shopify produced them.

The orders in `fixtures/refund_orders.json` come from a one-off, read-only
export of the production shop: every order created in the 90 days before
2026-12-18 that had a refund, a cancellation or an order edit, read with
intake's order query. Each order was then scrubbed and renumbered:

- Only the fields intake's order query asks for were kept, each from an
  allow-list. Customer and address fields are invented (`Test Customer n`,
  `customer<n>@example.com`, `n Example Street`); the country and province
  stay, since VAT follows them. A tax ID is a placeholder of zeros, kept only
  to show one was present. Tags were all empty.
- Order names are `#F1001` onwards and every Shopify ID is renumbered per
  type, consistently across all fixtures, so references between agreements,
  refunds, transactions, fulfillments and line items still hold.
- SKUs, quantities, amounts, currencies, kinds, statuses, gateways, carrier
  and tax titles, and timestamps are Shopify's own.

Each fixture's key names its shape. It carries Shopify's own totals: the sum
of every sale over all its agreements, and the order's net payment. Each
`node()` is an `order_node` as `FakeOrderShop.add` takes it.
"""

import copy
import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from order_fixtures import Node

_PATH = Path(__file__).parent / "fixtures" / "refund_orders.json"


@dataclass(frozen=True)
class RefundFixture:
    shape: str
    description: str
    agreement_sales: Decimal
    net_payment: Decimal
    order: Node

    def node(self) -> Node:
        """A copy of the order, safe for a test to change."""
        return copy.deepcopy(self.order)


def _load() -> dict[str, RefundFixture]:
    raw = json.loads(_PATH.read_text())
    assert isinstance(raw, dict)
    fixtures: dict[str, RefundFixture] = {}
    for shape, entry in raw.items():
        assert isinstance(entry, dict)
        order = entry["order"]
        assert isinstance(order, dict)
        fixtures[shape] = RefundFixture(
            shape=shape,
            description=str(entry["description"]),
            agreement_sales=Decimal(str(entry["agreement_sales"])),
            net_payment=Decimal(str(entry["net_payment"])),
            order=order,
        )
    return fixtures


REFUND_FIXTURES = _load()
