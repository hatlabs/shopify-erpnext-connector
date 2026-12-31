# shopify-erpnext-connector

Keeps a Shopify store's stock in line with ERPNext and books Shopify orders in ERPNext.

**Status:** inventory sync and order booking are in production use; product sync is not built.

## What it does

- **Inventory sync.** The connector binds each Shopify variant to the ERPNext Item whose item code equals the variant's SKU, computes how many units of it can be sold, and sets that as the variant's available quantity at one Shopify location. Sellable stock is the Item's stock in one ERPNext warehouse, less what Sales Orders and Work Orders have reserved there, less the open Shopify orders that have no Sales Order yet. An Item marked build-to-order also sells what the parts of its default BOM allow, from one pool of parts shared with the other build-to-order Items and with the parts sold on their own. It reports variants it cannot bind, orders that need more than there is, and pushes that fail.
- **Order booking**, when the configuration has an `[orders]` section and an operator turns it on. Each Shopify order placed from then on becomes a Customer and its Addresses, a submitted Sales Order and Sales Invoice, a Payment Entry for each payment and a Delivery Note for each fulfillment, cancelled again if Shopify cancels the fulfillment. With refund booking also on, each refund becomes a credit note against each invoice it returns units from and each refund payment a Payment Entry, an edit that only removes units from an unpaid order a credit note, and an edit that adds product units an addition to the Sales Order with an invoice of its own. Other edits, refunds and cancellations, and the fulfillments of orders placed before order booking was turned on, are not booked: those that happen while order booking is on are recorded in the order's record and raise no problem, the rest are skipped, and all are left to the operator to correct in ERPNext. Every hour the connector also checks that what it booked is still in ERPNext as it booked it.
- **Work Orders**, when order booking is on and an operator switches them on. Each open Sales Order line of a Shopify order for a build-to-order Item that finished stock and open Work Orders do not cover gets a submitted Work Order for the shortfall, built from all levels of the Item's default BOM. When such an order ships and finished stock does not cover it, the connector books the Manufacture entry of the missing units against its own Work Orders, before the Delivery Note; it never books a Work Order made by hand. It never cancels a Work Order: those of a closed order serve the next one.
- **Problem email.** Everything else that needs a person is recorded as a problem and emailed through ERPNext's own email setup, so the connector holds no mail credentials. An email is written for a reader who may not know the connector, such as a support service: it names the Shopify and ERPNext records involved and says how the problem resolves as facts about ERPNext, Shopify and the connector, never as steps to do by hand.
- **Operator CLI.** A command-line tool shows the connector's state and problems and lets an operator push stock, retry orders, switch modes and accept corrections.

Product data (titles, prices, images) is not synced in either direction.

## Does it fit?

The connector was built for one shop and makes choices that suit it. It fits if all of these hold:

- **ERPNext v16.** It is developed and tested against ERPNext and Frappe 16. Other versions are untested.
- **One warehouse, one location, one company.** Stock comes from one ERPNext warehouse and goes to one Shopify location; orders are booked in one ERPNext company.
- **SKU equals item code.** A variant binds only to an enabled stock Item, not a template, whose item code equals its SKU exactly. Only variants of active or unlisted products with inventory tracking on are synced.
- **An EU seller, for order booking.** The configuration must name a VAT account for each of the 27 EU member states, and an order that carries tax but ships outside the EU is not booked. Orders to non-EU destinations without tax are booked.
- **One currency per order.** An order whose amounts are in more than one currency is not booked. Documents are booked in the shop's currency as Shopify reports it; the connector sets no exchange rate.
- **Plain orders.** An order with a gift card, a tip, a duty, a custom item without a variant, or a SKU not bound to an Item is not booked: it is reported as a problem. The connector books it once its SKUs are bound, and never books one with the others.
- **Refunds, edits and cancellations by hand, unless refund booking is on.** Without it the connector records them in the order's record without emailing them and books no credit note or refund for them. With it, it books refunds and edits that only remove units of unpaid orders as credit notes and refund Payment Entries, and edits that add product units on the Sales Order and an invoice of their own, and records the rest the same way. Either way, once they leave Shopify nothing to fulfil on an order, it closes the order's Sales Order, which releases the stock it reserves.
- **Two environments.** Each connector is `staging` or `production`; there is no third name.
- **Docker Compose with Caddy in front.** The example deployment runs the connector and Caddy with Docker Compose. Caddy serves the operator API over TLS with a certificate read from files, issued elsewhere.
- **Polling, outbound only.** The connector polls ERPNext and Shopify; neither calls it. Only operators and monitoring connect to it.

## How it works

The connector is one process: a worker loop and a small HTTP API for the CLI and monitoring. It keeps its state in a SQLite file.

The worker runs **passes**, one every few seconds (5 by default). A pass reads the ERPNext Bins (an Item's stock per warehouse) changed since the last pass, recomputes the bound variants of those Items and pushes each value that differs from Shopify's. A **full pass**, at start, hourly and on some operator commands, also re-reads every Shopify variant and ERPNext Item to refresh the bindings, recomputes every bound variant, and with order booking on, re-checks recent and unfinished orders against ERPNext.

With order booking on, each pass first reads the Shopify orders changed since the last read into an **event ledger**: one entry per placement, payment, fulfillment, edit, refund and cancellation. It then books the pending entries of the orders it owns in ERPNext. With Work Orders also on, a pass that sees a build-to-order Item's stock change, and every full pass, makes the Work Orders its open Sales Orders need before computing stock, and booking a fulfillment that stock does not cover also books its builds.

What it writes:

- **Shopify:** only the available quantity of bound variants at the configured location.
- **ERPNext:** with order booking, the Customers, Addresses, Sales Orders, Sales Invoices, Payment Entries and Delivery Notes of the orders it owns, and with Work Orders on, the Work Orders open Sales Orders need and the Manufacture entries of units shipped before they were booked as built, each marked with a `connector_key` field so it is written once; and problem emails as Communications.
- **Its own store:** bindings, push history, the order ledger, problems and an audit log of operator commands.

A new store starts in **dry-run**: the connector computes and records what it would push but writes nothing to Shopify until an operator turns dry-run off. Order booking starts off.

## Documentation

- [Installation and setup](docs/install.md): ERPNext and Shopify setup, configuration and deployment.
- [Going live](docs/go-live.md): dry-run, taking over stock and orders from another system, and rolling back.
- [Operations](docs/operations.md): problems and notices, the operator CLI, metrics, backups, credential rotation and retention.
- [Upgrade and rollback](docs/upgrade-and-rollback.md): moving to a new image and back.
- [Reference](docs/reference.md): the HTTP API, the start-up checks and exit codes.

Background notes, for maintainers: [requirements](docs/requirements.md), [ERPNext semantics](docs/erpnext-semantics.md) and [Shopify order semantics](docs/shopify-order-semantics.md).

## Development

Requires [uv](https://docs.astral.sh/uv/).

```bash
./run sync       # create .venv with the dev extra
./run ci-check   # lint, typecheck, tests and the fixture check
./run help       # list all commands
```

## License

[AGPL-3.0](LICENSE)
