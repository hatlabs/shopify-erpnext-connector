"""Startup checks that ERPNext holds what booking Shopify orders needs.

Everything is read through the connector's own API user, so a check passes
only when the connector itself can see the field or document. Only reads.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from http import HTTPStatus

from shopify_erpnext_connector.config import OrdersConfig
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
    ErpNextHTTPError,
    ErpNextPermissionError,
)

# The connector's own key field, and the ecommerce-integrations fields it also
# fills so phase A's unmirrored-order match and operators' habits keep working.
CUSTOM_FIELDS: Mapping[str, tuple[str, ...]] = {
    "Sales Order": (CONNECTOR_KEY_FIELD, "shopify_order_id", "shopify_order_number"),
    "Sales Invoice": (
        CONNECTOR_KEY_FIELD,
        "shopify_order_id",
        "shopify_order_number",
    ),
    "Delivery Note": (
        CONNECTOR_KEY_FIELD,
        "shopify_order_id",
        "shopify_order_number",
        "shopify_fulfillment_id",
    ),
    "Payment Entry": (CONNECTOR_KEY_FIELD,),
    "Journal Entry": (CONNECTOR_KEY_FIELD,),
    "Customer": (CONNECTOR_KEY_FIELD, "shopify_customer_id"),
    "Address": (CONNECTOR_KEY_FIELD,),
}


# How Frappe refuses a list naming a field that is missing or unreadable.
_REFUSED_FIELD_STATUSES = (HTTPStatus.FORBIDDEN, HTTPStatus.EXPECTATION_FAILED)


# The Account fields that say what an account may book, and their labels.
_ACCOUNT_TYPE_FIELDS: Mapping[str, str] = {
    "account_type": "account type",
    "root_type": "root type",
}


class OrderSetupError(Exception):
    """ERPNext lacks a field, master or account that order booking needs."""


def check_order_setup(erpnext: ErpNextClient, orders: OrdersConfig) -> None:
    """Raise `OrderSetupError` naming every missing or unusable field and master,
    and every `connector_key` Custom Field not marked unique.

    ERPNext errors other than a refused read propagate: they say nothing
    about the setup.
    """
    problems: list[str] = []
    for doctype, fields in CUSTOM_FIELDS.items():
        problems += _field_problems(erpnext, doctype, fields)
    problems += _key_uniqueness_problems(erpnext)
    problems += _master_problems(erpnext, orders)
    if problems:
        raise OrderSetupError("; ".join(problems))


def _field_problems(
    erpnext: ErpNextClient, doctype: str, fields: Sequence[str]
) -> list[str]:
    # Frappe v16 refuses a list naming a field the user cannot read, including
    # one the doctype lacks, with 403, as it refuses an unreadable doctype
    # (read from code); other versions may answer 417, or drop the field from
    # the rows. One list asks for all fields; only a refusal is narrowed down
    # field by field.
    missing = _missing_fields(erpnext, doctype, ["name", *fields])
    if missing is None:
        if _missing_fields(erpnext, doctype, ["name"]) is None:
            return [f"the connector's ERPNext user cannot read {doctype}"]
        missing = {
            field
            for field in fields
            if _missing_fields(erpnext, doctype, [field]) != set()
        }
    return [
        f"ERPNext has no field {field} on {doctype} that the connector can read"
        for field in fields
        if field in missing
    ]


def _missing_fields(
    erpnext: ErpNextClient, doctype: str, fields: Sequence[str]
) -> set[str] | None:
    """The fields a returned row lacks, or None if the list is refused.

    A doctype without rows lacks nothing: there is no row to tell by.
    """
    try:
        rows = erpnext.get_list(doctype, fields=fields, limit=1)
    except ErpNextHTTPError as error:
        if error.status in _REFUSED_FIELD_STATUSES:
            return None
        raise
    return {field for field in fields if rows and field not in rows[0]}


def _key_uniqueness_problems(erpnext: ErpNextClient) -> list[str]:
    # A write that commits after the connector gave up on it can race the next
    # pass's insert; only a unique index stops that from making a second
    # document. Frappe stores an empty unique value as NULL, so documents
    # without a key do not collide.
    doctypes = [
        doctype
        for doctype, fields in CUSTOM_FIELDS.items()
        if CONNECTOR_KEY_FIELD in fields
    ]
    try:
        rows = erpnext.get_list(
            "Custom Field",
            fields=["dt", "unique"],
            filters=[("dt", "in", doctypes), ("fieldname", "=", CONNECTOR_KEY_FIELD)],
        )
    except ErpNextPermissionError:
        return ["the connector's ERPNext user cannot read Custom Field"]
    unique = {row.get("dt") for row in rows if row.get("unique")}
    return [
        f"ERPNext's Custom Field {CONNECTOR_KEY_FIELD} on {doctype} is not unique"
        for doctype in doctypes
        if doctype not in unique
    ]


def _master_problems(erpnext: ErpNextClient, orders: OrdersConfig) -> list[str]:
    company = orders.company
    problems: list[str] = []

    def check(
        doctype: str, names: Sequence[str], fields: Sequence[str]
    ) -> dict[str, Document]:
        """The rows found by name, after recording why any is missing or unusable."""
        try:
            rows = erpnext.get_list(
                doctype,
                fields=["name", *fields],
                filters=[("name", "in", list(names))],
            )
        except ErpNextPermissionError:
            problems.append(f"the connector's ERPNext user cannot read {doctype}")
            return {}
        found = {str(row.get("name")): row for row in rows}
        for name in dict.fromkeys(names):
            row = found.get(name)
            what = f"{doctype} '{name}'"
            if row is None:
                problems.append(f"{what} does not exist in ERPNext")
            else:
                problems.extend(
                    f"{what} {reason}" for reason in _unusable(row, company)
                )
        return found

    check("Company", [company], [])
    check("Cost Center", [orders.cost_center], ["company", "is_group", "disabled"])
    check("Customer Group", [orders.customer_group], ["is_group"])
    check("Customer", [orders.default_customer], ["disabled"])
    accounts = check(
        "Account",
        orders.accounts,
        ["company", "is_group", "disabled", *_ACCOUNT_TYPE_FIELDS],
    )
    for role in _account_roles(orders):
        row = accounts.get(role.account)
        value = None if row is None else row.get(role.field)
        if row is None or value in role.expected:
            continue
        label = _ACCOUNT_TYPE_FIELDS[role.field]
        actual = f"{label} '{value}'" if value else f"no {label}"
        wanted = " or ".join(f"'{e}'" for e in role.expected)
        problems.append(
            f"Account '{role.account}', the {role.role}, has {actual}, "
            f"expected {wanted}"
        )
    check(
        "Item",
        [orders.shipping_item, orders.adjustment_item],
        ["disabled", "is_stock_item"],
    )
    return problems


@dataclass(frozen=True)
class _AccountRole:
    account: str
    role: str
    field: str
    expected: tuple[str, ...]


def _account_roles(orders: OrdersConfig) -> list[_AccountRole]:
    """Each configured account with its role and the type that role needs.

    An account configured in two roles is listed twice and must fit both.
    """
    return [
        _AccountRole(
            orders.debtors_account, "debtors account", "account_type", ("Receivable",)
        ),
        _AccountRole(orders.income_account, "income account", "root_type", ("Income",)),
        _AccountRole(
            orders.shipping_income_account,
            "shipping income account",
            "root_type",
            ("Income",),
        ),
        *(
            _AccountRole(
                account, f"VAT account for {country}", "account_type", ("Tax",)
            )
            for country, account in orders.vat_accounts.items()
        ),
        *(
            _AccountRole(
                account,
                f"payment account for {gateway}",
                "account_type",
                ("Bank", "Cash"),
            )
            for gateway, account in orders.payment_accounts.items()
        ),
    ]


def _unusable(row: Document, company: str) -> list[str]:
    """Why a master cannot be used, from whichever of its fields were read."""
    reasons: list[str] = []
    if "company" in row and row["company"] != company:
        reasons.append(f"belongs to company '{row['company']}', not '{company}'")
    if row.get("is_group"):
        reasons.append("is a group")
    if row.get("disabled"):
        reasons.append("is disabled")
    if row.get("is_stock_item"):
        reasons.append("is a stock item; it must be a non-stock service item")
    return reasons
