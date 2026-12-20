"""Sellable stock of a bound Item from its Bin in the connector's warehouse.

Sellable is what may be offered on Shopify: stock on hand less what Sales
Orders and Work Orders have reserved and less the Shopify orders ERPNext has
not mirrored yet. The oversell shortfall is order demand, Sales Order
reservations and unmirrored Shopify orders, beyond what stock on hand and
planned production leave once Work Orders have taken their reservations.
Planned production is not sellable, but it does cover demand. Work Orders
reserving more than there is raise no shortfall by themselves.

A build-to-order item also sells what its parts allow, from one pool of
parts shared by every build-to-order item and by the parts sold on their
own. Its own term counts its open demand in place of the Bin's reservations
and adds its planned output, so booking a Sales Order, submitting a Work
Order and booking its Manufacture entry each leave the sellable values as
they were. An item whose own term is negative takes the missing units' parts
from the pool before anything else is counted. Its buildable count is never
below minus its planned output: a part deficit cuts only an item's own
planned output, never finished units on the shelf. A part's own oversell
keeps the finished-stock rule, so a Work Order's reservation alone is never
an oversell on the part's listing.
"""

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from decimal import Decimal
from fractions import Fraction

from shopify_erpnext_connector.custom_fields import INVENTORY_FIELDS, field_problems
from shopify_erpnext_connector.erpnext import (
    ErpNextClient,
    ErpNextError,
    ErpNextPermissionError,
)
from shopify_erpnext_connector.numeric import is_number

# Item codes per Bin request, keeping the `in` filter's URL short.
BIN_CHUNK_SIZE = 100

# Keys of `Sellable.explanation`, which decision records store.
ACTUAL_QTY = "actual_qty"
RESERVED_QTY = "reserved_qty"
RESERVED_QTY_FOR_PRODUCTION = "reserved_qty_for_production"
PLANNED_QTY = "planned_qty"
UNMIRRORED = "unmirrored"
SELLABLE = "sellable"
SHORTFALL = "shortfall"
OLD_FORMULA = "old_formula"
DEMAND = "demand"
OWN_TERM = "own_term"
LIMITING_PART = "limiting_part"
LIMITING_PART_POOL = "limiting_part_pool"
BUILDABLE = "buildable"
POOL = "pool"

# A decision record's explanation value: a quantity, or the limiting part's code.
ExplanationValue = float | int | str

BIN_FIELDS = (
    "item_code",
    ACTUAL_QTY,
    RESERVED_QTY,
    RESERVED_QTY_FOR_PRODUCTION,
    PLANNED_QTY,
)


def quantity(value: float) -> Decimal:
    """ERPNext's float as the decimal it was entered as.

    Binary float arithmetic can land just below a whole number, which floor
    would turn into a lost unit.
    """
    return Decimal(str(value))


@dataclass(frozen=True)
class BinQuantities:
    actual: float
    reserved: float
    reserved_for_production: float
    planned: float


ZERO_BIN = BinQuantities(0, 0, 0, 0)


@dataclass(frozen=True)
class Sellable:
    """The quantities of one computation, kept for the decision record.

    `shortfall` is the order demand that stock and planned production leave
    uncovered after Work Order reservations, 0 when there is no oversell.
    `old_formula` is what ecommerce-integrations would push. `pooled` holds
    the shared pool's figures for a build-to-order item or one of its parts.
    """

    bin: BinQuantities
    unmirrored: int
    sellable: int
    shortfall: int
    old_formula: int
    pooled: Mapping[str, ExplanationValue] = field(default_factory=dict)

    def explanation(self) -> dict[str, ExplanationValue]:
        return {
            ACTUAL_QTY: self.bin.actual,
            RESERVED_QTY: self.bin.reserved,
            RESERVED_QTY_FOR_PRODUCTION: self.bin.reserved_for_production,
            PLANNED_QTY: self.bin.planned,
            UNMIRRORED: self.unmirrored,
            **self.pooled,
            SELLABLE: self.sellable,
            SHORTFALL: self.shortfall,
            OLD_FORMULA: self.old_formula,
        }


def compute_sellable(bin: BinQuantities, unmirrored: int) -> Sellable:
    free = (
        quantity(bin.actual)
        - quantity(bin.reserved)
        - quantity(bin.reserved_for_production)
        - unmirrored
    )
    orders = quantity(bin.reserved) + unmirrored
    # Work Orders take their share first, so an excess of theirs alone is no
    # oversell, but an order arriving after they took everything is.
    left_for_orders = max(
        Decimal(0),
        quantity(bin.actual)
        + quantity(bin.planned)
        - quantity(bin.reserved_for_production),
    )
    uncovered = orders - left_for_orders
    return Sellable(
        bin=bin,
        unmirrored=unmirrored,
        sellable=max(0, math.floor(free)),
        shortfall=max(0, math.ceil(uncovered)),
        old_formula=_old_formula(bin),
    )


def _old_formula(bin: BinQuantities) -> int:
    # ecommerce-integrations pushes cint(actual) - cint(reserved).
    return int(bin.actual) - int(bin.reserved)


@dataclass(frozen=True)
class Part:
    """A stock part of a build-to-order item and how much one unit takes."""

    item_code: str
    per_unit: Fraction


def compute_build_to_order(
    parts_lists: Mapping[str, Sequence[Part]],
    bins: Mapping[str, BinQuantities],
    demand: Mapping[str, Decimal],
    unmirrored: Mapping[str, int],
) -> dict[str, Sellable]:
    """The sellable stock of each build-to-order item in `parts_lists` and of
    each of their parts, against one shared pool of parts.

    `demand` is each build-to-order item's open demand, `unmirrored` the
    unmirrored Shopify units per item code. Exact fractions keep a per-unit
    quantity such as 2/3 from losing a unit to rounding.
    """
    pool = {
        part.item_code: _pool(bins[part.item_code], unmirrored.get(part.item_code, 0))
        for parts in parts_lists.values()
        for part in parts
    }
    own = {
        code: _own_term(bins[code], _exact(demand.get(code, Decimal(0))))
        - unmirrored.get(code, 0)
        for code in parts_lists
    }
    taken = {code: max(Fraction(0), -term) for code, term in own.items()}
    for code, parts in parts_lists.items():
        for part in parts:
            pool[part.item_code] -= taken[code] * part.per_unit

    results: dict[str, Sellable] = {}
    for code, pooled in pool.items():
        phase_a = compute_sellable(bins[code], unmirrored.get(code, 0))
        results[code] = Sellable(
            bin=bins[code],
            unmirrored=unmirrored.get(code, 0),
            sellable=max(0, math.floor(pooled)),
            shortfall=phase_a.shortfall,
            old_formula=phase_a.old_formula,
            pooled={POOL: _shown(pooled)},
        )
    for code, parts in parts_lists.items():
        results[code] = _build_to_order_sellable(
            code,
            parts,
            bins[code],
            _exact(demand.get(code, Decimal(0))),
            unmirrored.get(code, 0),
            own[code],
            taken[code],
            pool,
        )
    return results


def _build_to_order_sellable(
    code: str,
    parts: Sequence[Part],
    bin: BinQuantities,
    demand: Fraction,
    unmirrored: int,
    own: Fraction,
    taken: Fraction,
    pool: Mapping[str, Fraction],
) -> Sellable:
    planned = _exact(quantity(bin.planned))
    limiting, raw = min(
        ((part, math.floor(pool[part.item_code] / part.per_unit)) for part in parts),
        key=lambda counted: (counted[1], counted[0].item_code),
    )
    buildable = max(raw, -math.floor(planned))
    # What the parts allowed before this item's own uncovered demand took its
    # share: they back its planned output first, then cover its orders.
    before = min(
        math.floor(pool[part.item_code] / part.per_unit + taken) for part in parts
    )
    backed_planned = max(Fraction(0), planned + min(0, before))
    finished = _exact(quantity(bin.actual)) - _exact(
        quantity(bin.reserved_for_production)
    )
    covered = max(Fraction(0), finished + backed_planned) + max(0, before)
    return Sellable(
        bin=bin,
        unmirrored=unmirrored,
        sellable=max(0, math.floor(max(Fraction(0), own)) + buildable),
        shortfall=max(0, math.ceil(demand + unmirrored - covered)),
        old_formula=_old_formula(bin),
        pooled={
            DEMAND: _shown(demand),
            OWN_TERM: _shown(own),
            LIMITING_PART: limiting.item_code,
            LIMITING_PART_POOL: _shown(pool[limiting.item_code]),
            BUILDABLE: buildable,
        },
    )


def _pool(bin: BinQuantities, unmirrored: int) -> Fraction:
    """A part's stock that neither its own orders nor Work Orders hold, not
    floored: a deficit lowers what the parts allow every item using it."""
    free = (
        quantity(bin.actual)
        - quantity(bin.reserved)
        - quantity(bin.reserved_for_production)
    )
    return _exact(free) - unmirrored


def _own_term(bin: BinQuantities, demand: Fraction) -> Fraction:
    """Finished stock and planned output less open demand and production
    reservations, before unmirrored orders."""
    return (
        _exact(quantity(bin.actual))
        - demand
        - _exact(quantity(bin.reserved_for_production))
        + _exact(quantity(bin.planned))
    )


def _exact(value: Decimal) -> Fraction:
    return Fraction(value)


def _shown(value: Fraction) -> float | int:
    """A quantity as the decision record stores it."""
    return value.numerator if value.denominator == 1 else float(value)


class WarehouseError(Exception):
    """The configured warehouse is missing, unreadable or holds no stock."""


def check_warehouse(client: ErpNextClient, warehouse: str) -> None:
    """Raise `WarehouseError` unless `warehouse` is an enabled leaf warehouse.

    `fetch_bins` filters by the name alone, so a misspelt, group or disabled
    warehouse would read as no stock: Bins exist only on leaf warehouses, and
    ERPNext refuses stock transactions in a disabled one. The name must match
    exactly: ERPNext's filter ignores case, but Sales Order lines are matched
    against the configured name as written. ERPNext errors other than a
    refused read propagate: they say nothing about the warehouse.
    """
    key = "erpnext.warehouse"
    try:
        rows = client.get_list(
            "Warehouse",
            fields=["name", "is_group", "disabled"],
            filters=[("name", "=", warehouse)],
        )
    except ErpNextPermissionError:
        raise WarehouseError(
            f"{key}: the connector's ERPNext user cannot read Warehouse"
        ) from None
    what = f"{key}: Warehouse '{warehouse}'"
    if not rows:
        raise WarehouseError(f"{what} does not exist in ERPNext")
    row = rows[0]
    if row.get("name") != warehouse:
        raise WarehouseError(f"{what} is named '{row.get('name')}' in ERPNext")
    reasons = [
        reason
        for field, reason in (("is_group", "is a group"), ("disabled", "is disabled"))
        if row.get(field)
    ]
    if reasons:
        raise WarehouseError(f"{what} {' and '.join(reasons)}")


class InventoryFieldsError(Exception):
    """A custom field inventory sync reads is missing or unreadable."""


def check_inventory_fields(client: ErpNextClient) -> None:
    """Raise `InventoryFieldsError` naming every field in `INVENTORY_FIELDS`
    the connector cannot read; ERPNext errors other than a refused read
    propagate."""
    problems = [
        problem
        for doctype, fields in INVENTORY_FIELDS.items()
        for problem in field_problems(client, doctype, fields)[0]
    ]
    if problems:
        raise InventoryFieldsError("; ".join(problems))


def fetch_bins(
    client: ErpNextClient, item_codes: Sequence[str], warehouse: str
) -> dict[str, BinQuantities]:
    """The Bin of each item in `warehouse`; an item without one has zeros."""
    bins = dict.fromkeys(item_codes, ZERO_BIN)
    codes = list(bins)
    for start in range(0, len(codes), BIN_CHUNK_SIZE):
        rows = client.get_list(
            "Bin",
            fields=BIN_FIELDS,
            filters=[
                ("warehouse", "=", warehouse),
                ("item_code", "in", codes[start : start + BIN_CHUNK_SIZE]),
            ],
        )
        for row in rows:
            code, quantities = _parse_bin(row)
            bins[code] = quantities
    return bins


def _parse_bin(row: Mapping[str, object]) -> tuple[str, BinQuantities]:
    code = row.get("item_code")
    values = [row.get(field) for field in BIN_FIELDS[1:]]
    if not isinstance(code, str):
        raise _unexpected_bin()
    numbers: list[float] = []
    for value in values:
        if not is_number(value):
            raise _unexpected_bin()
        numbers.append(value)
    actual, reserved, reserved_for_production, planned = numbers
    return code, BinQuantities(actual, reserved, reserved_for_production, planned)


def _unexpected_bin() -> ErpNextError:
    return ErpNextError("Bin list: unexpected row")
