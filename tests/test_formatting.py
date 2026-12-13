from decimal import Decimal

import pytest

from core.formatting import format_currency
from services.pdf_filler import display


@pytest.mark.parametrize("amount,printed", [
    ("0", "0.00"), ("999.99", "999.99"), ("1000", "1,000.00"),
    ("100000", "1,00,000.00"), ("-1234567.89", "-12,34,567.89"),
])
def test_indian_currency(amount, printed):
    """Check the Indian digit grouping and decimal representation of each amount."""
    assert format_currency(Decimal(amount)) == printed


def test_boolean_text():
    """Verify the printed wording of boolean values."""
    assert display(True) == "Yes"
    assert display(False) == "No"
