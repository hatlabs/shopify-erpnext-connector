import json
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from helpers import ERPNEXT_URL, SHOP_DOMAIN, make_config, make_orders_config
from order_fixtures import (
    CUSTOMER_EMAIL,
    CUSTOMER_FIRST_NAME,
    CUSTOMER_LAST_NAME,
    CUSTOMER_STREET,
    FakeOrderShop,
    Node,
    agreement,
    fulfillment,
    order_gid,
    order_node,
    product_sale,
    shopify_time,
    transaction,
)

from shopify_erpnext_connector import intake
from shopify_erpnext_connector.config import Config
from shopify_erpnext_connector.erpnext import ErpNextClient, ErpNextError
from shopify_erpnext_connector.intake import (
    ORDER_POLL_OVERLAP,
    Classification,
    CustomerDataWithheld,
    EventStatus,
    Reread,
    Stream,
    held_order_ids,
    order_events,
    order_record,
    poll_orders,
    reread_order,
    stored_order,
)
from shopify_erpnext_connector.problems import (
    ProblemKind,
    StoredProblem,
    get_problem,
    open_problems,
    record_delivered,
)
from shopify_erpnext_connector.shopify import ShopifyClient, ShopifyError
from shopify_erpnext_connector.store import (
    OrderMode,
    open_store,
    order_settings,
    set_order_mode,
)
from shopify_erpnext_connector.store import (
    transaction as store_transaction,
)

CUTOVER = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
NOW = CUTOVER + timedelta(hours=1)
SECOND = timedelta(seconds=1)
MINUTE = timedelta(minutes=1)
HOUR = timedelta(hours=1)
TAG = "erpnext:SAL-ORD-2026-00001"
# The sale `agreement` gives an agreement made without sales.
ONE_SALE = product_sale(3, 1, "10.00")
SALES_ORDER = "SAL-ORD-2026-00001"


class FakeSalesOrders:
    """ERPNext's Sales Orders by name, with their `shopify_order_id`.

    With `down` every request answers 503.
    """

    def __init__(self) -> None:
        self.sales_orders: dict[str, str | None] = {}
        self.down = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            return httpx.Response(503, json={})
        assert request.url.path == "/api/resource/Sales Order"
        filters = json.loads(request.url.params["filters"])
        assert filters[0][:2] == ["name", "in"]
        names = filters[0][2]
        rows = [
            {"name": name, "shopify_order_id": order_id}
            for name, order_id in self.sales_orders.items()
            if name in names
        ]
        return httpx.Response(200, json={"data": rows})


class World:
    def __init__(self, path: Path) -> None:
        self.store = open_store(path)
        self.config: Config = replace(make_config(), orders=make_orders_config())
        self.shop = FakeOrderShop()
        self.erpnext = FakeSalesOrders()
        self.shopify_client = ShopifyClient(
            self.config,
            httpx.Client(
                base_url=f"https://{SHOP_DOMAIN}",
                transport=httpx.MockTransport(self.shop),
            ),
            sleep=lambda _: None,
        )
        self.erpnext_client = ErpNextClient.from_config(
            self.config,
            httpx.Client(
                base_url=ERPNEXT_URL, transport=httpx.MockTransport(self.erpnext)
            ),
            sleep=lambda _: None,
        )
        with store_transaction(self.store):
            set_order_mode(self.store, OrderMode.ON, CUTOVER)

    def poll(self, now: datetime = NOW) -> None:
        poll_orders(
            self.store,
            self.shopify_client,
            self.erpnext_client,
            self.config,
            order_settings(self.store),
            now,
        )

    def statuses(self, order_id: str) -> list[tuple[str, EventStatus]]:
        return [(e.key, e.status) for e in order_events(self.store, order_id)]

    def open_of(self, kind: ProblemKind) -> list[StoredProblem]:
        return [p for p in open_problems(self.store) if p.kind == kind]

    def ledger(self) -> list[tuple[object, ...]]:
        """The orders' classifications, their events and records."""
        queries = (
            "SELECT order_id, classification, classified_at, sales_order FROM orders",
            "SELECT * FROM order_events",
            "SELECT * FROM order_records",
        )
        rows: list[tuple[object, ...]] = []
        for query in queries:
            rows += self.store.execute(f"{query} ORDER BY 1, 2").fetchall()
        return rows

    def watermark(self) -> str | None:
        row = self.store.execute("SELECT updated_at FROM order_watermark").fetchone()
        return None if row is None else row[0]


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    world = World(tmp_path / "connector.sqlite3")
    yield world
    world.store.close()


def placed(
    n: int,
    at: datetime,
    *,
    updated_at: datetime | None = None,
    tags: tuple[str, ...] = (),
    cancelled_at: datetime | None = None,
    agreements: list[Node] | None = None,
    fulfillments: list[Node] | None = None,
) -> Node:
    """An order placed and paid at `at`."""
    return order_node(
        n,
        created_at=at,
        updated_at=updated_at or cancelled_at,
        tags=tags,
        cancelled_at=cancelled_at,
        agreements=agreements,
        transactions=[transaction(n, "SALE", "SUCCESS", at)],
        fulfillments=fulfillments,
    )


# Happy path


def test_a_new_order_becomes_its_events_connector_owned(world: World) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(
        order_node(
            1001,
            created_at=at,
            transactions=[transaction(2, "CAPTURE", "SUCCESS", at + 6 * SECOND)],
        )
    )

    world.poll()

    order = stored_order(world.store, "1001")
    assert order is not None
    assert order.classification is Classification.CONNECTOR_OWNED
    assert order.name == "#1001"
    events = order_events(world.store, "1001")
    assert [(e.source_id, e.state, e.stream, e.status) for e in events] == [
        (
            "gid://shopify/OrderAgreement/1001",
            "",
            Stream.ACCOUNTING,
            EventStatus.PENDING,
        ),
        (
            "gid://shopify/OrderTransaction/2",
            "SUCCESS",
            Stream.ACCOUNTING,
            EventStatus.PENDING,
        ),
    ]
    assert events[0].occurred_at == at
    assert [entry.action for entry in order_record(world.store, "1001")] == [
        "classified"
    ]
    assert open_problems(world.store) == []


def test_an_agreement_event_keeps_its_sales(world: World) -> None:
    at = CUTOVER + MINUTE
    sales = [product_sale(1, 2, "20.00"), product_sale(2, 1, "5.00")]
    world.shop.add(
        order_node(1001, created_at=at, agreements=[agreement(1, "ORDER", at, sales)])
    )

    world.poll()

    (event,) = order_events(world.store, "1001")
    assert event.data["sales"] == sales


def test_a_fulfillment_is_an_event_of_its_own_stream(world: World) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(
        order_node(1001, created_at=at, fulfillments=[fulfillment(5, "SUCCESS", at)])
    )

    world.poll()

    events = order_events(world.store, "1001")
    assert [(e.key, e.stream) for e in events] == [
        ("gid://shopify/OrderAgreement/1001", Stream.ACCOUNTING),
        ("gid://shopify/Fulfillment/5#SUCCESS", Stream.FULFILLMENT),
    ]


# Idempotence


def test_an_order_seen_in_two_overlapping_polls_adds_no_events(world: World) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE))
    world.poll()
    before = world.ledger()

    world.poll(NOW + SECOND)

    assert world.ledger() == before
    # The order's `updatedAt` did not move, so it is not read again in full.
    assert len(world.shop.order_reads) == 1


def test_replaying_the_same_responses_leaves_the_ledger_unchanged(
    world: World,
) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(
        placed(
            1001,
            at,
            cancelled_at=at + MINUTE,
            agreements=[
                agreement(1, "ORDER", at),
                agreement(2, "REFUND", at + MINUTE),
            ],
            fulfillments=[fulfillment(5, "SUCCESS", at)],
        )
    )
    world.poll()
    before = world.ledger()
    problems = open_problems(world.store)

    for i in range(3):
        # A tracking update moves `updatedAt` and nothing else the ledger keeps.
        world.shop.update(1001, at + (i + 2) * MINUTE)
        world.poll(NOW + i * SECOND)

    assert world.ledger() == before
    assert open_problems(world.store) == problems
    assert len(world.shop.order_reads) == 4


def test_a_payload_read_twice_with_the_same_content_is_stored_once(
    world: World,
) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE))
    world.poll()
    world.store.execute("UPDATE orders SET updated_at = '2000-01-01T00:00:00.000000Z'")

    world.poll(NOW + SECOND)

    assert len(world.shop.order_reads) == 2
    assert world.store.execute("SELECT count(*) FROM order_payloads").fetchone() == (1,)


# Ordering and state changes


def test_agreements_of_an_order_edited_before_its_first_sync_are_ordered(
    world: World,
) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(
        order_node(
            1001,
            created_at=at,
            updated_at=at + 2 * MINUTE,
            # Listed out of order: the ledger orders by occurrence.
            agreements=[
                agreement(3, "ORDER_EDIT", at + 2 * MINUTE),
                agreement(1, "ORDER", at),
                agreement(2, "ORDER_EDIT", at + MINUTE),
            ],
        )
    )

    world.poll()

    assert [e.key for e in order_events(world.store, "1001")] == [
        "gid://shopify/OrderAgreement/1",
        "gid://shopify/OrderEditAgreement/2",
        "gid://shopify/OrderEditAgreement/3",
    ]


def test_a_transaction_moving_from_pending_to_success_is_a_second_event(
    world: World,
) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(
        order_node(
            1001,
            created_at=at,
            transactions=[transaction(7, "SALE", "PENDING", at)],
        )
    )
    world.poll()

    world.shop.update(
        1001,
        at + MINUTE,
        transactions=[transaction(7, "SALE", "SUCCESS", at + MINUTE)],
    )
    world.poll(NOW + SECOND)

    assert [e.key for e in order_events(world.store, "1001")] == [
        "gid://shopify/OrderAgreement/1001",
        "gid://shopify/OrderTransaction/7#PENDING",
        "gid://shopify/OrderTransaction/7#SUCCESS",
    ]


def test_a_cancelled_fulfillment_is_a_new_event(world: World) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(
        order_node(1001, created_at=at, fulfillments=[fulfillment(5, "SUCCESS", at)])
    )
    world.poll()

    cancelled = at + 3 * MINUTE
    world.shop.update(
        1001, cancelled, fulfillments=[fulfillment(5, "CANCELLED", at, cancelled)]
    )
    world.poll(NOW + SECOND)

    events = [
        e for e in order_events(world.store, "1001") if e.stream is Stream.FULFILLMENT
    ]
    assert [(e.key, e.occurred_at) for e in events] == [
        ("gid://shopify/Fulfillment/5#SUCCESS", at),
        ("gid://shopify/Fulfillment/5#CANCELLED", cancelled),
    ]


def test_cancellation_without_refund_is_one_synthetic_event(world: World) -> None:
    at = CUTOVER + MINUTE
    cancelled = at + 5 * MINUTE
    world.shop.add(placed(1001, at, updated_at=cancelled, cancelled_at=cancelled))

    world.poll()
    world.shop.update(1001, cancelled + MINUTE)
    world.poll(NOW + SECOND)

    cancellations = [
        e for e in order_events(world.store, "1001") if e.kind == "CANCELLATION"
    ]
    assert len(cancellations) == 1
    (event,) = cancellations
    assert event.key == "gid://shopify/Order/1001#CANCELLED"
    assert event.occurred_at == cancelled
    assert event.data == {"reason": "CUSTOMER"}


# Manual events of connector-owned orders (step B1)


def test_later_changes_to_a_connector_owned_order_are_manual(world: World) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at))
    world.poll()

    refunded = at + 10 * MINUTE
    world.shop.update(
        1001,
        refunded,
        agreements=[
            agreement(1001, "ORDER", at),
            agreement(2, "REFUND", refunded, [product_sale(1, -1, "-10.00", "RETURN")]),
        ],
        transactions=[
            transaction(1001, "SALE", "SUCCESS", at),
            transaction(3, "REFUND", "SUCCESS", refunded),
        ],
    )
    world.poll(NOW + SECOND)

    assert world.statuses("1001") == [
        ("gid://shopify/OrderAgreement/1001", EventStatus.PENDING),
        ("gid://shopify/OrderTransaction/1001#SUCCESS", EventStatus.PENDING),
        ("gid://shopify/RefundAgreement/2", EventStatus.MANUAL),
        ("gid://shopify/OrderTransaction/3#SUCCESS", EventStatus.MANUAL),
    ]
    (problem,) = world.open_of(ProblemKind.MANUAL_ORDER_EVENT)
    assert problem.subject == "gid://shopify/RefundAgreement/2"
    assert problem.details["Order"] == "#1001"
    assert "gid://shopify/OrderTransaction/3#SUCCESS" in problem.details

    world.shop.update(1001, refunded + MINUTE)
    world.poll(NOW + 2 * SECOND)
    assert len(world.open_of(ProblemKind.MANUAL_ORDER_EVENT)) == 1


def test_a_manual_event_notice_resolves_once_its_email_is_delivered(
    world: World,
) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at, cancelled_at=at + MINUTE))
    world.poll()
    (problem,) = world.open_of(ProblemKind.MANUAL_ORDER_EVENT)

    record_delivered(world.store, problem)
    world.poll(NOW + SECOND)

    assert world.open_of(ProblemKind.MANUAL_ORDER_EVENT) == []
    entries = order_record(world.store, "1001")
    assert [e.action for e in entries] == ["classified", "manual"]
    assert entries[1].detail["events"] == ["gid://shopify/Order/1001#CANCELLED"]


# Pre-cutover orders


def test_a_pre_cutover_order_stores_its_events_without_problems(world: World) -> None:
    before = CUTOVER - timedelta(days=1)
    world.shop.add(
        placed(
            1001,
            before,
            updated_at=CUTOVER + MINUTE,
            fulfillments=[fulfillment(5, "SUCCESS", before + MINUTE)],
        )
    )

    world.poll()

    order = stored_order(world.store, "1001")
    assert order is not None
    assert order.classification is Classification.PRE_CUTOVER
    assert {status for _, status in world.statuses("1001")} == {EventStatus.SKIPPED}
    assert len(world.statuses("1001")) == 3
    assert open_problems(world.store) == []


def test_a_refund_on_a_pre_cutover_order_is_one_problem(world: World) -> None:
    before = CUTOVER - timedelta(days=1)
    world.shop.add(placed(1001, before, updated_at=CUTOVER + MINUTE))
    world.poll()

    refunded = CUTOVER + 10 * MINUTE
    world.shop.update(
        1001,
        refunded,
        agreements=[
            agreement(1001, "ORDER", before),
            agreement(2, "REFUND", refunded),
        ],
        transactions=[
            transaction(1001, "SALE", "SUCCESS", before),
            transaction(3, "REFUND", "SUCCESS", refunded),
        ],
    )
    for i in range(3):
        world.shop.update(1001, refunded + i * MINUTE)
        world.poll(NOW + i * SECOND)

    (problem,) = world.open_of(ProblemKind.PRE_CUTOVER_ORDER_EVENT)
    assert problem.subject == "gid://shopify/RefundAgreement/2"
    assert dict(world.statuses("1001"))["gid://shopify/RefundAgreement/2"] is (
        EventStatus.MANUAL
    )
    # The refund's money needs no separate notice: the agreement carries it.
    assert dict(world.statuses("1001"))["gid://shopify/OrderTransaction/3#SUCCESS"] is (
        EventStatus.SKIPPED
    )


def test_a_capture_on_a_pre_cutover_order_is_not_emailed(world: World) -> None:
    before = CUTOVER - timedelta(days=1)
    world.shop.add(
        order_node(
            1001,
            created_at=before,
            updated_at=CUTOVER + MINUTE,
            transactions=[transaction(2, "CAPTURE", "SUCCESS", CUTOVER + MINUTE)],
        )
    )

    world.poll()

    assert open_problems(world.store) == []


# ERPNext-first orders


def test_an_erpnext_first_order_whose_sales_order_exists_is_skipped(
    world: World,
) -> None:
    world.erpnext.sales_orders[SALES_ORDER] = None
    world.shop.add(placed(1001, CUTOVER + MINUTE, tags=("vip", TAG)))

    world.poll()

    order = stored_order(world.store, "1001")
    assert order is not None
    assert order.classification is Classification.ERPNEXT_FIRST
    assert order.sales_order == SALES_ORDER
    assert {status for _, status in world.statuses("1001")} == {EventStatus.SKIPPED}
    assert open_problems(world.store) == []


def test_an_erpnext_first_sales_order_carrying_this_order_is_fine(
    world: World,
) -> None:
    world.erpnext.sales_orders[SALES_ORDER] = "1001"
    world.shop.add(placed(1001, CUTOVER + MINUTE, tags=(TAG,)))

    world.poll()

    assert open_problems(world.store) == []


def test_an_erpnext_first_order_without_its_sales_order_is_flagged(
    world: World,
) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE, tags=(TAG,)))

    world.poll()
    world.poll(NOW + SECOND)

    (problem,) = world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER)
    assert problem.subject == "1001"
    assert problem.details["Sales Order"] == SALES_ORDER
    assert "not found" in problem.details["Reason"]
    assert {status for _, status in world.statuses("1001")} == {EventStatus.SKIPPED}


def test_an_erpnext_first_sales_order_of_another_order_is_flagged(
    world: World,
) -> None:
    world.erpnext.sales_orders[SALES_ORDER] = "999"
    world.shop.add(placed(1001, CUTOVER + MINUTE, tags=(TAG,)))

    world.poll()

    (problem,) = world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER)
    assert "999" in problem.details["Reason"]


def test_a_flagged_erpnext_first_order_clears_once_its_sales_order_appears(
    world: World,
) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE, tags=(TAG,)))
    world.poll()

    world.erpnext.sales_orders[SALES_ORDER] = None
    world.poll(NOW + SECOND)

    assert world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER) == []


def test_an_order_with_two_erpnext_first_tags_is_flagged(world: World) -> None:
    world.erpnext.sales_orders[SALES_ORDER] = "1001"
    other = "erpnext:SAL-ORD-2026-00002"
    world.shop.add(placed(1001, CUTOVER + MINUTE, tags=(TAG, other)))

    world.poll()

    (problem,) = world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER)
    assert problem.details["Sales Order"] == "(several tags)"
    assert "more than one" in problem.details["Reason"]


def test_a_removed_erpnext_first_tag_keeps_the_sales_order(world: World) -> None:
    world.erpnext.sales_orders[SALES_ORDER] = "1001"
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at, tags=(TAG,)))
    world.poll()

    world.shop.update(1001, at + MINUTE, tags=[])
    world.poll(NOW + SECOND)

    order = stored_order(world.store, "1001")
    assert order is not None
    assert order.classification is Classification.ERPNEXT_FIRST
    assert order.sales_order == SALES_ORDER
    (problem,) = world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER)
    assert problem.details["Sales Order"] == SALES_ORDER
    assert problem.details["Reason"] == (
        "The ERPNext-first tag was removed; the order stays ERPNext-first"
        " and will not be booked by the connector"
    )


def test_an_erpnext_outage_during_the_tag_check_defers_it(world: World) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE, tags=(TAG,)))
    world.erpnext.down = True
    with pytest.raises(ErpNextError):
        world.poll()
    assert stored_order(world.store, "1001") is not None

    world.erpnext.down = False
    world.poll(NOW + SECOND)
    world.poll(NOW + 2 * SECOND)

    (problem,) = world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER)
    assert problem.subject == "1001"


def test_a_shopify_failure_after_an_erpnext_first_order_defers_its_check(
    world: World,
) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE, tags=(TAG,)))
    world.shop.add(placed(1002, CUTOVER + 2 * MINUTE))
    world.shop.broken_orders.add("gid://shopify/Order/1002")
    with pytest.raises(ShopifyError):
        world.poll()
    assert stored_order(world.store, "1001") is not None

    world.shop.broken_orders.clear()
    world.poll(NOW + SECOND)

    (problem,) = world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER)
    assert problem.subject == "1001"


def test_the_tag_check_runs_when_customer_data_is_withheld(world: World) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE, tags=(TAG,)))
    world.shop.add(placed(1002, CUTOVER + 2 * MINUTE))
    world.shop.denied_orders.add("gid://shopify/Order/1002")

    world.poll()

    assert len(world.open_of(ProblemKind.ORDER_ACCESS)) == 1
    (problem,) = world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER)
    assert problem.subject == "1001"


def test_a_tag_added_before_any_booking_makes_the_order_erpnext_first(
    world: World,
) -> None:
    world.erpnext.sales_orders[SALES_ORDER] = None
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at))
    world.poll()

    world.shop.update(1001, at + MINUTE, tags=[TAG])
    world.poll(NOW + SECOND)

    order = stored_order(world.store, "1001")
    assert order is not None
    assert order.classification is Classification.ERPNEXT_FIRST
    assert order.sales_order == SALES_ORDER
    assert world.open_of(ProblemKind.ERPNEXT_FIRST_ORDER) == []
    assert {status for _, status in world.statuses("1001")} == {EventStatus.SKIPPED}
    assert [e.action for e in order_record(world.store, "1001")] == [
        "classified",
        "reclassified",
    ]


def test_classification_is_kept_once_an_event_was_applied(world: World) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at))
    world.poll()
    world.store.execute("UPDATE order_events SET status = 'applied'")

    world.shop.update(1001, at + MINUTE, tags=[TAG])
    world.poll(NOW + SECOND)

    order = stored_order(world.store, "1001")
    assert order is not None
    assert order.classification is Classification.CONNECTOR_OWNED


# The poll window


def test_without_a_watermark_the_poll_starts_at_the_cutover(world: World) -> None:
    world.poll()

    assert world.shop.searches == [f"updated_at:>='{shopify_time(CUTOVER)}'"]


def test_the_poll_overlaps_the_newest_order_read(world: World) -> None:
    updated = CUTOVER + 10 * MINUTE
    world.shop.add(placed(1001, CUTOVER + MINUTE, updated_at=updated))
    world.shop.add(placed(1002, CUTOVER + 2 * MINUTE))

    world.poll()
    world.poll(NOW + SECOND)

    assert world.watermark() is not None
    assert world.shop.searches[1] == (
        f"updated_at:>='{shopify_time(updated - ORDER_POLL_OVERLAP)}'"
    )


def test_the_watermark_never_moves_back(world: World) -> None:
    world.shop.add(placed(1001, CUTOVER + 10 * MINUTE))
    world.poll()
    newest = world.watermark()

    world.shop.add(placed(1002, CUTOVER + 10 * MINUTE - ORDER_POLL_OVERLAP / 2))
    world.poll(NOW + SECOND)

    assert world.watermark() == newest
    assert stored_order(world.store, "1002") is not None


def test_one_poll_reads_at_most_the_read_limit(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(intake, "ORDER_PAGE_SIZE", 10)
    for i in range(60):
        world.shop.add(placed(2000 + i, CUTOVER + (i + 1) * MINUTE))

    world.poll()

    assert intake.ORDER_READ_LIMIT == 50
    assert world.store.execute("SELECT count(*) FROM orders").fetchone() == (50,)
    assert len(world.shop.searches) == 5
    assert world.watermark() == "2026-12-07T10:50:00.000000Z"

    world.poll(NOW + SECOND)

    assert world.store.execute("SELECT count(*) FROM orders").fetchone() == (60,)
    assert len(world.shop.order_reads) == 60


def test_orders_changed_together_past_the_read_limit_are_all_read(
    world: World,
) -> None:
    for i in range(60):
        world.shop.add(placed(2000 + i, CUTOVER + MINUTE))

    world.poll()
    world.poll(NOW + SECOND)

    assert world.store.execute("SELECT count(*) FROM orders").fetchone() == (60,)
    assert len(world.shop.order_reads) == 60


def test_orders_and_agreements_are_paged_fully(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(intake, "ORDER_PAGE_SIZE", 2)
    monkeypatch.setattr(intake, "AGREEMENT_PAGE_SIZE", 1)
    monkeypatch.setattr(intake, "SALE_PAGE_SIZE", 2)
    at = CUTOVER + MINUTE
    sales = [product_sale(i, 1, "1.00") for i in range(5)]
    for n in range(1001, 1004):
        world.shop.add(placed(n, at + (n - 1000) * SECOND))
    world.shop.add(
        order_node(
            1004,
            created_at=at,
            updated_at=at + MINUTE,
            agreements=[
                agreement(1, "ORDER", at, sales),
                agreement(2, "ORDER_EDIT", at + SECOND, sales[:3]),
                agreement(3, "ORDER_EDIT", at + 2 * SECOND),
            ],
        )
    )

    world.poll()

    assert len(world.store.execute("SELECT * FROM orders").fetchall()) == 4
    events = order_events(world.store, "1004")
    assert [e.data["sales"] for e in events] == [sales, sales[:3], [ONE_SALE]]


# Failures and personal data


def test_withheld_customer_data_stops_intake_with_one_problem(world: World) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE))
    world.shop.customers_denied = True

    world.poll()
    world.poll(NOW + SECOND)

    (problem,) = world.open_of(ProblemKind.ORDER_ACCESS)
    assert problem.subject == SHOP_DOMAIN
    assert stored_order(world.store, "1001") is None
    assert world.watermark() is None

    world.shop.customers_denied = False
    world.poll(NOW + 2 * SECOND)

    assert world.open_of(ProblemKind.ORDER_ACCESS) == []
    assert stored_order(world.store, "1001") is not None


def test_a_shopify_outage_ends_intake_with_an_error(world: World) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE))
    world.shop.down = True

    with pytest.raises(ShopifyError):
        world.poll()

    assert stored_order(world.store, "1001") is None


def too_many_transactions(n: int, at: datetime) -> Node:
    return order_node(
        n,
        created_at=at,
        transactions=[
            transaction(n * 100 + i, "SALE", "SUCCESS", at)
            for i in range(intake.TRANSACTION_LIMIT)
        ],
    )


def test_an_unreadable_order_is_skipped_with_a_problem(world: World) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at))
    world.shop.add(too_many_transactions(1002, at + MINUTE))
    world.shop.add(placed(1003, at + 2 * MINUTE))

    world.poll()

    assert stored_order(world.store, "1001") is not None
    assert stored_order(world.store, "1002") is None
    assert stored_order(world.store, "1003") is not None
    assert world.watermark() == "2026-12-07T10:03:00.000000Z"
    (problem,) = world.open_of(ProblemKind.ORDER_UNREADABLE)
    assert problem.subject == "gid://shopify/Order/1002"
    assert problem.details["Order ID"] == "1002"
    assert "transactions" in problem.details["Reason"]


def test_unreadable_orders_filling_the_read_limit_do_not_stall_intake(
    world: World,
) -> None:
    at = CUTOVER + MINUTE
    for i in range(intake.ORDER_READ_LIMIT):
        world.shop.add(too_many_transactions(2000 + i, at + i * SECOND))
    world.shop.add(placed(3000, at + 5 * MINUTE))

    world.poll()
    world.poll(NOW + SECOND)

    assert stored_order(world.store, "3000") is not None


def test_an_order_with_too_many_fulfillments_is_unreadable(world: World) -> None:
    at = CUTOVER + MINUTE
    fulfillments = [
        fulfillment(i, "SUCCESS", at) for i in range(intake.FULFILLMENT_LIMIT)
    ]
    world.shop.add(placed(1001, at, fulfillments=fulfillments))

    world.poll()

    (problem,) = world.open_of(ProblemKind.ORDER_UNREADABLE)
    assert "fulfillments" in problem.details["Reason"]
    assert world.watermark() is not None


def test_a_fulfillment_with_too_many_lines_is_unreadable(world: World) -> None:
    at = CUTOVER + MINUTE
    paged = fulfillment(5, "SUCCESS", at)
    paged["fulfillmentLineItems"] = {"nodes": [], "pageInfo": {"hasNextPage": True}}
    world.shop.add(placed(1001, at, fulfillments=[paged]))

    world.poll()

    (problem,) = world.open_of(ProblemKind.ORDER_UNREADABLE)
    assert "fulfillment lines" in problem.details["Reason"]


def test_an_unreadable_order_is_read_again_until_it_resolves(world: World) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(too_many_transactions(1001, at))
    world.shop.add(too_many_transactions(1002, at))
    world.poll()
    # A later order moves the watermark past the overlap: only the problems
    # bring the unreadable orders back.
    world.shop.add(placed(1003, at + timedelta(hours=1)))
    world.poll(NOW + SECOND)
    assert len(world.open_of(ProblemKind.ORDER_UNREADABLE)) == 2

    world.shop.orders["gid://shopify/Order/1001"]["transactions"] = []
    world.poll(NOW + 2 * SECOND)

    assert stored_order(world.store, "1001") is not None
    (problem,) = world.open_of(ProblemKind.ORDER_UNREADABLE)
    assert problem.subject == "gid://shopify/Order/1002"
    assert world.watermark() == "2026-12-07T11:01:00.000000Z"


def test_a_misshapen_order_list_still_ends_the_poll(world: World) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE))
    world.shop.orders["gid://shopify/Order/1001"]["legacyResourceId"] = "x"

    with pytest.raises(ShopifyError):
        world.poll()

    assert world.open_of(ProblemKind.ORDER_UNREADABLE) == []


def test_personal_data_stays_in_the_raw_payload_only(world: World) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at, cancelled_at=at + MINUTE, tags=()))

    world.poll()

    personal = (
        CUSTOMER_EMAIL,
        CUSTOMER_FIRST_NAME,
        CUSTOMER_LAST_NAME,
        CUSTOMER_STREET,
    )
    (payload,) = world.store.execute("SELECT payload FROM order_payloads").fetchone()
    assert all(value in payload for value in personal)
    kept = json.dumps(
        [
            world.store.execute(f"SELECT * FROM {table}").fetchall()
            for table in ("orders", "order_events", "order_records", "problems")
        ]
    )
    assert not any(value in kept for value in personal)


def test_dry_run_marks_its_rows_and_emails_nothing(tmp_path: Path) -> None:
    world = World(tmp_path / "dry.sqlite3")
    world.store.execute(
        "UPDATE settings SET order_mode = 'dry-run', order_dry_run_started_at = ?",
        ("2026-12-07T10:00:00.000000Z",),
    )
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at, cancelled_at=at + MINUTE))

    world.poll()

    assert world.store.execute("SELECT dry_run FROM orders").fetchall() == [(1,)]
    assert world.open_of(ProblemKind.MANUAL_ORDER_EVENT) == []
    world.store.close()


def test_get_problem_by_event_key(world: World) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at, cancelled_at=at + MINUTE))
    world.poll()

    assert (
        get_problem(
            world.store,
            ProblemKind.MANUAL_ORDER_EVENT,
            "gid://shopify/Order/1001#CANCELLED",
        )
        is not None
    )


def test_held_orders_are_those_the_connector_books_or_leaves_to_erpnext(
    world: World,
) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at))
    world.shop.add(placed(1002, at, tags=(TAG,)))
    world.shop.add(placed(1003, CUTOVER - MINUTE, updated_at=at))
    world.erpnext.sales_orders[SALES_ORDER] = None

    world.poll()

    assert held_order_ids(world.store) == {"1001", "1002"}


def test_dry_run_holds_no_order(tmp_path: Path) -> None:
    world = World(tmp_path / "dry.sqlite3")
    world.store.execute(
        "UPDATE settings SET order_mode = 'dry-run', order_dry_run_started_at = ?",
        ("2026-12-07T10:00:00.000000Z",),
    )
    world.shop.add(placed(1001, CUTOVER + MINUTE))
    world.poll()

    assert held_order_ids(world.store) == set()
    world.store.close()


# Cutover time given by the operator


def classifications(world: World) -> dict[str, Classification]:
    rows = world.store.execute("SELECT order_id, classification FROM orders")
    return {order_id: Classification(c) for order_id, c in rows}


def test_orders_created_after_a_given_cutover_are_the_connectors(
    tmp_path: Path,
) -> None:
    world = World(tmp_path / "given.sqlite3")
    world.store.execute(
        "UPDATE settings SET order_mode = 'off', order_dry_run_started_at = NULL"
    )
    turned_on = CUTOVER + 10 * MINUTE
    with store_transaction(world.store):
        set_order_mode(world.store, OrderMode.ON, turned_on, cutover=CUTOVER)
    world.shop.add(placed(1001, CUTOVER - MINUTE, updated_at=CUTOVER + MINUTE))
    world.shop.add(placed(1002, CUTOVER + 5 * MINUTE))
    world.shop.add(placed(1003, turned_on + MINUTE))

    world.poll()

    assert world.shop.searches[0] == f"updated_at:>='{shopify_time(CUTOVER)}'"
    assert classifications(world) == {
        "1001": Classification.PRE_CUTOVER,
        "1002": Classification.CONNECTOR_OWNED,
        "1003": Classification.CONNECTOR_OWNED,
    }
    world.store.close()


def test_a_re_cutover_leaves_orders_of_the_off_window_to_the_old_sync(
    world: World,
) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE))
    world.poll(CUTOVER + 2 * MINUTE)
    with store_transaction(world.store):
        set_order_mode(world.store, OrderMode.OFF, CUTOVER + HOUR)
    world.shop.add(placed(1002, CUTOVER + 90 * MINUTE))
    recutover = CUTOVER + 2 * HOUR
    world.shop.add(placed(1003, recutover + 30 * MINUTE))
    turned_on = recutover + HOUR
    with store_transaction(world.store):
        set_order_mode(world.store, OrderMode.ON, turned_on, cutover=recutover)
    world.shop.add(placed(1004, turned_on + MINUTE))

    world.poll(turned_on + 2 * MINUTE)

    assert classifications(world) == {
        "1001": Classification.CONNECTOR_OWNED,
        "1002": Classification.PRE_CUTOVER,
        "1003": Classification.CONNECTOR_OWNED,
        "1004": Classification.CONNECTOR_OWNED,
    }


def roll_back_and_re_cut(world: World, off: datetime, on: datetime) -> None:
    """Orders off at `off`; on again with a new cutover `on`, ten minutes on."""
    with store_transaction(world.store):
        set_order_mode(world.store, OrderMode.OFF, off)
    with store_transaction(world.store):
        set_order_mode(world.store, OrderMode.ON, on + 10 * MINUTE, cutover=on)


def test_a_change_made_while_orders_were_on_stays_manual_after_a_re_cutover(
    world: World,
) -> None:
    before = CUTOVER - timedelta(days=1)
    world.shop.add(placed(1001, before, updated_at=CUTOVER + MINUTE))
    world.poll(CUTOVER + 2 * MINUTE)
    shipped = CUTOVER + 30 * MINUTE
    world.shop.update(1001, shipped, fulfillments=[fulfillment(5, "SUCCESS", shipped)])
    roll_back_and_re_cut(world, CUTOVER + 31 * MINUTE, CUTOVER + HOUR)

    world.poll(CUTOVER + 71 * MINUTE)

    assert dict(world.statuses("1001"))["gid://shopify/Fulfillment/5#SUCCESS"] is (
        EventStatus.MANUAL
    )
    assert len(world.open_of(ProblemKind.PRE_CUTOVER_ORDER_EVENT)) == 1


def test_a_change_made_while_orders_were_off_is_left_to_the_old_sync(
    world: World,
) -> None:
    before = CUTOVER - timedelta(days=1)
    world.shop.add(placed(1001, before, updated_at=CUTOVER + MINUTE))
    world.poll(CUTOVER + 2 * MINUTE)
    shipped = CUTOVER + 45 * MINUTE
    world.shop.update(1001, shipped, fulfillments=[fulfillment(5, "SUCCESS", shipped)])
    roll_back_and_re_cut(world, CUTOVER + 31 * MINUTE, CUTOVER + HOUR)

    world.poll(CUTOVER + 71 * MINUTE)

    assert dict(world.statuses("1001"))["gid://shopify/Fulfillment/5#SUCCESS"] is (
        EventStatus.SKIPPED
    )
    assert world.open_of(ProblemKind.PRE_CUTOVER_ORDER_EVENT) == []


def test_orders_are_owned_by_when_they_were_created_not_when_read(
    world: World,
) -> None:
    world.shop.add(placed(1001, CUTOVER + 20 * MINUTE))
    world.shop.add(placed(1002, CUTOVER + 45 * MINUTE))
    roll_back_and_re_cut(world, CUTOVER + 31 * MINUTE, CUTOVER + HOUR)

    world.poll(CUTOVER + 71 * MINUTE)

    assert classifications(world) == {
        "1001": Classification.CONNECTOR_OWNED,
        "1002": Classification.PRE_CUTOVER,
    }


def test_turning_orders_on_again_without_a_cutover_owns_the_off_window(
    world: World,
) -> None:
    before = CUTOVER - timedelta(days=1)
    world.shop.add(placed(1001, before, updated_at=CUTOVER + MINUTE))
    world.poll(CUTOVER + 2 * MINUTE)
    with store_transaction(world.store):
        set_order_mode(world.store, OrderMode.OFF, CUTOVER + 31 * MINUTE)
    world.shop.add(placed(1002, CUTOVER + 45 * MINUTE))
    shipped = CUTOVER + 50 * MINUTE
    world.shop.update(1001, shipped, fulfillments=[fulfillment(5, "SUCCESS", shipped)])
    with store_transaction(world.store):
        set_order_mode(world.store, OrderMode.ON, CUTOVER + 70 * MINUTE)

    world.poll(CUTOVER + 71 * MINUTE)

    assert classifications(world)["1002"] is Classification.CONNECTOR_OWNED
    assert dict(world.statuses("1001"))["gid://shopify/Fulfillment/5#SUCCESS"] is (
        EventStatus.MANUAL
    )


# Re-reading one order


def reread(world: World, order_id: str, now: datetime = NOW) -> Reread:
    return reread_order(
        world.store,
        world.shopify_client,
        world.config,
        order_settings(world.store),
        order_id,
        now,
    )


def test_a_reread_records_a_change_that_did_not_move_updated_at(
    world: World,
) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(
        order_node(
            1001, created_at=at, transactions=[transaction(7, "SALE", "PENDING", at)]
        )
    )
    world.poll()
    watermark = world.watermark()
    node = world.shop.orders[order_gid(1001)]
    node["transactions"] = [transaction(7, "SALE", "SUCCESS", at + MINUTE)]
    world.poll(NOW + SECOND)
    assert len(order_events(world.store, "1001")) == 2

    outcome = reread(world, "1001", NOW + 2 * SECOND)

    assert outcome is Reread.RECORDED
    assert world.statuses("1001")[-1] == (
        "gid://shopify/OrderTransaction/7#SUCCESS",
        EventStatus.PENDING,
    )
    assert world.watermark() == watermark


def test_a_reread_of_an_order_deleted_in_shopify_finds_it_gone(world: World) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE))
    world.poll()
    ledger = world.ledger()
    del world.shop.orders[order_gid(1001)]

    assert reread(world, "1001") is Reread.GONE
    assert world.ledger() == ledger


def test_a_reread_of_an_unreadable_order_records_its_problem_until_it_reads(
    world: World,
) -> None:
    at = CUTOVER + MINUTE
    world.shop.add(placed(1001, at))
    world.poll()
    world.shop.add(too_many_transactions(1001, at))

    assert reread(world, "1001") is Reread.UNREADABLE
    (problem,) = world.open_of(ProblemKind.ORDER_UNREADABLE)
    assert problem.subject == order_gid(1001)

    world.shop.add(placed(1001, at))

    assert reread(world, "1001", NOW + SECOND) is Reread.RECORDED
    assert world.open_of(ProblemKind.ORDER_UNREADABLE) == []


def test_a_reread_with_customer_data_withheld_raises(world: World) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE))
    world.poll()
    world.shop.customers_denied = True

    with pytest.raises(CustomerDataWithheld):
        reread(world, "1001")

    assert world.open_of(ProblemKind.ORDER_ACCESS) == []


def test_a_reread_during_a_shopify_outage_raises(world: World) -> None:
    world.shop.add(placed(1001, CUTOVER + MINUTE))
    world.poll()
    world.shop.down = True

    with pytest.raises(ShopifyError):
        reread(world, "1001")
