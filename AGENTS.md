# AGENTS.md

## Project Overview

`shopify-erpnext-connector` binds Shopify variants to ERPNext Items by SKU, keeps Shopify's available stock in line with ERPNext and books Shopify orders in ERPNext. Inventory sync: a worker loop polls ERPNext, computes sellable stock, pushes it to Shopify and emails the operator about problems through ERPNext. Order booking, enabled by an `[orders]` config section, runs in the same loop: it polls Shopify's orders, books them as Customers, Addresses, Sales Orders, Sales Invoices, Payment Entries and Delivery Notes, reconciles them hourly, and records edits, refunds and cancellations for manual handling without emailing them, or, with refund booking switched on, books refunds and unpaid edit removals as credit notes and refund Payment Entries, and edits that add product units as Sales Order rows with an invoice of their own, closing the Sales Order once they leave Shopify nothing to fulfil. With Work Orders also switched on, it creates and submits a Work Order for each open Sales Order line of a Shopify order for a build-to-order Item that stock and open Work Orders do not cover, never cancels one, and books the Manufacture entries of shipped units that finished stock lacks against its own Work Orders, never against hand-made ones, before their Delivery Note. Product sync is not built. A small HTTP API in the same process serves the operator CLI and the `/metrics` endpoint; there is no separate health endpoint.

Requirements, their status and the phases that would build the rest are in `docs/requirements.md` (R1–R40). Each phase's plan is a GitHub issue, with one issue per implementation unit.

## Development Commands

- `./run sync` — create the virtual environment and install dependencies, including the `dev` extra
- `./run lint` — ruff check and format check
- `./run format` — auto-format with ruff
- `./run typecheck` — ty
- `./run test` — pytest (extra arguments go to pytest)
- `./run clean` — remove caches and build artifacts
- `./run check-fixtures` — under `tests/`, reject `Authorization` and `X-Shopify-Access-Token` header values, Shopify access tokens (`shpat_` and the like), `myshopify.com` hosts other than `example.myshopify.com` and email addresses outside `example.com` and `example.org`; anywhere in the repo, reject the strings in `FIXTURE_DENYLIST` (skipped with a warning when it is unset)
- `./run check-history <base>` — reject `FIXTURE_DENYLIST` strings in the diffs and messages of commits after `<base>`
- `./run build-image` — build the container image locally
- `./run ci-check` — lint, typecheck, test and check-fixtures, as CI runs them

## Configuration

- One non-secret TOML file (`CONNECTOR_CONFIG`, default `/etc/shopify-erpnext-connector/config.toml`) and a secrets directory with one file per secret (`CONNECTOR_SECRETS_DIR`, default `/run/secrets`). See `config.example.toml` and `compose.example.yaml`.
- The environment name, Shopify shop domain, Shopify location ID and ERPNext URL are mandatory: they pin what an environment may talk to.
- Secrets are read only from files. Never add an environment-variable fallback for a secret. The set of secret files is defined in one place, `Secrets` in `config.py`.
- Secret values are `Secret` objects whose `repr` and `str` are redacted. Call `reveal()` only where the value is sent or compared.
- The HTTP API (`api.py`) never logs headers or tokens. Operator endpoints take only operator tokens and the `X-Connector-Environment` header; `/metrics` takes only the metrics token. Each request opens its own store connection, and the API reads worker state and asks for passes only through `Worker`'s public properties and `request_pass`/`wait_for_pass`. A mutation that waits for a pass (`/push`, `/rerun`, `/order/rerun`) waits after releasing the writer lock, since the pass needs it. `/order/accept` reads ERPNext through the worker's client under the writer lock but before its transaction opens, within a deadline, so SQLite's write lock is never held across an upstream call.
- Mutations are `POST` routes with identifiers in a JSON body. Each runs in one store transaction with its audit row. A mutation that changes pass inputs or bindings, or asks for a pass, also runs under `Worker.writer_lock` with a bounded wait. `/dry-run` writes only the settings row, which a pass reads once at its start, so it skips the lock and takes effect from the next pass; a mutation that changes something writes exactly one audit row (operator name, stable action name, JSON detail). The CLI refuses a mutation against production unless `--env production` is on the command line.

## Conventions

- Python 3.11, `src/` layout, strict typing with ty.
- This repo is public. Never write real hostnames, domains, IP addresses, internal URLs or account names into it, including tests and examples. Use placeholders such as `example.myshopify.com` and `erpnext.example.com`.
- Test fixtures are synthetic or scrubbed: placeholder hosts, no auth headers, and customer and address fields only synthetic (invented names, `example.com` or `example.org` email addresses). `./run check-fixtures` enforces part of this in CI.
- Tests of the API's authentication send `Authorization` headers carrying placeholder tokens (`test-...`). They name the header through an `AUTH_HEADER` constant, which `./run check-fixtures` does not match; never put a real token in one.

## Documentation

- `README.md`: what the connector does, whether it fits, how it works, links to the rest.
- `docs/install.md`: installation, ERPNext and Shopify setup, configuration, deployment.
- `docs/go-live.md`: dry-run, cutover, rollback.
- `docs/operations.md`: problems and notices, the operator CLI, metrics, backups, credential rotation.
- `docs/upgrade-and-rollback.md`: upgrading and rolling back a deployment.
- `docs/reference.md`: HTTP API, start-up checks, exit codes.
- `docs/requirements.md`: requirements R1–R40 with their status, and the future phases.
- `docs/erpnext-semantics.md`, `docs/shopify-order-semantics.md`: observed ERPNext and Shopify behaviour the code relies on.

A change to anything a user configures, runs or observes updates the page that describes it in the same PR: config keys, CLI commands and flags, API routes, metrics, problem kinds, exit codes, start-up checks, required ERPNext roles, fields and records, and Shopify scopes. A change that makes a requirement built, partly built or obsolete updates `docs/requirements.md`. Docs describe the current state, never delivery history. `tests/test_docs_coverage.py` fails when a CLI command, config key, metric name or problem kind is not mentioned in `README.md` or `docs/`.

## Review

A PR that changes something listed under Documentation without the matching documentation change is a P2 finding.
