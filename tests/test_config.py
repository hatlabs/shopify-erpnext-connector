from datetime import timedelta
from pathlib import Path

import pytest

from shopify_erpnext_connector.config import (
    DEFAULT_API_PORT,
    DEFAULT_STORE_PATH,
    ApiConfig,
    ConfigError,
    EmailConfig,
    Environment,
    NamingSeries,
    OrdersConfig,
    Secret,
    ShopifyClientCredentials,
    WorkerConfig,
    load_config,
)

SHOP_DOMAIN = "example.myshopify.com"
LOCATION_ID = "gid://shopify/Location/1234567890"
ERPNEXT_URL = "https://erpnext.example.com"
WAREHOUSE = "Stores - TEST"
RECIPIENT = "operator@example.com"
SENDER = "notifications@example.com"

CONFIG_TOML = f"""\
environment = "staging"
operators = ["alice"]

[shopify]
shop_domain = "{SHOP_DOMAIN}"
location_id = "{LOCATION_ID}"

[erpnext]
url = "{ERPNEXT_URL}"
warehouse = "{WAREHOUSE}"

[email]
enabled = false
recipient = "{RECIPIENT}"
sender = "{SENDER}"
"""

SECRET_VALUES = {
    "erpnext_api_key": "test-erpnext-key",
    "erpnext_api_secret": "test-erpnext-secret",
    "shopify_access_token": "test-shopify-token",
    "metrics_token": "test-metrics-token",
    "operator_token_alice": "test-operator-token",
}


@pytest.fixture
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(CONFIG_TOML)
    return path


@pytest.fixture
def secrets_dir(tmp_path: Path) -> Path:
    directory = tmp_path / "secrets"
    directory.mkdir()
    for name, value in SECRET_VALUES.items():
        (directory / name).write_text(value)
    return directory


def test_config_and_secrets_pin_the_environment(
    config_path: Path, secrets_dir: Path
) -> None:
    config = load_config(config_path, secrets_dir)

    assert config.environment is Environment.STAGING
    assert config.shop_domain == SHOP_DOMAIN
    assert config.location_id == LOCATION_ID
    assert config.erpnext_url == ERPNEXT_URL
    assert config.warehouse == WAREHOUSE
    assert config.email == EmailConfig(
        enabled=False, recipient=RECIPIENT, sender=SENDER
    )
    assert config.secrets.erpnext_api_key.reveal() == "test-erpnext-key"
    assert config.secrets.erpnext_api_secret.reveal() == "test-erpnext-secret"
    shopify = config.secrets.shopify_credentials
    assert isinstance(shopify, Secret)
    assert shopify.reveal() == "test-shopify-token"
    assert config.secrets.metrics_token.reveal() == "test-metrics-token"
    assert {
        name: token.reveal() for name, token in config.secrets.operator_tokens.items()
    } == {"alice": "test-operator-token"}


def test_production_environment_is_accepted(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(
        CONFIG_TOML.replace('environment = "staging"', 'environment = "production"')
    )

    assert load_config(config_path, secrets_dir).environment is Environment.PRODUCTION


def test_missing_secret_file_names_the_file_without_any_value(
    config_path: Path, secrets_dir: Path
) -> None:
    (secrets_dir / "shopify_access_token").unlink()

    with pytest.raises(ConfigError) as excinfo:
        load_config(config_path, secrets_dir)

    message = str(excinfo.value)
    assert str(secrets_dir / "shopify_access_token") in message
    for value in SECRET_VALUES.values():
        assert value not in message


def test_missing_operator_token_file_names_the_file(
    config_path: Path, secrets_dir: Path
) -> None:
    (secrets_dir / "operator_token_alice").unlink()

    with pytest.raises(ConfigError, match="operator_token_alice"):
        load_config(config_path, secrets_dir)


def test_secret_in_environment_variable_is_ignored(
    config_path: Path, secrets_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SHOPIFY_ACCESS_TOKEN", "token-from-env")
    monkeypatch.setenv("shopify_access_token", "token-from-env")

    monkeypatch.setenv("SHOPIFY_CLIENT_SECRET", "secret-from-env")

    shopify = load_config(config_path, secrets_dir).secrets.shopify_credentials
    assert isinstance(shopify, Secret)
    assert shopify.reveal() == "test-shopify-token"

    (secrets_dir / "shopify_access_token").unlink()
    with pytest.raises(ConfigError, match="shopify_access_token"):
        load_config(config_path, secrets_dir)


CLIENT_ID = "test-shopify-client-id"
CLIENT_SECRET = "test-shopify-client-secret"


def use_client_credentials(secrets_dir: Path) -> None:
    (secrets_dir / "shopify_access_token").unlink()
    (secrets_dir / "shopify_client_id").write_text(CLIENT_ID)
    (secrets_dir / "shopify_client_secret").write_text(CLIENT_SECRET)


def test_shopify_client_credentials_replace_the_access_token(
    config_path: Path, secrets_dir: Path
) -> None:
    use_client_credentials(secrets_dir)

    shopify = load_config(config_path, secrets_dir).secrets.shopify_credentials

    assert isinstance(shopify, ShopifyClientCredentials)
    assert shopify.client_id.reveal() == CLIENT_ID
    assert shopify.client_secret.reveal() == CLIENT_SECRET
    assert CLIENT_SECRET not in repr(shopify)


@pytest.mark.parametrize("name", ["shopify_client_id", "shopify_client_secret"])
def test_access_token_beside_client_credentials_is_rejected(
    config_path: Path, secrets_dir: Path, name: str
) -> None:
    (secrets_dir / name).write_text(f"test-{name}")

    with pytest.raises(ConfigError) as excinfo:
        load_config(config_path, secrets_dir)

    message = str(excinfo.value)
    assert "shopify_access_token" in message
    assert name in message
    assert "not both" in message
    assert f"test-{name}" not in message
    assert "test-shopify-token" not in message


@pytest.mark.parametrize(
    ("kept", "missing"),
    [
        ("shopify_client_id", "shopify_client_secret"),
        ("shopify_client_secret", "shopify_client_id"),
    ],
)
def test_one_client_credential_without_the_other_is_rejected(
    config_path: Path, secrets_dir: Path, kept: str, missing: str
) -> None:
    use_client_credentials(secrets_dir)
    (secrets_dir / missing).unlink()

    with pytest.raises(ConfigError) as excinfo:
        load_config(config_path, secrets_dir)

    message = str(excinfo.value)
    assert f"missing secret file {secrets_dir / missing}" in message
    assert CLIENT_ID not in message
    assert CLIENT_SECRET not in message


def test_no_shopify_credentials_names_both_modes(
    config_path: Path, secrets_dir: Path
) -> None:
    (secrets_dir / "shopify_access_token").unlink()

    with pytest.raises(ConfigError) as excinfo:
        load_config(config_path, secrets_dir)

    message = str(excinfo.value)
    assert str(secrets_dir / "shopify_access_token") in message
    assert str(secrets_dir / "shopify_client_id") in message
    assert str(secrets_dir / "shopify_client_secret") in message


def test_empty_client_secret_file_is_rejected(
    config_path: Path, secrets_dir: Path
) -> None:
    use_client_credentials(secrets_dir)
    (secrets_dir / "shopify_client_secret").write_text("\n")

    with pytest.raises(ConfigError, match="shopify_client_secret is empty"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize("ending", ["\n", "\r\n"])
def test_trailing_newline_is_stripped_from_secret(
    config_path: Path, secrets_dir: Path, ending: str
) -> None:
    (secrets_dir / "erpnext_api_key").write_text(f"key with spaces{ending}")

    config = load_config(config_path, secrets_dir)

    assert config.secrets.erpnext_api_key.reveal() == "key with spaces"


def test_empty_secret_file_is_rejected(config_path: Path, secrets_dir: Path) -> None:
    (secrets_dir / "metrics_token").write_text("\n")

    with pytest.raises(ConfigError, match="metrics_token"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize(
    ("removed_line", "field"),
    [
        ('environment = "staging"\n', "environment"),
        (f'shop_domain = "{SHOP_DOMAIN}"\n', "shopify.shop_domain"),
        (f'location_id = "{LOCATION_ID}"\n', "shopify.location_id"),
        (f'url = "{ERPNEXT_URL}"\n', "erpnext.url"),
        (f'warehouse = "{WAREHOUSE}"\n', "erpnext.warehouse"),
        ("enabled = false\n", "email.enabled"),
        (f'recipient = "{RECIPIENT}"\n', "email.recipient"),
        (f'sender = "{SENDER}"\n', "email.sender"),
    ],
)
def test_missing_mandatory_field_fails_naming_it(
    config_path: Path, secrets_dir: Path, removed_line: str, field: str
) -> None:
    config_path.write_text(CONFIG_TOML.replace(removed_line, ""))

    with pytest.raises(ConfigError, match=f"'{field}'"):
        load_config(config_path, secrets_dir)


def test_email_sending_can_be_enabled(config_path: Path, secrets_dir: Path) -> None:
    config_path.write_text(CONFIG_TOML.replace("enabled = false", "enabled = true"))

    assert load_config(config_path, secrets_dir).email.enabled is True


def test_email_enabled_must_be_a_boolean(config_path: Path, secrets_dir: Path) -> None:
    config_path.write_text(CONFIG_TOML.replace("enabled = false", 'enabled = "no"'))

    with pytest.raises(ConfigError, match="'email.enabled' must be true or false"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize("field", ["recipient", "sender"])
@pytest.mark.parametrize(
    "address",
    ["operator", "operator@", "@example.com", "Operator <operator@example.com>"],
)
def test_email_address_must_be_a_bare_address(
    config_path: Path, secrets_dir: Path, field: str, address: str
) -> None:
    original = RECIPIENT if field == "recipient" else SENDER
    config_path.write_text(
        CONFIG_TOML.replace(f'{field} = "{original}"', f'{field} = "{address}"')
    )

    with pytest.raises(ConfigError, match=f"'email.{field}'"):
        load_config(config_path, secrets_dir)


def test_unknown_environment_name_is_rejected(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(
        CONFIG_TOML.replace('environment = "staging"', 'environment = "prod"')
    )

    with pytest.raises(ConfigError, match="environment"):
        load_config(config_path, secrets_dir)


def test_unknown_field_is_rejected(config_path: Path, secrets_dir: Path) -> None:
    config_path.write_text(CONFIG_TOML + 'shop_domian = "typo.example.com"\n')

    with pytest.raises(ConfigError, match="shop_domian"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize(
    "shop_domain",
    ["https://example.myshopify.com", "example.com", "example.myshopify.com/admin"],
)
def test_shop_domain_must_be_a_bare_myshopify_host(
    config_path: Path, secrets_dir: Path, shop_domain: str
) -> None:
    config_path.write_text(CONFIG_TOML.replace(SHOP_DOMAIN, shop_domain))

    with pytest.raises(ConfigError, match="shopify.shop_domain"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize(
    "url",
    ["erpnext.example.com", "ftp://erpnext.example.com", "https://[v1.example]"],
)
def test_erpnext_url_must_be_http_or_https(
    config_path: Path, secrets_dir: Path, url: str
) -> None:
    config_path.write_text(CONFIG_TOML.replace(ERPNEXT_URL, url))

    with pytest.raises(ConfigError, match="erpnext.url"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize(
    "location_id",
    ["1234567890", "gid://shopify/Product/1", "gid://shopify/Location/abc"],
)
def test_location_id_must_be_a_location_gid(
    config_path: Path, secrets_dir: Path, location_id: str
) -> None:
    config_path.write_text(CONFIG_TOML.replace(LOCATION_ID, location_id))

    with pytest.raises(ConfigError, match="shopify.location_id"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize(
    "url",
    [
        "https://",
        "https://erpnext.example.com/app",
        "https://erpnext.example.com/?a=1",
        "https://erpnext.example.com/#x",
        "http://[::1",
        "https://erpnext.example.com:http",
        "https://erpnext.example.com:99999",
    ],
)
def test_erpnext_url_must_be_a_base_url(
    config_path: Path, secrets_dir: Path, url: str
) -> None:
    config_path.write_text(CONFIG_TOML.replace(ERPNEXT_URL, url))

    with pytest.raises(ConfigError, match="erpnext.url"):
        load_config(config_path, secrets_dir)


def test_erpnext_url_trailing_slash_is_dropped(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(CONFIG_TOML.replace(ERPNEXT_URL, ERPNEXT_URL + "/"))

    assert load_config(config_path, secrets_dir).erpnext_url == ERPNEXT_URL


@pytest.mark.parametrize(
    "url",
    [
        "https://admin-u5er:s3cr3t-pw@erpnext.example.com",
        "https://admin-u5er@erpnext.example.com",
        "https://:s3cr3t-pw@erpnext.example.com",
    ],
)
def test_erpnext_url_with_credentials_is_rejected_without_echoing_them(
    config_path: Path, secrets_dir: Path, url: str
) -> None:
    config_path.write_text(CONFIG_TOML.replace(ERPNEXT_URL, url))

    with pytest.raises(ConfigError, match="erpnext.url") as excinfo:
        load_config(config_path, secrets_dir)

    assert "s3cr3t-pw" not in str(excinfo.value)
    assert "admin-u5er" not in str(excinfo.value)


def test_operator_name_cannot_escape_the_secrets_directory(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(CONFIG_TOML.replace('["alice"]', '["../alice"]'))

    with pytest.raises(ConfigError, match="operators"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize(
    ("original", "replacement"),
    [
        (f'location_id = "{LOCATION_ID}"', "location_id = 1234567890"),
        ('environment = "staging"', 'environment = ""'),
    ],
)
def test_field_that_is_not_a_non_empty_string_is_rejected(
    config_path: Path, secrets_dir: Path, original: str, replacement: str
) -> None:
    config_path.write_text(CONFIG_TOML.replace(original, replacement))

    with pytest.raises(ConfigError, match="must be a non-empty string"):
        load_config(config_path, secrets_dir)


def test_table_given_as_a_string_is_rejected(
    config_path: Path, secrets_dir: Path
) -> None:
    shopify_table = (
        f'[shopify]\nshop_domain = "{SHOP_DOMAIN}"\nlocation_id = "{LOCATION_ID}"\n'
    )
    config_path.write_text('shopify = "x"\n' + CONFIG_TOML.replace(shopify_table, ""))

    with pytest.raises(ConfigError, match="'shopify' must be a table"):
        load_config(config_path, secrets_dir)


def test_operators_given_as_a_string_is_rejected(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(CONFIG_TOML.replace('["alice"]', '"alice"'))

    with pytest.raises(ConfigError, match="operators"):
        load_config(config_path, secrets_dir)


def test_operators_sharing_a_token_are_rejected_without_showing_it(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(
        CONFIG_TOML.replace('["alice"]', '["alice", "bob", "carol"]')
    )
    (secrets_dir / "operator_token_bob").write_text("test-other-token")
    (secrets_dir / "operator_token_carol").write_text("test-operator-token\n")

    with pytest.raises(ConfigError) as excinfo:
        load_config(config_path, secrets_dir)

    message = str(excinfo.value)
    assert "alice" in message
    assert "carol" in message
    assert "bob" not in message
    assert "test-operator-token" not in message


def test_operator_token_equal_to_the_metrics_token_is_rejected_without_showing_it(
    config_path: Path, secrets_dir: Path
) -> None:
    (secrets_dir / "operator_token_alice").write_text("test-metrics-token")

    with pytest.raises(ConfigError) as excinfo:
        load_config(config_path, secrets_dir)

    message = str(excinfo.value)
    assert "alice" in message
    assert str(secrets_dir / "metrics_token") in message
    assert "test-metrics-token" not in message.replace(
        str(secrets_dir / "metrics_token"), ""
    )


def test_operators_with_distinct_tokens_are_accepted(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(CONFIG_TOML.replace('["alice"]', '["alice", "bob"]'))
    (secrets_dir / "operator_token_bob").write_text("test-other-token")

    tokens = load_config(config_path, secrets_dir).secrets.operator_tokens

    assert set(tokens) == {"alice", "bob"}


def test_config_without_operators_has_no_operator_tokens(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(CONFIG_TOML.replace('operators = ["alice"]\n', ""))

    assert load_config(config_path, secrets_dir).secrets.operator_tokens == {}


def test_secret_that_is_not_utf8_names_the_file_without_its_content(
    config_path: Path, secrets_dir: Path
) -> None:
    (secrets_dir / "erpnext_api_key").write_bytes(b"\xff\xfeleaky-secret-value")

    with pytest.raises(ConfigError) as excinfo:
        load_config(config_path, secrets_dir)

    message = str(excinfo.value)
    assert str(secrets_dir / "erpnext_api_key") in message
    assert "leaky-secret-value" not in message


def test_secret_path_that_is_a_directory_cannot_be_read(
    config_path: Path, secrets_dir: Path
) -> None:
    (secrets_dir / "metrics_token").unlink()
    (secrets_dir / "metrics_token").mkdir()

    with pytest.raises(ConfigError, match="cannot read secret file"):
        load_config(config_path, secrets_dir)


def test_missing_config_file_names_the_path(tmp_path: Path, secrets_dir: Path) -> None:
    missing = tmp_path / "absent.toml"

    with pytest.raises(ConfigError, match=str(missing)):
        load_config(missing, secrets_dir)


def test_invalid_toml_names_the_path(config_path: Path, secrets_dir: Path) -> None:
    config_path.write_text("environment = \n")

    with pytest.raises(ConfigError, match=str(config_path)):
        load_config(config_path, secrets_dir)


def test_config_that_is_not_utf8_names_the_path(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_bytes(b'# K\xe4ytt\xf6\nenvironment = "staging"\n')

    with pytest.raises(ConfigError, match=f"{config_path} is not valid UTF-8"):
        load_config(config_path, secrets_dir)


def test_secret_repr_and_str_never_show_the_value() -> None:
    secret = Secret("hunter2")

    assert "hunter2" not in repr(secret)
    assert "hunter2" not in str(secret)
    assert "hunter2" not in f"{secret}"


def test_config_repr_never_shows_secret_values(
    config_path: Path, secrets_dir: Path
) -> None:
    config_repr = repr(load_config(config_path, secrets_dir))

    for value in SECRET_VALUES.values():
        assert value not in config_repr


def test_example_config_loads(tmp_path: Path) -> None:
    example = Path(__file__).parent.parent / "config.example.toml"
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for name in [
        "erpnext_api_key",
        "erpnext_api_secret",
        "shopify_access_token",
        "metrics_token",
        "operator_token_alice",
    ]:
        (secrets / name).write_text(f"placeholder-{name}")

    config = load_config(example, secrets)
    assert config.shop_domain == "example.myshopify.com"
    assert config.api.port == DEFAULT_API_PORT
    assert config.orders is not None
    assert config.orders.vat_accounts["GR"] == "VAT GR - EX"


def test_worker_settings_and_store_path_have_defaults(
    config_path: Path, secrets_dir: Path
) -> None:
    config = load_config(config_path, secrets_dir)

    assert config.worker == WorkerConfig(
        poll_interval=timedelta(seconds=5), push_stale_after=timedelta(minutes=30)
    )
    assert config.store_path == Path(DEFAULT_STORE_PATH)


def test_worker_settings_and_store_path_can_be_set(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(
        'store_path = "/data/connector.sqlite3"\n'
        + CONFIG_TOML
        + "\n[worker]\npoll_interval_seconds = 2.5\npush_stale_after_minutes = 45\n"
    )

    config = load_config(config_path, secrets_dir)

    assert config.worker == WorkerConfig(
        poll_interval=timedelta(seconds=2.5), push_stale_after=timedelta(minutes=45)
    )
    assert config.store_path == Path("/data/connector.sqlite3")


@pytest.mark.parametrize("value", ["0", "-1", '"5"', "true"])
def test_poll_interval_must_be_a_positive_number(
    config_path: Path, secrets_dir: Path, value: str
) -> None:
    config_path.write_text(
        CONFIG_TOML + f"\n[worker]\npoll_interval_seconds = {value}\n"
    )

    with pytest.raises(
        ConfigError, match="'worker.poll_interval_seconds' must be a positive number"
    ):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize("value", ["0", "-1", "1.5", '"30"', "true"])
def test_push_stale_after_must_be_a_positive_whole_number(
    config_path: Path, secrets_dir: Path, value: str
) -> None:
    config_path.write_text(
        CONFIG_TOML + f"\n[worker]\npush_stale_after_minutes = {value}\n"
    )

    with pytest.raises(
        ConfigError,
        match="'worker.push_stale_after_minutes' must be a positive whole number",
    ):
        load_config(config_path, secrets_dir)


def test_unknown_worker_field_is_rejected(config_path: Path, secrets_dir: Path) -> None:
    config_path.write_text(CONFIG_TOML + "\n[worker]\npoll_interval = 5\n")

    with pytest.raises(ConfigError, match="worker.poll_interval"):
        load_config(config_path, secrets_dir)


def test_store_path_must_be_a_non_empty_string(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text('store_path = ""\n' + CONFIG_TOML)

    with pytest.raises(ConfigError, match="'store_path' must be a non-empty string"):
        load_config(config_path, secrets_dir)


def test_api_port_has_a_default(config_path: Path, secrets_dir: Path) -> None:
    assert load_config(config_path, secrets_dir).api == ApiConfig(port=DEFAULT_API_PORT)


@pytest.mark.parametrize("port", [1, 9000, 65535])
def test_api_port_can_be_set(config_path: Path, secrets_dir: Path, port: int) -> None:
    config_path.write_text(CONFIG_TOML + f"\n[api]\nport = {port}\n")

    assert load_config(config_path, secrets_dir).api == ApiConfig(port=port)


@pytest.mark.parametrize("value", ["0", "-1", "65536", "80.5", '"8080"', "true"])
def test_api_port_must_be_a_port_number(
    config_path: Path, secrets_dir: Path, value: str
) -> None:
    config_path.write_text(CONFIG_TOML + f"\n[api]\nport = {value}\n")

    with pytest.raises(
        ConfigError, match="'api.port' must be a whole number from 1 to 65535"
    ):
        load_config(config_path, secrets_dir)


def test_unknown_api_field_is_rejected(config_path: Path, secrets_dir: Path) -> None:
    config_path.write_text(CONFIG_TOML + '\n[api]\nhost = "0.0.0.0"\n')

    with pytest.raises(ConfigError, match="api.host"):
        load_config(config_path, secrets_dir)


EU_MEMBER_STATES = (
    "AT BE BG CY CZ DE DK EE ES FI FR GR HR HU IE IT LT LU LV MT NL PL PT RO SE SI SK"
).split()
VAT_ACCOUNTS_TOML = "".join(f'{c} = "VAT {c} - EX"\n' for c in EU_MEMBER_STATES)

ORDERS_TOML = f"""
[orders]
company = "Example Company"
cost_center = "Main - EX"
customer_group = "Shopify Customers"
default_customer = "Shopify Guest"
shipping_item = "SHIPPING"
adjustment_item = "ADJUSTMENT"

[orders.naming_series]
sales_order = "SO-SHOP-.YYYY.-"
sales_invoice = "SI-SHOP-.YYYY.-"
delivery_note = "DN-SHOP-.YYYY.-"
payment_entry = "PE-SHOP-.YYYY.-"

[orders.accounts]
debtors = "Debtors - EX"
income = "Sales - EX"
shipping_income = "Shipping Income - EX"

[orders.vat_accounts]
{VAT_ACCOUNTS_TOML}
[orders.payment_accounts]
shopify_payments = "Shopify Payments - EX"
paypal = "PayPal - EX"
"Bank Deposit" = "Bank - EX"
"""


def with_orders(old: str = "", new: str = "") -> str:
    return CONFIG_TOML + ORDERS_TOML.replace(old, new)


def test_config_without_orders_section_has_no_orders(
    config_path: Path, secrets_dir: Path
) -> None:
    assert load_config(config_path, secrets_dir).orders is None


def test_full_orders_section_parses_with_defaults(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(with_orders())

    orders = load_config(config_path, secrets_dir).orders

    assert orders == OrdersConfig(
        company="Example Company",
        cost_center="Main - EX",
        customer_group="Shopify Customers",
        default_customer="Shopify Guest",
        naming_series=NamingSeries(
            sales_order="SO-SHOP-.YYYY.-",
            sales_invoice="SI-SHOP-.YYYY.-",
            delivery_note="DN-SHOP-.YYYY.-",
            payment_entry="PE-SHOP-.YYYY.-",
        ),
        debtors_account="Debtors - EX",
        income_account="Sales - EX",
        shipping_income_account="Shipping Income - EX",
        vat_accounts={c: f"VAT {c} - EX" for c in EU_MEMBER_STATES},
        payment_accounts={
            "shopify_payments": "Shopify Payments - EX",
            "paypal": "PayPal - EX",
            "Bank Deposit": "Bank - EX",
        },
        shipping_item="SHIPPING",
        adjustment_item="ADJUSTMENT",
        erpnext_first_tag_prefix="erpnext:",
        poll_interval=None,
        settle_time=timedelta(seconds=120),
        shortfall_email_delay=timedelta(hours=24),
    )


def test_every_configured_account_is_listed_once(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(
        with_orders('paypal = "PayPal - EX"', 'paypal = "Bank - EX"')
    )

    orders = load_config(config_path, secrets_dir).orders

    assert orders is not None
    assert sorted(orders.accounts) == sorted(
        {
            "Debtors - EX",
            "Sales - EX",
            "Shipping Income - EX",
            "Shopify Payments - EX",
            "Bank - EX",
            *(f"VAT {c} - EX" for c in EU_MEMBER_STATES),
        }
    )


def test_order_tunables_can_be_set(config_path: Path, secrets_dir: Path) -> None:
    config_path.write_text(
        with_orders(
            "[orders]\n",
            "[orders]\n"
            'erpnext_first_tag_prefix = "erp-"\n'
            "poll_interval_seconds = 30\n"
            "settle_seconds = 60.5\n"
            "shortfall_email_delay_hours = 2\n",
        )
    )

    orders = load_config(config_path, secrets_dir).orders

    assert orders is not None
    assert orders.erpnext_first_tag_prefix == "erp-"
    assert orders.poll_interval == timedelta(seconds=30)
    assert orders.settle_time == timedelta(seconds=60.5)
    assert orders.shortfall_email_delay == timedelta(hours=2)


@pytest.mark.parametrize(
    "field", ["poll_interval_seconds", "settle_seconds", "shortfall_email_delay_hours"]
)
@pytest.mark.parametrize("value", ["0", "-1", '"5"', "true"])
def test_order_durations_must_be_positive_numbers(
    config_path: Path, secrets_dir: Path, field: str, value: str
) -> None:
    config_path.write_text(with_orders("[orders]\n", f"[orders]\n{field} = {value}\n"))

    with pytest.raises(
        ConfigError, match=f"'orders.{field}' must be a positive number"
    ):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize(
    "field", ["poll_interval_seconds", "settle_seconds", "shortfall_email_delay_hours"]
)
def test_order_duration_beyond_timedelta_is_a_config_error(
    config_path: Path, secrets_dir: Path, field: str
) -> None:
    config_path.write_text(with_orders("[orders]\n", f"[orders]\n{field} = 1e100\n"))

    with pytest.raises(ConfigError, match=f"'orders.{field}' is too large"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize(
    ("field", "value"),
    [("poll_interval_seconds", "1e100"), ("push_stale_after_minutes", str(10**30))],
)
def test_worker_duration_beyond_timedelta_is_a_config_error(
    config_path: Path, secrets_dir: Path, field: str, value: str
) -> None:
    config_path.write_text(config_path.read_text() + f"\n[worker]\n{field} = {value}\n")

    with pytest.raises(ConfigError, match=f"'worker.{field}' is too large"):
        load_config(config_path, secrets_dir)


def test_tag_prefix_must_be_a_non_empty_string(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(
        with_orders("[orders]\n", '[orders]\nerpnext_first_tag_prefix = ""\n')
    )

    with pytest.raises(
        ConfigError, match="'orders.erpnext_first_tag_prefix' must be a non-empty"
    ):
        load_config(config_path, secrets_dir)


def test_refund_items_are_optional(config_path: Path, secrets_dir: Path) -> None:
    config_path.write_text(
        with_orders('shipping_item = "SHIPPING"\nadjustment_item = "ADJUSTMENT"\n')
    )

    orders = load_config(config_path, secrets_dir).orders

    assert orders is not None
    assert orders.shipping_item is None
    assert orders.adjustment_item is None


@pytest.mark.parametrize(
    ("line", "field"),
    [
        ('shipping_item = "SHIPPING"', "orders.shipping_item"),
        ('adjustment_item = "ADJUSTMENT"', "orders.adjustment_item"),
    ],
)
def test_refund_item_must_be_a_non_empty_string_when_set(
    config_path: Path, secrets_dir: Path, line: str, field: str
) -> None:
    config_path.write_text(with_orders(line, line.split(" = ")[0] + ' = ""'))

    with pytest.raises(ConfigError, match=f"'{field}' must be a non-empty"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize(
    ("removed_line", "field"),
    [
        ('company = "Example Company"\n', "orders.company"),
        ('cost_center = "Main - EX"\n', "orders.cost_center"),
        ('customer_group = "Shopify Customers"\n', "orders.customer_group"),
        ('default_customer = "Shopify Guest"\n', "orders.default_customer"),
        ('sales_order = "SO-SHOP-.YYYY.-"\n', "orders.naming_series.sales_order"),
        ('sales_invoice = "SI-SHOP-.YYYY.-"\n', "orders.naming_series.sales_invoice"),
        ('delivery_note = "DN-SHOP-.YYYY.-"\n', "orders.naming_series.delivery_note"),
        ('payment_entry = "PE-SHOP-.YYYY.-"\n', "orders.naming_series.payment_entry"),
        ('debtors = "Debtors - EX"\n', "orders.accounts.debtors"),
        ('income = "Sales - EX"\n', "orders.accounts.income"),
        (
            'shipping_income = "Shipping Income - EX"\n',
            "orders.accounts.shipping_income",
        ),
    ],
)
def test_missing_orders_field_fails_naming_it(
    config_path: Path, secrets_dir: Path, removed_line: str, field: str
) -> None:
    config_path.write_text(with_orders(removed_line, ""))

    with pytest.raises(ConfigError, match=f"'{field}'"):
        load_config(config_path, secrets_dir)


def test_missing_payment_account_map_fails_naming_it(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(
        CONFIG_TOML + ORDERS_TOML.split("[orders.payment_accounts]")[0]
    )

    with pytest.raises(ConfigError, match="'orders.payment_accounts'"):
        load_config(config_path, secrets_dir)


def test_vat_map_missing_member_states_fails_naming_each(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(
        with_orders('GR = "VAT GR - EX"\n').replace('FI = "VAT FI - EX"\n', "")
    )

    with pytest.raises(ConfigError, match="'orders.vat_accounts'.* FI, GR$"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize("country", ["NO", "EL", "fi", "XI"])
def test_vat_map_key_that_is_not_a_member_state_fails_naming_it(
    config_path: Path, secrets_dir: Path, country: str
) -> None:
    config_path.write_text(
        with_orders(
            "[orders.vat_accounts]\n",
            f'[orders.vat_accounts]\n{country} = "VAT {country} - EX"\n',
        )
    )

    with pytest.raises(ConfigError, match=f"'orders.vat_accounts.{country}'"):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize("value", ["5", '""', "true", '{ account = "Bank - EX" }'])
def test_gateway_entry_of_the_wrong_type_fails_naming_it(
    config_path: Path, secrets_dir: Path, value: str
) -> None:
    config_path.write_text(with_orders('paypal = "PayPal - EX"', f"paypal = {value}"))

    with pytest.raises(
        ConfigError, match="'orders.payment_accounts.paypal' must be a non-empty string"
    ):
        load_config(config_path, secrets_dir)


def test_vat_account_of_the_wrong_type_fails_naming_it(
    config_path: Path, secrets_dir: Path
) -> None:
    config_path.write_text(with_orders('DE = "VAT DE - EX"', "DE = 19"))

    with pytest.raises(
        ConfigError, match="'orders.vat_accounts.DE' must be a non-empty string"
    ):
        load_config(config_path, secrets_dir)


@pytest.mark.parametrize(
    ("table", "typo"),
    [
        ("[orders]\n", "orders.compnay"),
        ("[orders.accounts]\n", "orders.accounts.vat"),
        ("[orders.naming_series]\n", "orders.naming_series.journal_entry"),
    ],
)
def test_unknown_orders_field_is_rejected(
    config_path: Path, secrets_dir: Path, table: str, typo: str
) -> None:
    key = typo.rsplit(".", 1)[1]
    config_path.write_text(with_orders(table, f'{table}{key} = "x"\n'))

    with pytest.raises(ConfigError, match=f"unknown field '{typo}'"):
        load_config(config_path, secrets_dir)


def test_account_map_must_be_a_table(config_path: Path, secrets_dir: Path) -> None:
    config_path.write_text(
        CONFIG_TOML
        + ORDERS_TOML.split("[orders.vat_accounts]")[0].replace(
            "[orders]\n", '[orders]\nvat_accounts = "VAT - EX"\n'
        )
    )

    with pytest.raises(ConfigError, match="'orders.vat_accounts' must be a table"):
        load_config(config_path, secrets_dir)
