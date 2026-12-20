"""Shared test configuration: placeholder hosts, addresses and secrets."""

import json
import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import httpx

from shopify_erpnext_connector.config import (
    DEFAULT_API_PORT,
    DEFAULT_STORE_PATH,
    EU_MEMBER_STATES,
    ApiConfig,
    Config,
    EmailConfig,
    Environment,
    NamingSeries,
    OrdersConfig,
    Secret,
    Secrets,
    WorkerConfig,
)
from shopify_erpnext_connector.custom_fields import CUSTOM_FIELDS
from shopify_erpnext_connector.erpnext import CONNECTOR_KEY_FIELD
from shopify_erpnext_connector.worker import PassResult

SHOP_DOMAIN = "example.myshopify.com"
LOCATION_ID = "gid://shopify/Location/1234567890"
ERPNEXT_URL = "https://erpnext.example.com"
_HAS_PERMISSION = "frappe.client.has_permission"
_GET_CURRENT_USER_ROLES = "frappe.core.doctype.user.user.get_current_user_roles"
WAREHOUSE = "Stores - TEST"
POLL_INTERVAL = timedelta(seconds=5)
PUSH_STALE_AFTER = timedelta(minutes=30)
ERPNEXT_API_KEY = "test-erpnext-key"
ERPNEXT_API_SECRET = "test-erpnext-secret"
SHOPIFY_ACCESS_TOKEN = "test-shopify-token"
EMAIL_RECIPIENT = "operator@example.com"
EMAIL_SENDER = "notifications@example.com"


def make_config(
    *,
    environment: Environment = Environment.STAGING,
    email_enabled: bool = False,
) -> Config:
    return Config(
        environment=environment,
        shop_domain=SHOP_DOMAIN,
        location_id=LOCATION_ID,
        erpnext_url=ERPNEXT_URL,
        warehouse=WAREHOUSE,
        email=EmailConfig(
            enabled=email_enabled,
            recipient=EMAIL_RECIPIENT,
            sender=EMAIL_SENDER,
        ),
        worker=WorkerConfig(
            poll_interval=POLL_INTERVAL, push_stale_after=PUSH_STALE_AFTER
        ),
        api=ApiConfig(port=DEFAULT_API_PORT),
        store_path=Path(DEFAULT_STORE_PATH),
        secrets=Secrets(
            erpnext_api_key=Secret(ERPNEXT_API_KEY),
            erpnext_api_secret=Secret(ERPNEXT_API_SECRET),
            shopify_credentials=Secret(SHOPIFY_ACCESS_TOKEN),
            metrics_token=Secret("test-metrics-token"),
            operator_tokens={},
        ),
        orders=None,
    )


@dataclass(frozen=True)
class PassRequest:
    full: bool
    items: tuple[str, ...]
    orders: tuple[str, ...] = ()


@dataclass
class FakeWorker:
    """The worker state the API reads, set by hand."""

    last_pass_at: datetime | None = None
    last_pass_full: bool = False
    last_full_pass_at: datetime | None = None
    last_backup_at: datetime | None = None
    work_order_boms: dict[str, str] = field(default_factory=dict)
    writer_lock: threading.Lock = field(default_factory=threading.Lock)
    requests: list[PassRequest] = field(default_factory=list)
    # How a waited-for pass goes, and what it does to the store meanwhile.
    pass_result: PassResult = PassResult.COMPLETED
    during_pass: Callable[[], None] | None = None
    waits: list[tuple[int, float]] = field(default_factory=list)

    def request_pass(
        self,
        *,
        full: bool = False,
        items: Collection[str] = (),
        orders: Collection[str] = (),
    ) -> int:
        assert self.writer_lock.locked()
        self.requests.append(PassRequest(full, tuple(items), tuple(orders)))
        return len(self.requests)

    def wait_for_pass(self, ticket: int, timeout: float) -> PassResult:
        # The pass needs the lock the request was made under.
        assert not self.writer_lock.locked()
        self.waits.append((ticket, timeout))
        if self.during_pass is not None:
            self.during_pass()
        return self.pass_result


def make_orders_config() -> OrdersConfig:
    return OrdersConfig(
        company="Example Company",
        cost_center="Main - EX",
        customer_group="Shopify Customers",
        default_customer="Shopify Guest",
        naming_series=NamingSeries(
            sales_order="SO-SHOP-.YYYY.-",
            sales_invoice="SI-SHOP-.YYYY.-",
            delivery_note="DN-SHOP-.YYYY.-",
            payment_entry="PE-SHOP-.YYYY.-",
        ),
        debtors_account="Debtors - EX",
        income_account="Sales - EX",
        shipping_income_account="Shipping Income - EX",
        vat_accounts={c: f"VAT {c} - EX" for c in sorted(EU_MEMBER_STATES)},
        payment_accounts={
            "shopify_payments": "Shopify Payments - EX",
            "paypal": "PayPal - EX",
        },
        shipping_item="SHIPPING",
        adjustment_item="ADJUSTMENT",
        erpnext_first_tag_prefix="erpnext:",
        poll_interval=None,
        settle_time=timedelta(seconds=120),
        shortfall_email_delay=timedelta(hours=24),
    )


Row = dict[str, object]


class FakeErpNext:
    """ERPNext's resource list as a mock transport, set up for `orders` and
    the warehouse `WAREHOUSE`.

    Like Frappe v16, a list asking for a field the user cannot read, or one
    the doctype lacks, is refused with `unknown_field_status` (403); with
    None the list answers and drops the field from its rows instead.
    Its desk metadata lists each doctype's `fields`, with `connector_key`
    carrying the properties in `key_field`; `meta_status` answers a
    doctype's metadata with an error status instead. `has_permission`
    answers for an existing record whether `granted` holds its doctype and
    the permission type, and 404 for any other; the user's roles are `roles`.
    """

    def __init__(self, orders: OrdersConfig) -> None:
        company = orders.company
        self.fields: dict[str, set[str]] = {
            doctype: {"name", *fields} for doctype, fields in CUSTOM_FIELDS.items()
        }
        self.unreadable: set[str] = set()
        self.unknown_field_status: int | None = 403
        self.key_field: dict[str, dict[str, int]] = {
            doctype: {"unique": 1, "no_copy": 1, "permlevel": 0}
            for doctype, fields in CUSTOM_FIELDS.items()
            if CONNECTOR_KEY_FIELD in fields
        }
        self.meta_status: dict[str, int] = {}
        self.records: dict[str, dict[str, Row]] = {
            "Warehouse": {WAREHOUSE: {"is_group": 0, "disabled": 0}},
            "Company": {company: {}},
            "Cost Center": {
                orders.cost_center: {"company": company, "is_group": 0, "disabled": 0}
            },
            "Customer Group": {orders.customer_group: {"is_group": 0}},
            "Customer": {orders.default_customer: {"disabled": 0}},
            "Account": {
                account: {
                    "company": company,
                    "is_group": 0,
                    "disabled": 0,
                    "account_type": account_type,
                    "root_type": root_type,
                }
                for accounts, account_type, root_type in [
                    (orders.vat_accounts.values(), "Tax", "Liability"),
                    ([orders.debtors_account], "Receivable", "Asset"),
                    (
                        [orders.income_account, orders.shipping_income_account],
                        "Income Account",
                        "Income",
                    ),
                    (orders.payment_accounts.values(), "Bank", "Asset"),
                ]
                for account in accounts
            },
            "Item": {
                item: {"disabled": 0, "is_stock_item": 0}
                for item in (orders.shipping_item, orders.adjustment_item)
                if item is not None
            },
        }
        for doctype, rows in self.records.items():
            if doctype in self.fields:
                self.fields[doctype] |= {key for row in rows.values() for key in row}
        self.granted: set[tuple[str, str]] = set()
        self.roles: list[str] = ["Stock User", "Inbox User", "All"]
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == f"/api/method/{_HAS_PERMISSION}":
            return self._has_permission(request)
        if request.url.path == f"/api/method/{_GET_CURRENT_USER_ROLES}":
            return httpx.Response(200, json={"message": self.roles})
        if request.url.path.startswith("/api/method/"):
            return self._meta(request)
        doctype = unquote(request.url.path.removeprefix("/api/resource/"))
        fields: list[str] = json.loads(request.url.params["fields"])
        filters: list[list[object]] = json.loads(request.url.params["filters"])
        records = self.records.get(doctype, {})
        readable = self.fields.get(doctype)
        unknown = set() if readable is None else set(fields) - readable
        if doctype in self.unreadable:
            return httpx.Response(403, json={"exc_type": "PermissionError"})
        if unknown and self.unknown_field_status is not None:
            return httpx.Response(self.unknown_field_status, json={})
        rows = [
            {"name": name, **row}
            for name, row in records.items()
            if all(_matches(name, f) for f in filters)
        ]
        return httpx.Response(
            200,
            json={
                "data": [
                    {f: row.get(f) for f in fields if f not in unknown} for row in rows
                ]
            },
        )

    def _has_permission(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        params = request.url.params
        doctype = params["doctype"]
        if params["docname"] not in self.records.get(doctype, {}):
            return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
        granted = (doctype, params["perm_type"]) in self.granted
        return httpx.Response(200, json={"message": {"has_permission": granted}})

    def _meta(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert request.url.path == "/api/method/frappe.desk.form.load.getdoctype"
        doctype = request.url.params["doctype"]
        if doctype in self.meta_status:
            return httpx.Response(self.meta_status[doctype], json={})
        fields = [
            {
                "fieldname": fieldname,
                **(self.key_field[doctype] if fieldname == CONNECTOR_KEY_FIELD else {}),
            }
            for fieldname in sorted(self.fields[doctype])
        ]
        return httpx.Response(200, json={"docs": [{"name": doctype, "fields": fields}]})


def _matches(name: str, condition: list[object]) -> bool:
    field_name, operator, value = condition
    assert field_name == "name"
    if operator == "=":
        # MariaDB's default collation ignores case and trailing spaces.
        assert isinstance(value, str)
        return name.rstrip().casefold() == value.rstrip().casefold()
    assert operator == "in"
    assert isinstance(value, list)
    return name in value
