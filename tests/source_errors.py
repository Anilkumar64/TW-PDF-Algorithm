"""Opt-in error response checks. Run with python -m pytest -q tests/source_errors.py."""

from contextlib import closing
import json
import sqlite3

import pytest

from services.audit import signature
from source_matrix import FORMS, example
from test_kfs_passthrough import ROUTES
from test_service import NAMES

CASES = [
    "bad_key",
    "bad_id",
    "duplicate_language",
    "mixed_envelope",
    "unknown_selector",
    "truncated",
    "duplicate_json",
    "wrong_shape",
    "oversize",
    "broken_party",
]
PRIVATE = "Private Sample Person"


def error_request(kind, lang, case):
    body, _ = example(kind, lang, 0, PRIVATE)
    app = kind in ("single", "joint")
    meta = body["requestMetadata" if app else "metadata"]
    options = {"params": [("language", lang)]}
    status, code = 422, "INVALID_REQUEST"
    if case == "bad_key":
        options["headers"] = {"X-API-Key": "invalid-test-key"}
        status, code = 401, "AUTHENTICATION_FAILED"
    elif case == "bad_id":
        options["headers"] = {"X-Request-Id": "ID WITH SPACES"}
    elif case == "duplicate_language":
        options["params"].append(("language", "hindi" if lang != "hindi" else "tamil"))
        code = "UNSUPPORTED_LANGUAGE"
    elif case == "mixed_envelope":
        body["data"] = {}
    elif case == "unknown_selector":
        meta["formType" if app else "documentType"] = "UNKNOWN_DOCUMENT"
        code = "UNSUPPORTED_DOCUMENT_TYPE"
    elif case == "wrong_shape":
        if app:
            meta["hasCoApplicant"] = "false"
        elif kind == "kfs":
            body["repaymentSchedule"]["installments"] = [None]
        else:
            body["feeAndCharges"] = []
    elif case == "oversize":
        status, code = 413, "REQUEST_TOO_LARGE"
        too_long = PRIVATE + "x" * 4097
        if app:
            body["applicant"]["fullName"] = too_long
        else:
            key = {"terms": "name", "topup": "applicantName", "kfs": "accountName"}[
                kind
            ]
            body["borrowerDetails"][key] = too_long
    elif case == "broken_party":
        if app:
            body["applicant"]["identityDetails"]["panAvailable"] = "yes"
        elif kind == "kfs":
            body["coBorrowers"] = ["invalid"]
        else:
            body.pop("borrowerDetails")
    raw = json.dumps(body)
    if case == "truncated":
        raw = raw[:-1]
    elif case == "duplicate_json":
        raw = '{"language":"hindi","language":"tamil",' + raw[1:]
    return {"content": raw, **options}, status, code


@pytest.mark.parametrize("kind", FORMS)
@pytest.mark.parametrize("lang", NAMES)
@pytest.mark.parametrize("case", CASES)
def test_failure(client, kind, lang, case):
    options, status, code = error_request(kind, lang, case)
    traces = set()
    for route in ROUTES:
        res = client.post(route, **options)
        assert res.status_code == status, res.status_code
        result = res.json()
        assert result["status"] == "ERROR" and result["errorCode"] == code
        assert res.headers["cache-control"] == "no-store"
        assert not {"pdfBase64", "base64Data", "coordinates"}.intersection(result)
        assert not {
            "x-pdf-sha256",
            "x-signature-coordinates-base64",
            "content-disposition",
        }.intersection(res.headers)
        assert PRIVATE not in res.text
        trace = res.headers["x-trace-id"]
        assert result["traceId"] == trace and trace not in traces
        traces.add(trace)
        with closing(sqlite3.connect(client.app.state.sink.path)) as db:
            (row,) = db.execute(
                "SELECT event FROM pdf_audit WHERE trace_id=?", (trace,)
            ).fetchall()
        assert PRIVATE not in row[0]
        event = json.loads(row[0])
        mac = event.pop("event_hmac")
        assert signature(client.app.state.audit_secret, event) == mac
        assert event["http_status"] == status and event["error_code"] == code
        assert event["outcome"] == "ERROR"
