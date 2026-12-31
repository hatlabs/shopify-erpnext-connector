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
is not emailed until its delay is over, unless Work Orders are on and it needs
something else than hand-made ones being booked (`email_waits`).

An email is read by someone who may not know the connector, such as a support
service, so it says what the connector is and states how the problem resolves
as facts about ERPNext, Shopify and the connector, never as manual steps.
"""

import html
import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta

from shopify_erpnext_connector.booking import UNANSWERED_ALERT_AFTER
from shopify_erpnext_connector.config import Config, Environment
from shopify_erpnext_connector.erpnext import (
    ErpNextClient,
    ErpNextError,
    ErpNextTransportError,
)
from shopify_erpnext_connector.intake import (
    FULFILLMENT_LIMIT,
    FULFILLMENT_LINE_LIMIT,
    LINE_ITEM_LIMIT,
    REFUND_LIMIT,
    REFUND_TRANSACTION_LIMIT,
    TRANSACTION_LIMIT,
)
from shopify_erpnext_connector.problems import (
    CLI_NAME,
    EVENT_KEY_DETAIL,
    ORDER_SUBJECT_KINDS,
    VARIANT_SUBJECT_KINDS,
    ProblemKind,
    StoredProblem,
    email_waits,
    forget_communication,
    order_command,
    problem_key,
    record_command,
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
OPERATIONS_URL = (
    "https://github.com/hatlabs/shopify-erpnext-connector/blob/main/docs/operations.md"
)

_log = logging.getLogger(__name__)


_CLOSES_BY_ITSELF = (
    "The problem closes by itself once the connector's check passes; "
    "no email is sent when it closes."
)
_EVENT_KEY_PLACEHOLDER = "EVENT-KEY"
_REASON_PLACEHOLDER = "TEXT"
_FULL_PASS = (
    "The connector checks on every full pass, hourly or when rerun asks for one"
)
_LEFT_AS_IT_IS = "Until it binds, the variant's Shopify quantity is left as it is."


@dataclass(frozen=True)
class KindText:
    """A kind's email texts. `how_it_resolves` states what in ERPNext or
    Shopify lets the connector go on, what it then does by itself, the
    commands it accepts and what would make things worse. `rerun`, `skip` and
    `accept` add the order commands that retry the order, skip its halted
    event and accept its documents as they stand in ERPNext; the problem's
    subject is then the order ID."""

    title: str
    subject_label: str
    what_is_wrong: str
    how_it_resolves: str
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
        how_it_resolves=(
            "The variant binds once its SKU in Shopify equals the item code of "
            "exactly one enabled, non-template stock Item in ERPNext. "
            f"{_FULL_PASS}, and from then on syncs the variant's stock. "
            f"{_LEFT_AS_IT_IS}"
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
        how_it_resolves=(
            "The variant binds once no other variant has its SKU and the SKU "
            "equals the item code of exactly one enabled, non-template stock "
            f"Item. {_FULL_PASS}, and from then on syncs the variant's stock. "
            f"{_LEFT_AS_IT_IS}"
        ),
    ),
    ProblemKind.CHANGED_SKU: KindText(
        title="Changed SKU on a bound variant",
        subject_label="Shopify variant",
        what_is_wrong=(
            "The variant's SKU changed since it was bound, so the connector "
            "dropped the binding and stopped syncing its stock."
        ),
        how_it_resolves=(
            "The binding returns once the variant's SKU equals the bound "
            "Item's code again. A new SKU binds once bindings "
            "accept-sku-change accepts it and it equals the item code of "
            "exactly one enabled, non-template stock Item. The connector "
            "checks on every full pass, hourly or when rerun or bindings "
            f"accept-sku-change asks for one. {_LEFT_AS_IT_IS}"
        ),
    ),
    ProblemKind.UNMIRRORED_ORDER: KindText(
        title="Shopify order without a matching Sales Order",
        subject_label="Shopify order",
        what_is_wrong=(
            "Lines of this order have no matching ERPNext Sales Order lines "
            "after the grace period. Their units stay subtracted from the "
            "stock pushed to Shopify until they match."
        ),
        how_it_resolves=(
            "The problem closes once each listed line is matched by a line of "
            "a submitted Sales Order, not Closed or On Hold, with the order's "
            "ID in shopify_order_id, for the bound Item, in the connector's "
            "warehouse. For an order created after the order cutover, the "
            "connector makes that Sales Order itself while order mode is on "
            "and order intake is running. status shows the order mode, and "
            "an open order_access problem means order intake has stopped. For "
            "an order created before the cutover, or when orders are not "
            "configured, the connector makes no Sales Order."
        ),
    ),
    ProblemKind.OVERSELL: KindText(
        title="Orders exceed stock",
        subject_label="Shopify variant",
        what_is_wrong=(
            "Open orders need more units than are in stock or planned in "
            "production, or, for an Item marked Build to order, than its parts "
            "allow."
        ),
        how_it_resolves=(
            "The problem closes once stock and planned production cover the "
            "open orders: when stock of the Item, or of its parts for an Item "
            "marked Build to order, is booked in the connector's warehouse, a "
            "Work Order for it is planned, or open orders are fulfilled or "
            "cancelled. The connector recomputes the Item when its Bin in the "
            "connector's warehouse changes in ERPNext, or the Bin of a part or "
            "of an Item sharing its parts, and on every full pass, hourly or "
            "when rerun asks for one. The connector "
            "does not contact customers; the Newest "
            "Shopify orders detail lists orders waiting for the missing units."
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
        how_it_resolves=(
            "The connector retries a failed push after a wait that doubles "
            "with each consecutive failure, up to 15 minutes, and closes the "
            "problem once every variant is pushed. A push needs Shopify and ERPNext "
            "reachable and the connector's Shopify token accepted with the "
            "write_inventory scope. The connector's log names the failing "
            "request, and record shows a variant's push history."
        ),
    ),
    ProblemKind.BUILD_TO_ORDER_UNUSABLE: KindText(
        title="Build-to-order item without a usable parts list",
        subject_label="Item",
        what_is_wrong=(
            "The Item is marked Build to order, but the connector cannot use "
            "its parts list: the Reason says whether it has no active default "
            "BOM, the BOM has no stock parts, the connector's ERPNext user "
            "cannot read the BOM or its parts' Items, ERPNext answered with an "
            "error or a row the connector does not expect, or its BOM and "
            "those of other Items marked Build to order use each other as "
            "parts, which ERPNext's BOM check forbids. Until it can, the "
            "Item's Shopify quantity counts its finished stock only, as for an "
            "Item not marked Build to order; when another Item marked Build to "
            "order with a usable parts list uses it as a part, it sells what is "
            "left of its pool, as a part does. With automatic Work Orders on, it "
            "gets none, and work-orders preview leaves its lines out."
        ),
        how_it_resolves=(
            "The problem closes once the Item has a submitted, active default "
            "BOM with at least one stock part, readable by the connector's "
            "ERPNext user, whose parts do not lead back to the Item, or once "
            "the Item is no longer marked Build to order. "
            f"{_FULL_PASS}, and from then on counts what the parts allow."
        ),
    ),
    ProblemKind.ORDER_ACCESS: KindText(
        title="Shopify withholds order data",
        subject_label="Shopify shop",
        what_is_wrong=(
            "Shopify returned orders without their customer fields, so the "
            "connector stopped reading orders. Inventory sync continues."
        ),
        how_it_resolves=(
            "Order intake resumes by itself once Shopify returns orders with "
            "their customer fields, which needs the app's read_orders and "
            "read_customers access scopes and its access to protected customer "
            "data (name, email and address). The connector tries again on "
            "every poll and books no orders until then."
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
        how_it_resolves=(
            "The problem closes once the order carries exactly one "
            "ERPNext-first tag and the Sales Order it names exists in ERPNext "
            "with no other Shopify order's ID in shopify_order_id. The "
            "connector checks again whenever the order changes in Shopify and "
            "on every poll while the problem is open. It books nothing for an "
            "ERPNext-first order either way."
        ),
    ),
    ProblemKind.ORDER_UNREADABLE: KindText(
        title="Shopify order the connector cannot read",
        subject_label="Shopify order",
        what_is_wrong=(
            "The connector could not read this order whole, so it recorded "
            "nothing for it and went on with later orders. Nothing of the "
            "order is booked in ERPNext while it stays unreadable."
        ),
        how_it_resolves=(
            "The connector reads the order again on every poll and closes this "
            "problem once a read succeeds; it then books the order as usual. "
            "The reason says what stopped the read. An order with "
            f"{TRANSACTION_LIMIT} or more transactions, {FULFILLMENT_LIMIT} or "
            f"more fulfillments or {REFUND_LIMIT} or more refunds, or with more "
            f"than {FULFILLMENT_LINE_LIMIT} lines in one fulfillment, "
            f"{REFUND_TRANSACTION_LIMIT} transactions in one refund or "
            f"{LINE_ITEM_LIMIT} line items, exceeds the "
            "connector's limits and stays unreadable until they change. A "
            "response in an unexpected shape is one the connector does not "
            "support, a defect for its maintainers."
        ),
    ),
    ProblemKind.ORDER_EVENT_FAILED: KindText(
        title="Shopify order not booked in ERPNext",
        subject_label="Shopify order",
        what_is_wrong=(
            "The connector could not book the listed event of this order in "
            "ERPNext, so the order's later payments wait; for a credit note "
            "or refund payment, its later refunds, edits and cancellations "
            "wait, and its payments are still booked."
        ),
        how_it_resolves=(
            "The connector retries the event at growing intervals, up to "
            "every 15 minutes, and books it once the cause the reason names "
            "is gone: for example the SKU bound to an enabled sales Item, the "
            "payment gateway given an account in the connector's "
            "configuration, or the draft or master data ERPNext refused "
            "corrected in ERPNext. It then books the order's later events "
            "and closes this problem. order-rerun retries at once instead of "
            "at the next interval. The order's record lists what the "
            "connector wrote so far. A document booked for this event outside "
            "the connector while this problem is open is booked again by the "
            "connector, so the order would be booked twice."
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
        how_it_resolves=(
            "order-rerun clears the halt and books the event from where it "
            "stopped; it writes no second document once the condition the "
            "reason names no longer holds in ERPNext. While a document written "
            "for this event exists in ERPNext without the connector's key, "
            "order-rerun writes a second one. order-skip, given the event key "
            "and a reason, marks the event handled outside the connector, and "
            "the connector then books the order's later events. Skipping the "
            "order's placement skips all its events, now and later, so the "
            "connector books none of them. The order's record lists what the "
            "connector wrote so far."
        ),
        closing=(
            "The problem closes once order-rerun books the event or order-skip "
            "marks it skipped; no email is sent when it closes."
        ),
        rerun=True,
        skip=True,
    ),
    ProblemKind.ORDER_DELIVERY_FAILED: KindText(
        title="Shopify fulfillment's Delivery Note could not be made or cancelled",
        subject_label="Shopify order",
        what_is_wrong=(
            "The connector could not make the Delivery Note for the listed "
            "fulfillment of this order, or could not cancel its Delivery Note "
            "after the fulfillment was cancelled in Shopify, so the order's "
            "later fulfillments wait. Its payments are still booked, possibly "
            "only at the order's next retry."
        ),
        how_it_resolves=(
            "The connector retries at growing intervals and closes this "
            "problem once the fulfillment's Delivery Note is submitted or, for "
            "a cancelled fulfillment, cancelled. A Delivery Note is made once "
            "the cause the reason names is gone. A Delivery Note is cancelled "
            "once its Sales Order is neither Closed nor On Hold: ERPNext "
            "cancels no Delivery Note against a Sales Order in either status. "
            "Two live Delivery Notes carrying one fulfillment's ID deliver its "
            "goods twice. order-rerun retries at once instead of at the next "
            "interval."
        ),
        rerun=True,
    ),
    ProblemKind.ORDER_STOCK_SHORTFALL: KindText(
        title="Shopify fulfillment waits for stock in ERPNext",
        subject_label="Shopify order",
        what_is_wrong=(
            "ERPNext refused the Delivery Note of a Shopify fulfillment of "
            "this order: the warehouse has too little stock booked for it. "
            "The order's later fulfillments wait. Its payments are still "
            "booked, possibly only at the order's next retry. With automatic "
            "Work Orders on, the connector books the missing units as "
            "Manufacture entries against its own open Work Orders, and the "
            "details say what is still missing: Short items lists the units "
            "each Item lacks; Covered by Work Orders the open Work Orders "
            "that can still supply them, which are ones made outside the "
            "connector, never booked by it, or, under dry-run, its own; Not "
            "covered by open Work Orders the units no such Work Order "
            "supplies, those of an entry ERPNext refused included; and "
            "Manufacture entries each entry that holds the shipment up, as "
            "its name, its Work Order, the Item and quantity it makes, its "
            "state, ERPNext's error type and the part short of stock, if "
            "ERPNext named one. Builds held up so far lists each Work Order "
            "whose entry was refused, blocked by another draft or cancelled "
            "since this problem opened, settled ones included; a new one "
            "sends this email again. Refused with stock at hand means the "
            "warehouse holds enough of each Item, and ERPNext refused the "
            "Delivery Note all the same, as it does when the stock is "
            "reserved for other documents. Stock at hand earlier means units "
            "that were there at one refusal were missing at a later try; the "
            "other lines give the present state."
        ),
        how_it_resolves=(
            "The connector keeps its draft Delivery Note and retries at "
            "growing intervals. It submits the draft and closes this problem "
            "once the warehouse holds enough stock of the draft's Items, such "
            "as when a finished build is booked, that is not reserved for "
            "other documents; the order's later "
            'fulfillments follow. A Manufacture entry in state "refused" is '
            "one ERPNext refused to make, submit or delete. Its draft, if it "
            "got one, stays in ERPNext, and each retry submits it as it then "
            "stands, changed parts included, so it goes through once the "
            "cause is gone, such as the short part being in stock or the "
            "draft listing the part the unit was built with instead. A draft "
            "whose quantity is no longer what the shipment misses is deleted "
            "and, if units are still missing, made anew. Once a cancelled "
            "entry of the same Item has been replaced outside the connector, "
            "a refused draft can be left as it is, neither submitted nor "
            "deleted, since the connector cannot tell which of the units is "
            "still missing; it then goes through only when submitted in "
            "ERPNext. An entry in state "
            '"another draft" was made outside the connector or for another '
            "shipment, and holds its Work Order's units until it is submitted "
            "or deleted. Units freed by deleting it are booked by the next "
            "retry, unless the connector already booked part of that Work "
            "Order for this shipment: it books no second entry against it, "
            "so they must come from stock or another Work Order. "
            'One in state "cancelled" was cancelled or deleted '
            'after it was booked, and one in state "booked before" was '
            "booked for this shipment by an earlier try, while its Item is "
            "still short, as when another Delivery Note took the unit. The "
            "connector books neither Work Order again for this shipment. It "
            "books the units of a cancelled entry from no other Work Order "
            "either, but those of one booked before from its other open Work "
            "Orders, once their own orders do not need them. The Delivery "
            "Note goes through once stock holds the units. order-rerun "
            "retries at once instead of at the next interval."
        ),
        rerun=True,
    ),
    ProblemKind.ORDER_DIVERGED: KindText(
        title="Shopify order's ERPNext documents changed",
        subject_label="Shopify order",
        what_is_wrong=(
            "Reconciliation found that documents the connector booked for this "
            "order are missing, cancelled or not submitted in ERPNext, or that "
            "their totals no longer equal those the connector booked from "
            "Shopify or, after an operator accepted the order's documents, "
            "those accepted, or that the order's invoices less its credit "
            "notes, its payments less its refund payments or its Sales Order's "
            "quantities no longer agree with what Shopify shows of the order. "
            "The details say what differs."
        ),
        how_it_resolves=(
            "Reconciliation compares the order's documents again every hour "
            "and closes this problem once each listed document is submitted "
            "with the totals booked, or those accepted, and, for an order "
            "whose documents were not accepted, the order's invoices, payments "
            "and Sales Order quantities agree with Shopify again. While one of "
            "the order's payment, refund, edit or cancellation events waits to "
            "be booked, the order is not compared with Shopify and the problem "
            "stays open. order-accept accepts "
            "the order's documents as they now stand: reconciliation then "
            "compares with them, and later payments and deliveries are booked "
            "against the accepted Sales Order and Sales Invoice. The connector "
            "books no event a second time, so a document cancelled or deleted "
            "in ERPNext stays missing. A credit note and a new invoice correct "
            "an invoice without changing the booked documents."
        ),
        closing=(
            "The problem closes by itself once the connector's check passes, "
            "or when order-accept accepts the documents; no email is sent "
            "when it closes."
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
        how_it_resolves=(
            "The problem closes once the Sales Order is no longer open in "
            "ERPNext (Completed, Closed or cancelled), or once its "
            "shopify_order_id names an order the connector booked that still "
            "exists in Shopify. Reconciliation checks it every hour. The "
            "connector does not close or cancel the Sales Order and does not "
            "change its invoice or payments; while it stays open, its "
            "undelivered lines reserve stock."
        ),
    ),
    ProblemKind.ORDER_CLOSE_FAILED: KindText(
        title="Sales Order of a finished Shopify order not closed",
        subject_label="Shopify order",
        what_is_wrong=(
            "Shopify has nothing left to fulfil on this order after a "
            "cancellation, edit or refund, so the connector asked ERPNext to "
            "close the order's Sales Order, and ERPNext refused; the reason "
            "gives ERPNext's error type. The Sales Order's undelivered lines "
            "still reserve stock, which keeps the stock pushed to Shopify for "
            "their Items that much lower."
        ),
        how_it_resolves=(
            "The connector asks ERPNext to close the Sales Order again each "
            "time it reads the order from Shopify: when the order changes "
            "there, and on reconciliation's hourly re-reads, which include "
            "every order with an open problem. The problem closes once ERPNext "
            "closes the Sales Order, or once the Sales Order is Closed, "
            "Completed or cancelled in ERPNext. ERPNext closes a Sales Order "
            "through the connector only while the connector's ERPNext user has "
            "submit permission on Sales Orders. Closing changes no invoice or "
            "payment of the order. While the Sales Order stays open, its "
            "undelivered lines reserve stock."
        ),
    ),
    ProblemKind.WORK_ORDER_FAILED: KindText(
        title="Work Order not made for a Sales Order line",
        subject_label="Sales Order",
        what_is_wrong=(
            "Automatic Work Orders are on, and a line of this Sales Order, of an "
            "Item marked Build to order, needs a Work Order that finished stock "
            "and open Work Orders do not cover. ERPNext refused the Work Order "
            "the connector made for it; each line detail gives the Item and "
            "ERPNext's error type. A detail can instead say that ERPNext gave no "
            f"answer for the line's Work Order {UNANSWERED_ALERT_AFTER} attempts "
            "in a row, or that ERPNext stored the Work Order without its "
            "connector_key, or that two live Work Orders share the key, naming "
            "them: the connector then stops making Work Orders, since a retry "
            "could make one that nothing finds again. Until a Work Order covers "
            "the line, ERPNext does not reserve its parts, while the Item's "
            "Shopify quantity already counts the order."
        ),
        how_it_resolves=(
            "The connector tries the line again whenever the Bin of the Item, or "
            "of a part of an Item marked build-to-order, changes in the "
            "connector's warehouse, and on every full pass, hourly or when "
            "rerun asks for one. A line ERPNext gives no answer for is tried "
            "after the lines of other Items, which still get their Work "
            "Orders, and takes turns with the other such lines of its Item. "
            "The problem closes once the line gets its Work Order, or once it "
            "needs none: when finished stock or an "
            "open Work Order covers it, or when the Sales Order is delivered, "
            "closed or put on hold. ERPNext refuses a Work Order against a Closed "
            "or On Hold Sales Order, for an Item not on the order, or past the "
            "order's quantity counting its submitted Work Orders for the Item; "
            "the connector plans within that quantity, so such a refusal mostly "
            "means the order changed meanwhile. A submitted Work Order naming "
            "the Sales Order covers its lines whoever made it. The connector "
            "never cancels a Work Order. work-orders preview lists what the "
            "connector would make for each open line and why it makes none for "
            "the others. After a detail saying the connector stopped, it makes "
            "no Work Orders until it restarts or work-orders off and work-orders "
            "on switch them off and on; first fix the Work Order connector_key "
            "field and delete the draft the detail names, or all but one of the "
            "Work Orders it names. work-orders off closes every open problem of "
            "this kind. While order mode is not on, or under dry-run on, they "
            "stay open and are not checked again."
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
        how_it_resolves=(
            "The connector does nothing more about the order's VAT: its "
            "invoice stays as Shopify charged it. A credit note and a new "
            "invoice correct VAT due on the order without changing the booked "
            "documents; cancelling the connector's invoice makes "
            "reconciliation report the order as diverged."
        ),
        closing=(
            "This notice closes once it has been emailed; no email is sent "
            "when it closes."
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
    if problem.kind in VARIANT_SUBJECT_KINDS:
        commands.append(("Record", record_command(problem.subject, environment)))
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
        f"<p>{CLI_NAME} found a problem in its {environment} environment: "
        f"<strong>{text.title}</strong>. The connector books Shopify orders "
        "in ERPNext and keeps Shopify's stock in line with ERPNext.</p>\n"
        f"<table>\n{table}\n</table>\n"
        f"<p><strong>What is wrong:</strong> {text.what_is_wrong}</p>\n"
        f"<p><strong>How it resolves:</strong> {text.how_it_resolves}</p>\n"
        f"{lines}"
        f"<p>{text.closing}</p>\n"
        f"<p>{_commands_shown(problem.kind)} Every problem kind is described at "
        f'<a href="{OPERATIONS_URL}">{OPERATIONS_URL}</a>.</p>'
    )


def _commands_shown(kind: ProblemKind) -> str:
    if kind in ORDER_SUBJECT_KINDS:
        return (
            "The Details command prints the connector's full record of this "
            "Shopify order."
        )
    shown = (
        "The Details command shows this problem, open or resolved, with its "
        "email state."
    )
    if kind in VARIANT_SUBJECT_KINDS:
        shown += (
            " The Record command shows the variant's sellable stock explanation "
            "and push history."
        )
    return shown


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
