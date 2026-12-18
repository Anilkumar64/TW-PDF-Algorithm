"""Synthetic examples for both supported balance conventions and routing."""

from decimal import Decimal
from types import SimpleNamespace

from pydantic import ValidationError
import pymupdf
import pytest

from adapters import salesforce_common as common
from adapters.salesforce_kfs import additional_fee_disclosures
from models.kfs_schema import KfsRequest, money_input, calendar_date
from services import document_router as router
from services.errors import DocumentError
from services.pdf_validator import Manifest, PdfValidationError, check_preserved


def schedule():
    """Build a two-instalment request with exact decimal amounts."""
    return dict(
        requestId="fixture",
        recordId="demo",
        language=" Hindi ",
        data=dict(
            borrower_name="Example",
            sanctioned_loan_amount="300.01",
            number_of_epis=2,
            date_of_kfs="2026-11-13",
        ),
        number_of_installments=2,
        repaymentSchedule=[
            dict(
                installment_no=1,
                date="04/12/2026",
                outstanding_principal="300.01",
                principal="100.01",
                interest="1.99",
                total="102.00",
            ),
            dict(
                installment_no=2,
                date="2027-01-04",
                outstanding_principal="200.00",
                principal="200.00",
                interest="1.01",
                total="201.01",
            ),
        ],
    )


@pytest.mark.parametrize(
    "rule", ["opening_principal", "closing_principal", "no_recurrence"]
)
def test_schedule(rule):
    """Verify that the supplied principal balance convention survives validation."""
    body = schedule()
    if rule == "closing_principal":
        for row, balance in zip(body["repaymentSchedule"], ["200.00", "0.00"]):
            row["outstanding_principal"] = balance
    request = KfsRequest.model_validate(body)
    assert request.language == "hindi"
    assert request.repaymentSchedule[1].outstanding_principal == Decimal(body["repaymentSchedule"][1]["outstanding_principal"])
    assert sum(row.total for row in request.repaymentSchedule) == Decimal("303.01")
    assert sum(row.interest for row in request.repaymentSchedule) == Decimal("3.00")


@pytest.mark.parametrize(
    "field,value",
    [
        ("date", "2027-02-04"),
        ("date", "2027-01-05"),
        ("total", "201.02"),
        ("outstanding_principal", "199.99"),
    ],
)
def test_inconsistent_schedule(field, value):
    """Preserve independently supplied amounts and dates without recalculating the schedule."""
    data = schedule()
    data["repaymentSchedule"][1][field] = value
    req = KfsRequest.model_validate(data)
    assert str(getattr(req.repaymentSchedule[1], field)) == value


def test_independent_disclosures():
    """Keep declared instalment and EPI counts independent of the number of rows."""
    data = schedule()
    data["number_of_installments"] = 3
    data["data"]["number_of_epis"] = 1
    data["repaymentSchedule"][1]["date"] = "04/12/2026"
    req = KfsRequest.model_validate(data)
    assert req.number_of_installments == 3
    assert req.data.number_of_epis == 1
    assert len(req.repaymentSchedule) == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("number_of_installments", True),
        ("number_of_epis", "invalid"),
        ("date", "31/02/2026"),
        ("installment_no", 3),
        ("interest", "9999999999999999.995"),
        ("interest", None),
        ("date_of_kfs", False),
        ("number_of_epis", True),
        ("borrower_name", " "),
        ("sanctioned_loan_amount", []),
        ("data", "invalid"),
    ],
)
def test_contract_types(field, value):
    """Reject malformed disclosures, dates and out-of-sequence instalments."""
    data = schedule()
    target = (
        data
        if field in data
        else data["data"]
        if field in data["data"]
        else data["repaymentSchedule"][1]
    )
    target[field] = value
    with pytest.raises(ValidationError):
        KfsRequest.model_validate(data)


@pytest.mark.parametrize("raw,printed", [
    ("1.005", "1.01"), ("-1.005", "-1.01"), ("0.004", "0.00"),
    ("790.677966101694915254237288135593", "790.68"),
])
def test_currency_precision(raw, printed):
    """Apply half-up rounding to money without rounding interest rates or adjusting totals."""
    data = schedule()
    data["repaymentSchedule"][1]["interest"] = raw
    data["data"].update(processing_fee=raw, interest_rate="12.34567")
    req = KfsRequest.model_validate(data)
    assert req.data.processing_fee == req.repaymentSchedule[1].interest == Decimal(printed)
    assert req.data.interest_rate == Decimal("12.34567")
    assert req.repaymentSchedule[1].total == Decimal("201.01")


@pytest.mark.parametrize("value", [True, "not a price", "NaN", "1e33"])
def test_money_type(value):
    """Reject invalid monetary inputs before rendering."""
    with pytest.raises(ValueError):
        money_input(value)


def test_calendar_and_fee_precision():
    """Check leap-day parsing and paise rounding without inferring a tax amount."""
    assert calendar_date("29-02-2028").day == 29
    with pytest.raises(ValueError):
        calendar_date("2026/12/04")
    fields = {}
    additional_fee_disclosures(
        {
            "feeAndCharges": {
                "additionalProcessingFee": {
                    "grossAmount": "500.00",
                    "amountExcludingGST": "423.728813559322",
                },
                "gstRate": 18,
            }
        },
        fields,
    )
    assert fields["other_charges"] == Decimal("423.73")
    assert "total_gst" not in fields


@pytest.mark.parametrize("fee,expected", [
    ({"grossAmount": 0}, None),
    ({"grossAmount": -118, "amountExcludingGST": None}, None),
    ({"grossAmount": 118, "amountExcludingGST": 0}, Decimal("0.00")),
    ({"grossAmount": 118, "amountExcludingGST": "99.995"}, Decimal("100.00")),
])
def test_additional_processing_fee_basis(fee, expected):
    """Preserve supplied net amounts, leaving missing net and total GST uncalculated."""
    data = {}
    additional_fee_disclosures({"feeAndCharges": {"additionalProcessingFee": fee}}, data)
    assert data["other_charges"] == expected
    assert "total_gst" not in data


def test_scalar_contract():
    """Check dotted field access and rejection of invalid Salesforce value shapes."""
    assert common.json_type(None) == "null"
    assert common.get({"a": None}, "a.b") is None
    assert common.items({}, "list", 1) == []
    assert common.items({"list": [{}]}, "list", 1) == [{}]
    for fn, args in [
        (common.get, ({"a": 1}, "a.b")),
        (common.scalar, ({"a": []}, "a")),
        (common.joined, ({"a": 3}, "a", ",")),
        (common.items, ({"a": [1]}, "a", 1)),
        (common.items, ({"a": [{}, {}]}, "a", 1)),
    ]:
        with pytest.raises(DocumentError):
            fn(*args)


def test_route_variants(monkeypatch):
    """Exercise application variant selection and dispatch with a stub template manager."""
    req = SimpleNamespace(
        formType="TW_APPLICATION_FORM",
        language="hindi",
        hasCoApplicant=None,
        data={"co_applicant_name": "Example", "applicant_name": "Primary"},
    )
    assert not router.uses_applicant_only(req)
    req.hasCoApplicant = False
    manager = SimpleNamespace(resolve=lambda kind, lang, single: (single, lang))
    monkeypatch.setattr(
        router, "fill_pdf", lambda source, mapping, data: (source, data)
    )
    assert router.route_and_generate(req, manager) == (
        True,
        {"applicant_name": "Primary"},
    )
    assert "co_applicant_name" in req.data
    req.hasCoApplicant = True
    req.data = {}
    with pytest.raises(DocumentError):
        router.route_and_generate(req, manager)
    req.formType = "UNKNOWN"
    with pytest.raises(DocumentError):
        router.route_and_generate(req, manager)


def test_page_integrity():
    """Verify page relocation and detect changes outside approved drawing regions."""
    m = Manifest(schedule_page=1, extra_pages=2)
    assert [m.relocated(i) for i in range(4)] == [0, 1, 4, 5]
    with pymupdf.open() as a, pymupdf.open() as b:
        original = a.new_page()
        output = b.new_page()
        check_preserved(original, output, [])
        output.insert_text((70, 90), "Synthetic")
        with pytest.raises(PdfValidationError):
            check_preserved(original, output, [])
        check_preserved(original, output, [pymupdf.Rect(60, 70, 140, 100)])
