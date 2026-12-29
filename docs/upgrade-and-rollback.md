# Upgrade and rollback

## Images

A push to the main branch publishes an image to `ghcr.io/hatlabs/shopify-erpnext-connector`, tagged `sha-<short commit>` and `latest`; a push followed quickly by another may get no image of its own. Pin a `sha-` tag in the Compose file, so that a deployment runs a known version and can go back to the one before.

## Store compatibility

The store's schema has a version, kept in the SQLite file. Each connector version knows a list of migrations and applies the ones the store lacks when it starts, each in its own transaction, before anything else runs. A migration that fails is rolled back and the connector exits with `cannot open the store ...: migration N failed`.

Migrations only go forward. A connector refuses a store whose schema is newer than it knows, with `database schema version N is newer than this connector supports (M)`, and exits. So once a newer version has started on a store, an older version can run again only from a copy of the store made before the upgrade.

The configuration is checked the same strict way in both directions: a connector refuses a key it does not know, so a configuration that uses a key added in a newer version must drop it before an older version starts.

## Upgrading

1. Read the changes between the running version and the new one for configuration keys, required ERPNext fields or roles and Shopify scopes that changed.
2. Upgrade the operator CLI on each operator's machine to the new version, the commit of the image's `sha-` tag: `uv tool install --force git+https://github.com/hatlabs/shopify-erpnext-connector@<commit>`. A CLI older than the connector may not show what the connector added; a CLI newer than the connector shows `Order mode: unknown`, `Refund booking: unknown` or `Work Orders: unknown` in `status` for a connector that does not report it, and `order-mode on --cutover` fails rather than report a cutover the connector did not apply.
3. Run [`create-fields`](install.md#custom-fields) from that CLI against the site before starting the new version; an older CLI's `create-fields` does not know the fields a newer version added. It creates the custom fields the new version requires and leaves those in place alone; creating them first is safe, since the running version does not read them. Start-up refuses a site that lacks one, naming the field and `create-fields`; with an `[orders]` section that includes the fields only Work Orders use, whether or not they are on. While Work Orders are on, start-up also requires what [`work-orders on`](go-live.md#work-orders) checks: the permissions on Work Order and Stock Entry and the Company's Default Operating Cost Account. Set those before the new version starts too: a connector that does not start cannot be told `work-orders off`.
4. Stop the connector and copy the store: `docker compose stop connector`, then copy the whole store volume, or at least `connector.sqlite3` and any `connector.sqlite3-wal` beside it. The daily backups in `backups/` also serve, but they can be up to a day old.
5. Set the new image tag in the Compose file and run `docker compose up -d`.
6. Check the log for the start-up checks, then `status` and `problems`. The first pass after a start is a full pass.

The connector stops after finishing its current pass, so an upgrade does not cut a pass short unless the pass outlasts the Compose file's `stop_grace_period`. Every document the connector writes in ERPNext carries its `connector_key`, so a write cut short is found by its key on the next pass rather than written twice.

## Rolling back

Set the previous image tag and run `docker compose up -d`, then install the operator CLI of that commit on each operator's machine, as step 2 of [Upgrading](#upgrading) does.

- Custom fields the newer version needed stay in ERPNext; an older version does not read them.
- If the newer version added no migration, the older one starts on the store as it is, and nothing is lost.
- If it did, the older one refuses the store and exits. Stop the connector, replace `connector.sqlite3` with the copy made before the upgrade, replace `connector.sqlite3-wal` with the copy's or delete it if the copy has none, since the one left there holds the newer version's migration, delete `connector.sqlite3-shm` if it exists, keep the owner uid 10001, and start the older version on it. If the copy is a daily backup instead, restore it as [Backups](operations.md#backups) describes. The restored store has forgotten what happened since the copy: the connector re-reads stock and orders and finds the documents it booked meanwhile by their keys, but operator commands run since the copy must be repeated, an `order-mode on` that set a cutover as `order-mode on --cutover <that cutover>`. A copy made before an `order-mode off` cannot be brought back to the same ownership periods, as [Backups](operations.md#backups) explains.
- Sales Orders the newer version closed stay Closed. A version without the close check closes and reopens no Sales Order, so a fulfillment of such an order booked or cancelled after the rollback fails as `order_delivery_failed`: ERPNext neither takes nor cancels a Delivery Note against a Closed Sales Order.
- A version that does not book builds leaves each shipment short of finished stock waiting until its Manufacture entry is booked in ERPNext. The entries already booked stay, and so do the drafts ERPNext refused, which hold their Work Order's units until they are submitted or deleted there.
- A version without refund booking records every later edit, refund and cancellation as `manual` again. Its store has no refund booking switch, so a store the newer version migrated is refused, as above.
