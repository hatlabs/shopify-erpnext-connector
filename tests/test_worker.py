import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import Callable, Collection, Iterator
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import unquote

import httpx
import pytest
from erpnext_documents import FakeDocuments, fake_erpnext
from helpers import (
    ERPNEXT_URL,
    LOCATION_ID,
    SHOP_DOMAIN,
    WAREHOUSE,
    make_config,
    make_orders_config,
)
from order_fixtures import (
    FakeOrderShop,
    agreement,
    fulfillment,
    line_item,
    order_node,
    product_sale,
    refund,
    shopify_time,
)
from order_fixtures import transaction as order_transaction
from order_ledger import add_order

from shopify_erpnext_connector import work_orders as work_orders_module
from shopify_erpnext_connector import worker as worker_module
from shopify_erpnext_connector.api import ENVIRONMENT_HEADER, ApiServer
from shopify_erpnext_connector.backup import KEEP_BACKUPS, backup_directory
from shopify_erpnext_connector.bindings import bound_item_code
from shopify_erpnext_connector.booking import (
    BOOKED_RECORD_ACTION,
    PLACED_LINE_ITEMS,
    UNANSWERED_ALERT_AFTER,
)
from shopify_erpnext_connector.config import ApiConfig, Config, Environment, Secret
from shopify_erpnext_connector.decisions import (
    Decision,
    ReportRow,
    comparison_report,
    load_decision,
)
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    ErpNextClient,
    ErpNextError,
)
from shopify_erpnext_connector.intake import (
    EventStatus,
    append_record,
    order_events,
    order_record,
    stored_order,
)
from shopify_erpnext_connector.notify import MAKE_METHOD, render_body
from shopify_erpnext_connector.orders import UNMIRRORED_GRACE
from shopify_erpnext_connector.poller import dirty_items
from shopify_erpnext_connector.problems import (
    COVERED_BY_CONTEXT,
    IN_STOCK_CONTEXT,
    SHORT_ITEMS_CONTEXT,
    UNCOVERED_CONTEXT,
    ProblemKind,
    StoredProblem,
    get_problem,
    open_problems,
)
from shopify_erpnext_connector.shopify import (
    CHANGE_FROM_QUANTITY_STALE,
    ShopifyClient,
    ShopifyError,
)
from shopify_erpnext_connector.store import (
    ORDER_PAYLOAD_RETENTION,
    PUSH_HISTORY_RETENTION,
    OrderMode,
    open_store,
    set_dry_run,
    set_order_mode,
    set_refund_booking,
    set_work_orders,
    transaction,
    utc_timestamp,
)
from shopify_erpnext_connector.work_orders import (
    CREATED_RECORD_ACTION,
    WOULD_CREATE_RECORD_ACTION,
)
from shopify_erpnext_connector.worker import (
    BACKUP_INTERVAL,
    BACKUP_RETRY_INTERVAL,
    BINDING_PROBLEM_KINDS,
    EMAIL_CHECK_INTERVAL,
    FULL_PASS_INTERVAL,
    HELD_ACTION,
    MAX_RETRY_BACKOFF,
    POOL_WATCH_INTERVAL,
    SALE_SETTLE_HOLD,
    SKU_DETAIL,
    PassResult,
    Worker,
)

NOW = datetime(2026, 11, 12, 10, 0, tzinfo=UTC)
SECOND = timedelta(seconds=1)
HOUR = timedelta(hours=1)
UPDATE_STATUS = "erpnext.selling.doctype.sales_order.sales_order.update_status"
STALE_AFTER = make_config().worker.push_stale_after
SETTLE = make_orders_config().settle_time
POLL = make_config().worker.poll_interval
REJECTED_CODE = "INVALID_INVENTORY_ITEM"

SentEntry = tuple[str, int, int | None]


def variant_id(n: int) -> str:
    return f"gid://shopify/ProductVariant/{n}"


def inventory_item_id(n: int) -> str:
    return f"gid://shopify/InventoryItem/{n}"


def item_code(n: int) -> str:
    return f"TEST-ITEM-{n:03}"


def order_id(n: int) -> str:
    return str(1000 + n)


def graphql(data: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"data": data})


class FakeShopify:
    """Variants, inventory levels and open orders of one shop at one location.

    Mutations check `changeFromQuantity` against the current level and apply
    all entries or none, as Shopify does.
    """

    def __init__(self) -> None:
        self.variants: dict[int, dict[str, object]] = {}
        self.levels: dict[str, tuple[int | None, str]] = {}
        self.orders: list[dict[str, object]] = []
        self.rejects: dict[str, str] = {}
        self.down = False
        self.mutations_down = False
        self.orders_down = False
        self.on_mutation: Callable[[], None] | None = None
        self.after_order_read: Callable[[], None] | None = None
        self.mutations: list[list[SentEntry]] = []
        self.variant_reads = 0
        self.order_reads = 0
        self.order_shop = FakeOrderShop()

    def add_variant(
        self, n: int, sku: str, available: int | None = 0, policy: str = "DENY"
    ) -> None:
        self.variants[n] = {"sku": sku, "status": "ACTIVE", "tracked": True}
        self.levels[inventory_item_id(n)] = (available, policy)

    def delete_variant(self, n: int) -> None:
        del self.variants[n]
        del self.levels[inventory_item_id(n)]

    def set_sku(self, n: int, sku: str) -> None:
        self.variants[n]["sku"] = sku

    def set_available(self, n: int, available: int) -> None:
        _, policy = self.levels[inventory_item_id(n)]
        self.levels[inventory_item_id(n)] = (available, policy)

    def available(self, n: int) -> int | None:
        return self.levels[inventory_item_id(n)][0]

    def add_order(
        self, n: int, lines: list[tuple[int, int]], created_at: datetime
    ) -> None:
        self.orders.append(
            {
                "legacyResourceId": order_id(n),
                "name": f"#{n}",
                "createdAt": created_at.isoformat(),
                "cancelledAt": None,
                "lineItems": {
                    "nodes": [
                        {"variant": {"id": variant_id(v)}, "unfulfilledQuantity": q}
                        for v, q in lines
                    ],
                    "pageInfo": {"hasNextPage": False},
                },
            }
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("synthetic outage", request=request)
        body = json.loads(request.content)
        query = body["query"]
        variables = body["variables"]
        if FakeOrderShop.handles(query):
            return self.order_shop(request)
        if "inventorySetQuantities" in query:
            if self.mutations_down:
                raise httpx.ReadTimeout("synthetic timeout", request=request)
            return self._mutate(variables["input"]["quantities"])
        if "productVariants" in query:
            self.variant_reads += 1
            return self._variants()
        if "orders(" in query:
            self.order_reads += 1
            if self.orders_down:
                return httpx.Response(500, json={})
            response = graphql(
                {
                    "orders": {
                        "nodes": self.orders,
                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                    }
                }
            )
            if self.after_order_read is not None:
                self.after_order_read()
            return response
        if "InventoryLevels" in query:
            assert variables["locationId"] == LOCATION_ID
            return graphql({"nodes": [self._level(i) for i in variables["ids"]]})
        raise AssertionError(f"unexpected query: {query}")

    def _variants(self) -> httpx.Response:
        nodes = [
            {
                "id": variant_id(n),
                "sku": v["sku"],
                "inventoryItem": {"id": inventory_item_id(n), "tracked": v["tracked"]},
                "product": {"status": v["status"]},
            }
            for n, v in self.variants.items()
        ]
        return graphql(
            {
                "productVariants": {
                    "nodes": nodes,
                    "pageInfo": {"hasNextPage": False, "endCursor": None},
                }
            }
        )

    def _level(self, item_id: str) -> dict[str, object] | None:
        if item_id not in self.levels:
            return None
        available, policy = self.levels[item_id]
        level = (
            None
            if available is None
            else {"quantities": [{"name": "available", "quantity": available}]}
        )
        return {
            "id": item_id,
            "inventoryLevel": level,
            "variant": {"inventoryPolicy": policy},
        }

    def _mutate(self, quantities: list[dict[str, object]]) -> httpx.Response:
        if self.on_mutation is not None:
            self.on_mutation()
        entries: list[SentEntry] = []
        errors: list[dict[str, object]] = []
        for index, q in enumerate(quantities):
            item = str(q["inventoryItemId"])
            quantity = q["quantity"]
            change_from = q["changeFromQuantity"]
            assert isinstance(quantity, int)
            assert change_from is None or isinstance(change_from, int)
            entries.append((item, quantity, change_from))
            if item in self.rejects:
                errors.append(self._error(self.rejects[item], index))
            elif change_from != self.levels[item][0]:
                errors.append(self._error(CHANGE_FROM_QUANTITY_STALE, index))
        self.mutations.append(entries)
        if not errors:
            for item, quantity, _ in entries:
                self.levels[item] = (quantity, self.levels[item][1])
        group = None if errors else {"id": "gid://shopify/InventoryAdjustmentGroup/1"}
        return graphql(
            {
                "inventorySetQuantities": {
                    "inventoryAdjustmentGroup": group,
                    "userErrors": errors,
                }
            }
        )

    @staticmethod
    def _error(code: str, index: int) -> dict[str, object]:
        return {
            "code": code,
            "field": ["input", "quantities", str(index), "changeFromQuantity"],
            "message": "synthetic user error message",
        }


class FakeErpNext:
    """Items, Bins of one warehouse, Sales Orders, BOMs and problem emails.

    Booking's documents, Work Orders included, are `documents`'. A Bin adds
    what the Sales Orders and Work Orders submitted there reserve and plan,
    and submitting one moves the Bins of its items, as in ERPNext.

    `failing` names the reads that answer 500: "Bin poll", "Bin", "Item",
    "Sales Order", "Booking" for order booking's document reads, "BOM" or
    "Time zone". A BOM read of an item in `unreadable_boms` answers 403, of
    one in `broken_boms` answers a row without a quantity, and every BOM read
    fails to connect while `boms_unreachable` is set. `bom_reads` lists the
    item code of each BOM read.
    """

    def __init__(self) -> None:
        self.items: list[dict[str, object]] = []
        self.bins: dict[str, dict[str, float | str]] = {}
        self.sales_order_lines: list[dict[str, object]] = []
        # Each build-to-order item's active default BOM: its quantity and
        # explosion rows of (item code, stock_qty).
        self.boms: dict[str, tuple[float, list[tuple[str, float]]]] = {}
        self.unreadable_boms: set[str] = set()
        self.broken_boms: set[str] = set()
        self.boms_unreachable = False
        self.bom_reads: list[str] = []
        self.communications: dict[str, dict[str, object]] = {}
        self.make_calls = 0
        self.failing: set[str] = set()
        self.on_make: Callable[[], None] | None = None
        self.documents = FakeDocuments()
        self.time_zone_reads = 0
        self._stamp = 0

    def add_item(
        self,
        code: str,
        *,
        disabled: int = 0,
        has_variants: int = 0,
        is_stock_item: int = 1,
        build_to_order: int = 0,
    ) -> None:
        self.items.append(
            {
                "item_code": code,
                "disabled": disabled,
                "has_variants": has_variants,
                "is_stock_item": is_stock_item,
                "is_sales_item": 1,
                "build_to_order": build_to_order,
            }
        )

    def mark_build_to_order(
        self, code: str, parts: dict[str, float], quantity: float = 1
    ) -> None:
        """Tick the item and give it a default BOM of `parts` per `quantity`."""
        for item in self.items:
            if item["item_code"] == code:
                item["build_to_order"] = 1
        self.boms[code] = (quantity, list(parts.items()))
        self.documents.boms[bom_name(code)] = {
            part: qty / quantity for part, qty in parts.items()
        }

    def set_bin(
        self,
        code: str,
        *,
        actual: float = 0,
        reserved: float = 0,
        reserved_for_production: float = 0,
        planned: float = 0,
    ) -> None:
        self._stamp += 1
        self.bins[code] = {
            "actual_qty": actual,
            "reserved_qty": reserved,
            "reserved_qty_for_production": reserved_for_production,
            "planned_qty": planned,
            "modified": f"2026-11-12 09:00:00.{self._stamp:06}",
        }

    def latest_modified(self) -> str:
        return max(str(b["modified"]) for b in self.bins.values())

    def add_sales_order_line(
        self, order: int, code: str, qty: float, *, shopify: bool = True
    ) -> None:
        """A line of order `order`'s Sales Order; without `shopify` it was
        made by hand, with no Shopify order."""
        name = f"SAL-ORD-TEST-{order:05}"
        idx = 1 + sum(line["name"] == name for line in self.sales_order_lines)
        self.sales_order_lines.append(
            {
                "name": name,
                "creation": f"2026-11-12 08:00:00.{order:06}",
                "sales_order_item": f"{name}-I{idx}",
                "sales_order_item_idx": idx,
                "shopify_order_id": order_id(order) if shopify else None,
                "item_code": code,
                "stock_qty": qty,
                "delivered_qty": 0,
                "conversion_factor": 1,
                "warehouse": WAREHOUSE,
                "delivered_by_supplier": 0,
            }
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == f"/api/method/{MAKE_METHOD}":
            return self._make()
        if path.endswith("get_time_zone"):
            self.time_zone_reads += 1
            if "Time zone" in self.failing:
                return httpx.Response(500, json={})
        if self._booking(request):
            if (
                "Booking" in self.failing
                and request.method == "GET"
                and path.startswith("/api/resource/")
            ):
                return httpx.Response(500, json={})
            response = self.documents(request)
            if path.endswith(UPDATE_STATUS) and response.is_success:
                self._touch_bins(self._order_items(json.loads(request.content)["name"]))
            if request.method == "PUT" and response.is_success:
                self._touch_submitted(request)
            return response
        if path.startswith("/api/resource/Communication/"):
            name = path.rsplit("/", 1)[1]
            return httpx.Response(200, json={"data": self.communications[name]})
        doctype = path.removeprefix("/api/resource/").replace("%20", " ")
        fields = json.loads(request.url.params["fields"])
        filters = json.loads(request.url.params["filters"])
        if doctype == "Bin":
            assert ["warehouse", "=", WAREHOUSE] in filters
            if "modified" in fields:
                return self._answer("Bin poll", self._bin_changes(filters))
            codes = _filter_values(filters, "item_code")
            booked = self._booked_reservations()
            producing = self.documents.work_order_bins()
            return self._answer(
                "Bin",
                [
                    {
                        "item_code": c,
                        **{k: v for k, v in b.items() if k != "modified"},
                        "reserved_qty": float(b["reserved_qty"]) + booked.get(c, 0),
                        **{k: float(b[k]) + v for k, v in producing.get(c, {}).items()},
                    }
                    for c, b in self.bins.items()
                    if c in codes
                ],
            )
        if doctype == "Item":
            return self._answer("Item", self._items(filters, fields))
        if doctype == "Sales Order":
            lines = self.sales_order_lines + self.documents.sales_order_lines()
            if any(f[0] == "Sales Order Item" for f in filters):
                codes = _child_filter_values(filters, "item_code")
                return self._answer(
                    "Sales Order", [r for r in lines if r["item_code"] in codes]
                )
            ids = _filter_values(filters, "shopify_order_id")
            return self._answer(
                "Sales Order", [r for r in lines if r["shopify_order_id"] in ids]
            )
        if doctype == "BOM":
            return self._bom(request, filters)
        raise AssertionError(f"unexpected request: {path}")

    def _items(
        self, filters: list[list[object]], fields: list[str]
    ) -> list[dict[str, object]]:
        items = self.items
        for name, _, value in filters:
            if name == "build_to_order":
                items = [i for i in items if i["build_to_order"] == value]
            else:
                assert name == "item_code"
                assert isinstance(value, list)
                items = [i for i in items if i["item_code"] in value]
        return [{f: i[f] for f in fields} for i in items]

    def _bom(
        self, request: httpx.Request, filters: list[list[object]]
    ) -> httpx.Response:
        (code,) = [f[2] for f in filters if f[0] == "item"]
        assert isinstance(code, str)
        self.bom_reads.append(code)
        if self.boms_unreachable:
            raise httpx.ConnectError("synthetic outage", request=request)
        if code in self.unreadable_boms:
            return httpx.Response(403, json={"exc_type": "PermissionError"})
        if code not in self.boms:
            return self._answer("BOM", [])
        quantity, rows = self.boms[code]
        name = bom_name(code)
        if code in self.broken_boms:
            return self._answer("BOM", [{"name": name}])
        explosion = rows or [(None, None)]
        return self._answer(
            "BOM",
            [
                {"name": name, "quantity": quantity, "item_code": c, "stock_qty": q}
                for c, q in explosion
            ],
        )

    def _booking(self, request: httpx.Request) -> bool:
        """Whether the request is order booking's, not phase A's: phase A
        reads Items and lists Sales Orders by `shopify_order_id in`."""
        if not FakeDocuments.handles(request):
            return False
        path = request.url.path
        if path == "/api/resource/Item":
            return False
        if path == "/api/resource/Sales Order" and request.method == "GET":
            filters = json.loads(request.url.params["filters"])
            return not any(
                f[:2] == ["shopify_order_id", "in"] or f[0] == "Sales Order Item"
                for f in filters
            )
        return True

    def _order_items(self, sales_order: str) -> list[str]:
        rows = self.documents.doc("Sales Order", sales_order)["items"]
        assert isinstance(rows, list)
        return [str(row["item_code"]) for row in rows]

    def _touch_submitted(self, request: httpx.Request) -> None:
        """Move the Bins a Sales Order's or Work Order's submit changes."""
        if json.loads(request.content).get("docstatus") != 1:
            return
        doctype, _, name = unquote(
            request.url.path.removeprefix("/api/resource/")
        ).partition("/")
        if doctype == "Sales Order":
            self._touch_bins(self._order_items(name))
        elif doctype == "Work Order":
            work_order = self.documents.doc(doctype, name)
            required = work_order["required_items"]
            assert isinstance(required, list)
            codes = [str(work_order["production_item"])]
            self._touch_bins(codes + [str(r["item_code"]) for r in required])

    def _touch_bins(self, item_codes: list[str]) -> None:
        """Move the modified time of the Items' Bins, as a transaction on
        them in ERPNext does; a missing Bin is made."""
        for code in item_codes:
            if code not in self.bins:
                self.set_bin(code)
            self._stamp += 1
            stamp = f"2026-11-12 09:00:00.{self._stamp:06}"
            self.bins[code]["modified"] = stamp

    def _booked_reservations(self) -> dict[str, float]:
        """What the Sales Orders booked through `documents` reserve, as
        ERPNext adds to a Bin's reserved quantity on submit. Lines added by
        hand stand for older orders, already counted in `set_bin`."""
        reserved: dict[str, float] = {}
        for line in self.documents.sales_order_lines():
            if line["warehouse"] == WAREHOUSE:
                code = str(line["item_code"])
                qty = float(str(line["stock_qty"])) - float(str(line["delivered_qty"]))
                reserved[code] = reserved.get(code, 0) + qty
        return reserved

    def _bin_changes(self, filters: list[list[object]]) -> list[dict[str, object]]:
        since = next((str(f[2]) for f in filters if f[0] == "modified"), "")
        changes = sorted(
            (str(b["modified"]), c)
            for c, b in self.bins.items()
            if str(b["modified"]) >= since
        )
        return [{"item_code": c, "modified": m} for m, c in changes]

    def _answer(self, read: str, rows: list[dict[str, object]]) -> httpx.Response:
        if read in self.failing:
            return httpx.Response(500, json={})
        return httpx.Response(200, json={"data": rows})

    def _make(self) -> httpx.Response:
        if self.on_make is not None:
            self.on_make()
        self.make_calls += 1
        name = f"comm{self.make_calls:04}"
        self.communications[name] = {"name": name, "delivery_status": "Sent"}
        return httpx.Response(200, json={"message": {"name": name}})


def bom_name(code: str) -> str:
    return f"BOM-{code}-001"


def _child_filter_values(filters: list[list[object]], field: str) -> list[str]:
    for condition in filters:
        if condition[0] == "Sales Order Item" and condition[1] == field:
            value = condition[3]
            assert isinstance(value, list)
            return [str(v) for v in value]
    raise AssertionError(f"no 'Sales Order Item {field} in' filter")


def _filter_values(filters: list[list[object]], field: str) -> list[str]:
    for name, operator, value in filters:
        if name == field and operator == "in":
            assert isinstance(value, list)
            return [str(v) for v in value]
    raise AssertionError(f"no '{field} in' filter")


class World:
    def __init__(self, path: Path, config: Config) -> None:
        self.path = path
        # Backups go next to the store, so the config must name the test's store.
        self.config = replace(config, store_path=path)
        self.store = open_store(path)
        set_dry_run(self.store, False)
        self.shopify = FakeShopify()
        self.erpnext = FakeErpNext()
        self.worker = self.new_worker()

    def new_worker(self) -> Worker:
        shop_http = httpx.Client(
            base_url=f"https://{SHOP_DOMAIN}",
            transport=httpx.MockTransport(self.shopify),
        )
        erp_http = httpx.Client(
            base_url=ERPNEXT_URL, transport=httpx.MockTransport(self.erpnext)
        )
        return Worker(
            self.config,
            self.store,
            ShopifyClient(self.config, shop_http, sleep=lambda _: None),
            ErpNextClient.from_config(self.config, erp_http, sleep=lambda _: None),
            clock=lambda: NOW,
        )

    def bind(
        self,
        n: int,
        *,
        actual: float = 0,
        reserved: float = 0,
        planned: float = 0,
        available: int | None = 0,
        policy: str = "DENY",
    ) -> None:
        self.shopify.add_variant(n, item_code(n), available, policy)
        self.erpnext.add_item(item_code(n))
        self.erpnext.set_bin(
            item_code(n), actual=actual, reserved=reserved, planned=planned
        )

    def part(self, code: str, *, actual: float = 0, reserved: float = 0) -> None:
        """An unbound stock part in the warehouse."""
        self.erpnext.add_item(code)
        self.erpnext.set_bin(code, actual=actual, reserved=reserved)

    def problem(self, kind: ProblemKind, subject: str) -> StoredProblem | None:
        stored = get_problem(self.store, kind, subject)
        return stored if stored is not None and stored.resolved_at is None else None

    def open_of(self, kind: ProblemKind) -> list[str]:
        return [p.subject for p in open_problems(self.store) if p.kind == kind]

    def watermark(self) -> str:
        return self.store.execute("SELECT bin_modified FROM watermark").fetchone()[0]


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    world = World(tmp_path / "connector.sqlite3", make_config())
    yield world
    world.store.close()


def emailing_world(tmp_path: Path) -> World:
    return World(tmp_path / "connector.sqlite3", make_config(email_enabled=True))


def decision(world: World, n: int) -> Decision:
    found = load_decision(world.store, variant_id(n))
    assert found is not None
    return found


# Computing and pushing


def test_sellable_quantity_is_pushed(world: World) -> None:
    world.bind(1, actual=5, reserved=2, available=0)

    world.worker.run_pass(NOW)

    assert world.shopify.mutations == [[(inventory_item_id(1), 3, 0)]]
    assert world.shopify.available(1) == 3
    assert dirty_items(world.store) == {}


def test_decision_record_explains_the_push(world: World) -> None:
    world.bind(1, actual=5, reserved=2, available=0)

    world.worker.run_pass(NOW)

    assert decision(world, 1) == Decision(
        item_code=item_code(1),
        explanation={
            "actual_qty": 5,
            "reserved_qty": 2,
            "reserved_qty_for_production": 0,
            "planned_qty": 0,
            "unmirrored": 0,
            "sellable": 3,
            "shortfall": 0,
            "old_formula": 3,
        },
        shopify_available=0,
        last_pushed=None,
        action="pushed",
        note=None,
    )


def test_a_bin_change_on_one_item_pushes_only_its_variant(world: World) -> None:
    world.bind(1, actual=5, available=5)
    world.bind(2, actual=4, available=4)
    world.worker.run_pass(NOW)
    assert world.shopify.mutations == []

    world.erpnext.set_bin(item_code(1), actual=6)
    world.worker.run_pass(NOW + 5 * SECOND)

    assert world.shopify.mutations == [[(inventory_item_id(1), 6, 5)]]


def test_a_value_equal_to_shopifys_is_not_pushed(world: World) -> None:
    world.bind(1, actual=3, available=3)

    world.worker.run_pass(NOW)

    assert world.shopify.mutations == []
    assert decision(world, 1).action == "unchanged"
    assert dirty_items(world.store) == {}


def test_reserved_beyond_actual_pushes_zero(world: World) -> None:
    world.bind(1, actual=2, reserved=5, available=2)

    world.worker.run_pass(NOW)

    assert world.shopify.mutations == [[(inventory_item_id(1), 0, 2)]]


def test_an_unmirrored_order_lowers_the_value_until_its_sales_order_appears(
    world: World,
) -> None:
    world.bind(1, actual=5, available=0)
    world.shopify.add_order(1, [(1, 2)], created_at=NOW - SECOND)

    world.worker.run_pass(NOW)
    assert world.shopify.mutations == [[(inventory_item_id(1), 3, 0)]]

    world.erpnext.add_sales_order_line(1, item_code(1), 2)
    world.erpnext.set_bin(item_code(1), actual=5, reserved=2)
    world.worker.run_pass(NOW + 5 * SECOND)

    assert len(world.shopify.mutations) == 1
    assert decision(world, 1).explanation["unmirrored"] == 0
    assert decision(world, 1).action == "unchanged"


def test_dirty_items_without_a_binding_are_cleared_and_left_alone(
    world: World,
) -> None:
    world.shopify.add_variant(2, "TEST-MISSING", available=7)
    world.erpnext.add_item(item_code(99))
    world.erpnext.set_bin(item_code(99), actual=4)

    world.worker.run_pass(NOW)

    assert dirty_items(world.store) == {}
    assert world.shopify.mutations == []
    assert world.shopify.available(2) == 7


def test_a_stale_level_is_re_read_and_pushed_once_more(world: World) -> None:
    world.bind(1, actual=3, available=10)

    def hand_edit_once() -> None:
        world.shopify.set_available(1, 9)
        world.shopify.on_mutation = None

    world.shopify.on_mutation = hand_edit_once

    world.worker.run_pass(NOW)

    assert world.shopify.mutations == [
        [(inventory_item_id(1), 3, 10)],
        [(inventory_item_id(1), 3, 9)],
    ]
    assert world.shopify.available(1) == 3
    assert decision(world, 1).action == "pushed"
    assert dirty_items(world.store) == {}


def test_a_sale_after_the_orders_read_is_not_put_back_on_sale(
    world: World,
) -> None:
    world.bind(1, actual=5, available=5)
    world.worker.run_pass(NOW)

    def sell_one_once() -> None:
        world.shopify.set_available(1, 4)
        world.shopify.add_order(1, [(1, 1)], created_at=NOW)
        world.shopify.after_order_read = None

    world.shopify.after_order_read = sell_one_once
    world.erpnext.set_bin(item_code(1), actual=5)
    world.worker.run_pass(NOW + 5 * SECOND)

    assert world.shopify.available(1) == 4
    assert decision(world, 1).action == "unchanged"


def sold_one_before_the_orders_search_shows_it(world: World) -> None:
    """Push 5, then sell one in Shopify; the order is not yet searchable."""
    world.bind(1, actual=5, available=0)
    world.worker.run_pass(NOW)
    world.shopify.set_available(1, 4)
    world.erpnext.set_bin(item_code(1), actual=5)
    world.shopify.mutations.clear()


def test_a_sale_missing_from_the_orders_search_holds_the_push(
    world: World,
) -> None:
    sold_one_before_the_orders_search_shows_it(world)

    world.worker.run_pass(NOW + POLL)

    assert world.shopify.mutations == []
    assert decision(world, 1).action == HELD_ACTION
    assert item_code(1) in dirty_items(world.store)

    world.shopify.add_order(1, [(1, 1)], created_at=NOW + POLL)
    world.worker.run_pass(NOW + 2 * POLL)

    assert world.shopify.mutations == []
    assert decision(world, 1).action == "unchanged"
    assert dirty_items(world.store) == {}


def test_a_sale_is_held_on_a_variant_that_never_needed_a_push(
    world: World,
) -> None:
    world.bind(1, actual=5, available=5)
    world.worker.run_pass(NOW)
    assert world.shopify.mutations == []
    world.shopify.set_available(1, 4)
    world.erpnext.set_bin(item_code(1), actual=5)

    world.worker.run_pass(NOW + POLL)

    assert world.shopify.mutations == []
    assert decision(world, 1).action == HELD_ACTION


def test_a_held_sale_whose_order_appears_pushes_the_lower_value(
    world: World,
) -> None:
    sold_one_before_the_orders_search_shows_it(world)
    world.worker.run_pass(NOW + POLL)

    world.shopify.add_order(1, [(1, 2)], created_at=NOW + POLL)
    world.worker.run_pass(NOW + 2 * POLL)

    assert world.shopify.mutations == [[(inventory_item_id(1), 3, 4)]]


def test_a_hand_decrease_without_an_order_is_pushed_after_the_hold(
    world: World,
) -> None:
    sold_one_before_the_orders_search_shows_it(world)
    held_at = NOW + POLL
    world.worker.run_pass(held_at)
    world.worker.run_pass(held_at + SALE_SETTLE_HOLD - SECOND)
    assert world.shopify.mutations == []

    world.worker.run_pass(held_at + SALE_SETTLE_HOLD)

    assert world.shopify.mutations == [[(inventory_item_id(1), 5, 4)]]
    assert decision(world, 1).action == "pushed"
    assert dirty_items(world.store) == {}


def test_a_level_stale_twice_stays_dirty_for_the_next_cycle(world: World) -> None:
    world.bind(1, actual=3, available=10)

    def sell_one() -> None:
        current = world.shopify.available(1)
        assert current is not None
        world.shopify.set_available(1, current - 1)

    world.shopify.on_mutation = sell_one

    world.worker.run_pass(NOW)

    assert len(world.shopify.mutations) == 2
    assert dirty_items(world.store)[item_code(1)].attempts == 1
    assert decision(world, 1).action == "stale"


def test_a_failed_re_read_for_a_stale_retry_keeps_the_other_outcomes(
    world: World,
) -> None:
    world.bind(1, actual=3, available=10)
    world.bind(2, actual=4, available=0)

    def hand_edit_then_erpnext_fails() -> None:
        if world.shopify.available(1) == 10:
            world.shopify.set_available(1, 9)
            world.erpnext.failing.add("Bin")

    world.shopify.on_mutation = hand_edit_then_erpnext_fails

    world.worker.run_pass(NOW)

    assert world.shopify.available(2) == 4
    assert decision(world, 2).action == "pushed"
    assert list(dirty_items(world.store)) == [item_code(1)]
    assert world.worker.last_pass_at is None


def test_a_failing_variant_keeps_retrying_while_others_push(world: World) -> None:
    world.bind(1, actual=3, available=0)
    world.bind(2, actual=3, available=0)
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE

    world.worker.run_pass(NOW)

    assert world.shopify.available(2) == 3
    assert dirty_items(world.store)[item_code(1)].attempts == 1
    assert decision(world, 1).action == f"failed: {REJECTED_CODE}"

    world.erpnext.set_bin(item_code(2), actual=4)
    world.worker.run_pass(NOW + 5 * SECOND)

    assert world.shopify.available(2) == 4
    assert dirty_items(world.store)[item_code(1)].attempts == 2
    assert world.watermark() == world.erpnext.latest_modified()


def sent_items(world: World) -> set[str]:
    return {item for batch in world.shopify.mutations for item, _, _ in batch}


def test_a_failing_variant_is_retried_at_growing_intervals(world: World) -> None:
    world.bind(1, actual=3, available=0)
    world.bind(2, actual=3, available=0)
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    retried_at: list[int] = []

    for step in range(8):
        world.shopify.mutations.clear()
        world.erpnext.set_bin(item_code(2), actual=10 + step)
        world.worker.run_pass(NOW + step * POLL)
        assert world.shopify.available(2) == 10 + step
        if inventory_item_id(1) in sent_items(world):
            retried_at.append(step)

    assert retried_at == [0, 1, 3, 7]
    assert dirty_items(world.store)[item_code(1)].attempts == 4


def test_a_variant_waiting_on_its_backoff_does_not_read_orders(
    world: World,
) -> None:
    world.bind(1, actual=3, available=0)
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + POLL)
    reads = world.shopify.order_reads

    world.worker.run_pass(NOW + 2 * POLL)

    assert world.shopify.order_reads == reads
    assert world.shopify.mutations[-1][0][0] == inventory_item_id(1)
    assert len(world.shopify.mutations) == 2


def test_the_retry_wait_doubles_up_to_the_cap(world: World) -> None:
    world.bind(1, actual=3, available=0)
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    world.worker.run_pass(NOW)
    waits = [POLL * 2**n for n in range(8)] + [MAX_RETRY_BACKOFF] * 2
    assert waits[7] < MAX_RETRY_BACKOFF < POLL * 2**8
    last = NOW

    for wait in waits:
        world.shopify.mutations.clear()
        world.worker.run_pass(last + wait - SECOND)
        assert world.shopify.mutations == []
        world.worker.run_pass(last + wait)
        assert inventory_item_id(1) in sent_items(world)
        last += wait

    assert last - NOW < FULL_PASS_INTERVAL


def test_the_retry_wait_stays_at_the_cap_however_many_failures(world: World) -> None:
    world.bind(1, actual=3, available=0)
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    world.worker.run_pass(NOW)
    last = NOW
    wait = POLL
    # An uncapped wait of 2**45 polls no longer fits in a timedelta.
    failures = 60

    for _ in range(failures):
        last += wait
        wait = min(2 * wait, MAX_RETRY_BACKOFF)
        world.shopify.mutations.clear()
        world.worker.run_pass(last)
        assert inventory_item_id(1) in sent_items(world)


def test_a_full_pass_retries_a_variant_waiting_on_its_backoff(
    world: World,
) -> None:
    world.bind(1, actual=3, available=0)
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + POLL)
    set_dry_run(world.store, True)
    world.worker.run_pass(NOW + 2 * POLL)
    assert len(world.shopify.mutations) == 2

    set_dry_run(world.store, False)
    world.worker.run_pass(NOW + 2 * POLL + SECOND)

    assert world.worker.last_pass_full
    assert len(world.shopify.mutations) == 3


def test_recovery_clears_the_backoff(world: World) -> None:
    world.bind(1, actual=3, available=0)
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + POLL)
    del world.shopify.rejects[inventory_item_id(1)]
    world.worker.run_pass(NOW + 3 * POLL)
    assert world.shopify.available(1) == 3

    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    world.erpnext.set_bin(item_code(1), actual=4)
    world.worker.run_pass(NOW + 4 * POLL)
    world.shopify.mutations.clear()
    world.worker.run_pass(NOW + 5 * POLL)

    assert inventory_item_id(1) in sent_items(world)


def test_a_variant_without_a_level_at_the_location_stays_dirty(
    world: World,
) -> None:
    world.bind(1, actual=3, available=None)

    world.worker.run_pass(NOW)

    assert world.shopify.mutations == []
    assert decision(world, 1).action == "no level"
    assert dirty_items(world.store)[item_code(1)].attempts == 1


def test_a_deleted_variant_is_skipped_and_rebound_on_the_next_cycle(
    world: World,
) -> None:
    world.bind(1, actual=3, available=3)
    world.bind(2, actual=4, available=4)
    world.worker.run_pass(NOW)
    world.shopify.delete_variant(2)
    world.erpnext.set_bin(item_code(1), actual=5)
    world.erpnext.set_bin(item_code(2), actual=6)

    world.worker.run_pass(NOW + 5 * SECOND)

    assert world.shopify.mutations == [[(inventory_item_id(1), 5, 3)]]
    assert decision(world, 2).action == "inventory item not found"
    assert dirty_items(world.store)[item_code(2)].attempts == 1
    assert not world.worker.last_pass_full

    world.worker.run_pass(NOW + 10 * SECOND)

    assert world.worker.last_pass_full
    assert dirty_items(world.store) == {}
    assert world.open_of(ProblemKind.STALE_PUSH) == []


def stale_push(world: World) -> StoredProblem:
    problem = world.problem(ProblemKind.STALE_PUSH, LOCATION_ID)
    assert problem is not None
    return problem


def test_shopify_down_past_the_threshold_raises_one_problem(world: World) -> None:
    world.bind(1, actual=3, available=0)
    world.bind(2, actual=3, available=0)
    world.shopify.mutations_down = True
    world.worker.run_pass(NOW)

    world.shopify.down = True
    world.erpnext.set_bin(item_code(1), actual=2)
    world.worker.run_pass(NOW + STALE_AFTER + SECOND)

    assert world.open_of(ProblemKind.STALE_PUSH) == [LOCATION_ID]
    assert stale_push(world).details["Variants"] == (
        f"{variant_id(1)}, {variant_id(2)}"
    )

    world.shopify.down = False
    world.shopify.mutations_down = False
    world.shopify.mutations.clear()
    world.worker.run_pass(NOW + STALE_AFTER + SECOND + 2 * POLL)

    assert world.shopify.mutations == [
        [(inventory_item_id(1), 2, 0), (inventory_item_id(2), 3, 0)]
    ]
    assert world.open_of(ProblemKind.STALE_PUSH) == []


def test_reads_failing_past_the_threshold_count_the_dirty_variants(
    world: World,
) -> None:
    world.bind(1, actual=3, available=3)
    world.bind(2, actual=4, available=0)
    world.bind(3, actual=5, available=5)
    world.shopify.mutations_down = True
    world.worker.run_pass(NOW)
    world.shopify.down = True
    world.erpnext.set_bin(item_code(1), actual=2)
    world.worker.run_pass(NOW + 5 * SECOND)

    world.worker.run_pass(NOW + 5 * SECOND + STALE_AFTER)

    assert stale_push(world).details["Variants"] == (
        f"{variant_id(1)}, {variant_id(2)}"
    )


def test_an_outage_is_emailed_once_as_the_unpushed_variants_change(
    tmp_path: Path,
) -> None:
    world = emailing_world(tmp_path)
    world.bind(1, actual=3, available=0)
    world.bind(2, actual=3, available=0)
    world.bind(3, actual=3, available=3)
    world.shopify.mutations_down = True
    world.worker.run_pass(NOW)
    world.erpnext.set_bin(item_code(3), actual=4)
    world.worker.run_pass(NOW + POLL)

    world.worker.run_pass(NOW + STALE_AFTER)
    assert stale_push(world).details["Unpushed variants"] == "2"
    assert world.erpnext.make_calls == 1

    world.worker.run_pass(NOW + STALE_AFTER + EMAIL_CHECK_INTERVAL)
    assert stale_push(world).details["Unpushed variants"] == "3"
    assert world.erpnext.make_calls == 1

    world.shopify.mutations_down = False
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert world.open_of(ProblemKind.STALE_PUSH) == []
    assert world.erpnext.make_calls == 1
    world.store.close()


def test_an_unbound_variants_unpushed_value_is_dropped_on_a_full_pass(
    world: World,
) -> None:
    world.bind(1, actual=3, available=0)
    world.shopify.mutations_down = True
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + STALE_AFTER + SECOND)
    assert world.open_of(ProblemKind.STALE_PUSH) == [LOCATION_ID]

    world.erpnext.items.clear()
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert world.worker.last_pass_full
    assert world.open_of(ProblemKind.STALE_PUSH) == []
    assert world.store.execute("SELECT count(*) FROM pending_pushes").fetchone() == (0,)
    assert dirty_items(world.store) == {}


def test_pushes_and_emails_happen_under_the_writer_lock(tmp_path: Path) -> None:
    world = emailing_world(tmp_path)
    world.bind(1, actual=3, available=0)
    world.shopify.add_variant(2, "TEST-MISSING")
    held: list[bool] = []
    world.shopify.on_mutation = lambda: held.append(world.worker.writer_lock.locked())
    world.erpnext.on_make = lambda: held.append(world.worker.writer_lock.locked())

    world.worker.run_pass(NOW)

    assert held == [True, True]
    assert not world.worker.writer_lock.locked()
    world.store.close()


def test_problem_emails_are_handled_at_most_once_per_interval(
    tmp_path: Path,
) -> None:
    world = emailing_world(tmp_path)
    world.bind(1, actual=3, available=3)
    world.worker.run_pass(NOW)

    world.shopify.add_order(1, [(1, 5)], created_at=NOW)
    world.erpnext.set_bin(item_code(1), actual=3)
    world.worker.run_pass(NOW + EMAIL_CHECK_INTERVAL - SECOND)
    assert world.open_of(ProblemKind.OVERSELL) == [variant_id(1)]
    assert world.erpnext.make_calls == 0

    world.worker.run_pass(NOW + EMAIL_CHECK_INTERVAL)

    assert world.erpnext.make_calls == 1
    world.store.close()


# Build-to-order items

PART = "TEST-PART-001"
OTHER_PART = "TEST-PART-002"


def test_a_build_to_order_item_sells_finished_stock_and_what_parts_allow(
    world: World,
) -> None:
    world.bind(1, actual=2)
    world.part(PART, actual=4)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})

    world.worker.run_pass(NOW)

    assert world.shopify.available(1) == 6
    explanation = decision(world, 1).explanation
    assert explanation["limiting_part"] == PART
    assert explanation["buildable"] == 4


def test_an_unticked_item_with_a_bom_keeps_its_finished_stock(world: World) -> None:
    world.bind(1, actual=2)
    world.part(PART, actual=4)
    world.erpnext.boms[item_code(1)] = (1, [(PART, 1)])

    world.worker.run_pass(NOW)

    assert world.shopify.available(1) == 2


def test_an_order_without_a_work_order_lowers_every_sibling(world: World) -> None:
    world.bind(1)
    world.bind(2, reserved=1)
    world.part(PART, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.erpnext.mark_build_to_order(item_code(2), {PART: 1})
    world.erpnext.add_sales_order_line(2, item_code(2), 1, shopify=False)

    world.worker.run_pass(NOW)

    assert (world.shopify.available(1), world.shopify.available(2)) == (4, 4)


def test_a_part_sold_on_its_own_shows_what_build_demand_leaves(
    world: World,
) -> None:
    world.bind(1, reserved=1)
    world.bind(3, actual=3)
    world.erpnext.mark_build_to_order(item_code(1), {item_code(3): 1})
    world.erpnext.add_sales_order_line(1, item_code(1), 1)

    world.worker.run_pass(NOW)

    assert world.shopify.available(3) == 2
    assert decision(world, 3).explanation["pool"] == 2
    assert world.shopify.available(1) == 2


def test_units_an_edit_removed_take_nothing_from_the_pool(world: World) -> None:
    # Order 1001 for 2 of item 1, one removed by an edit that the Sales Order
    # keeps reserved, and a Work Order for the one left.
    world.bind(1, reserved=2, planned=1)
    world.bind(2)
    world.bind(3, actual=3)
    world.erpnext.set_bin(item_code(3), actual=3, reserved_for_production=1)
    world.erpnext.mark_build_to_order(item_code(1), {item_code(3): 1})
    world.erpnext.mark_build_to_order(item_code(2), {item_code(3): 1})
    world.erpnext.add_sales_order_line(1, item_code(1), 2)
    line = "gid://shopify/LineItem/1"
    with transaction(world.store):
        add_order(world.store, order_id(1), sales_order="SAL-ORD-TEST-00001")
        world.store.execute(
            "UPDATE orders SET line_items = ?",
            (
                json.dumps(
                    [{"id": line, "current_quantity": 1, "unfulfilled_quantity": 1}]
                ),
            ),
        )
        append_record(
            world.store,
            order_id(1),
            NOW,
            BOOKED_RECORD_ACTION,
            {PLACED_LINE_ITEMS: {line: item_code(1)}},
        )

    world.worker.run_pass(NOW)

    assert decision(world, 1).explanation["demand"] == 1
    assert [world.shopify.available(n) for n in (1, 2, 3)] == [2, 2, 2]


def test_a_part_change_recomputes_every_item_sharing_the_pool(
    world: World,
) -> None:
    world.bind(1)
    world.bind(2)
    world.bind(3, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {item_code(3): 1})
    world.erpnext.mark_build_to_order(item_code(2), {item_code(3): 2})
    world.worker.run_pass(NOW)
    assert [world.shopify.available(n) for n in (1, 2, 3)] == [5, 2, 5]

    world.erpnext.set_bin(item_code(3), actual=4)
    world.worker.run_pass(NOW + 5 * SECOND)

    assert not world.worker.last_pass_full
    assert [world.shopify.available(n) for n in (1, 2, 3)] == [4, 2, 4]
    assert world.shopify.mutations[-1] == [
        (inventory_item_id(1), 4, 5),
        (inventory_item_id(3), 4, 5),
    ]
    assert dirty_items(world.store) == {}


def test_an_unbound_parts_change_recomputes_the_items_using_it(
    world: World,
) -> None:
    world.bind(1)
    world.part(PART, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.worker.run_pass(NOW)

    world.erpnext.set_bin(PART, actual=3)
    world.worker.run_pass(NOW + 5 * SECOND)

    assert world.shopify.available(1) == 3


def test_a_full_pass_rebuilds_the_parts_lists_after_a_bom_change(
    world: World,
) -> None:
    world.bind(1)
    world.part(PART, actual=5)
    world.part(OTHER_PART, actual=2)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.worker.run_pass(NOW)

    world.erpnext.mark_build_to_order(item_code(1), {PART: 1, OTHER_PART: 1})
    world.worker.run_pass(NOW + 5 * SECOND)
    assert world.shopify.available(1) == 5

    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert world.shopify.available(1) == 2


def test_an_unmirrored_order_of_a_pool_item_recomputes_the_pool(
    world: World,
) -> None:
    world.bind(1)
    world.bind(2)
    world.part(PART, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.erpnext.mark_build_to_order(item_code(2), {PART: 1})
    world.worker.run_pass(NOW)
    reads = world.shopify.order_reads

    # Shopify lowers the sold variant itself; no Bin changes.
    world.shopify.add_order(1, [(1, 1)], created_at=NOW)
    world.shopify.set_available(1, 4)
    world.worker.run_pass(NOW + POOL_WATCH_INTERVAL - SECOND)

    assert world.shopify.order_reads == reads
    assert world.shopify.available(2) == 5

    world.worker.run_pass(NOW + POOL_WATCH_INTERVAL)
    world.worker.run_pass(NOW + POOL_WATCH_INTERVAL + POLL)

    assert world.shopify.order_reads == reads + 2
    assert world.shopify.available(2) == 4


def test_a_pass_that_reads_orders_restarts_the_pool_watch_wait(
    world: World,
) -> None:
    world.bind(1)
    world.bind(9, actual=1)
    world.part(PART, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.worker.run_pass(NOW)
    world.erpnext.set_bin(item_code(9), actual=2)
    world.worker.run_pass(NOW + 30 * SECOND)
    reads = world.shopify.order_reads

    world.worker.run_pass(NOW + POOL_WATCH_INTERVAL)
    assert world.shopify.order_reads == reads

    world.worker.run_pass(NOW + 30 * SECOND + POOL_WATCH_INTERVAL)
    assert world.shopify.order_reads == reads + 1


def test_a_failed_pool_watch_read_ends_the_pass_and_waits_its_interval(
    world: World,
) -> None:
    world.bind(1)
    world.part(PART, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.worker.run_pass(NOW)

    world.shopify.orders_down = True
    world.worker.run_pass(NOW + POOL_WATCH_INTERVAL)

    assert world.worker.last_pass_at == NOW
    reads = world.shopify.order_reads

    world.worker.run_pass(NOW + POOL_WATCH_INTERVAL + POLL)

    assert world.worker.last_pass_at == NOW + POOL_WATCH_INTERVAL + POLL
    assert world.shopify.order_reads == reads


def test_without_build_to_order_items_no_idle_pass_reads_orders(
    world: World,
) -> None:
    world.bind(1, actual=2)
    world.worker.run_pass(NOW)
    reads = world.shopify.order_reads

    world.worker.run_pass(NOW + POOL_WATCH_INTERVAL)

    assert world.shopify.order_reads == reads


@pytest.mark.parametrize(
    ("parts", "reason"),
    [(None, "no active default BOM"), ({PART: 1}, "no stock parts")],
)
def test_an_item_without_a_usable_bom_keeps_its_finished_stock(
    world: World, parts: dict[str, float] | None, reason: str
) -> None:
    world.bind(1, actual=2)
    world.bind(2)
    world.part(OTHER_PART, actual=3)
    world.erpnext.add_item(PART, is_stock_item=0)
    world.erpnext.mark_build_to_order(item_code(1), parts or {})
    if parts is None:
        del world.erpnext.boms[item_code(1)]
    world.erpnext.mark_build_to_order(item_code(2), {OTHER_PART: 1})

    world.worker.run_pass(NOW)

    problem = world.problem(ProblemKind.BUILD_TO_ORDER_UNUSABLE, item_code(1))
    assert problem is not None
    assert reason in problem.details["Reason"]
    assert world.shopify.available(1) == 2
    assert world.shopify.available(2) == 3


def test_an_unreadable_bom_is_a_problem_and_a_usable_one_closes_it(
    world: World,
) -> None:
    world.bind(1, actual=2)
    world.part(PART, actual=3)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.erpnext.unreadable_boms.add(item_code(1))
    world.worker.run_pass(NOW)

    problem = world.problem(ProblemKind.BUILD_TO_ORDER_UNUSABLE, item_code(1))
    assert problem is not None
    assert "cannot read BOM" in problem.details["Reason"]
    assert world.shopify.available(1) == 2

    world.erpnext.unreadable_boms.clear()
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert world.open_of(ProblemKind.BUILD_TO_ORDER_UNUSABLE) == []
    assert world.shopify.available(1) == 5


def fail_bom_reads(world: World, outage: str) -> None:
    if outage == "unreachable":
        world.erpnext.boms_unreachable = True
    else:
        world.erpnext.failing.add("BOM")


@pytest.mark.parametrize("outage", ["500", "unreachable"])
def test_a_bom_read_outage_ends_the_full_pass_and_keeps_every_parts_list(
    world: World, outage: str
) -> None:
    world.bind(1)
    world.bind(2, actual=2)
    world.part(PART, actual=3)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.erpnext.mark_build_to_order(item_code(2), {})
    del world.erpnext.boms[item_code(2)]
    world.worker.run_pass(NOW)
    opened = world.problem(ProblemKind.BUILD_TO_ORDER_UNUSABLE, item_code(2))
    assert opened is not None
    world.erpnext.bom_reads.clear()

    fail_bom_reads(world, outage)
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert world.worker.last_full_pass_at == NOW
    assert set(world.erpnext.bom_reads) == {item_code(1)}
    kept = world.problem(ProblemKind.BUILD_TO_ORDER_UNUSABLE, item_code(2))
    assert kept is not None
    assert kept.opened_at == opened.opened_at

    # The full pass waits out its backoff; the kept list still counts parts.
    world.erpnext.set_bin(PART, actual=4)
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL + SECOND)

    assert not world.worker.last_pass_full
    assert world.shopify.available(1) == 4


@pytest.mark.parametrize("outage", ["500", "unreachable"])
def test_a_first_full_pass_whose_bom_read_fails_pushes_nothing_until_retried(
    world: World, outage: str
) -> None:
    world.bind(1, available=5)
    world.part(PART, actual=3)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    fail_bom_reads(world, outage)

    world.worker.run_pass(NOW)

    assert world.worker.last_full_pass_at is None
    assert world.shopify.mutations == []

    world.erpnext.failing.clear()
    world.erpnext.boms_unreachable = False
    world.worker.run_pass(NOW + POLL)

    assert world.worker.last_full_pass_at == NOW + POLL
    assert world.shopify.available(1) == 3


def test_an_unexpected_bom_row_is_a_problem_and_sells_finished_stock(
    world: World,
) -> None:
    world.bind(1, actual=2)
    world.part(PART, actual=3)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.erpnext.broken_boms.add(item_code(1))

    world.worker.run_pass(NOW)

    assert world.worker.last_full_pass_at == NOW
    problem = world.problem(ProblemKind.BUILD_TO_ORDER_UNUSABLE, item_code(1))
    assert problem is not None
    assert "BOM list: unexpected row" in problem.details["Reason"]
    assert world.shopify.available(1) == 2


def test_a_ticked_sub_assemblys_orders_take_its_part_sold_alone(
    world: World,
) -> None:
    world.bind(1)
    world.bind(2, reserved=3)
    world.bind(3, actual=3, available=3)
    world.erpnext.mark_build_to_order(item_code(1), {item_code(2): 1})
    world.erpnext.mark_build_to_order(item_code(2), {item_code(3): 1})
    world.erpnext.add_sales_order_line(2, item_code(2), 3)

    world.worker.run_pass(NOW)

    assert world.open_of(ProblemKind.BUILD_TO_ORDER_UNUSABLE) == []
    assert [world.shopify.available(n) for n in (1, 2, 3)] == [0, 0, 0]
    assert world.problem(ProblemKind.OVERSELL, variant_id(2)) is None


def test_a_ticked_sub_assemblys_orders_take_the_part_its_sibling_shares(
    world: World,
) -> None:
    world.bind(1)
    world.bind(2, reserved=3)
    world.bind(3, available=3)
    world.part(PART, actual=3)
    world.erpnext.mark_build_to_order(item_code(1), {item_code(2): 1})
    world.erpnext.mark_build_to_order(item_code(2), {PART: 1})
    world.erpnext.mark_build_to_order(item_code(3), {PART: 1})
    world.erpnext.add_sales_order_line(2, item_code(2), 3)

    world.worker.run_pass(NOW)

    assert world.open_of(ProblemKind.BUILD_TO_ORDER_UNUSABLE) == []
    assert world.shopify.available(3) == 0
    assert world.problem(ProblemKind.OVERSELL, variant_id(2)) is None


def test_items_whose_lists_hold_each_other_sell_finished_stock(
    world: World,
) -> None:
    world.bind(1, actual=2)
    world.bind(2, actual=1)
    world.part(PART, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {item_code(2): 1, PART: 1})
    world.erpnext.mark_build_to_order(item_code(2), {item_code(1): 1})

    world.worker.run_pass(NOW)

    for n in (1, 2):
        problem = world.problem(ProblemKind.BUILD_TO_ORDER_UNUSABLE, item_code(n))
        assert problem is not None
        assert problem.details["Reason"] == (
            f"The BOMs of {item_code(1)}, {item_code(2)} use each other as parts"
        )
    assert (world.shopify.available(1), world.shopify.available(2)) == (2, 1)


def test_unticking_an_item_closes_its_problem(world: World) -> None:
    world.bind(1, actual=2)
    world.erpnext.mark_build_to_order(item_code(1), {})
    del world.erpnext.boms[item_code(1)]
    world.worker.run_pass(NOW)
    assert world.open_of(ProblemKind.BUILD_TO_ORDER_UNUSABLE) == [item_code(1)]

    world.erpnext.items[0]["build_to_order"] = 0
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert world.open_of(ProblemKind.BUILD_TO_ORDER_UNUSABLE) == []


@pytest.mark.parametrize(("policy", "oversold"), [("DENY", True), ("CONTINUE", False)])
def test_demand_beyond_what_parts_allow_is_an_oversell_of_a_deny_variant(
    world: World, policy: str, oversold: bool
) -> None:
    world.bind(1, reserved=3, policy=policy)
    world.bind(3, actual=1)
    world.erpnext.mark_build_to_order(item_code(1), {item_code(3): 1})
    world.erpnext.add_sales_order_line(1, item_code(1), 3)

    world.worker.run_pass(NOW)

    problem = world.problem(ProblemKind.OVERSELL, variant_id(1))
    assert (problem is not None) == oversold
    if problem is not None:
        assert problem.details["Short by"] == "2"
    assert world.problem(ProblemKind.OVERSELL, variant_id(3)) is None


def test_a_dry_run_records_the_build_to_order_explanation(world: World) -> None:
    set_dry_run(world.store, True)
    world.bind(1, actual=1)
    world.part(PART, actual=7)
    world.part(OTHER_PART, actual=9)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 2, OTHER_PART: 1})

    world.worker.run_pass(NOW)

    recorded = decision(world, 1)
    assert recorded.action == "dry run"
    assert recorded.explanation == {
        "actual_qty": 1,
        "reserved_qty": 0,
        "reserved_qty_for_production": 0,
        "planned_qty": 0,
        "unmirrored": 0,
        "demand": 0,
        "own_term": 1,
        "limiting_part": PART,
        "limiting_part_pool": 7,
        "buildable": 3,
        "sellable": 4,
        "shortfall": 0,
        "old_formula": 1,
    }


# Dry-run


def test_dry_run_pushes_nothing_and_records_the_decision(world: World) -> None:
    set_dry_run(world.store, True)
    world.bind(1, actual=3, available=0)

    world.worker.run_pass(NOW)

    assert world.shopify.mutations == []
    assert decision(world, 1).action == "dry run"
    assert dirty_items(world.store) == {}


def test_dry_run_raises_no_staleness_problem(world: World) -> None:
    world.bind(1, actual=3, available=0)
    world.shopify.mutations_down = True
    world.worker.run_pass(NOW)

    set_dry_run(world.store, True)
    world.worker.run_pass(NOW + STALE_AFTER + SECOND)

    assert world.open_of(ProblemKind.STALE_PUSH) == []


def test_turning_dry_run_off_pushes_every_bound_variant_next_cycle(
    world: World,
) -> None:
    set_dry_run(world.store, True)
    world.bind(1, actual=3, available=0)
    world.bind(2, actual=4, available=0)
    world.worker.run_pass(NOW)
    assert world.shopify.mutations == []

    set_dry_run(world.store, False)
    world.worker.run_pass(NOW + 5 * SECOND)

    assert world.shopify.mutations == [
        [(inventory_item_id(1), 3, 0), (inventory_item_id(2), 4, 0)]
    ]
    assert world.worker.last_pass_full

    world.worker.run_pass(NOW + 10 * SECOND)

    assert not world.worker.last_pass_full


# Full passes


def test_a_full_pass_runs_at_start_and_then_hourly(world: World) -> None:
    world.bind(1, actual=3, available=3)

    world.worker.run_pass(NOW)
    assert (world.shopify.variant_reads, world.worker.last_pass_full) == (1, True)

    world.worker.run_pass(NOW + FULL_PASS_INTERVAL - SECOND)
    assert (world.shopify.variant_reads, world.worker.last_pass_full) == (1, False)

    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)
    assert (world.shopify.variant_reads, world.worker.last_pass_full) == (2, True)
    assert world.worker.last_pass_at == NOW + FULL_PASS_INTERVAL


def test_a_requested_full_pass_runs_next_and_once(world: World) -> None:
    world.bind(1, actual=3, available=3)
    world.worker.run_pass(NOW)

    request(world.worker, full=True)
    world.worker.run_pass(NOW + SECOND)
    assert (world.shopify.variant_reads, world.worker.last_pass_full) == (2, True)

    world.worker.run_pass(NOW + 2 * SECOND)
    assert (world.shopify.variant_reads, world.worker.last_pass_full) == (2, False)


def test_last_full_pass_at_is_the_start_of_the_last_completed_full_pass(
    world: World,
) -> None:
    world.bind(1, actual=3, available=3)
    assert world.worker.last_full_pass_at is None

    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SECOND)

    assert world.worker.last_full_pass_at == NOW
    assert world.worker.last_pass_at == NOW + SECOND


def test_a_hand_edit_is_overwritten_and_noted_without_a_problem(
    world: World,
) -> None:
    world.bind(1, actual=3, available=0)
    world.worker.run_pass(NOW)

    world.shopify.set_available(1, 7)
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert world.shopify.mutations[-1] == [(inventory_item_id(1), 3, 7)]
    record = decision(world, 1)
    assert (record.shopify_available, record.last_pushed) == (7, 3)
    assert record.note is not None
    assert "changed outside the connector" in record.note
    assert open_problems(world.store) == []


def test_a_full_pass_purges_push_history_past_retention(world: World) -> None:
    kept, purged = NOW - PUSH_HISTORY_RETENTION, NOW - 2 * PUSH_HISTORY_RETENTION
    for attempted_at in (kept, purged):
        world.store.execute(
            "INSERT INTO push_history (variant_id, available, change_from,"
            " idempotency_key, attempted_at, outcome) VALUES (?, 1, 0, 'k', ?, ?)",
            (variant_id(1), utc_timestamp(attempted_at), "pushed"),
        )

    world.worker.run_pass(NOW)

    rows = world.store.execute("SELECT attempted_at FROM push_history").fetchall()
    assert rows == [(utc_timestamp(kept),)]


def test_no_note_when_shopify_holds_the_last_pushed_value(world: World) -> None:
    world.bind(1, actual=3, available=0)
    world.worker.run_pass(NOW)

    world.erpnext.set_bin(item_code(1), actual=4)
    world.worker.run_pass(NOW + 5 * SECOND)

    record = decision(world, 1)
    assert (record.shopify_available, record.last_pushed) == (3, 3)
    assert record.note is None


def test_restart_runs_a_full_pass_and_sends_no_duplicate_email(
    tmp_path: Path,
) -> None:
    world = emailing_world(tmp_path)
    world.bind(1, actual=3, available=3)
    world.shopify.add_variant(2, "TEST-MISSING")
    world.worker.run_pass(NOW)
    assert world.erpnext.make_calls == 1

    restarted = world.new_worker()
    restarted.run_pass(NOW + 10 * SECOND)

    assert world.shopify.variant_reads == 2
    assert restarted.last_pass_full
    assert world.erpnext.make_calls == 1
    world.store.close()


def test_binding_problems_are_recorded_on_a_full_pass(world: World) -> None:
    world.shopify.add_variant(1, "")
    world.shopify.add_variant(2, "TEST-MISSING")
    world.shopify.add_variant(3, item_code(3).lower())
    world.erpnext.add_item(item_code(3))
    world.shopify.add_variant(4, item_code(4))
    world.shopify.add_variant(5, item_code(4))
    world.erpnext.add_item(item_code(4))
    world.shopify.add_variant(6, item_code(6))
    world.erpnext.add_item(item_code(6), has_variants=1)
    world.bind(9, actual=1, available=1)
    world.worker.run_pass(NOW)

    world.shopify.set_sku(9, item_code(10))
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert sorted(world.open_of(ProblemKind.UNBOUND_SKU)) == [
        variant_id(1),
        variant_id(2),
        variant_id(3),
    ]
    assert sorted(world.open_of(ProblemKind.AMBIGUOUS_SKU)) == [
        variant_id(4),
        variant_id(5),
        variant_id(6),
    ]
    assert world.open_of(ProblemKind.CHANGED_SKU) == [variant_id(9)]
    near = world.problem(ProblemKind.UNBOUND_SKU, variant_id(3))
    assert near is not None
    assert near.details["SKU"] == item_code(3).lower()
    assert near.details["Similar item codes"] == item_code(3)
    duplicate = world.problem(ProblemKind.AMBIGUOUS_SKU, variant_id(4))
    assert duplicate is not None
    assert duplicate.details["Other variants"] == variant_id(5)
    changed = world.problem(ProblemKind.CHANGED_SKU, variant_id(9))
    assert changed is not None
    assert changed.details == {
        "SKU": item_code(10),
        "Reason": "The SKU changed since the variant was bound",
        "Bound item": item_code(9),
    }


def test_a_binding_problem_resolves_once_the_variant_binds(world: World) -> None:
    world.shopify.add_variant(2, item_code(2))
    world.worker.run_pass(NOW)
    assert world.open_of(ProblemKind.UNBOUND_SKU) == [variant_id(2)]

    world.erpnext.add_item(item_code(2))
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert world.open_of(ProblemKind.UNBOUND_SKU) == []


# Problem checks


def test_an_order_unmirrored_past_grace_raises_one_problem(world: World) -> None:
    world.bind(1, actual=5, available=4)
    world.shopify.add_order(1, [(1, 1)], created_at=NOW - UNMIRRORED_GRACE)

    world.worker.run_pass(NOW)

    assert world.open_of(ProblemKind.UNMIRRORED_ORDER) == [order_id(1)]
    assert decision(world, 1).explanation["unmirrored"] == 1


def test_oversell_on_a_stop_at_zero_variant_names_the_newest_orders(
    world: World,
) -> None:
    world.bind(1, actual=1, available=0)
    for n in range(1, 7):
        world.shopify.add_order(n, [(1, 1)], created_at=NOW - (10 - n) * SECOND)

    world.worker.run_pass(NOW)

    problem = world.problem(ProblemKind.OVERSELL, variant_id(1))
    assert problem is not None
    assert problem.details == {
        "Item": item_code(1),
        "Short by": "5",
        "Shopify inventory policy": "Stops selling at zero",
        "Newest Shopify orders": "#6, #5, #4, #3, #2",
    }


def test_a_standing_oversell_is_emailed_once_as_its_orders_change(
    tmp_path: Path,
) -> None:
    world = emailing_world(tmp_path)
    world.bind(1, actual=0, available=0)
    world.shopify.add_order(1, [(1, 1)], created_at=NOW - SECOND)
    world.worker.run_pass(NOW)
    assert world.erpnext.make_calls == 1

    world.shopify.add_order(2, [(1, 2)], created_at=NOW)
    world.erpnext.set_bin(item_code(1), actual=0)
    world.worker.run_pass(NOW + timedelta(minutes=2))

    assert world.erpnext.make_calls == 1
    problem = world.problem(ProblemKind.OVERSELL, variant_id(1))
    assert problem is not None
    assert problem.details["Short by"] == "3"
    assert problem.details["Newest Shopify orders"] == "#2, #1"
    world.store.close()


def test_an_incremental_pass_leaves_another_variants_oversell_open(
    tmp_path: Path,
) -> None:
    world = emailing_world(tmp_path)
    world.bind(1, actual=0, reserved=1, available=0)
    world.bind(2, actual=3, available=3)
    world.shopify.add_order(1, [(1, 1)], created_at=NOW - SECOND)
    world.erpnext.add_sales_order_line(1, item_code(1), 1)
    world.worker.run_pass(NOW)
    assert world.erpnext.make_calls == 1

    world.erpnext.set_bin(item_code(2), actual=4)
    world.worker.run_pass(NOW + 5 * SECOND)
    assert world.open_of(ProblemKind.OVERSELL) == [variant_id(1)]

    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert world.worker.last_pass_full
    assert world.open_of(ProblemKind.OVERSELL) == [variant_id(1)]
    assert world.erpnext.make_calls == 1
    world.store.close()


def test_orders_beyond_stock_on_a_keep_selling_variant_are_no_oversell(
    world: World,
) -> None:
    world.bind(1, actual=1, reserved=1, available=-2, policy="CONTINUE")
    world.shopify.add_order(1, [(1, 2)], created_at=NOW - SECOND)

    world.worker.run_pass(NOW)

    assert world.open_of(ProblemKind.OVERSELL) == []
    assert world.shopify.mutations == [[(inventory_item_id(1), 0, -2)]]
    assert decision(world, 1).explanation["shortfall"] == 2


def test_orders_beyond_stock_on_a_stop_at_zero_variant_are_an_oversell(
    world: World,
) -> None:
    world.bind(1, actual=1, reserved=1, available=0)
    world.shopify.add_order(1, [(1, 2)], created_at=NOW - SECOND)

    world.worker.run_pass(NOW)

    assert world.open_of(ProblemKind.OVERSELL) == [variant_id(1)]


def test_production_reservations_beyond_stock_are_no_oversell(world: World) -> None:
    world.bind(1, available=0)
    world.erpnext.set_bin(item_code(1), actual=43, reserved_for_production=181)

    world.worker.run_pass(NOW)

    assert world.open_of(ProblemKind.OVERSELL) == []
    assert decision(world, 1).explanation["sellable"] == 0


def test_oversell_resolves_once_the_variant_keeps_selling(world: World) -> None:
    world.bind(1, actual=0, available=0)
    world.shopify.add_order(1, [(1, 1)], created_at=NOW - SECOND)
    world.worker.run_pass(NOW)
    assert world.open_of(ProblemKind.OVERSELL) == [variant_id(1)]

    world.shopify.levels[inventory_item_id(1)] = (0, "CONTINUE")
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    assert world.worker.last_pass_full
    assert world.open_of(ProblemKind.OVERSELL) == []


def test_demand_covered_by_planned_production_is_no_oversell(world: World) -> None:
    world.bind(1, actual=1, planned=5, available=0)
    world.shopify.add_order(1, [(1, 3)], created_at=NOW - SECOND)

    world.worker.run_pass(NOW)

    assert world.open_of(ProblemKind.OVERSELL) == []


def test_oversell_resolves_once_stock_covers_the_orders(world: World) -> None:
    world.bind(1, actual=0, available=0)
    world.shopify.add_order(1, [(1, 1)], created_at=NOW - SECOND)
    world.worker.run_pass(NOW)
    assert world.open_of(ProblemKind.OVERSELL) == [variant_id(1)]

    world.erpnext.set_bin(item_code(1), actual=1)
    world.worker.run_pass(NOW + 5 * SECOND)

    assert world.open_of(ProblemKind.OVERSELL) == []


# Failures


def test_an_erpnext_error_mid_pass_keeps_the_dirty_items(world: World) -> None:
    world.bind(1, actual=3, available=3)
    world.worker.run_pass(NOW)

    world.erpnext.set_bin(item_code(1), actual=4)
    world.erpnext.failing.add("Bin")
    world.worker.run_pass(NOW + 5 * SECOND)

    assert item_code(1) in dirty_items(world.store)
    assert world.shopify.mutations == []
    assert world.worker.last_pass_at == NOW

    world.erpnext.failing.clear()
    world.worker.run_pass(NOW + 10 * SECOND)

    assert world.shopify.mutations == [[(inventory_item_id(1), 4, 3)]]
    assert dirty_items(world.store) == {}


def test_a_failed_full_pass_is_retried_after_a_doubling_wait(world: World) -> None:
    world.bind(1, actual=3, available=0)
    world.erpnext.failing.add("Item")
    world.worker.run_pass(NOW)
    assert world.worker.last_pass_at is None
    world.worker.run_pass(NOW + POLL)
    assert world.shopify.variant_reads == 2

    world.erpnext.failing.clear()
    world.worker.run_pass(NOW + 3 * POLL - SECOND)

    assert world.shopify.variant_reads == 2
    assert not world.worker.last_pass_full
    assert world.shopify.available(1) == 0

    world.worker.run_pass(NOW + 3 * POLL)

    assert world.worker.last_pass_full
    assert world.shopify.available(1) == 3


def test_nothing_is_pushed_before_the_first_full_pass_succeeds(
    world: World,
) -> None:
    world.bind(1, actual=3, available=3)
    world.worker.run_pass(NOW)
    restarted = world.new_worker()
    world.erpnext.failing.add("Item")
    restarted.run_pass(NOW + FULL_PASS_INTERVAL)

    world.erpnext.set_bin(item_code(1), actual=4)
    restarted.run_pass(NOW + FULL_PASS_INTERVAL + SECOND)

    assert world.shopify.mutations == []
    assert item_code(1) in dirty_items(world.store)
    assert restarted.last_pass_at is None

    world.erpnext.failing.clear()
    restarted.run_pass(NOW + FULL_PASS_INTERVAL + POLL)

    assert restarted.last_pass_full
    assert world.shopify.mutations == [[(inventory_item_id(1), 4, 3)]]


def test_a_failed_pass_backs_off_the_items_it_was_computing(world: World) -> None:
    world.bind(1, actual=3, available=3)
    world.bind(2, actual=4, available=4)
    world.worker.run_pass(NOW)
    world.shopify.orders_down = True
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)
    assert len(dirty_items(world.store)) == 2
    reads = world.shopify.order_reads

    world.worker.run_pass(NOW + FULL_PASS_INTERVAL + SECOND)
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL + POLL - SECOND)

    assert world.shopify.order_reads == reads

    world.shopify.orders_down = False
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL + POLL)

    assert world.shopify.order_reads > reads
    assert dirty_items(world.store) == {}


def test_incremental_passes_continue_while_a_full_pass_waits(world: World) -> None:
    world.bind(1, actual=3, available=3)
    world.worker.run_pass(NOW)
    world.erpnext.failing.add("Item")
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    world.erpnext.set_bin(item_code(1), actual=4)
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL + SECOND)

    assert not world.worker.last_pass_full
    assert world.shopify.mutations == [[(inventory_item_id(1), 4, 3)]]


def test_a_failed_full_pass_leaves_last_full_pass_at_unchanged(
    world: World,
) -> None:
    world.bind(1, actual=3, available=3)
    world.worker.run_pass(NOW)
    world.erpnext.failing.add("Item")
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)

    world.worker.run_pass(NOW + FULL_PASS_INTERVAL + SECOND)

    assert world.worker.last_full_pass_at == NOW
    assert world.worker.last_pass_at == NOW + FULL_PASS_INTERVAL + SECOND


def test_run_passes_until_stopped(world: World) -> None:
    world.bind(1, actual=3, available=0)
    stop = threading.Event()
    world.shopify.on_mutation = stop.set

    world.worker.run(stop)

    assert world.worker.last_pass_at == NOW
    assert world.shopify.available(1) == 3


# Pass requests

# Long enough for a pass run in a thread; a hung test fails after it.
WAIT_SECONDS = 5.0
# A sleep between passes that no passing test waits out, short enough that a
# loop that fails to wake ends the test instead of hanging it.
LONG_SLEEP = timedelta(seconds=10 * WAIT_SECONDS)
# Many passes' time against the fakes: a loop that does not sleep runs one.
NO_PASS_WINDOW_SECONDS = 0.5


def request(
    worker: Worker,
    *,
    full: bool = False,
    items: Collection[str] = (),
    orders: Collection[str] = (),
) -> int:
    with worker.writer_lock:
        return worker.request_pass(full=full, items=items, orders=orders)


def sleep_long(world: World) -> Worker:
    """A new worker whose sleep between passes no test waits out."""
    world.config = replace(
        world.config, worker=replace(world.config.worker, poll_interval=LONG_SLEEP)
    )
    world.worker = world.new_worker()
    return world.worker


def run_alongside(worker: Worker, client: Callable[[], None]) -> None:
    """Run the worker's loop until `client`, run in a thread, returns.

    The loop runs in this thread, which made the store connection, as in the
    service. The client's exception, if any, is raised here.
    """
    stop = threading.Event()
    failures: list[BaseException] = []

    def run_client() -> None:
        try:
            client()
        except BaseException as error:
            failures.append(error)
        finally:
            stop.set()

    thread = threading.Thread(target=run_client)
    thread.start()
    worker.run(stop)
    thread.join(WAIT_SECONDS)
    assert not thread.is_alive()
    if failures:
        raise failures[0]


def test_a_request_wakes_the_loop_from_its_sleep(world: World) -> None:
    worker = sleep_long(world)
    world.bind(1, actual=3, available=0)
    first = request(worker)
    answered: list[PassResult] = []

    def client() -> None:
        answered.append(worker.wait_for_pass(first, WAIT_SECONDS))
        world.erpnext.set_bin(item_code(1), actual=5)
        answered.append(worker.wait_for_pass(request(worker), WAIT_SECONDS))

    run_alongside(worker, client)

    assert answered == [PassResult.COMPLETED, PassResult.COMPLETED]
    assert world.shopify.available(1) == 5


def test_stop_ends_the_loop_during_its_sleep(world: World) -> None:
    worker = sleep_long(world)
    first = request(worker)
    answered: list[PassResult] = []
    started = time.monotonic()

    run_alongside(
        worker, lambda: answered.append(worker.wait_for_pass(first, WAIT_SECONDS))
    )

    assert answered == [PassResult.COMPLETED]
    assert time.monotonic() - started < WAIT_SECONDS


def test_the_loop_sleeps_its_interval_again_after_a_requested_pass(
    world: World,
) -> None:
    worker = sleep_long(world)
    answered: list[PassResult] = []

    def client() -> None:
        ticket = request(worker)
        answered.append(worker.wait_for_pass(ticket, WAIT_SECONDS))
        answered.append(worker.wait_for_pass(ticket + 1, NO_PASS_WINDOW_SECONDS))

    run_alongside(worker, client)

    assert answered == [PassResult.COMPLETED, PassResult.NOT_FINISHED]


def test_a_pass_running_when_requested_does_not_answer_the_request(
    world: World,
) -> None:
    world.bind(1, actual=3, available=0)
    tickets: list[int] = []
    world.shopify.on_mutation = lambda: tickets.append(world.worker.request_pass())

    world.worker.run_pass(NOW)
    world.shopify.on_mutation = None

    assert world.worker.wait_for_pass(tickets[0], 0) is PassResult.NOT_FINISHED
    world.worker.run_pass(NOW + SECOND)
    assert world.worker.wait_for_pass(tickets[0], 0) is PassResult.COMPLETED


def test_a_finished_pass_does_not_answer_a_later_request(world: World) -> None:
    world.worker.run_pass(NOW)

    ticket = request(world.worker)

    assert world.worker.wait_for_pass(ticket, 0) is PassResult.NOT_FINISHED


def test_a_pass_that_ends_early_answers_a_request(world: World) -> None:
    world.erpnext.failing.add("Bin poll")
    ticket = request(world.worker)

    world.worker.run_pass(NOW)

    assert world.worker.last_pass_at is None
    assert world.worker.wait_for_pass(ticket, 0) is PassResult.ENDED_EARLY


def test_a_pass_before_any_full_pass_succeeded_ends_early(world: World) -> None:
    world.bind(1, actual=3, available=0)
    world.erpnext.failing.add("Item")
    world.worker.run_pass(NOW)
    world.erpnext.failing.clear()
    ticket = request(world.worker, items=[item_code(1)])

    world.worker.run_pass(NOW + SECOND)

    assert world.worker.wait_for_pass(ticket, 0) is PassResult.ENDED_EARLY
    assert world.shopify.available(1) == 0


def test_a_wait_reports_the_newest_finished_pass(world: World) -> None:
    world.erpnext.failing.add("Bin poll")
    ticket = request(world.worker)
    world.worker.run_pass(NOW)
    world.erpnext.failing.clear()

    world.worker.run_pass(NOW + POLL)

    assert world.worker.wait_for_pass(ticket, 0) is PassResult.COMPLETED


def test_requested_items_are_retried_without_waiting_out_their_backoff(
    world: World,
) -> None:
    world.bind(1, actual=3, available=0)
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    world.worker.run_pass(NOW)
    world.shopify.rejects.clear()

    request(world.worker, items=[item_code(1)])
    world.worker.run_pass(NOW + SECOND)

    assert world.shopify.available(1) == 3


def test_a_requested_full_pass_does_not_wait_out_a_failed_ones_backoff(
    world: World,
) -> None:
    world.bind(1, actual=3, available=0)
    world.erpnext.failing.add("Item")
    world.worker.run_pass(NOW)
    world.erpnext.failing.clear()

    request(world.worker, full=True)
    world.worker.run_pass(NOW + SECOND)

    assert world.worker.last_pass_full
    assert world.shopify.available(1) == 3


def test_requested_work_is_due_to_a_pass_that_read_its_clock_first(
    world: World,
) -> None:
    """The loop reads the clock before it waits for the writer lock, so the
    pass a request wakes can start with a time earlier than the request's."""
    world.bind(1, actual=3, available=0)
    world.erpnext.failing.add("Item")
    world.worker.run_pass(NOW - 2 * POLL)
    world.worker.run_pass(NOW - POLL)
    world.erpnext.failing.clear()

    request(world.worker, full=True)
    world.worker.run_pass(NOW - SECOND)

    assert world.worker.last_pass_full
    assert world.shopify.available(1) == 3


def test_a_requested_item_is_due_to_a_pass_that_read_its_clock_first(
    world: World,
) -> None:
    world.bind(1, actual=3, available=0)
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    world.worker.run_pass(NOW - 2 * POLL)
    world.worker.run_pass(NOW - POLL)
    world.shopify.rejects.clear()

    request(world.worker, items=[item_code(1)])
    world.worker.run_pass(NOW - SECOND)

    assert world.shopify.available(1) == 3


def test_a_requested_item_that_fails_again_continues_its_backoff(
    world: World,
) -> None:
    world.bind(1, actual=3, available=0)
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + POLL)
    request(world.worker, items=[item_code(1)])
    third = NOW + POLL + SECOND
    world.worker.run_pass(third)
    assert len(world.shopify.mutations) == 3

    world.worker.run_pass(third + 4 * POLL - SECOND)

    assert len(world.shopify.mutations) == 3

    world.worker.run_pass(third + 4 * POLL)

    assert len(world.shopify.mutations) == 4


def test_a_requested_full_pass_that_fails_again_continues_its_backoff(
    world: World,
) -> None:
    world.bind(1, actual=3, available=0)
    world.erpnext.failing.add("Item")
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + POLL)
    request(world.worker, full=True)
    third = NOW + POLL + SECOND
    world.worker.run_pass(third)
    assert world.shopify.variant_reads == 3
    world.erpnext.failing.clear()

    world.worker.run_pass(third + 4 * POLL - SECOND)

    assert world.shopify.variant_reads == 3

    world.worker.run_pass(third + 4 * POLL)

    assert world.worker.last_pass_full


# Comparison report


def test_comparison_report_lists_each_bound_variant(world: World) -> None:
    set_dry_run(world.store, True)
    world.bind(1, actual=5.5, reserved=2, available=4)
    world.bind(2, actual=0, reserved=1, available=0)
    world.shopify.add_variant(3, "TEST-MISSING", available=9)
    world.shopify.add_order(1, [(1, 1)], created_at=NOW - SECOND)

    world.worker.run_pass(NOW)

    assert comparison_report(world.store) == [
        ReportRow(
            variant_id=variant_id(1),
            item_code=item_code(1),
            shopify_available=4,
            computed=2,
            old_formula=3,
            actual_qty=5.5,
            reserved_qty=2,
            reserved_qty_for_production=0,
            planned_qty=0,
            unmirrored=1,
        ),
        ReportRow(
            variant_id=variant_id(2),
            item_code=item_code(2),
            shopify_available=0,
            computed=0,
            old_formula=-1,
            actual_qty=0,
            reserved_qty=1,
            reserved_qty_for_production=0,
            planned_qty=0,
            unmirrored=0,
        ),
    ]
    assert world.shopify.mutations == []


def test_binding_problem_kinds_are_unbound_ambiguous_then_changed() -> None:
    assert BINDING_PROBLEM_KINDS == (
        ProblemKind.UNBOUND_SKU,
        ProblemKind.AMBIGUOUS_SKU,
        ProblemKind.CHANGED_SKU,
    )


# Operator commands through the API


OPERATOR_TOKEN = "test-operator-token"
# Kept apart from its value so the fixture check's header pattern stays meaningful.
AUTH_HEADER = "Authorization"


def api_server(world: World) -> ApiServer:
    config = replace(
        world.config,
        store_path=world.path,
        api=ApiConfig(port=0),
        secrets=replace(
            world.config.secrets, operator_tokens={"alice": Secret(OPERATOR_TOKEN)}
        ),
    )
    erp_http = httpx.Client(
        base_url=ERPNEXT_URL, transport=httpx.MockTransport(world.erpnext)
    )
    return ApiServer(
        config,
        world.worker,
        ErpNextClient.from_config(config, erp_http, sleep=lambda _: None),
        pass_wait_timeout=WAIT_SECONDS,
    )


def post(
    server: ApiServer, world: World, path: str, body: dict[str, object]
) -> httpx.Response:
    return httpx.post(
        f"http://127.0.0.1:{server.port}{path}",
        json=body,
        headers={
            AUTH_HEADER: f"Bearer {OPERATOR_TOKEN}",
            ENVIRONMENT_HEADER: world.config.environment,
        },
        timeout=2 * WAIT_SECONDS,
    )


def accept_sku_change(world: World, n: int, sku: str) -> httpx.Response:
    """Accept SKU `sku` for variant `n` through the API, as the CLI does."""
    server = api_server(world)
    server.start()
    try:
        return post(
            server,
            world,
            "/bindings/accept-sku-change",
            {"variant": variant_id(n), "sku": sku},
        )
    finally:
        server.close()


def hold_sku_change(world: World, n: int, new_sku: int) -> None:
    """Bind variant `n`, then change its SKU to item `new_sku`'s code."""
    world.bind(n, actual=4, available=0)
    world.worker.run_pass(NOW)
    world.shopify.set_sku(n, item_code(new_sku))
    world.erpnext.add_item(item_code(new_sku))
    world.erpnext.set_bin(item_code(new_sku), actual=2)
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)
    assert world.open_of(ProblemKind.CHANGED_SKU) == [variant_id(n)]


def reported_shopify_values(world: World) -> dict[str, int | None]:
    """The report's Shopify value per variant, read through the API as the CLI does."""
    server = api_server(world)
    server.start()
    try:
        response = httpx.get(
            f"http://127.0.0.1:{server.port}/report",
            headers={
                AUTH_HEADER: f"Bearer {OPERATOR_TOKEN}",
                ENVIRONMENT_HEADER: world.config.environment,
            },
            timeout=2 * WAIT_SECONDS,
        )
    finally:
        server.close()
    assert response.status_code == 200
    rows = response.json()["rows"]
    return {row["variant_id"]: row["shopify_available"] for row in rows}


def test_report_shows_shopify_after_the_push_and_the_read_value_otherwise(
    world: World,
) -> None:
    world.bind(1, actual=30, available=27)
    world.bind(2, actual=4, available=4)
    world.bind(3, actual=5, available=2)
    world.shopify.rejects[inventory_item_id(3)] = REJECTED_CODE

    world.worker.run_pass(NOW)

    assert world.shopify.available(1) == 30
    assert reported_shopify_values(world) == {
        variant_id(1): 30,
        variant_id(2): 4,
        variant_id(3): 2,
    }


def test_report_shows_the_last_read_value_after_a_stale_push(world: World) -> None:
    world.bind(1, actual=3, available=10)

    def sell_one() -> None:
        current = world.shopify.available(1)
        assert current is not None
        world.shopify.set_available(1, current - 1)

    world.shopify.on_mutation = sell_one

    world.worker.run_pass(NOW)

    assert decision(world, 1).action == "stale"
    assert reported_shopify_values(world) == {variant_id(1): 9}


def test_report_in_dry_run_shows_the_value_read_from_shopify(world: World) -> None:
    set_dry_run(world.store, True)
    world.bind(1, actual=30, available=27)

    world.worker.run_pass(NOW)

    assert world.shopify.mutations == []
    assert reported_shopify_values(world) == {variant_id(1): 27}


def test_an_accepted_sku_change_binds_the_variant_to_its_new_sku_next_pass(
    world: World,
) -> None:
    hold_sku_change(world, 9, 10)
    assert accept_sku_change(world, 9, item_code(10)).status_code == 200

    world.worker.run_pass(NOW + FULL_PASS_INTERVAL + SECOND)

    assert world.worker.last_pass_full
    assert bound_item_code(world.store, variant_id(9)) == item_code(10)
    assert world.open_of(ProblemKind.CHANGED_SKU) == []
    assert world.shopify.available(9) == 2
    operators = world.store.execute("SELECT operator FROM audit_log").fetchall()
    assert operators == [("alice",)]


def test_a_sku_changed_again_before_acceptance_is_not_accepted(
    world: World,
) -> None:
    hold_sku_change(world, 9, 10)
    world.shopify.set_sku(9, item_code(11))
    world.worker.run_pass(NOW + 2 * FULL_PASS_INTERVAL)
    problem = get_problem(world.store, ProblemKind.CHANGED_SKU, variant_id(9))
    assert problem is not None
    assert problem.details[SKU_DETAIL] == item_code(11)

    response = accept_sku_change(world, 9, item_code(10))

    assert response.status_code == 409
    held = world.store.execute(
        "SELECT bound_item_code, accepted_sku FROM sku_changes"
    ).fetchall()
    assert held == [(item_code(9), None)]
    assert world.store.execute("SELECT count(*) FROM audit_log").fetchone() == (0,)


def test_a_sku_changed_again_after_acceptance_stays_held(world: World) -> None:
    hold_sku_change(world, 9, 10)
    assert accept_sku_change(world, 9, item_code(10)).status_code == 200
    world.shopify.set_sku(9, item_code(11))
    world.erpnext.add_item(item_code(11))
    world.erpnext.set_bin(item_code(11), actual=7)
    before = world.shopify.available(9)

    world.worker.run_pass(NOW + FULL_PASS_INTERVAL + SECOND)

    assert world.worker.last_pass_full
    assert bound_item_code(world.store, variant_id(9)) is None
    assert world.shopify.available(9) == before
    problem = get_problem(world.store, ProblemKind.CHANGED_SKU, variant_id(9))
    assert problem is not None
    assert problem.resolved_at is None
    assert problem.details[SKU_DETAIL] == item_code(11)
    held = world.store.execute(
        "SELECT bound_item_code, accepted_sku FROM sku_changes"
    ).fetchall()
    assert held == [(item_code(9), None)]


def test_an_accepted_sku_with_no_item_stays_held_until_its_item_exists(
    world: World,
) -> None:
    world.bind(9, actual=4, available=0)
    world.worker.run_pass(NOW)
    world.shopify.set_sku(9, item_code(10))
    world.worker.run_pass(NOW + FULL_PASS_INTERVAL)
    assert accept_sku_change(world, 9, item_code(10)).status_code == 200

    world.worker.run_pass(NOW + 2 * FULL_PASS_INTERVAL)

    assert world.worker.last_pass_full
    assert bound_item_code(world.store, variant_id(9)) is None
    assert world.open_of(ProblemKind.UNBOUND_SKU) == []
    problem = get_problem(world.store, ProblemKind.CHANGED_SKU, variant_id(9))
    assert problem is not None
    assert problem.resolved_at is None
    assert problem.details == {
        SKU_DETAIL: item_code(10),
        "Reason": "The SKU changed since the variant was bound",
        "Bound item": item_code(9),
        "Accepted SKU": "Does not bind yet: No ERPNext Item has this item code",
    }

    world.erpnext.add_item(item_code(10))
    world.erpnext.set_bin(item_code(10), actual=2)
    world.worker.run_pass(NOW + 3 * FULL_PASS_INTERVAL)

    assert bound_item_code(world.store, variant_id(9)) == item_code(10)
    assert world.open_of(ProblemKind.CHANGED_SKU) == []
    assert world.shopify.available(9) == 2


def test_push_and_rerun_wait_for_the_running_loops_pass(world: World) -> None:
    worker = sleep_long(world)
    world.bind(1, actual=3, available=0)
    world.shopify.add_variant(2, item_code(2))
    worker.run_pass(NOW)
    assert world.open_of(ProblemKind.UNBOUND_SKU) == [variant_id(2)]
    # Edited by hand: no Bin changed, so only the push marks the item.
    world.shopify.set_available(1, 7)
    world.erpnext.add_item(item_code(2))
    world.erpnext.set_bin(item_code(2), actual=4)
    server = api_server(world)
    answers: dict[str, httpx.Response] = {}

    def operator() -> None:
        answers["push"] = post(server, world, "/push", {"variant": variant_id(1)})
        key = f"{ProblemKind.UNBOUND_SKU}:{variant_id(2)}"
        answers["rerun"] = post(server, world, "/rerun", {"key": key})

    server.start()
    try:
        run_alongside(worker, operator)
    finally:
        server.close()

    pushed = answers["push"].json()
    assert pushed["pass"] == PassResult.COMPLETED
    assert pushed["dry_run"] is False
    assert pushed["decision"]["action"] == "pushed"
    assert (pushed["push"]["available"], pushed["push"]["change_from"]) == (3, 7)
    assert world.shopify.available(1) == 3
    rerun = answers["rerun"].json()
    assert rerun["pass"] == PassResult.COMPLETED
    assert rerun["dry_run"] is False
    assert rerun["problem"]["resolved_at"] is not None
    assert world.shopify.available(2) == 4


# Store backups


def backups(world: World) -> list[Path]:
    directory = backup_directory(world.path)
    return sorted(directory.iterdir()) if directory.exists() else []


def test_a_backup_is_due_at_start_without_a_previous_one(world: World) -> None:
    assert world.worker.last_backup_at is None

    world.worker.back_up_if_due(NOW)

    assert len(backups(world)) == 1
    assert world.worker.last_backup_at == NOW


def test_a_backup_is_not_due_until_a_day_after_the_last(world: World) -> None:
    world.worker.back_up_if_due(NOW)

    world.worker.back_up_if_due(NOW + BACKUP_INTERVAL - SECOND)
    assert len(backups(world)) == 1

    world.worker.back_up_if_due(NOW + BACKUP_INTERVAL)
    assert len(backups(world)) == 2
    assert world.worker.last_backup_at == NOW + BACKUP_INTERVAL


def test_the_last_backup_survives_a_restart(world: World) -> None:
    world.worker.back_up_if_due(NOW)

    restarted = world.new_worker()
    restarted.back_up_if_due(NOW + BACKUP_INTERVAL - SECOND)

    assert restarted.last_backup_at == NOW
    assert len(backups(world)) == 1


def test_old_backups_are_pruned(world: World) -> None:
    for day in range(KEEP_BACKUPS + 2):
        world.worker.back_up_if_due(NOW + day * BACKUP_INTERVAL)

    kept = backups(world)
    assert len(kept) == KEEP_BACKUPS
    assert world.worker.last_backup_at == NOW + (KEEP_BACKUPS + 1) * BACKUP_INTERVAL


def test_a_failed_backup_is_logged_and_retried_after_a_wait(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    blocker = backup_directory(world.path)
    blocker.write_bytes(b"a file where the directory should be")

    with caplog.at_level(logging.WARNING):
        world.worker.back_up_if_due(NOW)

    assert "backup" in caplog.text
    assert world.worker.last_backup_at is None
    blocker.unlink()
    world.worker.back_up_if_due(NOW + BACKUP_RETRY_INTERVAL - SECOND)
    assert backups(world) == []
    world.worker.back_up_if_due(NOW + BACKUP_RETRY_INTERVAL)
    assert len(backups(world)) == 1
    assert world.worker.last_backup_at == NOW + BACKUP_RETRY_INTERVAL


def test_a_backup_failing_in_sqlite_is_logged_and_retried_after_a_wait(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def disk_full(*args: object) -> Path:
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(worker_module, "take_backup", disk_full)
        with caplog.at_level(logging.WARNING):
            world.worker.back_up_if_due(NOW)
        assert "database or disk is full" in caplog.text
        assert world.worker.last_backup_at is None
        world.worker.back_up_if_due(NOW + BACKUP_RETRY_INTERVAL - SECOND)
        assert caplog.text.count("database or disk is full") == 1

    world.worker.back_up_if_due(NOW + BACKUP_RETRY_INTERVAL)
    assert len(backups(world)) == 1
    assert world.worker.last_backup_at == NOW + BACKUP_RETRY_INTERVAL


def test_a_backup_failing_partway_leaves_nothing_and_is_retried(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    def full_volume(descriptor: int) -> None:
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", full_volume)
        world.worker.back_up_if_due(NOW)

    assert world.worker.last_backup_at is None
    assert backups(world) == []
    world.worker.back_up_if_due(NOW + BACKUP_RETRY_INTERVAL)
    assert len(backups(world)) == 1


def test_the_loop_backs_up_the_store_between_passes(world: World) -> None:
    worker = sleep_long(world)
    world.bind(1, actual=3, available=0)
    first = request(worker)
    answered: list[PassResult] = []

    def client() -> None:
        answered.append(worker.wait_for_pass(first, WAIT_SECONDS))
        # The backup runs after the first pass, before this one.
        answered.append(worker.wait_for_pass(request(worker), WAIT_SECONDS))

    run_alongside(worker, client)

    assert answered == [PassResult.COMPLETED, PassResult.COMPLETED]
    assert world.shopify.available(1) == 3
    [backup] = backups(world)
    with closing(sqlite3.connect(backup)) as copy:
        pushed = copy.execute(
            "SELECT available FROM push_history WHERE variant_id = ?",
            (variant_id(1),),
        ).fetchall()
    assert pushed == [(3,)]
    assert worker.last_backup_at == NOW


# Order intake


def orders_world(
    tmp_path: Path,
    mode: OrderMode = OrderMode.ON,
    *,
    email_enabled: bool = False,
    **orders: object,
) -> World:
    config = replace(
        make_config(email_enabled=email_enabled),
        orders=replace(make_orders_config(), **orders),
    )
    world = World(tmp_path / "connector.sqlite3", config)
    with transaction(world.store):
        set_order_mode(world.store, mode, NOW - timedelta(hours=1))
    return world


def test_without_an_orders_section_no_orders_are_read(world: World) -> None:
    world.bind(1, actual=3)

    world.worker.run_pass(NOW)

    assert world.shopify.order_shop.searches == []


def test_orders_turned_off_are_not_read(tmp_path: Path) -> None:
    world = orders_world(tmp_path, OrderMode.OFF)

    world.worker.run_pass(NOW)

    assert world.shopify.order_shop.searches == []
    world.store.close()


def test_a_pass_reads_changed_orders_into_the_ledger(tmp_path: Path) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=3)
    world.shopify.order_shop.add(order_node(1001, created_at=NOW - SECOND))

    world.worker.run_pass(NOW)

    assert stored_order(world.store, "1001") is not None
    assert len(order_events(world.store, "1001")) == 1
    assert world.shopify.available(1) == 3
    world.store.close()


def test_an_order_intake_failure_leaves_inventory_sync_running(
    tmp_path: Path,
) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=3)
    world.shopify.order_shop.down = True

    ticket = world.worker.request_pass()
    world.worker.run_pass(NOW)

    assert world.worker.wait_for_pass(ticket, 0) is PassResult.COMPLETED
    assert world.shopify.available(1) == 3
    world.store.close()


def test_orders_are_read_at_their_poll_interval(tmp_path: Path) -> None:
    interval = 6 * POLL
    world = orders_world(tmp_path, poll_interval=interval)

    for i in range(7):
        world.worker.run_pass(NOW + i * POLL)

    assert len(world.shopify.order_shop.searches) == 2
    world.store.close()


def test_a_full_pass_purges_old_order_payloads_and_keeps_the_ledger(
    tmp_path: Path,
) -> None:
    world = orders_world(tmp_path)
    # Placed before the cutover, so nothing is booked for it.
    world.shopify.order_shop.add(
        order_node(1001, created_at=NOW - 2 * HOUR, updated_at=NOW - SECOND)
    )
    world.worker.run_pass(NOW)

    later = NOW + ORDER_PAYLOAD_RETENTION + SECOND
    world.worker.request_pass(full=True)
    world.worker.run_pass(later)

    count = "SELECT count(*) FROM {}"
    assert world.store.execute(count.format("order_payloads")).fetchone() == (0,)
    assert world.store.execute(count.format("order_events")).fetchone() == (1,)
    assert world.store.execute(count.format("order_records")).fetchone() == (1,)
    world.store.close()


# Order booking


def placed_order(n: int, created_at: datetime = NOW - SECOND) -> dict[str, object]:
    """Order 1000 + n selling one unit of variant n, at 10.00 without tax."""
    return order_node(
        int(order_id(n)),
        created_at=created_at,
        agreements=[agreement(n, "ORDER", created_at, [product_sale(n, 1, "10.00")])],
    )


def test_a_booked_order_stops_its_unmirrored_subtraction(tmp_path: Path) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=5, available=0)
    world.shopify.add_order(1, [(1, 1)], created_at=NOW - SECOND)
    world.shopify.order_shop.add(placed_order(1))

    world.worker.run_pass(NOW)
    assert decision(world, 1).explanation["unmirrored"] == 1
    assert world.shopify.available(1) == 4
    assert world.erpnext.documents.of("Sales Order") == []

    world.worker.request_pass(full=True)
    world.worker.run_pass(NOW + SETTLE)

    (sales_order,) = world.erpnext.documents.submitted("Sales Order")
    assert sales_order["shopify_order_id"] == order_id(1)
    assert decision(world, 1).explanation["unmirrored"] == 0
    # The Sales Order's reservation now holds the sold unit back.
    assert world.shopify.available(1) == 4
    world.store.close()


def test_a_refused_order_leaves_other_orders_and_the_push_running(
    tmp_path: Path,
) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=3)
    world.bind(2, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.shopify.order_shop.add(placed_order(2))
    world.worker.run_pass(NOW)
    world.erpnext.documents.refusals["Sales Order"] = 1

    ticket = world.worker.request_pass()
    world.worker.run_pass(NOW + SETTLE)

    assert world.worker.wait_for_pass(ticket, 0) is PassResult.COMPLETED
    (booked,) = world.erpnext.documents.submitted("Sales Order")
    assert booked["shopify_order_id"] == order_id(2)
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == [order_id(1)]
    # The booked order's reservation is pushed; the refused one's is not made.
    assert (world.shopify.available(1), world.shopify.available(2)) == (3, 2)
    world.store.close()


def test_a_failed_order_is_retried_after_its_backoff(tmp_path: Path) -> None:
    world = orders_world(tmp_path)
    world.bind(2, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == [order_id(1)]
    world.bind(1, actual=3)
    world.worker.request_pass(full=True)
    world.worker.run_pass(NOW + SETTLE + SECOND)

    # Bound now, but the order waits out its backoff.
    world.worker.run_pass(NOW + SETTLE + POLL - SECOND)
    assert world.erpnext.documents.of("Sales Order") == []

    world.worker.run_pass(NOW + SETTLE + POLL)
    assert len(world.erpnext.documents.submitted("Sales Order")) == 1
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    world.store.close()


def test_a_requested_order_is_booked_before_its_backoff_ends(tmp_path: Path) -> None:
    world = orders_world(tmp_path)
    world.bind(2, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == [order_id(1)]
    world.bind(1, actual=3)
    world.worker.request_pass(full=True)
    world.worker.run_pass(NOW + SETTLE + SECOND)
    assert world.erpnext.documents.of("Sales Order") == []

    request(world.worker, orders=[order_id(1)])
    world.worker.run_pass(NOW + SETTLE + 2 * SECOND)

    assert len(world.erpnext.documents.submitted("Sales Order")) == 1
    world.store.close()


def test_a_requested_order_starts_its_failure_count_again(tmp_path: Path) -> None:
    world = orders_world(tmp_path)
    world.bind(2, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)
    # Two failures in a row: the next wait would be twice the poll interval.
    world.worker.run_pass(NOW + SETTLE)
    world.worker.run_pass(NOW + SETTLE + POLL)
    again = NOW + SETTLE + POLL + SECOND

    request(world.worker, orders=[order_id(1)])
    world.worker.run_pass(again)
    world.bind(1, actual=3)
    world.worker.request_pass(full=True)
    world.worker.run_pass(again + POLL - SECOND)
    assert world.erpnext.documents.of("Sales Order") == []

    world.worker.run_pass(again + POLL)
    assert len(world.erpnext.documents.submitted("Sales Order")) == 1
    world.store.close()


def test_a_server_error_on_a_booking_read_leaves_the_order_and_the_push(
    tmp_path: Path,
) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)
    world.erpnext.failing.add("Booking")
    world.erpnext.set_bin(item_code(1), actual=5)

    ticket = world.worker.request_pass()
    world.worker.run_pass(NOW + SETTLE)

    assert world.worker.wait_for_pass(ticket, 0) is PassResult.COMPLETED
    assert world.erpnext.time_zone_reads == 1
    assert world.erpnext.documents.writes == []
    assert {e.status for e in order_events(world.store, order_id(1))} == {
        EventStatus.PENDING
    }
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    assert world.shopify.available(1) == 5
    world.store.close()


def test_a_failed_time_zone_read_leaves_the_push_and_is_read_again(
    tmp_path: Path,
) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)
    assert world.erpnext.time_zone_reads == 0
    world.erpnext.failing.add("Time zone")
    world.erpnext.set_bin(item_code(1), actual=5)

    ticket = world.worker.request_pass()
    world.worker.run_pass(NOW + SETTLE)

    assert world.worker.wait_for_pass(ticket, 0) is PassResult.COMPLETED
    assert world.erpnext.time_zone_reads > 0
    assert world.erpnext.documents.writes == []
    assert world.shopify.available(1) == 5

    failed_reads = world.erpnext.time_zone_reads
    world.erpnext.failing.discard("Time zone")
    world.worker.run_pass(NOW + SETTLE + SECOND)

    assert world.erpnext.time_zone_reads == failed_reads + 1
    assert len(world.erpnext.documents.submitted("Sales Order")) == 1
    world.store.close()


def test_an_order_that_hit_a_server_error_waits_out_its_backoff(
    tmp_path: Path,
) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)
    world.erpnext.failing.add("Booking")
    world.worker.run_pass(NOW + SETTLE)
    world.erpnext.failing.discard("Booking")

    world.worker.run_pass(NOW + SETTLE + POLL - SECOND)
    assert world.erpnext.documents.of("Sales Order") == []

    world.worker.run_pass(NOW + SETTLE + POLL)
    assert len(world.erpnext.documents.submitted("Sales Order")) == 1
    world.store.close()


def test_an_order_without_answers_is_reported_after_a_run_of_them(
    tmp_path: Path,
) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)
    world.erpnext.documents.lost["Sales Order"] = UNANSWERED_ALERT_AFTER
    passes = range(UNANSWERED_ALERT_AFTER)
    tries = [NOW + SETTLE + i * MAX_RETRY_BACKOFF for i in passes]

    for at in tries[:-1]:
        world.worker.run_pass(at)
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    # Backed off: the next try is not due yet.
    world.worker.run_pass(tries[-2] + SECOND)

    world.worker.run_pass(tries[-1])
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == [order_id(1)]
    assert world.erpnext.documents.lost["Sales Order"] == 0
    world.store.close()


def test_orders_are_booked_on_passes_that_read_no_orders(tmp_path: Path) -> None:
    world = orders_world(tmp_path, poll_interval=10 * SETTLE)
    world.bind(1, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)

    world.worker.run_pass(NOW + SETTLE)

    assert len(world.shopify.order_shop.searches) == 1
    assert len(world.erpnext.documents.submitted("Sales Order")) == 1
    world.store.close()


def test_no_order_is_booked_before_a_full_pass_refreshed_the_bindings(
    tmp_path: Path,
) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=3)
    world.shopify.order_shop.add(placed_order(1, created_at=NOW - SETTLE))

    world.worker.run_pass(NOW)
    assert world.erpnext.documents.writes == []
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []

    world.worker.run_pass(NOW + POLL)
    assert len(world.erpnext.documents.submitted("Sales Order")) == 1
    world.store.close()


def test_only_a_full_pass_reconciles_orders_with_erpnext(tmp_path: Path) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)
    (invoice,) = world.erpnext.documents.submitted("Sales Invoice")
    invoice["grand_total"] = 99.0

    world.worker.run_pass(NOW + SETTLE + POLL)
    assert world.open_of(ProblemKind.ORDER_DIVERGED) == []

    world.worker.request_pass(full=True)
    world.worker.run_pass(NOW + SETTLE + 2 * POLL)
    assert world.open_of(ProblemKind.ORDER_DIVERGED) == [order_id(1)]
    world.store.close()


@pytest.mark.parametrize(
    "error", [ShopifyError("Shopify is down"), ErpNextError("ERPNext is down")]
)
def test_a_full_pass_whose_order_poll_failed_does_not_reconcile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    world = orders_world(tmp_path)
    reconciled: list[datetime] = []

    def failing_poll(*args: object) -> None:
        raise error

    def reconcile(*args: object) -> None:
        reconciled.append(NOW)

    monkeypatch.setattr(worker_module, "poll_orders", failing_poll)
    monkeypatch.setattr(worker_module, "reconcile_orders", reconcile)

    world.worker.request_pass(full=True)
    world.worker.run_pass(NOW)

    assert reconciled == []
    world.store.close()


def test_an_order_the_connector_fails_to_book_is_not_also_unmirrored(
    tmp_path: Path,
) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=5)
    world.shopify.add_order(1, [(1, 1)], created_at=NOW - SECOND)
    world.shopify.order_shop.add(placed_order(1))
    world.erpnext.documents.refusals["Sales Order"] = 100
    world.worker.run_pass(NOW)

    world.worker.request_pass(full=True)
    world.worker.run_pass(NOW + UNMIRRORED_GRACE)

    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == [order_id(1)]
    assert world.open_of(ProblemKind.UNMIRRORED_ORDER) == []
    world.store.close()


def test_erpnexts_time_zone_is_read_once(tmp_path: Path) -> None:
    world = orders_world(tmp_path)
    world.bind(1, actual=3)

    for i in range(3):
        world.worker.run_pass(NOW + i * POLL)

    assert world.erpnext.time_zone_reads == 1
    world.store.close()


# Fulfillments


SHORTFALL_DELAY = make_orders_config().shortfall_email_delay
# The pass that books the order and first tries its Delivery Note.
FIRST_TRY = NOW + SETTLE


def short_world(
    tmp_path: Path,
    *,
    email_enabled: bool = False,
    work_orders: bool = False,
    actual: float = 3,
) -> World:
    """Order 1001, fulfilled and booked, its Delivery Note short of stock."""
    world = orders_world(tmp_path, email_enabled=email_enabled)
    if work_orders:
        with transaction(world.store):
            set_work_orders(world.store, NOW - HOUR)
    world.bind(1, actual=actual)
    node = placed_order(1)
    node["fulfillments"] = [fulfillment(1, "SUCCESS", NOW - SECOND)]
    world.shopify.order_shop.add(node)
    world.erpnext.documents.shortages.add(item_code(1))
    world.worker.run_pass(NOW)
    world.worker.run_pass(FIRST_TRY)
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == [order_id(1)]
    return world


def test_a_shortfall_does_not_hold_back_a_later_payment(tmp_path: Path) -> None:
    world = short_world(tmp_path)
    payment = order_transaction(1, "SALE", "SUCCESS", FIRST_TRY, "10.00")
    payment["gateway"] = "shopify_payments"
    world.shopify.order_shop.update(
        int(order_id(1)), FIRST_TRY + SECOND, transactions=[payment]
    )

    world.worker.run_pass(FIRST_TRY + MAX_RETRY_BACKOFF)

    assert len(world.erpnext.documents.submitted("Payment Entry")) == 1
    assert world.erpnext.documents.submitted("Delivery Note") == []
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == [order_id(1)]
    world.store.close()


def test_a_shortfall_cleared_within_its_delay_is_never_emailed(
    tmp_path: Path,
) -> None:
    world = short_world(tmp_path, email_enabled=True)
    world.erpnext.documents.shortages.clear()

    world.worker.run_pass(FIRST_TRY + HOUR)

    assert len(world.erpnext.documents.submitted("Delivery Note")) == 1
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []
    world.worker.run_pass(FIRST_TRY + 2 * SHORTFALL_DELAY)
    assert shortfall_emails(world) == 0
    world.store.close()


def test_a_shortfall_lasting_past_its_delay_is_emailed_once(tmp_path: Path) -> None:
    world = short_world(tmp_path, email_enabled=True)

    world.worker.run_pass(FIRST_TRY + SHORTFALL_DELAY - SECOND)
    assert shortfall_emails(world) == 0

    world.worker.run_pass(FIRST_TRY + SHORTFALL_DELAY)
    world.worker.run_pass(FIRST_TRY + SHORTFALL_DELAY + MAX_RETRY_BACKOFF)
    assert shortfall_emails(world) == 1
    stored = world.problem(ProblemKind.ORDER_STOCK_SHORTFALL, order_id(1))
    assert stored is not None
    assert not stored.email_pending
    world.store.close()


def test_with_work_orders_off_a_shortfall_short_of_stock_waits_its_delay(
    tmp_path: Path,
) -> None:
    world = short_world(tmp_path, email_enabled=True, actual=0)

    world.worker.run_pass(FIRST_TRY + MAX_RETRY_BACKOFF)
    assert shortfall_emails(world) == 0
    stored = world.problem(ProblemKind.ORDER_STOCK_SHORTFALL, order_id(1))
    assert stored is not None
    contexts = {SHORT_ITEMS_CONTEXT, COVERED_BY_CONTEXT, UNCOVERED_CONTEXT}
    assert (contexts | {IN_STOCK_CONTEXT}).isdisjoint(stored.details)

    world.worker.run_pass(FIRST_TRY + SHORTFALL_DELAY)
    assert shortfall_emails(world) == 1
    world.store.close()


def test_with_work_orders_on_a_shortfall_none_covers_is_emailed_at_once(
    tmp_path: Path,
) -> None:
    world = short_world(tmp_path, email_enabled=True, work_orders=True, actual=0)

    assert shortfall_emails(world) == 1
    stored = world.problem(ProblemKind.ORDER_STOCK_SHORTFALL, order_id(1))
    assert stored is not None
    assert stored.details[UNCOVERED_CONTEXT] == f"{item_code(1)}: 1"
    world.store.close()


def test_with_work_orders_on_a_shipment_refused_with_stock_is_emailed_at_once(
    tmp_path: Path,
) -> None:
    world = short_world(tmp_path, email_enabled=True, work_orders=True, actual=3)

    assert shortfall_emails(world) == 1
    world.worker.run_pass(FIRST_TRY + MAX_RETRY_BACKOFF)
    assert shortfall_emails(world) == 1
    world.store.close()


# The pass that reads order 1001's fulfillment, after it was booked with its
# Work Order, and the pass that first tries its Delivery Note.
SHIPPED = NOW + SETTLE + POLL
SHIPPED_TRY = SHIPPED + SETTLE


def shipped_before_manufacture(tmp_path: Path) -> World:
    """Order 1001 of build-to-order item 1, booked with a Work Order made by
    hand and shipped before the Work Order's Manufacture entry is booked."""
    world = work_orders_world(tmp_path, email_enabled=True)
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)
    (made,) = work_orders(world)
    made[CONNECTOR_KEY_FIELD] = None
    world.erpnext.documents.shortages.add(item_code(1))
    world.shopify.order_shop.update(
        int(order_id(1)),
        SHIPPED - SECOND,
        fulfillments=[fulfillment(1, "SUCCESS", SHIPPED - SECOND)],
    )
    world.worker.run_pass(SHIPPED)
    world.worker.run_pass(SHIPPED_TRY)
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == [order_id(1)]
    return world


def test_a_shortfall_a_hand_made_work_order_covers_waits_and_clears_unemailed(
    tmp_path: Path,
) -> None:
    world = shipped_before_manufacture(tmp_path)
    (made,) = work_orders(world)
    stored = world.problem(ProblemKind.ORDER_STOCK_SHORTFALL, order_id(1))
    assert stored is not None
    assert stored.details[COVERED_BY_CONTEXT] == made["name"]
    assert shortfall_emails(world) == 0

    world.erpnext.documents.set_work_order(made["name"], status="Completed", produced=1)
    world.erpnext.set_bin(item_code(1), actual=1)
    world.erpnext.documents.shortages.clear()
    world.worker.run_pass(SHIPPED_TRY + HOUR)

    assert len(world.erpnext.documents.submitted("Delivery Note")) == 1
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []
    world.worker.run_pass(SHIPPED_TRY + 2 * SHORTFALL_DELAY)
    assert shortfall_emails(world) == 0
    world.store.close()


def test_a_covered_shortfall_is_emailed_at_the_retry_after_its_cover_goes(
    tmp_path: Path,
) -> None:
    world = shipped_before_manufacture(tmp_path)
    (made,) = work_orders(world)

    world.erpnext.documents.cancel("Work Order", made["name"])
    world.worker.run_pass(SHIPPED_TRY + MAX_RETRY_BACKOFF)

    assert shortfall_emails(world) == 1
    world.store.close()


def ship_in_worker(world: World) -> None:
    """Order 1001 of build-to-order item 1, booked, given its Work Order and
    shipped, with none of the item in stock."""
    documents = world.erpnext.documents
    documents.moves_stock = True
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)
    world.shopify.order_shop.update(
        int(order_id(1)),
        SHIPPED - SECOND,
        fulfillments=[fulfillment(1, "SUCCESS", SHIPPED - SECOND)],
    )
    world.worker.run_pass(SHIPPED)
    world.worker.run_pass(SHIPPED_TRY)


def stock_entry_requests(documents: FakeDocuments) -> int:
    asked = [r for r in documents.requests if r[1] == "Stock Entry"]
    return len(asked) + len(documents.made_entries)


def test_a_shipment_books_the_build_its_work_order_covers(tmp_path: Path) -> None:
    world = work_orders_world(tmp_path, email_enabled=True)

    ship_in_worker(world)

    documents = world.erpnext.documents
    (made,) = work_orders(world)
    (entry,) = documents.submitted("Stock Entry")
    assert entry["work_order"] == made["name"]
    assert made["status"] == "Completed"
    assert len(documents.submitted("Delivery Note")) == 1
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == []
    assert actions(world)[-3:] == ["work order created", "build booked", "delivered"]
    world.store.close()


def test_a_refused_build_is_emailed_at_once_without_erpnexts_text(
    tmp_path: Path,
) -> None:
    world = work_orders_world(tmp_path, email_enabled=True)
    documents = world.erpnext.documents
    documents.shortages.add(PART)

    ship_in_worker(world)

    (draft,) = documents.of("Stock Entry")
    stored = world.problem(ProblemKind.ORDER_STOCK_SHORTFALL, order_id(1))
    assert stored is not None
    assert shortfall_emails(world) == 1
    body = render_body(stored, Environment.PRODUCTION)
    assert (
        f"{draft['name']} for {draft['work_order']} ({item_code(1)}: 1): refused"
        f" (417 NegativeStockError), short of part {PART}"
    ) in body
    (note,) = documents.of("Delivery Note")
    assert str(note["name"]) in body
    assert "units of Item" not in body
    assert "Allow Zero Valuation" not in body
    world.store.close()


def test_with_work_orders_off_no_stock_entry_is_asked_for(tmp_path: Path) -> None:
    world = work_orders_world(tmp_path)
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)
    assert len(work_orders(world)) == 1
    with transaction(world.store):
        set_work_orders(world.store, None)

    ship_in_worker(world)

    assert stock_entry_requests(world.erpnext.documents) == 0
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == [order_id(1)]
    world.store.close()


def test_in_dry_run_a_short_shipment_asks_for_no_stock_entry(tmp_path: Path) -> None:
    world = work_orders_world(tmp_path)
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)
    (made,) = work_orders(world)
    set_dry_run(world.store, True)

    ship_in_worker(world)

    assert stock_entry_requests(world.erpnext.documents) == 0
    stored = world.problem(ProblemKind.ORDER_STOCK_SHORTFALL, order_id(1))
    assert stored is not None
    assert stored.details[COVERED_BY_CONTEXT] == made["name"]
    world.store.close()


def fail_cover_reads(documents: FakeDocuments, outage: str) -> None:
    lists = {
        "5xx": documents.failing_lists,
        "transport": documents.unreachable_lists,
        "4xx": documents.refused_lists,
    }
    lists[outage].add("Work Order")


@pytest.mark.parametrize("outage", ["5xx", "transport"])
def test_an_outage_reading_a_shortfalls_cover_leaves_it_waiting(
    tmp_path: Path, outage: str
) -> None:
    world = shipped_before_manufacture(tmp_path)
    (made,) = work_orders(world)
    documents = world.erpnext.documents
    asked = len(documents.requests)

    fail_cover_reads(documents, outage)
    world.worker.run_pass(SHIPPED_TRY + MAX_RETRY_BACKOFF)

    assert ("GET", "Work Order") in documents.requests[asked:]
    stored = world.problem(ProblemKind.ORDER_STOCK_SHORTFALL, order_id(1))
    assert stored is not None
    assert stored.details[COVERED_BY_CONTEXT] == made["name"]
    assert UNCOVERED_CONTEXT not in stored.details
    assert documents.submitted("Delivery Note") == []
    assert shortfall_emails(world) == 0
    world.store.close()


def test_a_refused_read_of_a_shortfalls_cover_is_emailed_at_once(
    tmp_path: Path,
) -> None:
    world = shipped_before_manufacture(tmp_path)

    fail_cover_reads(world.erpnext.documents, "4xx")
    world.worker.run_pass(SHIPPED_TRY + MAX_RETRY_BACKOFF)

    stored = world.problem(ProblemKind.ORDER_STOCK_SHORTFALL, order_id(1))
    assert stored is not None
    assert stored.details[UNCOVERED_CONTEXT] == (
        "unknown: ERPNext could not be read (ErpNextPermissionError)"
    )
    assert shortfall_emails(world) == 1
    world.store.close()


def shortfall_emails(world: World) -> int:
    """The shortfall's send attempts; the order also gets a VAT ID notice."""
    stored = get_problem(world.store, ProblemKind.ORDER_STOCK_SHORTFALL, order_id(1))
    assert stored is not None
    return stored.email_attempts


# Operator order commands through the API


def settled_world(tmp_path: Path, mode: OrderMode = OrderMode.ON) -> World:
    """Orders booked from the pass after they are read, at the worker's NOW."""
    return orders_world(tmp_path, mode, settle_time=timedelta(0))


def rerun_through_api(world: World, order: str) -> httpx.Response:
    """Re-run `order` as the CLI does, with the worker's loop running."""
    server = api_server(world)
    answers: list[httpx.Response] = []

    def operator() -> None:
        answers.append(post(server, world, "/order/rerun", {"order": order}))

    server.start()
    try:
        run_alongside(world.worker, operator)
    finally:
        server.close()
    (answer,) = answers
    assert answer.status_code == 200, answer.text
    return answer


def failed_for_an_unbound_sku(world: World) -> None:
    """Order 1001's placement failed: its variant was unbound. Then bound."""
    world.bind(2, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW)
    assert {e.status for e in order_events(world.store, order_id(1))} == {
        EventStatus.FAILED
    }
    world.bind(1, actual=3)
    world.worker.request_pass(full=True)
    # Refreshes the bindings; the order waits out its backoff.
    world.worker.run_pass(NOW)
    assert world.erpnext.documents.of("Sales Order") == []


def test_an_order_rerun_after_its_sku_is_bound_books_it_and_clears(
    tmp_path: Path,
) -> None:
    world = settled_world(tmp_path)
    failed_for_an_unbound_sku(world)
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == [order_id(1)]

    answer = rerun_through_api(world, f"#{order_id(1)}").json()

    assert answer["pass"] == PassResult.COMPLETED
    # The VAT ID notice closes once emailed, so it does not keep the order open.
    assert answer["cleared"] is True
    assert [p["kind"] for p in answer["problems"]] == [ProblemKind.ORDER_VAT_ID]
    assert answer["events"] == [
        answer["events"][0] | {"status": "applied", "halted": False}
    ]
    assert len(world.erpnext.documents.submitted("Sales Order")) == 1
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    world.store.close()


def test_an_order_rerun_clears_its_halt_and_books_it(tmp_path: Path) -> None:
    world = settled_world(tmp_path)
    world.bind(1, actual=3)
    world.shopify.order_shop.add(placed_order(1))
    world.worker.run_pass(NOW)
    world.erpnext.documents.drops_key.add("Sales Order")
    world.worker.run_pass(NOW)
    assert world.open_of(ProblemKind.ORDER_EVENT_HALTED) == [order_id(1)]
    # The operator deletes the Sales Order ERPNext stored without its key.
    world.erpnext.documents.drops_key.clear()
    world.erpnext.documents.docs["Sales Order"].clear()

    answer = rerun_through_api(world, order_id(1)).json()

    assert answer["unhalted"] == [placement_key(1)]
    assert answer["cleared"] is True
    assert len(world.erpnext.documents.submitted("Sales Order")) == 1
    assert world.open_of(ProblemKind.ORDER_EVENT_HALTED) == []
    world.store.close()


def test_an_order_rerun_in_dry_run_retries_its_failed_events(
    tmp_path: Path,
) -> None:
    world = settled_world(tmp_path, OrderMode.DRY_RUN)
    failed_for_an_unbound_sku(world)

    answer = rerun_through_api(world, order_id(1)).json()

    assert answer["reset"] == [placement_key(1)]
    assert [e["status"] for e in answer["events"]] == ["applied"]
    assert world.erpnext.documents.writes == []
    world.store.close()


def placement_key(n: int) -> str:
    return f"gid://shopify/OrderAgreement/{n}"


def test_a_skipped_payment_lets_the_later_payment_be_booked(
    tmp_path: Path,
) -> None:
    world = settled_world(tmp_path)
    world.bind(1, actual=3)
    node = placed_order(1, created_at=NOW - 3 * SECOND)
    # No account is configured for the manual gateway, so it fails.
    by_hand = order_transaction(2, "SALE", "SUCCESS", NOW - 2 * SECOND)
    paid = order_transaction(3, "SALE", "SUCCESS", NOW - SECOND)
    paid["gateway"] = "shopify_payments"
    node["transactions"] = [by_hand, paid]
    world.shopify.order_shop.add(node)
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW)
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == [order_id(1)]
    assert world.erpnext.documents.of("Payment Entry") == []
    by_hand_key = f"{by_hand['id']}#SUCCESS"
    server = api_server(world)
    server.start()
    try:
        answer = post(
            server,
            world,
            "/order/skip",
            {"order": order_id(1), "event": by_hand_key, "reason": "Paid in cash"},
        )
    finally:
        server.close()
    assert answer.status_code == 200, answer.text

    # Backed off after its failure, but asked for.
    world.worker.run_pass(NOW)

    assert len(world.erpnext.documents.submitted("Payment Entry")) == 1
    statuses = {e.key: e.status for e in order_events(world.store, order_id(1))}
    assert statuses[by_hand_key] is EventStatus.SKIPPED
    assert statuses[f"{paid['id']}#SUCCESS"] is EventStatus.APPLIED
    assert world.open_of(ProblemKind.ORDER_EVENT_FAILED) == []
    audit = world.store.execute("SELECT operator, action FROM audit_log").fetchall()
    assert audit == [("alice", "order-skip")]
    (skipped,) = [
        e for e in order_record(world.store, order_id(1)) if e.action == "skipped"
    ]
    assert skipped.operator == "alice"
    assert skipped.detail["reason"] == "Paid in cash"
    world.store.close()


# Closing Sales Orders

# The pass that books order 1001.
BOOKED = NOW + SETTLE
ORDER_1 = int(order_id(1))


def booked_world(tmp_path: Path, quantity: int = 2) -> World:
    """Order 1001 selling `quantity` units of variant 1, of 5 in stock,
    booked as SO-0001 and pushed."""
    world = orders_world(tmp_path)
    world.bind(1, actual=5, available=5)
    sale = product_sale(1, quantity, f"{10 * quantity}.00")
    world.shopify.order_shop.add(
        order_node(
            ORDER_1,
            created_at=NOW - SECOND,
            agreements=[agreement(1, "ORDER", NOW - SECOND, [sale])],
        )
    )
    world.worker.run_pass(NOW)
    world.worker.request_pass(full=True)
    world.worker.run_pass(BOOKED)
    assert sales_order_status(world) == "To Deliver and Bill"
    assert world.shopify.available(1) == 5 - quantity
    return world


def sales_order_status(world: World) -> object:
    (sales_order,) = world.erpnext.documents.submitted("Sales Order")
    return sales_order["status"]


def lines(current: int, unfulfilled: int) -> dict[str, object]:
    return {
        "nodes": [line_item(1, current, unfulfilled)],
        "pageInfo": {"hasNextPage": False},
    }


def refund_agreement(at: datetime, quantity: int = 1) -> list[dict[str, object]]:
    placed = world_placement()
    returned = product_sale(1, -quantity, f"-{10 * quantity}.00", "RETURN")
    return [placed, agreement(2, "REFUND", at, [returned])]


def world_placement(quantity: int = 2) -> dict[str, object]:
    sale = product_sale(1, quantity, f"{10 * quantity}.00")
    return agreement(1, "ORDER", NOW - SECOND, [sale])


def close_check_due(world: World) -> bool:
    row = world.store.execute(
        "SELECT close_check_due FROM orders WHERE order_id = ?", (order_id(1),)
    ).fetchone()
    return bool(row[0])


# The fixture's zero-VAT EU order gets its notice when booked.
BOOKING_NOTICES = [ProblemKind.ORDER_VAT_ID]


def open_kinds(world: World) -> list[ProblemKind]:
    return [p.kind for p in open_problems(world.store)]


def status_updates(world: World) -> list[tuple[str, str]]:
    return world.erpnext.documents.status_updates


def test_a_cancelled_order_is_closed_and_its_stock_goes_back_on_sale(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    cancelled = BOOKED + SECOND
    world.shopify.order_shop.update(
        ORDER_1, cancelled, cancelledAt=shopify_time(cancelled), cancelReason="CUSTOMER"
    )

    world.worker.run_pass(BOOKED + POLL)

    assert sales_order_status(world) == "Closed"
    assert not close_check_due(world)
    assert world.shopify.available(1) == 5
    assert open_kinds(world) == BOOKING_NOTICES
    world.store.close()


def test_a_full_refund_without_restock_or_cancellation_closes_the_order(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    refunded = BOOKED + SECOND
    world.shopify.order_shop.update(
        ORDER_1,
        refunded,
        agreements=refund_agreement(refunded, quantity=2),
        lineItems=lines(current=0, unfulfilled=2),
    )

    world.worker.run_pass(BOOKED + POLL)

    assert sales_order_status(world) == "Closed"
    assert open_kinds(world) == BOOKING_NOTICES
    world.store.close()


def test_a_partial_refund_leaves_the_order_open_until_the_rest_ships(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    refunded = BOOKED + SECOND
    world.shopify.order_shop.update(
        ORDER_1,
        refunded,
        agreements=refund_agreement(refunded),
        lineItems=lines(current=1, unfulfilled=1),
    )
    world.worker.run_pass(BOOKED + POLL)
    assert status_updates(world) == []
    assert close_check_due(world)

    shipped = BOOKED + POLL + SECOND
    world.shopify.order_shop.update(
        ORDER_1,
        shipped,
        fulfillments=[fulfillment(1, "SUCCESS", shipped)],
        lineItems=lines(current=1, unfulfilled=0),
    )
    world.worker.run_pass(BOOKED + 2 * POLL)

    writes = world.erpnext.documents.writes
    assert writes.index(("submit", "Delivery Note")) < writes.index(
        ("update_status", "Sales Order")
    )
    assert sales_order_status(world) == "Closed"
    assert not close_check_due(world)
    world.store.close()


def test_a_refund_of_a_delivered_order_clears_the_mark_and_closes_nothing(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path, quantity=1)
    shipped = BOOKED + SECOND
    world.shopify.order_shop.update(
        ORDER_1,
        shipped,
        fulfillments=[fulfillment(1, "SUCCESS", shipped)],
        lineItems=lines(current=1, unfulfilled=0),
    )
    world.worker.run_pass(BOOKED + POLL)
    assert sales_order_status(world) == "Completed"

    refunded = BOOKED + POLL + SECOND
    world.shopify.order_shop.update(
        ORDER_1,
        refunded,
        agreements=[world_placement(1), agreement(2, "REFUND", refunded)],
        lineItems=lines(current=0, unfulfilled=0),
    )
    world.worker.run_pass(BOOKED + 2 * POLL)

    assert status_updates(world) == []
    assert not close_check_due(world)
    assert sales_order_status(world) == "Completed"
    world.store.close()


def test_a_cancellation_waits_for_a_delivery_note_short_of_stock(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    world.erpnext.documents.shortages.add(item_code(1))
    cancelled = BOOKED + SECOND
    world.shopify.order_shop.update(
        ORDER_1,
        cancelled,
        cancelledAt=shopify_time(cancelled),
        fulfillments=[fulfillment(1, "SUCCESS", cancelled)],
        lineItems=lines(current=2, unfulfilled=1),
    )
    world.worker.run_pass(BOOKED + POLL)
    assert world.open_of(ProblemKind.ORDER_STOCK_SHORTFALL) == [order_id(1)]
    assert status_updates(world) == []

    world.erpnext.documents.shortages.clear()
    world.worker.request_pass(full=True)
    world.worker.run_pass(BOOKED + POLL + MAX_RETRY_BACKOFF)

    assert len(world.erpnext.documents.submitted("Delivery Note")) == 1
    assert sales_order_status(world) == "Closed"
    world.store.close()


def test_no_sales_order_is_closed_in_order_dry_run(tmp_path: Path) -> None:
    world = orders_world(tmp_path, OrderMode.DRY_RUN)
    world.bind(1, actual=5)
    world.shopify.order_shop.add(
        order_node(ORDER_1, created_at=NOW - SECOND, cancelled_at=NOW - SECOND)
    )

    world.worker.run_pass(NOW)
    world.worker.run_pass(BOOKED)

    assert status_updates(world) == []
    world.store.close()


def closed_world(tmp_path: Path) -> World:
    """Order 1001 of 2 units, cancelled unfulfilled and its Sales Order
    closed by the connector."""
    world = booked_world(tmp_path)
    cancelled = BOOKED + SECOND
    world.shopify.order_shop.update(
        ORDER_1, cancelled, cancelledAt=shopify_time(cancelled), cancelReason="CUSTOMER"
    )
    world.worker.run_pass(BOOKED + POLL)
    assert sales_order_status(world) == "Closed"
    return world


SHIPPED_LATE = BOOKED + POLL + SECOND


def ship_late(world: World) -> None:
    world.shopify.order_shop.update(
        ORDER_1,
        SHIPPED_LATE,
        fulfillments=[fulfillment(1, "SUCCESS", SHIPPED_LATE)],
        lineItems=lines(current=2, unfulfilled=1),
    )


def test_a_fulfillment_after_the_close_reopens_delivers_and_closes_again(
    tmp_path: Path,
) -> None:
    world = closed_world(tmp_path)
    ship_late(world)

    world.worker.run_pass(BOOKED + 2 * POLL)

    (sales_order,) = world.erpnext.documents.submitted("Sales Order")
    name = str(sales_order["name"])
    assert status_updates(world) == [
        (name, "Closed"),
        (name, "Draft"),
        (name, "Closed"),
    ]
    assert len(world.erpnext.documents.submitted("Delivery Note")) == 1
    assert sales_order_status(world) == "Closed"
    assert not close_check_due(world)
    actions = [e.action for e in order_record(world.store, order_id(1))]
    assert actions[-6:] == [
        "close requested",
        "closed",
        "reopened",
        "delivered",
        "close requested",
        "closed",
    ]
    assert open_kinds(world) == BOOKING_NOTICES
    world.store.close()


def test_a_refused_reopen_fails_the_delivery_and_is_retried(tmp_path: Path) -> None:
    world = closed_world(tmp_path)
    ship_late(world)
    world.erpnext.documents.status_refusals = 1

    world.worker.run_pass(BOOKED + 2 * POLL)

    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == [order_id(1)]
    assert world.erpnext.documents.of("Delivery Note") == []
    assert sales_order_status(world) == "Closed"

    world.worker.request_pass(full=True)
    world.worker.run_pass(BOOKED + 2 * POLL + MAX_RETRY_BACKOFF)

    assert len(world.erpnext.documents.submitted("Delivery Note")) == 1
    assert sales_order_status(world) == "Closed"
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []
    world.store.close()


def test_a_delivery_retried_after_its_reopen_closes_the_order_again(
    tmp_path: Path,
) -> None:
    world = closed_world(tmp_path)
    ship_late(world)
    world.erpnext.documents.submit_refusals["Delivery Note"] = 1

    world.worker.run_pass(BOOKED + 2 * POLL)

    assert world.erpnext.documents.submitted("Delivery Note") == []
    assert sales_order_status(world) != "Closed"

    world.worker.run_pass(BOOKED + 2 * POLL + MAX_RETRY_BACKOFF)

    assert len(world.erpnext.documents.submitted("Delivery Note")) == 1
    assert sales_order_status(world) == "Closed"
    assert world.shopify.available(1) == 5
    world.store.close()


def test_a_sales_order_closed_by_hand_after_a_refused_close_is_not_reopened(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    cancelled = BOOKED + SECOND
    world.shopify.order_shop.update(
        ORDER_1, cancelled, cancelledAt=shopify_time(cancelled), cancelReason="CUSTOMER"
    )
    world.erpnext.documents.status_refusals = 1
    world.worker.run_pass(BOOKED + POLL)
    assert world.open_of(ProblemKind.ORDER_CLOSE_FAILED) == [order_id(1)]
    (sales_order,) = world.erpnext.documents.submitted("Sales Order")
    sales_order["status"] = "Closed"
    ship_late(world)

    world.worker.run_pass(BOOKED + 2 * POLL)

    assert status_updates(world) == []
    assert sales_order_status(world) == "Closed"
    assert world.erpnext.documents.submitted("Delivery Note") == []
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == [order_id(1)]
    world.store.close()


def shipped_then_closed(world: World, *, cancelled: bool) -> None:
    """One of order 1001's 2 units shipped, the other refunded or the order
    cancelled, and its Sales Order closed by the connector."""
    shipped = BOOKED + SECOND
    changes: dict[str, object] = {
        "fulfillments": [fulfillment(1, "SUCCESS", shipped)],
    }
    if cancelled:
        changes |= {
            "cancelledAt": shopify_time(shipped),
            "cancelReason": "CUSTOMER",
            "lineItems": lines(current=2, unfulfilled=1),
        }
    else:
        changes |= {
            "agreements": refund_agreement(shipped),
            "lineItems": lines(current=1, unfulfilled=0),
        }
    world.shopify.order_shop.update(ORDER_1, shipped, **changes)
    world.worker.run_pass(BOOKED + POLL)
    assert len(world.erpnext.documents.submitted("Delivery Note")) == 1
    assert sales_order_status(world) == "Closed"


def cancel_shipment(world: World, unfulfilled: int, current: int) -> None:
    world.shopify.order_shop.update(
        ORDER_1,
        SHIPPED_LATE,
        fulfillments=[fulfillment(1, "CANCELLED", BOOKED + SECOND, SHIPPED_LATE)],
        lineItems=lines(current=current, unfulfilled=unfulfilled),
    )


def test_a_shipment_cancelled_after_the_close_reopens_the_order(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    shipped_then_closed(world, cancelled=False)
    cancel_shipment(world, current=1, unfulfilled=1)

    world.worker.run_pass(BOOKED + 2 * POLL)

    (note,) = world.erpnext.documents.of("Delivery Note")
    assert note["docstatus"] == 2
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []
    assert sales_order_status(world) == "To Deliver and Bill"
    assert close_check_due(world)
    actions = [e.action for e in order_record(world.store, order_id(1))]
    assert actions[-2:] == ["reopened", "cancelled"]
    world.store.close()


def test_a_shipment_cancelled_after_a_cancellation_closes_the_order_again(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    shipped_then_closed(world, cancelled=True)
    cancel_shipment(world, current=2, unfulfilled=2)

    world.worker.run_pass(BOOKED + 2 * POLL)

    (note,) = world.erpnext.documents.of("Delivery Note")
    assert note["docstatus"] == 2
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []
    (sales_order,) = world.erpnext.documents.submitted("Sales Order")
    name = str(sales_order["name"])
    assert status_updates(world) == [
        (name, "Closed"),
        (name, "Draft"),
        (name, "Closed"),
    ]
    assert not close_check_due(world)
    assert world.shopify.available(1) == 5
    world.store.close()


@pytest.mark.parametrize("failure", ["lost", "refused"])
def test_a_shipment_cancel_whose_reopen_failed_is_retried_with_one_reopen(
    tmp_path: Path, failure: str
) -> None:
    world = booked_world(tmp_path)
    shipped_then_closed(world, cancelled=False)
    cancel_shipment(world, current=1, unfulfilled=1)
    if failure == "lost":
        world.erpnext.documents.lost_statuses = 1
    else:
        world.erpnext.documents.status_refusals = 1
    world.worker.run_pass(BOOKED + 2 * POLL)
    (note,) = world.erpnext.documents.of("Delivery Note")
    assert note["docstatus"] == 1

    world.worker.run_pass(BOOKED + 2 * POLL + MAX_RETRY_BACKOFF)

    (note,) = world.erpnext.documents.of("Delivery Note")
    assert note["docstatus"] == 2
    reopens = [u for u in status_updates(world) if u[1] == "Draft"]
    assert len(reopens) == 1
    assert sales_order_status(world) == "To Deliver and Bill"
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []
    world.store.close()


def test_a_reopen_retried_in_a_plain_pass_closes_the_order_again(
    tmp_path: Path,
) -> None:
    world = closed_world(tmp_path)
    ship_late(world)
    world.erpnext.documents.status_refusals = 1
    world.worker.run_pass(BOOKED + 2 * POLL)
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == [order_id(1)]

    world.worker.run_pass(BOOKED + 2 * POLL + MAX_RETRY_BACKOFF)

    assert len(world.erpnext.documents.submitted("Delivery Note")) == 1
    assert sales_order_status(world) == "Closed"
    assert not close_check_due(world)
    # The open Sales Order would reserve its undelivered unit.
    assert world.shopify.available(1) == 5
    world.store.close()


def test_a_shipment_cancel_retried_in_a_plain_pass_closes_the_order_again(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    shipped_then_closed(world, cancelled=True)
    cancel_shipment(world, current=2, unfulfilled=2)
    world.erpnext.documents.lost_cancels["Delivery Note"] = 1
    world.worker.run_pass(BOOKED + 2 * POLL)
    (note,) = world.erpnext.documents.of("Delivery Note")
    assert note["docstatus"] == 2
    assert sales_order_status(world) == "To Deliver and Bill"
    assert close_check_due(world)

    retried = BOOKED + 2 * POLL + MAX_RETRY_BACKOFF
    world.worker.run_pass(retried)

    record = order_record(world.store, order_id(1))
    assert [e.action for e in record if e.recorded_at == retried] == [
        "cancelled",
        "close requested",
        "closed",
    ]
    assert sales_order_status(world) == "Closed"
    assert not close_check_due(world)
    # The open Sales Order would reserve its undelivered units.
    assert world.shopify.available(1) == 5
    world.store.close()


def test_a_refused_close_is_retried_by_reconciliation_and_resolves(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    world.erpnext.documents.status_refusals = 1
    cancelled = BOOKED + SECOND
    world.shopify.order_shop.update(
        ORDER_1, cancelled, cancelledAt=shopify_time(cancelled), cancelReason="CUSTOMER"
    )
    world.worker.run_pass(BOOKED + POLL)
    assert world.open_of(ProblemKind.ORDER_CLOSE_FAILED) == [order_id(1)]
    assert sales_order_status(world) == "To Deliver and Bill"

    world.worker.request_pass(full=True)
    world.worker.run_pass(BOOKED + 2 * POLL)

    assert sales_order_status(world) == "Closed"
    assert world.open_of(ProblemKind.ORDER_CLOSE_FAILED) == []
    assert world.shopify.available(1) == 5
    world.store.close()


def test_a_close_whose_answer_was_lost_is_reopened_for_a_fulfillment(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    world.erpnext.documents.lost_statuses = 1
    cancelled = BOOKED + SECOND
    world.shopify.order_shop.update(
        ORDER_1, cancelled, cancelledAt=shopify_time(cancelled), cancelReason="CUSTOMER"
    )
    world.worker.run_pass(BOOKED + POLL)
    assert sales_order_status(world) == "Closed"
    assert close_check_due(world)
    world.worker.request_pass(full=True)
    rechecked = BOOKED + 2 * POLL
    world.worker.run_pass(rechecked)
    assert not close_check_due(world)

    shipped = rechecked + SECOND
    world.shopify.order_shop.update(
        ORDER_1,
        shipped,
        fulfillments=[fulfillment(1, "SUCCESS", shipped)],
        lineItems=lines(current=2, unfulfilled=1),
    )
    world.worker.run_pass(rechecked + POLL)

    assert len(world.erpnext.documents.submitted("Delivery Note")) == 1
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == []
    assert sales_order_status(world) == "Closed"
    actions = [e.action for e in order_record(world.store, order_id(1))]
    assert actions[-5:] == [
        "close requested",
        "reopened",
        "delivered",
        "close requested",
        "closed",
    ]
    world.store.close()


def test_a_sales_order_closed_outside_the_connector_is_not_reopened(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    (sales_order,) = world.erpnext.documents.submitted("Sales Order")
    sales_order["status"] = "Closed"
    shipped = BOOKED + SECOND
    world.shopify.order_shop.update(
        ORDER_1,
        shipped,
        fulfillments=[fulfillment(1, "SUCCESS", shipped)],
        lineItems=lines(current=2, unfulfilled=1),
    )

    world.worker.run_pass(BOOKED + POLL)

    assert status_updates(world) == []
    assert world.open_of(ProblemKind.ORDER_DELIVERY_FAILED) == [order_id(1)]
    world.store.close()


def test_with_refund_booking_an_unpaid_cancellation_is_credited_and_closed(
    tmp_path: Path,
) -> None:
    world = booked_world(tmp_path)
    with transaction(world.store):
        set_refund_booking(world.store, BOOKED)
    cancelled = BOOKED + SECOND
    returned = product_sale(1, -2, "-20.00", "RETURN")
    world.shopify.order_shop.update(
        ORDER_1,
        cancelled,
        cancelledAt=shopify_time(cancelled),
        cancelReason="CUSTOMER",
        agreements=[
            world_placement(),
            agreement(2, "REFUND", cancelled, [returned], refund=3),
        ],
        refunds=[refund(3, cancelled, [])],
        lineItems=lines(current=0, unfulfilled=0),
    )

    world.worker.run_pass(BOOKED + POLL)

    documents = world.erpnext.documents
    invoice, credit_note = documents.submitted("Sales Invoice")
    assert credit_note["return_against"] == invoice["name"]
    assert credit_note["grand_total"] == -20.0
    assert invoice["outstanding_amount"] == 0
    assert sales_order_status(world) == "Closed"
    assert world.shopify.available(1) == 5
    statuses = {e.key: e.status for e in order_events(world.store, order_id(1))}
    assert set(statuses.values()) == {EventStatus.APPLIED}
    assert open_kinds(world) == BOOKING_NOTICES
    world.store.close()


# Automatic Work Orders


def work_orders_world(
    tmp_path: Path,
    *,
    on: bool = True,
    mode: OrderMode = OrderMode.ON,
    email_enabled: bool = False,
) -> World:
    """Item 1 built to order from PART, of which 5 are in stock, with item 2
    sharing the part and the part sold on its own as variant 3."""
    world = orders_world(tmp_path, mode, email_enabled=email_enabled)
    world.bind(1)
    world.bind(2)
    world.shopify.add_variant(3, PART, 0, "DENY")
    world.part(PART, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.erpnext.mark_build_to_order(item_code(2), {PART: 1})
    if on:
        with transaction(world.store):
            set_work_orders(world.store, NOW - HOUR)
    world.shopify.order_shop.add(placed_order(1))
    return world


def availability(world: World) -> tuple[int | None, ...]:
    return tuple(world.shopify.available(n) for n in (1, 2, 3))


def work_orders(world: World) -> list[dict[str, object]]:
    return world.erpnext.documents.of("Work Order")


def actions(world: World, n: int = 1) -> list[str]:
    return [e.action for e in order_record(world.store, order_id(n))]


def test_a_booked_order_gets_its_work_order_in_the_booking_pass(
    tmp_path: Path,
) -> None:
    world = work_orders_world(tmp_path)
    world.worker.run_pass(NOW)

    world.worker.run_pass(NOW + SETTLE)

    (sales_order,) = world.erpnext.documents.submitted("Sales Order")
    (made,) = work_orders(world)
    assert (made["docstatus"], made["production_item"], made["qty"]) == (
        1,
        item_code(1),
        1,
    )
    assert made["sales_order"] == sales_order["name"]
    assert made["bom_no"] == bom_name(item_code(1))
    assert CREATED_RECORD_ACTION in actions(world)
    world.store.close()


def test_a_ticked_sub_assembly_gets_work_orders_for_its_own_orders_only(
    tmp_path: Path,
) -> None:
    """Item 1's BOM holds item 2 unexploded, as Do Not Explode leaves it, and
    item 2 is ticked too, built from PART. Item 1's Work Order reserves item 2
    as a part, a shortfall no line of item 2 takes."""
    world = orders_world(tmp_path, OrderMode.ON)
    world.bind(1)
    world.bind(2)
    world.part(PART, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {item_code(2): 1})
    world.erpnext.mark_build_to_order(item_code(2), {PART: 1})
    with transaction(world.store):
        set_work_orders(world.store, NOW - HOUR)
    world.shopify.order_shop.add(placed_order(1))
    world.shopify.order_shop.add(placed_order(2))
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)

    world.worker.request_pass(full=True)
    world.worker.run_pass(NOW + SETTLE + POLL)

    by_order = {
        so["name"]: so["shopify_order_id"]
        for so in world.erpnext.documents.submitted("Sales Order")
    }
    made = sorted(
        (str(w["production_item"]), w["bom_no"], w["qty"], by_order[w["sales_order"]])
        for w in work_orders(world)
    )
    assert made == [
        (item_code(1), bom_name(item_code(1)), 1, order_id(1)),
        (item_code(2), bom_name(item_code(2)), 1, order_id(2)),
    ]
    reserved = world.erpnext.documents.work_order_bins()[item_code(2)]
    assert reserved["reserved_qty_for_production"] == 1
    world.store.close()


def test_a_work_order_leaves_every_pooled_value_unchanged(tmp_path: Path) -> None:
    (tmp_path / "on").mkdir()
    (tmp_path / "off").mkdir()
    with_switch = work_orders_world(tmp_path / "on")
    without = work_orders_world(tmp_path / "off", on=False)
    for world in (with_switch, without):
        world.worker.run_pass(NOW)
        world.worker.run_pass(NOW + SETTLE)

    assert len(work_orders(with_switch)) == 1
    assert work_orders(without) == []
    assert availability(with_switch) == availability(without) == (4, 4, 4)
    with_switch.store.close()
    without.store.close()


def test_the_next_pass_makes_no_second_work_order(tmp_path: Path) -> None:
    world = work_orders_world(tmp_path)
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)

    world.worker.request_pass(full=True)
    world.worker.run_pass(NOW + SETTLE + POLL)

    assert len(work_orders(world)) == 1
    world.store.close()


def test_global_dry_run_records_the_work_order_it_would_make(
    tmp_path: Path,
) -> None:
    world = work_orders_world(tmp_path)
    set_dry_run(world.store, True)
    world.worker.run_pass(NOW)

    world.worker.run_pass(NOW + SETTLE)

    assert world.erpnext.documents.submitted("Sales Order") != []
    assert work_orders(world) == []
    assert WOULD_CREATE_RECORD_ACTION in actions(world)
    world.store.close()


def test_order_dry_run_reads_and_writes_no_work_order(tmp_path: Path) -> None:
    """A Sales Order of a Shopify order that order mode on would give a Work
    Order: booked before the cutover, by the integration it replaces."""
    world = work_orders_world(tmp_path, mode=OrderMode.DRY_RUN)
    row = {"item_code": item_code(1), "qty": 1, "rate": 10.0, "warehouse": WAREHOUSE}
    body: dict[str, object] = {"shopify_order_id": order_id(7), "items": [row]}
    erpnext = fake_erpnext(world.config, world.erpnext.documents)
    erpnext.insert_and_submit("Sales Order", "earlier", body, lambda _: True)

    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)

    requests = world.erpnext.documents.requests
    assert [r for r in requests if r[1] == "Work Order"] == []
    world.store.close()


def test_an_erpnext_outage_for_work_orders_leaves_the_sync_running(
    tmp_path: Path,
) -> None:
    world = work_orders_world(tmp_path)
    world.worker.run_pass(NOW)
    world.erpnext.documents.lost["Work Order"] = 1

    ticket = world.worker.request_pass()
    world.worker.run_pass(NOW + SETTLE)

    assert world.worker.wait_for_pass(ticket, 0) is PassResult.COMPLETED
    assert availability(world) == (4, 4, 4)
    world.worker.run_pass(NOW + SETTLE + POLL)
    assert [w["docstatus"] for w in work_orders(world)] == [1]
    world.store.close()


def test_a_work_order_read_outage_leaves_the_sync_running(tmp_path: Path) -> None:
    world = work_orders_world(tmp_path)
    world.worker.run_pass(NOW)
    world.erpnext.documents.failing_lists.add("Work Order")

    ticket = world.worker.request_pass()
    world.worker.run_pass(NOW + SETTLE)

    assert world.worker.wait_for_pass(ticket, 0) is PassResult.COMPLETED
    assert availability(world) == (4, 4, 4)
    assert work_orders(world) == []
    world.erpnext.documents.failing_lists.clear()
    world.worker.run_pass(NOW + SETTLE + POLL)
    assert [w["docstatus"] for w in work_orders(world)] == [1]
    world.store.close()


def test_a_work_order_erpnext_never_answers_backs_off_then_alerts(
    tmp_path: Path,
) -> None:
    world = work_orders_world(tmp_path)
    world.worker.run_pass(NOW)
    world.erpnext.documents.lost["Work Order"] = 2 * UNANSWERED_ALERT_AFTER

    # Tried at 0, 1, 3, 7, ... polls: each wait twice the last.
    for k in range(2 ** (UNANSWERED_ALERT_AFTER - 1)):
        world.worker.run_pass(NOW + SETTLE + k * POLL)

    inserts = world.erpnext.documents.writes.count(("insert", "Work Order"))
    assert inserts == UNANSWERED_ALERT_AFTER
    assert ProblemKind.WORK_ORDER_FAILED in open_kinds(world)
    world.store.close()


def test_a_requested_full_pass_makes_work_orders_during_their_backoff(
    tmp_path: Path,
) -> None:
    world = work_orders_world(tmp_path)
    world.worker.run_pass(NOW)
    world.erpnext.documents.lost["Work Order"] = 1
    world.worker.run_pass(NOW + SETTLE)

    world.worker.request_pass(full=True)
    world.worker.run_pass(NOW + SETTLE + POLL / 2)

    assert [w["docstatus"] for w in work_orders(world)] == [1]
    world.store.close()


def test_an_answer_restarts_a_lines_count_of_unanswered_work_orders(
    tmp_path: Path,
) -> None:
    """ERPNext refusing the line's Work Order is an answer, and the line is
    written again in the next full pass."""
    world = work_orders_world(tmp_path)
    documents = world.erpnext.documents
    world.worker.run_pass(NOW)
    documents.lost["Work Order"] = UNANSWERED_ALERT_AFTER - 1

    for k in range(UNANSWERED_ALERT_AFTER + 1):
        if k == UNANSWERED_ALERT_AFTER - 1:
            documents.refusals["Work Order"] = 1
        if k == UNANSWERED_ALERT_AFTER:
            documents.lost["Work Order"] = 1
        world.worker.request_pass(full=True)
        world.worker.run_pass(NOW + SETTLE + k * POLL)

    inserts = documents.writes.count(("insert", "Work Order"))
    assert inserts == UNANSWERED_ALERT_AFTER + 1
    assert work_orders(world) == []
    (sales_order,) = documents.submitted("Sales Order")
    kind = ProblemKind.WORK_ORDER_FAILED
    problem = get_problem(world.store, kind, str(sales_order["name"]))
    assert problem is not None
    assert [v for v in problem.details.values() if "gave no answer" in str(v)] == []
    world.store.close()


def earlier_sales_order(world: World, n: int, item: int) -> str:
    """A Sales Order of Shopify order `n` for one unit of item `item`, as an
    integration before the connector booked it."""
    row = {"item_code": item_code(item), "qty": 1, "rate": 10.0, "warehouse": WAREHOUSE}
    body: dict[str, object] = {"shopify_order_id": order_id(n), "items": [row]}
    erpnext = fake_erpnext(world.config, world.erpnext.documents)
    erpnext.insert_and_submit("Sales Order", f"earlier {n}", body, lambda _: True)
    return str(world.erpnext.documents.of("Sales Order")[-1]["name"])


def test_an_item_erpnext_never_answers_holds_back_no_other_items_work_orders(
    tmp_path: Path,
) -> None:
    """Item 1's two lines come before item 2's in plan order, and ERPNext
    never answers a Work Order write for item 1."""
    world = orders_world(tmp_path, OrderMode.ON)
    world.bind(1)
    world.bind(2)
    world.part(PART, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.erpnext.mark_build_to_order(item_code(2), {PART: 1})
    with transaction(world.store):
        set_work_orders(world.store, NOW - HOUR)
    silent = [earlier_sales_order(world, n, 1) for n in (7, 8)]
    earlier_sales_order(world, 9, 2)
    world.erpnext.documents.lost_items.add(item_code(1))

    attempts = 2 * UNANSWERED_ALERT_AFTER
    for k in range(attempts):
        world.worker.run_pass(NOW + k * HOUR)
        if k == 1:
            made = world.erpnext.documents.submitted("Work Order")
            assert [w["production_item"] for w in made] == [item_code(2)]

    inserts = world.erpnext.documents.writes.count(("insert", "Work Order"))
    assert inserts == attempts + 1
    for sales_order in silent:
        problem = get_problem(world.store, ProblemKind.WORK_ORDER_FAILED, sales_order)
        assert problem is not None and problem.resolved_at is None
        assert any("gave no answer" in str(v) for v in problem.details.values())
    world.store.close()


def test_a_refused_lines_problem_closes_while_another_item_gets_no_answer(
    tmp_path: Path,
) -> None:
    """ERPNext never answers a Work Order write for item 1 and refuses item
    2's line once, in the second attempt, the first that reaches it."""
    world = orders_world(tmp_path, OrderMode.ON)
    world.bind(1)
    world.bind(2)
    world.part(PART, actual=5)
    world.erpnext.mark_build_to_order(item_code(1), {PART: 1})
    world.erpnext.mark_build_to_order(item_code(2), {PART: 1})
    with transaction(world.store):
        set_work_orders(world.store, NOW - HOUR)
    silent = earlier_sales_order(world, 7, 1)
    refused = earlier_sales_order(world, 9, 2)
    world.erpnext.documents.lost_items.add(item_code(1))
    world.erpnext.documents.refused_keys.add(f"{refused}-I1:work-order:0")
    kind = ProblemKind.WORK_ORDER_FAILED

    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + HOUR)
    problem = get_problem(world.store, kind, refused)
    assert problem is not None and problem.resolved_at is None
    for k in range(2, 2 * UNANSWERED_ALERT_AFTER):
        world.worker.run_pass(NOW + k * HOUR)

    made = world.erpnext.documents.submitted("Work Order")
    assert [w["sales_order"] for w in made] == [refused]
    problem = get_problem(world.store, kind, refused)
    assert problem is not None and problem.resolved_at is not None
    problem = get_problem(world.store, kind, silent)
    assert problem is not None and problem.resolved_at is None
    world.store.close()


def test_a_key_erpnext_does_not_store_stops_work_orders_until_off_and_on(
    tmp_path: Path,
) -> None:
    world = work_orders_world(tmp_path)
    world.erpnext.documents.drops_key.add("Work Order")
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)
    world.worker.request_pass(full=True)
    world.worker.run_pass(NOW + SETTLE + POLL)
    world.worker.run_pass(NOW + SETTLE + 2 * POLL)

    assert [w["docstatus"] for w in work_orders(world)] == [0]
    assert ProblemKind.WORK_ORDER_FAILED in open_kinds(world)
    world.erpnext.documents.drops_key.clear()
    with transaction(world.store):
        set_work_orders(world.store, None)
        set_work_orders(world.store, NOW + SETTLE + 2 * POLL)
    world.worker.run_pass(NOW + SETTLE + 3 * POLL)
    assert [w.get("connector_key") is not None for w in work_orders(world)] == [
        False,
        True,
    ]
    world.store.close()


def test_a_refused_line_waits_for_a_bin_change_while_its_item_cannot_push(
    tmp_path: Path,
) -> None:
    world = work_orders_world(tmp_path)
    world.erpnext.documents.refusals["Work Order"] = 100
    world.shopify.rejects[inventory_item_id(1)] = REJECTED_CODE
    world.worker.run_pass(NOW)

    for k in range(10):
        world.worker.run_pass(NOW + SETTLE + k * POLL)

    assert world.erpnext.documents.writes.count(("insert", "Work Order")) == 1
    assert ProblemKind.WORK_ORDER_FAILED in open_kinds(world)
    world.store.close()


def test_work_orders_past_the_cap_are_made_by_the_next_pass(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(work_orders_module, "MAX_WORK_ORDERS_PER_PASS", 1)
    world = work_orders_world(tmp_path)
    world.shopify.order_shop.add(placed_order(2))
    touch = world.erpnext._touch_submitted

    def touch_all_but_work_orders(request: httpx.Request) -> None:
        if "Work Order" not in unquote(request.url.path):
            touch(request)

    # No Bin change of a Work Order's submit starts the next attempt.
    monkeypatch.setattr(world.erpnext, "_touch_submitted", touch_all_but_work_orders)
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)
    assert len(work_orders(world)) == 1

    world.worker.run_pass(NOW + SETTLE + POLL)

    assert len(work_orders(world)) == 2
    world.store.close()


def test_a_pass_without_changes_reads_no_work_orders(tmp_path: Path) -> None:
    world = work_orders_world(tmp_path)
    world.worker.run_pass(NOW)
    world.worker.run_pass(NOW + SETTLE)
    world.worker.run_pass(NOW + SETTLE + POLL)
    world.erpnext.documents.requests.clear()

    world.worker.run_pass(NOW + SETTLE + 2 * POLL)

    assert ("GET", "Work Order") not in world.erpnext.documents.requests
    world.store.close()
