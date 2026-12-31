"""The operator API and metrics, served over HTTP from a thread of the connector.

Every request carries a bearer token. Operator endpoints take only the
operator tokens and name the operator by the token that matched; operator
requests must also name the environment they expect in `ENVIRONMENT_HEADER`,
so a token copied into the wrong setup cannot act on this one. Every JSON
response names the connector's environment. `/metrics` takes only the
metrics token and answers in the Prometheus text format, for vmagent.

Each request opens its own store connection: sqlite3 connections are bound
to the thread that made them, and the store's WAL mode lets them read while
the worker writes. Worker state is read through the worker's public
properties only.

Mutations are POST requests with a JSON object body. Each runs in one store
transaction with its audit row; an answer of 400 or above rolls the
transaction back, so a refused mutation leaves nothing behind. A mutation of
what a pass works on first takes the worker's writer lock, waiting at most
`writer_lock_timeout` for a running pass. Dry-run does not: a pass reads it
once at its start, so a change takes effect from the next pass and can be
made while ERPNext or Shopify is slow.
`push`, `rerun` and `order/rerun` then release the lock and wait at most
`pass_wait_timeout` for the pass they asked for, and name how it went in
`pass`: "completed", "ended early" (it did not do the work asked; the log
says why) or "not finished". A pass not finished in time still answers 200:
the request stands and the worker runs it.
`order/accept` reads ERPNext itself, through the worker's client: under the
writer lock no pass uses it. It reads before opening its transaction, so
SQLite's write lock is not held while ERPNext answers, and starts no read
after `accept_read_deadline`. `refund-booking` reads the refund items from
ERPNext the same way before switching refund booking on, in one read, and
switches nothing when that read ends past the deadline. `work-orders` asks
ERPNext the same way, starting no read after the deadline, whether the
connector may create and submit Work Orders and Stock Entries and the company
has an operating cost account before switching Work Orders on.
`work-orders/preview` reads ERPNext within the same deadline, without the
writer lock, and writes nothing: a preview taken while a pass makes Work
Orders can be a pass behind.

Request logs go through `logging` and never include headers, so a token is
never logged.
"""

import hmac
import json
import logging
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Mapping, Sequence
from contextlib import closing
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import Enum
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import BaseServer
from typing import Protocol, TypeVar
from urllib.parse import parse_qsl, urlsplit

from shopify_erpnext_connector.bindings import (
    accept_sku_change,
    bound_item_code,
    is_empty_sku,
    load_bindings,
    load_sku_change,
    load_sku_changes,
)
from shopify_erpnext_connector.config import Config
from shopify_erpnext_connector.decisions import (
    DatedDecision,
    comparison_report,
    load_dated_decision,
)
from shopify_erpnext_connector.erpnext import ErpNextClient, ErpNextError
from shopify_erpnext_connector.intake import (
    Classification,
    EventStatus,
    StoredOrder,
    event_key,
    order_events,
    order_record,
    stored_order,
)
from shopify_erpnext_connector.order_actions import (
    LedgerEvent,
    accept_order,
    find_order,
    ledger,
    order_documents,
    order_problems,
    rerun_order,
    sales_invoice,
    skip_event,
    switch_refund_booking_off,
)
from shopify_erpnext_connector.order_checks import (
    OrderSetupError,
    check_refund_setup,
    check_work_order_setup,
)
from shopify_erpnext_connector.order_report import order_report
from shopify_erpnext_connector.poller import dirty_items, insert_dirty
from shopify_erpnext_connector.problems import (
    NOTICE_KINDS,
    ProblemKind,
    StoredProblem,
    count_open_problems,
    count_unsent_emails,
    email_due_at,
    email_waits,
    get_problem,
    open_problems,
    parse_problem_key,
    problem_key,
    resolve_kind,
)
from shopify_erpnext_connector.push import recent_pushes, unpushed_since
from shopify_erpnext_connector.reconcile import (
    AcceptRefused,
    ReadDeadlinePassed,
    StandingDocument,
    acceptance_detail,
    standing_documents,
)
from shopify_erpnext_connector.retry import READ_TIMEOUT_SECONDS
from shopify_erpnext_connector.store import (
    OrderMode,
    dry_run,
    order_messages,
    order_settings,
    set_dry_run,
    set_order_mode,
    set_refund_booking,
    set_work_orders,
    utc_timestamp,
)
from shopify_erpnext_connector.work_orders import plan_from_erpnext
from shopify_erpnext_connector.worker import (
    BINDING_PROBLEM_KINDS,
    NO_SKU,
    SKU_DETAIL,
    PassResult,
)

ENVIRONMENT_HEADER = "X-Connector-Environment"
JSON_CONTENT_TYPE = "application/json"
METRICS_CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
# No completed pass for this long, counted from start before the first one,
# reports the pass as stale.
PASS_STALE_AFTER = timedelta(minutes=5)

# The newest push attempts `record` shows.
RECORD_PUSH_HISTORY = 10

# How often the serving loop checks for `close`, so stopping takes at most this.
SHUTDOWN_POLL_SECONDS = 0.1
# A client that sends nothing for this long is disconnected, so a stalled
# connection cannot hold a handler thread for good.
REQUEST_TIMEOUT_SECONDS = 30.0
# How long a mutation waits for a running pass to release the writer lock. A
# pass holds it across upstream calls; this outlasts one attempt's read
# timeout, with room for the connect, but not a retried call or a whole slow
# pass, after which the mutation answers 503 and the operator retries.
WRITER_LOCK_MARGIN_SECONDS = 30.0
WRITER_LOCK_TIMEOUT_SECONDS = READ_TIMEOUT_SECONDS + WRITER_LOCK_MARGIN_SECONDS
# How long `push` and `rerun` wait for the pass they asked for to end. A full
# pass reads every Item and variant.
PASS_WAIT_TIMEOUT_SECONDS = 120.0
# How long `order/accept`, `refund-booking` and `work-orders` read ERPNext
# for, holding the writer lock; past it, they answer 503 and change nothing.
# An order needs a few reads, each well under a second normally; a read
# started before the deadline may still take retry's `CALL_WORST_CASE_SECONDS`.
ACCEPT_READ_DEADLINE_SECONDS = 60.0
# Request bodies hold a few identifiers; anything larger is refused unread.
MAX_BODY_BYTES = 64 * 1024

# Audit log action names; stable, so the log can be searched by them.
DRY_RUN_ACTION = "dry-run"
ACCEPT_SKU_CHANGE_ACTION = "accept-sku-change"
PUSH_ACTION = "push"
RERUN_ACTION = "rerun"
ORDER_RERUN_ACTION = "order-rerun"
ORDER_SKIP_ACTION = "order-skip"
ORDER_ACCEPT_ACTION = "order-accept"
ORDER_MODE_ACTION = "order-mode"
REFUND_BOOKING_ACTION = "refund-booking"
WORK_ORDERS_ACTION = "work-orders"
# How a refusal names what a switch needs.
_REFUND_BOOKING = "refund booking needs"
_WORK_ORDERS = "Work Orders need"

_BEARER_SCHEME = "bearer"

_log = logging.getLogger(__name__)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class WorkerState(Protocol):
    @property
    def last_pass_at(self) -> datetime | None: ...

    @property
    def last_pass_full(self) -> bool: ...

    @property
    def last_full_pass_at(self) -> datetime | None: ...

    @property
    def last_backup_at(self) -> datetime | None: ...

    @property
    def work_order_boms(self) -> Mapping[str, str]: ...

    @property
    def writer_lock(self) -> threading.Lock: ...

    def request_pass(
        self,
        *,
        full: bool = False,
        items: Collection[str] = (),
        orders: Collection[str] = (),
    ) -> int: ...

    def wait_for_pass(self, ticket: int, timeout: float) -> PassResult: ...


def audit(
    connection: sqlite3.Connection,
    operator: str,
    action: str,
    detail: str | None,
    now: datetime,
) -> None:
    """Record an operator's mutation in the audit log."""
    connection.execute(
        "INSERT INTO audit_log (recorded_at, operator, action, detail)"
        " VALUES (?, ?, ?, ?)",
        (utc_timestamp(now), operator, action, detail),
    )


class _Access(Enum):
    OPERATOR = "operator"
    METRICS = "metrics"


@dataclass(frozen=True)
class _Gauge:
    """A gauge's values by label set, such as `{kind="oversell"}`; "" for none."""

    name: str
    help: str
    samples: Mapping[str, float]

    def render(self) -> str:
        lines = [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} gauge"]
        for labels, value in self.samples.items():
            lines.append(f"{self.name}{labels} {value}")
        return "\n".join(lines)


@dataclass(frozen=True)
class _Response:
    status: HTTPStatus
    body: bytes
    content_type: str = JSON_CONTENT_TYPE
    headers: Mapping[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class _Waiting:
    """A mutation that waits for the pass it asked for, then answers.

    `answer` is called with how the pass went, in a read transaction begun
    after the wait.
    """

    ticket: int
    answer: Callable[[PassResult], _Response]


@dataclass(frozen=True)
class _Request:
    connection: sqlite3.Connection
    operator: str | None
    query: Mapping[str, str]
    body: Mapping[str, object] = field(default_factory=dict)


_Result = TypeVar("_Result", bound=_Response | _Waiting)


@dataclass(frozen=True)
class _Route:
    method: str
    access: _Access
    handle: Callable[["ApiServer", _Request], _Response]
    # Whether a mutation waits for the worker's writer lock.
    writer_lock: bool = True
    # Whether the mutation runs in one transaction; one that reads upstream
    # under the writer lock first opens its own with `_transact` after.
    transaction: bool = True


@dataclass(frozen=True)
class _WaitingRoute:
    """A mutation that asks for a pass and waits for it; it takes the writer lock."""

    method: str
    access: _Access
    handle: Callable[["ApiServer", _Request], _Response | _Waiting]


class ApiServer:
    """The API on `config.api.port` of every interface, run by `start`."""

    def __init__(
        self,
        config: Config,
        worker: WorkerState,
        erpnext: ErpNextClient,
        *,
        clock: Callable[[], datetime] = _utc_now,
        request_timeout: float = REQUEST_TIMEOUT_SECONDS,
        writer_lock_timeout: float = WRITER_LOCK_TIMEOUT_SECONDS,
        pass_wait_timeout: float = PASS_WAIT_TIMEOUT_SECONDS,
        accept_read_deadline: float = ACCEPT_READ_DEADLINE_SECONDS,
    ) -> None:
        self.request_timeout = request_timeout
        self.writer_lock_timeout = writer_lock_timeout
        self.pass_wait_timeout = pass_wait_timeout
        self.accept_read_deadline = accept_read_deadline
        self._config = config
        self._worker = worker
        self._erpnext = erpnext
        self._clock = clock
        self._started_at = clock()
        self._http = ThreadingHTTPServer(("", config.api.port), partial(_Handler, self))
        self._thread = threading.Thread(
            target=self._http.serve_forever,
            args=(SHUTDOWN_POLL_SECONDS,),
            name="api",
            daemon=True,
        )

    @property
    def port(self) -> int:
        return self._http.server_port

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        if self._thread.is_alive():
            self._http.shutdown()
            self._thread.join()
        self._http.server_close()

    def json(self, status: HTTPStatus, body: Mapping[str, object]) -> _Response:
        document = {"environment": self._config.environment} | dict(body)
        return _Response(status, json.dumps(document).encode())

    def error(self, status: HTTPStatus, message: str) -> _Response:
        return self.json(status, {"error": message})

    def operator(self, authorization: str | None) -> str | None:
        """The name of the operator whose token was presented, if any."""
        presented = _bearer_token(authorization)
        if presented is None:
            return None
        matched = None
        # Every token is compared, so the time taken does not tell which matched.
        for name, token in self._config.secrets.operator_tokens.items():
            if hmac.compare_digest(presented, token.reveal().encode()):
                matched = name
        return matched

    def is_metrics_token(self, authorization: str | None) -> bool:
        presented = _bearer_token(authorization)
        return presented is not None and hmac.compare_digest(
            presented, self._config.secrets.metrics_token.reveal().encode()
        )

    def wrong_environment(self, requested: str | None) -> str | None:
        """Why a request for `requested` is refused, or None if it is not."""
        serving = self._config.environment
        if requested is None:
            return (
                f"the request names no environment in {ENVIRONMENT_HEADER}; "
                f"this connector serves {serving}"
            )
        if requested != serving:
            return f"this connector serves {serving}, not {requested}"
        return None

    def mutate(self, route: _Route, request: _Request) -> _Response:
        """Run a mutation in one transaction, under the writer lock if it takes it."""
        if not route.writer_lock:
            return self._transact(route.handle, request)
        return self._locked(route.handle, request, transaction=route.transaction)

    def mutate_and_wait(self, route: _WaitingRoute, request: _Request) -> _Response:
        """Run a mutation as `mutate` does, then wait for the pass it asked for.

        The wait comes after the lock is released, since the pass needs it.
        """
        result = self._locked(route.handle, request)
        if isinstance(result, _Response):
            return result
        outcome = self._worker.wait_for_pass(result.ticket, self.pass_wait_timeout)
        connection = request.connection
        connection.execute("BEGIN")
        try:
            return result.answer(outcome)
        finally:
            connection.rollback()

    def _locked(
        self,
        handle: Callable[["ApiServer", _Request], _Result],
        request: _Request,
        *,
        transaction: bool = True,
    ) -> _Result | _Response:
        lock = self._worker.writer_lock
        if not lock.acquire(timeout=self.writer_lock_timeout):
            return self.error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "a pass is running; retry the command in a moment",
            )
        try:
            if transaction:
                return self._transact(handle, request)
            return handle(self, request)
        finally:
            lock.release()

    def _transact(
        self, handle: Callable[["ApiServer", _Request], _Result], request: _Request
    ) -> _Result:
        connection = request.connection
        # IMMEDIATE: what the handler reads cannot change before it writes.
        connection.execute("BEGIN IMMEDIATE")
        try:
            result = handle(self, request)
        except BaseException:
            # SQLite may have rolled back on its own, as after a disk-full error.
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        refused = (
            isinstance(result, _Response) and result.status >= HTTPStatus.BAD_REQUEST
        )
        connection.execute("ROLLBACK" if refused else "COMMIT")
        return result

    def connect(self) -> sqlite3.Connection:
        # mode=rw: a missing store is an error, not a new empty database.
        uri = self._config.store_path.resolve().as_uri() + "?mode=rw"
        return sqlite3.connect(uri, uri=True, isolation_level=None)

    def status(self, request: _Request) -> _Response:
        connection = request.connection
        last_pass_at = self._worker.last_pass_at
        last_full_pass_at = self._worker.last_full_pass_at
        return self.json(
            HTTPStatus.OK,
            {
                "dry_run": dry_run(connection),
                "last_pass_at": (
                    None if last_pass_at is None else utc_timestamp(last_pass_at)
                ),
                "last_pass_full": self._worker.last_pass_full,
                "last_full_pass_at": (
                    None
                    if last_full_pass_at is None
                    else utc_timestamp(last_full_pass_at)
                ),
                "push_lag_seconds": self._push_lag(connection),
                "order_mode": order_settings(connection).mode,
                "refund_booking_since": _optional_timestamp(
                    order_settings(connection).refund_booking_since
                ),
                "work_orders_since": _optional_timestamp(
                    order_settings(connection).work_orders_since
                ),
                "open_problems": sum(count_open_problems(connection).values()),
                "unsent_emails": self._unsent_emails(connection),
            },
        )

    def problems(self, request: _Request) -> _Response:
        problems = open_problems(request.connection)
        return self.json(
            HTTPStatus.OK, {"problems": [self.problem_json(p) for p in problems]}
        )

    def problem(self, request: _Request) -> _Response:
        key = request.query.get("key")
        if key is None:
            return self.error(HTTPStatus.BAD_REQUEST, "the key parameter is required")
        parsed = parse_problem_key(key)
        stored = None if parsed is None else get_problem(request.connection, *parsed)
        if stored is None:
            return self.error(HTTPStatus.NOT_FOUND, f"no problem {key}")
        return self.json(HTTPStatus.OK, {"problem": self.problem_json(stored)})

    def bindings(self, request: _Request) -> _Response:
        problems = open_problems(request.connection)

        def of_kind(kind: ProblemKind) -> list[dict[str, object]]:
            return [self.problem_json(p) for p in problems if p.kind is kind]

        new_skus = {
            p.subject: p.details.get(SKU_DETAIL)
            for p in problems
            if p.kind is ProblemKind.CHANGED_SKU
        }
        return self.json(
            HTTPStatus.OK,
            {
                "unbound": of_kind(ProblemKind.UNBOUND_SKU),
                "ambiguous": of_kind(ProblemKind.AMBIGUOUS_SKU),
                "sku_changes": [
                    {
                        "variant_id": change.variant_id,
                        "bound_item_code": change.bound_item_code,
                        "sku": new_skus.get(change.variant_id),
                        "accepted_sku": change.accepted_sku,
                        "detected_at": change.detected_at,
                    }
                    for change in load_sku_changes(request.connection)
                ],
            },
        )

    def record(self, request: _Request) -> _Response:
        variant_id = request.query.get("variant")
        if variant_id is None:
            return self.error(
                HTTPStatus.BAD_REQUEST, "the variant parameter is required"
            )
        connection = request.connection
        item_code = bound_item_code(connection, variant_id)
        binding_problem = _binding_problem(connection, variant_id)
        decision = load_dated_decision(connection, variant_id)
        history = recent_pushes(connection, variant_id, RECORD_PUSH_HISTORY)
        sku_change = load_sku_change(connection, variant_id)
        known = item_code or binding_problem or decision or history or sku_change
        if not known:
            return self.error(
                HTTPStatus.NOT_FOUND, f"no record of variant {variant_id}"
            )
        return self.json(
            HTTPStatus.OK,
            {
                "variant_id": variant_id,
                "bound_item_code": item_code,
                "binding_problem": (
                    None
                    if binding_problem is None
                    else self.problem_json(binding_problem)
                ),
                "decision": _decision_json(decision),
                "sku_change": (
                    None
                    if sku_change is None
                    else {
                        "bound_item_code": sku_change.bound_item_code,
                        "detected_at": sku_change.detected_at,
                    }
                ),
                "push_history": [asdict(attempt) for attempt in history],
            },
        )

    def report(self, request: _Request) -> _Response:
        rows = comparison_report(request.connection)
        return self.json(HTTPStatus.OK, {"rows": [asdict(row) for row in rows]})

    def order_report(self, request: _Request) -> _Response:
        return self.json(HTTPStatus.OK, asdict(order_report(request.connection)))

    def set_dry_run(self, request: _Request) -> _Response:
        on = request.body.get("on")
        if not isinstance(on, bool):
            return self.error(
                HTTPStatus.BAD_REQUEST, "the body needs 'on' as true or false"
            )
        connection = request.connection
        was = dry_run(connection)
        if on != was:
            set_dry_run(connection, on)
            self.audit_mutation(request, DRY_RUN_ACTION, {"old": was, "new": on})
        return self.json(HTTPStatus.OK, {"dry_run": on, "changed": on != was})

    def accept_sku_change(self, request: _Request) -> _Response:
        variant_id = request.body.get("variant")
        if not isinstance(variant_id, str) or not variant_id:
            return self.error(
                HTTPStatus.BAD_REQUEST, "the body needs 'variant' as a variant GID"
            )
        given_sku = request.body.get("sku")
        if not isinstance(given_sku, str) or not given_sku:
            return self.error(
                HTTPStatus.BAD_REQUEST,
                "the body needs 'sku' as the SKU that `bindings` shows",
            )
        connection = request.connection
        change = load_sku_change(connection, variant_id)
        if change is None:
            return self.error(
                HTTPStatus.NOT_FOUND, f"variant {variant_id} has no held SKU change"
            )
        problem = get_problem(connection, ProblemKind.CHANGED_SKU, variant_id)
        sku = (
            None
            if problem is None or problem.resolved_at is not None
            else problem.details.get(SKU_DETAIL)
        )
        if sku is None:
            return self.error(
                HTTPStatus.CONFLICT,
                f"variant {variant_id} has no changed-SKU problem recorded;"
                " retry after the next full pass",
            )
        if sku == NO_SKU or is_empty_sku(sku):
            return self.error(
                HTTPStatus.CONFLICT,
                f"variant {variant_id} has no SKU in Shopify;"
                " there is nothing to accept",
            )
        if sku != given_sku:
            return self.error(
                HTTPStatus.CONFLICT,
                f"variant {variant_id} now has SKU {sku}, not {given_sku};"
                " check `bindings` again",
            )
        accept_sku_change(connection, variant_id, sku)
        detail = {
            "variant_id": variant_id,
            "bound_item_code": change.bound_item_code,
            "accepted_sku": sku,
        }
        self.audit_mutation(request, ACCEPT_SKU_CHANGE_ACTION, detail)
        self._worker.request_pass(full=True)
        return self.json(HTTPStatus.OK, detail)

    def push(self, request: _Request) -> _Response | _Waiting:
        body = request.body
        variant_id = body.get("variant")
        if "all" in body:
            valid = body["all"] is True and "variant" not in body
        else:
            valid = isinstance(variant_id, str) and variant_id != ""
        if not valid:
            return self.error(
                HTTPStatus.BAD_REQUEST,
                "the body needs either 'variant' as a variant GID or 'all' as true",
            )
        connection = request.connection
        if isinstance(variant_id, str):
            item_code = bound_item_code(connection, variant_id)
            if item_code is None:
                return self._not_bound(connection, variant_id)
            item_codes = [item_code]
            detail: dict[str, object] = {
                "variant_id": variant_id,
                "item_code": item_code,
            }
        else:
            item_codes = sorted({b.item_code for b in load_bindings(connection)})
            if not item_codes:
                return self.error(
                    HTTPStatus.CONFLICT, "no variant is bound; there is nothing to push"
                )
            detail = {"all": True, "item_count": len(item_codes)}
        insert_dirty(connection, item_codes, self._clock())
        self.audit_mutation(request, PUSH_ACTION, detail)
        ticket = self._worker.request_pass(items=item_codes)

        def answer(result: PassResult) -> _Response:
            outcome: dict[str, object] = {
                "dry_run": dry_run(connection),
                "pass": result,
            }
            if not isinstance(variant_id, str):
                dirty = dirty_items(connection)
                still_dirty = sum(code in dirty for code in item_codes)
                return self.json(
                    HTTPStatus.OK, detail | {"still_dirty": still_dirty} | outcome
                )
            newest = recent_pushes(connection, variant_id, 1)
            return self.json(
                HTTPStatus.OK,
                detail
                | outcome
                | {
                    "decision": _decision_json(
                        load_dated_decision(connection, variant_id)
                    ),
                    "push": asdict(newest[0]) if newest else None,
                },
            )

        return _Waiting(ticket, answer)

    def _not_bound(self, connection: sqlite3.Connection, variant_id: str) -> _Response:
        held = load_sku_change(connection, variant_id) is not None
        if held or _binding_problem(connection, variant_id) is not None:
            return self.error(
                HTTPStatus.CONFLICT,
                f"variant {variant_id} is not bound; `record` shows why",
            )
        return self.error(HTTPStatus.NOT_FOUND, f"no bound variant {variant_id}")

    def rerun(self, request: _Request) -> _Response | _Waiting:
        key = request.body.get("key")
        if not isinstance(key, str) or not key:
            return self.error(
                HTTPStatus.BAD_REQUEST, "the body needs 'key' as a problem key"
            )
        connection = request.connection
        parsed = parse_problem_key(key)
        if parsed is None or get_problem(connection, *parsed) is None:
            return self.error(HTTPStatus.NOT_FOUND, f"no problem {key}")
        if parsed[0] is ProblemKind.STALE_PUSH and dry_run(connection):
            return self.error(
                HTTPStatus.CONFLICT,
                "dry run is on, and a pass in dry run does not check stale pushes;"
                " turn dry run off to recheck it",
            )
        self.audit_mutation(request, RERUN_ACTION, {"key": key})
        ticket = self._worker.request_pass(full=True)

        def answer(result: PassResult) -> _Response:
            problem = get_problem(connection, *parsed)
            # Problems are never deleted.
            assert problem is not None
            return self.json(
                HTTPStatus.OK,
                {
                    "key": key,
                    "dry_run": dry_run(connection),
                    "pass": result,
                    "problem": self.problem_json(problem),
                },
            )

        return _Waiting(ticket, answer)

    def order(self, request: _Request) -> _Response:
        reference = request.query.get("order")
        if not reference:
            return self.error(HTTPStatus.BAD_REQUEST, "the order parameter is required")
        connection = request.connection
        order = find_order(connection, reference)
        if order is None:
            return self.error(HTTPStatus.NOT_FOUND, f"no order {reference}")
        order_id = order.order_id
        return self.json(
            HTTPStatus.OK,
            {
                "order": _order_json(connection, order),
                "events": _events_json(ledger(connection, order_id)),
                "documents": [asdict(d) for d in order_documents(connection, order_id)],
                "record": [
                    {
                        "recorded_at": utc_timestamp(entry.recorded_at),
                        "operator": entry.operator,
                        "action": entry.action,
                        "detail": dict(entry.detail),
                    }
                    for entry in order_record(connection, order_id)
                ],
                "messages": [
                    {
                        "recorded_at": m.recorded_at,
                        "first_recorded_at": m.first_recorded_at,
                        "count": m.count,
                        "event": event_key(m.source_id, m.state),
                        "message": m.message,
                    }
                    for m in order_messages(connection, order_id, self._clock())
                ],
                "problems": [
                    self.problem_json(p) for p in order_problems(connection, order_id)
                ],
            },
        )

    def order_rerun(self, request: _Request) -> _Response | _Waiting:
        order = self._body_order(request)
        if isinstance(order, _Response):
            return order
        connection = request.connection
        mode = order_settings(connection).mode
        if self._config.orders is None:
            return self.error(
                HTTPStatus.CONFLICT,
                "the configuration has no [orders] section;"
                f" nothing would book order {order.name}",
            )
        if mode is OrderMode.OFF:
            return self.error(
                HTTPStatus.CONFLICT,
                f"orders are off; nothing would book order {order.name}",
            )
        if order.classification is not Classification.CONNECTOR_OWNED:
            return self.error(
                HTTPStatus.CONFLICT,
                f"order {order.name} is {order.classification};"
                " the connector does not book it",
            )
        order_id = order.order_id
        rerun = rerun_order(
            connection,
            order_id,
            self._clock(),
            self._operator(request),
            dry=mode is OrderMode.DRY_RUN,
        )
        detail = {
            "order_id": order_id,
            "unhalted": list(rerun.unhalted),
            "reset": list(rerun.reset),
        }
        self.audit_mutation(request, ORDER_RERUN_ACTION, detail)
        ticket = self._worker.request_pass(orders=[order_id])

        def answer(result: PassResult) -> _Response:
            booked = stored_order(connection, order_id)
            # Orders are never deleted.
            assert booked is not None
            problems = self._open_order_problems(connection, order_id)
            events = ledger(connection, order_id)
            return self.json(
                HTTPStatus.OK,
                {
                    "order": _order_json(connection, booked),
                    "unhalted": detail["unhalted"],
                    "reset": detail["reset"],
                    "pass": result,
                    "events": _events_json(events),
                    "problems": [self.problem_json(p) for p in problems],
                    # A notice closes once emailed, whatever the pass did;
                    # dry run opens no problem for an event it fails.
                    "cleared": all(p.kind in NOTICE_KINDS for p in problems)
                    and not any(
                        e.halted or e.event.status is EventStatus.FAILED for e in events
                    ),
                },
            )

        return _Waiting(ticket, answer)

    def order_skip(self, request: _Request) -> _Response:
        order = self._body_order(request)
        if isinstance(order, _Response):
            return order
        key = request.body.get("event")
        if not isinstance(key, str) or not key:
            return self.error(
                HTTPStatus.BAD_REQUEST,
                "the body needs 'event' as an event key that `order` shows",
            )
        reason = request.body.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            return self.error(
                HTTPStatus.BAD_REQUEST,
                "the body needs 'reason' saying why the event is skipped",
            )
        connection = request.connection
        order_id = order.order_id
        event = next(
            (e for e in order_events(connection, order_id) if e.key == key), None
        )
        if event is None:
            return self.error(
                HTTPStatus.NOT_FOUND, f"order {order.name} has no event {key}"
            )
        if event.status is not EventStatus.FAILED:
            return self.error(
                HTTPStatus.CONFLICT,
                f"event {key} is {event.status}; only a failed event can be skipped",
            )
        reason = reason.strip()
        skipped = skip_event(
            connection, order_id, event, reason, self._clock(), self._operator(request)
        )
        self.audit_mutation(
            request,
            ORDER_SKIP_ACTION,
            {
                "order_id": order_id,
                "event": key,
                "reason": reason,
                "skipped": list(skipped),
            },
        )
        self._worker.request_pass(orders=[order_id])
        return self.json(
            HTTPStatus.OK,
            {
                "order": _order_json(connection, order),
                "event": key,
                "skipped": list(skipped),
                "events": _events_json(ledger(connection, order_id)),
                "problems": [
                    self.problem_json(p)
                    for p in self._open_order_problems(connection, order_id)
                ],
            },
        )

    def order_accept(self, request: _Request) -> _Response:
        """Read the order's documents from ERPNext under the writer lock but
        before the transaction, so SQLite's write lock is not held while
        ERPNext answers; then record them in one transaction."""
        order = self._body_order(request)
        if isinstance(order, _Response):
            return order
        refusal = self._accept_refusal(request.connection, order)
        if refusal is not None:
            return refusal
        deadline = time.monotonic() + self.accept_read_deadline
        try:
            documents = standing_documents(
                request.connection, self._erpnext, order, deadline
            )
        except AcceptRefused as error:
            return self.error(
                HTTPStatus.CONFLICT, f"cannot accept order {order.name}: {error}"
            )
        except ErpNextError as error:
            return self.error(
                HTTPStatus.BAD_GATEWAY,
                f"cannot read order {order.name}'s documents from ERPNext: {error}",
            )
        except ReadDeadlinePassed:
            return self.error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                f"ERPNext did not give order {order.name}'s documents within"
                f" {self.accept_read_deadline:g} seconds; nothing was accepted,"
                " retry the command in a moment",
            )

        def record(api: ApiServer, request: _Request) -> _Response:
            return api._record_acceptance(request, order, documents)

        return self._transact(record, request)

    def _record_acceptance(
        self,
        request: _Request,
        order: StoredOrder,
        documents: Sequence[StandingDocument],
    ) -> _Response:
        connection = request.connection
        # Mode and problem may have changed while ERPNext was read.
        refusal = self._accept_refusal(connection, order)
        if refusal is not None:
            return refusal
        accept_order(
            connection, order, documents, self._clock(), self._operator(request)
        )
        accepted = stored_order(connection, order.order_id)
        # Orders are never deleted.
        assert accepted is not None
        detail = acceptance_detail(documents)["documents"]
        self.audit_mutation(
            request,
            ORDER_ACCEPT_ACTION,
            {"order_id": order.order_id, "documents": detail},
        )
        return self.json(
            HTTPStatus.OK,
            {
                "order": _order_json(connection, accepted),
                "documents": detail,
                "problems": [
                    self.problem_json(p)
                    for p in self._open_order_problems(connection, order.order_id)
                ],
            },
        )

    def _accept_refusal(
        self, connection: sqlite3.Connection, order: StoredOrder
    ) -> _Response | None:
        if self._config.orders is None:
            return self.error(
                HTTPStatus.CONFLICT,
                "the configuration has no [orders] section;"
                " reconciliation does not check orders",
            )
        mode = order_settings(connection).mode
        if mode is not OrderMode.ON:
            return self.error(
                HTTPStatus.CONFLICT,
                f"orders are {mode}; reconciliation checks documents only with"
                " orders on",
            )
        problem = get_problem(connection, ProblemKind.ORDER_DIVERGED, order.order_id)
        if problem is None or problem.resolved_at is not None:
            return self.error(
                HTTPStatus.CONFLICT,
                f"order {order.name} has no open problem of its documents having"
                " diverged in ERPNext; nothing to accept",
            )
        return None

    def change_order_mode(self, request: _Request) -> _Response:
        value = request.body.get("mode")
        modes = {str(mode): mode for mode in OrderMode}
        mode = modes.get(value) if isinstance(value, str) else None
        if mode is None:
            return self.error(
                HTTPStatus.BAD_REQUEST,
                f"the body needs 'mode' as one of {', '.join(modes)}",
            )
        if mode is not OrderMode.OFF and self._config.orders is None:
            return self.error(
                HTTPStatus.CONFLICT,
                "the configuration has no [orders] section; orders can only be off",
            )
        given = request.body.get("cutover")
        try:
            cutover = None if given is None else _aware_moment(given)
        except ValueError:
            return self.error(
                HTTPStatus.BAD_REQUEST,
                "'cutover' must be an ISO 8601 time with a UTC offset",
            )
        connection = request.connection
        was = order_settings(connection).mode
        if mode is not was or cutover is not None:
            try:
                set_order_mode(connection, mode, self._clock(), cutover)
            except ValueError as error:
                return self.error(HTTPStatus.CONFLICT, str(error))
            detail: dict[str, object] = {"old": was, "new": mode}
            if cutover is not None:
                detail["cutover"] = utc_timestamp(cutover)
            self.audit_mutation(request, ORDER_MODE_ACTION, detail)
        settings = order_settings(connection)
        return self.json(
            HTTPStatus.OK,
            {
                "order_mode": settings.mode,
                "changed": mode is not was,
                "cutover_at": _optional_timestamp(settings.cutover_at),
                "dry_run_started_at": _optional_timestamp(settings.dry_run_started_at),
            },
        )

    def change_refund_booking(self, request: _Request) -> _Response:
        """Switch refund booking on or off. Switching on reads the refund
        items from ERPNext under the writer lock but before the transaction,
        as `order_accept` reads, then records the switch in one transaction."""
        on = request.body.get("on")
        if not isinstance(on, bool):
            return self.error(
                HTTPStatus.BAD_REQUEST, "the body needs 'on' as true or false"
            )
        if not on:
            return self._transact(ApiServer._refund_booking_off, request)
        orders = self._config.orders
        if orders is None:
            return self._no_orders_section(_REFUND_BOOKING)
        if order_settings(request.connection).refund_booking_since is not None:
            return self._refund_booking_answer(request.connection, False, [])
        refusal = self._orders_on_refusal(request.connection, _REFUND_BOOKING)
        if refusal is not None:
            return refusal
        deadline = time.monotonic() + self.accept_read_deadline
        try:
            check_refund_setup(self._erpnext, orders)
        except OrderSetupError as error:
            return self.error(
                HTTPStatus.CONFLICT, f"refund booking cannot go on: {error}"
            )
        except ErpNextError as error:
            return self.error(
                HTTPStatus.BAD_GATEWAY,
                f"cannot read the refund items from ERPNext: {error}",
            )
        # The check is a single read, so its deadline is checked once it ends.
        if time.monotonic() >= deadline:
            return self.error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "ERPNext did not give the refund items within"
                f" {self.accept_read_deadline:g} seconds; refund booking stays"
                " off, retry the command in a moment",
            )
        return self._transact(ApiServer._refund_booking_on, request)

    def _orders_on_refusal(
        self, connection: sqlite3.Connection, needs: str
    ) -> _Response | None:
        if self._config.orders is None:
            return self._no_orders_section(needs)
        mode = order_settings(connection).mode
        if mode is not OrderMode.ON:
            return self.error(
                HTTPStatus.CONFLICT,
                f"orders are {mode}; {needs} orders on",
            )
        return None

    def _no_orders_section(self, needs: str) -> _Response:
        return self.error(
            HTTPStatus.CONFLICT,
            f"the configuration has no [orders] section; {needs} it",
        )

    def _refund_booking_on(self, request: _Request) -> _Response:
        connection = request.connection
        # Orders or the switch may have changed while ERPNext was read.
        if order_settings(connection).refund_booking_since is not None:
            return self._refund_booking_answer(connection, False, [])
        refusal = self._orders_on_refusal(connection, _REFUND_BOOKING)
        if refusal is not None:
            return refusal
        since = self._clock()
        set_refund_booking(connection, since)
        self.audit_mutation(
            request, REFUND_BOOKING_ACTION, {"old": None, "new": utc_timestamp(since)}
        )
        return self._refund_booking_answer(connection, True, [])

    def _refund_booking_off(self, request: _Request) -> _Response:
        connection = request.connection
        was = order_settings(connection).refund_booking_since
        if was is None:
            return self._refund_booking_answer(connection, False, [])
        manual = list(
            switch_refund_booking_off(
                connection, self._clock(), self._operator(request)
            )
        )
        self.audit_mutation(
            request,
            REFUND_BOOKING_ACTION,
            {"old": utc_timestamp(was), "new": None, "manual": manual},
        )
        return self._refund_booking_answer(connection, True, manual)

    def _refund_booking_answer(
        self, connection: sqlite3.Connection, changed: bool, manual: list[str]
    ) -> _Response:
        since = order_settings(connection).refund_booking_since
        return self.json(
            HTTPStatus.OK,
            {
                "refund_booking_since": _optional_timestamp(since),
                "changed": changed,
                "manual": manual,
            },
        )

    def change_work_orders(self, request: _Request) -> _Response:
        """Switch automatic Work Orders on or off. Switching on asks ERPNext
        for the permissions and the account they need, under the writer lock
        but before the transaction, as `order_accept` reads, then records the
        switch in one transaction."""
        on = request.body.get("on")
        if not isinstance(on, bool):
            return self.error(
                HTTPStatus.BAD_REQUEST, "the body needs 'on' as true or false"
            )
        if not on:
            return self._transact(ApiServer._work_orders_off, request)
        connection = request.connection
        if order_settings(connection).work_orders_since is not None:
            return self._work_orders_answer(connection, False)
        orders = self._config.orders
        if orders is None:
            return self._no_orders_section(_WORK_ORDERS)
        refusal = self._orders_on_refusal(connection, _WORK_ORDERS)
        if refusal is not None:
            return refusal
        try:
            check_work_order_setup(
                self._erpnext, orders, time.monotonic() + self.accept_read_deadline
            )
        except OrderSetupError as error:
            return self.error(HTTPStatus.CONFLICT, f"Work Orders cannot go on: {error}")
        except ErpNextError as error:
            return self.error(
                HTTPStatus.BAD_GATEWAY,
                f"cannot check the Work Order setup in ERPNext: {error}",
            )
        except ReadDeadlinePassed:
            return self.error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "ERPNext did not answer the Work Order setup check within"
                f" {self.accept_read_deadline:g} seconds; Work Orders stay off,"
                " retry the command in a moment",
            )
        return self._transact(ApiServer._work_orders_on, request)

    def _work_orders_on(self, request: _Request) -> _Response:
        connection = request.connection
        # Orders or the switch may have changed while ERPNext was read.
        if order_settings(connection).work_orders_since is not None:
            return self._work_orders_answer(connection, False)
        refusal = self._orders_on_refusal(connection, _WORK_ORDERS)
        if refusal is not None:
            return refusal
        since = self._clock()
        set_work_orders(connection, since)
        self.audit_mutation(
            request, WORK_ORDERS_ACTION, {"old": None, "new": utc_timestamp(since)}
        )
        return self._work_orders_answer(connection, True)

    def _work_orders_off(self, request: _Request) -> _Response:
        connection = request.connection
        was = order_settings(connection).work_orders_since
        if was is None:
            return self._work_orders_answer(connection, False)
        set_work_orders(connection, None)
        # Nothing rechecks them while Work Orders are off.
        resolve_kind(connection, ProblemKind.WORK_ORDER_FAILED, self._clock())
        self.audit_mutation(
            request, WORK_ORDERS_ACTION, {"old": utc_timestamp(was), "new": None}
        )
        return self._work_orders_answer(connection, True)

    def _work_orders_answer(
        self, connection: sqlite3.Connection, changed: bool
    ) -> _Response:
        since = order_settings(connection).work_orders_since
        return self.json(
            HTTPStatus.OK,
            {"work_orders_since": _optional_timestamp(since), "changed": changed},
        )

    def work_orders_preview(self, request: _Request) -> _Response:
        """The Work Orders a pass would make now, and why each other open
        line of a build-to-order Item gets none, in any order mode and with
        Work Orders on or off, with what decides whether passes make them.
        Reads ERPNext within the read deadline, without the writer lock."""
        if self._config.orders is None:
            return self._no_orders_section("the Work Order preview needs")
        if self._worker.last_full_pass_at is None:
            return self.error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "no full pass has read the build-to-order Items' BOMs yet;"
                " retry the command in a moment",
            )
        connection = request.connection
        try:
            plan, _ = plan_from_erpnext(
                connection,
                self._erpnext,
                self._worker.work_order_boms,
                self._config.warehouse,
                time.monotonic() + self.accept_read_deadline,
            )
        except ErpNextError as error:
            return self.error(
                HTTPStatus.BAD_GATEWAY,
                f"cannot read the open orders and Work Orders from ERPNext: {error}",
            )
        except ReadDeadlinePassed:
            return self.error(
                HTTPStatus.SERVICE_UNAVAILABLE,
                "ERPNext did not give the open orders and Work Orders within"
                f" {self.accept_read_deadline:g} seconds; retry the command in a"
                " moment",
            )
        settings = order_settings(connection)
        return self.json(
            HTTPStatus.OK,
            {
                "work_orders_since": _optional_timestamp(settings.work_orders_since),
                "order_mode": settings.mode,
                "dry_run": dry_run(connection),
                "lines": [
                    {
                        "sales_order": p.line.sales_order,
                        "line": p.line.line,
                        "shopify_order_id": p.line.shopify_order_id,
                        "item_code": p.line.item_code,
                        "undelivered": _json_number(p.line.undelivered),
                        "demand": _json_number(p.line.demand),
                        "work_order_qty": _json_number(p.quantity),
                        "reason": p.reason,
                    }
                    for p in plan.lines
                ],
                "unassigned": [
                    {"item_code": code, "qty": _json_number(qty)}
                    for code, qty in plan.unassigned.items()
                ],
            },
        )

    def _body_order(self, request: _Request) -> StoredOrder | _Response:
        reference = request.body.get("order")
        if not isinstance(reference, str) or not reference:
            return self.error(
                HTTPStatus.BAD_REQUEST,
                "the body needs 'order' as an order ID or name",
            )
        order = find_order(request.connection, reference)
        if order is None:
            return self.error(HTTPStatus.NOT_FOUND, f"no order {reference}")
        return order

    def _open_order_problems(
        self, connection: sqlite3.Connection, order_id: str
    ) -> list[StoredProblem]:
        return [
            p for p in order_problems(connection, order_id) if p.resolved_at is None
        ]

    def _operator(self, request: _Request) -> str:
        # Operator routes reach a handler only with an operator's token.
        assert request.operator is not None
        return request.operator

    def audit_mutation(
        self, request: _Request, action: str, detail: Mapping[str, object]
    ) -> None:
        audit(
            request.connection,
            self._operator(request),
            action,
            json.dumps(detail),
            self._clock(),
        )

    def metrics(self, request: _Request) -> _Response:
        connection = request.connection
        now = self._clock()
        last_pass_at = self._worker.last_pass_at
        last_full_pass_at = self._worker.last_full_pass_at
        last_backup_at = self._worker.last_backup_at
        stale_since = self._started_at if last_pass_at is None else last_pass_at
        gauges = [
            _Gauge(
                "connector_info",
                "Always 1; the environment label names the connector's environment.",
                {f'{{environment="{self._config.environment}"}}': 1},
            ),
            _Gauge(
                "connector_last_pass_timestamp_seconds",
                "Start of the last completed pass, in Unix time; 0 before the first.",
                {"": 0 if last_pass_at is None else last_pass_at.timestamp()},
            ),
            _Gauge(
                "connector_last_pass_full",
                "1 if the last completed pass was a full pass, else 0.",
                {"": int(self._worker.last_pass_full)},
            ),
            _Gauge(
                "connector_last_full_pass_timestamp_seconds",
                "Start of the last completed full pass, in Unix time; "
                "0 before the first.",
                {"": 0 if last_full_pass_at is None else last_full_pass_at.timestamp()},
            ),
            _Gauge(
                "connector_pass_stale",
                "1 if no pass completed in the last "
                f"{PASS_STALE_AFTER.total_seconds():g} seconds, counted from "
                "start before the first pass, else 0.",
                {"": int(now - stale_since >= PASS_STALE_AFTER)},
            ),
            _Gauge(
                "connector_push_lag_seconds",
                "Age of the oldest value waiting to be pushed to Shopify; "
                "0 if none waits.",
                {"": self._push_lag(connection)},
            ),
            _Gauge(
                "connector_open_problems",
                "Open problems by kind.",
                {
                    f'{{kind="{kind}"}}': count
                    for kind, count in count_open_problems(connection).items()
                },
            ),
            _Gauge(
                "connector_unsent_emails",
                "Open problems whose email is due and not confirmed sent.",
                {"": self._unsent_emails(connection)},
            ),
            _Gauge(
                "connector_dry_run",
                "1 if the connector pushes nothing to Shopify, else 0.",
                {"": int(dry_run(connection))},
            ),
            _Gauge(
                "connector_last_backup_timestamp_seconds",
                "When the newest store backup was taken, in Unix time; "
                "0 if there is none.",
                {"": 0 if last_backup_at is None else last_backup_at.timestamp()},
            ),
        ]
        text = "\n".join(gauge.render() for gauge in gauges) + "\n"
        return _Response(HTTPStatus.OK, text.encode(), METRICS_CONTENT_TYPE)

    def _unsent_emails(self, connection: sqlite3.Connection) -> int:
        return count_unsent_emails(connection, self._config.orders, self._clock())

    def problem_json(self, problem: StoredProblem) -> dict[str, object]:
        """The problem as the API shows it. `email.waiting_until` is set while
        a pending email is not due yet, as `count_unsent_emails` sees it."""
        orders = self._config.orders
        due_at = email_due_at(problem, orders)
        waits = problem.email_pending and email_waits(problem, orders, self._clock())
        return {
            "key": problem_key(problem.kind, problem.subject),
            "kind": problem.kind,
            "subject": problem.subject,
            "details": dict(problem.details),
            "opened_at": problem.opened_at,
            "resolved_at": problem.resolved_at,
            "email": {
                "pending": problem.email_pending,
                "waiting_until": (
                    utc_timestamp(due_at) if waits and due_at is not None else None
                ),
                "attempts": problem.email_attempts,
                "last_attempt_at": problem.last_email_attempt_at,
                "communication": problem.communication_name,
            },
        }

    def _push_lag(self, connection: sqlite3.Connection) -> float:
        """Seconds the oldest value not yet pushed has waited; 0 if none waits."""
        since = unpushed_since(connection)
        if not since:
            return 0
        oldest = datetime.fromisoformat(min(since.values()))
        return max(0.0, (self._clock() - oldest).total_seconds())


_ROUTES: Mapping[str, _Route | _WaitingRoute] = {
    "/status": _Route("GET", _Access.OPERATOR, ApiServer.status),
    "/metrics": _Route("GET", _Access.METRICS, ApiServer.metrics),
    "/problems": _Route("GET", _Access.OPERATOR, ApiServer.problems),
    "/problem": _Route("GET", _Access.OPERATOR, ApiServer.problem),
    "/bindings": _Route("GET", _Access.OPERATOR, ApiServer.bindings),
    "/record": _Route("GET", _Access.OPERATOR, ApiServer.record),
    "/report": _Route("GET", _Access.OPERATOR, ApiServer.report),
    "/dry-run": _Route(
        "POST", _Access.OPERATOR, ApiServer.set_dry_run, writer_lock=False
    ),
    "/bindings/accept-sku-change": _Route(
        "POST", _Access.OPERATOR, ApiServer.accept_sku_change
    ),
    "/push": _WaitingRoute("POST", _Access.OPERATOR, ApiServer.push),
    "/rerun": _WaitingRoute("POST", _Access.OPERATOR, ApiServer.rerun),
    "/order": _Route("GET", _Access.OPERATOR, ApiServer.order),
    "/order-report": _Route("GET", _Access.OPERATOR, ApiServer.order_report),
    "/order/rerun": _WaitingRoute("POST", _Access.OPERATOR, ApiServer.order_rerun),
    "/order/skip": _Route("POST", _Access.OPERATOR, ApiServer.order_skip),
    "/order/accept": _Route(
        "POST", _Access.OPERATOR, ApiServer.order_accept, transaction=False
    ),
    "/order-mode": _Route("POST", _Access.OPERATOR, ApiServer.change_order_mode),
    "/refund-booking": _Route(
        "POST", _Access.OPERATOR, ApiServer.change_refund_booking, transaction=False
    ),
    "/work-orders": _Route(
        "POST", _Access.OPERATOR, ApiServer.change_work_orders, transaction=False
    ),
    "/work-orders/preview": _Route(
        "GET", _Access.OPERATOR, ApiServer.work_orders_preview
    ),
}


def _binding_problem(
    connection: sqlite3.Connection, variant_id: str
) -> StoredProblem | None:
    """The open problem saying why the variant is not bound, if any."""
    return next(
        (
            problem
            for kind in BINDING_PROBLEM_KINDS
            if (problem := get_problem(connection, kind, variant_id)) is not None
            and problem.resolved_at is None
        ),
        None,
    )


def _order_json(
    connection: sqlite3.Connection, order: StoredOrder
) -> dict[str, object]:
    return {
        "order_id": order.order_id,
        "name": order.name,
        "created_at": utc_timestamp(order.created_at),
        "classification": order.classification,
        "dry_run": order.dry_run,
        "sales_order": order.sales_order,
        "sales_invoice": sales_invoice(connection, order.order_id),
    }


def _events_json(events: Sequence[LedgerEvent]) -> list[dict[str, object]]:
    return [
        {
            "key": e.event.key,
            "source": e.event.source,
            "kind": e.event.kind,
            "stream": e.event.stream,
            "state": e.event.state,
            "occurred_at": utc_timestamp(e.event.occurred_at),
            "status": e.event.status,
            "halted": e.halted,
        }
        for e in events
    ]


def _aware_moment(value: object) -> datetime:
    """The time an ISO 8601 string with a UTC offset names; ValueError if not."""
    if not isinstance(value, str):
        raise ValueError("not a string")
    moment = datetime.fromisoformat(value)
    if moment.utcoffset() is None:
        raise ValueError("no UTC offset")
    return moment


def _json_number(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def _optional_timestamp(moment: datetime | None) -> str | None:
    return None if moment is None else utc_timestamp(moment)


def _decision_json(decision: DatedDecision | None) -> dict[str, object] | None:
    if decision is None:
        return None
    return asdict(decision.decision) | {"decided_at": decision.decided_at}


def _json_object(content: bytes) -> Mapping[str, object] | str:
    """The body as a JSON object, or why it is not one."""
    try:
        document: object = json.loads(content) if content else None
    except (ValueError, RecursionError):
        return "the body is not valid JSON"
    if not isinstance(document, dict):
        return "the body must be a JSON object"
    return {str(key): value for key, value in document.items()}


def _bearer_token(authorization: str | None) -> bytes | None:
    if authorization is None:
        return None
    scheme, _, token = authorization.strip().partition(" ")
    token = token.strip()
    if scheme.lower() != _BEARER_SCHEME or not token:
        return None
    return token.encode()


class _Handler(BaseHTTPRequestHandler):
    def __init__(
        self,
        api: ApiServer,
        request: socket.socket,
        client_address: tuple[str, int],
        server: BaseServer,
    ) -> None:
        self._api = api
        self._operator: str | None = None
        super().__init__(request, client_address, server)

    def setup(self) -> None:
        super().setup()
        self.connection.settimeout(self._api.request_timeout)

    def do_GET(self) -> None:
        self._send(self._respond())

    do_POST = do_PUT = do_PATCH = do_DELETE = do_GET

    def _respond(self) -> _Response:
        api = self._api
        # Read before answering anything: closing a connection with unread
        # data resets it, and the client could lose the answer.
        content = self._read_body()
        if isinstance(content, _Response):
            return content
        url = urlsplit(self.path)
        path = url.path
        route = _ROUTES.get(path)
        if route is None:
            return api.error(HTTPStatus.NOT_FOUND, f"no such endpoint: {path}")
        if self.command != route.method:
            response = api.error(
                HTTPStatus.METHOD_NOT_ALLOWED,
                f"{path} takes {route.method}, not {self.command}",
            )
            return _Response(
                response.status, response.body, headers={"Allow": route.method}
            )
        authorization = self.headers.get("Authorization")
        if route.access is _Access.METRICS:
            allowed = api.is_metrics_token(authorization)
        else:
            self._operator = api.operator(authorization)
            allowed = self._operator is not None
        if not allowed:
            _log.warning(
                "rejected %s %s from %s: no valid %s token",
                self.command,
                path,
                self.client_address[0],
                route.access.value,
            )
            return api.error(
                HTTPStatus.UNAUTHORIZED,
                f"a valid {route.access.value} bearer token is required",
            )
        if route.access is _Access.OPERATOR:
            refusal = api.wrong_environment(self.headers.get(ENVIRONMENT_HEADER))
            if refusal is not None:
                return api.error(HTTPStatus.CONFLICT, refusal)
        body: Mapping[str, object] = {}
        if route.method != "GET":
            parsed = _json_object(content)
            if isinstance(parsed, str):
                return api.error(HTTPStatus.BAD_REQUEST, parsed)
            body = parsed
        try:
            with closing(api.connect()) as connection:
                query = dict(parse_qsl(url.query))
                request = _Request(connection, self._operator, query, body)
                if isinstance(route, _WaitingRoute):
                    return api.mutate_and_wait(route, request)
                if route.method != "GET":
                    return api.mutate(route, request)
                # One read transaction, so every statement of the handler sees
                # the same WAL snapshot even while the worker commits a pass.
                connection.execute("BEGIN")
                try:
                    return route.handle(api, request)
                finally:
                    connection.rollback()
        except Exception:
            # The operator gets a JSON answer; the details go to the log only.
            _log.exception("%s %s failed", self.command, path)
            return api.error(
                HTTPStatus.INTERNAL_SERVER_ERROR,
                "the request failed; the connector's log has the details",
            )

    def _read_body(self) -> bytes | _Response:
        api = self._api
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            length = -1
        if length < 0:
            return api.error(HTTPStatus.BAD_REQUEST, "bad Content-Length")
        if length > MAX_BODY_BYTES:
            return api.error(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                f"the body is over {MAX_BODY_BYTES} bytes",
            )
        return self.rfile.read(length)

    def _send(self, response: _Response) -> None:
        self.send_response(response.status)
        self.send_header("Content-Type", response.content_type)
        self.send_header("Content-Length", str(len(response.body)))
        for name, value in response.headers.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(response.body)

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        _log.info(
            # The query string is left out: a client may put a token there.
            "%s %s %s %s %s",
            self.client_address[0],
            self._operator or "-",
            self.command,
            urlsplit(self.path).path,
            code,
        )

    def log_message(self, format: str, *args: object) -> None:
        _log.info("%s %s", self.client_address[0], format % args)
