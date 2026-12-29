import json
from collections.abc import Callable
from http import HTTPStatus

import httpx
import pytest
from custom_field_site import ALL_FIELDS, DUPLICATE_BODY, FakeSite, stored_row
from helpers import ERPNEXT_URL, make_config

from shopify_erpnext_connector.custom_fields import (
    BUILD_TO_ORDER_FIELD,
    COLUMN_NOTE,
    CUSTOM_FIELDS,
    FIELD_DEFINITIONS,
    UNKNOWN_NOTE,
    FieldOutcome,
    FieldStatus,
    create_fields,
)
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    ErpNextClient,
    ErpNextPermissionError,
)


def run(site: FakeSite) -> list[FieldOutcome]:
    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(site))
    erpnext = ErpNextClient.from_config(make_config(), http, sleep=lambda _: None)
    return create_fields(erpnext)


def test_every_listed_field_has_one_definition() -> None:
    listed = {field for fields in CUSTOM_FIELDS.values() for field in fields}

    assert listed == set(FIELD_DEFINITIONS)


def test_a_fresh_site_gets_every_field_with_its_properties() -> None:
    site = FakeSite()

    outcomes = run(site)

    assert outcomes == [
        FieldOutcome(doctype, field, FieldStatus.CREATED)
        for doctype, field in ALL_FIELDS
    ]
    assert site.inserts[0] == {
        "dt": "Sales Order",
        "fieldname": CONNECTOR_KEY_FIELD,
        "label": "Connector Key",
        "fieldtype": "Data",
        "unique": 1,
        "no_copy": 1,
        "read_only": 1,
        "permlevel": 0,
    }
    customer_id = next(
        body for body in site.inserts if body["fieldname"] == "shopify_customer_id"
    )
    assert customer_id == {
        "dt": "Customer",
        "fieldname": "shopify_customer_id",
        "label": "Shopify Customer Id",
        "fieldtype": "Data",
        "unique": 0,
        "no_copy": 0,
        "read_only": 1,
        "permlevel": 0,
    }
    assert [(b["dt"], b["fieldname"]) for b in site.inserts] == ALL_FIELDS


@pytest.mark.parametrize("doctype", ["Work Order", "Stock Entry"])
def test_manufacturing_keys_are_made_like_every_other_key(doctype: str) -> None:
    site = FakeSite()

    run(site)

    keys = {
        body["dt"]: {k: v for k, v in body.items() if k != "dt"}
        for body in site.inserts
        if body["fieldname"] == CONNECTOR_KEY_FIELD
    }
    assert keys[doctype] == keys["Sales Order"]


def test_build_to_order_is_an_editable_check_defaulting_to_off() -> None:
    site = FakeSite()

    run(site)

    (body,) = (b for b in site.inserts if b["fieldname"] == BUILD_TO_ORDER_FIELD)
    assert body == {
        "dt": "Item",
        "fieldname": BUILD_TO_ORDER_FIELD,
        "label": "Build to order",
        "fieldtype": "Check",
        "unique": 0,
        "no_copy": 0,
        "read_only": 0,
        "permlevel": 0,
        "default": "0",
    }


def test_journal_entry_gets_no_field() -> None:
    site = FakeSite()

    outcomes = run(site)

    assert "Journal Entry" not in {outcome.doctype for outcome in outcomes}
    assert "Journal Entry" not in {body["dt"] for body in site.inserts}


def test_existing_fields_are_looked_up_in_one_list() -> None:
    site = FakeSite()

    run(site)

    (request,) = site.lists
    filters = json.loads(request.url.params["filters"])
    assert filters == [
        ["dt", "in", list(CUSTOM_FIELDS)],
        ["fieldname", "in", list(FIELD_DEFINITIONS)],
    ]
    assert request.url.params["limit_page_length"] == "0"


def test_a_site_with_every_field_gets_nothing_new() -> None:
    site = FakeSite([stored_row(doctype, field) for doctype, field in ALL_FIELDS])

    outcomes = run(site)

    assert outcomes == [
        FieldOutcome(doctype, field, FieldStatus.EXISTS)
        for doctype, field in ALL_FIELDS
    ]
    assert site.inserts == []
    assert [
        (read.url.path.removeprefix("/api/resource/"), read.url.params["fields"])
        for read in site.reads
    ] == [(doctype, json.dumps([field])) for doctype, field in ALL_FIELDS]


def test_an_existing_field_whose_column_cannot_be_read_is_unknown() -> None:
    field = ("Customer", CONNECTOR_KEY_FIELD)
    site = FakeSite(
        [stored_row(doctype, name) for doctype, name in ALL_FIELDS],
        without_column=frozenset({field}),
    )

    outcomes = run(site)

    assert (
        FieldOutcome(*field, FieldStatus.UNKNOWN, ("Unknown column", COLUMN_NOTE))
        in outcomes
    )
    assert site.inserts == []


def test_an_existing_field_on_a_doctype_the_key_cannot_read_still_exists() -> None:
    site = FakeSite(
        [
            stored_row(doctype, field, permlevel=int(doctype == "Sales Order"))
            for doctype, field in ALL_FIELDS
        ]
    )

    def refuse_sales_orders(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/resource/Sales Order":
            return httpx.Response(HTTPStatus.FORBIDDEN, json={})
        return site(request)

    http = httpx.Client(
        base_url=ERPNEXT_URL, transport=httpx.MockTransport(refuse_sales_orders)
    )
    erpnext = ErpNextClient.from_config(make_config(), http, sleep=lambda _: None)

    outcomes = create_fields(erpnext)

    assert outcomes == [
        FieldOutcome(
            doctype,
            field,
            FieldStatus.EXISTS,
            ("permlevel is 1, not 0",) if doctype == "Sales Order" else (),
        )
        for doctype, field in ALL_FIELDS
    ]


def test_an_existing_field_that_differs_is_left_and_its_differences_named() -> None:
    site = FakeSite(
        [stored_row("Sales Order", "shopify_order_id", fieldtype="Data", permlevel=1)]
    )

    outcomes = run(site)

    assert (
        FieldOutcome(
            "Sales Order",
            "shopify_order_id",
            FieldStatus.EXISTS,
            ("fieldtype is Data, not Small Text", "permlevel is 1, not 0"),
        )
        in outcomes
    )
    created = [(b["dt"], b["fieldname"]) for b in site.inserts]
    assert ("Sales Order", "shopify_order_id") not in created
    assert len(created) == len(ALL_FIELDS) - 1


def test_a_field_of_the_same_name_on_another_doctype_does_not_count() -> None:
    site = FakeSite([stored_row("Item", CONNECTOR_KEY_FIELD)])

    outcomes = run(site)

    assert {outcome.status for outcome in outcomes} == {FieldStatus.CREATED}


@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(HTTPStatus.EXPECTATION_FAILED, json=DUPLICATE_BODY),
        httpx.Response(HTTPStatus.CONFLICT, json=DUPLICATE_BODY),
    ],
)
def test_a_refused_create_is_reported_and_the_rest_still_tried(
    refusal: httpx.Response,
) -> None:
    site = FakeSite(refuse={("Customer", CONNECTOR_KEY_FIELD): refusal})

    outcomes = run(site)

    assert (
        FieldOutcome(
            "Customer",
            CONNECTOR_KEY_FIELD,
            FieldStatus.FAILED,
            ("Duplicate values in Connector Key",),
        )
        in outcomes
    )
    assert len(site.inserts) == len(ALL_FIELDS)
    assert len(site.rows) == len(ALL_FIELDS) - 1


def test_a_refusal_without_frappe_messages_names_the_status() -> None:
    refusal = httpx.Response(HTTPStatus.EXPECTATION_FAILED, text="Bad Request")
    site = FakeSite(refuse={("Address", CONNECTOR_KEY_FIELD): refusal})

    outcomes = run(site)

    (failed,) = [o for o in outcomes if o.status is FieldStatus.FAILED]
    assert failed.doctype == "Address"
    assert failed.notes == ("POST erpnext.example.com /api/resource/Custom Field 417",)


STATUS_LINE = "POST erpnext.example.com /api/resource/Custom Field 417"


@pytest.mark.parametrize(
    ("server_messages", "notes"),
    [
        ("not json", (STATUS_LINE,)),
        (json.dumps({"message": "Duplicate values"}), (STATUS_LINE,)),
        (json.dumps(["Plain refusal"]), ("Plain refusal",)),
        (json.dumps([json.dumps({"title": "Refused"})]), (STATUS_LINE,)),
        (json.dumps([]), (STATUS_LINE,)),
        (json.dumps([json.dumps({"message": ""}), ""]), (STATUS_LINE,)),
    ],
    ids=[
        "not-json",
        "an-object",
        "a-plain-string",
        "no-message",
        "an-empty-list",
        "empty-messages",
    ],
)
def test_a_refusal_falls_back_on_what_frappe_messages_hold(
    server_messages: str, notes: tuple[str, ...]
) -> None:
    refusal = httpx.Response(
        HTTPStatus.EXPECTATION_FAILED, json={"_server_messages": server_messages}
    )
    site = FakeSite(refuse={("Address", CONNECTOR_KEY_FIELD): refusal})

    outcomes = run(site)

    assert (
        FieldOutcome("Address", CONNECTOR_KEY_FIELD, FieldStatus.FAILED, notes)
        in outcomes
    )
    assert len(site.inserts) == len(ALL_FIELDS)
    assert len(site.rows) == len(ALL_FIELDS) - 1


def timeout() -> httpx.TransportError:
    return httpx.ReadTimeout("timed out")


def server_error() -> httpx.Response:
    return httpx.Response(HTTPStatus.BAD_GATEWAY, text="Bad Gateway")


@pytest.mark.parametrize("failure", [timeout, server_error])
def test_a_create_that_committed_before_failing_is_reported_created(
    failure: Callable[[], httpx.Response | httpx.TransportError],
) -> None:
    field = ("Customer", CONNECTOR_KEY_FIELD)
    site = FakeSite(refuse={field: failure()}, commit_refused=frozenset({field}))

    outcomes = run(site)

    assert FieldOutcome(*field, FieldStatus.CREATED) in outcomes
    assert len(site.inserts) == len(ALL_FIELDS)
    (read,) = site.reads
    assert read.url.path == "/api/resource/Customer"
    assert json.loads(read.url.params["fields"]) == [CONNECTOR_KEY_FIELD]
    assert read.url.params["limit_page_length"] == "1"


@pytest.mark.parametrize("failure", [timeout, server_error])
def test_a_create_that_committed_its_row_but_not_its_column_is_unknown(
    failure: Callable[[], httpx.Response | httpx.TransportError],
) -> None:
    field = ("Customer", CONNECTOR_KEY_FIELD)
    site = FakeSite(
        refuse={field: failure()},
        commit_refused=frozenset({field}),
        without_column=frozenset({field}),
    )

    outcomes = run(site)

    (unknown,) = [o for o in outcomes if o.status is FieldStatus.UNKNOWN]
    assert (unknown.doctype, unknown.fieldname) == field
    assert unknown.notes[-2:] == ("Unknown column", UNKNOWN_NOTE)


@pytest.mark.parametrize(
    ("failure", "error"),
    [
        (
            timeout,
            "POST erpnext.example.com /api/resource/Custom Field failed: ReadTimeout",
        ),
        (server_error, "POST erpnext.example.com /api/resource/Custom Field 502"),
    ],
)
def test_a_create_that_did_not_commit_before_failing_has_an_unknown_outcome(
    failure: Callable[[], httpx.Response | httpx.TransportError], error: str
) -> None:
    field = ("Customer", CONNECTOR_KEY_FIELD)
    site = FakeSite(refuse={field: failure()})

    outcomes = run(site)

    assert FieldOutcome(*field, FieldStatus.UNKNOWN, (error, UNKNOWN_NOTE)) in outcomes
    assert len(site.inserts) == len(ALL_FIELDS)
    assert len(site.lists) == 2


def test_an_unknown_create_keeps_frappes_messages() -> None:
    field = ("Customer", CONNECTOR_KEY_FIELD)
    body = {"_server_messages": json.dumps([json.dumps({"message": "Lock timeout"})])}
    site = FakeSite(
        refuse={field: httpx.Response(HTTPStatus.INTERNAL_SERVER_ERROR, json=body)}
    )

    outcomes = run(site)

    assert (
        FieldOutcome(*field, FieldStatus.UNKNOWN, ("Lock timeout", UNKNOWN_NOTE))
        in outcomes
    )


def test_a_failed_lookup_after_an_unknown_create_leaves_it_unknown() -> None:
    field = ("Customer", CONNECTOR_KEY_FIELD)
    site = FakeSite(refuse={field: timeout()}, commit_refused=frozenset({field}))

    def only_the_first_lookup_answers(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and site.lists:
            return httpx.Response(HTTPStatus.SERVICE_UNAVAILABLE, text="down")
        return site(request)

    http = httpx.Client(
        base_url=ERPNEXT_URL,
        transport=httpx.MockTransport(only_the_first_lookup_answers),
    )
    erpnext = ErpNextClient.from_config(make_config(), http, sleep=lambda _: None)

    outcomes = create_fields(erpnext)

    (unknown,) = [o for o in outcomes if o.status is FieldStatus.UNKNOWN]
    assert (unknown.doctype, unknown.fieldname) == field
    assert unknown.notes == (
        "POST erpnext.example.com /api/resource/Custom Field failed: ReadTimeout",
        "GET erpnext.example.com /api/resource/Custom Field 503",
        UNKNOWN_NOTE,
    )


def test_a_refused_column_read_after_an_unknown_create_leaves_it_unknown() -> None:
    field = ("Sales Order", CONNECTOR_KEY_FIELD)
    site = FakeSite(refuse={field: timeout()}, commit_refused=frozenset({field}))

    def refuse_sales_orders(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/resource/Sales Order":
            return httpx.Response(HTTPStatus.FORBIDDEN, json={})
        return site(request)

    http = httpx.Client(
        base_url=ERPNEXT_URL, transport=httpx.MockTransport(refuse_sales_orders)
    )
    erpnext = ErpNextClient.from_config(make_config(), http, sleep=lambda _: None)

    outcomes = create_fields(erpnext)

    (unknown,) = [o for o in outcomes if o.status is FieldStatus.UNKNOWN]
    assert (unknown.doctype, unknown.fieldname) == field
    assert unknown.notes[-1] == UNKNOWN_NOTE


def test_a_refused_lookup_creates_nothing() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(HTTPStatus.FORBIDDEN, json={})

    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(refuse))
    erpnext = ErpNextClient.from_config(make_config(), http, sleep=lambda _: None)

    with pytest.raises(ErpNextPermissionError):
        create_fields(erpnext)
