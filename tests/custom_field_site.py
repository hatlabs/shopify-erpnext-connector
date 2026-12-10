"""A fake ERPNext Custom Field resource, and its rows as ERPNext lists them."""

import json
from collections.abc import Mapping
from http import HTTPStatus

import httpx

from shopify_erpnext_connector.custom_fields import CUSTOM_FIELDS, FIELD_DEFINITIONS
from shopify_erpnext_connector.erpnext import Document

DOCTYPE_PATH_PREFIX = "/api/resource/"
CUSTOM_FIELD_PATH = DOCTYPE_PATH_PREFIX + "Custom Field"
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

# Frappe's 500 for a read of a column the table lacks, scrubbed.
UNKNOWN_COLUMN_BODY = {
    "exc_type": "OperationalError",
    "_server_messages": json.dumps([json.dumps({"message": "Unknown column"})]),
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
    inserts new ones unless told to refuse. A doctype's own resource answers
    a read of its stored fields, and fails for a field in `without_column`.

    A refusal is a response or a transport error to raise; for a field in
    `commit_refused` the row is stored before the refusal, as when ERPNext
    commits and then answers 5xx or its answer is lost. A field in
    `without_column` has its row but not yet its column, as while ERPNext
    alters the table after committing the row."""

    def __init__(
        self,
        rows: list[Document] | None = None,
        refuse: Mapping[tuple[str, str], httpx.Response | httpx.TransportError]
        | None = None,
        commit_refused: frozenset[tuple[str, str]] = frozenset(),
        without_column: frozenset[tuple[str, str]] = frozenset(),
    ) -> None:
        self.rows = rows or []
        self.refuse = refuse or {}
        self.commit_refused = commit_refused
        self.without_column = without_column
        self.requests: list[httpx.Request] = []
        self.lists: list[httpx.Request] = []
        self.reads: list[httpx.Request] = []
        self.inserts: list[Document] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path != CUSTOM_FIELD_PATH:
            return self._read(request)
        if request.method == "GET":
            self.lists.append(request)
            return httpx.Response(200, json={"data": self._listed(request)})
        body = json.loads(request.content)
        self.inserts.append(body)
        field = (body["dt"], body["fieldname"])
        refusal = self.refuse.get(field)
        if refusal is None or field in self.commit_refused:
            doc = {"name": f"{body['dt']}-{body['fieldname']}", **body}
            self.rows.append(doc)
            if refusal is None:
                return httpx.Response(200, json={"data": doc})
        if isinstance(refusal, httpx.TransportError):
            raise refusal
        return refusal

    def _read(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        self.reads.append(request)
        doctype = request.url.path.removeprefix(DOCTYPE_PATH_PREFIX)
        stored = {(row["dt"], row["fieldname"]) for row in self.rows}
        for field in json.loads(request.url.params["fields"]):
            column = (doctype, field)
            if column not in stored or column in self.without_column:
                return httpx.Response(
                    HTTPStatus.INTERNAL_SERVER_ERROR, json=UNKNOWN_COLUMN_BODY
                )
        return httpx.Response(200, json={"data": []})

    def _listed(self, request: httpx.Request) -> list[Document]:
        fields = json.loads(request.url.params["fields"])
        filters = json.loads(request.url.params["filters"])
        rows = self.rows
        for name, operator, value in filters:
            assert operator in ("in", "=")
            values = value if operator == "in" else [value]
            rows = [row for row in rows if row[name] in values]
        return [{key: row[key] for key in fields} for row in rows]
