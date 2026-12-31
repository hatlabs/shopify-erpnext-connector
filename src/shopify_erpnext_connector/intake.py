"""Order intake: Shopify's changed orders into the event ledger.

Each poll lists the orders whose `updatedAt` is at or after the watermark
less `ORDER_POLL_OVERLAP`, or at or after the first cutover without a
watermark, and reads each one whose `updatedAt` moved since it was last read
in full: its agreements with all their sales, its transactions,
fulfillments, refunds and line items, and its net payment. It
reads at most `ORDER_READ_LIMIT` orders; the next poll goes on. An
order, its payload, its new events and the watermark are written in one
transaction, so a pass that fails midway resumes from the order it was on.
An order that cannot be read whole (over a read limit, or an unexpected
response shape) is skipped with a problem and read again on every poll until
a read succeeds; it does not hold back the orders after it.

An event is keyed by its source and the source's state: an agreement by its
ID, a transaction or fulfillment by its ID and status, so a state change is a
new event, and a cancellation by the order's ID. A paid order cancelled
without a refund leaves only `cancelledAt`, so the cancellation is derived
from it. An event is inserted once; reading it again changes nothing.
A refund agreement's event keeps its refund's ID, and a transaction's event
the refund that lists it. What does change is kept beside the events and
replaced on each read: each refund with its transactions' statuses, the
order's line items with their current and unfulfilled quantities, its
fulfillments' IDs and its net payment.

An order is classified when first read, by the periods in which the
connector owned new orders: from a cutover to when orders were turned off.
Pre-cutover orders, created outside every period (before the first cutover
or while orders were off), are not booked: their events inside a period that
change the order (edits, refunds, cancellations, fulfillments) are recorded
as manual; the rest are skipped. Orders and events keep
this treatment whenever intake reads them. ERPNext-first orders, tagged with
the configured prefix and a Sales Order name, are skipped entirely; the tag's
Sales Order is checked after each read of the order, by a later poll if this
one fails first, and while the order is flagged.
Every other order is connector-owned. A connector-owned order that gets the
tag before any of its events was applied becomes ERPNext-first: the tag can
be added after the order is created. A connector-owned order's placement,
payments and fulfillments wait as pending for booking. Its edits, refunds
and cancellations are recorded as manual, in the ledger and the order's
record, raising no problem, unless refund booking can follow them: they
occurred while refund booking is on, the order has no manual accounting
event, and the change is a refund whose payments did not all fail, an edit
that only removes units from an order with no successful sale or capture,
an edit that only swaps shipping lines and sums to zero, a refund payment
or a cancellation. Those wait as pending. While refund
booking is on, recording an event of a refund decides the refund's open
events again together, making them all manual once booking cannot follow
the refund, so no refund is booked partly. Recording any of
them marks the order for the close check, which closes its Sales Order once
Shopify has nothing left to fulfil.

Raw payloads hold customer data and are kept beside the ledger for
`ORDER_PAYLOAD_RETENTION`. Event data, the per-order record and problems
hold identifiers and amounts only. Nothing here logs a payload.
"""

import hashlib
import json
import logging
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from enum import Enum, StrEnum

from shopify_erpnext_connector.config import Config
from shopify_erpnext_connector.erpnext import ErpNextClient, ErpNextError
from shopify_erpnext_connector.numeric import is_integer
from shopify_erpnext_connector.problems import (
    Problem,
    ProblemKind,
    open_problems,
    record_check,
    record_found,
    resolve_delivered_notices,
)
from shopify_erpnext_connector.shopify import (
    ACCESS_DENIED,
    ShopifyClient,
    ShopifyError,
    ShopifyGraphQLError,
)
from shopify_erpnext_connector.store import (
    OrderMode,
    OrderPeriod,
    OrderSettings,
    parse_utc_timestamp,
    transaction,
    utc_timestamp,
)

# Shopify's search index lagged an order change by up to 18 s when observed.
ORDER_POLL_OVERLAP = timedelta(seconds=60)
ORDER_PAGE_SIZE = 250
# Orders read in full per poll, which runs under the writer lock; the next
# poll goes on from the watermark.
ORDER_READ_LIMIT = 50
# The agreement and sale page sizes unit 1 read whole orders with.
AGREEMENT_PAGE_SIZE = 50
SALE_PAGE_SIZE = 50
# Order transactions, fulfillments and refunds are plain lists, not
# pageable: an order reaching a limit cannot be read whole. Fulfillment
# lines, refund transactions and line items are read in one page.
TRANSACTION_LIMIT = 50
FULFILLMENT_LIMIT = 20
FULFILLMENT_LINE_LIMIT = 50
REFUND_LIMIT = 20
REFUND_TRANSACTION_LIMIT = 10
LINE_ITEM_LIMIT = 50
# Sales Order names per ERPNext request, keeping the `in` filter's URL short.
SALES_ORDER_CHUNK_SIZE = 100

ORDER_GID_PREFIX = "gid://shopify/Order/"
ORDER_REASON = "ORDER"
REFUND_KIND = "REFUND"
FULFILLMENT_KIND = "FULFILLMENT"
CANCELLATION_KIND = "CANCELLATION"
CANCELLED_STATE = "CANCELLED"
_FULFILLED = "SUCCESS"
_SUCCESS = "SUCCESS"
_SALE_KINDS = ("SALE", "CAPTURE")
_FAILED_STATES = ("FAILURE", "ERROR")
_REFUND_AGREEMENT = "RefundAgreement"
_EDIT_AGREEMENT = "OrderEditAgreement"
# A sale's action: units added to the order, or returned from it.
_ADDED = "ORDER"
_RETURNED = "RETURN"
_SHIPPING_LINE = "SHIPPING"
_PRODUCT_LINE = "PRODUCT"

_SEARCH_TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

_log = logging.getLogger(__name__)

_MONEY = "shopMoney { amount currencyCode }"
_SALE_FIELDS = f"""
  __typename id actionType lineType quantity
  totalAmount {{ {_MONEY} }}
  totalTaxAmount {{ {_MONEY} }}
  taxes {{ amount {{ {_MONEY} }} taxLine {{ title rate }} }}
  ... on ProductSale {{ lineItem {{ id sku variant {{ id }} }} }}
  ... on ShippingLineSale {{ shippingLine {{ id title }} }}
"""
_PAGE_INFO = "pageInfo { hasNextPage endCursor }"
_AGREEMENTS = f"""
  edges {{
    cursor
    node {{
      __typename id happenedAt reason
      ... on RefundAgreement {{ refund {{ id }} }}
      sales(first: $salesFirst) {{ nodes {{ {_SALE_FIELDS} }} {_PAGE_INFO} }}
    }}
  }}
  {_PAGE_INFO}
"""
_ADDRESS = (
    "firstName lastName company address1 address2 city zip provinceCode countryCodeV2"
)
_ORDER_CHANGES = f"""\
query OrderChanges($first: Int!, $after: String, $query: String!) {{
  orders(first: $first, after: $after, query: $query, sortKey: UPDATED_AT) {{
    nodes {{ id legacyResourceId updatedAt }}
    {_PAGE_INFO}
  }}
}}
"""
_INTAKE_ORDER = f"""\
query IntakeOrder($id: ID!, $agreementsFirst: Int!, $salesFirst: Int!) {{
  order(id: $id) {{
    id legacyResourceId name createdAt updatedAt cancelledAt cancelReason tags
    email
    originalTotalPriceSet {{ {_MONEY} }}
    totalTaxSet {{ {_MONEY} }}
    netPaymentSet {{ {_MONEY} }}
    customer {{ id firstName lastName email taxSettings {{ taxId }} }}
    billingAddress {{ {_ADDRESS} }}
    shippingAddress {{ {_ADDRESS} }}
    agreements(first: $agreementsFirst) {{ {_AGREEMENTS} }}
    transactions(first: {TRANSACTION_LIMIT}) {{
      id kind status gateway processedAt createdAt
      amountSet {{ {_MONEY} }}
      parentTransaction {{ id }}
    }}
    fulfillments(first: {FULFILLMENT_LIMIT}) {{
      id name status createdAt updatedAt
      fulfillmentLineItems(first: {FULFILLMENT_LINE_LIMIT}) {{
        nodes {{ lineItem {{ id }} quantity }}
        pageInfo {{ hasNextPage }}
      }}
    }}
    refunds(first: {REFUND_LIMIT}) {{
      id createdAt
      transactions(first: {REFUND_TRANSACTION_LIMIT}) {{
        nodes {{ id kind status }}
        pageInfo {{ hasNextPage }}
      }}
    }}
    lineItems(first: {LINE_ITEM_LIMIT}) {{
      nodes {{ id currentQuantity unfulfilledQuantity }}
      pageInfo {{ hasNextPage }}
    }}
  }}
}}
"""
_ORDER_AGREEMENTS = f"""\
query OrderAgreements(
  $id: ID!, $after: String, $agreementsFirst: Int!, $salesFirst: Int!
) {{
  order(id: $id) {{
    agreements(first: $agreementsFirst, after: $after) {{ {_AGREEMENTS} }}
  }}
}}
"""
# One agreement's further sales: the agreement is the one after `$after`,
# the cursor of the agreement before it.
_AGREEMENT_SALES = f"""\
query AgreementSales(
  $id: ID!, $after: String, $salesFirst: Int!, $salesAfter: String
) {{
  order(id: $id) {{
    agreements(first: 1, after: $after) {{
      nodes {{
        id
        sales(first: $salesFirst, after: $salesAfter) {{
          nodes {{ {_SALE_FIELDS} }}
          {_PAGE_INFO}
        }}
      }}
    }}
  }}
}}
"""


class Classification(StrEnum):
    PRE_CUTOVER = "pre-cutover"
    ERPNEXT_FIRST = "erpnext-first"
    CONNECTOR_OWNED = "connector-owned"


class Stream(StrEnum):
    ACCOUNTING = "accounting"
    FULFILLMENT = "fulfillment"


# The problems a failed event of each stream opens, the first unless it is a
# stock shortfall; once none of the stream's events has failed, all resolve.
STREAM_FAILURES = {
    Stream.ACCOUNTING: (ProblemKind.ORDER_EVENT_FAILED,),
    Stream.FULFILLMENT: (
        ProblemKind.ORDER_DELIVERY_FAILED,
        ProblemKind.ORDER_STOCK_SHORTFALL,
    ),
}


class Source(StrEnum):
    AGREEMENT = "agreement"
    TRANSACTION = "transaction"
    FULFILLMENT = "fulfillment"
    CANCELLATION = "cancellation"


class EventStatus(StrEnum):
    PENDING = "pending"
    APPLIED = "applied"
    FAILED = "failed"
    SKIPPED = "skipped"
    # Left for handling by hand and never applied.
    MANUAL = "manual"


# An event booking may still apply.
OPEN_STATUSES = (EventStatus.PENDING.value, EventStatus.FAILED.value)
# The record outcome of an event of a refund the operator skipped, and of
# an event of an order whose placement the operator skipped.
_REFUND_SKIPPED = "the operator skipped its refund"
# The record action of a refund's applied credit note.
CREDITED_RECORD_ACTION = "credited"
# The record action of an operator's acceptance of the order's documents.
ACCEPTED_RECORD_ACTION = "accepted"
PLACEMENT_SKIPPED = "the order's placement was skipped"


# Within a stream, events of one time apply in this order of source.
_SOURCE_RANK = {
    Source.AGREEMENT: 0,
    Source.FULFILLMENT: 0,
    Source.TRANSACTION: 1,
    Source.CANCELLATION: 2,
}


def event_key(source_id: str, state: str) -> str:
    return f"{source_id}#{state}" if state else source_id


@dataclass(frozen=True)
class Event:
    """A Shopify event; `state` is '' for a source without one."""

    source_id: str
    state: str
    source: Source
    kind: str
    stream: Stream
    occurred_at: datetime
    data: Mapping[str, object]

    @property
    def key(self) -> str:
        return event_key(self.source_id, self.state)

    def describe(self) -> str:
        words = [str(self.source), self.kind]
        if self.state and self.source is not Source.CANCELLATION:
            words.append(self.state)
        return f"{' '.join(words)} at {self.occurred_at.isoformat()}"


@dataclass(frozen=True)
class StoredEvent(Event):
    status: EventStatus


@dataclass(frozen=True)
class LineItem:
    line_item_id: str
    current_quantity: int
    unfulfilled_quantity: int


@dataclass(frozen=True)
class RefundTransaction:
    transaction_id: str
    kind: str
    status: str


@dataclass(frozen=True)
class Refund:
    refund_id: str
    created_at: datetime
    transactions: tuple[RefundTransaction, ...]


@dataclass(frozen=True)
class StoredOrder:
    """An order; its line items, fulfillment IDs and net payment are those
    of its last read, None if it was not read since they were kept."""

    order_id: str
    name: str
    created_at: datetime
    classification: Classification
    sales_order: str | None
    dry_run: bool
    line_items: tuple[LineItem, ...] | None
    fulfillment_ids: tuple[str, ...] | None
    net_payment: Decimal | None


@dataclass(frozen=True)
class RecordEntry:
    recorded_at: datetime
    operator: str | None
    action: str
    detail: Mapping[str, object]


@dataclass(frozen=True)
class _Change:
    gid: str
    order_id: str
    updated_at: datetime


@dataclass(frozen=True)
class _OrderRead:
    gid: str
    order_id: str
    name: str
    created_at: datetime
    updated_at: datetime
    tags: tuple[str, ...]
    events: tuple[Event, ...]
    refunds: tuple[Refund, ...]
    line_items: tuple[LineItem, ...]
    fulfillment_ids: tuple[str, ...]
    net_payment: Decimal
    payload: Mapping[str, object]


class CustomerDataWithheld(Exception):
    """Shopify withheld orders or their customer fields."""


class Reread(Enum):
    """What reading one order by ID found."""

    RECORDED = "recorded"
    # Shopify has no such order: it was deleted.
    GONE = "gone"
    # The order cannot be read whole; it has an ORDER_UNREADABLE problem.
    UNREADABLE = "unreadable"


class _OrderUnreadable(ShopifyError):
    """A response cannot be read whole or has an unexpected shape.

    Raised while reading one order, it skips that order; elsewhere it ends
    the poll like any Shopify error.
    """

    def __init__(self, reason: str, order_name: str | None = None) -> None:
        super().__init__(f"order intake: {reason}")
        self.reason = reason
        self.order_name = order_name


def poll_orders(
    connection: sqlite3.Connection,
    shopify: ShopifyClient,
    erpnext: ErpNextClient,
    config: Config,
    settings: OrderSettings,
    now: datetime,
) -> None:
    """Read the orders changed since the last poll into the ledger.

    Withheld customer data stops the poll with one problem; Shopify and
    ERPNext errors raise, leaving what was recorded so far.
    """
    orders = config.orders
    periods = settings.intake_periods
    if orders is None or not periods:
        raise ValueError("order intake needs an [orders] section and a cutover")
    resolve_delivered_notices(connection, now)
    read_ids: list[str] = []
    attempted: set[str] = set()
    readable: set[str] = set()

    def take(gid: str, watermark: datetime | None) -> None:
        attempted.add(gid)
        outcome = _take(
            connection,
            shopify,
            gid,
            orders.erpnext_first_tag_prefix,
            settings,
            now,
            watermark,
        )
        if outcome is Reread.RECORDED:
            read_ids.append(gid)
        if outcome is not Reread.UNREADABLE:
            readable.add(gid)

    # Orders already known to be unreadable are retried only through their
    # problems, after the listing: re-reading them while listing would let
    # enough of them use up the read limit and hold the watermark for good.
    unreadable = {
        p.subject
        for p in open_problems(connection)
        if p.kind == ProblemKind.ORDER_UNREADABLE
    }
    try:
        changes = _list_changes(shopify, _poll_start(connection, periods[0].start))
        for change in changes:
            last_read = _last_read(connection, change.order_id)
            fresh = last_read is None or last_read < change.updated_at
            if fresh and change.gid not in unreadable:
                take(change.gid, change.updated_at)
            else:
                with transaction(connection):
                    _advance_watermark(connection, change.updated_at)
            if len(attempted) >= ORDER_READ_LIMIT:
                break
        for gid in sorted(unreadable - attempted)[: ORDER_READ_LIMIT - len(attempted)]:
            take(gid, None)
    except CustomerDataWithheld:
        access = Problem(
            ProblemKind.ORDER_ACCESS,
            config.shop_domain,
            {"Reason": "Customer fields of orders are withheld (ACCESS_DENIED)"},
        )
        record_check(connection, ProblemKind.ORDER_ACCESS, [access], now)
        _log.warning("order intake stopped: Shopify withholds customer data")
    else:
        record_check(connection, ProblemKind.ORDER_ACCESS, [], now)
        record_check(
            connection, ProblemKind.ORDER_UNREADABLE, [], now, checked=readable
        )
        if read_ids:
            _log.info("order intake read %d changed orders", len(read_ids))
    check_erpnext_first(connection, erpnext, now)


def reread_order(
    connection: sqlite3.Connection,
    shopify: ShopifyClient,
    config: Config,
    settings: OrderSettings,
    order_id: str,
    now: datetime,
) -> Reread:
    """Read the order by its ID and record it as a poll does, whether or not
    its `updatedAt` moved; the poll's watermark stays.

    An order that cannot be read whole gets its problem, as in a poll, which
    a later read that succeeds resolves. Raises CustomerDataWithheld, and
    ShopifyError on a Shopify failure.
    """
    orders = config.orders
    periods = settings.intake_periods
    if orders is None or not periods:
        raise ValueError("order intake needs an [orders] section and a cutover")
    gid = f"{ORDER_GID_PREFIX}{order_id}"
    outcome = _take(
        connection,
        shopify,
        gid,
        orders.erpnext_first_tag_prefix,
        settings,
        now,
        None,
    )
    if outcome is not Reread.UNREADABLE:
        record_check(connection, ProblemKind.ORDER_UNREADABLE, [], now, checked={gid})
    return outcome


def _take(
    connection: sqlite3.Connection,
    shopify: ShopifyClient,
    gid: str,
    tag_prefix: str,
    settings: OrderSettings,
    now: datetime,
    watermark: datetime | None,
) -> Reread:
    """Read the order and record it, its problem and the watermark at once."""
    read, problem = _read_or_problem(shopify, gid)
    with transaction(connection):
        if read is not None:
            _record_order(connection, read, tag_prefix, settings, now)
        if problem is not None:
            record_found(connection, [problem], now)
        connection.execute(
            "UPDATE orders SET read_at = ? WHERE order_id = ?",
            (utc_timestamp(now), gid.removeprefix(ORDER_GID_PREFIX)),
        )
        if watermark is not None:
            _advance_watermark(connection, watermark)
    if problem is not None:
        return Reread.UNREADABLE
    return Reread.GONE if read is None else Reread.RECORDED


def stored_order(connection: sqlite3.Connection, order_id: str) -> StoredOrder | None:
    row = connection.execute(
        "SELECT order_id, name, created_at, classification, sales_order, dry_run,"
        " line_items, fulfillment_ids, net_payment FROM orders WHERE order_id = ?",
        (order_id,),
    ).fetchone()
    if row is None:
        return None
    (
        order_id,
        name,
        created_at,
        classification,
        sales_order,
        dry_run,
        line_items,
        fulfillment_ids,
        net_payment,
    ) = row
    return StoredOrder(
        order_id=order_id,
        name=name,
        created_at=parse_utc_timestamp(created_at),
        classification=Classification(classification),
        sales_order=sales_order,
        dry_run=bool(dry_run),
        line_items=None
        if line_items is None
        else tuple(
            LineItem(line["id"], line["current_quantity"], line["unfulfilled_quantity"])
            for line in json.loads(line_items)
        ),
        fulfillment_ids=None
        if fulfillment_ids is None
        else tuple(json.loads(fulfillment_ids)),
        net_payment=None if net_payment is None else Decimal(net_payment),
    )


def order_refunds(connection: sqlite3.Connection, order_id: str) -> list[Refund]:
    """The order's refunds as last read, oldest first."""
    rows = connection.execute(
        "SELECT refund_id, created_at, transactions FROM order_refunds"
        " WHERE order_id = ? ORDER BY created_at, refund_id",
        (order_id,),
    ).fetchall()
    return [
        Refund(
            refund_id=refund_id,
            created_at=parse_utc_timestamp(created_at),
            transactions=tuple(
                RefundTransaction(t["id"], t["kind"], t["status"])
                for t in json.loads(transactions)
            ),
        )
        for refund_id, created_at, transactions in rows
    ]


def held_order_ids(connection: sqlite3.Connection) -> set[str]:
    """The orders whose Sales Orders are the connector's concern: those it
    books and the ERPNext-first ones it checks, outside dry-run. A blocked
    order is reported by its own problem, not as unmirrored; pre-cutover and
    dry-run orders keep the unmirrored check, since ecommerce-integrations or
    the operator makes their Sales Orders."""
    rows = connection.execute(
        "SELECT order_id FROM orders WHERE dry_run = 0 AND classification IN (?, ?)",
        (Classification.CONNECTOR_OWNED.value, Classification.ERPNEXT_FIRST.value),
    )
    return {order_id for (order_id,) in rows}


def order_events(connection: sqlite3.Connection, order_id: str) -> list[StoredEvent]:
    """The order's events by stream, each stream in order of occurrence.

    Events of one time follow `_SOURCE_RANK`, then the order they were
    recorded in.
    """
    rank = " ".join(
        f"WHEN '{source}' THEN {value}" for source, value in _SOURCE_RANK.items()
    )
    rows = connection.execute(
        "SELECT source_id, state, source, kind, stream, occurred_at, data, status"
        " FROM order_events WHERE order_id = ?"
        f" ORDER BY stream, occurred_at, CASE source {rank} END, rowid",
        (order_id,),
    ).fetchall()
    return [
        StoredEvent(
            source_id=source_id,
            state=state,
            source=Source(source),
            kind=kind,
            stream=Stream(stream),
            occurred_at=parse_utc_timestamp(occurred_at),
            data=json.loads(data),
            status=EventStatus(status),
        )
        for source_id, state, source, kind, stream, occurred_at, data, status in rows
    ]


def refund_credited(connection: sqlite3.Connection, order_id: str, refund: str) -> bool:
    """Whether the refund's credit note is applied."""
    return any(
        entry.action == CREDITED_RECORD_ACTION and entry.detail.get("refund") == refund
        for entry in order_record(connection, order_id)
    )


def order_record(connection: sqlite3.Connection, order_id: str) -> list[RecordEntry]:
    rows = connection.execute(
        "SELECT recorded_at, operator, action, detail FROM order_records"
        " WHERE order_id = ? ORDER BY id",
        (order_id,),
    ).fetchall()
    return [
        RecordEntry(parse_utc_timestamp(at), operator, action, json.loads(detail))
        for at, operator, action, detail in rows
    ]


def _poll_start(connection: sqlite3.Connection, cutover: datetime) -> datetime:
    row = connection.execute("SELECT updated_at FROM order_watermark").fetchone()
    if row is None:
        return cutover
    return parse_utc_timestamp(row[0]) - ORDER_POLL_OVERLAP


def _advance_watermark(connection: sqlite3.Connection, updated_at: datetime) -> None:
    connection.execute(
        "INSERT INTO order_watermark (id, updated_at) VALUES (1, ?)"
        " ON CONFLICT (id) DO UPDATE"
        " SET updated_at = max(updated_at, excluded.updated_at)",
        (utc_timestamp(updated_at),),
    )


def _last_read(connection: sqlite3.Connection, order_id: str) -> datetime | None:
    row = connection.execute(
        "SELECT updated_at FROM orders WHERE order_id = ?", (order_id,)
    ).fetchone()
    return None if row is None else parse_utc_timestamp(row[0])


def _list_changes(shopify: ShopifyClient, since: datetime) -> Iterator[_Change]:
    """The changed orders, oldest first, a page at a time as they are taken."""
    search = f"updated_at:>='{since.strftime(_SEARCH_TIME_FORMAT)}'"
    after: str | None = None
    while True:
        try:
            data = shopify.execute(
                _ORDER_CHANGES,
                {"first": ORDER_PAGE_SIZE, "after": after, "query": search},
                idempotent=True,
            )
        except ShopifyGraphQLError as error:
            if ACCESS_DENIED in error.codes:
                raise CustomerDataWithheld from None
            raise
        page = _dict(data.get("orders"))
        for node in _list(page.get("nodes")):
            row = _dict(node)
            yield _Change(
                gid=_str(row, "id"),
                order_id=_order_id(row),
                updated_at=_time(row, "updatedAt"),
            )
        cursor = _next_cursor(page, after)
        if cursor is None:
            return
        after = cursor


def _read_or_problem(
    shopify: ShopifyClient, gid: str
) -> tuple[_OrderRead | None, Problem | None]:
    try:
        return _read_order(shopify, gid), None
    except _OrderUnreadable as error:
        details = {} if error.order_name is None else {"Order": error.order_name}
        details |= {"Order ID": gid.rpartition("/")[2], "Reason": error.reason}
        return None, Problem(ProblemKind.ORDER_UNREADABLE, gid, details)


def _read_order(shopify: ShopifyClient, gid: str) -> _OrderRead | None:
    """The order in full, or None if it was deleted since it was listed."""
    result = shopify.execute_partial(
        _INTAKE_ORDER,
        {
            "id": gid,
            "agreementsFirst": AGREEMENT_PAGE_SIZE,
            "salesFirst": SALE_PAGE_SIZE,
        },
    )
    if result.access_denied:
        raise CustomerDataWithheld
    node = result.data.get("order")
    if node is None:
        return None
    order = _dict(node)
    agreements = _all_agreements(shopify, gid, _dict(order.get("agreements")))
    payload = {**order, "agreements": agreements}
    order_id = _order_id(order)
    refunds = _refunds(order)
    events = _events(order, agreements, refunds)
    return _OrderRead(
        gid=_str(order, "id"),
        order_id=order_id,
        name=_str(order, "name"),
        created_at=_time(order, "createdAt"),
        updated_at=_time(order, "updatedAt"),
        tags=tuple(_text(tag) for tag in _list(order.get("tags"))),
        events=events,
        refunds=refunds,
        line_items=_line_items(order),
        fulfillment_ids=tuple(
            _str(_dict(item), "id") for item in _list(order.get("fulfillments"))
        ),
        net_payment=_amount(_dict(order.get("netPaymentSet"))),
        payload=payload,
    )


def _refunds(order: Mapping[str, object]) -> tuple[Refund, ...]:
    refunds = _list(order.get("refunds"))
    if len(refunds) >= REFUND_LIMIT:
        raise _too_many(order, "refunds")
    read: list[Refund] = []
    for item in refunds:
        node = _dict(item)
        page = _dict(node.get("transactions"))
        if _dict(page.get("pageInfo")).get("hasNextPage") is not False:
            raise _too_many(order, "refund transactions")
        transactions = (_dict(t) for t in _list(page.get("nodes")))
        read.append(
            Refund(
                refund_id=_str(node, "id"),
                created_at=_time(node, "createdAt"),
                transactions=tuple(
                    RefundTransaction(_str(t, "id"), _str(t, "kind"), _str(t, "status"))
                    for t in transactions
                ),
            )
        )
    return tuple(read)


def _line_items(order: Mapping[str, object]) -> tuple[LineItem, ...]:
    page = _dict(order.get("lineItems"))
    if _dict(page.get("pageInfo")).get("hasNextPage") is not False:
        raise _too_many(order, "line items")
    lines = (_dict(item) for item in _list(page.get("nodes")))
    return tuple(
        LineItem(
            _str(line, "id"),
            _count(line, "currentQuantity"),
            _count(line, "unfulfilledQuantity"),
        )
        for line in lines
    )


def _all_agreements(
    shopify: ShopifyClient, gid: str, page: Mapping[str, object]
) -> list[dict[str, object]]:
    agreements: list[dict[str, object]] = []
    previous: str | None = None
    requested_after: str | None = None
    while True:
        for edge in _list(page.get("edges")):
            edge_node = _dict(edge)
            agreement = dict(_dict(edge_node.get("node")))
            agreement["sales"] = _all_sales(shopify, gid, previous, agreement)
            agreements.append(agreement)
            previous = _str(edge_node, "cursor")
        cursor = _next_cursor(page, requested_after)
        if cursor is None:
            return agreements
        data = shopify.execute(
            _ORDER_AGREEMENTS,
            {
                "id": gid,
                "after": cursor,
                "agreementsFirst": AGREEMENT_PAGE_SIZE,
                "salesFirst": SALE_PAGE_SIZE,
            },
            idempotent=True,
        )
        requested_after = cursor
        page = _dict(_dict(data.get("order")).get("agreements"))


def _all_sales(
    shopify: ShopifyClient,
    gid: str,
    agreement_after: str | None,
    agreement: Mapping[str, object],
) -> list[object]:
    page = _dict(agreement.get("sales"))
    sales = list(_list(page.get("nodes")))
    cursor: str | None = None
    while (cursor := _next_cursor(page, cursor)) is not None:
        data = shopify.execute(
            _AGREEMENT_SALES,
            {
                "id": gid,
                "after": agreement_after,
                "salesFirst": SALE_PAGE_SIZE,
                "salesAfter": cursor,
            },
            idempotent=True,
        )
        agreements = _dict(_dict(data.get("order")).get("agreements"))
        (found,) = _single(_list(agreements.get("nodes")))
        found_agreement = _dict(found)
        if found_agreement.get("id") != agreement.get("id"):
            raise _unexpected()
        page = _dict(found_agreement.get("sales"))
        sales += _list(page.get("nodes"))
    return sales


def _events(
    order: Mapping[str, object],
    agreements: Sequence[Mapping[str, object]],
    refunds: Sequence[Refund],
) -> tuple[Event, ...]:
    refund_of = {
        transaction.transaction_id: refund.refund_id
        for refund in refunds
        for transaction in refund.transactions
    }
    events: list[Event] = []
    for agreement in agreements:
        events.append(
            Event(
                source_id=_str(agreement, "id"),
                state="",
                source=Source.AGREEMENT,
                kind=_str(agreement, "reason"),
                stream=Stream.ACCOUNTING,
                occurred_at=_time(agreement, "happenedAt"),
                data={
                    "type": _str(agreement, "__typename"),
                    "sales": agreement["sales"],
                    "refund": _refund_id(agreement),
                },
            )
        )
    transactions = _list(order.get("transactions"))
    if len(transactions) >= TRANSACTION_LIMIT:
        raise _too_many(order, "transactions")
    for item in transactions:
        node = _dict(item)
        processed = "createdAt" if node.get("processedAt") is None else "processedAt"
        source_id = _str(node, "id")
        events.append(
            Event(
                source_id=source_id,
                state=_str(node, "status"),
                source=Source.TRANSACTION,
                kind=_str(node, "kind"),
                stream=Stream.ACCOUNTING,
                occurred_at=_time(node, processed),
                data={**node, "refund": refund_of.get(source_id)},
            )
        )
    fulfillments = _list(order.get("fulfillments"))
    if len(fulfillments) >= FULFILLMENT_LIMIT:
        raise _too_many(order, "fulfillments")
    for item in fulfillments:
        node = _dict(item)
        lines = _dict(node.get("fulfillmentLineItems"))
        if _dict(lines.get("pageInfo")).get("hasNextPage") is not False:
            raise _too_many(order, "fulfillment lines")
        status = _str(node, "status")
        # A fulfillment's later states have no time of their own; its
        # `updatedAt` when the state is first read stands in.
        moment = "createdAt" if status == _FULFILLED else "updatedAt"
        events.append(
            Event(
                source_id=_str(node, "id"),
                state=status,
                source=Source.FULFILLMENT,
                kind=FULFILLMENT_KIND,
                stream=Stream.FULFILLMENT,
                occurred_at=_time(node, moment),
                data=node,
            )
        )
    if order.get("cancelledAt") is not None:
        reason = order.get("cancelReason")
        events.append(
            Event(
                source_id=_str(order, "id"),
                state=CANCELLED_STATE,
                source=Source.CANCELLATION,
                kind=CANCELLATION_KIND,
                stream=Stream.ACCOUNTING,
                occurred_at=_time(order, "cancelledAt"),
                data={"reason": reason if isinstance(reason, str) else None},
            )
        )
    return tuple(sorted(events, key=_occurrence))


def _refund_id(agreement: Mapping[str, object]) -> str | None:
    """The ID of the refund a refund agreement belongs to; other agreements
    have none."""
    refund = agreement.get("refund")
    return None if refund is None else _str(_dict(refund), "id")


def _occurrence(event: Event) -> tuple[datetime, int, str]:
    return event.occurred_at, _SOURCE_RANK[event.source], event.key


def _record_order(
    connection: sqlite3.Connection,
    read: _OrderRead,
    tag_prefix: str,
    settings: OrderSettings,
    now: datetime,
) -> None:
    """Record one order read inside the caller's transaction."""
    periods = settings.intake_periods
    dry = settings.mode is OrderMode.DRY_RUN
    stamp = utc_timestamp(now)
    tagged = _tagged_sales_orders(read.tags, tag_prefix)
    tag_sales_order = tagged[0] if len(tagged) == 1 else None
    existing = stored_order(connection, read.order_id)
    if existing is None:
        classification, reason = _classify(read, tagged, periods)
        connection.execute(
            "INSERT INTO orders (order_id, name, created_at, updated_at,"
            " classification, classified_at, dry_run, sales_order,"
            " erpnext_first_check_due, erpnext_first_tags)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                read.order_id,
                read.name,
                utc_timestamp(read.created_at),
                utc_timestamp(read.updated_at),
                classification.value,
                stamp,
                int(dry),
                tag_sales_order
                if classification is Classification.ERPNEXT_FIRST
                else None,
                int(classification is Classification.ERPNEXT_FIRST),
                len(tagged),
            ),
        )
        append_record(
            connection,
            read.order_id,
            now,
            "classified",
            {"classification": classification.value, "reason": reason},
        )
    else:
        classification = existing.classification
        if (
            classification is Classification.CONNECTOR_OWNED
            and tagged
            and not _any_applied(connection, read.order_id)
        ):
            classification = Classification.ERPNEXT_FIRST
            connection.execute(
                "UPDATE order_events SET status = ? WHERE order_id = ?",
                (EventStatus.SKIPPED.value, read.order_id),
            )
            append_record(
                connection,
                read.order_id,
                now,
                "reclassified",
                {
                    "classification": classification.value,
                    "reason": "tagged as created in ERPNext first before any booking",
                    "sales orders": list(tagged),
                },
            )
        erpnext_first = classification is Classification.ERPNEXT_FIRST
        # With its tag removed the order keeps the Sales Order it was tagged
        # with, for the operator to see.
        connection.execute(
            "UPDATE orders SET updated_at = ?, classification = ?,"
            " sales_order = CASE WHEN ? THEN ? ELSE sales_order END,"
            " erpnext_first_check_due = ?, erpnext_first_tags = ?"
            " WHERE order_id = ?",
            (
                utc_timestamp(read.updated_at),
                classification.value,
                erpnext_first and bool(tagged),
                tag_sales_order,
                int(erpnext_first),
                len(tagged),
                read.order_id,
            ),
        )
    _store_order_state(connection, read)
    _store_payload(connection, read, stamp)
    manual: list[str] = []
    refunds: set[str] = set()
    changed = False
    for event in read.events:
        status = _initial_status(connection, read, classification, event, settings)
        inserted = connection.execute(
            "INSERT INTO order_events (source_id, state, order_id, source, kind,"
            " stream, occurred_at, recorded_at, status, data)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (source_id, state) DO NOTHING",
            (
                event.source_id,
                event.state,
                read.order_id,
                event.source.value,
                event.kind,
                event.stream.value,
                utc_timestamp(event.occurred_at),
                stamp,
                status.value,
                json.dumps(event.data, sort_keys=True),
            ),
        ).rowcount
        if inserted and status is EventStatus.MANUAL:
            manual.append(event.key)
        if (
            inserted
            and status is EventStatus.SKIPPED
            and classification is Classification.CONNECTOR_OWNED
        ):
            append_record(
                connection,
                read.order_id,
                now,
                "skipped",
                {"event": event.key, "outcome": _skip_outcome(connection, read)},
            )
        refund = event.data.get("refund")
        if inserted and isinstance(refund, str):
            refunds.add(refund)
        changed = changed or bool(inserted) and is_order_change(event)
    if changed and classification is Classification.CONNECTOR_OWNED:
        mark_close_check(connection, read.order_id)
    if settings.refund_booking_since is not None:
        for refund in sorted(refunds):
            manual += _redecide_refund(connection, read, refund, now)
    if manual:
        append_record(connection, read.order_id, now, "manual", {"events": manual})


def _redecide_refund(
    connection: sqlite3.Connection, read: _OrderRead, refund_id: str, now: datetime
) -> list[str]:
    """Make the refund's open events manual together once booking cannot
    follow it: the order has a manual accounting event that
    `_has_manual_accounting` counts for it, or all the refund's payments
    failed.
    Each event is decided when first recorded and a refund is read in parts,
    so without this half a refund could be booked. Return the keys made
    manual."""
    refund = next((r for r in read.refunds if r.refund_id == refund_id), None)
    if not _has_manual_accounting(connection, read.order_id, refund_id) and not (
        refund is not None and payments_all_failed(refund)
    ):
        return []
    rows = connection.execute(
        "SELECT source_id, state FROM order_events"
        " WHERE order_id = ? AND status IN (?, ?)"
        " AND json_extract(data, '$.refund') = ?"
        " ORDER BY occurred_at, source_id, state",
        (read.order_id, *OPEN_STATUSES, refund_id),
    ).fetchall()
    return make_manual(connection, read.order_id, rows, now)


def make_manual(
    connection: sqlite3.Connection,
    order_id: str,
    events: Sequence[tuple[str, str]],
    now: datetime,
) -> list[str]:
    """Record the order's `events`, (source ID, state) pairs, as manual and
    not halted, and resolve the failures and halt that leaves without a
    failed or halted event, inside the caller's transaction; return their
    keys."""
    for source_id, state in events:
        connection.execute(
            "UPDATE order_events SET status = ?, halted = 0"
            " WHERE source_id = ? AND state = ?",
            (EventStatus.MANUAL.value, source_id, state),
        )
    if events:
        resolve_settled(connection, order_id, now)
    return [
        f"{source_id}#{state}" if state else source_id for source_id, state in events
    ]


def resolve_settled(
    connection: sqlite3.Connection, order_id: str, now: datetime
) -> None:
    """Resolve the order's stream failures left without a failed event, and
    its halt once no event is halted, inside the caller's transaction."""
    for stream, kinds in STREAM_FAILURES.items():
        failed = connection.execute(
            "SELECT 1 FROM order_events WHERE order_id = ? AND stream = ?"
            " AND status = ? LIMIT 1",
            (order_id, stream.value, EventStatus.FAILED.value),
        ).fetchone()
        if failed is None:
            for kind in kinds:
                resolve_order_problem(connection, kind, order_id, now)
    halted = connection.execute(
        "SELECT 1 FROM order_events WHERE order_id = ? AND halted = 1 LIMIT 1",
        (order_id,),
    ).fetchone()
    if halted is None:
        resolve_order_problem(connection, ProblemKind.ORDER_EVENT_HALTED, order_id, now)


def resolve_order_problem(
    connection: sqlite3.Connection, kind: ProblemKind, order_id: str, now: datetime
) -> None:
    """Resolve the order's open problem of `kind`, as `record_check` would,
    inside the caller's transaction."""
    connection.execute(
        "UPDATE problems SET resolved_at = ?, email_pending = 0"
        " WHERE kind = ? AND subject = ? AND resolved_at IS NULL",
        (utc_timestamp(now), kind.value, order_id),
    )


def _classify(
    read: _OrderRead, tagged: Sequence[str], periods: Sequence[OrderPeriod]
) -> tuple[Classification, str]:
    if tagged:
        names = ", ".join(tagged)
        return Classification.ERPNEXT_FIRST, f"tagged with Sales Order {names}"
    first = periods[0].start
    if read.created_at < first:
        return (
            Classification.PRE_CUTOVER,
            f"created before the cutover at {first.isoformat()}",
        )
    if not _owned(periods, read.created_at):
        return Classification.PRE_CUTOVER, "created while orders were off"
    return Classification.CONNECTOR_OWNED, "created after the cutover"


def _initial_status(
    connection: sqlite3.Connection,
    read: _OrderRead,
    classification: Classification,
    event: Event,
    settings: OrderSettings,
) -> EventStatus:
    """The status an event is recorded with; earlier events of the same read
    are already recorded."""
    periods = settings.intake_periods
    if classification is Classification.ERPNEXT_FIRST:
        return EventStatus.SKIPPED
    if classification is Classification.PRE_CUTOVER:
        # Its payments were the old connector's: only changes to the order
        # need a person.
        changes_order = event.source in (
            Source.FULFILLMENT,
            Source.CANCELLATION,
        ) or is_later_agreement(event)
        if changes_order and _owned(periods, event.occurred_at):
            return EventStatus.MANUAL
        return EventStatus.SKIPPED
    if is_order_change(event):
        if _refund_skipped(connection, read.order_id, event):
            return EventStatus.SKIPPED
        found = event.data.get("refund")
        refund = found if isinstance(found, str) else None
        since = settings.refund_booking_since
        bookable = (
            since is not None
            and event.occurred_at >= since
            and not _has_manual_accounting(connection, read.order_id, refund)
            and _booking_follows(connection, read, event)
        )
        return EventStatus.PENDING if bookable else EventStatus.MANUAL
    return EventStatus.PENDING


def _has_manual_accounting(
    connection: sqlite3.Connection, order_id: str, refund: str | None = None
) -> bool:
    """Whether the order has a manual payment, refund, edit or cancellation,
    or a refund, edit or cancellation the operator skipped, other than an
    event of a refund whose payments all failed: such a refund moved no
    money, so it leaves nothing for later bookings to miss. Events skipped
    with the order's placement do not count: booking skips every later
    event of such an order. Nor do the skipped payments of `refund`, the
    refund being decided: once its credit note is applied, a skipped
    payment stands for that payment alone, and before it intake skips the
    whole refund. Nor, once that credit note is applied, do events recorded
    after it: the refund's later payments pay back that credit note, which
    nothing recorded after it changes."""
    failed = {
        refund.refund_id
        for refund in order_refunds(connection, order_id)
        if payments_all_failed(refund)
    }
    later = _recorded_after_credit(connection, order_id, refund)
    events = [
        e
        for e in order_events(connection, order_id)
        if e.stream is Stream.ACCOUNTING
        and e.data.get("refund") not in failed
        and (e.source_id, e.state) not in later
    ]
    placement_skipped = any(
        e.status is EventStatus.SKIPPED and not is_order_change(e)
        for e in events
        if e.source is Source.AGREEMENT
    )
    return any(
        e.status is EventStatus.MANUAL
        or (
            e.status is EventStatus.SKIPPED
            and is_order_change(e)
            and not placement_skipped
            and not (
                refund is not None
                and e.source is Source.TRANSACTION
                and e.data.get("refund") == refund
            )
        )
        for e in events
    )


def _recorded_after_credit(
    connection: sqlite3.Connection, order_id: str, refund: str | None
) -> set[tuple[str, str]]:
    """The (source ID, state) pairs of the order's events recorded after
    the refund's credit note was applied; none without one."""
    credited = [
        entry.recorded_at
        for entry in order_record(connection, order_id)
        if entry.action == CREDITED_RECORD_ACTION
        and refund is not None
        and entry.detail.get("refund") == refund
    ]
    if not credited:
        return set()
    rows = connection.execute(
        "SELECT source_id, state FROM order_events"
        " WHERE order_id = ? AND recorded_at > ?",
        (order_id, utc_timestamp(min(credited))),
    ).fetchall()
    return {(source_id, state) for source_id, state in rows}


def _skip_outcome(connection: sqlite3.Connection, read: _OrderRead) -> str:
    """Why an event of a skipped refund is skipped: the operator skipped
    the order's placement, which skips all its events, or the refund."""
    row = connection.execute(
        "SELECT 1 FROM order_events WHERE order_id = ? AND source = ?"
        " AND kind = ? AND status = ? LIMIT 1",
        (
            read.order_id,
            Source.AGREEMENT.value,
            ORDER_REASON,
            EventStatus.SKIPPED.value,
        ),
    ).fetchone()
    return _REFUND_SKIPPED if row is None else PLACEMENT_SKIPPED


def _refund_skipped(
    connection: sqlite3.Connection, order_id: str, event: Event
) -> bool:
    """Whether the operator skipped an event of the event's refund. Once
    the refund's credit note is applied its skipped payments do not count:
    skipping one leaves the refund's other payments to book."""
    refund = event.data.get("refund")
    if not isinstance(refund, str):
        return False
    query = (
        "SELECT 1 FROM order_events WHERE order_id = ? AND status = ?"
        " AND json_extract(data, '$.refund') = ?"
    )
    parameters: list[str] = [order_id, EventStatus.SKIPPED.value, refund]
    if refund_credited(connection, order_id, refund):
        query += " AND source != ?"
        parameters.append(Source.TRANSACTION.value)
    row = connection.execute(query + " LIMIT 1", parameters).fetchone()
    return row is not None


def _booking_follows(
    connection: sqlite3.Connection, read: _OrderRead, event: Event
) -> bool:
    """Whether refund booking can follow the order change: a refund agreement
    of a refund whose payments did not all fail, an edit that only removes
    units of an order not paid, only swaps shipping lines at no cost or adds
    product units (`_adds_products`), a refund payment or a cancellation."""
    if event.source is not Source.AGREEMENT:
        return True
    agreement_type = event.data.get("type")
    if agreement_type == _REFUND_AGREEMENT:
        refund = next(
            (r for r in read.refunds if r.refund_id == event.data.get("refund")),
            None,
        )
        return refund is not None and not payments_all_failed(refund)
    if agreement_type == _EDIT_AGREEMENT:
        sales = _list(event.data.get("sales"))
        actions = {_sale_action(sale) for sale in sales}
        if actions == {_RETURNED}:
            return not _paid(connection, read.order_id)
        return swaps_shipping(sales) or _adds_products(connection, read, sales)
    return False


def _adds_products(
    connection: sqlite3.Connection, read: _OrderRead, sales: Sequence[object]
) -> bool:
    """Whether the edit's sales add product units, none of them a custom
    item, with nothing beside them but added shipping lines and, on an order
    not paid, returns the removal path books. Not on an order whose
    documents the operator accepted or whose cancellation is recorded.
    Whether each variant is bound to an Item is left to booking."""
    added = [sale for sale in sales if _sale_action(sale) == _ADDED]
    products = [
        sale
        for sale in added
        if isinstance(sale, dict) and sale.get("lineType") == _PRODUCT_LINE
    ]
    shipping = [
        sale
        for sale in added
        if isinstance(sale, dict) and sale.get("lineType") == _SHIPPING_LINE
    ]
    returns = any(_sale_action(sale) == _RETURNED for sale in sales)
    return (
        bool(products)
        and len(products) + len(shipping) == len(added)
        and all(_sale_action(sale) in (_ADDED, _RETURNED) for sale in sales)
        and not any(_custom_item(sale) for sale in products)
        and not (returns and _paid(connection, read.order_id))
        and not _accepted(connection, read.order_id)
        and not _cancellation_recorded(connection, read.order_id)
    )


def _custom_item(sale: Mapping[str, object]) -> bool:
    """Whether the product sale's line has no Shopify variant."""
    line = sale.get("lineItem")
    return not isinstance(line, dict) or line.get("variant") is None


def _accepted(connection: sqlite3.Connection, order_id: str) -> bool:
    return any(
        entry.action == ACCEPTED_RECORD_ACTION
        for entry in order_record(connection, order_id)
    )


def _cancellation_recorded(connection: sqlite3.Connection, order_id: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM order_events WHERE order_id = ? AND source = ? LIMIT 1",
        (order_id, Source.CANCELLATION.value),
    ).fetchone()
    return row is not None


def swaps_shipping(sales: Sequence[object]) -> bool:
    """Whether the edit's sales add and return shipping lines, and nothing
    else, summing to zero: Shopify's shape for a changed shipping method at
    the same price."""
    if {_sale_action(sale) for sale in sales} != {_ADDED, _RETURNED}:
        return False
    amounts = [
        amount
        for sale in sales
        if isinstance(sale, dict) and sale.get("lineType") == _SHIPPING_LINE
        for amount in [sale_amount(sale)]
        if amount is not None
    ]
    return len(amounts) == len(sales) and sum(amounts, Decimal(0)) == 0


def sale_amount(sale: Mapping[str, object]) -> Decimal | None:
    """The sale's shop money total; None if it cannot be read."""
    money = sale.get("totalAmount")
    shop = money.get("shopMoney") if isinstance(money, dict) else None
    amount = shop.get("amount") if isinstance(shop, dict) else None
    try:
        value = Decimal(amount) if isinstance(amount, str) else None
    except InvalidOperation:
        return None
    return value if value is not None and value.is_finite() else None


def payments_all_failed(refund: Refund) -> bool:
    """Whether the refund has refund payments and every one failed: it moved
    no money and needs nothing booked."""
    payments = [t for t in refund.transactions if t.kind == REFUND_KIND]
    return bool(payments) and all(t.status in _FAILED_STATES for t in payments)


def _sale_action(sale: object) -> object:
    return sale.get("actionType") if isinstance(sale, dict) else None


def _paid(connection: sqlite3.Connection, order_id: str) -> bool:
    """Whether a successful sale or capture of the order is recorded."""
    row = connection.execute(
        "SELECT 1 FROM order_events WHERE order_id = ? AND source = ?"
        " AND kind IN (?, ?) AND state = ? LIMIT 1",
        (order_id, Source.TRANSACTION.value, *_SALE_KINDS, _SUCCESS),
    ).fetchone()
    return row is not None


def is_order_change(event: Event) -> bool:
    """Whether the event is an edit, refund or cancellation."""
    refund = event.source is Source.TRANSACTION and event.kind == REFUND_KIND
    return is_later_agreement(event) or refund or event.source is Source.CANCELLATION


def mark_close_check(connection: sqlite3.Connection, order_id: str) -> None:
    """Have the close check look at the order the next time it is read."""
    connection.execute(
        "UPDATE orders SET close_check_due = 1 WHERE order_id = ?", (order_id,)
    )


def _owned(periods: Sequence[OrderPeriod], moment: datetime) -> bool:
    return any(period.holds(moment) for period in periods)


def is_later_agreement(event: Event) -> bool:
    return event.source is Source.AGREEMENT and event.kind != ORDER_REASON


def _tagged_sales_orders(tags: Sequence[str], prefix: str) -> tuple[str, ...]:
    names = (tag.removeprefix(prefix).strip() for tag in tags if tag.startswith(prefix))
    return tuple(dict.fromkeys(name for name in names if name))


def _any_applied(connection: sqlite3.Connection, order_id: str) -> bool:
    row = connection.execute(
        "SELECT 1 FROM order_events WHERE order_id = ? AND status = ? LIMIT 1",
        (order_id, EventStatus.APPLIED.value),
    ).fetchone()
    return row is not None


def _store_order_state(connection: sqlite3.Connection, read: _OrderRead) -> None:
    """Replace what the order's previous read left of its refunds, line items,
    fulfillment IDs and net payment."""
    line_items = [
        {
            "id": line.line_item_id,
            "current_quantity": line.current_quantity,
            "unfulfilled_quantity": line.unfulfilled_quantity,
        }
        for line in read.line_items
    ]
    connection.execute(
        "UPDATE orders SET line_items = ?, fulfillment_ids = ?, net_payment = ?"
        " WHERE order_id = ?",
        (
            json.dumps(line_items),
            json.dumps(list(read.fulfillment_ids)),
            str(read.net_payment),
            read.order_id,
        ),
    )
    connection.executemany(
        "INSERT INTO order_refunds (refund_id, order_id, created_at, transactions)"
        " VALUES (?, ?, ?, ?)"
        " ON CONFLICT (refund_id) DO UPDATE SET transactions = excluded.transactions",
        [
            (
                refund.refund_id,
                read.order_id,
                utc_timestamp(refund.created_at),
                json.dumps(
                    [
                        {"id": t.transaction_id, "kind": t.kind, "status": t.status}
                        for t in refund.transactions
                    ]
                ),
            )
            for refund in read.refunds
        ],
    )


def _store_payload(
    connection: sqlite3.Connection, read: _OrderRead, stamp: str
) -> None:
    payload = json.dumps(read.payload, sort_keys=True)
    digest = hashlib.sha256(payload.encode()).hexdigest()
    connection.execute(
        "INSERT INTO order_payloads (order_id, fetched_at, digest, payload)"
        " VALUES (?, ?, ?, ?) ON CONFLICT (order_id, digest) DO NOTHING",
        (read.order_id, stamp, digest, payload),
    )


def append_record(
    connection: sqlite3.Connection,
    order_id: str,
    now: datetime,
    action: str,
    detail: Mapping[str, object],
    *,
    operator: str | None = None,
) -> None:
    """Append an entry; `operator` names who ran the CLI action behind it."""
    connection.execute(
        "INSERT INTO order_records (order_id, recorded_at, operator, action, detail)"
        " VALUES (?, ?, ?, ?, ?)",
        (
            order_id,
            utc_timestamp(now),
            operator,
            action,
            json.dumps(detail, sort_keys=True),
        ),
    )


def check_erpnext_first(
    connection: sqlite3.Connection, erpnext: ErpNextClient, now: datetime
) -> None:
    """Flag ERPNext-first orders whose tag's Sales Order is not theirs.

    Checks the orders recorded since their last check and those still
    flagged, so a fixed Sales Order clears its problem without the Shopify
    order changing.
    """
    kind = ProblemKind.ERPNEXT_FIRST_ORDER
    flagged = {p.subject for p in open_problems(connection) if p.kind == kind}
    rows = connection.execute(
        "SELECT order_id, name, sales_order, erpnext_first_tags FROM orders"
        " WHERE classification = ? AND (erpnext_first_check_due = 1 OR order_id IN"
        " (SELECT subject FROM problems WHERE kind = ? AND resolved_at IS NULL))"
        " ORDER BY order_id",
        (Classification.ERPNEXT_FIRST.value, kind.value),
    ).fetchall()
    checked = flagged | {row[0] for row in rows}
    if not checked:
        return
    sales_orders = _sales_order_owners(
        erpnext, [sales_order for _, _, sales_order, tags in rows if tags == 1]
    )
    found: list[Problem] = []
    for order_id, name, sales_order, tags in rows:
        reason = _erpnext_first_mismatch(order_id, sales_order, tags, sales_orders)
        if reason is not None:
            shown = "(several tags)" if tags > 1 else sales_order or "(none)"
            details = {"Order": name, "Sales Order": shown, "Reason": reason}
            found.append(Problem(kind, order_id, details))
    record_check(connection, kind, found, now, checked=checked)
    with transaction(connection):
        connection.executemany(
            "UPDATE orders SET erpnext_first_check_due = 0 WHERE order_id = ?",
            [(row[0],) for row in rows],
        )


def _erpnext_first_mismatch(
    order_id: str,
    sales_order: str | None,
    tags: int,
    owners: Mapping[str, str | None],
) -> str | None:
    if tags == 0:
        return (
            "The ERPNext-first tag was removed; the order stays ERPNext-first"
            " and will not be booked by the connector"
        )
    if tags > 1 or sales_order is None:
        return "The order has more than one ERPNext-first tag"
    if sales_order not in owners:
        return "The tag's Sales Order was not found in ERPNext"
    owner = owners[sales_order]
    if owner and owner != order_id:
        return f"The tag's Sales Order carries Shopify order {owner}"
    return None


def _sales_order_owners(
    erpnext: ErpNextClient, names: Sequence[str]
) -> dict[str, str | None]:
    """Each found Sales Order's `shopify_order_id`, by name."""
    unique = sorted(set(names))
    owners: dict[str, str | None] = {}
    for start in range(0, len(unique), SALES_ORDER_CHUNK_SIZE):
        rows = erpnext.get_list(
            "Sales Order",
            fields=("name", "shopify_order_id"),
            filters=[("name", "in", unique[start : start + SALES_ORDER_CHUNK_SIZE])],
        )
        for row in rows:
            name = row.get("name")
            owner = row.get("shopify_order_id")
            if not isinstance(name, str) or not isinstance(owner, str | None):
                raise ErpNextError("Sales Order list: unexpected row")
            owners[name] = owner
    return owners


def _next_cursor(page: Mapping[str, object], after: str | None) -> str | None:
    """The cursor of the next page, or None on the last page."""
    info = _dict(page.get("pageInfo"))
    more = info.get("hasNextPage")
    if not isinstance(more, bool):
        raise _unexpected()
    if not more:
        return None
    cursor = info.get("endCursor")
    if not isinstance(cursor, str) or cursor == after:
        raise _unexpected()
    return cursor


def _order_id(node: Mapping[str, object]) -> str:
    order_id = _str(node, "legacyResourceId")
    if not order_id.isdigit():
        raise _unexpected()
    return order_id


def _time(node: Mapping[str, object], key: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(_str(node, key))
    except ValueError:
        raise _unexpected() from None
    if parsed.tzinfo is None:
        raise _unexpected()
    return parsed


def _count(node: Mapping[str, object], key: str) -> int:
    value = node.get(key)
    if not is_integer(value):
        raise _unexpected()
    return value


def _amount(money: Mapping[str, object]) -> Decimal:
    """The shop money amount of a Shopify `MoneyBag`."""
    try:
        amount = Decimal(_str(_dict(money.get("shopMoney")), "amount"))
    except InvalidOperation:
        raise _unexpected() from None
    if not amount.is_finite():
        raise _unexpected()
    return amount


def _str(node: Mapping[str, object], key: str) -> str:
    return _text(node.get(key))


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise _unexpected()
    return value


def _dict(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise _unexpected()
    return value


def _list(value: object) -> list[object]:
    if not isinstance(value, list):
        raise _unexpected()
    return value


def _single(values: list[object]) -> tuple[object]:
    if len(values) != 1:
        raise _unexpected()
    return (values[0],)


def _unexpected() -> _OrderUnreadable:
    return _OrderUnreadable("Shopify's response has an unexpected shape")


def _too_many(order: Mapping[str, object], what: str) -> _OrderUnreadable:
    name = order.get("name")
    return _OrderUnreadable(
        f"The order has more {what} than one read returns",
        name if isinstance(name, str) else None,
    )
