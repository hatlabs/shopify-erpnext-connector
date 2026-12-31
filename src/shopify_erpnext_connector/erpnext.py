"""ERPNext REST client: resource lists, single documents, whitelisted methods
and documents written at most once by connector key.

Reads are retried on network errors and 5xx up to a bound. Writes are retried
only when the connection was never made: ERPNext can commit a write before
answering 500, or still be processing it when the client gives up. After such
an unknown outcome a keyed insert or submit is looked up once by key; if the
lookup does not show it done, it raises `ErpNextOutcomeUnknownError` and the
write is left to a later call, which looks the key up before writing.
A keyed write refused with 417 gets the same lookup: the unique index on the
key refuses a write that lost the race to such a late commit.
Logs and errors carry method, host, path and status only: no headers, query
strings or bodies; Frappe's error texts travel in `ErpNextHTTPError.detail`.
Redirects are never followed, whatever the injected client's policy: a 3xx
raises its status.
"""

import json
import logging
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from urllib.parse import quote

import httpx

from shopify_erpnext_connector.config import Config, Secret
from shopify_erpnext_connector.pinning import describe, require_pinned
from shopify_erpnext_connector.retry import MAX_ATTEMPTS, backoff_seconds

UNLIMITED = 0  # Frappe's limit_page_length for "every row"; its default is 20

# The custom field that marks a document as the connector's, and which one.
CONNECTOR_KEY_FIELD = "connector_key"
# Frappe's docstatus values.
_DRAFT = 0
_SUBMITTED = 1
_CANCELLED = 2

# Answers with the doctype's metadata, then its child tables', in `docs`.
_GET_DOCTYPE = "frappe.desk.form.load.getdoctype"
_UPDATE_SALES_ORDER_STATUS = (
    "erpnext.selling.doctype.sales_order.sales_order.update_status"
)
# Desk's Update Items on a submitted Sales Order; needs write permission on
# it, and create permission for a new row (read from code).
_UPDATE_CHILD_QTY_RATE = "erpnext.controllers.accounts_controller.update_child_qty_rate"
# Answers with the site's time zone; open to any user (read from code).
_GET_TIME_ZONE = "frappe.client.get_time_zone"
_CANCEL = "frappe.client.cancel"
# Both need only a logged-in user; `has_permission` answers 404 for a
# document that does not exist (observed).
_HAS_PERMISSION = "frappe.client.has_permission"
_GET_CURRENT_USER_ROLES = "frappe.core.doctype.user.user.get_current_user_roles"

_log = logging.getLogger(__name__)

FilterValue = str | int | float | list[str]
# A child table's filter names the child doctype first.
Filter = tuple[str, str, FilterValue] | tuple[str, str, str, FilterValue]
Document = dict[str, object]

# Raised before the request reached the server, so resending cannot duplicate it.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout)


class ErpNextError(Exception):
    """An ERPNext request failed or returned something unexpected."""


class ErpNextTransportError(ErpNextError):
    """The request failed on the network, after any retries."""


@dataclass(frozen=True)
class FrappeErrorDetail:
    """Frappe's own error texts from an error body, as sent.

    They can name customers, so they never go into an exception's text or a
    log line; `repr` shows only the exception type.
    """

    exc_type: str | None
    exception: str | None = field(default=None, repr=False)
    exc: str | None = field(default=None, repr=False)
    server_messages: str | None = field(default=None, repr=False)


class ErpNextHTTPError(ErpNextError):
    """ERPNext answered with an error status, after any retries."""

    def __init__(
        self, message: str, status: int, detail: FrappeErrorDetail | None = None
    ) -> None:
        super().__init__(message)
        self.status = status
        self.detail = detail


class ErpNextPermissionError(ErpNextHTTPError):
    """403: the API user lacks permission."""


class ErpNextNotFoundError(ErpNextHTTPError):
    """404: no such document or method."""


class ErpNextValidationError(ErpNextHTTPError):
    """417: Frappe refused the request's data."""


class ErpNextOutcomeUnknownError(ErpNextError):
    """A keyed write's outcome is unknown and a lookup did not show it done.

    ERPNext may still commit it, so it is not sent again in the same call: a
    later call looks the key up first. The failure is the exception's cause.
    """


class ErpNextKeyNotStoredError(ErpNextError):
    """ERPNext accepted a keyed insert but stored it without the key.

    Stop and alert; never retry: no lookup finds the document, so each
    retry inserts another. ERPNext drops a field the API user's role may not
    write, as when the key field is above permission level 0. `names` holds
    the stored draft's name when ERPNext gave one.
    """

    def __init__(self, doctype: str, names: Sequence[str]) -> None:
        super().__init__(f"{doctype} insert did not store {CONNECTOR_KEY_FIELD}")
        self.doctype = doctype
        self.names = tuple(names)


class ErpNextDuplicateKeyError(ErpNextError):
    """More than one live document carries the same connector key.

    The names stay out of the text: Customer and Address names are personal.
    """

    def __init__(self, doctype: str, names: Sequence[str]) -> None:
        super().__init__(f"{len(names)} live {doctype} documents share a key")
        self.doctype = doctype
        self.names = tuple(names)


class ErpNextKeyCancelledError(ErpNextError):
    """Only cancelled documents carry the connector key, so none is inserted.

    Whether to re-create the document under a new key is the caller's call.
    The names stay out of the text: Customer and Address names are personal.
    """

    def __init__(self, doctype: str, names: Sequence[str]) -> None:
        super().__init__(f"{len(names)} cancelled {doctype} documents hold a key")
        self.doctype = doctype
        self.names = tuple(names)


@dataclass(frozen=True)
class Submitted:
    """The keyed document is submitted: just now or by an earlier attempt."""

    document: Document


@dataclass(frozen=True)
class HeldDraft:
    """The keyed draft failed the caller's totals check and was not submitted."""

    document: Document


# Compares a draft's ERPNext-computed totals with the caller's expected ones.
TotalsCheck = Callable[[Document], bool]


class ErpNextClient:
    def __init__(
        self,
        url: str,
        api_key: Secret,
        api_secret: Secret,
        http: httpx.Client,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        """A client of the ERPNext at `url` as the user the key and secret
        name; every request must go to `url`'s scheme, host and port."""
        self._pinned = httpx.URL(url)
        self._api_key = api_key
        self._api_secret = api_secret
        self._http = http
        self._sleep = sleep

    @classmethod
    def from_config(
        cls,
        config: Config,
        http: httpx.Client,
        *,
        sleep: Callable[[float], None] = time.sleep,
    ) -> "ErpNextClient":
        """A client of the configured ERPNext as the connector's own user."""
        return cls(
            config.erpnext_url,
            config.secrets.erpnext_api_key,
            config.secrets.erpnext_api_secret,
            http,
            sleep=sleep,
        )

    def get_list(
        self,
        doctype: str,
        *,
        fields: Sequence[str],
        filters: Sequence[Filter] = (),
        order_by: str | None = None,
        limit: int = UNLIMITED,
    ) -> list[Document]:
        params = {
            "fields": json.dumps(list(fields)),
            "filters": json.dumps([list(f) for f in filters]),
            "limit_page_length": str(limit),
        }
        if order_by is not None:
            params["order_by"] = order_by
        request = self._build(
            "GET", f"/api/resource/{_segment(doctype)}", params=params
        )
        data = self._send(request, idempotent=True).get("data")
        if not isinstance(data, list) or not all(isinstance(r, dict) for r in data):
            raise _unexpected(request)
        return data

    def get_doc(self, doctype: str, name: str) -> Document:
        request = self._build(
            "GET", f"/api/resource/{_segment(doctype)}/{_segment(name)}"
        )
        data = self._send(request, idempotent=True).get("data")
        if not isinstance(data, dict):
            raise _unexpected(request)
        return data

    def get_meta(self, doctype: str) -> Document:
        """The doctype's metadata as the desk loads it: its `fields` include
        custom fields, with property setters applied.

        Frappe checks no doctype permission here, only that the user is
        logged in.
        """
        request = self._build(
            "GET", f"/api/method/{_GET_DOCTYPE}", params={"doctype": doctype}
        )
        docs = self._send(request, idempotent=True).get("docs")
        if not isinstance(docs, list) or not docs or not isinstance(docs[0], dict):
            raise _unexpected(request)
        return docs[0]

    def system_time_zone(self) -> str:
        """The site's time zone name, in which ERPNext reads document dates."""
        request = self._build("GET", f"/api/method/{_GET_TIME_ZONE}")
        message = self._send(request, idempotent=True).get("message")
        zone = message.get("time_zone") if isinstance(message, dict) else None
        if not isinstance(zone, str) or not zone:
            raise _unexpected(request)
        return zone

    def has_permission(self, doctype: str, name: str, perm_type: str) -> bool:
        """Whether the connector's user has `perm_type` on the document."""
        request = self._build(
            "GET",
            f"/api/method/{_HAS_PERMISSION}",
            params={"doctype": doctype, "docname": name, "perm_type": perm_type},
        )
        message = self._send(request, idempotent=True).get("message")
        granted = message.get("has_permission") if isinstance(message, dict) else None
        if not isinstance(granted, bool):
            raise _unexpected(request)
        return granted

    def current_user_roles(self) -> list[str]:
        """The roles of the connector's user."""
        request = self._build("GET", f"/api/method/{_GET_CURRENT_USER_ROLES}")
        roles = self._send(request, idempotent=True).get("message")
        if not isinstance(roles, list) or not all(isinstance(r, str) for r in roles):
            raise _unexpected(request)
        return roles

    def find_by_key(self, doctype: str, key: str) -> Document | None:
        """The live (draft or submitted) document carrying `key`, if any.

        Cancelled documents are skipped, so None can mean the key is held
        only by cancelled ones; `insert_once` refuses such a key. Returns
        parent fields only, without child tables. Looked up by filter so that
        no document name, which can be personal, is in a URL.
        """
        return _live(self._keyed(doctype, key), doctype)

    def _keyed(self, doctype: str, key: str) -> list[Document]:
        return self.get_list(
            doctype, fields=["*"], filters=[(CONNECTOR_KEY_FIELD, "=", key)]
        )

    def insert_once(self, doctype: str, key: str, body: Document) -> Document:
        """The live document carrying `key`, inserted as a draft if none exists.

        A found document comes back as `find_by_key` gives it, parent fields
        only; a new one as ERPNext answered the insert. The key and draft
        status are set here, over anything in `body`. An insert whose outcome
        is unknown and that a lookup does not find raises
        `ErpNextOutcomeUnknownError` without being sent again.

        Raises `ErpNextKeyCancelledError`, inserting nothing, if only
        cancelled documents carry the key: the unique index would refuse the
        insert. Raises `ErpNextKeyNotStoredError` if the document ERPNext
        returns does not carry the key.
        """
        rows = self._keyed(doctype, key)
        found = _live(rows, doctype)
        if found is not None:
            return found
        if rows:
            raise ErpNextKeyCancelledError(
                doctype, [_name(row, doctype) for row in rows]
            )
        draft = {**body, CONNECTOR_KEY_FIELD: key, "docstatus": _DRAFT}
        request = self._build("POST", f"/api/resource/{_segment(doctype)}", json=draft)
        doc = self._write_once(request, doctype, key, "insert", _is_any)
        if doc.get(CONNECTOR_KEY_FIELD) != key:
            name = doc.get("name")
            raise ErpNextKeyNotStoredError(
                doctype, [name] if isinstance(name, str) else []
            )
        return doc

    def insert_and_submit(
        self, doctype: str, key: str, body: Document, totals_match: TotalsCheck
    ) -> Submitted | HeldDraft:
        """Insert and submit the document for `key`, each at most once.

        A submitted document found by its key is returned as it is. A draft,
        found or just inserted, is submitted only if `totals_match` accepts it;
        otherwise it stays a draft and a later call checks it again. A write
        whose outcome is unknown raises `ErpNextOutcomeUnknownError` unless a
        lookup shows it done.
        """
        doc = self.insert_once(doctype, key, body)
        if _docstatus(doc, doctype) == _SUBMITTED:
            return Submitted(doc)
        if not totals_match(doc):
            return HeldDraft(doc)
        return Submitted(self.submit_draft(doctype, key, _name(doc, doctype)))

    def submit_draft(self, doctype: str, key: str, name: str) -> Document:
        """Submit the draft `name` carrying `key`, as it stands in ERPNext,
        at most once; an unknown outcome is handled as `insert_and_submit`
        does."""
        # Saving a draft with docstatus 1 is Frappe's submit; sending only that
        # field leaves the rest of the draft as ERPNext computed it.
        request = self._build(
            "PUT",
            f"/api/resource/{_segment(doctype)}/{_segment(name)}",
            json={"docstatus": _SUBMITTED},
        )

        def submitted(found: Document) -> bool:
            return (
                _name(found, doctype) == name
                and _docstatus(found, doctype) == _SUBMITTED
            )

        return self._write_once(request, doctype, key, "submit", submitted)

    def _write_once(
        self,
        request: httpx.Request,
        doctype: str,
        key: str,
        action: str,
        done: Callable[[Document], bool],
    ) -> Document:
        """Send a keyed write once; after an unknown outcome or a 417, the
        document a lookup by key finds if `done` accepts it.

        A 417 can be the unique index refusing a write that lost the race to
        an earlier write of the same key, committed after its caller gave up;
        a lookup that does not show the write done raises the 417. After an
        unknown outcome it raises `ErpNextOutcomeUnknownError`, also when the
        lookup fails. Two live documents found for the key raise
        `ErpNextDuplicateKeyError`, the stronger finding.
        """
        try:
            return self._document(request, doctype)
        except ErpNextValidationError:
            found = self._lookup_after_failure(doctype, key, action)
            if found is not None and done(found):
                return found
            raise
        except ErpNextError as error:
            if not may_have_committed(error):
                raise
            found = self._lookup_after_failure(doctype, key, action)
            if found is not None and done(found):
                return found
            _log.warning("%s %s outcome unknown, left to a later call", doctype, action)
            raise ErpNextOutcomeUnknownError(
                f"{doctype} {action} outcome unknown"
            ) from error

    def _lookup_after_failure(
        self, doctype: str, key: str, action: str
    ) -> Document | None:
        """`find_by_key`, or None if the lookup fails: the failed write's own
        error says more."""
        try:
            return self.find_by_key(doctype, key)
        except ErpNextDuplicateKeyError:
            raise
        except ErpNextError as lookup_error:
            _log.warning(
                "%s lookup after a failed %s failed: %s",
                doctype,
                action,
                type(lookup_error).__name__,
            )
            return None

    def close_sales_order(self, name: str) -> None:
        """Close the Sales Order, releasing its undelivered reservations.

        Like any method call, not retried after an unknown outcome; the
        caller re-reads the order's status before trying again.
        """
        self.call_method(_UPDATE_SALES_ORDER_STATUS, {"status": "Closed", "name": name})

    def reopen_sales_order(self, name: str) -> None:
        """Reopen the Closed Sales Order as desk's Re-open does, restoring
        its undelivered reservations.

        Not retried after an unknown outcome; the caller re-reads the order's
        status before trying again.
        """
        self.call_method(_UPDATE_SALES_ORDER_STATUS, {"status": "Draft", "name": name})

    def update_sales_order_items(self, name: str, rows: Sequence[Document]) -> None:
        """Set the submitted Sales Order's rows to `rows`, as desk's Update
        Items does: a row with a `docname` changes that row, one without is
        added, and a row left out is deleted.

        Not retried after an unknown outcome; the caller re-reads the order's
        rows before trying again.
        """
        self.call_method(
            _UPDATE_CHILD_QTY_RATE,
            {
                "parent_doctype": "Sales Order",
                "trans_items": json.dumps(list(rows)),
                "parent_doctype_name": name,
                "child_docname": "items",
            },
        )

    def cancel(self, doctype: str, name: str) -> None:
        """Cancel the submitted document; Frappe refuses any other.

        Like any method call, not retried after an unknown outcome; the
        caller looks the document up again before trying.
        """
        self.call_method(_CANCEL, {"doctype": doctype, "name": name})

    def insert(self, doctype: str, body: Document) -> Document:
        """Insert a document without a connector key, as ERPNext answered it.

        Not retried after an unknown outcome: nothing finds the document
        by key, so the caller looks for it before trying again.
        """
        request = self._build("POST", f"/api/resource/{_segment(doctype)}", json=body)
        return self._document(request, doctype)

    def delete(self, doctype: str, name: str) -> None:
        """Delete the document; Frappe refuses to delete a submitted one.

        Not retried after an unknown outcome: the caller looks the document
        up again before trying.
        """
        request = self._build(
            "DELETE", f"/api/resource/{_segment(doctype)}/{_segment(name)}"
        )
        self._send(request, idempotent=False)

    def call_method(self, method: str, data: Mapping[str, object]) -> object:
        request = self._build(
            "POST", f"/api/method/{_segment(method)}", json=dict(data)
        )
        return self._send(request, idempotent=False).get("message")

    def _document(self, request: httpx.Request, doctype: str) -> Document:
        data = self._send(request, idempotent=False).get("data")
        if not isinstance(data, dict):
            raise _unexpected(request)
        _name(data, doctype)
        return data

    def _build(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, str] | None = None,
        json: object = None,
    ) -> httpx.Request:
        auth = f"token {self._api_key.reveal()}:{self._api_secret.reveal()}"
        request = self._http.build_request(
            method, path, params=params, json=json, headers={"Authorization": auth}
        )
        require_pinned(request, self._pinned)
        return request

    def _send(
        self, request: httpx.Request, *, idempotent: bool
    ) -> Mapping[str, object]:
        where = describe(request)
        for attempt in range(1, MAX_ATTEMPTS + 1):
            last = attempt == MAX_ATTEMPTS
            try:
                response = self._http.send(request, follow_redirects=False)
            except httpx.TransportError as error:
                retry = not last and (idempotent or isinstance(error, _NOT_SENT))
                _log.warning(
                    "%s failed: %s%s",
                    where,
                    type(error).__name__,
                    ", retrying" if retry else "",
                )
                if not retry:
                    raise ErpNextTransportError(
                        f"{where} failed: {type(error).__name__}"
                    ) from None
            else:
                status = response.status_code
                if status < HTTPStatus.MULTIPLE_CHOICES:
                    _log.debug("%s %d", where, status)
                    return _json_object(response, request)
                retry = (
                    not last
                    and idempotent
                    and status >= HTTPStatus.INTERNAL_SERVER_ERROR
                )
                _log.warning("%s %d%s", where, status, ", retrying" if retry else "")
                if not retry:
                    raise _status_error(where, response)
            self._sleep(backoff_seconds(attempt))
        raise AssertionError("unreachable: the last attempt returns or raises")


def _segment(value: str) -> str:
    return quote(value, safe="")


def _is_any(_doc: Document) -> bool:
    return True


def _live(rows: Sequence[Document], doctype: str) -> Document | None:
    live = [row for row in rows if _docstatus(row, doctype) != _CANCELLED]
    if len(live) > 1:
        raise ErpNextDuplicateKeyError(doctype, [_name(row, doctype) for row in live])
    return live[0] if live else None


def may_have_committed(error: ErpNextError) -> bool:
    """Whether a failed write may have committed: ERPNext can commit and then
    answer 5xx, and a lost or timed-out answer says nothing either way."""
    if isinstance(error, ErpNextTransportError):
        return True
    return (
        isinstance(error, ErpNextHTTPError)
        and error.status >= HTTPStatus.INTERNAL_SERVER_ERROR
    )


def was_refused(error: ErpNextError) -> bool:
    """Whether ERPNext answered the request with a refusal, not an outage."""
    return (
        isinstance(error, ErpNextHTTPError)
        and error.status < HTTPStatus.INTERNAL_SERVER_ERROR
    )


def refusal_code(error: ErpNextHTTPError) -> str:
    """The refusal's status and exception type, which name nobody."""
    refused = error.detail.exc_type if error.detail is not None else None
    return " ".join(str(part) for part in (error.status, refused) if part)


def _name(doc: Document, doctype: str) -> str:
    name = doc.get("name")
    if not isinstance(name, str):
        raise ErpNextError(f"{doctype} document without a name")
    return name


def _docstatus(doc: Document, doctype: str) -> int:
    docstatus = doc.get("docstatus")
    if not isinstance(docstatus, int):
        raise ErpNextError(f"{doctype} document without a docstatus")
    return docstatus


def _status_error(where: str, response: httpx.Response) -> ErpNextHTTPError:
    status = response.status_code
    message = f"{where} {status}"
    detail = _error_detail(response)
    if status == HTTPStatus.FORBIDDEN:
        return ErpNextPermissionError(message, status, detail)
    if status == HTTPStatus.NOT_FOUND:
        return ErpNextNotFoundError(message, status, detail)
    if status == HTTPStatus.EXPECTATION_FAILED:
        return ErpNextValidationError(message, status, detail)
    return ErpNextHTTPError(message, status, detail)


def _error_detail(response: httpx.Response) -> FrappeErrorDetail | None:
    try:
        body: object = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None

    def text(key: str) -> str | None:
        value = body.get(key)
        return value if isinstance(value, str) else None

    return FrappeErrorDetail(
        exc_type=text("exc_type"),
        exception=text("exception"),
        exc=text("exc"),
        server_messages=text("_server_messages"),
    )


def _json_object(
    response: httpx.Response, request: httpx.Request
) -> Mapping[str, object]:
    try:
        body: object = response.json()
    except ValueError:
        raise _unexpected(request) from None
    if not isinstance(body, dict):
        raise _unexpected(request)
    return body


def _unexpected(request: httpx.Request) -> ErpNextError:
    return ErpNextError(f"{describe(request)}: unexpected response")
