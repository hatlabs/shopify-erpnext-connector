from shopify_erpnext_connector.custom_fields import CUSTOM_FIELDS, FIELD_DEFINITIONS


def test_every_listed_field_has_one_definition() -> None:
    listed = {field for fields in CUSTOM_FIELDS.values() for field in fields}

    assert listed == set(FIELD_DEFINITIONS)
