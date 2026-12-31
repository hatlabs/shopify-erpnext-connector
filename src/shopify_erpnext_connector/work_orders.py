"""Work Orders for the open Shopify order lines of build-to-order items.

An item's shortfall is its open demand and production reservations beyond
its finished stock and planned output. Planned output counts every open
Work Order of the item, hand-made ones and those left on closed orders
included, so they serve the next order instead of being duplicated. The
shortfall goes to the lines of Shopify orders, newest Sales Order first, so
finished stock covers the oldest orders. A line takes at most its need: its
share of its order's demand less the remaining output of its own open Work
Orders, and of hand-made ones that name its Sales Order but no line,
allocated in line order; a line of an order cancelled in Shopify needs
nothing, since its Sales Order is about to close. It also takes at most what
ERPNext's per-order cap leaves: the order's quantity of the item less its
submitted Work Orders, Closed ones at what they produced, assuming an
overproduction allowance of 0, since the connector cannot read
Manufacturing Settings. Shortfall no line
can take, from hand-made orders or lines at the cap, is not built.

A line's Work Orders are keyed by the line and an index one above the
highest of its connector Work Orders that are submitted or cancelled, so a
draft left by a failed submit carries the key the next attempt uses, and a
new key never names a submitted or cancelled Work Order still in ERPNext. A
key that names a submitted Work Order already read is a problem of the line,
never a Work Order made. A draft is submitted when its quantity fits what
the line is assigned, and deleted otherwise; deleting a draft is not
cancelling, which the connector never does. Each attempt also
deletes the connector's drafts on lines it no longer plans, as of a
delivered, closed or on-hold order, so a draft is never submitted by hand
for units nobody ordered. ERPNext refusing a
line is a problem of its Sales Order, and the other lines go on; an outage
ends the attempt, left to the next, and so does a write ERPNext gives no
answer for. An attempt tries the lines of items with no such write first,
so an item ERPNext does not answer holds back no other, and its own lines
take turns; a line ERPNext gives no answer for `UNANSWERED_ALERT_AFTER`
attempts in a row is reported as refused. A key ERPNext does not
store, or one two live Work Orders share, halts the attempt: retrying could
make a Work Order nothing finds again, so the caller makes no more until it
is restarted or Work Orders are switched off and on. An attempt makes at
most `MAX_WORK_ORDERS_PER_PASS`, leaving the rest to the next.
"""

import logging
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from enum import Enum
from functools import partial

from shopify_erpnext_connector.availability import (
    ZERO_BIN,
    BinQuantities,
    fetch_bins,
    quantity,
)
from shopify_erpnext_connector.booking import UNANSWERED_ALERT_AFTER, Shipment
from shopify_erpnext_connector.closing import (
    FINISHED_WORK_ORDER_STATUSES,
    cancelled_in_shopify,
)
from shopify_erpnext_connector.demand import OpenLine, fetch_open_lines
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
    ErpNextDuplicateKeyError,
    ErpNextError,
    ErpNextHTTPError,
    ErpNextKeyCancelledError,
    ErpNextKeyNotStoredError,
    HeldDraft,
    refusal_code,
    was_refused,
)
from shopify_erpnext_connector.intake import append_record, order_record
from shopify_erpnext_connector.numeric import is_number
from shopify_erpnext_connector.problems import (
    COVERED_BY_CONTEXT,
    IN_STOCK,
    IN_STOCK_CONTEXT,
    SHORT_ITEMS_CONTEXT,
    UNCOVERED_CONTEXT,
    Problem,
    ProblemKind,
    get_problem,
    record_check,
)
from shopify_erpnext_connector.reconcile import check_deadline
from shopify_erpnext_connector.store import transaction

WORK_ORDER = "Work Order"
# Work Orders made per pass, each a lookup, an insert and a submit under the
# writer lock: near the operator commands' 90 s lock wait at normal ERPNext
# latency. The rest wait for the next pass.
MAX_WORK_ORDERS_PER_PASS = 25
# Sales Order names per Work Order request, keeping the `in` filter's URL short.
WORK_ORDER_CHUNK_SIZE = 100
_CLOSED = "Closed"
_DRAFT = 0
_SUBMITTED = 1
_CANCELLED = 2

# Why a candidate line gets no Work Order.
REMOVED_OR_REFUNDED = "removed or refunded units"
COVERED_BY_WORK_ORDER = "covered by an open Work Order"
COVERED_BY_STOCK = "covered by stock"
AT_CAP = "at ERPNext's cap"
CANCELLED_IN_SHOPIFY = "cancelled in Shopify"

# The order record entries of a Work Order made, and of one a dry run would make.
CREATED_RECORD_ACTION = "work order created"
WOULD_CREATE_RECORD_ACTION = "would create work order"

_FIELDS = (
    "name",
    "docstatus",
    "status",
    "production_item",
    "qty",
    "produced_qty",
    "sales_order",
    "sales_order_item",
    "bom_no",
    CONNECTOR_KEY_FIELD,
)
# Errors of a keyed write after which a retry could make a Work Order that
# no lookup finds, or a second one.
_HALTS = (ErpNextKeyNotStoredError, ErpNextDuplicateKeyError)

_log = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkOrder:
    name: str
    docstatus: int
    status: str
    item_code: str
    qty: Decimal
    produced: Decimal
    sales_order: str | None
    line: str | None
    bom: str | None
    key: str | None

    @property
    def open(self) -> bool:
        return (
            self.docstatus == _SUBMITTED
            and self.status not in FINISHED_WORK_ORDER_STATUSES
        )

    @property
    def remaining(self) -> Decimal:
        return max(Decimal(0), self.qty - self.produced)

    @property
    def counted(self) -> Decimal:
        """What it counts towards ERPNext's per-order cap once submitted."""
        if self.status == _CLOSED:
            return self.produced
        return max(self.qty, self.produced)


@dataclass(frozen=True)
class LinePlan:
    """A candidate line, the quantity planned for it, and why none if 0."""

    line: OpenLine
    quantity: Decimal
    reason: str | None


@dataclass(frozen=True)
class Plan:
    lines: tuple[LinePlan, ...]
    # Each item's shortfall no line can take.
    unassigned: Mapping[str, Decimal]


def plan_work_orders(
    boms: Mapping[str, str],
    lines: Sequence[OpenLine],
    work_orders: Sequence[WorkOrder],
    bins: Mapping[str, BinQuantities],
    cancelled: Collection[str] = (),
) -> Plan:
    """The Work Orders the open `lines` of the items in `boms` need.

    The candidates are the undelivered lines of Shopify orders, newest Sales
    Order first. The lines of the Shopify orders in `cancelled` need nothing:
    their Sales Orders are about to close.
    """
    lines = _without_cancelled(lines, cancelled)
    planned: list[LinePlan] = []
    unassigned: dict[str, Decimal] = {}
    for code in sorted(boms):
        item_lines = [line for line in lines if line.item_code == code]
        item_orders = [w for w in work_orders if w.item_code == code]
        bin = bins.get(code, ZERO_BIN)
        left = max(
            Decimal(0),
            sum((line.demand for line in item_lines), Decimal(0))
            + quantity(bin.reserved_for_production)
            - quantity(bin.actual)
            - quantity(bin.planned),
        )
        shopify = [line for line in item_lines if line.shopify_order_id is not None]
        caps = _caps(shopify, item_orders)
        covered = _covered(shopify, item_orders)
        for line in _newest_first(shopify):
            if line.undelivered <= 0:
                continue
            need = max(Decimal(0), line.demand - covered[line.line])
            made = min(left, need, caps[line.sales_order])
            left -= made
            caps[line.sales_order] -= made
            reason = _reason(line, need, left, made)
            if reason == REMOVED_OR_REFUNDED and line.shopify_order_id in cancelled:
                reason = CANCELLED_IN_SHOPIFY
            planned.append(LinePlan(line, made, reason))
        if left > 0:
            unassigned[code] = left
    return Plan(tuple(planned), unassigned)


def _without_cancelled(
    lines: Sequence[OpenLine], cancelled: Collection[str]
) -> list[OpenLine]:
    return [
        replace(line, demand=Decimal(0)) if line.shopify_order_id in cancelled else line
        for line in lines
    ]


def _caps(
    lines: Sequence[OpenLine], work_orders: Sequence[WorkOrder]
) -> dict[str, Decimal]:
    """What ERPNext's per-order cap leaves of each order's quantity."""
    caps: defaultdict[str, Decimal] = defaultdict(Decimal)
    for line in lines:
        caps[line.sales_order] += line.qty
    for w in work_orders:
        if w.docstatus == _SUBMITTED and w.sales_order in caps:
            caps[w.sales_order] -= w.counted
    return {order: max(Decimal(0), cap) for order, cap in caps.items()}


def _covered(
    lines: Sequence[OpenLine], work_orders: Sequence[WorkOrder]
) -> dict[str, Decimal]:
    """The remaining output of open Work Orders meant for each line: those
    naming it, then those naming only its order, in line order."""
    covered = {
        line.line: sum(
            (w.remaining for w in work_orders if w.open and w.line == line.line),
            Decimal(0),
        )
        for line in lines
    }
    unnamed: defaultdict[str, Decimal] = defaultdict(Decimal)
    for w in work_orders:
        if w.open and not w.line and w.sales_order is not None:
            unnamed[w.sales_order] += w.remaining
    for line in sorted(lines, key=lambda line: line.position):
        take = min(
            unnamed[line.sales_order], max(Decimal(0), line.demand - covered[line.line])
        )
        covered[line.line] += take
        unnamed[line.sales_order] -= take
    return covered


def _newest_first(lines: Sequence[OpenLine]) -> list[OpenLine]:
    in_order = sorted(lines, key=lambda line: line.position)
    # A stable sort keeps line order within an order.
    return sorted(
        in_order, key=lambda line: (line.created, line.sales_order), reverse=True
    )


def _reason(line: OpenLine, need: Decimal, left: Decimal, made: Decimal) -> str | None:
    if made > 0:
        return None
    if line.demand <= 0:
        return REMOVED_OR_REFUNDED
    if need <= 0:
        return COVERED_BY_WORK_ORDER
    if left <= 0:
        return COVERED_BY_STOCK
    return AT_CAP


def fetch_work_orders(
    erpnext: ErpNextClient,
    sales_orders: Sequence[str],
    item_codes: Sequence[str],
    deadline: float | None = None,
) -> list[WorkOrder]:
    """The Work Orders of the items naming the Sales Orders, drafts and
    cancelled ones included. Starts no read after `deadline`."""
    names = sorted(set(sales_orders))
    found: list[WorkOrder] = []
    for start in range(0, len(names), WORK_ORDER_CHUNK_SIZE):
        check_deadline(deadline)
        rows = erpnext.get_list(
            WORK_ORDER,
            fields=_FIELDS,
            filters=[
                ("sales_order", "in", names[start : start + WORK_ORDER_CHUNK_SIZE]),
                ("production_item", "in", sorted(set(item_codes))),
            ],
        )
        found += [_parse(row) for row in rows]
    return found


def _parse(row: Mapping[str, object]) -> WorkOrder:
    texts = [row.get(f) for f in ("name", "status", "production_item")]
    optional = [
        row.get(f)
        for f in ("sales_order", "sales_order_item", "bom_no", CONNECTOR_KEY_FIELD)
    ]
    qty, produced, docstatus = (
        row.get("qty"),
        row.get("produced_qty"),
        row.get("docstatus"),
    )
    if (
        not all(isinstance(t, str) for t in texts)
        or not all(o is None or isinstance(o, str) for o in optional)
        or not is_number(qty)
        or not is_number(produced)
        or docstatus not in (_DRAFT, _SUBMITTED, _CANCELLED)
    ):
        raise ErpNextError("Work Order list: unexpected row")
    name, status, item_code = (str(t) for t in texts)
    sales_order, line, bom, key = (str(o) if o else None for o in optional)
    return WorkOrder(
        name=name,
        docstatus=int(str(docstatus)),
        status=status,
        item_code=item_code,
        qty=quantity(qty),
        produced=quantity(produced),
        sales_order=sales_order,
        line=line,
        bom=bom,
        key=key,
    )


def plan_from_erpnext(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    boms: Mapping[str, str],
    warehouse: str,
    deadline: float | None = None,
) -> tuple[Plan, list[WorkOrder]]:
    """The plan for the items in `boms` against ERPNext as it stands, and
    the Work Orders it was made from.

    Lines and Work Orders are read before Bins: a Work Order submitted in
    between then counts as planned output without covering its line, which
    plans too little for one pass rather than too much.
    """
    codes = sorted(boms)
    if not codes:
        return Plan((), {}), []
    lines = fetch_open_lines(connection, erpnext, codes, warehouse, deadline)
    orders = [line.sales_order for line in lines if line.shopify_order_id is not None]
    work_orders = fetch_work_orders(erpnext, orders, codes, deadline) if orders else []
    check_deadline(deadline)
    bins = fetch_bins(erpnext, codes, warehouse)
    cancelled = {
        order
        for order in {line.shopify_order_id for line in lines}
        if order is not None and cancelled_in_shopify(connection, order)
    }
    plan = plan_work_orders(boms, lines, work_orders, bins, cancelled)
    return plan, work_orders


@dataclass(frozen=True)
class WorkOrderUnits:
    """Units of a Work Order's remaining output."""

    work_order: WorkOrder
    units: Decimal


@dataclass(frozen=True)
class ShortfallCover:
    """What each short item of a Delivery Note misses, the units open Work
    Orders give towards it, and what they leave of each item uncovered.

    `builds` are of the connector's own Work Orders, in the order to book
    them, and `by_hand` of hand-made ones. `blocked` are the connector's
    whose taken output an uncovered item could have used. `unlimited` are the
    builds as they would be without `cover_shortfall`'s `bookable`, if that
    leaves some out.
    """

    short: Mapping[str, Decimal]
    builds: tuple[WorkOrderUnits, ...] = ()
    by_hand: tuple[WorkOrderUnits, ...] = ()
    uncovered: Mapping[str, Decimal] = field(default_factory=dict)
    blocked: tuple[WorkOrder, ...] = ()
    unlimited: tuple[WorkOrderUnits, ...] = ()

    @property
    def covering(self) -> tuple[str, ...]:
        units = (*self.builds, *self.by_hand)
        return tuple(sorted({u.work_order.name for u in units}))

    def context(self) -> dict[str, str]:
        """The cover as the shortfall problem's context: with no short item,
        that ERPNext refused the Delivery Note although stock covers it."""
        if not self.short:
            return {IN_STOCK_CONTEXT: IN_STOCK}
        context = {SHORT_ITEMS_CONTEXT: _quantities(self.short)}
        if self.covering:
            context[COVERED_BY_CONTEXT] = ", ".join(self.covering)
        if self.uncovered:
            context[UNCOVERED_CONTEXT] = _quantities(self.uncovered)
        return context


def cover_shortfall(
    sales_order: str,
    short: Mapping[str, Decimal],
    work_orders: Sequence[WorkOrder],
    lines: Sequence[OpenLine],
    cancelled: Collection[str] = (),
    *,
    shipped: Collection[str] = (),
    taken: Mapping[str, Decimal] | None = None,
    bookable: Mapping[str, Decimal] | None = None,
) -> ShortfallCover:
    """The remaining output of open Work Orders that covers what a Delivery
    Note against `sales_order` is `short` of.

    Those on `sales_order` count in full, as a unit built for the order but
    not yet booked, those of its `shipped` lines first. Those of other orders
    count only for what the open `lines` of their order do not need, as their
    line need takes them, and those of no order, or of an order with no open
    line, in full. A line of a Shopify order in `cancelled` needs nothing.
    Hand-made Work Orders cover only what the connector's own leave.

    `taken` gives the units of the connector's Work Orders, by name, that are
    not available, and `bookable` the most its Work Orders may give of an
    item, by default all that is short.
    """
    lines = _without_cancelled(lines, cancelled)
    taken = taken or {}
    builds: list[WorkOrderUnits] = []
    by_hand: list[WorkOrderUnits] = []
    blocked: list[WorkOrder] = []
    uncovered: dict[str, Decimal] = {}

    def available(w: WorkOrder) -> Decimal:
        used = taken.get(w.name, Decimal(0)) if w.key else Decimal(0)
        return max(Decimal(0), w.remaining - used)

    for code in sorted(short):
        item_orders = sorted(
            (w for w in work_orders if w.open and w.item_code == code),
            key=lambda w: (w.line not in shipped, w.name),
        )
        needed: defaultdict[str | None, Decimal] = defaultdict(Decimal)
        for line in lines:
            if line.item_code == code and line.sales_order != sales_order:
                needed[line.sales_order] += line.demand
        # The order's own first, then those of no order, then other orders'.
        # Any line of an order may need any of its output: the planner counts
        # it, through the Bin's planned quantity, towards the line that has
        # none of its own.
        groups: defaultdict[str | None, list[WorkOrder]] = defaultdict(list)
        for w in item_orders:
            groups[w.sales_order].append(w)
        in_order = sorted(
            groups, key=lambda o: (o != sales_order, o is not None, o or "")
        )
        spare = {
            order: sum((available(w) for w in groups[order]), Decimal(0))
            - needed[order]
            for order in in_order
        }

        def take(limit: Decimal, found: list[WorkOrderUnits], *, own: bool) -> Decimal:
            """Add up to `limit` units of the connector's `own` Work Orders,
            or of hand-made ones, to `found`; how many."""
            left = limit
            for order in in_order:
                for w in groups[order]:
                    units = min(left, spare[order], available(w))
                    if (w.key is not None) is own and units > 0:
                        found.append(WorkOrderUnits(w, units))
                        spare[order] -= units
                        left -= units
            return limit - left

        left = short[code]
        most = left if bookable is None else min(left, bookable[code])
        left -= take(most, builds, own=True)
        left -= take(left, by_hand, own=False)
        if left > 0:
            uncovered[code] = left
            blocked += [
                w
                for order in in_order
                for w in groups[order]
                if w.key
                and taken.get(w.name, 0) > 0
                and _remaining(groups[order]) > needed[order]
            ]
    return ShortfallCover(
        dict(short), tuple(builds), tuple(by_hand), uncovered, tuple(blocked)
    )


def fetch_open_work_orders(
    erpnext: ErpNextClient, item_codes: Sequence[str], warehouse: str
) -> list[WorkOrder]:
    """The open Work Orders for the items into `warehouse`."""
    rows = erpnext.get_list(
        WORK_ORDER,
        fields=_FIELDS,
        filters=[
            ("production_item", "in", sorted(item_codes)),
            ("fg_warehouse", "=", warehouse),
            ("docstatus", "=", _SUBMITTED),
            ("status", "not in", FINISHED_WORK_ORDER_STATUSES),
        ],
    )
    return [_parse(row) for row in rows]


def read_cover(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    warehouse: str,
    shipment: Shipment,
    work_orders: Sequence[WorkOrder],
    *,
    taken: Mapping[str, Decimal],
    cancelled_builds: Mapping[str, Decimal],
) -> ShortfallCover:
    """What `shipment` misses of each item beyond its stock in `warehouse`,
    and which of `work_orders`, the open ones, cover it (`cover_shortfall`).

    `cancelled_builds` gives the units of each item whose build for the
    shipment a person cancelled: they are not built again. `unlimited` of the
    result gives the builds as they would be if none were.

    `work_orders`, `taken` and `cancelled_builds` must have been read before
    this reads the lines and then the Bins, as `manufacture` explains.
    """
    delivered = shipment.delivered
    codes = sorted(delivered)
    # Only another order's Work Orders depend on what its lines need.
    if any(w.sales_order not in (None, shipment.sales_order) for w in work_orders):
        lines = fetch_open_lines(connection, erpnext, codes, warehouse)
    else:
        lines = []
    bins = fetch_bins(erpnext, codes, warehouse)
    short = {
        code: missing
        for code, qty in delivered.items()
        if (missing := qty - max(Decimal(0), quantity(bins[code].actual))) > 0
    }
    cancelled = {
        order
        for order in {line.shopify_order_id for line in lines}
        if order is not None and cancelled_in_shopify(connection, order)
    }
    cover = partial(
        cover_shortfall,
        shipment.sales_order,
        short,
        work_orders,
        lines,
        cancelled,
        shipped={row.name for row, _ in shipment.rows},
        taken=taken,
    )
    bookable = {
        code: max(Decimal(0), missing - cancelled_builds.get(code, Decimal(0)))
        for code, missing in short.items()
    }
    if bookable == short:
        return cover()
    return replace(cover(bookable=bookable), unlimited=cover().builds)


def _remaining(work_orders: Sequence[WorkOrder]) -> Decimal:
    return sum((w.remaining for w in work_orders), Decimal(0))


def _quantities(quantities: Mapping[str, Decimal]) -> str:
    return ", ".join(
        f"{code}: {as_number(quantities[code])}" for code in sorted(quantities)
    )


class AttemptEnd(Enum):
    # Every planned line was settled or refused.
    SETTLED = "settled"
    # An outage or a write of unknown outcome ended it.
    UNSETTLED = "unsettled"
    # A key error: no more attempts until a restart or Work Orders are
    # switched off and on.
    HALTED = "halted"
    # `MAX_WORK_ORDERS_PER_PASS` were made; the next pass goes on.
    CAPPED = "capped"


@dataclass(frozen=True)
class Attempt:
    end: AttemptEnd
    # The lines ERPNext answered, and those it gave no answer for.
    answered: frozenset[str] = frozenset()
    unanswered: frozenset[str] = frozenset()

    @property
    def settled(self) -> bool:
        return self.end is AttemptEnd.SETTLED


def make_work_orders(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    plan: Plan,
    work_orders: Sequence[WorkOrder],
    boms: Mapping[str, str],
    *,
    company: str,
    warehouse: str,
    now: datetime,
    dry_run: bool,
    unanswered: Mapping[str, int],
) -> Attempt:
    """Carry out `plan`, leaving what an outage or a write of unknown outcome
    stops to a later attempt.

    `unanswered` gives each line's attempts in a row that ERPNext gave no
    answer for; the one that reaches `UNANSWERED_ALERT_AFTER` and those after
    also report the line as refused. The lines of items with no such line go
    first, in plan order, then the others, fewest unanswered first, so a
    line ERPNext does not answer holds back neither other items nor, for
    long, the other lines of its own.

    However the attempt ends, it then checks every `work_order_failed`
    problem. A planned line the attempt did not answer, as one after the
    write that ended it, keeps its stored detail unless the attempt gave it
    a new one; a Sales Order left with no line's detail has its problem
    closed, so a silent item keeps no other line's problem open.

    In a dry run nothing is written to ERPNext, no problem is checked and the
    order record gets a `WOULD_CREATE_RECORD_ACTION` entry, unless its last
    one for the line names the same quantity.
    """
    maker = _Maker(connection, erpnext, work_orders, boms, company, warehouse, now)
    answered: set[str] = set()
    silent: set[str] = set()

    def attempt(end: AttemptEnd) -> Attempt:
        if not dry_run:
            maker.keep_unanswered(plan.lines, answered)
            record_check(
                connection,
                ProblemKind.WORK_ORDER_FAILED,
                list(maker.problems.values()),
                now,
            )
        return Attempt(end, frozenset(answered), frozenset(silent))

    if not dry_run:
        try:
            maker.delete_strays({p.line.line for p in plan.lines})
        except ErpNextError as error:
            _log.warning("Work Orders end for this pass: %s", error)
            return attempt(AttemptEnd.UNSETTLED)
    for planned in _in_turn(plan.lines, unanswered):
        if dry_run:
            if planned.quantity > 0:
                maker.would_make(planned)
            continue
        name = planned.line.line
        answered.add(name)
        try:
            maker.settle(planned)
        except _Capped:
            answered.discard(name)
            return attempt(AttemptEnd.CAPPED)
        except _KeyCollision as collision:
            maker.refused(
                planned.line,
                f"its next connector key names {collision.name}, an earlier Work Order",
            )
            continue
        except _HALTS as error:
            names = f" ({', '.join(error.names)})" if error.names else ""
            maker.refused(
                planned.line,
                f"{error}{names}; automatic Work Orders stopped until the"
                " connector restarts or they are switched off and on",
            )
            _log.error("automatic Work Orders stopped: %s", error)
            return attempt(AttemptEnd.HALTED)
        except ErpNextError as error:
            if isinstance(error, ErpNextKeyCancelledError) or was_refused(error):
                maker.refused(planned.line, _refusal(error))
                continue
            answered.discard(name)
            silent.add(name)
            if unanswered.get(name, 0) + 1 >= UNANSWERED_ALERT_AFTER:
                maker.refused(
                    planned.line,
                    "ERPNext gave no answer for its Work Order"
                    f" {UNANSWERED_ALERT_AFTER} times in a row; the connector"
                    " keeps trying",
                )
            _log.warning("Work Orders end for this pass: %s", error)
            return attempt(AttemptEnd.UNSETTLED)
    return attempt(AttemptEnd.SETTLED)


def _in_turn(
    lines: Sequence[LinePlan], unanswered: Mapping[str, int]
) -> list[LinePlan]:
    silent = {p.line.item_code for p in lines if unanswered.get(p.line.line, 0)}
    return sorted(
        lines,
        key=lambda p: (
            p.line.item_code in silent,
            unanswered.get(p.line.line, 0),
        ),
    )


def _refusal(error: ErpNextError) -> str:
    if isinstance(error, ErpNextHTTPError):
        return f"ERPNext refused the Work Order ({refusal_code(error)})"
    return f"The Work Order's connector key is unusable ({type(error).__name__})"


class _Capped(Exception):
    """The pass has made `MAX_WORK_ORDERS_PER_PASS` Work Orders."""


class _KeyCollision(Exception):
    """The key of a Work Order to make names one already submitted."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


class _Maker:
    def __init__(
        self,
        connection: sqlite3.Connection,
        erpnext: ErpNextClient,
        work_orders: Sequence[WorkOrder],
        boms: Mapping[str, str],
        company: str,
        warehouse: str,
        now: datetime,
    ) -> None:
        self._connection = connection
        self._erpnext = erpnext
        self._work_orders = work_orders
        self._boms = boms
        self._company = company
        self._warehouse = warehouse
        self._now = now
        self._submitted = {w.name for w in work_orders if w.docstatus == _SUBMITTED}
        self._made = 0
        self.problems: dict[str, Problem] = {}

    def settle(self, planned: LinePlan) -> None:
        """Record the line's submitted Work Orders its order's record does
        not name, as after a submit of unknown outcome, submit or delete its
        drafts, then make what is still due."""
        line = planned.line
        bom = self._boms[line.item_code]
        mine = {
            w: index
            for w in self._work_orders
            if (index := _key_index(line.line, w.key)) is not None
        }
        self._record_unrecorded(line, [w for w in mine if w.docstatus == _SUBMITTED])
        after = max(
            (i for w, i in mine.items() if w.docstatus in (_SUBMITTED, _CANCELLED)),
            default=-1,
        )
        due = planned.quantity
        for draft, index in mine.items():
            if draft.docstatus != _DRAFT:
                continue
            assert draft.key is not None
            if 0 < draft.qty <= due and draft.bom == bom:
                if self._submit(line, draft.key, draft.qty):
                    due -= draft.qty
                    after = max(after, index)
            else:
                self._erpnext.delete(WORK_ORDER, draft.name)
                _log.info(
                    "Work Order draft %s deleted: line %s needs %s",
                    draft.name,
                    line.line,
                    due,
                )
        if due > 0:
            self._submit(line, _key(line.line, after + 1), due)

    def delete_strays(self, planned: Collection[str]) -> None:
        """Delete the connector's drafts on lines not in `planned`."""
        rows = self._erpnext.get_list(
            WORK_ORDER,
            fields=_FIELDS,
            filters=[(CONNECTOR_KEY_FIELD, "is", "set"), ("docstatus", "=", _DRAFT)],
        )
        for draft in (_parse(row) for row in rows):
            if draft.line in planned:
                continue
            try:
                self._erpnext.delete(WORK_ORDER, draft.name)
            except ErpNextError as error:
                if not was_refused(error):
                    raise
                _log.warning("Work Order draft %s not deleted: %s", draft.name, error)
                continue
            _log.info(
                "Work Order draft %s deleted: line %s is not planned",
                draft.name,
                draft.line,
            )

    def _record_unrecorded(
        self, line: OpenLine, submitted: Sequence[WorkOrder]
    ) -> None:
        assert line.shopify_order_id is not None
        recorded = {
            entry.detail.get("work order")
            for entry in order_record(self._connection, line.shopify_order_id)
            if entry.action == CREATED_RECORD_ACTION
        }
        for w in submitted:
            if w.name not in recorded:
                self._record(
                    line,
                    CREATED_RECORD_ACTION,
                    {"work order": w.name, **_detail(line, w.qty)},
                )

    def _submit(self, line: OpenLine, key: str, qty: Decimal) -> bool:
        """Insert and submit the line's Work Order for `qty` under `key`;
        False if ERPNext changed what it would make."""
        if self._made >= MAX_WORK_ORDERS_PER_PASS:
            raise _Capped
        bom = self._boms[line.item_code]

        def matches(doc: Document) -> bool:
            made = doc.get("qty")
            return (
                is_number(made) and quantity(made) == qty and doc.get("bom_no") == bom
            )

        outcome = self._erpnext.insert_and_submit(
            WORK_ORDER, key, self._body(line, qty), matches
        )
        if isinstance(outcome, HeldDraft):
            _log.warning(
                "Work Order draft for line %s held: ERPNext changed it", line.line
            )
            return False
        doc = outcome.document
        name = doc.get("name")
        if name in self._submitted:
            raise _KeyCollision(str(name))
        made = doc.get("qty")
        self._record(
            line,
            CREATED_RECORD_ACTION,
            {
                "work order": doc.get("name"),
                **_detail(line, quantity(made) if is_number(made) else qty),
            },
        )
        self._made += 1
        return True

    def _body(self, line: OpenLine, qty: Decimal) -> Document:
        return {
            "production_item": line.item_code,
            "bom_no": self._boms[line.item_code],
            "qty": as_number(qty),
            "company": self._company,
            "sales_order": line.sales_order,
            "sales_order_item": line.line,
            "use_multi_level_bom": 1,
            "skip_transfer": 1,
            "source_warehouse": self._warehouse,
            "fg_warehouse": self._warehouse,
        }

    def would_make(self, planned: LinePlan) -> None:
        line = planned.line
        detail = _detail(line, planned.quantity)
        assert line.shopify_order_id is not None
        last = next(
            (
                entry.detail
                for entry in reversed(
                    order_record(self._connection, line.shopify_order_id)
                )
                if entry.action == WOULD_CREATE_RECORD_ACTION
                and entry.detail.get("line") == line.line
            ),
            None,
        )
        if last != detail:
            self._record(line, WOULD_CREATE_RECORD_ACTION, detail)

    def _record(
        self, line: OpenLine, action: str, detail: Mapping[str, object]
    ) -> None:
        assert line.shopify_order_id is not None
        with transaction(self._connection):
            append_record(
                self._connection, line.shopify_order_id, self._now, action, detail
            )

    def refused(self, line: OpenLine, reason: str) -> None:
        """Add the refused line to its Sales Order's problem."""
        _log.warning(
            "Work Order for line %s of %s refused: %s",
            line.line,
            line.sales_order,
            reason,
        )
        self._add(line, f"{line.item_code}: {reason}")

    def keep_unanswered(
        self, lines: Sequence[LinePlan], answered: Collection[str]
    ) -> None:
        """Add the stored detail of each of `lines` that is not in
        `answered` and got no detail in this attempt."""
        for planned in lines:
            line = planned.line
            known = self.problems.get(line.sales_order)
            key = _line_key(line)
            if line.line in answered or (known is not None and key in known.details):
                continue
            stored = get_problem(
                self._connection, ProblemKind.WORK_ORDER_FAILED, line.sales_order
            )
            if stored is not None and stored.resolved_at is None:
                detail = stored.details.get(key)
                if detail is not None:
                    self._add(line, detail)

    def _add(self, line: OpenLine, detail: str) -> None:
        known = self.problems.get(line.sales_order)
        details = (
            dict(known.details)
            if known is not None
            else {
                "Sales Order": line.sales_order,
                "Shopify order": str(line.shopify_order_id),
            }
        )
        details[_line_key(line)] = detail
        self.problems[line.sales_order] = Problem(
            ProblemKind.WORK_ORDER_FAILED, line.sales_order, details
        )


def _line_key(line: OpenLine) -> str:
    return f"Line {line.line}"


def _key(line: str, index: int) -> str:
    return f"{line}:work-order:{index}"


def _key_index(line: str, key: str | None) -> int | None:
    """The index in `key` if it is one of `line`'s keys."""
    if key is None:
        return None
    head, _, index = key.rpartition(":")
    if head != f"{line}:work-order" or not index.isdigit():
        return None
    return int(index)


def _detail(line: OpenLine, qty: Decimal) -> dict[str, object]:
    return {
        "sales order": line.sales_order,
        "line": line.line,
        "item": line.item_code,
        "qty": as_number(qty),
    }


def as_number(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)
