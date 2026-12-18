"""Connector configuration: one non-secret TOML file and a directory of secrets.

Each secret is one file in the secrets directory. Secrets are never read from
environment variables, so a stray variable cannot point an environment at the
wrong credentials.
"""

import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from pathlib import Path
from urllib.parse import urlsplit

import httpx

from shopify_erpnext_connector.numeric import is_integer, is_number

OPERATOR_TOKEN_PREFIX = "operator_token_"
DEFAULT_STORE_PATH = "/var/lib/shopify-erpnext-connector/connector.sqlite3"
DEFAULT_POLL_INTERVAL_SECONDS = 5
DEFAULT_PUSH_STALE_AFTER_MINUTES = 30
DEFAULT_API_PORT = 8080
DEFAULT_ERPNEXT_FIRST_TAG_PREFIX = "erpnext:"
_SECOND = timedelta(seconds=1)
_MINUTE = timedelta(minutes=1)
_HOUR = timedelta(hours=1)
DEFAULT_SETTLE_SECONDS = 120
DEFAULT_SHORTFALL_EMAIL_DELAY_HOURS = 24
_MAX_PORT = 65535

# ISO 3166 alpha-2 codes; Greece is GR here, not the EL of EU VAT numbers.
EU_MEMBER_STATES = frozenset(
    (
        "AT BE BG CY CZ DE DK EE ES FI FR GR HR HU IE "
        "IT LT LU LV MT NL PL PT RO SE SI SK"
    ).split()
)

_SHOP_DOMAIN = re.compile(r"(?:[a-z0-9-]+\.)+myshopify\.com")
_LOCATION_ID = re.compile(r"gid://shopify/Location/[0-9]+")
_OPERATOR_NAME = re.compile(r"[a-z0-9][a-z0-9_-]*")
_EMAIL_ADDRESS = re.compile(r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+")
_ERPNEXT_SCHEMES = ("http", "https")


class _AnyKeys:
    """A table whose keys are data, checked by the getter that reads it."""


_ANY_KEYS = _AnyKeys()

# Allowed field names: None marks a leaf, a mapping a nested table. Values are
# type-checked by the getters that read them.
_Schema = Mapping[str, "_Schema | _AnyKeys | None"]
_SCHEMA: _Schema = {
    "environment": None,
    "operators": None,
    "store_path": None,
    "shopify": {"shop_domain": None, "location_id": None},
    "erpnext": {"url": None, "warehouse": None},
    "email": {"enabled": None, "recipient": None, "sender": None},
    "worker": {"poll_interval_seconds": None, "push_stale_after_minutes": None},
    "api": {"port": None},
    "orders": {
        "company": None,
        "cost_center": None,
        "customer_group": None,
        "default_customer": None,
        "shipping_item": None,
        "adjustment_item": None,
        "erpnext_first_tag_prefix": None,
        "poll_interval_seconds": None,
        "settle_seconds": None,
        "shortfall_email_delay_hours": None,
        "naming_series": {
            "sales_order": None,
            "sales_invoice": None,
            "delivery_note": None,
            "payment_entry": None,
        },
        "accounts": {"debtors": None, "income": None, "shipping_income": None},
        "vat_accounts": _ANY_KEYS,
        "payment_accounts": _ANY_KEYS,
    },
}


class ConfigError(Exception):
    """The configuration or a secret file is missing or invalid."""


class Environment(StrEnum):
    STAGING = "staging"
    PRODUCTION = "production"


class Secret:
    """A secret value whose repr and str never show it."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Secret('**********')"

    __str__ = __repr__


@dataclass(frozen=True)
class ShopifyClientCredentials:
    """The app's client credentials, exchanged for an expiring access token."""

    client_id: Secret
    client_secret: Secret


# A non-expiring access token, or the client credentials to fetch expiring ones.
ShopifyCredentials = Secret | ShopifyClientCredentials


@dataclass(frozen=True)
class Secrets:
    erpnext_api_key: Secret
    erpnext_api_secret: Secret
    shopify_credentials: ShopifyCredentials
    metrics_token: Secret
    operator_tokens: Mapping[str, Secret]

    @classmethod
    def read(cls, directory: Path, operators: Sequence[str]) -> "Secrets":
        operator_tokens = {
            name: read_secret(directory / (OPERATOR_TOKEN_PREFIX + name))
            for name in operators
        }
        _reject_shared_tokens(operator_tokens)
        metrics_token_file = directory / "metrics_token"
        metrics_token = read_secret(metrics_token_file)
        for name, token in operator_tokens.items():
            # The metrics token is scraped by monitoring; as an operator token
            # it would let the scraper change the connector.
            if token.reveal() == metrics_token.reveal():
                raise ConfigError(
                    f"operator {name} has the token in {metrics_token_file}; "
                    "an operator token must differ from the metrics token"
                )
        return cls(
            erpnext_api_key=read_secret(directory / "erpnext_api_key"),
            erpnext_api_secret=read_secret(directory / "erpnext_api_secret"),
            shopify_credentials=_read_shopify_credentials(directory),
            metrics_token=metrics_token,
            operator_tokens=operator_tokens,
        )


def _read_shopify_credentials(directory: Path) -> ShopifyCredentials:
    """The access token file, or both client credential files: exactly one mode."""
    token_file = directory / "shopify_access_token"
    id_file = directory / "shopify_client_id"
    secret_file = directory / "shopify_client_secret"
    credential_files = [f for f in (id_file, secret_file) if f.exists()]
    if token_file.exists():
        if credential_files:
            raise ConfigError(
                f"both {token_file} and {credential_files[0]} exist; configure "
                "the Shopify access token or the client credentials, not both"
            )
        return read_secret(token_file)
    if not credential_files:
        raise ConfigError(
            f"missing secret file {token_file}, or both {id_file} and {secret_file}"
        )
    return ShopifyClientCredentials(
        client_id=read_secret(id_file), client_secret=read_secret(secret_file)
    )


def _reject_shared_tokens(operator_tokens: Mapping[str, Secret]) -> None:
    """Refuse two operators with one token: the audit log could name the wrong one."""
    first_with: dict[str, str] = {}
    for name, token in operator_tokens.items():
        other = first_with.setdefault(token.reveal(), name)
        if other != name:
            raise ConfigError(
                f"operators {other} and {name} have the same token; "
                "each operator needs a token of their own"
            )


@dataclass(frozen=True)
class EmailConfig:
    """Problem emails: staging turns sending off and still records problems."""

    enabled: bool
    recipient: str
    sender: str


@dataclass(frozen=True)
class WorkerConfig:
    """Tunables of the worker loop, set from measured load per environment."""

    poll_interval: timedelta
    push_stale_after: timedelta


@dataclass(frozen=True)
class ApiConfig:
    """The operator and metrics HTTP API, listening on every interface."""

    port: int


@dataclass(frozen=True)
class NamingSeries:
    """The naming series of each document the connector creates."""

    sales_order: str
    sales_invoice: str
    delivery_note: str
    payment_entry: str


@dataclass(frozen=True)
class OrdersConfig:
    """Booking Shopify orders in ERPNext: masters, accounts and tunables.

    `vat_accounts` maps every EU member state (ISO 3166 alpha-2) to the VAT
    account of sales to it; `payment_accounts` maps a Shopify gateway name
    to the account its payments go to. `poll_interval` None polls every pass.
    `shipping_item` and `adjustment_item` are the service items of a credit
    note's returned shipping and of its adjustment to the cash refunded.
    """

    company: str
    cost_center: str
    customer_group: str
    default_customer: str
    naming_series: NamingSeries
    debtors_account: str
    income_account: str
    shipping_income_account: str
    vat_accounts: Mapping[str, str]
    payment_accounts: Mapping[str, str]
    shipping_item: str | None
    adjustment_item: str | None
    erpnext_first_tag_prefix: str
    poll_interval: timedelta | None
    settle_time: timedelta
    shortfall_email_delay: timedelta

    @property
    def accounts(self) -> tuple[str, ...]:
        """Every configured account, each once."""
        return tuple(
            dict.fromkeys(
                [
                    self.debtors_account,
                    self.income_account,
                    self.shipping_income_account,
                    *self.vat_accounts.values(),
                    *self.payment_accounts.values(),
                ]
            )
        )


@dataclass(frozen=True)
class Config:
    environment: Environment
    shop_domain: str
    location_id: str
    erpnext_url: str
    warehouse: str
    email: EmailConfig
    worker: WorkerConfig
    api: ApiConfig
    store_path: Path
    secrets: Secrets
    # None runs inventory sync only, without any order checks.
    orders: OrdersConfig | None


def load_config(config_path: Path, secrets_dir: Path) -> Config:
    document = _Document(config_path, _read_toml(config_path))
    document.reject_unknown_fields(document.data, _SCHEMA, prefix="")

    environment_name = document.string("environment")
    try:
        environment = Environment(environment_name)
    except ValueError:
        allowed = ", ".join(e.value for e in Environment)
        raise document.error(
            f"'environment' must be one of {allowed}, not {environment_name!r}"
        ) from None

    shop_domain = document.string("shopify.shop_domain")
    if not _SHOP_DOMAIN.fullmatch(shop_domain):
        raise document.error(
            "'shopify.shop_domain' must be a bare *.myshopify.com host name"
        )

    location_id = document.string("shopify.location_id")
    if not _LOCATION_ID.fullmatch(location_id):
        raise document.error(
            "'shopify.location_id' must be a Shopify location GID "
            "(gid://shopify/Location/<number>)"
        )

    try:
        erpnext_url = check_erpnext_url(document.string("erpnext.url"))
    except ValueError as error:
        raise document.error(f"'erpnext.url' {error}") from None

    return Config(
        environment=environment,
        shop_domain=shop_domain,
        location_id=location_id,
        erpnext_url=erpnext_url,
        warehouse=document.string("erpnext.warehouse"),
        email=EmailConfig(
            enabled=document.boolean("email.enabled"),
            recipient=document.email_address("email.recipient"),
            sender=document.email_address("email.sender"),
        ),
        worker=WorkerConfig(
            poll_interval=document.duration(
                "worker.poll_interval_seconds",
                document.positive_number(
                    "worker.poll_interval_seconds", DEFAULT_POLL_INTERVAL_SECONDS
                ),
                _SECOND,
            ),
            push_stale_after=document.duration(
                "worker.push_stale_after_minutes",
                document.positive_integer(
                    "worker.push_stale_after_minutes", DEFAULT_PUSH_STALE_AFTER_MINUTES
                ),
                _MINUTE,
            ),
        ),
        api=ApiConfig(port=document.port("api.port", DEFAULT_API_PORT)),
        store_path=Path(
            document.string("store_path")
            if document.has("store_path")
            else DEFAULT_STORE_PATH
        ),
        secrets=Secrets.read(secrets_dir, document.operators()),
        orders=_orders(document) if document.has("orders") else None,
    )


def _orders(document: "_Document") -> OrdersConfig:
    vat_accounts = document.string_map("orders.vat_accounts")
    for country in vat_accounts:
        if country not in EU_MEMBER_STATES:
            raise document.error(
                f"'orders.vat_accounts.{country}' is not an EU member state "
                "(ISO 3166 alpha-2, Greece as GR)"
            )
    missing = sorted(EU_MEMBER_STATES - vat_accounts.keys())
    if missing:
        raise document.error(
            "'orders.vat_accounts' has no account for EU member states "
            + ", ".join(missing)
        )
    return OrdersConfig(
        company=document.string("orders.company"),
        cost_center=document.string("orders.cost_center"),
        customer_group=document.string("orders.customer_group"),
        default_customer=document.string("orders.default_customer"),
        naming_series=NamingSeries(
            sales_order=document.string("orders.naming_series.sales_order"),
            sales_invoice=document.string("orders.naming_series.sales_invoice"),
            delivery_note=document.string("orders.naming_series.delivery_note"),
            payment_entry=document.string("orders.naming_series.payment_entry"),
        ),
        debtors_account=document.string("orders.accounts.debtors"),
        income_account=document.string("orders.accounts.income"),
        shipping_income_account=document.string("orders.accounts.shipping_income"),
        vat_accounts=vat_accounts,
        payment_accounts=document.string_map("orders.payment_accounts"),
        shipping_item=document.optional_string("orders.shipping_item"),
        adjustment_item=document.optional_string("orders.adjustment_item"),
        erpnext_first_tag_prefix=(
            document.string("orders.erpnext_first_tag_prefix")
            if document.has("orders.erpnext_first_tag_prefix")
            else DEFAULT_ERPNEXT_FIRST_TAG_PREFIX
        ),
        poll_interval=(
            document.duration(
                "orders.poll_interval_seconds",
                document.positive_number("orders.poll_interval_seconds", 0),
                _SECOND,
            )
            if document.has("orders.poll_interval_seconds")
            else None
        ),
        settle_time=document.duration(
            "orders.settle_seconds",
            document.positive_number("orders.settle_seconds", DEFAULT_SETTLE_SECONDS),
            _SECOND,
        ),
        shortfall_email_delay=document.duration(
            "orders.shortfall_email_delay_hours",
            document.positive_number(
                "orders.shortfall_email_delay_hours",
                DEFAULT_SHORTFALL_EMAIL_DELAY_HOURS,
            ),
            _HOUR,
        ),
    )


class _Document:
    def __init__(self, path: Path, data: Mapping[str, object]) -> None:
        self.path = path
        self.data = data

    def error(self, message: str) -> ConfigError:
        return ConfigError(f"{self.path}: {message}")

    def reject_unknown_fields(
        self, table: Mapping[str, object], schema: _Schema, prefix: str
    ) -> None:
        for key, value in table.items():
            dotted = prefix + key
            if key not in schema:
                raise self.error(f"unknown field '{dotted}'")
            expected = schema[key]
            if expected is None:
                continue
            if not isinstance(value, Mapping):
                raise self.error(f"'{dotted}' must be a table")
            if not isinstance(expected, _AnyKeys):
                self.reject_unknown_fields(value, expected, prefix=dotted + ".")

    def value(self, dotted: str) -> object:
        table: Mapping[str, object] = self.data
        *parents, key = dotted.split(".")
        for parent in parents:
            child = table.get(parent)
            if not isinstance(child, Mapping):
                raise self.error(f"missing required field '{dotted}'")
            table = child
        value = table.get(key)
        if value is None:
            raise self.error(f"missing required field '{dotted}'")
        return value

    def has(self, dotted: str) -> bool:
        try:
            self.value(dotted)
        except ConfigError:
            return False
        return True

    def positive_number(self, dotted: str, default: float) -> float:
        if not self.has(dotted):
            return default
        value = self.value(dotted)
        if not is_number(value) or value <= 0:
            raise self.error(f"'{dotted}' must be a positive number")
        return value

    def duration(self, dotted: str, amount: float, unit: timedelta) -> timedelta:
        try:
            return amount * unit
        except OverflowError:
            raise self.error(f"'{dotted}' is too large") from None

    def positive_integer(self, dotted: str, default: int) -> int:
        if not self.has(dotted):
            return default
        value = self.value(dotted)
        if not is_integer(value) or value <= 0:
            raise self.error(f"'{dotted}' must be a positive whole number")
        return value

    def port(self, dotted: str, default: int) -> int:
        if not self.has(dotted):
            return default
        value = self.value(dotted)
        if not is_integer(value) or not 1 <= value <= _MAX_PORT:
            raise self.error(f"'{dotted}' must be a whole number from 1 to {_MAX_PORT}")
        return value

    def string(self, dotted: str) -> str:
        value = self.value(dotted)
        if not isinstance(value, str) or not value:
            raise self.error(f"'{dotted}' must be a non-empty string")
        return value

    def optional_string(self, dotted: str) -> str | None:
        return self.string(dotted) if self.has(dotted) else None

    def string_map(self, dotted: str) -> dict[str, str]:
        """A table of non-empty strings; its keys are data, not field names."""
        table = self.value(dotted)
        if not isinstance(table, Mapping):
            raise self.error(f"'{dotted}' must be a table")
        result: dict[str, str] = {}
        for key, value in table.items():
            if not isinstance(value, str) or not value:
                raise self.error(f"'{dotted}.{key}' must be a non-empty string")
            result[str(key)] = value
        return result

    def boolean(self, dotted: str) -> bool:
        value = self.value(dotted)
        if not isinstance(value, bool):
            raise self.error(f"'{dotted}' must be true or false")
        return value

    def email_address(self, dotted: str) -> str:
        value = self.string(dotted)
        if not _EMAIL_ADDRESS.fullmatch(value):
            raise self.error(f"'{dotted}' must be a bare email address")
        return value

    def operators(self) -> list[str]:
        names = self.data.get("operators", [])
        if not isinstance(names, list) or not all(
            isinstance(name, str) and _OPERATOR_NAME.fullmatch(name) for name in names
        ):
            raise self.error(
                "'operators' must be a list of names of lowercase letters, "
                "digits, '_' and '-'"
            )
        return [str(name) for name in names]


def _read_toml(path: Path) -> Mapping[str, object]:
    try:
        with path.open("rb") as file:
            return tomllib.load(file)
    except FileNotFoundError:
        raise ConfigError(f"config file not found: {path}") from None
    except OSError as error:
        raise ConfigError(f"cannot read config file {path}: {error.strerror}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"config file {path} is not valid UTF-8") from None
    except tomllib.TOMLDecodeError as error:
        raise ConfigError(f"{path}: invalid TOML: {error}") from None


def check_erpnext_url(url: str) -> str:
    """`url` without a trailing slash, or ValueError saying why it is not an
    ERPNext base URL. The message never quotes the URL: it may hold a password.
    """
    not_a_base_url = ValueError("must be an http(s) base URL")
    try:
        parts = urlsplit(url)
        _ = parts.port  # raises on a port that is not a number in range
        _ = httpx.URL(url)  # stricter about hosts than urlsplit
    except (ValueError, httpx.InvalidURL):
        raise not_a_base_url from None
    if (
        parts.scheme not in _ERPNEXT_SCHEMES
        or not parts.hostname
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise not_a_base_url
    if parts.username is not None or parts.password is not None:
        raise ValueError("must not carry credentials; they belong in secret files")
    return url.rstrip("/")


def read_secret(path: Path) -> Secret:
    """The secret in the file at `path`, without its trailing newline."""
    # Errors name the file only: an OS or decode error message can quote content.
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(f"missing secret file {path}") from None
    except OSError as error:
        raise ConfigError(f"cannot read secret file {path}: {error.strerror}") from None
    except UnicodeDecodeError:
        raise ConfigError(f"secret file {path} is not valid UTF-8") from None
    value = text.rstrip("\r\n")
    if not value:
        raise ConfigError(f"secret file {path} is empty")
    return Secret(value)
