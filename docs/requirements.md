# Requirements

What the connector must do, across all phases, and how much of it is built. Requirements are numbered R1–R40 (R27 was removed) and keep their numbers when they move between phases. Each phase's implementation plan is a GitHub issue that traces back to these numbers: inventory sync is [issue 11](https://github.com/hatlabs/shopify-erpnext-connector/issues/11), order booking [issue 43](https://github.com/hatlabs/shopify-erpnext-connector/issues/43). [Status](#status) says what is built.

## Problem frame

The connector replaces frappe ecommerce-integrations, which creates the Sales Order, Sales Invoice and Payment Entry at checkout and nothing after: order edits, refunds and cancellations are fixed by hand, and its inventory push depends on binding rows that drift from the Shopify catalogue. Nothing computes what can be built from component stock, so availability of built-to-order products is managed by toggling backorder by hand, and Work Orders are created by hand. Customer invoices come from Shopify's Order Printer Pro, so each sale has two invoice numbers.

The connector makes ERPNext the system of record for everything after checkout. Shopify remains storefront, checkout and payment; logic and documents move out of Shopify, not into it.

## Architecture

Solid arrows are built; dashed arrows are planned. The connector polls both systems: nothing calls into it except the operator CLI and the metrics scraper.

```mermaid
flowchart TB
  Shopify["Shopify (storefront, checkout, payment, notifications)"]
  Connector["Connector (external service)"]
  ERPNext["ERPNext (system of record)"]
  Customer["Customer"]
  Operator["Operator (email, CLI)"]
  Shopify -- "variants, orders, payments, fulfillments (polled)" --> Connector
  Shopify -. "edits, refunds, cancellations to apply; new products" .-> Connector
  Connector -- "Customers, Sales Orders, invoices, credit notes, payments, Delivery Notes, Work Orders, Manufacture entries" --> ERPNext
  Connector -. "items" .-> ERPNext
  ERPNext -- "stock (Bins, polled)" --> Connector
  Connector -- "sellable quantities" --> Shopify
  Connector -. "product data, fulfillment" .-> Shopify
  Shopify -. "order confirmation with documents link" .-> Customer
  Customer -. "opens link" .-> Connector
  Connector -- "problems and notices, through ERPNext" --> Operator
```

## Phases

Delivery is in shippable phases, basic sync before new capabilities: the sync that ecommerce-integrations does, or should do, comes first; buildable stock and automatic Work Orders are new capabilities and come after.

| Phase | Scope | Requirements |
|---|---|---|
| A, inventory sync (built) | SKU binding, finished stock not reserved for other orders, oversell flags; base: staging, email, CLI, deployment | R11; R12 limited to finished stock not reserved for other orders; R13 on each poll pass, not on an event trigger; R14 per variant (one email per oversold variant, not per order); R19; R20 per variant; R21, R23; R26 inventory commands; R32 operator and metrics tokens, and the audit of CLI changes; R33, R35; R39 (quantities); R40 identifiers, decisions and store backup; the first R22 step |
| B, orders: steps B1 and B2 built | B1: Sales Orders, invoices, payments, customers, VAT ID and Delivery Notes, with edits, refunds and cancellations recorded for manual handling, without email; the Sales Order closed once they leave nothing to fulfil. B2 ([issue 38](https://github.com/hatlabs/shopify-erpnext-connector/issues/38), [issue 42](https://github.com/hatlabs/shopify-erpnext-connector/issues/42)): with the refund booking switch on, refunds, cancellations and edits applied automatically, except those R2 leaves manual | R1–R4, R17; R20 per order; R24 (without the Work Order part), R25; R26 order record and re-run; R32 CLI changes in the per-order record; R36–R38; R39 (orders); R40 raw payloads and their 90-day purge; the second R22 step |
| C, items | ERPNext-owned product fields written to Shopify | R8, R9 |
| D, buildable stock and Work Orders (built) | For Items marked build-to-order: availability from the parts of all levels of the default BOM, shared between Items, and automatic Work Orders behind their own switch, with the Manufacture entries of shipped units | the rest of R12, R16, the Work Order part of R24, the Manufacture entries of R17 |
| E, customer documents | Documents page; Order Printer Pro retired | R5–R7; R26 link revocation; R28–R31, R34; R32 Shopify webhook signatures (an order webhook that only wakes the order poll) |
| Later | | R10 and its R26 sync trigger; R13 event trigger; R14 email per order; R15, R18 |

Until phase C no item sync runs: ERPNext-owned fields are copied to Shopify by hand. Until phase E, customers receive Order Printer Pro invoices while ERPNext holds its own invoices.

## Status

Built means the code does what the requirement says; partly built says what is missing and which phase or issue would build it.

| Req | Status |
|---|---|
| R1 | Built. Discounts are folded into net item rates. An order is not booked, and is flagged, when a line has an unbound SKU, is a custom item or an Item that is not an enabled sales item, when it sells a gift card or carries a tip or duty, when it carries tax to a destination outside the EU, or when its amounts are in more than one currency. |
| R2 | Partly built, behind the refund booking switch: each refund, a cancellation's included, becomes a credit note against each invoice of the order it returns units from, the newest invoice first for a line billed on several, together totalling the cash paid back or, with no money moved, what its agreements return; each successful refund payment becomes a Pay Payment Entry allocated to them. An edit that only removes units from an unpaid order becomes credit notes that lower the invoices' outstanding. Invoices are never cancelled. The Sales Order is not changed by a removal: the removed units stay on it, recorded on the order's record, until the close (R24). An edit that adds product units, as a new line or a raised quantity, adds them to the Sales Order and bills them with a new Sales Invoice at the edit's amounts and tax, which the order's later payments settle oldest invoice first; the added units are delivered as the order's own are. Edits that add a custom item, edits that remove units from a paid order, refunds still waiting for Shopify 48 hours after they are recorded, and everything while the switch is off, are recorded as manual and raise no problem. No phase plans the cases left manual. |
| R3 | Built. A failed, errored or voided payment is recorded as applied, books nothing and raises no notice: it is between the buyer and Shopify. |
| R4 | Built. A customer is matched by `shopify_customer_id`; an order without a Shopify customer is booked for a configured default Customer. |
| R5–R7 | Not built (phase E). |
| R8, R9 | Not built (phase C). |
| R10 | Not built (later). |
| R11 | Partly built. Variants of active or unlisted products with inventory tracking are bound by SKU; unbound, ambiguous and changed SKUs are reported. A sold-online Item without a variant is not reported, since the sold-online flag comes with phase C (R8). |
| R12 | Built. Sellable is `actual − reserved − reserved_for_production` less Shopify orders that ERPNext has not mirrored yet, floored at 0. An Item marked `build_to_order` adds what the stock parts of its active default BOM's explosion table allow, against one pool shared with the other build-to-order Items and with parts sold on their own; its own term counts its open demand in place of `reserved` and adds its planned output. See [Build-to-order items](operations.md#build-to-order-items). |
| R13 | Partly built: Bins are polled every pass (5 s by default) and every value is recomputed on an hourly full pass, rather than on an event trigger (later). A Bin change of a build-to-order Item or of one of the parts in their pool recomputes all of them, and so does a change in their unmirrored Shopify units: while there are build-to-order Items the open orders are read about once a minute, so the others follow a Shopify order within about a minute. Parts lists are re-read on the full pass, so a BOM change shows within the hour. The inventory policy is never changed. |
| R14 | Partly built: an oversell is emailed per variant, not per order (later). A variant whose inventory policy keeps selling at zero is not flagged, since it takes backorders by design. A build-to-order Item's oversell counts the demand that finished stock, the planned output its parts back and the parts left cannot cover; a part's own listing counts only its own orders. |
| R15 | Not built (later). |
| R16 | Built, behind the Work Orders switch: each open Sales Order line of an Item marked build-to-order with a parts list the connector can use gets a submitted Work Order for its share of the Item's shortfall, the newest Sales Order first, less what the line's open Work Orders will produce and within ERPNext's cap per Sales Order, with multi-level BOM, so sub-assemblies get no Work Orders of their own. A refused Work Order is a problem and is retried. |
| R17 | Built. While Work Orders are on, a Delivery Note short of finished stock has the missing units booked as Manufacture entries from the connector's own open Work Orders, those of the shipped line first, then the Sales Order's others, then output no other order needs, and is submitted in the same pass. ERPNext makes each entry, and it carries a key of the fulfillment and the Work Order, so no build is booked twice. An entry ERPNext refuses stays a draft, named in the problem, and is submitted at a later try with any correction made to it, unless a cancelled entry of the same Item has been replaced outside the connector: the draft can then be left to be submitted in ERPNext. Hand-made Work Orders are never booked, an entry stays when its shipment is cancelled, and one that was cancelled is not booked again for the shipment. A Delivery Note still short is retried and emailed as R19's exception says. When a fulfillment is cancelled in Shopify, the connector cancels the Delivery Note it made for it, so a replacement fulfillment gets its own; a Delivery Note made by hand is left. |
| R18 | Not built (later). |
| R19 | Partly built: each email says what the connector is and which environment found the problem, names the order or item with the identifiers the connector holds for it (Shopify order name and ID, the event key and fulfillment ID, the ERPNext documents and warehouse involved, and the Sales Order, Sales Invoice, Payment Entry, Delivery Note or Stock Entry a halted event stopped on), what went wrong, how it resolves and the CLI commands, and links the operations page, which describes every problem kind. How it resolves states the ERPNext or Shopify state that lets the connector go on, what it then does by itself, the commands it accepts and what would make things worse, never steps to do by hand. ERPNext's own refusal texts are not in emails, since they can name customers: the reason names the refused document and Frappe's exception type. Emails carry no documents links, which come with phase E. An email is tried 3 times, an hour apart. Notices (a missing VAT ID) close once emailed. Edits, refunds, cancellations and changes to pre-cutover orders raise no problem: the operator would not act on such emails, and step B2 books them instead. A fulfillment cancelled after its Delivery Note raises none either: the connector cancels its own Delivery Note and leaves one made by hand; only a cancel ERPNext refuses is a problem. A Delivery Note short of stock is emailed only once it has lasted the configured delay; while Work Orders are on, only when the remaining output of open hand-made Work Orders on its own Sales Order, or not needed by their own order lines, covers all the units still missing. One with units not covered, or held up by a Manufacture entry that was refused, blocked by another draft or cancelled, is emailed at once, naming the entry, its Work Order, ERPNext's error type and the short part if ERPNext named one. |
| R20 | Built: a record per variant (sellable explanation and push history) and per order. |
| R21 | Built in the connector: each environment pins its environment name, Shopify shop, location and ERPNext URL, and reads its own credentials. Disabling a restored staging ERPNext's integrations is a procedure outside the connector. |
| R22 | Built. Order events for pre-cutover orders that change the order are recorded as manual, without email; their captures, and events from before the cutover, are skipped. |
| R23 | Built. |
| R24 | Built: once Shopify has nothing left to fulfil on a connector-owned order after a cancellation, edit or refund, the connector closes its Sales Order, and a fulfillment booked or cancelled after the close reopens it for the Delivery Note and closes it again once nothing is left to fulfil. With refund booking on, a cancellation makes no document and its refund is booked as a credit note and refund payment (R2); otherwise the cancellation is recorded as manual, without email. Closing leaves the order's Work Orders in place, and the order's record lists those still open. |
| R25 | Partly built: the VAT ID goes onto a new Customer (or one with none), the Sales Order and the Sales Invoice, and a zero-VAT EU order without a valid one is flagged. Validation is a format check, since Shopify checks VIES at checkout. The reverse-charge text on the invoice belongs to the print format (phase E). |
| R26 | Partly built: commands to list unbound and ambiguous variants, show the per-order record, and re-run an order or a problem, among others. Skip and accept cover credit notes and refund payments: skipping an event of a refund before its credit note skips the whole refund, after it only that refund payment, and leaves the order's later edits, refunds and cancellations manual, and accepting keeps a credit note apart from the order's invoices and takes a payment allocated to any of them. Triggering the product sync (R10) and revoking a documents link (phase E) are not built. |
| R28–R31 | Not built (phase E). |
| R32 | Partly built: the CLI takes operator tokens and the metrics endpoint its own token; every change made through the CLI is audited, and in the per-order record when it concerns an order. No endpoint is unauthenticated, as there is no documents page yet. Shopify webhook signatures are phase E; ERPNext event signatures have no phase, since no ERPNext events are received. |
| R33 | Built. |
| R34 | Not built (phase E). |
| R35 | Built. |
| R36 | Partly built: events are read by polling and each produces its documents at most once. An order's placement applies first, then each stream (accounting, fulfillment) in order of occurrence. An event read after a later event of its stream was applied is applied anyway, and the inversion is not recorded. Sales and captures proceed past a refund that waits for its payments or whose credit note failed; the order's other events wait behind it. Behind an edit adding units that waits or failed, sales and captures wait too, and so do fulfillments shipping its units. |
| R37 | Built for what is booked: a draft whose ERPNext totals differ from Shopify's is not submitted, and reconciliation compares the booked totals with ERPNext. On an order with a booked edit, refund or cancellation, every accounting event applied and its documents not accepted, reconciliation also compares its invoices less its credit notes with its agreements' sales, and its payments less its refund payments with Shopify's net payment, each within a cent per agreement. A credit note follows the cash, which on foreign-presentment refunds can differ by cents from the agreements' sales; that difference is accepted. Units removed by an edit or refund stay on the billed Sales Order and are recorded on the order's record, so the Sales Order is compared by its quantities: the units Shopify still shows plus those the credit notes return. An edit that adds units is compared through its own invoice and the Sales Order's quantities. |
| R38 | Built. |
| R39 | Partly built: the hourly full pass recomputes every variant and pushes what differs, lists unbound variants, and re-reads changed and recent orders to compare their documents with ERPNext. Documents of orders with an edit, a refund agreement or a cancellation recorded for manual handling or skipped are not compared, except a refund whose payments all failed; a refund payment recorded for manual handling on its own does not stop the comparison. Orders with booked edits, refunds or cancellations are also compared with Shopify (R37). |
| R40 | Built: raw order payloads and push history are deleted after 90 days, and the store is backed up daily, with the time of the last backup as a metric. |

## Requirements

**Orders and payments**
- R1. Every Shopify order placed after the order cutover (R22) becomes a submitted ERPNext Sales Order for its Customer, with line items, prices, discounts, shipping charge and destination-country VAT.
- R2. Order edits (added, removed or changed lines), cancellations (R24) and refunds in Shopify are applied to ERPNext automatically, so that the Sales Order matches Shopify. Accounting is additive: removed or refunded lines become a return Sales Invoice, added lines a new Sales Invoice, offset by a credit-note Journal Entry, with a Payment Entry for the remaining refund or receipt. An invoice already issued to the customer is never cancelled. Where ERPNext refuses to change the Sales Order (a removed line with a started Work Order, or one already delivered), the accounting documents are still created, and the order is flagged (R19) with the difference recorded (R20).
- R3. The order's first Sales Invoice is created together with the Sales Order, since Shopify orders are paid at checkout. Payments captured in Shopify become Payment Entries against it.
- R24. Once a cancellation, edit or refund leaves Shopify nothing to fulfil on an order, its Sales Order is closed (it is not cancelled, since a submitted invoice links to it), which releases its stock reservation and triggers an availability recompute (R13). A fulfillment recorded after the close reopens the Sales Order for its Delivery Note, and the Sales Order is closed again. The refunded amount becomes a credit note and refund Payment Entry under R2; a cancellation with no or partial refund produces a credit note only for what was refunded, and later refunds add their own. The order's Work Orders are never cancelled, since one not started may already be an assembled unit not yet booked: they are left in place and their output goes into stock for the next order, with no notification, since no product is fully custom. The order's record lists those still open.
- R4. Each Shopify customer maps to one ERPNext Customer with billing and shipping addresses; a returning customer's later orders use the same Customer.
- R25. An EU B2B buyer's VAT ID is carried into ERPNext: onto the Customer and onto the order's Sales Order and invoices, so the invoice shows the buyer's VAT ID and the reverse-charge basis for zero VAT. The source is the VAT ID Shopify checkout collects (`customer.taxSettings.taxId`, Admin API 2026-07 and later). A zero-VAT EU order without a VAT ID, or with one that fails validation, is flagged (R19).

**Customer documents**
- R5. ERPNext is the source of every customer-facing business document for Shopify orders. Customers see Sales Invoices, labelled "Invoice" (the first one and those for added lines), and return Sales Invoices, labelled "Credit note", with credited amounts shown as negative. Journal Entries and Payment Entries are never shown. Order Printer Pro is retired when the documents page ships (phase E).
- R6. Shopify's order confirmation contains a link to a page listing the order's documents. The link is stable from the moment of checkout, works when opened before the invoice exists (the page says the invoice is being prepared), cannot be guessed, and is reachable from the internet without exposing ERPNext. The page only reads state: document generation is driven by events, never by opening the page, and repeated invalid-link requests are rate-limited.
- R7. Notifications Shopify sends after edits and refunds carry the same link, so credit notes and supplemental invoices are reachable the same way.

**Customer documents page** (a new page; needs an approved mockup in planning)
- R28. Flow: the customer opens the link from an order, edit or refund notification; the page lists the order's documents; selecting one downloads its PDF. No login: the link is the credential. The page is in English and heads with the Shopify order number, order date and, when it applies, that the order was cancelled; it shows no name or address.
- R29. States are per document. Each ready document shows type, number, date and amount, oldest first. Each Shopify event expected to produce a customer document (the order, an edit that changes lines or prices, a refund with a non-zero amount) that the connector has received but not yet turned into a document shows as a "being prepared" row; an event that turns out to need no document drops its row. Pending rows update in place without reloading the page. Selecting a ready document shows progress while its PDF is fetched, and a failed download shows an inline retry for that row without losing the list. First visit before the invoice exists is the case where the only row is a pending invoice. A document whose generation failed is emailed to the operator (R19); its row stays "being prepared" for 24 hours, then says it is taking longer than usual, shows the support contact, and stops updating; other pending rows keep updating.
- R30. Page-level states: expired link per R34; unknown or invalid link shows a not-valid message with a support contact and reveals nothing about whether the order exists; ERPNext unreachable shows a temporarily-unavailable message asking the customer to retry later.
- R31. Presentation is templated by configuration, without code changes: stylesheet, logo, company name, store link and support contact.

**Products**
- R8. ERPNext owns generic product data: item code/SKU, item name, selling price, weight, HS code, country of origin, variant attributes, and whether the item is sold online (one flag, used by R10 and R11). The connector writes these to Shopify. The Shopify price is derived from the ERPNext selling price and the VAT rate ERPNext's tax configuration applies to that item; no rate is hardcoded, since product categories can carry different VAT rates.
- R9. Data that only concerns presentation in Shopify, or that does not fit ERPNext documents (images, descriptions, categories, collections, SEO), is edited in Shopify and never overwritten by the connector.
- R10. Later phase: products and variants can be created in either system and synced to the other. Until then, new products are created by hand on both sides and bound by R11. After creation, ERPNext owns the generic fields (R8). The sync may be triggered manually at first. Creating a Shopify product from ERPNext happens only for an Item marked as sold online, never as a side effect of saving an arbitrary Item (ecommerce-integrations creates a Shopify draft on any save of an unbound Item).
- R11. A Shopify variant is bound to the ERPNext Item whose item code equals the variant's SKU. A variant or sold-online Item without a counterpart, or a SKU matching more than one record, is reported (R19); nothing is left silently unbound. A SKU change on an already-bound variant is reported rather than silently rebinding the variant to another Item.

**Availability**
- R12. Each variant's sellable quantity in Shopify is computed from ERPNext: finished stock not reserved for other orders, plus, for an item marked build-to-order, the number of units buildable from component stock across the levels a multi-level Work Order breaks down, which stop at sub-assemblies marked not to be exploded, counting components already committed to open orders and submitted Work Orders as unavailable. Variants that share components are each computed against the whole shared pool, and a component sold on its own shows what build-to-order demand leaves of it; a sale of one reduces the others at the next recompute (R13), and orders landing before that are R14 oversells.
- R13. Sellable quantities are recomputed and pushed after every event that changes them (for example order, edit, refund, cancellation, Work Order, stock entry, receipt, Delivery Note), rather than waiting for a schedule; the periodic reconciliation (R39) is a backstop, not the main path. Whether Shopify keeps selling a variant at zero (its inventory policy, i.e. backorder) is set by hand and is outside the connector, which never changes it.
- R14. An order that arrives when its items can no longer be supplied (the window between a sale and the recompute reaching Shopify) is accepted and flagged by email (R19). Telling the customer about a delay stays with the operator; the email prompts it.
- R15. Later phase: confirmed incoming stock (open purchase orders with an expected date) counts toward availability, and the customer is told before ordering that the item is backordered and when it is expected.

**Manufacturing**
- R16. When the open order lines of an item marked build-to-order need more than its finished stock and open Work Orders cover, the connector creates and submits a Work Order for the shortfall, linked to the Sales Order and its line. The Work Order breaks the BOM down over all its levels, so sub-assemblies are built within it and get no Work Orders of their own.

**Fulfillment**
- R17. Until a fulfillment application on ERPNext exists, fulfillments made in Shopify produce a Delivery Note in ERPNext; when stock for it is missing, the units are booked as built from the connector's own open Work Orders (R16), and what these do not cover, or ERPNext refuses, is flagged (R19) instead of left "To Deliver" silently.
- R18. Later phase: the connector can write fulfillment and tracking from ERPNext to Shopify, so that a fulfillment application can later make ERPNext the origin of fulfillments.

**Operations**
- R19. Problems that need a person go out by email. Each email names the order or item, what went wrong, how it resolves, and the CLI command to inspect or re-run it, with enough context for a reader who does not know the connector; it never asks for work by hand. One email is sent per distinct open problem, immediately, and not repeated until the problem changes or is resolved. The one exception is a Delivery Note short of stock (R17) that may be a unit built but not yet booked: it is emailed only once it has lasted a configurable delay (24 hours by default), and it closes without an email if stock arrives sooner. While Work Orders are created automatically (R16), that is a shortfall only hand-made Work Orders would cover, meant for the Delivery Note's own order or not needed by their own, since the connector books its own Work Orders' output itself; one with units not covered, or with a Manufacture entry that ERPNext refused, another draft blocks or a person cancelled, is emailed at once, and so is one ERPNext refused although the units are in stock, as when they are reserved for something else. Emails carry order numbers and links, not customer names or addresses.
- R39. A periodic reconciliation backs up event delivery: it compares with ERPNext every Shopify order whose state changed since the last run, including older orders with new edits, refunds or cancellations. It recomputes and pushes all sellable quantities and lists unbound variants (R11). Every divergence it finds is emailed (R19).
- R40. The connector stores identifiers and its decisions; raw Shopify payloads are kept for 90 days and then deleted. Its store is backed up and monitored like other services.
- R20. For every order the connector keeps a readable record of what it did and why, so that a sync outcome can be understood without reading code.
- R26. The operator interface is a CLI, run by the operator or by an agent: it triggers the product sync (R10), lists unbound or ambiguous variants (R11), shows the per-order record (R20), re-runs a failed sync for an order and reports whether the problem cleared, and revokes one order's documents link. No operator web UI until usage shows what one should do.
- R36. Shopify order events are read by polling Shopify's orders. Each event (an order, edit or refund agreement, a payment transaction or fulfillment in a given state, or a cancellation) produces its ERPNext documents at most once, and an order's events are applied in Shopify's order of occurrence, whatever order and however many times they are read.
- R37. Amounts on the ERPNext Sales Order, invoices and Payment Entries equal what Shopify recorded for the order, to the cent. The one exception is a Sales Order line that ERPNext refuses to change (R2): the Sales Order keeps it and the difference is recorded, while invoices and Payment Entries still match Shopify.

**Authentication and access**
- R32. Shopify webhooks are accepted only with a valid HMAC signature; events from ERPNext only with a valid shared-secret signature; the CLI (R26) only with an operator token. No connector endpoint other than the documents page is reachable unauthenticated. Every CLI action that changes something is recorded with who ran it: in the audit log, and also in the per-order record (R20) when it concerns an order.
- R38. Text that comes from Shopify (names, addresses, notes, VAT IDs, SKUs) is validated and length-bounded before it is written to ERPNext, and escaped wherever it is shown in emails or on the documents page.
- R33. The connector acts in ERPNext as its own API user holding only the roles it needs, so every document it creates or changes is attributable to it rather than to Administrator.
- R34. A documents link is valid for a configurable period counted from the order date, 36 months by default. An expired link shows an expired message with the support contact.
- R35. Credentials reach the connector as files: secret values live in gitignored files on the host and are passed into containers as files, not as flags or environment variables.

**Rollout and constraints**
- R21. A staging ERPNext and a Shopify development store form a test environment in which the connector runs end to end before it touches production. Staging can never write to the production store or production ERPNext: data restored from production has its Shopify integration, scheduled syncs and outbound webhooks disabled before staging starts, and staging and production use disjoint credentials.
- R22. Cutover happens in two steps, and at no time do the old and new connector both push quantities, create Sales Orders or create Shopify products.
  - Inventory cutover: ecommerce-integrations' inventory push is turned off as the connector begins pushing sellable quantities (turning dry-run off makes the next pass a full push). Before that, the operator reviews a dry-run report comparing computed sellable quantities with current Shopify quantities, after a stock check of finished goods and BOM components.
  - Order cutover: its order, invoice, delivery note and item upload sync are turned off as the connector takes over orders, from a cutover time the operator sets. Orders placed before this point are finished by hand; order events the connector receives for them are not acted on, and those that change the order are recorded as needing manual handling, without email. Automatic Work Orders (R16) apply to every open Sales Order of a Shopify order from phase D on, whichever system created it.
- R23. The connector never relies on `allow_negative_stock` or on disabling `enable_stock_reservation`.

## Success criteria

- No order placed after the order cutover needs a hand-applied edit, refund or Delivery Note fix.
- Every variant of an active or unlisted Shopify product with inventory tracking is bound to exactly one ERPNext Item, and unbound ones produce an email within a day of appearing.
- A variant whose Item is marked build-to-order shows as sellable exactly when unreserved finished stock or buildable part stock exists, and goes unsellable within seconds of the last unit or part being committed (for variants whose Shopify inventory policy stops selling at zero).
- Work Orders for orders of build-to-order items appear without manual action.
- Order Printer Pro is uninstalled; customers get their invoices from ERPNext through the order-confirmation link.
- Each problem email can be acted on without opening logs.

## Scope boundaries

- Fulfillment itself (picking, packing, carriers, labels, printing) belongs to a separate fulfillment application. This connector only provides R17 and R18.
- Orders placed before the order cutover are not migrated, and the connector does not act on their order events (R22). Automatic Work Orders (R16) are the exception: from phase D on they apply to every open Sales Order of a Shopify order.
- Build-to-stock Work Orders stay manual; R16 covers order shortfalls only.
- Returns of fulfilled goods (return Delivery Notes, restocking). Refunds on fulfilled orders still produce credit notes under R2.
- VAT reporting (OSS returns, EC sales lists) is outside the connector.
- No Shopify bundles or other Shopify-side mechanisms that move logic into Shopify. The only Shopify-side addition is the notification template link (R6, R7); the other Shopify change is a removal (Order Printer Pro).
- No Frappe app or custom ERPNext image.
- One stock location; no multi-warehouse allocation.
- Sales channels other than the Shopify online store.

## Key decisions

- Rewrite rather than fork ecommerce-integrations: its code is not trusted as a basis for further development. Cleaning up its bindings and adding edit handling to it was considered and rejected on that ground.
- External service rather than a Frappe app: avoids building custom ERPNext images for every connector change.
- ERPNext is the source of all business documents, including customer invoices for Shopify orders.
- Availability is pushed after each event, not computed in Shopify; the remaining race is handled by flagging rare oversells.
- Work Orders are submitted automatically (phase D), so component reservation for production is visible to the availability computation.
- Buildable stock and automatic Work Orders apply only to Items an operator marks build-to-order, through all levels of their active default BOM; an Item with a BOM that is built to stock is not marked.
- Products can originate on either side; binding is by SKU = item code.
- Email is the primary channel for problems.
- Inventory sync and order booking cut over separately: ecommerce-integrations' inventory push can be switched off on its own while its order sync keeps running.
- Orders are read by polling Shopify, not by webhook: Shopify guarantees neither webhook delivery nor order, so a poll by `updatedAt` would be needed anyway, and polling needs no internet-facing endpoint.
- Amounts are booked from Shopify's sales ledger (`Order.agreements`) as Shopify computed them; the connector never recomputes tax. Discounts are folded into net item rates, shipping is an Actual row on a configured shipping income account, and VAT goes to the destination country's VAT account.

## Assumptions

- Shopify's order-confirmation, order-edit and refund notification templates can carry a link built from order data. Shopify's notification variables list no per-order token and no `hmac_sha256` filter; `order_status_url` links to the order status page and carries a Shopify-generated key. Candidate mechanism, unverified: the link carries that key, and the connector checks it against the order's status page URL from the Admin API, so no secret sits in the templates.
- The connector's Shopify app holds only the scopes the connector uses: `read_products`, `read_inventory`, `write_inventory` and `read_locations`, and with order booking `read_orders`, `read_customers` and `read_all_orders` (orders older than 60 days). Writing products (R8) and fulfillments (R18) would add their write scopes.

## Open questions

### Resolved for order booking

Resolved in the order-booking plan ([issue 43](https://github.com/hatlabs/shopify-erpnext-connector/issues/43)) and its observations (`docs/shopify-order-semantics.md`).

- Webhook or polling (R1, R6, R32, R36): polling Shopify's orders by `updatedAt` with an overlap, plus an hourly reconciliation. No internet-facing endpoint. Phase E may add an order webhook that only wakes the poll.
- `shopify_order_id` (R1, R22): reused. The connector fills it, `shopify_order_number`, `shopify_fulfillment_id` and `shopify_customer_id` as ecommerce-integrations does, and marks the documents it writes with its own `connector_key` field. An order is pre-cutover when it was created outside every period in which order booking was on.
- Storing, deduplicating and retrying events (R36): an event ledger keyed by source and state (an agreement by ID; a transaction or fulfillment by ID and status; a cancellation by order ID). A failed event is retried with a backoff of up to 15 minutes and holds back its stream's later events until it applies or the operator skips it; a failure where a retry could write a second document halts the order for the operator. Agreements are booked as Shopify recorded them (replay), and reconciliation compares booked totals with ERPNext as a backstop.
- VAT ID validation (R25): Shopify validates VAT IDs against VIES at checkout and charges VAT when the check fails. The connector checks the format only and does not call VIES.
- Frequency of edits, refunds and cancellations (R2, R24): low, so correctness and operator visibility matter more than throughput.
- Cancellation of fulfilled orders (R24): Shopify allows it. The connector closes the Sales Order once every fulfillment has its Delivery Note, leaving delivered lines delivered; with refund booking on, its refunds are booked as credit notes (R2), otherwise they are left to the operator, without email.
- Refunds without item lines (R2): returned shipping and amount-only refunds become rows of configured non-stock service items on the credit note (`shipping_item`, `adjustment_item`). Duties are not supported: an order carrying one is not booked.

### Resolved for buildable stock

Resolved in the phase D plan ([issue 102](https://github.com/hatlabs/shopify-erpnext-connector/issues/102)) and its observations (`docs/erpnext-semantics.md`).

- Components committed to open orders and Work Orders (R12): ERPNext's Bins already express them, as a part's `reserved_qty` and `reserved_qty_for_production`, so the connector reads them and does not compute them. Its pool of parts also subtracts parts' unmirrored Shopify orders, and the parts of build-to-order demand that has no Work Order yet.
- Netting an order's reservation against its Work Order's (R12, R16): a build-to-order Item's own term counts its open demand in place of its `reserved_qty` and adds its `planned_qty`. A Work Order's submit raises the Item's planned quantity by what its part reservations take from the pool, and its Manufacture entry turns both into finished stock, so neither changes the sellable quantity.

### Still open

Questions owned by a later phase, resolved in that phase's plan.

- Phase C: how the item's VAT rate is read from ERPNext, and how Shopify's tax-inclusive pricing interacts with destination-country VAT under OSS (R8).
- Phase E: confirm on the development store that a notification template can build the documents link from `order_status_url`'s key and that the connector can verify it, before the page is designed (R6, R28–R34).
- Phase E: how the documents-link key is versioned so issued links keep working across rotation (R35).
- Phase E: invoice and credit-note print format: language, OSS VAT presentation, invoice numbering at the switch from Order Printer Pro (R5).
