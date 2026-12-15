"""Exercise Lambda's API Gateway v2 boundary using the normal document fixtures."""

import base64
import json
from pathlib import Path

import pymupdf
import pytest

import lambda_handler


@pytest.fixture
def invoke(monkeypatch):
    """Configure a local Lambda environment and provide an API Gateway invocation helper."""
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("PDF_API_KEY", "lambda-test")
    monkeypatch.setenv("PDF_AUDIT_ENABLED", "0")
    lambda_handler._adapter.cache_clear()

    def call(path, payload, key="lambda-test"):
        """Construct an HTTP API event and invoke the handler with the selected credentials."""
        event = {
            "version": "2.0",
            "rawPath": path,
            "rawQueryString": "language=hindi",
            "headers": {"x-api-key": key, "content-type": "application/json"},
            "requestContext": {"http": {"method": "POST", "path": path, "sourceIp": "127.0.0.1"}},
            "body": json.dumps(payload),
            "isBase64Encoded": False,
        }
        return lambda_handler.handler(event, None)

    yield call
    lambda_handler._adapter.cache_clear()


def test_documents_in_one_warm_environment(invoke):
    """Generate both document types in the same warm Lambda environment."""
    fixtures = Path(__file__).parent / "fixtures"
    response = invoke("/generate-pdf", json.loads((fixtures / "kfs.json").read_text()))
    assert response["statusCode"] == 200
    assert response["headers"]["content-type"] == "application/pdf"
    assert response["isBase64Encoded"]
    with pymupdf.open(stream=base64.b64decode(response["body"], validate=True)) as pdf:
        assert len(pdf) > 0

    templates = lambda_handler.app.state.templates
    payload = json.loads((fixtures / "application-full.json").read_text())
    for joint, name in [(True, "Joint"), (False, "Applicant")]:
        payload["requestMetadata"]["hasCoApplicant"] = joint
        response = invoke("/generate-pdf-base64", payload)
        assert response["statusCode"] == 200
        assert not response["isBase64Encoded"]
        body = json.loads(response["body"])
        assert name in body["fileName"]
        with pymupdf.open(stream=base64.b64decode(body["pdfBase64"], validate=True)) as pdf:
            assert len(pdf) == body["pageCount"]
        assert lambda_handler.app.state.templates is templates


def test_rejected_requests(invoke):
    """Verify that rejected requests retain their HTTP error status through Lambda."""
    response = invoke("/generate-pdf", {}, key="wrong")
    assert response["statusCode"] == 401
    assert json.loads(response["body"])["errorCode"] == "AUTHENTICATION_FAILED"
    response = invoke("/generate-pdf", {"metadata": {"documentType": "TWO_WHEELER_TOPUP_LOAN_Annexure"}})
    assert response["statusCode"] == 422
