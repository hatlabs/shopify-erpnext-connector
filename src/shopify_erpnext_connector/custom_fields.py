"""The ERPNext custom fields the connector reads and writes.

The start-up checks require them; `create-fields` creates them.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from shopify_erpnext_connector.erpnext import CONNECTOR_KEY_FIELD

# The permission level every role with access to a doctype can write.
BASE_PERMLEVEL = 0


@dataclass(frozen=True)
class FieldDefinition:
    """A custom field's label, type and flags, the same on every doctype."""

    label: str
    fieldtype: str
    unique: bool = False
    no_copy: bool = False
    read_only: bool = True


# The `shopify_*` names and types are those ecommerce-integrations creates, so
# a site that ran it keeps its fields and their values.
FIELD_DEFINITIONS: Mapping[str, FieldDefinition] = {
    CONNECTOR_KEY_FIELD: FieldDefinition(
        "Connector Key", "Data", unique=True, no_copy=True
    ),
    "shopify_order_id": FieldDefinition("Shopify Order Id", "Small Text"),
    "shopify_order_number": FieldDefinition("Shopify Order Number", "Small Text"),
    "shopify_fulfillment_id": FieldDefinition("Shopify Fulfillment Id", "Small Text"),
    "shopify_customer_id": FieldDefinition("Shopify Customer Id", "Data"),
}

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
