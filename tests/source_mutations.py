"""Run with python -m pytest -q -s tests/source_mutations.py to see per-format counts.

This probes request handling and field preparation. A controlled 4xx is expected
for some changes. Printed content is checked separately by source_matrix.py.
"""

from collections import Counter
from functools import lru_cache
import json
from pathlib import Path

import pytest

from adapters import topup_annexure
from adapters.salesforce_topup import (
    resolve,
    terms_value,
    consent_footer_values,
    check_terms_rows,
)
from services.application_layout import prepare_application
from services.document_router import uses_applicant_only
from services.errors import DocumentError
from services.template_manager import TemplateManager
from source_rules import parse

VALUES = [
    None,
    "",
    " ",
    0,
    1,
    -1,
    True,
    False,
    1.25,
    "99.999",
    "12,345.67",
    "bad",
    "2026-02-29",
    "2026-01-02T15:00:00Z",
    "आशा",
    [],
    {},
    ["X"],
    {"x": 2},
    "9999-12-31T23:00:00Z",
    "0001-01-01T00:00:00+12:00",
    "1e99",
    "0.00",
]
FORMATS = [
    "terms",
    "topup-english-charges",
    "application-full",
    "tw-digital-application",
    "kfs",
    "TWO_WHEELER_TOPUP_ANNEXURE",
    "two_wheller_annexure",
]


def targets(data):
    """Include record containers themselves and the first example in repeated rows."""
    if isinstance(data, dict):
        for key, value in data.items():
            yield data, key
            yield from targets(value)
    elif isinstance(data, list) and data:
        yield data, 0
        yield from targets(data[0])


def fixture(kind):
    if kind.lower().endswith("annexure"):
        return {
            "metadata": {"documentType": kind, "preferredLanguage": "hindi"},
            "borrowerDetails": {
                "applicantName": "Ravi Rao",
                "constitution": "Individual",
                "address": {"city": "Pune"},
                "arbitrationJurisdiction": "Chennai",
            },
            "loanDetails": {
                "sanctionedLoanAmount": 79000,
                "loanTerm": 36,
                "annualInterestRate": "12% p.a.",
                "numberOfEPIs": 36,
                "epiAmount": 3450,
            },
            "feesAndCharges": {
                "processingFees": 210,
                "anyOtherCharges": 500,
                "stampDuty": 10,
            },
            "customerConsent": {
                "customerName": "Ravi",
                "consentDate": "01-12-2026 12:00:00",
                "customerIP": "192.0.2.1",
            },
            "assetDetails": {"vehicleModel": "Sample", "variant": "V2"},
        }
    body = json.loads(
        Path(__file__).with_name("fixtures").joinpath(kind + ".json").read_bytes()
    )
    if kind == "application-full":
        body["requestMetadata"]["hasCoApplicant"] = True
    if kind == "kfs":
        body["coApplicantDetails"] = [
            {"accountName": "Example", "residentialAddress": {"fullAddress": "Example"}}
        ]
    return body


@lru_cache
def config(form, single, direct):
    mapping = json.loads(TemplateManager().paths(form, "hindi", single)[1].read_bytes())
    if direct:
        topup_annexure.apply_sources(mapping)
    return mapping


def prepare(body):
    req = parse(body, "hindi")
    if req.formType == "TW_KFS":
        return
    mapping = config(
        req.formType, uses_applicant_only(req), getattr(req, "direct_fees", False)
    )
    if req.formType == "TW_APPLICATION_FORM":
        prepare_application(mapping, req.data)
        return
    standard = req.formType == "TW_TERMS"
    if standard:
        check_terms_rows(req.data, mapping["fields"])
    read = terms_value if standard else resolve
    for field in mapping["fields"].values():
        read(req.data, field)
    consent_footer_values(req.data, mapping["consent_footer"])


@pytest.mark.parametrize("kind", FORMATS)
def test_field_changes(kind):
    body = fixture(kind)
    prepare(body)
    results = Counter()
    for parent, key in targets(body):
        old = parent[key]
        for new in VALUES:
            if type(old) is type(new) and old == new:
                continue
            parent[key] = new
            try:
                prepare(body)
                results["accepted"] += 1
            except DocumentError as exc:
                assert 400 <= exc.status < 500
                results[exc.code] += 1
            finally:
                parent[key] = old
    assert results["accepted"] and results["INVALID_REQUEST"]
    print(json.dumps({"format": kind, "total": results.total(), **results}))
