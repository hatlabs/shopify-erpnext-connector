# shopify-erpnext-connector

Shopify ↔ ERPNext connector: inventory, orders, items.

**Status:** inventory sync and order booking are in production use; product sync is not built.

## Scope

Phase A syncs inventory from ERPNext to Shopify. The connector binds Shopify variants to ERPNext Items by SKU, pushes each bound variant's finished stock that is not reserved for orders or production to Shopify, and reports problems to the operator by email sent through ERPNext.

Phase B, when configured, books Shopify orders in ERPNext as Customers, Addresses, Sales Orders, Sales Invoices, Payment Entries and Delivery Notes, and emails order edits, refunds and cancellations for manual handling; see [Orders](#orders). Product data is not synced.

The connector supports one stock location and one currency. Settings such as the warehouse, company and accounts are configuration.

## Development

Requires [uv](https://docs.astral.sh/uv/).

```bash
./run sync       # create .venv with the dev extra
./run ci-check   # lint, typecheck, tests and the fixture check
./run help       # list all commands
```

## Configuration

The connector reads one non-secret TOML file and a directory holding one file per secret; secrets are never read from environment variables. See [config.example.toml](config.example.toml) and [compose.example.yaml](compose.example.yaml).

Shopify takes one of two kinds of credentials, each as secret files. The `shopify_access_token` file holds a non-expiring Admin API access token. Alternatively, `shopify_client_id` and `shopify_client_secret` hold the app's client ID and secret from the Dev Dashboard, and the connector uses Shopify's client-credentials grant: it fetches a 24-hour access token from the pinned shop before its first request, fetches a new one five minutes before that expires, and fetches one again if Shopify rejects the token with a 401. The grant works only for an app in the same Shopify organization as the store. The connector refuses to start if both kinds are present or only one of the client files is. To switch an environment to client credentials, put the two client files in its secrets directory and add them to the Compose service's secrets, remove `shopify_access_token` from both, and restart the connector; the start-up location check confirms that Shopify accepts the credentials, and refused credentials stop the connector with a configuration error.

The image runs as uid 10001, and Compose mounts secret files with their host owner and mode, so make them readable by that uid: `chown 10001 secrets/* && chmod 400 secrets/*`. The connector keeps its state in a SQLite store under `/var/lib/shopify-erpnext-connector`, a volume in the example. A new store starts in dry-run: the connector computes and records what it would push but writes nothing to Shopify until an operator turns dry-run off. Once a day, between passes, the connector copies the store with SQLite's online backup into `backups/` beside it and keeps the newest seven copies, so a backup of the volume always holds a consistent store; `connector_last_backup_timestamp_seconds` on `/metrics` is the time of the newest copy, 0 before the first. At start, before the first pass, the connector checks that `[shopify] location_id` is an active location of the pinned shop and refuses to start if it is missing or inactive, or if Shopify rejects the token or the token lacks `read_locations`; whether it refuses for a configuration error (`EX_CONFIG`) or because Shopify is unreachable (`EX_UNAVAILABLE`), Docker's restart policy restarts the container, and the log line tells the two apart.

The image runs the service with `shopify-erpnext-connector serve`. The same process serves an HTTP API on every interface, on port 8080 unless `[api] port` says otherwise. It speaks plain HTTP, so terminate TLS in front of it: `compose.example.yaml` puts Caddy in front with [Caddyfile.example](Caddyfile.example), which publishes only port 443, serves a certificate from files, bounds how long a client may take to send a request and refuses bodies over 64 KiB. Behind Caddy, the API sees Caddy's address as every client's. The operator endpoints answer operators: each request carries an operator token as a bearer token and names the environment it expects in the `X-Connector-Environment` header, and a request for another environment is refused. `/status`, `/problems`, `/problem`, `/bindings`, `/record`, `/report`, `/order` (`?order=<ID or name>`) and `/order-report` are `GET` reads. `/dry-run`, `/bindings/accept-sku-change`, `/push`, `/rerun`, `/order/rerun` (`{"order": ...}`), `/order/skip` (`{"order": ..., "event": ..., "reason": ...}`), `/order/accept` (`{"order": ...}`) and `/order-mode` (`{"mode": "off" | "dry-run" | "on"}`) are `POST` mutations with a JSON object body; each records the operator's name in the audit log when it changes something, and one that changes an order also writes it to the order's record. `/bindings/accept-sku-change` takes the variant GID and the SKU the operator accepts, `{"variant": ..., "sku": ...}`, and answers 409 without changing anything if the variant's recorded SKU is no longer that one. All but `/dry-run` wait up to 90 seconds for a running pass and answer 503 if the pass is still running. `/order/accept` then reads the order's documents from ERPNext before it writes anything. It starts no read after 60 seconds and then answers 503 without accepting anything; a read already started runs to its own timeouts. `/push` (`{"variant": <GID>}` or `{"all": true}`), `/rerun` (`{"key": <kind:subject>}`) and `/order/rerun` then ask the worker for a pass and wait up to 120 seconds for it to end. Their answer's `pass` is `completed`, `ended early` (an ERPNext or Shopify error stopped it, or no full pass has succeeded yet, so the work asked for may not have happened) or `not finished`; a pass not finished in time still answers 200. `/dry-run` does not wait: a pass reads the setting at its start, so a change takes effect from the next pass. Two operators with the same token are refused at start, so the audit log names the right one, and so is an operator token equal to the metrics token. `GET /metrics` serves Prometheus gauges and takes only the metrics token.

### Setup

The connector creates no fields, users or records in ERPNext and changes nothing in the Shopify app's settings: set them up before it starts. Inventory sync alone checks at start only the Shopify location and `read_locations`; with an `[orders]` section the start-up checks under [Orders](#orders) also find missing fields, records and scopes.

#### ERPNext

The connector signs in as an ERPNext API user whose API key and secret are the secret files `erpnext_api_key` and `erpnext_api_secret`. The user needs the roles Stock User and Inbox User for inventory sync and problem email, and Sales User and Accounts User as well once `[orders]` is configured. Sales Manager is optional: without it ERPNext resets `ignore_pricing_rule` on the Sales Orders the connector creates, so a pricing rule on a booked item changes its rates and the connector's totals check holds the order back. [Roles for the connector](docs/erpnext-semantics.md#roles-for-the-connector) records what each role was found to grant.

Inventory sync reads `shopify_order_id` on Sales Order. Order booking needs all of these custom fields, each Read Only at permission level 0:

| Field | Doctypes | Type | Also |
|---|---|---|---|
| `connector_key` | Sales Order, Sales Invoice, Payment Entry, Journal Entry, Delivery Note, Customer, Address | Data | Unique and No Copy; the start-up checks under [Orders](#orders) say why these and permission level 0 matter |
| `shopify_order_id`, `shopify_order_number` | Sales Order, Sales Invoice, Delivery Note | Small Text | |
| `shopify_fulfillment_id` | Delivery Note | Small Text | |
| `shopify_customer_id` | Customer | Data | |

The four `shopify_*` fields have the names that Frappe's ecommerce-integrations app gives its own. A site that ran that app already has them, with values, and keeps them when the app is uninstalled: Frappe's uninstall deletes only the custom fields assigned to one of the app's modules, and these have none. The connector fills them on what it books and reads the values the old app wrote too. It finds a returning buyer's Customer by `shopify_customer_id` and the Delivery Notes of a fulfillment cancelled in Shopify by `shopify_fulfillment_id`. By `shopify_order_id` inventory sync tells which open Shopify orders already have a Sales Order reserving their stock, and booking refuses to make a second Sales Order for an order that already has one. A site without the fields needs them created, in the desk with Customize Form or in `bench --site <site> console`:

```python
from frappe.custom.doctype.custom_field.custom_field import create_custom_fields

key = {"fieldname": "connector_key", "label": "Connector Key", "fieldtype": "Data", "unique": 1, "no_copy": 1, "read_only": 1}
def ref(fieldname, label, fieldtype="Small Text"):
    return {"fieldname": fieldname, "label": label, "fieldtype": fieldtype, "read_only": 1}
order = [ref("shopify_order_id", "Shopify Order Id"), ref("shopify_order_number", "Shopify Order Number")]
create_custom_fields({
    ("Sales Order", "Sales Invoice"): [key, *order],
    "Delivery Note": [key, *order, ref("shopify_fulfillment_id", "Shopify Fulfillment Id")],
    ("Payment Entry", "Journal Entry", "Address"): [key],
    "Customer": [key, ref("shopify_customer_id", "Shopify Customer Id", "Data")],
}, update=False)
frappe.db.commit()
```

`update=False` leaves a field the site already has as it is. The start-up checks report a field that is missing or unreadable and a `connector_key` that is not unique, not No Copy or above permission level 0; check the other properties of a field the site already had yourself. Marking `connector_key` unique fails while two documents share a value.

Order booking also needs the records the `[orders]` section names: the company, cost center, customer group, default customer, the shipping and adjustment items as non-stock items, a naming series for each document type, and the accounts. The table under [Orders](#orders) lists them; the start-up checks below it test each but the naming series.

#### Shopify

The connector uses the Admin API of a Shopify app installed on the store, with the credentials described above. The app needs these access scopes:

| Scope | Used for |
|---|---|
| `read_products` | reading variants and their SKUs to bind them |
| `read_inventory`, `write_inventory` | reading and setting available stock at the location |
| `read_locations` | the start-up check of `[shopify] location_id` |
| `read_orders` | the open Shopify orders inventory sync subtracts from sellable stock until ERPNext has their Sales Order; with `[orders]`, the orders it books |
| `read_customers` | with `[orders]`, the buyers of orders |
| `read_all_orders` | orders older than 60 days, which Shopify otherwise hides from an app: without it inventory sync does not subtract an older open order that has no Sales Order, and with `[orders]` reconciliation takes an older order it re-reads as deleted, emails its open Sales Order as orphaned every hour and books none of its later fulfillments or refunds |

The connector checks at start for `read_locations`, and with `[orders]` for `read_orders` and `read_customers`; a missing `read_products`, `read_inventory` or `read_orders` without `[orders]` shows up as a failed pass, and a missing `write_inventory` as a failed push.

With `[orders]` the app also needs access to protected customer data: the customer's name, email and address. A custom app made in the store's own Shopify organization has it without a request; other apps request it from Shopify for the app. The start-up check reads the newest order to confirm the access; a shop with no orders yet passes it untested.

### Orders

Phase B books Shopify orders in ERPNext. It is configured in an optional `[orders]` section; without the section the connector syncs inventory only, exactly as in phase A. With the section, orders start off; `order-mode` turns them on. In `dry-run` order mode each pass reads Shopify's changed orders into the connector's event ledger and records what it would book, writing nothing to ERPNext; `on` records the cutover and books every order placed from then on while orders are on: the placement as a Customer, its addresses, a Sales Order and a Sales Invoice, each payment as a Payment Entry and each fulfillment as a Delivery Note. Refunds, order edits and cancellations are emailed for manual handling. The hourly full pass also reconciles orders, whatever their `updatedAt`: it re-reads from Shopify every order of the last seven days and every older one with an event still to book, an open problem or a Sales Order not yet completed or closed, so events Shopify did not signal are booked too. It re-reads at most 50 orders a pass, those it read longest ago first, and the next passes read the rest. Outside dry-run it checks that every document the connector booked is still in ERPNext, submitted and not cancelled, except those its emails asked the operator to cancel: the documents of an order whose cancellation or edit was emailed, and the Delivery Note of a fulfillment cancelled in Shopify; and that the Sales Order's and Sales Invoice's totals still equal those booked; that every open Sales Order carrying the connector's key belongs to an order Shopify still has; and that recent ERPNext-first orders still match their Sales Order. Each divergence is emailed as a problem, which closes once a later reconciliation no longer finds it. A deliberate correction, such as cancelling and amending an invoice to add the buyer's VAT ID, is accepted with `order-accept`: from then on reconciliation compares each of the order's documents with the one accepted for it, and a later change in ERPNext opens the problem again. The section also adds the start-up checks below.

| Key | Holds |
|---|---|
| `company`, `cost_center` | the company and cost center of every document the connector creates |
| `customer_group` | the group of the Customers the connector creates |
| `default_customer` | the Customer of orders placed without a Shopify customer |
| `shipping_item`, `adjustment_item` | non-stock service items for shipping and for refunds without item lines |
| `[orders.naming_series]` `sales_order`, `sales_invoice`, `delivery_note`, `payment_entry` | the naming series of each document type |
| `[orders.accounts]` `debtors`, `income`, `shipping_income` | the receivable, sales income and shipping income accounts |
| `[orders.vat_accounts]` | the VAT account of sales to each EU member state, keyed by ISO 3166 alpha-2 code with Greece as `GR`. All 27 member states are required; a missing one or a key that is not a member state is a configuration error naming it |
| `[orders.payment_accounts]` | the account each Shopify payment gateway's payments go to, keyed by the gateway name Shopify reports, such as `shopify_payments`, `paypal` or `manual`; a gateway name with spaces is a quoted key |
| `erpnext_first_tag_prefix` | the tag prefix of orders created in ERPNext first; default `erpnext:` |
| `poll_interval_seconds` | how often orders are polled; without it, every pass |
| `settle_seconds` | how long a new order waits before its first write, for a tag added after it was created; default 120 |
| `shortfall_email_delay_hours` | how long a Delivery Note's stock shortfall lasts before it is emailed; default 24 |

With the section present, the connector refuses to start, after the location check and before the worker and API, with a message naming what is wrong:

- the Shopify token lacks `read_customers` (`write_customers` also counts), or lacks `read_orders`;
- Shopify withholds customer fields of the newest order, returning them null with an `ACCESS_DENIED` error, because the app has no access to protected customer data (name, email, address). A guest order, whose customer is null without an error, passes, and so does a shop without orders;
- the connector's ERPNext user cannot read one of the connector's custom fields: `connector_key` on Sales Order, Sales Invoice, Payment Entry, Journal Entry, Delivery Note, Customer and Address; `shopify_order_id` and `shopify_order_number` on Sales Order, Sales Invoice and Delivery Note; `shopify_fulfillment_id` on Delivery Note; `shopify_customer_id` on Customer. Frappe answers a field that does not exist like one the user may not read, so the message says the field is missing or unreadable, naming the doctype and field. A Frappe version that instead drops such a field from the rows it returns is caught only on a doctype that already has a document;
- a `connector_key` field lacks one of three properties, read from each doctype's metadata as ERPNext's desk loads it (any logged-in user may read it, so no extra permission is needed):
  - **unique**: the unique index is what stops a write that ERPNext commits after the connector gave up on it from racing the next pass into a second document with the same key. Frappe stores an empty unique value as NULL, so documents created without a key do not collide; marking the field unique fails while two existing documents share a value, and an empty string saved before the field was unique counts as one;
  - **no_copy** (Frappe's "No Copy"): Amend after Cancel, and Duplicate, copy every other field, so the copy would carry the original's key and collide with it;
  - **permission level 0**: ERPNext silently drops a field above the levels the connector's role may write, so an insert would store a document without its key, which no lookup finds;
- a configured company, cost center, customer group, default customer, account or item does not exist, or cannot be used: a disabled one, a group, an account or cost center of another company, or a stock item as the shipping or adjustment item;
- a configured account has the wrong type for its role: a VAT account needs account type `Tax`, the debtors account `Receivable`, a payment account `Bank` or `Cash`, and the income and shipping income accounts root type `Income`. An account configured in two roles must fit both.

All problems found are named in one message. These refusals exit with `EX_CONFIG`; an ERPNext or Shopify failure during the checks exits with `EX_UNAVAILABLE`. The checks only read; [Setup](#setup) describes what they check for.

### Cutover and rollback

Orders move from a previous order sync, such as ecommerce-integrations, to the connector in these steps:

1. Run order mode `dry-run` while the previous sync still books orders, and check `order-report` until the built totals match Shopify's.
2. Turn off the previous sync's order booking (in ecommerce-integrations, its order, invoice, delivery note and item upload sync), and note that moment: it is the cutover.
3. Wait five minutes for the previous sync's jobs in flight, then book by hand the orders created before the cutover that have no Sales Order.
4. Run `order-mode on --cutover <the noted moment>`. Orders created from the cutover on, including those created while step 3 ran, are the connector's; older ones stay with what the previous sync or the operator made. An order the previous sync still booked after the cutover is not booked twice: before its first write the connector checks for another Sales Order of the same Shopify order and flags the order instead.

A site with no previous order sync skips steps 1 and 2: after an optional dry run, `order-mode on` makes the moment it runs the cutover. Orders created before it are still left to the operator, so book by hand those still open without a Sales Order, as in step 3.

To roll back, run `order-mode off` and turn the previous sync back on. The documents the connector booked stay, and its orders' later events are applied once orders are on again. The connector records each period in which it owned new orders, from a cutover to `order-mode off`. Orders created inside a period stay the connector's, and changes made inside a period to older orders (fulfillments, cancellations, edits, refunds) are emailed for manual handling, even when the connector reads them only after the rollback. Orders created and changes made while orders are off are left to the previous sync. To cut over again, repeat steps 2 and 3 and run `order-mode on --cutover <the new moment>`, which starts a new period. `order-mode on` without `--cutover` instead extends the last period over the time orders were off, so the connector also owns the orders created then; use it only when the previous sync stayed off.

## Operator CLI

The other `shopify-erpnext-connector` commands are the operator CLI, which reads and changes a connector through its API. Install it with `uv tool install git+https://github.com/hatlabs/shopify-erpnext-connector`.

Each environment is set by two variables, for example in the ops workspace's `.env`. The token is the operator token the connector has as `operator_token_<name>`, kept in a file the variable names; the CLI never takes a token from a variable or an argument.

```bash
CONNECTOR_STAGING_URL=https://connector-staging.example.com
CONNECTOR_STAGING_TOKEN_FILE=/path/to/staging-operator-token
CONNECTOR_PRODUCTION_URL=https://connector.example.com
CONNECTOR_PRODUCTION_TOKEN_FILE=/path/to/production-operator-token
```

`--env staging` or `--env production` selects the environment; without it, `CONNECTOR_ENV` does, and then staging. Every answer names the connector's environment, and the CLI fails when it is not the one selected. An error about a request or an answer starts with the environment asked, as in `production: the connector answered 404: ...`.

| Command | Shows |
|---|---|
| `status` | last pass, push lag, dry-run, order mode, open problems and unsent emails |
| `problems` | the open problems |
| `problems show <kind:subject>` | one problem, its details and email state; problem emails name this command with the connector's `--env` |
| `bindings` | unbound and ambiguous variants, and variants held after their SKU changed |
| `record <variant GID>` | a variant's binding, the explanation of its sellable stock and when it was computed, and its recent pushes |
| `report` | the cutover dry-run comparison of computed and current Shopify values |
| `order <order>` | an order's classification, Sales Order and Sales Invoice, its events in ledger order with their status and whether they are halted, the ERPNext documents the connector wrote for it, its record entries with the operator who ran each command, and its problems, open and resolved. Problem emails about an order name this command |
| `order-report` | the order dry-run comparison: how many orders' placements were compared with Shopify's own totals and how many of them match to the cent, how many could not be compared because they were read before Shopify's totals were recorded, and how many placements would be blocked; then each differing order with its built and Shopify's grand total and tax. The grand total is compared with Shopify's total at the order's creation, the tax only while the order has no later edit or refund, since Shopify's tax total follows edits |

These commands change the connector:

| Command | Does |
|---|---|
| `dry-run on` or `dry-run off` | turns dry-run on or off from the next pass, even while a pass is running; turning it off asks for a full pass, and the next full pass pushes every bound variant. Setting the state it already has changes nothing and says so |
| `bindings accept-sku-change <variant GID> <sku>` | accepts the new SKU that `bindings` shows for a variant held after its SKU changed, given as `<sku>`. If a pass has since recorded a different SKU, the command is refused as a conflict and changes nothing; run `bindings` again. Otherwise it asks for a full pass now, even if the last full pass failed recently. That pass binds the variant by that SKU if it still has it, and otherwise keeps it held and reports its newer SKU. An accepted SKU that cannot bind yet, for example because no usable Item has it, keeps the variant held with its acceptance and the reason; it binds once it can, provided the variant still has that SKU. A variant without a held change is reported as not found, and one with no SKU in Shopify, or no changed-SKU problem recorded yet, as a conflict |
| `push <variant GID>` | computes the variant and pushes its value in a pass run now, even if its last push failed recently, then shows the resulting decision and newest push attempt. In dry-run it shows the computed value; nothing is pushed. A variant that is not bound is refused; `record` shows why |
| `push --all` | the same for every bound variant; shows how many items were marked and how many still wait to be pushed after the pass, such as a failed or held push |
| `rerun <kind:subject>` | runs a full pass now and shows whether the problem is still open or cleared. A pass in dry-run does not check stale pushes, so rerunning a `stale_push` problem in dry-run is refused as a conflict |
| `order-rerun <order>` | lets the connector book an order again: clears its halt and closes the halt's problem, forgets its retry wait, and books it in a pass run now. Its failed events are retried; in order dry-run they are set back to pending first, since a dry run otherwise records a blocked event once and moves on. Shows the order's events after the pass and whether the order cleared: no event failed or halted and no problem open but a notice, which closes once emailed. Refused as a conflict for an order the connector does not own, or while orders are off |
| `order-skip <order> <event key> --reason <text>` | marks a failed event handled outside the connector, so booking moves past it: the order's later events are booked in the next pass. Skipping the order's placement skips all its open events and those Shopify records later, since none can be booked without the connector's Sales Order: book them by hand. Closes the problems the skip settles. The event key is as `order` shows it; an event that has not failed is refused as a conflict |
| `order-accept <order>` | accepts an order's documents as corrected in ERPNext and closes its divergence. For each document reconciliation checks it records what now stands for it: the live document carrying its connector key, or its name for one made by hand; else the live amendment of the cancelled one, followed through up to ten amendments; else none, and a document accepted as none is no longer checked. A Sales Order, Sales Invoice or Payment Entry is never accepted as none, and a Sales Invoice other than the one booked is accepted only once every Payment Entry booked for the order is allocated to it. A Sales Order's or Sales Invoice's totals are recorded too, and later reconciliation compares with them; the order names the accepted ones as its Sales Order and Sales Invoice, so later payments and deliveries are booked against them. Prints, per document, the name and totals accepted, or none. Refused as a conflict, writing nothing, for an order without an open divergence, outside order mode `on`, when more than one live document stands for one, none stands for a Sales Order, Sales Invoice or Payment Entry, or a Payment Entry is not allocated to the accepted Sales Invoice, or when the documents would still diverge as accepted, such as an amendment left a draft; refused when ERPNext cannot be read |
| `order-mode off`, `order-mode dry-run` or `order-mode on [--cutover <time>]` | sets the order mode. The first `on` records the cutover, the `--cutover` time or else now, as the start of the connector's first period of owning new orders, and deletes what the dry run recorded, so orders are read again from the cutover. `off` ends the period. A later `on` after `off` starts a new period at the `--cutover` time, which may not be earlier than the current cutover, or without it extends the last period over the time orders were off; orders already read keep their classification. The connector owns the orders created inside any of its periods; the command shows the latest cutover. If the answer shows another cutover than the one given, as a connector older than the CLI gives, the command fails. The time is ISO 8601 with a UTC offset, such as `2026-12-01T09:30:00+02:00`, and may not be in the future. A time while orders are on or with `off` or `dry-run`, dry-run after the cutover, and `dry-run` or `on` without an `[orders]` section are refused as conflicts; the audit log records a given time |

`push`, `rerun` and `order-rerun` wait for the pass they ask for, up to two minutes. If it does not end in time, the command says so and exits 0: the request was accepted and the connector still runs the pass, so check `record`, `problems show` or `order` later. If the pass ended early, the command says the push may not have happened, or that the problem may not have been rechecked, and points to the connector's log and `status`.

A command that changes production runs only with `--env production` on the command line; `CONNECTOR_ENV=production` alone is refused before the token is read. If a running pass holds the connector for more than 90 seconds before the command can start, every command that changes the connector but `dry-run` fails with a 503 and change nothing; run the command again. A requested pass that outlasts the two-minute wait is not a 503: the request was accepted, so check `record` or `problems show` rather than repeating it.

An order is named by its numeric Shopify ID or by its name, such as `'#1001'`; quote a name, since the shell reads an unquoted `#` as the start of a comment.

`--json` prints the API's JSON answer instead of text.

## License

[AGPL-3.0](LICENSE)
