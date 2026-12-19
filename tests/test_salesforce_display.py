"""Regression checks for display formats accepted by the public TW endpoints."""

from decimal import Decimal
import json
from pathlib import Path

import pytest

from adapters.salesforce_common import gross_fee, joined
from adapters.salesforce_kfs import kfs_date
from adapters.salesforce_topup import resolve
from services.errors import DocumentError
from services.template_manager import TemplateManager
from agreement_checks import open_agreement
from test_kfs_passthrough import kfs_cell, read_result
from test_service import payload
from test_terms import cell

import pymupdf


@pytest.mark.parametrize(
    "source, expected",
    [
        ("2026-02-29", "2026-02-29"),
        ("31-04-2026", "31-04-2026"),
        ("2026/13/05", "2026/13/05"),
        ("2026-01-01T10:00:00+2460", "2026-01-01T10:00:00+2460"),
        ("2028-02-29", "29/02/2028"),
        (" 2028/2/9 ", "09/02/2028"),
        ("9-2-2028", "09/02/2028"),
        ("2026-12-31T23:59:59-0400", "31/12/2026"),
        ("2027-01-01T00:00:00+05:30", "01/01/2027"),
        ("pending", "pending"),
        (None, None),
    ],
)
def test_kfs_calendar_text(source, expected):
    assert kfs_date(source) == expected


@pytest.mark.parametrize("key", ["postalCode", "pincode"])
def test_postal_codes_keep_digits(key):
    def address(value):
        return joined({"city": " Pune ", key: value}, f"city {key}", ", ")

    assert address(411007) == "Pune, 411007"
    assert address(0) == "Pune, 0"
    assert address(" 001234 ") == "Pune, 001234"
    assert address(None) == "Pune"
    for value in (False, True, 3.5, [], {}):
        with pytest.raises(DocumentError):
            address(value)
    with pytest.raises(DocumentError):
        joined({"fullName": 123}, "fullName", " ")


@pytest.mark.parametrize(
    "source", ["12,34", "1,,000", "12,3,456", "123,45,678", "1,000.00,1"]
)
def test_agreement_never_guesses_bad_grouping(source):
    with pytest.raises(DocumentError):
        resolve({"amount": source}, {"source": "amount", "format": "currency"})
    with pytest.raises(DocumentError):
        gross_fee({"feeAndCharges": {"example": {"grossAmount": source}}}, "example")


def test_agreement_fee_bases():
    fee = {"grossAmount": "1,180.00", "amountExcludingGST": "1,000.00"}
    body = {"feeAndCharges": {"additionalProcessingFee": fee}}
    assert gross_fee(body, "additionalProcessingFee") == Decimal("1180")
    field = {
        "source": "feeAndCharges.additionalProcessingFee.amountExcludingGST",
        "format": "currency",
    }
    assert resolve(body, field) == Decimal("1000")
    del fee["amountExcludingGST"]
    assert resolve(body, field) is None


@pytest.mark.parametrize(
    "fixture, form", [("terms", "TW_TERMS"), ("topup-english-charges", "TW_TOP_UP")]
)
def test_grouped_sanction_and_fee_pdf(client, fixture, form):
    body = json.loads(
        (Path(__file__).parent / "fixtures" / f"{fixture}.json").read_bytes()
    )
    body["loanDetails"]["loanAmount"] = "79,000.00"
    body["feeAndCharges"]["processingFee"] = {
        "grossAmount": "1,180.00",
        "amountExcludingGST": "1,000.00",
    }
    fields = json.loads(TemplateManager().paths(form, "hindi")[1].read_bytes())[
        "fields"
    ]
    with open_agreement(client.post("/generate-pdf", json=body)) as doc:
        assert cell(doc, fields["sanctioned_loan_amount"]) == "79,000.00"
        assert cell(doc, fields["processing_fee"]) == "1,000.00"


def test_kfs_postal_code_and_unrecognized_date(client):
    body = payload("kfs", "hindi")
    body["borrowerDetails"]["residentialAddress"]["pincode"] = 411007
    body["repaymentSchedule"]["installments"][0]["dueDate"] = "2026-02-29"
    route = "/generate-pdf-base64"
    response = client.post(route, params={"language": "hindi"}, json=body)
    fields = json.loads(TemplateManager().paths("TW_KFS", "hindi")[1].read_bytes())[
        "fields"
    ]
    with pymupdf.open(stream=read_result(response, route)) as doc:
        assert "411007" in kfs_cell(doc, fields["borrower_address"])
        assert "2026-02-29" in doc[-1].get_text()


@pytest.mark.parametrize("kind", ["single", "joint"])
def test_purchase_purpose_mark(client, kind):
    body = payload(kind, "hindi")
    body["application"]["purposeOfLoan"] = " PURCHASE_OF_TWO_WHEELER "
    body["residentialAddress"]["postalCode"] = 411007
    response = client.post("/generate-pdf", params={"language": "hindi"}, json=body)
    path = TemplateManager().paths("TW_APPLICATION_FORM", "hindi", kind == "single")[1]
    field = json.loads(path.read_bytes())["fields"]["loan_purpose"]
    with pymupdf.open(stream=read_result(response, "/generate-pdf")) as doc:
        page = doc[field["page"] - 1]
        marks = [
            char[2]
            for span in page.get_texttrace()
            for char in span["chars"]
            if char[0] == ord("✓")
        ]
        for option, pos in field["options"].items():
            marked = any(
                abs(x - pos["x"]) < 2 and abs(y - pos["y"]) < 2 for x, y in marks
            )
            assert marked == (option == "two wheeler purchase")
