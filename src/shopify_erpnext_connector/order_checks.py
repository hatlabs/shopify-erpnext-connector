"""Startup checks that ERPNext holds what booking Shopify orders needs.

Everything is read through the connector's own API user, so a check passes
only when the connector itself can see the field or document. Only reads.
"""

from collections.abc import Mapping, Sequence

from shopify_erpnext_connector.config import OrdersConfig
from shopify_erpnext_connector.erpnext import (
    Document,
    ErpNextClient,
    ErpNextPermissionError,
)

CONNECTOR_KEY_FIELD = "connector_key"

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


class OrderSetupError(Exception):
    """ERPNext lacks a field, master or account that order booking needs."""


def check_order_setup(erpnext: ErpNextClient, orders: OrdersConfig) -> None:
    """Raise `OrderSetupError` naming every missing or unusable field and master.

    ERPNext errors other than a refused read propagate: they say nothing
    about the setup.
    """
    problems: list[str] = []
    for doctype, fields in CUSTOM_FIELDS.items():
        problems += _field_problems(erpnext, doctype, fields)
    problems += _master_problems(erpnext, orders)
    if problems:
        raise OrderSetupError("; ".join(problems))


def _field_problems(
    erpnext: ErpNextClient, doctype: str, fields: Sequence[str]
) -> list[str]:
    # Frappe v16 refuses a list naming a field the user cannot read, including
    # one the doctype lacks, with 403, as it refuses an unreadable doctype
    # (read from code). One list asks for all fields; only a refusal is
    # narrowed down field by field.
    if _readable(erpnext, doctype, ["name", *fields]):
        return []
    if not _readable(erpnext, doctype, ["name"]):
        return [f"the connector's ERPNext user cannot read {doctype}"]
    return [
        f"ERPNext has no field {field} on {doctype} that the connector can read"
        for field in fields
        if not _readable(erpnext, doctype, [field])
    ]


def _readable(erpnext: ErpNextClient, doctype: str, fields: Sequence[str]) -> bool:
    try:
        erpnext.get_list(doctype, fields=fields, limit=1)
    except ErpNextPermissionError:
        return False
    return True


def _master_problems(erpnext: ErpNextClient, orders: OrdersConfig) -> list[str]:
    company = orders.company
    problems: list[str] = []

    def check(doctype: str, names: Sequence[str], fields: Sequence[str]) -> None:
        try:
            rows = erpnext.get_list(
                doctype,
                fields=["name", *fields],
                filters=[("name", "in", list(names))],
            )
        except ErpNextPermissionError:
            problems.append(f"the connector's ERPNext user cannot read {doctype}")
            return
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

    check("Company", [company], [])
    check("Cost Center", [orders.cost_center], ["company", "is_group", "disabled"])
    check("Customer Group", [orders.customer_group], ["is_group"])
    check("Customer", [orders.default_customer], ["disabled"])
    check("Account", orders.accounts, ["company", "is_group", "disabled"])
    check(
        "Item",
        [orders.shipping_item, orders.adjustment_item],
        ["disabled", "is_stock_item"],
    )
    return problems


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
