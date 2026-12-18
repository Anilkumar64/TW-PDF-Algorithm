"""Top-Up routing, serialization and template layout checks."""

from functools import lru_cache
import json
from pathlib import Path

import pymupdf as pdf
import pytest
from starlette.requests import Request

from agreement_checks import agreement_coordinates, open_agreement
from api.validation import validate
from core.tw_paths import BASE_DIR, JOURNEY
from services.template_manager import TemplateManager, REGIONAL_LANGUAGES
from services.document_router import route_and_generate
from adapters import topup_annexure
from adapters.salesforce_topup import (
    consent_footer_values,
    resolve,
    topup,
)

FOLDER = JOURNEY / "TW-Top-Up T&C"
CONFIG = BASE_DIR / "config" / FOLDER / "TW_Top_Up_hindi_fields.json"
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


def preview(body, language="hindi"):
    """Render with the same adapter, template manager and router as HTTP requests."""
    body["metadata"]["PreferredLanguage"] = language
    req = topup(body, [], "PREVIEW", REGIONAL_LANGUAGES)
    manager = preview_manager()
    result, count, unused = route_and_generate(req, manager)
    assert unused == []
    mapping = manager.mapping(req.formType, language)
    assert count == mapping["page_count"]
    with pdf.open(stream=result) as saved:
        assert len(saved) == mapping["page_count"]
        for key, field in mapping["fields"].items():
            if key == "valuation_fees":
                # The legacy fixture has no direct valuation amount.
                continue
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
def test_annexure_scenarios(scenario):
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
        assert ("Kiran Rao" in doc[8].get_text()) == (scenario in ("joint", "zero"))
        if scenario == "zero":
            assert "-423.73" in doc[11].get_text()
            assert doc[11].get_textbox(pdf.Rect(260, 312, 343, 397.8)).strip() == "0.00"


def test_competing_apr():
    """The mapped APR wins, with calculated APR used only as a fallback."""
    body = json.loads(FIXTURE.read_bytes())
    body["aprCalculation"]["calculatedAPR"] = 99
    field = json.loads(CONFIG.read_bytes())["fields"]["annual_percentage_rate"]
    for expected in ("23.75", "99"):
        with pdf.open(stream=preview(body)) as doc:
            assert doc[field["page"] - 1].get_textbox(field["rect"]).strip() == expected
        body["aprCalculation"].pop("annualPercentageRate", None)


@pytest.mark.parametrize("city", ["Delhi", "Kolkata", "Kochi"])
def test_other_printed_cities(city):
    """Check the remaining printed options and the alternate timestamp."""
    body = json.loads(FIXTURE.read_bytes())
    body["borrowerDetails"]["arbitrationJurisdiction"] = city
    body["customerAcceptance"].update(
        consentDateTimeIST=None, eSignDateTime="2026-12-14T04:55:40Z"
    )
    with pdf.open(stream=preview(body)) as doc:
        assert "14/12/2026 10:25:40 IST" in doc[9].get_text()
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
            additionalProcessingFee={"grossAmount": 0, "amountExcludingGST": 0},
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
            cell(12, 139.7, 681.4, 215, 695.3),
            cell(12, 219, 681.9, 256, 694.8),
            cell(12, 260, 681.9, 319, 694.8),
            cell(13, 260, 149, 522, 160.7),
            cell(13, 260, 303.7, 522, 315),
        ] == expected
        assert cell(12, 323, 619.9, 397, 632.8) == (
            "NA" if case == "null" else "One Time"
        )
        assert cell(12, 401, 619.9, 522, 632.8) == {"null": "NA", "zero": "0.00"}.get(
            case, "1,350.00"
        )
        assert cell(12, 219, 666.4, 522, 679.3) == "लागू नहीं लागू नहीं लागू नहीं लागू नहीं"
        assert cell(12, 219, 619.9, 319, 632.8) == "NA NA"
        assert cell(12, 323, 681.9, 522, 694.8) == "NA NA"
        assert "₹600/-" in doc[12].get_text()


@pytest.mark.parametrize("path", ["/generate-pdf", "/generate-pdf-base64"])
@pytest.mark.parametrize("fee", [
    {"grossAmount": 500},
    {"grossAmount": 0},
    {"grossAmount": -118, "amountExcludingGST": None, "displayLabel": "Fee credit"},
])
def test_no_gross_substitution(client, path, fee):
    """A gross-only additional fee leaves the net value and frequency unavailable."""
    body = json.loads(FIXTURE.read_bytes())
    body["metadata"]["PreferredLanguage"] = "hindi"
    body["feeAndCharges"]["additionalProcessingFee"] = fee
    fields = json.loads(CONFIG.read_bytes())["fields"]
    with open_agreement(client.post(path, json=body)) as doc:
        for name, expected in {
            "additional_processing_fee": "NA",
            "additional_fee_frequency": "NA",
            "additional_fee_label": fee.get("displayLabel", "Addl. processing fee"),
        }.items():
            field = fields[name]
            assert doc[field["page"] - 1].get_textbox(field["rect"]).strip() == expected


def test_invalid_additional_fee_gross(client):
    """Name the malformed gross amount in the response, without echoing its value."""
    body = json.loads(FIXTURE.read_bytes())
    body["metadata"]["PreferredLanguage"] = "hindi"
    body["feeAndCharges"]["additionalProcessingFee"] = {"grossAmount": "NaN"}
    response = client.post("/generate-pdf", json=body)
    assert response.status_code == 422
    assert response.json()["errorDetails"][0]["field"] == "feeAndCharges.additionalProcessingFee.grossAmount"
    assert "NaN" not in response.text


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
@pytest.mark.parametrize("scenario", ["joint", "missing", "single"])
def test_regional_annexure(language, scenario):
    """Verify regional field parity, serialized values and unchanged surrounding artwork."""
    mapping = json.loads(
        CONFIG.with_name(f"TW_Top_Up_{language}_fields.json").read_bytes()
    )
    baseline = json.loads(CONFIG.read_bytes())
    fields = mapping["fields"]
    assert fields.keys() == baseline["fields"].keys()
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
            assert field.get(prop) == baseline["fields"][name].get(prop), name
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
            assert all(read(key) == "NA" for key in fields if key != "valuation_fees")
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


def assert_signature_boxes(doc, sections):
    """Check each signature block and privacy link within its available page area."""
    url = "https://www.tatacapital.com/content/dam/tata-capital/pdf/footer/Privacy_Commitment.pdf"
    for number, top in sections:
        page = doc[number - 1]
        body = pdf.Rect(0, top, page.rect.width, 785)
        text = page.get_text(clip=body)
        assert "Privacy Policy" in text and url in text
        (link,) = page.get_links()
        assert link["uri"] == url and link["from"].intersects(page.search_for(url)[0])
        assert "Signed and delivered by the within named Lender" in text
        assert "Authorised Signatory/ies" in text
        assert "Signature of Applicant" in text and "Signature of Co- Applicant" in text
        assert "Signature Not Verified" not in text


def assert_page_before_part_a(doc, mapping):
    """Check the transition from the terms to Part A for each edition."""
    index = mapping["fields"]["execution_place"]["page"] - 2
    assert index > 0
    last_terms_page = doc[index]
    assert any(
        "cms.rbi.org.in" in link.get("uri", "") for link in last_terms_page.get_links()
    )
    if mapping["language"] == "assamese":
        assert len(doc) == 16 and index == 7
        assert_signature_boxes(doc, [(11, 44)])
    else:
        if mapping["language"] in {"bengali", "gujarati", "marathi", "odia"}:
            gujarati = mapping["language"] == "gujarati"
            assert len(doc) == (15 if gujarati else 14) and index == 6
            assert_signature_boxes(doc, [(10, 44)])
            assert mapping["fields"]["acceptance_timestamp"]["page"] == 9
            assert mapping["fields"]["webtop_no"]["page"] == 11
            assert mapping["fields"]["stamp_duty"]["page"] == (12 if gujarati else 11)
        elif mapping["language"] == "hindi":
            assert len(doc) == 16 and index == 7
            assert_signature_boxes(doc, [(11, 44)])
            assert mapping["fields"]["webtop_no"]["page"] == 12
        elif mapping["language"] == "telugu":
            assert len(doc) == 17 and index == 8
            assert mapping["fields"]["acceptance_timestamp"]["page"] == 11
            assert_signature_boxes(doc, [(12, 44)])
            assert mapping["fields"]["webtop_no"]["page"] == 13
            assert mapping["fields"]["stamp_duty"]["page"] == 13
        elif mapping["language"] == "tamil":
            assert len(doc) == 19 and index == 9
            timestamp = mapping["fields"]["acceptance_timestamp"]
            assert timestamp["page"] == 13
            assert_signature_boxes(doc, [(13, timestamp["rect"][3] + 3)])
            assert mapping["fields"]["webtop_no"]["page"] == 14
            assert mapping["fields"]["stamp_duty"]["page"] == 15
        else:
            assert len(doc) == 18 and index == 9
            assert_signature_boxes(doc, [(13, 44)])
            assert mapping["fields"]["acceptance_timestamp"]["page"] == 12
            assert mapping["fields"]["webtop_no"]["page"] == 14
            assert mapping["fields"]["stamp_duty"]["page"] == 15
        box = last_terms_page.get_text(
            clip=pdf.Rect(0, 482, last_terms_page.rect.width, 785)
        )
        assert "Signed and delivered by the within named Lender" in box
        assert "Authorised Signatory/ies" in box
        assert "Privacy Policy" not in box and "Signature of Applicant" not in box


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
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


@pytest.mark.parametrize("language", REGIONAL_LANGUAGES)
@pytest.mark.parametrize("path", ["/generate-pdf", "/generate-pdf-base64"])
def test_topup_api(client, language, path):
    """Use only Salesforce metadata to select the correct PDF and mapping."""
    body = json.loads(FIXTURE.with_name("topup-english-charges.json").read_bytes())
    body["metadata"].update(
        PreferredLanguage=language.title(),
        requestId="TOPUP-TEST",
        loanApplicationId="006TEST",
    )
    response = client.post(path, json=body)
    assert response.status_code == 200, response.text[:200]
    config = json.loads(
        CONFIG.with_name(f"TW_Top_Up_{language}_fields.json").read_bytes()
    )
    assert response.headers["X-Template-SHA256"] == config["template_sha256"]
    with open_agreement(response) as doc:
        if language == "telugu":
            assert agreement_coordinates(response) == [
                {"pageNumber": 9, "lly": 119, "llx": 320, "urx": 532, "ury": 197},
                {"pageNumber": 12, "lly": 492, "llx": 305, "urx": 554, "ury": 570},
            ]
        assert len(doc) == config["page_count"]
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
        ("hindi", "MOHAMMED VISHWANATHA RAMAKRISHNAN SUBRAMANIAM"),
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
    assert expected.keys() | {"valuation_fees"} == config["fields"].keys()
    valuation = config["fields"]["valuation_fees"]
    area = pdf.Rect(valuation.get("label_rect", valuation["rect"]))
    with pdf.open(BASE_DIR / "templates" / FOLDER / config["template"]) as original:
        index = valuation["page"] - 1
        assert doc[index].get_pixmap(clip=area).digest == original[index].get_pixmap(clip=area).digest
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
    body["metadata"]["PreferredLanguage"] = "hindi"
    address = body["borrowerDetails"]["residentialAddress"]
    address["addressLine1"] = "Flat 3A, Building 7, Sapphire Residency, 125 MG Road"
    response = client.post("/generate-pdf", json=body)
    assert response.status_code == 200
    with open_agreement(response) as doc:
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


@pytest.mark.parametrize(
    "selector,kind",
    [
        ("TWO_WHEELER_TOPUP_ANNEXURE", "TW_TOP_UP"),
        ("TWO_WHELLER_ANNEXURE", "TW_TERMS"),
        ("two_wheller_annexure", "TW_TERMS"),
        ("TWO_WHEELER_ANNEXURE", "TW_TERMS"),
    ],
)
def test_direct_annexure_independent_sources(client, selector, kind):
    """Only the selector changes the agreement for the same direct-fee payload."""
    body = {
        "metadata": {
            "documentType": selector,
            "preferredLanguage": "hindi",
            "webtopId": "WEB-1",
        },
        "borrowerDetails": {"applicantName": "Asha Rao"},
        "loanDetails": {
            "sanctionedLoanAmount": 50000,
            "loanProposalAccountNumber": "PROPOSAL-2",
            "loanTerm": 24,
            "numberOfEPIs": 23,
            "annualInterestRate": "26.00 % p.a",
        },
        "feesAndCharges": {"processingFees": 0, "postDisbursalCharges": -12},
        "eSignDetails": {
            "ipAddress": "192.0.2.1",
            "dateTimeStamp": "08-12-2026 18:49:00",
        },
        "customerConsent": {
            "customerName": "Asha Rao",
            "consentDate": "08-12-2026 18:47:00",
            "customerIP": "192.0.2.2",
        },
    }
    request = Request({"type": "http", "query_string": b""})
    request.state.trace_id = "PREVIEW"
    req = validate(body, request)
    assert req.formType == kind and req.direct_fees
    _, config, _ = TemplateManager().paths(kind, req.language)
    mapping = json.loads(config.read_bytes())
    topup_annexure.apply_sources(mapping)
    values = {k: resolve(req.data, field) for k, field in mapping["fields"].items()}
    assert values["webtop_no"] == "PROPOSAL-2"
    assert values["borrower_name"] == "Asha Rao"
    assert values["loan_term"] == "24 months"
    assert values["number_of_epis"] == 23
    assert str(values["interest_rate"]) == "26.00"
    assert values["processing_fee"] == 0
    assert values["post_disbursal_charges"] == -12
    assert values["ip_address"] == "192.0.2.1"
    assert values["acceptance_timestamp"] == "08/12/2026 18:49:00 IST"
    footer = consent_footer_values(req.data, mapping["consent_footer"])
    assert footer["customer_ip"] == "192.0.2.2"
    assert footer["consent_date"] == "08-12-2026 18:47:00"
    response = client.post("/generate-pdf", json=body)
    with open_agreement(response) as doc:
        assert len(doc) == mapping["page_count"]
        assert [area["pageNumber"] for area in agreement_coordinates(response)] == (
            [8, 11] if kind == "TW_TOP_UP" else [7, 10]
        )
