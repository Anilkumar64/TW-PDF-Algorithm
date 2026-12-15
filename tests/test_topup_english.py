"""Top-Up routing, serialization and template layout checks."""

import base64
from functools import lru_cache
import json
from pathlib import Path

import pymupdf as pdf
import pytest

from core.tw_paths import BASE_DIR, JOURNEY
from services.template_manager import TemplateManager, LANGUAGES
from services.document_router import route_and_generate
from services.errors import DocumentError
from adapters.salesforce_topup import topup

FOLDER = JOURNEY / "TW-Top-Up T&C"
CONFIG = BASE_DIR / "config" / FOLDER / "TW_Top_Up_english_fields.json"
FIXTURE = Path(__file__).parent / "fixtures/topup-english.json"
FOOTER = pdf.Rect(24, 786, 190, 837)


LOAN_DETAIL_VALUES = (
    "execution_place",
    "execution_date",
    "borrower_name",
    "borrower_constitution",
    "borrower_address",
    "co_applicant_name",
    "co_applicant_constitution",
    "co_applicant_address",
    "vehicle_model",
    "engine_number",
    "chassis_number",
    "vehicle_registration",
    "seller_code",
    "asset_cost",
)


@lru_cache(maxsize=1)
def preview_manager():
    """Reuse the worker's template cache across offline rendering checks."""
    return TemplateManager()


def preview(body, language="english"):
    """Render with the same adapter, template manager and router as HTTP requests."""
    body["metadata"]["PreferredLanguage"] = language
    req = topup(body, [], "PREVIEW", LANGUAGES)
    manager = preview_manager()
    result, count, unused = route_and_generate(req, manager)
    assert unused == []
    mapping = manager.mapping(req.formType, language)
    assert count == mapping["page_count"]
    with pdf.open(stream=result) as saved:
        assert len(saved) == mapping["page_count"]
        if language == "english":
            assert not saved[5].search_for(
                "Loan details section", clip=pdf.Rect(0, 720, 595, 780)
            )
            (heading,) = saved[7].search_for("Loan details section")
            (part,) = saved[7].search_for("Part A")
            (label,) = saved[7].search_for("Loan Details:")
            assert heading.y1 < part.y0 < part.y1 < label.y0
            assert not saved[9].search_for("<IRR %>")
            assert not saved[9].search_for("Webtop No.")
        for key, field in mapping["fields"].items():
            page = saved[field["page"] - 1]
            if "tick_centers" in field and (body.get("borrowerDetails") or {}).get(
                "arbitrationJurisdiction"
            ):
                city = body["borrowerDetails"]["arbitrationJurisdiction"]
                x, y = field["tick_centers"][city]
                assert any(
                    abs(d["rect"] - pdf.Rect(x - 3, y - 3, x + 3, y + 2)) < 0.1
                    for d in page.get_drawings()
                )
                continue
            rect = pdf.Rect(field["rect"])
            words = page.get_text("words", clip=rect)
            assert words, key
            if key in LOAN_DETAIL_VALUES:
                assert abs(min(w[0] for w in words) - rect.x0) < 0.2, key
    return result


@pytest.mark.parametrize("scenario", ["joint", "single", "null", "zero"])
def test_english_annexure(scenario):
    """Check every rendered field with and without optional Salesforce data."""
    body = json.loads(FIXTURE.read_bytes())
    if scenario == "single":
        body["coApplicantDetails"] = None
    if scenario == "null":
        for key, section in body.items():
            if key != "metadata":
                body[key] = dict.fromkeys(section)
        body["metadata"]["webtopId"] = None
    if scenario == "zero":
        body["loanDetails"]["emiAmount"] = 0
        body["feeAndCharges"]["processingFee"]["amountExcludingGST"] = -423.728813559322
    with pdf.open(stream=preview(body)) as doc:
        assert ("Kiran Rao" in doc[7].get_text()) == (scenario in ("joint", "zero"))
        if scenario == "zero":
            assert "-423.73" in doc[9].get_text()
            assert doc[9].get_textbox(pdf.Rect(264, 318, 367, 390)).strip() == "0.00"


def test_conflicting_apr():
    """Reject competing APR values for the same disclosure."""
    body = json.loads(FIXTURE.read_bytes())
    body["aprCalculation"]["calculatedAPR"] = 99
    with pytest.raises(DocumentError, match="Conflicting"):
        preview(body)


@pytest.mark.parametrize("city", ["Delhi", "Kolkata", "Kochi"])
def test_other_printed_cities(city):
    """Check the remaining printed options and the alternate timestamp."""
    body = json.loads(FIXTURE.read_bytes())
    body["borrowerDetails"]["arbitrationJurisdiction"] = city
    body["customerAcceptance"].update(
        consentDateTimeIST=None, eSignDateTime="2026-12-14T04:55:40Z"
    )
    with pdf.open(stream=preview(body)) as doc:
        assert "14/12/2026 10:25:40 IST" in doc[8].get_text()
        for page in doc:
            footer = page.get_text(clip=FOOTER, sort=True)
            assert "Available From Customer" not in footer
            assert "Consent Date: NA" in footer


@pytest.mark.parametrize("case", ["populated", "absent", "zero", "negative", "null"])
def test_fee_cells(case):
    """Read the actual lender, insurer and disclosure cells after serialization."""
    body = json.loads(FIXTURE.with_name("topup-english-charges.json").read_bytes())
    fees = body["feeAndCharges"]
    expected = [
        "Addl. processing fee",
        "One Time",
        "423.73",
        "INR 100 per occurrence",
        "125.00",
    ]
    if case == "absent":
        for key in ("additionalProcessingFee", "otherPenalCharges", "otherCharges"):
            fees.pop(key)
        expected = ["NA"] * 5
    elif case == "null":
        body["feeAndCharges"] = None
        expected = ["NA"] * 5
    elif case == "zero":
        fees.update(
            additionalProcessingFee={"grossAmount": 0},
            otherCharges=0,
            otherPenalCharges=0,
        )
        fees["totalInsuranceValue"]["amountExcludingGST"] = 0
        expected[2:] = ["0.00"] * 3
    elif case == "negative":
        fees.update(
            additionalProcessingFee={
                "amountExcludingGST": -42.125,
                "displayLabel": "Fee credit",
            },
            otherCharges=-50,
        )
        expected[0], expected[2], expected[4] = "Fee credit", "-42.13", "-50.00"
    with pdf.open(stream=preview(body)) as doc:

        def cell(page, *rect):
            return " ".join(doc[page - 1].get_textbox(pdf.Rect(*rect)).split())

        assert [
            cell(10, 126, 677, 211, 689),
            cell(10, 214, 677, 261, 689),
            cell(10, 264, 677, 337, 689),
            cell(11, 265, 160, 549, 172),
            cell(11, 265, 337, 549, 349),
        ] == expected
        assert cell(10, 341, 615, 422, 627) == ("NA" if case == "null" else "One Time")
        assert cell(10, 426, 615, 549, 627) == {"null": "NA", "zero": "0.00"}.get(
            case, "1,350.00"
        )
        assert cell(10, 214, 660, 549, 675) == "NA NA NA NA"
        assert cell(10, 214, 615, 337, 627) == "NA NA"
        assert cell(10, 341, 677, 549, 689) == "NA NA"
        assert "Rs. 600/-" in doc[10].get_text()


def test_no_gross_substitution():
    """A nonzero gross amount cannot fill a tax-exclusive cell."""
    body = json.loads(FIXTURE.read_bytes())
    body["feeAndCharges"]["additionalProcessingFee"] = {"grossAmount": 500}
    with pytest.raises(DocumentError, match="requires amountExcludingGST"):
        preview(body)


REGIONAL_LANGUAGES = (
    "assamese",
    "bengali",
    "gujarati",
    "hindi",
    "kannada",
    "malayalam",
    "marathi",
    "odia",
    "tamil",
    "telugu",
)


@pytest.mark.parametrize("language", ("english", *REGIONAL_LANGUAGES))
@pytest.mark.parametrize("scenario", ["joint", "missing", "single"])
def test_regional_annexure(language, scenario):
    """Verify English field parity, serialized values and unchanged surrounding artwork."""
    mapping = json.loads(
        CONFIG.with_name(f"TW_Top_Up_{language}_fields.json").read_bytes()
    )
    english = json.loads(CONFIG.read_bytes())
    fields = mapping["fields"]
    assert fields.keys() == english["fields"].keys()
    for name, field in fields.items():
        for prop in (
            "source",
            "format",
            "alias",
            "fallback",
            "components",
            "when_present",
            "default_label",
        ):
            assert field.get(prop) == english["fields"][name].get(prop), name
    body = json.loads(FIXTURE.with_name("topup-english-charges.json").read_bytes())
    body["metadata"]["PreferredLanguage"] = language
    if scenario == "missing":
        body = {
            "metadata": {"documentType": mapping["document_type"], "currency": "INR"}
        }
    elif scenario == "single":
        body["coApplicantDetails"] = None
        body["borrowerDetails"]["arbitrationJurisdiction"] = "Kochi"
        body["feeAndCharges"].update(otherCharges=0, otherPenalCharges=-42.125)
    with pdf.open(stream=preview(body, language)) as doc:

        def read(name):
            f = fields[name]
            return " ".join(doc[f["page"] - 1].get_textbox(pdf.Rect(f["rect"])).split())

        if scenario == "missing":
            assert all(read(key) == "NA" for key in fields)
            for page in doc:
                assert page.get_text(clip=FOOTER).split() == (
                    "OTP Consent Customer Name: Consent Date: Customer IP:".split()
                )
            return
        assert read("borrower_name") == "Asha Rao"
        assert read("co_applicant_name") == (
            "Kiran Rao" if scenario == "joint" else "NA"
        )
        assert read("other_charges") == ("125.00" if scenario == "joint" else "0.00")
        assert read("other_penal_charges") == (
            "INR 100 per occurrence" if scenario == "joint" else "-42.13"
        )
        assert read("additional_processing_fee") == "423.73"
        assert read("insurance_charges") == "1,350.00"
        assert read("processing_fee") == "1,500.00"
        if scenario == "joint":
            with pdf.open(
                BASE_DIR / "templates" / FOLDER / mapping["template"]
            ) as original:
                for page in doc:
                    before = original[page.number].get_pixmap()
                    after = page.get_pixmap()
                    for field in mapping["consent_footer"].values():
                        for pix in (before, after):
                            pix.clear_with(255, pdf.Rect(field["rect"]).irect)
                    for field in fields.values():
                        if field["page"] != page.number + 1:
                            continue
                        region = pdf.Rect(field["rect"])
                        if "tick_centers" in field:
                            x, y = field["tick_centers"]["Chennai"]
                            region = pdf.Rect(x - 5, y - 5, x + 5, y + 5)
                        for pix in (before, after):
                            pix.clear_with(255, region.irect)
                            if "placeholder_rect" in field:
                                pix.clear_with(
                                    255, pdf.Rect(field["placeholder_rect"]).irect
                                )
                    assert before.digest == after.digest, (language, page.number + 1)


def assert_page_before_part_a(doc, mapping):
    """Check the expected gap between the last terms page and Part A for each edition."""
    index = mapping["fields"]["execution_place"]["page"] - 2
    assert index > 0
    has_blank_page = mapping["language"] not in {
        "gujarati",
        "hindi",
        "malayalam",
        "marathi",
        "telugu",
    }
    last_terms_page = doc[index - 1] if has_blank_page else doc[index]
    assert any(
        "cms.rbi.org.in" in link.get("uri", "") for link in last_terms_page.get_links()
    )
    if not has_blank_page:
        return
    page = doc[index]
    assert not page.get_links()
    assert page.rect == doc[index + 1].rect
    body = pdf.Rect(0, 44, page.rect.width, 785)
    assert not page.get_text(clip=body).strip()
    pix = page.get_pixmap(clip=body, colorspace=pdf.csGRAY)
    assert pix.is_unicolor and pix.pixel(0, pix.y) == (255,)
    assert "Customer Name:" in page.get_text(clip=FOOTER)
    assert "TW Top-Up-20260106-Version6" in page.get_text()
    assert any(
        pdf.Rect(279, 8, 316, 42).contains(img["bbox"]) for img in page.get_image_info()
    )


@pytest.mark.parametrize("language", ("english", *REGIONAL_LANGUAGES))
def test_loan_details_starts_on_fresh_page(language):
    """Keep the two centered titles and the table label together above row one."""
    mapping = json.loads(
        CONFIG.with_name(f"TW_Top_Up_{language}_fields.json").read_bytes()
    )
    first = mapping["fields"]["execution_place"]
    with pdf.open(BASE_DIR / "templates" / FOLDER / mapping["template"]) as doc:
        assert_page_before_part_a(doc, mapping)
        page = doc[first["page"] - 1]
        blocks = sorted(
            (b for b in page.get_text("blocks") if b[1] < first["rect"][1] - 3),
            key=lambda b: b[1],
        )
        heading, part, label = blocks
        assert 0 < heading[1] < 110
        assert heading[3] < part[1] < part[3] < label[1] < label[3] < first["rect"][1]
        for block in (heading, part):
            assert abs((block[0] + block[2] - page.rect.width) / 2) < 12
        assert label[0] < first["rect"][0]


@pytest.mark.parametrize("language", LANGUAGES)
def test_topup_api(client, language):
    """Use only Salesforce metadata to select the correct PDF and mapping."""
    body = json.loads(FIXTURE.with_name("topup-english-charges.json").read_bytes())
    body["metadata"].update(
        PreferredLanguage=language.title(),
        requestId="TOPUP-TEST",
        loanApplicationId="006TEST",
    )
    response = client.post("/generate-pdf-base64", json=body)
    assert response.status_code == 200, response.text[:200]
    result = response.json()
    assert result["fileName"] == f"006TEST_Top_Up_TC_{language.title()}.pdf"
    assert result["requestId"] == "TOPUP-TEST"
    config = json.loads(
        CONFIG.with_name(f"TW_Top_Up_{language}_fields.json").read_bytes()
    )
    assert response.headers["X-Template-SHA256"] == config["template_sha256"]
    data = base64.b64decode(result["pdfBase64"], validate=True)
    assert len(data) == result["sizeBytes"]
    with pdf.open(stream=data) as doc:
        assert len(doc) == config["page_count"] == result["pageCount"]
        assert_page_before_part_a(doc, config)
        verify_topup_cells(doc, config)
        for page in doc:
            lines = page.get_text(clip=FOOTER, sort=True).splitlines()
            assert [" ".join(line.split()) for line in lines if line.strip()] == [
                "OTP Consent Available From Customer",
                "Customer Name: Asha Rao",
                "Consent Date: 14-12-2026 10:25:40",
                "Customer IP: 192.0.2.38",
            ]
            assert page.get_text().count("20260106-Version6") == 1
            images = [pdf.Rect(image["bbox"]) for image in page.get_image_info()]
            assert sum(pdf.Rect(279, 8, 316, 42).contains(img) for img in images) == 1
            assert (
                sum(pdf.Rect(191, 788, 421, 826).contains(img) for img in images) == 1
            )


@pytest.mark.parametrize(
    "language,name",
    [
        ("english", "MOHAMMED VISHWANATHA RAMAKRISHNAN SUBRAMANIAM"),
        ("telugu", "ఆశా రావు"),
        ("telugu", "వెంకట సత్యనారాయణ మూర్తి వైష్ణవ కుమార్"),
        ("malayalam", "ശ്രീലക്ഷ്മി അനന്തകൃഷ്ണൻ നായർ"),
        ("telugu", None),
    ],
)
def test_consent_identity_and_timezone(language, name):
    """Keep the customer's own name, complete IP and IST date on every page."""
    body = json.loads(FIXTURE.read_bytes())
    address = "2001:0db8:abcd:8888:ffff:ffff:ffff:ffff"
    body["customerAcceptance"].update(
        customerName=name,
        consentDateTimeIST="2026-12-08T20:45:00Z",
        ipAddress=address,
    )
    with pdf.open(stream=preview(body, language)) as doc:
        for page in doc:
            text = " ".join(page.get_text(clip=FOOTER).split())
            assert (name or "NA") in text
            assert "Asha Rao" not in text
            assert "09-12-2026 02:15:00" in text
            assert address in text


def test_consent_absent_after_previous_request():
    """An absent acceptance object must not inherit the last signer's information."""
    body = json.loads(FIXTURE.read_bytes())
    body["customerAcceptance"]["customerName"] = "Demo Signer"
    with pdf.open(stream=preview(body)) as doc:
        for page in doc:
            assert "Customer Name: Demo Signer" in page.get_text(clip=FOOTER, sort=True)
    del body["customerAcceptance"]
    with pdf.open(stream=preview(body)) as doc:
        for page in doc:
            assert " ".join(page.get_text(clip=FOOTER, sort=True).split()) == (
                "OTP Consent Customer Name: Asha Rao Consent Date: Customer IP:"
            )


def verify_topup_cells(doc, config):
    """Compare every serialized cell with the independently specified fixture values."""
    expected = json.loads(FIXTURE.with_name("topup-expected.json").read_bytes())
    assert expected.keys() == config["fields"].keys()
    pages = {}
    for key, value in expected.items():
        field = config["fields"][key]
        page = doc[field["page"] - 1]
        if "tick_centers" in field:
            drawings = page.get_drawings()
            for city, (x, y) in field["tick_centers"].items():
                tick = pdf.Rect(x - 3, y - 3, x + 3, y + 2)
                assert any(
                    all(abs(a - b) < 0.1 for a, b in zip(d["rect"], tick))
                    for d in drawings
                ) == (city == value)
            continue
        if page.number not in pages:
            pages[page.number] = page.get_text("words")
        rect = pdf.Rect(field["rect"])
        actual = " ".join(
            w[4]
            for w in pages[page.number]
            if rect.contains(pdf.Point((w[0] + w[2]) / 2, (w[1] + w[3]) / 2))
        )
        assert actual == value, (key, actual, value)


def test_long_topup_addresses(client):
    """Keep the full street, landmark and PIN visible on two lines."""
    body = json.loads(FIXTURE.read_bytes())
    body["metadata"]["PreferredLanguage"] = "english"
    address = body["borrowerDetails"]["residentialAddress"]
    address["addressLine1"] = "Flat 3A, Building 7, Sapphire Residency, 125 MG Road"
    response = client.post("/generate-pdf", json=body)
    assert response.status_code == 200
    with pdf.open(stream=response.content) as doc:
        field = json.loads(CONFIG.read_bytes())["fields"]["borrower_address"]
        text = doc[field["page"] - 1].get_textbox(pdf.Rect(field["rect"]))
        assert " ".join(text.split()) == ", ".join(
            address[c] for c in field["components"]
        )


@pytest.mark.parametrize(
    "language,query",
    [(None, "hindi"), ("", "hindi"), ("unknown", None), ("hindi", "tamil")],
)
def test_topup_language_required(client, language, query):
    """Reject missing or contradictory languages without falling back to a different edition."""
    body = json.loads(FIXTURE.read_bytes())
    body["metadata"]["PreferredLanguage"] = language
    response = client.post(
        "/generate-pdf", json=body, params={"language": query} if query else {}
    )
    assert response.status_code == 422
    assert response.json()["errorCode"] == "UNSUPPORTED_LANGUAGE"
