# Requirements

What the connector must do, across all phases. Requirements are numbered R1–R40 (R27 was removed) and keep their numbers when they move between phases. Each phase's implementation plan is a GitHub issue that traces back to these numbers; phase A's is [issue 11](https://github.com/hatlabs/shopify-erpnext-connector/issues/11).

## Problem frame

Shopify orders reach ERPNext through frappe ecommerce-integrations. It creates the Sales Order, Sales Invoice and Payment Entry at checkout and nothing after: order edits, refunds and cancellations after an edit are fixed by hand. Its inventory push depended on binding rows that drifted from the Shopify catalogue. Nothing computes what can be built from component stock, so availability of built-to-order products is managed by toggling backorder by hand, and Work Orders are created by hand. Customer invoices come from Shopify's Order Printer Pro, so each sale has two invoice numbers.

The connector is a rewrite that makes ERPNext the system of record for everything after checkout. Shopify remains storefront, checkout and payment; logic and documents move out of Shopify, not into it.

## Architecture

```mermaid
flowchart TB
  Shopify["Shopify (storefront, checkout, payment, notifications)"]
  Connector["Connector (external service)"]
  ERPNext["ERPNext (system of record)"]
  Customer["Customer"]
  Operator["Operator (email)"]
  Shopify -- "orders, edits, refunds, fulfillments, new products" --> Connector
  Connector -- "Sales Orders, invoices, payments, Work Orders, items" --> ERPNext
  ERPNext -- "stock and item changes" --> Connector
  Connector -- "sellable quantities, product data, fulfillment" --> Shopify
  Shopify -- "order confirmation with documents link" --> Customer
  Customer -- "opens link" --> Connector
  Connector -- "problems needing action" --> Operator
```

## Phases

Delivery is in shippable phases, basic sync before new capabilities: the sync that ecommerce-integrations does, or should do, comes first; buildable stock and automatic Work Orders are new capabilities and come after.

| Phase | Scope | Requirements |
|---|---|---|
| A, inventory sync (done) | SKU binding, finished stock not reserved for other orders, oversell flags; base: staging, email, CLI, deployment | R11; R12 limited to finished stock not reserved for other orders; R13 on each poll pass, not on an event trigger; R14 per variant (one email per oversold variant, not per order); R19; R20 per variant; R21, R23; R26 inventory commands; R32 operator and metrics tokens, and the audit of CLI changes; R33, R35; R39 (quantities); R40 identifiers, decisions and store backup; the first R22 step |
| B, orders | Sales Orders, invoices, payments, customers, VAT ID, edits, refunds, cancellations, Delivery Notes | R1–R4, R17; R20 per order; R24 (without the Work Order part), R25; R26 order record and re-run; R32 CLI changes in the per-order record; R36–R38; R39 (orders); R40 raw payloads and their 90-day purge; the second R22 step |
| C, items | ERPNext-owned product fields written to Shopify | R8, R9 |
| D, buildable stock and Work Orders | Availability from components across all BOM levels, automatic Work Orders | the rest of R12, R16, R39 (stale automatic Work Orders), the Work Order part of R24 |
| E, customer documents | Documents page; Order Printer Pro retired | R5–R7; R26 link revocation; R28–R31, R34; R32 Shopify webhook signatures (an order webhook that only wakes the order poll) |
| Later | | R10 and its R26 sync trigger; R13 event trigger; R14 email per order; R15, R18 |

Between phases B and C no item sync runs: the old item upload is off and ERPNext-owned fields are copied to Shopify by hand. Until phase E, customers receive Order Printer Pro invoices while ERPNext holds its own invoices from phase B.

## Requirements

**Orders and payments**
- R1. Every Shopify order placed after the phase B cutover (R22) becomes a submitted ERPNext Sales Order for its Customer, with line items, prices, discounts, shipping charge and destination-country VAT.
- R2. Order edits (added, removed or changed lines), cancellations (R24) and refunds in Shopify are applied to ERPNext automatically, so that the Sales Order matches Shopify. Accounting is additive: removed or refunded lines become a return Sales Invoice, added lines a new Sales Invoice, offset by a credit-note Journal Entry, with a Payment Entry for the remaining refund or receipt. An invoice already issued to the customer is never cancelled. Where ERPNext refuses to change the Sales Order (a removed line with a started Work Order, or one already delivered), the accounting documents are still created, and the order is flagged (R19) with the difference recorded (R20).
- R3. The order's first Sales Invoice is created together with the Sales Order, since Shopify orders are paid at checkout. Payments captured in Shopify become Payment Entries against it.
- R24. Cancelling an unfulfilled order in Shopify closes the Sales Order (it is not cancelled, since a submitted invoice links to it), which releases its stock reservation and triggers an availability recompute (R13). The refunded amount becomes a credit note and refund Payment Entry under R2; a cancellation with no or partial refund produces a credit note only for what was refunded, and later refunds add their own. The order's automatic Work Orders that have not started are cancelled, releasing their components; Work Orders in progress or completed are left alone and their output goes into stock, with no notification, since no product is fully custom.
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
- R12. Each variant's sellable quantity in Shopify is computed from ERPNext: finished stock not reserved for other orders, plus, for an item with an active default BOM, the number of units buildable from component stock across all BOM levels, counting components already committed to open orders and submitted Work Orders as unavailable. Variants that share components are each computed against the whole shared pool; a sale of one reduces its siblings at the next recompute (R13), and orders landing before that are R14 oversells.
- R13. Sellable quantities are recomputed and pushed after every event that changes them (for example order, edit, refund, cancellation, Work Order, stock entry, receipt, Delivery Note), rather than waiting for a schedule; the periodic reconciliation (R39) is a backstop, not the main path. Whether Shopify keeps selling a variant at zero (its inventory policy, i.e. backorder) is set by hand and is outside the connector, which never changes it.
- R14. An order that arrives when its items can no longer be supplied (the window between a sale and the recompute reaching Shopify) is accepted and flagged by email (R19). Telling the customer about a delay stays with the operator; the email prompts it.
- R15. Later phase: confirmed incoming stock (open purchase orders with an expected date) counts toward availability, and the customer is told before ordering that the item is backordered and when it is expected.

**Manufacturing**
- R16. When an order line for an item with an active default BOM cannot be covered from finished stock, the connector creates and submits a Work Order linked to the Sales Order for the shortfall, plus Work Orders for sub-assemblies that have to be built for it.

**Fulfillment**
- R17. Until a fulfillment application on ERPNext exists, fulfillments made in Shopify produce a Delivery Note in ERPNext; when stock for it is missing, the order is flagged (R19) instead of left "To Deliver" silently.
- R18. Later phase: the connector can write fulfillment and tracking from ERPNext to Shopify, so that a fulfillment application can later make ERPNext the origin of fulfillments.

**Operations**
- R19. Problems that need a person go out by email. Each email names the order or item, what went wrong, what action is needed, and the CLI command to inspect or re-run it. One email is sent per distinct open problem, immediately, and not repeated until the problem changes or is resolved. The one exception is a Delivery Note short of stock (R17): it is emailed only once it has lasted a configurable delay (24 hours by default), since most such shortfalls are units built but not yet booked, and it closes without an email if stock arrives sooner. [A follow-up](https://github.com/hatlabs/shopify-erpnext-connector/issues/44) removes the delay once Work Orders are created automatically (R16). Emails carry order numbers and links, not customer names or addresses.
- R39. A periodic reconciliation backs up event delivery: it compares with ERPNext every Shopify order whose state changed since the last run, including older orders with new edits, refunds or cancellations. It recomputes and pushes all sellable quantities, lists unbound variants (R11), and finds automatic Work Orders still open after their Sales Order is delivered or closed, except Work Orders in progress that R24 leaves running. Every divergence it finds is emailed (R19).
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
  - Phase A start: ecommerce-integrations' inventory push is turned off as the connector begins pushing sellable quantities (one full push at start). Before that, the operator reviews a dry-run report comparing computed sellable quantities with current Shopify quantities, after a stock check of finished goods and BOM components.
  - Phase B start: its order, invoice, delivery note and item upload sync are turned off as the connector takes over orders. Orders placed before this point are finished by hand as today; order events the connector receives for them are not acted on and are emailed (R19) as needing manual handling. Automatic Work Orders (R16) apply to every open Sales Order from phase D on, whichever connector created it.
- R23. The connector never relies on `allow_negative_stock` or on disabling `enable_stock_reservation`.

## Success criteria

- No order placed after the phase B cutover needs a hand-applied edit, refund or Delivery Note fix.
- Every active Shopify variant is bound to exactly one ERPNext Item, and unbound ones produce an email within a day of appearing.
- A variant with an active default BOM shows as sellable exactly when unreserved finished stock or buildable component stock exists, and goes unsellable within seconds of the last unit or component being committed (for variants whose Shopify inventory policy stops selling at zero).
- Work Orders for orders of BOM items appear without manual action.
- Order Printer Pro is uninstalled; customers get their invoices from ERPNext through the order-confirmation link.
- Each problem email can be acted on without opening logs.

## Scope boundaries

- Fulfillment itself (picking, packing, carriers, labels, printing) belongs to a separate fulfillment application. This connector only provides R17 and R18.
- Orders placed before the phase B cutover are not migrated, and the connector does not act on their order events (R22). Automatic Work Orders (R16) are the exception: from phase D on they apply to every open Sales Order.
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
- Work Orders are submitted automatically, so component reservation for production is visible to the availability computation.
- BOM availability explodes all levels; any item with an active default BOM qualifies.
- Products can originate on either side; binding is by SKU = item code.
- Email is the primary channel for problems.
- ecommerce-integrations' inventory push could be switched off on its own while its order sync kept running, which is what allowed phase A to ship first.

## Assumptions

- Shopify's order-confirmation, order-edit and refund notification templates can carry a link built from order data. Shopify's notification variables list no per-order token and no `hmac_sha256` filter; `order_status_url` links to the order status page and carries a Shopify-generated key. Candidate mechanism, unverified: the link carries that key, and the connector checks it against the order's status page URL from the Admin API, so no secret sits in the templates.
- The production connector app requests only the scopes the connector uses: read on all orders (not only the last 60 days), order edits, customers and locations; write on products, inventory and fulfillments.

## Open questions

Questions owned by a later phase, resolved in that phase's plan.

- Phase B: Shopify order-edit and refund data, and how partial refunds of shipping and duties map onto the additive method (R2).
- Phase B: how often order edits, refunds and cancellations occur, to size and order the work (R2, R24).
- Phase B: whether Shopify validates VAT IDs at checkout, and whether the connector checks them against VIES itself (R25).
- Phase B: which cancellations Shopify allows on partially or fully fulfilled orders, and what the connector does with one that arrives (R24).
- Phase B: whether orders arrive by webhook or by polling, and where an internet-facing endpoint, if any, is hosted (R1, R6, R32).
- Phase B: whether the connector reuses ecommerce-integrations' `shopify_order_id` field on Sales Orders or replaces it, and how it tells pre-cutover orders from its own (R1, R22).
- Phase B: how inbound events are stored, deduplicated and retried, and whether edits are applied by replaying events or by diffing current Shopify order state against ERPNext (R36).
- Phase C: how the item's VAT rate is read from ERPNext, and how Shopify's tax-inclusive pricing interacts with destination-country VAT under OSS (R8).
- Phase D: whether ERPNext's reserved and projected quantities already express components committed to open orders and Work Orders, or the connector computes it (R12).
- Phase D: how the finished-item reservation of an order and the component reservation of its Work Order are netted, so that one unit is not subtracted twice (R12, R16).
- Phase E: confirm on the development store that a notification template can build the documents link from `order_status_url`'s key and that the connector can verify it, before the page is designed (R6, R28–R34).
- Phase E: how the documents-link key is versioned so issued links keep working across rotation (R35).
- Phase E: invoice and credit-note print format: language, OSS VAT presentation, invoice numbering at the switch from Order Printer Pro (R5).
