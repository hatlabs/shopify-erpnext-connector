# Reference

## HTTP API

The connector serves plain HTTP on `api.port` (8080 by default) on every interface; put TLS in front of it, as [Installation](install.md#compose-and-caddy) does with Caddy. The operator CLI uses this API, and nothing else in the connector depends on it.

### Authentication

Every request carries a bearer token in the `Authorization` header.

- **Operator routes** take only operator tokens, and the connector names the operator by the token that matched. Each request must also name the environment it expects in the `X-Connector-Environment` header, `staging` or `production`; a request without it, or for another environment, is refused, so a token copied into the wrong setup cannot act on this one.
- **`/metrics`** takes only the metrics token and needs no environment header.

Request logs never include headers or the query string, so a token is never logged.

### Answers

Every answer except `/metrics` is a JSON object holding `environment`, the connector's environment. A refusal or error holds `error`, a message. `/metrics` answers in the Prometheus text format; [Operations](operations.md#metrics) lists its gauges.

### Routes

Reads are `GET` with their parameters in the query string. Mutations are `POST` with a JSON object body; each runs in one store transaction with its audit row, so a refused mutation leaves nothing behind, and records the operator's name in the audit log when it changes something.

| Route | Method | Input | CLI command |
|---|---|---|---|
| `/status` | GET | | `status` |
| `/problems` | GET | | `problems` |
| `/problem` | GET | `key`: `kind:subject` | `problems show` |
| `/bindings` | GET | | `bindings` |
| `/record` | GET | `variant`: variant GID | `record` |
| `/report` | GET | | `report` |
| `/order` | GET | `order`: order ID or name | `order` |
| `/order-report` | GET | | `order-report` |
| `/work-orders/preview` | GET | | `work-orders preview` |
| `/metrics` | GET | | |
| `/dry-run` | POST | `{"on": true \| false}` | `dry-run` |
| `/bindings/accept-sku-change` | POST | `{"variant": <GID>, "sku": <SKU>}` | `bindings accept-sku-change` |
| `/push` | POST | `{"variant": <GID>}` or `{"all": true}` | `push` |
| `/rerun` | POST | `{"key": <kind:subject>}` | `rerun` |
| `/order/rerun` | POST | `{"order": <ID or name>}` | `order-rerun` |
| `/order/skip` | POST | `{"order": ..., "event": <event key>, "reason": <text>}` | `order-skip` |
| `/order/accept` | POST | `{"order": ...}` | `order-accept` |
| `/order-mode` | POST | `{"mode": "off" \| "dry-run" \| "on"}`, optionally `"cutover"`: ISO 8601 with a UTC offset | `order-mode` |
| `/refund-booking` | POST | `{"on": true \| false}` | `refund-booking` |
| `/work-orders` | POST | `{"on": true \| false}` | `work-orders on`, `work-orders off` |

[Operations](operations.md#operator-cli) describes what each does.

### Order documents

`/order` answers with `documents`, the ERPNext documents the connector wrote for the order. Each holds `doctype`, the ERPNext doctype; `name`; `event`, the key of the event it was written for, or null for one only the order's row names; and `kind`, what the document is to the order: `Sales Order`, `Sales Invoice`, `Credit Note`, `Payment Entry` or `Delivery Note`. A credit note is a return Sales Invoice, so its `doctype` is `Sales Invoice` and its `kind` is `Credit Note`; a refund Payment Entry has the kind `Payment Entry`. An edit that adds units has a Sales Invoice of its own, of kind `Sales Invoice`, whose `event` is the edit's key.

`/order/accept` answers with `documents` too, one per document accepted: `doctype`, `kind`, `booked` (the name booked), `accepted` (the name accepted, or null for none) and `totals` (the totals accepted, by field).

### Order messages

`/order` also answers with `messages`, the full texts ERPNext refused the order's bookings with, newest first and none older than 90 days. Identical texts for the same event, which retries produce, are one entry. Each holds `recorded_at`, when the text last came; `first_recorded_at`; `count`; `event`, the key of the event refused; and `message`, the text as ERPNext sent it, line breaks and control characters included. The texts can name customers; no other route answers with them.

### Waiting for a pass

A pass holds the worker's writer lock from start to end. Every mutation but `/dry-run` takes that lock first, so it never interleaves with a pass, and waits up to 90 seconds for a running pass to release it; if the pass is still running it answers 503 and changes nothing. `/dry-run` skips the lock: a pass reads the setting once at its start, so a change takes effect from the next pass.

- `/push`, `/rerun` and `/order/rerun` then release the lock, ask the worker for a pass and wait up to 120 seconds for it to end. Their answer's `pass` is `completed`, `ended early` (an ERPNext or Shopify error stopped it, or no full pass has succeeded since start, so the work asked for may not have happened) or `not finished`. A pass not finished in time still answers 200: the request stands and the worker runs it.
- `/bindings/accept-sku-change` and `/order/skip` ask for a pass and answer without waiting for it.
- `/order/accept` reads the order's documents from ERPNext under the lock but before its transaction opens, so SQLite's write lock is never held while ERPNext answers. It starts no read after 60 seconds and then answers 503 without accepting anything; a read already started runs to its own timeouts.
- `/refund-booking` with `on` reads the refund items from ERPNext under the lock and before its transaction opens, in one read. When that read ends after 60 seconds it answers 503 and leaves refund booking off. With refund booking already on it reads nothing and answers 200 with `changed: false`, whatever the order mode.
- `/work-orders` with `on` checks in ERPNext, under the lock and before its transaction opens, that the connector's user may create and submit Work Orders and Stock Entries and that the company has a Default Operating Cost Account. If not it answers 409, `Work Orders cannot go on: ...`, naming what is missing. If ERPNext cannot be read it answers 502, `cannot check the Work Order setup in ERPNext: ...`. It starts no read after 60 seconds and then answers 503, `ERPNext did not answer the Work Order setup check within 60 seconds; Work Orders stay off, retry the command in a moment`. Each leaves Work Orders off. With Work Orders already on it reads nothing and answers 200 with `changed: false`, whatever the order mode. With `off` it closes the open `work_order_failed` problems in the transaction that switches Work Orders off.
- `/work-orders/preview` does not take the lock, so a running pass does not hold it up: it reads the open Sales Order lines, Work Orders and Bins of the build-to-order Items from ERPNext as a pass would, and while a pass makes Work Orders it can show the state from before them. It writes nothing. It starts no read after 60 seconds and then answers 503. Before reading it answers 409 without an `[orders]` section and 503 while no full pass has succeeded since start, since the BOMs it plans with come from one. Besides the lines and the shortfall no line takes, its answer gives `work_orders_since`, `order_mode` and `dry_run`, which decide whether passes make the Work Orders it lists.

### Statuses

The connector checks a request in this order and answers with the first status that applies:

| Status | When |
|---|---|
| 400 | the `Content-Length` header is not a number |
| 413 | the body is over 64 KiB, refused unread |
| 404 | no such route |
| 405 | the route takes another method; the `Allow` header names it |
| 401 | no valid token of the kind the route takes |
| 409 | an operator route without `X-Connector-Environment`, or naming another environment |
| 400 | a mutation's body is not a JSON object |
| 503 | a mutation other than `/dry-run` waited 90 seconds for a running pass to release the writer lock |
| 400 | a request lacks a parameter or field it needs or holds a wrong value |
| 404 | the problem, variant, order or event named does not exist |
| 409 | the request conflicts with the connector's state, such as an order the connector does not own, an event that has not failed, or a SKU that changed since `bindings` showed it |
| 503 | `/work-orders/preview` before a full pass has succeeded since start |
| 502 | `/order/accept`, `/refund-booking`, `/work-orders` or `/work-orders/preview` could not read ERPNext |
| 503 | `/order/accept`, `/refund-booking`, `/work-orders` or `/work-orders/preview` passed its read deadline |
| 500 | anything unexpected; the connector's log has the details, the answer does not |
| 200 | otherwise |

### Limits

- A request body over 64 KiB is refused.
- A client that sends nothing for 30 seconds is disconnected. That bounds each receive, not the whole request, so the example Caddyfile also bounds how long a client may take to send its headers and body.
- The CLI waits 30 seconds for a read, 120 seconds for a mutation, 240 seconds for `push`, `rerun` and `order-rerun`, and about six and a half minutes for `order-accept`, `refund-booking` and every `work-orders` command.

## Start-up

`shopify-erpnext-connector serve` runs these steps in order and stops at the first that fails, printing one line to standard error:

1. **Configuration.** It loads the configuration file and the secret files. It refuses, printing `configuration error: ...`:
   - a missing or unreadable configuration file, invalid TOML, an unknown key, a missing required key, or a value of the wrong type;
   - an `environment` other than `staging` or `production`;
   - a `shopify.shop_domain` that is not a bare `*.myshopify.com` host name, or a `shopify.location_id` that is not a location GID;
   - an `erpnext.url` that is not an `http` or `https` base URL, or carries credentials;
   - an `email.recipient` or `email.sender` that is not a bare email address;
   - an operator name with other characters than lowercase letters, digits, `_` and `-`;
   - with `[orders]`, an `orders.vat_accounts` table missing a member state or naming a country that is not one;
   - a missing, empty or unreadable secret file; both a Shopify access token and client credentials, or only one client file;
   - two operators with the same token, or an operator token equal to the metrics token.
2. **Store.** It opens the store and applies pending migrations; see [Store compatibility](upgrade-and-rollback.md#store-compatibility). Failing that, it prints `cannot open the store ...`.
3. **Shopify location.** It reads `shopify.location_id` from the configured shop. It refuses with a configuration error if the location is missing or inactive, if Shopify rejects the token, the token lacks `read_locations`, or Shopify refuses the client credentials. If Shopify cannot be reached or answers unexpectedly, it prints `cannot check the Shopify location: ...`.
4. **ERPNext warehouse**, with or without an `[orders]` section. It reads `erpnext.warehouse` from ERPNext and refuses with a configuration error naming `erpnext.warehouse` and the warehouse if the warehouse does not exist, is named differently in ERPNext (the name must match exactly, letter case included), is a group or is disabled, or if the connector's ERPNext user cannot read Warehouse. Stock User can read it. Bins exist only on leaf warehouses, so without this check a misspelt or group warehouse would read as zero stock for every variant. If ERPNext cannot be reached or answers with another error, it prints `cannot check the warehouse: ...`; a wrong ERPNext URL or API key stops the start here.
5. **Inventory fields**, with or without an `[orders]` section. It refuses with a configuration error if the connector's ERPNext user cannot read Item or its [`build_to_order`](install.md#custom-fields) field, naming the doctype and field and that `create-fields` creates it. Stock User can read Item. If ERPNext cannot be reached or answers with another error, it prints `cannot check the inventory fields: ...`.
6. **Order setup**, only with an `[orders]` section. It refuses with a configuration error if:
   - the Shopify token lacks `read_orders` or `read_customers` (`write_orders` and `write_customers` also count);
   - Shopify withholds the newest order's customer fields with an `ACCESS_DENIED` error, because the app has no access to protected customer data. A guest order, whose customer is empty without an error, passes, and so does a shop without orders;
   - the connector's ERPNext user cannot read one of the order doctypes, Work Order and Stock Entry included whether or not Work Orders are on, or one of their [custom fields](install.md#custom-fields). Frappe answers a field that does not exist like one the user may not read, so the message says the field is missing or unreadable, naming the doctype and field and that `create-fields` creates it. A Frappe version that instead drops such a field from the rows it returns is caught only on a doctype that already has a document;
   - a `connector_key` field is not unique, not No Copy or not at permission level 0, read from each doctype's metadata as ERPNext's desk loads it, which any logged-in user may read;
   - a configured company, cost center, customer group, default customer, account or item (only an item that is set) does not exist, or cannot be used: a disabled one, a group, an account or cost center of another company, or a stock item as the shipping or adjustment item;
   - refund booking is on and `orders.shipping_item` or `orders.adjustment_item` is not set;
   - Work Orders are on and the connector's ERPNext user may not create and submit Work Orders and Stock Entries, or the company has no Default Operating Cost Account (`default_operating_cost_account`). The permissions are asked for an existing document of each; on a site with none, the user must have the Manufacturing User role. Work Orders cannot be switched off while the connector does not run, so what is missing has to be put right in ERPNext;
   - a configured account has the wrong type for its role: a VAT account needs account type `Tax`, the debtors account `Receivable`, a payment account `Bank` or `Cash`, and the income and shipping income accounts root type `Income`.

   The Shopify checks stop at the first problem. The ERPNext checks name every problem they find in one message. If Shopify or ERPNext fails during the checks, it prints `cannot check the order setup: ...`. The checks only read.
7. **API.** It opens the API port. Failing that, it prints `cannot serve the API on port N: ...`.

The naming series are not checked at start.

The connector then runs until SIGTERM or SIGINT, finishes its current pass and exits.

## Exit codes

### `serve`

| Code | Name | Cause |
|---|---|---|
| 0 | `EX_OK` | stopped by SIGTERM or SIGINT |
| 1 | | an unexpected error; the log has the traceback |
| 2 | | a usage error, such as `--env` or `--json`, which `serve` does not take |
| 69 | `EX_UNAVAILABLE` | Shopify or ERPNext failed during a start-up check |
| 71 | `EX_OSERR` | the API port could not be opened |
| 74 | `EX_IOERR` | the store could not be opened or migrated, or its schema is newer than this version |
| 78 | `EX_CONFIG` | the configuration, a secret file, the Shopify location, the ERPNext warehouse, an inventory custom field or the order setup is wrong |

Docker's restart policy restarts the container after any of them; the last log line says which.

### Operator CLI and `create-fields`

| Code | Cause |
|---|---|
| 0 | success, including a `push`, `rerun` or `order-rerun` whose pass did not finish within the wait |
| 1 | any failure: a refused or failed request, an answer from another environment, a missing variable or token file, or for `create-fields` a field that could not be created or whose outcome is unknown |
| 2 | a usage error, such as an unknown command or a missing argument |
