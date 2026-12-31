"""Problem lifecycle: open, update, resolve and reopen, persisted in the store.

A problem is keyed by kind and subject (a Shopify variant GID, an ERPNext item
code or a Shopify order ID) and fingerprinted by its details. Each pass of a
check reports what it found with `record_check`: a new or reopened problem,
or one whose fingerprint changed, gets an email pending; a problem the check
no longer finds is resolved, with no email. A problem's context, such as a
shortfall that moves with every order, is stored and shown but not
fingerprinted, so a change in it alone is recorded without a new email. The
email state lives in the same row, so a restart neither loses a pending email
nor sends one twice.
"""

import hashlib
import json
import shlex
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum

from shopify_erpnext_connector.config import Environment, OrdersConfig
from shopify_erpnext_connector.store import (
    parse_utc_timestamp,
    transaction,
    utc_timestamp,
)

CLI_NAME = "shopify-erpnext-connector"
# The detail naming the event an order problem is about, by its ledger key.
EVENT_KEY_DETAIL = "Event key"
# The context of a stock shortfall while Work Orders are on: what each short
# item misses, the open Work Orders covering it, what is left uncovered, and
# the Manufacture entries it waits on; or, with no item short, that ERPNext
# refused the Delivery Note all the same. Each of the last three makes its email
# due at once.
SHORT_ITEMS_CONTEXT = "Short items"
COVERED_BY_CONTEXT = "Covered by Work Orders"
UNCOVERED_CONTEXT = "Not covered by open Work Orders"
ENTRIES_CONTEXT = "Manufacture entries"
IN_STOCK_CONTEXT = "Refused with stock at hand"
IN_STOCK = (
    "the warehouse holds the units of every Item; stock reserved for other"
    " documents in ERPNext can keep the Delivery Note from them"
)
_DUE_AT_ONCE = (UNCOVERED_CONTEXT, ENTRIES_CONTEXT, IN_STOCK_CONTEXT)
# The detail of a stock shortfall naming each Work Order whose Manufacture
# entry was refused, blocked or cancelled since the problem opened.
HELD_UP_DETAIL = "Builds held up so far"
# The detail of a stock shortfall that lacks units ERPNext held when it first
# refused them; it stays while the problem is open, so it is emailed once.
STOCK_GONE_DETAIL = "Stock at hand earlier"
STOCK_GONE = (
    "missing at a later try, as when the document it was reserved for shipped it"
)


class ProblemKind(StrEnum):
    UNBOUND_SKU = "unbound_sku"
    AMBIGUOUS_SKU = "ambiguous_sku"
    CHANGED_SKU = "changed_sku"
    UNMIRRORED_ORDER = "unmirrored_order"
    OVERSELL = "oversell"
    STALE_PUSH = "stale_push"
    # An Item marked build-to-order whose parts list cannot be read; its
    # subject is the item code.
    BUILD_TO_ORDER_UNUSABLE = "build_to_order_unusable"
    ORDER_ACCESS = "order_access"
    ERPNEXT_FIRST_ORDER = "erpnext_first_order"
    ORDER_UNREADABLE = "order_unreadable"
    # An order event that could not be applied; the order's later events wait.
    ORDER_EVENT_FAILED = "order_event_failed"
    # An order event the connector will not retry, since a retry could write a
    # second document; the operator finishes the order by hand.
    ORDER_EVENT_HALTED = "order_event_halted"
    # A fulfillment whose Delivery Note could not be made; the order's later
    # fulfillments wait, its payments are still booked.
    ORDER_DELIVERY_FAILED = "order_delivery_failed"
    # A Delivery Note ERPNext refused for too little stock; emailed only once
    # it has been open for the configured delay, unless Work Orders are on
    # and it needs more than hand-made ones being booked.
    ORDER_STOCK_SHORTFALL = "order_stock_shortfall"
    # An order whose documents in ERPNext no longer match what the connector
    # booked, found by reconciliation.
    ORDER_DIVERGED = "order_diverged"
    # An open Sales Order with the connector's key whose Shopify order the
    # ledger does not hold or Shopify no longer has; its subject is the
    # Sales Order's name.
    ORPHANED_SALES_ORDER = "orphaned_sales_order"
    # ERPNext refused to close the Sales Order of an order Shopify has
    # nothing left to fulfil on.
    ORDER_CLOSE_FAILED = "order_close_failed"
    # ERPNext refused a Work Order for a line of a Sales Order; its subject is
    # the Sales Order's name.
    WORK_ORDER_FAILED = "work_order_failed"
    # Notices: opened once, resolved once emailed.
    ORDER_VAT_ID = "order_vat_id"


NOTICE_KINDS = (ProblemKind.ORDER_VAT_ID,)


@dataclass(frozen=True)
class Problem:
    """What a check found. `details` and then `context` are shown, in order.

    Only `details` are fingerprinted: they say what makes it a new problem.
    Both hold identifiers and quantities only: never customer names or
    addresses.
    """

    kind: ProblemKind
    subject: str
    details: Mapping[str, str]
    context: Mapping[str, str] = field(default_factory=dict)
    fingerprint: str = field(init=False)

    def __post_init__(self) -> None:
        content = json.dumps(dict(self.details), sort_keys=True)
        digest = hashlib.sha256(content.encode()).hexdigest()
        object.__setattr__(self, "fingerprint", digest)


@dataclass(frozen=True)
class StoredProblem:
    kind: ProblemKind
    subject: str
    details: Mapping[str, str]
    fingerprint: str
    opened_at: str
    resolved_at: str | None
    email_pending: bool
    communication_name: str | None
    email_attempts: int
    last_email_attempt_at: str | None


def problem_key(kind: ProblemKind, subject: str) -> str:
    return f"{kind}:{subject}"


def parse_problem_key(key: str) -> tuple[ProblemKind, str] | None:
    """The kind and subject `problem_key` made `key` from, if it is one."""
    kind, _, subject = key.partition(":")
    try:
        parsed = ProblemKind(kind)
    except ValueError:
        return None
    return (parsed, subject) if subject else None


# Kinds whose subject is the Shopify order ID of an order in the ledger, so
# the order's own record shows them. An unmirrored order is one the ledger
# does not hold.
ORDER_SUBJECT_KINDS = frozenset(
    {
        ProblemKind.ERPNEXT_FIRST_ORDER,
        ProblemKind.ORDER_EVENT_FAILED,
        ProblemKind.ORDER_EVENT_HALTED,
        ProblemKind.ORDER_DELIVERY_FAILED,
        ProblemKind.ORDER_STOCK_SHORTFALL,
        ProblemKind.ORDER_VAT_ID,
        ProblemKind.ORDER_DIVERGED,
        ProblemKind.ORDER_CLOSE_FAILED,
    }
)


# Kinds whose subject is a Shopify variant GID, so `record` explains it.
VARIANT_SUBJECT_KINDS = frozenset(
    {
        ProblemKind.UNBOUND_SKU,
        ProblemKind.AMBIGUOUS_SKU,
        ProblemKind.CHANGED_SKU,
        ProblemKind.OVERSELL,
    }
)


def show_command(kind: ProblemKind, subject: str, environment: Environment) -> str:
    """The CLI command showing the problem, asking this environment's connector:
    the order's record for a problem of an order, else the problem itself.

    Without `--env` the CLI asks whichever connector the operator's shell
    selects, which answers truthfully that it has no such problem.
    """
    if kind in ORDER_SUBJECT_KINDS:
        return order_command("order", subject, environment)
    key = shlex.quote(problem_key(kind, subject))
    return f"{CLI_NAME} --env {environment} problems show {key}"


def record_command(variant_id: str, environment: Environment) -> str:
    """The CLI command showing a variant's record in this environment."""
    return f"{CLI_NAME} --env {environment} record {shlex.quote(variant_id)}"


def order_command(
    action: str, order_id: str, environment: Environment, *arguments: str
) -> str:
    """The CLI command running `action` on the order in this environment."""
    words = " ".join(shlex.quote(word) for word in (order_id, *arguments))
    return f"{CLI_NAME} --env {environment} {action} {words}"


def record_check(
    connection: sqlite3.Connection,
    kind: ProblemKind,
    found: Sequence[Problem],
    now: datetime,
    *,
    checked: Collection[str] | None = None,
) -> None:
    """Record one pass of the check for `kind`.

    `checked` names the subjects the pass examined; open problems among them
    that were not found are resolved. None means the pass examined every
    subject of the kind. A problem of another kind, or a subject listed twice,
    raises ValueError: either would make the stored problem flip between
    versions and be emailed on every pass.
    """
    timestamp = utc_timestamp(now)
    found_subjects = {problem.subject for problem in found}
    if any(problem.kind != kind for problem in found):
        raise ValueError(f"record_check({kind}): found a problem of another kind")
    if len(found_subjects) != len(found):
        raise ValueError(f"record_check({kind}): a subject is listed twice")
    with transaction(connection):
        record_found(connection, found, now)
        for stored in _open_of_kind(connection, kind):
            if stored.subject in found_subjects:
                continue
            if checked is not None and stored.subject not in checked:
                continue
            connection.execute(
                "UPDATE problems SET resolved_at = ?, email_pending = 0 "
                "WHERE kind = ? AND subject = ?",
                (timestamp, kind, stored.subject),
            )


def record_found(
    connection: sqlite3.Connection, found: Sequence[Problem], now: datetime
) -> None:
    """Open or update the found problems inside the caller's transaction.

    Resolves nothing: for a check that reports new findings in the same
    transaction as the change that caused them.
    """
    timestamp = utc_timestamp(now)
    for problem in found:
        _record_found(connection, problem, timestamp)


def resolve_kind(
    connection: sqlite3.Connection, kind: ProblemKind, now: datetime
) -> None:
    """Resolve every open problem of `kind` inside the caller's transaction."""
    connection.execute(
        "UPDATE problems SET resolved_at = ?, email_pending = 0"
        " WHERE kind = ? AND resolved_at IS NULL",
        (utc_timestamp(now), kind),
    )


def resolve_delivered_notices(connection: sqlite3.Connection, now: datetime) -> None:
    """Resolve the notices whose email has been delivered."""
    for kind in NOTICE_KINDS:
        delivered = {
            p.subject for p in _open_of_kind(connection, kind) if not p.email_pending
        }
        if delivered:
            record_check(connection, kind, [], now, checked=delivered)


def get_problem(
    connection: sqlite3.Connection, kind: ProblemKind, subject: str
) -> StoredProblem | None:
    row = connection.execute(
        f"SELECT {_COLUMNS} FROM problems WHERE kind = ? AND subject = ?",
        (kind, subject),
    ).fetchone()
    return None if row is None else _stored(row)


def open_problems(connection: sqlite3.Connection) -> list[StoredProblem]:
    rows = connection.execute(
        f"SELECT {_COLUMNS} FROM problems WHERE resolved_at IS NULL "
        "ORDER BY opened_at, kind, subject"
    ).fetchall()
    return [_stored(row) for row in rows]


def count_open_problems(connection: sqlite3.Connection) -> dict[ProblemKind, int]:
    """Open problems by kind, every kind present."""
    counts = dict.fromkeys(ProblemKind, 0)
    rows = connection.execute(
        "SELECT kind, count(*) FROM problems WHERE resolved_at IS NULL GROUP BY kind"
    )
    for kind, count in rows:
        counts[ProblemKind(kind)] = count
    return counts


def unsent_emails(connection: sqlite3.Connection) -> list[StoredProblem]:
    """Open problems whose current email has not been confirmed Sent."""
    return [problem for problem in open_problems(connection) if problem.email_pending]


def email_due_at(
    problem: StoredProblem, orders: OrdersConfig | None
) -> datetime | None:
    """When the problem's email becomes due, or None if it is due at once: a
    stock shortfall is emailed only once it has been open for
    `shortfall_email_delay`, counted from when it opened, so a change in it
    does not restart the wait. While Work Orders are on, one that open Work
    Orders do not cover, that a Manufacture entry holds up, or that has its
    units in stock is due at once."""
    if (
        problem.kind is not ProblemKind.ORDER_STOCK_SHORTFALL
        or orders is None
        or not problem.details.keys().isdisjoint(_DUE_AT_ONCE)
    ):
        return None
    return parse_utc_timestamp(problem.opened_at) + orders.shortfall_email_delay


def email_waits(
    problem: StoredProblem, orders: OrdersConfig | None, now: datetime
) -> bool:
    """Whether the problem's email is not due yet (`email_due_at`)."""
    due_at = email_due_at(problem, orders)
    return due_at is not None and now < due_at


def count_unsent_emails(
    connection: sqlite3.Connection, orders: OrdersConfig | None, now: datetime
) -> int:
    """The unsent-email metric: open problems whose email is due and not yet
    Sent.

    An email whose send attempts ran out stays pending, so it counts here
    until the problem resolves or changes.
    """
    return sum(
        not email_waits(problem, orders, now) for problem in unsent_emails(connection)
    )


# The email-state updates below match the fingerprint, so an outcome for a
# version the check has since replaced is dropped.


def record_send_attempt(
    connection: sqlite3.Connection, problem: StoredProblem, now: datetime
) -> None:
    _update_email_state(
        connection,
        problem,
        "email_attempts = email_attempts + 1, last_email_attempt_at = ?",
        (utc_timestamp(now),),
    )


def record_communication(
    connection: sqlite3.Connection, problem: StoredProblem, name: str
) -> None:
    _update_email_state(connection, problem, "communication_name = ?", (name,))


def forget_communication(
    connection: sqlite3.Connection, problem: StoredProblem
) -> None:
    _update_email_state(connection, problem, "communication_name = NULL", ())


def record_delivered(connection: sqlite3.Connection, problem: StoredProblem) -> None:
    _update_email_state(connection, problem, "email_pending = 0", ())


_COLUMNS = (
    "kind, subject, details, fingerprint, opened_at, resolved_at, "
    "email_pending, communication_name, email_attempts, last_email_attempt_at"
)


def _record_found(
    connection: sqlite3.Connection, problem: Problem, timestamp: str
) -> None:
    stored = get_problem(connection, problem.kind, problem.subject)
    shown = json.dumps({**problem.details, **problem.context})
    if (
        stored is not None
        and stored.resolved_at is None
        and stored.fingerprint == problem.fingerprint
    ):
        connection.execute(
            "UPDATE problems SET details = ? WHERE kind = ? AND subject = ?",
            (shown, problem.kind, problem.subject),
        )
        return
    reopening = stored is None or stored.resolved_at is not None
    connection.execute(
        "INSERT INTO problems (kind, subject, details, fingerprint, "
        "opened_at, resolved_at, email_pending, communication_name, "
        "email_attempts, last_email_attempt_at) "
        "VALUES (?, ?, ?, ?, ?, NULL, 1, NULL, 0, NULL) "
        "ON CONFLICT (kind, subject) DO UPDATE SET details = excluded.details, "
        "fingerprint = excluded.fingerprint, "
        "opened_at = CASE WHEN ? THEN excluded.opened_at ELSE opened_at END, "
        "resolved_at = NULL, email_pending = 1, communication_name = NULL, "
        "email_attempts = 0, last_email_attempt_at = NULL",
        (
            problem.kind,
            problem.subject,
            shown,
            problem.fingerprint,
            timestamp,
            reopening,
        ),
    )


def _open_of_kind(
    connection: sqlite3.Connection, kind: ProblemKind
) -> list[StoredProblem]:
    rows = connection.execute(
        f"SELECT {_COLUMNS} FROM problems WHERE kind = ? AND resolved_at IS NULL",
        (kind,),
    ).fetchall()
    return [_stored(row) for row in rows]


def _update_email_state(
    connection: sqlite3.Connection,
    problem: StoredProblem,
    assignments: str,
    values: tuple[str, ...],
) -> None:
    connection.execute(
        f"UPDATE problems SET {assignments} "
        "WHERE kind = ? AND subject = ? AND fingerprint = ? AND resolved_at IS NULL",
        (*values, problem.kind, problem.subject, problem.fingerprint),
    )


def _stored(row: tuple[object, ...]) -> StoredProblem:
    (
        kind,
        subject,
        details,
        fingerprint,
        opened_at,
        resolved_at,
        email_pending,
        communication_name,
        email_attempts,
        last_email_attempt_at,
    ) = row
    decoded = json.loads(str(details))
    return StoredProblem(
        kind=ProblemKind(kind),
        subject=str(subject),
        details={str(k): str(v) for k, v in decoded.items()},
        fingerprint=str(fingerprint),
        opened_at=str(opened_at),
        resolved_at=_optional(resolved_at),
        email_pending=bool(email_pending),
        communication_name=_optional(communication_name),
        email_attempts=int(str(email_attempts)),
        last_email_attempt_at=_optional(last_email_attempt_at),
    )


def _optional(value: object) -> str | None:
    return None if value is None else str(value)
