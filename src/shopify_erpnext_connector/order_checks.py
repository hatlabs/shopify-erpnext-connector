"""Startup checks that ERPNext holds what booking Shopify orders needs.

Everything is read through the connector's own API user, so a check passes
only when the connector itself can see the field or document. Only reads.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from shopify_erpnext_connector.config import OrdersConfig
from shopify_erpnext_connector.custom_fields import (
    BASE_PERMLEVEL,
    ORDER_FIELDS,
    field_problems,
)
from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
    ErpNextPermissionError,
)
from shopify_erpnext_connector.reconcile import check_deadline

# The DocField flags `connector_key` needs set.
_KEY_FLAGS = ("unique", "no_copy")


# The Item fields that say whether a refund item can be used.
_REFUND_ITEM_FIELDS = ("disabled", "is_stock_item")

# The Account fields that say what an account may book, and their labels.
_ACCOUNT_TYPE_FIELDS: Mapping[str, str] = {
    "account_type": "account type",
    "root_type": "root type",
}


# The doctypes building to order writes, and their plurals.
_MANUFACTURING_DOCTYPES: Mapping[str, str] = {
    "Work Order": "Work Orders",
    "Stock Entry": "Stock Entries",
}
# What the connector does to the documents of each.
_MANUFACTURING_PERMISSIONS = ("create", "submit")
# The role that grants them, the only one to check on a site without a
# document to ask about.
_MANUFACTURING_ROLE = "Manufacturing User"
# The Company field ERPNext takes the account of a Manufacture entry's
# operating costs from; it refuses to submit the entry without one.
_COST_ACCOUNT_FIELD = "default_operating_cost_account"


class OrderSetupError(Exception):
    """ERPNext lacks a field, master or account that order booking needs."""


def check_order_setup(
    erpnext: ErpNextClient,
    orders: OrdersConfig,
    *,
    refund_booking: bool,
    work_orders: bool,
) -> None:
    """Raise `OrderSetupError` naming every missing or unusable field and master,
    and every property a `connector_key` field lacks. The refund items are
    checked when set, and required while refund booking is on; what
    `check_work_order_setup` checks is required while Work Orders are on.

    ERPNext errors other than a refused read propagate: they say nothing
    about the setup.
    """
    problems: list[str] = []
    for doctype, fields in ORDER_FIELDS.items():
        unreadable, missing = field_problems(erpnext, doctype, fields)
        problems += unreadable
        if CONNECTOR_KEY_FIELD in fields and CONNECTOR_KEY_FIELD not in missing:
            problems += _key_field_problems(erpnext, doctype)
    problems += _master_problems(erpnext, orders)
    problems += _refund_item_problems(erpnext, orders, required=refund_booking)
    if work_orders:
        problems += _work_order_problems(erpnext, orders, deadline=None)
    if problems:
        # Two checks can find the same doctype unreadable or company missing.
        raise OrderSetupError("; ".join(dict.fromkeys(problems)))


def check_refund_setup(erpnext: ErpNextClient, orders: OrdersConfig) -> None:
    """Raise `OrderSetupError` unless both refund items are set and usable
    in ERPNext; ERPNext errors other than a refused read propagate."""
    problems = _refund_item_problems(erpnext, orders, required=True)
    if problems:
        raise OrderSetupError("; ".join(problems))


def check_work_order_setup(
    erpnext: ErpNextClient, orders: OrdersConfig, deadline: float
) -> None:
    """Raise `OrderSetupError` naming everything making Work Orders and
    booking their Manufacture entries lacks: the permissions to create and
    submit Work Orders and Stock Entries, and the company's operating cost
    account.

    Starts no read after `deadline`, a `time.monotonic` value, raising
    `ReadDeadlinePassed`; ERPNext errors other than a refused read propagate.
    """
    problems = _work_order_problems(erpnext, orders, deadline)
    if problems:
        raise OrderSetupError("; ".join(problems))


def _work_order_problems(
    erpnext: ErpNextClient, orders: OrdersConfig, deadline: float | None
) -> list[str]:
    problems: list[str] = []
    for doctype, plural in _MANUFACTURING_DOCTYPES.items():
        problems += _permission_problems(erpnext, doctype, plural, deadline)
    check_deadline(deadline)
    company = orders.company
    found = _masters(
        erpnext, company, problems, "Company", [company], [_COST_ACCOUNT_FIELD]
    )
    if company in found and not found[company].get(_COST_ACCOUNT_FIELD):
        problems.append(
            f"Company '{company}' has no Default Operating Cost Account"
            f" ({_COST_ACCOUNT_FIELD}) in ERPNext; Work Orders need it"
        )
    return problems


def _permission_problems(
    erpnext: ErpNextClient, doctype: str, plural: str, deadline: float | None
) -> list[str]:
    """Why the connector's user may not create and submit the doctype.

    Frappe answers a permission only for a document the user can read, so it
    is asked of any existing one; on a site with none, the user's roles must
    include Manufacturing User.
    """
    check_deadline(deadline)
    try:
        rows = erpnext.get_list(doctype, fields=["name"], limit=1)
    except ErpNextPermissionError:
        return [f"the connector's ERPNext user cannot read {doctype}"]
    if not rows:
        check_deadline(deadline)
        if _MANUFACTURING_ROLE in erpnext.current_user_roles():
            return []
        return [
            f"the connector's ERPNext user lacks the {_MANUFACTURING_ROLE}"
            f" role, which creating and submitting {plural} needs"
        ]
    name = str(rows[0].get("name"))
    missing: list[str] = []
    for perm_type in _MANUFACTURING_PERMISSIONS:
        check_deadline(deadline)
        if not erpnext.has_permission(doctype, name, perm_type):
            missing.append(perm_type)
    if not missing:
        return []
    return [
        f"the connector's ERPNext user may not {' or '.join(missing)}"
        f" {plural}; grant it the {_MANUFACTURING_ROLE} role"
    ]


def _key_field_problems(erpnext: ErpNextClient, doctype: str) -> list[str]:
    """Why the doctype's `connector_key` cannot hold one document per key.

    A write that commits after the connector gave up on it can race the next
    pass's insert; only a unique index stops a second document. Frappe stores
    an empty unique value as NULL, so documents without a key do not collide.
    Duplicate copies every field not marked `no_copy`, so the copy would
    collide with the original. Cancel then Amend copies `no_copy` fields too,
    so the unique index refuses the amended draft until its key is cleared.
    A field above permission level 0 is dropped from an insert by a role
    that may not write that level, leaving a document no lookup by key finds.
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
    permlevel = key_field.get("permlevel", BASE_PERMLEVEL)
    if permlevel != BASE_PERMLEVEL:
        problems.append(
            f"{what} has permission level {permlevel}, not {BASE_PERMLEVEL}"
        )
    return problems


def _masters(
    erpnext: ErpNextClient,
    company: str,
    problems: list[str],
    doctype: str,
    names: Sequence[str],
    fields: Sequence[str],
) -> dict[str, Document]:
    """The rows found by name, after adding to `problems` why any is missing
    or unusable."""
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
            problems.extend(f"{what} {reason}" for reason in _unusable(row, company))
    return found


def _refund_item_problems(
    erpnext: ErpNextClient, orders: OrdersConfig, *, required: bool
) -> list[str]:
    """Why the refund items that are set cannot be used, and, if they are
    `required`, which are not set."""
    configured = {
        "shipping_item": orders.shipping_item,
        "adjustment_item": orders.adjustment_item,
    }
    problems = [
        f"orders.{key} is not set; refund booking needs it"
        for key, item in configured.items()
        if item is None and required
    ]
    items = [item for item in configured.values() if item is not None]
    if items:
        _masters(erpnext, orders.company, problems, "Item", items, _REFUND_ITEM_FIELDS)
    return problems


def _master_problems(erpnext: ErpNextClient, orders: OrdersConfig) -> list[str]:
    company = orders.company
    problems: list[str] = []

    def check(
        doctype: str, names: Sequence[str], fields: Sequence[str]
    ) -> dict[str, Document]:
        return _masters(erpnext, company, problems, doctype, names, fields)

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
