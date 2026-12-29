import json
import logging
from collections.abc import Callable
from enum import Enum

import httpx
import pytest
from helpers import ERPNEXT_API_KEY, ERPNEXT_API_SECRET, ERPNEXT_URL, make_config

from shopify_erpnext_connector.config import Secret
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
    ErpNextDuplicateKeyError,
    ErpNextError,
    ErpNextHTTPError,
    ErpNextKeyCancelledError,
    ErpNextKeyNotStoredError,
    ErpNextNotFoundError,
    ErpNextOutcomeUnknownError,
    ErpNextPermissionError,
    ErpNextTransportError,
    ErpNextValidationError,
    FrappeErrorDetail,
    HeldDraft,
    Submitted,
    refusal_code,
    was_refused,
)
from shopify_erpnext_connector.pinning import PinningError
from shopify_erpnext_connector.retry import MAX_ATTEMPTS

# Recorded Bin rows, scrubbed: synthetic item codes and warehouse, quantities only.
BIN_ROWS = [
    {
        "name": "bin0001",
        "item_code": "TEST-ITEM-001",
        "warehouse": "Stores - EX",
        "actual_qty": 33.0,
        "reserved_qty": 2.0,
        "reserved_qty_for_production": 0.0,
        "planned_qty": 0.0,
        "modified": "2026-11-11 17:29:42.431978",
    },
    {
        "name": "bin0002",
        "item_code": "TEST-ITEM-002",
        "warehouse": "Stores - EX",
        "actual_qty": 5.0,
        "reserved_qty": 0.0,
        "reserved_qty_for_production": 1.0,
        "planned_qty": 2.0,
        "modified": "2026-11-11 17:32:22.004512",
    },
]

# Frappe's shape for a permission failure: no data, an exception type and messages.
FORBIDDEN_BODY = {
    "exc_type": "PermissionError",
    "_server_messages": '["{\\"message\\": \\"No permission for Email Queue\\"}"]',
}
SERVER_ERROR_BODY = {"exc_type": "Exception", "exception": "synthetic failure detail"}
# Frappe's 417 shape; its texts name a synthetic customer, as real ones can.
VALIDATION_BODY = {
    "exc_type": "ValidationError",
    "exception": "frappe.exceptions.ValidationError: Customer Jane Example blocked",
    "exc": '["Traceback: Jane Example"]',
    "_server_messages": '["{\\"message\\": \\"Customer Jane Example blocked\\"}"]',
}

Handler = Callable[[httpx.Request], httpx.Response]


class Recorder:
    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def make_client(
    handler: Handler, *, base_url: str = ERPNEXT_URL, sleep: Sleeps | None = None
) -> ErpNextClient:
    http = httpx.Client(base_url=base_url, transport=httpx.MockTransport(handler))
    return ErpNextClient.from_config(make_config(), http, sleep=sleep or Sleeps())


def test_get_list_sends_filters_fields_order_and_limit() -> None:
    recorder = Recorder(httpx.Response(200, json={"data": BIN_ROWS}))
    client = make_client(recorder)

    rows = client.get_list(
        "Bin",
        fields=["name", "item_code", "actual_qty", "modified"],
        filters=[
            ("warehouse", "=", "Stores - EX"),
            ("modified", ">", "2026-11-11 17:29:40.000000"),
        ],
        order_by="modified asc",
        limit=500,
    )

    assert rows == BIN_ROWS
    (request,) = recorder.requests
    assert request.method == "GET"
    assert request.url.host == "erpnext.example.com"
    assert request.url.path == "/api/resource/Bin"
    params = request.url.params
    assert json.loads(params["fields"]) == [
        "name",
        "item_code",
        "actual_qty",
        "modified",
    ]
    assert json.loads(params["filters"]) == [
        ["warehouse", "=", "Stores - EX"],
        ["modified", ">", "2026-11-11 17:29:40.000000"],
    ]
    assert params["order_by"] == "modified asc"
    assert params["limit_page_length"] == "500"


def test_get_list_without_limit_asks_for_every_row() -> None:
    recorder = Recorder(httpx.Response(200, json={"data": []}))
    client = make_client(recorder)

    assert client.get_list("Bin", fields=["name"]) == []
    # Frappe pages at 20 rows unless told otherwise; 0 means no limit.
    assert recorder.requests[0].url.params["limit_page_length"] == "0"


def test_requests_carry_token_auth() -> None:
    recorder = Recorder(httpx.Response(200, json={"data": []}))
    make_client(recorder).get_list("Bin", fields=["name"])

    expected = f"token {ERPNEXT_API_KEY}:{ERPNEXT_API_SECRET}"
    assert recorder.requests[0].headers.get("Authorization") == expected


def test_get_doc_quotes_the_doctype_and_name() -> None:
    doc = {"name": "TEST/ITEM 1", "item_code": "TEST/ITEM 1", "disabled": 0}
    recorder = Recorder(httpx.Response(200, json={"data": doc}))

    assert make_client(recorder).get_doc("Sales Order", "TEST/ITEM 1") == doc
    assert (
        recorder.requests[0].url.raw_path
        == b"/api/resource/Sales%20Order/TEST%2FITEM%201"
    )


def test_get_doc_missing_raises_not_found() -> None:
    recorder = Recorder(httpx.Response(404, json={"exc_type": "DoesNotExistError"}))

    with pytest.raises(ErpNextNotFoundError) as excinfo:
        make_client(recorder).get_doc("Communication", "missing")
    assert excinfo.value.status == 404


GET_DOCTYPE = "frappe.desk.form.load.getdoctype"
# The desk's metadata answer, trimmed: the doctype, then its child tables'.
META_DOCS = [
    {
        "name": "Sales Order",
        "fields": [{"fieldname": "customer"}, {"fieldname": CONNECTOR_KEY_FIELD}],
    },
    {"name": "Sales Order Item", "fields": []},
]


def test_get_list_sends_a_child_table_filter_with_its_doctype() -> None:
    recorder = Recorder(httpx.Response(200, json={"data": []}))

    make_client(recorder).get_list(
        "Address",
        fields=["name"],
        filters=[("Dynamic Link", "link_name", "=", "CUST-0001")],
    )

    (request,) = recorder.requests
    assert json.loads(request.url.params["filters"]) == [
        ["Dynamic Link", "link_name", "=", "CUST-0001"]
    ]


def test_system_time_zone_reads_the_sites_zone() -> None:
    recorder = Recorder(
        httpx.Response(200, json={"message": {"time_zone": "Europe/Helsinki"}})
    )

    assert make_client(recorder).system_time_zone() == "Europe/Helsinki"

    (request,) = recorder.requests
    assert request.method == "GET"
    assert request.url.path == "/api/method/frappe.client.get_time_zone"


@pytest.mark.parametrize(
    "answer", [{}, {"message": None}, {"message": {"time_zone": None}}]
)
def test_system_time_zone_rejects_an_answer_without_a_zone(
    answer: dict[str, object],
) -> None:
    recorder = Recorder(httpx.Response(200, json=answer))

    with pytest.raises(ErpNextError):
        make_client(recorder).system_time_zone()


@pytest.mark.parametrize("granted", [True, False])
def test_has_permission_asks_about_one_document(granted: bool) -> None:
    recorder = Recorder(
        httpx.Response(200, json={"message": {"has_permission": granted}})
    )

    answer = make_client(recorder).has_permission("Work Order", "WO-0001", "submit")

    assert answer is granted
    (request,) = recorder.requests
    assert request.method == "GET"
    assert request.url.path == "/api/method/frappe.client.has_permission"
    assert dict(request.url.params) == {
        "doctype": "Work Order",
        "docname": "WO-0001",
        "perm_type": "submit",
    }


@pytest.mark.parametrize(
    "answer", [{}, {"message": None}, {"message": {"has_permission": 1}}]
)
def test_has_permission_rejects_an_answer_without_a_boolean(
    answer: dict[str, object],
) -> None:
    recorder = Recorder(httpx.Response(200, json=answer))

    with pytest.raises(ErpNextError):
        make_client(recorder).has_permission("Work Order", "WO-0001", "create")


def test_current_user_roles_lists_the_connectors_roles() -> None:
    roles = ["Stock User", "Manufacturing User", "All"]
    recorder = Recorder(httpx.Response(200, json={"message": roles}))

    assert make_client(recorder).current_user_roles() == roles

    (request,) = recorder.requests
    assert request.method == "GET"
    assert request.url.path == (
        "/api/method/frappe.core.doctype.user.user.get_current_user_roles"
    )


@pytest.mark.parametrize("answer", [{}, {"message": None}, {"message": [1]}])
def test_current_user_roles_rejects_an_answer_without_role_names(
    answer: dict[str, object],
) -> None:
    recorder = Recorder(httpx.Response(200, json=answer))

    with pytest.raises(ErpNextError):
        make_client(recorder).current_user_roles()


def test_get_meta_gets_the_desk_metadata_of_the_doctype() -> None:
    recorder = Recorder(
        httpx.Response(200, json={"docs": META_DOCS, "user_settings": "{}"})
    )

    assert make_client(recorder).get_meta("Sales Order") == META_DOCS[0]

    (request,) = recorder.requests
    assert request.method == "GET"
    assert request.url.path == f"/api/method/{GET_DOCTYPE}"
    assert dict(request.url.params) == {"doctype": "Sales Order"}


@pytest.mark.parametrize(
    "answer", [{}, {"docs": []}, {"docs": ["Sales Order"]}, {"message": META_DOCS}]
)
def test_get_meta_rejects_an_answer_without_a_doctype(
    answer: dict[str, object],
) -> None:
    recorder = Recorder(httpx.Response(200, json=answer))

    with pytest.raises(ErpNextError):
        make_client(recorder).get_meta("Sales Order")


def test_get_meta_is_retried_after_a_server_error() -> None:
    recorder = Recorder(
        httpx.Response(503, json=SERVER_ERROR_BODY),
        httpx.Response(200, json={"docs": META_DOCS}),
    )

    assert make_client(recorder).get_meta("Sales Order") == META_DOCS[0]
    assert len(recorder.requests) == 2


def test_call_method_posts_json_and_returns_message() -> None:
    recorder = Recorder(httpx.Response(200, json={"message": {"name": "COMM-0001"}}))

    result = make_client(recorder).call_method(
        "frappe.core.doctype.communication.email.make",
        {"subject": "Test problem", "send_email": 1},
    )

    assert result == {"name": "COMM-0001"}
    (request,) = recorder.requests
    assert request.method == "POST"
    assert (
        request.url.path == "/api/method/frappe.core.doctype.communication.email.make"
    )
    assert json.loads(request.content) == {"subject": "Test problem", "send_email": 1}


def test_server_error_is_retried_up_to_the_bound() -> None:
    responses = [httpx.Response(502, json=SERVER_ERROR_BODY)] * MAX_ATTEMPTS
    recorder = Recorder(*responses)
    sleeps = Sleeps()

    with pytest.raises(ErpNextHTTPError) as excinfo:
        make_client(recorder, sleep=sleeps).get_list("Bin", fields=["name"])

    assert excinfo.value.status == 502
    assert len(recorder.requests) == MAX_ATTEMPTS
    assert len(sleeps.calls) == MAX_ATTEMPTS - 1


def test_server_error_then_success_returns_the_data() -> None:
    recorder = Recorder(
        httpx.Response(503, json=SERVER_ERROR_BODY),
        httpx.Response(200, json={"data": BIN_ROWS}),
    )

    assert make_client(recorder).get_list("Bin", fields=["name"]) == BIN_ROWS
    assert len(recorder.requests) == 2


def test_network_error_is_retried_up_to_the_bound() -> None:
    attempts: list[httpx.Request] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(ErpNextTransportError):
        make_client(refuse).get_list("Bin", fields=["name"])
    assert len(attempts) == MAX_ATTEMPTS


def test_read_is_retried_after_a_read_timeout() -> None:
    responses: list[httpx.Request] = []

    def time_out_once(request: httpx.Request) -> httpx.Response:
        responses.append(request)
        if len(responses) == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, json={"data": BIN_ROWS})

    assert make_client(time_out_once).get_list("Bin", fields=["name"]) == BIN_ROWS
    assert len(responses) == 2


def test_forbidden_is_not_retried() -> None:
    recorder = Recorder(httpx.Response(403, json=FORBIDDEN_BODY))
    sleeps = Sleeps()

    with pytest.raises(ErpNextPermissionError) as excinfo:
        make_client(recorder, sleep=sleeps).get_list("Email Queue", fields=["name"])

    assert excinfo.value.status == 403
    assert len(recorder.requests) == 1
    assert sleeps.calls == []


def test_method_call_is_not_retried_after_a_server_error() -> None:
    # make commits its Communication before failing with 500; a resend duplicates it.
    recorder = Recorder(httpx.Response(500, json=SERVER_ERROR_BODY))

    with pytest.raises(ErpNextHTTPError):
        make_client(recorder).call_method("example.method", {})
    assert len(recorder.requests) == 1


def test_method_call_is_not_retried_after_a_read_timeout() -> None:
    attempts: list[httpx.Request] = []

    def time_out(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(ErpNextTransportError):
        make_client(time_out).call_method("example.method", {})
    assert len(attempts) == 1


def test_method_call_is_retried_when_the_connection_failed() -> None:
    attempts: list[httpx.Request] = []

    def refuse_once(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if len(attempts) == 1:
            raise httpx.ConnectError("connection refused", request=request)
        return httpx.Response(200, json={"message": "ok"})

    assert make_client(refuse_once).call_method("example.method", {}) == "ok"
    assert len(attempts) == 2


def test_failed_request_with_retries_logs_no_token_header_or_body(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    responses = [httpx.Response(500, json=SERVER_ERROR_BODY)] * MAX_ATTEMPTS
    recorder = Recorder(*responses)

    with pytest.raises(ErpNextHTTPError) as excinfo:
        make_client(recorder).get_list(
            "Bin", fields=["name"], filters=[("item_code", "=", "TEST-ITEM-001")]
        )

    logged = caplog.text + "".join(str(r.args) for r in caplog.records)
    for forbidden in (
        ERPNEXT_API_KEY,
        ERPNEXT_API_SECRET,
        "token ",
        "synthetic failure detail",
        "TEST-ITEM-001",
    ):
        assert forbidden.lower() not in logged.lower()
        assert forbidden.lower() not in str(excinfo.value).lower()
    assert "GET erpnext.example.com /api/resource/Bin 500" in caplog.text


def test_transport_error_logs_no_url_query(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"cannot reach {request.url}", request=request)

    with pytest.raises(ErpNextTransportError) as excinfo:
        make_client(refuse).get_list(
            "Bin", fields=["name"], filters=[("item_code", "=", "TEST-ITEM-001")]
        )

    assert "TEST-ITEM-001" not in caplog.text
    assert "TEST-ITEM-001" not in str(excinfo.value)
    assert "ConnectError" in caplog.text


@pytest.mark.parametrize(
    "base_url",
    [
        "https://other.example.com",
        "http://erpnext.example.com",
        "https://erpnext.example.com:8443",
    ],
)
def test_request_to_unpinned_target_raises_before_network_io(base_url: str) -> None:
    recorder = Recorder()

    with pytest.raises(PinningError):
        make_client(recorder, base_url=base_url).get_list("Bin", fields=["name"])
    assert recorder.requests == []


def test_unexpected_response_shape_raises() -> None:
    recorder = Recorder(httpx.Response(200, json={"data": {"not": "a list"}}))

    with pytest.raises(ErpNextError):
        make_client(recorder).get_list("Bin", fields=["name"])


def test_non_json_response_raises() -> None:
    recorder = Recorder(httpx.Response(200, text="<html>maintenance</html>"))

    with pytest.raises(ErpNextError):
        make_client(recorder).get_doc("Item", "TEST-ITEM-001")


REDIRECT_TARGET = "https://other.example.com/api/resource/Bin"


def redirecting_client(status: int, requests: list[httpx.Request]) -> ErpNextClient:
    def redirect(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host != "erpnext.example.com":
            return httpx.Response(200, json={"data": [], "message": "ok"})
        return httpx.Response(status, headers={"Location": REDIRECT_TARGET})

    # A client configured to follow redirects must not carry the token elsewhere.
    http = httpx.Client(
        base_url=ERPNEXT_URL,
        follow_redirects=True,
        transport=httpx.MockTransport(redirect),
    )
    return ErpNextClient.from_config(make_config(), http, sleep=Sleeps())


@pytest.mark.parametrize("status", [301, 302, 307])
def test_read_redirect_raises_without_following(status: int) -> None:
    requests: list[httpx.Request] = []

    with pytest.raises(ErpNextHTTPError) as excinfo:
        redirecting_client(status, requests).get_list("Bin", fields=["name"])

    assert excinfo.value.status == status
    assert [r.url.host for r in requests] == ["erpnext.example.com"]


@pytest.mark.parametrize("status", [301, 302, 307])
def test_method_call_redirect_raises_without_following(status: int) -> None:
    requests: list[httpx.Request] = []

    with pytest.raises(ErpNextHTTPError) as excinfo:
        redirecting_client(status, requests).call_method("example.method", {})

    assert excinfo.value.status == status
    assert [r.url.host for r in requests] == ["erpnext.example.com"]


def test_validation_error_keeps_frappe_detail_beside_the_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    recorder = Recorder(httpx.Response(417, json=VALIDATION_BODY))

    with pytest.raises(ErpNextValidationError) as excinfo:
        make_client(recorder).call_method("example.method", {})

    error = excinfo.value
    assert error.status == 417
    assert error.detail is not None
    assert error.detail.exc_type == "ValidationError"
    assert error.detail.exception == VALIDATION_BODY["exception"]
    assert error.detail.exc == VALIDATION_BODY["exc"]
    assert error.detail.server_messages == VALIDATION_BODY["_server_messages"]
    for text in (str(error), repr(error), repr(error.detail), caplog.text):
        assert "Jane Example" not in text
    assert len(recorder.requests) == 1


def test_error_detail_is_none_without_a_json_body() -> None:
    recorder = Recorder(httpx.Response(500, text="<html>bad gateway</html>"))

    with pytest.raises(ErpNextHTTPError) as excinfo:
        make_client(recorder).call_method("example.method", {})
    assert excinfo.value.detail is None


def test_error_detail_is_none_for_a_json_body_that_is_not_an_object() -> None:
    recorder = Recorder(httpx.Response(500, json=["synthetic failure"]))

    with pytest.raises(ErpNextHTTPError) as excinfo:
        make_client(recorder).call_method("example.method", {})
    assert excinfo.value.detail is None


KEY = "order-1001/agreement-2001/sales-order"
DRAFT: Document = {"name": "SO-0001", CONNECTOR_KEY_FIELD: KEY, "docstatus": 0}
SUBMITTED: Document = {**DRAFT, "docstatus": 1}
CANCELLED: Document = {**DRAFT, "name": "SO-0000", "docstatus": 2}


def listed(*rows: Document) -> httpx.Response:
    return httpx.Response(200, json={"data": list(rows)})


def test_find_by_key_filters_on_the_key_field_not_the_name() -> None:
    recorder = Recorder(listed(DRAFT))

    assert make_client(recorder).find_by_key("Sales Order", KEY) == DRAFT

    (request,) = recorder.requests
    assert request.method == "GET"
    assert request.url.path == "/api/resource/Sales Order"
    assert json.loads(request.url.params["filters"]) == [
        [CONNECTOR_KEY_FIELD, "=", KEY]
    ]
    assert json.loads(request.url.params["fields"]) == ["*"]


def test_find_by_key_without_a_match_returns_none() -> None:
    assert make_client(Recorder(listed())).find_by_key("Sales Order", KEY) is None


def test_find_by_key_ignores_cancelled_documents() -> None:
    client = make_client(Recorder(listed(CANCELLED), listed(CANCELLED, SUBMITTED)))

    assert client.find_by_key("Sales Order", KEY) is None
    assert client.find_by_key("Sales Order", KEY) == SUBMITTED


def test_find_by_key_with_two_live_matches_raises() -> None:
    other: Document = {**DRAFT, "name": "Jane Example"}
    recorder = Recorder(listed(DRAFT, other))

    with pytest.raises(ErpNextDuplicateKeyError) as excinfo:
        make_client(recorder).find_by_key("Customer", KEY)

    assert excinfo.value.names == ("SO-0001", "Jane Example")
    # Customer names are personal data.
    assert "Jane Example" not in str(excinfo.value)


def test_find_by_key_rejects_a_row_without_name_or_docstatus() -> None:
    recorder = Recorder(listed({CONNECTOR_KEY_FIELD: KEY}))

    with pytest.raises(ErpNextError):
        make_client(recorder).find_by_key("Sales Order", KEY)


class Fault(Enum):
    COMMIT_THEN_500 = "commit-then-500"
    COMMIT_THEN_TIMEOUT = "commit-then-timeout"
    FAIL_500 = "fail-500"
    TIMEOUT = "timeout"
    # ERPNext is still processing the write when the client gives up, and
    # commits it only after answering the client's next request.
    TIMEOUT_THEN_LATE_COMMIT = "timeout-then-late-commit"
    # Still processing it when the next call's lookup finds nothing, and
    # committing it just before that call's own write.
    TIMEOUT_THEN_COMMIT_BEFORE_NEXT_WRITE = "timeout-then-commit-before-next-write"
    VALIDATION = "validation"


# Frappe's answer when a unique index refuses a write.
UNIQUE_BODY = {"exc_type": "UniqueValidationError"}


class UniqueViolation(Exception):
    pass


COMPUTED_TOTAL = 124.0  # what the fake ERPNext computes as a draft's grand total
ORDER_BODY: Document = {"customer": "CUST-0001", "items": [{"item_code": "TEST-1"}]}


class FakeErpNext:
    """One doctype in memory; each write can commit and still fail to answer.

    The key is unique over live and cancelled documents, as ERPNext's index
    makes it.
    """

    def __init__(self, *docs: Document) -> None:
        self.docs: list[Document] = [dict(d) for d in docs]
        self.insert_faults: list[Fault] = []
        self.submit_faults: list[Fault] = []
        self.inserts = 0
        self.submits = 0
        self.lookups = 0
        # As ERPNext does for a field above the levels the role may write.
        self.drops_key = False
        self._late_commit: Callable[[], Document] | None = None
        self._commit_before_next_write: Callable[[], Document] | None = None

    def keyed(self, key: object = KEY) -> list[Document]:
        return [d for d in self.docs if d.get(CONNECTOR_KEY_FIELD) == key]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        late_commit, self._late_commit = self._late_commit, None
        try:
            return self._answer(request)
        finally:
            if late_commit is not None:
                _commit_unless_refused(late_commit)

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.lookups += 1
            ((field, op, value),) = json.loads(request.url.params["filters"])
            assert (field, op) == (CONNECTOR_KEY_FIELD, "=")
            return listed(*map(_parent_fields, self.keyed(value)))
        pending, self._commit_before_next_write = self._commit_before_next_write, None
        if pending is not None:
            _commit_unless_refused(pending)
        if request.method == "POST":
            self.inserts += 1
            body = json.loads(request.content)
            fault = self.insert_faults.pop(0) if self.insert_faults else None
            return self._write(request, fault, lambda: self._insert(body))
        self.submits += 1
        name = request.url.path.rsplit("/", 1)[1]
        update = json.loads(request.content)
        fault = self.submit_faults.pop(0) if self.submit_faults else None
        return self._write(request, fault, lambda: self._update(name, update))

    def _insert(self, body: Document) -> Document:
        doc = {**body, "name": f"SO-{len(self.docs) + 1:04d}"}
        doc["grand_total"] = COMPUTED_TOTAL
        if self.keyed(body[CONNECTOR_KEY_FIELD]):
            raise UniqueViolation
        if self.drops_key:
            del doc[CONNECTOR_KEY_FIELD]
        self.docs.append(doc)
        return doc

    def _update(self, name: str, update: Document) -> Document:
        (doc,) = [d for d in self.docs if d["name"] == name]
        doc.update(update)
        return doc

    def _write(
        self,
        request: httpx.Request,
        fault: Fault | None,
        commit: Callable[[], Document],
    ) -> httpx.Response:
        if fault is Fault.VALIDATION:
            return httpx.Response(417, json=VALIDATION_BODY)
        if fault is Fault.FAIL_500:
            return httpx.Response(500, json=SERVER_ERROR_BODY)
        if fault is Fault.TIMEOUT:
            raise httpx.ReadTimeout("timed out", request=request)
        if fault is Fault.TIMEOUT_THEN_LATE_COMMIT:
            self._late_commit = commit
            raise httpx.ReadTimeout("timed out", request=request)
        if fault is Fault.TIMEOUT_THEN_COMMIT_BEFORE_NEXT_WRITE:
            self._commit_before_next_write = commit
            raise httpx.ReadTimeout("timed out", request=request)
        try:
            doc = commit()
        except UniqueViolation:
            return httpx.Response(417, json=UNIQUE_BODY)
        if fault is Fault.COMMIT_THEN_500:
            return httpx.Response(500, json=SERVER_ERROR_BODY)
        if fault is Fault.COMMIT_THEN_TIMEOUT:
            raise httpx.ReadTimeout("timed out", request=request)
        return httpx.Response(200, json={"data": doc})


def _commit_unless_refused(commit: Callable[[], Document]) -> None:
    """A commit nobody waits for any more: a refusal reaches no one."""
    try:
        commit()
    except UniqueViolation:
        pass


def _parent_fields(doc: Document) -> Document:
    """A document as Frappe's list API returns it: without child tables."""
    return {k: v for k, v in doc.items() if not isinstance(v, list)}


def test_insert_once_posts_the_body_with_the_key_as_a_draft() -> None:
    erpnext = FakeErpNext()
    body: Document = {**ORDER_BODY, CONNECTOR_KEY_FIELD: "wrong", "docstatus": 1}

    doc = make_client(erpnext).insert_once("Sales Order", KEY, body)

    assert doc["name"] == "SO-0001"
    assert doc[CONNECTOR_KEY_FIELD] == KEY
    assert doc["docstatus"] == 0
    assert doc["customer"] == "CUST-0001"
    assert erpnext.inserts == 1
    assert len(erpnext.keyed()) == 1


def test_insert_once_posts_to_the_doctype_resource() -> None:
    recorder = Recorder(listed(), httpx.Response(200, json={"data": DRAFT}))

    make_client(recorder).insert_once("Sales Order", KEY, ORDER_BODY)

    post = recorder.requests[1]
    assert post.method == "POST"
    assert post.url.raw_path == b"/api/resource/Sales%20Order"


@pytest.mark.parametrize(
    "stored", [{}, {CONNECTOR_KEY_FIELD: None}, {CONNECTOR_KEY_FIELD: "other"}]
)
def test_insert_that_did_not_store_the_key_raises_without_submitting(
    stored: Document,
) -> None:
    answered: Document = {"name": "SO-0001", "docstatus": 0, **stored}
    recorder = Recorder(listed(), httpx.Response(200, json={"data": answered}))

    with pytest.raises(ErpNextKeyNotStoredError) as excinfo:
        make_client(recorder).insert_and_submit(
            "Sales Order", KEY, ORDER_BODY, lambda _draft: True
        )

    assert "connector_key" in str(excinfo.value)
    assert (excinfo.value.doctype, excinfo.value.names) == ("Sales Order", ("SO-0001",))
    assert [r.method for r in recorder.requests] == ["GET", "POST"]


# What a caller sends again on a later pass, as the worker will.
RETRIED = (ErpNextValidationError, ErpNextOutcomeUnknownError)


def test_dropped_key_stops_a_retrying_caller_at_the_first_insert() -> None:
    erpnext = FakeErpNext()
    erpnext.drops_key = True
    client = make_client(erpnext)
    passes = 3

    with pytest.raises(ErpNextKeyNotStoredError):
        for _pass in range(passes):
            try:
                client.insert_once("Sales Order", KEY, ORDER_BODY)
            except RETRIED:
                continue

    assert not issubclass(ErpNextKeyNotStoredError, RETRIED)
    assert erpnext.inserts == 1


@pytest.mark.parametrize(
    "answer", [{}, {"data": None}, {"data": {CONNECTOR_KEY_FIELD: KEY}}]
)
def test_insert_answered_without_a_named_document_raises(
    answer: dict[str, object],
) -> None:
    recorder = Recorder(listed(), httpx.Response(200, json=answer))

    with pytest.raises(ErpNextError) as excinfo:
        make_client(recorder).insert_once("Sales Order", KEY, ORDER_BODY)

    assert not isinstance(excinfo.value, ErpNextOutcomeUnknownError)
    assert [r.method for r in recorder.requests] == ["GET", "POST"]


def test_insert_once_returns_a_found_document_without_inserting() -> None:
    erpnext = FakeErpNext(SUBMITTED)

    assert make_client(erpnext).insert_once("Sales Order", KEY, ORDER_BODY) == (
        SUBMITTED
    )
    assert erpnext.inserts == 0


@pytest.mark.parametrize("fault", [Fault.COMMIT_THEN_500, Fault.COMMIT_THEN_TIMEOUT])
def test_insert_committed_but_failed_is_found_not_repeated(fault: Fault) -> None:
    erpnext = FakeErpNext()
    erpnext.insert_faults = [fault]

    doc = make_client(erpnext).insert_once("Sales Order", KEY, ORDER_BODY)

    assert doc["name"] == "SO-0001"
    # Found by the lookup, so without child tables.
    assert "items" not in doc
    assert erpnext.inserts == 1
    assert len(erpnext.keyed()) == 1


@pytest.mark.parametrize("fault", [Fault.FAIL_500, Fault.TIMEOUT])
def test_insert_with_unknown_outcome_not_found_is_left_to_a_later_call(
    fault: Fault,
) -> None:
    erpnext = FakeErpNext()
    erpnext.insert_faults = [fault]
    sleeps = Sleeps()
    client = make_client(erpnext, sleep=sleeps)

    with pytest.raises(ErpNextOutcomeUnknownError) as excinfo:
        client.insert_once("Sales Order", KEY, ORDER_BODY)
    assert isinstance(excinfo.value.__cause__, ErpNextHTTPError | ErpNextTransportError)
    assert erpnext.inserts == 1
    assert erpnext.lookups == 2
    assert sleeps.calls == []

    client.insert_once("Sales Order", KEY, ORDER_BODY)
    assert erpnext.inserts == 2
    assert len(erpnext.keyed()) == 1


def test_failed_lookup_after_an_unknown_outcome_keeps_it_unknown(
    caplog: pytest.LogCaptureFixture,
) -> None:
    erpnext = FakeErpNext()
    erpnext.insert_faults = [Fault.TIMEOUT]

    def lookup_fails_after_the_insert(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and erpnext.inserts:
            return httpx.Response(503, json=VALIDATION_BODY)
        return erpnext(request)

    with pytest.raises(ErpNextOutcomeUnknownError) as excinfo:
        make_client(lookup_fails_after_the_insert).insert_once(
            "Sales Order", KEY, ORDER_BODY
        )

    assert isinstance(excinfo.value.__cause__, ErpNextTransportError)
    assert "ErpNextHTTPError" in caplog.text
    assert "Jane Example" not in caplog.text
    assert erpnext.inserts == 1


def test_duplicate_found_by_the_lookup_after_an_unknown_outcome_is_raised() -> None:
    erpnext = FakeErpNext()

    def commit_twice_then_fail(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            erpnext.inserts += 1
            erpnext.docs += [DRAFT, {**DRAFT, "name": "SO-0002"}]
            return httpx.Response(500, json=SERVER_ERROR_BODY)
        return erpnext(request)

    with pytest.raises(ErpNextDuplicateKeyError):
        make_client(commit_twice_then_fail).insert_once("Sales Order", KEY, ORDER_BODY)


def test_insert_committed_after_its_lookup_is_not_sent_again() -> None:
    erpnext = FakeErpNext()
    erpnext.insert_faults = [Fault.TIMEOUT_THEN_LATE_COMMIT]
    client = make_client(erpnext)

    with pytest.raises(ErpNextOutcomeUnknownError):
        client.insert_once("Sales Order", KEY, ORDER_BODY)
    found = client.insert_once("Sales Order", KEY, ORDER_BODY)

    assert found["name"] == "SO-0001"
    assert erpnext.inserts == 1
    assert len(erpnext.keyed()) == 1


def test_insert_validation_error_is_raised_without_retry() -> None:
    erpnext = FakeErpNext()
    erpnext.insert_faults = [Fault.VALIDATION]

    with pytest.raises(ErpNextValidationError) as excinfo:
        make_client(erpnext).insert_once("Sales Order", KEY, ORDER_BODY)

    assert excinfo.value.detail is not None
    assert excinfo.value.detail.exc_type == "ValidationError"
    assert "Jane Example" not in str(excinfo.value)
    assert erpnext.inserts == 1
    # One lookup before the insert, one after its refusal.
    assert erpnext.lookups == 2


def test_insert_losing_the_key_race_to_a_late_commit_returns_the_winner() -> None:
    erpnext = FakeErpNext()
    erpnext.insert_faults = [Fault.TIMEOUT_THEN_COMMIT_BEFORE_NEXT_WRITE]
    client = make_client(erpnext)

    with pytest.raises(ErpNextOutcomeUnknownError):
        client.insert_once("Sales Order", KEY, ORDER_BODY)
    doc = client.insert_once("Sales Order", KEY, ORDER_BODY)

    assert doc["name"] == "SO-0001"
    assert erpnext.inserts == 2
    assert len(erpnext.keyed()) == 1


def test_insert_refused_is_raised_when_its_lookup_fails() -> None:
    erpnext = FakeErpNext()
    erpnext.insert_faults = [Fault.VALIDATION]

    def lookup_fails_after_the_insert(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and erpnext.inserts:
            return httpx.Response(503, json=SERVER_ERROR_BODY)
        return erpnext(request)

    with pytest.raises(ErpNextValidationError):
        make_client(lookup_fails_after_the_insert).insert_once(
            "Sales Order", KEY, ORDER_BODY
        )
    assert erpnext.inserts == 1


def test_insert_of_a_key_held_only_by_cancelled_documents_writes_nothing() -> None:
    cancelled_customer: Document = {**CANCELLED, "name": "Jane Example"}
    erpnext = FakeErpNext(CANCELLED, cancelled_customer)

    with pytest.raises(ErpNextKeyCancelledError) as excinfo:
        make_client(erpnext).insert_once("Customer", KEY, ORDER_BODY)

    assert excinfo.value.names == ("SO-0000", "Jane Example")
    assert "Jane Example" not in str(excinfo.value)
    assert erpnext.inserts == 0


def test_insert_and_submit_of_a_cancelled_key_writes_nothing() -> None:
    erpnext = FakeErpNext(CANCELLED)

    with pytest.raises(ErpNextKeyCancelledError):
        submit(erpnext, TotalsCheck())
    assert (erpnext.inserts, erpnext.submits) == (0, 0)


def test_insert_once_finds_a_live_document_beside_a_cancelled_one() -> None:
    erpnext = FakeErpNext(CANCELLED, DRAFT)

    assert make_client(erpnext).insert_once("Sales Order", KEY, ORDER_BODY) == DRAFT
    assert erpnext.inserts == 0


def test_insert_with_two_live_matches_writes_nothing() -> None:
    erpnext = FakeErpNext(DRAFT, {**SUBMITTED, "name": "SO-0002"})

    with pytest.raises(ErpNextDuplicateKeyError):
        make_client(erpnext).insert_once("Sales Order", KEY, ORDER_BODY)
    assert erpnext.inserts == 0
    assert erpnext.submits == 0


class TotalsCheck:
    """Passes a draft whose computed grand total equals the expected one."""

    def __init__(self, expected: float = COMPUTED_TOTAL) -> None:
        self.expected = expected
        self.checked: list[Document] = []

    def __call__(self, draft: Document) -> bool:
        self.checked.append(draft)
        return draft.get("grand_total") == self.expected


def submit(erpnext: FakeErpNext, check: TotalsCheck) -> Submitted | HeldDraft:
    return make_client(erpnext).insert_and_submit("Sales Order", KEY, ORDER_BODY, check)


def test_insert_and_submit_checks_the_draft_then_submits_it() -> None:
    erpnext = FakeErpNext()
    check = TotalsCheck()

    result = submit(erpnext, check)

    assert isinstance(result, Submitted)
    assert result.document["name"] == "SO-0001"
    assert result.document["docstatus"] == 1
    (checked,) = check.checked
    assert checked["docstatus"] == 0
    assert erpnext.inserts == 1
    assert erpnext.submits == 1
    assert [d["docstatus"] for d in erpnext.keyed()] == [1]


def test_submit_puts_docstatus_on_the_document() -> None:
    recorder = Recorder(listed(DRAFT), httpx.Response(200, json={"data": SUBMITTED}))

    make_client(recorder).insert_and_submit(
        "Sales Order", KEY, ORDER_BODY, lambda _draft: True
    )

    put = recorder.requests[1]
    assert put.method == "PUT"
    assert put.url.raw_path == b"/api/resource/Sales%20Order/SO-0001"
    assert json.loads(put.content) == {"docstatus": 1}


def test_submit_draft_sends_docstatus_alone_and_looks_nothing_up() -> None:
    recorder = Recorder(httpx.Response(200, json={"data": SUBMITTED}))

    result = make_client(recorder).submit_draft("Sales Order", KEY, "SO-0001")

    assert result == SUBMITTED
    (put,) = recorder.requests
    assert (put.method, json.loads(put.content)) == ("PUT", {"docstatus": 1})


@pytest.mark.parametrize(
    ("error", "refused"),
    [
        (ErpNextHTTPError("refused", 417, None), True),
        (ErpNextHTTPError("down", 503, None), False),
        (ErpNextTransportError("refused connection"), False),
        (ErpNextError("unexpected"), False),
    ],
)
def test_only_an_answer_below_500_is_a_refusal(
    error: ErpNextError, refused: bool
) -> None:
    assert was_refused(error) is refused


def test_a_refusal_code_leaves_out_erpnexts_texts() -> None:
    detail = FrappeErrorDetail("ValidationError", exception="names a customer")

    assert refusal_code(ErpNextHTTPError("x", 417, detail)) == "417 ValidationError"
    assert refusal_code(ErpNextHTTPError("x", 403, None)) == "403"


def test_found_submitted_document_is_returned_unchecked() -> None:
    erpnext = FakeErpNext(SUBMITTED)
    check = TotalsCheck()

    result = submit(erpnext, check)

    assert result == Submitted(SUBMITTED)
    assert check.checked == []
    assert (erpnext.inserts, erpnext.submits) == (0, 0)


def test_found_draft_is_checked_and_submitted_not_reinserted() -> None:
    erpnext = FakeErpNext({**DRAFT, "grand_total": COMPUTED_TOTAL})
    check = TotalsCheck()

    result = submit(erpnext, check)

    assert isinstance(result, Submitted)
    assert len(check.checked) == 1
    assert (erpnext.inserts, erpnext.submits) == (0, 1)
    assert [d["docstatus"] for d in erpnext.keyed()] == [1]


@pytest.mark.parametrize("existing", [(), ({**DRAFT, "grand_total": COMPUTED_TOTAL},)])
def test_draft_failing_the_totals_check_stays_a_draft(
    existing: tuple[Document, ...],
) -> None:
    erpnext = FakeErpNext(*existing)

    result = submit(erpnext, TotalsCheck(expected=COMPUTED_TOTAL + 0.01))

    assert isinstance(result, HeldDraft)
    assert result.document["docstatus"] == 0
    assert erpnext.submits == 0
    assert [d["docstatus"] for d in erpnext.keyed()] == [0]


@pytest.mark.parametrize("fault", [Fault.COMMIT_THEN_500, Fault.COMMIT_THEN_TIMEOUT])
def test_submit_committed_but_failed_is_success_without_resubmit(
    fault: Fault,
) -> None:
    erpnext = FakeErpNext()
    erpnext.submit_faults = [fault]

    result = submit(erpnext, TotalsCheck())

    assert isinstance(result, Submitted)
    assert result.document["docstatus"] == 1
    assert erpnext.submits == 1


@pytest.mark.parametrize("fault", [Fault.FAIL_500, Fault.TIMEOUT])
def test_submit_with_unknown_outcome_still_a_draft_is_left_to_a_later_call(
    fault: Fault,
) -> None:
    erpnext = FakeErpNext()
    erpnext.submit_faults = [fault]
    sleeps = Sleeps()
    client = make_client(erpnext, sleep=sleeps)

    with pytest.raises(ErpNextOutcomeUnknownError):
        client.insert_and_submit("Sales Order", KEY, ORDER_BODY, TotalsCheck())
    assert erpnext.submits == 1
    assert sleeps.calls == []
    assert [d["docstatus"] for d in erpnext.keyed()] == [0]

    result = client.insert_and_submit("Sales Order", KEY, ORDER_BODY, TotalsCheck())
    assert isinstance(result, Submitted)
    assert erpnext.submits == 2
    assert [d["docstatus"] for d in erpnext.keyed()] == [1]


def test_submit_committed_after_its_lookup_is_not_sent_again() -> None:
    erpnext = FakeErpNext()
    erpnext.submit_faults = [Fault.TIMEOUT_THEN_LATE_COMMIT]
    client = make_client(erpnext)

    with pytest.raises(ErpNextOutcomeUnknownError):
        client.insert_and_submit("Sales Order", KEY, ORDER_BODY, TotalsCheck())
    result = client.insert_and_submit("Sales Order", KEY, ORDER_BODY, TotalsCheck())

    assert isinstance(result, Submitted)
    assert erpnext.submits == 1
    assert [d["docstatus"] for d in erpnext.keyed()] == [1]


def test_submit_validation_error_is_raised_without_retry() -> None:
    erpnext = FakeErpNext()
    erpnext.submit_faults = [Fault.VALIDATION]

    with pytest.raises(ErpNextValidationError) as excinfo:
        submit(erpnext, TotalsCheck())

    assert excinfo.value.detail is not None
    assert "Jane Example" not in str(excinfo.value)
    assert erpnext.submits == 1
    assert [d["docstatus"] for d in erpnext.keyed()] == [0]


def test_submit_refused_after_another_write_submitted_it_returns_it() -> None:
    erpnext = FakeErpNext()

    def submitted_meanwhile(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            erpnext.docs[0]["docstatus"] = 1
            return httpx.Response(417, json=VALIDATION_BODY)
        return erpnext(request)

    result = make_client(submitted_meanwhile).insert_and_submit(
        "Sales Order", KEY, ORDER_BODY, TotalsCheck()
    )

    assert isinstance(result, Submitted)
    assert result.document["name"] == "SO-0001"


def test_submit_raises_when_the_draft_was_cancelled_meanwhile() -> None:
    erpnext = FakeErpNext()

    def cancel(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            erpnext.docs[0]["docstatus"] = 2
            return httpx.Response(502, json=SERVER_ERROR_BODY)
        return erpnext(request)

    with pytest.raises(ErpNextOutcomeUnknownError):
        make_client(cancel).insert_and_submit(
            "Sales Order", KEY, ORDER_BODY, TotalsCheck()
        )
    assert erpnext.submits == 0


def test_submit_finding_another_live_document_for_the_key_raises() -> None:
    erpnext = FakeErpNext()
    puts: list[httpx.Request] = []

    def replace(request: httpx.Request) -> httpx.Response:
        if request.method == "PUT":
            puts.append(request)
            erpnext.docs[0]["docstatus"] = 2
            erpnext.docs.append({**SUBMITTED, "name": "SO-0002"})
            return httpx.Response(502, json=SERVER_ERROR_BODY)
        return erpnext(request)

    with pytest.raises(ErpNextOutcomeUnknownError):
        make_client(replace).insert_and_submit(
            "Sales Order", KEY, ORDER_BODY, TotalsCheck()
        )
    assert len(puts) == 1


INSERT_FAULTS = [None, *Fault]
SUBMIT_FAULTS = [None, *Fault]


@pytest.mark.parametrize("insert_fault", INSERT_FAULTS)
@pytest.mark.parametrize("submit_fault", SUBMIT_FAULTS)
def test_no_fault_sequence_creates_two_documents_for_one_key(
    insert_fault: Fault | None, submit_fault: Fault | None
) -> None:
    erpnext = FakeErpNext()
    erpnext.insert_faults = [] if insert_fault is None else [insert_fault]
    erpnext.submit_faults = [] if submit_fault is None else [submit_fault]
    client = make_client(erpnext)

    # A later pass repeats the write after any error, as the worker will: one
    # pass per injected fault, plus the one that succeeds.
    passes = 3
    for _pass in range(passes):
        try:
            client.insert_and_submit("Sales Order", KEY, ORDER_BODY, TotalsCheck())
        except (ErpNextValidationError, ErpNextOutcomeUnknownError):
            continue
        break

    assert len(erpnext.keyed()) == 1
    assert [d["docstatus"] for d in erpnext.keyed()] == [1]


CLOSE_METHOD = "erpnext.selling.doctype.sales_order.sales_order.update_status"


def test_close_sales_order_calls_update_status_with_the_name_in_the_body() -> None:
    recorder = Recorder(httpx.Response(200, json={"message": None}))

    make_client(recorder).close_sales_order("SO-0001")

    (request,) = recorder.requests
    assert request.method == "POST"
    assert request.url.path == f"/api/method/{CLOSE_METHOD}"
    assert json.loads(request.content) == {"status": "Closed", "name": "SO-0001"}


def test_close_sales_order_is_not_retried_after_a_server_error() -> None:
    recorder = Recorder(httpx.Response(500, json=SERVER_ERROR_BODY))

    with pytest.raises(ErpNextHTTPError):
        make_client(recorder).close_sales_order("SO-0001")
    assert len(recorder.requests) == 1


def test_reopen_sales_order_sets_status_draft_as_desk_does() -> None:
    recorder = Recorder(httpx.Response(200, json={"message": None}))

    make_client(recorder).reopen_sales_order("SO-0001")

    (request,) = recorder.requests
    assert request.url.path == f"/api/method/{CLOSE_METHOD}"
    assert json.loads(request.content) == {"status": "Draft", "name": "SO-0001"}


def test_reopen_sales_order_is_not_retried_after_a_server_error() -> None:
    recorder = Recorder(httpx.Response(500, json=SERVER_ERROR_BODY))

    with pytest.raises(ErpNextHTTPError):
        make_client(recorder).reopen_sales_order("SO-0001")
    assert len(recorder.requests) == 1


def test_cancel_calls_frappe_cancel_with_the_name_in_the_body() -> None:
    recorder = Recorder(httpx.Response(200, json={"message": None}))

    make_client(recorder).cancel("Delivery Note", "DN-0001")

    (request,) = recorder.requests
    assert request.method == "POST"
    assert request.url.path == "/api/method/frappe.client.cancel"
    assert json.loads(request.content) == {
        "doctype": "Delivery Note",
        "name": "DN-0001",
    }


def test_cancel_is_not_retried_after_a_server_error() -> None:
    recorder = Recorder(httpx.Response(500, json=SERVER_ERROR_BODY))

    with pytest.raises(ErpNextHTTPError):
        make_client(recorder).cancel("Delivery Note", "DN-0001")
    assert len(recorder.requests) == 1


def test_delete_sends_delete_on_the_document() -> None:
    recorder = Recorder(httpx.Response(202, json={"message": "ok"}))

    make_client(recorder).delete("Delivery Note", "DN-0001")

    (request,) = recorder.requests
    assert request.method == "DELETE"
    assert request.url.raw_path == b"/api/resource/Delivery%20Note/DN-0001"


def test_delete_is_not_retried_after_a_server_error() -> None:
    recorder = Recorder(httpx.Response(500, json=SERVER_ERROR_BODY))

    with pytest.raises(ErpNextHTTPError):
        make_client(recorder).delete("Delivery Note", "DN-0001")
    assert len(recorder.requests) == 1


def test_insert_posts_the_document_and_returns_erpnext_answer() -> None:
    stored = {"name": "Customer-connector_key", "dt": "Customer"}
    recorder = Recorder(httpx.Response(200, json={"data": stored}))

    doc = make_client(recorder).insert("Custom Field", {"dt": "Customer"})

    assert doc == stored
    (request,) = recorder.requests
    assert request.method == "POST"
    assert request.url.raw_path == b"/api/resource/Custom%20Field"
    assert json.loads(request.content) == {"dt": "Customer"}


def test_insert_is_not_retried_after_a_server_error() -> None:
    recorder = Recorder(httpx.Response(500, json=SERVER_ERROR_BODY))

    with pytest.raises(ErpNextHTTPError):
        make_client(recorder).insert("Custom Field", {"dt": "Customer"})
    assert len(recorder.requests) == 1


def test_a_client_built_from_keys_sends_those_keys() -> None:
    recorder = Recorder(httpx.Response(200, json={"data": []}))
    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(recorder))
    client = ErpNextClient(
        ERPNEXT_URL, Secret("test-admin-key"), Secret("test-admin-secret"), http
    )

    client.get_list("Custom Field", fields=["name"])

    expected = "token test-admin-key:test-admin-secret"
    assert recorder.requests[0].headers.get("Authorization") == expected
