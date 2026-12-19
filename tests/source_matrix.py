"""Opt-in local API checks. Run with python -m pytest -q tests/source_matrix.py."""

from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3

import pymupdf
import pytest

from agreement_checks import open_agreement
from services.audit import signature
from services.template_manager import TemplateManager
from test_kfs_passthrough import ROUTES, irregular, kfs_cell, read_result
from test_service import NAMES, payload
from test_terms import cell

FORMS = {
    "single": "TW_APPLICATION_FORM",
    "joint": "TW_APPLICATION_FORM",
    "kfs": "TW_KFS",
    "terms": "TW_TERMS",
    "topup": "TW_TOP_UP",
}
# Amounts are test expectations. Do not derive these strings using the renderer.
MONEY = [
    (79000, "79,000.00"),
    (0, "0.00"),
    (-1234, "-1,234.00"),
    ("79000.005", "79,000.01"),
    ("12,34,567.89", "12,34,567.89"),
    ("123,456.78", "1,23,456.78"),
    ("79,000.00", "79,000.00"),
    ("-1,234.565", "-1,234.57"),
    (None, None),
    ("00042.30", "42.30"),
]


def example(kind, lang, case, name):
    amount, expected = MONEY[case]
    if kind == "kfs":
        body = irregular(lang, [1, 0, 2, 24, 36, 48, 121, 3, 1, 4][case])
        body["borrowerDetails"]["accountName"] = name
        body["loanDetails"]["loanAmount"] = amount
        body["applicationDetails"]["approvedLoanAmount"] = 79068
        if case == 3:
            body["borrowerDetails"]["residentialAddress"]["pincode"] = 411007
            body["repaymentSchedule"]["installments"][0]["dueDate"] = "2026-02-29"
        if case == 9:
            body["repaymentSchedule"]["installments"][0].update(
                dueDate=None, installmentNumber="009", interestAmount=None
            )
        return body, expected or "79,068.00"
    if kind in ("terms", "topup"):
        standard = kind == "terms"
        if case in (5, 6, 7):
            selector = (
                "two_wheller_annexure" if standard else "TWO_WHEELER_TOPUP_ANNEXURE"
            )
            return {
                "metadata": {"documentType": selector, "preferredLanguage": lang},
                "borrowerDetails": {"applicantName": name},
                "loanDetails": {"sanctionedLoanAmount": amount},
                "feesAndCharges": {"processingFees": "1,234.50"},
                "customerConsent": {"customerName": name},
            }, expected
        fixture = "terms.json" if standard else "topup-english-charges.json"
        body = json.loads(
            Path(__file__).with_name("fixtures").joinpath(fixture).read_bytes()
        )
        body["metadata"]["PreferredLanguage"] = lang
        borrower = body["borrowerDetails"]
        key = "name" if standard else "applicantName"
        if case == 9:
            del borrower[key]
            key = "applicantName" if standard else "name"
        borrower[key] = name
        body["customerAcceptance"]["customerName"] = name
        body["loanDetails"]["loanAmount"] = amount
        return body, expected or "NA"
    body = payload(kind, lang)
    body["applicant"]["fullName"] = name
    body["schemeDetails"]["loanAmount"] = 61000 + case
    if case == 1:
        body["applicant"]["photo"] = None
    elif case == 2:
        body["residentialAddress"]["postalCode"] = 411007
    elif case == 3:
        body["application"]["purposeOfLoan"] = " PURCHASE_OF_TWO_WHEELER "
    elif case == 4:
        body["applicant"].update(
            fullName=None, firstName=name, middleName=None, lastName=""
        )
    elif case == 5:
        body["applicant"]["identityDetails"]["panAvailable"] = False
    elif case == 6:
        body["permanentAddress"] = {"sameAsCurrentAddress": True}
    elif case == 7:
        body["applicant"]["dateOfBirth"] = "2000-02-29"
    elif case == 8:
        body["references"] = []
    elif case == 9:
        body["application"]["applicationType"] = "TWO_WHEELER"
    return body, str(61000 + case)


def check_audit(client, response):
    with closing(sqlite3.connect(client.app.state.sink.path)) as db:
        (row,) = db.execute(
            "select event from pdf_audit where trace_id=?",
            (response.headers["x-trace-id"],),
        ).fetchall()
    event = json.loads(row[0])
    mac = event.pop("event_hmac")
    assert signature(client.app.state.audit_secret, event) == mac
    for key in ("pdf", "template", "mapping"):
        assert event[key + "_sha256"] == response.headers[f"X-{key}-SHA256"]


@pytest.mark.parametrize("kind", FORMS)
@pytest.mark.parametrize("lang", NAMES)
@pytest.mark.parametrize("case", range(len(MONEY)))
def test_output(client, kind, lang, case):
    name = f"Sample {kind.title()} {case}"
    body, expected = example(kind, lang, case, name)
    form = FORMS[kind]
    _, mapping, _ = TemplateManager().paths(form, lang, kind == "single")
    config = json.loads(mapping.read_bytes())
    fields = config["fields"]
    texts = []
    for route in ROUTES:
        response = client.post(route, params={"language": lang}, json=body)
        assert response.status_code == 200, response.text[:400]
        assert response.headers["X-Template-SHA256"] == config["template_sha256"]
        assert (
            response.headers["X-Mapping-SHA256"]
            == sha256(mapping.read_bytes()).hexdigest()
        )
        check_audit(client, response)
        if kind in ("topup", "terms"):
            with open_agreement(response) as doc:
                assert cell(doc, fields["borrower_name"]) == name
                assert cell(doc, fields["sanctioned_loan_amount"]) == expected
                if case in (5, 6, 7):
                    assert cell(doc, fields["processing_fee"]) == "1,234.50"
                texts.append([page.get_text() for page in doc])
        else:
            data = read_result(response, route)
            assert response.headers["X-PDF-SHA256"] == sha256(data).hexdigest()
            with pymupdf.open(stream=data) as doc:
                texts.append([page.get_text() for page in doc])
                if kind == "kfs":
                    if case == 3:
                        assert "411007" in kfs_cell(doc, fields["borrower_address"])
                        assert any("2026-02-29" in page for page in texts[-1])
                    assert kfs_cell(doc, fields["borrower_name"]) == name
                    for key in ("sanctioned_loan_amount", "apr_sanction"):
                        assert kfs_cell(doc, fields[key]) == expected
                else:
                    assert len(doc) == 4
                    if case == 2:
                        assert any("411007" in page for page in texts[-1])
                    assert kfs_cell(doc, fields["applicant_name"]) == name
                    assert kfs_cell(doc, fields["loan_amount"]) == expected
                    assert any("Joint Marker" in page for page in texts[-1]) == (
                        kind == "joint"
                    )
    assert texts[0] == texts[1]
