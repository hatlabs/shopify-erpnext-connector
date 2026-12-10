"""Problem emails, sent and tracked through ERPNext.

Emails go out through ERPNext's whitelisted `make` method, so the connector
holds no SMTP credential. The API user cannot read Email Queue, so delivery is
read from the Communication's `delivery_status` by name. Emails are not filed
against an Item: Frappe would add a "Leave this conversation" link whose click
silently drops the operator from every later email filed against that Item.

A send whose outcome is unknown, or whose Communication ended in Error or
Expired, is retried on a later pass. A failed `make` can have committed its
Communication before answering, so a retry may duplicate the email; that is
accepted. Attempts are bounded per problem version and spaced apart, so a
broken mail account does not repeat the email every pass. A stock shortfall
is not emailed until its delay is over (`email_waits`).
"""

import html
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from shopify_erpnext_connector.config import Config, Environment
from shopify_erpnext_connector.erpnext import (
    ErpNextClient,
    ErpNextError,
    ErpNextTransportError,
)
from shopify_erpnext_connector.problems import (
    CLI_NAME,
    EVENT_KEY_DETAIL,
    ProblemKind,
    StoredProblem,
    email_waits,
    forget_communication,
    order_command,
    problem_key,
    record_communication,
    record_delivered,
    record_send_attempt,
    show_command,
    unsent_emails,
)
from shopify_erpnext_connector.store import utc_timestamp

MAKE_METHOD = "frappe.core.doctype.communication.email.make"
# Read replaces Sent when the recipient opens the email and the mail account
# tracks email status.
DELIVERED = frozenset({"Sent", "Read"})
# Statuses after which ERPNext no longer tries to deliver.
GIVEN_UP = frozenset({"Error", "Expired"})
MAX_EMAIL_ATTEMPTS = 3
EMAIL_RETRY_INTERVAL = timedelta(hours=1)

_log = logging.getLogger(__name__)


_CLOSES_BY_ITSELF = (
    "The problem closes by itself once the connector's check passes; "
    "no email is sent when it closes."
)
_EVENT_KEY_PLACEHOLDER = "EVENT-KEY"
_REASON_PLACEHOLDER = "TEXT"


@dataclass(frozen=True)
class KindText:
    """A kind's email texts. `rerun`, `skip` and `accept` add the order
    commands that retry the order, skip its halted event and accept its
    documents as they stand in ERPNext; the problem's subject is then the
    order ID."""

    title: str
    subject_label: str
    what_is_wrong: str
    what_to_do: str
    closing: str = _CLOSES_BY_ITSELF
    rerun: bool = False
    skip: bool = False
    accept: bool = False


KIND_TEXTS: dict[ProblemKind, KindText] = {
    ProblemKind.UNBOUND_SKU: KindText(
        title="Unbound Shopify variant",
        subject_label="Shopify variant",
        what_is_wrong=(
            "The variant's SKU matches no ERPNext Item, so the connector does "
            "not sync its stock and leaves its Shopify quantity as it is."
        ),
        what_to_do=(
            "Set the variant's SKU in Shopify to the item code of its ERPNext "
            "Item, or create the Item."
        ),
    ),
    ProblemKind.AMBIGUOUS_SKU: KindText(
        title="Ambiguous SKU",
        subject_label="Shopify variant",
        what_is_wrong=(
            "The variant's SKU cannot be bound to exactly one stock Item: "
            "another variant has the same SKU, the SKU differs from an item "
            "code only in case or spacing, or the matching Item is a template, "
            "disabled or not a stock item. Its stock is not synced."
        ),
        what_to_do=(
            "Give each variant a unique SKU equal to the item code of one "
            "enabled stock Item."
        ),
    ),
    ProblemKind.CHANGED_SKU: KindText(
        title="Changed SKU on a bound variant",
        subject_label="Shopify variant",
        what_is_wrong=(
            "The variant's SKU changed since it was bound, so the connector "
            "dropped the binding and stopped syncing its stock."
        ),
        what_to_do=(
            "Restore the old SKU, or confirm that the new SKU is the item code "
            "of the right ERPNext Item."
        ),
    ),
    ProblemKind.UNMIRRORED_ORDER: KindText(
        title="Shopify order without a matching Sales Order",
        subject_label="Shopify order",
        what_is_wrong=(
            "Lines of this order have no matching ERPNext Sales Order lines "
            "after the grace period. Their units stay subtracted from the "
            "stock pushed to Shopify until this is fixed."
        ),
        what_to_do=(
            "If the order was created after the order cutover, the connector "
            "makes its Sales Order but has not taken the order in yet: check "
            "the connector's status for order mode off or order intake stopped. "
            "If it was created before, or orders are not configured, check "
            "that it has a submitted Sales Order, not Closed or On Hold, with "
            "the order's ID in shopify_order_id and lines for the bound Items "
            "in the connector's warehouse; create or correct it."
        ),
    ),
    ProblemKind.OVERSELL: KindText(
        title="Orders exceed stock",
        subject_label="Shopify variant",
        what_is_wrong=(
            "Open orders need more units than are in stock or planned in production."
        ),
        what_to_do=(
            "Build or receive the missing units, or tell the affected "
            "customers about the delay."
        ),
    ),
    ProblemKind.STALE_PUSH: KindText(
        title="Stock not pushed to Shopify",
        subject_label="Shopify location",
        what_is_wrong=(
            "The connector has not managed to push the stock of the listed "
            "variants to Shopify in time, so Shopify may show wrong quantities "
            "for them. One email covers all of them; the list and count are "
            "as of when it was sent and the problem stays open until every "
            "variant is pushed."
        ),
        what_to_do=(
            "Check whether Shopify and ERPNext are reachable and what the "
            "connector's log and the variants' push history show."
        ),
    ),
    ProblemKind.ORDER_ACCESS: KindText(
        title="Shopify withholds order data",
        subject_label="Shopify shop",
        what_is_wrong=(
            "Shopify returned orders without their customer fields, so the "
            "connector stopped reading orders. Inventory sync continues."
        ),
        what_to_do=(
            "Check the app's access scopes and its approval for protected "
            "customer data (name, email, address) in the Shopify Partner "
            "Dashboard."
        ),
    ),
    ProblemKind.ERPNEXT_FIRST_ORDER: KindText(
        title="ERPNext-first order without its Sales Order",
        subject_label="Shopify order",
        what_is_wrong=(
            "The order is tagged as created in ERPNext first, so the "
            "connector books nothing for it, but the Sales Order the tag names "
            "is missing, belongs to another Shopify order, or the order has "
            "more than one such tag or has lost its tag. An order that lost "
            "its tag stays ERPNext-first: the connector will not book it."
        ),
        what_to_do=(
            "Correct the tag to name this order's Sales Order, or set the "
            "Sales Order's Shopify order ID."
        ),
    ),
    ProblemKind.ORDER_UNREADABLE: KindText(
        title="Shopify order the connector cannot read",
        subject_label="Shopify order",
        what_is_wrong=(
            "The connector could not read this order whole, so it recorded "
            "nothing for it and went on with later orders. It reads the order "
            "again on every poll and closes this problem once a read succeeds."
        ),
        what_to_do=(
            "Handle the order in ERPNext by hand. If the reason is a response "
            "the connector did not expect, report it to the connector's "
            "maintainers."
        ),
    ),
    ProblemKind.ORDER_EVENT_FAILED: KindText(
        title="Shopify order not booked in ERPNext",
        subject_label="Shopify order",
        what_is_wrong=(
            "The connector could not book the listed event of this order in "
            "ERPNext, so the order's later payments wait. It tries again at "
            "growing intervals and closes this problem once the event is "
            "booked."
        ),
        what_to_do=(
            "Fix what the reason names: bind the SKU to a sales Item, or "
            "correct the draft or master data in ERPNext. The connector books "
            "the order itself once the cause is gone. Do not book it by hand "
            "while this problem is open: the connector would book it twice. "
            "The connector's record of the order shows what it wrote so far. "
            "Once the cause is fixed, the re-run command below retries the "
            "order at once instead of at its next retry."
        ),
        rerun=True,
    ),
    ProblemKind.ORDER_EVENT_HALTED: KindText(
        title="Shopify order the connector stopped booking",
        subject_label="Shopify order",
        what_is_wrong=(
            "The connector stopped booking the listed event of this order in "
            "ERPNext and will not retry it by itself, since a retry could write a "
            "second document. None of the order's later events is booked."
        ),
        what_to_do=(
            "Compare the order's documents in ERPNext with the connector's "
            "record of the order, which shows what it wrote so far. If the "
            "cause can be fixed in ERPNext, fix it and run the re-run command "
            "below: the connector books the event from where it stopped. "
            "Otherwise finish booking the event by hand in ERPNext, then run "
            "the skip command below for the halted event, giving the reason; "
            "the connector then books the order's later events. If the halted "
            "event is the order's placement, the skip command skips the "
            "order's other events too, now and later: book its payments and "
            "deliveries by hand as well. After "
            "booking the event by hand, use the skip command, never the "
            "re-run command."
        ),
        closing=(
            "The problem closes once the re-run command books the event or the "
            "skip command marks it skipped; no email is sent when it closes."
        ),
        rerun=True,
        skip=True,
    ),
    ProblemKind.ORDER_DELIVERY_FAILED: KindText(
        title="Shopify fulfillment without a Delivery Note",
        subject_label="Shopify order",
        what_is_wrong=(
            "The connector could not make the Delivery Note for the listed "
            "fulfillment of this order, so the order's later fulfillments "
            "wait. Its payments are still booked, possibly only at the "
            "order's next retry. It tries again at growing intervals and "
            "closes this problem once the Delivery Note is submitted."
        ),
        what_to_do=(
            "Fix what the reason names, or submit the Delivery Note by hand "
            "with the fulfillment's ID in its Shopify fulfillment ID field: "
            "the connector then makes none. Never leave two live Delivery "
            "Notes for one fulfillment. Once the cause is fixed, the re-run "
            "command below retries the order at once instead of at its next "
            "retry."
        ),
        rerun=True,
    ),
    ProblemKind.ORDER_STOCK_SHORTFALL: KindText(
        title="Shopify fulfillment waits for stock in ERPNext",
        subject_label="Shopify order",
        what_is_wrong=(
            "ERPNext refused the Delivery Note of a Shopify fulfillment of "
            "this order: the warehouse has too little stock booked for it. "
            "The connector keeps its draft, tries again at growing intervals "
            "and closes this problem once the Delivery Note is submitted. The "
            "order's later fulfillments wait. Its payments are still booked, "
            "possibly only at the order's next retry."
        ),
        what_to_do=(
            "Book the missing stock in ERPNext, such as a finished build. If "
            "the goods were shipped from elsewhere, submit a Delivery Note "
            "carrying the fulfillment's ID by hand; the connector then deletes "
            "its draft."
        ),
    ),
    ProblemKind.ORDER_DIVERGED: KindText(
        title="Shopify order's ERPNext documents changed",
        subject_label="Shopify order",
        what_is_wrong=(
            "Reconciliation found that documents the connector booked for this "
            "order are missing, cancelled or not submitted in ERPNext, or that "
            "their totals no longer equal those the connector booked from "
            "Shopify or, after an operator accepted the order's documents, "
            "those accepted. The listed documents say what differs. The "
            "connector does not book an event again once it is booked."
        ),
        what_to_do=(
            "Compare the listed documents with the Shopify order and the "
            "connector's record of the order, and restore what was changed "
            "by mistake. Correct an invoice with a credit note and a new "
            "invoice rather than by cancelling it: that leaves the booked "
            "documents as they were. If a booked document was changed on "
            "purpose, accept the documents as they now stand with the "
            "order-accept command below: "
            "reconciliation then compares with them, and later payments and "
            "deliveries are booked against the accepted Sales Order and Sales "
            "Invoice."
        ),
        closing=(
            "The problem closes by itself once the connector's check passes, "
            "or when the accept command accepts the documents; no email is "
            "sent when it closes."
        ),
        accept=True,
    ),
    ProblemKind.ORPHANED_SALES_ORDER: KindText(
        title="Sales Order whose Shopify order is gone",
        subject_label="Sales Order",
        what_is_wrong=(
            "This open Sales Order carries the connector's key, but its "
            "Shopify order is not one the connector booked, or no longer "
            "exists in Shopify. Its undelivered lines still reserve stock."
        ),
        what_to_do=(
            "Check the Sales Order against Shopify. If its order is gone, "
            "close the Sales Order in ERPNext and settle its invoice and "
            "payments by hand."
        ),
    ),
    ProblemKind.ORDER_VAT_ID: KindText(
        title="Zero-VAT EU order without a valid VAT ID",
        subject_label="Shopify order",
        what_is_wrong=(
            "The order goes to an EU country and carries no VAT, but has no "
            "VAT ID, or one that fails validation, to justify the reverse "
            "charge. The connector booked it as Shopify charged it."
        ),
        what_to_do=(
            "Check the buyer's VAT ID. If VAT should have been charged, "
            "correct it in ERPNext with a credit note and a new invoice, "
            "without cancelling the connector's invoice. This notice closes "
            "once it has been emailed."
        ),
    ),
    ProblemKind.ORDER_PAYMENT_FAILED: KindText(
        title="Shopify payment failed or voided",
        subject_label="Shopify event",
        what_is_wrong=(
            "A payment of this order failed or was voided in Shopify, so the "
            "connector booked no payment for it and the order's invoice may "
            "stay unpaid."
        ),
        what_to_do=(
            "Check the order's payment in Shopify and follow up with the "
            "buyer. This notice closes once it has been emailed."
        ),
    ),
    ProblemKind.ORDER_FULFILLMENT_CANCELLED: KindText(
        title="Shopify fulfillment cancelled after its Delivery Note",
        subject_label="Shopify event",
        what_is_wrong=(
            "A fulfillment of this order was cancelled in Shopify after its "
            "Delivery Note was submitted in ERPNext. The connector does not "
            "cancel Delivery Notes."
        ),
        what_to_do=(
            "Check whether the goods left the warehouse. If they did not, "
            "cancel the listed Delivery Note in ERPNext by hand. If they did "
            "and a new Shopify fulfillment replaces this one, cancel the "
            "listed Delivery Note too: the connector then makes the new "
            "fulfillment's Delivery Note. Do not amend it instead: the amended "
            "copy of a Delivery Note the connector made keeps its key, which "
            "ERPNext refuses as a duplicate. This notice closes once it has "
            "been emailed."
        ),
    ),
    ProblemKind.PRE_CUTOVER_ORDER_EVENT: KindText(
        title="Change to an order placed before the cutover",
        subject_label="Shopify event",
        what_is_wrong=(
            "An order placed before the connector took over orders was "
            "edited, refunded, cancelled or fulfilled. The connector does not "
            "change ERPNext for such orders."
        ),
        what_to_do=(
            "Apply the listed changes to the order's ERPNext documents by "
            "hand. This notice closes once it has been emailed."
        ),
    ),
    ProblemKind.MANUAL_ORDER_EVENT: KindText(
        title="Order change needs manual handling",
        subject_label="Shopify event",
        what_is_wrong=(
            "The order was edited, refunded or cancelled in Shopify. The "
            "connector does not yet apply such changes to ERPNext."
        ),
        what_to_do=(
            "Apply the listed changes to the order's ERPNext documents by "
            "hand. This notice closes once it has been emailed."
        ),
    ),
}


def send_pending(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    config: Config,
    now: datetime,
) -> None:
    """Send or confirm the email of every open problem not yet Sent.

    With sending disabled nothing is sent and the emails stay pending.
    """
    if not config.email.enabled:
        return
    for problem in unsent_emails(connection):
        key = problem_key(problem.kind, problem.subject)
        try:
            _advance(connection, erpnext, config, problem, now)
        except ErpNextTransportError:
            _log.warning("ERPNext unreachable; problem emails wait for a later pass")
            return
        except ErpNextError as error:
            _log.warning("problem email for %s not sent: %s", key, error)


def render_subject(problem: StoredProblem, environment: Environment) -> str:
    text = KIND_TEXTS[problem.kind]
    return f"[{environment}] {text.title}: {html.escape(problem.subject)}"


def render_body(problem: StoredProblem, environment: Environment) -> str:
    text = KIND_TEXTS[problem.kind]
    rows = [(text.subject_label, problem.subject), *problem.details.items()]
    table = "\n".join(
        f'<tr><th align="left">{html.escape(label)}</th>'
        f"<td>{html.escape(value)}</td></tr>"
        for label, value in rows
    )
    commands = [("Details", show_command(problem.kind, problem.subject, environment))]
    if text.rerun:
        rerun = order_command("order-rerun", problem.subject, environment)
        commands.append(("Re-run", rerun))
    if text.skip:
        event = problem.details.get(EVENT_KEY_DETAIL, _EVENT_KEY_PLACEHOLDER)
        skip = order_command(
            "order-skip",
            problem.subject,
            environment,
            event,
            "--reason",
            _REASON_PLACEHOLDER,
        )
        commands.append(("Skip the halted event", skip))
    if text.accept:
        accept = order_command("order-accept", problem.subject, environment)
        commands.append(("Accept a deliberate correction", accept))
    lines = "".join(
        f"<p>{label}: <code>{html.escape(command)}</code></p>\n"
        for label, command in commands
    )
    return (
        f"<p>{CLI_NAME} ({environment}) found a problem: "
        f"<strong>{text.title}</strong>.</p>\n"
        f"<table>\n{table}\n</table>\n"
        f"<p><strong>What is wrong:</strong> {text.what_is_wrong}</p>\n"
        f"<p><strong>What to do:</strong> {text.what_to_do}</p>\n"
        f"{lines}"
        f"<p>{text.closing}</p>"
    )


def _advance(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    config: Config,
    problem: StoredProblem,
    now: datetime,
) -> None:
    name = problem.communication_name
    if name is None:
        if not _may_send(problem, config, now):
            return
        name = _send(connection, erpnext, config, problem, now)
    status = erpnext.get_doc("Communication", name).get("delivery_status")
    if status in DELIVERED:
        record_delivered(connection, problem)
    elif status in GIVEN_UP:
        forget_communication(connection, problem)


def _may_send(problem: StoredProblem, config: Config, now: datetime) -> bool:
    if problem.email_attempts >= MAX_EMAIL_ATTEMPTS:
        return False
    if email_waits(problem, config.orders, now):
        return False
    last = problem.last_email_attempt_at
    # Stored timestamps are fixed-width UTC, so they order as strings.
    return last is None or last <= utc_timestamp(now - EMAIL_RETRY_INTERVAL)


def _send(
    connection: sqlite3.Connection,
    erpnext: ErpNextClient,
    config: Config,
    problem: StoredProblem,
    now: datetime,
) -> str:
    # Counted before the call, so a send that fails or never returns uses up
    # an attempt too.
    record_send_attempt(connection, problem, now)
    data: dict[str, object] = {
        "recipients": config.email.recipient,
        "sender": config.email.sender,
        "subject": render_subject(problem, config.environment),
        "content": render_body(problem, config.environment),
        "communication_medium": "Email",
        "sent_or_received": "Sent",
        "send_email": 1,
        # Send within the request, as verified on staging, so the status is
        # usually final by the time `make` answers.
        "now": 1,
    }
    message = erpnext.call_method(MAKE_METHOD, data)
    name = message.get("name") if isinstance(message, dict) else None
    if not isinstance(name, str) or not name:
        raise ErpNextError(f"{MAKE_METHOD}: no Communication name in the response")
    record_communication(connection, problem, name)
    return name
