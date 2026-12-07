"""Shopify Admin GraphQL client, pinned to one shop, API version and location.

Throttling is cost-aware: each response's throttle status decides whether the
next call waits, and a THROTTLED response waits and retries. Queries marked
idempotent are also retried on network errors and 5xx up to a bound. Mutations
are not: they raise typed errors, and the caller decides whether to resend the
same batch (see `InventoryBatch`). Logs and errors carry
method, host, path and status only: no headers or bodies. Redirects are never
followed, whatever the injected client's policy: a 3xx raises its status.

The access token is either a configured non-expiring one, or fetched from the
pinned shop with the client-credentials grant: before the first request, again
shortly before it expires, and once more when Shopify answers 401.
"""

import logging
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus

import httpx

from shopify_erpnext_connector.config import Config, Secret, ShopifyClientCredentials
from shopify_erpnext_connector.numeric import is_integer
from shopify_erpnext_connector.pinning import PinningError, describe, require_pinned
from shopify_erpnext_connector.retry import MAX_ATTEMPTS, backoff_seconds

API_VERSION = "2026-10"
GRAPHQL_PATH = f"/admin/api/{API_VERSION}/graphql.json"
TOKEN_PATH = "/admin/oauth/access_token"
# Shopify documents a client-credentials token as valid for 24 hours and says
# its `expires_in` is always 86399; this is used only if a response lacks it.
TOKEN_LIFETIME_SECONDS = 86399
# Fetch a new token this long before the current one expires, so a request
# that is slow or retried does not carry an expired one.
TOKEN_REFRESH_MARGIN_SECONDS = 300
BATCH_LIMIT = 250
MAX_THROTTLE_RETRIES = 5
# Used when a THROTTLED response carries no throttle status to compute a wait.
THROTTLE_FALLBACK_SECONDS = 1.0

THROTTLED = "THROTTLED"
ACCESS_DENIED = "ACCESS_DENIED"
CHANGE_FROM_QUANTITY_STALE = "CHANGE_FROM_QUANTITY_STALE"

_log = logging.getLogger(__name__)
# Token endpoint statuses that mean the client ID or secret is wrong.
_REFUSED_CREDENTIALS = (
    HTTPStatus.BAD_REQUEST,
    HTTPStatus.UNAUTHORIZED,
    HTTPStatus.FORBIDDEN,
)

_SET_QUANTITIES = """\
mutation SetAvailable(
  $input: InventorySetQuantitiesInput!
  $idempotencyKey: String!
) {
  inventorySetQuantities(input: $input) @idempotent(key: $idempotencyKey) {
    inventoryAdjustmentGroup { id }
    userErrors { code field message }
  }
}
"""
_LOCATION = """\
query Location($id: ID!) {
  location(id: $id) { id isActive }
}
"""
_ACCESS_SCOPES = """\
query AccessScopes {
  currentAppInstallation { accessScopes { handle } }
}
"""
# The customer fields order intake reads: name, email and addresses are
# protected customer data, withheld unless the app is approved for them.
_ORDER_CUSTOMER = """\
query OrderCustomer {
  orders(first: 1, reverse: true) {
    nodes {
      id
      email
      customer { id firstName lastName email }
      billingAddress { name address1 }
      shippingAddress { name address1 }
    }
  }
}
"""
# Write access implies read access, so either scope of a pair lets the app read.
_ORDER_SCOPES = frozenset({"read_orders", "write_orders"})
_CUSTOMER_SCOPES = frozenset({"read_customers", "write_customers"})
# The user error `field` path of an entry: ["input", "quantities", "<index>", ...].
_QUANTITIES_FIELD = ("input", "quantities")


@dataclass(frozen=True)
class QuantityChange:
    """Set `available` of one inventory item at one location.

    `change_from_quantity` is the quantity last read; Shopify rejects the
    change as stale if the level moved since. None sets it unconditionally.
    """

    inventory_item_id: str
    location_id: str
    quantity: int
    change_from_quantity: int | None


@dataclass(frozen=True)
class InventoryBatch:
    """One `inventorySetQuantities` mutation.

    The key is held in memory only, never persisted. Resend a batch with its
    key only to retry the same request after a transport error, in the same
    process; any changed request needs a new batch and a new key. After a
    restart, rebuild the batch with a new key: an entry carrying
    `change_from_quantity` makes a replay of the lost batch fail as stale
    rather than apply twice.
    """

    changes: tuple[QuantityChange, ...]
    idempotency_key: str


def new_idempotency_key() -> str:
    return str(uuid.uuid4())


def batch_changes(changes: Sequence[QuantityChange]) -> list[InventoryBatch]:
    """Split changes into batches of at most `BATCH_LIMIT`, each with a new key."""
    return [
        InventoryBatch(tuple(changes[i : i + BATCH_LIMIT]), new_idempotency_key())
        for i in range(0, len(changes), BATCH_LIMIT)
    ]


@dataclass(frozen=True)
class UserError:
    code: str | None
    field: tuple[str, ...]
    message: str


@dataclass(frozen=True)
class FieldError:
    """A top-level GraphQL error: its code and the path of the field it names."""

    code: str
    path: tuple[str | int, ...]


@dataclass(frozen=True)
class PartialResult:
    """Query data with the fields Shopify withheld from the app.

    A withheld field is null in `data` and named by an ACCESS_DENIED error,
    which tells it apart from a field that is null because it is empty.
    """

    data: dict[str, object]
    access_denied: tuple[FieldError, ...]


class ShopifyError(Exception):
    """A Shopify request failed or returned something unexpected."""


class ShopifyTransportError(ShopifyError):
    """The request failed on the network; it may or may not have been applied."""


class ShopifyHTTPError(ShopifyError):
    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class ShopifyGraphQLError(ShopifyError):
    """Top-level GraphQL errors, such as ACCESS_DENIED or persistent THROTTLED."""

    def __init__(self, message: str, codes: tuple[str, ...]) -> None:
        super().__init__(message)
        self.codes = codes


class ShopifyCredentialsError(ShopifyError):
    """Shopify refused the client credentials when asked for an access token."""


class LocationError(ShopifyError):
    """The pinned location cannot be used: missing, inactive or not readable."""


class OrderAccessError(ShopifyError):
    """The app cannot read orders with their customer data."""


class ShopifyUserError(ShopifyError):
    """A mutation's userErrors. Shopify applied none of the batch's entries."""

    def __init__(
        self,
        message: str,
        user_errors: tuple[UserError, ...],
        failed_changes: tuple[QuantityChange, ...],
    ) -> None:
        super().__init__(message)
        self.user_errors = user_errors
        self.codes = tuple(e.code or "" for e in user_errors)
        self.failed_changes = failed_changes


class ChangeFromQuantityStaleError(ShopifyUserError):
    """Every failed entry's level moved since it was read."""


@dataclass(frozen=True)
class _Throttle:
    requested: float
    available: float
    restore_rate: float

    def wait_seconds(self) -> float:
        return max(0.0, self.requested - self.available) / self.restore_rate


class ShopifyClient:
    def __init__(
        self,
        config: Config,
        http: httpx.Client,
        *,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._shop_domain = config.shop_domain
        self._pinned = httpx.URL(f"https://{config.shop_domain}")
        self._location_id = config.location_id
        self._credentials = config.secrets.shopify_credentials
        self._http = http
        self._sleep = sleep
        self._clock = clock
        self._throttle: _Throttle | None = None
        self._fetched_token: Secret | None = None
        self._refresh_at = 0.0

    def execute(
        self,
        query: str,
        variables: Mapping[str, object] | None = None,
        *,
        idempotent: bool = False,
    ) -> dict[str, object]:
        """Run a query or mutation and return its `data`.

        Pass `idempotent=True` for a query to retry it on network errors and
        5xx. Never for a mutation: it may have been applied before failing.
        A 401 with a fetched token fetches a new one and sends the request
        once more: Shopify applies nothing it refuses as unauthorized.
        """
        return self._execute_with_fresh_token(
            query, variables, idempotent=idempotent, partial=False
        ).data

    def execute_partial(
        self, query: str, variables: Mapping[str, object] | None = None
    ) -> PartialResult:
        """Run an idempotent query whose fields Shopify may withhold.

        ACCESS_DENIED errors beside data are returned, not raised; any other
        error raises as in `execute`.
        """
        return self._execute_with_fresh_token(
            query, variables, idempotent=True, partial=True
        )

    def _execute_with_fresh_token(
        self,
        query: str,
        variables: Mapping[str, object] | None,
        *,
        idempotent: bool,
        partial: bool,
    ) -> PartialResult:
        try:
            return self._execute(
                query, variables, idempotent=idempotent, partial=partial
            )
        except ShopifyHTTPError as error:
            if error.status != HTTPStatus.UNAUTHORIZED or self._fetched_token is None:
                raise
        _log.warning("Shopify rejected the fetched access token, fetching a new one")
        self._fetched_token = None
        return self._execute(query, variables, idempotent=idempotent, partial=partial)

    def _execute(
        self,
        query: str,
        variables: Mapping[str, object] | None,
        *,
        idempotent: bool,
        partial: bool,
    ) -> PartialResult:
        request = self._http.build_request(
            "POST",
            GRAPHQL_PATH,
            json={"query": query, "variables": dict(variables or {})},
            headers={"X-Shopify-Access-Token": self._access_token().reveal()},
        )
        require_pinned(request, self._pinned)
        where = describe(request)

        for attempt in range(MAX_THROTTLE_RETRIES + 1):
            self._wait_for_budget()
            body = self._send(request, where, idempotent=idempotent)
            self._throttle = _throttle_status(body)
            errors = _graphql_errors(body)
            data = body.get("data")
            if not errors:
                if not isinstance(data, dict):
                    raise ShopifyError(f"{where}: unexpected response")
                return PartialResult(data, ())
            codes = tuple(e.code for e in errors)
            if partial and isinstance(data, dict) and set(codes) == {ACCESS_DENIED}:
                return PartialResult(data, errors)
            if codes != (THROTTLED,) or attempt == MAX_THROTTLE_RETRIES:
                raise ShopifyGraphQLError(f"{where}: {', '.join(codes)}", codes)
            delay = (
                self._throttle.wait_seconds()
                if self._throttle
                else THROTTLE_FALLBACK_SECONDS
            )
            _log.warning("%s throttled, retrying in %.1f s", where, delay)
            self._throttle = None
            self._sleep(delay)
        raise AssertionError("unreachable: the last attempt returns or raises")

    def check_location(self) -> None:
        """Raise `LocationError` unless the pinned location is active in the shop."""
        where = f"location {self._location_id} in shop {self._shop_domain}"
        try:
            data = self.execute(_LOCATION, {"id": self._location_id}, idempotent=True)
        except ShopifyCredentialsError as error:
            raise LocationError(str(error)) from None
        except ShopifyGraphQLError as error:
            if ACCESS_DENIED in error.codes:
                raise LocationError(
                    f"cannot read {where}: the Shopify access token lacks "
                    "the read_locations scope"
                ) from None
            raise
        except ShopifyHTTPError as error:
            if error.status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                raise LocationError(
                    "Shopify rejected the access token for shop "
                    f"{self._shop_domain} ({error.status})"
                ) from None
            raise
        location = data.get("location")
        if location is None:
            raise LocationError(f"{where} not found")
        if not isinstance(location, dict) or not isinstance(
            location.get("isActive"), bool
        ):
            raise ShopifyError(f"{where}: unexpected response")
        if not location["isActive"]:
            raise LocationError(f"{where} is not active")

    def check_order_access(self) -> None:
        """Raise `OrderAccessError` unless orders can be read with their customers.

        Only the newest order is read: a shop without orders has nothing to
        withhold yet, and passes.
        """
        shop = f"shop {self._shop_domain}"
        try:
            handles = _scope_handles(self.execute(_ACCESS_SCOPES, idempotent=True))
            missing = [
                scope
                for scope, accepted in (
                    ("read_orders", _ORDER_SCOPES),
                    ("read_customers", _CUSTOMER_SCOPES),
                )
                if not accepted & handles
            ]
            if missing:
                scopes = " and ".join(missing)
                noun = "scope" if len(missing) == 1 else "scopes"
                raise OrderAccessError(
                    f"the Shopify access token for {shop} lacks the {scopes} {noun}"
                )
            result = self._read_newest_order(shop)
        except ShopifyCredentialsError as error:
            raise OrderAccessError(str(error)) from None
        except ShopifyHTTPError as error:
            if error.status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
                raise OrderAccessError(
                    f"Shopify rejected the access token for {shop} ({error.status})"
                ) from None
            raise
        if result.access_denied:
            raise OrderAccessError(
                f"Shopify withholds customer fields of orders in {shop}: the app "
                "needs access to protected customer data (name, email, address)"
            )

    def _read_newest_order(self, shop: str) -> PartialResult:
        try:
            return self.execute_partial(_ORDER_CUSTOMER)
        except ShopifyGraphQLError as error:
            # Denying the non-null `orders` field nulls all of `data`, so no
            # partial result is left to say which fields were withheld.
            if ACCESS_DENIED in error.codes:
                raise OrderAccessError(
                    f"Shopify withholds order or customer data in {shop}: the app "
                    "needs access to protected customer data (name, email, address)"
                ) from None
            raise

    def set_quantities(self, batch: InventoryBatch) -> None:
        if not 0 < len(batch.changes) <= BATCH_LIMIT:
            raise ValueError(f"a batch holds 1 to {BATCH_LIMIT} changes")
        if any(c.location_id != self._location_id for c in batch.changes):
            raise PinningError(
                f"refusing an inventory mutation outside the pinned location "
                f"{self._location_id}"
            )
        data = self.execute(
            _SET_QUANTITIES,
            {
                "input": {
                    "name": "available",
                    "reason": "correction",
                    "quantities": [
                        {
                            "inventoryItemId": c.inventory_item_id,
                            "locationId": c.location_id,
                            "quantity": c.quantity,
                            "changeFromQuantity": c.change_from_quantity,
                        }
                        for c in batch.changes
                    ],
                },
                "idempotencyKey": batch.idempotency_key,
            },
        )
        result = data.get("inventorySetQuantities")
        if not isinstance(result, dict):
            raise ShopifyError("inventorySetQuantities: unexpected response")
        user_errors = _user_errors(result.get("userErrors"))
        if user_errors:
            raise _user_error(user_errors, batch.changes)

    def _access_token(self) -> Secret:
        if isinstance(self._credentials, Secret):
            return self._credentials
        if self._fetched_token is None or self._clock() >= self._refresh_at:
            self._fetched_token = self._fetch_token(self._credentials)
        return self._fetched_token

    def _fetch_token(self, credentials: ShopifyClientCredentials) -> Secret:
        """A new access token from the client-credentials grant."""
        request = self._http.build_request(
            "POST",
            TOKEN_PATH,
            data={
                "client_id": credentials.client_id.reveal(),
                "client_secret": credentials.client_secret.reveal(),
                "grant_type": "client_credentials",
            },
        )
        require_pinned(request, self._pinned)
        where = describe(request)
        fetched_at = self._clock()
        try:
            body = self._send(request, where, idempotent=True)
        except ShopifyHTTPError as error:
            if error.status not in _REFUSED_CREDENTIALS:
                raise
            raise ShopifyCredentialsError(
                f"Shopify refused the client credentials for shop "
                f"{self._shop_domain} ({error.status})"
            ) from None
        token = body.get("access_token")
        lifetime = body.get("expires_in", TOKEN_LIFETIME_SECONDS)
        if not isinstance(token, str) or not token:
            raise ShopifyError(f"{where}: unexpected response")
        if not is_integer(lifetime) or lifetime <= 0:
            raise ShopifyError(f"{where}: unexpected response")
        _log.info("fetched a Shopify access token valid for %d s", lifetime)
        self._refresh_at = fetched_at + lifetime - TOKEN_REFRESH_MARGIN_SECONDS
        return Secret(token)

    def _wait_for_budget(self) -> None:
        if self._throttle is None:
            return
        delay = self._throttle.wait_seconds()
        self._throttle = None
        if delay > 0:
            _log.info("Shopify query budget low, waiting %.1f s", delay)
            self._sleep(delay)

    def _send(
        self, request: httpx.Request, where: str, *, idempotent: bool
    ) -> Mapping[str, object]:
        for attempt in range(1, MAX_ATTEMPTS + 1):
            retry = idempotent and attempt < MAX_ATTEMPTS
            try:
                response = self._http.send(request, follow_redirects=False)
            except httpx.TransportError as error:
                name = type(error).__name__
                _log.warning(
                    "%s failed: %s%s", where, name, ", retrying" if retry else ""
                )
                if not retry:
                    raise ShopifyTransportError(f"{where} failed: {name}") from None
            else:
                status = response.status_code
                if status == HTTPStatus.OK:
                    _log.debug("%s %d", where, status)
                    return _json_object(response, where)
                retry = retry and status >= HTTPStatus.INTERNAL_SERVER_ERROR
                _log.warning("%s %d%s", where, status, ", retrying" if retry else "")
                if not retry:
                    raise ShopifyHTTPError(f"{where} {status}", status)
            self._sleep(backoff_seconds(attempt))
        raise AssertionError("unreachable: the last attempt returns or raises")


def _json_object(response: httpx.Response, where: str) -> Mapping[str, object]:
    try:
        body: object = response.json()
    except ValueError:
        raise ShopifyError(f"{where}: unexpected response") from None
    if not isinstance(body, dict):
        raise ShopifyError(f"{where}: unexpected response")
    return body


def _graphql_errors(body: Mapping[str, object]) -> tuple[FieldError, ...]:
    errors = body.get("errors")
    if not errors:
        return ()
    if not isinstance(errors, list):
        return (FieldError("", ()),)
    result: list[FieldError] = []
    for error in errors:
        extensions = error.get("extensions") if isinstance(error, dict) else None
        code = extensions.get("code") if isinstance(extensions, dict) else None
        path = error.get("path") if isinstance(error, dict) else None
        result.append(
            FieldError(
                code=code if isinstance(code, str) else "",
                path=tuple(p for p in path if isinstance(p, str | int))
                if isinstance(path, list)
                else (),
            )
        )
    return tuple(result)


def _scope_handles(data: Mapping[str, object]) -> set[str]:
    installation = data.get("currentAppInstallation")
    scopes = (
        installation.get("accessScopes") if isinstance(installation, dict) else None
    )
    if not isinstance(scopes, list):
        raise ShopifyError("currentAppInstallation: unexpected response")
    return {
        handle
        for scope in scopes
        if isinstance(scope, dict) and isinstance(handle := scope.get("handle"), str)
    }


def _throttle_status(body: Mapping[str, object]) -> _Throttle | None:
    extensions = body.get("extensions")
    cost = extensions.get("cost") if isinstance(extensions, dict) else None
    if not isinstance(cost, dict):
        return None
    status = cost.get("throttleStatus")
    requested = cost.get("requestedQueryCost")
    if not isinstance(status, dict) or not isinstance(requested, int | float):
        return None
    available = status.get("currentlyAvailable")
    restore_rate = status.get("restoreRate")
    if not isinstance(available, int | float) or not isinstance(
        restore_rate, int | float
    ):
        return None
    if restore_rate <= 0:
        return None
    return _Throttle(float(requested), float(available), float(restore_rate))


def _user_errors(value: object) -> tuple[UserError, ...]:
    if not isinstance(value, list):
        raise ShopifyError("inventorySetQuantities: unexpected userErrors")
    errors: list[UserError] = []
    for item in value:
        if not isinstance(item, dict):
            raise ShopifyError("inventorySetQuantities: unexpected userErrors")
        code = item.get("code")
        field = item.get("field")
        message = item.get("message")
        errors.append(
            UserError(
                code=code if isinstance(code, str) else None,
                field=tuple(str(f) for f in field) if isinstance(field, list) else (),
                message=message if isinstance(message, str) else "",
            )
        )
    return tuple(errors)


def _user_error(
    user_errors: tuple[UserError, ...], changes: tuple[QuantityChange, ...]
) -> ShopifyUserError:
    indices = sorted(
        {i for e in user_errors if (i := entry_index(e, changes)) is not None}
    )
    failed = tuple(changes[i] for i in indices)
    codes = ", ".join(e.code or "?" for e in user_errors)
    message = f"inventorySetQuantities: {codes} at entries {indices}"
    if all(e.code == CHANGE_FROM_QUANTITY_STALE for e in user_errors):
        return ChangeFromQuantityStaleError(message, user_errors, failed)
    return ShopifyUserError(message, user_errors, failed)


def entry_index(error: UserError, changes: tuple[QuantityChange, ...]) -> int | None:
    """The index in `changes` of the entry the error names, if it names one."""
    prefix_length = len(_QUANTITIES_FIELD)
    if error.field[:prefix_length] != _QUANTITIES_FIELD:
        return None
    if len(error.field) <= prefix_length or not error.field[prefix_length].isdigit():
        return None
    index = int(error.field[prefix_length])
    return index if index < len(changes) else None
