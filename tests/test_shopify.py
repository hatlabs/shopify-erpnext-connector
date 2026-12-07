import json
import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from urllib.parse import parse_qs

import httpx
import pytest
from helpers import LOCATION_ID, SHOP_DOMAIN, SHOPIFY_ACCESS_TOKEN, make_config

from shopify_erpnext_connector.config import Secret, ShopifyClientCredentials
from shopify_erpnext_connector.pinning import PinningError
from shopify_erpnext_connector.retry import MAX_ATTEMPTS, RETRY_DELAY_SECONDS
from shopify_erpnext_connector.shopify import (
    API_VERSION,
    BATCH_LIMIT,
    MAX_THROTTLE_RETRIES,
    TOKEN_LIFETIME_SECONDS,
    TOKEN_PATH,
    TOKEN_REFRESH_MARGIN_SECONDS,
    ChangeFromQuantityStaleError,
    FieldError,
    InventoryBatch,
    LocationError,
    OrderAccessError,
    QuantityChange,
    ShopifyClient,
    ShopifyCredentialsError,
    ShopifyError,
    ShopifyGraphQLError,
    ShopifyHTTPError,
    ShopifyTransportError,
    ShopifyUserError,
    batch_changes,
)

GRAPHQL_PATH = f"/admin/api/{API_VERSION}/graphql.json"
MAXIMUM_POINTS = 2000.0
RESTORE_RATE = 100.0

Handler = Callable[[httpx.Request], httpx.Response]


def cost(requested: float, available: float) -> dict[str, object]:
    return {
        "cost": {
            "requestedQueryCost": requested,
            "actualQueryCost": requested,
            "throttleStatus": {
                "maximumAvailable": MAXIMUM_POINTS,
                "currentlyAvailable": available,
                "restoreRate": RESTORE_RATE,
            },
        }
    }


def graphql_response(
    data: Mapping[str, object] | None,
    *,
    requested: float = 10.0,
    available: float = MAXIMUM_POINTS,
    errors: list[dict[str, object]] | None = None,
) -> httpx.Response:
    body: dict[str, object] = {
        "data": data,
        "extensions": cost(requested, available),
    }
    if errors is not None:
        body["errors"] = errors
    return httpx.Response(200, json=body)


def set_quantities_response(
    user_errors: list[dict[str, object]] | None = None,
) -> httpx.Response:
    # Recorded shape: on any user error the group is null and nothing is applied.
    group = None if user_errors else {"id": "gid://shopify/InventoryAdjustmentGroup/1"}
    return graphql_response(
        {
            "inventorySetQuantities": {
                "inventoryAdjustmentGroup": group,
                "userErrors": user_errors or [],
            }
        }
    )


def user_error(code: str, index: int, field: str) -> dict[str, object]:
    return {
        "code": code,
        "field": ["input", "quantities", str(index), field],
        "message": "synthetic user error message",
    }


THROTTLED: list[dict[str, object]] = [
    {
        "message": "Throttled",
        "extensions": {
            "code": "THROTTLED",
        },
    }
]


class Recorder:
    def __init__(self, *responses: httpx.Response) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.responses.pop(0)

    def bodies(self) -> list[dict[str, object]]:
        return [json.loads(request.content) for request in self.requests]


class Sleeps:
    def __init__(self) -> None:
        self.calls: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.calls.append(seconds)


def make_client(
    handler: Handler,
    *,
    base_url: str = f"https://{SHOP_DOMAIN}",
    sleep: Sleeps | None = None,
) -> ShopifyClient:
    http = httpx.Client(base_url=base_url, transport=httpx.MockTransport(handler))
    return ShopifyClient(make_config(), http, sleep=sleep or Sleeps())


def change(
    n: int, change_from: int | None = 0, location_id: str = LOCATION_ID
) -> QuantityChange:
    return QuantityChange(
        inventory_item_id=f"gid://shopify/InventoryItem/{1000 + n}",
        location_id=location_id,
        quantity=n % 7,
        change_from_quantity=change_from,
    )


def variables(body: Mapping[str, object]) -> dict[str, object]:
    value = body["variables"]
    assert isinstance(value, dict)
    return value


def entries(body: Mapping[str, object]) -> list[dict[str, object]]:
    mutation_input = variables(body)["input"]
    assert isinstance(mutation_input, dict)
    return mutation_input["quantities"]


def sent_keys(recorder: Recorder) -> list[object]:
    return [variables(body)["idempotencyKey"] for body in recorder.bodies()]


def test_execute_posts_to_the_pinned_api_version_with_the_token() -> None:
    recorder = Recorder(graphql_response({"shop": {"name": "Example"}}))

    data = make_client(recorder).execute(
        "query Shop($first: Int!) { shop { name } }", {"first": 1}
    )

    assert data == {"shop": {"name": "Example"}}
    (request,) = recorder.requests
    assert request.method == "POST"
    assert request.url.host == SHOP_DOMAIN
    assert request.url.path == GRAPHQL_PATH
    assert request.headers.get("X-Shopify-Access-Token") == SHOPIFY_ACCESS_TOKEN
    assert recorder.bodies()[0] == {
        "query": "query Shop($first: Int!) { shop { name } }",
        "variables": {"first": 1},
    }


@pytest.mark.parametrize(
    "base_url", ["https://other.example.myshopify.com", "http://example.myshopify.com"]
)
def test_request_to_unpinned_shop_raises_before_network_io(base_url: str) -> None:
    recorder = Recorder()

    with pytest.raises(PinningError):
        make_client(recorder, base_url=base_url).execute("{ shop { name } }")
    assert recorder.requests == []


def test_mutation_for_unpinned_location_raises_before_network_io() -> None:
    recorder = Recorder()
    other = "gid://shopify/Location/999"
    (batch,) = batch_changes([change(1), change(2, location_id=other)])

    with pytest.raises(PinningError):
        make_client(recorder).set_quantities(batch)
    assert recorder.requests == []


def test_300_changes_are_sent_as_mutations_of_250_and_50() -> None:
    changes = [change(n) for n in range(300)]
    recorder = Recorder(set_quantities_response(), set_quantities_response())
    client = make_client(recorder)

    batches = batch_changes(changes)
    for batch in batches:
        client.set_quantities(batch)

    assert [len(entries(body)) for body in recorder.bodies()] == [BATCH_LIMIT, 50]
    sent = [
        entry["inventoryItemId"]
        for body in recorder.bodies()
        for entry in entries(body)
    ]
    assert sent == [c.inventory_item_id for c in changes]
    keys = sent_keys(recorder)
    assert keys == [batch.idempotency_key for batch in batches]
    assert len(set(keys)) == len(keys)


def test_batching_nothing_gives_no_batches() -> None:
    assert batch_changes([]) == []


def test_every_batch_gets_a_fresh_key() -> None:
    changes = [change(1)]

    assert batch_changes(changes)[0].idempotency_key != (
        batch_changes(changes)[0].idempotency_key
    )


def test_resending_a_batch_reuses_its_key() -> None:
    batch = InventoryBatch(changes=(change(1),), idempotency_key="in-memory-key")
    recorder = Recorder(set_quantities_response(), set_quantities_response())
    client = make_client(recorder)

    client.set_quantities(batch)
    client.set_quantities(batch)

    keys = sent_keys(recorder)
    assert keys == ["in-memory-key", "in-memory-key"]


def test_oversized_batch_is_refused() -> None:
    changes = tuple(change(n) for n in range(BATCH_LIMIT + 1))

    with pytest.raises(ValueError):
        make_client(Recorder()).set_quantities(InventoryBatch(changes, "key"))


def test_mutation_sets_available_with_change_from_quantity() -> None:
    recorder = Recorder(set_quantities_response())
    (batch,) = batch_changes([change(1, change_from=4), change(2, change_from=None)])

    make_client(recorder).set_quantities(batch)

    body = recorder.bodies()[0]
    query = body["query"]
    assert isinstance(query, str)
    assert "inventorySetQuantities" in query
    assert "@idempotent(key: $idempotencyKey)" in query
    mutation_input = variables(body)["input"]
    assert isinstance(mutation_input, dict)
    assert mutation_input["name"] == "available"
    assert entries(body) == [
        {
            "inventoryItemId": "gid://shopify/InventoryItem/1001",
            "locationId": LOCATION_ID,
            "quantity": 1,
            "changeFromQuantity": 4,
        },
        {
            "inventoryItemId": "gid://shopify/InventoryItem/1002",
            "locationId": LOCATION_ID,
            "quantity": 2,
            "changeFromQuantity": None,
        },
    ]


def test_user_errors_raise_with_codes_and_the_failed_entries() -> None:
    changes = [change(0), change(1), change(2)]
    recorder = Recorder(
        set_quantities_response(
            [user_error("INVALID_INVENTORY_ITEM", 1, "inventoryItemId")]
        )
    )

    with pytest.raises(ShopifyUserError) as excinfo:
        make_client(recorder).set_quantities(batch_changes(changes)[0])

    assert not isinstance(excinfo.value, ChangeFromQuantityStaleError)
    assert excinfo.value.codes == ("INVALID_INVENTORY_ITEM",)
    assert excinfo.value.failed_changes == (changes[1],)
    assert excinfo.value.user_errors[0].field == (
        "input",
        "quantities",
        "1",
        "inventoryItemId",
    )


def test_stale_change_from_quantity_is_a_distinct_error() -> None:
    changes = [change(0), change(1)]
    recorder = Recorder(
        set_quantities_response(
            [user_error("CHANGE_FROM_QUANTITY_STALE", 1, "changeFromQuantity")]
        )
    )

    with pytest.raises(ChangeFromQuantityStaleError) as excinfo:
        make_client(recorder).set_quantities(batch_changes(changes)[0])

    assert excinfo.value.codes == ("CHANGE_FROM_QUANTITY_STALE",)
    assert excinfo.value.failed_changes == (changes[1],)


def test_stale_mixed_with_another_user_error_is_not_only_stale() -> None:
    changes = [change(0), change(1), change(2)]
    recorder = Recorder(
        set_quantities_response(
            [
                user_error("CHANGE_FROM_QUANTITY_STALE", 0, "changeFromQuantity"),
                user_error("INVALID_LOCATION", 2, "locationId"),
            ]
        )
    )

    with pytest.raises(ShopifyUserError) as excinfo:
        make_client(recorder).set_quantities(batch_changes(changes)[0])

    assert not isinstance(excinfo.value, ChangeFromQuantityStaleError)
    assert excinfo.value.codes == ("CHANGE_FROM_QUANTITY_STALE", "INVALID_LOCATION")
    assert excinfo.value.failed_changes == (changes[0], changes[2])


def test_top_level_graphql_errors_raise_with_their_codes() -> None:
    recorder = Recorder(
        graphql_response(
            None,
            errors=[
                {
                    "message": "Access denied for locations field.",
                    "extensions": {"code": "ACCESS_DENIED"},
                }
            ],
        )
    )

    with pytest.raises(ShopifyGraphQLError) as excinfo:
        make_client(recorder).execute("{ locations(first: 1) { nodes { id } } }")
    assert excinfo.value.codes == ("ACCESS_DENIED",)


def test_throttle_status_near_the_limit_delays_the_next_call() -> None:
    recorder = Recorder(
        graphql_response({"shop": None}, requested=50.0, available=30.0),
        graphql_response({"shop": None}),
    )
    sleeps = Sleeps()
    client = make_client(recorder, sleep=sleeps)

    client.execute("{ shop { name } }")
    assert sleeps.calls == []
    client.execute("{ shop { name } }")

    assert sleeps.calls == [pytest.approx((50.0 - 30.0) / RESTORE_RATE)]
    assert len(recorder.requests) == 2


def test_ample_throttle_budget_does_not_delay() -> None:
    recorder = Recorder(
        graphql_response({"shop": None}, requested=50.0, available=1000.0),
        graphql_response({"shop": None}),
    )
    sleeps = Sleeps()
    client = make_client(recorder, sleep=sleeps)

    client.execute("{ shop { name } }")
    client.execute("{ shop { name } }")

    assert sleeps.calls == []


def test_throttled_request_waits_and_retries() -> None:
    recorder = Recorder(
        graphql_response(None, requested=200.0, available=40.0, errors=THROTTLED),
        graphql_response({"shop": {"name": "Example"}}),
    )
    sleeps = Sleeps()

    data = make_client(recorder, sleep=sleeps).execute("{ shop { name } }")

    assert data == {"shop": {"name": "Example"}}
    assert sleeps.calls == [pytest.approx((200.0 - 40.0) / RESTORE_RATE)]
    assert len(recorder.requests) == 2


def test_throttled_mutation_is_retried_with_the_same_key() -> None:
    recorder = Recorder(
        graphql_response(None, requested=200.0, available=40.0, errors=THROTTLED),
        set_quantities_response(),
    )
    (batch,) = batch_changes([change(1)])

    make_client(recorder).set_quantities(batch)

    keys = sent_keys(recorder)
    assert keys == [batch.idempotency_key, batch.idempotency_key]


def test_persistent_throttling_gives_up_after_the_bound() -> None:
    responses = [
        graphql_response(None, requested=200.0, available=0.0, errors=THROTTLED)
    ] * (MAX_THROTTLE_RETRIES + 1)
    recorder = Recorder(*responses)

    with pytest.raises(ShopifyGraphQLError) as excinfo:
        make_client(recorder).execute("{ shop { name } }")

    assert excinfo.value.codes == ("THROTTLED",)
    assert len(recorder.requests) == MAX_THROTTLE_RETRIES + 1


@pytest.mark.parametrize("status", [401, 403, 500, 503])
def test_error_status_raises_without_retrying_by_default(status: int) -> None:
    recorder = Recorder(httpx.Response(status, json={"errors": "synthetic"}))

    with pytest.raises(ShopifyHTTPError) as excinfo:
        make_client(recorder).execute("{ shop { name } }")
    assert excinfo.value.status == status
    assert len(recorder.requests) == 1


def time_out_every_time(attempts: list[httpx.Request]) -> Handler:
    def time_out(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        raise httpx.ReadTimeout("timed out", request=request)

    return time_out


def test_transport_error_raises_without_retrying_by_default() -> None:
    attempts: list[httpx.Request] = []

    with pytest.raises(ShopifyTransportError):
        make_client(time_out_every_time(attempts)).execute("{ shop { name } }")
    assert len(attempts) == 1


def test_idempotent_query_is_retried_after_a_server_error() -> None:
    recorder = Recorder(
        httpx.Response(503, json={"errors": "synthetic"}),
        graphql_response({"shop": {"name": "Example"}}),
    )
    sleeps = Sleeps()

    data = make_client(recorder, sleep=sleeps).execute(
        "{ shop { name } }", idempotent=True
    )

    assert data == {"shop": {"name": "Example"}}
    assert len(recorder.requests) == 2
    assert sleeps.calls == [RETRY_DELAY_SECONDS]


def test_idempotent_query_gives_up_after_the_bound() -> None:
    responses = [httpx.Response(502, json={"errors": "synthetic"})] * MAX_ATTEMPTS
    recorder = Recorder(*responses)
    sleeps = Sleeps()

    with pytest.raises(ShopifyHTTPError) as excinfo:
        make_client(recorder, sleep=sleeps).execute(
            "{ shop { name } }", idempotent=True
        )

    assert excinfo.value.status == 502
    assert len(recorder.requests) == MAX_ATTEMPTS
    assert sleeps.calls == [RETRY_DELAY_SECONDS * 2**n for n in range(MAX_ATTEMPTS - 1)]


def test_idempotent_query_is_retried_after_a_read_timeout() -> None:
    attempts: list[httpx.Request] = []

    def time_out_once(request: httpx.Request) -> httpx.Response:
        attempts.append(request)
        if len(attempts) == 1:
            raise httpx.ReadTimeout("timed out", request=request)
        return graphql_response({"shop": {"name": "Example"}})

    data = make_client(time_out_once).execute("{ shop { name } }", idempotent=True)

    assert data == {"shop": {"name": "Example"}}
    assert len(attempts) == 2


def test_idempotent_query_transport_errors_give_up_after_the_bound() -> None:
    attempts: list[httpx.Request] = []

    with pytest.raises(ShopifyTransportError):
        make_client(time_out_every_time(attempts)).execute(
            "{ shop { name } }", idempotent=True
        )
    assert len(attempts) == MAX_ATTEMPTS


@pytest.mark.parametrize("status", [401, 403, 404])
def test_idempotent_query_client_error_is_not_retried(status: int) -> None:
    recorder = Recorder(httpx.Response(status, json={"errors": "synthetic"}))

    with pytest.raises(ShopifyHTTPError):
        make_client(recorder).execute("{ shop { name } }", idempotent=True)
    assert len(recorder.requests) == 1


def test_mutation_is_not_retried_after_a_server_error() -> None:
    recorder = Recorder(httpx.Response(503, json={"errors": "synthetic"}))
    sleeps = Sleeps()

    with pytest.raises(ShopifyHTTPError):
        make_client(recorder, sleep=sleeps).set_quantities(
            batch_changes([change(1)])[0]
        )
    assert len(recorder.requests) == 1
    assert sleeps.calls == []


def test_mutation_is_not_retried_after_a_read_timeout() -> None:
    attempts: list[httpx.Request] = []

    with pytest.raises(ShopifyTransportError):
        make_client(time_out_every_time(attempts)).set_quantities(
            batch_changes([change(1)])[0]
        )
    assert len(attempts) == 1


def test_mutation_that_changes_nothing_succeeds() -> None:
    # Shopify answers a set whose quantities already match with no group.
    recorder = Recorder(
        graphql_response(
            {
                "inventorySetQuantities": {
                    "inventoryAdjustmentGroup": None,
                    "userErrors": [],
                }
            }
        )
    )

    make_client(recorder).set_quantities(batch_changes([change(1)])[0])

    assert len(recorder.requests) == 1


def test_logs_and_errors_carry_no_token_or_body(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    recorder = Recorder(
        set_quantities_response(
            [user_error("CHANGE_FROM_QUANTITY_STALE", 0, "changeFromQuantity")]
        ),
        httpx.Response(500, json={"errors": "synthetic server detail"}),
    )
    client = make_client(recorder)
    batch = batch_changes([change(1)])[0]

    with pytest.raises(ShopifyUserError) as user_excinfo:
        client.set_quantities(batch)
    with pytest.raises(ShopifyHTTPError) as http_excinfo:
        client.set_quantities(batch)

    texts = [caplog.text, str(user_excinfo.value), str(http_excinfo.value)]
    for text in texts:
        assert SHOPIFY_ACCESS_TOKEN not in text
        assert "synthetic server detail" not in text
        assert "InventoryItem/1001" not in text
        assert batch.idempotency_key not in text
    assert f"POST {SHOP_DOMAIN} {GRAPHQL_PATH} 500" in caplog.text


@pytest.mark.parametrize("status", [301, 302, 307])
def test_redirect_raises_without_following(status: int) -> None:
    requests: list[httpx.Request] = []

    def redirect(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host != SHOP_DOMAIN:
            return graphql_response({"shop": {"name": "Elsewhere"}})
        location = f"https://other.example.myshopify.com{GRAPHQL_PATH}"
        return httpx.Response(status, headers={"Location": location})

    # A client configured to follow redirects must not carry the token elsewhere.
    http = httpx.Client(
        base_url=f"https://{SHOP_DOMAIN}",
        follow_redirects=True,
        transport=httpx.MockTransport(redirect),
    )
    client = ShopifyClient(make_config(), http, sleep=Sleeps())

    with pytest.raises(ShopifyHTTPError) as excinfo:
        client.execute("{ shop { name } }")

    assert excinfo.value.status == status
    assert [r.url.host for r in requests] == [SHOP_DOMAIN]


ACCESS_DENIED: list[dict[str, object]] = [
    {
        "message": "Access denied for location field.",
        "extensions": {"code": "ACCESS_DENIED"},
        "path": ["location"],
    }
]


def location_response(location: Mapping[str, object] | None) -> httpx.Response:
    return graphql_response({"location": location})


def active_location() -> httpx.Response:
    return location_response({"id": LOCATION_ID, "isActive": True})


def test_location_check_sends_the_pinned_location_as_a_variable() -> None:
    recorder = Recorder(active_location())

    make_client(recorder).check_location()

    (body,) = recorder.bodies()
    assert variables(body) == {"id": LOCATION_ID}
    query = body["query"]
    assert isinstance(query, str)
    assert LOCATION_ID not in query
    assert "isActive" in query


def test_missing_location_raises_naming_the_location_and_shop() -> None:
    with pytest.raises(LocationError) as raised:
        make_client(Recorder(location_response(None))).check_location()

    assert LOCATION_ID in str(raised.value)
    assert SHOP_DOMAIN in str(raised.value)
    assert "not found" in str(raised.value)


def test_inactive_location_raises_naming_the_location_and_shop() -> None:
    inactive = location_response({"id": LOCATION_ID, "isActive": False})

    with pytest.raises(LocationError) as raised:
        make_client(Recorder(inactive)).check_location()

    assert LOCATION_ID in str(raised.value)
    assert SHOP_DOMAIN in str(raised.value)
    assert "not active" in str(raised.value)


def test_access_denied_location_raises_naming_the_missing_scope() -> None:
    denied = graphql_response({"location": None}, errors=ACCESS_DENIED)

    with pytest.raises(LocationError, match="read_locations"):
        make_client(Recorder(denied)).check_location()


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_token_at_the_location_check_raises_naming_the_shop(
    status: int,
) -> None:
    with pytest.raises(LocationError) as raised:
        make_client(Recorder(httpx.Response(status))).check_location()

    message = str(raised.value)
    assert f"Shopify rejected the access token for shop {SHOP_DOMAIN}" in message
    assert SHOPIFY_ACCESS_TOKEN not in message


def test_location_check_retries_a_server_error_and_succeeds() -> None:
    sleeps = Sleeps()
    recorder = Recorder(httpx.Response(503), active_location())

    make_client(recorder, sleep=sleeps).check_location()

    assert len(recorder.requests) == 2
    assert sleeps.calls == [RETRY_DELAY_SECONDS]


def test_location_check_retries_throttling_and_succeeds() -> None:
    recorder = Recorder(graphql_response(None, errors=THROTTLED), active_location())

    make_client(recorder).check_location()

    assert len(recorder.requests) == 2


def test_location_check_raises_after_persistent_server_errors() -> None:
    recorder = Recorder(*[httpx.Response(503) for _ in range(MAX_ATTEMPTS)])

    with pytest.raises(ShopifyHTTPError) as raised:
        make_client(recorder).check_location()

    assert not isinstance(raised.value, LocationError)
    assert len(recorder.requests) == MAX_ATTEMPTS


def test_location_check_raises_on_an_unexpected_location_shape() -> None:
    malformed = location_response({"id": LOCATION_ID})

    with pytest.raises(ShopifyError) as raised:
        make_client(Recorder(malformed)).check_location()

    assert not isinstance(raised.value, LocationError)


CLIENT_ID = "test-shopify-client-id"
CLIENT_SECRET = "test-shopify-client-secret"
FETCHED_TOKEN = "test-fetched-token-1"
NEXT_TOKEN = "test-fetched-token-2"
TOKEN_LIFETIME = 86399


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def token_response(
    token: str = FETCHED_TOKEN, expires_in: int | None = TOKEN_LIFETIME
) -> httpx.Response:
    body: dict[str, object] = {"access_token": token, "scope": "read_locations"}
    if expires_in is not None:
        body["expires_in"] = expires_in
    return httpx.Response(200, json=body)


def make_credentials_client(
    handler: Handler,
    *,
    base_url: str = f"https://{SHOP_DOMAIN}",
    sleep: Sleeps | None = None,
    clock: Clock | None = None,
) -> ShopifyClient:
    config = make_config()
    config = replace(
        config,
        secrets=replace(
            config.secrets,
            shopify_credentials=ShopifyClientCredentials(
                client_id=Secret(CLIENT_ID), client_secret=Secret(CLIENT_SECRET)
            ),
        ),
    )
    http = httpx.Client(base_url=base_url, transport=httpx.MockTransport(handler))
    return ShopifyClient(config, http, sleep=sleep or Sleeps(), clock=clock or Clock())


def sent_tokens(recorder: Recorder) -> list[str | None]:
    return [
        r.headers.get("X-Shopify-Access-Token")
        for r in recorder.requests
        if r.url.path == GRAPHQL_PATH
    ]


def token_requests(recorder: Recorder) -> list[httpx.Request]:
    return [r for r in recorder.requests if r.url.path == TOKEN_PATH]


def test_client_credentials_fetch_a_token_and_send_it() -> None:
    recorder = Recorder(token_response(), active_location())

    make_credentials_client(recorder).check_location()

    token_request, _ = recorder.requests
    assert token_request.method == "POST"
    assert token_request.url == f"https://{SHOP_DOMAIN}{TOKEN_PATH}"
    assert token_request.headers["Content-Type"] == (
        "application/x-www-form-urlencoded"
    )
    assert parse_qs(token_request.content.decode()) == {
        "client_id": [CLIENT_ID],
        "client_secret": [CLIENT_SECRET],
        "grant_type": ["client_credentials"],
    }
    assert "X-Shopify-Access-Token" not in token_request.headers
    assert sent_tokens(recorder) == [FETCHED_TOKEN]


def test_fetched_token_is_reused_until_shortly_before_it_expires() -> None:
    clock = Clock()
    recorder = Recorder(
        token_response(),
        active_location(),
        active_location(),
        token_response(NEXT_TOKEN),
        active_location(),
    )
    client = make_credentials_client(recorder, clock=clock)
    fetched_at = clock.now

    client.check_location()
    clock.now = fetched_at + TOKEN_LIFETIME - TOKEN_REFRESH_MARGIN_SECONDS - 1
    client.check_location()
    clock.now += 1
    client.check_location()

    assert len(token_requests(recorder)) == 2
    assert sent_tokens(recorder) == [FETCHED_TOKEN, FETCHED_TOKEN, NEXT_TOKEN]


def test_token_without_expires_in_lives_the_documented_lifetime() -> None:
    clock = Clock()
    recorder = Recorder(
        token_response(expires_in=None),
        active_location(),
        active_location(),
        token_response(NEXT_TOKEN),
        active_location(),
    )
    client = make_credentials_client(recorder, clock=clock)
    fetched_at = clock.now

    client.check_location()
    clock.now = fetched_at + TOKEN_LIFETIME_SECONDS - TOKEN_REFRESH_MARGIN_SECONDS - 1
    client.check_location()
    clock.now += 1
    client.check_location()

    assert sent_tokens(recorder) == [FETCHED_TOKEN, FETCHED_TOKEN, NEXT_TOKEN]


def test_rejected_token_is_fetched_again_once_and_the_request_resent() -> None:
    recorder = Recorder(
        token_response(),
        httpx.Response(401),
        token_response(NEXT_TOKEN),
        set_quantities_response(),
    )
    batch = batch_changes([change(1)])[0]

    make_credentials_client(recorder).set_quantities(batch)

    assert sent_tokens(recorder) == [FETCHED_TOKEN, NEXT_TOKEN]
    first, second = (
        json.loads(r.content) for r in recorder.requests if r.url.path == GRAPHQL_PATH
    )
    assert first == second


def test_second_rejection_after_a_new_token_raises() -> None:
    recorder = Recorder(
        token_response(),
        httpx.Response(401),
        token_response(NEXT_TOKEN),
        httpx.Response(401),
    )

    with pytest.raises(ShopifyHTTPError) as raised:
        make_credentials_client(recorder).execute("{ shop { name } }")

    assert raised.value.status == 401
    assert len(recorder.requests) == 4


def test_static_token_rejection_is_not_retried() -> None:
    recorder = Recorder(httpx.Response(401))

    with pytest.raises(ShopifyHTTPError) as raised:
        make_client(recorder).execute("{ shop { name } }")

    assert raised.value.status == 401
    assert len(recorder.requests) == 1
    assert sent_tokens(recorder) == [SHOPIFY_ACCESS_TOKEN]


@pytest.mark.parametrize("status", [400, 401, 403])
def test_refused_client_credentials_raise_without_leaking_them(
    status: int, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    refused = httpx.Response(
        status, json={"error": "invalid_client", "detail": CLIENT_SECRET}
    )

    with pytest.raises(ShopifyCredentialsError) as raised:
        make_credentials_client(Recorder(refused)).execute("{ shop { name } }")

    message = str(raised.value)
    assert SHOP_DOMAIN in message
    assert str(status) in message
    for text in (message, caplog.text):
        assert CLIENT_SECRET not in text
        assert "invalid_client" not in text


def test_refused_client_credentials_at_the_location_check_are_a_config_error() -> None:
    with pytest.raises(LocationError) as raised:
        make_credentials_client(Recorder(httpx.Response(401))).check_location()

    assert "client credentials" in str(raised.value)
    assert CLIENT_SECRET not in str(raised.value)


@pytest.mark.parametrize("status", [404, 429])
def test_other_token_endpoint_errors_are_not_refused_credentials(status: int) -> None:
    with pytest.raises(ShopifyHTTPError) as raised:
        make_credentials_client(Recorder(httpx.Response(status))).execute(
            "{ shop { name } }"
        )

    assert raised.value.status == status
    assert not isinstance(raised.value, ShopifyCredentialsError)


def test_token_endpoint_server_error_is_retried() -> None:
    sleeps = Sleeps()
    recorder = Recorder(httpx.Response(503), token_response(), active_location())

    make_credentials_client(recorder, sleep=sleeps).check_location()

    assert len(token_requests(recorder)) == 2
    assert sleeps.calls == [RETRY_DELAY_SECONDS]


@pytest.mark.parametrize(
    "body",
    [
        {"scope": "read_locations", "expires_in": TOKEN_LIFETIME},
        {"access_token": "", "expires_in": TOKEN_LIFETIME},
        {"access_token": FETCHED_TOKEN, "expires_in": "soon"},
        {"access_token": FETCHED_TOKEN, "expires_in": 0},
    ],
    ids=["no-token", "empty-token", "text-expiry", "zero-expiry"],
)
def test_unexpected_token_response_raises(body: dict[str, object]) -> None:
    recorder = Recorder(httpx.Response(200, json=body))

    with pytest.raises(ShopifyError, match="unexpected response") as raised:
        make_credentials_client(recorder).execute("{ shop { name } }")

    assert FETCHED_TOKEN not in str(raised.value)


def test_fetched_token_and_client_secret_never_reach_the_logs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.DEBUG)
    recorder = Recorder(
        token_response(), httpx.Response(401), token_response(NEXT_TOKEN)
    )
    recorder.responses.append(active_location())

    make_credentials_client(recorder).check_location()

    assert caplog.text
    for secret in (CLIENT_ID, CLIENT_SECRET, FETCHED_TOKEN, NEXT_TOKEN):
        assert secret not in caplog.text


def test_token_request_goes_only_to_the_pinned_shop() -> None:
    recorder = Recorder(token_response())

    with pytest.raises(PinningError):
        make_credentials_client(
            recorder, base_url="https://other.example.myshopify.com"
        ).execute("{ shop { name } }")

    assert recorder.requests == []


def access_denied(*path: str | int) -> dict[str, object]:
    return {
        "message": "This app is not approved to access the Customer object.",
        "extensions": {"code": "ACCESS_DENIED"},
        "path": list(path),
    }


def test_partial_query_returns_data_beside_access_denied_errors() -> None:
    data = {"order": {"id": "gid://shopify/Order/1", "customer": None}}
    recorder = Recorder(
        graphql_response(data, errors=[access_denied("order", "customer")])
    )

    result = make_client(recorder).execute_partial("{ order { id customer { id } } }")

    assert result.data == data
    assert result.access_denied == (FieldError("ACCESS_DENIED", ("order", "customer")),)


def test_partial_query_without_errors_has_no_access_denied() -> None:
    data = {"order": {"id": "gid://shopify/Order/1", "customer": None}}

    result = make_client(Recorder(graphql_response(data))).execute_partial("{ x }")

    assert result.data == data
    assert result.access_denied == ()


def test_partial_query_raises_on_errors_other_than_access_denied() -> None:
    other: dict[str, object] = {
        "message": "Internal error",
        "extensions": {"code": "INTERNAL"},
    }
    response = graphql_response({"order": None}, errors=[access_denied("order"), other])

    with pytest.raises(ShopifyGraphQLError) as raised:
        make_client(Recorder(response)).execute_partial("{ x }")

    assert raised.value.codes == ("ACCESS_DENIED", "INTERNAL")


def test_partial_query_raises_when_access_denied_leaves_no_data() -> None:
    response = graphql_response(None, errors=[access_denied("order")])

    with pytest.raises(ShopifyGraphQLError):
        make_client(Recorder(response)).execute_partial("{ x }")


def test_partial_query_still_waits_out_throttling() -> None:
    recorder = Recorder(graphql_response(None, errors=THROTTLED), graphql_response({}))

    assert make_client(recorder).execute_partial("{ x }").data == {}
    assert len(recorder.requests) == 2


def test_plain_execute_still_raises_on_access_denied_beside_data() -> None:
    response = graphql_response(
        {"order": {"customer": None}}, errors=[access_denied("order", "customer")]
    )

    with pytest.raises(ShopifyGraphQLError):
        make_client(Recorder(response)).execute("{ x }")


def scopes_response(*handles: str) -> httpx.Response:
    scopes = [{"handle": handle} for handle in handles]
    return graphql_response({"currentAppInstallation": {"accessScopes": scopes}})


CUSTOMER = {
    "id": "gid://shopify/Customer/1",
    "firstName": "Testi",
    "lastName": "Asiakas",
    "email": "customer@example.com",
}
ADDRESS = {"name": "Testi Asiakas", "address1": "Esimerkkikatu 1"}


def order(customer: Mapping[str, object] | None) -> dict[str, object]:
    return {
        "id": "gid://shopify/Order/1",
        "email": None if customer is None else customer["email"],
        "customer": customer,
        "billingAddress": ADDRESS,
        "shippingAddress": ADDRESS,
    }


def orders_response(
    *orders: Mapping[str, object], errors: list[dict[str, object]] | None = None
) -> httpx.Response:
    return graphql_response({"orders": {"nodes": list(orders)}}, errors=errors)


@pytest.mark.parametrize("order_scope", ["read_orders", "write_orders"])
@pytest.mark.parametrize("scope", ["read_customers", "write_customers"])
@pytest.mark.parametrize(
    "orders",
    [[order(CUSTOMER)], [order(None)], []],
    ids=["with-customer", "guest", "no-orders"],
)
def test_order_access_passes_with_the_scopes_and_readable_customers(
    order_scope: str, scope: str, orders: list[dict[str, object]]
) -> None:
    recorder = Recorder(scopes_response(order_scope, scope), orders_response(*orders))

    make_client(recorder).check_order_access()

    assert len(recorder.requests) == 2


def test_order_access_without_read_customers_names_the_scope() -> None:
    recorder = Recorder(scopes_response("read_orders", "read_inventory"))

    with pytest.raises(OrderAccessError, match="read_customers") as raised:
        make_client(recorder).check_order_access()

    assert SHOP_DOMAIN in str(raised.value)
    assert len(recorder.requests) == 1


def test_redacted_customer_fields_name_protected_customer_data() -> None:
    redacted = order(None) | {"billingAddress": None, "shippingAddress": None}
    recorder = Recorder(
        scopes_response("read_orders", "read_customers"),
        orders_response(
            redacted,
            errors=[
                access_denied("orders", "nodes", 0, "customer"),
                access_denied("orders", "nodes", 0, "billingAddress"),
            ],
        ),
    )

    with pytest.raises(OrderAccessError, match="protected customer data") as raised:
        make_client(recorder).check_order_access()

    assert SHOP_DOMAIN in str(raised.value)


def test_order_access_without_read_orders_names_the_scope() -> None:
    recorder = Recorder(scopes_response("read_customers", "read_inventory"))

    with pytest.raises(OrderAccessError, match="read_orders") as raised:
        make_client(recorder).check_order_access()

    assert SHOP_DOMAIN in str(raised.value)
    assert len(recorder.requests) == 1


def test_order_access_names_every_missing_scope() -> None:
    recorder = Recorder(scopes_response("read_inventory"))

    with pytest.raises(OrderAccessError) as raised:
        make_client(recorder).check_order_access()

    assert "lacks the read_orders and read_customers scopes" in str(raised.value)


def test_denied_orders_name_protected_customer_data() -> None:
    # `orders` is non-null, so denying it nulls the whole of `data`.
    recorder = Recorder(
        scopes_response("read_orders", "read_customers"),
        graphql_response(None, errors=[access_denied("orders")]),
    )

    with pytest.raises(OrderAccessError, match="protected customer data") as raised:
        make_client(recorder).check_order_access()

    assert SHOP_DOMAIN in str(raised.value)


@pytest.mark.parametrize("status", [401, 403])
def test_rejected_token_at_the_order_access_check_names_the_shop(
    status: int,
) -> None:
    with pytest.raises(OrderAccessError) as raised:
        make_client(Recorder(httpx.Response(status))).check_order_access()

    message = str(raised.value)
    assert f"Shopify rejected the access token for shop {SHOP_DOMAIN}" in message
    assert SHOPIFY_ACCESS_TOKEN not in message


def test_refused_client_credentials_at_the_order_access_check_are_a_config_error() -> (
    None
):
    recorder = Recorder(token_response(), httpx.Response(401), httpx.Response(400))

    with pytest.raises(OrderAccessError) as raised:
        make_credentials_client(recorder).check_order_access()

    assert "client credentials" in str(raised.value)
    assert CLIENT_SECRET not in str(raised.value)
    assert len(token_requests(recorder)) == 2


def test_order_access_check_raises_after_persistent_server_errors() -> None:
    sleeps = Sleeps()
    recorder = Recorder(*[httpx.Response(503) for _ in range(MAX_ATTEMPTS)])

    with pytest.raises(ShopifyHTTPError) as raised:
        make_client(recorder, sleep=sleeps).check_order_access()

    assert not isinstance(raised.value, OrderAccessError)
    assert raised.value.status == 503
    assert len(recorder.requests) == MAX_ATTEMPTS
    assert len(sleeps.calls) == MAX_ATTEMPTS - 1


def test_order_access_raises_on_an_unexpected_scopes_shape() -> None:
    malformed = graphql_response({"currentAppInstallation": None})

    with pytest.raises(ShopifyError) as raised:
        make_client(Recorder(malformed)).check_order_access()

    assert not isinstance(raised.value, OrderAccessError)
