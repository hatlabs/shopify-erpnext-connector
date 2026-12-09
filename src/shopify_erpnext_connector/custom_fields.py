"""The ERPNext custom fields the connector reads and writes, and creating them.

The start-up checks require them; `create-fields` creates them as Custom Field
documents, which is what Customize Form saves: inserting one adds the column
and, for a unique field, its unique index. A field that exists is left as it
is, so creating is safe to repeat.
"""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum

from shopify_erpnext_connector.erpnext import (
    CONNECTOR_KEY_FIELD,
    Document,
    ErpNextClient,
    ErpNextError,
    ErpNextHTTPError,
)

CUSTOM_FIELD_DOCTYPE = "Custom Field"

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

# The properties an existing field is compared on, besides its name.
_COMPARED = ("fieldtype", "unique", "no_copy", "read_only", "permlevel")


class FieldStatus(StrEnum):
    CREATED = "created"
    EXISTS = "exists"
    FAILED = "failed"


@dataclass(frozen=True)
class FieldOutcome:
    """What became of one field: for an existing one, each property that
    differs from the definition; for a failed one, ERPNext's reasons."""

    doctype: str
    fieldname: str
    status: FieldStatus
    notes: tuple[str, ...] = ()


def create_fields(erpnext: ErpNextClient) -> list[FieldOutcome]:
    """Create each field a doctype lacks, in `CUSTOM_FIELDS` order.

    A refused or failed create does not stop the others. A failed lookup of
    the existing fields raises before anything is created.
    """
    rows = erpnext.get_list(
        CUSTOM_FIELD_DOCTYPE,
        fields=["dt", "fieldname", *_COMPARED],
        filters=[
            ("dt", "in", list(CUSTOM_FIELDS)),
            ("fieldname", "in", list(FIELD_DEFINITIONS)),
        ],
    )
    existing = {(row.get("dt"), row.get("fieldname")): row for row in rows}
    outcomes: list[FieldOutcome] = []
    for doctype, fields in CUSTOM_FIELDS.items():
        for field in fields:
            row = existing.get((doctype, field))
            if row is None:
                outcomes.append(_create(erpnext, doctype, field))
            else:
                differences = _differences(row, _properties(field))
                outcomes.append(
                    FieldOutcome(doctype, field, FieldStatus.EXISTS, differences)
                )
    return outcomes


def _properties(field: str) -> dict[str, object]:
    definition = FIELD_DEFINITIONS[field]
    return {
        "fieldtype": definition.fieldtype,
        "unique": int(definition.unique),
        "no_copy": int(definition.no_copy),
        "read_only": int(definition.read_only),
        "permlevel": BASE_PERMLEVEL,
    }


def _differences(row: Document, expected: Mapping[str, object]) -> tuple[str, ...]:
    return tuple(
        f"{name} is {row.get(name)}, not {value}"
        for name, value in expected.items()
        if row.get(name) != value
    )


def _create(erpnext: ErpNextClient, doctype: str, field: str) -> FieldOutcome:
    body: Document = {
        "dt": doctype,
        "fieldname": field,
        "label": FIELD_DEFINITIONS[field].label,
        **_properties(field),
    }
    try:
        erpnext.insert(CUSTOM_FIELD_DOCTYPE, body)
    except ErpNextError as error:
        return FieldOutcome(doctype, field, FieldStatus.FAILED, _reasons(error))
    return FieldOutcome(doctype, field, FieldStatus.CREATED)


def _reasons(error: ErpNextError) -> tuple[str, ...]:
    """Frappe's messages for the refusal, or the error itself without them."""
    detail = error.detail if isinstance(error, ErpNextHTTPError) else None
    if detail is not None and detail.server_messages:
        messages = _server_messages(detail.server_messages)
        if messages:
            return messages
    return (str(error),)


def _server_messages(encoded: str) -> tuple[str, ...]:
    """The texts in Frappe's `_server_messages`: a JSON list of JSON-encoded
    message objects. Anything else yields nothing."""
    try:
        items: object = json.loads(encoded)
    except ValueError:
        return ()
    if not isinstance(items, list):
        return ()
    texts: list[str] = []
    for item in items:
        try:
            message: object = json.loads(item) if isinstance(item, str) else item
        except ValueError:
            message = item
        if isinstance(message, dict):
            message = message.get("message")
        if isinstance(message, str) and message:
            texts.append(message)
    return tuple(texts)
