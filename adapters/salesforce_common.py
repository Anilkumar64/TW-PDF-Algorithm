from core.formatting import ungroup_currency
from models.kfs_schema import money_input
from services.errors import DocumentError, ErrorDetail


def json_type(value):
    """Describe the JSON type for diagnostics without exposing the submitted value."""
    if value is None:
        return "null"
    return {bool: "a boolean", str: "a string", list: "an array",
            dict: "an object"}.get(type(value), "a number")


def invalid(message):
    """Reject a malformed Salesforce field with the standard request error."""
    raise DocumentError("INVALID_REQUEST", message)


def get(obj, path):
    """Follow a dotted path, allowing missing keys but rejecting non-object parents."""
    for key in path.split("."):
        if obj is None:
            return None
        if not isinstance(obj, dict):
            invalid(f"Expected an object while reading {path}.")
        obj = obj.get(key)
    return obj


def blank(value):
    """Distinguish absent or whitespace-only text from explicit zero and false."""
    return value is None or (isinstance(value, str) and not value.strip())


def scalar(obj, path):
    """Read a leaf field and reject arrays or objects in place of a single value."""
    value = get(obj, path)
    if isinstance(value, (dict, list)):
        invalid(f"{path} must be a scalar value. Received {json_type(value)}.")
    return value


def gross_fee(body, fee):
    """Read a configured gross amount without deriving a net fee or a GST value."""
    path = f"feeAndCharges.{fee}.grossAmount"
    value = get(body, path)
    if value is None:
        return None
    try:
        return money_input(ungroup_currency(value))
    except ValueError:
        code = "INVALID_FINANCIAL_DATA"
        raise DocumentError(
            code, ErrorDetail(f"{path} requires a numeric amount or null.", code, path)
        ) from None


def fields(obj, mapping):
    """Translate non-null Salesforce values to their internal field names."""
    return {
        key: value
        for key, path in mapping.items()
        if (value := scalar(obj, path)) is not None
    }


def joined(obj, keys, separator):
    """Join nonblank name or address components in the specified order."""
    parts = []
    for key in keys.split():
        value = scalar(obj, key)
        if blank(value):
            continue
        if key in ("postalCode", "pincode") and type(value) is int:
            value = str(value)
        if not isinstance(value, str):
            invalid("Expected text in a Salesforce name or address.")
        parts.append(value.strip())
    return separator.join(parts) or None


def items(obj, path, limit):
    """Read an optional list of records and enforce the form's row capacity."""
    values = get(obj, path)
    if values is None:
        return []
    if not isinstance(values, list) or any(not isinstance(v, dict) for v in values):
        invalid(f"{path} must be an array of objects.")
    if len(values) > limit:
        invalid("The Salesforce array exceeds the document capacity.")
    return values
