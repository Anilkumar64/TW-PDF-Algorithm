"""Standard T&C routing and template preservation through the public API."""

from pathlib import Path
import base64
import io
import json

from PIL import Image
import pymupdf as pdf
import pytest

from core.tw_paths import BASE_DIR, TERMS_FOLDER
from services.template_manager import LANGUAGES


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


@pytest.mark.parametrize("language", LANGUAGES)
def test_terms_api(client, language):
    """Verify each edition, including both independent city options and the fee basis."""
    body = sample(language)
    response = client.post("/generate-pdf-base64", json=body)
    assert response.status_code == 200, response.text[:250]
    result = response.json()
    assert (
        result["fileName"]
        == f"006TEST000012345_Terms_Conditions_{language.title()}.pdf"
    )
    config = json.loads(
        (
            BASE_DIR
            / "config"
            / TERMS_FOLDER
            / f"TW_Terms_Conditions_{language}_fields.json"
        ).read_bytes()
    )
    fields = config["fields"]
    with pdf.open(stream=base64.b64decode(result["pdfBase64"])) as doc:
        assert len(doc) == config["page_count"]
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


def test_terms_presence(client):
    """Preserve absent placeholders, replace nulls, and keep a supplied zero."""
    b = sample("english")
    b["metadata"]["webtopId"] = None
    b["loanDetails"].pop("interestRate")
    b["loanDetails"]["loanAmount"] = 0
    b["collaborativeLendingDetails"] = {"blendedInterestRate": None}
    b["customerAcceptance"]["borrowerSignatureBase64"] = None
    b.pop("coBorrowerDetails")
    f = json.loads(
        (
            BASE_DIR
            / "config"
            / TERMS_FOLDER
            / "TW_Terms_Conditions_english_fields.json"
        ).read_bytes()
    )["fields"]
    r = client.post("/generate-pdf", json=b)
    assert r.status_code == 200
    with pdf.open(stream=r.content) as doc:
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


def test_terms_signature_frames(client):
    """Check both image slots and reject unreadable content."""
    b = sample("telugu")
    for name, color in [("borrower", "blue"), ("coBorrower", "green")]:
        buf = io.BytesIO()
        Image.new("RGB", (80, 30), color).save(buf, "PNG")
        b["customerAcceptance"][name + "SignatureBase64"] = base64.b64encode(
            buf.getvalue()
        ).decode()
    r = client.post("/generate-pdf", json=b)
    assert r.status_code == 200
    with pdf.open(stream=r.content) as doc:
        assert len(doc[-1].get_image_info()) >= 2
    b["customerAcceptance"]["borrowerSignatureBase64"] = "invalid"
    assert client.post("/generate-pdf", json=b).status_code == 422
