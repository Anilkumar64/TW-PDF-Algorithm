"""Standard T&C routing and template preservation through the public API."""

from pathlib import Path
import base64
import io
import json

from PIL import Image
import pymupdf as pdf
import pytest

from agreement_checks import open_agreement
from core.tw_paths import BASE_DIR, TERMS_FOLDER
from services.lender_signatures import lender_coordinates
from services.pdf_validator import Manifest, PdfValidationError, validate_output
from services.template_manager import REGIONAL_LANGUAGES, TemplateManager

FOOTER = pdf.Rect(24, 786, 190, 837)


def assert_footer(doc, name, date, ip):
    """Check each printed row on every page, including the signature page."""
    heading = "OTP Consent"
    if date and date != "NA":
        heading += " Available From Customer"
    for page in doc:
        lines = page.get_text(clip=FOOTER, sort=True).splitlines()
        assert [" ".join(line.split()) for line in lines if line.strip()] == [
            heading,
            f"Customer Name: {name}".rstrip(),
            f"Consent Date: {date}".rstrip(),
            f"Customer IP: {ip}".rstrip(),
        ], page.number + 1
        assert page.get_text().count("TW-20260106-Version8") == 1
        images = [pdf.Rect(image["bbox"]) for image in page.get_image_info()]
        assert sum(pdf.Rect(279, 8, 316, 42).contains(img) for img in images) == 1
        assert sum(pdf.Rect(191, 788, 421, 826).contains(img) for img in images) == 1


def sample(language):
    """Use a new standard Salesforce envelope for each request."""
    body = json.loads(
        Path(__file__).with_name("fixtures").joinpath("terms.json").read_bytes()
    )
    body["metadata"]["PreferredLanguage"] = language
    return body


def cell(doc, spec):
    """Read the text within one configured field after serialization."""
    return " ".join(doc[spec["page"] - 1].get_textbox(pdf.Rect(spec["rect"])).split())


def test_lender_target_integrity():
    """Reject a wrong page and an occupied signing area even on an otherwise identical PDF."""
    path, config, _ = TemplateManager().paths("TW_TERMS", "hindi")
    fields = json.loads(config.read_bytes())["fields"]
    with pdf.open(path) as doc:
        areas = lender_coordinates(doc, fields)
        fields["execution_place"]["page"] -= 1
        with pytest.raises(ValueError, match="signature caption"):
            lender_coordinates(doc, fields)
        area = areas[0]
        page = doc[area.pageNumber - 1]
        rect = pdf.Rect(area.llx, area.lly, area.urx, area.ury) * page.transformation_matrix
        page.draw_rect(rect, fill=(0, 0, 0))
        data = doc.tobytes()
        with pytest.raises(PdfValidationError):
            validate_output(data, doc, Manifest(), lender_coordinates=areas)


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
@pytest.mark.parametrize("path", ["/generate-pdf", "/generate-pdf-base64"])
def test_terms_api(client, language, path):
    """Verify each edition, including both independent city options and the fee basis."""
    body = sample(language)
    response = client.post(path, json=body)
    config = json.loads(
        (
            BASE_DIR
            / "config"
            / TERMS_FOLDER
            / f"TW_Terms_Conditions_{language}_fields.json"
        ).read_bytes()
    )
    fields = config["fields"]
    with open_agreement(response) as doc:
        assert len(doc) == config["page_count"]
        assert_footer(doc, "Asha Rao", "14-12-2026 10:25:40", "192.0.2.38")
        for key, expected in dict(
            execution_place="Chennai",
            borrower_name="Asha Rao",
            co_applicant_name="Kiran Rao",
            seller_code="DLR-305",
            processing_fee="1,500.00",
            additional_processing_fee="423.73",
            webtop_no="TW-DEMO-260014",
            interest_rate="20.52",
            originating_re="-",
        ).items():
            assert cell(doc, fields[key]) == expected, key
        for key, expected in [
            ("place_of_arbitration", "Chennai"),
            ("jurisdiction", "Delhi"),
        ]:
            spec = fields[key]
            drawings = doc[spec["page"] - 1].get_drawings()
            for city, (x, y) in spec["tick_centers"].items():
                assert any(
                    all(
                        abs(a - b) < 0.1
                        for a, b in zip(d["rect"], (x - 3, y - 3, x + 3, y + 2))
                    )
                    for d in drawings
                ) == (city == expected)


@pytest.mark.parametrize(
    "language,box_page,heading",
    [
        ("bengali", 8, "ঋণের বিবরণ\nঅংশ – ক"),
        ("kannada", 10, "ಸಾಲ ವಿವರಗಳ ವಿಭಾಗ\nಭಾಗ"),
    ],
)
def test_terms_part_a_page_break(client, language, box_page, heading):
    """Keep the RBI row before the centered lender page and Part A after it."""
    response = client.post("/generate-pdf", json=sample(language))
    assert response.status_code == 200
    with open_agreement(response) as doc:
        terms, lender, part_a = doc[box_page - 2], doc[box_page - 1], doc[box_page]
        url = "https://cms.rbi.org.in/cms/indexpage.html#eng"
        (row,) = terms.search_for(url)
        assert row.y1 < FOOTER.y0
        assert any(link["from"].contains(row) for link in terms.get_links())
        assert not part_a.search_for(url)
        frame = pdf.Rect()
        for drawing in lender.get_drawings():
            frame |= drawing["rect"]
        assert frame.width > 500 and frame.height > 100
        assert frame.x0 + frame.x1 == pytest.approx(lender.rect.width, abs=0.1)
        assert frame.y0 + frame.y1 == pytest.approx(lender.rect.height, abs=0.1)
        assert not lender.get_links()
        body = part_a.get_text(clip=pdf.Rect(0, 45, part_a.rect.width, FOOTER.y0))
        assert body.strip().startswith(heading)
        if language == "bengali":
            assert "শংসাপত্র প্রদান করবে" in body


def test_terms_consent_sources(client):
    """Use standard Salesforce keys and avoid carrying over prior consent."""
    body = sample("hindi")
    body["customerAcceptance"] = {
        "customerName": "Meera Shah",
        "consentDateTime": "2026-12-08T20:45:00Z",
        "consentIpAddress": "2001:db8::8",
        "ipAddress": "192.0.2.77",
    }
    for acceptance, expected in [
        (
            body["customerAcceptance"],
            ("Meera Shah", "09-12-2026 02:15:00", "2001:db8::8"),
        ),
        (
            {"ipAddress": "192.0.2.77", "eSignDateTime": "2026-12-14T04:55:40Z"},
            ("Asha Rao", "", "192.0.2.77"),
        ),
        (
            {
                "customerName": None,
                "consentDateTime": None,
                "consentIpAddress": None,
                "ipAddress": "192.0.2.77",
            },
            ("NA", "NA", "NA"),
        ),
        ({}, ("Asha Rao", "", "")),
    ]:
        body["customerAcceptance"] = acceptance
        response = client.post("/generate-pdf", json=body)
        assert response.status_code == 200, response.text[:200]
        with open_agreement(response) as doc:
            assert_footer(doc, *expected)


@pytest.mark.parametrize("language,row,field", [
    ("hindi", "additionalFeeRow", "lenderAmountExcludingGST"),
    ("bengali", "additionalContingentCharge1", "disclosure"),
    ("marathi", "additionalContingentCharge2", "disclosure"),
])
def test_optional_rows_without_a_printable_cell(client, language, row, field):
    """Allow empty optional rows, but never silently discard a value, including zero."""
    body = sample(language)
    fees = body["feeAndCharges"]
    fees["processingFee"] = {"grossAmount": 590, "amountExcludingGST": None}
    fees["documentCharges"] = {"grossAmount": 118}
    fields = json.loads(TemplateManager().paths("TW_TERMS", language)[1].read_bytes())["fields"]
    for path, empty in [("/generate-pdf", {}), ("/generate-pdf-base64", {"label": " ", field: None})]:
        fees[row] = empty
        with open_agreement(client.post(path, json=body)) as doc:
            assert cell(doc, fields["processing_fee"]) == "NA"
            assert cell(doc, fields["documentation_charges"]) == ""
    for value in (0, 12.34, "Fee"):
        fees[row] = {field: value}
        response = client.post("/generate-pdf", json=body)
        assert response.status_code == 422
        assert row in response.json()["message"]


def test_terms_presence(client):
    """Preserve absent placeholders, replace nulls, and keep a supplied zero."""
    b = sample("hindi")
    b["metadata"]["webtopId"] = None
    b["loanDetails"].pop("interestRate")
    b["loanDetails"]["loanAmount"] = 0
    b["collaborativeLendingDetails"] = {"blendedInterestRate": None}
    b["customerAcceptance"]["borrowerSignatureBase64"] = None
    b.pop("coBorrowerDetails")
    f = json.loads(
        (
            BASE_DIR / "config" / TERMS_FOLDER / "TW_Terms_Conditions_hindi_fields.json"
        ).read_bytes()
    )["fields"]
    r = client.post("/generate-pdf", json=b)
    assert r.status_code == 200
    with open_agreement(r) as doc:
        for key, text in dict(
            webtop_no="NA",
            interest_rate="<IRR %>",
            sanctioned_loan_amount="0.00",
            co_applicant_name="",
            blended_interest_rate="NA",
            borrower_signature="NA",
            co_borrower_signature="",
        ).items():
            assert cell(doc, f[key]) == text, key


@pytest.mark.parametrize(
    "language,box_page,signature_page,page_count",
    [
        ("assamese", 7, 10, 15),
        ("bengali", 8, 11, 15),
        ("gujarati", 7, 10, 15),
        ("hindi", 7, 10, 15),
        ("kannada", 10, 13, 18),
        ("malayalam", 9, 12, 16),
        ("marathi", 7, 10, 14),
        ("odia", 7, 10, 14),
        ("tamil", 9, 12, 17),
        ("telugu", 8, 11, 16),
    ],
)
def test_terms_signature_frames(client, language, box_page, signature_page, page_count):
    """Check both image slots and reject unreadable content."""
    b = sample(language)
    for name, color in [("borrower", "blue"), ("coBorrower", "green")]:
        buf = io.BytesIO()
        Image.new("RGB", (80, 30), color).save(buf, "PNG")
        b["customerAcceptance"][name + "SignatureBase64"] = base64.b64encode(
            buf.getvalue()
        ).decode()
    r = client.post("/generate-pdf", json=b)
    assert r.status_code == 200
    with open_agreement(r) as doc:
        assert_footer(doc, "Asha Rao", "14-12-2026 10:25:40", "192.0.2.38")
        config = (
            BASE_DIR
            / "config"
            / TERMS_FOLDER
            / f"TW_Terms_Conditions_{language}_fields.json"
        )
        fields = json.loads(config.read_bytes())["fields"]
        assert len(doc) == page_count
        for key in ("execution_place", "borrower_name", "co_applicant_address"):
            assert fields[key]["page"] == box_page + 1
        timestamp = fields["acceptance_timestamp"]
        # Tamil fits the signature section below the final Part A row.
        expected_page = signature_page if language == "tamil" else signature_page - 1
        assert timestamp["page"] == expected_page
        assert fields["webtop_no"]["page"] == signature_page + 1
        box = doc[box_page - 1].get_text(clip=pdf.Rect(0, 45, 595, 785))
        assert "Signed and delivered by the within named Lender" in box
        assert "Authorised Signatory/ies" in box
        assert "Signature of Applicant" not in box
        assert "Privacy Policy" not in box
        if language == "odia":
            heading = "ଋଣ ବିବରଣୀ ବିଭାଗ"
            assert heading not in box
            assert (
                doc[box_page]
                .get_text(clip=pdf.Rect(0, 45, 595, 130))
                .startswith(heading)
            )
        page = doc[signature_page - 1]
        text = page.get_text()
        assert "Privacy Policy" in text
        (policy,) = page.search_for("Please refer to the privacy policy")
        if language == "tamil":
            assert policy.y0 > timestamp["rect"][3]
        assert "Authorised Signatory/ies" in text
        assert "Signature of Applicant" in text
        (co_label,) = page.search_for("Signature of Co- Applicant")
        assert policy.y1 < co_label.y0 < co_label.y1 < FOOTER.y0
        assert "Signature Not Verified" not in text
        (link,) = page.get_links()
        assert link["uri"] == (
            "https://www.tatacapital.com/content/dam/tata-capital/pdf/footer/"
            "Privacy_Commitment.pdf"
        )
        assert link["from"].intersects(page.search_for(link["uri"])[0])
        for name in ("borrower_signature", "co_borrower_signature"):
            assert fields[name]["page"] == len(doc)
            frame = pdf.Rect(fields[name]["rect"]) + (-0.1, -0.1, 0.1, 0.1)
            assert (
                sum(
                    frame.contains(pdf.Rect(img["bbox"]))
                    for img in doc[-1].get_image_info()
                )
                == 1
            )
    b["customerAcceptance"]["borrowerSignatureBase64"] = "invalid"
    assert client.post("/generate-pdf", json=b).status_code == 422


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
@pytest.mark.parametrize(
    "fixture,name", [("terms", "name"), ("topup-english-charges", "applicantName")]
)
@pytest.mark.parametrize("path", ["/generate-pdf", "/generate-pdf-base64"])
def test_annexure_minimum(client, language, fixture, name, path):
    """Require a borrower, and reject malformed amounts when supplied."""
    metadata = json.loads(
        Path(__file__).with_name("fixtures").joinpath(fixture + ".json").read_bytes()
    )["metadata"]
    metadata.update(PreferredLanguage=language, requestId="issuance-test")
    body = {"metadata": metadata}
    response = client.post(path, json=body)
    fields = {item["field"] for item in response.json()["errorDetails"]}
    assert "x-signature-coordinates-base64" not in response.headers
    assert fields == {"borrowerDetails." + name}
    assert (
        response.status_code == 422 and response.json()["requestId"] == "issuance-test"
    )
    assert {"pdfBase64", "base64Data", "coordinates"}.isdisjoint(response.json())
    for bad_name, bad_amount in [
        (None, 1),
        (" ", 1),
        ("NA", 1),
        (123, 1),
        ("Asha", "not-a-number"),
        ("Asha", ""),
        ("Asha", True),
    ]:
        body.update(
            borrowerDetails={name: bad_name}, loanDetails={"loanAmount": bad_amount}
        )
        response = client.post(path, json=body)
        assert response.status_code == 422
        assert {"pdfBase64", "base64Data", "coordinates"}.isdisjoint(response.json())


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
@pytest.mark.parametrize("kind,selector", [
    ("TW_TERMS", "TWO_WHELLER_ANNEXURE"), ("TW_TOP_UP", "TWO_WHEELER_TOPUP_ANNEXURE"),
])
@pytest.mark.parametrize("path", ["/generate-pdf", "/generate-pdf-base64"])
def test_direct_valuation_and_borrower(client, language, kind, selector, path):
    """Keep the valuation in the label cell and preserve the preprinted payee columns."""
    body = {
        "metadata": {"documentType": selector, "preferredLanguage": language},
        "borrowerDetails": {"applicantName": "Asha Rao", "name": "Ignored Alias"},
        "loanDetails": {"sanctionedLoanAmount": None},
        "feesAndCharges": {"valuationFees": "12345.675"},
    }
    template, config, _ = TemplateManager().paths(kind, language)
    fields = json.loads(config.read_bytes())["fields"]
    fee = fields["valuation_fees"]
    with open_agreement(client.post(path, json=body)) as doc, pdf.open(template) as original:
        assert cell(doc, fields["borrower_name"]) == "Asha Rao"
        assert cell(doc, fields["sanctioned_loan_amount"]) == "NA"
        assert cell(doc, fee) == "12,345.68"
        page = fee["page"] - 1
        x0, y0, x1, y1 = fee["rect"]
        right = pdf.Rect(x1 + 1, y0, doc[page].rect.width, y1)
        assert doc[page].get_pixmap(clip=right).digest == original[page].get_pixmap(clip=right).digest
        if "label_lines" in fee:
            assert all(line in doc[page].get_text() for line in fee["label_lines"])


@pytest.mark.parametrize("kind,selector", [
    ("TW_TERMS", "TWO_WHELLER_ANNEXURE"), ("TW_TOP_UP", "TWO_WHEELER_TOPUP_ANNEXURE"),
])
def test_optional_direct_charges(client, kind, selector):
    """A missing sanction is allowed. Each valuation is independent of preceding requests."""
    body = {
        "metadata": {"documentType": selector, "preferredLanguage": "hindi"},
        "borrowerDetails": {"name": "Rao"},
        "feesAndCharges": {},
    }
    fields = json.loads(TemplateManager().paths(kind, "hindi")[1].read_bytes())["fields"]
    for fees, expected in [
        ({"valuationFees": -120.125}, "-120.13"),
        ({"valuationFees": 0}, "0.00"),
        ({"valuationFees": None}, "NA"),
        ({}, ""),
    ]:
        body["feesAndCharges"] = fees
        with open_agreement(client.post("/generate-pdf", json=body)) as doc:
            assert cell(doc, fields["borrower_name"]) == "Rao"
            assert cell(doc, fields["valuation_fees"]) == expected
            assert cell(doc, fields["sanctioned_loan_amount"]) == ("" if kind == "TW_TERMS" else "NA")
    body["feesAndCharges"] = {"valuationFees": True}
    assert client.post("/generate-pdf", json=body).status_code == 422


@pytest.mark.parametrize("kind,fixture", [
    ("TW_TERMS", "terms"), ("TW_TOP_UP", "topup-english-charges"),
])
@pytest.mark.parametrize("path", ["/generate-pdf", "/generate-pdf-base64"])
def test_legacy_annexure_aliases_and_missing_sanction(client, kind, fixture, path):
    """No requested amount substitution or recalculation when the sanction is absent."""
    body = json.loads(Path(__file__).with_name("fixtures").joinpath(fixture + ".json").read_bytes())
    body["metadata"].update(PreferredLanguage="hindi", webtopId="PRIMARY")
    body["applicationDetails"].update(webtopId="SECONDARY", requiredLoanAmount=777)
    body["loanDetails"].pop("loanAmount")
    body["loanDetails"]["brokenPeriodInterest"] = 66
    body["feeAndCharges"]["bpiCharges"] = 0
    body["aprCalculation"].update(annualPercentageRate=22.125, calculatedAPR=25)
    fields = json.loads(TemplateManager().paths(kind, "hindi")[1].read_bytes())["fields"]
    with open_agreement(client.post(path, json=body)) as doc:
        assert cell(doc, fields["webtop_no"]) == "PRIMARY"
        assert cell(doc, fields["broken_period_interest"]) == "0.00"
        assert cell(doc, fields["annual_percentage_rate"]) == "22.125"
        assert cell(doc, fields["sanctioned_loan_amount"]) == ("" if kind == "TW_TERMS" else "NA")


@pytest.mark.parametrize("kind", ["TW_TERMS", "TW_TOP_UP"])
def test_regional_annexure_files(kind):
    """Catch stale PDFs or field maps even when the registry ignores them."""
    manager = TemplateManager()
    resources = [manager.paths(kind, language) for language in REGIONAL_LANGUAGES]
    for index, pattern in ((0, "*.pdf"), (1, "*_fields.json")):
        directory = resources[0][index].parent
        assert set(directory.rglob(pattern)) == {paths[index] for paths in resources}


@pytest.mark.parametrize("kind", ["TW_TERMS", "TW_TOP_UP"])
def test_regional_annexure_readiness(client, kind):
    """All three views of support must match the ten active regional editions."""
    response = client.get("/ready")
    assert response.status_code == 200
    entry = response.json()["documentTypes"][kind]
    assert entry["status"] == "READY"
    assert len(entry["languages"]) == 10
    assert set(entry["languages"]) == set(entry["resources"]) == set(REGIONAL_LANGUAGES)
    assert entry["availability"] == dict.fromkeys(REGIONAL_LANGUAGES, "READY")


@pytest.mark.parametrize("fixture", ["terms", "topup-english-charges"])
@pytest.mark.parametrize("path", ["/generate-pdf", "/generate-pdf-base64"])
@pytest.mark.parametrize(
    "key,language,query",
    [
        ("PreferredLanguage", "english", None),
        ("preferredLanguage", "  EnGLisH ", None),
        ("PreferredLanguage", "hindi", "english"),
        ("PreferredLanguage", "English", "english"),
    ],
)
def test_annexure_english_rejected(client, fixture, path, key, language, query):
    """An English request must never issue an agreement in a fallback language."""
    body = json.loads(
        Path(__file__).with_name("fixtures").joinpath(fixture + ".json").read_bytes()
    )
    body["metadata"].pop("PreferredLanguage")
    body["metadata"][key] = language
    response = client.post(path, json=body, params={"language": query} if query else {})
    assert response.status_code == 422
    assert response.json()["errorCode"] == "UNSUPPORTED_LANGUAGE"
    assert {"pdfBase64", "base64Data", "coordinates"}.isdisjoint(response.json())
    assert "content-disposition" not in response.headers
