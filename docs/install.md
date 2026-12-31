# Installation and setup

This page sets up ERPNext and Shopify for the connector, configures it and deploys it. [Going live](go-live.md) then takes it from dry-run to writing. Read [Does it fit?](../README.md#does-it-fit) first.

The connector creates no fields, users or records in ERPNext and changes nothing in the Shopify app's settings: set them up before it starts. The one exception is the `create-fields` command, which an administrator runs once to create the custom fields.

## ERPNext

The connector is developed and tested against ERPNext and Frappe 16.

### API user and roles

Create an ERPNext user for the connector and generate an API key and secret for it (the user's **API Access** section). These go into the secret files `erpnext_api_key` and `erpnext_api_secret`.

Give the user these roles:

| Role | Needed for |
|---|---|
| Stock User | reading the warehouse, Bins, Items and Sales Orders for inventory sync, the BOMs of Items marked build-to-order with their explosion rows, and Work Orders, which closing a Sales Order and `work-orders preview` read |
| Inbox User | sending problem emails, which are not filed against any document |
| Sales User | with `[orders]`: creating Customers, Addresses and Sales Orders, reading every Address, closing and reopening Sales Orders, which its submit permission on Sales Order allows, and, with refund booking, adding an edit's units to a submitted Sales Order, which needs write and, for a new row, create permission on it (read from code) |
| Accounts User | with `[orders]`: creating Sales Invoices and Payment Entries |
| Manufacturing User | once Work Orders are switched on with `work-orders on`: creating and submitting Work Orders and the Manufacture Stock Entries of shipped units, and deleting its own drafts of both. `work-orders on`, and start-up while Work Orders are on, are refused without create and submit permission on Work Order and Stock Entry. It also grants write, submit, cancel and delete on BOM, so the connector's user can change BOMs. Not needed while Work Orders are off |
| Sales Manager | optional, see below |

With `[orders]` the connector also creates and submits a Delivery Note for each fulfillment, deletes a draft waiting for stock when its fulfillment is cancelled, and cancels a submitted one it made when its fulfillment is cancelled in Shopify; a Delivery Note made by hand stays submitted. Stock User and Sales User each grant submitting and cancelling Delivery Notes, so they need no role of their own.

Sales Manager is optional. Without it ERPNext resets `ignore_pricing_rule` on the Sales Orders the connector creates, since that field is at permission level 1. A pricing rule that applies to a booked item then changes its rates, and the connector's totals check holds the order back with an `order_event_failed` problem. [Roles for the connector](erpnext-semantics.md#roles-for-the-connector) records what each role was found to grant.

### Outgoing email

Problem emails are sent through ERPNext: the connector asks ERPNext to create and send a Communication, so ERPNext needs a working outgoing email account. The From address is `email.sender` from the configuration, passed to ERPNext explicitly; the recipient is `email.recipient`. The connector then reads the Communication's delivery status to know the email went out.

### Custom fields

The connector marks every document it creates with a `connector_key` and fills four `shopify_*` fields. Inventory sync also needs `shopify_order_id` on Sales Order: it tells which open Shopify orders already have a Sales Order reserving their stock. Start-up needs `build_to_order` on Item, with or without order booking. Order booking needs all of them: with an `[orders]` section start-up is refused while one is missing, those on Work Order and Stock Entry included, even with Work Orders switched off. Each field is at permission level 0, and each but `build_to_order` is Read Only:

| Field | Doctypes | Type | Also |
|---|---|---|---|
| `connector_key` | Sales Order, Sales Invoice, Payment Entry, Delivery Note, Customer, Address, Work Order, Stock Entry | Data | Unique and No Copy |
| `shopify_order_id`, `shopify_order_number` | Sales Order, Sales Invoice, Delivery Note | Small Text | |
| `shopify_fulfillment_id` | Delivery Note | Small Text | |
| `shopify_customer_id` | Customer | Data | |
| `build_to_order` | Item | Check | editable, default 0 |

Why the `connector_key` properties matter:

- **Unique:** the unique index stops a write that ERPNext commits after the connector gave up on it from racing the next pass into a second document with the same key. Frappe stores an empty unique value as NULL, so documents without a key do not collide.
- **No Copy:** Duplicate copies every other field, so the copy would carry the original's key and collide with it. Amend after Cancel copies No Copy fields too: the amended draft carries the cancelled document's key, and ERPNext refuses to save it as a duplicate key until the key is cleared on the draft. Desk shows the key read-only and its form cannot clear it, so an administrator makes the amendment from `bench console`: copy the cancelled document with `frappe.copy_doc`, set `amended_from`, clear `connector_key` and insert it, as [observed](erpnext-semantics.md). The amended document then has no key, and `order-accept` follows it as the amendment of the cancelled one.
- **Permission level 0:** ERPNext silently drops a field above the levels the connector's role may write, so an insert would store a document without its key, which no lookup finds.

`build_to_order`, labelled Build to order, marks an Item that is built per order. Operators tick it in the Item form and the connector never writes it. A bound Item with it ticked sells its finished stock plus what its parts allow: the stock parts of its active default BOM as a Work Order with multi-level BOM reserves them, so a sub-assembly marked Do Not Explode is one part taken from stock and non-stock lines are no limit. The parts form one pool shared by every such Item and by parts sold on their own, as [Build-to-order items](operations.md#build-to-order-items) describes. A ticked flag or a changed BOM takes effect at the next full pass, within the hour. A ticked Item without an active default BOM with stock parts gets a `build_to_order_unusable` problem and sells its finished stock only. A ticked Item that another ticked Item's BOM uses as a part, such as a sub-assembly, covers what that Item's orders need of it from its finished stock and then from its own parts. Ticking an Item changes the quantities pushed to Shopify and, once [Work Orders are switched on](go-live.md#work-orders), gives its open Sales Order lines Work Orders for what stock and open Work Orders do not cover, as [Automatic Work Orders](operations.md#automatic-work-orders) describes. Each Work Order the connector makes, and each Manufacture entry it books against one, carries a `connector_key`.

The four `shopify_*` fields have the names that Frappe's ecommerce-integrations app gives its own. A site that ran that app already has them, with values, and keeps them when the app is uninstalled: Frappe's uninstall deletes only the custom fields assigned to one of the app's modules, and these have none. The connector fills them on what it books and reads the values the old app wrote too. It finds a returning buyer's Customer by `shopify_customer_id` and the Delivery Notes of a fulfillment cancelled in Shopify by `shopify_fulfillment_id`. By `shopify_order_id` inventory sync tells which open Shopify orders already have a Sales Order, and booking refuses to make a second Sales Order for an order that already has one.

Create the fields the site lacks with `create-fields`. It talks to ERPNext directly, not to a connector, and needs an ERPNext administrator's API key and secret, each in a file:

```sh
shopify-erpnext-connector create-fields --erpnext-url https://erpnext.example.com --api-key-file <file> --api-secret-file <file>
```

- `--erpnext-url` is the ERPNext base URL, and `--api-key-file` and `--api-secret-file` the files holding the administrator's key and secret.
- It creates the fields the site lacks, leaves existing ones as they are and names any property of theirs that differs from the table, such as `unique is 0, not 1`. It does not change an existing field: fix one that differs in Customize Form.
- It is safe to run again. Each field is reported `created`, `exists`, `failed` or `unknown`.
- It exits non-zero when ERPNext refused a create, when a create's outcome is unknown (a timeout or a server error leaves that), or when a field's column cannot be read yet. Running it again shows whether the field is in place. It checks the columns only of doctypes the key may read.
- If the administrator account has Restrict IP set, run it from an address the account accepts.
- An `http://` URL to a host other than localhost needs `--allow-http`, since the key and secret would be sent unencrypted.
- Marking `connector_key` unique fails while two documents share a value; an empty string saved before the field was unique counts as a value.

### Items

Each Shopify variant to sync needs an ERPNext Item whose item code equals the variant's SKU exactly. The Item must be enabled, a stock item and not a template with variants. A SKU that differs from an item code only in case or spacing is reported, not bound. For order booking the Item must also be an enabled sales item.

### Records the configuration names

Inventory sync needs one warehouse, `erpnext.warehouse`: the one whose stock is sold on Shopify. It must exist and be neither a group nor disabled, since Bins exist only on leaf warehouses. The connector checks this at start, with or without `[orders]`, and refuses to start otherwise, naming the warehouse; see [Start-up](reference.md#start-up).

Order booking also needs these records, each named in the `[orders]` section. The start-up checks test each except the naming series.

| Record | Key | Requirement |
|---|---|---|
| Company | `orders.company` | exists |
| Cost Center | `orders.cost_center` | of that company, not a group, not disabled |
| Customer Group | `orders.customer_group` | not a group; the group of the Customers the connector creates |
| Customer | `orders.default_customer` | not disabled; the Customer of orders placed without a Shopify customer |
| Naming series | `orders.naming_series.*` | one for each of Sales Order, Sales Invoice, Delivery Note and Payment Entry |
| Debtors account | `orders.accounts.debtors` | account type Receivable |
| Income account | `orders.accounts.income` | root type Income; sales income |
| Shipping income account | `orders.accounts.shipping_income` | root type Income; shipping is booked as a row on it |
| VAT accounts | `orders.vat_accounts` | account type Tax; one for each of the 27 EU member states |
| Payment accounts | `orders.payment_accounts` | account type Bank or Cash; one for each Shopify payment gateway |
| Default Operating Cost Account | set on the Company, not in the configuration (`default_operating_cost_account`) | required while Work Orders are on; ERPNext puts the operating cost of each Manufacture entry on it, those made in desk included, and refuses an entry with such a cost without it |
| Shipping and adjustment items | `orders.shipping_item`, `orders.adjustment_item` | required while refund booking is on, optional otherwise; non-stock items, not disabled |

Every account must belong to the company, and be neither a group nor disabled. An account configured in two roles must fit both.

`orders.shipping_item` and `orders.adjustment_item` are the items refund booking puts shipping and amount-only refunds on. Each one that is set is checked at start. `refund-booking on` is refused unless both are set and usable in ERPNext, and while refund booking is on the start-up checks require them too.

`work-orders on` is refused while the Company's Default Operating Cost Account is empty. If it is emptied while Work Orders are on, the connector does not start: it exits with code 78, and since its API is not running either, `work-orders off` cannot be used until the account is set again.

Booking also reads the Country record of each order's addresses by its code, as ERPNext ships them.

## Shopify

### App and access scopes

The connector uses the Admin API of a Shopify app installed on the store, such as a custom app made in the store's own Shopify organization. The app needs these access scopes:

| Scope | Used for |
|---|---|
| `read_products` | reading variants and their SKUs to bind them |
| `read_inventory`, `write_inventory` | reading and setting available stock at the location |
| `read_locations` | the start-up check of `shopify.location_id` |
| `read_orders` | the open Shopify orders inventory sync subtracts from sellable stock until ERPNext has their Sales Order; with `[orders]`, the orders it books |
| `read_customers` | with `[orders]`, the buyers of orders |
| `read_all_orders` | orders older than 60 days, which Shopify otherwise hides from an app: without it inventory sync does not subtract an older open order that has no Sales Order, and with `[orders]` reconciliation takes an older order it re-reads as deleted, emails its open Sales Order as orphaned every hour and books none of its later fulfillments or refunds |

The connector checks at start for `read_locations`, and with `[orders]` for `read_orders` and `read_customers` (`write_orders` and `write_customers` also count). A missing `read_products`, `read_inventory` or, without `[orders]`, `read_orders` shows up as a failed pass, and a missing `write_inventory` as a failed push.

With `[orders]` the app also needs access to protected customer data: the customer's name, email and address. A custom app made in the store's own Shopify organization has it without a request; other apps request it from Shopify. The start-up check reads the newest order to confirm the access; a shop with no orders yet passes it untested.

### Credentials

Shopify takes one of two kinds of credentials, each as secret files:

- **An access token.** The `shopify_access_token` file holds a non-expiring Admin API access token.
- **Client credentials.** The `shopify_client_id` and `shopify_client_secret` files hold the app's client ID and secret from the Dev Dashboard. The connector uses Shopify's client-credentials grant: it fetches a 24-hour access token from the configured shop before its first request, fetches a new one five minutes before that expires, and fetches one again if Shopify rejects the token with a 401. The grant works only for an app in the same Shopify organization as the store.

The connector refuses to start if both kinds are present, or only one of the client files is.

### Location

`shopify.location_id` is the GID of the location whose stock the connector sets, such as `gid://shopify/Location/1234567890`. The number is the one at the end of the location's URL in the Shopify admin (Settings, Locations). The location must be active.

## Configuration

The connector reads one non-secret TOML file and a directory holding one file per secret. Secrets are never read from environment variables.

| Variable | Default | Holds |
|---|---|---|
| `CONNECTOR_CONFIG` | `/etc/shopify-erpnext-connector/config.toml` | the path of the configuration file |
| `CONNECTOR_SECRETS_DIR` | `/run/secrets` | the directory of secret files |

Start from [config.example.toml](../config.example.toml). An unknown key is a configuration error naming it, so a misspelt key is not silently ignored.

### Keys

| Key | Default | Meaning |
|---|---|---|
| `environment` | required | `staging` or `production`. Every API answer names it, and the CLI refuses an answer from another environment than the one it asked |
| `operators` | `[]` | the operators allowed to use the CLI. Each name is lowercase letters, digits, `_` and `-`, starting with a letter or digit, and needs an `operator_token_<name>` secret file |
| `store_path` | `/var/lib/shopify-erpnext-connector/connector.sqlite3` | the SQLite store; its directory must be writable by the connector, and backups go into `backups/` beside it |
| `shopify.shop_domain` | required | the shop's `*.myshopify.com` host name, such as `example.myshopify.com`; the connector talks to no other shop |
| `shopify.location_id` | required | the location GID, see [Location](#location) |
| `erpnext.url` | required | the ERPNext base URL, such as `https://erpnext.example.com`: `http` or `https`, no path, query or credentials |
| `erpnext.warehouse` | required | the one warehouse whose stock is sold on Shopify |
| `email.enabled` | required | `true` to send problem emails. With `false` problems are still recorded and shown by the CLI, but no email goes out and notices never close |
| `email.recipient` | required | the address problem emails go to; required even when sending is off |
| `email.sender` | required | the From address of problem emails; required even when sending is off |
| `worker.poll_interval_seconds` | `5` | the pause between passes, in seconds; also the first retry wait after a failure |
| `worker.push_stale_after_minutes` | `30` | a whole number: a bound variant whose stock has gone unpushed this long becomes a `stale_push` problem |
| `api.port` | `8080` | the port of the operator API and `/metrics`, on every interface of the container |

The `[orders]` section enables order booking. Without it the connector syncs inventory only and makes no order checks. With it, these keys apply:

| Key | Default | Meaning |
|---|---|---|
| `orders.company` | required | the company of every document the connector creates |
| `orders.cost_center` | required | the cost center of every document the connector creates |
| `orders.customer_group` | required | the group of the Customers the connector creates |
| `orders.default_customer` | required | the Customer of orders placed without a Shopify customer |
| `orders.shipping_item` | unset | the item of a credit note's returned shipping; required while refund booking is on, checked at start when set |
| `orders.adjustment_item` | unset | the item of amount-only refunds and of what a credit note adds to reach the cash refunded; required while refund booking is on, checked at start when set |
| `orders.erpnext_first_tag_prefix` | `erpnext:` | the tag prefix that marks an order created in ERPNext first, see [ERPNext-first orders](go-live.md#erpnext-first-orders) |
| `orders.poll_interval_seconds` | unset | how often Shopify's changed orders are read, in seconds; unset, on every pass |
| `orders.settle_seconds` | `120` | how long a new order waits before its first write, so a tag added just after it was created is seen |
| `orders.shortfall_email_delay_hours` | `24` | how long a Delivery Note's stock shortfall lasts before it is emailed; while Work Orders are on, only one that hand-made Work Orders alone would cover waits, and any other that lacks units is emailed at once (see [Stock shortfalls and Work Orders](operations.md#stock-shortfalls-and-work-orders)) |
| `orders.naming_series.sales_order` | required | the naming series of Sales Orders |
| `orders.naming_series.sales_invoice` | required | the naming series of Sales Invoices |
| `orders.naming_series.delivery_note` | required | the naming series of Delivery Notes |
| `orders.naming_series.payment_entry` | required | the naming series of Payment Entries |
| `orders.accounts.debtors` | required | the receivable account |
| `orders.accounts.income` | required | the sales income account |
| `orders.accounts.shipping_income` | required | the shipping income account |
| `orders.vat_accounts` | required | the VAT account of sales to each EU member state, keyed by ISO 3166 alpha-2 code with Greece as `GR`. All 27 member states are required; a missing one or a key that is not a member state is a configuration error naming it |
| `orders.payment_accounts` | required | the account each Shopify payment gateway's payments go to, keyed by the gateway name Shopify reports, such as `shopify_payments`, `paypal` or `manual`. A gateway name with spaces is a quoted key. The table is required but may be empty; a payment through a gateway not listed is not booked and is reported |

Numbers in seconds, minutes and hours must be positive; `worker.push_stale_after_minutes` and `api.port` must be whole numbers.

### Secret files

Each secret is one file in the secrets directory, named:

| File | Holds |
|---|---|
| `erpnext_api_key`, `erpnext_api_secret` | the connector's ERPNext API key and secret |
| `shopify_access_token` | a non-expiring Shopify access token; or instead both of the next two |
| `shopify_client_id`, `shopify_client_secret` | the Shopify app's client credentials |
| `metrics_token` | the bearer token `/metrics` accepts |
| `operator_token_<name>` | one per operator listed in `operators`: the bearer token that operator's CLI sends |

A trailing newline is ignored; an empty file is an error. Generate tokens with a random generator, for example `openssl rand -hex 32`. The connector refuses to start if two operators have the same token, so the audit log always names the right one, or if an operator token equals the metrics token.

## Deployment

### Compose and Caddy

[compose.example.yaml](../compose.example.yaml) runs the connector image, `ghcr.io/hatlabs/shopify-erpnext-connector`, with [Caddyfile.example](../Caddyfile.example) in front. Copy both next to a filled-in `config.toml` and a `secrets/` directory, rename the Caddyfile to `Caddyfile`, and set `CONNECTOR_HOST` to the host name operators use, such as `connector.example.com`. Replace `sha-<commit>` in the image with the tag of the version to run, as [Upgrade and rollback](upgrade-and-rollback.md#images) describes.

- **Secrets.** List each secret file twice in the Compose file: under the `connector` service's `secrets`, and in the top-level `secrets` block with its file path. Compose mounts each under `/run/secrets` with its host owner and mode, and the image runs as uid 10001, so make the files readable by that uid: `chown 10001 secrets/* && chmod 400 secrets/*`.
- **Store.** The store lives in the `store` volume at `/var/lib/shopify-erpnext-connector`, and the daily backups go to `backups/` in the same volume.
- **TLS.** The connector speaks plain HTTP on `api.port`, on every interface, and publishes no port itself. Caddy publishes only port 443, serves a certificate from files in `./certs` (`fullchain.pem` and `privkey.pem`), bounds how long a client may take to send a request and refuses bodies over 64 KiB. Behind Caddy the connector sees Caddy's address as every client's; Caddy's access log records the real one. Caddy reads the certificate only when its configuration loads, so whatever installs a renewed certificate must restart Caddy or force a reload, as the Caddyfile's comments show.
- **Network.** The connector needs outbound HTTPS to the shop's `myshopify.com` host and to ERPNext. Nothing outside calls it but operators and monitoring.
- **Stopping.** On SIGTERM the connector finishes its current pass and stops. The example gives it two minutes.

Start it with `docker compose up -d`. The log's first line names the environment, shop and ERPNext it loaded, and the start-up checks run before the first pass; [Reference](reference.md#start-up) lists them. A configuration error stops the container with a message naming what is wrong, and Docker's restart policy restarts it.

### The operator CLI

The CLI is the same `shopify-erpnext-connector` executable, installed on an operator's machine:

```sh
uv tool install git+https://github.com/hatlabs/shopify-erpnext-connector@<commit>
```

`<commit>` is the commit of the image's `sha-` tag, so that the CLI matches the connector it talks to.

Each environment is set by two variables. The token is the operator's token, the content of the connector's `operator_token_<name>` file, kept in a file the variable names; the CLI never takes a token from a variable or an argument.

```bash
CONNECTOR_STAGING_URL=https://connector-staging.example.com
CONNECTOR_STAGING_TOKEN_FILE=/path/to/staging-operator-token
CONNECTOR_PRODUCTION_URL=https://connector.example.com
CONNECTOR_PRODUCTION_TOKEN_FILE=/path/to/production-operator-token
```

Check it with `shopify-erpnext-connector status`. [Operations](operations.md#operator-cli) describes every command.

### Monitoring

`GET /metrics` serves Prometheus gauges and takes only the metrics token as a bearer token. [Operations](operations.md#metrics) lists them and what to alert on.
