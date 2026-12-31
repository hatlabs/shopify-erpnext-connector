"""The `shopify-erpnext-connector` executable.

`serve` runs the connector service; `create-fields` creates the connector's
custom fields in ERPNext directly, as an ERPNext administrator; the other
commands are the operator CLI, which reads and changes a connector through
its API. Each environment's URL
and token file come from `CONNECTOR_<ENV>_URL` and `CONNECTOR_<ENV>_TOKEN_FILE`;
the token itself is read only from that file, never from a variable or an
argument. `--env` selects the environment, defaulting to `CONNECTOR_ENV` and
then to staging; a command that changes production requires `--env production`
on the command line. Every answer must name the selected environment, so a URL
pointing at the wrong connector fails instead of showing its data.
"""

import argparse
import ipaddress
import json
import os
import re
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from pathlib import Path
from typing import ClassVar, TypeVar
from urllib.parse import urlsplit

import httpx

from shopify_erpnext_connector.api import (
    ACCEPT_READ_DEADLINE_SECONDS,
    ENVIRONMENT_HEADER,
    PASS_WAIT_TIMEOUT_SECONDS,
    WRITER_LOCK_TIMEOUT_SECONDS,
)
from shopify_erpnext_connector.config import (
    ConfigError,
    Environment,
    Secret,
    check_erpnext_url,
    read_secret,
)
from shopify_erpnext_connector.custom_fields import (
    FieldOutcome,
    FieldStatus,
    create_fields,
)
from shopify_erpnext_connector.erpnext import ErpNextClient, ErpNextError
from shopify_erpnext_connector.problems import CLI_NAME
from shopify_erpnext_connector.retry import CALL_WORST_CASE_SECONDS
from shopify_erpnext_connector.service import serve
from shopify_erpnext_connector.store import OrderMode
from shopify_erpnext_connector.worker import PassResult

ENV_VARIABLE = "CONNECTOR_ENV"
SERVE_COMMAND = "serve"
CREATE_FIELDS_COMMAND = "create-fields"
_LOCALHOST = "localhost"
DEFAULT_ENVIRONMENT = Environment.STAGING
REQUEST_TIMEOUT_SECONDS = 30.0
# A mutation's answer can wait for the connector's pass to release its lock.
MUTATION_TIMEOUT_SECONDS = WRITER_LOCK_TIMEOUT_SECONDS + REQUEST_TIMEOUT_SECONDS
# `push` and `rerun` then wait for the pass they asked for.
WAITING_MUTATION_TIMEOUT_SECONDS = MUTATION_TIMEOUT_SECONDS + PASS_WAIT_TIMEOUT_SECONDS
# `order-accept`, `refund-booking`, `work-orders` and `work-orders preview` then
# read ERPNext until their deadline, and the last read started may take its
# worst case.
READING_MUTATION_TIMEOUT_SECONDS = (
    MUTATION_TIMEOUT_SECONDS + ACCEPT_READ_DEADLINE_SECONDS + CALL_WORST_CASE_SECONDS
)
EXIT_FAILURE = 1
_ORDER_HELP = (
    "the order's numeric Shopify ID, or its name such as '#1001'"
    " (quoted: the shell reads an unquoted # as a comment)"
)
# Visible ASCII: what an HTTP header value can carry unchanged.
_HEADER_TOKEN = re.compile(r"[!-~]+")

JsonObject = Mapping[str, object]
_T = TypeVar("_T")


class CliError(Exception):
    """A failure shown to the operator; its message never holds a token."""


def url_variable(environment: Environment) -> str:
    return f"CONNECTOR_{environment.upper()}_URL"


def token_file_variable(environment: Environment) -> str:
    return f"CONNECTOR_{environment.upper()}_TOKEN_FILE"


@dataclass(frozen=True)
class Target:
    """The connector a command talks to."""

    environment: Environment
    url: str
    token_file: Path
    token: Secret


def resolve_target(
    env_option: str | None, environ: Mapping[str, str], *, mutation: bool = False
) -> Target:
    """The target for `--env` (None when not given) and the variables.

    A mutation on production is refused unless `--env` named it, before the
    token is read.
    """
    if env_option is not None:
        environment = Environment(env_option)
    else:
        name = environ.get(ENV_VARIABLE, DEFAULT_ENVIRONMENT)
        try:
            environment = Environment(name)
        except ValueError:
            choices = ", ".join(Environment)
            raise CliError(
                f"{ENV_VARIABLE} is {name!r}, not one of {choices}"
            ) from None
    if mutation and environment is Environment.PRODUCTION and env_option is None:
        raise CliError(
            f"{ENV_VARIABLE} selects production; a command that changes production"
            " needs --env production on the command line"
        )
    url = _variable(environ, url_variable(environment))
    token_file = Path(_variable(environ, token_file_variable(environment)))
    try:
        token = read_secret(token_file)
    except ConfigError as error:
        raise CliError(f"operator token: {error}") from None
    # The transport's error for an illegal header value quotes the value.
    if not _HEADER_TOKEN.fullmatch(token.reveal()):
        raise CliError(
            f"operator token: {token_file} holds characters a bearer token cannot carry"
        )
    return Target(environment, url.rstrip("/"), token_file, token)


def _variable(environ: Mapping[str, str], name: str) -> str:
    value = environ.get(name, "")
    if not value:
        raise CliError(f"{name} is not set")
    return value


def request(
    target: Target,
    path: str,
    *,
    params: Mapping[str, str] | None = None,
    body: JsonObject | None = None,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> JsonObject:
    """GET `path` from the target's API, or POST `body` to it if given.

    The answer must name the target's environment.
    """
    headers = {
        "Authorization": f"Bearer {target.token.reveal()}",
        ENVIRONMENT_HEADER: target.environment,
    }
    try:
        if body is None:
            response = httpx.get(
                target.url + path,
                params=params,
                headers=headers,
                timeout=timeout,
            )
        else:
            response = httpx.post(
                target.url + path,
                json=body,
                headers=headers,
                timeout=timeout,
            )
    # InvalidURL is not an HTTPError.
    except httpx.InvalidURL as error:
        raise CliError(
            f"{url_variable(target.environment)} is not a valid URL: {error}"
        ) from None
    except httpx.HTTPError as error:
        raise CliError(f"cannot reach the connector at {target.url}: {error}") from None
    try:
        document: object = response.json()
    except ValueError:
        document = None
    if not isinstance(document, dict):
        raise CliError(
            f"the connector at {target.url} answered {response.status_code}"
            " without a JSON document"
        )
    serving = document.get("environment")
    if serving != target.environment:
        raise CliError(
            f"the connector at {target.url} serves {serving}, not "
            f"{target.environment}; check {url_variable(target.environment)}"
        )
    if response.status_code == HTTPStatus.UNAUTHORIZED:
        raise CliError(f"the connector rejected the token in {target.token_file}")
    if not response.is_success:
        raise CliError(
            f"the connector answered {response.status_code}: {document.get('error')}"
        )
    return {str(key): value for key, value in document.items()}


def _malformed(key: str) -> CliError:
    return CliError(f"unexpected answer from the connector: bad {key!r}")


def _field(document: JsonObject, key: str, kind: type[_T]) -> _T:
    value = document.get(key)
    if not isinstance(value, kind):
        raise _malformed(key)
    return value


def _optional(document: JsonObject, key: str, kind: type[_T]) -> _T | None:
    return None if document.get(key) is None else _field(document, key, kind)


def _number(document: JsonObject, key: str) -> float:
    value = document.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _malformed(key)
    return value


def _as_object(value: object, key: str) -> JsonObject:
    if not isinstance(value, dict):
        raise _malformed(key)
    return {str(k): v for k, v in value.items()}


def _object(document: JsonObject, key: str) -> JsonObject:
    return _as_object(document.get(key), key)


def _optional_object(document: JsonObject, key: str) -> JsonObject | None:
    return None if document.get(key) is None else _object(document, key)


def _objects(document: JsonObject, key: str) -> list[JsonObject]:
    return [_as_object(value, key) for value in _field(document, key, list)]


def _details(problem: JsonObject) -> dict[str, str]:
    return {name: str(value) for name, value in _object(problem, "details").items()}


def _summary(details: Mapping[str, str]) -> str:
    return "; ".join(f"{name}: {value}" for name, value in details.items())


def _quantity(value: object) -> str:
    if value is None:
        return "-"
    if isinstance(value, float):
        return f"{value:g}"
    return str(value)


_ON = "on"
_OFF = "off"


def _on_off(value: bool) -> str:
    return _ON if value else _OFF


def _environment_line(document: JsonObject) -> str:
    return f"Environment: {_field(document, 'environment', str)}"


def _table(headers: Sequence[str], rows: Sequence[Sequence[str]]) -> list[str]:
    widths = [max(len(row[i]) for row in [headers, *rows]) for i in range(len(headers))]
    return [
        "  ".join(cell.ljust(width) for cell, width in zip(row, widths)).rstrip()
        for row in [headers, *rows]
    ]


def _email_state(problem: JsonObject) -> str:
    email = _object(problem, "email")
    waiting_until = _optional(email, "waiting_until", str)
    if waiting_until is not None:
        state = f"waits until {waiting_until}"
    elif email.get("pending"):
        last = email.get("last_attempt_at") or "never"
        state = f"pending, {email.get('attempts')} attempts, last {last}"
    else:
        state = "not pending"
    communication = email.get("communication")
    if communication is not None:
        state += f", ERPNext Communication {communication}"
    return state


def _render_status(document: JsonObject) -> str:
    last_pass_at = _optional(document, "last_pass_at", str)
    if last_pass_at is None:
        last_pass = "none yet"
    else:
        scope = "full" if _field(document, "last_pass_full", bool) else "incremental"
        last_pass = f"{last_pass_at} ({scope})"
    last_full_pass = _optional(document, "last_full_pass_at", str) or "none yet"
    return "\n".join(
        [
            _environment_line(document),
            f"Dry run: {_on_off(_field(document, 'dry_run', bool))}",
            # A connector older than the CLI does not report it.
            f"Order mode: {_optional(document, 'order_mode', str) or 'unknown'}",
            f"Refund booking: {_refund_booking_state(document)}",
            f"Work Orders: {_work_orders_state(document)}",
            f"Last pass: {last_pass}",
            f"Last full pass: {last_full_pass}",
            f"Push lag: {_number(document, 'push_lag_seconds'):g} s",
            f"Open problems: {_field(document, 'open_problems', int)}",
            f"Unsent emails: {_field(document, 'unsent_emails', int)}",
        ]
    )


def _render_problems(document: JsonObject) -> str:
    problems = _objects(document, "problems")
    lines = [_environment_line(document)]
    if not problems:
        return "\n".join([*lines, "No open problems."])
    lines.append(f"Open problems: {len(problems)}")
    for problem in problems:
        line = f"  {_field(problem, 'key', str)}  opened {problem.get('opened_at')}"
        email = _object(problem, "email")
        waiting_until = _optional(email, "waiting_until", str)
        if waiting_until is not None:
            line += f"  email waits until {waiting_until}"
        elif email.get("pending"):
            line += "  email pending"
        lines.append(line)
    return "\n".join(lines)


def _render_problem(document: JsonObject) -> str:
    problem = _object(document, "problem")
    resolved_at = problem.get("resolved_at") or "no, still open"
    details = [f"  {name}: {value}" for name, value in _details(problem).items()]
    return "\n".join(
        [
            _environment_line(document),
            f"Problem: {_field(problem, 'key', str)}",
            f"Opened: {problem.get('opened_at')}",
            f"Resolved: {resolved_at}",
            *details,
            f"Email: {_email_state(problem)}",
        ]
    )


_BINDING_SECTIONS = (
    ("Unbound variants", "unbound"),
    ("Ambiguous variants", "ambiguous"),
)


def _render_bindings(document: JsonObject) -> str:
    lines = [_environment_line(document)]
    for title, key in _BINDING_SECTIONS:
        problems = _objects(document, key)
        lines.append(f"{title}: {len(problems) or 'none'}")
        lines.extend(
            f"  {problem.get('subject')}  {_summary(_details(problem))}"
            for problem in problems
        )
    changes = _objects(document, "sku_changes")
    lines.append(f"Held SKU changes: {len(changes) or 'none'}")
    lines.extend(_held_line(change) for change in changes)
    return "\n".join(lines)


def _held_line(change: JsonObject) -> str:
    line = (
        f"  {change.get('variant_id')}  was bound to {change.get('bound_item_code')},"
        f" SKU now {change.get('sku') or 'unknown'},"
        f" held since {change.get('detected_at')}"
    )
    accepted = _optional(change, "accepted_sku", str)
    if accepted is not None:
        line += f", accepted {accepted} for the next full pass"
    return line


def _binding_line(document: JsonObject) -> str:
    item_code = _optional(document, "bound_item_code", str)
    if item_code is not None:
        return f"Bound to: {item_code}"
    problem = _optional_object(document, "binding_problem")
    if problem is not None:
        return (
            f"Not bound: {_summary(_details(problem))} (problem {problem.get('key')})"
        )
    change = _optional_object(document, "sku_change")
    if change is None:
        return "Not bound"
    return (
        "Not bound: SKU changed since it was bound to"
        f" {change.get('bound_item_code')} (detected {change.get('detected_at')})"
    )


def _decision_lines(document: JsonObject) -> list[str]:
    decision = _optional_object(document, "decision")
    if decision is None:
        return ["Last decision: none"]
    explanation = _object(decision, "explanation")
    lines = [
        f"Last decision: item {decision.get('item_code')},"
        f" action {decision.get('action')}",
        f"  Decided at: {_field(decision, 'decided_at', str)}",
        *(f"  {name}: {_quantity(value)}" for name, value in explanation.items()),
        f"  Shopify available: {_quantity(decision.get('shopify_available'))}",
        f"  Last pushed: {_quantity(decision.get('last_pushed'))}",
    ]
    if decision.get("note"):
        lines.append(f"  Note: {decision.get('note')}")
    return lines


def _push_line(push: JsonObject) -> str:
    return (
        f"{push.get('attempted_at')}  {push.get('available')}"
        f" (from {_quantity(push.get('change_from'))})  {push.get('outcome')}"
    )


def _history_lines(document: JsonObject) -> list[str]:
    history = _objects(document, "push_history")
    if not history:
        return ["Push history: none"]
    return [
        "Push history, newest first:",
        *(f"  {_push_line(push)}" for push in history),
    ]


def _render_record(document: JsonObject) -> str:
    return "\n".join(
        [
            _environment_line(document),
            f"Variant: {document.get('variant_id')}",
            _binding_line(document),
            *_decision_lines(document),
            *_history_lines(document),
        ]
    )


_REPORT_COLUMNS = (
    ("Variant", "variant_id"),
    ("Item", "item_code"),
    ("Shopify", "shopify_available"),
    ("Computed", "computed"),
    ("Old", "old_formula"),
    ("Actual", "actual_qty"),
    ("Reserved", "reserved_qty"),
    ("Production", "reserved_qty_for_production"),
    ("Planned", "planned_qty"),
    ("Unmirrored", "unmirrored"),
)


def _render_report(document: JsonObject) -> str:
    rows = _objects(document, "rows")
    lines = [_environment_line(document)]
    if not rows:
        return "\n".join([*lines, "No bound variant has been computed yet."])
    headers = [title for title, _ in _REPORT_COLUMNS]
    cells = [[_quantity(row.get(key)) for _, key in _REPORT_COLUMNS] for row in rows]
    return "\n".join([*lines, *_table(headers, cells)])


_ORDER_REPORT_COLUMNS = (
    ("Order", "order"),
    ("Built total", "built_total"),
    ("Shopify total", "shopify_total"),
    ("Built tax", "built_tax"),
    ("Shopify tax", "shopify_tax"),
)


def _render_order_report(document: JsonObject) -> str:
    differing = _objects(document, "differing")
    compared = _field(document, "compared", int)
    matching = _field(document, "matching", int)
    lines = [
        _environment_line(document),
        f"Compared: {compared} (matching {matching}, differing {len(differing)})",
        f"Not comparable: {_field(document, 'not_comparable', int)}",
        f"Blocked: {_field(document, 'blocked', int)}",
    ]
    if not differing:
        return "\n".join([*lines, "Differing: none"])
    headers = [title for title, _ in _ORDER_REPORT_COLUMNS]
    # A tax is null where Shopify's was not compared.
    cells = [
        [str(row.get(key) or "-") for _, key in _ORDER_REPORT_COLUMNS]
        for row in differing
    ]
    return "\n".join(
        [*lines, "Differing:", *(f"  {line}" for line in _table(headers, cells))]
    )


def _render_dry_run(document: JsonObject) -> str:
    on = _field(document, "dry_run", bool)
    if not _field(document, "changed", bool):
        state = f"Dry run: already {_on_off(on)}; nothing changed"
        return "\n".join([_environment_line(document), state])
    return "\n".join(
        [
            _environment_line(document),
            f"Dry run: {_on_off(on)}, was {_on_off(not on)}",
            "This takes effect from the next pass.",
        ]
    )


def _render_accepted_sku_change(document: JsonObject) -> str:
    return "\n".join(
        [
            _environment_line(document),
            f"Accepted SKU {_field(document, 'accepted_sku', str)}"
            f" for {_field(document, 'variant_id', str)},"
            f" which was bound to {_field(document, 'bound_item_code', str)}.",
            "The next full pass binds it by that SKU if the variant still has it.",
        ]
    )


def _unfinished(document: JsonObject, ended_early: str, later: str) -> list[str]:
    """Why the waited-for pass shows nothing, or [] if it completed."""
    try:
        result = PassResult(_field(document, "pass", str))
    except ValueError:
        raise _malformed("pass") from None
    if result is PassResult.COMPLETED:
        return []
    if result is PassResult.ENDED_EARLY:
        return [ended_early, "The connector's log and `status` show why."]
    return [
        "The pass did not end within the connector's wait;"
        " the connector still runs it.",
        later,
    ]


def _render_push(document: JsonObject) -> str:
    lines = [_environment_line(document)]
    variant_id = _optional(document, "variant_id", str)
    if variant_id is None:
        count = _field(document, "item_count", int)
        lines.append(
            f"Marked {count} bound item{'' if count == 1 else 's'} for a push."
        )
        unfinished = _unfinished(
            document,
            "The pass ended early; the pushes may not have happened.",
            "The items stay marked for the next pass.",
        )
        if unfinished:
            return "\n".join([*lines, *unfinished])
        left = _field(document, "still_dirty", int)
        lines.append(
            f"After the pass, {left} still wait{'s' if left == 1 else ''} to be pushed."
            if left
            else "After the pass, none waits to be pushed."
        )
    else:
        lines.append(f"Variant: {variant_id} (item {document.get('item_code')})")
        unfinished = _unfinished(
            document,
            "The pass ended early; the push may not have happened.",
            f"Check `record {variant_id}` later.",
        )
        if unfinished:
            return "\n".join([*lines, *unfinished])
        lines.extend(_decision_lines(document))
        push = _optional_object(document, "push")
        lines.append(f"Newest push: {'none' if push is None else _push_line(push)}")
    if _field(document, "dry_run", bool):
        lines.append("Dry run is on: computed, nothing pushed.")
    return "\n".join(lines)


def _render_rerun(document: JsonObject) -> str:
    key = _field(document, "key", str)
    lines = [_environment_line(document), f"Problem: {key}"]
    unfinished = _unfinished(
        document,
        "The full pass ended early; the problem may not have been rechecked.",
        f"Check `problems show {key}` later.",
    )
    if unfinished:
        return "\n".join([*lines, *unfinished])
    resolved_at = _optional(_object(document, "problem"), "resolved_at", str)
    state = "still open" if resolved_at is None else f"cleared at {resolved_at}"
    lines.append(f"After a full pass: {state}")
    if _field(document, "dry_run", bool):
        lines.append("Dry run is on: rechecked, nothing pushed.")
    return "\n".join(lines)


def _order_line(document: JsonObject) -> str:
    order = _object(document, "order")
    return f"Order: {order.get('name')} ({order.get('order_id')})"


_EVENT_COLUMNS = (
    ("Event", "key"),
    ("Source", "source"),
    ("Kind", "kind"),
    ("Stream", "stream"),
    ("Occurred", "occurred_at"),
    ("Status", "status"),
)


def _events_lines(document: JsonObject) -> list[str]:
    events = _objects(document, "events")
    if not events:
        return ["Events: none"]
    headers = [title for title, _ in _EVENT_COLUMNS]
    rows = [
        [str(event.get(key)) for _, key in _EVENT_COLUMNS[:-1]]
        + [f"{event.get('status')}{', halted' if event.get('halted') else ''}"]
        for event in events
    ]
    return ["Events:", *(f"  {line}" for line in _table(headers, rows))]


def _section(title: str, lines: Sequence[str]) -> list[str]:
    if not lines:
        return [f"{title}: none"]
    return [f"{title}:", *(f"  {line}" for line in lines)]


def _detail_text(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value)


def _record_line(entry: JsonObject) -> str:
    detail = _object(entry, "detail")
    summary = "; ".join(f"{k}: {_detail_text(v)}" for k, v in detail.items())
    who = entry.get("operator") or "connector"
    return f"{entry.get('recorded_at')}  {who}  {entry.get('action')}  {summary}"


def _problem_lines(problem: JsonObject) -> list[str]:
    """The problem, and an open one's details under it."""
    resolved_at = problem.get("resolved_at")
    if resolved_at is not None:
        return [f"{_open_problem_line(problem)}  resolved {resolved_at}"]
    head, *details = _open_problem_lines(problem)
    return [f"{head}  open", *details]


def _open_problem_line(problem: JsonObject) -> str:
    return f"{problem.get('key')}  opened {problem.get('opened_at')}"


def _open_problem_lines(problem: JsonObject) -> list[str]:
    """The open problem, with its details under it."""
    details = [f"  {name}: {value}" for name, value in _details(problem).items()]
    return [_open_problem_line(problem), *details]


def _printable(line: str) -> str:
    """The line with control and format characters escaped, so that they cannot
    drive the terminal."""
    return "".join(
        ch.encode("unicode_escape").decode()
        if ch != "\t" and unicodedata.category(ch).startswith("C")
        else ch
        for ch in line
    )


def _message_lines(message: JsonObject) -> list[str]:
    """When and for which event ERPNext refused, with its text under it."""
    count = message.get("count")
    repeats = (
        f"  {count} times since {message.get('first_recorded_at')}"
        if count != 1
        else ""
    )
    return [
        f"{message.get('recorded_at')}  {message.get('event')}{repeats}",
        *(
            f"  {_printable(line)}"
            for line in _field(message, "message", str).splitlines()
        ),
    ]


def _render_order(document: JsonObject) -> str:
    order = _object(document, "order")
    lines = [
        _environment_line(document),
        _order_line(document),
        f"Created: {order.get('created_at')}",
        f"Classification: {order.get('classification')}",
    ]
    if _field(order, "dry_run", bool):
        lines.append("Recorded in order dry-run: yes")
    lines += [
        f"Sales Order: {order.get('sales_order') or 'none'}",
        f"Sales Invoice: {order.get('sales_invoice') or 'none'}",
        *_events_lines(document),
    ]
    # An older connector answers with the doctype alone.
    documents = [
        f"{d.get('kind') or d.get('doctype')} {d.get('name')}"
        + (f" (for {d.get('event')})" if d.get("event") else "")
        for d in _objects(document, "documents")
    ]
    lines += _section("Documents", documents)
    lines += _section("Record", [_record_line(e) for e in _objects(document, "record")])
    # A connector older than the CLI does not report them.
    if document.get("messages") is None:
        lines.append("ERPNext messages: unknown")
    else:
        messages = [
            line for m in _objects(document, "messages") for line in _message_lines(m)
        ]
        lines += _section("ERPNext messages", messages)
    problems = [
        line for p in _objects(document, "problems") for line in _problem_lines(p)
    ]
    lines += _section("Problems", problems)
    return "\n".join(lines)


def _render_order_rerun(document: JsonObject) -> str:
    lines = [_environment_line(document), _order_line(document)]
    unhalted = _field(document, "unhalted", list)
    if unhalted:
        lines.append(f"Halt cleared: {', '.join(map(str, unhalted))}")
    reset = _field(document, "reset", list)
    if reset:
        lines.append(f"Set back to pending: {', '.join(map(str, reset))}")
    order_id = _object(document, "order").get("order_id")
    unfinished = _unfinished(
        document,
        "The pass ended early; the order may not have been booked.",
        f"Check `order {order_id}` later.",
    )
    if unfinished:
        return "\n".join([*lines, *unfinished])
    lines += _events_lines(document)
    problems = _objects(document, "problems")
    if _field(document, "cleared", bool):
        lines.append("After the pass: cleared")
        # Only notices are left, which close once emailed.
        if problems:
            lines.append("Notices still to be emailed:")
    else:
        lines.append("After the pass: still open")
    lines += [f"  {line}" for p in problems for line in _open_problem_lines(p)]
    return "\n".join(lines)


def _render_order_skip(document: JsonObject) -> str:
    skipped = _field(document, "skipped", list)
    problems = _objects(document, "problems")
    return "\n".join(
        [
            _environment_line(document),
            _order_line(document),
            f"Skipped: {', '.join(map(str, skipped))}",
            *_events_lines(document),
            *_section("Open problems", [_open_problem_line(p) for p in problems]),
        ]
    )


def _accepted_line(accepted: JsonObject) -> str:
    # An older connector answers with the doctype alone.
    kind = accepted.get("kind") or accepted.get("doctype")
    booked = f"{kind} {accepted.get('booked')}"
    name = accepted.get("accepted")
    if name is None:
        return f"{booked}: none"
    totals = ", ".join(f"{k} {v}" for k, v in _object(accepted, "totals").items())
    return f"{booked}: {name}" + (f" ({totals})" if totals else "")


def _render_order_accept(document: JsonObject) -> str:
    accepted = [_accepted_line(d) for d in _objects(document, "documents")]
    problems = _objects(document, "problems")
    return "\n".join(
        [
            _environment_line(document),
            _order_line(document),
            *_section("Accepted as they stand in ERPNext", accepted),
            "The order's documents now match; its divergence is closed.",
            *_section("Open problems", [_open_problem_line(p) for p in problems]),
        ]
    )


def _render_order_mode(document: JsonObject) -> str:
    mode = _field(document, "order_mode", str)
    if not _field(document, "changed", bool):
        state = f"Order mode: already {mode}; nothing changed"
        return "\n".join([_environment_line(document), state])
    lines = [_environment_line(document), f"Order mode: {mode}"]
    started = _optional(document, "dry_run_started_at", str)
    if started is not None:
        lines.append(f"Dry run started: {started}")
    cutover = _optional(document, "cutover_at", str)
    if cutover is not None:
        lines.append(f"Cutover: {cutover}")
    return "\n".join(lines)


def _refund_booking_state(document: JsonObject) -> str:
    # A connector older than the CLI does not report it.
    if "refund_booking_since" not in document:
        return "unknown"
    since = _optional(document, "refund_booking_since", str)
    return _OFF if since is None else f"{_ON} since {since}"


def _work_orders_state(document: JsonObject) -> str:
    # A connector older than the CLI does not report it.
    if "work_orders_since" not in document:
        return "unknown"
    since = _optional(document, "work_orders_since", str)
    return _OFF if since is None else f"{_ON} since {since}"


def _render_work_orders(document: JsonObject) -> str:
    state = _work_orders_state(document)
    if not _field(document, "changed", bool):
        line = f"Work Orders: already {state}; nothing changed"
        return "\n".join([_environment_line(document), line])
    return "\n".join([_environment_line(document), f"Work Orders: {state}"])


def _render_work_orders_preview(document: JsonObject) -> str:
    rows = [
        [
            str(line.get("sales_order")),
            str(line.get("line")),
            str(line.get("item_code")),
            str(line.get("shopify_order_id")),
            _quantity(line.get("undelivered")),
            _quantity(line.get("demand")),
            _quantity(line.get("work_order_qty") or None),
            str(line.get("reason") or ""),
        ]
        for line in _objects(document, "lines")
    ]
    headers = [
        "Sales Order",
        "Line",
        "Item",
        "Shopify order",
        "Undelivered",
        "Needed",
        "Work Order",
        "Why none",
    ]
    unassigned = [
        f"{entry.get('item_code')}  {_quantity(entry.get('qty'))}"
        for entry in _objects(document, "unassigned")
    ]
    return "\n".join(
        [
            _environment_line(document),
            f"Work Orders: {_work_orders_state(document)}",
            *_passes_make_none(document),
            *_section("Lines", _table(headers, rows) if rows else []),
            *_section("Shortfall no line can take, not built", unassigned),
        ]
    )


def _passes_make_none(document: JsonObject) -> list[str]:
    """Why no pass makes the previewed Work Orders, if none does."""
    mode = _optional(document, "order_mode", str)
    why = [
        reason
        for reason, applies in (
            (
                "Work Orders are off",
                _optional(document, "work_orders_since", str) is None,
            ),
            (f"order mode is {mode}", mode not in (None, "on")),
            ("dry-run is on", _optional(document, "dry_run", bool) is True),
        )
        if applies
    ]
    return [f"Passes make none: {', '.join(why)}"] if why else []


def _render_refund_booking(document: JsonObject) -> str:
    state = _refund_booking_state(document)
    if not _field(document, "changed", bool):
        line = f"Refund booking: already {state}; nothing changed"
        return "\n".join([_environment_line(document), line])
    lines = [_environment_line(document), f"Refund booking: {state}"]
    manual = _field(document, "manual", list)
    if manual:
        lines.append(
            "Left as manual, as their refunds or edits adding units were waiting:"
        )
        lines += [f"  {key}" for key in manual]
    return "\n".join(lines)


def _order_mode(values: Mapping[str, object]) -> JsonObject:
    cutover = values.get("cutover")
    body = {"mode": str(values["mode"])}
    return body if cutover is None else body | {"cutover": str(cutover)}


def _check_cutover(values: Mapping[str, object], document: JsonObject) -> None:
    """A connector older than the CLI ignores a given cutover and records the
    moment the command ran: refuse to report that as success."""
    given = values.get("cutover")
    if given is None:
        return
    applied = _optional(document, "cutover_at", str)
    moment = None if applied is None else _moment(applied)
    if moment is None or moment != _moment(str(given)):
        raise CliError(
            f"the connector did not apply the given cutover {given}; it recorded"
            f" {applied}. The connector may be older than this CLI"
        )


def _moment(value: str) -> datetime | None:
    """`value` as an aware instant, or None if it is not one."""
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        return None
    return moment if moment.utcoffset() is not None else None


@dataclass(frozen=True)
class _Read:
    """A read command: the API path, its parameters and the text rendering."""

    mutation: ClassVar[bool] = False
    path: str
    render: Callable[[JsonObject], str]
    params: Callable[[Mapping[str, object]], dict[str, str]] = lambda _: {}
    timeout: float = REQUEST_TIMEOUT_SECONDS

    def send(self, target: Target, values: Mapping[str, object]) -> JsonObject:
        return request(
            target, self.path, params=self.params(values), timeout=self.timeout
        )


@dataclass(frozen=True)
class _Write:
    """A mutation: the API path, its JSON body, the text rendering, and how
    long to wait for the answer."""

    mutation: ClassVar[bool] = True
    path: str
    render: Callable[[JsonObject], str]
    body: Callable[[Mapping[str, object]], JsonObject]
    timeout: float = MUTATION_TIMEOUT_SECONDS
    # Raises CliError when the answer shows the request was not carried out.
    check: Callable[[Mapping[str, object], JsonObject], None] = lambda _v, _d: None

    def send(self, target: Target, values: Mapping[str, object]) -> JsonObject:
        document = request(
            target, self.path, body=self.body(values), timeout=self.timeout
        )
        self.check(values, document)
        return document


def _parser() -> argparse.ArgumentParser:
    # SUPPRESS leaves an option unset unless given, so it can go before or
    # after a command, and a given --env can be told from a default one.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--env",
        choices=list(Environment),
        default=argparse.SUPPRESS,
        help=f"the connector's environment (default: ${ENV_VARIABLE}, else "
        f"{DEFAULT_ENVIRONMENT})",
    )
    common.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="print the API's JSON answer",
    )
    parser = argparse.ArgumentParser(prog=CLI_NAME, parents=[common])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(SERVE_COMMAND, help="run the connector service")
    status = commands.add_parser(
        "status", parents=[common], help="last pass, push lag, dry-run and problems"
    )
    status.set_defaults(call=_Read("/status", _render_status))
    problems = commands.add_parser(
        "problems", parents=[common], help="list open problems, or show one"
    )
    problems.set_defaults(call=_Read("/problems", _render_problems))
    show = problems.add_subparsers(dest="action").add_parser(
        "show", parents=[common], help="show one problem, open or resolved"
    )
    show.add_argument("key", help="the problem's kind:subject, as its email names it")
    show.set_defaults(
        call=_Read("/problem", _render_problem, lambda v: {"key": str(v["key"])})
    )
    bindings = commands.add_parser(
        "bindings",
        parents=[common],
        help="unbound and ambiguous variants, and variants held after a SKU change",
    )
    bindings.set_defaults(call=_Read("/bindings", _render_bindings))
    accept = bindings.add_subparsers(dest="action").add_parser(
        "accept-sku-change",
        parents=[common],
        help="let a variant held after its SKU changed bind by the SKU"
        " `bindings` shows",
    )
    accept.add_argument("variant", help="the variant's GID")
    accept.add_argument(
        "sku",
        help="the SKU `bindings` shows; refused if the variant's SKU changed since",
    )
    accept.set_defaults(
        call=_Write(
            "/bindings/accept-sku-change",
            _render_accepted_sku_change,
            lambda v: {"variant": str(v["variant"]), "sku": str(v["sku"])},
        )
    )
    record = commands.add_parser(
        "record",
        parents=[common],
        help="a variant's sellable stock explanation and push history",
    )
    record.add_argument("variant", help="the variant's GID")
    record.set_defaults(
        call=_Read("/record", _render_record, lambda v: {"variant": str(v["variant"])})
    )
    commands.add_parser(
        "report", parents=[common], help="the cutover dry-run comparison"
    ).set_defaults(call=_Read("/report", _render_report))
    dry_run = commands.add_parser(
        "dry-run", parents=[common], help="turn dry-run on or off from the next pass"
    )
    dry_run.add_argument("state", choices=[_ON, _OFF])
    dry_run.set_defaults(
        call=_Write("/dry-run", _render_dry_run, lambda v: {"on": v["state"] == _ON})
    )
    push = commands.add_parser(
        "push",
        parents=[common],
        help="compute and push a variant, or every bound variant, now",
    )
    push_target = push.add_mutually_exclusive_group(required=True)
    push_target.add_argument("variant", nargs="?", help="the variant's GID")
    push_target.add_argument(
        "--all", action="store_true", help="push every bound variant"
    )
    push.set_defaults(
        call=_Write(
            "/push",
            _render_push,
            lambda v: {"all": True} if v["all"] else {"variant": str(v["variant"])},
            WAITING_MUTATION_TIMEOUT_SECONDS,
        )
    )
    rerun = commands.add_parser(
        "rerun",
        parents=[common],
        help="run a full pass now and report whether a problem is still open",
    )
    rerun.add_argument("key", help="the problem's kind:subject")
    rerun.set_defaults(
        call=_Write(
            "/rerun",
            _render_rerun,
            lambda v: {"key": str(v["key"])},
            WAITING_MUTATION_TIMEOUT_SECONDS,
        )
    )
    order = commands.add_parser(
        "order",
        parents=[common],
        help="an order's events, ERPNext documents, record, ERPNext messages"
        " and problems",
    )
    order.add_argument("order", help=_ORDER_HELP)
    order.set_defaults(
        call=_Read("/order", _render_order, lambda v: {"order": str(v["order"])})
    )
    commands.add_parser(
        "order-report",
        parents=[common],
        help="the order dry-run comparison of built totals with Shopify's",
    ).set_defaults(call=_Read("/order-report", _render_order_report))
    order_rerun = commands.add_parser(
        "order-rerun",
        parents=[common],
        help="clear an order's halt and book it now, then report its problems",
    )
    order_rerun.add_argument("order", help=_ORDER_HELP)
    order_rerun.set_defaults(
        call=_Write(
            "/order/rerun",
            _render_order_rerun,
            lambda v: {"order": str(v["order"])},
            WAITING_MUTATION_TIMEOUT_SECONDS,
        )
    )
    order_skip = commands.add_parser(
        "order-skip",
        parents=[common],
        help="mark an order's failed event handled, so booking moves past it",
    )
    order_skip.add_argument("order", help=_ORDER_HELP)
    order_skip.add_argument("event", help="the event's key, as `order` shows it")
    order_skip.add_argument(
        "--reason", required=True, help="why the event is skipped, for the record"
    )
    order_skip.set_defaults(
        call=_Write(
            "/order/skip",
            _render_order_skip,
            lambda v: {
                "order": str(v["order"]),
                "event": str(v["event"]),
                "reason": str(v["reason"]),
            },
        )
    )
    order_accept = commands.add_parser(
        "order-accept",
        parents=[common],
        help="accept an order's documents as corrected in ERPNext, closing"
        " its divergence",
    )
    order_accept.add_argument("order", help=_ORDER_HELP)
    order_accept.set_defaults(
        call=_Write(
            "/order/accept",
            _render_order_accept,
            lambda v: {"order": str(v["order"])},
            READING_MUTATION_TIMEOUT_SECONDS,
        )
    )
    order_mode = commands.add_parser(
        "order-mode",
        parents=[common],
        help="turn order intake and booking off, to dry-run or on",
    )
    order_mode.add_argument("mode", choices=list(OrderMode))
    order_mode.add_argument(
        "--cutover",
        help="with on: the cutover time, ISO 8601 with a UTC offset such as"
        " 2026-12-01T09:30:00+02:00 (default: now, or the current cutover"
        " when orders were on before); not in the future and not earlier"
        " than the current cutover",
    )
    order_mode.set_defaults(
        call=_Write(
            "/order-mode", _render_order_mode, _order_mode, check=_check_cutover
        )
    )
    refund_booking = commands.add_parser(
        "refund-booking",
        parents=[common],
        help="book refunds, cancellations and edits that remove units or swap"
        " shipping from now on (on), or leave them to the operator again (off)",
    )
    refund_booking.add_argument("state", choices=[_ON, _OFF])
    refund_booking.set_defaults(
        call=_Write(
            "/refund-booking",
            _render_refund_booking,
            lambda v: {"on": v["state"] == _ON},
            READING_MUTATION_TIMEOUT_SECONDS,
        )
    )
    work_orders = commands.add_parser(
        "work-orders",
        parents=[common],
        help="switch automatic Work Orders on or off, or preview them",
    ).add_subparsers(dest="action", required=True)
    for state, what in (
        (
            _ON,
            "on from now, once ERPNext lets the connector create and submit them and"
            " the Manufacture entries it books against them, and the company has a"
            " default operating cost account",
        ),
        (_OFF, "off"),
    ):
        work_orders.add_parser(
            state, parents=[common], help=f"switch automatic Work Orders {what}"
        ).set_defaults(
            call=_Write(
                "/work-orders",
                _render_work_orders,
                lambda _v, on=state == _ON: {"on": on},
                READING_MUTATION_TIMEOUT_SECONDS,
            )
        )
    work_orders.add_parser(
        "preview",
        parents=[common],
        help="the Work Orders a pass would make now for each open order line"
        " of a build-to-order Item, and why the others get none",
    ).set_defaults(
        call=_Read(
            "/work-orders/preview",
            _render_work_orders_preview,
            timeout=READING_MUTATION_TIMEOUT_SECONDS,
        )
    )
    fields = commands.add_parser(
        CREATE_FIELDS_COMMAND,
        help="create the connector's custom fields in ERPNext, as an ERPNext"
        " administrator",
        description="Create the custom fields the connector needs in the ERPNext"
        " at --erpnext-url, talking to ERPNext directly rather than to a"
        " connector. Fields that exist are left as they are and reported, with"
        " any property that differs from the connector's definition. If ERPNext"
        " restricts the administrator to certain IP addresses, run it from one"
        " of them. Exits non-zero if any field could not be created or its"
        " create has an unknown outcome.",
    )
    fields.add_argument(
        "--erpnext-url",
        required=True,
        help="the ERPNext base URL, such as https://erpnext.example.com; the"
        " command writes to this ERPNext",
    )
    fields.add_argument(
        "--api-key-file",
        type=Path,
        required=True,
        help="file holding an ERPNext administrator's API key",
    )
    fields.add_argument(
        "--api-secret-file",
        type=Path,
        required=True,
        help="file holding that administrator's API secret",
    )
    fields.add_argument(
        "--allow-http",
        action="store_true",
        help="accept an http:// --erpnext-url to a host other than this machine,"
        " sending the administrator's API key and secret unencrypted",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _parser()
    values = vars(parser.parse_args(argv))
    env_option = values.get("env")
    if values["command"] == SERVE_COMMAND:
        if env_option is not None:
            parser.error("serve takes its environment from its configuration")
        if values.get("json"):
            parser.error("serve has no --json output")
        return serve()
    if values["command"] == CREATE_FIELDS_COMMAND:
        if env_option is not None or values.get("json"):
            parser.error(
                f"{CREATE_FIELDS_COMMAND} talks to ERPNext, not to a connector;"
                " it takes no --env or --json"
            )
        return _create_fields(values)
    call: _Read | _Write = values["call"]
    try:
        target = resolve_target(
            env_option if isinstance(env_option, str) else None,
            os.environ,
            mutation=call.mutation,
        )
    except CliError as error:
        return _fail(str(error))
    try:
        document = call.send(target, values)
        output = (
            json.dumps(document, indent=2)
            if values.get("json")
            else call.render(document)
        )
    except CliError as error:
        # Named so that an answer such as "no problem" cannot be read as
        # coming from the environment the operator meant to ask.
        return _fail(f"{target.environment}: {error}")
    print(output)
    return os.EX_OK


def _create_fields(values: Mapping[str, object]) -> int:
    try:
        url = check_erpnext_url(str(values["erpnext_url"]))
    except ValueError as error:
        return _fail(f"--erpnext-url {error}")
    parts = urlsplit(url)
    if (
        parts.scheme == "http"
        and not values["allow_http"]
        and not _loopback(parts.hostname)
    ):
        return _fail(
            "--erpnext-url is http: the administrator's API key and secret would"
            " be sent unencrypted; use https, or pass --allow-http if the network"
            " to ERPNext is trusted"
        )
    try:
        api_key = _header_secret(Path(str(values["api_key_file"])), "API key")
        api_secret = _header_secret(Path(str(values["api_secret_file"])), "API secret")
    except CliError as error:
        return _fail(str(error))
    with httpx.Client(base_url=url, timeout=REQUEST_TIMEOUT_SECONDS) as http:
        erpnext = ErpNextClient(url, api_key, api_secret, http)
        try:
            outcomes = create_fields(erpnext)
        except ErpNextError as error:
            return _fail(f"cannot read ERPNext's custom fields: {error}")
    for outcome in outcomes:
        print(_field_line(outcome))
    failed = sum(outcome.status is FieldStatus.FAILED for outcome in outcomes)
    unknown = sum(outcome.status is FieldStatus.UNKNOWN for outcome in outcomes)
    problems: list[str] = []
    if failed:
        noun = "field" if failed == 1 else "fields"
        problems.append(f"{failed} {noun} could not be created")
    if unknown:
        noun = "field has" if unknown == 1 else "fields have"
        problems.append(
            f"{unknown} {noun} an unknown outcome,"
            f" run {CREATE_FIELDS_COMMAND} again to check"
        )
    if problems:
        return _fail("; ".join(problems))
    return os.EX_OK


def _loopback(host: str | None) -> bool:
    if host == _LOCALHOST:
        return True
    try:
        return ipaddress.ip_address(host or "").is_loopback
    except ValueError:
        return False


def _header_secret(path: Path, what: str) -> Secret:
    """The secret in `path`, refused if an HTTP header cannot carry it."""
    try:
        secret = read_secret(path)
    except ConfigError as error:
        raise CliError(f"{what}: {error}") from None
    # The transport's error for an illegal header value quotes the value.
    if not _HEADER_TOKEN.fullmatch(secret.reveal()):
        raise CliError(f"{what}: {path} holds characters a header cannot carry")
    return secret


def _field_line(outcome: FieldOutcome) -> str:
    line = f"{outcome.doctype} {outcome.fieldname}: {outcome.status}"
    if not outcome.notes:
        return line
    notes = "; ".join(outcome.notes)
    if outcome.status is FieldStatus.EXISTS:
        return f"{line}, differs: {notes}"
    return f"{line}: {notes}"


def _fail(message: str) -> int:
    print(f"{CLI_NAME}: {message}", file=sys.stderr)
    return EXIT_FAILURE
