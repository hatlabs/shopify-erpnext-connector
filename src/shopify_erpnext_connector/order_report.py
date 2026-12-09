"""The order dry-run report: built placement totals against Shopify's.

Each order read in order dry-run whose placement booking would have made
documents is compared: the built grand total with Shopify's original total,
and the tax on the sales with Shopify's tax total where the record holds it.
Amounts match to the cent. An order whose record has no Shopify totals, read
before they were recorded, is not comparable; one whose placement would be
blocked and is not yet placed counts as blocked. Orders still waiting for
their placement are left out.
"""

import sqlite3
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation

from shopify_erpnext_connector.booking import (
    BOOKED_TOTALS,
    BUILT_TAX,
    SHOPIFY_GRAND_TOTAL,
    SHOPIFY_TAX,
    SHOPIFY_TOTALS,
)
from shopify_erpnext_connector.intake import (
    ORDER_REASON,
    EventStatus,
    Source,
    order_events,
    order_record,
)

_WOULD_BOOK = "would book"
_WOULD_BLOCK = "would block"
_GRAND_TOTAL = "grand_total"
_CENT = Decimal("0.01")


@dataclass(frozen=True)
class Difference:
    """An order whose built totals differ from Shopify's; a tax is None
    where it was not compared."""

    order: str
    built_total: str
    shopify_total: str
    built_tax: str | None
    shopify_tax: str | None


@dataclass(frozen=True)
class OrderReport:
    compared: int
    matching: int
    differing: tuple[Difference, ...]
    not_comparable: int
    blocked: int


def order_report(connection: sqlite3.Connection) -> OrderReport:
    matching = not_comparable = blocked = 0
    differing: list[Difference] = []
    rows = connection.execute(
        "SELECT order_id, name FROM orders WHERE dry_run = 1 ORDER BY created_at, name"
    ).fetchall()
    for order_id, name in rows:
        placement = next(
            (
                e
                for e in order_events(connection, order_id)
                if e.source is Source.AGREEMENT and e.kind == ORDER_REASON
            ),
            None,
        )
        if placement is None:
            continue
        entries = [
            e
            for e in order_record(connection, order_id)
            if e.detail.get("event") == placement.key
        ]
        if placement.status is not EventStatus.APPLIED:
            blocked += any(e.action == _WOULD_BLOCK for e in entries)
            continue
        booked = [e for e in entries if e.action == _WOULD_BOOK]
        if not booked:
            continue
        detail = booked[-1].detail
        compared = _compared(detail.get(BOOKED_TOTALS), detail.get(SHOPIFY_TOTALS))
        if compared is None:
            not_comparable += 1
            continue
        difference = _difference(
            name, *compared, detail.get(BUILT_TAX), detail.get(SHOPIFY_TOTALS)
        )
        if difference is None:
            matching += 1
        else:
            differing.append(difference)
    return OrderReport(
        compared=matching + len(differing),
        matching=matching,
        differing=tuple(differing),
        not_comparable=not_comparable,
        blocked=blocked,
    )


def _compared(totals: object, shopify: object) -> tuple[str, str] | None:
    """The built and Shopify's grand totals, if the record holds both."""
    built = totals.get(_GRAND_TOTAL) if isinstance(totals, dict) else None
    theirs = shopify.get(SHOPIFY_GRAND_TOTAL) if isinstance(shopify, dict) else None
    if isinstance(built, str) and isinstance(theirs, str):
        return built, theirs
    return None


def _difference(
    name: str, built_total: str, shopify_total: str, built_tax: object, shopify: object
) -> Difference | None:
    """The order's difference, or None when its totals match; taxes count
    only where the record holds both."""
    shopify_tax = shopify.get(SHOPIFY_TAX) if isinstance(shopify, dict) else None
    taxes = (
        (built_tax, shopify_tax)
        if isinstance(built_tax, str) and isinstance(shopify_tax, str)
        else None
    )
    if _same(built_total, shopify_total) and (taxes is None or _same(*taxes)):
        return None
    return Difference(
        name,
        built_total,
        shopify_total,
        None if taxes is None else taxes[0],
        None if taxes is None else taxes[1],
    )


def _same(one: str, other: str) -> bool:
    """Whether the amounts are equal to the cent; an unreadable one is not."""
    try:
        return Decimal(one).quantize(_CENT) == Decimal(other).quantize(_CENT)
    except InvalidOperation:
        return False
