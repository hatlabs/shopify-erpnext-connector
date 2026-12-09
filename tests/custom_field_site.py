"""A fake ERPNext Custom Field resource, and its rows as ERPNext lists them."""

import json
from collections.abc import Mapping

import httpx

from shopify_erpnext_connector.custom_fields import CUSTOM_FIELDS, FIELD_DEFINITIONS
from shopify_erpnext_connector.erpnext import Document

CUSTOM_FIELD_PATH = "/api/resource/Custom Field"
ALL_FIELDS = [
    (doctype, field) for doctype, fields in CUSTOM_FIELDS.items() for field in fields
]
# Frappe's 417 for a unique index that existing rows violate, scrubbed.
DUPLICATE_BODY = {
    "exc_type": "UniqueValidationError",
    "exception": "frappe.exceptions.UniqueValidationError: duplicate values",
    "_server_messages": json.dumps(
        [json.dumps({"message": "Duplicate values in Connector Key"})]
    ),
}


def stored_row(doctype: str, field: str, **changes: object) -> Document:
    """A Custom Field row as ERPNext lists it, matching the definition."""
    definition = FIELD_DEFINITIONS[field]
    row: Document = {
        "dt": doctype,
        "fieldname": field,
        "fieldtype": definition.fieldtype,
        "unique": int(definition.unique),
        "no_copy": int(definition.no_copy),
        "read_only": int(definition.read_only),
        "permlevel": 0,
    }
    return row | changes


class FakeSite:
    """ERPNext's Custom Field resource: lists the stored rows by filter and
    inserts new ones unless told to refuse."""

    def __init__(
        self,
        rows: list[Document] | None = None,
        refuse: Mapping[tuple[str, str], httpx.Response] | None = None,
    ) -> None:
        self.rows = rows or []
        self.refuse = refuse or {}
        self.requests: list[httpx.Request] = []
        self.lists: list[httpx.Request] = []
        self.inserts: list[Document] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.url.path == CUSTOM_FIELD_PATH
        if request.method == "GET":
            self.lists.append(request)
            return httpx.Response(200, json={"data": self._listed(request)})
        body = json.loads(request.content)
        self.inserts.append(body)
        refusal = self.refuse.get((body["dt"], body["fieldname"]))
        if refusal is not None:
            return refusal
        doc = {"name": f"{body['dt']}-{body['fieldname']}", **body}
        self.rows.append(doc)
        return httpx.Response(200, json={"data": doc})

    def _listed(self, request: httpx.Request) -> list[Document]:
        fields = json.loads(request.url.params["fields"])
        filters = json.loads(request.url.params["filters"])
        rows = self.rows
        for name, operator, value in filters:
            assert operator == "in"
            rows = [row for row in rows if row[name] in value]
        return [{key: row[key] for key in fields} for row in rows]
