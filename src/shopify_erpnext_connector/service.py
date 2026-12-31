import logging
import os
import signal
import sqlite3
import sys
import threading
from pathlib import Path

import httpx

from shopify_erpnext_connector.api import ApiServer
from shopify_erpnext_connector.availability import (
    InventoryFieldsError,
    WarehouseError,
    check_inventory_fields,
    check_warehouse,
)
from shopify_erpnext_connector.config import ConfigError, load_config
from shopify_erpnext_connector.erpnext import ErpNextClient, ErpNextError
from shopify_erpnext_connector.order_checks import OrderSetupError, check_order_setup
from shopify_erpnext_connector.retry import (
    CONNECT_TIMEOUT_SECONDS,
    READ_TIMEOUT_SECONDS,
)
from shopify_erpnext_connector.shopify import (
    LocationError,
    OrderAccessError,
    ShopifyClient,
    ShopifyError,
)
from shopify_erpnext_connector.store import StoreError, open_store, order_settings
from shopify_erpnext_connector.worker import Worker

CONFIG_PATH_VARIABLE = "CONNECTOR_CONFIG"
SECRETS_DIR_VARIABLE = "CONNECTOR_SECRETS_DIR"
DEFAULT_CONFIG_PATH = "/etc/shopify-erpnext-connector/config.toml"
DEFAULT_SECRETS_DIR = "/run/secrets"


def install_stop_handlers(stop: threading.Event) -> None:
    """Set `stop` on SIGTERM or SIGINT; the worker ends after its current pass."""
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda _signum, _frame: stop.set())


def serve(
    stop: threading.Event | None = None,
    *,
    shopify_transport: httpx.BaseTransport | None = None,
    erpnext_transport: httpx.BaseTransport | None = None,
) -> int:
    """Run the worker and the API until SIGTERM or SIGINT, or until `stop` is set.

    `shopify_transport` and `erpnext_transport` replace the network transports
    to Shopify and ERPNext, for tests.
    """
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    config_path = Path(os.environ.get(CONFIG_PATH_VARIABLE, DEFAULT_CONFIG_PATH))
    secrets_dir = Path(os.environ.get(SECRETS_DIR_VARIABLE, DEFAULT_SECRETS_DIR))
    try:
        config = load_config(config_path, secrets_dir)
    except ConfigError as error:
        print(f"configuration error: {error}", file=sys.stderr)
        return os.EX_CONFIG
    print(
        f"configuration loaded: environment {config.environment}, "
        f"shop {config.shop_domain}, ERPNext {config.erpnext_url}",
        file=sys.stderr,
    )
    try:
        connection = open_store(config.store_path)
    except (StoreError, sqlite3.Error) as error:
        print(f"cannot open the store {config.store_path}: {error}", file=sys.stderr)
        return os.EX_IOERR

    if stop is None:
        stop = threading.Event()
        install_stop_handlers(stop)

    timeout = httpx.Timeout(READ_TIMEOUT_SECONDS, connect=CONNECT_TIMEOUT_SECONDS)
    try:
        with (
            httpx.Client(
                base_url=f"https://{config.shop_domain}",
                timeout=timeout,
                transport=shopify_transport,
            ) as shopify_http,
            httpx.Client(
                base_url=config.erpnext_url,
                timeout=timeout,
                transport=erpnext_transport,
            ) as erpnext_http,
        ):
            shopify = ShopifyClient(config, shopify_http)
            try:
                shopify.check_location()
            except LocationError as error:
                print(f"configuration error: {error}", file=sys.stderr)
                return os.EX_CONFIG
            except ShopifyError as error:
                print(f"cannot check the Shopify location: {error}", file=sys.stderr)
                return os.EX_UNAVAILABLE
            erpnext = ErpNextClient.from_config(config, erpnext_http)
            try:
                check_warehouse(erpnext, config.warehouse)
            except WarehouseError as error:
                print(f"configuration error: {error}", file=sys.stderr)
                return os.EX_CONFIG
            except ErpNextError as error:
                print(f"cannot check the warehouse: {error}", file=sys.stderr)
                return os.EX_UNAVAILABLE
            try:
                check_inventory_fields(erpnext)
            except InventoryFieldsError as error:
                print(f"configuration error: {error}", file=sys.stderr)
                return os.EX_CONFIG
            except ErpNextError as error:
                print(f"cannot check the inventory fields: {error}", file=sys.stderr)
                return os.EX_UNAVAILABLE
            if config.orders is not None:
                try:
                    shopify.check_order_access()
                    settings = order_settings(connection)
                    check_order_setup(
                        erpnext,
                        config.orders,
                        refund_booking=settings.refund_booking_since is not None,
                        work_orders=settings.work_orders_since is not None,
                    )
                except (OrderAccessError, OrderSetupError) as error:
                    print(f"configuration error: {error}", file=sys.stderr)
                    return os.EX_CONFIG
                except (ShopifyError, ErpNextError) as error:
                    print(f"cannot check the order setup: {error}", file=sys.stderr)
                    return os.EX_UNAVAILABLE
            worker = Worker(config, connection, shopify, erpnext)
            try:
                api = ApiServer(config, worker, erpnext)
            except OSError as error:
                print(
                    f"cannot serve the API on port {config.api.port}: {error}",
                    file=sys.stderr,
                )
                return os.EX_OSERR
            api.start()
            try:
                worker.run(stop)
            finally:
                api.close()
    finally:
        connection.close()
    return os.EX_OK
