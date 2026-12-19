"""Salesforce TW input recovery, visible disclosure placement and isolation."""

from copy import deepcopy
from hashlib import sha256
import json
import sqlite3

import pymupdf
import pytest

from adapters.salesforce_kfs import kfs
from adapters.kfs_values import currency_text
from services.template_manager import REGIONAL_LANGUAGES, TemplateManager
from test_kfs_passthrough import ROUTES, kfs_cell, read_result
from test_service import NAMES, payload


def mapping(lang="hindi"):
    return json.loads(TemplateManager().paths("TW_KFS", lang)[1].read_bytes())


@pytest.mark.parametrize("source,expected", [
    (" 79,000.00 ", "79,000.00"), ("1,23,45,678.01", "1,23,45,678.01"),
    ("12,345,678.01", "1,23,45,678.01"), ("-1,23,456", "-1,23,456.00"),
    ("1,25", "1,25"), ("1,,000", "1,,000"), ("12,3,456", "12,3,456"),
])
def test_comma_grouping(source, expected):
    assert currency_text(source) == expected


@pytest.mark.parametrize("value", ["", "  ", None, "N/A", "not available", "pending"])
def test_use_alternate_sanction(value):
    body = payload("kfs", "hindi")
    body["loanDetails"]["loanAmount"] = value
    body["applicationDetails"]["approvedLoanAmount"] = "1,00,000.05"
    before = deepcopy(body)
    normalized = kfs(body, "test", "hindi")
    missing = value is None or not value.strip()
    assert normalized["data"]["sanctioned_loan_amount"] == ("1,00,000.05" if missing else value)
    assert ("FALLBACK_SANCTIONED_LOAN_AMOUNT" in normalized["warnings"]) == missing
    assert body == before


@pytest.mark.parametrize("route", ROUTES)
def test_normalized_disclosures(client, route):
    body = payload("kfs", "hindi")
    body["metadata"].update(webtopId="001234", preferredLanguage="hi_IN")
    body["loanDetails"].update(loanAmount="79,000.00", brokenPeriodInterest=0,
                               repaymentDueDay="4th", repaymentFrequency=" MONTHLY ",
                               interestRateType=" Fixed interest rate ")
    body["feeAndCharges"]["bpiCharges"] = "100"
    body["feeAndCharges"]["processingFee"].update(grossAmount="1,180", amountExcludingGST="1,000")
    schedule = body["repaymentSchedule"]
    schedule.pop("totalInstallments")
    row = schedule["installments"][0]
    row.update(installmentNumber=19, dueDate=" 2026/12/04 ", openingPrincipal="1,23,456.78")
    row.pop("interestAmount")
    schedule["installments"].append(dict(row, installmentNumber=19, dueDate="2027-01-04T23:00:00-0500"))
    response = client.post(route + "?language=hi-IN&language=Hindi", json=body)
    data = read_result(response, route)
    warnings = response.headers["X-KFS-Warnings"].split(",")
    assert warnings == ["SCHEDULE_CELL_UNAVAILABLE"]
    assert "X-KFS-Financial-Status" not in response.headers
    with sqlite3.connect(client.app.state.sink.path) as db:
        stored = db.execute("select event from pdf_audit where trace_id=?",
                            (response.headers["X-Trace-Id"],)).fetchone()
        assert json.loads(stored[0])["kfs_warnings"] == warnings
    with pymupdf.open(stream=data) as doc:
        fields = mapping()["fields"]
        for field, expected in dict(webtop_no="001234", sanctioned_loan_amount="79,000.00",
                                    apr_sanction="79,000.00", broken_period_interest="0.00",
                                    number_of_epis="NA", processing_fee="1,000.00").items():
            assert kfs_cell(doc, fields[field]) == expected
        text = " ".join(doc[-1].get_text().split())
        assert "19 04/12/2026 1,23,456.78 1,000.00 NA 1,010.00" in text
        assert "19 04/01/2027 1,23,456.78 1,000.00 NA 1,010.00" in text


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("lang", REGIONAL_LANGUAGES)
def test_additional_disclosures(client, route, lang):
    body = payload("kfs", lang)
    body["aprCalculation"]["additionalAnnualPercentageRate"] = "19.5123"
    body["feeAndCharges"]["newFee"] = dict(displayLabel="Extra charge", grossAmount="1,180.00",
                                            amountExcludingGST="1,000.00")
    body["coBorrowerDetails"] = [{"accountName": "Joint First"}, {"accountName": NAMES[lang]},
                                 {"accountName": "Joint Third"}]
    long_address = "House 10 " + "Example Street " * 34 + "Final Road"
    body["borrowerDetails"]["residentialAddress"]["fullAddress"] = long_address
    body["repaymentSchedule"] = {}
    r = client.post(route, params={"language": lang}, json=body)
    data = read_result(r, route)
    assert r.headers["X-PDF-SHA256"] == sha256(data).hexdigest()
    assert "ADDITIONAL_DISCLOSURES" in r.headers["X-KFS-Warnings"]
    assert "EMPTY_SCHEDULE" in r.headers["X-KFS-Warnings"]
    config = mapping(lang)
    with pymupdf.open(stream=data) as doc:
        assert kfs_cell(doc, config["fields"]["coborrower_name"]) == "Joint First"
        assert kfs_cell(doc, config["fields"]["borrower_address"]) == "See note 10"
        index = config["repayment_table"]["source_page"] - 1
        assert "NA NA NA NA NA NA" in " ".join(doc[index].get_text().split())
        text = " ".join(doc[-1].get_text().split())
        assert all(value in text for value in (long_address, "19.5123", "1,180.00", "1,000.00",
                                               "Joint Third", NAMES[lang], "Extra charge", "Note 10"))
        assert "Additional disclosures" in text


@pytest.mark.parametrize("route", ROUTES)
def test_supplement_pages_and_isolation(client, route):
    body = payload("kfs", "hindi")
    body["coBorrowerDetails"] = [{"accountName": f"Borrower-{i:02}"} for i in range(16)]
    response = client.post(route, params={"language": "hindi"}, json=body)
    with pymupdf.open(stream=read_result(response, route)) as doc:
        text = " ".join(p.get_text() for p in doc)
        assert text.count("TWO-WHEELER LOAN") >= 3
        assert all(text.count(f"Borrower-{i:02}") == 1 for i in range(16))
    response = client.post(route, params={"language": "hindi"}, json=payload("kfs", "hindi"))
    assert "X-KFS-Warnings" not in response.headers
    with pymupdf.open(stream=read_result(response, route)) as doc:
        assert len(doc) == 6
        assert all("Borrower-" not in p.get_text() for p in doc)


@pytest.mark.parametrize("route", ROUTES)
def test_only_mapped_terms_affect_the_output(client, route):
    body = payload("kfs", "hindi")
    source = kfs(body, "test", "hindi")
    body["loanDetails"].update(interestRateType="Floating", repaymentFrequency="Weekly", repaymentDueDay=5)
    assert kfs(body, "test", "hindi") == source
    response = client.post(route, params={"language": "hindi"}, json=body)
    assert read_result(response, route).startswith(b"%PDF-")
    assert "X-KFS-Warnings" not in response.headers


@pytest.mark.parametrize("route", ROUTES)
def test_empty_rows_and_missing_values(client, route):
    body = payload("kfs", "hindi")
    body["repaymentSchedule"]["installments"] = []
    body["loanDetails"]["loanAmount"] = "not numeric"
    body["applicationDetails"]["approvedLoanAmount"] = "12,345.67"
    response = client.post(route, params={"language": "hindi"}, json=body)
    with pymupdf.open(stream=read_result(response, route)) as doc:
        assert "NA NA NA NA NA NA" in " ".join(doc[-1].get_text().split())
        assert kfs_cell(doc, mapping()["fields"]["sanctioned_loan_amount"]) == "not numeric"
    assert response.headers["X-KFS-Warnings"] == "EMPTY_SCHEDULE"


@pytest.mark.parametrize("route", ROUTES)
def test_unsafe_inputs_remain_errors(client, route):
    for value in (True, {"nested": 1}, ["bad"], "a\x00b"):
        body = payload("kfs", "hindi")
        body["loanDetails"]["loanAmount"] = value
        response = client.post(route, params={"language": "hindi"}, json=body)
        assert response.status_code == 422, value
        assert "pdfBase64" not in response.text and "X-PDF-SHA256" not in response.headers
    for lang in ("english", "tamil"):
        body = payload("kfs", "hindi")
        body["metadata"]["PreferredLanguage"] = lang
        response = client.post(route, params={"language": "hindi" if lang == "tamil" else lang}, json=body)
        assert response.status_code == 422 and response.json()["errorCode"] == "UNSUPPORTED_LANGUAGE"


def test_fit_repayment_amount_without_clipping():
    from services.table_generator import generate_table_pdf

    data, _ = generate_table_pdf([["12,345.67"], ["21.00"]], [{"key": "total", "width": 36,
                                "alignment": "CENTER"}], row_height=14, font_size=8,
                                available_height=28, page=8, language="hindi", row_offset=0)
    with pymupdf.open(stream=data) as doc:
        spans = [s for b in doc[0].get_text("dict")["blocks"] for line in b["lines"] for s in line["spans"]]
        assert [s["text"] for s in spans] == ["12,345.67", "21.00"]
        assert 6 <= spans[0]["size"] < 8 and spans[1]["size"] == 8
        assert all(doc[0].rect.contains(pymupdf.Rect(s["bbox"])) for s in spans)
