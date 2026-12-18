# Operations

This page is for running a live connector: what its problems mean, the operator CLI, its metrics, backups, credentials and what it keeps.

## Terms

- **Pass:** one round of the worker. It reads the ERPNext Bins changed since the last pass, recomputes the bound variants of those Items and pushes each value that differs from Shopify's. With order booking on, it first reads Shopify's changed orders and books what is pending. Passes run `worker.poll_interval_seconds` apart (5 by default). A pass that an ERPNext or Shopify error stops **ends early**; the work it did not do waits for the next one.
- **Full pass:** a pass that also re-reads every Shopify variant and ERPNext Item to refresh the bindings, recomputes every bound variant, purges old data and, with orders not off, reconciles orders. It runs at start, hourly, on the first pass after dry-run is turned off, and when `rerun` or `bindings accept-sku-change` asks for one. Until a full pass has succeeded since the connector started, passes only poll ERPNext and nothing is pushed or booked: the stored bindings may predate SKU changes made while it was down.
- **Bound, unbound, ambiguous, held:** a variant is **bound** to the Item whose item code equals its SKU. It is **unbound** if no usable Item has that code, **ambiguous** if the match is not to exactly one enabled, non-template stock Item, and **held** if its SKU changed after it was bound. Only bound variants are pushed; the Shopify quantity of any other is left alone.
- **Push lag:** how long the oldest value not yet pushed has waited, counted from when its Item was found changed.
- **Dry-run:** the connector computes and records what it would push but writes nothing to Shopify. Order mode `dry-run` is the same for orders.
- **Event ledger:** the connector's record of each Shopify order's events: its placement, each payment, fulfillment, later agreement (an edit or a refund) and cancellation. Each event is `pending`, `applied`, `failed`, `skipped` or `manual` (left for handling by hand, raising no problem).
- **Halt:** an event that failed in a way where a retry could write a second ERPNext document. The connector does not retry it, and none of the order's later events is booked until an operator acts.
- **Divergence:** a difference reconciliation found between what the connector booked and what ERPNext now holds.
- **Ownership period** and **cutover:** see [Going live](go-live.md#which-orders-the-connector-books).

## Problems and notices

Everything that needs a person is a **problem**, except two kinds of order event, which `order <order>` shows: edits, refunds and cancellations that refund booking does not follow (see [Refund booking](#refund-booking)), and the fulfillments of orders placed before order booking was turned on, are recorded as `manual` when they happen while order booking is on, and skipped otherwise, and are left for handling by hand; and a fulfillment cancelled in Shopify whose Delivery Note was made by hand is recorded as `noted`, with that Delivery Note left submitted. A problem is keyed by its kind and subject as `kind:subject`, such as `unbound_sku:gid://shopify/ProductVariant/123`. The subject is a Shopify variant GID, a Shopify order ID or GID, a Sales Order name, the location GID or the shop domain, as the tables say.

The connector closes the Sales Order of a connector-owned order once an edit, refund or cancellation leaves Shopify nothing to fulfil on it: the order is cancelled in Shopify, or each line's current or unfulfilled quantity is 0, and every fulfillment Shopify lists has its Delivery Note. It checks after booking, in each pass that reads the order from Shopify, whether by the poll or by reconciliation, and in each pass that delivers against it, cancels one of its Delivery Notes or reopens its Sales Order. Closing releases what the Sales Order's undelivered lines reserve, so the next push raises Shopify's available stock, and the order's record shows `close requested`, written before the request is sent, and then `closed`, or `close refused` if ERPNext refuses it. A Sales Order already Closed, Completed or cancelled is left as it is. A fulfillment booked after the close reopens the Sales Order for its Delivery Note, and so does a fulfillment cancelled after the close, whose Delivery Note ERPNext cancels only on an open Sales Order. The reopen is recorded as `reopened`, and the order is closed again once Shopify has nothing left to fulfil on it; the connector reopens no other Sales Order. A close ERPNext refuses is an `order_close_failed` problem, and the next read of the order tries again; a retry that ERPNext refuses again adds nothing to the record. The connector does not count a refused close as its own, so it does not reopen a Sales Order closed outside the connector after the refusal.

- A problem is emailed when it opens, when it reopens, and when what it reports changes. Figures that move with every order, such as how many units an oversell is short, are shown but do not send a new email.
- A problem closes by itself once the check that found it no longer does. No email is sent when it closes.
- A **notice** reports something done or noticed that needs no fix in the connector. It closes once its email is delivered. With `email.enabled = false` notices never close.

`problems` lists the open ones; `problems show <kind:subject>` shows one, open or resolved, with its email state. Problem emails name the command that shows them, for the connector's environment.

### Refund booking

Refund booking is switched on with `refund-booking on`, from the moment the command runs, and off with `refund-booking off`. It needs order mode `on`, and `orders.shipping_item` and `orders.adjustment_item` set to usable items. It does not yet make credit notes or refund Payment Entries: the events it would book wait as `pending`, and the order's record says `waits` with the outcome `not built`, once per event. Keep it off in production.

While it is on, an edit, refund or cancellation of a connector-owned order that occurred from the switch on is recorded as `pending` instead of `manual` when booking can follow it: a refund agreement whose refund's payments did not all fail, a refund payment, a cancellation, an edit that only removes units or shipping lines from an order with no successful sale or capture recorded, or an edit that adds at least one shipping line and returns at least one, with nothing else, whose amounts sum to zero (Shopify's shape for a shipping method changed at the same price). These are recorded as `manual`:

- every other edit: one that adds or changes a line, one with no sales, one that only removes units or shipping lines from an order with a successful sale or capture, one that only adds shipping lines, and one that swaps shipping at another price or together with other changes;
- a refund agreement without a refund, or of a refund whose refund payments all failed;
- any other later agreement, such as a return;
- every edit, refund and cancellation of an order that already has a `manual` payment, refund, edit or cancellation, and every one that occurred before the switch. The events of a refund whose refund payments all failed do not count here: such a refund moved no money, so the merchant's retry and later changes are decided as if it were not there.

Shopify can give a refund's agreements and payments over several reads, a day apart for Shopify Payments. Whenever an event of a refund is recorded, the refund's waiting events are decided again together: once the order has a `manual` payment, refund, edit or cancellation other than a refund whose refund payments all failed, or all the refund's refund payments failed, every waiting event of the refund becomes `manual`, the order's record lists them, and their failures and halts are resolved as a skip resolves them. No refund is booked partly.

Payments and fulfillments are booked as before, also past a waiting refund. `refund-booking off` makes the events recorded from then on `manual` again, and records as `manual` the open events of each refund still waiting to be booked, so that no refund is booked partly; the command lists them, and the order's record shows them with the operator's name. Other recorded events keep their status.

### Problems

| Kind | Subject | What it means | How it resolves |
|---|---|---|---|
| `unbound_sku` | variant | The variant has no SKU, its SKU matches no ERPNext Item, or Items differ from it only in case or spacing. Its stock is not synced. | The variant binds once its SKU in Shopify equals the item code of exactly one enabled, non-template stock Item in ERPNext. The connector checks on every full pass, hourly or when `rerun` asks for one, and from then on syncs the variant's stock. Until it binds, the variant's Shopify quantity is left as it is. |
| `ambiguous_sku` | variant | Another variant has the same SKU, or the matching Item is a template, disabled or not a stock item. Its stock is not synced. | The variant binds once no other variant has its SKU and the SKU equals the item code of exactly one enabled, non-template stock Item. The connector checks on every full pass, hourly or when `rerun` asks for one, and from then on syncs the variant's stock. Until it binds, the variant's Shopify quantity is left as it is. |
| `changed_sku` | variant | The variant's SKU changed after it was bound, so the binding was dropped. | The binding returns once the variant's SKU equals the bound Item's code again. A new SKU binds once `bindings accept-sku-change` accepts it and it equals the item code of exactly one enabled, non-template stock Item. The connector checks on every full pass, hourly or when `rerun` or `bindings accept-sku-change` asks for one. Until it binds, the variant's Shopify quantity is left as it is. |
| `unmirrored_order` | order | An open Shopify order still has lines with no matching Sales Order lines 15 minutes after it was created. Their units stay subtracted from the stock pushed to Shopify. Orders the connector books or checks are not reported here: they have their own problems. | The problem closes once each listed line is matched by a line of a submitted Sales Order, not Closed or On Hold, with the order's ID in `shopify_order_id`, for the bound Item, in the connector's warehouse. For an order created after the order cutover, the connector makes that Sales Order itself while order mode is on and order intake is running. `status` shows the order mode, and an open `order_access` problem means order intake has stopped. For an order created before the cutover, or when orders are not configured, the connector makes no Sales Order. |
| `oversell` | variant | Open orders need more units than stock and planned production cover, after Work Orders' reservations. Variants Shopify keeps selling at zero are not reported. | The problem closes once stock and planned production cover the open orders: when stock of the Item is booked in the connector's warehouse, a Work Order for it is planned, or open orders are fulfilled or cancelled. The connector recomputes the Item when its Bin in the connector's warehouse changes in ERPNext, and on every full pass, hourly or when `rerun` asks for one. The connector does not contact customers; the Newest Shopify orders detail lists orders waiting for the missing units. |
| `stale_push` | location GID | One or more bound variants have gone unpushed for `worker.push_stale_after_minutes`. One problem covers them all. Not checked in dry-run. | The connector retries a failed push after a wait that doubles with each consecutive failure, up to 15 minutes, and closes the problem once every variant is pushed. A push needs Shopify and ERPNext reachable and the connector's Shopify token accepted with the `write_inventory` scope. The connector's log names the failing request, and `record` shows a variant's push history. |
| `order_access` | shop domain | Shopify returned orders without their customer fields, so the connector stopped reading orders. Inventory sync continues. | Order intake resumes by itself once Shopify returns orders with their customer fields, which needs the app's `read_orders` and `read_customers` access scopes and its access to protected customer data (name, email and address). The connector tries again on every poll and books no orders until then. |
| `erpnext_first_order` | order | The order is tagged as created in ERPNext first, but the Sales Order its tag names is missing or belongs to another Shopify order, or the order has more than one such tag or has lost its tag. | The problem closes once the order carries exactly one ERPNext-first tag and the Sales Order it names exists in ERPNext with no other Shopify order's ID in `shopify_order_id`. The connector checks again whenever the order changes in Shopify and on every poll while the problem is open. It books nothing for an ERPNext-first order either way. |
| `order_unreadable` | order GID | The connector could not read the order whole: it has 50 or more transactions, 20 or more fulfillments or refunds, more than 50 lines in one fulfillment, more than 10 transactions in one refund or more than 50 line items, or Shopify answered in an unexpected shape. It recorded nothing for it and read on. It retries on every poll. | The connector reads the order again on every poll and closes this problem once a read succeeds; it then books the order as usual. The reason says what stopped the read. An order with 50 or more transactions, 20 or more fulfillments or 20 or more refunds, or with more than 50 lines in one fulfillment, 10 transactions in one refund or 50 line items, exceeds the connector's limits and stays unreadable until they change. A response in an unexpected shape is one the connector does not support, a defect for its maintainers. |
| `order_event_failed` | order | A placement or payment could not be booked: the order is blocked (an unbound SKU, an item that is not an enabled sales item, a gift card, tip or duty, a custom item, tax on an order outside the EU, several currencies, a payment gateway without an account, totals that differ from Shopify's) or ERPNext refused it, or ERPNext gave no answer eight passes in a row. The order's later payments wait. It is retried at growing intervals, up to every 15 minutes. | The connector retries the event at growing intervals, up to every 15 minutes, and books it once the cause the reason names is gone: for example the SKU bound to an enabled sales Item, the payment gateway given an account in the connector's configuration, or the draft or master data ERPNext refused corrected in ERPNext. It then books the order's later payments and closes this problem. `order-rerun` retries at once instead of at the next interval. The order's record lists what the connector wrote so far. A document booked for this event outside the connector while this problem is open is booked again by the connector, so the order would be booked twice. |
| `order_event_halted` | order | An event failed so that a retry could write a second document: ERPNext stored the document without its key, only cancelled documents carry the key, or ERPNext refused the key as a duplicate. The connector will not retry it, and none of the order's later events is booked. | `order-rerun` clears the halt and books the event from where it stopped; it writes no second document once the condition the reason names no longer holds in ERPNext. While a document written for this event exists in ERPNext without the connector's key, `order-rerun` writes a second one. `order-skip`, given the event key and a reason, marks the event handled outside the connector, and the connector then books the order's later events. Skipping the order's placement skips all its events, now and later, so the connector books none of them. The order's record lists what the connector wrote so far. |
| `order_delivery_failed` | order | A fulfillment's Delivery Note could not be made, or, for a fulfillment cancelled in Shopify, ERPNext refused to cancel the Delivery Note the connector made for it. The order's later fulfillments wait; its payments are still booked. It is retried at growing intervals. | The connector retries at growing intervals and closes this problem once the fulfillment's Delivery Note is submitted or, for a cancelled fulfillment, cancelled. A Delivery Note is made once the cause the reason names is gone. A Delivery Note is cancelled once its Sales Order is neither Closed nor On Hold: ERPNext cancels no Delivery Note against a Sales Order in either status. Two live Delivery Notes carrying one fulfillment's ID deliver its goods twice. `order-rerun` retries at once instead of at the next interval. |
| `order_stock_shortfall` | order | ERPNext refused a fulfillment's Delivery Note for too little stock in the warehouse. The connector keeps the draft and retries; later fulfillments wait. It is emailed only once it has been open for `orders.shortfall_email_delay_hours`. | The connector keeps its draft Delivery Note and retries at growing intervals. It submits the draft and closes this problem once the warehouse holds enough stock of the draft's Items, such as when a finished build is booked; the order's later fulfillments follow. `order-rerun` retries at once instead of at the next interval. |
| `order_diverged` | order | Reconciliation found that documents the connector booked are missing, cancelled or not submitted in ERPNext, or that a Sales Order's or Sales Invoice's totals no longer equal those booked, or those accepted. | Reconciliation compares the order's documents again every hour and closes this problem once each listed document is submitted with the totals booked, or those accepted. `order-accept` accepts the order's documents as they now stand: reconciliation then compares with them, and later payments and deliveries are booked against the accepted Sales Order and Sales Invoice. The connector books no event a second time, so a document cancelled or deleted in ERPNext stays missing. A credit note and a new invoice correct an invoice without changing the booked documents. |
| `orphaned_sales_order` | Sales Order | An open Sales Order carries the connector's key, but its Shopify order is not one the connector booked or no longer exists in Shopify. Its undelivered lines still reserve stock. | The problem closes once the Sales Order is no longer open in ERPNext (Completed, Closed or cancelled), or once its `shopify_order_id` names an order the connector booked that still exists in Shopify. Reconciliation checks it every hour. The connector does not close or cancel the Sales Order and does not change its invoice or payments; while it stays open, its undelivered lines reserve stock. |
| `order_close_failed` | order | Shopify has nothing left to fulfil on the order after a cancellation, edit or refund, and ERPNext refused the connector's close of its Sales Order; the reason gives ERPNext's error type. The Sales Order's undelivered lines still reserve stock. | The connector asks ERPNext to close the Sales Order again each time it reads the order from Shopify: when the order changes there, and on reconciliation's hourly re-reads, which include every order with an open problem. The problem closes once ERPNext closes the Sales Order, or once the Sales Order is Closed, Completed or cancelled in ERPNext. ERPNext closes a Sales Order through the connector only while the connector's ERPNext user has submit permission on Sales Orders. Closing changes no invoice or payment of the order. While the Sales Order stays open, its undelivered lines reserve stock. |

### Notices

| Kind | Subject | What it reports | How it resolves |
|---|---|---|---|
| `order_vat_id` | order | A zero-VAT order to an EU country has no VAT ID, or one that fails the format check. It was booked as Shopify charged it. | The connector does nothing more about the order's VAT: its invoice stays as Shopify charged it. A credit note and a new invoice correct VAT due on the order without changing the booked documents; cancelling the connector's invoice makes reconciliation report the order as diverged. |

In order dry-run no notices are emailed and no problem is opened for an event that could not be booked.

### Problem email

Problem emails go to `email.recipient` through ERPNext, as described in [Installation](install.md#outgoing-email). The subject is `[<environment>] <title>: <subject>`. An email is written for a reader who may not know the connector, such as a support service: it says what the connector is and which environment found the problem, then lists the details, what is wrong, how it resolves (the table above, word for word) and the CLI commands that show the problem, show a variant's record, rerun the order, skip its halted event or accept its documents. It ends by saying what the Details command shows, and links this page: for a problem of an order, the connector's full record of the order (`order <order>`); for any other problem, the problem itself, open or resolved, with its email state (`problems show <kind:subject>`). An email about a variant also names `record <variant>`, which shows the variant's sellable stock explanation and push history. How it resolves is stated as facts about ERPNext, Shopify and the connector, never as steps to do by hand.

- Unsent emails are sent, and sent ones checked, at most once a minute, at the end of a pass.
- An email counts as delivered once its ERPNext Communication is Sent or Read. If ERPNext gives up on it (Error or Expired), it is sent again.
- Each version of a problem gets at most three send attempts, at least an hour apart. After the third, the email stays unsent until the problem closes or changes; `connector_unsent_emails` counts it meanwhile.
- A send whose outcome is unknown is retried, so an email can arrive twice.
- While ERPNext is unreachable, emails wait for a later pass.
- With `email.enabled = false` nothing is sent and every email stays unsent.

## Operator CLI

The CLI reads and changes a connector through its API. [Installation](install.md#the-operator-cli) sets it up.

- `--env staging` or `--env production` selects the environment; without it, `CONNECTOR_ENV` does, and then staging. Every answer names the connector's environment, and the CLI fails when it is not the one selected.
- A command that changes production runs only with `--env production` on the command line; `CONNECTOR_ENV=production` alone is refused before the token is read.
- `--json` prints the API's JSON answer instead of text.
- An error starts with the environment asked, as in `shopify-erpnext-connector: production: the connector answered 404: ...`.
- An order is named by its numeric Shopify ID or by its name, such as `'#1001'`; quote a name, since the shell reads an unquoted `#` as the start of a comment.

### Reading

| Command | Shows |
|---|---|
| `status` | dry-run, order mode, refund booking and when it was switched on, the last pass (full or incremental) and the last full pass, push lag, open problems and unsent emails |
| `problems` | the open problems |
| `problems show <kind:subject>` | one problem, open or resolved, its details and email state |
| `bindings` | unbound and ambiguous variants, and variants held after their SKU changed with the new SKU |
| `record <variant GID>` | a variant's binding, the explanation of its sellable stock and when it was computed, and its last ten push attempts |
| `report` | the inventory dry-run comparison: per bound variant, Shopify's value, the computed one and the quantities it comes from |
| `order <order>` | an order's classification, Sales Order and Sales Invoice, its events in ledger order with their status and whether they are halted, the ERPNext documents the connector wrote for it, its record entries with the operator who ran each command, and its problems, open and resolved. Problem emails about an order name this command |
| `order-report` | the order dry-run comparison: how many placements were compared with Shopify's totals and how many match to the cent, how many could not be compared because they were read before Shopify's totals were recorded, and how many would be blocked; then each differing order with its built and Shopify's grand total and tax |

### Changing

| Command | Does |
|---|---|
| `dry-run on` or `dry-run off` | turns dry-run on or off from the next pass, even while a pass is running. After turning it off the next pass is a full pass, unless a full pass failed recently and waits to be retried; it pushes each bound variant whose value differs from Shopify's. Setting the state it already has changes nothing and says so |
| `bindings accept-sku-change <variant GID> <sku>` | accepts the new SKU that `bindings` shows for a variant held after its SKU changed. If a pass has since recorded a different SKU, the command is refused as a conflict; run `bindings` again. Otherwise it asks for a full pass now, even if the last full pass failed recently. That pass binds the variant by that SKU if it still has it, and otherwise keeps it held and reports its newer SKU. An accepted SKU that cannot bind yet, for example because no usable Item has it, keeps the variant held with its acceptance and the reason; it binds once it can, provided the variant still has that SKU. A variant without a held change is reported as not found, and one with no SKU in Shopify, or no changed-SKU problem recorded yet, as a conflict |
| `push <variant GID>` | computes the variant in a pass run now, even if its last push failed recently, and pushes its value if it differs from Shopify's; a value that would raise a level that fell below the last pushed one waits up to 60 seconds, as in every pass. Shows the resulting decision and newest push attempt. In dry-run it shows the computed value and pushes nothing. A variant that is not bound is refused; `record` shows why |
| `push --all` | the same for every bound variant; shows how many items were marked and how many still wait to be pushed after the pass, such as a failed or held push. Refused as a conflict when no variant is bound |
| `rerun <kind:subject>` | runs a full pass now and shows whether the problem is still open or cleared. A pass in dry-run does not check stale pushes, so rerunning a `stale_push` problem in dry-run is refused as a conflict |
| `order-rerun <order>` | lets the connector book an order again: clears its halt and closes the halt's problem, forgets its retry wait, and books it in a pass run now. Its failed events are retried; in order dry-run they are set back to pending first, since a dry run otherwise records a blocked event once and moves on. Shows the order's events after the pass and whether the order cleared: no event failed or halted and no problem open but a notice. Refused as a conflict without an `[orders]` section, while orders are off, or for an order the connector does not own |
| `order-skip <order> <event key> --reason <text>` | marks a failed event handled outside the connector, so booking moves past it: the order's later events are booked in the next pass. Skipping the order's placement skips all its open events and those Shopify records later, since none can be booked without the connector's Sales Order: the connector books none of them. Closes the problems the skip settles. The event key is as `order` shows it; an event that has not failed is refused as a conflict |
| `order-accept <order>` | accepts an order's documents as corrected in ERPNext and closes its divergence. For each document reconciliation checks it records what now stands for it: the live document carrying its connector key, or its name for one made by hand; else the live amendment of the cancelled one, followed through up to ten amendments; else none, and a document accepted as none is no longer checked. A Sales Order, Sales Invoice or Payment Entry is never accepted as none, and a Sales Invoice other than the one booked is accepted only once every Payment Entry booked for the order is allocated to it. A Sales Order's or Sales Invoice's totals are recorded too, and later reconciliation compares with them; the order names the accepted ones as its Sales Order and Sales Invoice, so later payments and deliveries are booked against them. Prints, per document, the name and totals accepted, or none. Refused as a conflict, writing nothing, without an `[orders]` section, for an order without an open divergence, outside order mode `on`, when more than one live document stands for one, none stands for a Sales Order, Sales Invoice or Payment Entry, or a Payment Entry is not allocated to the accepted Sales Invoice, or when the documents would still diverge as accepted, such as an amendment left a draft. Fails without accepting anything when ERPNext cannot be read |
| `refund-booking on` or `refund-booking off` | switches [refund booking](#refund-booking) on from now, or off. `on` reads the refund items from ERPNext first and is refused as a conflict without an `[orders]` section, outside order mode `on`, or when `orders.shipping_item` or `orders.adjustment_item` is unset, missing in ERPNext or unusable; it fails without a change when ERPNext cannot be read or does not answer within 60 seconds. `off` lists the events of waiting refunds it recorded as `manual`. Setting the state it already has changes nothing and says so |
| `order-mode off`, `order-mode dry-run` or `order-mode on [--cutover <time>]` | sets the order mode. The first `on` records the cutover, the `--cutover` time or else now, as the start of the first ownership period, and deletes what the dry run recorded, so orders are read again from the cutover. `off` ends the period. A later `on` after `off` starts a new period at the `--cutover` time, which may not be earlier than the current cutover, or without it extends the last period over the time orders were off; orders already read keep their classification. The command shows the latest cutover; if the answer shows another cutover than the one given, as a connector older than the CLI gives, the command fails. The time is ISO 8601 with a UTC offset, such as `2026-12-01T09:30:00+02:00`, and may not be in the future. Refused as conflicts: a time while orders are on, or with `off` or `dry-run`; `dry-run` after the cutover; `dry-run` or `on` without an `[orders]` section. The audit log records a given time |

Each command that changes something records the operator's name in the connector's audit log, and one that changes an order also writes it to the order's record.

`push`, `rerun` and `order-rerun` wait up to two minutes for the pass they ask for. If it does not end in time, the command says so and exits 0: the request was accepted and the connector still runs the pass, so check `record`, `problems show` or `order` later. If the pass ended early, the command says the push may not have happened, or that the problem may not have been rechecked, and points to the connector's log and `status`.

If a running pass holds the connector for more than 90 seconds before a command can start, every command that changes the connector except `dry-run` fails with a 503 and changes nothing; run it again.

### Other commands

- `serve` runs the connector service; the container image runs it. It takes its environment from the configuration and refuses `--env` and `--json`.
- `create-fields` creates the custom fields in ERPNext; see [Installation](install.md#custom-fields). It talks to ERPNext, not to a connector, and takes no `--env` or `--json`.

## Metrics

`GET /metrics` answers in the Prometheus text format and takes only the metrics token as a bearer token. Every metric is a gauge.

| Metric | Value |
|---|---|
| `connector_info` | always 1; its `environment` label names the connector's environment |
| `connector_last_pass_timestamp_seconds` | the start of the last completed pass, in Unix time; 0 before the first |
| `connector_last_pass_full` | 1 if the last completed pass was a full pass, else 0 |
| `connector_last_full_pass_timestamp_seconds` | the start of the last completed full pass, in Unix time; 0 before the first |
| `connector_pass_stale` | 1 if no pass completed in the last 5 minutes, counted from start before the first pass, else 0 |
| `connector_push_lag_seconds` | the age of the oldest value waiting to be pushed to Shopify; 0 if none waits |
| `connector_open_problems` | open problems and notices, by their `kind` label; every kind is present |
| `connector_unsent_emails` | open problems whose email is due and not confirmed sent. With email off no email is ever sent, so it stays above 0 while any problem is open |
| `connector_dry_run` | 1 if the connector pushes nothing to Shopify, else 0 |
| `connector_last_backup_timestamp_seconds` | when the newest store backup was taken, in Unix time; 0 if there is none |

A pass counts as completed only once a full pass has succeeded since start, so `connector_pass_stale` also turns 1 while full passes keep failing. Order mode has no metric; `status` shows it.

Worth alerting on in production: `connector_pass_stale` at 1; `connector_push_lag_seconds` above `worker.push_stale_after_minutes`; `connector_unsent_emails` above 0 for more than a few hours; `connector_dry_run` at 1 after going live; `connector_last_backup_timestamp_seconds` more than two days old; and `connector_open_problems{kind="order_event_halted"}` above 0.

## Logs

The connector logs to standard error. Each API request is logged with the client address, the operator's name, the method, the path and the status, never headers or the query string. Behind Caddy the client address is Caddy's; Caddy's own access log has the real one. Passes that end early, failed bookings and failed backups are logged as warnings.

## Backups

Once a day, between passes, the connector copies the store with SQLite's online backup into `backups/` beside it, as `connector-<UTC time>.sqlite3`, and keeps the newest seven. Each copy is complete and consistent, so a backup of the volume always holds a usable store even if it catches the live file mid-write. A failed backup is logged and retried an hour later. `connector_last_backup_timestamp_seconds` is the time of the newest copy.

Copy the backups off the host with whatever backs up the Docker volume.

To restore a backup:

1. Stop the connector: `docker compose stop connector`.
2. In the store volume, replace `connector.sqlite3` with the backup copy, and delete `connector.sqlite3-wal` and `connector.sqlite3-shm` if they exist: they belong to the replaced file, and a daily backup is a single file with no `-wal` of its own. Keep the owner uid 10001.
3. Start the connector.

The restored store has forgotten what happened after the backup. Its first full pass recomputes every variant, and order intake reads again the orders changed since. Documents the connector booked in ERPNext meanwhile are found by their `connector_key` and not booked again. Operator commands since the backup are lost and must be repeated: dry-run, order mode and refund booking changes, accepted SKU changes, skipped events and accepted documents. Repeat an `order-mode on` that set a cutover as `order-mode on --cutover <that cutover>`, with the time recorded when going live: a plain `on` on a store that has no cutover yet sets it at the moment it runs, and the orders created since the original cutover would become pre-cutover, with their payments and fulfillments no longer booked.

An `order-mode off` ends its period at the moment it runs, so a copy made before an `off` cannot be brought back to the same ownership periods with the CLI, whether or not an `on` followed it: an `off` repeated now ends the period now, and the orders created between the original `off` and now become the connector's, although the other system handled them. The connector books or reports them once orders are on again. It reports those whose Sales Order from the other system carries their `shopify_order_id` and books the others a second time. Prefer a copy made after the last order-mode change, and record every cutover and every `off` time when they happen, as [Going live](go-live.md#cutover) describes. No CLI command shows past order-mode changes; the replaced store's `audit_log` table, if it can still be read, holds each with its time.

## Credential rotation

Secrets are read only at start, so each change needs a restart: `docker compose restart connector` after replacing a file's content, or `docker compose up -d` after changing the Compose file.

- **ERPNext API key and secret:** generate new keys for the connector's user in ERPNext, which replaces the secret, write the key and the new secret to `erpnext_api_key` and `erpnext_api_secret`, and restart. The connector fails its passes between the two steps.
- **Shopify access token or client secret:** write the new value to `shopify_access_token` or `shopify_client_secret` and restart. With client credentials the connector fetches access tokens itself.
- **Switching to client credentials:** put `shopify_client_id` and `shopify_client_secret` in the secrets directory and in the Compose file's secrets, in both places, remove `shopify_access_token` from both, and run `docker compose up -d`. The start-up location check confirms that Shopify accepts the credentials; refused credentials stop the connector with a configuration error.
- **An operator's token:** write a new token to `operator_token_<name>` and restart; give the operator the new token for their token file.
- **The metrics token:** write it to `metrics_token`, restart, and update the scraper.
- **Adding an operator:** add the name to `operators`, create `operator_token_<name>`, list it under the connector service's `secrets` and in the top-level `secrets` block of the Compose file, and run `docker compose up -d`. Removing one is the reverse.

## Retention

| What | Kept |
|---|---|
| Push history | 90 days |
| Raw Shopify order payloads and ERPNext's refusal messages, which hold personal data | 90 days |
| Bindings, decision records, the audit log, problems, the order ledger and each order's record | for good |
| Store backups | the newest seven daily copies |

Old rows are purged on full passes. The store overwrites deleted data, so purged personal data does not linger in the file or in later backups. The order ledger and records hold identifiers and amounts, not names or addresses.
