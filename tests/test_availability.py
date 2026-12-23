import json
from collections.abc import Callable, Mapping, Sequence
from decimal import Decimal
from fractions import Fraction

import httpx
import pytest
from helpers import ERPNEXT_URL, make_config

from shopify_erpnext_connector.availability import (
    BIN_CHUNK_SIZE,
    NO_DEFAULT_BOM,
    NO_STOCK_PARTS,
    BinQuantities,
    Part,
    PartsList,
    PartsListUnusable,
    Sellable,
    compute_build_to_order,
    compute_sellable,
    fetch_bins,
    fetch_build_to_order_items,
    fetch_parts_list,
    in_cycles,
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


def test_items_whose_work_orders_share_a_short_part_each_have_an_oversell() -> None:
    bins = {
        X: bin_of(reserved=1, planned=1),
        Y: bin_of(reserved=1, planned=1),
        PART: bin_of(actual=1, reserved_for_production=2),
    }

    result = build({X: one_each(PART), Y: one_each(PART)}, bins, demand={X: 1, Y: 1})

    assert result[X].shortfall == 1
    assert result[Y].shortfall == 1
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


W, V = "TEST-BTO-W", "TEST-BTO-V"


def test_build_to_order_items_whose_lists_hold_each_other_are_a_cycle() -> None:
    lists = {
        W: one_each(X),
        X: one_each(Y, PART),
        Y: one_each(X),
        V: one_each(V),
        "TEST-BTO-Z": one_each(PART),
    }

    assert in_cycles(lists) == {X: [X, Y], Y: [X, Y], V: [V]}


def test_a_chain_of_build_to_order_items_is_no_cycle() -> None:
    assert in_cycles({W: one_each(X), X: one_each(Y), Y: one_each(PART)}) == {}


def test_a_sub_assemblys_orders_take_its_parts_from_one_sold_alone() -> None:
    lists = {X: one_each(Y), Y: one_each(PART)}
    bins = {X: bin_of(), Y: bin_of(reserved=3), PART: bin_of(actual=3)}

    result = build(lists, bins, demand={Y: 3})

    assert (result[X].sellable, result[Y].sellable, result[PART].sellable) == (
        0,
        0,
        0,
    )
    assert result[Y].shortfall == 0


def test_a_sub_assemblys_orders_take_the_parts_its_sibling_shares() -> None:
    lists = {X: one_each(Y), Y: one_each(PART), V: one_each(PART)}
    bins = {X: bin_of(), Y: bin_of(reserved=3), V: bin_of(), PART: bin_of(actual=3)}

    result = build(lists, bins, demand={Y: 3})

    assert result[V].sellable == 0
    assert result[Y].shortfall == 0


def test_orders_beyond_a_sub_assemblys_stock_take_its_parts() -> None:
    lists = {X: one_each(Y), Y: one_each(PART)}
    bins = {X: bin_of(reserved=2), Y: bin_of(), PART: bin_of(actual=3)}

    result = build(lists, bins, demand={X: 2})

    assert (result[X].sellable, result[Y].sellable, result[PART].sellable) == (
        0,
        1,
        1,
    )
    assert result[Y].explanation()["own_term"] == -2
    assert result[Y].shortfall == 0


def test_a_sub_assemblys_finished_stock_covers_its_users_orders_first() -> None:
    lists = {X: one_each(Y), Y: one_each(PART)}
    bins = {X: bin_of(reserved=2), Y: bin_of(actual=5), PART: bin_of(actual=4)}

    result = build(lists, bins, demand={X: 2})

    assert result[X].sellable == 3
    assert result[X].explanation()["buildable"] == 3
    assert result[Y].sellable == 7
    assert result[Y].explanation()["own_term"] == 3
    assert result[PART].sellable == 4
    assert (result[X].shortfall, result[Y].shortfall) == (0, 0)


def test_demand_at_the_top_of_a_chain_reaches_the_bottom_parts() -> None:
    lists = {W: one_each(X), X: one_each(Y), Y: (Part(PART, Fraction(2)),)}
    bins = {W: bin_of(reserved=2), X: bin_of(), Y: bin_of(), PART: bin_of(actual=7)}

    result = build(lists, bins, demand={W: 2})

    assert [result[code].sellable for code in (W, X, Y, PART)] == [0, 0, 1, 3]
    assert result[X].explanation()["own_term"] == -2
    assert result[Y].explanation()["own_term"] == -2


def test_a_sub_assembly_listed_before_its_user_still_takes_its_users_orders() -> None:
    # The worker passes the lists sorted by item code, and X sorts before Y.
    lists = {X: one_each(PART), Y: one_each(X)}
    bins = {X: bin_of(), Y: bin_of(reserved=2), PART: bin_of(actual=5)}

    result = build(lists, bins, demand={Y: 2})

    assert result[X].explanation()["own_term"] == -2
    assert result[PART].sellable == 3


def test_a_user_holding_two_of_a_sub_assembly_draws_two_per_unit() -> None:
    lists = {X: (Part(Y, Fraction(2)),), Y: one_each(PART)}
    bins = {X: bin_of(reserved=1), Y: bin_of(), PART: bin_of(actual=5)}

    result = build(lists, bins, demand={X: 1})

    assert result[Y].explanation()["own_term"] == -2
    assert result[PART].explanation()["pool"] == 3
    assert result[PART].sellable == 3


def test_a_sub_assembly_counted_as_a_part_lists_what_anothers_orders_leave() -> None:
    bins = {X: bin_of(reserved=5), Y: bin_of(actual=5)}

    result = build({X: one_each(Y)}, bins, demand={X: 5})

    assert (result[X].sellable, result[Y].sellable) == (0, 0)
    assert result[X].shortfall == 0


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


def bom_row(
    code: str | None, stock_qty: float, quantity: float = 1, name: str = "BOM-X-001"
) -> dict[str, object]:
    return {
        "name": name,
        "quantity": quantity,
        "item_code": code,
        "stock_qty": stock_qty,
    }


def item_row(code: str, is_stock_item: int = 1) -> dict[str, object]:
    return {"item_code": code, "is_stock_item": is_stock_item}


def test_build_to_order_items_are_the_items_ticked_in_erpnext() -> None:
    recorder = Recorder(rows({"item_code": X}, {"item_code": Y}))

    assert fetch_build_to_order_items(erpnext_client(recorder)) == {X, Y}
    assert recorder.requests[0].url.path == "/api/resource/Item"
    assert recorder.filters(0) == [["build_to_order", "=", 1]]


def test_a_parts_list_is_the_default_boms_stock_explosion_rows() -> None:
    recorder = Recorder(
        rows(bom_row(PART, 2, quantity=4), bom_row(OTHER_PART, 1, quantity=4)),
        rows(item_row(PART), item_row(OTHER_PART)),
    )

    found = fetch_parts_list(erpnext_client(recorder), X)

    assert found == PartsList(
        "BOM-X-001", (Part(PART, Fraction(1, 2)), Part(OTHER_PART, Fraction(1, 4)))
    )
    assert recorder.requests[0].url.path == "/api/resource/BOM"
    assert json.loads(recorder.requests[0].url.params["fields"]) == [
        "name",
        "quantity",
        "`tabBOM Explosion Item`.item_code",
        "`tabBOM Explosion Item`.stock_qty",
    ]
    assert recorder.filters(0) == [
        ["item", "=", X],
        ["is_active", "=", 1],
        ["is_default", "=", 1],
        ["docstatus", "=", 1],
    ]
    assert recorder.filters(1) == [["item_code", "in", [PART, OTHER_PART]]]


def test_a_parts_per_unit_quantity_divides_by_the_bom_quantity_exactly() -> None:
    recorder = Recorder(rows(bom_row(PART, 26.4, quantity=80)), rows(item_row(PART)))

    (wire,) = fetch_parts_list(erpnext_client(recorder), X).parts

    assert wire.per_unit == Fraction(33, 100)


def test_non_stock_rows_are_no_parts() -> None:
    recorder = Recorder(
        rows(bom_row(PART, 1), bom_row(OTHER_PART, 2)),
        rows(item_row(PART), item_row(OTHER_PART, is_stock_item=0)),
    )

    assert fetch_parts_list(erpnext_client(recorder), X).parts == one_each(PART)


def test_a_sub_assembly_taken_from_stock_is_one_part_read_no_further() -> None:
    # A do_not_explode line stays one explosion row; its own BOM is not read.
    assembly = "TEST-ASSEMBLY"
    recorder = Recorder(
        rows(bom_row(assembly, 1), bom_row(PART, 1)),
        rows(item_row(assembly), item_row(PART)),
    )

    parts = fetch_parts_list(erpnext_client(recorder), X).parts

    assert parts == one_each(assembly, PART)
    assert len(recorder.requests) == 2


def test_an_item_without_an_active_default_bom_is_unusable() -> None:
    recorder = Recorder(rows())

    with pytest.raises(PartsListUnusable) as raised:
        fetch_parts_list(erpnext_client(recorder), X)

    assert raised.value.reason == NO_DEFAULT_BOM


@pytest.mark.parametrize(
    "bom",
    [
        [bom_row(PART, 1)],
        # A BOM with no explosion rows lists once, without a child row.
        [bom_row(None, 0)],
    ],
)
def test_a_bom_without_stock_parts_is_unusable(bom: list[dict[str, object]]) -> None:
    recorder = Recorder(rows(*bom), rows(item_row(PART, is_stock_item=0)))

    with pytest.raises(PartsListUnusable) as raised:
        fetch_parts_list(erpnext_client(recorder), X)

    assert raised.value.reason == NO_STOCK_PARTS


def test_a_row_of_no_quantity_is_no_limit() -> None:
    recorder = Recorder(
        rows(bom_row(PART, 0), bom_row(OTHER_PART, 1)),
        rows(item_row(OTHER_PART)),
    )

    found = fetch_parts_list(erpnext_client(recorder), X)

    assert found.parts == one_each(OTHER_PART)


@pytest.mark.parametrize("doctype", ["BOM", "Item"])
def test_a_refused_read_makes_the_item_unusable(doctype: str) -> None:
    refused = httpx.Response(403, json={"exc_type": "PermissionError"})
    responses = [refused] if doctype == "BOM" else [rows(bom_row(PART, 1)), refused]
    recorder = Recorder(*responses)

    with pytest.raises(PartsListUnusable) as raised:
        fetch_parts_list(erpnext_client(recorder), X)

    assert doctype in raised.value.reason


def test_a_failed_bom_read_raises_an_erpnext_error() -> None:
    recorder = Recorder(*[httpx.Response(500, json={})] * 5)

    with pytest.raises(ErpNextError):
        fetch_parts_list(erpnext_client(recorder), X)


@pytest.mark.parametrize(
    "bom",
    [
        [bom_row(PART, 1), bom_row(OTHER_PART, 1, name="BOM-X-002")],
        [bom_row(PART, 1, quantity=0)],
        [{**bom_row(PART, 1), "stock_qty": "1"}],
        [{**bom_row(PART, 1), "item_code": 7}],
    ],
)
def test_an_unexpected_bom_row_raises_an_erpnext_error(
    bom: list[dict[str, object]],
) -> None:
    recorder = Recorder(rows(*bom), rows(item_row(PART), item_row(OTHER_PART)))

    with pytest.raises(ErpNextError):
        fetch_parts_list(erpnext_client(recorder), X)


def test_a_part_missing_from_the_item_list_raises_an_erpnext_error() -> None:
    recorder = Recorder(
        rows(bom_row(PART, 1), bom_row(OTHER_PART, 1)), rows(item_row(PART))
    )

    with pytest.raises(ErpNextError):
        fetch_parts_list(erpnext_client(recorder), X)
