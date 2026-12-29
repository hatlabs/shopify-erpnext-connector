# Going live

A freshly installed connector writes nothing: a new store starts in dry-run, and order booking starts off. This page takes it from there to pushing stock and booking orders, and back again if needed. It assumes [installation](install.md) is done and the connector is running.

Commands below are the [operator CLI](operations.md#operator-cli). A command that changes production needs `--env production` on the command line.

## Inventory

### Dry-run

In **dry-run** each pass computes every value it would push and records it, but writes nothing to Shopify. With [Work Orders](#work-orders) switched on, it also makes no Work Orders and books no Manufacture entries. Nothing else changes: orders are booked as the order mode says, and problems are recorded and emailed as usual, except that pushes are not checked for staleness.

1. Wait for the first full pass. `status` shows `Last full pass` once one has completed; until then passes only poll ERPNext.
2. Run `bindings` and fix what it lists. An **unbound** variant has no SKU, or no Item with its SKU as item code, or only Items whose codes differ from it in case or spacing. An **ambiguous** variant shares its SKU with another variant, or its Item is a template, disabled or not a stock item. A variant **held** after its SKU changed stays unbound until its SKU is restored or an operator accepts the new one with `bindings accept-sku-change`. The connector leaves the Shopify quantity of every variant that is not bound as it is.
3. Run `report`. For each bound variant it shows Shopify's current available quantity, the computed value, and the Bin quantities the value comes from: actual, reserved for Sales Orders, reserved for production, planned, and the units of open Shopify orders not yet on a Sales Order. `Old` is actual less reserved, in whole units, for comparison with a sync that pushes that. For an Item marked build-to-order and for its parts, the computed value also depends on the shared pool of parts, which `report` does not show: `record` explains it, and [Build-to-order items](operations.md#build-to-order-items) says how it is computed. If every computed value is 0, check that `erpnext.warehouse` names the warehouse that holds the stock.
4. Run `problems` and read each one; [Problems and notices](operations.md#problems-and-notices) says what each kind means.

### Turning dry-run off

Turn off every other system that sets Shopify's available stock at this location first: its stock push, its inventory sync, any scheduled import. Two writers overwrite each other. Leave on whatever creates Sales Orders for Shopify orders until order booking takes over (below): inventory sync subtracts an open Shopify order's units from sellable stock only until a Sales Order reserves them.

Then:

```sh
shopify-erpnext-connector --env production dry-run off
```

The change takes effect from the next pass, which is a full pass: it recomputes every bound variant and pushes each value that differs from Shopify's. Watch `status` until `Push lag` is back near 0, and `problems` for `stale_push`.

The connector sets each value with compare-and-set against the level it just read, so a sale made between its read and its write is not overwritten: the push fails as stale and is recomputed. A value that would raise a level that fell below what the connector last pushed waits up to 60 seconds, since the drop may be a sale Shopify's order search does not show yet; after that it is pushed, so a hand edit in Shopify is still overwritten.

To stop pushing at any time, run `dry-run on`. It takes effect from the next pass, even while a pass is running. It also stops automatic Work Orders and the Manufacture entries of shipped units: while it is on, a shipment short of finished stock waits.

## Orders

Order booking needs the `[orders]` section in the configuration; with it, the connector checks at start that ERPNext and Shopify hold what booking needs ([Reference](reference.md#start-up)). Orders start off. The **order mode** is `off`, `dry-run` or `on`, set with `order-mode`.

### Which orders the connector books

When the connector first reads an order it classifies it, and the classification stays:

- **Connector-owned:** created inside an ownership period (below). The connector books its placement, payments and fulfillments, and records its edits, refunds and cancellations as manual events, which raise no problem; correct them in ERPNext by hand. While [refund booking](operations.md#refund-booking) is on, those it can follow are booked instead, as credit notes and refund Payment Entries. Once they leave Shopify nothing to fulfil on the order, the connector closes its Sales Order.
- **Pre-cutover:** created outside every ownership period, before the first cutover or while orders were off. The connector books nothing for it. Its fulfillments, edits, refunds and cancellations that happen inside an ownership period are recorded as manual events, which raise no problem; the rest are skipped. Its Delivery Notes are made by hand.
- **ERPNext-first:** see [ERPNext-first orders](#erpnext-first-orders).

An **ownership period** runs from a cutover until orders are turned off. The connector owns the orders created inside any of its periods. Its first cutover is set by the first `order-mode on`.

### Order dry-run

`order-mode dry-run` makes each pass read Shopify's changed orders from that moment into the event ledger and record what it would book, writing nothing to ERPNext. It opens no problem for an event it could not book and emails no notices; `order-report` and `order` show what it found. Order dry-run is possible only before the first cutover.

Run it while whatever books orders now keeps doing so, and check `order-report` until it shows no differing orders. It compares each placement the connector would book with Shopify's totals: the grand total with Shopify's total when the order was created, and the tax only while the order has no later edit or refund, since Shopify's tax total follows edits. It also counts orders whose placement would be blocked, such as one with an unbound SKU; `order <order>` shows why.

### Cutover

If another system books Shopify orders in ERPNext now:

1. Turn off its order booking (orders, invoices, payments and delivery notes) and note that moment: it is the cutover.
2. Wait for that system's work in flight to finish, then book by hand the orders created before the cutover that have no Sales Order.
3. Run `order-mode on --cutover <the noted moment> --env production`. The time is ISO 8601 with a UTC offset, such as `2026-12-01T09:30:00+02:00`, and may not be in the future.

Orders created from the cutover on, including those created while step 2 ran, are the connector's; older ones stay with what the previous system or the operator made. If the previous system still booked an order after the cutover and filled its `shopify_order_id`, the connector does not book it twice: before its first write it checks for another Sales Order of the same Shopify order and reports the order instead.

Without a previous system, run `order-mode on --env production` after an optional dry run: the moment it runs is the cutover. Orders created before it are still left to the operator, so book by hand those still open without a Sales Order.

Either way, record the cutover that `order-mode on` prints on its `Cutover:` line somewhere outside the connector's store: restoring a copy of the store made before it needs that time, as [Backups](operations.md#backups) describes. `status` does not show it.

The first `on` deletes what the dry run recorded, so orders are read again from the cutover. A new order waits `orders.settle_seconds` (120 by default) after its creation before its first write.

### Refund booking

Once order mode is `on` and `orders.shipping_item` and `orders.adjustment_item` name usable items, run `refund-booking on --env production`. From that moment the connector books the refunds, cancellations and edits of connector-owned orders that it can follow, as [Refund booking](operations.md#refund-booking) lists; those that happened before the switch stay `manual`. Check the first ones with `order <order>`: the record shows `credited` with each credit note and `refunded` with each refund Payment Entry, or `units added` and `billed` for an edit that adds units. A credit note whose totals differ from Shopify's stays a draft and fails its event. Reconciliation compares an order's invoices, payments and Sales Order quantities with Shopify, opening `order_diverged` if they differ, only for the orders it re-reads (see [After going live](#after-going-live)) and never for an order whose documents were accepted with `order-accept`; an order created more than seven days before its refund, with its Sales Order Completed, is usually not among them, so check the first such credit notes in ERPNext.

`refund-booking off --env production` hands them back to the operator from that moment. It records as `manual` the open events of refunds still waiting to be booked, and each edit adding units that waits or failed with the order's open edits, refunds and cancellations after it, and lists them; other events keep their status, and credit notes and Payment Entries already booked stay. A refund that failed after submitting some of its credit notes has those notes in ERPNext but not on the order's record: find them by `connector_key`, as [Refund booking](operations.md#refund-booking) describes, before booking the rest by hand.

### Work Orders

Buildable stock and automatic Work Orders apply only to Items marked build-to-order. Before marking any, the site needs the `build_to_order` field on Item and `connector_key` on Work Order and Stock Entry, which [`create-fields`](install.md#custom-fields) creates. For Work Orders the connector's ERPNext user needs [Manufacturing User](install.md#api-user-and-roles), and the Company its [Default Operating Cost Account](install.md#records-the-configuration-names).

1. Read the Shopify inventory policy of each variant whose Item you will mark. Once marked, its available quantity counts what its parts allow as well as finished stock, so decide whether it should stop selling at zero. The connector never changes the policy.
2. Tick Build to order on the Items in ERPNext. The next full pass, within the hour or at once with `rerun <kind:subject>` given the key of any open problem, reads their BOMs. Check `problems` for `build_to_order_unusable`, and `record <variant>` for each marked variant and for the parts sold on their own: a marked variant's decision names the limiting part, its pool and the buildable count, a part's decision shows what is left of its pool, and with dry-run off the pushed quantity equals the computed one. While Work Orders are off, marking an Item changes quantities only.
3. Run `work-orders preview --env production`. It lists the Work Orders the switch would make now, whichever system booked the Sales Order and however old it is, so close in ERPNext the old Sales Orders it lists that are in fact done.
4. Run `work-orders on --env production`, once order mode is `on`. It checks that the user may create and submit Work Orders and Stock Entries and that the Company has a Default Operating Cost Account, and is refused, naming what is missing, if not. `status` shows from when Work Orders are on. From the next pass, every open Sales Order line of a Shopify order for a marked Item that finished stock and open Work Orders do not cover gets a submitted Work Order for the shortfall, as [Automatic Work Orders](operations.md#automatic-work-orders) describes. Shipments already waiting for stock book their builds from the connector's own Work Orders at their next try.
5. Check the first orders with `order <order>`: the record shows `work order created` with the Work Order's name, and no `work_order_failed` problem stays open.
6. Check the first shipment that finished stock did not cover: the record shows `build booked` with the Stock Entry's name, then `delivered`. Compare that entry in ERPNext with one made by hand from a Work Order: its parts, its cost rows and their account, and the finished unit's value.

`work-orders off --env production` switches them off again. The Work Orders and Manufacture entries already made stay, and so do drafts of entries ERPNext refused, each of which holds its Work Order's units until it is submitted or deleted in ERPNext. From then on a shipment short of stock waits until its build is booked in ERPNext.

While Work Orders are on:

- When a shipment needs units that finished stock does not hold, the connector books their Manufacture entry against its own Work Order and then the Delivery Note, as [Stock shortfalls and Work Orders](operations.md#stock-shortfalls-and-work-orders) describes. Nobody needs to book it, and nothing is booked before Shopify ships. A Manufacture entry submitted in ERPNext before the shipment puts the unit in stock, and the shipment then takes it from there.
- The connector books the parts ERPNext lists for the Work Order. For a unit built with a substitute part, book the Manufacture entry yourself before it ships: the connector cannot tell, and books the listed part if ERPNext has it in stock.
- Build the connector's Work Orders rather than making new ones for orders of marked Items. ERPNext refuses a Work Order naming a Sales Order once the order's submitted Work Orders of the Item reach its ordered quantity. A Work Order made without a Sales Order builds to stock, and its planned output covers the next order of the Item.
- A submitted Work Order made by hand that names the Sales Order covers that order's lines of the Item, in line order, up to what it will still produce; the connector makes Work Orders only for the rest. A draft covers nothing: submit it before the next pass, or the connector makes its own. The connector never books the Manufacture entry of a hand-made Work Order: a shipment that needs it waits until the entry is booked in ERPNext, and is emailed after `orders.shortfall_email_delay_hours`. ERPNext then refuses the draft at submit if it and the order's submitted Work Orders together pass the order's quantity; otherwise, as when finished stock covers part of the order, both are built and the extra units go to stock.
- The connector never cancels a Work Order. The Work Orders of a cancelled or closed order stay; built, their output goes to stock and serves the next order of the Item. Cancel one in ERPNext by hand if it should not be built.
- ERPNext refuses to cancel a Sales Order while any of its Work Orders is not cancelled. The connector closes the Sales Order of an order cancelled in Shopify itself and never cancels a Sales Order. To cancel the Sales Order of an order still open in Shopify, as to amend it, run `work-orders off --env production` first, then cancel its Work Orders and the Sales Order, and switch Work Orders on again: otherwise the next pass makes a new Work Order for its open lines as soon as the old one is cancelled. `work-orders off` closes the open `work_order_failed` problems, and `on` again lets a connector stopped by a key error make Work Orders, so if a `work_order_failed` problem says the connector stopped, first fix what it names, as [Automatic Work Orders](operations.md#automatic-work-orders) describes.
- A Work Order is made even when its parts are short. For a variant that stops selling at zero, the Item's `oversell` problem shows the shortage; a variant Shopify keeps selling gets none, so check its parts' stock in ERPNext. When the Work Orders of several such Items draw on one short part, each of them has an `oversell` problem for it.

### Rollback

To hand orders back to another system, run `order-mode off --env production` and turn that system's booking back on. `off` ends the ownership period at the moment it runs; record that moment, the clock time when you ran it, outside the connector's store. The `Cutover:` line `off` prints is the start of the period, not its end. The documents the connector booked stay, and the later events of its orders are applied once orders are on again. Changes made inside a period to older orders are still recorded as manual, even when the connector reads them only after the rollback. Orders created while orders are off, and orders the connector does not own, are left to the other system. Payments and fulfillments of the connector's own orders made while orders are off are booked by the connector once orders are on again. If orders will be turned on again, leave them to the connector and do not book them by hand or in the other system: the connector finds a payment only by its own `connector_key`, so a payment booked otherwise is booked twice. If the rollback is permanent, book them by hand or in the other system, and never turn orders on again. A Delivery Note made by hand for such a fulfillment is taken as its booking only if it is submitted and carries in `shopify_fulfillment_id` the fulfillment's numeric ID, the last part of its Shopify GID.

To take orders over again:

- After the other system booked orders: repeat steps 1 and 2 of the cutover and run `order-mode on --cutover <the new moment>`, and record that moment. This starts a new period, which may not start before the current cutover.
- If the other system stayed off: `order-mode on` without `--cutover` extends the last period over the time orders were off, so the connector also owns the orders created then.

### ERPNext-first orders

An order whose Sales Order was made in ERPNext before the Shopify order, such as a quote the buyer then pays in Shopify, is marked by a tag on the Shopify order: `orders.erpnext_first_tag_prefix` followed by the Sales Order's name, such as `erpnext:SAL-ORD-2026-00012`. The connector books nothing for such an order. It checks that the tag names one Sales Order that carries this Shopify order's ID in `shopify_order_id`, and reports an `erpnext_first_order` problem if not. A connector-owned order tagged before any of its events was booked becomes ERPNext-first; one that later loses its tag stays ERPNext-first.

### After going live

- Booking failures are problems: `order_event_failed` and `order_delivery_failed` retry on their own once the cause is fixed, and `order-rerun` retries at once. An `order_event_halted` order waits for an operator. [Operations](operations.md#problems-and-notices) says what to do for each.
- Every hour, with orders on, reconciliation re-reads from Shopify every order of the last seven days and every older one with an event still to book, an open problem or a Sales Order not yet completed or closed, at most 50 a pass, those read longest ago first. It books what Shopify did not signal, and checks that every document the connector booked is still in ERPNext, submitted and with the totals booked; for an order with a booked refund, edit or cancellation, also that its invoices, payments and Sales Order quantities agree with Shopify. A difference is an `order_diverged` problem; a deliberate correction is accepted with `order-accept`.
- Correct an invoice with a credit note and a new invoice rather than by cancelling it: that leaves the booked documents as they were.
