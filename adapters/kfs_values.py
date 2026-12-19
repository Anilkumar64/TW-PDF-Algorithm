"""Display helpers for Salesforce TW KFS cells."""

from decimal import Decimal, ROUND_HALF_UP, localcontext

from adapters.salesforce_common import blank, invalid, scalar
from core.formatting import MONEY_TEXT, format_currency

FALLBACKS = {
    "sanctioned_loan_amount": "applicationDetails.approvedLoanAmount",
    "annual_percentage_rate": "aprCalculation.annualPercentageRate",
    "broken_period_interest": "feeAndCharges.bpiCharges",
    "net_disbursed_amount": "feeAndCharges.netDisbursementAmount",
}


def cell_text(value):
    """Keep the supplied text, including leading zeros on identifiers and instalments."""
    if blank(value):
        return None
    if isinstance(value, (dict, list, bool)):
        invalid("Expected text or a number in a KFS cell.")
    if isinstance(value, Decimal) and abs(value.adjusted()) <= 32:
        # Avoid expanding unbounded exponents from JSON into a display string.
        return format(value, "f")
    return str(value).strip()


def currency_text(value):
    """Use the existing PDF currency style when the supplied value is a decimal."""
    text = cell_text(value)
    if text is None or len(text) > 4096 or not MONEY_TEXT.fullmatch(text):
        return text
    with localcontext(rounding=ROUND_HALF_UP):
        return format_currency(Decimal(text.replace(",", "")))


def resolve_amounts(body, data, warnings):
    """Use the configured alternate only when the mapped field is empty."""
    for key, path in FALLBACKS.items():
        if not blank(data.get(key)):
            continue
        alternate = scalar(body, path)
        if not blank(alternate):
            data[key] = alternate
            warnings.add("FALLBACK_" + key.upper())
        elif key == "sanctioned_loan_amount":
            data[key] = None
            warnings.add("SANCTION_AMOUNT_UNAVAILABLE")
