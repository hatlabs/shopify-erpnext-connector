import json
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from fractions import Fraction

import httpx
import pytest
from helpers import ERPNEXT_URL, make_config

from shopify_erpnext_connector.availability import (
    BIN_CHUNK_SIZE,
    BinQuantities,
    Part,
    Sellable,
    compute_build_to_order,
    compute_sellable,
    fetch_bins,
)
from shopify_erpnext_connector.erpnext import ErpNextClient, ErpNextError

WAREHOUSE = "Stores - TEST"

Handler = Callable[[httpx.Request], httpx.Response]


def bin_of(
    actual: float = 0,
    reserved: float = 0,
    reserved_for_production: float = 0,
    planned: float = 0,
) -> BinQuantities:
    return BinQuantities(
        actual=actual,
        reserved=reserved,
        reserved_for_production=reserved_for_production,
        planned=planned,
    )


def test_sellable_is_actual_less_reserved() -> None:
    assert compute_sellable(bin_of(actual=5, reserved=2), 0).sellable == 3


def test_sellable_is_floored_at_zero_when_reserved_exceeds_actual() -> None:
    assert compute_sellable(bin_of(actual=1, reserved=3), 0).sellable == 0


def test_sellable_subtracts_reserved_for_production() -> None:
    quantities = bin_of(actual=10, reserved=2, reserved_for_production=3)

    result = compute_sellable(quantities, 0)

    assert result.sellable == 5


def test_sellable_subtracts_unmirrored_orders() -> None:
    assert compute_sellable(bin_of(actual=5, reserved=1), 2).sellable == 2


def test_sellable_ignores_planned_quantity() -> None:
    assert compute_sellable(bin_of(actual=2, planned=10), 0).sellable == 2


def test_fractional_sellable_is_floored() -> None:
    assert compute_sellable(bin_of(actual=2.5, reserved=0.3), 0).sellable == 2


def test_float_noise_does_not_lose_a_unit() -> None:
    # In binary floats 2.3 - 0.1 - 0.2 is 1.9999999999999998.
    result = compute_sellable(
        bin_of(actual=2.3, reserved=0.1, reserved_for_production=0.2), 0
    )

    assert result.sellable == 2


def test_no_shortfall_when_stock_covers_demand() -> None:
    assert compute_sellable(bin_of(actual=5, reserved=5), 0).shortfall == 0


def test_shortfall_when_demand_exceeds_stock_without_a_work_order() -> None:
    result = compute_sellable(bin_of(actual=1, reserved=3), 0)

    assert result.shortfall == 2


def test_unmirrored_orders_count_toward_the_shortfall() -> None:
    assert compute_sellable(bin_of(actual=1, reserved=1), 2).shortfall == 2


def test_planned_quantity_covers_the_shortfall_but_not_sellable() -> None:
    result = compute_sellable(bin_of(actual=1, reserved=3, planned=2), 0)

    assert result.shortfall == 0
    assert result.sellable == 0


def test_fractional_shortfall_is_rounded_up() -> None:
    assert compute_sellable(bin_of(actual=1, reserved=1.5), 0).shortfall == 1


def test_production_reservations_beyond_stock_are_no_shortfall() -> None:
    result = compute_sellable(bin_of(actual=43, reserved_for_production=181), 0)

    assert result.shortfall == 0
    assert result.sellable == 0


def test_orders_count_against_what_work_orders_leave() -> None:
    quantities = bin_of(actual=2, reserved=3, reserved_for_production=10)

    result = compute_sellable(quantities, 1)

    assert result.shortfall == 4


def test_an_order_racing_a_work_order_reservation_is_short() -> None:
    result = compute_sellable(bin_of(actual=10, reserved_for_production=10), 2)

    assert result.shortfall == 2
    assert result.sellable == 0


def test_orders_within_what_work_orders_leave_are_no_shortfall() -> None:
    quantities = bin_of(actual=10, reserved=3, reserved_for_production=5)

    assert compute_sellable(quantities, 2).shortfall == 0


def test_orders_beyond_stock_and_planned_give_the_shortfall() -> None:
    result = compute_sellable(bin_of(actual=1, reserved=3, planned=1), 2)

    assert result.shortfall == 3


def test_fractional_order_shortfall_is_rounded_up_past_production() -> None:
    quantities = bin_of(actual=4.5, reserved=1.5, reserved_for_production=4.2)

    assert compute_sellable(quantities, 0).shortfall == 2


def test_planned_production_counts_before_work_orders_take_theirs() -> None:
    quantities = bin_of(actual=2, planned=5, reserved_for_production=4)

    assert compute_sellable(quantities, 4).shortfall == 1


def test_old_formula_truncates_and_goes_negative() -> None:
    quantities = bin_of(actual=1.9, reserved=3.7, reserved_for_production=5)

    result = compute_sellable(quantities, 0)

    assert result.old_formula == -2


def test_explanation_lists_the_quantities_used() -> None:
    result = compute_sellable(
        bin_of(actual=5, reserved=2, reserved_for_production=1, planned=4), 1
    )

    assert result.explanation() == {
        "actual_qty": 5,
        "reserved_qty": 2,
        "reserved_qty_for_production": 1,
        "planned_qty": 4,
        "unmirrored": 1,
        "sellable": 1,
        "shortfall": 0,
        "old_formula": 3,
    }


# Build-to-order items and their parts

X, Y = "TEST-BTO-X", "TEST-BTO-Y"
PART, OTHER_PART = "TEST-PART-1", "TEST-PART-2"


def one_each(*codes: str) -> tuple[Part, ...]:
    return tuple(Part(code, Fraction(1)) for code in codes)


def build(
    lists: Mapping[str, Sequence[Part]],
    bins: Mapping[str, BinQuantities],
    demand: Mapping[str, float] | None = None,
    unmirrored: Mapping[str, int] | None = None,
) -> dict[str, Sellable]:
    return compute_build_to_order(
        lists,
        bins,
        {code: Decimal(str(qty)) for code, qty in (demand or {}).items()},
        unmirrored or {},
    )


def test_no_finished_stock_sells_what_the_parts_allow() -> None:
    result = build({X: one_each(PART)}, {X: bin_of(), PART: bin_of(actual=4)})

    assert result[X].sellable == 4


def test_finished_stock_adds_to_what_the_parts_allow() -> None:
    result = build({X: one_each(PART)}, {X: bin_of(actual=2), PART: bin_of(actual=4)})

    assert result[X].sellable == 6


def test_the_scarcest_part_limits_the_buildable_count() -> None:
    lists = {X: (Part(PART, Fraction(2)), Part(OTHER_PART, Fraction(1)))}
    bins = {X: bin_of(), PART: bin_of(actual=7), OTHER_PART: bin_of(actual=5)}

    result = build(lists, bins)

    assert result[X].sellable == 3


def test_siblings_sharing_a_part_each_show_the_whole_pool() -> None:
    lists = {X: one_each(PART), Y: one_each(PART)}
    bins = {X: bin_of(), Y: bin_of(), PART: bin_of(actual=5)}

    result = build(lists, bins)

    assert (result[X].sellable, result[Y].sellable) == (5, 5)


def test_a_siblings_order_without_a_work_order_takes_from_the_pool() -> None:
    lists = {X: one_each(PART), Y: one_each(PART)}
    bins = {X: bin_of(), Y: bin_of(reserved=1), PART: bin_of(actual=5)}

    result = build(lists, bins, demand={Y: 1})

    assert (result[X].sellable, result[Y].sellable) == (4, 4)


def test_a_siblings_unmirrored_order_takes_from_the_pool() -> None:
    lists = {X: one_each(PART), Y: one_each(PART)}
    bins = {X: bin_of(), Y: bin_of(), PART: bin_of(actual=5)}

    result = build(lists, bins, unmirrored={Y: 1})

    assert (result[X].sellable, result[Y].sellable) == (4, 4)


def test_a_part_sold_on_its_own_shows_what_build_demand_leaves() -> None:
    bins = {X: bin_of(reserved=1), PART: bin_of(actual=3)}

    result = build({X: one_each(PART)}, bins, demand={X: 1})

    assert result[PART].sellable == 2
    assert result[PART].shortfall == 0


def test_an_unmirrored_order_of_a_part_lowers_the_buildable_count() -> None:
    bins = {X: bin_of(), PART: bin_of(actual=3)}

    result = build({X: one_each(PART)}, bins, unmirrored={PART: 1})

    assert result[X].sellable == 2
    assert result[PART].sellable == 2


def test_a_parts_own_sales_orders_lower_the_buildable_count() -> None:
    bins = {X: bin_of(), PART: bin_of(actual=3, reserved=1)}

    result = build({X: one_each(PART)}, bins)

    assert result[X].sellable == 2


def test_a_work_order_counts_only_what_its_parts_can_become() -> None:
    # A Work Order for 5 reserves 5 parts of the 3 in stock.
    bins = {X: bin_of(planned=5), PART: bin_of(actual=3, reserved_for_production=5)}

    result = build({X: one_each(PART)}, bins)

    assert result[X].sellable == 3


def test_a_siblings_short_work_order_never_hides_finished_units() -> None:
    lists = {X: one_each(PART), Y: one_each(PART)}
    bins = {
        X: bin_of(planned=2),
        Y: bin_of(actual=2),
        PART: bin_of(reserved_for_production=2),
    }

    result = build(lists, bins)

    assert result[Y].sellable == 2
    assert result[X].sellable == 0


def test_the_buildable_count_is_floored_after_dividing() -> None:
    # 26.4 m of wire per BOM of 80 units: 0.33 m per unit.
    wire = Part(PART, Fraction(Decimal("26.4")) / 80)
    bins = {X: bin_of(), PART: bin_of(actual=0.99)}

    result = build({X: (wire,)}, bins)

    assert result[X].sellable == 3


def test_a_third_per_unit_is_not_lost_to_rounding() -> None:
    part = Part(PART, Fraction(2, 3))
    bins = {X: bin_of(), PART: bin_of(actual=2)}

    assert build({X: (part,)}, bins)[X].sellable == 3


@pytest.mark.parametrize(
    ("step", "x_bin", "part_bin", "demand", "unmirrored"),
    [
        ("sold in Shopify", bin_of(), bin_of(actual=3), 0, 1),
        ("Sales Order booked", bin_of(reserved=1), bin_of(actual=3), 1, 0),
        (
            "Work Order submitted",
            bin_of(reserved=1, planned=1),
            bin_of(actual=3, reserved_for_production=1),
            1,
            0,
        ),
        ("Manufacture booked", bin_of(actual=1, reserved=1), bin_of(actual=2), 1, 0),
        ("Delivery Note submitted", bin_of(), bin_of(actual=2), 0, 0),
    ],
)
def test_each_step_of_an_orders_lifecycle_keeps_the_values(
    step: str,
    x_bin: BinQuantities,
    part_bin: BinQuantities,
    demand: float,
    unmirrored: int,
) -> None:
    # One unit of X sold from parts for 3: Shopify shows 2 from the sale on.
    lists = {X: one_each(PART), Y: one_each(PART)}
    bins = {X: x_bin, Y: bin_of(), PART: part_bin}

    result = build(lists, bins, demand={X: demand}, unmirrored={X: unmirrored})

    assert (result[X].sellable, result[Y].sellable, result[PART].sellable) == (
        2,
        2,
        2,
    ), step
    assert result[X].shortfall == 0, step


def test_an_order_whose_work_order_is_short_of_parts_is_an_oversell() -> None:
    bins = {
        X: bin_of(reserved=1, planned=1),
        PART: bin_of(reserved_for_production=1),
    }

    result = build({X: one_each(PART)}, bins, demand={X: 1})

    assert result[X].shortfall == 1
    assert result[PART].shortfall == 0


def test_demand_beyond_what_the_parts_allow_is_an_oversell() -> None:
    bins = {X: bin_of(), PART: bin_of(actual=1)}

    result = build({X: one_each(PART)}, bins, demand={X: 2}, unmirrored={X: 1})

    assert result[X].shortfall == 2
    assert result[X].sellable == 0


def test_a_backed_work_order_and_a_short_order_count_their_deficit_once() -> None:
    # One order has a Work Order whose parts are reserved; the other has none
    # and no parts are left for it.
    bins = {
        X: bin_of(reserved=2, planned=1),
        PART: bin_of(actual=1, reserved_for_production=1),
    }

    assert build({X: one_each(PART)}, bins, demand={X: 2})[X].shortfall == 1


def test_demand_within_finished_stock_and_parts_is_no_oversell() -> None:
    bins = {X: bin_of(actual=1), PART: bin_of(actual=2)}

    assert build({X: one_each(PART)}, bins, demand={X: 3})[X].shortfall == 0


def test_a_parts_own_oversell_keeps_the_finished_stock_rule() -> None:
    bins = {X: bin_of(), PART: bin_of(actual=1, reserved=1)}

    result = build({X: one_each(PART)}, bins, unmirrored={PART: 1})

    assert result[PART].shortfall == 1


def test_the_explanation_names_the_limiting_part_and_its_pool() -> None:
    lists = {X: (Part(PART, Fraction(1)), Part(OTHER_PART, Fraction(2)))}
    bins = {
        X: bin_of(actual=1, reserved=2),
        PART: bin_of(actual=9),
        OTHER_PART: bin_of(actual=7),
    }

    result = build(lists, bins, demand={X: 2})

    assert result[X].explanation() == {
        "actual_qty": 1,
        "reserved_qty": 2,
        "reserved_qty_for_production": 0,
        "planned_qty": 0,
        "unmirrored": 0,
        "demand": 2,
        "own_term": -1,
        "limiting_part": OTHER_PART,
        "limiting_part_pool": 5,
        "buildable": 2,
        "sellable": 2,
        "shortfall": 0,
        "old_formula": -1,
    }
    assert result[PART].explanation()["pool"] == 8


class Recorder:
    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)

    def filters(self, index: int) -> list[list[object]]:
        return json.loads(self.requests[index].url.params["filters"])


def erpnext_client(handler: Handler) -> ErpNextClient:
    http = httpx.Client(base_url=ERPNEXT_URL, transport=httpx.MockTransport(handler))
    return ErpNextClient.from_config(make_config(), http, sleep=lambda _: None)


def bin_row(code: str, actual: float, reserved: float = 0) -> dict[str, object]:
    return {
        "item_code": code,
        "actual_qty": actual,
        "reserved_qty": reserved,
        "reserved_qty_for_production": 0,
        "planned_qty": 0,
    }


def rows(*bins: dict[str, object]) -> httpx.Response:
    return httpx.Response(200, json={"data": list(bins)})


def test_fetch_bins_reads_the_bins_of_the_items_in_the_warehouse() -> None:
    recorder = Recorder(rows(bin_row("TEST-ITEM-001", 5.0, 2)))

    bins = fetch_bins(erpnext_client(recorder), ["TEST-ITEM-001"], WAREHOUSE)

    assert bins == {"TEST-ITEM-001": bin_of(actual=5, reserved=2)}
    request = recorder.requests[0]
    assert request.url.path == "/api/resource/Bin"
    assert json.loads(request.url.params["fields"]) == [
        "item_code",
        "actual_qty",
        "reserved_qty",
        "reserved_qty_for_production",
        "planned_qty",
    ]
    assert recorder.filters(0) == [
        ["warehouse", "=", WAREHOUSE],
        ["item_code", "in", ["TEST-ITEM-001"]],
    ]


def test_item_without_a_bin_gets_zero_quantities() -> None:
    recorder = Recorder(rows())

    bins = fetch_bins(erpnext_client(recorder), ["TEST-ITEM-001"], WAREHOUSE)

    assert bins == {"TEST-ITEM-001": bin_of()}


def test_fetch_bins_of_no_items_sends_no_request() -> None:
    recorder = Recorder()

    assert fetch_bins(erpnext_client(recorder), [], WAREHOUSE) == {}
    assert recorder.requests == []


def test_fetch_bins_splits_a_long_item_list_into_chunks() -> None:
    codes = [f"TEST-ITEM-{n:03}" for n in range(BIN_CHUNK_SIZE + 1)]
    recorder = Recorder(rows(bin_row(codes[0], 1)), rows(bin_row(codes[-1], 2)))

    bins = fetch_bins(erpnext_client(recorder), codes, WAREHOUSE)

    assert len(recorder.requests) == 2
    assert recorder.filters(0)[1] == ["item_code", "in", codes[:BIN_CHUNK_SIZE]]
    assert recorder.filters(1)[1] == ["item_code", "in", codes[BIN_CHUNK_SIZE:]]
    assert bins[codes[0]] == bin_of(actual=1)
    assert bins[codes[-1]] == bin_of(actual=2)
    assert len(bins) == len(codes)


@pytest.mark.parametrize(
    "row",
    [
        {**bin_row("TEST-ITEM-001", 1), "item_code": None},
        {**bin_row("TEST-ITEM-001", 1), "actual_qty": "5"},
        {**bin_row("TEST-ITEM-001", 1), "reserved_qty": True},
        {"item_code": "TEST-ITEM-001", "actual_qty": 1},
    ],
)
def test_fetch_bins_rejects_an_unexpected_row(row: dict[str, object]) -> None:
    recorder = Recorder(rows(row))

    with pytest.raises(ErpNextError):
        fetch_bins(erpnext_client(recorder), ["TEST-ITEM-001"], WAREHOUSE)
