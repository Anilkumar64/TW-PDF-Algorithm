from decimal import Decimal
import re


# Ordinary decimal, Western thousands or Indian lakh/crore grouping.
MONEY_TEXT = re.compile(
    r"[+-]?(?:[0-9]+|[0-9]{1,3}(?:,[0-9]{3})+|[0-9]{1,2}(?:,[0-9]{2})+,[0-9]{3})(?:\.[0-9]+)?"
)


def ungroup_currency(value):
    """Remove only recognized grouping separators from supplied Salesforce money."""
    if isinstance(value, str) and "," in value and MONEY_TEXT.fullmatch(value.strip()):
        return value.strip().replace(",", "")
    return value


def format_currency(value: Decimal) -> str:
    """Group the last three rupee digits, then pairs (e.g. -12,34,567.89)."""
    integer, fraction = format(value.copy_abs(), ".2f").split(".")
    groups = [integer[-3:]]
    prefix = integer[:-3]
    while prefix:
        groups.append(prefix[-2:])
        prefix = prefix[:-2]
    sign = "-" if value.is_signed() else ""
    return sign + ",".join(reversed(groups)) + "." + fraction
