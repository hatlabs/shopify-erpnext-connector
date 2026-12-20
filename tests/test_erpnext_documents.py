"""The fake ERPNext's return Sales Invoices, refund payments and Work Orders
behave as `docs/erpnext-semantics.md` records ERPNext's."""

import pytest
from erpnext_documents import FakeDocuments, fake_erpnext
from helpers import make_config

from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
    ErpNextHTTPError,
    Submitted,
)

ORIGINAL = "SI-0001"
ORIGINAL_ROW = f"{ORIGINAL}-I1"


@pytest.fixture
def documents() -> FakeDocuments:
    return FakeDocuments()


@pytest.fixture
def erpnext(documents: FakeDocuments) -> ErpNextClient:
    return fake_erpnext(make_config(), documents)


def submit(erpnext: ErpNextClient, doctype: str, key: str, body: Document) -> Document:
    submitted = erpnext.insert_and_submit(doctype, key, body, lambda _doc: True)
    assert isinstance(submitted, Submitted)
    return submitted.document


def invoice(erpnext: ErpNextClient) -> Document:
    """An unpaid invoice of 3 units at 10.00."""
    body: Document = {"items": [{"item_code": "ITEM", "qty": 3, "rate": 10.0}]}
    return submit(erpnext, "Sales Invoice", "original", body)


def credit_note(
    erpnext: ErpNextClient,
    qty: int = -1,
    rate: float = 10.0,
    *,
    key: str = "return",
    for_self: int | None = None,
    discount: float | None = None,
) -> Document:
    body: Document = {
        "is_return": 1,
        "return_against": ORIGINAL,
        "items": [
            {
                "item_code": "ITEM",
                "qty": qty,
                "rate": rate,
                "sales_invoice_item": ORIGINAL_ROW,
            }
        ],
    }
    if for_self is not None:
        body["update_outstanding_for_self"] = for_self
    if discount is not None:
        body["discount_amount"] = discount
    return submit(erpnext, "Sales Invoice", key, body)


def refund_payment(erpnext: ErpNextClient, allocated: float) -> Document:
    body: Document = {
        "payment_type": "Pay",
        "references": [
            {
                "reference_doctype": "Sales Invoice",
                "reference_name": "SI-0002",
                "allocated_amount": allocated,
            }
        ],
    }
    return submit(erpnext, "Payment Entry", "refund", body)


def test_a_return_for_itself_owes_its_total_back(
    erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    invoice(erpnext)

    returned = credit_note(erpnext, for_self=1)

    assert returned["grand_total"] == -10.0
    assert returned["outstanding_amount"] == -10.0
    assert documents.doc("Sales Invoice", ORIGINAL)["outstanding_amount"] == 30.0


def test_a_return_not_for_itself_lowers_an_unpaid_originals_outstanding(
    erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    invoice(erpnext)

    returned = credit_note(erpnext, for_self=0)

    assert returned["outstanding_amount"] == 0
    original = documents.doc("Sales Invoice", ORIGINAL)
    assert (original["outstanding_amount"], original["status"]) == (
        20.0,
        "Partly Paid",
    )


def test_a_return_above_the_originals_outstanding_is_for_itself(
    erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    invoice(erpnext)
    documents.doc("Sales Invoice", ORIGINAL)["outstanding_amount"] = 0.0

    returned = credit_note(erpnext, for_self=0)

    assert returned["update_outstanding_for_self"] == 1
    assert returned["outstanding_amount"] == -10.0
    assert documents.doc("Sales Invoice", ORIGINAL)["outstanding_amount"] == 0.0


@pytest.mark.parametrize(("discount", "total"), [(-3.0, -7.0), (3.0, -13.0)])
def test_a_discount_on_a_return_moves_its_total(
    erpnext: ErpNextClient, discount: float, total: float
) -> None:
    invoice(erpnext)

    assert credit_note(erpnext, discount=discount)["grand_total"] == total


def refusal(erpnext: ErpNextClient, qty: int, rate: float) -> str | None:
    invoice(erpnext)
    with pytest.raises(ErpNextHTTPError) as raised:
        credit_note(erpnext, qty, rate)
    assert raised.value.status == 417
    return None if raised.value.detail is None else raised.value.detail.exc_type


def test_a_positive_row_on_a_return_is_refused(erpnext: ErpNextClient) -> None:
    assert refusal(erpnext, 1, 10.0) == "ValidationError"


def test_a_linked_row_above_the_original_rate_is_refused(
    erpnext: ErpNextClient,
) -> None:
    assert refusal(erpnext, -1, 10.01) == "ValidationError"


def test_linked_rows_returning_more_than_was_billed_are_refused(
    erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    invoice(erpnext)
    credit_note(erpnext, -2)

    with pytest.raises(ErpNextHTTPError) as raised:
        credit_note(erpnext, -2, key="second")

    assert raised.value.detail is not None
    assert raised.value.detail.exc_type == "StockOverReturnError"
    assert len(documents.of("Sales Invoice")) == 2


def test_a_refund_payment_is_allocated_a_negative_amount(
    erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    invoice(erpnext)
    credit_note(erpnext, for_self=1)

    payment = refund_payment(erpnext, -10.0)

    assert payment[CONNECTOR_KEY_FIELD] == "refund"
    returned = documents.doc("Sales Invoice", "SI-0002")
    assert (returned["outstanding_amount"], returned["status"]) == (0.0, "Paid")


def test_a_positive_allocation_to_a_return_is_refused(
    erpnext: ErpNextClient, documents: FakeDocuments
) -> None:
    invoice(erpnext)
    credit_note(erpnext, for_self=1)

    with pytest.raises(ErpNextHTTPError):
        refund_payment(erpnext, 10.0)

    assert documents.of("Payment Entry") == []


# Work Orders

ITEM = "TEST-BTO-X"
PART = "TEST-PART"
BOM = "BOM-TEST-BTO-X-001"


def sales_order(erpnext: ErpNextClient, *quantities: int) -> Document:
    """A submitted Sales Order with a row of ITEM per quantity."""
    rows = [{"item_code": ITEM, "qty": q, "rate": 10.0} for q in quantities]
    return submit(erpnext, "Sales Order", "order", {"items": rows})


def work_order(
    order: Document, qty: float, *, row: int | None = 0, item: str = ITEM
) -> Document:
    rows = order["items"]
    assert isinstance(rows, list)
    return {
        "production_item": item,
        "bom_no": BOM,
        "qty": qty,
        "sales_order": order["name"],
        "sales_order_item": None if row is None else rows[row]["name"],
    }


@pytest.fixture
def manufacturing(documents: FakeDocuments) -> FakeDocuments:
    documents.boms[BOM] = {PART: 2}
    return documents


def refused_as(error: pytest.ExceptionInfo[ErpNextHTTPError]) -> str | None:
    assert error.value.status == 417
    assert error.value.detail is not None
    return error.value.detail.exc_type


def test_a_submitted_work_order_plans_its_output_and_reserves_its_parts(
    erpnext: ErpNextClient, manufacturing: FakeDocuments
) -> None:
    order = sales_order(erpnext, 2)
    submit(erpnext, "Work Order", "wo", work_order(order, 2))

    assert manufacturing.work_order_bins() == {
        ITEM: {"planned_qty": 2.0, "reserved_qty_for_production": 0.0},
        PART: {"planned_qty": 0.0, "reserved_qty_for_production": 4.0},
    }


def test_a_draft_moves_no_bin(
    erpnext: ErpNextClient, manufacturing: FakeDocuments
) -> None:
    erpnext.insert_once("Work Order", "wo", work_order(sales_order(erpnext, 1), 1))

    assert manufacturing.work_order_bins() == {}


@pytest.mark.parametrize("status", ["Stopped", "Completed", "Closed"])
def test_a_finished_work_order_moves_no_bin(
    erpnext: ErpNextClient, manufacturing: FakeDocuments, status: str
) -> None:
    done = submit(erpnext, "Work Order", "wo", work_order(sales_order(erpnext, 1), 1))
    manufacturing.set_work_order(done["name"], status=status)

    assert manufacturing.work_order_bins() == {}


def test_partial_output_leaves_the_rest_planned_and_reserved(
    erpnext: ErpNextClient, manufacturing: FakeDocuments
) -> None:
    done = submit(erpnext, "Work Order", "wo", work_order(sales_order(erpnext, 3), 3))
    manufacturing.set_work_order(done["name"], produced=1)

    bins = manufacturing.work_order_bins()
    assert bins[ITEM]["planned_qty"] == 2
    assert bins[PART]["reserved_qty_for_production"] == 4


@pytest.mark.parametrize(
    ("status", "exc_type"),
    [("Closed", "InvalidStatusError"), ("On Hold", "InvalidStatusError")],
)
def test_a_work_order_against_a_closed_or_held_order_is_refused(
    erpnext: ErpNextClient, manufacturing: FakeDocuments, status: str, exc_type: str
) -> None:
    order = sales_order(erpnext, 1)
    manufacturing.doc("Sales Order", order["name"])["status"] = status

    with pytest.raises(ErpNextHTTPError) as raised:
        erpnext.insert_once("Work Order", "wo", work_order(order, 1))

    assert refused_as(raised) == exc_type


def test_a_work_order_for_an_item_not_on_the_order_is_refused(
    erpnext: ErpNextClient, manufacturing: FakeDocuments
) -> None:
    order = sales_order(erpnext, 1)

    with pytest.raises(ErpNextHTTPError) as raised:
        erpnext.insert_once("Work Order", "wo", work_order(order, 1, item=PART))

    assert refused_as(raised) == "ValidationError"


@pytest.mark.parametrize(
    ("status", "produced", "accepted"),
    [
        ("Not Started", 0, False),
        ("Stopped", 0, False),
        ("Completed", 1, False),
        ("Closed", 0, True),
        ("Cancelled", 0, True),
    ],
)
def test_the_orders_submitted_work_orders_cap_a_new_one(
    erpnext: ErpNextClient,
    manufacturing: FakeDocuments,
    status: str,
    produced: int,
    accepted: bool,
) -> None:
    order = sales_order(erpnext, 1)
    first = submit(erpnext, "Work Order", "first", work_order(order, 1))
    if status == "Cancelled":
        manufacturing.cancel("Work Order", first["name"])
    else:
        manufacturing.set_work_order(first["name"], status=status, produced=produced)

    if accepted:
        submit(erpnext, "Work Order", "second", work_order(order, 1))
    else:
        with pytest.raises(ErpNextHTTPError) as raised:
            erpnext.insert_once("Work Order", "second", work_order(order, 1))
        assert refused_as(raised) == "OverProductionError"


def test_a_work_order_without_a_line_counts_against_the_cap(
    erpnext: ErpNextClient, manufacturing: FakeDocuments
) -> None:
    order = sales_order(erpnext, 2)
    submit(erpnext, "Work Order", "hand", work_order(order, 1, row=None))

    with pytest.raises(ErpNextHTTPError):
        erpnext.insert_once("Work Order", "too many", work_order(order, 2))
    submit(erpnext, "Work Order", "fits", work_order(order, 1))


def test_a_draft_is_refused_at_submit_once_others_reach_the_cap(
    erpnext: ErpNextClient, manufacturing: FakeDocuments
) -> None:
    order = sales_order(erpnext, 1)
    erpnext.insert_once("Work Order", "draft", work_order(order, 1))
    submit(erpnext, "Work Order", "other", work_order(order, 1))

    with pytest.raises(ErpNextHTTPError) as raised:
        submit(erpnext, "Work Order", "draft", work_order(order, 1))

    assert refused_as(raised) == "OverProductionError"
    assert manufacturing.of("Work Order")[0]["docstatus"] == 0


def test_a_draft_is_refused_at_submit_once_its_order_is_closed(
    erpnext: ErpNextClient, manufacturing: FakeDocuments
) -> None:
    order = sales_order(erpnext, 1)
    erpnext.insert_once("Work Order", "draft", work_order(order, 1))
    manufacturing.doc("Sales Order", order["name"])["status"] = "Closed"

    with pytest.raises(ErpNextHTTPError) as raised:
        submit(erpnext, "Work Order", "draft", work_order(order, 1))

    assert refused_as(raised) == "InvalidStatusError"
