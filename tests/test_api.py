import json
import logging
import socket
import sqlite3
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path

import httpx
import pytest
from erpnext_documents import FakeDocuments, fake_erpnext
from helpers import (
    WAREHOUSE,
    FakeWorker,
    PassRequest,
    make_config,
    make_orders_config,
)
from order_ledger import (
    BOOKED_TOTALS,
    FULFILLMENT,
    LATER_PAYMENT,
    ORDER_ID,
    ORDER_NAME,
    OTHER_ORDER_ID,
    PAYMENT,
    PLACEMENT,
    add_amended_invoice,
    add_event,
    add_message,
    add_order,
    add_placement,
    open_problem,
)
from order_ledger import NOW as LEDGER_TIME

from shopify_erpnext_connector import api
from shopify_erpnext_connector.api import (
    ACCEPT_READ_DEADLINE_SECONDS,
    ENVIRONMENT_HEADER,
    MAX_BODY_BYTES,
    METRICS_CONTENT_TYPE,
    PASS_STALE_AFTER,
    RECORD_PUSH_HISTORY,
    ApiServer,
    audit,
)
from shopify_erpnext_connector.bindings import load_accepted
from shopify_erpnext_connector.config import (
    ApiConfig,
    Environment,
    OrdersConfig,
    Secret,
)
from shopify_erpnext_connector.decisions import Decision, save_decisions
from shopify_erpnext_connector.intake import (
    ORDER_GID_PREFIX,
    EventStatus,
    RecordEntry,
    append_record,
    order_record,
)
from shopify_erpnext_connector.poller import clear_dirty, dirty_items, mark_dirty
from shopify_erpnext_connector.problems import (
    Problem,
    ProblemKind,
    get_problem,
    open_problems,
    record_check,
)
from shopify_erpnext_connector.push import PushOutcome
from shopify_erpnext_connector.retry import READ_TIMEOUT_SECONDS
from shopify_erpnext_connector.store import (
    ORDER_PAYLOAD_RETENTION,
    OrderMode,
    dry_run,
    open_store,
    order_settings,
    set_dry_run,
    set_order_mode,
    transaction,
    utc_timestamp,
)
from shopify_erpnext_connector.worker import NO_SKU, PassResult

NOW = datetime(2026, 11, 13, 10, 0, tzinfo=UTC)
ALICE_TOKEN = "test-alice-token"
REQUEST_TIMEOUT_SECONDS = 0.5
WRITER_LOCK_TIMEOUT_SECONDS = 0.5
PASS_WAIT_TIMEOUT_SECONDS = 0.5
# The longest a test holds the fake ERPNext's answer back.
SLOW_ERPNEXT_SECONDS = 10.0
BOB_TOKEN = "test-bob-token"
METRICS_TOKEN = "test-metrics-token"
# Kept apart from its value so the fixture check's header pattern stays meaningful.
AUTH_HEADER = "Authorization"
VARIANT = "gid://shopify/ProductVariant/1001"
OTHER_VARIANT = "gid://shopify/ProductVariant/1002"


class Clock:
    def __init__(self) -> None:
        self.now = NOW

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def store_path(tmp_path: Path) -> Path:
    path = tmp_path / "connector.sqlite3"
    open_store(path).close()
    return path


@pytest.fixture
def store(store_path: Path) -> Iterator[sqlite3.Connection]:
    connection = open_store(store_path)
    yield connection
    connection.close()


@pytest.fixture
def worker() -> FakeWorker:
    return FakeWorker()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def orders_config() -> OrdersConfig | None:
    return make_orders_config()


@pytest.fixture
def documents() -> FakeDocuments:
    return FakeDocuments()


@pytest.fixture
def accept_read_deadline() -> float:
    return ACCEPT_READ_DEADLINE_SECONDS


@pytest.fixture
def server(
    store_path: Path,
    worker: FakeWorker,
    clock: Clock,
    orders_config: OrdersConfig | None,
    documents: FakeDocuments,
    accept_read_deadline: float,
) -> Iterator[ApiServer]:
    config = make_config()
    config = replace(
        config,
        store_path=store_path,
        api=ApiConfig(port=0),
        orders=orders_config,
        secrets=replace(
            config.secrets,
            metrics_token=Secret(METRICS_TOKEN),
            operator_tokens={"alice": Secret(ALICE_TOKEN), "bob": Secret(BOB_TOKEN)},
        ),
    )
    server = ApiServer(
        config,
        worker,
        fake_erpnext(config, documents),
        clock=clock,
        request_timeout=REQUEST_TIMEOUT_SECONDS,
        writer_lock_timeout=WRITER_LOCK_TIMEOUT_SECONDS,
        pass_wait_timeout=PASS_WAIT_TIMEOUT_SECONDS,
        accept_read_deadline=accept_read_deadline,
    )
    server.start()
    yield server
    server.close()


@pytest.fixture
def client(server: ApiServer) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=f"http://127.0.0.1:{server.port}") as client:
        yield client


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level(logging.INFO)
    return caplog


def bearer(token: str) -> dict[str, str]:
    return {AUTH_HEADER: f"Bearer {token}"}


def operator(
    token: str = ALICE_TOKEN, environment: str = Environment.STAGING
) -> dict[str, str]:
    return bearer(token) | {ENVIRONMENT_HEADER: environment}


def queue_push(store: sqlite3.Connection, variant_id: str, queued_at: datetime) -> None:
    store.execute(
        "INSERT INTO pending_pushes (variant_id, available, change_from, queued_at)"
        " VALUES (?, 3, 2, ?)",
        (variant_id, utc_timestamp(queued_at)),
    )


def test_request_without_a_token_is_rejected_and_logged(
    client: httpx.Client, logs: pytest.LogCaptureFixture
) -> None:
    response = client.get("/status")

    assert response.status_code == 401
    assert response.json()["environment"] == "staging"
    assert "token" in response.json()["error"]
    rejection = [r.getMessage() for r in logs.records if r.levelno == logging.WARNING]
    assert len(rejection) == 1
    assert "GET" in rejection[0]
    assert "/status" in rejection[0]
    assert "127.0.0.1" in rejection[0]


def test_wrong_token_is_rejected_without_appearing_in_logs(
    client: httpx.Client, logs: pytest.LogCaptureFixture
) -> None:
    wrong = "test-wrong-token-value"

    response = client.get("/status", headers=operator(wrong))

    assert response.status_code == 401
    assert any(r.levelno == logging.WARNING for r in logs.records)
    assert wrong not in logs.text
    for token in (ALICE_TOKEN, BOB_TOKEN, METRICS_TOKEN):
        assert token not in logs.text


def test_query_string_is_left_out_of_the_request_log(
    client: httpx.Client, logs: pytest.LogCaptureFixture
) -> None:
    misplaced = "test-token-in-query"

    response = client.get(f"/status?token={misplaced}", headers=operator())

    assert response.status_code == 200
    assert "/status" in logs.text
    assert misplaced not in logs.text


def test_a_stalled_connection_is_closed(server: ApiServer) -> None:
    with socket.create_connection(("127.0.0.1", server.port), timeout=5) as stalled:
        stalled.sendall(b"GET /status HTTP/1.1\r\n")

        assert stalled.recv(1024) == b""


@pytest.mark.parametrize("value", [f"Basic {ALICE_TOKEN}", ALICE_TOKEN, "Bearer"])
def test_authorization_that_is_not_a_bearer_token_is_rejected(
    client: httpx.Client, value: str
) -> None:
    headers = {AUTH_HEADER: value, ENVIRONMENT_HEADER: "staging"}

    assert client.get("/status", headers=headers).status_code == 401


def test_bearer_scheme_is_case_insensitive(client: httpx.Client) -> None:
    headers = {AUTH_HEADER: f"bearer {ALICE_TOKEN}", ENVIRONMENT_HEADER: "staging"}

    assert client.get("/status", headers=headers).status_code == 200


def test_metrics_token_is_rejected_on_operator_endpoints(
    client: httpx.Client,
) -> None:
    response = client.get("/status", headers=operator(METRICS_TOKEN))

    assert response.status_code == 401


def test_operator_token_is_rejected_on_metrics(client: httpx.Client) -> None:
    response = client.get("/metrics", headers=bearer(ALICE_TOKEN))

    assert response.status_code == 401
    assert response.json()["environment"] == "staging"


def test_metrics_without_a_token_is_unauthorized(client: httpx.Client) -> None:
    assert client.get("/metrics").status_code == 401


def test_operator_request_without_an_environment_is_refused(
    client: httpx.Client,
) -> None:
    response = client.get("/status", headers=bearer(ALICE_TOKEN))

    assert response.status_code == 409
    body = response.json()
    assert body["environment"] == "staging"
    assert ENVIRONMENT_HEADER in body["error"]
    assert "staging" in body["error"]


def test_operator_request_for_another_environment_is_refused(
    client: httpx.Client,
) -> None:
    response = client.get(
        "/status", headers=operator(environment=Environment.PRODUCTION)
    )

    assert response.status_code == 409
    assert "staging" in response.json()["error"]
    assert "production" in response.json()["error"]


def test_status_before_the_first_pass(client: httpx.Client) -> None:
    response = client.get("/status", headers=operator())

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.json() == {
        "environment": "staging",
        "dry_run": True,
        "last_pass_at": None,
        "last_pass_full": False,
        "last_full_pass_at": None,
        "push_lag_seconds": 0,
        "order_mode": "off",
        "refund_booking_since": None,
        "work_orders_since": None,
        "open_problems": 0,
        "unsent_emails": 0,
    }


def test_status_reports_the_worker_and_the_store(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    worker.last_pass_at = NOW - timedelta(seconds=3)
    worker.last_pass_full = True
    worker.last_full_pass_at = NOW - timedelta(hours=1)
    set_dry_run(store, False)
    record_check(
        store,
        ProblemKind.UNBOUND_SKU,
        [
            Problem(ProblemKind.UNBOUND_SKU, VARIANT, {"SKU": "TEST-SKU-001"}),
            Problem(ProblemKind.UNBOUND_SKU, OTHER_VARIANT, {"SKU": "TEST-SKU-002"}),
        ],
        NOW,
    )
    store.execute(
        "UPDATE problems SET email_pending = 0 WHERE subject = ?", (OTHER_VARIANT,)
    )

    body = client.get("/status", headers=operator()).json()

    assert body["dry_run"] is False
    assert body["last_pass_at"] == utc_timestamp(NOW - timedelta(seconds=3))
    assert body["last_pass_full"] is True
    assert body["last_full_pass_at"] == utc_timestamp(NOW - timedelta(hours=1))
    assert body["open_problems"] == 2
    assert body["unsent_emails"] == 1


def test_status_reports_the_push_lag(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    queue_push(store, VARIANT, NOW - timedelta(seconds=90))

    body = client.get("/status", headers=operator()).json()

    assert body["push_lag_seconds"] == 90


def test_query_string_does_not_change_the_route(client: httpx.Client) -> None:
    response = client.get("/status", params={"verbose": "1"}, headers=operator())

    assert response.status_code == 200


def test_any_operator_token_is_accepted_and_its_name_logged(
    client: httpx.Client, logs: pytest.LogCaptureFixture
) -> None:
    response = client.get("/status", headers=operator(BOB_TOKEN))

    assert response.status_code == 200
    requests = [r.getMessage() for r in logs.records if "/status" in r.getMessage()]
    assert len(requests) == 1
    assert "bob" in requests[0]
    assert "200" in requests[0]
    assert BOB_TOKEN not in logs.text


def test_unknown_path_is_not_found(client: httpx.Client) -> None:
    response = client.get("/nowhere", headers=operator())

    assert response.status_code == 404
    assert response.json()["environment"] == "staging"
    assert "/nowhere" in response.json()["error"]


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_wrong_method_is_not_allowed(client: httpx.Client, method: str) -> None:
    response = client.request(method, "/status", headers=operator())

    assert response.status_code == 405
    assert response.headers["allow"] == "GET"
    assert response.json()["environment"] == "staging"


def test_store_that_cannot_be_read_is_a_server_error(
    client: httpx.Client, store_path: Path, logs: pytest.LogCaptureFixture
) -> None:
    store_path.unlink()

    response = client.get("/status", headers=operator())

    assert response.status_code == 500
    assert response.json()["environment"] == "staging"
    assert any(r.levelno == logging.ERROR for r in logs.records)
    assert not store_path.exists()


def test_read_handlers_see_one_snapshot_of_the_store(
    client: httpx.Client, monkeypatch: pytest.MonkeyPatch
) -> None:
    def probe(server: ApiServer, request: api._Request) -> api._Response:
        in_transaction = request.connection.in_transaction
        return server.json(HTTPStatus.OK, {"in_transaction": in_transaction})

    route = api._Route("GET", api._Access.OPERATOR, probe)
    monkeypatch.setitem(api._ROUTES, "/probe", route)

    response = client.get("/probe", headers=operator())

    assert response.json()["in_transaction"] is True


def metrics(client: httpx.Client) -> dict[str, float]:
    """The samples of a metrics scrape, by name and labels."""
    response = client.get("/metrics", headers=bearer(METRICS_TOKEN))
    assert response.status_code == 200
    samples: dict[str, float] = {}
    for line in response.text.splitlines():
        if line and not line.startswith("#"):
            name, value = line.rsplit(" ", 1)
            samples[name] = float(value)
    return samples


def bind(store: sqlite3.Connection, variant_id: str, item_code: str) -> None:
    store.execute(
        "INSERT INTO bindings (variant_id, inventory_item_id, item_code, bound_at)"
        " VALUES (?, ?, ?, ?)",
        (variant_id, variant_id + "-inventory", item_code, utc_timestamp(NOW)),
    )


def test_metrics_before_the_first_pass(client: httpx.Client) -> None:
    response = client.get("/metrics", headers=bearer(METRICS_TOKEN))

    assert response.headers["content-type"] == METRICS_CONTENT_TYPE
    assert metrics(client) == {
        'connector_info{environment="staging"}': 1,
        "connector_last_pass_timestamp_seconds": 0,
        "connector_last_pass_full": 0,
        "connector_last_full_pass_timestamp_seconds": 0,
        "connector_pass_stale": 0,
        "connector_push_lag_seconds": 0,
        **{f'connector_open_problems{{kind="{kind}"}}': 0 for kind in ProblemKind},
        "connector_unsent_emails": 0,
        "connector_dry_run": 1,
        "connector_last_backup_timestamp_seconds": 0,
    }


def test_every_metric_has_help_and_a_gauge_type(client: httpx.Client) -> None:
    text = client.get("/metrics", headers=bearer(METRICS_TOKEN)).text
    names = {
        line.split("{")[0].split(" ")[0]
        for line in text.splitlines()
        if not line.startswith("#")
    }

    for name in names:
        assert f"# HELP {name} " in text
        assert f"# TYPE {name} gauge" in text


def test_metrics_report_the_last_pass(client: httpx.Client, worker: FakeWorker) -> None:
    worker.last_pass_at = NOW - timedelta(seconds=2)
    worker.last_pass_full = True

    samples = metrics(client)

    assert samples["connector_last_pass_timestamp_seconds"] == (
        (NOW - timedelta(seconds=2)).timestamp()
    )
    assert samples["connector_last_pass_full"] == 1
    assert samples["connector_pass_stale"] == 0


def test_metrics_report_the_last_backup(
    client: httpx.Client, worker: FakeWorker
) -> None:
    worker.last_backup_at = NOW - timedelta(hours=5)

    samples = metrics(client)

    assert samples["connector_last_backup_timestamp_seconds"] == (
        (NOW - timedelta(hours=5)).timestamp()
    )


def test_metrics_report_the_last_full_pass(
    client: httpx.Client, worker: FakeWorker
) -> None:
    worker.last_pass_at = NOW - timedelta(seconds=2)
    worker.last_full_pass_at = NOW - timedelta(hours=3)

    samples = metrics(client)

    assert samples["connector_last_full_pass_timestamp_seconds"] == (
        (NOW - timedelta(hours=3)).timestamp()
    )
    assert samples["connector_last_pass_timestamp_seconds"] == (
        (NOW - timedelta(seconds=2)).timestamp()
    )


def test_pass_is_stale_when_none_completed_within_the_threshold_of_start(
    client: httpx.Client, clock: Clock
) -> None:
    clock.now = NOW + PASS_STALE_AFTER - timedelta(seconds=1)
    assert metrics(client)["connector_pass_stale"] == 0

    clock.now = NOW + PASS_STALE_AFTER
    assert metrics(client)["connector_pass_stale"] == 1


def test_pass_is_stale_when_the_last_pass_is_older_than_the_threshold(
    client: httpx.Client, clock: Clock, worker: FakeWorker
) -> None:
    worker.last_pass_at = NOW
    clock.now = NOW + PASS_STALE_AFTER

    assert metrics(client)["connector_pass_stale"] == 1

    worker.last_pass_at = clock.now - timedelta(seconds=5)
    assert metrics(client)["connector_pass_stale"] == 0


def test_push_lag_from_a_pending_push(
    client: httpx.Client, store: sqlite3.Connection, clock: Clock
) -> None:
    queue_push(store, VARIANT, NOW)
    queue_push(store, OTHER_VARIANT, NOW + timedelta(seconds=30))
    clock.now = NOW + timedelta(seconds=45)

    assert metrics(client)["connector_push_lag_seconds"] == 45


def test_push_lag_from_a_dirty_bound_item(
    client: httpx.Client, store: sqlite3.Connection, clock: Clock
) -> None:
    bind(store, VARIANT, "TEST-ITEM-001")
    mark_dirty(store, ["TEST-ITEM-001"], NOW)
    clock.now = NOW + timedelta(seconds=20)

    assert metrics(client)["connector_push_lag_seconds"] == 20


def test_push_lag_ignores_a_dirty_item_that_is_not_bound(
    client: httpx.Client, store: sqlite3.Connection, clock: Clock
) -> None:
    mark_dirty(store, ["TEST-ITEM-001"], NOW)
    clock.now = NOW + timedelta(seconds=20)

    assert metrics(client)["connector_push_lag_seconds"] == 0


def test_a_shortfall_within_its_email_delay_is_not_an_unsent_email(
    client: httpx.Client, store: sqlite3.Connection, clock: Clock
) -> None:
    shortfall = Problem(ProblemKind.ORDER_STOCK_SHORTFALL, "1001", {"Order": "#1001"})
    record_check(store, ProblemKind.ORDER_STOCK_SHORTFALL, [shortfall], NOW)

    assert metrics(client)["connector_unsent_emails"] == 0
    assert client.get("/status", headers=operator()).json()["unsent_emails"] == 0

    clock.now = NOW + make_orders_config().shortfall_email_delay

    assert metrics(client)["connector_unsent_emails"] == 1
    assert client.get("/status", headers=operator()).json()["unsent_emails"] == 1


def test_a_shortfall_within_its_email_delay_says_until_when_its_email_waits(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    shortfall = Problem(ProblemKind.ORDER_STOCK_SHORTFALL, "1001", {"Order": "#1001"})
    record_check(store, ProblemKind.ORDER_STOCK_SHORTFALL, [shortfall], NOW)
    due = utc_timestamp(NOW + make_orders_config().shortfall_email_delay)

    listed = client.get("/problems", headers=operator()).json()["problems"][0]
    shown = client.get(
        "/problem", params={"key": "order_stock_shortfall:1001"}, headers=operator()
    ).json()["problem"]

    assert listed["email"]["pending"] is True
    assert listed["email"]["waiting_until"] == due
    assert shown["email"]["waiting_until"] == due


def test_a_shortfall_past_its_email_delay_no_longer_waits(
    client: httpx.Client, store: sqlite3.Connection, clock: Clock
) -> None:
    shortfall = Problem(ProblemKind.ORDER_STOCK_SHORTFALL, "1001", {"Order": "#1001"})
    record_check(store, ProblemKind.ORDER_STOCK_SHORTFALL, [shortfall], NOW)
    clock.now = NOW + make_orders_config().shortfall_email_delay

    listed = client.get("/problems", headers=operator()).json()["problems"][0]

    assert listed["email"]["pending"] is True
    assert listed["email"]["waiting_until"] is None


def test_metrics_report_problems_by_kind_emails_and_dry_run(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    record_check(
        store,
        ProblemKind.OVERSELL,
        [Problem(ProblemKind.OVERSELL, VARIANT, {"Item": "TEST-ITEM-001"})],
        NOW,
    )
    set_dry_run(store, False)

    samples = metrics(client)

    assert samples['connector_open_problems{kind="oversell"}'] == 1
    assert samples['connector_open_problems{kind="unbound_sku"}'] == 0
    assert samples["connector_unsent_emails"] == 1
    assert samples["connector_dry_run"] == 0


def test_production_metrics_carry_the_environment_label(
    store_path: Path, worker: FakeWorker
) -> None:
    config = replace(
        make_config(environment=Environment.PRODUCTION),
        store_path=store_path,
        api=ApiConfig(port=0),
    )
    server = ApiServer(config, worker, fake_erpnext(config, FakeDocuments()))
    server.start()
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.port}") as client:
            samples = metrics(client)
    finally:
        server.close()

    assert samples['connector_info{environment="production"}'] == 1


def test_audit_records_the_operator_and_action(store: sqlite3.Connection) -> None:
    audit(store, "alice", "dry-run off", "was on", NOW)

    rows = store.execute(
        "SELECT recorded_at, operator, action, detail FROM audit_log"
    ).fetchall()
    assert rows == [(utc_timestamp(NOW), "alice", "dry-run off", "was on")]


def test_problems_lists_open_problems_with_their_email_state(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    record_check(
        store,
        ProblemKind.UNBOUND_SKU,
        [Problem(ProblemKind.UNBOUND_SKU, VARIANT, {"SKU": "TEST-SKU-001"})],
        NOW,
    )
    record_check(
        store,
        ProblemKind.OVERSELL,
        [Problem(ProblemKind.OVERSELL, OTHER_VARIANT, {"Item": "TEST-ITEM-002"})],
        NOW,
    )
    record_check(store, ProblemKind.OVERSELL, [], NOW + timedelta(seconds=1))

    response = client.get("/problems", headers=operator())

    assert response.status_code == 200
    body = response.json()
    assert body["environment"] == "staging"
    assert body["problems"] == [
        {
            "key": f"unbound_sku:{VARIANT}",
            "kind": "unbound_sku",
            "subject": VARIANT,
            "details": {"SKU": "TEST-SKU-001"},
            "opened_at": utc_timestamp(NOW),
            "resolved_at": None,
            "email": {
                "pending": True,
                "waiting_until": None,
                "attempts": 0,
                "last_attempt_at": None,
                "communication": None,
            },
        }
    ]


def test_problems_when_none_is_open(client: httpx.Client) -> None:
    assert client.get("/problems", headers=operator()).json()["problems"] == []


def test_problem_shows_one_by_its_key(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    record_check(
        store,
        ProblemKind.OVERSELL,
        [
            Problem(
                ProblemKind.OVERSELL,
                VARIANT,
                {"Item": "TEST-ITEM-001"},
                context={"Short by": "2"},
            )
        ],
        NOW,
    )

    response = client.get(
        "/problem", params={"key": f"oversell:{VARIANT}"}, headers=operator()
    )

    assert response.status_code == 200
    problem = response.json()["problem"]
    assert problem["key"] == f"oversell:{VARIANT}"
    assert problem["details"] == {"Item": "TEST-ITEM-001", "Short by": "2"}


def test_problem_shows_a_resolved_problem(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    record_check(
        store,
        ProblemKind.OVERSELL,
        [Problem(ProblemKind.OVERSELL, VARIANT, {"Item": "TEST-ITEM-001"})],
        NOW,
    )
    record_check(store, ProblemKind.OVERSELL, [], NOW + timedelta(seconds=1))

    response = client.get(
        "/problem", params={"key": f"oversell:{VARIANT}"}, headers=operator()
    )

    assert response.status_code == 200
    resolved_at = response.json()["problem"]["resolved_at"]
    assert resolved_at == utc_timestamp(NOW + timedelta(seconds=1))


@pytest.mark.parametrize(
    "key", [f"oversell:{VARIANT}", f"no_such_kind:{VARIANT}", "oversell"]
)
def test_problem_not_found(client: httpx.Client, key: str) -> None:
    response = client.get("/problem", params={"key": key}, headers=operator())

    assert response.status_code == 404
    assert response.json()["environment"] == "staging"
    assert key in response.json()["error"]


def test_problem_without_a_key_is_a_bad_request(client: httpx.Client) -> None:
    response = client.get("/problem", headers=operator())

    assert response.status_code == 400
    assert "key" in response.json()["error"]


def hold_sku_change(
    store: sqlite3.Connection, variant_id: str, bound_item_code: str, sku: str
) -> None:
    store.execute(
        "INSERT INTO sku_changes (variant_id, bound_item_code, detected_at)"
        " VALUES (?, ?, ?)",
        (variant_id, bound_item_code, utc_timestamp(NOW)),
    )
    record_check(
        store,
        ProblemKind.CHANGED_SKU,
        [Problem(ProblemKind.CHANGED_SKU, variant_id, {"SKU": sku})],
        NOW,
        checked={variant_id},
    )


def test_bindings_lists_unbound_ambiguous_and_held_variants(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    third = "gid://shopify/ProductVariant/1003"
    record_check(
        store,
        ProblemKind.UNBOUND_SKU,
        [Problem(ProblemKind.UNBOUND_SKU, VARIANT, {"SKU": "TEST-SKU-001"})],
        NOW,
    )
    record_check(
        store,
        ProblemKind.AMBIGUOUS_SKU,
        [Problem(ProblemKind.AMBIGUOUS_SKU, OTHER_VARIANT, {"SKU": "TEST-SKU-002"})],
        NOW,
    )
    hold_sku_change(store, third, "TEST-ITEM-003", "TEST-SKU-003-NEW")
    record_check(
        store,
        ProblemKind.OVERSELL,
        [Problem(ProblemKind.OVERSELL, VARIANT, {"Item": "TEST-ITEM-001"})],
        NOW,
    )

    response = client.get("/bindings", headers=operator())

    assert response.status_code == 200
    body = response.json()
    assert [p["subject"] for p in body["unbound"]] == [VARIANT]
    assert body["unbound"][0]["details"] == {"SKU": "TEST-SKU-001"}
    assert [p["subject"] for p in body["ambiguous"]] == [OTHER_VARIANT]
    assert body["sku_changes"] == [
        {
            "variant_id": third,
            "bound_item_code": "TEST-ITEM-003",
            "sku": "TEST-SKU-003-NEW",
            "accepted_sku": None,
            "detected_at": utc_timestamp(NOW),
        }
    ]


def test_bindings_when_every_variant_is_bound(client: httpx.Client) -> None:
    body = client.get("/bindings", headers=operator()).json()

    assert body["unbound"] == []
    assert body["ambiguous"] == []
    assert body["sku_changes"] == []


def test_held_sku_change_without_an_open_problem_has_no_sku(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    hold_sku_change(store, VARIANT, "TEST-ITEM-001", "TEST-SKU-001-NEW")
    record_check(store, ProblemKind.CHANGED_SKU, [], NOW)

    body = client.get("/bindings", headers=operator()).json()

    assert body["sku_changes"][0]["sku"] is None


def decide(store: sqlite3.Connection, variant_id: str, item_code: str) -> None:
    decision = Decision(
        item_code=item_code,
        explanation={"actual_qty": 5.0, "sellable": 3},
        shopify_available=2,
        last_pushed=2,
        action="pushed",
        note=None,
    )
    save_decisions(store, [(variant_id, decision)], NOW)


def record_push(
    store: sqlite3.Connection, variant_id: str, available: int, attempted_at: datetime
) -> None:
    store.execute(
        "INSERT INTO push_history (variant_id, available, change_from,"
        " idempotency_key, attempted_at, outcome) VALUES (?, ?, 1, 'test-key', ?, ?)",
        (variant_id, available, utc_timestamp(attempted_at), PushOutcome.PUSHED),
    )


def get_record(client: httpx.Client, variant_id: str) -> httpx.Response:
    return client.get("/record", params={"variant": variant_id}, headers=operator())


def test_record_explains_a_bound_variant_with_its_push_history(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    bind(store, VARIANT, "TEST-ITEM-001")
    decide(store, VARIANT, "TEST-ITEM-001")
    record_push(store, VARIANT, 2, NOW)
    record_push(store, VARIANT, 3, NOW + timedelta(seconds=1))
    record_push(store, OTHER_VARIANT, 9, NOW)

    response = get_record(client, VARIANT)

    assert response.status_code == 200
    body = response.json()
    assert body["variant_id"] == VARIANT
    assert body["bound_item_code"] == "TEST-ITEM-001"
    assert body["binding_problem"] is None
    assert body["decision"] == {
        "item_code": "TEST-ITEM-001",
        "explanation": {"actual_qty": 5.0, "sellable": 3},
        "shopify_available": 2,
        "last_pushed": 2,
        "action": "pushed",
        "note": None,
        "decided_at": utc_timestamp(NOW),
    }
    assert body["push_history"] == [
        {
            "attempted_at": utc_timestamp(NOW + timedelta(seconds=1)),
            "available": 3,
            "change_from": 1,
            "outcome": "pushed",
        },
        {
            "attempted_at": utc_timestamp(NOW),
            "available": 2,
            "change_from": 1,
            "outcome": "pushed",
        },
    ]


def test_record_push_history_is_bounded_to_the_newest(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    bind(store, VARIANT, "TEST-ITEM-001")
    for second in range(RECORD_PUSH_HISTORY + 1):
        record_push(store, VARIANT, second, NOW + timedelta(seconds=second))

    history = get_record(client, VARIANT).json()["push_history"]

    assert len(history) == RECORD_PUSH_HISTORY
    assert history[0]["available"] == RECORD_PUSH_HISTORY
    assert history[-1]["available"] == 1


def test_record_for_an_unbound_variant_says_why(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    record_check(
        store,
        ProblemKind.UNBOUND_SKU,
        [
            Problem(
                ProblemKind.UNBOUND_SKU,
                VARIANT,
                {"SKU": "TEST-SKU-001", "Reason": "No ERPNext Item has this item code"},
            )
        ],
        NOW,
    )

    response = get_record(client, VARIANT)

    assert response.status_code == 200
    body = response.json()
    assert body["bound_item_code"] is None
    assert body["decision"] is None
    assert body["binding_problem"]["key"] == f"unbound_sku:{VARIANT}"
    assert body["binding_problem"]["details"]["Reason"] == (
        "No ERPNext Item has this item code"
    )


def test_record_for_a_held_variant_keeps_its_last_decision(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    decide(store, VARIANT, "TEST-ITEM-001")
    hold_sku_change(store, VARIANT, "TEST-ITEM-001", "TEST-SKU-001-NEW")

    body = get_record(client, VARIANT).json()

    assert body["bound_item_code"] is None
    assert body["binding_problem"]["kind"] == "changed_sku"
    assert body["decision"]["item_code"] == "TEST-ITEM-001"
    assert body["decision"]["decided_at"] == utc_timestamp(NOW)


def resolve_unbound(store: sqlite3.Connection, variant_id: str) -> None:
    """An unbound-SKU problem for the variant, opened and then resolved."""
    record_check(
        store,
        ProblemKind.UNBOUND_SKU,
        [Problem(ProblemKind.UNBOUND_SKU, variant_id, {"SKU": "TEST-SKU-001"})],
        NOW,
    )
    record_check(store, ProblemKind.UNBOUND_SKU, [], NOW + timedelta(seconds=1))


def test_record_skips_a_resolved_binding_problem(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    resolve_unbound(store, VARIANT)
    hold_sku_change(store, VARIANT, "TEST-ITEM-001", "TEST-SKU-001-NEW")

    body = get_record(client, VARIANT).json()

    assert body["binding_problem"]["key"] == f"changed_sku:{VARIANT}"


def test_record_for_a_variant_with_only_a_resolved_problem_is_not_found(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    resolve_unbound(store, VARIANT)

    assert get_record(client, VARIANT).status_code == 404


def test_record_for_a_held_variant_whose_problem_resolved_shows_the_hold(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    hold_sku_change(store, VARIANT, "TEST-ITEM-001", "TEST-SKU-001-NEW")
    record_check(store, ProblemKind.CHANGED_SKU, [], NOW)

    response = get_record(client, VARIANT)

    assert response.status_code == 200
    body = response.json()
    assert body["binding_problem"] is None
    assert body["sku_change"] == {
        "bound_item_code": "TEST-ITEM-001",
        "detected_at": utc_timestamp(NOW),
    }


def test_record_ignores_problems_other_than_binding(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    record_check(
        store,
        ProblemKind.OVERSELL,
        [Problem(ProblemKind.OVERSELL, VARIANT, {"Item": "TEST-ITEM-001"})],
        NOW,
    )

    assert get_record(client, VARIANT).status_code == 404


def test_record_for_an_unknown_variant_is_not_found(client: httpx.Client) -> None:
    response = get_record(client, VARIANT)

    assert response.status_code == 404
    assert response.json()["environment"] == "staging"
    assert VARIANT in response.json()["error"]


def test_report_compares_each_computed_bound_variant(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    bind(store, VARIANT, "TEST-ITEM-001")
    explanation = {
        "sellable": 3,
        "old_formula": 4,
        "actual_qty": 5.0,
        "reserved_qty": 1.0,
        "reserved_qty_for_production": 0.0,
        "planned_qty": 2.0,
        "unmirrored": 1,
    }
    decision = Decision("TEST-ITEM-001", explanation, 4, None, "dry run", None)
    save_decisions(store, [(VARIANT, decision)], NOW)

    response = client.get("/report", headers=operator())

    assert response.status_code == 200
    assert response.json()["rows"] == [
        {
            "variant_id": VARIANT,
            "item_code": "TEST-ITEM-001",
            "shopify_available": 4,
            "computed": 3,
            "old_formula": 4,
            "actual_qty": 5.0,
            "reserved_qty": 1.0,
            "reserved_qty_for_production": 0.0,
            "planned_qty": 2.0,
            "unmirrored": 1,
        }
    ]


def test_report_before_any_computation_is_empty(client: httpx.Client) -> None:
    assert client.get("/report", headers=operator()).json()["rows"] == []


@pytest.mark.parametrize(
    "path",
    ["/problems", "/problem", "/bindings", "/record", "/report", "/order-report"],
)
def test_read_endpoints_take_an_operator_token_for_this_environment(
    client: httpx.Client, path: str
) -> None:
    assert client.get(path).status_code == 401
    assert client.get(path, headers=operator(METRICS_TOKEN)).status_code == 401
    production = operator(environment=Environment.PRODUCTION)
    assert client.get(path, headers=production).status_code == 409


def test_record_without_a_variant_is_a_bad_request(client: httpx.Client) -> None:
    response = client.get("/record", headers=operator())

    assert response.status_code == 400
    assert "variant" in response.json()["error"]


# The write path


def audit_rows(store: sqlite3.Connection) -> list[tuple[str, str, object]]:
    rows = store.execute("SELECT operator, action, detail FROM audit_log").fetchall()
    return [
        (operator, action, None if detail is None else json.loads(detail))
        for operator, action, detail in rows
    ]


@pytest.fixture
def probe(monkeypatch: pytest.MonkeyPatch, worker: FakeWorker) -> list[object]:
    """A POST route at /probe that audits its body; returns the bodies it saw.

    It answers 404 after writing when the body asks it to fail, to show that
    a refused mutation leaves nothing behind.
    """
    seen: list[object] = []

    def handle(server: ApiServer, request: api._Request) -> api._Response:
        seen.append(dict(request.body))
        assert worker.writer_lock.locked()
        assert request.operator is not None
        audit(request.connection, request.operator, "probe", json.dumps({}), NOW)
        if request.body.get("fail"):
            return server.error(HTTPStatus.NOT_FOUND, "probe refused")
        if request.body.get("raise"):
            raise RuntimeError("probe failed")
        if request.body.get("abort"):
            # As SQLite does on its own after a disk-full or I/O error.
            request.connection.execute("ROLLBACK")
            raise RuntimeError("probe failed after the transaction ended")
        return server.json(HTTPStatus.OK, {"done": True})

    monkeypatch.setitem(
        api._ROUTES, "/probe", api._Route("POST", api._Access.OPERATOR, handle)
    )
    return seen


def test_a_mutation_runs_under_the_writer_lock_and_commits(
    client: httpx.Client, store: sqlite3.Connection, probe: list[object]
) -> None:
    response = client.post("/probe", json={"x": 1}, headers=operator(BOB_TOKEN))

    assert response.status_code == 200
    assert response.json() == {"environment": "staging", "done": True}
    assert probe == [{"x": 1}]
    assert audit_rows(store) == [("bob", "probe", {})]


def test_a_refused_mutation_writes_nothing(
    client: httpx.Client, store: sqlite3.Connection, probe: list[object]
) -> None:
    response = client.post("/probe", json={"fail": True}, headers=operator())

    assert response.status_code == 404
    assert audit_rows(store) == []


def test_a_failed_mutation_writes_nothing_and_releases_the_lock(
    client: httpx.Client,
    store: sqlite3.Connection,
    worker: FakeWorker,
    probe: list[object],
) -> None:
    response = client.post("/probe", json={"raise": True}, headers=operator())

    assert response.status_code == 500
    assert response.json()["environment"] == "staging"
    assert audit_rows(store) == []
    assert not worker.writer_lock.locked()


def test_a_mutation_whose_transaction_already_ended_logs_its_own_error(
    client: httpx.Client,
    store: sqlite3.Connection,
    worker: FakeWorker,
    probe: list[object],
    logs: pytest.LogCaptureFixture,
) -> None:
    response = client.post("/probe", json={"abort": True}, headers=operator())

    assert response.status_code == 500
    assert "probe failed after the transaction ended" in logs.text
    assert "no transaction is active" not in logs.text
    assert audit_rows(store) == []
    assert not worker.writer_lock.locked()


def test_a_mutation_while_a_pass_holds_the_lock_is_refused(
    client: httpx.Client,
    store: sqlite3.Connection,
    worker: FakeWorker,
    probe: list[object],
) -> None:
    with worker.writer_lock:
        response = client.post("/probe", json={}, headers=operator())

    assert response.status_code == 503
    body = response.json()
    assert body["environment"] == "staging"
    assert "pass" in body["error"]
    assert "retry" in body["error"]
    assert probe == []
    assert audit_rows(store) == []


def test_a_mutation_waits_for_a_pass_that_ends_within_the_bound(
    client: httpx.Client, worker: FakeWorker, probe: list[object]
) -> None:
    worker.writer_lock.acquire()
    wait = WRITER_LOCK_TIMEOUT_SECONDS / 10
    release = threading.Timer(wait, worker.writer_lock.release)
    release.start()
    try:
        response = client.post("/probe", json={}, headers=operator())
    finally:
        release.join()

    assert response.status_code == 200


@pytest.mark.parametrize(
    ("content", "reason"),
    [
        (b"{not json", "JSON"),
        (b"\xff\xfe", "JSON"),
        (b"[1, 2]", "object"),
        (b"", "object"),
    ],
)
def test_a_body_that_is_not_a_json_object_is_a_bad_request(
    client: httpx.Client, probe: list[object], content: bytes, reason: str
) -> None:
    response = client.post("/probe", content=content, headers=operator())

    assert response.status_code == 400
    assert response.json()["environment"] == "staging"
    assert reason in response.json()["error"]
    assert probe == []


def test_a_body_nested_too_deep_to_parse_is_a_bad_request(
    client: httpx.Client, probe: list[object]
) -> None:
    # As deep as fits within the limit: far past the parser's recursion limit.
    depth = MAX_BODY_BYTES // 2
    content = b"[" * depth + b"]" * depth

    response = client.post("/probe", content=content, headers=operator())

    assert response.status_code == 400
    assert "JSON" in response.json()["error"]
    assert probe == []


def test_a_body_past_the_limit_is_refused(
    client: httpx.Client, probe: list[object]
) -> None:
    content = b" " * (MAX_BODY_BYTES + 1)

    response = client.post("/probe", content=content, headers=operator())

    assert response.status_code == 413
    assert response.json()["environment"] == "staging"
    assert probe == []


@pytest.mark.parametrize("length", ["many", "-1"])
def test_a_bad_content_length_is_a_bad_request(
    server: ApiServer, probe: list[object], length: str
) -> None:
    request = (
        "POST /probe HTTP/1.1\r\n"
        f"{AUTH_HEADER}: Bearer {ALICE_TOKEN}\r\n"
        f"{ENVIRONMENT_HEADER}: staging\r\n"
        f"Content-Length: {length}\r\n\r\n"
    )
    with socket.create_connection(("127.0.0.1", server.port), timeout=5) as raw:
        raw.sendall(request.encode())
        answer = raw.recv(4096)

    assert answer.startswith(b"HTTP/1.0 400")
    assert probe == []


MUTATIONS = {
    "/dry-run": {"on": False},
    "/bindings/accept-sku-change": {"variant": VARIANT, "sku": "TEST-SKU-001-NEW"},
    "/push": {"all": True},
    "/rerun": {"key": f"unbound_sku:{VARIANT}"},
}


@pytest.mark.parametrize("path", MUTATIONS)
def test_a_mutation_takes_an_operator_token_for_this_environment(
    client: httpx.Client, store: sqlite3.Connection, path: str
) -> None:
    def status(headers: dict[str, str]) -> int:
        return client.post(path, json=MUTATIONS[path], headers=headers).status_code

    assert status({}) == 401
    assert status(operator(METRICS_TOKEN)) == 401
    assert status(operator(environment=Environment.PRODUCTION)) == 409
    assert status(bearer(ALICE_TOKEN)) == 409
    assert audit_rows(store) == []


def test_a_mutation_endpoint_refuses_get(
    client: httpx.Client, probe: list[object]
) -> None:
    response = client.get("/probe", headers=operator())

    assert response.status_code == 405
    assert response.headers["allow"] == "POST"


def test_turning_dry_run_off_is_audited_with_the_operators_name(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    response = client.post("/dry-run", json={"on": False}, headers=operator())

    assert response.status_code == 200
    assert response.json() == {
        "environment": "staging",
        "dry_run": False,
        "changed": True,
    }
    assert audit_rows(store) == [("alice", "dry-run", {"old": True, "new": False})]
    assert client.get("/status", headers=operator()).json()["dry_run"] is False


def test_turning_dry_run_back_on_is_audited(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    set_dry_run(store, False)

    response = client.post("/dry-run", json={"on": True}, headers=operator(BOB_TOKEN))

    assert response.json()["dry_run"] is True
    assert audit_rows(store) == [("bob", "dry-run", {"old": False, "new": True})]


def test_dry_run_is_set_while_a_pass_holds_the_lock(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    with worker.writer_lock:
        response = client.post("/dry-run", json={"on": False}, headers=operator())

    assert response.status_code == 200
    assert dry_run(store) is False
    assert audit_rows(store) == [("alice", "dry-run", {"old": True, "new": False})]


def test_setting_dry_run_to_its_state_changes_and_audits_nothing(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    response = client.post("/dry-run", json={"on": True}, headers=operator())

    assert response.status_code == 200
    assert response.json() == {
        "environment": "staging",
        "dry_run": True,
        "changed": False,
    }
    assert audit_rows(store) == []


@pytest.mark.parametrize("body", [{}, {"on": "off"}, {"on": 0}, {"on": None}])
def test_dry_run_needs_a_boolean(
    client: httpx.Client, store: sqlite3.Connection, body: dict[str, object]
) -> None:
    response = client.post("/dry-run", json=body, headers=operator())

    assert response.status_code == 400
    assert response.json()["environment"] == "staging"
    assert "on" in response.json()["error"]
    assert audit_rows(store) == []


def accept_sku_change(
    client: httpx.Client,
    variant_id: str,
    sku: str = "TEST-SKU-001-NEW",
    token: str = ALICE_TOKEN,
) -> httpx.Response:
    return client.post(
        "/bindings/accept-sku-change",
        json={"variant": variant_id, "sku": sku},
        headers=operator(token),
    )


def test_accepting_a_sku_change_records_the_sku_and_asks_for_a_full_pass(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    hold_sku_change(store, VARIANT, "TEST-ITEM-001", "TEST-SKU-001-NEW")
    hold_sku_change(store, OTHER_VARIANT, "TEST-ITEM-002", "TEST-SKU-002-NEW")

    response = accept_sku_change(client, VARIANT, token=BOB_TOKEN)

    accepted = {
        "variant_id": VARIANT,
        "bound_item_code": "TEST-ITEM-001",
        "accepted_sku": "TEST-SKU-001-NEW",
    }
    assert response.status_code == 200
    assert response.json() == {"environment": "staging"} | accepted
    bindings = client.get("/bindings", headers=operator()).json()
    assert [(c["variant_id"], c["accepted_sku"]) for c in bindings["sku_changes"]] == [
        (VARIANT, "TEST-SKU-001-NEW"),
        (OTHER_VARIANT, None),
    ]
    assert audit_rows(store) == [("bob", "accept-sku-change", accepted)]
    assert worker.requests == [PassRequest(full=True, items=())]


def test_accepting_a_sku_other_than_the_recorded_one_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    hold_sku_change(store, VARIANT, "TEST-ITEM-001", "TEST-SKU-001-NEWER")

    response = accept_sku_change(client, VARIANT, "TEST-SKU-001-NEW")

    assert response.status_code == 409
    assert response.json()["environment"] == "staging"
    error = response.json()["error"]
    assert "TEST-SKU-001-NEWER" in error
    assert "TEST-SKU-001-NEW" in error.replace("TEST-SKU-001-NEWER", "")
    assert "bindings" in error
    assert audit_rows(store) == []
    assert load_accepted(store) == {}
    assert worker.requests == []


def test_accepting_a_sku_change_while_a_pass_holds_the_lock_is_refused(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    hold_sku_change(store, VARIANT, "TEST-ITEM-001", "TEST-SKU-001-NEW")

    with worker.writer_lock:
        response = accept_sku_change(client, VARIANT)

    assert response.status_code == 503
    assert audit_rows(store) == []
    assert load_accepted(store) == {}
    assert worker.requests == []


def test_a_mutation_outwaits_one_upstream_attempt() -> None:
    assert api.WRITER_LOCK_TIMEOUT_SECONDS > READ_TIMEOUT_SECONDS


def hold_without_problem(store: sqlite3.Connection) -> None:
    store.execute(
        "INSERT INTO sku_changes (variant_id, bound_item_code, detected_at)"
        " VALUES (?, 'TEST-ITEM-001', ?)",
        (VARIANT, utc_timestamp(NOW)),
    )


def hold_with_resolved_problem(store: sqlite3.Connection) -> None:
    hold_sku_change(store, VARIANT, "TEST-ITEM-001", "TEST-SKU-001-NEW")
    record_check(store, ProblemKind.CHANGED_SKU, [], NOW, checked={VARIANT})


def hold_with_sku(sku: str) -> Callable[[sqlite3.Connection], None]:
    def hold(store: sqlite3.Connection) -> None:
        hold_sku_change(store, VARIANT, "TEST-ITEM-001", sku)

    return hold


@pytest.mark.parametrize(
    ("hold", "message"),
    [
        (hold_without_problem, "retry after the next full pass"),
        (hold_with_resolved_problem, "retry after the next full pass"),
        (hold_with_sku(NO_SKU), "no SKU in Shopify"),
        (hold_with_sku(" \t"), "no SKU in Shopify"),
    ],
    ids=["no problem", "resolved problem", "no SKU", "blank SKU"],
)
def test_accepting_a_sku_change_with_no_sku_to_accept_is_a_conflict(
    client: httpx.Client,
    store: sqlite3.Connection,
    worker: FakeWorker,
    hold: Callable[[sqlite3.Connection], None],
    message: str,
) -> None:
    hold(store)

    response = accept_sku_change(client, VARIANT)

    assert response.status_code == 409
    assert response.json()["environment"] == "staging"
    assert message in response.json()["error"]
    assert audit_rows(store) == []
    assert worker.requests == []
    assert load_accepted(store) == {}


def test_accepting_a_sku_change_on_a_variant_without_one_changes_nothing(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    hold_sku_change(store, OTHER_VARIANT, "TEST-ITEM-002", "TEST-SKU-002-NEW")

    response = accept_sku_change(client, VARIANT)

    assert response.status_code == 404
    assert response.json()["environment"] == "staging"
    assert VARIANT in response.json()["error"]
    assert audit_rows(store) == []
    assert worker.requests == []
    assert store.execute("SELECT count(*) FROM sku_changes").fetchone()[0] == 1


@pytest.mark.parametrize(
    ("body", "field"),
    [
        ({"sku": "TEST-SKU-001-NEW"}, "variant"),
        ({"variant": 1001, "sku": "TEST-SKU-001-NEW"}, "variant"),
        ({"variant": "", "sku": "TEST-SKU-001-NEW"}, "variant"),
        ({"variant": VARIANT}, "sku"),
        ({"variant": VARIANT, "sku": 1}, "sku"),
        ({"variant": VARIANT, "sku": ""}, "sku"),
    ],
)
def test_accepting_a_sku_change_needs_a_variant_and_a_sku(
    client: httpx.Client,
    store: sqlite3.Connection,
    worker: FakeWorker,
    body: dict[str, object],
    field: str,
) -> None:
    hold_sku_change(store, VARIANT, "TEST-ITEM-001", "TEST-SKU-001-NEW")

    response = client.post("/bindings/accept-sku-change", json=body, headers=operator())

    assert response.status_code == 400
    assert f"'{field}'" in response.json()["error"]
    assert audit_rows(store) == []
    assert load_accepted(store) == {}
    assert worker.requests == []


# Push and rerun

PassEffect = Callable[[sqlite3.Connection], None]


@pytest.fixture
def during_pass(store_path: Path, worker: FakeWorker) -> Callable[[PassEffect], None]:
    """Set what the worker's pass does to the store while the API waits."""

    def set_effect(effect: PassEffect) -> None:
        def run() -> None:
            # Runs in the API's thread, so on a connection of its own.
            with closing(open_store(store_path)) as connection:
                effect(connection)

        worker.during_pass = run

    return set_effect


def push(client: httpx.Client, body: dict[str, object]) -> httpx.Response:
    return client.post("/push", json=body, headers=operator())


def test_pushing_a_variant_marks_its_item_and_reports_the_pass(
    client: httpx.Client,
    store: sqlite3.Connection,
    worker: FakeWorker,
    during_pass: Callable[[PassEffect], None],
) -> None:
    bind(store, VARIANT, "TEST-ITEM-001")
    bind(store, OTHER_VARIANT, "TEST-ITEM-002")
    marked: list[list[str]] = []

    def pass_pushes(connection: sqlite3.Connection) -> None:
        marked.append(list(dirty_items(connection)))
        decide(connection, VARIANT, "TEST-ITEM-001")
        record_push(connection, VARIANT, 3, NOW + timedelta(seconds=1))
        clear_dirty(connection, ["TEST-ITEM-001"])

    during_pass(pass_pushes)

    response = push(client, {"variant": VARIANT})

    assert response.status_code == 200
    body = response.json()
    assert body["variant_id"] == VARIANT
    assert body["item_code"] == "TEST-ITEM-001"
    assert body["pass"] == "completed"
    assert body["dry_run"] is True
    assert body["decision"]["action"] == "pushed"
    assert body["decision"]["decided_at"] == utc_timestamp(NOW)
    assert body["push"]["available"] == 3
    assert body["push"]["outcome"] == "pushed"
    assert marked == [["TEST-ITEM-001"]]
    assert worker.requests == [PassRequest(full=False, items=("TEST-ITEM-001",))]
    assert worker.waits == [(1, PASS_WAIT_TIMEOUT_SECONDS)]
    assert audit_rows(store) == [
        ("alice", "push", {"variant_id": VARIANT, "item_code": "TEST-ITEM-001"})
    ]


def test_pushing_a_variant_never_computed_reports_no_decision(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    bind(store, VARIANT, "TEST-ITEM-001")

    body = push(client, {"variant": VARIANT}).json()

    assert body["decision"] is None
    assert body["push"] is None


def test_pushing_all_marks_every_bound_item_and_counts_those_left(
    client: httpx.Client,
    store: sqlite3.Connection,
    worker: FakeWorker,
    during_pass: Callable[[PassEffect], None],
) -> None:
    bind(store, VARIANT, "TEST-ITEM-001")
    bind(store, OTHER_VARIANT, "TEST-ITEM-002")
    during_pass(lambda connection: clear_dirty(connection, ["TEST-ITEM-001"]))

    response = push(client, {"all": True})

    assert response.status_code == 200
    assert response.json() == {
        "environment": "staging",
        "all": True,
        "item_count": 2,
        "still_dirty": 1,
        "dry_run": True,
        "pass": "completed",
    }
    assert worker.requests == [
        PassRequest(full=False, items=("TEST-ITEM-001", "TEST-ITEM-002"))
    ]
    assert audit_rows(store) == [("alice", "push", {"all": True, "item_count": 2})]


def test_a_push_whose_pass_does_not_end_in_time_is_still_accepted(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    bind(store, VARIANT, "TEST-ITEM-001")
    worker.pass_result = PassResult.NOT_FINISHED

    response = push(client, {"variant": VARIANT})

    assert response.status_code == 200
    assert response.json()["pass"] == "not finished"
    assert len(audit_rows(store)) == 1
    assert dirty_items(store).keys() == {"TEST-ITEM-001"}


def test_a_push_whose_pass_ended_early_says_so(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    bind(store, VARIANT, "TEST-ITEM-001")
    worker.pass_result = PassResult.ENDED_EARLY

    response = push(client, {"all": True})

    assert response.status_code == 200
    assert response.json()["pass"] == "ended early"


def test_pushing_an_unbound_variant_is_a_conflict_and_changes_nothing(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    open_unbound(store)

    response = push(client, {"variant": VARIANT})

    assert response.status_code == 409
    assert VARIANT in response.json()["error"]
    assert "record" in response.json()["error"]
    assert audit_rows(store) == []
    assert worker.requests == []
    assert worker.waits == []


def test_pushing_a_held_variant_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    hold_sku_change(store, VARIANT, "TEST-ITEM-001", "TEST-SKU-001-NEW")

    assert push(client, {"variant": VARIANT}).status_code == 409


def test_pushing_an_unknown_variant_is_not_found(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    bind(store, OTHER_VARIANT, "TEST-ITEM-002")

    response = push(client, {"variant": VARIANT})

    assert response.status_code == 404
    assert VARIANT in response.json()["error"]
    assert audit_rows(store) == []
    assert dirty_items(store) == {}
    assert worker.requests == []


def test_pushing_all_with_nothing_bound_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    response = push(client, {"all": True})

    assert response.status_code == 409
    assert audit_rows(store) == []
    assert worker.requests == []


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"variant": ""},
        {"variant": 1001},
        {"all": False},
        {"all": "yes"},
        {"variant": VARIANT, "all": True},
    ],
)
def test_push_needs_a_variant_or_all(
    client: httpx.Client,
    store: sqlite3.Connection,
    worker: FakeWorker,
    body: dict[str, object],
) -> None:
    bind(store, VARIANT, "TEST-ITEM-001")

    response = push(client, body)

    assert response.status_code == 400
    assert "variant" in response.json()["error"]
    assert "all" in response.json()["error"]
    assert worker.requests == []


UNBOUND_KEY = f"unbound_sku:{VARIANT}"


def open_unbound(connection: sqlite3.Connection) -> None:
    record_check(
        connection,
        ProblemKind.UNBOUND_SKU,
        [Problem(ProblemKind.UNBOUND_SKU, VARIANT, {"SKU": "TEST-SKU-001"})],
        NOW,
    )


def rerun(client: httpx.Client, key: object) -> httpx.Response:
    return client.post("/rerun", json={"key": key}, headers=operator(BOB_TOKEN))


def test_rerun_asks_for_a_full_pass_and_reports_the_problem_cleared(
    client: httpx.Client,
    store: sqlite3.Connection,
    worker: FakeWorker,
    during_pass: Callable[[PassEffect], None],
) -> None:
    open_unbound(store)
    later = NOW + timedelta(minutes=1)
    during_pass(
        lambda connection: record_check(connection, ProblemKind.UNBOUND_SKU, [], later)
    )

    response = rerun(client, UNBOUND_KEY)

    assert response.status_code == 200
    body = response.json()
    assert body["pass"] == "completed"
    assert body["dry_run"] is True
    assert body["key"] == body["problem"]["key"] == UNBOUND_KEY
    assert body["problem"]["resolved_at"] == utc_timestamp(later)
    assert worker.requests == [PassRequest(full=True, items=())]
    assert worker.waits == [(1, PASS_WAIT_TIMEOUT_SECONDS)]
    assert audit_rows(store) == [("bob", "rerun", {"key": UNBOUND_KEY})]


def test_rerun_reports_a_problem_still_open(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    open_unbound(store)

    body = rerun(client, UNBOUND_KEY).json()

    assert body["pass"] == "completed"
    assert body["problem"]["resolved_at"] is None


def open_stale_push(connection: sqlite3.Connection) -> str:
    location = make_config().location_id
    record_check(
        connection,
        ProblemKind.STALE_PUSH,
        [Problem(ProblemKind.STALE_PUSH, location, {})],
        NOW,
    )
    return f"{ProblemKind.STALE_PUSH}:{location}"


def test_rerun_of_a_stale_push_in_dry_run_is_a_conflict_and_changes_nothing(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    key = open_stale_push(store)

    response = rerun(client, key)

    assert response.status_code == 409
    assert "dry run" in response.json()["error"]
    assert audit_rows(store) == []
    assert worker.requests == []
    assert worker.waits == []


def test_rerun_of_a_stale_push_with_dry_run_off_asks_for_a_pass(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    set_dry_run(store, False)
    key = open_stale_push(store)

    body = rerun(client, key).json()

    assert body["pass"] == "completed"
    assert body["dry_run"] is False
    assert worker.requests == [PassRequest(full=True, items=())]


def test_a_rerun_whose_pass_does_not_end_in_time_is_still_accepted(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    open_unbound(store)
    worker.pass_result = PassResult.NOT_FINISHED

    response = rerun(client, UNBOUND_KEY)

    assert response.status_code == 200
    assert response.json()["pass"] == "not finished"
    assert len(audit_rows(store)) == 1


def test_a_rerun_whose_pass_ended_early_says_so(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    open_unbound(store)
    worker.pass_result = PassResult.ENDED_EARLY

    response = rerun(client, UNBOUND_KEY)

    assert response.status_code == 200
    assert response.json()["pass"] == "ended early"


@pytest.mark.parametrize("key", [UNBOUND_KEY, "no-such-kind:x", "unbound_sku"])
def test_rerun_of_an_unknown_problem_is_not_found(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker, key: str
) -> None:
    response = rerun(client, key)

    assert response.status_code == 404
    assert key in response.json()["error"]
    assert audit_rows(store) == []
    assert worker.requests == []


@pytest.mark.parametrize("key", [None, "", 7])
def test_rerun_needs_a_key(
    client: httpx.Client, worker: FakeWorker, key: object
) -> None:
    response = rerun(client, key)

    assert response.status_code == 400
    assert "key" in response.json()["error"]
    assert worker.requests == []


# Orders


def orders_mode(store: sqlite3.Connection, mode: OrderMode) -> None:
    with transaction(store):
        set_order_mode(store, mode, NOW - timedelta(hours=1))


def failed_payment(store: sqlite3.Connection, *, halted: bool = False) -> None:
    """Order #1001, booked, its payment failed and the next one waiting."""
    add_order(store, sales_order="SO-0001", sales_invoice="SI-0001")
    add_placement(store)
    add_event(store, PAYMENT, status=EventStatus.FAILED, halted=halted, at=1)
    add_event(store, LATER_PAYMENT, at=2)
    kind = ProblemKind.ORDER_EVENT_HALTED if halted else ProblemKind.ORDER_EVENT_FAILED
    open_problem(store, kind, now=NOW)


def get_order(client: httpx.Client, reference: str) -> httpx.Response:
    return client.get("/order", params={"order": reference}, headers=operator())


def test_order_shows_the_order_its_events_documents_record_and_problems(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    failed_payment(store, halted=True)
    append_record(
        store,
        ORDER_ID,
        NOW,
        "booked",
        {"event": PLACEMENT, "sales order": "SO-0001", "sales invoice": "SI-0001"},
    )

    response = get_order(client, ORDER_ID)

    assert response.status_code == 200
    body = response.json()
    assert body["order"] == {
        "order_id": ORDER_ID,
        "name": ORDER_NAME,
        "created_at": utc_timestamp(LEDGER_TIME - 10 * timedelta(seconds=1)),
        "classification": "connector-owned",
        "dry_run": False,
        "sales_order": "SO-0001",
        "sales_invoice": "SI-0001",
    }
    assert [(e["key"], e["status"], e["halted"]) for e in body["events"]] == [
        (PLACEMENT, "applied", False),
        (PAYMENT, "failed", True),
        (LATER_PAYMENT, "pending", False),
    ]
    assert body["events"][1] | {"occurred_at": None} == {
        "key": PAYMENT,
        "source": "transaction",
        "kind": "SALE",
        "stream": "accounting",
        "state": "",
        "occurred_at": None,
        "status": "failed",
        "halted": True,
    }
    assert body["documents"] == [
        {
            "doctype": "Sales Order",
            "name": "SO-0001",
            "event": PLACEMENT,
            "kind": "Sales Order",
        },
        {
            "doctype": "Sales Invoice",
            "name": "SI-0001",
            "event": PLACEMENT,
            "kind": "Sales Invoice",
        },
    ]
    assert body["record"] == [
        {
            "recorded_at": utc_timestamp(NOW),
            "operator": None,
            "action": "booked",
            "detail": {
                "event": PLACEMENT,
                "sales order": "SO-0001",
                "sales invoice": "SI-0001",
            },
        }
    ]
    (problem,) = body["problems"]
    assert problem["key"] == f"order_event_halted:{ORDER_ID}"
    assert problem["resolved_at"] is None


def test_order_shows_the_problems_under_its_gid(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    failed_payment(store)
    open_problem(store, ProblemKind.ORDER_UNREADABLE, f"{ORDER_GID_PREFIX}{ORDER_ID}")

    problems = get_order(client, ORDER_ID).json()["problems"]

    assert sorted(p["key"] for p in problems) == [
        f"order_event_failed:{ORDER_ID}",
        f"order_unreadable:{ORDER_GID_PREFIX}{ORDER_ID}",
    ]


def test_order_is_found_by_its_name(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    failed_payment(store)

    response = get_order(client, ORDER_NAME)

    assert response.status_code == 200
    assert response.json()["order"]["order_id"] == ORDER_ID


def test_order_shows_resolved_problems_too(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    failed_payment(store)
    record_check(store, ProblemKind.ORDER_EVENT_FAILED, [], NOW)

    (problem,) = get_order(client, ORDER_ID).json()["problems"]

    assert problem["resolved_at"] == utc_timestamp(NOW)


def test_order_shows_erpnexts_messages_newest_first(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    add_order(store)
    # Stored out of time order; the last two share a time.
    add_message(store, "second", NOW - timedelta(minutes=2))
    add_message(store, "first", NOW - timedelta(minutes=3))
    add_message(store, "third", NOW - timedelta(minutes=1))
    add_message(
        store,
        "fourth\nof two lines \x1b[31m",
        NOW - timedelta(minutes=1),
        source_id=FULFILLMENT,
        state="SUCCESS",
    )

    messages = get_order(client, ORDER_ID).json()["messages"]

    assert [m["message"] for m in messages] == [
        "fourth\nof two lines \x1b[31m",
        "third",
        "second",
        "first",
    ]
    assert messages[0] == {
        "recorded_at": utc_timestamp(NOW - timedelta(minutes=1)),
        "first_recorded_at": utc_timestamp(NOW - timedelta(minutes=1)),
        "count": 1,
        "event": f"{FULFILLMENT}#SUCCESS",
        "message": "fourth\nof two lines \x1b[31m",
    }


def test_order_shows_a_refusal_repeated_by_retries_once(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    add_order(store)
    for minutes in (50, 35, 5):
        add_message(store, "not enough stock", NOW - timedelta(minutes=minutes))
    add_message(store, "disabled", NOW - timedelta(minutes=20))
    add_message(
        store, "not enough stock", NOW - timedelta(minutes=60), source_id=FULFILLMENT
    )

    messages = get_order(client, ORDER_ID).json()["messages"]

    assert [(m["event"], m["message"], m["count"]) for m in messages] == [
        (PAYMENT, "not enough stock", 3),
        (PAYMENT, "disabled", 1),
        (FULFILLMENT, "not enough stock", 1),
    ]
    assert messages[0]["recorded_at"] == utc_timestamp(NOW - timedelta(minutes=5))
    assert messages[0]["first_recorded_at"] == utc_timestamp(
        NOW - timedelta(minutes=50)
    )


def test_order_shows_no_messages_of_another_order(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    add_order(store)
    add_order(store, OTHER_ORDER_ID, "#1002")
    add_message(store, "another order's", NOW, order_id=OTHER_ORDER_ID)

    assert get_order(client, ORDER_ID).json()["messages"] == []


def test_order_shows_no_message_past_retention_before_it_is_purged(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    add_order(store)
    cutoff = NOW - ORDER_PAYLOAD_RETENTION
    add_message(store, "past retention", cutoff - timedelta(microseconds=1))
    add_message(store, "at the cutoff", cutoff)

    messages = get_order(client, ORDER_ID).json()["messages"]

    assert [m["message"] for m in messages] == ["at the cutoff"]


@pytest.mark.parametrize("headers", [{}, operator(METRICS_TOKEN)])
def test_order_messages_need_an_operator_token(
    client: httpx.Client, store: sqlite3.Connection, headers: dict[str, str]
) -> None:
    add_order(store)
    add_message(store, "names Testi Asiakas", NOW)

    response = client.get("/order", params={"order": ORDER_ID}, headers=headers)

    assert response.status_code == 401
    assert "Testi Asiakas" not in response.text


def test_an_unknown_order_is_not_found(client: httpx.Client) -> None:
    response = get_order(client, "#9999")

    assert response.status_code == 404
    assert "#9999" in response.json()["error"]


def test_order_needs_the_order_parameter(client: httpx.Client) -> None:
    response = client.get("/order", headers=operator())

    assert response.status_code == 400
    assert "order" in response.json()["error"]


def rerun_order(client: httpx.Client, reference: object) -> httpx.Response:
    return client.post(
        "/order/rerun", json={"order": reference}, headers=operator(BOB_TOKEN)
    )


def halted_events(store: sqlite3.Connection) -> list[str]:
    rows = store.execute("SELECT source_id FROM order_events WHERE halted = 1")
    return [source_id for (source_id,) in rows]


def apply_payment(connection: sqlite3.Connection) -> None:
    connection.execute(
        "UPDATE order_events SET status = 'applied' WHERE source_id = ?", (PAYMENT,)
    )


def test_order_rerun_clears_the_halt_and_asks_for_the_order(
    client: httpx.Client,
    store: sqlite3.Connection,
    worker: FakeWorker,
    during_pass: Callable[[PassEffect], None],
) -> None:
    orders_mode(store, OrderMode.ON)
    failed_payment(store, halted=True)
    during_pass(apply_payment)

    response = rerun_order(client, ORDER_NAME)

    assert response.status_code == 200
    body = response.json()
    assert body["pass"] == "completed"
    assert body["order"]["order_id"] == ORDER_ID
    assert body["unhalted"] == [PAYMENT]
    assert body["reset"] == []
    assert [e["halted"] for e in body["events"]] == [False, False, False]
    assert body["problems"] == []
    assert body["cleared"] is True
    assert worker.requests == [PassRequest(False, (), (ORDER_ID,))]
    assert worker.waits == [(1, PASS_WAIT_TIMEOUT_SECONDS)]
    assert audit_rows(store) == [
        (
            "bob",
            "order-rerun",
            {"order_id": ORDER_ID, "unhalted": [PAYMENT], "reset": []},
        )
    ]
    entry = order_record(store, ORDER_ID)[-1]
    assert (entry.operator, entry.action) == ("bob", "rerun")


def test_order_rerun_reports_what_the_pass_left_open(
    client: httpx.Client,
    store: sqlite3.Connection,
    during_pass: Callable[[PassEffect], None],
) -> None:
    orders_mode(store, OrderMode.ON)
    failed_payment(store)
    during_pass(apply_payment)

    body = rerun_order(client, ORDER_ID).json()

    assert body["events"][1]["status"] == "applied"
    (problem,) = body["problems"]
    assert problem["key"] == f"order_event_failed:{ORDER_ID}"
    assert body["cleared"] is False


def test_order_rerun_shows_the_documents_its_pass_booked(
    client: httpx.Client,
    store: sqlite3.Connection,
    during_pass: Callable[[PassEffect], None],
) -> None:
    orders_mode(store, OrderMode.ON)
    add_order(store)
    add_placement(store, EventStatus.FAILED)
    open_problem(store, ProblemKind.ORDER_EVENT_FAILED, now=NOW)

    def book_placement(connection: sqlite3.Connection) -> None:
        connection.execute(
            "UPDATE orders SET sales_order = ?, sales_invoice = ? WHERE order_id = ?",
            ("SO-0001", "SI-0001", ORDER_ID),
        )

    during_pass(book_placement)

    body = rerun_order(client, ORDER_ID).json()

    assert body["order"]["sales_order"] == "SO-0001"
    assert body["order"]["sales_invoice"] == "SI-0001"


def test_an_open_notice_does_not_keep_a_rerun_from_clearing(
    client: httpx.Client,
    store: sqlite3.Connection,
    during_pass: Callable[[PassEffect], None],
) -> None:
    orders_mode(store, OrderMode.ON)
    failed_payment(store, halted=True)
    during_pass(apply_payment)
    open_problem(store, ProblemKind.ORDER_VAT_ID, now=NOW)

    body = rerun_order(client, ORDER_ID).json()

    assert [p["kind"] for p in body["problems"]] == ["order_vat_id"]
    assert body["cleared"] is True


def test_an_unreadable_order_keeps_a_rerun_from_clearing(
    client: httpx.Client,
    store: sqlite3.Connection,
    during_pass: Callable[[PassEffect], None],
) -> None:
    orders_mode(store, OrderMode.ON)
    failed_payment(store, halted=True)
    open_problem(store, ProblemKind.ORDER_UNREADABLE, f"{ORDER_GID_PREFIX}{ORDER_ID}")
    during_pass(apply_payment)

    body = rerun_order(client, ORDER_ID).json()

    assert [p["kind"] for p in body["problems"]] == ["order_unreadable"]
    assert body["cleared"] is False


def test_order_rerun_in_dry_run_sets_failed_events_pending(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    orders_mode(store, OrderMode.DRY_RUN)
    failed_payment(store)

    body = rerun_order(client, ORDER_ID).json()

    assert body["reset"] == [PAYMENT]
    assert body["events"][1]["status"] == "pending"


@pytest.mark.parametrize("halted", [False, True])
def test_an_order_rerun_whose_event_still_fails_is_not_cleared(
    client: httpx.Client,
    store: sqlite3.Connection,
    during_pass: Callable[[PassEffect], None],
    halted: bool,
) -> None:
    # Booking in dry run opens no problem for an event it fails.
    orders_mode(store, OrderMode.DRY_RUN)
    failed_payment(store)

    def fail_again(connection: sqlite3.Connection) -> None:
        record_check(connection, ProblemKind.ORDER_EVENT_FAILED, [], NOW)
        connection.execute(
            "UPDATE order_events SET status = 'failed', halted = ? WHERE source_id = ?",
            (int(halted), PAYMENT),
        )

    during_pass(fail_again)

    body = rerun_order(client, ORDER_ID).json()

    assert body["problems"] == []
    assert body["cleared"] is False


def test_an_order_rerun_whose_pass_does_not_end_in_time_is_accepted(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    orders_mode(store, OrderMode.ON)
    failed_payment(store)
    worker.pass_result = PassResult.NOT_FINISHED

    response = rerun_order(client, ORDER_ID)

    assert response.status_code == 200
    assert response.json()["pass"] == "not finished"


def test_order_rerun_of_an_order_the_connector_does_not_own_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    orders_mode(store, OrderMode.ON)
    add_order(store, classification="pre-cutover")
    add_event(store, PAYMENT, status=EventStatus.FAILED, halted=True)

    response = rerun_order(client, ORDER_ID)

    assert response.status_code == 409
    assert "pre-cutover" in response.json()["error"]
    assert halted_events(store) == [PAYMENT]
    assert audit_rows(store) == []
    assert worker.requests == []


def test_order_rerun_with_orders_off_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    failed_payment(store, halted=True)

    response = rerun_order(client, ORDER_ID)

    assert response.status_code == 409
    assert "off" in response.json()["error"]
    assert halted_events(store) == [PAYMENT]


@pytest.mark.parametrize("orders_config", [None])
def test_order_rerun_without_an_orders_section_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    orders_mode(store, OrderMode.ON)
    failed_payment(store, halted=True)

    response = rerun_order(client, ORDER_ID)

    assert response.status_code == 409
    assert "[orders]" in response.json()["error"]


@pytest.mark.parametrize(
    ("reference", "status"), [("#9999", 404), ("", 400), (None, 400), (1001, 400)]
)
def test_order_rerun_needs_a_known_order(
    client: httpx.Client, store: sqlite3.Connection, reference: object, status: int
) -> None:
    orders_mode(store, OrderMode.ON)

    assert rerun_order(client, reference).status_code == status
    assert audit_rows(store) == []


def skip_event(
    client: httpx.Client, event: object, reason: object = "Paid by bank transfer"
) -> httpx.Response:
    return client.post(
        "/order/skip",
        json={"order": ORDER_NAME, "event": event, "reason": reason},
        headers=operator(),
    )


def test_order_skip_marks_the_event_skipped_and_asks_for_the_order(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    orders_mode(store, OrderMode.ON)
    failed_payment(store)

    response = skip_event(client, PAYMENT)

    assert response.status_code == 200
    body = response.json()
    assert body["skipped"] == [PAYMENT]
    assert [e["status"] for e in body["events"]] == ["applied", "skipped", "pending"]
    assert body["problems"] == []
    assert worker.requests == [PassRequest(False, (), (ORDER_ID,))]
    assert worker.waits == []
    assert audit_rows(store) == [
        (
            "alice",
            "order-skip",
            {
                "order_id": ORDER_ID,
                "event": PAYMENT,
                "reason": "Paid by bank transfer",
                "skipped": [PAYMENT],
            },
        )
    ]
    entry = order_record(store, ORDER_ID)[-1]
    assert (entry.operator, entry.action) == ("alice", "skipped")
    assert entry.detail["reason"] == "Paid by bank transfer"


def test_order_skip_of_an_event_that_has_not_failed_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection, worker: FakeWorker
) -> None:
    failed_payment(store)

    response = skip_event(client, LATER_PAYMENT)

    assert response.status_code == 409
    assert "pending" in response.json()["error"]
    assert audit_rows(store) == []
    assert worker.requests == []


def test_order_skip_of_another_orders_event_is_not_found(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    failed_payment(store)
    add_order(store, OTHER_ORDER_ID, "#1002")
    other = "gid://shopify/OrderTransaction/99"
    add_event(store, other, order_id=OTHER_ORDER_ID, status=EventStatus.FAILED)

    response = skip_event(client, other)

    assert response.status_code == 404
    assert other in response.json()["error"]


@pytest.mark.parametrize("reason", ["", "  ", None])
def test_order_skip_needs_a_reason(
    client: httpx.Client, store: sqlite3.Connection, reason: object
) -> None:
    failed_payment(store)

    response = skip_event(client, PAYMENT, reason)

    assert response.status_code == 400
    assert "reason" in response.json()["error"]
    assert audit_rows(store) == []


def test_order_skip_needs_an_event(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    failed_payment(store)

    response = skip_event(client, None)

    assert response.status_code == 400
    assert "event" in response.json()["error"]


def amended_invoice(store: sqlite3.Connection, documents: FakeDocuments) -> None:
    add_amended_invoice(store, documents, now=NOW)


def accept_order(
    client: httpx.Client, reference: object = ORDER_NAME
) -> httpx.Response:
    return client.post(
        "/order/accept", json={"order": reference}, headers=operator(BOB_TOKEN)
    )


def acceptances(store: sqlite3.Connection) -> list[RecordEntry]:
    return [e for e in order_record(store, ORDER_ID) if e.action == "accepted"]


def test_order_accept_records_the_documents_and_closes_the_divergence(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    worker: FakeWorker,
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)

    response = accept_order(client)

    assert response.status_code == 200
    body = response.json()
    assert body["order"]["order_id"] == ORDER_ID
    assert body["documents"] == [
        {
            "doctype": "Sales Order",
            "kind": "Sales Order",
            "booked": "SO-0001",
            "accepted": "SO-0001",
            "totals": BOOKED_TOTALS,
        },
        {
            "doctype": "Sales Invoice",
            "kind": "Sales Invoice",
            "booked": "SI-0001",
            "accepted": "SI-0001-1",
            "totals": {"grand_total": "50.00"},
        },
    ]
    assert body["problems"] == []
    assert worker.requests == []
    assert audit_rows(store) == [
        (
            "bob",
            "order-accept",
            {"order_id": ORDER_ID, "documents": body["documents"]},
        )
    ]
    (entry,) = acceptances(store)
    assert entry.operator == "bob"


def test_order_shows_the_accepted_invoice_after_accepting(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)

    assert accept_order(client).status_code == 200

    shown = get_order(client, ORDER_NAME).json()["order"]
    assert (shown["sales_order"], shown["sales_invoice"]) == ("SO-0001", "SI-0001-1")


def test_order_accept_answers_with_the_accepted_sales_order(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)
    (sales_order,) = documents.docs["Sales Order"]
    sales_order["docstatus"] = 2
    documents.docs["Sales Order"].append(
        {
            "name": "SO-0001-1",
            "docstatus": 1,
            "amended_from": "SO-0001",
            "grand_total": 46.0,
        }
    )

    response = accept_order(client)

    assert response.status_code == 200
    answered = response.json()["order"]
    assert (answered["sales_order"], answered["sales_invoice"]) == (
        "SO-0001-1",
        "SI-0001-1",
    )


def test_order_accept_without_a_divergence_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)
    record_check(store, ProblemKind.ORDER_DIVERGED, [], NOW)
    documents.requests.clear()

    response = accept_order(client)

    assert response.status_code == 409
    assert "diverged" in response.json()["error"]
    assert audit_rows(store) == []
    assert acceptances(store) == []
    assert documents.requests == []


@pytest.mark.parametrize("mode", [OrderMode.OFF, OrderMode.DRY_RUN])
def test_order_accept_outside_order_mode_on_is_a_conflict(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    mode: OrderMode,
) -> None:
    if mode is not OrderMode.OFF:
        orders_mode(store, mode)
    amended_invoice(store, documents)

    response = accept_order(client)

    assert response.status_code == 409
    assert str(mode) in response.json()["error"]
    assert audit_rows(store) == []
    assert acceptances(store) == []


@pytest.mark.parametrize("orders_config", [None])
def test_order_accept_without_an_orders_section_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)

    response = accept_order(client)

    assert response.status_code == 409
    assert "[orders]" in response.json()["error"]


@pytest.mark.parametrize(
    ("reference", "status"), [("#9999", 404), ("", 400), (None, 400)]
)
def test_order_accept_needs_a_known_order(
    client: httpx.Client, store: sqlite3.Connection, reference: object, status: int
) -> None:
    orders_mode(store, OrderMode.ON)

    assert accept_order(client, reference).status_code == status
    assert audit_rows(store) == []


def test_order_accept_while_erpnext_fails_writes_nothing(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)
    documents.down = True

    response = accept_order(client)

    assert response.status_code == 502
    assert "ERPNext" in response.json()["error"]
    assert audit_rows(store) == []
    assert acceptances(store) == []
    problem = get_problem(store, ProblemKind.ORDER_DIVERGED, ORDER_ID)
    assert problem is not None and problem.resolved_at is None


def test_order_accept_when_erpnext_fails_part_way_writes_nothing(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)

    def fail_after_the_first_read() -> None:
        documents.down = len(documents.requests) > 1

    documents.hold = fail_after_the_first_read

    response = accept_order(client)

    assert response.status_code == 502
    assert audit_rows(store) == []
    assert acceptances(store) == []
    assert get_order(client, ORDER_NAME).json()["order"]["sales_invoice"] == "SI-0001"
    assert [p.kind for p in open_problems(store)] == [ProblemKind.ORDER_DIVERGED]


@pytest.mark.parametrize("accept_read_deadline", [0.05])
def test_order_accept_past_its_read_deadline_is_unavailable_and_writes_nothing(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)
    documents.hold = lambda: time.sleep(0.1)

    response = accept_order(client)

    assert response.status_code == 503
    assert "ERPNext" in response.json()["error"]
    assert len(documents.requests) == 1
    assert audit_rows(store) == []
    assert acceptances(store) == []
    assert get_order(client, ORDER_NAME).json()["order"]["sales_invoice"] == "SI-0001"
    assert [p.kind for p in open_problems(store)] == [ProblemKind.ORDER_DIVERGED]


def test_dry_run_is_set_while_an_accept_waits_on_erpnext(
    server: ApiServer,
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)
    reading, release = threading.Event(), threading.Event()

    def slow() -> None:
        reading.set()
        release.wait(SLOW_ERPNEXT_SECONDS)

    documents.hold = slow
    accepted: list[httpx.Response] = []

    def accept() -> None:
        with httpx.Client(base_url=f"http://127.0.0.1:{server.port}") as other:
            accepted.append(accept_order(other))

    thread = threading.Thread(target=accept)
    thread.start()
    try:
        assert reading.wait(SLOW_ERPNEXT_SECONDS)
        response = client.post("/dry-run", json={"on": False}, headers=operator())
    finally:
        release.set()
        thread.join()

    assert response.status_code == 200
    assert [r.status_code for r in accepted] == [200]


def test_order_accept_of_documents_that_would_still_diverge_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)
    documents.doc("Sales Invoice", "SI-0001-1")["docstatus"] = 0

    response = accept_order(client)

    assert response.status_code == 409
    assert "SI-0001-1: not submitted" in response.json()["error"]
    assert audit_rows(store) == []
    assert acceptances(store) == []
    assert [p.kind for p in open_problems(store)] == [ProblemKind.ORDER_DIVERGED]


def test_order_accept_while_a_pass_holds_the_lock_is_refused(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    worker: FakeWorker,
) -> None:
    orders_mode(store, OrderMode.ON)
    amended_invoice(store, documents)

    with worker.writer_lock:
        response = accept_order(client)

    assert response.status_code == 503
    assert audit_rows(store) == []
    assert acceptances(store) == []


def post_order_mode(
    client: httpx.Client, mode: object, token: str = ALICE_TOKEN
) -> httpx.Response:
    return client.post("/order-mode", json={"mode": mode}, headers=operator(token))


def test_order_mode_goes_from_off_through_dry_run_to_on_audited(
    client: httpx.Client, store: sqlite3.Connection, clock: Clock
) -> None:
    dry = post_order_mode(client, "dry-run")
    clock.now = NOW + timedelta(days=1)
    on = post_order_mode(client, "on", BOB_TOKEN)

    assert dry.status_code == on.status_code == 200
    assert dry.json() == {
        "environment": "staging",
        "order_mode": "dry-run",
        "changed": True,
        "cutover_at": None,
        "dry_run_started_at": utc_timestamp(NOW),
    }
    assert on.json() == {
        "environment": "staging",
        "order_mode": "on",
        "changed": True,
        "cutover_at": utc_timestamp(NOW + timedelta(days=1)),
        "dry_run_started_at": None,
    }
    assert audit_rows(store) == [
        ("alice", "order-mode", {"old": "off", "new": "dry-run"}),
        ("bob", "order-mode", {"old": "dry-run", "new": "on"}),
    ]
    assert client.get("/status", headers=operator()).json()["order_mode"] == "on"


def test_order_mode_set_to_its_state_changes_and_audits_nothing(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    response = post_order_mode(client, "off")

    assert response.status_code == 200
    assert response.json()["changed"] is False
    assert audit_rows(store) == []


def test_order_dry_run_after_the_cutover_is_a_conflict(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    orders_mode(store, OrderMode.ON)

    response = post_order_mode(client, "dry-run")

    assert response.status_code == 409
    assert "cutover" in response.json()["error"]
    assert audit_rows(store) == []


@pytest.mark.parametrize("orders_config", [None])
@pytest.mark.parametrize("mode", ["dry-run", "on"])
def test_orders_without_an_orders_section_cannot_be_turned_on(
    client: httpx.Client, store: sqlite3.Connection, mode: str
) -> None:
    response = post_order_mode(client, mode)

    assert response.status_code == 409
    assert "[orders]" in response.json()["error"]
    assert audit_rows(store) == []


@pytest.mark.parametrize("orders_config", [None])
def test_orders_without_an_orders_section_can_be_turned_off(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    orders_mode(store, OrderMode.ON)

    response = post_order_mode(client, "off")

    assert response.status_code == 200
    assert response.json()["order_mode"] == "off"


@pytest.mark.parametrize("mode", [None, "maybe", True])
def test_order_mode_needs_a_mode(
    client: httpx.Client, store: sqlite3.Connection, mode: object
) -> None:
    response = post_order_mode(client, mode)

    assert response.status_code == 400
    assert "mode" in response.json()["error"]


def test_order_mode_on_takes_a_given_cutover_and_audits_it(
    client: httpx.Client, store: sqlite3.Connection, clock: Clock
) -> None:
    clock.now = NOW + timedelta(minutes=10)

    response = client.post(
        "/order-mode",
        json={"mode": "on", "cutover": "2026-11-13T12:05:00+02:00"},
        headers=operator(),
    )

    assert response.status_code == 200
    assert response.json()["cutover_at"] == utc_timestamp(NOW + timedelta(minutes=5))
    assert audit_rows(store) == [
        (
            "alice",
            "order-mode",
            {
                "old": "off",
                "new": "on",
                "cutover": utc_timestamp(NOW + timedelta(minutes=5)),
            },
        )
    ]


def test_order_mode_on_again_with_a_later_cutover_records_it(
    client: httpx.Client, store: sqlite3.Connection, clock: Clock
) -> None:
    orders_mode(store, OrderMode.ON)
    post_order_mode(client, "off")
    clock.now = NOW + timedelta(hours=2)

    response = client.post(
        "/order-mode",
        json={"mode": "on", "cutover": "2026-11-13T11:00:00Z"},
        headers=operator(),
    )

    assert response.status_code == 200
    assert response.json()["changed"] is True
    assert response.json()["cutover_at"] == utc_timestamp(NOW + timedelta(hours=1))


@pytest.mark.parametrize(
    "cutover", ["2026-11-13T09:00:00", "yesterday", 1731488400, ""]
)
def test_order_mode_needs_a_cutover_with_an_offset(
    client: httpx.Client, store: sqlite3.Connection, cutover: object
) -> None:
    response = client.post(
        "/order-mode", json={"mode": "on", "cutover": cutover}, headers=operator()
    )

    assert response.status_code == 400
    assert "cutover" in response.json()["error"]
    assert order_settings(store).mode is OrderMode.OFF
    assert audit_rows(store) == []


@pytest.mark.parametrize(
    ("mode", "cutover", "message"),
    [
        ("on", "2026-11-13T10:00:01Z", "future"),
        ("dry-run", "2026-11-13T09:00:00Z", "only with on"),
        ("off", "2026-11-13T09:00:00Z", "only with on"),
    ],
)
def test_order_mode_refuses_a_cutover_it_cannot_take(
    client: httpx.Client,
    store: sqlite3.Connection,
    mode: str,
    cutover: str,
    message: str,
) -> None:
    response = client.post(
        "/order-mode", json={"mode": mode, "cutover": cutover}, headers=operator()
    )

    assert response.status_code == 409
    assert message in response.json()["error"]
    assert order_settings(store).mode is OrderMode.OFF
    assert audit_rows(store) == []


def test_order_mode_refuses_a_cutover_while_orders_are_on(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    orders_mode(store, OrderMode.ON)
    before = order_settings(store).cutover_at

    response = client.post(
        "/order-mode",
        json={"mode": "on", "cutover": "2026-11-13T09:59:00Z"},
        headers=operator(),
    )

    assert response.status_code == 409
    assert "already on" in response.json()["error"]
    assert order_settings(store).cutover_at == before
    assert audit_rows(store) == []


def test_order_report_counts_dry_run_placements_and_lists_differences(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    add_order(store, dry_run=True)
    add_placement(store)
    with transaction(store):
        append_record(
            store,
            ORDER_ID,
            LEDGER_TIME,
            "would book",
            {
                "event": PLACEMENT,
                "totals": {"grand_total": "46.00"},
                "tax": "9.34",
                "shopify totals": {"grand_total": "46.10", "tax": "9.34"},
            },
        )

    response = client.get("/order-report", headers=operator())

    assert response.status_code == 200
    assert response.json() == {
        "environment": "staging",
        "compared": 1,
        "matching": 0,
        "not_comparable": 0,
        "blocked": 0,
        "differing": [
            {
                "order": ORDER_NAME,
                "built_total": "46.00",
                "shopify_total": "46.10",
                "built_tax": "9.34",
                "shopify_tax": "9.34",
            }
        ],
    }


# Refund booking


def refund_items(documents: FakeDocuments) -> None:
    documents.add_item("SHIPPING")
    documents.add_item("ADJUSTMENT")


def orders_on(store: sqlite3.Connection) -> None:
    with transaction(store):
        set_order_mode(store, OrderMode.ON, NOW - timedelta(hours=1))


def post_refund_booking(
    client: httpx.Client, on: object, token: str = ALICE_TOKEN
) -> httpx.Response:
    return client.post("/refund-booking", json={"on": on}, headers=operator(token))


def test_refund_booking_goes_on_and_off_audited_and_shown_in_status(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    clock: Clock,
) -> None:
    refund_items(documents)
    orders_on(store)

    on = post_refund_booking(client, True)
    status = client.get("/status", headers=operator()).json()
    clock.now = NOW + timedelta(hours=1)
    off = post_refund_booking(client, False, BOB_TOKEN)

    since = utc_timestamp(NOW)
    assert on.status_code == off.status_code == 200
    assert on.json() == {
        "environment": "staging",
        "refund_booking_since": since,
        "changed": True,
        "manual": [],
    }
    assert status["refund_booking_since"] == since
    assert off.json() == {
        "environment": "staging",
        "refund_booking_since": None,
        "changed": True,
        "manual": [],
    }
    assert audit_rows(store) == [
        ("alice", "refund-booking", {"old": None, "new": since}),
        ("bob", "refund-booking", {"old": since, "new": None, "manual": []}),
    ]
    status = client.get("/status", headers=operator()).json()
    assert status["refund_booking_since"] is None


def test_refund_booking_set_to_its_state_changes_and_audits_nothing(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    refund_items(documents)
    orders_on(store)
    post_refund_booking(client, True)
    reads = len(documents.requests)

    again = post_refund_booking(client, True)
    off = post_refund_booking(client, False)
    off_again = post_refund_booking(client, False)

    assert again.json()["changed"] is False
    assert again.json()["refund_booking_since"] == utc_timestamp(NOW)
    assert off.json()["changed"] is True
    assert off_again.json()["changed"] is False
    assert len(documents.requests) == reads
    assert [row[1] for row in audit_rows(store)] == ["refund-booking"] * 2


def test_refund_booking_on_while_on_with_orders_off_changes_nothing(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    refund_items(documents)
    orders_on(store)
    post_refund_booking(client, True)
    orders_mode(store, OrderMode.OFF)

    again = post_refund_booking(client, True)

    assert again.status_code == 200
    assert again.json()["changed"] is False
    assert again.json()["refund_booking_since"] == utc_timestamp(NOW)
    assert [row[1] for row in audit_rows(store)] == ["refund-booking"]


def test_refund_booking_off_makes_a_waiting_refund_manual(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    refund_items(documents)
    orders_on(store)
    post_refund_booking(client, True)
    add_order(store)
    add_placement(store)
    agreement = "gid://shopify/RefundAgreement/5"
    add_event(
        store,
        agreement,
        source="agreement",
        kind="REFUND",
        refund="gid://shopify/Refund/9",
    )

    response = post_refund_booking(client, False)

    assert response.json()["manual"] == [agreement]
    assert audit_rows(store)[-1][2] == {
        "old": utc_timestamp(NOW),
        "new": None,
        "manual": [agreement],
    }
    entry = order_record(store, ORDER_ID)[-1]
    assert (entry.operator, entry.action) == ("alice", "manual")


@pytest.mark.parametrize("on", [None, "on", 1])
def test_refund_booking_needs_on_as_a_boolean(
    client: httpx.Client, store: sqlite3.Connection, on: object
) -> None:
    response = post_refund_booking(client, on)

    assert response.status_code == 400
    assert "'on'" in response.json()["error"]
    assert audit_rows(store) == []


def assert_refused(
    response: httpx.Response, store: sqlite3.Connection, *words: str
) -> None:
    assert response.status_code == 409
    for word in words:
        assert word in response.json()["error"]
    assert audit_rows(store) == []
    assert order_settings(store).refund_booking_since is None


def test_refund_booking_needs_orders_on(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    refund_items(documents)

    response = post_refund_booking(client, True)

    assert_refused(response, store, "orders are off")
    assert documents.requests == []


@pytest.mark.parametrize("orders_config", [None])
def test_refund_booking_needs_an_orders_section(
    client: httpx.Client, store: sqlite3.Connection
) -> None:
    assert_refused(post_refund_booking(client, True), store, "[orders]")


@pytest.mark.parametrize(
    "orders_config", [replace(make_orders_config(), adjustment_item=None)]
)
def test_refund_booking_needs_the_adjustment_item_set(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    refund_items(documents)
    orders_on(store)

    response = post_refund_booking(client, True)

    assert_refused(response, store, "orders.adjustment_item is not set")


def test_refund_booking_needs_the_adjustment_item_in_erpnext(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    documents.add_item("SHIPPING")
    orders_on(store)

    response = post_refund_booking(client, True)

    assert_refused(response, store, "Item 'ADJUSTMENT' does not exist in ERPNext")


def test_refund_booking_reports_an_erpnext_outage_and_stays_off(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_on(store)
    documents.down = True

    response = post_refund_booking(client, True)

    assert response.status_code == 502
    assert "ERPNext" in response.json()["error"]
    assert audit_rows(store) == []
    assert order_settings(store).refund_booking_since is None


@pytest.mark.parametrize("accept_read_deadline", [0.05])
def test_refund_booking_past_its_read_deadline_is_unavailable_and_stays_off(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    refund_items(documents)
    orders_on(store)
    documents.hold = lambda: time.sleep(0.1)

    response = post_refund_booking(client, True)

    assert response.status_code == 503
    assert "ERPNext" in response.json()["error"]
    assert audit_rows(store) == []
    assert order_settings(store).refund_booking_since is None


def test_refund_booking_waits_for_a_running_pass(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    worker: FakeWorker,
) -> None:
    refund_items(documents)
    orders_on(store)

    with worker.writer_lock:
        response = post_refund_booking(client, True)

    assert response.status_code == 503
    assert documents.requests == []
    assert order_settings(store).refund_booking_since is None


# Work Orders

WORK_ORDER = "MFG-WO-2026-00001"
STOCK_ENTRY = "MAT-STE-2026-00001"
COST_ACCOUNT_FIELD = "default_operating_cost_account"


def cost_account(documents: FakeDocuments, account: str | None) -> None:
    company = make_orders_config().company
    documents.docs["Company"] = [{"name": company, COST_ACCOUNT_FIELD: account}]


def work_order_setup(documents: FakeDocuments) -> None:
    documents.docs["Work Order"] = [{"name": WORK_ORDER, "docstatus": 1}]
    documents.docs["Stock Entry"] = [{"name": STOCK_ENTRY, "docstatus": 1}]
    documents.granted = {
        (doctype, perm)
        for doctype in ("Work Order", "Stock Entry")
        for perm in ("create", "submit")
    }
    cost_account(documents, "Costs - EX")


def post_work_orders(
    client: httpx.Client, on: object, token: str = ALICE_TOKEN
) -> httpx.Response:
    return client.post("/work-orders", json={"on": on}, headers=operator(token))


def test_work_orders_go_on_and_off_audited_and_shown_in_status(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    clock: Clock,
) -> None:
    work_order_setup(documents)
    orders_on(store)

    on = post_work_orders(client, True)
    status = client.get("/status", headers=operator()).json()
    clock.now = NOW + timedelta(hours=1)
    off = post_work_orders(client, False, BOB_TOKEN)

    since = utc_timestamp(NOW)
    assert on.status_code == off.status_code == 200
    assert on.json() == {
        "environment": "staging",
        "work_orders_since": since,
        "changed": True,
    }
    assert status["work_orders_since"] == since
    assert off.json() == {
        "environment": "staging",
        "work_orders_since": None,
        "changed": True,
    }
    assert audit_rows(store) == [
        ("alice", "work-orders", {"old": None, "new": since}),
        ("bob", "work-orders", {"old": since, "new": None}),
    ]
    status = client.get("/status", headers=operator()).json()
    assert status["work_orders_since"] is None


def test_work_orders_on_while_on_with_orders_off_changes_nothing(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    work_order_setup(documents)
    orders_on(store)
    post_work_orders(client, True)
    orders_mode(store, OrderMode.OFF)
    reads = len(documents.requests)

    again = post_work_orders(client, True)

    assert again.status_code == 200
    assert again.json()["changed"] is False
    assert again.json()["work_orders_since"] == utc_timestamp(NOW)
    assert len(documents.requests) == reads
    assert [row[1] for row in audit_rows(store)] == ["work-orders"]


def test_work_orders_set_to_their_state_change_and_audit_nothing(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    work_order_setup(documents)
    orders_on(store)
    post_work_orders(client, True)
    reads = len(documents.requests)

    again = post_work_orders(client, True)
    off = post_work_orders(client, False)
    off_again = post_work_orders(client, False)

    assert again.status_code == 200
    assert again.json()["changed"] is False
    assert again.json()["work_orders_since"] == utc_timestamp(NOW)
    assert off.json()["changed"] is True
    assert off_again.json()["changed"] is False
    assert len(documents.requests) == reads
    assert [row[1] for row in audit_rows(store)] == ["work-orders"] * 2


def test_work_orders_on_a_site_without_one_go_on_with_the_manufacturing_role(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    documents.roles.append("Manufacturing User")
    cost_account(documents, "Costs - EX")
    orders_on(store)

    response = post_work_orders(client, True)

    assert response.status_code == 200
    assert order_settings(store).work_orders_since == NOW


def assert_work_orders_refused(
    response: httpx.Response, store: sqlite3.Connection, *words: str
) -> None:
    assert response.status_code == 409
    for word in words:
        assert word in response.json()["error"]
    assert audit_rows(store) == []
    assert order_settings(store).work_orders_since is None


@pytest.mark.parametrize(
    ("doctype", "plural"),
    [("Work Order", "Work Orders"), ("Stock Entry", "Stock Entries")],
)
@pytest.mark.parametrize("missing", ["create", "submit"])
def test_work_orders_need_create_and_submit_permission(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    doctype: str,
    plural: str,
    missing: str,
) -> None:
    work_order_setup(documents)
    documents.granted.discard((doctype, missing))
    orders_on(store)

    response = post_work_orders(client, True)

    assert_work_orders_refused(
        response,
        store,
        "Work Orders cannot go on",
        f"may not {missing} {plural}",
        "Manufacturing User",
    )


def test_work_orders_need_the_companys_operating_cost_account(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    work_order_setup(documents)
    cost_account(documents, None)
    orders_on(store)

    response = post_work_orders(client, True)

    assert_work_orders_refused(
        response, store, "Work Orders cannot go on", "Company", COST_ACCOUNT_FIELD
    )


def test_work_orders_on_a_site_without_one_need_the_manufacturing_role(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_on(store)

    response = post_work_orders(client, True)

    assert_work_orders_refused(response, store, "lacks the Manufacturing User role")


@pytest.mark.parametrize("mode", [OrderMode.OFF, OrderMode.DRY_RUN])
def test_work_orders_need_orders_on(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    mode: OrderMode,
) -> None:
    work_order_setup(documents)
    orders_mode(store, mode)

    response = post_work_orders(client, True)

    assert_work_orders_refused(
        response, store, f"orders are {mode}; Work Orders need orders on"
    )
    assert documents.requests == []


@pytest.mark.parametrize("orders_config", [None])
def test_work_orders_need_an_orders_section(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    response = post_work_orders(client, True)

    assert_work_orders_refused(response, store, "[orders]", "Work Orders need it")
    assert documents.requests == []


@pytest.mark.parametrize("on", [None, "on", 1])
def test_work_orders_need_on_as_a_boolean(
    client: httpx.Client, store: sqlite3.Connection, on: object
) -> None:
    response = post_work_orders(client, on)

    assert response.status_code == 400
    assert "'on'" in response.json()["error"]
    assert audit_rows(store) == []


def test_work_orders_report_an_erpnext_outage_and_stay_off(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    orders_on(store)
    documents.down = True

    response = post_work_orders(client, True)

    assert response.status_code == 502
    assert "cannot check the Work Order setup" in response.json()["error"]
    assert audit_rows(store) == []
    assert order_settings(store).work_orders_since is None


def test_work_orders_stay_off_when_only_the_company_read_fails(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    work_order_setup(documents)
    orders_on(store)
    documents.failing_lists.add("Company")

    response = post_work_orders(client, True)

    assert response.status_code == 502
    assert "cannot check the Work Order setup" in response.json()["error"]
    assert audit_rows(store) == []
    assert order_settings(store).work_orders_since is None


@pytest.mark.parametrize("accept_read_deadline", [0.05])
def test_work_orders_past_their_read_deadline_are_unavailable_and_stay_off(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    work_order_setup(documents)
    orders_on(store)
    documents.hold = lambda: time.sleep(0.1)

    response = post_work_orders(client, True)

    assert response.status_code == 503
    assert "ERPNext" in response.json()["error"]
    assert audit_rows(store) == []
    assert order_settings(store).work_orders_since is None


def test_work_orders_wait_for_a_running_pass(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    worker: FakeWorker,
) -> None:
    work_order_setup(documents)
    orders_on(store)

    with worker.writer_lock:
        response = post_work_orders(client, True)

    assert response.status_code == 503
    assert documents.requests == []
    assert order_settings(store).work_orders_since is None


def test_work_orders_off_needs_no_orders_and_no_erpnext(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    work_order_setup(documents)
    orders_on(store)
    post_work_orders(client, True)
    orders_mode(store, OrderMode.OFF)
    reads = len(documents.requests)

    response = post_work_orders(client, False)

    assert response.status_code == 200
    assert response.json()["changed"] is True
    assert order_settings(store).work_orders_since is None
    assert len(documents.requests) == reads


def test_work_orders_off_resolves_their_problems(
    client: httpx.Client, store: sqlite3.Connection, documents: FakeDocuments
) -> None:
    work_order_setup(documents)
    orders_on(store)
    post_work_orders(client, True)
    kind = ProblemKind.WORK_ORDER_FAILED
    for subject in ("SO-0001", "SO-0002"):
        record_check(
            store,
            kind,
            [Problem(kind, subject, {"Sales Order": subject})],
            NOW,
            checked=[subject],
        )

    response = post_work_orders(client, False)

    assert response.status_code == 200
    assert [p.kind for p in open_problems(store)] == []
    assert [row[1] for row in audit_rows(store)] == ["work-orders"] * 2


# Work Order preview

PREVIEW_ITEM = "TEST-BTO-X"
PREVIEW_BOM = "BOM-TEST-BTO-X-001"


def preview_orders(documents: FakeDocuments, worker: FakeWorker, *count: int) -> None:
    """Shopify orders 1 on, each a Sales Order of `count` units of the item,
    with the item's parts list read by a full pass."""
    erpnext = fake_erpnext(make_config(), documents)
    for n, qty in enumerate(count, start=1):
        body: dict[str, object] = {
            "shopify_order_id": f"500000{n:04}",
            "items": [
                {
                    "item_code": PREVIEW_ITEM,
                    "qty": qty,
                    "rate": 10.0,
                    "warehouse": WAREHOUSE,
                }
            ],
        }
        erpnext.insert_and_submit("Sales Order", f"order {n}", body, lambda _: True)
    documents.boms[PREVIEW_BOM] = {"TEST-PART": 1}
    documents.requests.clear()
    worker.work_order_boms = {PREVIEW_ITEM: PREVIEW_BOM}
    worker.last_full_pass_at = NOW


def get_preview(client: httpx.Client) -> httpx.Response:
    return client.get("/work-orders/preview", headers=operator())


def test_the_preview_lists_each_lines_work_order_and_writes_nothing(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    worker: FakeWorker,
) -> None:
    preview_orders(documents, worker, 1, 1, 1)
    documents.bins[PREVIEW_ITEM] = 1

    response = get_preview(client)

    assert response.status_code == 200
    body = response.json()
    assert body["work_orders_since"] is None
    assert body["lines"][0] == {
        "sales_order": "SO-0003",
        "line": "SO-0003-I1",
        "shopify_order_id": "5000000003",
        "item_code": PREVIEW_ITEM,
        "undelivered": 1,
        "demand": 1,
        "work_order_qty": 1,
        "reason": None,
    }
    assert [line["reason"] for line in body["lines"]] == [
        None,
        None,
        "covered by stock",
    ]
    assert body["unassigned"] == []
    assert all(method == "GET" for method, _ in documents.requests)
    assert documents.of("Work Order") == []
    assert audit_rows(store) == []


def test_the_preview_lists_demand_no_line_can_take(
    client: httpx.Client, documents: FakeDocuments, worker: FakeWorker
) -> None:
    preview_orders(documents, worker, 1)
    documents.docs["Work Order"] = [
        {
            "name": "WO-0001",
            "docstatus": 1,
            "status": "Completed",
            "production_item": PREVIEW_ITEM,
            "qty": 1,
            "produced_qty": 1,
            "sales_order": "SO-0001",
            "sales_order_item": "SO-0001-I1",
            "bom_no": PREVIEW_BOM,
            "connector_key": None,
        }
    ]

    body = get_preview(client).json()

    assert [line["reason"] for line in body["lines"]] == ["at ERPNext's cap"]
    assert body["unassigned"] == [{"item_code": PREVIEW_ITEM, "qty": 1}]


def test_the_preview_works_with_orders_off(
    client: httpx.Client,
    store: sqlite3.Connection,
    documents: FakeDocuments,
    worker: FakeWorker,
) -> None:
    preview_orders(documents, worker, 1)
    orders_mode(store, OrderMode.OFF)
    set_dry_run(store, True)

    response = get_preview(client)

    assert response.status_code == 200
    assert len(response.json()["lines"]) == 1
    assert (response.json()["order_mode"], response.json()["dry_run"]) == (
        "off",
        True,
    )


@pytest.mark.parametrize("orders_config", [None])
def test_the_preview_needs_an_orders_section(
    client: httpx.Client, documents: FakeDocuments, worker: FakeWorker
) -> None:
    preview_orders(documents, worker, 1)

    response = get_preview(client)

    assert response.status_code == 409
    assert "[orders]" in response.json()["error"]
    assert documents.requests == []


def test_the_preview_waits_for_a_first_full_pass(
    client: httpx.Client, documents: FakeDocuments, worker: FakeWorker
) -> None:
    preview_orders(documents, worker, 1)
    worker.last_full_pass_at = None

    response = get_preview(client)

    assert response.status_code == 503
    assert "full pass" in response.json()["error"]
    assert documents.requests == []


def test_the_preview_does_not_wait_for_a_running_pass(
    client: httpx.Client, documents: FakeDocuments, worker: FakeWorker
) -> None:
    preview_orders(documents, worker, 1)

    with worker.writer_lock:
        response = get_preview(client)

    assert response.status_code == 200
    assert len(response.json()["lines"]) == 1


def test_the_preview_reports_an_erpnext_outage(
    client: httpx.Client, documents: FakeDocuments, worker: FakeWorker
) -> None:
    preview_orders(documents, worker, 1)
    documents.down = True

    response = get_preview(client)

    assert response.status_code == 502
    assert "ERPNext" in response.json()["error"]


@pytest.mark.parametrize("accept_read_deadline", [0.05])
def test_the_preview_past_its_read_deadline_is_unavailable(
    client: httpx.Client, documents: FakeDocuments, worker: FakeWorker
) -> None:
    preview_orders(documents, worker, 1)
    documents.hold = lambda: time.sleep(0.1)

    response = get_preview(client)

    assert response.status_code == 503
    assert "ERPNext" in response.json()["error"]
