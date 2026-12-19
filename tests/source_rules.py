"""Opt-in request combinations. Run with python -m pytest -q tests/source_rules.py."""

from decimal import Decimal
from functools import lru_cache
import json

import pytest
from starlette.requests import Request

from adapters.salesforce_topup import resolve, terms_value
from api.validation import validate_request
from services.application_layout import prepare_application
from services.document_router import uses_applicant_only
from services.template_manager import TemplateManager
from test_service import NAMES, payload

MISSING = object()
# This table is deliberately independent of the mapping under test.
SOURCES = [
    (
        "sanctioned_loan_amount",
        "loanAmount",
        "applicationDetails",
        "approvedLoanAmount",
    ),
    (
        "annual_percentage_rate",
        "annualPercentageRate",
        "aprCalculation",
        "annualPercentageRate",
    ),
    ("broken_period_interest", "brokenPeriodInterest", "feeAndCharges", "bpiCharges"),
    (
        "net_disbursed_amount",
        "netDisbursementAmount",
        "feeAndCharges",
        "netDisbursementAmount",
    ),
]
CODES = {
    "assamese": "as",
    "bengali": "bn",
    "gujarati": "gu",
    "hindi": "hi",
    "kannada": "kn",
    "malayalam": "ml",
    "marathi": "mr",
    "odia": "or",
    "tamil": "ta",
    "telugu": "te",
}


def assign(obj, key, value):
    if value is MISSING:
        obj.pop(key, None)
    else:
        obj[key] = value


def parse(body, lang):
    request = Request({"type": "http", "query_string": f"language={lang}".encode()})
    request.state.trace_id = "local"
    return validate_request(json.dumps(body).encode(), request)


def text(value):
    if value is MISSING or value is None:
        return None
    return str(value).strip() or None


@pytest.mark.parametrize("lang", NAMES)
@pytest.mark.parametrize("key,field,section,other", SOURCES)
@pytest.mark.parametrize(
    "primary",
    [MISSING, None, "", "   ", 0, -1, "79,000.00", "79000.005", "pending", 79000],
)
@pytest.mark.parametrize("alt", [MISSING, None, "  ", 0, 79068, "78,500.00"])
def test_kfs_sources(lang, key, field, section, other, primary, alt):
    body = payload("kfs", lang)
    body["metadata"]["preferredLanguage"] = CODES[lang].upper() + "_IN"
    assign(body["loanDetails"], field, primary)
    assign(body[section], other, alt)
    req = parse(body, lang)
    assert req.formType == "TW_KFS" and req.language == lang
    expected = text(primary) or text(alt)
    actual = req.data.get(key)
    assert actual == expected
    assert ("FALLBACK_" + key.upper() in req.warnings) == (
        text(primary) is None and text(alt) is not None
    )
    if key == "sanctioned_loan_amount":
        assert ("SANCTION_AMOUNT_UNAVAILABLE" in req.warnings) == (expected is None)


@lru_cache
def mapping(form, lang, single=False):
    path = TemplateManager().paths(form, lang, single)[1]
    return json.loads(path.read_bytes())


@pytest.mark.parametrize("lang", NAMES)
@pytest.mark.parametrize("kind", ["single", "joint"])
@pytest.mark.parametrize("pin", [None, 0, 411007, "001234", "   111111  "])
@pytest.mark.parametrize(
    "purpose,option",
    [
        ("  PURCHASE_OF_TWO_WHEELER  ", "two wheeler purchase"),
        ("Two_Wheeler_Purchase", "two wheeler purchase"),
        ("HOME_RENOVATION", "home renovation"),
        ("OTHER", "other"),
    ],
)
@pytest.mark.parametrize("pan", [True, False, None])
def test_application_inputs(lang, kind, pin, purpose, option, pan):
    body = payload(kind, lang)
    body["residentialAddress"] = {"city": "Pune", "postalCode": pin}
    body["application"]["purposeOfLoan"] = purpose
    identity = body["applicant"]["identityDetails"]
    identity["panAvailable"] = pan
    req = parse(body, lang)
    single = kind == "single"
    assert req.formType == "TW_APPLICATION_FORM" and req.language == lang
    assert uses_applicant_only(req) == single
    assert req.data["current_address"] == (
        "Pune" if pin is None else f"Pune, {str(pin).strip()}"
    )
    assert req.data["loan_purpose"] == option
    assert req.data.get("pan_number") == (
        None if pan is False else identity["panNumber"]
    )
    assert req.data.get("co_applicant_name") == (None if single else "Joint Marker")
    config = mapping(req.formType, lang, single)
    prepared, values = prepare_application(config, req.data)
    check = prepared["fields"]["loan_purpose"]
    target = config["fields"]["loan_purpose"]["options"][option]
    assert values["loan_purpose"] == "✓"
    assert abs(check["x"] - target["x"]) < 2 and abs(check["y"] - target["y"]) < 2


@pytest.mark.parametrize("lang", NAMES)
@pytest.mark.parametrize("standard", [True, False])
@pytest.mark.parametrize("direct", [True, False])
@pytest.mark.parametrize("alias", [True, False])
@pytest.mark.parametrize(
    "amount,value",
    [
        (0, "0.00"),
        ("0.005", "0.01"),
        ("-0.005", "-0.01"),
        (" 79,000.00 ", "79000.00"),
        ("1,23,456.78", "123456.78"),
        ("123,456.78", "123456.78"),
        ("-1,00,000.125", "-100000.13"),
        ("00100", "100.00"),
        ("+1,000", "1000.00"),
        (79000.01, "79000.01"),
    ],
)
def test_annexure_inputs(lang, standard, direct, alias, amount, value):
    if direct:
        selector = "two_wheller_annexure" if standard else "TWO_WHEELER_TOPUP_ANNEXURE"
    else:
        selector = (
            "TWO_WHEELER_LOAN__ANNEXURE"
            if standard
            else "TWO_WHEELER_TOPUP_LOAN_Annexure"
        )
    primary = "name" if standard and not direct else "applicantName"
    other = "applicantName" if primary == "name" else "name"
    borrower = {other: "Alternate Person"}
    if not alias:
        borrower[primary] = "Primary Person"
    body = {
        "metadata": {
            "documentType": selector,
            "PreferredLanguage": lang,
            "currency": "INR",
        },
        "borrowerDetails": borrower,
        "loanDetails": {"sanctionedLoanAmount" if direct else "loanAmount": amount},
    }
    if direct:
        body["feesAndCharges"] = {"processingFees": "2,500.00"}
    else:
        body["feeAndCharges"] = {
            "processingFee": {
                "grossAmount": "2,950.00",
                "amountExcludingGST": "2,500.00",
            }
        }
    req = parse(body, lang)
    assert req.formType == ("TW_TERMS" if standard else "TW_TOP_UP")
    assert req.language == lang and req.direct_fees == direct
    config = mapping(req.formType, lang)
    if direct:
        from adapters.topup_annexure import apply_sources
        from copy import deepcopy

        config = deepcopy(config)
        apply_sources(config)
    get = terms_value if standard else resolve
    fields = config["fields"]
    assert get(req.data, fields["borrower_name"]) == (
        "Alternate Person" if alias else "Primary Person"
    )
    assert get(req.data, fields["sanctioned_loan_amount"]) == Decimal(value)
    assert get(req.data, fields["processing_fee"]) == Decimal("2500.00")
