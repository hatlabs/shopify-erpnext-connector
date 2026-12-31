import json
import os
import signal
import socket
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from helpers import (
    LOCATION_ID,
    SHOP_DOMAIN,
    WAREHOUSE,
    FakeErpNext,
    make_orders_config,
)

from shopify_erpnext_connector import erpnext as erpnext_module
from shopify_erpnext_connector import service
from shopify_erpnext_connector import shopify as shopify_module
from shopify_erpnext_connector.api import ENVIRONMENT_HEADER, ApiServer
from shopify_erpnext_connector.config import DEFAULT_API_PORT, Config, load_config
from shopify_erpnext_connector.custom_fields import BUILD_TO_ORDER_FIELD
from shopify_erpnext_connector.erpnext import ErpNextClient
from shopify_erpnext_connector.order_checks import CONNECTOR_KEY_FIELD
from shopify_erpnext_connector.service import install_stop_handlers, serve
from shopify_erpnext_connector.store import (
    dry_run,
    open_store,
    set_refund_booking,
    set_work_orders,
    transaction,
)
from shopify_erpnext_connector.worker import Worker

EXAMPLE_CONFIG = Path(__file__).parent.parent / "config.example.toml"
OPERATOR_TOKEN_NAME = "operator_token_alice"
SECRET_NAMES = [
    "erpnext_api_key",
    "erpnext_api_secret",
    "shopify_access_token",
    "metrics_token",
    OPERATOR_TOKEN_NAME,
]
# Kept apart from its value so the fixture check's header pattern stays meaningful.
AUTH_HEADER = "Authorization"


def shopify_location(location: dict[str, object] | None) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"data": {"location": location}})

    return httpx.MockTransport(handler)


def active_location() -> httpx.MockTransport:
    return shopify_location({"id": LOCATION_ID, "isActive": True})


def erpnext_site() -> httpx.MockTransport:
    """An ERPNext that holds the configured warehouse."""
    return httpx.MockTransport(FakeErpNext(make_orders_config()))


def stopped() -> threading.Event:
    stop = threading.Event()
    stop.set()
    return stop


@pytest.fixture
def api_port() -> int:
    """A port free when the test starts; the test's server binds it again."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    return port


def write_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    store_path: Path,
    api_port: int,
    *,
    orders: bool = False,
) -> Path:
    for name in SECRET_NAMES:
        # Distinct values: the config refuses an operator token that is
        # also the metrics token.
        (tmp_path / name).write_text(f"placeholder-{name}")
    example = EXAMPLE_CONFIG.read_text()
    orders_section = example.index("\n[orders]\n")
    if not orders:
        example = example[:orders_section]
    default_port = f"port = {DEFAULT_API_PORT}"
    assert default_port in example
    config = tmp_path / "config.toml"
    config.write_text(
        f'store_path = "{store_path}"\n'
        + example.replace(default_port, f"port = {api_port}")
    )
    monkeypatch.setenv("CONNECTOR_CONFIG", str(config))
    monkeypatch.setenv("CONNECTOR_SECRETS_DIR", str(tmp_path))
    return config


def test_missing_config_exits_with_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    missing = tmp_path / "config.toml"
    monkeypatch.setenv("CONNECTOR_CONFIG", str(missing))
    monkeypatch.setenv("CONNECTOR_SECRETS_DIR", str(tmp_path))

    assert serve(stopped()) == os.EX_CONFIG
    assert str(missing) in capsys.readouterr().err


def test_valid_config_opens_the_store_and_reports_the_pinned_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api_port: int,
) -> None:
    store_path = tmp_path / "connector.sqlite3"
    write_config(tmp_path, monkeypatch, store_path, api_port)

    assert (
        serve(
            stopped(),
            shopify_transport=active_location(),
            erpnext_transport=erpnext_site(),
        )
        == os.EX_OK
    )

    err = capsys.readouterr().err
    assert "staging" in err
    assert "example.myshopify.com" in err
    assert "placeholder" not in err
    connection = open_store(store_path)
    assert dry_run(connection) is True
    connection.close()


def test_store_that_cannot_be_opened_exits_with_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api_port: int,
) -> None:
    store_path = tmp_path / "missing-directory" / "connector.sqlite3"
    write_config(tmp_path, monkeypatch, store_path, api_port)

    assert serve(stopped()) == os.EX_IOERR
    assert str(store_path) in capsys.readouterr().err


def test_api_serves_while_the_worker_runs_and_stops_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api_port: int
) -> None:
    write_config(tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port)
    base_url = f"http://127.0.0.1:{api_port}"
    statuses: list[int] = []

    def run(self: Worker, stop: threading.Event) -> None:
        response = httpx.get(
            base_url + "/status",
            headers={
                AUTH_HEADER: f"Bearer placeholder-{OPERATOR_TOKEN_NAME}",
                ENVIRONMENT_HEADER: "staging",
            },
        )
        statuses.append(response.status_code)

    monkeypatch.setattr(Worker, "run", run)

    assert (
        serve(
            stopped(),
            shopify_transport=active_location(),
            erpnext_transport=erpnext_site(),
        )
        == os.EX_OK
    )

    assert statuses == [200]
    with pytest.raises(httpx.ConnectError):
        httpx.get(base_url + "/status")


def test_api_port_in_use_exits_with_an_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api_port: int,
) -> None:
    write_config(tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port)
    with socket.socket() as taken:
        taken.bind(("", api_port))
        taken.listen()

        assert (
            serve(
                stopped(),
                shopify_transport=active_location(),
                erpnext_transport=erpnext_site(),
            )
            == os.EX_OSERR
        )

    assert str(api_port) in capsys.readouterr().err


def test_active_location_lets_the_worker_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api_port: int
) -> None:
    write_config(tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port)
    runs: list[Worker] = []
    monkeypatch.setattr(Worker, "run", lambda self, stop: runs.append(self))

    assert (
        serve(
            stopped(),
            shopify_transport=active_location(),
            erpnext_transport=erpnext_site(),
        )
        == os.EX_OK
    )

    assert len(runs) == 1


DENIED = {
    "data": {"location": None},
    "errors": [
        {
            "message": "Access denied for location field.",
            "extensions": {"code": "ACCESS_DENIED"},
        }
    ],
}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ({"data": {"location": None}}, [LOCATION_ID, SHOP_DOMAIN, "not found"]),
        (
            {"data": {"location": {"id": LOCATION_ID, "isActive": False}}},
            [LOCATION_ID, SHOP_DOMAIN, "not active"],
        ),
        (DENIED, ["read_locations"]),
    ],
    ids=["missing", "inactive", "access-denied"],
)
def test_unusable_location_refuses_to_start_before_the_api_and_worker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api_port: int,
    body: dict[str, object],
    expected: list[str],
) -> None:
    write_config(tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port)
    runs: list[Worker] = []
    monkeypatch.setattr(Worker, "run", lambda self, stop: runs.append(self))
    servers: list[ApiServer] = []

    def recording_server(
        config: Config, worker: Worker, erpnext: ErpNextClient
    ) -> ApiServer:
        server = ApiServer(config, worker, erpnext)
        servers.append(server)
        return server

    monkeypatch.setattr(service, "ApiServer", recording_server)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))

    # Not set: a refusal must return without the worker ever starting.
    assert serve(threading.Event(), shopify_transport=transport) == os.EX_CONFIG

    err = capsys.readouterr().err
    for text in expected:
        assert text in err
    assert "placeholder" not in err
    assert runs == []
    assert servers == []


def test_rejected_token_at_the_location_check_is_a_configuration_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api_port: int,
) -> None:
    write_config(tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port)
    runs: list[Worker] = []
    monkeypatch.setattr(Worker, "run", lambda self, stop: runs.append(self))
    transport = httpx.MockTransport(lambda request: httpx.Response(401))

    assert serve(threading.Event(), shopify_transport=transport) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert f"Shopify rejected the access token for shop {SHOP_DOMAIN}" in err
    assert "placeholder" not in err
    assert runs == []


def test_upstream_failure_at_the_location_check_exits_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api_port: int,
) -> None:
    write_config(tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port)
    runs: list[Worker] = []
    monkeypatch.setattr(Worker, "run", lambda self, stop: runs.append(self))
    # Not retried, so the test does not wait out the retry backoff.
    transport = httpx.MockTransport(lambda request: httpx.Response(404))

    assert serve(threading.Event(), shopify_transport=transport) == os.EX_UNAVAILABLE

    err = capsys.readouterr().err
    assert "404" in err
    assert "placeholder" not in err
    assert runs == []


def use_client_credentials(tmp_path: Path) -> None:
    (tmp_path / "shopify_access_token").unlink()
    for name in ["shopify_client_id", "shopify_client_secret"]:
        (tmp_path / name).write_text(f"placeholder-{name}")


def test_client_credentials_fetch_the_token_for_the_location_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api_port: int
) -> None:
    write_config(tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port)
    use_client_credentials(tmp_path)
    runs: list[Worker] = []
    monkeypatch.setattr(Worker, "run", lambda self, stop: runs.append(self))
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/admin/oauth/access_token":
            return httpx.Response(
                200, json={"access_token": "test-fetched-token", "expires_in": 86399}
            )
        location = {"id": LOCATION_ID, "isActive": True}
        return httpx.Response(200, json={"data": {"location": location}})

    transport = httpx.MockTransport(handler)

    result = serve(
        stopped(), shopify_transport=transport, erpnext_transport=erpnext_site()
    )

    assert result == os.EX_OK

    assert paths[0] == "/admin/oauth/access_token"
    assert len(paths) == 2
    assert len(runs) == 1


def test_refused_client_credentials_are_a_configuration_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api_port: int,
) -> None:
    write_config(tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port)
    use_client_credentials(tmp_path)
    runs: list[Worker] = []
    monkeypatch.setattr(Worker, "run", lambda self, stop: runs.append(self))
    transport = httpx.MockTransport(lambda request: httpx.Response(400))

    assert serve(threading.Event(), shopify_transport=transport) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert f"Shopify refused the client credentials for shop {SHOP_DOMAIN}" in err
    assert "placeholder" not in err
    assert runs == []


class FakeShopify:
    """The location, access scopes and newest order, answered by query."""

    def __init__(self) -> None:
        self.scopes = ["read_locations", "read_orders", "read_customers"]
        self.order: dict[str, object] = {
            "id": "gid://shopify/Order/1",
            "email": None,
            "customer": None,
            "billingAddress": None,
            "shippingAddress": None,
        }
        self.errors: list[dict[str, object]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        query = json.loads(request.content)["query"]
        if "location(" in query:
            location = {"id": LOCATION_ID, "isActive": True}
            return httpx.Response(200, json={"data": {"location": location}})
        if "currentAppInstallation" in query:
            scopes = [{"handle": handle} for handle in self.scopes]
            installation = {"accessScopes": scopes}
            return httpx.Response(
                200, json={"data": {"currentAppInstallation": installation}}
            )
        assert "orders(" in query
        body: dict[str, object] = {"data": {"orders": {"nodes": [self.order]}}}
        if self.errors:
            body["errors"] = self.errors
        return httpx.Response(200, json=body)


@pytest.fixture
def orders_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api_port: int
) -> tuple[FakeShopify, FakeErpNext, list[Worker]]:
    """A config with orders, a Shopify and ERPNext that pass, and worker runs."""
    config_path = write_config(
        tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port, orders=True
    )
    orders = load_config(config_path, tmp_path).orders
    assert orders is not None
    runs: list[Worker] = []
    monkeypatch.setattr(Worker, "run", lambda self, stop: runs.append(self))
    return FakeShopify(), FakeErpNext(orders), runs


def serve_orders(shopify: FakeShopify, erpnext: FakeErpNext) -> int:
    return serve(
        threading.Event(),
        shopify_transport=httpx.MockTransport(shopify),
        erpnext_transport=httpx.MockTransport(erpnext),
    )


def test_order_setup_in_place_lets_the_worker_run(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
) -> None:
    shopify, erpnext, runs = orders_setup

    assert serve_orders(shopify, erpnext) == os.EX_OK

    assert len(runs) == 1
    assert erpnext.requests


def test_refund_booking_on_requires_the_refund_items_at_start(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup
    store = open_store(tmp_path / "connector.sqlite3")
    with transaction(store):
        set_refund_booking(store, datetime(2026, 12, 1, tzinfo=UTC))
    store.close()

    assert serve_orders(shopify, erpnext) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert "orders.adjustment_item is not set; refund booking needs it" in err
    assert runs == []


COST_ACCOUNT_FIELD = "default_operating_cost_account"


@pytest.fixture
def work_orders_on(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]], tmp_path: Path
) -> None:
    """Work Orders switched on, and an ERPNext that passes their checks."""
    _, erpnext, _ = orders_setup
    for company in erpnext.records["Company"].values():
        company[COST_ACCOUNT_FIELD] = "Costs - EX"
    erpnext.records["Work Order"] = {"MFG-WO-2026-00001": {}}
    erpnext.records["Stock Entry"] = {"MAT-STE-2026-00001": {}}
    erpnext.granted = {
        (doctype, perm)
        for doctype in ("Work Order", "Stock Entry")
        for perm in ("create", "submit")
    }
    store = open_store(tmp_path / "connector.sqlite3")
    with transaction(store):
        set_work_orders(store, datetime(2026, 12, 1, tzinfo=UTC))
    store.close()


@pytest.mark.usefixtures("work_orders_on")
def test_work_orders_on_with_their_setup_in_place_lets_the_worker_run(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
) -> None:
    shopify, erpnext, runs = orders_setup

    assert serve_orders(shopify, erpnext) == os.EX_OK

    assert len(runs) == 1


@pytest.mark.usefixtures("work_orders_on")
def test_work_orders_on_require_the_operating_cost_account_at_start(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup
    for company in erpnext.records["Company"].values():
        company[COST_ACCOUNT_FIELD] = None

    assert serve_orders(shopify, erpnext) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert err.splitlines()[-1].startswith("configuration error: Company ")
    assert COST_ACCOUNT_FIELD in err
    assert runs == []


@pytest.mark.usefixtures("work_orders_on")
def test_work_orders_on_require_the_stock_entry_permission_at_start(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup
    erpnext.granted.remove(("Stock Entry", "submit"))

    assert serve_orders(shopify, erpnext) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert "may not submit Stock Entries; grant it the Manufacturing User role" in err
    assert runs == []


@pytest.mark.usefixtures("work_orders_on")
def test_erpnext_outage_at_the_work_order_check_exits_unavailable(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup
    monkeypatch.setattr(erpnext_module, "backoff_seconds", lambda attempt: 0.0)

    def permissions_unavailable(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("has_permission"):
            return httpx.Response(503)
        return erpnext(request)

    result = serve(
        threading.Event(),
        shopify_transport=httpx.MockTransport(shopify),
        erpnext_transport=httpx.MockTransport(permissions_unavailable),
    )

    assert result == os.EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert "cannot check the order setup" in err
    assert "503" in err
    assert runs == []


@pytest.fixture
def inventory_setup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api_port: int
) -> tuple[FakeShopify, FakeErpNext, list[Worker]]:
    """A config without orders, a Shopify and ERPNext that pass, and worker runs."""
    write_config(tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port)
    runs: list[Worker] = []
    monkeypatch.setattr(Worker, "run", lambda self, stop: runs.append(self))
    shopify = FakeShopify()
    shopify.scopes = []
    return shopify, FakeErpNext(make_orders_config()), runs


def test_without_orders_section_only_the_warehouse_and_item_are_checked(
    inventory_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
) -> None:
    shopify, erpnext, runs = inventory_setup

    assert serve_orders(shopify, erpnext) == os.EX_OK

    assert len(runs) == 1
    assert erpnext.requests
    assert {request.url.path for request in erpnext.requests} == {
        "/api/resource/Warehouse",
        "/api/resource/Item",
    }


@pytest.mark.parametrize("orders", [False, True], ids=["inventory", "orders"])
def test_missing_build_to_order_field_refuses_naming_create_fields(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api_port: int,
    orders: bool,
) -> None:
    config_path = write_config(
        tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port, orders=orders
    )
    runs: list[Worker] = []
    monkeypatch.setattr(Worker, "run", lambda self, stop: runs.append(self))
    erpnext = FakeErpNext(
        load_config(config_path, tmp_path).orders or make_orders_config()
    )
    erpnext.fields["Item"].remove(BUILD_TO_ORDER_FIELD)

    assert serve_orders(FakeShopify(), erpnext) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert err.splitlines()[-1].startswith("configuration error: ")
    assert f"field {BUILD_TO_ORDER_FIELD} on Item" in err
    assert "create-fields" in err
    assert runs == []


def test_unreadable_item_refuses_naming_the_doctype(
    inventory_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = inventory_setup
    erpnext.unreadable.add("Item")

    assert serve_orders(shopify, erpnext) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert "configuration error: the connector's ERPNext user cannot read Item" in err
    assert runs == []


def test_erpnext_outage_at_the_field_check_exits_unavailable(
    inventory_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = inventory_setup

    def item_missing(request: httpx.Request) -> httpx.Response:
        # 404 is not retried, so the test does not wait out the retry backoff.
        if request.url.path == "/api/resource/Item":
            return httpx.Response(404)
        return erpnext(request)

    result = serve(
        threading.Event(),
        shopify_transport=httpx.MockTransport(shopify),
        erpnext_transport=httpx.MockTransport(item_missing),
    )

    assert result == os.EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert "cannot check the inventory fields" in err
    assert "404" in err
    assert runs == []


def missing_warehouse(erpnext: FakeErpNext) -> None:
    del erpnext.records["Warehouse"][WAREHOUSE]


def group_warehouse(erpnext: FakeErpNext) -> None:
    erpnext.records["Warehouse"][WAREHOUSE]["is_group"] = 1


def disabled_warehouse(erpnext: FakeErpNext) -> None:
    erpnext.records["Warehouse"][WAREHOUSE]["disabled"] = 1


def unreadable_warehouse(erpnext: FakeErpNext) -> None:
    erpnext.unreadable.add("Warehouse")


def miscased_warehouse(erpnext: FakeErpNext) -> None:
    warehouses = erpnext.records["Warehouse"]
    warehouses[WAREHOUSE.upper()] = warehouses.pop(WAREHOUSE)


@pytest.mark.parametrize("orders", [False, True], ids=["inventory", "orders"])
@pytest.mark.parametrize(
    ("break_warehouse", "expected"),
    [
        (missing_warehouse, f"Warehouse '{WAREHOUSE}' does not exist in ERPNext"),
        (group_warehouse, f"Warehouse '{WAREHOUSE}' is a group"),
        (disabled_warehouse, f"Warehouse '{WAREHOUSE}' is disabled"),
        (unreadable_warehouse, "the connector's ERPNext user cannot read Warehouse"),
        (
            miscased_warehouse,
            f"Warehouse '{WAREHOUSE}' is named '{WAREHOUSE.upper()}' in ERPNext",
        ),
    ],
    ids=["missing", "group", "disabled", "unreadable", "miscased"],
)
def test_unusable_warehouse_refuses_naming_it_and_the_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    api_port: int,
    orders: bool,
    break_warehouse: Callable[[FakeErpNext], None],
    expected: str,
) -> None:
    config_path = write_config(
        tmp_path, monkeypatch, tmp_path / "connector.sqlite3", api_port, orders=orders
    )
    runs: list[Worker] = []
    monkeypatch.setattr(Worker, "run", lambda self, stop: runs.append(self))
    erpnext = FakeErpNext(
        load_config(config_path, tmp_path).orders or make_orders_config()
    )
    break_warehouse(erpnext)

    assert serve_orders(FakeShopify(), erpnext) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert err.splitlines()[-1].startswith("configuration error: ")
    assert expected in err
    assert "erpnext.warehouse" in err
    assert runs == []


def test_erpnext_outage_at_the_warehouse_check_exits_unavailable(
    inventory_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, _erpnext, runs = inventory_setup
    # Not retried, so the test does not wait out the retry backoff.
    missing = httpx.MockTransport(lambda request: httpx.Response(404))

    result = serve(
        threading.Event(),
        shopify_transport=httpx.MockTransport(shopify),
        erpnext_transport=missing,
    )

    assert result == os.EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert "cannot check the warehouse" in err
    assert "404" in err
    assert "placeholder" not in err
    assert runs == []


def test_missing_custom_field_refuses_naming_doctype_and_field(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup
    erpnext.fields["Payment Entry"].remove(CONNECTOR_KEY_FIELD)

    assert serve_orders(shopify, erpnext) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert f"field {CONNECTOR_KEY_FIELD} on Payment Entry" in err
    assert runs == []


@pytest.mark.parametrize("doctype", ["Work Order", "Stock Entry"])
def test_missing_manufacturing_key_refuses_naming_create_fields(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
    doctype: str,
) -> None:
    shopify, erpnext, runs = orders_setup
    erpnext.fields[doctype].remove(CONNECTOR_KEY_FIELD)

    assert serve_orders(shopify, erpnext) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert err.splitlines()[-1].startswith("configuration error: ")
    assert f"field {CONNECTOR_KEY_FIELD} on {doctype}" in err
    assert "create-fields" in err
    assert runs == []


@pytest.mark.parametrize("account", ["VAT DE - EX", "Shipping Income - EX"])
def test_missing_account_refuses_naming_it(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
    account: str,
) -> None:
    shopify, erpnext, runs = orders_setup
    del erpnext.records["Account"][account]

    assert serve_orders(shopify, erpnext) == os.EX_CONFIG

    assert f"Account '{account}' does not exist in ERPNext" in capsys.readouterr().err
    assert runs == []


def test_token_without_read_customers_refuses_naming_the_scope(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup
    shopify.scopes = ["read_locations", "read_orders"]

    assert serve_orders(shopify, erpnext) == os.EX_CONFIG

    err = capsys.readouterr().err
    assert "read_customers" in err
    assert "placeholder" not in err
    assert runs == []


def test_redacted_customer_fields_refuse_naming_protected_customer_data(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup
    shopify.errors = [
        {
            "message": "This app is not approved to access the Customer object.",
            "extensions": {"code": "ACCESS_DENIED"},
            "path": ["orders", "nodes", 0, "customer"],
        }
    ]

    assert serve_orders(shopify, erpnext) == os.EX_CONFIG

    assert "protected customer data" in capsys.readouterr().err
    assert runs == []


def test_guest_order_is_not_a_redaction(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
) -> None:
    shopify, erpnext, runs = orders_setup

    assert shopify.order["customer"] is None
    assert serve_orders(shopify, erpnext) == os.EX_OK
    assert len(runs) == 1


def test_shopify_outage_at_the_order_access_check_exits_unavailable(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup
    monkeypatch.setattr(shopify_module, "backoff_seconds", lambda attempt: 0.0)

    def scopes_unavailable(request: httpx.Request) -> httpx.Response:
        if "currentAppInstallation" in json.loads(request.content)["query"]:
            return httpx.Response(503)
        return shopify(request)

    result = serve(
        threading.Event(),
        shopify_transport=httpx.MockTransport(scopes_unavailable),
        erpnext_transport=httpx.MockTransport(erpnext),
    )

    assert result == os.EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert "cannot check the order setup" in err
    assert "503" in err
    assert runs == []


def test_upstream_failure_at_the_order_setup_check_exits_unavailable(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup

    def missing_but_the_inventory_checks(request: httpx.Request) -> httpx.Response:
        if request.url.path in {"/api/resource/Warehouse", "/api/resource/Item"}:
            return erpnext(request)
        # Not retried, so the test does not wait out the retry backoff.
        return httpx.Response(404)

    result = serve(
        threading.Event(),
        shopify_transport=httpx.MockTransport(shopify),
        erpnext_transport=httpx.MockTransport(missing_but_the_inventory_checks),
    )

    assert result == os.EX_UNAVAILABLE
    err = capsys.readouterr().err
    assert "cannot check the order setup" in err
    assert "404" in err
    assert "placeholder" not in err
    assert runs == []


def test_key_field_not_unique_refuses_naming_the_doctype(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup
    erpnext.key_field["Address"]["unique"] = 0

    assert serve_orders(shopify, erpnext) == os.EX_CONFIG

    assert f"{CONNECTOR_KEY_FIELD} on Address is not unique" in capsys.readouterr().err
    assert runs == []


def test_erpnext_outage_reading_metadata_exits_unavailable(
    orders_setup: tuple[FakeShopify, FakeErpNext, list[Worker]],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    shopify, erpnext, runs = orders_setup
    monkeypatch.setattr(erpnext_module, "backoff_seconds", lambda attempt: 0.0)
    erpnext.meta_status["Sales Order"] = 503

    assert serve_orders(shopify, erpnext) == os.EX_UNAVAILABLE

    err = capsys.readouterr().err
    assert "cannot check the order setup" in err
    assert "503" in err
    assert runs == []


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_stop_signals_set_the_stop_event(signum: signal.Signals) -> None:
    previous = signal.getsignal(signum)
    stop = threading.Event()
    try:
        install_stop_handlers(stop)
        signal.raise_signal(signum)
    finally:
        signal.signal(signum, previous)

    assert stop.is_set()
