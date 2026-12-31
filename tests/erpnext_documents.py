"""ERPNext's documents for order booking, as a mock transport handler.

Documents are kept per doctype. Inserts and submits compute what booking
reads back, as ERPNext would for the connector's bodies: Sales Order and
Sales Invoice totals, an invoice's outstanding amount and status, a Sales
Order's delivered quantities and status after a Delivery Note, and after
its cancellation, by hand or through `frappe.client.cancel`, and a Sales
Order's status after `update_status` closes or reopens it. A Closed Sales
Order reserves nothing and takes no Delivery Note. `update_child_qty_rate`
replaces a submitted Sales Order's rows with those sent, as observed on
staging: a row without a docname is new, an omitted row is deleted, the
totals follow the items while Actual tax rows keep their amounts, and a
Completed order goes back to To Deliver and Bill while a Closed one stays
Closed. A Sales Order row's `billed_amt` follows the submitted invoices
linked to it by `so_detail`, and an invoice billing a row beyond its amount
is refused. A return Sales Invoice
(`is_return`, `return_against`) takes only negative rows, and a row linked
to the original's by `sales_invoice_item` no higher rate and no more units
than are left to return; its `discount_amount` takes the sign of its
amounts. Submitted with `update_outstanding_for_self` off and within the
original's outstanding, it lowers that; otherwise the flag is set and the
return owes its own total. A Payment Entry is refused a positive allocation
to a return. A Sales Order, Sales Invoice or Delivery Note row that leaves
`price_list_rate` unset takes its item's, if the item has one, and a zero
rate gives way to a non-zero price list rate, as ERPNext prices rows; rows
`update_child_qty_rate` adds are not priced. A Work Order's insert and
submit are refused against a Sales Order that is not submitted, is Closed or
On Hold, or has no row of its item, and when the order's submitted Work
Orders for the item would pass the order's quantity, as observed with an
overproduction allowance of 0; its required items come from `boms`, and
`work_order_bins` gives what open Work Orders add to Bins. `make_stock_entry`
answers a Work Order's Manufacture entry without saving it; the entry is
refused, as observed, at `make_stock_entry` and insert while the Work Order's
only other live entry is for its whole quantity, and at submit without a cost
account, against a stopped or closed Work Order, beyond the Work Order's
quantity and for a part in `shortages`. Submitted, it raises the Work Order's
produced quantity. Deleting the newest Stock Entry frees its name for the
next. A Sales Order
list filtered on its rows' items answers one row per line, as
`sales_order_lines` gives them, and a Bin list answers `bins` with what
Work Orders add. Names are
synthetic; customer data comes from the synthetic order fixtures.
"""

import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal
from urllib.parse import unquote

import httpx

from shopify_erpnext_connector.config import Config
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
)

TIME_ZONE = "Europe/Helsinki"
_PREFIXES = {
    "Customer": "CUST",
    "Address": "ADDR",
    "Sales Order": "SO",
    "Sales Invoice": "SI",
    "Payment Entry": "PE",
    "Delivery Note": "DN",
    "Work Order": "WO",
    "Stock Entry": "STE",
}
_SELLING = ("Sales Order", "Sales Invoice")
_PRICED = (*_SELLING, "Delivery Note")
_CENT = Decimal("0.01")
_SUBMITTED = 1
_CANCELLED = 2
_VALIDATION_BODY = {"exc_type": "ValidationError", "_server_messages": "[]"}
# How Frappe answers a stock ledger that would go negative (read from code).
_SHORTFALL_BODY = {"exc_type": "NegativeStockError", "_server_messages": "[]"}
# How Frappe answers a document against a closed Sales Order (observed).
_CLOSED_BODY = {"exc_type": "InvalidStatusError", "_server_messages": "[]"}
# How Frappe answers a return of more units than were billed (observed).
_OVER_RETURN_BODY = {"exc_type": "StockOverReturnError", "_server_messages": "[]"}
# How Frappe answers a Work Order past its Sales Order's quantity (observed).
_OVER_PRODUCTION_BODY = {"exc_type": "OverProductionError", "_server_messages": "[]"}
# A message ERPNext puts ahead of the reason of every refused submit of an
# entry holding a part with a zero valuation rate (observed).
_ZERO_VALUATION = "Allow Zero Valuation Rate"
_CANCEL = "frappe.client.cancel"
_MAKE_STOCK_ENTRY = (
    "erpnext.manufacturing.doctype.work_order.work_order.make_stock_entry"
)
_UPDATE_STATUS = "erpnext.selling.doctype.sales_order.sales_order.update_status"
_UPDATE_ITEMS = "erpnext.controllers.accounts_controller.update_child_qty_rate"
_HAS_PERMISSION = "frappe.client.has_permission"
_GET_CURRENT_USER_ROLES = "frappe.core.doctype.user.user.get_current_user_roles"
_CLOSED = "Closed"
# The statuses of a Sales Order whose lines reserve no stock.
_UNRESERVED = (_CLOSED, "On Hold")
_WORK_ORDER = "Work Order"
_STOCK_ENTRY = "Stock Entry"
# The statuses of a submitted Work Order that plans and reserves nothing.
_FINISHED_WORK_ORDER = ("Stopped", "Completed", _CLOSED)


def fake_erpnext(config: Config, documents: "FakeDocuments") -> ErpNextClient:
    """A client of `documents`, retrying without sleeping."""
    http = httpx.Client(
        base_url=config.erpnext_url, transport=httpx.MockTransport(documents)
    )
    return ErpNextClient.from_config(config, http, sleep=lambda _: None)


@dataclass
class FakeDocuments:
    """`refusals` answers the next inserts of a doctype with 417, `lost`
    answers them 500 without committing, as `lost_items` does with every
    Work Order insert for an Item it holds, `nameless` answers them without
    the stored document's name, and `drops_key` stores them without the key.
    `drift` is added to computed grand totals; `shift` moves an amount from
    computed taxes to the net total. A Delivery Note holding an item in
    `shortages` is refused on submit for too little stock. `refused_keys`
    refuses the next insert carrying each connector key, as `refusals` does.
    `submit_refusals` answers the next submits of a doctype with a plain 417
    ValidationError; `lost_submits` answers them 500 and holds them until
    `commit_late`, as a submit ERPNext commits after the client gave up.
    `delete_answers` answers the next deletes of a draft with its statuses,
    in order, without deleting.
    A cancel is refused for a document that is not submitted and for a
    Delivery Note against a Closed Sales Order; `lost_cancels` commits the
    next cancels of a doctype and answers them 500. A Delivery Note against a
    Closed Sales Order is refused on insert. `update_status` closes a
    submitted Sales Order or reopens it with status Draft; `status_refusals`
    answers its next calls 417 with `status_refusal_type`, `lost_statuses`
    commits them and answers 500. `item_refusals` answers the next
    `update_child_qty_rate` calls 417, `lost_item_updates` commits them and
    answers 500; `item_updates` lists each call's Sales Order and rows.
    `has_permission` answers for an existing document whether `granted`
    holds its doctype and the permission type, and 404 for any other; the
    user's roles are `roles`. `boms` holds each BOM's parts per unit, by BOM
    name; `set_work_order` sets a Work Order's status or produced quantity as
    a person's Manufacture entry, stop or close would, without moving Bins.
    With `moves_stock` a submitted Stock Entry or Delivery Note moves `bins`,
    and a Delivery Note beyond them is refused. `lost_inserts` answers the
    next inserts of a doctype 500 and holds them until `commit_late`.
    `made_entries` lists the Work Order and quantity of each
    `make_stock_entry` call, whose answers `made_changes` updates; with
    `make_fails` such a call answers 503, and with `make_unreachable` it
    fails to connect.
    `before_write`, if set, runs before a write is applied, given its action
    and doctype, as another user's write would.
    With `down` every request answers 503, and lists of the doctypes in
    `failing_lists` do; lists of those in `refused_lists` and single
    documents of those in `refused_docs` answer 403, and lists of
    those in `unreachable_lists` fail to connect. `requests` lists each
    request's method and doctype. `hold`, if set, runs once a request is
    listed and before it is answered, as a slow ERPNext would."""

    docs: dict[str, list[Document]] = field(default_factory=dict)
    items: dict[str, Document] = field(default_factory=dict)
    countries: dict[str, str] = field(
        default_factory=lambda: {
            "de": "Germany",
            "fi": "Finland",
            "se": "Sweden",
            "us": "United States",
        }
    )
    refusals: dict[str, int] = field(default_factory=dict)
    # Connector keys whose next insert is refused.
    refused_keys: set[str] = field(default_factory=set)
    lost: dict[str, int] = field(default_factory=dict)
    lost_items: set[str] = field(default_factory=set)
    nameless: dict[str, int] = field(default_factory=dict)
    drops_key: set[str] = field(default_factory=set)
    drift: Decimal = Decimal(0)
    shift: Decimal = Decimal(0)
    shortages: set[str] = field(default_factory=set)
    submit_refusals: dict[str, int] = field(default_factory=dict)
    lost_submits: dict[str, int] = field(default_factory=dict)
    lost_inserts: dict[str, int] = field(default_factory=dict)
    held_inserts: list[tuple[str, Document]] = field(default_factory=list)
    lost_cancels: dict[str, int] = field(default_factory=dict)
    delete_answers: list[int] = field(default_factory=list)
    status_refusals: int = 0
    status_refusal_type: str = "ValidationError"
    lost_statuses: int = 0
    status_updates: list[tuple[str, str]] = field(default_factory=list)
    item_refusals: int = 0
    lost_item_updates: int = 0
    item_updates: list[tuple[str, list[Document]]] = field(default_factory=list)
    held_submits: list[tuple[str, Document]] = field(default_factory=list)
    set_values: list[Document] = field(default_factory=list)
    writes: list[tuple[str, str]] = field(default_factory=list)
    granted: set[tuple[str, str]] = field(default_factory=set)
    roles: list[str] = field(
        default_factory=lambda: ["Stock User", "Inbox User", "Sales User", "All"]
    )
    boms: dict[str, dict[str, float]] = field(default_factory=dict)
    # Each item's actual quantity in its Bin.
    bins: dict[str, float] = field(default_factory=dict)
    moves_stock: bool = False
    # The Company's `default_operating_cost_account`.
    operating_cost_account: str | None = "Operating Costs - EX"
    made_entries: list[tuple[str, float]] = field(default_factory=list)
    made_changes: Document = field(default_factory=dict)
    make_fails: bool = False
    make_unreachable: bool = False
    before_write: Callable[[str, str], None] | None = None
    down: bool = False
    failing_lists: set[str] = field(default_factory=set)
    refused_lists: set[str] = field(default_factory=set)
    refused_docs: set[str] = field(default_factory=set)
    unreachable_lists: set[str] = field(default_factory=set)
    requests: list[tuple[str, str]] = field(default_factory=list)
    hold: Callable[[], None] | None = None
    # Inserts per doctype, so a name is never reused after a delete.
    inserted: dict[str, int] = field(default_factory=dict)

    def add_item(
        self,
        code: str,
        *,
        is_sales_item: int = 1,
        price_list_rate: float | None = None,
    ) -> None:
        self.items[code] = {
            "name": code,
            "item_code": code,
            "is_sales_item": is_sales_item,
            "disabled": 0,
        }
        if price_list_rate is not None:
            self.items[code]["price_list_rate"] = price_list_rate

    def of(self, doctype: str) -> list[Document]:
        return self.docs.get(doctype, [])

    def submitted(self, doctype: str) -> list[Document]:
        return [d for d in self.of(doctype) if d["docstatus"] == _SUBMITTED]

    def doc(self, doctype: str, name: object) -> Document:
        (found,) = [d for d in self.of(doctype) if d["name"] == name]
        return found

    @staticmethod
    def handles(request: httpx.Request) -> bool:
        path = request.url.path
        if path.startswith("/api/method/"):
            return path.endswith(
                (
                    "get_time_zone",
                    "set_value",
                    _CANCEL,
                    _UPDATE_STATUS,
                    _UPDATE_ITEMS,
                    _MAKE_STOCK_ENTRY,
                )
            )
        doctype = _doctype(path)
        return doctype in _PREFIXES or doctype in ("Country", "Item")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.requests.append((request.method, _doctype(path)))
        if self.hold is not None:
            self.hold()
        if self.down:
            return httpx.Response(503, json={})
        if path.endswith("get_time_zone"):
            return _ok("message", {"time_zone": TIME_ZONE})
        if path.endswith(_HAS_PERMISSION):
            return self._has_permission(request)
        if path.endswith(_GET_CURRENT_USER_ROLES):
            return _ok("message", self.roles)
        if path.endswith("set_value"):
            body = json.loads(request.content)
            self.set_values.append(body)
            self.doc(body["doctype"], body["name"])[body["fieldname"]] = body["value"]
            return _ok("message", {})
        if path.endswith(_CANCEL):
            return self._cancel_method(json.loads(request.content))
        if path.endswith(_UPDATE_STATUS):
            return self._update_status(json.loads(request.content))
        if path.endswith(_UPDATE_ITEMS):
            return self._update_items(json.loads(request.content))
        if path.endswith(_MAKE_STOCK_ENTRY):
            if self.make_fails:
                return httpx.Response(503, json={})
            if self.make_unreachable:
                raise httpx.ConnectError("connection refused", request=request)
            return self._make_stock_entry(json.loads(request.content))
        doctype = _doctype(path)
        name = _name(path)
        if request.method == "GET" and name is None:
            if doctype in self.failing_lists:
                return httpx.Response(503, json={})
            if doctype in self.refused_lists:
                return httpx.Response(403, json={"exc_type": "PermissionError"})
            if doctype in self.unreachable_lists:
                raise httpx.ConnectError("connection refused", request=request)
            return _ok("data", self._list(doctype, request))
        if request.method == "GET":
            if doctype in self.refused_docs:
                return httpx.Response(403, json={"exc_type": "PermissionError"})
            return _ok("data", self.doc(doctype, name))
        if request.method == "POST":
            return self._insert(doctype, json.loads(request.content))
        if request.method == "DELETE":
            return self._delete(doctype, name)
        assert request.method == "PUT"
        return self._update(doctype, name, json.loads(request.content))

    def _has_permission(self, request: httpx.Request) -> httpx.Response:
        params = request.url.params
        doctype = params["doctype"]
        if not any(d["name"] == params["docname"] for d in self.of(doctype)):
            return httpx.Response(404, json={"exc_type": "DoesNotExistError"})
        granted = (doctype, params["perm_type"]) in self.granted
        return _ok("message", {"has_permission": granted})

    def _list(self, doctype: str, request: httpx.Request) -> list[Document]:
        fields: list[str] = json.loads(request.url.params["fields"])
        filters: list[list[object]] = json.loads(request.url.params["filters"])
        if doctype == "Sales Order" and any(len(f) == 4 for f in filters):
            ((_, _, _, codes),) = [f for f in filters if len(f) == 4]
            assert isinstance(codes, list)
            columns = [_column(f) for f in fields]
            return [
                {c: r.get(c) for c in columns}
                for r in self.sales_order_lines()
                if r["item_code"] in codes
            ]
        if doctype == "Bin":
            return self._bins(filters)
        if doctype == "Country":
            rows = [{"name": n, "code": c} for c, n in self.countries.items()]
        elif doctype == "Item":
            rows = list(self.items.values())
        else:
            rows = self.of(doctype)
        found = [_parent(r) for r in rows if all(_matches(r, f) for f in filters)]
        if fields == ["*"]:
            return found
        return [{f: r.get(f) for f in fields} for r in found]

    def _bins(self, filters: list[list[object]]) -> list[Document]:
        ((_, _, codes),) = [f for f in filters if f[0] == "item_code"]
        assert isinstance(codes, list)
        producing = self.work_order_bins()
        return [
            {
                "item_code": code,
                "actual_qty": self.bins.get(str(code), 0.0),
                "reserved_qty": 0.0,
                "reserved_qty_for_production": 0.0,
                "planned_qty": 0.0,
                **producing.get(str(code), {}),
            }
            for code in codes
            if code in self.bins or code in producing
        ]

    def _insert(self, doctype: str, body: Document) -> httpx.Response:
        self.writes.append(("insert", doctype))
        if self.before_write is not None:
            self.before_write("insert", doctype)
        if self.refusals.get(doctype):
            self.refusals[doctype] -= 1
            return httpx.Response(417, json=_VALIDATION_BODY)
        if body.get(CONNECTOR_KEY_FIELD) in self.refused_keys:
            self.refused_keys.discard(str(body[CONNECTOR_KEY_FIELD]))
            return httpx.Response(417, json=_VALIDATION_BODY)
        if self.lost.get(doctype):
            self.lost[doctype] -= 1
            return httpx.Response(500, json={})
        if self.lost_inserts.get(doctype):
            self.lost_inserts[doctype] -= 1
            self.held_inserts.append((doctype, body))
            return httpx.Response(500, json={})
        if doctype == "Work Order" and body.get("production_item") in self.lost_items:
            return httpx.Response(500, json={})
        if doctype == "Delivery Note" and any(
            self.doc("Sales Order", row["against_sales_order"])["status"] == _CLOSED
            for row in _rows(body)
        ):
            return httpx.Response(417, json=_CLOSED_BODY)
        if doctype in _PRICED:
            self._price(body)
        refused = self._refused(doctype, body)
        if refused is not None:
            return refused
        docs = self.docs.setdefault(doctype, [])
        key = body.get(CONNECTOR_KEY_FIELD)
        if any(d.get(CONNECTOR_KEY_FIELD) == key for d in docs):
            return httpx.Response(417, json={"exc_type": "UniqueValidationError"})
        self.inserted[doctype] = self.inserted.get(doctype, 0) + 1
        doc = {**body, "name": f"{_PREFIXES[doctype]}-{self.inserted[doctype]:04d}"}
        # Later inserts are newer, as ERPNext's creation times are.
        doc["creation"] = f"2026-11-12 09:00:00.{len(self.requests):06}"
        if doctype in self.drops_key:
            del doc[CONNECTOR_KEY_FIELD]
        if doctype in _SELLING:
            self._compute(doc)
        if doctype == _WORK_ORDER:
            parts = self.boms[str(doc["bom_no"])]
            qty = _float(doc["qty"])
            doc |= {"status": "Draft", "produced_qty": 0}
            doc["required_items"] = [
                {"item_code": code, "required_qty": per_unit * qty}
                for code, per_unit in parts.items()
            ]
        docs.append(doc)
        if self.nameless.get(doctype):
            self.nameless[doctype] -= 1
            return _ok("data", {k: v for k, v in doc.items() if k != "name"})
        return _ok("data", doc)

    def _price(self, body: Document) -> None:
        """ERPNext's pricing of `body`'s rows: `set_missing_item_details`
        fills an unset `price_list_rate`, and `calculate_item_rate` replaces
        a zero rate unless the price list rate is zero."""
        for row in _rows(body):
            price = self.items.get(str(row["item_code"]), {}).get("price_list_rate")
            if row.get("price_list_rate") is None and price is not None:
                row["price_list_rate"] = price
            if not row["rate"] and row.get("price_list_rate"):
                row["rate"] = row["price_list_rate"]

    def _refused(self, doctype: str, body: Document) -> httpx.Response | None:
        """ERPNext's refusal of a return's rows or a refund's allocation."""
        if doctype == "Sales Invoice" and body.get("is_return"):
            original = self.doc("Sales Invoice", body["return_against"])
            for row in _rows(body):
                if _float(row["qty"]) >= 0:
                    return httpx.Response(417, json=_VALIDATION_BODY)
                linked = row.get("sales_invoice_item")
                if linked is None:
                    continue
                (billed,) = [r for r in _rows(original) if r["name"] == linked]
                if _float(row["rate"]) > _float(billed["rate"]):
                    return httpx.Response(417, json=_VALIDATION_BODY)
                left = _float(billed["qty"]) - self._returned(linked)
                if -_float(row["qty"]) > left:
                    return httpx.Response(417, json=_OVER_RETURN_BODY)
        if doctype == "Sales Invoice" and not body.get("is_return"):
            for row in _rows(body):
                if row.get("so_detail") is None:
                    continue
                order = self.doc("Sales Order", row["sales_order"])
                (line,) = [r for r in _rows(order) if r["name"] == row["so_detail"]]
                billed = _float(row["qty"]) * _float(row["rate"])
                if _float(line["billed_amt"]) + billed > _float(line["amount"]) + 0.005:
                    return httpx.Response(417, json=_VALIDATION_BODY)
        if doctype == _WORK_ORDER:
            return self._work_order_refusal(body)
        if doctype == _STOCK_ENTRY:
            return self._duplicate_entry(body["work_order"], body.get("name"))
        if doctype == "Payment Entry":
            for reference in _references(body):
                invoice = self.doc("Sales Invoice", reference["reference_name"])
                if (
                    invoice.get("is_return")
                    and _float(reference["allocated_amount"]) > 0
                ):
                    return httpx.Response(417, json=_VALIDATION_BODY)
        return None

    def _work_order_refusal(self, work_order: Document) -> httpx.Response | None:
        """ERPNext's Sales Order checks in a Work Order's `validate`, run on
        insert and on submit; drafts do not count towards the cap."""
        orders = [
            d
            for d in self.submitted("Sales Order")
            if d["name"] == work_order["sales_order"]
        ]
        if not orders:
            return httpx.Response(417, json=_VALIDATION_BODY)
        (order,) = orders
        if order["status"] in _UNRESERVED:
            return httpx.Response(417, json=_CLOSED_BODY)
        item = work_order["production_item"]
        line = work_order.get("sales_order_item")
        rows = [
            r
            for r in _rows(order)
            if r["item_code"] == item and line in (None, "", r["name"])
        ]
        if not rows:
            return httpx.Response(417, json=_VALIDATION_BODY)
        ordered = sum(_float(r["qty"]) for r in _rows(order) if r["item_code"] == item)
        counted = sum(
            _float(w["produced_qty"])
            if w["status"] == _CLOSED
            else max(_float(w["qty"]), _float(w["produced_qty"]))
            for w in self.submitted(_WORK_ORDER)
            if w["sales_order"] == order["name"]
            and w["production_item"] == item
            and w.get("name") != work_order.get("name")
        )
        if counted + _float(work_order["qty"]) > ordered:
            return httpx.Response(417, json=_OVER_PRODUCTION_BODY)
        return None

    def _make_stock_entry(self, body: Document) -> httpx.Response:
        name, qty = str(body["work_order_id"]), _float(body["qty"])
        assert body["purpose"] == "Manufacture"
        self.made_entries.append((name, qty))
        refused = self._duplicate_entry(name, None)
        if refused is not None:
            return refused
        work_order = self.doc(_WORK_ORDER, name)
        return _ok("message", self.stock_entry(work_order, qty) | self.made_changes)

    def stock_entry(self, work_order: Document, qty: float) -> Document:
        """The Manufacture entry `make_stock_entry` answers for `qty`."""
        parts: list[Document] = [
            {
                "item_code": row["item_code"],
                "qty": _float(row["required_qty"]) / _float(work_order["qty"]) * qty,
                "s_warehouse": work_order.get("source_warehouse"),
                "t_warehouse": None,
                "is_finished_item": 0,
            }
            for row in _required(work_order)
        ]
        finished: Document = {
            "item_code": work_order["production_item"],
            "qty": qty,
            "s_warehouse": None,
            "t_warehouse": work_order["fg_warehouse"],
            "is_finished_item": 1,
        }
        return {
            "doctype": _STOCK_ENTRY,
            "docstatus": 0,
            "purpose": "Manufacture",
            "work_order": work_order["name"],
            "fg_completed_qty": qty,
            "items": [*parts, finished],
            "additional_costs": [
                {
                    "description": "Operating Cost as per Work Order / BOM",
                    "amount": 5.0 * qty,
                    "expense_account": self.operating_cost_account,
                }
            ],
        }

    def book_by_hand(
        self, work_order: object, qty: float = 1, *, submit: bool = True
    ) -> Document:
        """A person's Manufacture entry for the Work Order, a draft without
        `submit`. Fails where ERPNext would refuse it beside another entry."""
        assert self._duplicate_entry(work_order, None) is None
        entry = self.stock_entry(self.doc(_WORK_ORDER, work_order), qty)
        self.inserted[_STOCK_ENTRY] = self.inserted.get(_STOCK_ENTRY, 0) + 1
        entry["name"] = f"STE-{self.inserted[_STOCK_ENTRY]:04d}"
        self.docs.setdefault(_STOCK_ENTRY, []).append(entry)
        if submit:
            assert self._stock_entry_refusal(entry) is None
            entry["docstatus"] = _SUBMITTED
            self._submit(_STOCK_ENTRY, entry)
        return entry

    def _duplicate_entry(
        self, work_order: object, own_name: object
    ) -> httpx.Response | None:
        """`check_duplicate_entry_for_work_order`: one other live entry for
        the whole quantity refuses this one; two or more others go unseen."""
        others = [
            e
            for e in self.of(_STOCK_ENTRY)
            if e["work_order"] == work_order
            and e["docstatus"] != _CANCELLED
            and e["name"] != own_name
        ]
        if len(others) != 1:
            return None
        (other,) = others
        whole = _float(self.doc(_WORK_ORDER, work_order)["qty"])
        if _float(other["fg_completed_qty"]) < whole:
            return None
        return _entry_refusal(
            "DuplicateEntryForWorkOrderError",
            f"Stock Entries already created for Work Order {work_order}:"
            f" {other['name']}",
        )

    def _stock_entry_refusal(self, entry: Document) -> httpx.Response | None:
        """What refuses a Manufacture entry's submit."""
        duplicate = self._duplicate_entry(entry["work_order"], entry["name"])
        if duplicate is not None:
            return duplicate
        costs = entry["additional_costs"]
        assert isinstance(costs, list)
        if not all(row["expense_account"] for row in costs):
            return _entry_refusal("ValidationError", "Account is required")
        work_order = self.doc(_WORK_ORDER, entry["work_order"])
        name, status = work_order["name"], str(work_order["status"])
        if status in ("Stopped", _CLOSED):
            return _entry_refusal(
                "ValidationError",
                f"Transaction not allowed against {status.lower()} Work Order {name}",
            )
        made = _float(work_order["produced_qty"]) + _float(entry["fg_completed_qty"])
        if made > _float(work_order["qty"]):
            return _entry_refusal(
                "StockOverProductionError",
                f"Manufactured Qty (including Process Loss) ({made}) cannot be"
                f" greater than planned quantity ({work_order['qty']}) in Work"
                f" Order {name}",
            )
        for row in _rows(entry):
            if row["s_warehouse"] and row["item_code"] in self.shortages:
                return _entry_refusal(
                    "NegativeStockError",
                    f"{row['qty']} units of Item {row['item_code']} needed in"
                    f" Warehouse {row['s_warehouse']} to complete this transaction.",
                )
        return None

    def _manufacture(self, entry: Document, sign: int = 1) -> None:
        """A submitted, or with `sign` -1 cancelled, Manufacture entry's
        effect on its Work Order and, with `moves_stock`, on Bins."""
        work_order = self.doc(_WORK_ORDER, entry["work_order"])
        made = _float(work_order["produced_qty"])
        made += sign * _float(entry["fg_completed_qty"])
        work_order["produced_qty"] = made
        whole = made >= _float(work_order["qty"])
        work_order["status"] = (
            "Completed" if whole else "In Process" if made else "Not Started"
        )
        for row in _rows(entry):
            self._move(row, -sign if row["s_warehouse"] else sign)

    def _move(self, row: Document, sign: int) -> None:
        if self.moves_stock:
            code = str(row["item_code"])
            self.bins[code] = self.bins.get(code, 0.0) + sign * _float(row["qty"])

    def _beyond_stock(self, note: Document) -> bool:
        needed: dict[str, float] = {}
        for row in _rows(note):
            code = str(row["item_code"])
            needed[code] = needed.get(code, 0.0) + _float(row["qty"])
        return self.moves_stock and any(
            qty > self.bins.get(code, 0.0) for code, qty in needed.items()
        )

    def set_work_order(
        self, name: object, *, status: str | None = None, produced: float | None = None
    ) -> None:
        """Set a submitted Work Order's status or produced quantity by hand."""
        doc = self.doc(_WORK_ORDER, name)
        assert doc["docstatus"] == _SUBMITTED
        if produced is not None:
            doc["produced_qty"] = produced
        if status is not None:
            doc["status"] = status

    def work_order_bins(self) -> dict[str, dict[str, float]]:
        """What open Work Orders add to their items' Bins: a production
        item's planned quantity is its qty less what it produced, and with
        `skip_transfer` a part's reservation is what is required less what
        the output consumed (read from code)."""
        bins: dict[str, dict[str, float]] = {}

        def add(code: object, field: str, value: float) -> None:
            row = bins.setdefault(
                str(code), {"planned_qty": 0.0, "reserved_qty_for_production": 0.0}
            )
            row[field] += value

        for doc in self.submitted(_WORK_ORDER):
            if doc["status"] in _FINISHED_WORK_ORDER:
                continue
            qty, produced = _float(doc["qty"]), _float(doc["produced_qty"])
            add(doc["production_item"], "planned_qty", qty - produced)
            for row in _required(doc):
                per_unit = _float(row["required_qty"]) / qty
                add(
                    row["item_code"],
                    "reserved_qty_for_production",
                    per_unit * (qty - produced),
                )
        return bins

    def _returned(self, row_name: object) -> float:
        """The units of an invoice row submitted returns have taken back."""
        return -sum(
            _float(row["qty"])
            for doc in self.submitted("Sales Invoice")
            if doc.get("is_return")
            for row in _rows(doc)
            if row.get("sales_invoice_item") == row_name
        )

    def _compute(self, doc: Document) -> None:
        items = doc["items"]
        taxes = doc.get("taxes", [])
        assert isinstance(items, list) and isinstance(taxes, list)
        net = Decimal(0)
        for index, row in enumerate(items, start=1):
            amount = (Decimal(str(row["qty"])) * Decimal(str(row["rate"]))).quantize(
                _CENT
            )
            row |= {"name": f"{doc['name']}-I{index}", "idx": index}
            row["amount"] = float(amount)
            net += amount
        charged = sum((Decimal(str(t["tax_amount"])) for t in taxes), Decimal(0))
        doc["net_total"] = float(net + self.shift)
        doc["total_taxes_and_charges"] = float(charged - self.shift)
        discount = Decimal(str(doc.get("discount_amount") or 0))
        doc["grand_total"] = float(net + charged - discount + self.drift)

    def _delete(self, doctype: str, name: object) -> httpx.Response:
        self.writes.append(("delete", doctype))
        if self.before_write is not None:
            self.before_write("delete", doctype)
        doc = self.doc(doctype, name)
        if doc["docstatus"] != 0:
            return httpx.Response(417, json=_VALIDATION_BODY)
        if self.delete_answers:
            status = self.delete_answers.pop(0)
            body = _VALIDATION_BODY if status < 500 else {}
            return httpx.Response(status, json=body)
        self.docs[doctype].remove(doc)
        if doctype == _STOCK_ENTRY and name == f"STE-{self.inserted[doctype]:04d}":
            self.inserted[doctype] -= 1
        return httpx.Response(202, json={"message": "ok"})

    def _update(self, doctype: str, name: object, update: Document) -> httpx.Response:
        self.writes.append(("submit", doctype))
        if self.before_write is not None:
            self.before_write("submit", doctype)
        doc = self.doc(doctype, name)
        if (
            doctype == "Delivery Note"
            and update.get("docstatus") == _SUBMITTED
            and (
                any(row["item_code"] in self.shortages for row in _rows(doc))
                or self._beyond_stock(doc)
            )
        ):
            return httpx.Response(417, json=_SHORTFALL_BODY)
        if update.get("docstatus") == _SUBMITTED and doctype == _WORK_ORDER:
            refused = self._work_order_refusal(doc)
            if refused is not None:
                return refused
        if update.get("docstatus") == _SUBMITTED and doctype == _STOCK_ENTRY:
            refused = self._stock_entry_refusal(doc)
            if refused is not None:
                return refused
        if update.get("docstatus") == _SUBMITTED:
            if self.submit_refusals.get(doctype):
                self.submit_refusals[doctype] -= 1
                return httpx.Response(417, json=_VALIDATION_BODY)
            if self.lost_submits.get(doctype):
                self.lost_submits[doctype] -= 1
                self.held_submits.append((doctype, doc))
                return httpx.Response(500, json={})
        posted = doc["docstatus"] == _SUBMITTED
        doc.update(update)
        if update.get("docstatus") == _SUBMITTED and not posted:
            self._submit(doctype, doc)
        return _ok("data", doc)

    def commit_late_submits(self, doctype: str) -> None:
        """Commit only the submits of `doctype` that `lost_submits` answered
        500."""
        held = [doc for of, doc in self.held_submits if of == doctype]
        self.held_submits = [h for h in self.held_submits if h[0] != doctype]
        for doc in held:
            doc["docstatus"] = _SUBMITTED
            self._submit(doctype, doc)

    def commit_late(self) -> None:
        """Commit the inserts `lost_inserts` and the submits `lost_submits`
        answered 500."""
        inserts, self.held_inserts = self.held_inserts, []
        for doctype, body in inserts:
            self._insert(doctype, body)
        for doctype, doc in self.held_submits:
            doc["docstatus"] = _SUBMITTED
            self._submit(doctype, doc)
        self.held_submits.clear()

    def cancel(self, doctype: str, name: object) -> None:
        """Cancel a submitted document by hand, as the operator would."""
        doc = self.doc(doctype, name)
        assert doc["docstatus"] == _SUBMITTED
        self._cancel(doctype, doc)

    def _cancel_method(self, body: Document) -> httpx.Response:
        doctype = str(body["doctype"])
        self.writes.append(("cancel", doctype))
        doc = self.doc(doctype, body["name"])
        if doc["docstatus"] != _SUBMITTED:
            return httpx.Response(417, json=_VALIDATION_BODY)
        if doctype == "Delivery Note" and any(
            self.doc("Sales Order", row["against_sales_order"])["status"] == _CLOSED
            for row in _rows(doc)
        ):
            return httpx.Response(417, json=_CLOSED_BODY)
        self._cancel(doctype, doc)
        if self.lost_cancels.get(doctype):
            self.lost_cancels[doctype] -= 1
            return httpx.Response(500, json={})
        return _ok("message", doc)

    def _update_status(self, body: Document) -> httpx.Response:
        """Close, or with Draft reopen, a submitted Sales Order, as
        `update_status` does: closing again changes nothing."""
        self.writes.append(("update_status", "Sales Order"))
        name, status = str(body["name"]), str(body["status"])
        if self.status_refusals:
            self.status_refusals -= 1
            refusal = {"exc_type": self.status_refusal_type, "_server_messages": "[]"}
            return httpx.Response(417, json=refusal)
        order = self.doc("Sales Order", name)
        if order["docstatus"] != _SUBMITTED:
            return httpx.Response(417, json=_VALIDATION_BODY)
        self.status_updates.append((name, status))
        if status == _CLOSED:
            order["status"] = _CLOSED
        else:
            assert status == "Draft"
            order["status"] = _delivery_status(order)
        if self.lost_statuses:
            self.lost_statuses -= 1
            return httpx.Response(500, json={})
        return _ok("message", None)

    def _update_items(self, body: Document) -> httpx.Response:
        """Replace a submitted Sales Order's rows with `trans_items`, as
        observed: Actual tax rows keep their amounts, a Completed order goes
        back to To Deliver and Bill, a Closed one stays Closed. Refused for
        a row below what is delivered or billed, as ERPNext refuses it."""
        self.writes.append(("update_child_qty_rate", "Sales Order"))
        assert body["parent_doctype"] == "Sales Order"
        assert body["child_docname"] == "items"
        name = str(body["parent_doctype_name"])
        sent = json.loads(str(body["trans_items"]))
        assert isinstance(sent, list)
        self.item_updates.append((name, sent))
        if self.item_refusals:
            self.item_refusals -= 1
            return httpx.Response(417, json=_VALIDATION_BODY)
        order = self.doc("Sales Order", name)
        if order["docstatus"] != _SUBMITTED:
            return httpx.Response(417, json=_VALIDATION_BODY)
        existing = {row["name"]: row for row in _rows(order)}
        kept = {item["docname"] for item in sent if item.get("docname")}
        for row_name, row in existing.items():
            if row_name not in kept and (
                _float(row["delivered_qty"]) or _float(row["billed_amt"])
            ):
                return httpx.Response(417, json=_VALIDATION_BODY)
        rows: list[Document] = []
        added = len(existing)
        for item in sent:
            if item.get("docname"):
                row = dict(existing[item["docname"]])
            else:
                added += 1
                row = {
                    "name": f"{name}-I{added}",
                    "item_code": item["item_code"],
                    "warehouse": order["set_warehouse"],
                    "delivery_date": item["delivery_date"],
                    "delivered_qty": 0,
                    "billed_amt": 0,
                }
            row["qty"] = _float(item["qty"])
            row["rate"] = _float(item["rate"])
            amount = (Decimal(str(row["qty"])) * Decimal(str(row["rate"]))).quantize(
                _CENT
            )
            if row["qty"] < _float(row["delivered_qty"]) or float(amount) < _float(
                row["billed_amt"]
            ):
                return httpx.Response(417, json=_VALIDATION_BODY)
            row["amount"] = float(amount)
            rows.append(row)
        for index, row in enumerate(rows, start=1):
            row["idx"] = index
        order["items"] = rows
        taxes = order.get("taxes", [])
        assert isinstance(taxes, list)
        net = sum((Decimal(str(r["amount"])) for r in rows), Decimal(0))
        charged = sum((Decimal(str(t["tax_amount"])) for t in taxes), Decimal(0))
        order["net_total"] = float(net)
        order["total_taxes_and_charges"] = float(charged)
        order["grand_total"] = float(net + charged)
        if order["status"] != _CLOSED:
            order["status"] = _delivery_status(order)
        _progress(order)
        if self.lost_item_updates:
            self.lost_item_updates -= 1
            return httpx.Response(500, json={})
        return _ok("message", None)

    def _cancel(self, doctype: str, doc: Document) -> None:
        doc["docstatus"] = _CANCELLED
        if doctype == _WORK_ORDER:
            doc["status"] = "Cancelled"
        if doctype == "Delivery Note":
            self._deliver(doc, sign=-1)
        if doctype == _STOCK_ENTRY:
            self._manufacture(doc, sign=-1)

    def _submit(self, doctype: str, doc: Document) -> None:
        if doctype == "Sales Order":
            for row in _rows(doc):
                row["delivered_qty"] = 0
                row["billed_amt"] = 0
            doc["status"] = "To Deliver and Bill"
            _progress(doc)
        if doctype == "Delivery Note":
            self._deliver(doc)
        if doctype == "Sales Invoice" and doc.get("is_return"):
            self._credit(doc)
        elif doctype == "Sales Invoice":
            doc["outstanding_amount"] = doc["grand_total"]
            # Observed: a zero-total invoice is Paid at once.
            doc["status"] = "Paid" if doc["grand_total"] == 0 else "Unpaid"
            self._bill(doc)
        if doctype == "Payment Entry":
            self._settle(doc)
        if doctype == _WORK_ORDER:
            doc["status"] = "Not Started"
        if doctype == _STOCK_ENTRY:
            self._manufacture(doc)

    def _credit(self, credit_note: Document) -> None:
        """Lower the original's outstanding by the return, or, with
        `update_outstanding_for_self` set or a return above the original's
        outstanding, leave the return owing its own total."""
        original = self.doc("Sales Invoice", credit_note["return_against"])
        total = Decimal(str(credit_note["grand_total"]))
        outstanding = Decimal(str(original["outstanding_amount"]))
        for_self = credit_note.get("update_outstanding_for_self", 1)
        if not for_self and outstanding + total >= 0:
            left = outstanding + total
            original["outstanding_amount"] = float(left)
            # Not observed for an outstanding brought to 0.
            original["status"] = "Partly Paid" if left else "Credit Note Issued"
            credit_note["outstanding_amount"] = 0
        else:
            credit_note["update_outstanding_for_self"] = 1
            credit_note["outstanding_amount"] = float(total)
        credit_note["status"] = "Return"

    def _bill(self, invoice: Document) -> None:
        for row in _rows(invoice):
            if row.get("so_detail") is None:
                continue
            order = self.doc("Sales Order", row["sales_order"])
            (line,) = [r for r in _rows(order) if r["name"] == row["so_detail"]]
            line["billed_amt"] = _float(line["billed_amt"]) + _float(row["amount"])
            _progress(order)

    def _deliver(self, note: Document, sign: int = 1) -> None:
        for row in _rows(note):
            order = self.doc("Sales Order", row["against_sales_order"])
            (line,) = [r for r in _rows(order) if r["name"] == row["so_detail"]]
            delivered = sign * _float(row["qty"])
            line["delivered_qty"] = _float(line["delivered_qty"]) + delivered
            self._move(row, -sign)
            order["status"] = _delivery_status(order)
            _progress(order)

    def _settle(self, payment: Document) -> None:
        for reference in _references(payment):
            invoice = self.doc("Sales Invoice", reference["reference_name"])
            left = Decimal(str(invoice["outstanding_amount"])) - Decimal(
                str(reference["allocated_amount"])
            )
            invoice["outstanding_amount"] = float(left)
            invoice["status"] = "Paid" if left == 0 else "Partly Paid"

    def sales_order_lines(self) -> list[Document]:
        """Submitted Sales Orders' lines, as phase A lists them: those of
        an order Closed or On Hold reserve nothing and are not listed."""
        return [
            {
                "name": order["name"],
                "creation": order.get("creation"),
                "shopify_order_id": order.get("shopify_order_id"),
                "sales_order_item": row["name"],
                "sales_order_item_idx": row["idx"],
                "item_code": row["item_code"],
                "stock_qty": row["qty"],
                "delivered_qty": row["delivered_qty"],
                "conversion_factor": 1,
                "warehouse": row["warehouse"],
                "delivered_by_supplier": 0,
            }
            for order in self.submitted("Sales Order")
            if order["status"] not in _UNRESERVED
            for row in _rows(order)
        ]


def _entry_refusal(exc_type: str, reason: str) -> httpx.Response:
    """A refusal whose first server message is not its reason (observed)."""
    messages = [
        json.dumps({"message": _ZERO_VALUATION}),
        json.dumps({"message": reason}),
    ]
    return httpx.Response(
        417,
        json={
            "exc_type": exc_type,
            "exception": f"erpnext.exceptions.{exc_type}: {reason}",
            "_server_messages": json.dumps(messages),
        },
    )


def _rows(doc: Mapping[str, object]) -> list[Document]:
    rows = doc["items"]
    assert isinstance(rows, list)
    return rows


def _required(work_order: Mapping[str, object]) -> list[Document]:
    rows = work_order["required_items"]
    assert isinstance(rows, list)
    return rows


def _references(payment: Mapping[str, object]) -> list[Document]:
    references = payment["references"]
    assert isinstance(references, list)
    return references


def _delivery_status(order: Document) -> str:
    rows = _rows(order)
    done = all(_float(r["delivered_qty"]) >= _float(r["qty"]) for r in rows)
    return "Completed" if done else "To Deliver and Bill"


def _progress(order: Document) -> None:
    """`per_billed` by amount over the net total, `per_delivered` by
    quantity, as observed."""
    rows = _rows(order)
    net = sum(_float(r["amount"]) for r in rows)
    billed = sum(_float(r["billed_amt"]) for r in rows)
    ordered = sum(_float(r["qty"]) for r in rows)
    delivered = sum(_float(r["delivered_qty"]) for r in rows)
    order["per_billed"] = round(100 * billed / net, 2) if net else 100.0
    order["per_delivered"] = round(100 * delivered / ordered, 2) if ordered else 0.0


def _float(value: object) -> float:
    return float(str(value))


def _matches(row: Mapping[str, object], condition: list[object]) -> bool:
    if len(condition) == 4:
        child, fieldname, operator, value = condition
        assert (child, operator) == ("Dynamic Link", "=")
        links = row.get("links")
        assert isinstance(links, list)
        return any(link.get(fieldname) == value for link in links)
    fieldname, operator, value = condition
    actual = row.get(str(fieldname))
    if operator == "=":
        return actual == value
    if operator == "!=":
        return actual != value
    if operator == "is":
        assert value in ("set", "not set")
        return (actual not in (None, "")) == (value == "set")
    if operator == "like":
        assert isinstance(value, str) and value.endswith("%")
        return isinstance(actual, str) and actual.startswith(value[:-1])
    assert operator in ("in", "not in") and isinstance(value, list)
    return (actual in value) == (operator == "in")


def _column(field: str) -> str:
    """The key Frappe answers a listed field under: its alias, if it has one,
    else its name without the table."""
    return field.rpartition(" as ")[2].rpartition(".")[2]


def _parent(row: Mapping[str, object]) -> Document:
    """A row as Frappe's list API returns it: without child tables."""
    return {k: v for k, v in row.items() if not isinstance(v, list)}


def _doctype(path: str) -> str:
    return unquote(path.removeprefix("/api/resource/")).split("/")[0]


def _name(path: str) -> str | None:
    parts = unquote(path.removeprefix("/api/resource/")).split("/", 1)
    return parts[1] if len(parts) == 2 else None


def _ok(key: str, value: object) -> httpx.Response:
    return httpx.Response(200, json={key: value})
