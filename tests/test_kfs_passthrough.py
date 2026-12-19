"""Read both representations of the same synthetic, deliberately inconsistent loan."""

import base64
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
import json

import pymupdf
import pytest
from PIL import Image

from settings import MAX_KFS_ROWS
from test_service import NAMES, payload
from services.template_manager import REGIONAL_LANGUAGES, TemplateManager

ROUTES = ("/generate-pdf", "/generate-pdf-base64")


def irregular(language, count):
    """Build a schedule with deliberately irregular dates and amounts for the selected language."""
    body = payload("kfs", language)
    body["loanDetails"].update(
        loanTenureMonths=0,
        totalInterest=-678.12,
        totalRepaymentAmount=1234567.89,
        emiAmount=221.47,
        interestRate="12.34567",
    )
    fees = body["feeAndCharges"]
    fees.update(feeChargesGST=1.23, gstRate=145, feeChargesPayable=37.64)
    fees["additionalProcessingFee"].update(grossAmount=-1, amountExcludingGST="423.725")
    fees["processingFee"].update(grossAmount=-5, amountExcludingGST=89.37)
    schedule = body["repaymentSchedule"]
    schedule.update(
        totalInstallments=17, totalPrincipal=12, totalInterest=34, totalRepayment=56
    )
    schedule["installments"] = [
        dict(
            installmentNumber=i + 1,
            dueDate=(date(2028, 1, 19) - timedelta(days=i)).isoformat(),
            openingPrincipal=23000 + i,
            principalAmount=-100 - i,
            interestAmount=0,
            installmentAmount=901 + i,
        )
        for i in range(count)
    ]
    return body


def read_result(response, route):
    """Check response headers and extract PDF bytes from either endpoint."""
    assert response.status_code == 200, response.text[:300]
    assert response.headers["cache-control"] == "no-store"
    if route == ROUTES[0]:
        assert response.headers["content-type"] == "application/pdf"
        assert "attachment" in response.headers["content-disposition"]
        return response.content
    assert response.headers["content-type"].startswith("application/json")
    result = response.json()
    assert result["status"] == "SUCCESS" and result["mimeType"] == "application/pdf"
    data = base64.b64decode(result["pdfBase64"], validate=True)
    assert len(data) == result["sizeBytes"]
    with pymupdf.open(stream=data) as doc:
        assert len(doc) == result["pageCount"]
    return data


def check_headings(doc, table):
    """Measure visible heading ink on the first and repeated schedule grids."""
    edges = (72.8, 150.4, 215.1, 307.3, 385.2, 449.0, 555.3)
    start = table["source_page"] - 1
    for index in (start, start + 1):
        page = doc[index]
        bottom = table["header_rect"][3]
        if index != start:
            bottom += table["continuation_header_y"] - table["header_rect"][1]
        top = bottom - 41.4
        strokes = [span["bbox"] for span in page.get_texttrace() if span["type"] == 1]
        for left, right in zip(edges, edges[1:]):
            cell = pymupdf.Rect(left + 1.5, top + 1.5, right - 1.5, bottom - 1.5)
            assert any(cell.intersects(box) for box in strokes)
            pix = page.get_pixmap(
                clip=cell, matrix=pymupdf.Matrix(4, 4), colorspace=pymupdf.csGRAY
            )
            ink = Image.frombytes("L", (pix.width, pix.height), pix.samples)
            x0, y0, x1, y1 = ink.point(lambda v: 255 if v < 180 else 0).getbbox()
            assert abs(x0 + x1 - pix.width) <= 8  # One point at 4x resolution
            assert abs(y0 + y1 - pix.height) <= 8


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
@pytest.mark.parametrize(
    "kind,count",
    [("single", 0), ("joint", 0), ("kfs", 1), ("kfs", 24), ("kfs", MAX_KFS_ROWS)],
)
def test_pair(client, language, kind, count):
    """Compare binary and Base64 output for each application variant and KFS schedule."""
    body = irregular(language, count) if count else payload(kind, language)
    template, mapping, _ = TemplateManager().paths(
        "TW_KFS" if count else "TW_APPLICATION_FORM", language, kind == "single"
    )
    with pymupdf.open(template) as master:
        pages = len(master)
    results = []
    for route in ROUTES:
        response = client.post(route, params={"language": language}, json=body)
        data = read_result(response, route)
        for key, path in [("Template", template), ("Mapping", mapping)]:
            assert (
                response.headers[f"X-{key}-SHA256"]
                == sha256(path.read_bytes()).hexdigest()
            )
        with pymupdf.open(stream=data) as doc:
            assert not doc.is_repaired and not doc.needs_pass
            assert len(doc) > pages if count == MAX_KFS_ROWS else len(doc) >= pages
            text = " ".join(" ".join(page.get_text() for page in doc).split())
            assert NAMES[language] in text
            if count == MAX_KFS_ROWS:
                check_headings(doc, json.loads(mapping.read_bytes())["repayment_table"])
            results.append((text, len(doc)))
            for page in doc:
                pix = page.get_pixmap(
                    matrix=pymupdf.Matrix(0.5, 0.5), colorspace=pymupdf.csGRAY
                )
                assert min(pix.samples) < 180
            if not count:
                assert ("Joint Marker" in text) == (kind == "joint")
                continue
            fields = json.loads(mapping.read_bytes())["fields"]
            for name, expected in (
                ("number_of_epis", "17"),
                ("other_charges", "423.73"),
                ("total_gst", "1.23"),
                ("epi_amount", "221.47"),
            ):
                f = fields[name]
                rect = (
                    f["rect"]
                    if "rect" in f
                    else (f["x"], f["y"] - 10, f["x"] + f["max_width"], f["y"] + 4)
                )
                assert expected in doc[f["page"] - 1].get_text(clip=rect), name
            for value in (
                "-678.12",
                "12,34,567.89",
                "221.47",
                "12.34567",
                "37.64",
                "423.73",
                "89.37",
                "1.23",
                "0 months",
            ):
                assert value in text, value
            pos = -1
            for row in body["repaymentSchedule"]["installments"]:
                day = date.fromisoformat(row["dueDate"]).strftime("%d/%m/%Y")
                amounts = [
                    f"{Decimal(row[k]):,.2f}"
                    for k in (
                        "openingPrincipal",
                        "principalAmount",
                        "interestAmount",
                        "installmentAmount",
                    )
                ]
                line = " ".join([str(row["installmentNumber"]), day, *amounts])
                assert text.count(line) == 1, line
                assert text.index(line) > pos
                pos = text.index(line)
    assert results[0] == results[1]


def kfs_cell(doc, field):
    """Read complete words in the cell, excluding overlapping bounds of nearby Indic glyphs."""
    rect = field["rect"] if "rect" in field else (
        field["x"], field["y"] - 10, field["x"] + field["max_width"], field["y"] + 4
    )
    # Serialized label origins can differ by a few ten-thousandths of a point.
    box = pymupdf.Rect(rect) + (-0.001, -0.001, 0.001, 0.001)
    words = doc[field["page"] - 1].get_text("words")
    return " ".join(w[4] for w in words if box.contains(pymupdf.Rect(w[:4])))


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
@pytest.mark.parametrize("route", ROUTES)
def test_salesforce_loan_and_fee_cells(client, language, route):
    """Reproduce the conflicting sanction and high-precision net fees on both routes."""
    body = payload("kfs", language)
    body["loanDetails"].update(loanAmount=79000, annualPercentageRate=23.37,
                               netDisbursementAmount=77817, brokenPeriodInterest=0)
    body["applicationDetails"]["approvedLoanAmount"] = 79068
    body["aprCalculation"]["annualPercentageRate"] = 31
    fees = body["feeAndCharges"]
    fees.update(feeChargesGST="1.235", bpiCharges=758, netDisbursementAmount=90000)
    fees["processingFee"]["amountExcludingGST"] = "790.677966101694915254237288135593"
    fees["documentCharges"]["amountExcludingGST"] = "211.864406779661016949152542372881"
    data = read_result(client.post(route, params={"language": language}, json=body), route)
    fields = json.loads(TemplateManager().paths("TW_KFS", language)[1].read_bytes())["fields"]
    with pymupdf.open(stream=data) as doc:
        for key, expected in {
            "sanctioned_loan_amount": "79,000.00",
            "annual_percentage_rate": "23.37",
            "broken_period_interest": "0.00",
            "processing_fee": "790.68",
            "documentation_charges": "211.86",
            "total_gst": "1.24",
            "net_disbursed_amount": "77,817.00",
        }.items():
            assert kfs_cell(doc, fields[key]) == expected, key


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
@pytest.mark.parametrize("route", ROUTES)
def test_net_fee_cells_without_net_amounts(client, language, route):
    """Gross fees identify a row but cannot supply or calculate a pre-tax amount."""
    body = payload("kfs", language)
    fees = body["feeAndCharges"]
    fees.update(
        processingFee={"grossAmount": 1180},
        documentCharges={"grossAmount": 0, "amountExcludingGST": None},
        cppInsurance={"grossAmount": -118},
        hdfcInsurance={"grossAmount": 590, "amountExcludingGST": None},
        aigInsurance={"grossAmount": 236},
        additionalProcessingFee={"grossAmount": 500},
        feeChargesGST=81.37,
    )
    data = read_result(client.post(route, params={"language": language}, json=body), route)
    fields = json.loads(TemplateManager().paths("TW_KFS", language)[1].read_bytes())["fields"]
    with pymupdf.open(stream=data) as doc:
        for key in ("processing_fee", "documentation_charges", "cpp_charges",
                    "hdfc_life_insurance", "tata_aig_insurance", "other_charges"):
            assert kfs_cell(doc, fields[key]) == "NA", key
        assert kfs_cell(doc, fields["additional_processing_fee_label"]) == "Addl. processing fee"
        assert kfs_cell(doc, fields["total_gst"]) == "81.37"


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize(
    "path,value",
    [
        ("loanDetails.loanAmount", "1,23.00"),
        ("loanDetails.loanTenureMonths", True),
        ("repaymentSchedule.totalInterest", "Infinity"),
        ("repaymentSchedule.totalPrincipal", "NaN"),
        ("repaymentSchedule.totalRepayment", "1e9999"),
        ("repaymentSchedule.totalInstallments", False),
        ("loanDetails.interestRateType", "Floating"),
        ("loanDetails.repaymentFrequency", "Weekly"),
        ("loanDetails.repaymentDueDay", 22),
        ("aprCalculation.additionalAnnualPercentageRate", "invalid"),
        ("feeAndCharges.gstRate", "NaN"),
        ("feeAndCharges.feeChargesGST", "invalid"),
        ("feeAndCharges.additionalProcessingFee", {"grossAmount": "NaN"}),
        ("feeAndCharges.processingFee", {"grossAmount": True}),
        ("feeAndCharges.unknownFee", {"grossAmount": "invalid"}),
        ("repaymentSchedule.installments", [False]),
        ("metadata.currency", "USD"),
    ],
)
def test_passthrough_and_malformed_shapes(client, route, path, value):
    """Only malformed mapped cell types and malformed rows prevent rendering."""
    b = irregular("hindi", 1)
    section, field = path.split(".")
    b[section][field] = value
    response = client.post(route, params={"language": "hindi"}, json=b)
    if path not in {"loanDetails.loanTenureMonths", "repaymentSchedule.totalInstallments",
                    "repaymentSchedule.installments"}:
        assert read_result(response, route).startswith(b"%PDF-")
        assert "X-KFS-Financial-Status" not in response.headers
        return
    assert response.status_code == 422
    error = response.json()
    assert (
        error["status"] == "ERROR" and error["errorCode"] and "pdfBase64" not in error
    )


@pytest.mark.parametrize("route", ROUTES)
def test_limits(client, route):
    """Reject oversized schedules but print NA when neither sanction value exists."""
    response = client.post(route, params={"language": "hindi"}, json=irregular("hindi", MAX_KFS_ROWS + 1))
    assert response.status_code == 422 and response.json()["status"] == "ERROR"
    body = irregular("hindi", 1)
    del body["loanDetails"]["loanAmount"]
    del body["applicationDetails"]["approvedLoanAmount"]
    response = client.post(route, params={"language": "hindi"}, json=body)
    assert "SANCTION_AMOUNT_UNAVAILABLE" in response.headers["X-KFS-Warnings"]
    fields = json.loads(TemplateManager().paths("TW_KFS", "hindi")[1].read_bytes())["fields"]
    with pymupdf.open(stream=read_result(response, route)) as doc:
        for key in ("sanctioned_loan_amount", "apr_sanction"):
            assert kfs_cell(doc, fields[key]) == "NA"


@pytest.mark.parametrize("route", ROUTES)
def test_flat_and_isolation(client, route):
    """Check flat request handling and isolation between successive documents."""
    from test_financial_contract import schedule

    b = schedule()
    b.update(formType="TW_KFS", number_of_installments=9)
    b["data"].update(
        number_of_epis=8, schedule_as_of_date="2026-12-03", borrower_name="AlphaExample"
    )
    b["repaymentSchedule"][1].update(date="17/02/2026", total="19.01")
    first = read_result(client.post(route, json=b), route)
    b["data"]["borrower_name"] = "BetaExample"
    second = read_result(client.post(route, json=b), route)
    for data, current, other in [
        (first, "AlphaExample", "BetaExample"),
        (second, "BetaExample", "AlphaExample"),
    ]:
        with pymupdf.open(stream=data) as doc:
            text = " ".join(p.get_text() for p in doc)
            assert current in text and other not in text
            assert "17/02/2026" in text and "19.01" in text


@pytest.mark.parametrize("gst", [None, "omitted", 0, -12.5])
def test_salesforce_gst_only(client, gst):
    """Never derive GST from a supplied gross and net pair, whether complete or partial."""
    body = payload("kfs", "marathi")
    fees = body["feeAndCharges"]
    fees["additionalProcessingFee"] = {"amountExcludingGST": "423.728813559322"}
    if gst == "omitted":
        del fees["feeChargesGST"]
    else:
        fees["feeChargesGST"] = gst
        fees["additionalProcessingFee"]["grossAmount"] = 500
    data = read_result(client.post(ROUTES[0], params={"language": "marathi"}, json=body), ROUTES[0])
    fields = json.loads(TemplateManager().paths("TW_KFS", "marathi")[1].read_bytes())["fields"]
    with pymupdf.open(stream=data) as doc:
        f = fields["total_gst"]
        rect = (f["x"], f["y"] - 10, f["x"] + f["max_width"], f["y"] + 4)
        expected = "NA" if gst in (None, "omitted") else f"{gst:.2f}"
        assert doc[f["page"] - 1].get_text(clip=rect).strip() == expected
        f = fields["other_charges"]
        assert doc[f["page"] - 1].get_text(clip=f["rect"]).strip() == "423.73"


@pytest.mark.parametrize("fault", ["font", "corrupt", "mapping", "size"])
def test_no_output_on_resource_failure(client, fault, monkeypatch, tmp_path):
    """Ensure a resource failure cannot return a partial PDF."""
    import main
    from services import application_script, pdf_validator

    if fault == "font":
        monkeypatch.setattr(application_script, "FONTS", tmp_path)
        application_script.face.cache_clear()
        application_script.coverage.cache_clear()
    elif fault == "size":
        monkeypatch.setattr(pdf_validator, "MAX_PDF_BYTES", 10)
    else:
        candidate = TemplateManager(tmp_path)
        pdf, config, _ = candidate.paths("TW_KFS", "hindi")
        pdf.parent.mkdir(parents=True)
        config.parent.mkdir(parents=True)
        original, mapping, _ = TemplateManager().paths("TW_KFS", "hindi")
        pdf.write_bytes(b"broken" if fault == "corrupt" else original.read_bytes())
        config.write_bytes(b"{" if fault == "mapping" else mapping.read_bytes())
        monkeypatch.setitem(main.app.state._state, "templates", candidate)
        monkeypatch.setenv("REQUIRE_TEMPLATE_APPROVAL", "0")
    r = client.post(ROUTES[0], params={"language": "hindi"}, json=irregular("hindi", 1))
    assert r.status_code in (404, 409, 422, 500, 503) and r.json()["status"] == "ERROR"


def test_temporary_storage_failure(tmp_path, monkeypatch):
    """Simulate temporary storage failure during the database probe."""
    from services import audit
    from unittest.mock import Mock

    sink = audit.DatabaseSink(path=str(tmp_path / "audit.db"))
    sink.initialize(30)
    monkeypatch.setattr(
        audit.tempfile, "TemporaryFile", Mock(side_effect=OSError("test"))
    )
    with pytest.raises(OSError):
        sink.probe()


@pytest.mark.parametrize("route", ROUTES)
def test_auth_and_syntax(client, route):
    """Check authentication and malformed request handling for each endpoint."""
    for key in ("", "bad"):
        assert (
            client.post(route, headers={"X-API-Key": key}, json={}).status_code == 401
        )
    for raw in (b"{", b'{"loan": NaN}', b'{"loan": Infinity}'):
        response = client.post(route, content=raw)
        assert response.status_code == 422 and response.json()["status"] == "ERROR"
