"""The worker loop: poll ERPNext, compute sellable stock and push it to Shopify.

Each pass marks the items whose Bin changed as dirty, recomputes the bound
variants of the dirty items and pushes the values that differ from Shopify's.
A push that would raise a level that fell below the last pushed value waits
up to `SALE_SETTLE_HOLD`, with the item kept dirty, since the drop may be a
sale the orders search does not show yet. The hold is kept in memory only.
A full pass, at start, hourly and when dry-run is turned off, also refreshes
the bindings and recomputes every bound variant, so a missed change or an
edit made in Shopify is corrected within the hour.

A full pass also rebuilds, in memory, the parts list of each bound Item
marked build-to-order, so a ticked flag or a BOM change takes effect within
the hour. A parts list that cannot be built or read is a problem and the
Item gets the finished-stock value, and so do build-to-order Items whose
lists hold each other, which ERPNext's BOM check forbids. ERPNext failing
or unreachable during those reads ends the full pass instead, with every
last list kept. The build-to-order Items and their parts share one pool,
so a Bin change of any of them marks all of them dirty, and so does a
change in the unmirrored Shopify units of one of them, noticed whenever a
pass reads the open orders. While the pool is not empty, a pass with
nothing to compute reads them if no pass has for `POOL_WATCH_INTERVAL`.

The whole pass holds the writer lock, so a CLI mutation never interleaves
with a pass's reads and writes. Dry-run is read once at the start of a pass,
so setting it needs no lock. A failed read ends the pass with the dirty
items kept for the next one; the push staleness check and problem emails
still run, since a Shopify outage is what the staleness check reports. A
bound item dirty past the threshold is reported as well as a queued value,
since a pass that fails before pushing queues nothing. All unpushed variants
are one problem for the location, so an outage emails once.

An item whose push fails, or that a failed pass was computing, waits before
it is computed again, twice as long after each consecutive failure, so a
variant that always fails does not make every cycle read all open orders,
nor does a read that fails after a full pass marked every item dirty. A
failed full pass waits the same
way before the next full attempt, since it reads every Item and variant;
passes in between work from the stored bindings. Until a full pass has
succeeded in this process those passes only poll Bins: the stored bindings
may predate SKU changes made while the connector was down. The waits are
kept in memory only: the full pass after a restart retries everything anyway.

An operator command can ask for a pass with `request_pass` and wait for it
with `wait_for_pass`. The request wakes the loop from its sleep, and the items
it names, and a requested full pass, skip their retry waits: the operator
asked for this attempt. Their failure counts stay, so requests made during an
outage do not shorten the waits after it. The orders it names lose their
backoff altogether: the operator changed what made them fail.

With an `[orders]` section and orders not turned off, each pass first reads
Shopify's changed orders into the event ledger, at most once per the order
poll interval, and then books the connector-owned orders' pending events in
ERPNext, so that the inventory part of the pass sees their Sales Orders. A
failed order read or booking is logged and retried at the next pass; it
does not end the inventory part of the pass. An order whose event failed,
or that ERPNext gave no answer for, waits before it is tried again, as a
failed item does. Like pushes, booking waits for a full pass to have
refreshed the bindings in this process. With orders on, booking is followed
by the close check, which closes the Sales Orders of the orders read in the
pass that Shopify has nothing left to fulfil on; closing moves their Items'
Bins, so the inventory part of the pass recomputes them.
ERPNext's time zone, in which documents are dated, is read before the first
booking. A full pass also purges raw order payloads past their retention.

With orders on and automatic Work Orders switched on, booking a shipment that
finished stock does not cover books its Manufacture entries (`book_builds`),
in dry-run none, and a pass whose Bin poll
found a build-to-order Item changed, a full pass and the first pass after
they are switched on make the Work Orders those Items' open Shopify order
lines need, before inventory sync, which so sees their Bin effects. In
dry-run it records the Work Orders it would make instead. A failure is
logged and does not end the inventory part of the pass. After an attempt an
outage ended, only the retry, at the backoff of a failed item, tries again.
One that stopped at the per-pass cap goes on in the next pass. A key error
halts them until a restart or until they are switched off and on.

Between passes the loop backs up the store once a day; a failed backup is
retried after `BACKUP_RETRY_INTERVAL`, not on every iteration. The last
backup's time comes from the backup files, so it survives a restart.
"""

import logging
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from functools import partial
from http import HTTPStatus
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from shopify_erpnext_connector.availability import (
    PartsList,
    PartsListUnusable,
    Sellable,
    compute_build_to_order,
    compute_sellable,
    fetch_bins,
    fetch_build_to_order_items,
    fetch_parts_list,
    in_cycles,
)
from shopify_erpnext_connector.backup import (
    backup_directory,
    last_backup_at,
    prune_backups,
    take_backup,
)
from shopify_erpnext_connector.bindings import (
    Binding,
    UnboundKind,
    UnboundVariant,
    load_bindings,
    refresh_bindings,
)
from shopify_erpnext_connector.booking import BookBuilds, book_orders
from shopify_erpnext_connector.closing import close_finished_orders
from shopify_erpnext_connector.config import Config
from shopify_erpnext_connector.decisions import (
    PUSHED_ACTION,
    Decision,
    save_decisions,
)
from shopify_erpnext_connector.demand import fetch_open_demand
from shopify_erpnext_connector.erpnext import (
    ErpNextClient,
    ErpNextError,
    ErpNextHTTPError,
    ErpNextTransportError,
)
from shopify_erpnext_connector.intake import held_order_ids, poll_orders
from shopify_erpnext_connector.manufacture import book_builds
from shopify_erpnext_connector.notify import send_pending
from shopify_erpnext_connector.orders import (
    UNMIRRORED_GRACE,
    OrderMatch,
    fetch_open_orders,
    fetch_sales_order_lines,
    match_orders,
    unmirrored_problems,
)
from shopify_erpnext_connector.poller import (
    SeenBins,
    clear_dirty,
    dirty_items,
    mark_dirty,
    poll_bins,
    record_failed_attempt,
)
from shopify_erpnext_connector.problems import (
    Problem,
    ProblemKind,
    record_check,
)
from shopify_erpnext_connector.push import (
    Level,
    PushOutcome,
    PushTarget,
    drop_unbound_pending,
    fetch_levels,
    last_pushed_values,
    push,
    stale_pushes,
)
from shopify_erpnext_connector.reconcile import reconcile_orders
from shopify_erpnext_connector.shopify import ShopifyClient, ShopifyError
from shopify_erpnext_connector.store import (
    OrderMode,
    OrderSettings,
    dry_run,
    order_settings,
    purge_order_payloads,
    purge_push_history,
)
from shopify_erpnext_connector.work_orders import (
    AttemptEnd,
    make_work_orders,
    plan_from_erpnext,
)

FULL_PASS_INTERVAL = timedelta(hours=1)
# The longest wait before a failed item or full pass is retried.
MAX_RETRY_BACKOFF = timedelta(minutes=15)
NEWEST_ORDERS_SHOWN = 5
# How long a push that would undo a possible sale waits for Shopify's orders
# search, which can lag behind the level, to show the order.
SALE_SETTLE_HOLD = timedelta(seconds=60)
# How often problem emails are sent and their delivery checked: each check
# reads the status of every undelivered email.
EMAIL_CHECK_INTERVAL = timedelta(minutes=1)
# How often a pass with nothing to compute reads the open orders while
# build-to-order Items are synced: a Shopify order moves no Bin, yet takes
# parts from every Item in the pool.
POOL_WATCH_INTERVAL = timedelta(minutes=1)
BACKUP_INTERVAL = timedelta(days=1)
# Long enough that a full disk is not retried every iteration, short enough
# that a fixed one is backed up the same day.
BACKUP_RETRY_INTERVAL = timedelta(hours=1)
# How often the sleep between passes checks `stop`, which ends the loop.
STOP_CHECK_SECONDS = 0.1

DRY_RUN_ACTION = "dry run"
MISSING_ACTION = "inventory item not found"
HELD_ACTION = "held: possible unindexed sale"
_ACTIONS = {
    PushOutcome.PUSHED: PUSHED_ACTION,
    PushOutcome.UNCHANGED: "unchanged",
    PushOutcome.STALE: "stale",
    PushOutcome.FAILED: "failed",
    PushOutcome.NO_LEVEL: "no level",
}
_SETTLED = frozenset({PushOutcome.PUSHED, PushOutcome.UNCHANGED})

# The `inventoryPolicy` of a variant Shopify keeps selling at zero.
CONTINUE_SELLING = "CONTINUE"
_POLICY_TEXTS = {"DENY": "Stops selling at zero"}

# The binding problems' detail naming the variant's current SKU.
SKU_DETAIL = "SKU"
# The SKU detail of a variant with no SKU.
NO_SKU = "(none)"

_BINDING_PROBLEM_KINDS = {
    UnboundKind.EMPTY_SKU: ProblemKind.UNBOUND_SKU,
    UnboundKind.NO_ITEM: ProblemKind.UNBOUND_SKU,
    UnboundKind.NEAR_MATCH: ProblemKind.UNBOUND_SKU,
    UnboundKind.DUPLICATE_SKU: ProblemKind.AMBIGUOUS_SKU,
    UnboundKind.TEMPLATE_ITEM: ProblemKind.AMBIGUOUS_SKU,
    UnboundKind.ITEM_DISABLED: ProblemKind.AMBIGUOUS_SKU,
    UnboundKind.NON_STOCK_ITEM: ProblemKind.AMBIGUOUS_SKU,
    UnboundKind.SKU_CHANGED: ProblemKind.CHANGED_SKU,
}
# Every problem kind that says why a variant is not bound. `record` reports the
# first open one in this order.
BINDING_PROBLEM_KINDS = tuple(dict.fromkeys(_BINDING_PROBLEM_KINDS.values()))
_BINDING_REASONS = {
    UnboundKind.EMPTY_SKU: "The variant has no SKU",
    UnboundKind.NO_ITEM: "No ERPNext Item has this item code",
    UnboundKind.NEAR_MATCH: "Item codes differ from the SKU only in case or spacing",
    UnboundKind.DUPLICATE_SKU: "Other variants have the same SKU",
    UnboundKind.TEMPLATE_ITEM: "The Item is a template with variants",
    UnboundKind.ITEM_DISABLED: "The Item is disabled",
    UnboundKind.NON_STOCK_ITEM: "The Item is not a stock item",
    UnboundKind.SKU_CHANGED: "The SKU changed since the variant was bound",
}

_log = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class PassResult(StrEnum):
    """How a waited-for pass went.

    A pass ends early when an ERPNext or Shopify error stops it, or when it only polls
    Bins because no full pass has succeeded yet.
    """

    COMPLETED = "completed"
    ENDED_EARLY = "ended early"
    NOT_FINISHED = "not finished"


@dataclass(frozen=True)
class _Backoff:
    failures: int
    retry_at: datetime
    # An order's passes in a row without an ERPNext answer.
    unanswered: int = 0


# Requested work is due to whichever pass comes next. That pass may have read
# its clock before the request, while it waited for the writer lock, so "now"
# at the request would still be in its future.
_DUE_AT_ANY_TIME = datetime.min.replace(tzinfo=UTC)


@dataclass(frozen=True)
class _Computed:
    binding: Binding
    sellable: Sellable
    level: Level
    last_pushed: int | None

    def target(self) -> PushTarget:
        return PushTarget(
            self.binding.variant_id,
            self.binding.inventory_item_id,
            self.sellable.sellable,
            self.level.available,
        )

    def decision(self, action: str) -> Decision:
        available = self.level.available
        note = None
        if self.last_pushed is not None and available not in (None, self.last_pushed):
            note = (
                f"Shopify had {available} where the connector last pushed "
                f"{self.last_pushed}: changed outside the connector, such as by "
                "a sale, a restock or a hand edit"
            )
        return Decision(
            item_code=self.binding.item_code,
            explanation=self.sellable.explanation(),
            shopify_available=available,
            last_pushed=self.last_pushed,
            action=action,
            note=note,
        )


class Worker:
    """Runs passes against one store, shop and ERPNext site.

    `writer_lock` is held for the whole of each pass. Anything else that
    writes to Shopify, ERPNext or the bindings takes it first.
    """

    def __init__(
        self,
        config: Config,
        connection: sqlite3.Connection,
        shopify: ShopifyClient,
        erpnext: ErpNextClient,
        *,
        clock: Callable[[], datetime] = _utc_now,
    ) -> None:
        self.writer_lock = threading.Lock()
        self._config = config
        self._connection = connection
        self._shopify = shopify
        self._erpnext = erpnext
        self._clock = clock
        self._seen = SeenBins()
        self._last_pass_at: datetime | None = None
        self._last_pass_full = False
        self._last_full_pass_at: datetime | None = None
        self._dry_run_before: bool | None = None
        self._full_pass_requested = False
        self._backoff: dict[str, _Backoff] = {}
        self._full_pass_backoff: _Backoff | None = None
        self._computing: list[str] = []
        self._held_since: dict[str, datetime] = {}
        self._last_email_check_at: datetime | None = None
        self._last_order_poll_at: datetime | None = None
        self._order_backoff: dict[str, _Backoff] = {}
        self._time_zone: ZoneInfo | None = None
        # Each build-to-order Item's BOM and parts, rebuilt by every full pass.
        self._parts_lists: dict[str, PartsList] = {}
        # The unmirrored units of the pool's Items when last read.
        self._pool_unmirrored: dict[str, int] | None = None
        self._orders_read_at: datetime | None = None
        # When Work Orders are tried again after an attempt an outage ended.
        self._work_orders_backoff: _Backoff | None = None
        # Whether the last attempt stopped at the per-pass cap.
        self._work_orders_capped = False
        # Each Sales Order line's attempts in a row without an ERPNext answer.
        self._work_orders_unanswered: dict[str, int] = {}
        # When the Work Orders a key error halted were switched on; switching
        # them off and on again resumes them.
        self._work_orders_halted: datetime | None = None
        # When the Work Orders the last attempt saw were switched on.
        self._work_orders_seen: datetime | None = None
        self._backup_directory = backup_directory(config.store_path)
        self._last_backup_at = last_backup_at(self._backup_directory)
        self._backup_failed_at: datetime | None = None
        # Guards the pass counters and the wake flag below.
        self._passes = threading.Condition()
        self._passes_started = 0
        self._passes_finished = 0
        self._last_pass_result = PassResult.NOT_FINISHED
        self._wake = False

    @property
    def last_pass_at(self) -> datetime | None:
        """When the last pass that completed started; None before the first."""
        return self._last_pass_at

    @property
    def last_pass_full(self) -> bool:
        return self._last_pass_full

    @property
    def last_full_pass_at(self) -> datetime | None:
        """When the last full pass that completed started; None before the first."""
        return self._last_full_pass_at

    @property
    def last_backup_at(self) -> datetime | None:
        """When the newest store backup was taken; None if there is none."""
        return self._last_backup_at

    @property
    def work_order_boms(self) -> dict[str, str]:
        """The default BOM of each bound build-to-order Item with a usable
        parts list, as the last full pass read them."""
        return {code: pl.bom for code, pl in self._parts_lists.items()}

    def request_pass(
        self,
        *,
        full: bool = False,
        items: Collection[str] = (),
        orders: Collection[str] = (),
    ) -> int:
        """Ask for a pass to start now; return its ticket for `wait_for_pass`.

        Call with `writer_lock` held. `full` makes it a full pass, with Work
        Orders due even while they wait to be retried; `items` are
        computed in it even while they wait to be retried. Their failure
        counts stay, so a requested attempt that fails waits longer still.
        `orders` are booked in it with their backoff forgotten: an operator
        asks for them after changing what made them fail.
        """
        if full:
            self._full_pass_requested = True
            if self._full_pass_backoff is not None:
                self._full_pass_backoff = replace(
                    self._full_pass_backoff, retry_at=_DUE_AT_ANY_TIME
                )
            if self._work_orders_backoff is not None:
                self._work_orders_backoff = replace(
                    self._work_orders_backoff, retry_at=_DUE_AT_ANY_TIME
                )
        for code in items:
            backoff = self._backoff.get(code)
            if backoff is not None:
                self._backoff[code] = replace(backoff, retry_at=_DUE_AT_ANY_TIME)
        for order_id in orders:
            self._order_backoff.pop(order_id, None)
        with self._passes:
            self._wake = True
            self._passes.notify_all()
            return self._passes_started + 1

    def wait_for_pass(self, ticket: int, timeout: float) -> PassResult:
        """Wait up to `timeout` seconds for the ticket's pass to end.

        Once it has, the result is that of the newest pass to end, which
        also started after the request.
        """
        with self._passes:
            if not self._passes.wait_for(
                lambda: self._passes_finished >= ticket, timeout
            ):
                return PassResult.NOT_FINISHED
            return self._last_pass_result

    def run(self, stop: threading.Event) -> None:
        interval = self._config.worker.poll_interval.total_seconds()
        while not stop.is_set():
            self.run_pass(self._clock())
            if not stop.is_set():
                self.back_up_if_due(self._clock())
            self._sleep(interval, stop)

    def back_up_if_due(self, now: datetime) -> None:
        """Back up the store if a day has passed since the last backup.

        Called between passes only: the backup reads through the pass's
        connection.
        """
        last = self._last_backup_at
        if last is not None and now - last < BACKUP_INTERVAL:
            return
        failed = self._backup_failed_at
        if failed is not None and now - failed < BACKUP_RETRY_INTERVAL:
            return
        try:
            path = take_backup(self._connection, self._backup_directory, now)
        except (OSError, sqlite3.Error) as error:
            self._backup_failed_at = now
            _log.warning(
                "store backup into %s failed; retrying in %s: %s",
                self._backup_directory,
                BACKUP_RETRY_INTERVAL,
                error,
            )
            return
        self._last_backup_at = now
        self._backup_failed_at = None
        _log.info("store backed up to %s", path)
        try:
            prune_backups(self._backup_directory)
        except OSError as error:
            _log.warning("cannot delete old store backups: %s", error)

    def _sleep(self, seconds: float, stop: threading.Event) -> None:
        """Sleep until `seconds` pass, a pass is requested or `stop` is set."""
        deadline = time.monotonic() + seconds
        with self._passes:
            while not self._wake and not stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                self._passes.wait(min(remaining, STOP_CHECK_SECONDS))

    def run_pass(self, now: datetime) -> None:
        with self.writer_lock:
            with self._passes:
                self._passes_started += 1
                self._wake = False
            result = PassResult.ENDED_EARLY
            try:
                result = self._run_pass(now)
            finally:
                with self._passes:
                    self._passes_finished += 1
                    self._last_pass_result = result
                    self._passes.notify_all()

    def _run_pass(self, now: datetime) -> PassResult:
        """Run a pass; it completed if it counts as `last_pass_at`."""
        result = PassResult.ENDED_EARLY
        connection = self._connection
        dry = dry_run(connection)
        if self._dry_run_before and not dry:
            self._full_pass_requested = True
        self._dry_run_before = dry
        full = (
            self._full_pass_requested
            or self._last_full_pass_at is None
            or now - self._last_full_pass_at >= FULL_PASS_INTERVAL
        ) and (
            self._full_pass_backoff is None or self._full_pass_backoff.retry_at <= now
        )
        self._orders(now, full=full, dry=dry)
        try:
            self._sync(now, full=full, dry=dry)
        except (ShopifyError, ErpNextError) as error:
            _log.warning("pass ended early; dirty items wait: %s", error)
            still_dirty = dirty_items(connection)
            self._back_off([c for c in self._computing if c in still_dirty], now)
            if full:
                self._full_pass_backoff = self._next_backoff(
                    self._full_pass_backoff, now
                )
        else:
            if full:
                self._last_full_pass_at = now
                self._full_pass_requested = False
                self._full_pass_backoff = None
            if self._last_full_pass_at is not None:
                self._last_pass_at = now
                self._last_pass_full = full
                result = PassResult.COMPLETED
        if not dry:
            found = stale_pushes(
                connection,
                now,
                self._config.worker.push_stale_after,
                location_id=self._config.location_id,
            )
            record_check(
                connection,
                ProblemKind.STALE_PUSH,
                [] if found is None else [found],
                now,
            )
        last = self._last_email_check_at
        if last is None or now - last >= EMAIL_CHECK_INTERVAL:
            send_pending(connection, self._erpnext, self._config, now)
            self._last_email_check_at = now
        return result

    def _sync(self, now: datetime, *, full: bool, dry: bool) -> None:
        connection = self._connection
        self._computing = []
        changed = poll_bins(
            connection,
            self._erpnext,
            self._config.warehouse,
            self._seen,
            now,
            coupled=self._pool_items(),
        )
        if not full and self._last_full_pass_at is None:
            return
        if full:
            result = refresh_bindings(connection, self._shopify, self._erpnext, now)
            self._record_binding_problems(result.unbound, now)
            purge_push_history(connection, now)
            purge_order_payloads(connection, now)
        bindings = load_bindings(connection)
        by_item = {b.item_code: b for b in bindings}
        if full:
            self._rebuild_parts_lists(by_item, now)
            # An unbound variant's value is never pushed, so it is not a
            # stale push either.
            drop_unbound_pending(connection)
            mark_dirty(connection, list(by_item), now)
        self._work_orders(now, changed, full=full, dry=dry)

        dirty = dirty_items(connection)
        # An unbound variant's Shopify quantity is left alone.
        unbound = [code for code in dirty if code not in by_item]
        clear_dirty(connection, unbound)
        self._forget_backoff(unbound)
        targets = [
            by_item[code]
            for code in dirty
            if code in by_item and (full or self._due(code, now))
        ]
        if not targets:
            self._watch_pool(bindings, now)
            return

        self._computing = [b.item_code for b in targets]
        match, computed = self._compute(targets, bindings, now)
        record_check(
            connection,
            ProblemKind.UNMIRRORED_ORDER,
            unmirrored_problems(
                match, now, UNMIRRORED_GRACE, held=held_order_ids(connection)
            ),
            now,
        )
        record_check(
            connection,
            ProblemKind.OVERSELL,
            [_oversell(c, match) for c in computed if _is_oversold(c)],
            now,
            checked=None if full else {c.binding.variant_id for c in computed},
        )
        if dry:
            self._save_decisions([(c, DRY_RUN_ACTION) for c in computed], now)
            computed_items = [c.binding.item_code for c in computed]
            clear_dirty(connection, computed_items)
            self._forget_backoff(computed_items)
            return
        self._push(computed, bindings, now)

    def _orders(self, now: datetime, *, full: bool, dry: bool) -> None:
        orders = self._config.orders
        if orders is None:
            return
        settings = order_settings(self._connection)
        if settings.mode is OrderMode.OFF:
            return
        last = self._last_order_poll_at
        interval = orders.poll_interval
        poll_failed = False
        if interval is None or last is None or now - last >= interval:
            self._last_order_poll_at = now
            try:
                poll_orders(
                    self._connection,
                    self._shopify,
                    self._erpnext,
                    self._config,
                    settings,
                    now,
                )
            except (ShopifyError, ErpNextError) as error:
                _log.warning("order intake ended early: %s", error)
                poll_failed = True
        # Reconciliation would wait out the same outage under the writer lock.
        if full and not poll_failed:
            reconcile_orders(
                self._connection,
                self._shopify,
                self._erpnext,
                self._config,
                settings,
                now,
            )
        # Bindings stored before a restart may predate SKU changes.
        if self._last_full_pass_at is not None:
            self._book_orders(settings, now, dry=dry)
            if settings.mode is OrderMode.ON:
                close_finished_orders(self._connection, self._erpnext, now)

    def _book_orders(
        self, settings: OrderSettings, now: datetime, *, dry: bool
    ) -> None:
        if self._time_zone is None:
            try:
                self._time_zone = ZoneInfo(self._erpnext.system_time_zone())
            except ErpNextError as error:
                _log.warning("order booking waits: %s", error)
                return
            except ZoneInfoNotFoundError as error:
                _log.warning("order booking waits: unknown ERPNext time zone %s", error)
                return
        builds: BookBuilds | None = None
        if settings.mode is OrderMode.ON and settings.work_orders_since is not None:
            builds = partial(
                book_builds,
                self._connection,
                self._erpnext,
                warehouse=self._config.warehouse,
                now=now,
                dry_run=dry,
            )
        result = book_orders(
            self._connection,
            self._erpnext,
            self._config,
            settings,
            now,
            self._time_zone,
            lambda order_id: self._order_due(order_id, now),
            self._order_unanswered,
            builds,
        )
        for order_id in result.failed:
            self._order_backoff[order_id] = self._next_backoff(
                self._order_backoff.get(order_id), now
            )
        for order_id in result.unsettled:
            previous = self._order_backoff.get(order_id)
            self._order_backoff[order_id] = replace(
                self._next_backoff(previous, now),
                unanswered=self._order_unanswered(order_id) + 1,
            )
        for order_id in result.progressed:
            self._order_backoff.pop(order_id, None)

    def _work_orders(
        self, now: datetime, changed: Collection[str], *, full: bool, dry: bool
    ) -> None:
        """Make Work Orders after a Bin change of a build-to-order Item in
        `changed`, in a full pass, after the switch went on, after an attempt
        that stopped at the per-pass cap, or when a retry is due."""
        orders = self._config.orders
        if orders is None or not self._parts_lists:
            return
        settings = order_settings(self._connection)
        if settings.mode is not OrderMode.ON or settings.work_orders_since is None:
            return
        since = settings.work_orders_since
        if self._work_orders_halted == since:
            return
        self._work_orders_halted = None
        switched = since != self._work_orders_seen
        backoff = self._work_orders_backoff
        if backoff is not None:
            due = switched or backoff.retry_at <= now
        else:
            due = (
                full
                or switched
                or self._work_orders_capped
                or not set(self._parts_lists).isdisjoint(changed)
            )
        if not due:
            return
        self._work_orders_seen = since
        boms = self.work_order_boms
        try:
            plan, found = plan_from_erpnext(
                self._connection, self._erpnext, boms, self._config.warehouse
            )
            attempt = make_work_orders(
                self._connection,
                self._erpnext,
                plan,
                found,
                boms,
                company=orders.company,
                warehouse=self._config.warehouse,
                now=now,
                dry_run=dry,
                unanswered=self._work_orders_unanswered,
            )
        except ErpNextError as error:
            _log.warning("Work Orders wait for a later pass: %s", error)
            self._work_orders_backoff = self._next_backoff(backoff, now)
            return
        if attempt.end is AttemptEnd.HALTED:
            self._work_orders_halted = since
        self._work_orders_capped = attempt.end is AttemptEnd.CAPPED
        planned = {p.line.line for p in plan.lines} - attempt.answered
        unanswered = {
            line: count
            for line, count in self._work_orders_unanswered.items()
            if line in planned
        }
        for line in attempt.unanswered:
            unanswered[line] = unanswered.get(line, 0) + 1
        self._work_orders_unanswered = unanswered
        self._work_orders_backoff = (
            self._next_backoff(backoff, now)
            if attempt.end is AttemptEnd.UNSETTLED
            else None
        )
        for code, units in plan.unassigned.items():
            _log.info(
                "%s: no Shopify order line can take %s units of demand;"
                " no Work Order is made for them",
                code,
                units,
            )

    def _rebuild_parts_lists(self, bound: Collection[str], now: datetime) -> None:
        """Read the parts list of each bound Item marked build-to-order."""
        kind = ProblemKind.BUILD_TO_ORDER_UNUSABLE
        flagged = sorted(fetch_build_to_order_items(self._erpnext) & set(bound))
        lists: dict[str, PartsList] = {}
        found: list[Problem] = []
        for code in flagged:
            try:
                lists[code] = fetch_parts_list(self._erpnext, code)
            except PartsListUnusable as unusable:
                found.append(Problem(kind, code, {"Reason": unusable.reason}))
            except ErpNextError as error:
                # An outage ends the pass with every last list kept.
                if _is_outage(error):
                    raise
                reason = f"The connector cannot read its parts list: {error}"
                found.append(Problem(kind, code, {"Reason": reason}))
        for code, cycle in in_cycles({c: pl.parts for c, pl in lists.items()}).items():
            del lists[code]
            reason = f"The BOMs of {', '.join(cycle)} use each other as parts"
            found.append(Problem(kind, code, {"Reason": reason}))
        self._parts_lists = lists
        record_check(self._connection, kind, found, now)

    def _pool_items(self) -> set[str]:
        """The build-to-order Items with a parts list and their parts."""
        parts = {p.item_code for pl in self._parts_lists.values() for p in pl.parts}
        return set(self._parts_lists) | parts

    def _order_due(self, order_id: str, now: datetime) -> bool:
        backoff = self._order_backoff.get(order_id)
        return backoff is None or backoff.retry_at <= now

    def _order_unanswered(self, order_id: str) -> int:
        backoff = self._order_backoff.get(order_id)
        return 0 if backoff is None else backoff.unanswered

    def _due(self, item_code: str, now: datetime) -> bool:
        backoff = self._backoff.get(item_code)
        return backoff is None or backoff.retry_at <= now

    def _forget_backoff(self, item_codes: Sequence[str]) -> None:
        for code in item_codes:
            self._backoff.pop(code, None)

    def _back_off(self, item_codes: Sequence[str], now: datetime) -> None:
        for code in item_codes:
            self._backoff[code] = self._next_backoff(self._backoff.get(code), now)

    def _next_backoff(self, previous: _Backoff | None, now: datetime) -> _Backoff:
        failures = 1 if previous is None else previous.failures + 1
        poll = self._config.worker.poll_interval
        factor = 2 ** (failures - 1)
        # Compared as numbers: an uncapped wait overflows timedelta after ~45 failures.
        capped = factor >= MAX_RETRY_BACKOFF / poll
        wait = MAX_RETRY_BACKOFF if capped else poll * factor
        return _Backoff(failures, now + wait)

    def _compute(
        self, targets: Sequence[Binding], bindings: Sequence[Binding], now: datetime
    ) -> tuple[OrderMatch, list[_Computed]]:
        """Compute the targets; skip those whose inventory item Shopify lost."""
        # Levels first: a sale after this read moves the level, so the
        # compare-and-set push fails as stale and is recomputed, instead of
        # putting the sold unit back on sale. Orders before Bins: a Sales
        # Order made between those reads subtracts its units twice for one
        # pass instead of giving them back.
        levels = fetch_levels(
            self._shopify,
            [b.inventory_item_id for b in targets],
            self._config.location_id,
        )
        match, by_item = self._read_orders(bindings, now)
        unmirrored = match.unmirrored_by_variant
        codes = [b.item_code for b in targets]
        pool = self._pool_items()
        pooled: dict[str, Sellable] = {}
        if pool.isdisjoint(codes):
            bins = fetch_bins(self._erpnext, codes, self._config.warehouse)
        else:
            # Demand before Bins, as orders before Bins above.
            demand = fetch_open_demand(
                self._connection,
                self._erpnext,
                list(self._parts_lists),
                self._config.warehouse,
            )
            bins = fetch_bins(
                self._erpnext,
                list(dict.fromkeys([*codes, *sorted(pool)])),
                self._config.warehouse,
            )
            parts = {code: pl.parts for code, pl in self._parts_lists.items()}
            pooled = compute_build_to_order(parts, bins, demand, by_item)
        self._watch_pool_unmirrored(pool, by_item, bindings, codes, now)
        last_pushed = last_pushed_values(self._connection)
        computed: list[_Computed] = []
        missing: list[tuple[Binding, Decision]] = []
        for b in targets:
            sellable = pooled.get(b.item_code) or compute_sellable(
                bins[b.item_code], unmirrored.get(b.variant_id, 0)
            )
            level = levels.get(b.inventory_item_id)
            if level is None:
                decision = Decision(
                    item_code=b.item_code,
                    explanation=sellable.explanation(),
                    shopify_available=None,
                    last_pushed=last_pushed.get(b.variant_id),
                    action=MISSING_ACTION,
                    note=None,
                )
                missing.append((b, decision))
            else:
                computed.append(
                    _Computed(b, sellable, level, last_pushed.get(b.variant_id))
                )
        self._skip_missing(missing, now)
        return match, computed

    def _read_orders(
        self, bindings: Sequence[Binding], now: datetime
    ) -> tuple[OrderMatch, dict[str, int]]:
        """Match the open Shopify orders with their Sales Order lines; return
        the match and the unmirrored units per bound item code."""
        # Set before reading, so a failing read waits out the pool watch too.
        self._orders_read_at = now
        orders = fetch_open_orders(self._shopify)
        so_lines = fetch_sales_order_lines(
            self._erpnext,
            [order.order_id for order in orders],
            self._config.warehouse,
        )
        match = match_orders(
            orders, so_lines, {b.variant_id: b.item_code for b in bindings}
        )
        unmirrored = match.unmirrored_by_variant
        by_item = {
            b.item_code: unmirrored[b.variant_id]
            for b in bindings
            if b.variant_id in unmirrored
        }
        return match, by_item

    def _watch_pool(self, bindings: Sequence[Binding], now: datetime) -> None:
        """Read the open orders for the pool's sake if no pass has for
        `POOL_WATCH_INTERVAL`: an unmirrored order moves no Bin."""
        pool = self._pool_items()
        last = self._orders_read_at
        if not pool or (last is not None and now - last < POOL_WATCH_INTERVAL):
            return
        _, unmirrored = self._read_orders(bindings, now)
        self._watch_pool_unmirrored(pool, unmirrored, bindings, (), now)

    def _watch_pool_unmirrored(
        self,
        pool: Collection[str],
        unmirrored: Mapping[str, int],
        bindings: Sequence[Binding],
        computing: Collection[str],
        now: datetime,
    ) -> None:
        """Mark the pool's bound Items dirty if the unmirrored units of one
        of them changed since they were last read: an order lowers only its
        own variant in Shopify, while it takes from every Item's pool."""
        current = {code: unmirrored.get(code, 0) for code in pool}
        previous, self._pool_unmirrored = self._pool_unmirrored, current
        if previous is None or previous == current:
            return
        bound = {b.item_code for b in bindings}
        waiting = [c for c in sorted(pool) if c in bound and c not in computing]
        mark_dirty(self._connection, waiting, now)

    def _skip_missing(
        self, missing: Sequence[tuple[Binding, Decision]], now: datetime
    ) -> None:
        if not missing:
            return
        save_decisions(self._connection, [(b.variant_id, d) for b, d in missing], now)
        codes = [b.item_code for b, _ in missing]
        record_failed_attempt(self._connection, codes)
        self._back_off(codes, now)
        # Most likely the variant was deleted; a full pass unbinds or rebinds it.
        self._full_pass_requested = True

    def _push(
        self,
        computed: Sequence[_Computed],
        bindings: Sequence[Binding],
        now: datetime,
    ) -> None:
        stale = self._push_round(computed, now, retry_stale=True)
        if stale:
            _, recomputed = self._compute(stale, bindings, now)
            self._push_round(recomputed, now, retry_stale=False)

    def _push_round(
        self, computed: Sequence[_Computed], now: datetime, *, retry_stale: bool
    ) -> list[Binding]:
        """Push and record the outcomes; return the stale ones to retry, if asked.

        A stale variant not retried, or a held one, stays dirty for the next
        pass.
        """
        held = [c for c in computed if self._hold(c, now)]
        self._save_decisions([(c, HELD_ACTION) for c in held], now)
        computed = [c for c in computed if c not in held]
        result = push(
            self._connection,
            self._shopify,
            self._config.location_id,
            [c.target() for c in computed],
            now,
        )
        outcomes = result.outcomes
        retry = [
            c
            for c in computed
            if retry_stale and outcomes[c.binding.variant_id] is PushOutcome.STALE
        ]
        done = [c for c in computed if c not in retry]
        decisions: list[tuple[_Computed, str]] = []
        for c in done:
            outcome = outcomes[c.binding.variant_id]
            action = _ACTIONS[outcome]
            if outcome is PushOutcome.FAILED:
                action = f"{action}: {result.codes[c.binding.variant_id]}"
            decisions.append((c, action))
        self._save_decisions(decisions, now)
        settled = [
            c.binding.item_code
            for c in done
            if outcomes[c.binding.variant_id] in _SETTLED
        ]
        failed = [
            c.binding.item_code for c in done if c.binding.item_code not in settled
        ]
        clear_dirty(self._connection, settled)
        self._forget_backoff(settled)
        for c in done:
            if c.binding.item_code in settled:
                self._held_since.pop(c.binding.variant_id, None)
        record_failed_attempt(self._connection, failed)
        self._back_off(failed, now)
        return [c.binding for c in retry]

    def _hold(self, computed: _Computed, now: datetime) -> bool:
        """Whether to hold a push that would raise a level a sale may have lowered.

        A level below the last pushed value can hold a sale whose order the
        orders search does not return yet; pushing would put the sold unit
        back on sale. After the hold the push goes ahead, so a hand edit is
        still overwritten.
        """
        variant = computed.binding.variant_id
        level = computed.level.available
        last = computed.last_pushed
        if (
            level is None
            or last is None
            or level >= last
            or computed.sellable.sellable <= level
        ):
            self._held_since.pop(variant, None)
            return False
        since = self._held_since.setdefault(variant, now)
        return now - since < SALE_SETTLE_HOLD

    def _record_binding_problems(
        self, unbound: Sequence[UnboundVariant], now: datetime
    ) -> None:
        found: dict[ProblemKind, list[Problem]] = {
            kind: [] for kind in _BINDING_PROBLEM_KINDS.values()
        }
        for variant in unbound:
            kind = _BINDING_PROBLEM_KINDS[variant.kind]
            found[kind].append(
                Problem(kind, variant.variant_id, _binding_details(variant))
            )
        for kind, problems in found.items():
            record_check(self._connection, kind, problems, now)

    def _save_decisions(
        self, decisions: Sequence[tuple[_Computed, str]], now: datetime
    ) -> None:
        save_decisions(
            self._connection,
            [(c.binding.variant_id, c.decision(action)) for c, action in decisions],
            now,
        )


def _is_outage(error: ErpNextError) -> bool:
    """Whether ERPNext could not answer, rather than refused the request."""
    if isinstance(error, ErpNextTransportError):
        return True
    return (
        isinstance(error, ErpNextHTTPError)
        and error.status >= HTTPStatus.INTERNAL_SERVER_ERROR
    )


def _is_oversold(computed: _Computed) -> bool:
    # A CONTINUE variant sells past stock by design: backorders, no problem.
    # Any other policy counts as DENY, so an unknown one never hides an
    # oversell.
    return computed.sellable.shortfall > 0 and computed.level.policy != CONTINUE_SELLING


def _oversell(computed: _Computed, match: OrderMatch) -> Problem:
    variant = computed.binding.variant_id
    policy = computed.level.policy
    orders = match.newest_orders_with(variant)[:NEWEST_ORDERS_SHOWN]
    # The shortfall and orders move with every order and fulfilment: context,
    # so a standing oversell is not emailed again for each.
    return Problem(
        ProblemKind.OVERSELL,
        variant,
        {
            "Item": computed.binding.item_code,
            "Shopify inventory policy": _POLICY_TEXTS.get(policy, policy),
        },
        context={
            "Short by": str(computed.sellable.shortfall),
            "Newest Shopify orders": ", ".join(orders) or "none open",
        },
    )


def _binding_details(variant: UnboundVariant) -> dict[str, str]:
    details = {
        SKU_DETAIL: variant.sku or NO_SKU,
        "Reason": _BINDING_REASONS[variant.kind],
    }
    if variant.kind is not UnboundKind.SKU_CHANGED:
        return details | _related_details(variant)
    details["Bound item"] = variant.item_codes[0]
    blocker = variant.accepted_unbound
    if blocker is not None:
        reason = _BINDING_REASONS[blocker.kind]
        details["Accepted SKU"] = f"Does not bind yet: {reason}"
        details |= _related_details(blocker)
    return details


def _related_details(variant: UnboundVariant) -> dict[str, str]:
    """The Items and variants that keep `variant` from binding."""
    details: dict[str, str] = {}
    if variant.kind is UnboundKind.NEAR_MATCH:
        details["Similar item codes"] = ", ".join(variant.item_codes)
    elif variant.item_codes:
        details["Item"] = variant.item_codes[0]
    if variant.other_variant_ids:
        details["Other variants"] = ", ".join(variant.other_variant_ids)
    return details
