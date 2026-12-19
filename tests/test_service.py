import base64
import json
import sqlite3
from pathlib import Path

import pymupdf
import pytest

import main
from services.audit import signature


NAMES = dict(
    assamese="আশা",
    bengali="রিয়া",
    gujarati="આશા",
    hindi="आशा",
    kannada="ಆಶಾ",
    malayalam="ആശ",
    marathi="आशा",
    odia="ଆଶା",
    tamil="ஆஷா",
    telugu="ఆశ",
)


def payload(kind, language):
    """Load a fresh document fixture for the requested language and applicant variant."""
    folder = Path(__file__).parent / "fixtures"
    body = json.loads(
        (
            folder / ("kfs.json" if kind == "kfs" else "application-full.json")
        ).read_bytes()
    )
    if kind == "kfs":
        body["borrowerDetails"]["accountName"] = NAMES[language]
    else:
        body["applicant"]["fullName"] = NAMES[language]
        body["requestMetadata"]["hasCoApplicant"] = kind == "joint"
        body["coApplicant"]["applicant"]["fullName"] = "Joint Marker"
    return body


@pytest.mark.parametrize(
    "kind,lang",
    [
        (k, lang)
        for k in ("single", "joint", "kfs")
        for lang in NAMES
    ],
)
def test_golden(client, kind, lang):
    """Check representative generated documents against their expected PDF content."""
    res = client.post(
        "/generate-pdf", params={"language": lang}, json=payload(kind, lang)
    )
    assert res.status_code == 200, res.content[:150]
    with pymupdf.open(stream=res.content) as doc:
        text = "\n".join(p.get_text() for p in doc)
        from services.template_manager import TemplateManager

        manager = TemplateManager()
        _, field_map, _ = manager.paths(
            "TW_KFS" if kind == "kfs" else "TW_APPLICATION_FORM", lang, kind == "single"
        )
        mapping = json.loads(field_map.read_bytes())
        field = mapping["fields"][
            "borrower_name" if kind == "kfs" else "applicant_name"
        ]
        box = (
            pymupdf.Rect(field["rect"])
            if "rect" in field
            else pymupdf.Rect(
                field["x"],
                field["y"] - 12,
                field["x"] + field["max_width"],
                field["y"] + 4,
            )
        )
        value = doc[field["page"] - 1].get_text(clip=box)
        assert NAMES[lang] in value and not any(c in value for c in ("�", "□", "▯"))

        if kind == "kfs":
            assert len(doc) == {
                "assamese": 5,
                "bengali": 5,
                "kannada": 5,
                "odia": 7,
                "tamil": 7,
            }.get(lang, 6)
            assert "04/12/2026" in text and "1,010.00" in text
        else:
            assert len(doc) == 4 and ("Joint Marker" in text) == (kind == "joint")


@pytest.mark.parametrize("lang", NAMES)
def test_signed_kfs_values(client, lang):
    """Verify that negative KFS values retain their signs in the printed document."""
    body = payload("kfs", lang)
    body["loanDetails"]["interestRate"] = -12
    fees = body["feeAndCharges"]
    fees["additionalProcessingFee"].update(grossAmount=-118, amountExcludingGST=-100)
    fees["feeChargesGST"] = -18
    schedule = body["repaymentSchedule"]
    row = schedule["installments"][0]
    for key in ("openingPrincipal", "principalAmount", "interestAmount", "installmentAmount"):
        row[key] *= -1
    for key in ("totalPrincipal", "totalInterest", "totalRepayment"):
        schedule[key] *= -1
    response = client.post("/generate-pdf", params={"language": lang}, json=body)
    assert response.status_code == 200, response.content[:150]
    with pymupdf.open(stream=response.content) as doc:
        words = {word[4] for page in doc for word in page.get_text("words")}
    assert {"-100.00", "-18.00", "-12", "-1,000.00", "-10.00", "-1,010.00"} <= words


@pytest.mark.parametrize("kind,primary_flag", [("single", False), ("joint", False), ("joint", True)])
def test_pan_availability_in_pdf(client, kind, primary_flag):
    """Check PAN visibility against each party's availability flag."""
    from services.template_manager import TemplateManager

    body = payload(kind, "hindi")
    people = [(body["applicant"], "pan_number", primary_flag, "ABCDE1234F")]
    if kind == "joint":
        people.append((body["coApplicant"]["applicant"], "co_applicant_pan_number",
                       not primary_flag, "PQRST5678G"))
    for person, _, available, number in people:
        person["identityDetails"].update(panAvailable=available, panNumber=number)

    response = client.post("/generate-pdf?language=hindi", json=body)
    assert response.status_code == 200
    _, path, _ = TemplateManager().paths("TW_APPLICATION_FORM", "hindi", kind == "single")
    mapping = json.loads(path.read_bytes())["fields"]
    with pymupdf.open(stream=response.content) as doc:
        text = "".join(page.get_text() for page in doc)
        for _, key, available, number in people:
            field = mapping[key]
            x, y = field["x"], field["y"]
            box = pymupdf.Rect(x - 1, y - 11, x + field["max_width"], y + 3)
            words = doc[field["page"] - 1].get_text(clip=box).split()
            assert (number if available else "NA") in words
            if not available:
                assert number not in text


@pytest.mark.parametrize("lang", NAMES)
@pytest.mark.parametrize("primary,joint", [(True, False), (False, True), (None, "missing")])
def test_only_disability_answer_is_printed(client, lang, primary, joint):
    """Verify that only the disability answer is marked and supporting details stay blank."""
    from services.template_manager import TemplateManager

    body = payload("joint", lang)
    for person, answer in [(body["applicant"], primary), (body["coApplicant"]["applicant"], joint)]:
        details = person["disabilityDetails"]
        details.update(disabilityType="IgnoredMarker", disabilityPercentage=47,
                       udidNumber="IGNORED-ID", udidCardType="Temporary", udidCardColor="yellow")
        if answer == "missing":
            details.pop("personWithDisability", None)
        else:
            details["personWithDisability"] = answer
    response = client.post("/generate-pdf", params={"language": lang}, json=body)
    assert response.status_code == 200
    template, field_map, _ = TemplateManager().paths("TW_APPLICATION_FORM", lang)
    fields = json.loads(field_map.read_bytes())["fields"]
    with pymupdf.open(template) as original, pymupdf.open(stream=response.content) as doc:
        for prefix, answer in [("", primary), ("co_applicant_", joint)]:
            field = fields[prefix + "person_with_disability"]
            page = field["page"] - 1
            # seqno distinguishes overlay text from labels already in the template.
            first_overlay = len(original[page].get_bboxlog())
            added = [s for s in doc[page].get_texttrace() if s["seqno"] >= first_overlay]

            def at(x, y):
                """Collect newly drawn characters at the specified checkbox coordinates."""
                return [chr(c[0]) for span in added for c in span["chars"]
                        if abs(c[2][0] - x) < 2 and abs(c[2][1] - y) < 2]

            for option, pos in field["options"].items():
                expected = isinstance(answer, bool) and option == str(answer).lower()
                assert ("✓" in at(pos["x"], pos["y"])) == expected
            for key in ("disability_type", "disability_percentage", "udid_number",
                        "udid_expiry", "udid_issue", "udid_status", "udid_color"):
                detail = fields[prefix + key]
                for pos in detail.get("options", {"text": detail}).values():
                    assert not at(pos["x"], pos["y"])


@pytest.mark.parametrize("raw,detail", [
    (b'{\n  "applicant": 1\n  "private": true}', "line 3, column 3"),
    (b'{"private": 0, "private": 1}', "duplicate key"),
    (b'{"private":NaN}', "Non-finite numbers"),
    (b'{"private":"\xff"}', "encoding"),
])
def test_safe_parse_error(client, raw, detail):
    """Check that parse errors describe the problem without echoing private data."""
    response = client.post("/generate-pdf", content=raw)
    error = response.json()
    assert response.status_code == 422 and error["errorCode"] == "INVALID_REQUEST"
    assert detail in error["message"] and "private" not in error["message"]


def test_kfs_field_errors_use_salesforce_paths(client):
    """Report repayment errors using Salesforce paths callers can locate."""
    body = payload("kfs", "hindi")
    row = body["repaymentSchedule"]["installments"][0]
    for key, field in [("dueDate", "repaymentSchedule.installments[0].dueDate"),
                       ("interestRate", "loanDetails.interestRate")]:
        section = row if key == "dueDate" else body["loanDetails"]
        old = section[key]
        section[key] = ["private-value"]
        response = client.post("/generate-pdf?language=hindi", json=body)
        assert response.status_code == 422
        assert field in response.json()["message"]
        assert "private-value" not in response.text
        section[key] = old
    del row["interestAmount"]
    response = client.post("/generate-pdf?language=hindi", json=body)
    assert response.status_code == 200
    assert "SCHEDULE_CELL_UNAVAILABLE" in response.headers["X-KFS-Warnings"]


@pytest.mark.parametrize("raw,expected", [
    ('{"applicant":{"identityDetails":{"panNumber": ,',
     "applicant.identityDetails.panNumber expected a quoted string or null, got no value supplied"),
    ('{"requestMetadata":{"hasCoApplicant":False}}',
     "requestMetadata.hasCoApplicant expected true or false, got False (invalid JSON token)"),
    ('{"repaymentSchedule":{"installments":[{},{"interestAmount":',
     "repaymentSchedule.installments[1].interestAmount expected a number, got no value supplied"),
])
def test_missing_json_value_identifies_member(client, raw, expected):
    """Identify the exact member whose JSON value is missing."""
    response = client.post("/generate-pdf", content=raw)
    assert response.status_code == 422
    assert expected in response.json()["message"]


def test_boolean_type_mismatch_describes_input(client):
    """Explain boolean type mismatches using the supplied value's type."""
    body = payload("single", "hindi")
    body["requestMetadata"]["hasCoApplicant"] = "sensitive"
    response = client.post("/generate-pdf?language=hindi", json=body)
    assert response.status_code == 422
    assert "hasCoApplicant must be a JSON boolean. Received a string." in response.json()["message"]
    assert "sensitive" not in response.text


def test_multiple_syntax_and_application_errors(client):
    """Combine recoverable syntax errors with independent application field errors."""
    body = payload("single", "hindi")
    body["requestMetadata"]["hasCoApplicant"] = "private"
    body["applicant"]["identityDetails"].update(panAvailable="private", panNumber="missing-pan")
    body["applicant"]["lastName"] = "missing-name"
    raw = json.dumps(body).replace('"missing-pan"', '').replace('"missing-name"', '')
    response = client.post("/generate-pdf?language=hindi", content=raw)
    assert response.status_code == 422
    error = response.json()
    assert error["message"] == error["errors"][0]
    assert len(error["errors"]) == 4, error
    for key in ("panNumber", "lastName", "hasCoApplicant", "panAvailable"):
        assert any(key in message for message in error["errors"])
    assert "private" not in response.text


def test_multiple_missing_kfs_cells(client):
    """Keep a placeholder for each missing repayment cell."""
    body = payload("kfs", "hindi")
    row = body["repaymentSchedule"]["installments"][0]
    del row["dueDate"], row["interestAmount"]
    response = client.post("/generate-pdf?language=hindi", json=body)
    assert response.status_code == 200
    with pymupdf.open(stream=response.content) as doc:
        assert "1 NA 1,000.00 1,000.00 NA 1,010.00" in " ".join(doc[-1].get_text().split())


def test_multiple_kfs_schema_errors(client):
    """Collect independent KFS validation errors for one request."""
    body = payload("kfs", "hindi")
    row = body["repaymentSchedule"]["installments"][0]
    row.update(dueDate=["private-date"], interestAmount={"value": "private-interest"})
    response = client.post("/generate-pdf?language=hindi", json=body)
    assert response.status_code == 422
    errors = response.json()["errors"]
    assert all(any(field in message for message in errors) for field in ("dueDate", "interestAmount"))
    assert "private" not in response.text


def test_multiple_errors_without_syntax_recovery(client):
    """Return multiple field diagnostics even when the JSON is syntactically valid."""
    response = client.post("/generate-pdf", json={
        "language": "hindi", "data": {}, "sourceSystem": {}, "hasCoApplicant": 2
    })
    assert response.status_code == 422
    messages = response.json()["errors"]
    assert len(messages) == 2
    assert any("hasCoApplicant" in message for message in messages)
    assert any("sourceSystem" in message for message in messages)


def test_two_missing_commas(client):
    """Report both missing separators at their respective line positions."""
    raw = '{"language":"hindi"\n"data":{}\n"hasCoApplicant":false}'
    response = client.post("/generate-pdf", content=raw)
    assert response.status_code == 422
    assert response.json()["errors"] == [
        "Expected a comma between object fields at line 2, column 1.",
        "Expected a comma between object fields at line 3, column 1.",
    ]


def test_unquoted_pan_and_unterminated_alternate_id_type(client):
    """Diagnose an unquoted PAN and an unterminated ID type without leaking either value."""
    raw = (Path(__file__).parent / "fixtures/tw-digital-application.json").read_text()
    raw = raw.replace('"panAvailable": false', '"panAvailable": true')
    raw = raw.replace('"panNumber": null', '"panNumber": ABCD123455')
    raw = raw.replace('"alternateIdType": "Passport"', '"alternateIdType": "assport')
    response = client.post("/generate-pdf?language=hindi", content=raw)
    assert response.status_code == 422
    errors = response.json()["errors"]
    assert len(errors) == 2, errors
    assert "applicant.identityDetails.panNumber" in errors[0] and "unquoted" in errors[0]
    assert "applicant.identityDetails.alternateIdType" in errors[1] and "closing quote" in errors[1]
    assert "ABCD123455" not in response.text and "assport" not in response.text
    details = response.json()["errorDetails"]
    assert [detail["message"] for detail in details] == errors
    assert [(d["field"], d["code"], d["line"], d["column"]) for d in details] == [
        ("applicant.identityDetails.panNumber", "UNQUOTED_VALUE", 42, 20),
        ("applicant.identityDetails.alternateIdType", "UNTERMINATED_STRING", 44, 26),
    ]


@pytest.mark.parametrize("kind,label,variant", [
    ("single", "Application_Applicant", "applicant_only"),
    ("joint", "Application_Joint", "with_co_applicant"),
    ("kfs", "KFS", None),
])
@pytest.mark.parametrize("endpoint", ["/generate-pdf", "/generate-pdf-base64"])
def test_download_filename_and_audited_variant(client, kind, label, variant, endpoint):
    """Check agreement between the download filename, document variant and audit record."""
    body = payload(kind, "telugu")
    reference = "TEST-KFS-1" if kind == "kfs" else body["application"]["caseId"]
    response = client.post(endpoint + "?language=telugu", json=body)
    assert response.status_code == 200
    expected = f"{reference}_{label}_Telugu.pdf"
    if endpoint.endswith("base64"):
        assert response.json()["fileName"] == expected
        assert base64.b64decode(response.json()["pdfBase64"]).startswith(b"%PDF-")
    else:
        assert response.headers["content-disposition"] == f'attachment; filename="{expected}"'
        assert response.content.startswith(b"%PDF-")
    with sqlite3.connect(main.app.state.sink.path) as db:
        event = json.loads(db.execute("select event from pdf_audit where trace_id=?",
                           (response.headers["x-trace-id"],)).fetchone()[0])
    assert response.headers["X-Template-SHA256"] == event["template_sha256"]
    assert response.headers["X-Mapping-SHA256"] == event["mapping_sha256"]
    assert event.get("application_variant") == variant
    mac = event.pop("event_hmac")
    assert signature(main.app.state.audit_secret, event) == mac


@pytest.mark.parametrize("kind,field", [("single", "applicant_name"), ("kfs", "kfs_continuation")])
def test_overflow_location(client, kind, field):
    """Identify the overflowing field and its page without disclosing its contents."""
    body = payload(kind, "hindi")
    person = body["applicant"] if kind == "single" else body["borrowerDetails"]
    if kind == "single":
        person["fullName"] = "PrivateName " * 200
    else:
        # A shaped token cannot be broken in the middle of a grapheme cluster.
        person["accountName"] = "PrivateName" + "क" * 200
    response = client.post("/generate-pdf?language=hindi", json=body)
    assert response.status_code == 422
    detail = response.json()["errorDetails"][0]
    assert (detail["code"], detail["field"], detail["page"], detail["language"]) == (
        "FIELD_OVERFLOW", field, 1 if kind == "single" else 7, "hindi")
    assert "PrivateName" not in response.text


def test_schedule_continuation_overflow():
    """Check overflow diagnostics for a repayment row on a continuation page."""
    from services.errors import DocumentError
    from services.table_generator import generate_table_pdf

    with pytest.raises(DocumentError) as caught:
        generate_table_pdf([["1"], ["9" * 30]], [{"key": "total", "width": 24}],
                           row_height=12, font_size=8, available_height=24,
                           page=7, language="tamil", row_offset=34)
    detail = caught.value.details[0]
    assert (detail.field, detail.page, detail.language) == ("repaymentSchedule[35].total", 7, "tamil")
    assert "9999" not in detail.message
