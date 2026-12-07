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

# The DocField flags `connector_key` needs set, and the permission level
# every role with access to a doctype can write.
_KEY_FLAGS = ("unique", "no_copy")
_BASE_PERMLEVEL = 0


# The Account fields that say what an account may book, and their labels.
_ACCOUNT_TYPE_FIELDS: Mapping[str, str] = {
    "account_type": "account type",
    "root_type": "root type",
}


class OrderSetupError(Exception):
    """ERPNext lacks a field, master or account that order booking needs."""


def check_order_setup(erpnext: ErpNextClient, orders: OrdersConfig) -> None:
    """Raise `OrderSetupError` naming every missing or unusable field and master,
    and every property a `connector_key` field lacks.

    ERPNext errors other than a refused read propagate: they say nothing
    about the setup.
    """
    problems: list[str] = []
    for doctype, fields in CUSTOM_FIELDS.items():
        missing = _unreadable_fields(erpnext, doctype, fields)
        if missing is None:
            problems.append(f"the connector's ERPNext user cannot read {doctype}")
            continue
        problems += [
            f"ERPNext has no field {field} on {doctype} that the connector can read"
            for field in fields
            if field in missing
        ]
        if CONNECTOR_KEY_FIELD in fields and CONNECTOR_KEY_FIELD not in missing:
            problems += _key_field_problems(erpnext, doctype)
    problems += _master_problems(erpnext, orders)
    if problems:
        raise OrderSetupError("; ".join(problems))


def _unreadable_fields(
    erpnext: ErpNextClient, doctype: str, fields: Sequence[str]
) -> set[str] | None:
    """The fields the connector cannot read, or None if it cannot read the
    doctype at all."""
    # Frappe v16 refuses a list naming a field the user cannot read, including
    # one the doctype lacks, with 403, as it refuses an unreadable doctype
    # (read from code); other versions may answer 417, or drop the field from
    # the rows. One list asks for all fields; only a refusal is narrowed down
    # field by field.
    missing = _missing_fields(erpnext, doctype, ["name", *fields])
    if missing is not None:
        return missing
    if _missing_fields(erpnext, doctype, ["name"]) is None:
        return None
    return {
        field for field in fields if _missing_fields(erpnext, doctype, [field]) != set()
    }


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


def _key_field_problems(erpnext: ErpNextClient, doctype: str) -> list[str]:
    """Why the doctype's `connector_key` cannot hold one document per key.

    A write that commits after the connector gave up on it can race the next
    pass's insert; only a unique index stops a second document. Frappe stores
    an empty unique value as NULL, so documents without a key do not collide.
    Cancel then Amend, and Duplicate, copy every field not marked `no_copy`,
    so the copy would collide with the original. A field above permission
    level 0 is dropped from an insert by a role that may not write that
    level, leaving a document no lookup by key finds.
    """
    try:
        meta = erpnext.get_meta(doctype)
    except ErpNextPermissionError:
        return [f"the connector's ERPNext user cannot read the metadata of {doctype}"]
    fields = meta.get("fields")
    key_field = next(
        (
            field
            for field in (fields if isinstance(fields, list) else [])
            if isinstance(field, dict) and field.get("fieldname") == CONNECTOR_KEY_FIELD
        ),
        None,
    )
    if key_field is None:
        return [f"ERPNext has no field {CONNECTOR_KEY_FIELD} on {doctype}"]
    what = f"ERPNext's {CONNECTOR_KEY_FIELD} on {doctype}"
    problems = [
        f"{what} is not {flag}" for flag in _KEY_FLAGS if not key_field.get(flag)
    ]
    permlevel = key_field.get("permlevel", _BASE_PERMLEVEL)
    if permlevel != _BASE_PERMLEVEL:
        problems.append(
            f"{what} has permission level {permlevel}, not {_BASE_PERMLEVEL}"
        )
    return problems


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
