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
from the pool before anything else is counted. An item another's parts list
holds has that deficit's share of it taken off its own term too, so demand
beyond its finished stock reaches its parts. Its buildable count is never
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
from graphlib import TopologicalSorter

from shopify_erpnext_connector.custom_fields import (
    BUILD_TO_ORDER_FIELD,
    INVENTORY_FIELDS,
    field_problems,
)
from shopify_erpnext_connector.erpnext import (
    ErpNextClient,
    ErpNextError,
    ErpNextPermissionError,
)
from shopify_erpnext_connector.numeric import is_number

# Item codes per Bin request, keeping the `in` filter's URL short.
BIN_CHUNK_SIZE = 100

# A BOM list with these child fields answers one row per explosion row, which
# a Stock User may not list directly.
BOM_FIELDS = (
    "name",
    "quantity",
    "`tabBOM Explosion Item`.item_code",
    "`tabBOM Explosion Item`.stock_qty",
)

# Why a build-to-order item's parts list cannot be built.
NO_DEFAULT_BOM = "The Item has no active default BOM"
NO_STOCK_PARTS = "The Item's default BOM has no stock parts"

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


def in_cycles(parts_lists: Mapping[str, Sequence[Part]]) -> dict[str, list[str]]:
    """Each build-to-order item whose parts list leads back to it through
    other build-to-order items' lists, with the items of its cycle, sorted.

    ERPNext refuses such BOMs, but `compute_build_to_order` takes its items
    users first and needs lists without a cycle.
    """
    holds = {
        code: {part.item_code for part in parts if part.item_code in parts_lists}
        for code, parts in parts_lists.items()
    }
    reach = {code: _reachable(holds, code) for code in holds}
    return {
        code: sorted(other for other in reach[code] if code in reach[other])
        for code in holds
        if code in reach[code]
    }


def _reachable(holds: Mapping[str, set[str]], start: str) -> set[str]:
    seen: set[str] = set()
    waiting = list(holds[start])
    while waiting:
        code = waiting.pop()
        if code not in seen:
            seen.add(code)
            waiting.extend(holds[code])
    return seen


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
    quantity such as 2/3 from losing a unit to rounding. The lists hold no
    cycle (see `in_cycles`).

    An item another's list holds is taken after its users: what their
    uncovered demand takes of it comes off its own term too, so a deficit
    there takes its parts in turn.
    """
    pool = {
        part.item_code: _pool(bins[part.item_code], unmirrored.get(part.item_code, 0))
        for parts in parts_lists.values()
        for part in parts
    }
    users: dict[str, list[tuple[str, Fraction]]] = {code: [] for code in parts_lists}
    for user, parts in parts_lists.items():
        for part in parts:
            if part.item_code in users:
                users[part.item_code].append((user, part.per_unit))
    users_first = TopologicalSorter(
        {code: {user for user, _ in held_by} for code, held_by in users.items()}
    ).static_order()
    own: dict[str, Fraction] = {}
    taken: dict[str, Fraction] = {}
    for code in users_first:
        drawn = sum((taken[user] * per for user, per in users[code]), Fraction(0))
        own[code] = (
            _own_term(bins[code], _exact(demand.get(code, Decimal(0))))
            - unmirrored.get(code, 0)
            - drawn
        )
        taken[code] = max(Fraction(0), -own[code])
        for part in parts_lists[code]:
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


class PartsListUnusable(Exception):
    """A build-to-order item's parts list cannot be built; `reason` says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def fetch_build_to_order_items(client: ErpNextClient) -> set[str]:
    rows = client.get_list(
        "Item", fields=["item_code"], filters=[(BUILD_TO_ORDER_FIELD, "=", 1)]
    )
    codes = {row.get("item_code") for row in rows}
    if not all(isinstance(code, str) for code in codes):
        raise ErpNextError("Item list: unexpected row")
    return {str(code) for code in codes}


@dataclass(frozen=True)
class PartsList:
    """A build-to-order item's default BOM and the stock parts one unit takes."""

    bom: str
    parts: tuple[Part, ...]


def fetch_parts_list(client: ErpNextClient, item_code: str) -> PartsList:
    """The item's default BOM and the stock parts one unit of it takes.

    They are the stock rows of its active default BOM's explosion table,
    which a multi-level Work Order reserves: a sub-assembly marked
    `do_not_explode` is one part. Raises `PartsListUnusable` for an item
    without such a BOM or stock parts, or whose BOM or parts the connector
    may not read; other ERPNext errors propagate.
    """
    try:
        rows = client.get_list(
            "BOM",
            fields=BOM_FIELDS,
            filters=[
                ("item", "=", item_code),
                ("is_active", "=", 1),
                ("is_default", "=", 1),
                ("docstatus", "=", 1),
            ],
        )
    except ErpNextPermissionError:
        raise PartsListUnusable(_unreadable("BOM")) from None
    if not rows:
        raise PartsListUnusable(NO_DEFAULT_BOM)
    bom, bom_quantity, totals = _parse_explosion(rows)
    # A row of no quantity limits nothing.
    used = sorted(code for code, total in totals.items() if total > 0)
    stock = _stock_items(client, used) if used else {}
    parts = tuple(
        Part(code, Fraction(totals[code]) / bom_quantity)
        for code in used
        if stock[code]
    )
    if not parts:
        raise PartsListUnusable(NO_STOCK_PARTS)
    return PartsList(bom, parts)


def _parse_explosion(
    rows: Sequence[Mapping[str, object]],
) -> tuple[str, Fraction, dict[str, Decimal]]:
    """The BOM's name and quantity and each explosion row item's total stock
    quantity."""
    names = {row.get("name") for row in rows}
    if len(names) != 1:
        raise _unexpected_bom()
    (name,) = names
    if not isinstance(name, str):
        raise _unexpected_bom()
    bom_quantity = rows[0].get("quantity")
    if not is_number(bom_quantity) or bom_quantity <= 0:
        raise _unexpected_bom()
    totals: dict[str, Decimal] = {}
    for row in rows:
        code = row.get("item_code")
        stock_qty = row.get("stock_qty")
        if code is None:
            continue
        if not isinstance(code, str) or not is_number(stock_qty):
            raise _unexpected_bom()
        totals[code] = totals.get(code, Decimal(0)) + quantity(stock_qty)
    return name, Fraction(quantity(bom_quantity)), totals


def _stock_items(client: ErpNextClient, codes: Sequence[str]) -> dict[str, bool]:
    """Whether each item is a stock item; every one must be listed."""
    flags: dict[str, bool] = {}
    for start in range(0, len(codes), BIN_CHUNK_SIZE):
        chunk = list(codes[start : start + BIN_CHUNK_SIZE])
        try:
            rows = client.get_list(
                "Item",
                fields=["item_code", "is_stock_item"],
                filters=[("item_code", "in", chunk)],
            )
        except ErpNextPermissionError:
            raise PartsListUnusable(_unreadable("Item")) from None
        for row in rows:
            code, flag = row.get("item_code"), row.get("is_stock_item")
            if not isinstance(code, str) or flag not in (0, 1):
                raise ErpNextError("Item list: unexpected row")
            flags[code] = bool(flag)
    if set(codes) - set(flags):
        raise ErpNextError("Item list: a BOM part is missing")
    return flags


def _unreadable(doctype: str) -> str:
    return f"The connector's ERPNext user cannot read {doctype}"


def _unexpected_bom() -> ErpNextError:
    return ErpNextError("BOM list: unexpected row")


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
