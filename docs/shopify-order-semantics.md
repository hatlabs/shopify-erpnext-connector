# Shopify order semantics the connector depends on

Observed on 2026-12-07 at Admin API 2026-10, on two sources:

- **Development store.** A partner development store with shop currency EUR and taxes included in prices. Orders were made with `orderCreate` and changed with the order edit, refund, cancel and capture mutations, all through the `manual` gateway, with tax lines given explicitly (25.5 %). Each action was bracketed by full dumps of the order (agreements with their sales, refunds, fulfillments, transactions) so the before and after could be compared.
- **Production store, read only.** Past orders from September to December 2026 that were edited, refunded, cancelled or fulfilled more than once, paid through Shopify Payments, PayPal or `manual`, read with the production app's token. Production amounts below are given only as differences.

Statements read from Shopify's documentation or inferred rather than observed say so.

## Agreements per action

`Order.agreements` lists one agreement per placement, edit or refund. Each holds sales; a sale has `actionType` (ORDER, RETURN), `lineType` (PRODUCT, SHIPPING, ADJUSTMENT), a signed `quantity` (null for shipping and adjustments) and `totalAmount`, `totalTaxAmount` and `taxes` in shop and presentment money. `totalAmount` includes tax on this taxes-included shop. Orders with taxes added on top and a non-zero tax were not observed.

Development store, `manual` gateway:

| Action | Agreement added | Sales | `Order.refunds` | Transactions |
|---|---|---|---|---|
| `orderCreate` with a SALE | `OrderAgreement`, ORDER | ORDER PRODUCT per line, ORDER SHIPPING | none | SALE |
| `orderCreate` with an AUTHORIZATION, then `orderCapture` | `OrderAgreement` at creation; nothing at capture | as above | none | AUTHORIZATION, then CAPTURE |
| `orderMarkAsPaid` for an edit's outstanding balance | none | none | none | SALE for the balance |
| Edit: add a variant | `OrderEditAgreement`, ORDER_EDIT | ORDER PRODUCT, quantity +1 | none | none |
| Edit: lower a quantity (3 → 1) | `OrderEditAgreement` | RETURN PRODUCT, quantity −2 | a refund of 0.00 with a refund line item, `restockType` NO_RESTOCK (the edit asked to restock) | none |
| Edit: raise a quantity (1 → 3) | `OrderEditAgreement` | ORDER PRODUCT, quantity +2 | none | none |
| Refund one unit of a line | `RefundAgreement`, REFUND | RETURN PRODUCT, quantity −1 | refund line item, CANCEL | REFUND |
| Refund shipping only | `RefundAgreement` | RETURN SHIPPING | refund shipping line | REFUND |
| Refund an amount only (no lines, no shipping) | `RefundAgreement` | RETURN ADJUSTMENT, tax 0 | order adjustment, reason REFUND_DISCREPANCY | REFUND |
| Full refund without cancelling | `RefundAgreement` | RETURN for every line and shipping | refund line items and shipping | REFUND |
| Cancel an unpaid order, no refund | `RefundAgreement` | RETURN for every line and shipping | a refund of 0.00, line items NO_RESTOCK (restock was asked) | none |
| Cancel a paid order without refunding | **none** | none | none | none |
| Cancel with refund after an earlier partial refund | `RefundAgreement` | RETURN for what was not yet returned only | refund line items NO_RESTOCK, shipping | REFUND for the rest |
| `tagsAdd`, `orderUpdate` of the note | none | none | none | none |

- An edit that removes units produces a `Refund` object with no transaction and an `OrderEditAgreement`, not a `RefundAgreement`. Refunds therefore cannot be read as money events on their own; the agreement says what the change was, the transactions say what money moved.
- A paid order cancelled without a refund leaves only `cancelledAt` and `cancelReason`. Its current total and agreements stay as they were. An unpaid order cancelled the same way does get a `RefundAgreement` returning everything.
- Cancelling with refund after a partial refund returned only the remainder; the earlier returned unit was not repeated. A line's tax was split 1.22 + 1.23 across its two refunds, so the cent remainder lands on the later agreement.
- Raising a quantity from 1 to 3 at 6.02 each added tax 2.45 where the original line had 1.22: Shopify recomputes the tax of edited lines; amounts must be taken from the agreement.
- Refund line items (`subtotalSet`) are gross, tax included, while refund shipping lines (`subtotalAmountSet`) are net with tax separate. The agreement's sales are gross for both.
- Refund and cancel requests asked to restock, yet the resulting refund line items were NO_RESTOCK on cancel and on edits. These orders were created with `inventoryBehaviour: BYPASS`. On orders that decrement inventory, edits and the cancellation of an unpaid order gave CANCEL line items when restock was asked (*Refunds, line item quantities and edits on paid orders*).
- A production edit that added a custom item had a `ProductSale` whose line item has no SKU, and the order's fulfillment then came as two fulfillments one second apart, one holding only the custom item.

## Paired refund agreements with real gateways

In production, every refund through Shopify Payments or PayPal produced two `RefundAgreement`s for one `Refund`, with the same `happenedAt`:

1. The first holds the returned lines and shipping, plus one positive RETURN ADJUSTMENT sale that cancels them: it netted to zero on EUR orders and to between 0.00 and +3.37 on foreign-presentment orders. The refund's `orderAdjustments` show the adjustment as REFUND_DISCREPANCY.
2. The second holds one negative RETURN ADJUSTMENT sale; the refund shows it as PENDING_REFUND_DISCREPANCY.

The development store's `manual` gateway never produced the pair: each refund there was one agreement with the returned sales, so the pair could not be reproduced on demand.

Which amount matches the money:

| Gateway, presentment | Second agreement vs refund transaction (shop money) | First agreement's adjustment vs returned sales |
|---|---|---|
| PayPal, GBP and USD | equal | 0.00 and 0.01 apart |
| Shopify Payments, EUR | equal | equal |
| Shopify Payments, USD and GBP | equal in every case | 0.00 to 3.37 apart |

The second agreement's shop amount equalled the successful REFUND transaction's shop amount in every refund read, to the cent. The returned lines' amounts are the order's original shop amounts, converted at the order's rate; on foreign-presentment orders they differed from the cash refund by up to 1.87. One order had every line and the shipping returned but only part of the money refunded: its first agreement returned everything and its second carried only the refunded cash.

The second agreement is created later than the first, but carries the first's `happenedAt`. Filtering the agreements with `created_at:>'…'` showed:

- Shopify Payments: the second agreement was created about 24 hours after the refund, at the same time as the refund's `updatedAt` and the order event "refund_success". At the time of the refund the order events said "refund pending". The REFUND transaction now reads SUCCESS with `processedAt` at the refund's creation, so its earlier PENDING state is inferred from the events, not seen.
- PayPal: the second agreement was created within two seconds.
- The order's `updatedAt` equalled the refund's later `updatedAt` on orders with no later activity, so adding the second agreement moved `updatedAt`.

## Sum of sales against order totals

| Situation | Sum of agreement sales vs `currentTotalPriceSet` | vs `netPaymentSet` |
|---|---|---|
| Placement, edits, line and shipping refunds, cancellations (EUR) | equal after every step | equal once paid |
| Edit removal on a paid order (EUR) | equal | higher by the removed amount until the cash refund, which adds no agreement; then equal |
| Amount-only refund (EUR) | lower by the refunded amount: the current total ignores it | equal |
| Foreign presentment with refunds (production) | differs by cents; on one order where all lines were returned but only part of the money refunded, the current total was 0 and the sales sum the kept money | within 3.37 in the refunds read |
| Foreign presentment without refunds (production) | equal | 0.01 apart: the payment's shop amount differs from the order's |
| Foreign presentment refund, `manual` gateway (development store) | equal | differs by the FX difference below |

`currentTotalPriceSet` is the sum of the remaining line and shipping amounts. The agreements follow the money once a real gateway's cash agreement arrives. A totals check against `currentTotalPriceSet` therefore fails on every amount-only refund and on most foreign-presentment refunds.

## Foreign presentment currency

- On the development store an order presented in USD (shop money EUR, `manual` gateway, presentment amounts given at an invented rate) and refunded one line: the refund agreement's sale was −40.16 EUR (the order's shop amount for that line) and the REFUND transaction was 43.05 EUR for the same 46.59 USD. This suggests that Shopify converts the refund transaction at its current rate and the agreement at the order's rate (inferred: the rate Shopify used was not read). Repeated on a second order with the same result.
- In production (paired agreements) the cash agreement equals the refund transaction's shop amount; the returned sales use the order's rate and the first agreement's adjustment absorbs part of the difference, leaving 0.00 to 3.37 in the refunds read.
- The order's sale transaction in production can differ from the order agreement by 0.01 in shop money on foreign-presentment orders.

## Clocks

| Pair | Observed |
|---|---|
| `OrderAgreement.happenedAt` vs SALE or AUTHORIZATION `processedAt` | Production checkout orders: the payment's `processedAt` ranged from 43 s *before* `happenedAt` to 1 s after (PayPal 3 s before; Shopify Payments sales 0 to 43 s before, authorizations 0 to 1 s after). `orderCreate`: same second. |
| AUTHORIZATION vs CAPTURE | Production automatic capture: 5 to 7 s apart; development store: whenever `orderCapture` ran. Capture adds no agreement. |
| `OrderEditAgreement.happenedAt` | The commit time: an edit begun at 15:41:35 and committed at 15:42:06 had `happenedAt` 15:42:06, and `Order.updatedAt` 15:42:10. |
| `RefundAgreement.happenedAt` vs REFUND `processedAt` | Same second or `processedAt` 1 s earlier. With paired agreements, both carry the refund's creation time even though the second appears up to a day later. |
| Fulfillment `createdAt` vs agreements | Independent: production fulfillments came before or after refunds (one order was partly refunded six minutes before its fulfillment). A fulfillment made with the order came 1 s after `happenedAt`. |
| Fulfillment `updatedAt` | Moves on carrier tracking events (out for delivery, delivered) days after creation; the order's `updatedAt` moves with it. |
| `Order.updatedAt` vs the action | 0 to 4 s after the agreement's `happenedAt`. |

- Agreements, transactions and fulfillments have no shared sequence. Timestamps have one-second resolution, ties are common, and a payment can carry an earlier time than the order agreement it pays for.
- Agreements are append-only in the sense that no existing agreement changed or disappeared: every dump after an action, and a re-read of all development orders at the end, had every earlier agreement byte-identical. They are not append-only in time: a new agreement can carry a `happenedAt` a day in the past (the paired refund agreement).

## `updatedAt` and search

| Action | `Order.updatedAt` moved |
|---|---|
| Placement, every edit, every refund (line, shipping, amount, full), cancel with and without refund, capture, `orderMarkAsPaid` | yes |
| `tagsAdd` of a new tag, `orderUpdate` of the note | yes |
| `tagsAdd` of a tag already present | no |
| A rejected `refundCreate` or `orderCapture` (user error) | no |
| Second (cash) refund agreement appearing later (production) | yes, inferred from `updatedAt` equal to the refund's later `updatedAt` |
| Fulfillment tracking update (production) | yes, inferred the same way |

`orders(query: "updated_at:>'<previous updatedAt>' tag:connector-spike", sortKey: UPDATED_AT)` found the changed order 2.5 to 9.2 s after the action started in 18 of 19 actions, polling every 2 s; once (a cancel with refund) it took 18.2 s. A one-minute overlap on the poll window covers what was seen.

## Cancellation

- `orderCancel` is asynchronous: it returned a job with `done: false`; `cancelledAt` was set within 1 to 2 s.
- `cancelReason` is the value given (CUSTOMER here).
- Cancelling a paid order without refund leaves the financial status PAID and no agreement; the connector has to derive the cancellation from `cancelledAt`.
- Cancelling a fulfilled order and cancelling a fulfillment were not possible with the development token (see below).

## Fulfillments

- `Order.fulfillments` is readable with `read_orders` alone (production app).
- The development token has `write_fulfillments` but not the fulfillment-order scopes: reading `Order.fulfillmentOrders` and calling `fulfillmentCancel` both returned ACCESS_DENIED. The only fulfillment that could be made was a whole-order one through `orderCreate` with `fulfillmentStatus: FULFILLED`; partial fulfillment and fulfillment cancellation were not observed.
- Production had one order with two fulfillments (described under *Agreements per action*); no cancelled fulfillment exists in the period read.

## Customer fields

To the development app's token (which has `read_customers`), the order's customer returned first and last name, email and default address, and the order its billing and shipping addresses. `customer.taxSettings.taxId` returned `null` for these customers. The Admin API has no mutation that sets a customer's tax ID (`customerUpdate` takes tax exemptions only), so a non-null value was not produced on the development store. The production app had no `read_customers` when these observations were made; the scope was added on 2026-12-09, and what its token returns for customer fields was not read for these notes.

## ERPNext-first tag

- In the whole order history of the production store, one order carries an `erpnext:SAL-ORD-…` tag. It was created through a custom app with the tag already set: the order-creation webhook payload, as logged by ecommerce-integrations, already had the tag. The old connector nevertheless created a second Sales Order 3 s later, which was cancelled by hand.
- Its order events record no tag change, and `tagsAdd` on the development store produced no agreement; a tag added later is visible only as an `updatedAt` change.
- Tag search needs the exact tag (`tag:'erpnext:SAL-ORD-…'`); a prefix search (`tag:erpnext*`) returned nothing.

## API mechanics

- `refundCreate` at 2026-10 refuses a request without the `@idempotent(key: …)` directive ("The @idempotent directive is required for this mutation"). The connector does not create refunds, but any test tooling does.
- A refund line item with `restockType` CANCEL or RETURN needs a `locationId`.
- `orderCapture` with `finalCapture` set fails on the `manual` gateway; without it, it captured. Capturing an already captured authorization failed with "Can only capture successful authorizations".
- `suggestedRefund` returns one suggested transaction per parent payment transaction, including zero-amount ones.
- Order events (`Order.events`) carry customer names and email addresses in their messages; they are useful for diagnosis but are personal data.

## Refunds, line item quantities and edits on paid orders

Observed on 2026-12-18 at Admin API 2026-10: production orders read only, and development store orders through the `manual` gateway made with `draftOrderComplete` (paid, a SALE) or `orderCreate` with `financialStatus: PENDING` (unpaid), both decrementing inventory.

- **Refund ID on agreements.** `RefundAgreement.refund { id }` names the agreement's refund. Both agreements of every paired production refund named the same refund, through Shopify Payments and PayPal alike. `OrderEditAgreement` has no refund field.
- **Refund transactions.** `Refund.transactions` is a connection of the refund's REFUND transactions. Each of the nine refunds read on production orders created in the 90 days before the read and refunded or cancelled had one, in SUCCESS. A refund that moves no money (an edit that removes units, a cancellation of an unpaid order) has none.
- **No `fulfillableQuantity`.** `LineItem` has `quantity`, `currentQuantity`, `unfulfilledQuantity`, `nonFulfillableQuantity` and `refundableQuantity`, and no `fulfillableQuantity`. Below, a line reads quantity / current / unfulfilled / non-fulfillable.

| Action on an unfulfilled line of 3 (or 2) | Line after | Agreement | Refund |
|---|---|---|---|
| Edit lowers 3 → 1, unpaid or paid order | 3 / 1 / 1 / 2 | `OrderEditAgreement`, RETURN PRODUCT −2 | 0.00, line item CANCEL, no transaction |
| Edit lowers 2 → 0 with `restock: false` | 2 / 0 / 0 / 2 | `OrderEditAgreement` | 0.00, line item NO_RESTOCK, no transaction |
| Refund 2 units, `restockType` CANCEL | 3 / 1 / 1 / 2 | `RefundAgreement` naming the refund | REFUND SUCCESS |
| Refund 2 units, `restockType` NO_RESTOCK | **2 / 0 / 2 / 2** | the same agreement | the same refund |
| Cancel an unpaid order, restock | every line q / 0 / 0 / q | `RefundAgreement` naming a 0.00 refund | line items CANCEL, no transaction |
| Cancel a paid order with refund | every line q / 0 / 0 / q | `RefundAgreement` naming the refund | REFUND SUCCESS for the whole amount |
| Cancel a paid order without refund | **every line q / q / q / 0** | none | none |
| Refund of fulfilled units (production) | q / 0 / 0 / 0 | paired `RefundAgreement`s | REFUND SUCCESS |

- `unfulfilledQuantity` fell by exactly the units removed or refunded after every action on unfulfilled units except two. A NO_RESTOCK refund of unfulfilled units leaves them unfulfilled while their current quantity is 0. A paid cancellation without a refund leaves every quantity as it was; only `cancelledAt` and the fulfillment status FULFILLMENT_NOT_REQUIRED show it. Whether the NO_RESTOCK units stay on a fulfillment order was not read (no fulfillment-order scopes).
- Edits and the cancellation of an unpaid order, made on decrementing orders, returned CANCEL refund line items when restock was asked, unlike the NO_RESTOCK seen on `inventoryBehaviour: BYPASS` orders (*Agreements per action*).
- **An edit removal on a paid order** changes no money. The order stays PAID, its current total drops and `totalOutstandingSet` goes negative by the removed amount. Refunding the removed units as line items afterwards was refused ("cannot refund more items than were purchased"), since the edit's own 0.00 refund already holds them. An amount-only `refundCreate` for the removed amount succeeded with a REFUND transaction and **added no agreement**, still none two minutes later; the financial status went to PARTIALLY_REFUNDED and the net payment to the current total. Nothing names the edit from the cash refund or the refund from the edit: they share only the order, the amount and the time. The amount-only refund in *Agreements per action*, on an order with no edit, did add a `RefundAgreement`.
- `Order.updatedAt` moved on every action above.

## Not observed

- Paired refund agreements on demand: they need a real payment gateway, which the development store's `manual` gateway is not. Their behaviour above comes from production history only.
- A REFUND transaction in PENDING or FAILURE state as read through the API, and a voided authorization.
- Whether units refunded with NO_RESTOCK stay on a fulfillment order, and what a later fulfillment of them looks like.
- An edit removal on a paid order through Shopify Payments or PayPal, where the refund of the difference may differ from the `manual` gateway's.
- Partial fulfillment, fulfillment cancellation, and cancelling a fulfilled order (missing fulfillment-order scopes on the development token).
- A non-null `taxSettings.taxId` and what the production app's token returns for customer fields.
- Orders with taxes added on top of prices and non-zero tax.
- Returns made with the returns API (`returnCreate`, `ReturnAgreement`).
- Whether an ERPNext-first tag can arrive after the order is created: the one case had it at creation.
- Search latency under production load; the measurements are from an idle development store.
