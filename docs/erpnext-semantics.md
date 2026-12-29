# ERPNext semantics the connector depends on

Observed on 2026-11-11 and 2026-11-12 on a staging ERPNext restored from a production dump: ERPNext v16, Frappe v16, ecommerce-integrations 1.x. Shopify behaviour was observed on a development store at Admin API 2026-10. Site datetimes are in the site's time zone; the containers run in UTC. Statements read from code rather than observed say so.

## Bin fields per transaction

Item `CX-M12-CF5A-TERM` (plain stock item, FIFO) in the stock warehouse `Stores - HL`, unless noted. The Manufacture and Work Order rows use the BOM item `CXP-SP13-CF5-PW200` (FG) and its components `CX-SP13-CF5` and `CX-SP13-PM5-PW200`, one of each per unit. That Work Order had `skip_transfer=1` and every warehouse set to `Stores - HL`; with a transfer to a work-in-progress warehouse the components would move at transfer time instead. The rows from "Work Order insert" down were observed on 2026-12-21 on a HALPI2 item with a multi-level Work Order of qty 1 set up as in [Work Orders](#work-orders); "each part" means each of the three parts whose Bins were read, one per unit each. Their visible times and stamp gaps were not measured.

"Visible" is the time from the start of the write call until a separate API reader, polling about every 10 ms, first saw the new Bin row. "Stamp gap" is how long before that moment Bin `modified` had been stamped. Both are upper bounds by up to one poll interval.

Short names in the table: actual is `actual_qty`, reserved is `reserved_qty`, reserved_for_production is `reserved_qty_for_production`, planned is `planned_qty` and projected is `projected_qty`. `reserved_stock` and `stock_value` are the column names.

| Transaction | Bin fields changed | Bin `modified` moved | Stock Ledger Entry | Visible | Stamp gap |
|---|---|---|---|---|---|
| Sales Order submit (qty 2) | reserved +2, projected −2 | yes | none | 0.62 s | 0.05 s |
| Sales Order cancel | reserved −2, projected +2 | yes | none | 1.96 s | 1.85 s |
| Sales Order submit with `reserve_stock=1` (qty 1) | reserved +1, reserved_stock +1, projected −1 | yes | none | 0.23 s | 0.03 s |
| that Sales Order cancelled | reserved −1, reserved_stock −1, projected +1 | yes | none | 0.43 s | 0.20 s |
| Sales Order created by ecommerce-integrations from a Shopify order (qty 2) | reserved +2, projected −2 | yes | none | 3.52 s ¹ | 0.94 s |
| Delivery Note submit (1 of 3 ordered) | actual −1, reserved −1, projected unchanged | yes | −1 | 0.52 s | 0.13 s |
| Sales Order close (2 undelivered) | reserved −2, projected +2 | yes | none | 0.06 s | 0.03 s |
| Material Receipt (+5) | actual +5, projected +5 | yes | +5 | 0.24 s | 0.09 s |
| Purchase Receipt (+3) | actual +3, projected +3 | yes | +3 | 0.38 s | 0.17 s |
| Manufacture Stock Entry (1 of a Work Order for 2) | FG: actual +1, planned −1. Each component: actual −1, reserved_for_production −1. projected unchanged on all three | yes, all three | FG +1, components −1 | 0.30 s | 0.07–0.12 s |
| Stock Reconciliation (32 → 33) | actual +1, projected +1 | yes | one row, `actual_qty` 0, the absolute quantity in `qty_after_transaction` | 0.12 s | 0.06 s |
| Work Order submit (qty 2) | FG: planned +2, projected +2. Each component: reserved_for_production +2, projected −2 | yes, all three | none | 0.11 s | 0.02–0.03 s |
| Backdated Material Receipt (+4), posted before a later Stock Reconciliation | none: the reconciliation fixes the quantity | yes | +4 | 0.20 s | 0.12 s |
| Repost Item Valuation of that entry | none | yes | later entries' `qty_after_transaction` rewritten | 1.78 s | 0.25 s |
| Backdated Material Receipt (+4), posted before a later Material Receipt | actual +4, projected +4 at submit; stock_value not yet updated | yes | +4 | 0.15 s | 0.07 s |
| Repost Item Valuation of that entry | stock_value and valuation_rate only; quantities unchanged | yes | later entries' `qty_after_transaction` rewritten | 1.60 s | 0.21 s |
| Work Order insert as draft, `sales_order` set | none | no | not read | — | — |
| Work Order submit (qty 1, multi-level) | FG: planned +1, projected +1. Each part: reserved_for_production +1, projected −1 | yes, all | not read | — | — |
| Work Order stop (Not Started) | FG: planned −1, projected −1. Each part: reserved_for_production −1, projected +1 | yes, all | not read | — | — |
| Work Order resume (Stopped to Not Started) | FG: planned +1, projected +1. Each part: reserved_for_production +1, projected −1 | yes, all | not read | — | — |
| Work Order close (Not Started) | FG: planned −1, projected −1. Each part: reserved_for_production −1, projected +1 | yes, all | not read | — | — |
| Work Order cancel (Not Started) | FG: planned −1, projected −1. Each part: reserved_for_production −1, projected +1 | yes, all | not read | — | — |
| Work Order cancel after close | none | parts yes, FG no | not read | — | — |
| Manufacture Stock Entry (1 of a multi-level Work Order for 1) | FG: actual +1, planned −1. Each part: actual −1, reserved_for_production −1. projected unchanged | yes, all | not read | — | — |
| that Manufacture entry cancelled | FG: actual −1, planned +1. Each part: actual +1, reserved_for_production +1 | yes, all | not read | — | — |
| Sales Order close (1 undelivered) with its Work Order Not Started | FG: reserved −1, projected +1. Parts: none | FG yes, parts no | not read | — | — |
| that Sales Order reopened | FG: reserved +1, projected −1. Parts: none | FG yes, parts no | not read | — | — |

¹ Run through `bench execute`, including process start-up and the Shopify fetch.

`Item.modified` did not move in any of the transactions above the Work Order insert row; it was not read for that row and those below it.

### Multi-line transactions

In a multi-line transaction each Bin is stamped as it is written, and all of them commit together at the end, so the first-written Bin has the largest stamp gap. In these runs every reconciliation row was one Bin. Two to four runs per row:

| Transaction | Bins | Max stamp gap |
|---|---|---|
| Stock Reconciliation | 100 | 1.82–1.98 s |
| Stock Reconciliation, synchronous submit | 196 | 3.63–3.67 s |
| Stock Reconciliation, desk submit (over 100 rows it runs in a worker, per `StockReconciliation.submit`) | 196 | 3.22–3.53 s |
| Sales Order submit, 20 lines | 20 | 0.09–0.15 s |
| Delivery Note submit, 20 lines | 20 | 0.37–0.40 s |
| Delivery Note cancel, 20 lines | 20 | 0.57–1.73 s |
| Sales Order cancel, 20 lines | 20 | 0.14–0.38 s |

The gap is roughly 17 ms per Bin plus 0.2–0.4 s of work after the last Bin is written, with occasional slow runs: one Delivery Note cancel took 1.4 s after its last Bin, and the single-line Sales Order cancel in the first table took 1.85 s. For a reconciliation of every Bin in a warehouse, the bound is the Bin count × 17 ms plus that worst tail: about 6 s for 250 Bins (not run). All figures come from an idle staging host.

### What this means for the poller

- Every transaction tested that changes a Bin quantity moved that Bin's `modified`, including those that write no Stock Ledger Entry: Sales Order submit, cancel, close and reopen, Delivery Note cancel, and Work Order submit, stop, resume, close and cancel. A Repost Item Valuation moves it again even when no quantity changes, and so does cancelling a Closed Work Order on its parts' Bins. A draft Work Order moves nothing. Not tested: Material Issue and Material Transfer, Sales Return and its cancel, Sales Invoice with `update_stock`, Sales Order "Update Items", Stock Reservation Entries made outside a Sales Order, and an item's first transaction in a warehouse, which inserts the Bin row.
- Bin `modified` is the wall-clock time at which the Bin row is written inside the transaction (`erpnext/stock/doctype/bin/bin.py:update_bin_columns` sets it from `now()`). It is neither the commit time nor the posting date. A backdated entry posted at 17:31:00 got Bin `modified` 17:32:22, its submit time.
- Bin `modified` is a naive timestamp in the site's time zone (Europe/Helsinki on the observed site) with microseconds, for example `2026-11-11 17:29:42.431978`. A watermark has to come from returned `modified` values, never from the connector's own clock. When daylight saving time ends, the repeated hour gives later writes a `modified` earlier than ones already seen, so a `modified > last_seen` poll misses them until a full pass.
- A poll filtered on `modified > last_seen` can miss a row. The single-line Sales Order cancel in the first table stamped `modified` 1.85 s before a reader saw it, so a poller that saw another Bin committed in between would advance past it. The poll window must overlap the previous one by more than the longest stamp gap. That gap grows with the size of the largest Stock Reconciliation an operator submits (3.7 s for 196 Bins), so a fixed one- or two-second overlap is too short.
- A repost writes the Bin first and then reposts GL entries before committing, so its stamp gap grows with the size of the GL repost. On staging, the stamp gap of a one-item repost was 0.21–0.25 s, and the repost call itself took 2.0–2.4 s. Reposts on production are larger and were not measured. Production runs queued reposts from the hourly `repost_entries` job.
- A backdated entry updates `actual_qty` at submit when its quantity still counts: `bin.py:update_qty` re-reads the quantity from the ledger when later entries exist. When a later Stock Reconciliation exists, the reconciliation fixes the quantity, so `actual_qty` stays the same. In both cases the later repost changes only `stock_value`, `valuation_rate` and `modified`.
- `reserved_stock` is part of `reserved_qty`, not added to it: a Sales Order with `reserve_stock=1` raises both by the same amount. Production has stock reservation enabled with auto-reserve off, and none of its Shopify Sales Orders from May to October 2026 set `reserve_stock`.
- `actual − reserved − reserved_for_production` stays the same across a Delivery Note (actual and reserved fall together) and, for the components, across a Manufacture entry (actual and reserved_for_production fall together). For the finished good, a Manufacture entry raises it by the quantity produced: actual rises and planned falls, and planned is not in the formula. `projected_qty` stays the same on all of these.

## Sale to Sales Order

- Production's webhook path enqueues `sync_sales_order` on the short queue. In production data from May to October 2026, 204 Shopify orders that have a matching request log took 4.1–20.7 s from Shopify `created_at` to Sales Order `creation`, with a mean of 7.2 s. The period has 289 Sales Orders with a `shopify_order_id`, and 86 of them have no matching request log, so the two counts overlap by one; neither the overlap nor the missing logs were investigated, and the delay of orders without a log is unknown.
- Read through the API from the one Sales Order synced from the development store: `shopify_order_id` holds the numeric Shopify order ID as a string (for example `"1234567890123"`), not the GraphQL GID (`gid://shopify/Order/...`), and `shopify_order_number` holds the order name with its `#`. Each line has `item_code`, `qty` in the selling UOM, `stock_qty`, `conversion_factor` and `delivered_qty`.
- A line reserves only its undelivered quantity: the table shows a Delivery Note lowering `reserved_qty` by what it delivers, and closing the Sales Order releasing the rest. A comparison with Bin reservations therefore counts `stock_qty − delivered_qty × conversion_factor`, in stock UOM, on lines of submitted Sales Orders that are neither Closed nor On Hold, whose warehouse is the Bin's and that are not delivered by a supplier (On Hold, other warehouses and drop-ship lines read from code: `erpnext.stock.stock_balance.get_reserved_qty`). Product bundles, whose packed items reserve the components, were not observed.
- A paid order also gets a Sales Invoice in the same transaction. The invoice has `update_stock` 0, so it has no Bin effect.
- Without webhooks, ecommerce-integrations' `sync_old_orders` is an hourly one-shot backfill over an armed window that clears its flag when done. Its `old_orders_from` and `old_orders_to` are converted with `astimezone()`, so they are read in the server process's time zone, not the site's.

## What ecommerce-integrations' inventory push writes

From the code of ecommerce-integrations 1.x:

- It pushes `cint(actual_qty) − cint(reserved_qty)` from the Bin of each mapped warehouse (`shopify/inventory.py:upload_inventory_data_to_shopify`). It ignores `reserved_qty_for_production`, has no floor at 0, so it can push a negative number, and truncates fractions.
- `controllers/inventory.py:get_inventory_levels` selects every Shopify `Ecommerce Item` row whose Bin in a mapped warehouse has `modified` later than the row's `inventory_synced_on`. It does not filter out template items, empty variant IDs or disabled items. An item with no Bin in the mapped warehouse is never pushed.
- The warehouse-to-location mapping is the Shopify Setting's `shopify_warehouse_mapping` table. Production maps one warehouse to one location.
- It runs at most every `inventory_sync_frequency` minutes (30 on production) and walks the rows in batches of 50. For each row it makes two REST calls at API 2024-01: it looks up the variant for its inventory item, then sets the level absolutely, without compare-and-set. It commits after each row. A deleted variant or location marks the row synced and moves on. Any other error leaves the row unsynced, so it is retried on every run.
- On production, as read on 2026-11-11, the push was on and running, and its newest logs were Failed. There were 318 Shopify Ecommerce Item rows for 308 item codes. 29 rows had an empty variant ID, and all 29 were template items.

This is the baseline for the cutover dry-run.

## Shopify `inventorySetQuantities`

On the development store, with quantity name `available`. Every call carried two valid entries; the table shows what was at index 1.

| Entry at index 1 | Entries in call | Response | Valid entries applied |
|---|---|---|---|
| unknown `inventoryItemId` | 3 | HTTP 200, `inventoryAdjustmentGroup: null`, user error `INVALID_INVENTORY_ITEM` with `field` index `"1"` | no |
| unknown `locationId` | 3 | HTTP 200, `null`, `INVALID_LOCATION`, index `"1"` | no |
| the second valid item, with a stale `changeFromQuantity` | 2 | HTTP 200, `null`, `CHANGE_FROM_QUANTITY_STALE`, index `"1"` | no, not even the first entry, whose `changeFromQuantity` was right |
| inventory item with tracking off | 3 | HTTP 200, adjustment group, no user errors | yes, and the untracked item's level was set too |
| the second valid item (control) | 2 | HTTP 200, adjustment group, no user errors | yes |

- One bad entry fails the whole batch. The error comes back as a user error with HTTP 200, and `field` is `["input", "quantities", "<index>", "<field>"]`, which names the bad entry. A retry can drop or fix that entry and resend the rest.
- Shopify accepts a level for an untracked inventory item, so it does not reject untracked variants for the connector.
- `quantityAfterChange` is `null` in the response, so reading the level back is the only way to confirm the result.
- The token tested had `read_inventory` and `write_inventory` but not `read_locations`, and listing locations returned `ACCESS_DENIED`. A startup check that the configured location exists needs `read_locations`. Reading an inventory level at that location through `read_inventory` alone may work instead; that was not tried.

## Email through `communication.email.make`

`frappe.core.doctype.communication.email.make` checks permission before it writes anything:

- with a reference document: `email` permission on that document's doctype;
- without one: `create` permission on Communication.

It then inserts the Communication with permissions ignored and, when `send_email=1`, queues the mail on the default outgoing account.

Run as a test API user with `send_email=1` and `now=1`, first with email muted:

| Roles | Reference | Result |
|---|---|---|
| Stock User | none | 403, no access to Communication |
| Stock User | an Item | 200, Communication and Email Queue row |
| Stock User | a Sales Order | 403, no `email` permission on Sales Order |
| Stock User + Inbox User | none | 200, Communication and Email Queue row |

Then with email unmuted and a real outgoing account: Gmail over SMTP with OAuth, on an account with "always use account's email address as sender" set. Both calls were made as a Stock User referencing an Item.

- The first call failed to log in to SMTP. It returned HTTP 500 with no Communication name, yet the Communication and an Email Queue row in Not Sent had already been committed. A caller that retries after a 500 creates a second Communication and queue row. The orphaned row stays Not Sent; by the code, Frappe's scheduled queue flush retries Not Sent rows, so both emails could go out once sending works again (not observed: the scheduler is stopped on staging). The Communication's `delivery_status` after the failure was not read.
- The second call was delivered. The queue row and `Communication.delivery_status` both reached Sent within the request; with `now=1` the SMTP send, including any OAuth token refresh, runs after the commit inside the same HTTP request.
- The send path did not check the user's roles again: Stock User was enough to send.
- The From address was the outgoing account's address, because of the account setting above. On an account without that setting, `make` uses the API user's own address unless `sender` is passed; delivery from such an account was not tried.
- Stock User cannot read Email Queue (403). It can read its own Communication by name, though not through the list. `delivery_status` was seen as Sent; by the code it also takes Sending, Error and Expired as the queue row changes. The connector can track an email by keeping the Communication name that `make` returns.

With email muted, `make` still succeeds against a dummy "Notifications" account and leaves the queue row Not Sent.

## Roles for the connector

With Stock User only, the connector's API user got data from Bin (including a `modified` filter), Item, Sales Order (including `Sales Order Item` fields through the parent list), Work Order, Stock Ledger Entry, Stock Reservation Entry and Warehouse. It got 403 on Ecommerce Item, Email Queue and Repost Item Valuation.

Stock User can send an email that references a doctype it has `email` permission on: Item was tried, and Bin has the permission in the DocPerms but was not tried. Sales Order was refused. Some problems have no such document: a Shopify variant whose SKU matches no Item, and problems about a Shopify order. The connector's role set is therefore Stock User plus Inbox User, which adds create on Communication so an email can go out without a reference; that path was exercised only with email muted. Inbox User also lets the user read, by name, any Communication that has no reference document.

Booking orders needs more. Checked on 2026-12-07 on the staging ERPNext (16.52.1) from the DocPerms and `frappe.has_permission` as the connector's user:

- With Stock User only, Customer and Sales Order are read-only, Sales Invoice and Payment Entry give 403, and Address is readable only for the Addresses the user created (the "All" role's grant is owner-only), so a returning customer's existing Address is invisible.
- Sales User adds create and write on Customer, Address and Sales Order and submit on Sales Order; Accounts User adds create, write and submit on Sales Invoice and Payment Entry. Either lifts the owner-only limit on Address. The connector's role set for booking is therefore Stock User, Inbox User, Sales User and Accounts User.
- `ignore_pricing_rule` is at permission level 1 on Sales Order (level 0 on Sales Invoice). Only Sales Manager has level-1 write there; for any other user Frappe resets the field to its default on insert (read from code: `validate_higher_perm_levels`). Without Sales Manager, a pricing rule that applies to a booked item changes the Sales Order's rates, and the connector's totals check holds the order back.

Delivery Notes were checked on 2026-12-14 on the staging ERPNext (Frappe 16.65.0) with `frappe.has_permission` as the connector's user: read, create, submit, cancel and delete on Delivery Note were all granted. In the DocPerms, Stock User and Sales User both have submit, cancel and amend on Delivery Note; Accounts User has neither submit nor cancel.

BOMs and Work Orders were checked on 2026-12-21 on the staging ERPNext (ERPNext 16.63.0, Frappe 16.65.0) with a test user, through `frappe.has_permission` and through the REST API as that user, first with the connector's four roles and then with Manufacturing User added:

- **BOM.** Stock User has read on BOM in the DocPerms, so the connector's roles read BOMs without Manufacturing User. `GET /api/resource/BOM/<name>` returned the BOM with its `items` and `exploded_items`, and a BOM list with `` `tabBOM Explosion Item`.item_code `` and `` `tabBOM Explosion Item`.stock_qty `` in `fields` returned one row per explosion row. Listing `BOM Explosion Item` directly through `/api/resource` was refused (403 `PermissionError`, "Insufficient Permission for BOM Explosion Item"); `frappe.client.get_list` with `doctype` BOM Explosion Item and `parent` BOM returned the rows. Item `is_stock_item` is readable with the same roles.
- **Work Order.** Stock User has read only. Manufacturing User adds create, write, submit, cancel and delete, and with it the test user inserted and submitted Work Orders, stopped, resumed, closed and cancelled them, and deleted drafts. Without it the insert was refused with 403 `PermissionError`. Manufacturing User added to the connector's roles is therefore enough to create and submit Work Orders.
- **What Manufacturing User also grants.** Read, write, create, submit, cancel and delete on BOM, so a user with it can change BOMs. Create, submit and cancel on Stock Entry, which Stock User already has in the DocPerms; Manufacture entries were booked only with both roles.
- **Manufacturing Settings** is unreadable with the connector's roles, with or without Manufacturing User: `/api/resource/Manufacturing Settings/Manufacturing Settings`, `frappe.client.get_single_value` and `frappe.client.get_value` all gave 403 `PermissionError`. The connector cannot read the overproduction allowance.
- **Checking without writing.** `GET /api/method/frappe.client.has_permission` with `doctype` Work Order, `docname` the name of any existing Work Order and `perm_type` create, and again with submit, answered `{"message": {"has_permission": false}}` with the connector's roles and `true` with Manufacturing User added. `frappe.client.get_doc_permissions` with `doctype` and `docname` answers every permission type for that document in one call. Both need a document the user can read: a name that does not exist gives 404 `DoesNotExistError`. Stock User can list Work Orders, so the connector can find a name, but a site with no Work Order gives none. `frappe.core.doctype.user.user.get_current_user_roles` returns the user's own roles without that limit, and `frappe.core.doctype.user.user.get_perm_info` with a `role` returned that role's DocPerms to the test user.

## Order documents

Observed on 2026-12-07 on the staging ERPNext: ERPNext 16.52.1, Frappe 16.54.0, ecommerce-integrations 1.17.0, through `bench console` as Administrator. The test orders were built as ecommerce-integrations builds them: a submitted Sales Order with two stock item rows, one Actual VAT row per item line with `dont_recompute_tax` set and its item-wise breakdown seeded, shipping as an Actual row on the freight account and the shipping VAT as another Actual row; a Sales Invoice mapped from the order without `update_stock`; and for one order a Payment Entry. Statements read from code say so.

- **Item-wise tax detail.** ERPNext 16 keeps each tax row's per-item breakdown in the `Item Wise Tax Detail` child table. For a row with `dont_recompute_tax` it keeps only what the in-process `_item_wise_tax_details` attribute supplies, which ecommerce-integrations sets before saving (read from code: `reset_item_wise_tax_details` in `controllers/taxes_and_totals.py`). An insert through the REST API has no way to set that attribute (read from code). Documents whose `dont_recompute_tax` rows arrived without it, such as the return invoices below, had no breakdown for those rows. An Actual row without `dont_recompute_tax`, such as the shipping row, gets a breakdown spread over all items in proportion to their net amounts.
- **Return Sales Invoice.** `make_sales_return` on the paid invoice gives a draft with `is_return` and `update_outstanding_for_self` set and `return_against` naming the invoice. Every item row is copied with its quantity negated and its `sales_order` and `so_detail` links, and every tax row with its `tax_amount` negated and `dont_recompute_tax` kept; the draft has no item-wise breakdown. Trimmed to one unit of one item and that item's VAT row with a hand-set amount, it submitted with the amounts as set. Its GL entries debit the sales income and VAT accounts and credit the receivable account against the return itself; it made no Stock Ledger Entry and changed no Bin. Its outstanding amount was minus its total, and the original invoice stayed Paid with zero outstanding. The Sales Order's `per_billed` and its rows' `billed_amt` did not change.
- **Second return on the same invoice.** A second `make_sales_return` on that invoice reduced the item quantities by what was already returned but copied every tax row at its full original amount, shipping included. On production, before these observations, a return made by hand with `make_sales_return` for an order that was partly refunded and then cancelled included the already returned rows at their full quantity, and ERPNext refused it as already returned; why the two differ was not found. Either way, a return booked through the API has to set its rows and tax amounts itself rather than take what `make_sales_return` maps.
- **Service item on a return.** A return against the invoice holding a non-stock service item row that is not on the original invoice (shipping, quantity −1, with its VAT row) submitted. `validate_returned_items` only warns about a row whose item is not on the original invoice when the row has no `sales_invoice_item` reference, and refuses it when it has one (read from code). A standalone return (`is_return` set, no `return_against`) with the same rows also submitted. In both, the service row's income went to the item's default income account, the company's sales account, not to the freight account the original shipping row credited: the row's `income_account` has to be set explicitly.
- **Credit Note Journal Entry.** A Journal Entry of voucher type Credit Note with two rows on the receivable account, each with `party_type` Customer and the `party`, one debiting the return invoice (`reference_type` Sales Invoice, `reference_name` the return) and one crediting a new unpaid invoice by the same amount, submitted. The return's outstanding went to zero, and the new invoice's fell by that amount, to Partly Paid. Without `party_type` and `party` the insert was refused with `ValidationError` "Party Type and Party is required for Receivable / Payable account".
- **Sales Order quantity update.** `erpnext.controllers.accounts_controller.update_child_qty_rate` takes item rows only, changes them, then recalculates totals. Raising one row's quantity on an unbilled order changed that row and the net and grand totals; all four tax rows kept their amounts, so the per-line VAT no longer matched the items. All of the order's item-wise breakdown rows were deleted, the shipping row's included, and an invoice mapped from the order afterwards had a breakdown only for the shipping row. The item's Bin `reserved_qty` rose by the added quantity.
- **Quantity update on a fully billed order.** The server accepted a quantity increase on a fully billed Sales Order: `per_billed` fell below 100 and the status went back to To Deliver and Bill. Lowering a row's quantity so that its amount fell below its billed amount was refused with `ValidationError` "Cannot set Rate if the billed amount is greater than the amount for Item", although only the quantity changed. The method also refuses a quantity below the delivered quantity, and below delivered plus reserved stock when stock is reserved (read from code). The form script hides the "Update Items" button on Closed and Completed orders and on orders fully delivered or fully billed, so Sales Orders as ecommerce-integrations creates them, billed from the start, never show it (read from code).
- **Sales Order close.** `erpnext.selling.doctype.sales_order.sales_order.update_status` with status Closed (whitelisted, needs submit permission on the Sales Order) returned nothing, set the status to Closed and lowered each item's Bin `reserved_qty` by the row's undelivered quantity; `per_billed` did not change. Closing the closed order again raised no error and changed neither the status nor the Bins.
- **Delivery Note against a closed Sales Order.** `make_delivery_note` maps a draft, and its insert is refused in `validate` with `frappe.exceptions.InvalidStatusError`, a `ValidationError` with `http_status_code` 417, whose message names the Sales Order in HTML and says its status is Closed. The check, `check_sales_order_on_hold_or_close`, refuses a Sales Order whose status is Closed or On Hold, also runs in `on_cancel` and in Sales Invoices referencing a Sales Order, and skips returns (read from code). A Delivery Note for what shipped therefore has to be submitted before the Sales Order is closed or put on hold, and it cannot be cancelled while the order is Closed or On Hold: the order has to be reopened or resumed first.
- **Delivery Note against a partly returned Sales Order.** After a return invoice for one unit of one item, `make_delivery_note` mapped the full ordered quantity of every row, the returned unit included, and copied all of the order's tax rows. It submitted: Stock Ledger Entries for both items, GL entries from stock in hand to cost of goods sold, Bin `actual_qty` and `reserved_qty` down by the delivered quantities, and the Sales Order Completed. The Delivery Note's status was Partially Billed, its rows' `billed_amt` being net of the return. A return invoice does not reduce what a Sales Order has left to deliver, so the Delivery Note quantities have to come from the fulfillment.
- **Delivery Note short of stock.** A Delivery Note whose submit would take a Bin below zero is refused with `NegativeStockError` from `erpnext/stock/stock_ledger.py`, a `ValidationError`, and the REST error body names it in `exc_type`; the draft stays. A Bin whose whole stock is reserved for other documents gives the same error, with "As the full stock is reserved for other transactions, you're not allowed to consume the stock." added to the message. Both were observed through the REST API on 2026-12-25 on ERPNext 16.63.0, and the same draft submitted once stock was there.
- **Zero rates.** Observed on 2026-12-20 on the staging ERPNext v16, on drafts for an item with a price list rate of 135.19: a Sales Order, Sales Invoice or Delivery Note row sent with `rate` 0 came back with rate 135.1873 and grand total 135.19; sent with `rate` 0 and `price_list_rate` 0 it kept rate 0 and grand total 0. `set_missing_item_details` fills `price_list_rate` only when the row leaves it unset, and `calculate_item_rate` in `controllers/taxes_and_totals.py` replaces a falsy rate with the price list rate less discount unless the price list rate is 0 (read from code). A row with rate 0 added to a submitted Sales Order through `update_child_qty_rate` kept rate 0 without `price_list_rate`, which came out 0. A return invoice row linked to an invoice row priced 4.79 and sent with rate 0 and `price_list_rate` 0 kept rate 0 and grand total 0; sent with rate 0 alone it was repriced to the price list rate of 4.80 and refused with "Rate cannot be greater than the rate used in Sales Invoice".

### Returns, refund payments and reopening

Observed on 2026-12-18 on the staging ERPNext: ERPNext 16.63.0, Frappe 16.65.0, through Python in the backend container as Administrator. The originals were built as the connector books them: a submitted Sales Order, a Sales Invoice with `update_stock` 0 whose rows carry `sales_order` and `so_detail`, and a Receive Payment Entry, without tax rows. Below, a *linked* return row carries `sales_invoice_item`, `sales_order` and `so_detail`, and an *unlinked* one none of them.

- **Refund payment.** A Pay Payment Entry to the Customer, from the bank account to the receivable account, allocated to a return invoice with outstanding −10: allocated +10 was refused at insert ("Allocated Amount cannot be greater than outstanding amount"); allocated −10 submitted. The return's outstanding went to 0, and the original's stayed 0.
- **No positive row on a return.** A row with a positive quantity is refused ("quantity must be negative number") on any item, the adjustment item included, and a negative rate is refused unless Selling Settings allow negative rates. Both checks are in `controllers/status_updater.py` (read from code).
- **Raising a return's total.** An unlinked adjustment row of −1 × 1.83 next to a linked −3 × 10.00 row gave grand total −31.83, both rows as sent; the 1.83 is debited to the row's `income_account` with the rest of the return.
- **Lowering a return's total.** `discount_amount` −3.00 with `apply_discount_on` Grand Total or Net Total turned a −30.00 return into −27.00, leaving the item rows' `rate` and `amount` as sent and lowering `net_rate` and `net_amount`. A discount of +3.00 made it −33.00: on a return the discount takes the sign of the amounts. With discount accounting off, no account carries the discount: the income account is debited the net 27.00.
- **Zero amounts.** A return of only an adjustment row of −1 × 0.00 submitted with grand total 0. A linked −1 × 0.00 row of a priced stock item had its rate replaced by its price-list price.
- **Limits only on linked rows.** A linked return row one cent above the original rate was refused ("Rate cannot be greater than the rate used in Sales Invoice"), and a linked quantity above the original's was refused with `StockOverReturnError`. Unlinked rows passed both: an unlinked −4 submitted, and a −4 row carrying `sales_order` and `so_detail` without `sales_invoice_item`, submitted after it, took the returns to 8 units against 3 billed. `validate_returned_items` matches rows to the original by item and `sales_invoice_item`, and skips the rate check for items valued by Moving Average (read from code).
- **Return against an invoice of a Closed Sales Order.** A return inserted and submitted with `return_against` and linked rows, and one made with `make_sales_return` as desk does, both submitted; the Sales Orders stayed Closed.
- **`update_outstanding_for_self` off.** Against an unpaid invoice of 30 the flag stayed 0: the return's outstanding was 0, the original's went to 20 and its status to Partly Paid, and the ledger entries stood against the original. Against a paid invoice the flag was saved as 1 whatever was sent: `validate_against_voucher_outstanding` sets it whenever the return exceeds the original's outstanding (read from code).
- **Amend copies `connector_key`.** Desk's Amend copies No Copy fields (`frappe.model.copy_doc` with `from_amend`, read from code). The amended draft of a cancelled connector-keyed Sales Invoice, and of a return invoice, carried the key, and saving it was refused with `UniqueValidationError` for the duplicate key. With the key cleared each saved as a draft with `amended_from` set and no key.
- **Reopening a Closed Sales Order.** Desk's Re-open sends `update_status` with status Draft; the method accepts Draft, On Hold and Closed. An order of 2 units in a warehouse of 23: submitted, reserved 2; Closed, reserved 0; reopened, status To Deliver and Bill and reserved 2 again; a Delivery Note from `make_delivery_note` then submitted, actual 21 and reserved 0.

### Adding rows to a submitted Sales Order

Observed on 2026-12-18 on the staging ERPNext: ERPNext 16.63.0, Frappe 16.65.0, through `bench console` as Administrator. Each Sales Order started with one stock item row of 2 × 10.00 and one Actual tax row of 4.80 on the VAT account, grand total 24.80. Each `update_child_qty_rate` call passed every existing row with its docname, quantity and rate, plus one new row without a docname for another item, 1 × 5.00.

- **Every state accepts the new row.** The call succeeded on an order not billed or delivered, on a fully billed one, on a Completed one (fully billed and delivered), on a Closed one and on one reopened after closing. A Completed order went back to To Deliver and Bill; a Closed one stayed Closed. `per_billed` is the billed amount over the net total (20 of 25 gave 80) and `per_delivered` is by quantity (2 of 3 gave 66.67).
- **Raising and adding in one call.** Raising the existing row from 2 to 3 and adding a row in the same call succeeded; the totals followed both.
- **Tax rows.** The Actual tax row kept its `tax_amount` of 4.80 in every case; only its running total followed the new net.
- **Reservation.** On an open order the new item's Bin `reserved_qty` rose by the new row's quantity. On a Closed order the row was saved and nothing was reserved; reopening the order reserved it.
- **Billing the new row.** `make_sales_invoice` on the amended, previously fully billed order mapped only the new row, with `so_detail` naming it, and it submitted; the order became fully billed again. The mapped invoice copied the order's Actual tax row at its full 4.80, so an invoice for added rows has to carry its own tax rows rather than take what `make_sales_invoice` maps.
- **Zero total.** A Sales Invoice of one row at rate 0 submitted with grand total 0, and its status was Paid at once.

## Work Orders

Observed on 2026-12-21 on the staging ERPNext: ERPNext 16.63.0, Frappe 16.65.0, through the REST API as a test user with the connector's roles plus Manufacturing User; setup and cleanup through `bench console` as Administrator. Statements read from code say so.

The item was a HALPI2 variant whose active default BOM (quantity 1, no operations) has ten lines: two sub-assemblies with BOMs of their own (a goodie bag and the enclosure), two non-stock thermal pads, and six stock parts. The enclosure's BOM has a `do_not_explode` line for the pre-built enclosure, and the goodie bag's has a non-stock quick-start guide. The BOM's `BOM Explosion Item` table has 17 rows, three of them non-stock: the guide and the two pads. Each Work Order was made as the connector would make it: `use_multi_level_bom=1`, `skip_transfer=1`, source and finished-goods warehouse the stock warehouse, `sales_order` and `sales_order_item` set unless noted, inserted and then submitted through `frappe.client.submit`. Sales Orders had no `shopify_order_id`. The overproduction allowances in Manufacturing Settings, `overproduction_percentage_for_sales_order` and `overproduction_percentage_for_work_order`, were both 0 on staging.

- **Parts list.** `required_items` had 14 rows: the 17 explosion rows less the three non-stock ones, with the same items and quantities. The pre-built enclosure was one row and none of its own parts appeared. `BOM Explosion Item` itself keeps non-stock rows; `get_bom_items_as_dict` drops them by Item `is_stock_item` (read from code), so a reader of the explosion table has to filter on that field. Raising a draft's qty from 1 to 2 doubled every row. On a test BOM of quantity 2 with lines of 4 and 2, a Work Order for 3 required 6 and 3: each row is `stock_qty` / BOM quantity × Work Order qty.
- **A BOM line's own source warehouse.** No active default BOM on the site has one, so a test BOM was made whose first line had a work-in-progress warehouse as `source_warehouse`. With the Work Order's `source_warehouse` set to the stock warehouse, every required item got the stock warehouse, that line's included, with multi-level on or off. With the Work Order's `source_warehouse` empty, the line kept its own warehouse and the other line took the item's default warehouse. `set_required_items` prefers the Work Order's warehouse over the line's (read from code), and each part's reservation is made in its required item's warehouse.
- **Draft.** Inserting a draft changed no Bin. The Sales Order checks below run in `validate`, which runs on submit as well as on insert (read from code), so a draft that inserted can still be refused at submit: when its Sales Order has since been closed or put on hold, or cancelled ("Sales Order *name* is not valid", since the order is looked up among submitted ones), or when Work Orders for the order and item submitted since, together with this one, pass the order's quantity, since drafts do not count towards the per-order cap. Only refusals at insert were observed.
- **Status.** Draft on insert, Not Started on submit, and Completed, straight from Not Started, once a Manufacture entry for the whole quantity was submitted. Cancelling that Manufacture entry took the Work Order back to Not Started with `produced_qty` 0. `stop_unstop` with Stopped gave Stopped, and with Resumed gave Not Started again. `close_work_order` gave Closed. A Closed Work Order cannot be stopped or resumed (417 `ValidationError`, "Closed Work Order can not be stopped or Re-opened"); a Closed one with nothing produced was cancelled. `validate_cancel` refuses to cancel a Stopped Work Order and one with a submitted Stock Entry, so a Completed Work Order, or a Closed one that produced something, is cancelled only after its Manufacture entries are (read from code).
- **`work_order_qty` on the Sales Order line.** Submitting a Work Order that names the line set the line's `work_order_qty` to 1. It stayed 1 while the Work Order was Stopped and after it was Completed, and went from 1 to 0 when it was cancelled. After a Work Order with nothing produced was Closed it was 0. A Work Order with `sales_order` set and `sales_order_item` empty left every line's `work_order_qty` at 0.
- **Manufacture through the API.** `erpnext.manufacturing.doctype.work_order.work_order.make_stock_entry` with `work_order_id`, `purpose` Manufacture and `qty` returns a draft that inserts. Its additional-cost row "Operating Cost as per Work Order / BOM" had no `expense_account`, and the submit was refused with `ValidationError` "Account is required". A Manufacture entry booked through desk on the site carried the company's expenses-included-in-valuation account on that row; with it set, the entry submitted. That account had been entered on the row: the Company field that fills it, described under [Manufacture entries](#manufacture-entries), was empty. A part whose valuation rate rounded to 0 added a message about "Allow Zero Valuation Rate" without blocking the submit.
- **Sales Order close and reopen.** Closing a Sales Order whose Work Order was Not Started changed neither the Work Order's status nor its `modified`, nor any part's reservation; only the finished item's `reserved_qty` fell. A Manufacture entry against that Work Order inserted and submitted while the order was Closed and completed the Work Order; it could also be cancelled while the order was still Closed. After the order was reopened the Work Order was unchanged, and a second Manufacture entry submitted and completed it.
- **Cancelling a Sales Order** with a submitted Work Order, Not Started or Completed, was refused with `LinkExistsError` (417) naming the Work Order. Once its Work Orders were cancelled, the Completed one after its Manufacture entry was cancelled, the Sales Order could be cancelled.

### Manufacture entries

Observed on 2026-12-25 on the staging ERPNext: ERPNext 16.63.0, Frappe 16.65.0, through the REST API as the connector's own user (Stock, Sales, Accounts and Manufacturing User), with Work Orders set up as above for another HALPI2 variant and `enable_stock_reservation` on in Stock Settings. Setting the Company field was done as Administrator. Statements read from code say so.

- **What `make_stock_entry` returns.** For quantity 1 of a Work Order for 2: the 15 stock parts at their quantities for one unit, each with the Work Order's source warehouse as `s_warehouse`, one row with `is_finished_item` 1 and the finished-goods warehouse as `t_warehouse`, `fg_completed_qty` 1, and one `additional_costs` row with the BOM's operating cost for one unit. Nothing is saved. The answer inserts as it is.
- **Cost account.** The account of the cost rows is the Company's `default_operating_cost_account` (`add_additional_cost` in `bom.py`, read from code). With the field empty the row had no account, and the submit was refused with `ValidationError` "Account is required"; the draft stayed. With it set, the entry submitted and credited that account. The connector's user reads the field through `frappe.client.get_value`, which answers `null` when it is empty.
- **Part of a Work Order.** The entry for 1 of 2 took the Work Order to In Process with `produced_qty` 1, and lowered the finished item's `planned_qty` and each part's `reserved_qty_for_production` by one unit's share. A second entry for 1 completed it.
- **Editing a refused draft.** The row of the part that was short was changed to a substitute part through a `PUT` of `items`. ERPNext set the substitute's rate and kept the cost row. A `PUT` of `docstatus` 1 alone then submitted the draft with the edit and completed the Work Order. The substitute's stock fell, the listed part's did not, and the listed part's reservation for the Work Order was released.
- **Posting time.** A draft without `set_posting_time` is dated when it is submitted, not when it was inserted.
- **Shipping on another order.** With `reserve_stock` 0 on the Work Order, the value the connector's Work Orders got without setting it, the finished unit was not reserved, and it shipped on another Sales Order. With `reserve_stock` 1 the submit made a Stock Reservation Entry for the Work Order's Sales Order: the unit shipped on that order, and another order's Delivery Note was refused.
- **Cancelling after shipping.** Cancelling an entry whose unit had shipped, with no other unit in stock, was refused with `NegativeStockError` naming the Delivery Note's posting time.

Refusals, all HTTP 417. The draft stayed after each refused submit:

| Attempt | Refused at | `exc_type` | Message |
|---|---|---|---|
| a part short of stock | submit | `NegativeStockError` | *n* units of Item *part* needed in Warehouse *warehouse* to complete this transaction. |
| more than the Work Order has left, or any quantity of one Completed by two entries | submit | `StockOverProductionError` | Manufactured Qty (including Process Loss) (*n*) cannot be greater than planned quantity (*m*) in Work Order *name* |
| a Stopped Work Order | submit | `ValidationError` | Transaction not allowed against stopped Work Order *name* |
| a Closed Work Order | submit | `ValidationError` | Transaction not allowed against closed Work Order *name* |
| a Work Order whose only other entry is for its whole quantity, a draft or the submitted one that Completed it | `make_stock_entry` and insert | `DuplicateEntryForWorkOrderError` | Stock Entries already created for Work Order *name*: *entry* |

- **Only one short part is named.** With two parts short, the message named one of them.
- **Drafts block a Work Order.** A draft for the whole quantity, when it is the Work Order's only entry, stops any other from being made or inserted until it is deleted. The check runs in the entry's validation (read from code), so it also applies to entries made in desk. It compares the other live entries' quantity with the Work Order's, but its query is built so that it finds nothing when there are two or more other entries (`check_duplicate_entry_for_work_order`, read from code). A third entry was accepted as a draft and refused at submit with `StockOverProductionError`.
- **A message that blocks nothing.** A part with a zero valuation rate adds "Allow Zero Valuation Rate" text to `_server_messages` of every refused submit, ahead of the reason, so the first message of a refusal is not always its reason. `exception` holds the reason.
- **Names are used again.** Deleting the newest draft frees its number, and the next Stock Entry got the same name. A name recorded for a deleted draft can later belong to another entry.

### Refusals

Each was refused at insert, with HTTP 417 unless noted. Messages are shown without their HTML.

| Work Order | `exc_type` | Message |
|---|---|---|
| against a Closed Sales Order | `InvalidStatusError` | Sales Order *name* status is Closed. |
| against an On Hold Sales Order | `InvalidStatusError` | Sales Order *name* status is On Hold. |
| for an item that is not on the Sales Order, with `sales_order_item` empty or naming another item's line | `ValidationError` | Sales Order *name* is not valid |
| taking the order's Work Order total for the item past its quantity | `OverProductionError` | Cannot produce more Item *item* than Sales Order quantity *qty* *UOM* |
| inserted by a user without Manufacturing User (HTTP 403) | `PermissionError` | User *user* does not have doctype access via role permission for document Work Order |

### The per-order cap

`validate_work_order_against_so` sums the submitted Work Orders that have the Sales Order and the item, whether or not they name a line, leaving out a Production Plan's sub-assembly Work Orders (`production_plan_sub_assembly_item` set), and refuses one that would take the sum past the order's quantity of the item plus the allowance. A Closed Work Order counts at what it produced. Any other counts at its qty less its process loss, but at least at what it produced; the loss is the larger of its recorded `process_loss_qty` (unless `complete_work_order_based_on` is Manufactured Qty) and its Production Plan Item's loss percentage of qty, so a Work Order with no loss and no Production Plan counts at its qty (read from code: `qty_against_sales_order`). Observed with the allowance at 0:

| Order qty | Work Orders already submitted for it | New Work Order | Result |
|---|---|---|---|
| 1 | 1, Not Started, naming the line | 1, naming the line or not | refused |
| 1 | 1, Stopped | 1, naming the line | refused |
| 1 | 1, Completed | 1, naming the line | refused |
| 1 | 1, Closed with nothing produced | 1, naming the line | accepted and submitted |
| 1 | 1, cancelled | 1, naming the line | accepted and submitted |
| 2 | 1, Not Started, `sales_order_item` empty | 2, naming the line | refused |
| 2 | 1, Not Started, `sales_order_item` empty | 1, naming the line | accepted and submitted |
| 2 | that one and 1 naming the line | 1, naming the line or not | refused |

## Not observed

- Commit delay of large reposts on production, the stamp gap when the hourly job runs queued reposts, and stamp gaps under production load.
- An `inventorySetQuantities` call with more than one bad entry: whether the user errors name every bad entry or only the first.
- What ecommerce-integrations does to the Sales Order and Bin when a Shopify order is cancelled or edited before fulfilment.
- Whether DST end actually produces a missed row: the repeated hour is inferred from naive site-local timestamps, not observed.
- `delivery_status` after a failed send, the values Error and Expired, and whether the scheduled flush resends an orphaned Not Sent row.
- Delivery from an outgoing account that does not force its own address as sender, or with an explicit `sender`.
- Cancelling a Delivery Note after its Sales Order is closed.
- A return's `discount_amount` beside Actual tax rows: how ERPNext spreads it over the rows' net amounts and whether it touches the tax rows. The connector's credit note with a discount sets `apply_discount_on` Net Total and checks only its grand total.
- A Pay Payment Entry allocated to only part of a return's outstanding, and two Pay Payment Entries allocated to one return.
- A credit note whose rows link to one original row split at two rates a cent apart, as the connector books a line whose net does not divide by its quantity: the connector returns each unit at no more than the rate of the row it links to.
- Closing a Work Order that has produced part of its quantity: its Bin effects and what it counts towards the per-order cap.
- A Work Order with operations, and a Product Bundle line on the Sales Order.
- Visible times and stamp gaps of Work Order stop, resume, close and cancel.
- A Manufacture entry booked by a user with Stock User and without Manufacturing User.
