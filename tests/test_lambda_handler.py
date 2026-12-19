"""Exercise Lambda with REST and HTTP API proxy events and synthetic fixtures."""

import base64
from contextlib import closing
import json
from pathlib import Path
from unittest.mock import Mock

import pymupdf
import pytest

import lambda_handler
from main import app
from api import generation

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture
def invoke(monkeypatch):
    """Configure a local Lambda environment and provide an API Gateway invocation helper."""
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("PDF_API_KEY", "lambda-test")
    monkeypatch.setenv("PDF_AUDIT_ENABLED", "0")
    monkeypatch.delenv("PDF_AUDIT_BACKEND", raising=False)
    monkeypatch.delenv("PDF_AUDIT_DB", raising=False)
    lambda_handler._adapter.cache_clear()

    def call(
        path,
        payload=None,
        key="lambda-test",
        *,
        rest=False,
        stage="$default",
        language="hindi",
        context=None,
        token=None,
    ):
        """Send a proxy request with the stage and query shape used by each gateway."""
        method = "GET" if payload is None else "POST"
        body = None if payload is None else json.dumps(payload)
        headers = {"content-type": "application/json"}
        if token:
            headers["idempotency-key"] = token
        if key:
            headers["x-api-key"] = key
        event = {"headers": headers, "body": body, "isBase64Encoded": False}
        if rest:
            event.update(
                resource=path,
                path=path,
                httpMethod=method,
                requestContext={"stage": stage, "identity": {"sourceIp": "127.0.0.1"}},
                queryStringParameters={"language": language} if language else None,
            )
        else:
            event.update(
                version="2.0",
                rawPath=path,
                rawQueryString=f"language={language}" if language else "",
                requestContext={
                    "stage": stage,
                    "http": {"method": method, "path": path, "sourceIp": "127.0.0.1"},
                },
            )
        return lambda_handler.handler(event, context)

    yield call
    lambda_handler._adapter.cache_clear()


def test_documents_in_one_warm_environment(invoke):
    """Generate both document types in the same warm Lambda environment."""
    fixtures = Path(__file__).parent / "fixtures"
    response = invoke("/generate-pdf", json.loads((fixtures / "kfs.json").read_text()))
    assert response["statusCode"] == 200
    assert response["headers"]["content-type"] == "application/pdf"
    assert "x-signature-coordinates-base64" not in response["headers"]
    assert response["isBase64Encoded"]
    with pymupdf.open(stream=base64.b64decode(response["body"], validate=True)) as pdf:
        assert len(pdf) > 0

    templates = app.state.templates
    assert set(templates.versions) == {("TW_KFS", "hindi", False)}
    payload = json.loads((fixtures / "application-full.json").read_text())
    for joint, name in [(True, "Joint"), (False, "Applicant")]:
        payload["requestMetadata"]["hasCoApplicant"] = joint
        response = invoke("/generate-pdf-base64", payload)
        assert response["statusCode"] == 200
        assert not response["isBase64Encoded"]
        assert "x-signature-coordinates-base64" not in response["headers"]
        body = json.loads(response["body"])
        assert name in body["fileName"]
        with pymupdf.open(
            stream=base64.b64decode(body["pdfBase64"], validate=True)
        ) as pdf:
            assert len(pdf) == body["pageCount"]
        assert app.state.templates is templates


def test_rejected_requests(invoke):
    """Verify that rejected requests retain their HTTP error status through Lambda."""
    response = invoke("/generate-pdf", {}, key="wrong")
    assert response["statusCode"] == 401
    assert json.loads(response["body"])["errorCode"] == "AUTHENTICATION_FAILED"
    response = invoke(
        "/generate-pdf",
        {"metadata": {"documentType": "TWO_WHEELER_TOPUP_LOAN_Annexure"}},
    )
    assert response["statusCode"] == 422
    assert not app.state.templates.fingerprints


def test_lazy_templates_and_complete_health(invoke, monkeypatch):
    """Validate once per template and still report all editions on health probes."""
    payload = json.loads((FIXTURES / "kfs.json").read_text())
    render = invoke("/generate-pdf", payload, rest=True, stage="dev")
    assert render["statusCode"] == 200 and render["isBase64Encoded"]
    assert base64.b64decode(render["body"]).startswith(b"%PDF-")
    manager = app.state.templates
    assert len(manager.fingerprints) == 1
    inspect = Mock(wraps=manager._inspect)
    monkeypatch.setattr(manager, "_inspect", inspect)
    assert invoke("/dev/generate-pdf", payload, stage="dev")["statusCode"] == 200
    assert invoke("/dev/ready", key=None, stage="dev")["statusCode"] == 401
    assert invoke("/development/health", stage="dev")["statusCode"] == 404
    inspect.assert_not_called()
    assert invoke("/dev/health", key=None, stage="dev")["statusCode"] == 200
    ready = invoke("/ready", rest=True, stage="dev")
    assert ready["statusCode"] == 200
    assert set(json.loads(ready["body"])["documentTypes"]) == {
        "TW_KFS",
        "TW_APPLICATION_FORM",
        "TW_TOP_UP",
        "TW_TERMS",
    }
    assert len(manager.versions) == 50


@pytest.mark.parametrize("fixture", ["terms", "topup-english-charges"])
@pytest.mark.parametrize("rest", [True, False])
def test_annexure_across_warm_requests(invoke, fixture, rest):
    """Verify identical signing headers and independent consent footers on both routes."""
    payload = json.loads((FIXTURES / f"{fixture}.json").read_text())
    payload["metadata"].update(PreferredLanguage="telugu", loanApplicationId="006TEST")
    for name, path in [
        ("Asha Rao", "/generate-pdf"),
        ("Kiran Devi", "/generate-pdf-base64"),
    ]:
        payload["customerAcceptance"]["customerName"] = name
        response = invoke(path, payload, language=None, rest=rest)
        assert response["statusCode"] == 200
        headers = response["headers"]
        if path == "/generate-pdf":
            assert headers["content-type"] == "application/pdf"
            label = "Terms_Conditions" if fixture == "terms" else "Top_Up_Terms_Conditions"
            assert headers["content-disposition"] == f'attachment; filename="006TEST_{label}_Telugu.pdf"'
            # API Gateway decodes the Lambda transport body before returning the PDF.
            assert response["isBase64Encoded"]
            encoded = response["body"]
            signing_header = headers["x-signature-coordinates-base64"]
            areas = json.loads(base64.b64decode(signing_header, validate=True))
        else:
            assert headers["content-type"] == "application/json"
            assert not response["isBase64Encoded"]
            assert headers["x-signature-coordinates-base64"] == signing_header
            body = json.loads(response["body"])
            assert set(body) == {"base64Data", "coordinates"}
            encoded = body["base64Data"]
            assert body["coordinates"] == areas
        assert [area["pageNumber"] for area in areas] == (
            [8, 11] if fixture == "terms" else [9, 12]
        )
        with pymupdf.open(stream=base64.b64decode(encoded, validate=True)) as doc:
            for page in doc:
                footer = page.get_text(clip=(24, 786, 190, 837), sort=True)
                assert f"Customer Name: {name}" in " ".join(footer.split())


def test_lambda_deadline_does_not_kill_the_worker(invoke, monkeypatch):
    """Refuse a request without enough time, then reuse the execution environment."""
    monkeypatch.setattr(generation, "Timer", Mock(side_effect=AssertionError))
    payload = json.loads((FIXTURES / "kfs.json").read_text())
    context = Mock(aws_request_id="deadline-invocation")
    context.get_remaining_time_in_millis.return_value = 600
    response = invoke("/generate-pdf", payload, context=context)
    assert response["statusCode"] == 504
    assert json.loads(response["body"])["errorCode"] == "GENERATION_TIMEOUT"
    assert lambda_handler._adapter.cache_info().currsize == 0
    assert response["headers"]["x-trace-id"] == json.loads(response["body"])["traceId"]
    context.get_remaining_time_in_millis.return_value = 20000
    assert invoke("/generate-pdf", payload, context=context)["statusCode"] == 200
    generation.Timer.assert_not_called()


def test_production_rejects_temporary_audit_db(invoke, monkeypatch, tmp_path):
    """An environment-local audit file must never become the production record."""
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("PDF_API_KEY", "a" * 32)
    monkeypatch.setenv("PDF_AUDIT_ENABLED", "1")
    monkeypatch.setenv("PDF_AUDIT_HMAC_KEY", "x" * 32)
    monkeypatch.setenv("PDF_AUDIT_BACKEND", "local")
    monkeypatch.setenv("PDF_AUDIT_DB", str(tmp_path / "temporary.db"))
    with pytest.raises(RuntimeError, match="Worker startup configuration failed"):
        invoke("/health")
    assert not (tmp_path / "temporary.db").exists()


def test_deferred_audit_recovers_without_background_refresh(
    invoke, monkeypatch, tmp_path
):
    """Restart audit initialization on the next PDF without a separate health call."""
    from services.audit import DatabaseSink

    monkeypatch.setenv("PDF_AUDIT_ENABLED", "1")
    monkeypatch.setenv("PDF_AUDIT_DB", str(tmp_path / "events.db"))
    initialize = DatabaseSink.initialize
    attempts = []

    def recover(self, days):
        attempts.append(days)
        if len(attempts) == 1:
            raise OSError("database starting")
        initialize(self, days)

    monkeypatch.setattr(DatabaseSink, "initialize", recover)
    payload = json.loads((FIXTURES / "kfs.json").read_text())
    result = invoke("/generate-pdf", payload)
    assert result["statusCode"] == 200
    sink = app.state.sink
    assert len(attempts) == 2 and sink.pending_initialization is None

    with closing(sink.connect()) as db:
        trace = result["headers"]["x-trace-id"]
        assert db.execute(
            "SELECT count(*) FROM pdf_audit WHERE trace_id=?", (trace,)
        ).fetchone() == (1,)
    monkeypatch.setattr(sink, "write", Mock(side_effect=OSError("database offline")))
    failed = invoke("/generate-pdf", payload)
    assert failed["statusCode"] == 500
    assert json.loads(failed["body"])["errorCode"] == "AUDIT_WRITE_FAILED"
    assert not failed["isBase64Encoded"]


@pytest.mark.parametrize("policy", [None, "0", "1"])
def test_prod_template_approval_policy(invoke, monkeypatch, tmp_path, policy):
    """Only an explicit opt-in requires a receipt for a valid PDF and field map."""
    from api import lifecycle
    from services.template_manager import TemplateManager
    import shutil

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("PDF_API_KEY", "a" * 32)
    monkeypatch.setenv("PDF_AUDIT_ENABLED", "1")
    monkeypatch.setenv("PDF_AUDIT_HMAC_KEY", "z" * 32)
    monkeypatch.setenv("PDF_AUDIT_LOG_GROUP", "/tw-pdf/test")
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    if policy is None:
        monkeypatch.delenv("REQUIRE_TEMPLATE_APPROVAL", raising=False)
    else:
        monkeypatch.setenv("REQUIRE_TEMPLATE_APPROVAL", policy)
    client = Mock()
    client.put_log_events.return_value = {"ResponseMetadata": {"HTTPStatusCode": 200}}
    monkeypatch.setattr("services.cloudwatch_audit._client", lambda region: client)
    # Copy only the pair under test, even if the checkout has real receipts.
    manager = TemplateManager(tmp_path)
    for path in TemplateManager().paths("TW_KFS", "hindi")[:2]:
        destination = tmp_path / path.relative_to(FIXTURES.parents[1])
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)
    monkeypatch.setattr(lifecycle, "TemplateManager", lambda: manager)
    response = invoke(
        "/generate-pdf", json.loads((FIXTURES / "kfs.json").read_bytes()), key="a" * 32
    )
    client.put_log_events.assert_called_once()
    assert app.state.templates.require_approval == (policy == "1")
    if policy == "1":
        assert response["statusCode"] == 409
        assert json.loads(response["body"])["errorCode"] == "MAPPING_NOT_VERIFIED"
    else:
        assert response["statusCode"] == 200 and response["isBase64Encoded"]
        assert base64.b64decode(response["body"], validate=True).startswith(b"%PDF-")
        event = json.loads(client.put_log_events.call_args.kwargs["logEvents"][0]["message"])
        assert event["approval_sha256"] is None
        assert event["template_sha256"] == response["headers"]["x-template-sha256"]
        assert event["mapping_sha256"] == response["headers"]["x-mapping-sha256"]


def test_late_commit_is_not_retried_as_failure(invoke, monkeypatch, tmp_path, caplog):
    """Withhold a late PDF and preserve the sole durable record for reconciliation."""
    monkeypatch.setenv("PDF_AUDIT_ENABLED", "1")
    monkeypatch.setenv("PDF_AUDIT_DB", str(tmp_path / "late.db"))
    context = Mock(aws_request_id="test-lambda-invocation")
    context.get_remaining_time_in_millis.side_effect = [21000, 20000, 16000, 6000, 350]
    response = invoke(
        "/generate-pdf",
        json.loads((FIXTURES / "kfs.json").read_text()),
        context=context,
    )
    assert response["statusCode"] == 504 and "pdfBase64" not in response["body"]
    with closing(app.state.sink.connect()) as db:
        records = db.execute("select event from pdf_audit").fetchall()
    assert len(records) == 1 and json.loads(records[0][0])["outcome"] == "SUCCESS"
    assert (
        '"commit_confirmed": true' in caplog.text
        and "test-lambda-invocation" in caplog.text
    )


@pytest.fixture
def journal(monkeypatch, invoke):
    """Model an S3 bucket with conditional creation and explicit encryption receipts."""
    from services import s3_audit

    client = Mock()
    objects = {}

    def put(**params):
        if params["Key"] in objects:
            conflict = OSError("conflict")
            conflict.response = {"Error": {"Code": "PreconditionFailed"}}
            raise conflict
        objects[params["Key"]] = params
        return dict(
            VersionId="v1",
            ResponseMetadata={"HTTPStatusCode": 200},
            **{
                k: params[k]
                for k in ("ChecksumSHA256", "ServerSideEncryption", "SSEKMSKeyId")
            },
        )

    client.put_object.side_effect = put
    client.get_object_lock_configuration.return_value = {
        "ObjectLockConfiguration": {
            "ObjectLockEnabled": "Enabled",
            "Rule": {"DefaultRetention": {"Mode": "COMPLIANCE", "Days": 15}},
        }
    }
    monkeypatch.setattr(s3_audit, "_client", lambda region: client)
    monkeypatch.delenv("PDF_AUDIT_DB", raising=False)
    for key, value in dict(
        PDF_AUDIT_BACKEND="s3",
        PDF_AUDIT_ENABLED="1",
        PDF_AUDIT_HMAC_KEY="h" * 32,
        PDF_AUDIT_CALLER="org-test",
        PDF_AUDIT_RETENTION_DAYS="15",
        AWS_REGION="ap-south-1",
        PDF_AUDIT_BUCKET="dummy-bucket",
        PDF_AUDIT_BUCKET_OWNER="123456789012",
        PDF_AUDIT_KMS_KEY_ARN="arn:aws:kms:ap-south-1:123456789012:key/demo",
    ).items():
        monkeypatch.setenv(key, value)
    return client, objects


TOKEN = "df9ce1ea-1cbe-43bb-b53b-de16cd2d7b70"


def test_s3_commitment(invoke, journal, caplog):
    """One immutable commitment covers binary and Base64 retries, including changed input."""
    from hashlib import sha256
    import hmac
    from services.audit import signature

    client, objects = journal
    payload = json.loads((FIXTURES / "kfs.json").read_text())
    response = invoke("/generate-pdf", payload, token=TOKEN)
    assert response["statusCode"] == 200
    blob = base64.b64decode(response["body"], validate=True)
    for language in ("hindi", "telugu"):
        duplicate = invoke(
            "/generate-pdf-base64", payload, token=TOKEN.upper(), language=language
        )
        assert duplicate["statusCode"] == 409 and "pdfBase64" not in duplicate["body"]
    assert len([key for key in objects if "/issued/" in key]) == 1
    assert len([key for key in objects if "/attempts/" in key]) == 3
    assert len([key for key in objects if "/errors/" in key]) == 2
    for params in objects.values():
        assert params["IfNoneMatch"] == "*" and params["ObjectLockMode"] == "COMPLIANCE"
        assert (
            params["ChecksumSHA256"]
            == base64.b64encode(sha256(params["Body"]).digest()).decode()
        )
        record = json.loads(params["Body"])
        sig = record.pop("event_hmac")
        assert signature(b"h" * 32, record) == sig
        assert (
            record["payload_hmac"]
            == hmac.digest(b"h" * 32, json.dumps(payload).encode(), "sha256").hex()
        )
        if record["outcome"] == "SUCCESS":
            assert (
                record["pdf_sha256"]
                == sha256(blob).hexdigest()
                == response["headers"]["x-pdf-sha256"]
            )
    for sensitive in ("Ravi Rao", TOKEN, "lambda-test", "h" * 32):
        assert sensitive not in caplog.text and sensitive not in str(objects)


@pytest.mark.parametrize(
    "fault", ["retention", "denied", "checksum", "version", "kms", "lost_ack"]
)
def test_s3_failure_never_releases_pdf(invoke, journal, fault):
    """Any unverified acknowledgement or IAM/retention error must prevent delivery."""
    client, objects = journal
    put = client.put_object.side_effect

    def fail(**params):
        if fault == "denied":
            raise PermissionError("denied")
        result = put(**params)
        if "/issued/" in params["Key"]:
            if fault == "lost_ack":
                raise TimeoutError
            result[
                {
                    "checksum": "ChecksumSHA256",
                    "version": "VersionId",
                    "kms": "SSEKMSKeyId",
                }[fault]
            ] = "null"
        return result

    client.put_object.side_effect = fail
    if fault == "retention":
        client.get_object_lock_configuration.return_value = {
            "ObjectLockConfiguration": {}
        }
    payload = json.loads((FIXTURES / "kfs.json").read_text())
    response = invoke("/generate-pdf-base64", payload, token=TOKEN)
    assert (
        response["statusCode"] == 500
        and json.loads(response["body"])["errorCode"] == "AUDIT_WRITE_FAILED"
    )
    assert "pdfBase64" not in response["body"]
    assert invoke("/health")["statusCode"] == 503
    if fault == "lost_ack":
        assert invoke("/generate-pdf", payload, token=TOKEN)["statusCode"] == 409


@pytest.mark.parametrize("token", [None, "not-a-uuid", TOKEN + "," + TOKEN])
def test_s3_requires_stable_key(invoke, journal, token):
    """Missing or ambiguous keys reject issuance on the optional journal backend."""
    response = invoke(
        "/generate-pdf", json.loads((FIXTURES / "kfs.json").read_text()), token=token
    )
    assert response["statusCode"] == 422
    assert not any("/issued/" in key for key in journal[1])


def test_production_s3_without_database(invoke, journal, monkeypatch, approved_root):
    """Production can serve reviewed editions through the S3 path with no database settings."""
    from api import lifecycle
    from services.template_manager import TemplateManager

    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("PDF_API_KEY", "s" * 32)
    monkeypatch.setattr(
        lifecycle, "TemplateManager", lambda: TemplateManager(approved_root)
    )
    body = json.loads((FIXTURES / "terms.json").read_bytes())
    # A copied test receipt with valid hashes must never authorize production issuance.
    rejected = invoke(
        "/generate-pdf-base64", body, key="s" * 32, token=TOKEN, language=None
    )
    assert rejected["statusCode"] == 409
    assert json.loads(rejected["body"])["errorCode"] == "MAPPING_NOT_VERIFIED"
    assert not any("/issued/" in key for key in journal[1])
    assert invoke("/ready", key="s" * 32)["statusCode"] == 503

    # Simulate document-owner sign-off only at the validator boundary in this test.
    from services.resource_monitor import receipt

    def simulated_review(raw, template, mapping, *, release):
        assert release
        return receipt(raw, template, mapping)

    monkeypatch.setattr("services.template_manager.receipt", simulated_review)
    lambda_handler._adapter.cache_clear()
    response = invoke(
        "/generate-pdf-base64", body, key="s" * 32, token=TOKEN, language=None
    )
    assert response["statusCode"] == 200
    issued = [json.loads(v["Body"]) for k, v in journal[1].items() if "/issued/" in k]
    assert len(issued) == 1 and len(issued[0]["approval_sha256"]) == 64
    assert invoke("/ready", key="s" * 32)["statusCode"] == 200


def test_sdk_journal_contract(invoke, journal, monkeypatch):
    """Validate storage parameters with the actual locked botocore model, completely offline."""
    from botocore.session import get_session
    from botocore.stub import Stubber, ANY
    from services.s3_audit import S3AuditSink, AlreadyCommitted
    from services.audit import canonical
    from hashlib import sha256

    client = get_session().create_client(
        "s3",
        region_name="ap-south-1",
        aws_access_key_id="fake",
        aws_secret_access_key="fixture",
    )
    sink = S3AuditSink()
    sink.client = client
    event = {"outcome": "SUCCESS", "issuance_id": "a" * 64}
    body = canonical(event).encode()
    checksum = base64.b64encode(sha256(body).digest()).decode()
    destination = dict(Bucket=sink.bucket, ExpectedBucketOwner=sink.owner)
    params = dict(
        destination,
        Key=f"tw-pdf/org-test/issued/{'a' * 64}.json",
        Body=body,
        ChecksumSHA256=checksum,
        ChecksumAlgorithm="SHA256",
        ContentType="application/json",
        ServerSideEncryption="aws:kms",
        SSEKMSKeyId=sink.kms,
        IfNoneMatch="*",
        ObjectLockMode="COMPLIANCE",
        ObjectLockRetainUntilDate=ANY,
    )
    with Stubber(client) as aws:
        aws.add_response(
            "get_object_lock_configuration",
            journal[0].get_object_lock_configuration.return_value,
            destination,
        )
        aws.add_response(
            "put_object",
            dict(
                ResponseMetadata={"HTTPStatusCode": 200},
                VersionId="1",
                ChecksumSHA256=checksum,
                ServerSideEncryption="aws:kms",
                SSEKMSKeyId=sink.kms,
            ),
            params,
        )
        aws.add_client_error(
            "put_object",
            "PreconditionFailed",
            http_status_code=412,
            expected_params=params,
        )
        sink.write(event)
        with pytest.raises(AlreadyCommitted):
            sink.write(event)
        aws.assert_no_pending_responses()


def test_concurrent_commit_across_environments(journal):
    """Simulate eight different workers racing on one stable business key."""
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    from services.s3_audit import S3AuditSink, AlreadyCommitted
    from starlette.datastructures import Headers

    client, objects = journal
    put = client.put_object.side_effect
    barrier = Barrier(8, timeout=10)
    atomic = Lock()

    def conditional_write(**params):
        barrier.wait()
        with atomic:
            return put(**params)

    def attempt(index):
        store = S3AuditSink()
        issuance = store.issuance_id(Headers({"idempotency-key": TOKEN}))
        try:
            store.write(
                {"outcome": "SUCCESS", "issuance_id": issuance, "trace_id": str(index)}
            )
        except AlreadyCommitted:
            return False
        return True

    client.put_object.side_effect = conditional_write
    with ThreadPoolExecutor(max_workers=8) as pool:
        assert sum(pool.map(attempt, range(8))) == 1
    assert len(objects) == 1


def test_s3_outage_invalidates_cached_health(invoke, journal, monkeypatch):
    """A warm instance should report failed writes and confirmed recovery immediately."""
    monkeypatch.setenv("HEALTH_REFRESH_SECONDS", "60")
    assert invoke("/ready")["statusCode"] == 200
    client, _ = journal
    put = client.put_object.side_effect
    payload = json.loads((FIXTURES / "kfs.json").read_bytes())
    client.put_object.side_effect = PermissionError("access denied")
    assert invoke("/generate-pdf", payload, token=TOKEN)["statusCode"] == 500
    assert invoke("/health")["statusCode"] == 503
    client.put_object.side_effect = put
    assert invoke("/generate-pdf", payload, token=TOKEN)["statusCode"] == 200
    assert invoke("/ready")["statusCode"] == 200


def test_s3_deadline_does_not_start_storage_io(invoke, journal, caplog):
    """Record an unresolved attempt in operational logs rather than overrunning a deadline."""
    ctx = Mock(aws_request_id="short-budget")
    ctx.get_remaining_time_in_millis.return_value = 4000
    result = invoke(
        "/generate-pdf", json.loads((FIXTURES / "kfs.json").read_bytes()),
        token=TOKEN, context=ctx,
    )
    assert result["statusCode"] == 504
    assert json.loads(result["body"])["errorCode"] == "GENERATION_TIMEOUT"
    assert "audit_write_failed" in caplog.text
    journal[0].put_object.assert_not_called()
    journal[0].get_object_lock_configuration.assert_not_called()


@pytest.fixture
def cloudwatch(invoke, monkeypatch):
    """Route the real Lambda pipeline through a synthetic Logs client."""
    client = Mock()
    client.describe_log_streams.return_value = {
        "ResponseMetadata": {"HTTPStatusCode": 200},
        "logStreams": [{"logStreamName": "issuance"}],
    }
    monkeypatch.setattr("services.cloudwatch_audit._client", lambda region: client)
    monkeypatch.setenv("PDF_AUDIT_ENABLED", "1")
    monkeypatch.setenv("PDF_AUDIT_HMAC_KEY", "h" * 32)
    monkeypatch.setenv("PDF_AUDIT_BACKEND", "cloudwatch")
    monkeypatch.setenv("PDF_AUDIT_LOG_GROUP", "/tw-pdf/test")
    monkeypatch.setenv("PDF_AUDIT_LOG_STREAM", "issuance")
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    return client


@pytest.mark.parametrize("route", ["/generate-pdf", "/generate-pdf-base64"])
def test_salesforce_amounts_pass_through_lambda(cloudwatch, invoke, route):
    """Check printed values, response metadata and signed delivery of an inconsistent schedule."""
    from services.audit import signature

    cloudwatch.put_log_events.return_value = {"ResponseMetadata": {"HTTPStatusCode": 200}}
    body = json.loads((FIXTURES / "kfs.json").read_bytes())
    body["loanDetails"].update(emiAmount=1150, totalInterest=78, totalRepaymentAmount=1234)
    schedule = body["repaymentSchedule"]
    schedule["installments"][0].update(installmentNumber="09", interestAmount=100, installmentAmount=1150)
    schedule.update(totalPrincipal="unmapped", totalInterest="unmapped", totalRepayment="unmapped",
                    totalInstallments=17)
    result = invoke(route, body)
    assert result["statusCode"] == 200
    headers = result["headers"]
    assert "x-kfs-financial-status" not in headers and "x-kfs-warnings" not in headers
    raw = result["body"] if route == "/generate-pdf" else json.loads(result["body"])["pdfBase64"]
    with pymupdf.open(stream=base64.b64decode(raw, validate=True)) as pdf:
        text = " ".join(pdf[-1].get_text().split())
        assert "09 04/12/2026 1,000.00 1,000.00 100.00 1,150.00" in text
        assert "1,234.00" in " ".join(p.get_text() for p in pdf)
    record = json.loads(cloudwatch.put_log_events.call_args.kwargs["logEvents"][0]["message"])
    mac = record.pop("event_hmac")
    assert signature(b"h" * 32, record) == mac
    assert record["outcome"] == "SUCCESS" and "kfs_financial_checks" not in record
    assert "kfs_warnings" not in record


@pytest.mark.parametrize("route", ["/generate-pdf", "/generate-pdf-base64"])
def test_cloudwatch_refusal_and_recovery(cloudwatch, invoke, route):
    """Reject partial acceptance and clear the failed flag on a subsequent signed write."""
    from services.audit import signature

    ok = {"ResponseMetadata": {"HTTPStatusCode": 200}}
    cloudwatch.put_log_events.side_effect = [
        {**ok, "rejectedLogEventsInfo": {"tooNewLogEventStartIndex": 0}}, ok
    ]
    payload = json.loads((FIXTURES / "kfs.json").read_text())
    failed = invoke(route, payload)
    assert failed["statusCode"] == 500 and not failed["isBase64Encoded"]
    assert json.loads(failed["body"])["errorCode"] == "AUDIT_WRITE_FAILED"
    assert "pdfBase64" not in failed["body"]
    assert invoke("/ready")["statusCode"] == 503
    result = invoke(route, payload)
    assert result["statusCode"] == 200
    assert invoke("/ready")["statusCode"] == 200
    assert cloudwatch.put_log_events.call_count == 2
    line = cloudwatch.put_log_events.call_args.kwargs["logEvents"][0]["message"]
    record = json.loads(line)
    mac = record.pop("event_hmac")
    assert signature(b"h" * 32, record) == mac
    assert record["trace_id"] == result["headers"]["x-trace-id"]
    assert record["pdf_sha256"] == result["headers"]["x-pdf-sha256"]
    assert "Ravi Rao" not in line and "lambda-test" not in line


def test_cloudwatch_deadline_reserves_response_budget(cloudwatch, invoke):
    """Avoid starting a remote call when the remaining invocation cannot accommodate it."""
    context = Mock(aws_request_id="short-deadline")
    context.get_remaining_time_in_millis.side_effect = [20000, 15000, 7000, 2800, 2700]
    result = invoke(
        "/generate-pdf", json.loads((FIXTURES / "kfs.json").read_bytes()), context=context
    )
    assert result["statusCode"] == 504
    assert json.loads(result["body"])["errorCode"] == "GENERATION_TIMEOUT"
    cloudwatch.put_log_events.assert_not_called()


@pytest.mark.parametrize("route", ["/generate-pdf", "/generate-pdf-base64"])
@pytest.mark.parametrize("failure", ["throttle", "connect", "read_timeout", "denied", "low_time"])
def test_cloudwatch_retry_safety(cloudwatch, invoke, route, failure):
    """Retry once after a definite rejection or failed connection, never after possible delivery."""
    from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError

    context = Mock(aws_request_id="retry-check")
    context.get_remaining_time_in_millis.return_value = 3200 if failure == "low_time" else 25000
    if failure == "connect":
        error = EndpointConnectionError(endpoint_url="https://example.invalid")
    elif failure == "read_timeout":
        error = ReadTimeoutError(endpoint_url="https://example.invalid")
    else:
        code = "AccessDeniedException" if failure == "denied" else "ThrottlingException"
        error = ClientError({"Error": {"Code": code}}, "PutLogEvents")
    cloudwatch.put_log_events.side_effect = [error, {"ResponseMetadata": {"HTTPStatusCode": 200}}]
    payload = json.loads((FIXTURES / "kfs.json").read_bytes())
    result = invoke(route, payload, context=context)
    calls = cloudwatch.put_log_events.call_args_list
    if failure in {"throttle", "connect"}:
        assert result["statusCode"] == 200
        assert len(calls) == 2 and calls[0] == calls[1]
    else:
        assert result["statusCode"] == 500 and len(calls) == 1
        assert json.loads(result["body"])["errorCode"] == "AUDIT_WRITE_FAILED"
        assert "pdfBase64" not in result["body"]


@pytest.mark.parametrize("route", ["/generate-pdf", "/generate-pdf-base64"])
def test_lambda_budget_during_pagination(cloudwatch, invoke, route):
    """Stop a long schedule cleanly before spending the remaining audit budget."""
    payload = json.loads((FIXTURES / "kfs.json").read_bytes())
    schedule = payload["repaymentSchedule"]
    row = schedule["installments"][0]
    schedule.update(totalInstallments=121, installments=[dict(row, installmentNumber=n+1) for n in range(121)])
    ctx = Mock(aws_request_id="mid-schedule")
    ctx.get_remaining_time_in_millis.side_effect = [20000, 18000, 15000, 2700, 2600]
    result = invoke(route, payload, context=ctx)
    assert result["statusCode"] == 504
    assert json.loads(result["body"])["errorCode"] == "GENERATION_TIMEOUT"
    cloudwatch.put_log_events.assert_not_called()
    assert not generation.generation_lock.locked()
    cloudwatch.put_log_events.return_value = {"ResponseMetadata": {"HTTPStatusCode": 200}}
    assert invoke(route, payload)["statusCode"] == 200
