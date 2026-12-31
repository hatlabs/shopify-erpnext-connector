"""Manufacture entries for shipped units that finished stock does not cover.

When ERPNext refuses a shipment's Delivery Note for too little stock, the
units missing are booked from the connector's own open Work Orders that
`cover_shortfall` finds, one entry per Work Order, made by ERPNext's
`make_stock_entry` and inserted under a key naming the fulfillment and the
Work Order. Work Orders made by hand are never booked.

No build is booked twice. The shipment's own entries are looked up by key
before anything is made: a draft for the units still missing is submitted as
it stands, with any edit a person made, and any other draft is deleted. A
Work Order with a submitted or cancelled entry for the shipment gets no further
one. The units of a cancelled entry are booked from no other Work Order either;
an entry on the order's record that ERPNext no longer has counts as cancelled.
Once a person has replaced a cancelled unit, those still missing may be it or a
draft's, so a draft only the cancelled units leave no room for is neither
submitted nor deleted, and stays for a person to submit. The unit of a submitted
entry is in stock or was taken by another delivery, and a taken one is booked
from another Work Order. Units in other live drafts are not available, since
ERPNext counts them as entered.

That holds only in this order of reads: Work Orders, entries, Bins and, if there
is anything to book, the shipment's Delivery Note. A write whose answer was lost
can commit between any two of them. An entry committed before the Bins are read
shows as stock. If the Delivery Note was submitted by the time it is read, it may
have taken its units before the Bins were read, so nothing is booked and the
shipment is delivered; if not, the units the Bins lack are missing.

An entry ERPNext refuses is left as a draft and named in the shortfall, for a
person to correct; the other units are still booked. Of ERPNext's reason the
shortfall shows only the error type and, if the reason names one, the item code
of the entry's part short of stock. An outage or a write
without an answer propagates, and the next try finds by key what was
committed. Each entry booked goes on the order's record as soon as ERPNext
answers, or once a later try finds it.
"""

import html
import logging
import re
import sqlite3
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import Enum

from shopify_erpnext_connector.availability import quantity
from shopify_erpnext_connector.booking import Builds, Shipment, document_key
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
    ErpNextError,
    ErpNextHTTPError,
    ErpNextKeyCancelledError,
    ErpNextTransportError,
    FrappeErrorDetail,
    refusal_code,
    was_refused,
)
from shopify_erpnext_connector.intake import append_record, order_record
from shopify_erpnext_connector.numeric import is_number
from shopify_erpnext_connector.problems import ENTRIES_CONTEXT, UNCOVERED_CONTEXT
from shopify_erpnext_connector.store import transaction
from shopify_erpnext_connector.work_orders import (
    WORK_ORDER,
    ShortfallCover,
    WorkOrder,
    WorkOrderUnits,
    as_number,
    fetch_open_work_orders,
    read_cover,
)

STOCK_ENTRY = "Stock Entry"
# The order record entry of a Manufacture entry booked for a shipment.
BUILT_RECORD_ACTION = "build booked"
_DELIVERY_NOTE = "Delivery Note"
_MANUFACTURE = "Manufacture"
_MAKE_STOCK_ENTRY = (
    "erpnext.manufacturing.doctype.work_order.work_order.make_stock_entry"
)
_ENTRY_FIELDS = (
    "name",
    "docstatus",
    "purpose",
    "work_order",
    "fg_completed_qty",
    CONNECTOR_KEY_FIELD,
)
_DRAFT = 0
_SUBMITTED = 1
_CANCELLED = 2
_NEGATIVE_STOCK = "NegativeStockError"
_HTML_TAG = re.compile(r"<[^>]*>")

_log = logging.getLogger(__name__)


class EntryState(Enum):
    """Why a Manufacture entry leaves a shipment short."""

    # ERPNext refused to make, submit or delete it.
    REFUSED = "refused"
    # Another draft, of a person or another shipment, holds the units.
    BLOCKING = "another draft"
    # A person cancelled the shipment's entry; it is not booked again.
    CANCELLED = "cancelled"
    # Booked for the shipment by an earlier try, which is still short.
    BOOKED = "booked before"


@dataclass(frozen=True)
class WaitingEntry:
    """A Manufacture entry a shortfall waits on. `name` is None for one
    refused before it had a draft, and `item_code` empty where a draft is no
    longer for any unit missing. `code` says how ERPNext refused it, `part`
    is the item code of the part it found short, if known, and `refusal`
    holds ERPNext's texts, which can name customers and are never shown."""

    state: EntryState
    work_order: str
    qty: Decimal
    name: str | None
    code: str = ""
    refusal: FrappeErrorDetail | None = None
    item_code: str = ""
    part: str = ""

    def describe(self) -> str:
        units = f" ({self.item_code}: {as_number(self.qty)})" if self.item_code else ""
        code = f" ({self.code})" if self.code else ""
        part = f", short of part {self.part}" if self.part else ""
        return (
            f"{self.name or 'no draft'} for {self.work_order}{units}:"
            f" {self.state.value}{code}{part}"
        )


@dataclass(frozen=True)
class Shortfall:
    """What a shipment still misses once its builds are booked.

    Of what is `short`, hand-made Work Orders alone cover `by_hand`, and
    `uncovered` is the rest, units whose entry was refused or is held up by
    another included. `entries` are those it waits on.
    """

    short: Mapping[str, Decimal] = field(default_factory=dict)
    by_hand: tuple[WorkOrderUnits, ...] = ()
    uncovered: Mapping[str, Decimal] = field(default_factory=dict)
    entries: tuple[WaitingEntry, ...] = ()

    def context(self) -> dict[str, str]:
        """The shortfall as its problem's context."""
        context = ShortfallCover(
            self.short, by_hand=self.by_hand, uncovered=self.uncovered
        ).context()
        # A booked entry holds nothing up; it only says why units it could
        # have made stay uncovered.
        entries = [
            entry
            for entry in self.entries
            if entry.state is not EntryState.BOOKED or entry.item_code in self.uncovered
        ]
        if entries:
            context[ENTRIES_CONTEXT] = "; ".join(e.describe() for e in entries)
        return context

    def held_up(self) -> tuple[str, ...]:
        """Each Work Order whose entry is refused, blocked or cancelled, with
        which: what is emailed when new. A booked entry is left out, since it
        waits for no person, and so is what differs between tries of one entry:
        its name, quantity, error and short part."""
        return tuple(
            f"{entry.work_order}: {entry.state.value}"
            for entry in self.entries
            if entry.state is not EntryState.BOOKED
        )


@dataclass(frozen=True)
class _Entry:
    name: str
    docstatus: int
    purpose: str | None
    work_order: str | None
    qty: Decimal
    key: str | None

    def makes(self, build: WorkOrderUnits) -> bool:
        """Whether it books exactly `build`."""
        return (
            self.purpose == _MANUFACTURE
            and self.work_order == build.work_order.name
            and self.qty == build.units
        )


def book_builds(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    shipment: Shipment,
    *,
    warehouse: str,
    now: datetime,
    dry_run: bool,
) -> Builds:
    """Book the units `shipment` misses beyond its stock in `warehouse`. For
    a shipment without rows, delete the drafts left for it.

    A transport error, a 5xx or a write of unknown outcome propagates. Work
    Orders or entries ERPNext refused to read or answered unexpectedly prove
    no cover, so nothing is booked and the shortfall counts as uncovered. In
    a dry run no Stock Entry is read or written, and the context shows what
    open Work Orders cover.
    """
    builder = _Builder(connection, erpnext, shipment, warehouse, now)
    if not shipment.rows:
        return Builds({}) if dry_run else builder.clear()
    try:
        found = builder.read(entries=not dry_run)
    except ErpNextError as error:
        if _outage(error):
            raise
        _log.warning("builds of %s not read: %s", shipment.sales_order, error)
        reason = f"unknown: ERPNext could not be read ({type(error).__name__})"
        return Builds({UNCOVERED_CONTEXT: reason})
    if dry_run:
        return Builds(found.cover.context())
    return builder.book(found)


def _outage(error: ErpNextError) -> bool:
    return isinstance(error, ErpNextTransportError) or (
        isinstance(error, ErpNextHTTPError) and not was_refused(error)
    )


@dataclass(frozen=True)
class _Found:
    cover: ShortfallCover
    # The shipment's drafts, by the Work Order their key names.
    drafts: Mapping[str, _Entry]
    # Its submitted and cancelled entries, whose Work Orders get no other.
    settled: tuple[WaitingEntry, ...]
    # Other live drafts on the connector's Work Orders.
    others: tuple[_Entry, ...]
    # Whether the shipment's Delivery Note is submitted after all.
    delivered: bool


def _left_to_a_person(found: _Found) -> list[WaitingEntry]:
    """The drafts that only the shipment's cancelled units leave no room for."""
    due = {build.work_order.name: build for build in found.cover.builds}
    return [
        WaitingEntry(
            EntryState.REFUSED,
            build.work_order.name,
            draft.qty,
            draft.name,
            item_code=build.work_order.item_code,
        )
        for build in found.cover.unlimited
        if (draft := found.drafts.get(build.work_order.name)) is not None
        and build != (limited := due.get(build.work_order.name))
        and (limited is None or draft.makes(build))
    ]


class _Builder:
    def __init__(
        self,
        connection: sqlite3.Connection,
        erpnext: ErpNextClient,
        shipment: Shipment,
        warehouse: str,
        now: datetime,
    ) -> None:
        self._connection = connection
        self._erpnext = erpnext
        self._shipment = shipment
        self._warehouse = warehouse
        self._now = now
        self._key_prefix = f"{shipment.event}:stock-entry:"

    def read(self, *, entries: bool) -> _Found:
        """The shipment's cover, entries and Delivery Note, in the order the
        module docstring gives; without `entries` only the cover."""
        work_orders = fetch_open_work_orders(
            self._erpnext, list(self._shipment.delivered), self._warehouse
        )
        own = self._own_entries() if entries else {}
        settled = self._settled(own, work_orders) if entries else ()
        others = (
            self._other_drafts(work_orders)
            if entries and any(w.key for w in work_orders)
            else ()
        )
        taken: defaultdict[str, Decimal] = defaultdict(Decimal)
        for other in others:
            taken[str(other.work_order)] += other.qty
        spent = {entry.work_order for entry in settled}
        taken |= {w.name: w.remaining for w in work_orders if w.name in spent}
        cancelled: defaultdict[str, Decimal] = defaultdict(Decimal)
        for entry in settled:
            if entry.state is EntryState.CANCELLED:
                cancelled[entry.item_code] += entry.qty
        cover = read_cover(
            self._connection,
            self._erpnext,
            self._warehouse,
            self._shipment,
            work_orders,
            taken=taken,
            cancelled_builds=cancelled,
        )
        drafts = {w: e for w, e in own.items() if e.docstatus == _DRAFT}
        delivered = entries and bool(cover.builds) and self._delivered()
        return _Found(cover, drafts, settled, others, delivered)

    def _delivered(self) -> bool:
        key = document_key(self._shipment.event, _DELIVERY_NOTE)
        note = self._erpnext.find_by_key(_DELIVERY_NOTE, key)
        return note is not None and note.get("docstatus") == _SUBMITTED

    def book(self, found: _Found) -> Builds:
        cover = found.cover
        self._record_unrecorded(found.settled)
        if found.delivered:
            return Builds({}, draft_left=bool(found.drafts), delivered=True)
        kept = _left_to_a_person(found)
        kept_names = {entry.work_order for entry in kept}
        builds = [b for b in cover.builds if b.work_order.name not in kept_names]
        due = {build.work_order.name: build for build in builds}
        drafts = {w: d for w, d in found.drafts.items() if w not in kept_names}
        for work_order, draft in tuple(drafts.items()):
            build = due.get(work_order)
            if build is not None and draft.makes(build):
                continue
            refusal = self._delete(draft)
            if refusal is not None:
                # It may have been submitted since the Bins were read, which
                # would leave less to build: the next try reads them again.
                held = WaitingEntry(
                    EntryState.REFUSED,
                    work_order,
                    draft.qty,
                    draft.name,
                    refusal_code(refusal),
                    refusal.detail,
                )
                return self._outcome(found, cover.builds, [held, *kept], ())
            del drafts[work_order]
        booked: list[str] = []
        refused = list(kept)
        for build in builds:
            result = self._book(build, drafts.get(build.work_order.name))
            if isinstance(result, WaitingEntry):
                refused.append(result)
            else:
                booked.append(result)
        names = {entry.work_order for entry in refused}
        missed = [b for b in cover.builds if b.work_order.name in names]
        return self._outcome(found, missed, refused, booked)

    def clear(self) -> Builds:
        """Delete the drafts left for the shipment, and record the entries an
        earlier try booked without seeing the answer. What ERPNext refuses is
        logged only: the shipment itself is settled."""
        deleted: list[str] = []
        try:
            own = self._own_entries()
            for draft in own.values():
                if draft.docstatus != _DRAFT:
                    continue
                if self._delete(draft) is None:
                    deleted.append(draft.name)
            if len(deleted) < sum(e.docstatus == _DRAFT for e in own.values()):
                # A draft ERPNext will not delete may be submitted by now.
                own = self._own_entries()
            self._record_unrecorded(self._settled(own, []))
        except ErpNextError as error:
            if _outage(error):
                raise
            _log.warning(
                "Manufacture entries of %s not cleared: %s", self._shipment.event, error
            )
        return Builds({}, deleted=tuple(deleted))

    def _own_entries(self) -> dict[str, _Entry]:
        """The shipment's entries, by the Work Order their key names."""
        rows = self._erpnext.get_list(
            STOCK_ENTRY,
            fields=_ENTRY_FIELDS,
            filters=[(CONNECTOR_KEY_FIELD, "like", f"{self._key_prefix}%")],
        )
        return {
            str(entry.key).removeprefix(self._key_prefix): entry
            for entry in map(_parse, rows)
        }

    def _other_drafts(self, work_orders: Sequence[WorkOrder]) -> tuple[_Entry, ...]:
        """The Manufacture drafts on the connector's `work_orders` that are
        not the shipment's."""
        names = {w.name for w in work_orders if w.key}
        rows = self._erpnext.get_list(
            STOCK_ENTRY,
            fields=_ENTRY_FIELDS,
            filters=[("purpose", "=", _MANUFACTURE), ("docstatus", "=", _DRAFT)],
        )
        return tuple(
            entry
            for entry in map(_parse, rows)
            if entry.work_order in names
            and not (entry.key or "").startswith(self._key_prefix)
        )

    def _settled(
        self, own: Mapping[str, _Entry], work_orders: Sequence[WorkOrder]
    ) -> tuple[WaitingEntry, ...]:
        """The shipment's submitted and cancelled entries, those of its record
        that ERPNext no longer has counted as cancelled."""
        entries = {w: e for w, e in own.items() if e.docstatus != _DRAFT}
        recorded = self._recorded()
        items = {str(d["work order"]): str(d["item"]) for d in recorded}
        items |= {w.name: w.item_code for w in work_orders}
        unknown = sorted(entries.keys() - items.keys())
        if unknown:
            rows = self._erpnext.get_list(
                WORK_ORDER,
                fields=("name", "production_item"),
                filters=[("name", "in", unknown)],
            )
            items |= {str(r.get("name")): str(r.get("production_item")) for r in rows}
        settled = [
            WaitingEntry(
                EntryState.BOOKED
                if entry.docstatus == _SUBMITTED
                else EntryState.CANCELLED,
                work_order,
                entry.qty,
                entry.name,
                item_code=items.get(work_order, ""),
            )
            for work_order, entry in entries.items()
        ]
        for detail in recorded:
            work_order = str(detail["work order"])
            if work_order not in entries:
                settled.append(
                    WaitingEntry(
                        EntryState.CANCELLED,
                        work_order,
                        Decimal(str(detail["qty"])),
                        str(detail["stock entry"]),
                        item_code=str(detail["item"]),
                    )
                )
        return tuple(settled)

    def _delete(self, draft: _Entry) -> ErpNextHTTPError | None:
        """Delete the draft; the error if ERPNext refuses."""
        try:
            self._erpnext.delete(STOCK_ENTRY, draft.name)
        except ErpNextHTTPError as error:
            if not was_refused(error):
                raise
            _log.warning("Stock Entry draft %s not deleted: %s", draft.name, error)
            return error
        _log.info("Stock Entry draft %s deleted: not needed", draft.name)
        return None

    def _book(self, build: WorkOrderUnits, draft: _Entry | None) -> str | WaitingEntry:
        """Submit the entry for `build`, its `draft` if it has one; the
        entry's name, or why ERPNext has not booked it."""
        work_order = build.work_order
        key = f"{self._key_prefix}{work_order.name}"
        name = None if draft is None else draft.name

        def refused(code: str, detail: FrappeErrorDetail | None = None) -> WaitingEntry:
            _log.warning("build of %s refused: %s", work_order.name, code)
            return WaitingEntry(
                EntryState.REFUSED,
                work_order.name,
                build.units,
                name,
                code,
                detail,
                work_order.item_code,
                self._short_part(name, detail),
            )

        submitted = False
        try:
            if name is None:
                body = self._make(build)
                if body is None:
                    return refused("not the entry asked for")
                entry = _parse(self._erpnext.insert_once(STOCK_ENTRY, key, body))
                name = entry.name
                if not entry.makes(build):
                    # An earlier try's insert, committed only now.
                    return refused("made for other units")
                submitted = entry.docstatus == _SUBMITTED
            if not submitted:
                self._erpnext.submit_draft(STOCK_ENTRY, key, name)
        except ErpNextKeyCancelledError as error:
            return WaitingEntry(
                EntryState.CANCELLED,
                work_order.name,
                build.units,
                error.names[0],
                item_code=work_order.item_code,
            )
        except ErpNextHTTPError as error:
            if not was_refused(error):
                raise
            return refused(refusal_code(error), error.detail)
        self._record(name, work_order.name, work_order.item_code, build.units)
        return name

    def _short_part(self, name: str | None, detail: FrappeErrorDetail | None) -> str:
        """The item code of the part ERPNext refused the draft `name` for,
        matched against the draft's own rows, which a person may have edited;
        empty if it names none of them or they cannot be read."""
        if name is None or detail is None or detail.exc_type != _NEGATIVE_STOCK:
            return ""
        try:
            rows = self._erpnext.get_doc(STOCK_ENTRY, name).get("items")
        except ErpNextError as error:
            _log.warning("parts of Stock Entry draft %s not read: %s", name, error)
            return ""
        codes = [
            code
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict) and isinstance(code := row.get("item_code"), str)
        ]
        return named_part(detail.exception, codes)

    def _make(self, build: WorkOrderUnits) -> Document | None:
        """ERPNext's Manufacture entry for `build`, unsaved; None if it is
        not one for the Work Order, the units and its one finished item."""
        made = self._erpnext.call_method(
            _MAKE_STOCK_ENTRY,
            {
                "work_order_id": build.work_order.name,
                "purpose": _MANUFACTURE,
                "qty": as_number(build.units),
            },
        )
        if not isinstance(made, dict):
            return None
        rows = made.get("items")
        finished = [
            row
            for row in (rows if isinstance(rows, list) else [])
            if isinstance(row, dict) and row.get("is_finished_item")
        ]
        if (
            made.get("purpose") != _MANUFACTURE
            or made.get("work_order") != build.work_order.name
            or not _equals(made.get("fg_completed_qty"), build.units)
            or len(finished) != 1
            or finished[0].get("item_code") != build.work_order.item_code
            or not _equals(finished[0].get("qty"), build.units)
        ):
            return None
        return made

    def _outcome(
        self,
        found: _Found,
        missed: Sequence[WorkOrderUnits],
        refused: Sequence[WaitingEntry],
        booked: Sequence[str],
    ) -> Builds:
        """The outcome with the units of `missed` not booked, since the
        entries `refused` are not."""
        cover = found.cover
        uncovered = defaultdict(Decimal, cover.uncovered)
        for build in missed:
            uncovered[build.work_order.item_code] += build.units
        short = defaultdict(Decimal, uncovered)
        for units in cover.by_hand:
            short[units.work_order.item_code] += units.units
        shortfall = Shortfall(
            short,
            cover.by_hand,
            uncovered,
            (
                *refused,
                *(
                    WaitingEntry(
                        EntryState.BLOCKING,
                        w.name,
                        other.qty,
                        other.name,
                        item_code=w.item_code,
                    )
                    for w in cover.blocked
                    for other in found.others
                    if other.work_order == w.name
                ),
                *(entry for entry in found.settled if entry.item_code in short),
            ),
        )
        return Builds(
            shortfall.context(),
            tuple(booked),
            tuple(e.refusal for e in refused if e.refusal is not None),
            draft_left=any(e.name is not None for e in refused),
            held_up=shortfall.held_up(),
        )

    def _recorded(self) -> list[Mapping[str, object]]:
        """The entries on the order's record as booked for the shipment."""
        return [
            entry.detail
            for entry in order_record(self._connection, self._shipment.order_id)
            if entry.action == BUILT_RECORD_ACTION
            and entry.detail.get("event") == self._shipment.event
        ]

    def _record_unrecorded(self, settled: Sequence[WaitingEntry]) -> None:
        recorded = {detail["work order"] for detail in self._recorded()}
        for entry in settled:
            if entry.state is EntryState.BOOKED and entry.work_order not in recorded:
                self._record(entry.name, entry.work_order, entry.item_code, entry.qty)

    def _record(
        self, name: str | None, work_order: str, item_code: str, qty: Decimal
    ) -> None:
        with transaction(self._connection):
            append_record(
                self._connection,
                self._shipment.order_id,
                self._now,
                BUILT_RECORD_ACTION,
                {
                    "event": self._shipment.event,
                    "stock entry": name,
                    "work order": work_order,
                    "item": item_code,
                    "qty": as_number(qty),
                },
            )


def named_part(text: str | None, item_codes: Collection[str]) -> str:
    """The one of `item_codes` that ERPNext's `text` names as a whole word, or
    empty if it names none or several. Nothing else of the text is returned,
    since it can name customers."""
    codes = sorted({code for code in item_codes if code}, key=len, reverse=True)
    if not text or not codes:
        return ""
    plain = html.unescape(_HTML_TAG.sub("", text))
    # The longest code first, so that none is found inside a longer one.
    word = "|".join(map(re.escape, codes))
    named = set(re.findall(rf"(?<!\S)(?:{word})(?=[.,:;]*(?:\s|$))", plain))
    return named.pop() if len(named) == 1 else ""


def _equals(value: object, units: Decimal) -> bool:
    return is_number(value) and quantity(value) == units


def _parse(row: Mapping[str, object]) -> _Entry:
    name, docstatus, qty = (
        row.get("name"),
        row.get("docstatus"),
        row.get("fg_completed_qty"),
    )
    texts = [row.get(f) for f in ("purpose", "work_order", CONNECTOR_KEY_FIELD)]
    if (
        not isinstance(name, str)
        or docstatus not in (_DRAFT, _SUBMITTED, _CANCELLED)
        or not is_number(qty)
        or not all(text is None or isinstance(text, str) for text in texts)
    ):
        raise ErpNextError("Stock Entry: unexpected document")
    purpose, work_order, key = (str(text) if text else None for text in texts)
    return _Entry(name, int(str(docstatus)), purpose, work_order, quantity(qty), key)
