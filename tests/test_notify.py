import json
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from helpers import (
    EMAIL_RECIPIENT,
    EMAIL_SENDER,
    ERPNEXT_URL,
    make_config,
    make_orders_config,
)

from shopify_erpnext_connector.config import Config, Environment
from shopify_erpnext_connector.erpnext import MAX_ATTEMPTS, ErpNextClient
from shopify_erpnext_connector.manufacture import EntryState
from shopify_erpnext_connector.notify import (
    EMAIL_RETRY_INTERVAL,
    KIND_TEXTS,
    MAKE_METHOD,
    MAX_EMAIL_ATTEMPTS,
    OPERATIONS_URL,
    render_body,
    send_pending,
)
from shopify_erpnext_connector.problems import (
    COVERED_BY_CONTEXT,
    ENTRIES_CONTEXT,
    ORDER_SUBJECT_KINDS,
    UNCOVERED_CONTEXT,
    VARIANT_SUBJECT_KINDS,
    Problem,
    ProblemKind,
    StoredProblem,
    count_unsent_emails,
    get_problem,
    record_check,
)
from shopify_erpnext_connector.store import open_store

NOW = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
ORDERS = make_orders_config()
VARIANT = "gid://shopify/ProductVariant/1001"
OTHER_VARIANT = "gid://shopify/ProductVariant/1002"
# run_pass sends from production by default.
SHOW_COMMAND = (
    f"shopify-erpnext-connector --env production problems show unbound_sku:{VARIANT}"
)
ONE_SECOND = timedelta(seconds=1)
COMMUNICATION_PATH = "/api/resource/Communication"


class FakeErpNext:
    """The parts of ERPNext problem emails use: `make` and Communication reads.

    `make_outcome` decides how a `make` call behaves, unless `make_outcomes`
    still holds per-call outcomes, which are used first, in order:
    - "sent": commits the Communication, delivers it and returns its name;
    - "queued": commits it with the given `queued_status` and returns its name;
    - "500": commits it Not Sent and answers 500, as a failed SMTP login does;
    - "unreachable": the connection is refused and nothing is committed.
    """

    def __init__(self) -> None:
        self.make_outcome = "sent"
        self.make_outcomes: list[str] = []
        self.queued_status = "Not Sent"
        self.communications: dict[str, dict[str, object]] = {}
        self.make_calls: list[dict[str, object]] = []
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == f"/api/method/{MAKE_METHOD}":
            return self._make(request)
        if request.url.path.startswith(COMMUNICATION_PATH + "/"):
            name = request.url.path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"data": self.communications[name]})
        return httpx.Response(404, json={})

    def set_status(self, name: str, status: str) -> None:
        self.communications[name]["delivery_status"] = status

    def only_communication(self) -> dict[str, object]:
        (doc,) = self.communications.values()
        return doc

    def _make(self, request: httpx.Request) -> httpx.Response:
        outcome = self.make_outcomes.pop(0) if self.make_outcomes else self.make_outcome
        if outcome == "unreachable":
            raise httpx.ConnectError("connection refused", request=request)
        body = json.loads(request.content)
        self.make_calls.append(body)
        name = f"comm{len(self.communications) + 1:04d}"
        status = {"sent": "Sent", "500": "Not Sent"}.get(outcome, self.queued_status)
        self.communications[name] = {
            "name": name,
            "subject": body["subject"],
            "delivery_status": status,
        }
        if outcome == "500":
            return httpx.Response(500, json={"exc_type": "SMTPAuthenticationError"})
        return httpx.Response(200, json={"message": {"name": name}})


def unbound(subject: str = VARIANT, sku: str = "TEST-SKU-001") -> Problem:
    return Problem(
        kind=ProblemKind.UNBOUND_SKU,
        subject=subject,
        details={"SKU": sku, "Variant": "Test product / Default"},
    )


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "connector.sqlite3"


@pytest.fixture
def store(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_store(db_path)
    yield connection
    connection.close()


@pytest.fixture
def erpnext() -> FakeErpNext:
    return FakeErpNext()


def run_pass(
    store: sqlite3.Connection,
    erpnext: FakeErpNext,
    found: list[Problem],
    *,
    kind: ProblemKind = ProblemKind.UNBOUND_SKU,
    config: Config | None = None,
    now: datetime = NOW,
) -> None:
    config = config or make_config(
        environment=Environment.PRODUCTION, email_enabled=True
    )
    record_check(store, kind, found, now)
    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(erpnext))
    client = ErpNextClient.from_config(config, http, sleep=lambda _: None)
    send_pending(store, client, config, now)


def email_attempts(store: sqlite3.Connection) -> int:
    stored = get_problem(store, ProblemKind.UNBOUND_SKU, VARIANT)
    assert stored is not None
    return stored.email_attempts


def is_pending(store: sqlite3.Connection, subject: str = VARIANT) -> bool:
    stored = get_problem(store, ProblemKind.UNBOUND_SKU, subject)
    assert stored is not None
    return stored.email_pending


def test_new_problem_sends_one_email_with_the_cli_command(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    run_pass(store, erpnext, [unbound()])

    (call,) = erpnext.make_calls
    assert call["recipients"] == EMAIL_RECIPIENT
    assert call["sender"] == EMAIL_SENDER
    assert call["send_email"] == 1
    assert call["communication_medium"] == "Email"
    assert call["sent_or_received"] == "Sent"
    assert SHOW_COMMAND in str(call["content"])
    assert "TEST-SKU-001" in str(call["content"])
    assert call["subject"] == f"[production] Unbound Shopify variant: {VARIANT}"
    assert not is_pending(store)


def test_email_is_not_filed_against_a_document(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    run_pass(store, erpnext, [unbound()])

    (call,) = erpnext.make_calls
    assert "doctype" not in call
    assert "name" not in call


def test_same_problem_on_the_next_pass_sends_nothing(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    run_pass(store, erpnext, [unbound()])
    requests_after_first = len(erpnext.requests)

    run_pass(store, erpnext, [unbound()])

    assert len(erpnext.make_calls) == 1
    assert len(erpnext.requests) == requests_after_first


def test_changed_fingerprint_sends_one_update(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    run_pass(store, erpnext, [unbound()])

    run_pass(store, erpnext, [unbound(sku="TEST-SKU-002")])
    run_pass(store, erpnext, [unbound(sku="TEST-SKU-002")])

    assert len(erpnext.make_calls) == 2
    assert "TEST-SKU-002" in str(erpnext.make_calls[1]["content"])


def test_resolved_problem_that_reopens_sends_again(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    run_pass(store, erpnext, [unbound()])
    run_pass(store, erpnext, [])
    assert len(erpnext.make_calls) == 1

    run_pass(store, erpnext, [unbound()])

    assert len(erpnext.make_calls) == 2


def test_restart_does_not_re_email(db_path: Path, erpnext: FakeErpNext) -> None:
    first = open_store(db_path)
    run_pass(first, erpnext, [unbound()])
    first.close()

    second = open_store(db_path)
    run_pass(second, erpnext, [unbound()])
    second.close()

    assert len(erpnext.make_calls) == 1


def test_unreachable_erpnext_keeps_the_email_pending_until_a_later_pass(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    erpnext.make_outcome = "unreachable"
    run_pass(store, erpnext, [unbound()])
    assert erpnext.make_calls == []
    assert is_pending(store)

    erpnext.make_outcome = "sent"
    run_pass(store, erpnext, [unbound()], now=NOW + EMAIL_RETRY_INTERVAL)

    assert len(erpnext.make_calls) == 1
    assert not is_pending(store)


def test_unreachable_erpnext_stops_the_pass(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    erpnext.make_outcome = "unreachable"

    run_pass(store, erpnext, [unbound(), unbound(OTHER_VARIANT)])

    make_attempts = [
        r for r in erpnext.requests if r.url.path == f"/api/method/{MAKE_METHOD}"
    ]
    # One problem's attempts (the client retries refused connections), not two.
    assert len(make_attempts) == MAX_ATTEMPTS


def test_failed_send_moves_on_to_the_next_problem(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    erpnext.make_outcomes = ["500", "sent"]

    run_pass(store, erpnext, [unbound(), unbound(OTHER_VARIANT)])

    assert [call["subject"] for call in erpnext.make_calls] == [
        f"[production] Unbound Shopify variant: {VARIANT}",
        f"[production] Unbound Shopify variant: {OTHER_VARIANT}",
    ]
    assert erpnext.communications["comm0002"]["delivery_status"] == "Sent"
    assert not is_pending(store, OTHER_VARIANT)
    assert is_pending(store)
    assert email_attempts(store) == 1


def test_delivery_not_sent_keeps_the_email_pending_and_counted(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    erpnext.make_outcome = "queued"
    run_pass(store, erpnext, [unbound()])

    assert is_pending(store)
    assert count_unsent_emails(store, ORDERS, NOW) == 1

    erpnext.set_status("comm0001", "Sent")
    run_pass(store, erpnext, [unbound()])

    assert len(erpnext.make_calls) == 1
    assert not is_pending(store)
    assert count_unsent_emails(store, ORDERS, NOW) == 0


def test_email_read_before_its_status_was_seen_counts_as_delivered(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    erpnext.make_outcome = "queued"
    run_pass(store, erpnext, [unbound()])

    # With Track Email Status on, opening the email turns Sent into Read.
    erpnext.set_status("comm0001", "Read")
    run_pass(store, erpnext, [unbound()])

    assert len(erpnext.make_calls) == 1
    assert not is_pending(store)


@pytest.mark.parametrize("given_up", ["Error", "Expired"])
def test_delivery_that_failed_for_good_is_sent_again_as_a_new_attempt(
    store: sqlite3.Connection, erpnext: FakeErpNext, given_up: str
) -> None:
    erpnext.make_outcome = "queued"
    erpnext.queued_status = given_up
    run_pass(store, erpnext, [unbound()])
    assert is_pending(store)

    erpnext.make_outcome = "sent"
    run_pass(store, erpnext, [unbound()], now=NOW + EMAIL_RETRY_INTERVAL)

    assert len(erpnext.make_calls) == 2
    assert email_attempts(store) == 2
    assert not is_pending(store)


def test_server_error_is_retried_only_after_the_retry_interval(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    erpnext.make_outcome = "500"
    run_pass(store, erpnext, [unbound()])
    assert is_pending(store)

    erpnext.make_outcome = "sent"
    run_pass(store, erpnext, [unbound()], now=NOW + EMAIL_RETRY_INTERVAL - ONE_SECOND)
    assert len(erpnext.make_calls) == 1

    run_pass(store, erpnext, [unbound()], now=NOW + EMAIL_RETRY_INTERVAL)

    assert len(erpnext.make_calls) == 2
    assert not is_pending(store)


def test_no_email_after_the_attempts_run_out_and_it_counts_as_unsent(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    erpnext.make_outcome = "500"

    for attempt in range(MAX_EMAIL_ATTEMPTS + 2):
        run_pass(store, erpnext, [unbound()], now=NOW + attempt * EMAIL_RETRY_INTERVAL)

    assert len(erpnext.make_calls) == MAX_EMAIL_ATTEMPTS
    assert is_pending(store)
    assert count_unsent_emails(store, ORDERS, NOW) == 1


def test_changed_fingerprint_resets_the_attempts(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    erpnext.make_outcome = "500"
    for attempt in range(MAX_EMAIL_ATTEMPTS):
        run_pass(store, erpnext, [unbound()], now=NOW + attempt * EMAIL_RETRY_INTERVAL)
    after_exhausted = NOW + MAX_EMAIL_ATTEMPTS * EMAIL_RETRY_INTERVAL

    erpnext.make_outcome = "sent"
    run_pass(store, erpnext, [unbound(sku="TEST-SKU-002")], now=after_exhausted)

    assert len(erpnext.make_calls) == MAX_EMAIL_ATTEMPTS + 1
    assert not is_pending(store)


def test_attempts_survive_a_restart(db_path: Path, erpnext: FakeErpNext) -> None:
    erpnext.make_outcome = "500"
    first = open_store(db_path)
    run_pass(first, erpnext, [unbound()])
    first.close()

    erpnext.make_outcome = "sent"
    second = open_store(db_path)
    run_pass(second, erpnext, [unbound()], now=NOW + ONE_SECOND)
    assert len(erpnext.make_calls) == 1

    run_pass(second, erpnext, [unbound()], now=NOW + EMAIL_RETRY_INTERVAL)
    assert len(erpnext.make_calls) == 2
    assert email_attempts(second) == 2
    second.close()


def test_staging_email_command_asks_staging(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    staging = make_config(environment=Environment.STAGING, email_enabled=True)

    run_pass(store, erpnext, [unbound()], config=staging)

    (call,) = erpnext.make_calls
    assert SHOW_COMMAND.replace("production", "staging") in str(call["content"])


def test_sending_disabled_records_the_problem_without_calling_erpnext(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    run_pass(
        store,
        erpnext,
        [unbound()],
        config=make_config(environment=Environment.PRODUCTION),
    )

    assert erpnext.requests == []
    assert is_pending(store)
    assert count_unsent_emails(store, ORDERS, NOW) == 1


def test_resolved_problem_is_not_sent(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    disabled = make_config(environment=Environment.PRODUCTION)
    run_pass(store, erpnext, [unbound()], config=disabled)

    run_pass(store, erpnext, [])

    assert erpnext.requests == []


def test_shopify_values_are_escaped_in_the_email(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    run_pass(store, erpnext, [unbound(sku="<script>alert(1)</script>")])

    content = str(erpnext.make_calls[0]["content"])
    assert "<script>" not in content
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in content


def test_subject_line_escapes_the_problem_subject(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    run_pass(store, erpnext, [unbound(subject="<b>1001</b>")])

    subject = str(erpnext.make_calls[0]["subject"])
    assert "<b>" not in subject
    assert "&lt;b&gt;1001&lt;/b&gt;" in subject


def test_oversell_email_names_the_order_numbers_and_the_item(
    store: sqlite3.Connection,
) -> None:
    oversell = Problem(
        kind=ProblemKind.OVERSELL,
        subject=VARIANT,
        details={
            "Item": "TEST-ITEM-001",
            "Short by": "2",
            "Newest Shopify orders": "#1001, #1002",
        },
    )
    record_check(store, ProblemKind.OVERSELL, [oversell], NOW)
    stored = get_problem(store, ProblemKind.OVERSELL, VARIANT)
    assert stored is not None

    body = render_body(stored, Environment.PRODUCTION)

    assert "#1001, #1002" in body
    assert "TEST-ITEM-001" in body


def test_email_names_what_is_wrong_and_the_action(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    run_pass(store, erpnext, [unbound()])

    content = str(erpnext.make_calls[0]["content"])
    assert "What is wrong" in content
    assert "How it resolves" in content
    assert "What to do" not in content


def test_outcome_for_an_outdated_version_does_not_clear_the_update(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    erpnext.make_outcome = "queued"
    run_pass(store, erpnext, [unbound()])

    record_check(store, ProblemKind.UNBOUND_SKU, [unbound(sku="TEST-SKU-002")], NOW)
    erpnext.set_status("comm0001", "Sent")
    erpnext.make_outcome = "sent"
    run_pass(store, erpnext, [unbound(sku="TEST-SKU-002")])

    assert len(erpnext.make_calls) == 2
    assert not is_pending(store)


def test_queued_email_is_rechecked_each_pass_without_resending(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    erpnext.make_outcome = "queued"
    erpnext.queued_status = "Sending"

    for attempt in range(MAX_EMAIL_ATTEMPTS + 1):
        run_pass(store, erpnext, [unbound()], now=NOW + attempt * EMAIL_RETRY_INTERVAL)

    assert len(erpnext.make_calls) == 1
    assert email_attempts(store) == 1
    assert count_unsent_emails(store, ORDERS, NOW) == 1

    erpnext.set_status("comm0001", "Sent")
    run_pass(
        store,
        erpnext,
        [unbound()],
        now=NOW + (MAX_EMAIL_ATTEMPTS + 1) * EMAIL_RETRY_INTERVAL,
    )

    assert not is_pending(store)


def test_every_problem_kind_has_email_texts() -> None:
    assert set(KIND_TEXTS) == set(ProblemKind)


# Phrases and sentence openings that would ask the reader to do work by hand.
MANUAL_PHRASES = (
    "by hand",
    "manually",
    "hand-made",
    "you ",
    "your ",
    "please",
    "make sure",
    "should",
)
IMPERATIVES = (
    "Book",
    "Build",
    "Cancel",
    "Check",
    "Close",
    "Compare",
    "Confirm",
    "Correct",
    "Create",
    "Finish",
    "Fix",
    "Give",
    "Handle",
    "Reopen",
    "Report",
    "Restore",
    "Resume",
    "Run",
    "Set",
    "Settle",
    "Submit",
    "Tell",
    "Use",
)


def kind_texts(kind: ProblemKind) -> list[str]:
    text = KIND_TEXTS[kind]
    return [text.what_is_wrong, text.how_it_resolves, text.closing]


@pytest.mark.parametrize("kind", list(ProblemKind))
def test_no_email_text_asks_for_manual_work(kind: ProblemKind) -> None:
    for text in kind_texts(kind):
        for phrase in MANUAL_PHRASES:
            assert phrase not in text.lower(), (kind, phrase)
        sentences = re.split(r"(?<=[.:;])\s+", text)
        for sentence in sentences:
            assert sentence.split(" ", 1)[0] not in IMPERATIVES, (kind, sentence)


@pytest.mark.parametrize("kind", list(ProblemKind))
def test_every_email_gives_context_how_it_resolves_and_its_commands(
    kind: ProblemKind,
) -> None:
    text = KIND_TEXTS[kind]
    problem = stored(kind, "1001", {})

    body = render_body(problem, Environment.STAGING)

    assert "in its staging environment" in body
    assert "books Shopify orders in ERPNext" in body
    assert "keeps Shopify's stock in line with ERPNext" in body
    assert f'<a href="{OPERATIONS_URL}">' in body
    assert f"<strong>How it resolves:</strong> {text.how_it_resolves}" in body
    assert "What to do" not in body
    rerun = "<p>Re-run: <code>shopify-erpnext-connector --env staging order-rerun 1001"
    assert (rerun in body) == text.rerun
    assert ("<p>Skip the halted event: <code>" in body) == text.skip
    assert ("<p>Accept a deliberate correction: <code>" in body) == text.accept
    for command in ("order-rerun", "order-skip", "order-accept"):
        if command in body:
            assert command in text.how_it_resolves


ORDER_DETAILS = "The Details command prints the connector's full record of this "
PROBLEM_DETAILS = (
    "The Details command shows this problem, open or resolved, with its email state."
)
RECORD_SHOWN = "The Record command shows the variant's sellable stock explanation"


@pytest.mark.parametrize("kind", sorted(ORDER_SUBJECT_KINDS))
def test_an_order_email_says_details_prints_the_order_record(
    kind: ProblemKind,
) -> None:
    body = render_body(stored(kind, "1001", {}), Environment.PRODUCTION)

    assert f"<code>{CLI} order 1001</code>" in body
    assert f"{ORDER_DETAILS}Shopify order." in body
    assert PROBLEM_DETAILS not in body
    assert "<p>Record: " not in body


@pytest.mark.parametrize("kind", sorted(VARIANT_SUBJECT_KINDS))
def test_a_variant_email_names_the_problem_and_the_variant_record(
    kind: ProblemKind,
) -> None:
    body = render_body(stored(kind, VARIANT, {}), Environment.PRODUCTION)

    assert f"<code>{CLI} problems show {kind}:{VARIANT}</code>" in body
    assert f"<p>Record: <code>{CLI} record {VARIANT}</code></p>" in body
    assert PROBLEM_DETAILS in body
    assert RECORD_SHOWN in body
    assert ORDER_DETAILS not in body


@pytest.mark.parametrize(
    "kind",
    sorted(set(ProblemKind) - ORDER_SUBJECT_KINDS - VARIANT_SUBJECT_KINDS),
)
def test_other_emails_say_details_shows_the_problem(kind: ProblemKind) -> None:
    body = render_body(stored(kind, "SUBJECT-1", {}), Environment.PRODUCTION)

    assert f"<code>{CLI} problems show {kind}:SUBJECT-1</code>" in body
    assert PROBLEM_DETAILS in body
    assert ORDER_DETAILS not in body
    assert "<p>Record: " not in body
    assert RECORD_SHOWN not in body


def test_order_failed_email_says_booking_outside_the_connector_books_twice() -> None:
    text = KIND_TEXTS[ProblemKind.ORDER_EVENT_FAILED].how_it_resolves

    assert "booked twice" in text


def test_unmirrored_order_email_names_what_the_match_needs() -> None:
    text = KIND_TEXTS[ProblemKind.UNMIRRORED_ORDER].how_it_resolves

    assert "ecommerce-integrations" not in text
    for needed in ("submitted", "shopify_order_id", "warehouse"):
        assert needed in text
    assert "shows both" not in text
    assert "status shows the order mode" in text
    assert "open order_access problem means order intake has stopped" in text


def test_inventory_emails_state_when_the_connector_checks_again() -> None:
    oversell = KIND_TEXTS[ProblemKind.OVERSELL].how_it_resolves
    stale = KIND_TEXTS[ProblemKind.STALE_PUSH].how_it_resolves
    unusable = KIND_TEXTS[ProblemKind.BUILD_TO_ORDER_UNUSABLE].how_it_resolves

    assert "every full pass, hourly" in unusable
    assert "every pass" not in oversell
    assert "Bin in the connector's warehouse changes" in oversell
    assert "every full pass, hourly" in oversell
    assert "every pass" not in stale
    assert "doubles with each consecutive failure, up to 15 minutes" in stale


@pytest.mark.parametrize(
    "kind", [ProblemKind.ORDER_DELIVERY_FAILED, ProblemKind.ORDER_STOCK_SHORTFALL]
)
def test_delivery_emails_say_payments_may_wait_for_the_next_retry(
    kind: ProblemKind,
) -> None:
    text = KIND_TEXTS[kind]

    assert "payments do not" not in text.what_is_wrong
    assert "payments are still booked" in text.what_is_wrong
    assert "next retry" in text.what_is_wrong


def test_halted_order_email_names_rerun_and_skip_and_never_a_retry() -> None:
    text = KIND_TEXTS[ProblemKind.ORDER_EVENT_HALTED]

    assert "will not retry" in text.what_is_wrong
    assert "order-rerun" in text.how_it_resolves
    assert "order-skip" in text.how_it_resolves
    assert "second" in text.how_it_resolves


def test_halted_order_email_says_skipping_the_placement_skips_the_rest() -> None:
    text = KIND_TEXTS[ProblemKind.ORDER_EVENT_HALTED].how_it_resolves

    assert (
        "Skipping the order's placement skips all its events, now and later,"
        " so the connector books none of them."
    ) in text


def test_delivery_email_says_two_delivery_notes_deliver_twice() -> None:
    text = KIND_TEXTS[ProblemKind.ORDER_DELIVERY_FAILED].how_it_resolves

    assert "neither Closed nor On Hold" in text
    assert "deliver its goods twice" in text


DOCS_ROW = re.compile(r"^\| `(\w+)` \|.*\| ([^|]+) \|$", re.MULTILINE)


def test_operations_page_says_how_each_kind_resolves_as_its_email_does() -> None:
    page = Path(__file__).parent.parent / "docs" / "operations.md"
    rows = {
        kind: cell.replace("`", "") for kind, cell in DOCS_ROW.findall(page.read_text())
    }

    for kind, text in KIND_TEXTS.items():
        assert rows.get(kind.value) == text.how_it_resolves, kind


def stored(kind: ProblemKind, subject: str, details: dict[str, str]) -> StoredProblem:
    return StoredProblem(
        kind=kind,
        subject=subject,
        details=details,
        fingerprint="x",
        opened_at="2026-11-12T10:00:00.000000Z",
        resolved_at=None,
        email_pending=True,
        communication_name=None,
        email_attempts=0,
        last_email_attempt_at=None,
    )


CLI = "shopify-erpnext-connector --env production"
EVENT_KEY = "gid://shopify/OrderAgreement/1001"


def test_halted_order_email_names_rerun_and_skip_for_the_halted_event() -> None:
    problem = stored(
        ProblemKind.ORDER_EVENT_HALTED,
        "1001",
        {"Order": "#1001", "Reason": "stopped", "Event key": EVENT_KEY},
    )

    body = render_body(problem, Environment.PRODUCTION)

    assert f"<code>{CLI} order 1001</code>" in body
    assert f"<code>{CLI} order-rerun 1001</code>" in body
    assert f"<code>{CLI} order-skip 1001 {EVENT_KEY} --reason TEXT</code>" in body
    assert "closes by itself" not in body
    closing = KIND_TEXTS[ProblemKind.ORDER_EVENT_HALTED].closing
    assert f"<p>{closing}</p>" in body
    assert "order-rerun books the event" in closing
    assert "order-skip marks it skipped" in closing


def test_halted_order_email_without_the_event_key_names_a_placeholder() -> None:
    problem = stored(ProblemKind.ORDER_EVENT_HALTED, "1001", {"Order": "#1001"})

    body = render_body(problem, Environment.PRODUCTION)

    assert f"{CLI} order-skip 1001 EVENT-KEY --reason TEXT" in body


@pytest.mark.parametrize(
    "kind",
    [
        ProblemKind.ORDER_EVENT_FAILED,
        ProblemKind.ORDER_DELIVERY_FAILED,
        ProblemKind.ORDER_STOCK_SHORTFALL,
    ],
)
def test_failed_order_email_names_the_rerun_command(kind: ProblemKind) -> None:
    problem = stored(kind, "1001", {"Order": "#1001"})

    body = render_body(problem, Environment.PRODUCTION)

    assert f"<code>{CLI} order 1001</code>" in body
    assert f"<code>{CLI} order-rerun 1001</code>" in body
    assert "order-skip" not in body
    assert "closes by itself" in body


def test_reconciliation_emails_name_their_documents_and_commands() -> None:
    diverged = stored(
        ProblemKind.ORDER_DIVERGED,
        "1001",
        {"Order": "#1001", "Sales Invoice SI-0001": "cancelled in ERPNext"},
    )
    orphaned = stored(
        ProblemKind.ORPHANED_SALES_ORDER,
        "SO-0001",
        {"Shopify order ID": "1001", "Reason": "The Shopify order no longer exists"},
    )

    diverged_body = render_body(diverged, Environment.PRODUCTION)
    orphaned_body = render_body(orphaned, Environment.PRODUCTION)

    assert "Sales Invoice SI-0001" in diverged_body
    assert f"<code>{CLI} order 1001</code>" in diverged_body
    assert "order-rerun" not in diverged_body
    assert (
        f"<code>{CLI} problems show orphaned_sales_order:SO-0001</code>"
        in orphaned_body
    )


def test_diverged_order_email_names_the_accept_command_for_a_correction() -> None:
    problem = stored(
        ProblemKind.ORDER_DIVERGED,
        "1001",
        {"Order": "#1001", "Sales Invoice SI-0001": "cancelled in ERPNext"},
    )
    text = KIND_TEXTS[ProblemKind.ORDER_DIVERGED]

    body = render_body(problem, Environment.PRODUCTION)

    assert f"<code>{CLI} order-accept 1001</code>" in body
    assert "order-accept" in text.how_it_resolves
    assert "those accepted" in text.what_is_wrong
    assert "order-accept accepts the documents" in text.closing


def test_other_order_emails_name_no_accept_command() -> None:
    problem = stored(ProblemKind.ORDER_EVENT_HALTED, "1001", {"Order": "#1001"})

    assert "order-accept" not in render_body(problem, Environment.PRODUCTION)


def test_an_inventory_email_names_no_order_command() -> None:
    problem = stored(ProblemKind.UNBOUND_SKU, VARIANT, {"SKU": "TEST-SKU-001"})

    body = render_body(problem, Environment.PRODUCTION)

    assert SHOW_COMMAND in body
    assert "order-rerun" not in body


SHORTFALL_DELAY = ORDERS.shortfall_email_delay


def shortfall(last_tried: datetime = NOW) -> Problem:
    return Problem(
        kind=ProblemKind.ORDER_STOCK_SHORTFALL,
        subject="1001",
        details={"Order": "#1001", "Reason": "Too little stock"},
        context={"Last tried": last_tried.isoformat()},
    )


def shortfall_pass(
    store: sqlite3.Connection,
    erpnext: FakeErpNext,
    found: list[Problem],
    now: datetime,
) -> None:
    config = replace(
        make_config(environment=Environment.PRODUCTION, email_enabled=True),
        orders=ORDERS,
    )
    run_pass(
        store,
        erpnext,
        found,
        kind=ProblemKind.ORDER_STOCK_SHORTFALL,
        config=config,
        now=now,
    )


def test_a_shortfall_is_not_emailed_within_its_delay(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    shortfall_pass(store, erpnext, [shortfall()], NOW)
    later = NOW + SHORTFALL_DELAY - ONE_SECOND
    shortfall_pass(store, erpnext, [shortfall(later)], later)

    assert erpnext.make_calls == []
    stored = get_problem(store, ProblemKind.ORDER_STOCK_SHORTFALL, "1001")
    assert stored is not None
    assert stored.email_pending
    assert stored.email_attempts == 0


def test_a_shortfall_lasting_past_its_delay_is_emailed_once(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    shortfall_pass(store, erpnext, [shortfall()], NOW)
    # The context changes on every retry; the delay runs from the opening.
    for hours in (1, 12, 23):
        moment = NOW + timedelta(hours=hours)
        shortfall_pass(store, erpnext, [shortfall(moment)], moment)
    due = NOW + SHORTFALL_DELAY
    shortfall_pass(store, erpnext, [shortfall(due)], due)
    shortfall_pass(store, erpnext, [shortfall(due + ONE_SECOND)], due + ONE_SECOND)

    assert len(erpnext.make_calls) == 1


def test_a_shortfall_resolved_within_its_delay_is_never_emailed(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    shortfall_pass(store, erpnext, [shortfall()], NOW)
    shortfall_pass(store, erpnext, [], NOW + timedelta(hours=1))
    shortfall_pass(store, erpnext, [], NOW + 2 * SHORTFALL_DELAY)

    assert erpnext.make_calls == []
    stored = get_problem(store, ProblemKind.ORDER_STOCK_SHORTFALL, "1001")
    assert stored is not None
    assert stored.resolved_at is not None


def test_a_waiting_shortfall_is_emailed_once_an_entry_holds_it_up(
    store: sqlite3.Connection, erpnext: FakeErpNext
) -> None:
    covered = replace(shortfall(), context={COVERED_BY_CONTEXT: "WO-0001"})
    shortfall_pass(store, erpnext, [covered], NOW)
    assert erpnext.make_calls == []
    refused = replace(
        shortfall(),
        context={
            UNCOVERED_CONTEXT: "TEST-SKU-001: 1",
            ENTRIES_CONTEXT: "STE-0001 for WO-0001 (TEST-SKU-001: 1): refused",
        },
    )

    for minutes in (1, 2):
        moment = NOW + timedelta(minutes=minutes)
        shortfall_pass(store, erpnext, [refused], moment)

    (call,) = erpnext.make_calls
    assert "STE-0001 for WO-0001 (TEST-SKU-001: 1): refused" in str(call)


def test_a_shortfall_email_says_what_each_entry_state_means() -> None:
    text = KIND_TEXTS[ProblemKind.ORDER_STOCK_SHORTFALL].how_it_resolves

    for state in EntryState:
        assert f'"{state.value}"' in text
