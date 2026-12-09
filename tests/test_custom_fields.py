import json
from http import HTTPStatus

import httpx
import pytest
from custom_field_site import ALL_FIELDS, DUPLICATE_BODY, FakeSite, stored_row
from helpers import ERPNEXT_URL, make_config

from shopify_erpnext_connector.custom_fields import (
    CUSTOM_FIELDS,
    FIELD_DEFINITIONS,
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
    refusal = httpx.Response(HTTPStatus.INTERNAL_SERVER_ERROR, text="Bad Gateway")
    site = FakeSite(refuse={("Address", CONNECTOR_KEY_FIELD): refusal})

    outcomes = run(site)

    (failed,) = [o for o in outcomes if o.status is FieldStatus.FAILED]
    assert failed.doctype == "Address"
    assert failed.notes == ("POST erpnext.example.com /api/resource/Custom Field 500",)


def test_a_refused_lookup_creates_nothing() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        return httpx.Response(HTTPStatus.FORBIDDEN, json={})

    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(refuse))
    erpnext = ErpNextClient.from_config(make_config(), http, sleep=lambda _: None)

    with pytest.raises(ErpNextPermissionError):
        create_fields(erpnext)
