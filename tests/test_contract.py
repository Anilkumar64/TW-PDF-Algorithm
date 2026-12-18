from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

from fastapi.testclient import TestClient
from starlette.datastructures import State
import pytest

from settings import MAX_REQUEST_BYTES
import main
from api import generation, lifecycle
from services.audit import DatabaseSink, signature
from services.errors import DocumentError
from services.health import Health
from services.template_manager import TemplateManager
from test_service import payload


def send(client, endpoint="/generate-pdf"):
    """Post the default Hindi fixture to the selected generation endpoint."""
    return client.post(
        endpoint, params={"language": "hindi"}, json=payload("kfs", "hindi")
    )


def test_overlapping_requests(client, monkeypatch):
    """Verify that a second request is rejected before reading its body when capacity is full."""
    started, finish = threading.Event(), threading.Event()
    original = generation.route_and_generate

    def slow(*args):
        """Block the first render until the overlapping request has been checked."""
        started.set()
        assert finish.wait(5)
        return original(*args)

    monkeypatch.setattr(generation, "route_and_generate", slow)
    with ThreadPoolExecutor(max_workers=1) as pool:
        first = pool.submit(send, client)
        try:
            assert started.wait(5)

            async def forbidden(request):
                """Fail the test if a rejected request consumes its body."""
                pytest.fail("Busy request read the body")

            monkeypatch.setattr(generation, "read_body", forbidden)
            busy = client.post("/generate-pdf-base64", content=b"invalid")
            assert (
                busy.status_code == 503 and busy.json()["errorCode"] == "SERVICE_BUSY"
            )
            assert busy.headers["Retry-After"] == "1"
            assert client.get("/health").json() == {"status": "UP", "reasons": []}
        finally:
            finish.set()
        assert first.result().status_code == 200
    assert not generation.generation_lock.locked()


@pytest.mark.parametrize(
    "code,body,status",
    [
        ("INVALID_REQUEST", {}, 422),
        ("UNSUPPORTED_DOCUMENT_TYPE", {"data": {}, "formType": "BAD"}, 422),
        ("UNSUPPORTED_LANGUAGE", {"data": {}, "language": "bad"}, 422),
        (
            "REQUIRED_FIELD_MISSING",
            {
                "requestId": "test",
                "recordId": "test",
                "data": {},
                "language": "hindi",
                "formType": "TW_KFS",
                "repaymentSchedule": [],
                "number_of_installments": 0,
            },
            422,
        ),
    ],
)
def test_validation(client, code, body, status):
    """Check that invalid requests return their expected HTTP status and service code."""
    response = client.post("/generate-pdf", json=body)
    assert (response.status_code, response.json()["errorCode"]) == (status, code)
    assert not generation.generation_lock.locked()


@pytest.mark.parametrize("kind", ["kfs", "single", "joint"])
@pytest.mark.parametrize("route", ["/generate-pdf", "/generate-pdf-base64"])
@pytest.mark.parametrize("languages", [("hindi", "telugu"), ("telugu", "hindi")])
def test_conflicting_query_languages(client, kind, route, languages):
    """Reject conflicting URL choices before rendering, regardless of their order."""
    response = client.post(
        route, params=[("language", lang) for lang in languages], json=payload(kind, "hindi")
    )
    assert response.status_code == 422
    error = response.json()
    assert error["errorCode"] == "UNSUPPORTED_LANGUAGE"
    assert error["errorDetails"][0]["field"] == "language"
    assert "pdfBase64" not in error
    assert "X-PDF-SHA256" not in response.headers


@pytest.mark.parametrize("kind", ["kfs", "single"])
def test_matching_query_languages(client, kind):
    """Equivalent choices after trimming and case normalization select one edition."""
    response = client.post(
        "/generate-pdf-base64",
        params=[("language", " Hindi "), ("language", "hindi")],
        json=payload(kind, "hindi"),
    )
    assert response.status_code == 200
    assert response.json()["language"] == "hindi"


def test_english_kfs_excluded(client):
    """Verify that English is unavailable for KFS generation."""
    ready = client.get("/ready")
    assert ready.status_code == 200
    assert ready.json()["auditEnabled"] is True
    from services.template_manager import REGIONAL_LANGUAGES
    kfs = ready.json()["documentTypes"]["TW_KFS"]
    assert len(kfs["languages"]) == 10
    assert set(kfs["languages"]) == set(kfs["resources"]) == set(kfs["availability"]) == set(REGIONAL_LANGUAGES)
    for route in ("/generate-pdf", "/generate-pdf-base64"):
        response = client.post(route, params={"language": "english"}, json=payload("kfs", "hindi"))
        assert response.status_code == 422
        assert response.json()["errorCode"] == "UNSUPPORTED_LANGUAGE"


def test_protection(client):
    """Exercise request authentication and protection of internal service details."""
    assert client.get("/ready", headers={"X-API-Key": ""}).status_code == 401
    assert client.get("/ready").json()["documentTypes"]["TW_KFS"]["status"] == "READY"
    assert send(client).status_code == 200
    response = client.post("/generate-pdf", headers={"X-API-Key": "bad"})
    assert (
        response.status_code == 401
        and response.json()["errorCode"] == "AUTHENTICATION_FAILED"
    )
    response = client.post(
        "/generate-pdf", headers={"Content-Length": str(1 + MAX_REQUEST_BYTES)}
    )
    assert (
        response.status_code == 413
        and response.json()["errorCode"] == "REQUEST_TOO_LARGE"
    )
    assert client.get("/health").status_code == 200


@pytest.mark.parametrize(
    "code",
    [
        "INVALID_FINANCIAL_DATA",
        "INVALID_REPAYMENT_SCHEDULE",
        "UNMAPPED_DISCLOSURE",
        "FIELD_OVERFLOW",
    ],
)
def test_document_rejection(client, code):
    """Check error codes for invalid disclosures, repayment dates and field overflow."""
    body = payload("kfs", "hindi")
    if code == "INVALID_FINANCIAL_DATA":
        body["loanDetails"]["loanAmount"] = "NaN!"
    elif code == "INVALID_REPAYMENT_SCHEDULE":
        body["repaymentSchedule"]["installments"][0]["dueDate"] = "31/02/2027"
    elif code == "UNMAPPED_DISCLOSURE":
        body["aprCalculation"]["additionalAnnualPercentageRate"] = 123
    else:
        body["borrowerDetails"]["accountName"] = "Ravi " * 400
    response = client.post("/generate-pdf?language=hindi", json=body)
    assert response.status_code == 422 and response.json()["errorCode"] == code


@pytest.mark.parametrize("code", ["PDF_GENERATION_FAILED", "PDF_VALIDATION_FAILED"])
def test_render_failure(client, monkeypatch, code, caplog):
    """Verify safe client errors and logging for render and output validation failures."""
    # Restore the worker failure window after this deliberately failed render.
    monkeypatch.setattr(client.app.state.health, "failed_at", float("-inf"))

    def fail(*args):
        """Inject a renderer exception or a document validation failure."""
        if code == "PDF_GENERATION_FAILED":
            raise RuntimeError("private payload value")
        raise DocumentError(code, "Output failed", 500)

    monkeypatch.setattr(generation, "route_and_generate", fail)
    response = send(client)
    assert response.status_code == 500 and response.json()["errorCode"] == code
    records = [json.loads(record.message) for record in caplog.records if "generation_error" in record.message]
    assert any(record["trace_id"] == response.headers["x-trace-id"] and record["error_code"] == code and record["frames"] for record in records)
    assert "private payload value" not in caplog.text
    assert not generation.generation_lock.locked()


def test_audit_failure(client, monkeypatch):
    """Check the response when audit delivery fails."""
    def fail(event):
        """Simulate a storage error while writing the audit event."""
        raise OSError

    monkeypatch.setattr(main.app.state.sink, "write", fail)
    for endpoint in ("/generate-pdf", "/generate-pdf-base64"):
        response = send(client, endpoint)
        assert (
            response.status_code == 500
            and response.json()["errorCode"] == "AUDIT_WRITE_FAILED"
        )
        assert "pdfBase64" not in response.json()
    assert (
        client.post("/generate-pdf", json={}).json()["errorCode"] == "INVALID_REQUEST"
    )
    assert not generation.generation_lock.locked()


def test_event(client):
    """Verify the audit record associated with a generated document."""
    response = send(client, "/generate-pdf-base64")
    data = response.json()
    assert data["fileName"] == "TEST-KFS-1_KFS_Hindi.pdf"
    with sqlite3.connect(main.app.state.sink.path) as db:
        (line,) = db.execute(
            "select event from pdf_audit where trace_id=?",
            (response.headers["x-trace-id"],),
        ).fetchone()
    event = json.loads(line)
    mac = event.pop("event_hmac")
    assert signature(main.app.state.audit_secret, event) == mac
    assert event["audit_key_id"] == "v1" and event["outcome"] == "SUCCESS"
    assert all(
        len(event[key]) == 64
        for key in ("template_sha256", "mapping_sha256", "approval_sha256")
    )
    assert "Sample Road" not in line and "Ravi" not in line


@pytest.mark.parametrize(
    "fault", ["missing key", "weak key", "equal keys", "missing store", "missing auth"]
)
def test_fatal_startup(monkeypatch, tmp_path, fault, caplog):
    """Check that invalid worker configuration stops startup with a diagnostic."""
    caplog.set_level(logging.INFO)
    monkeypatch.setenv("PDF_AUDIT_ENABLED", "1")
    monkeypatch.setenv("PDF_AUDIT_BACKEND", "cloudwatch")
    monkeypatch.delenv("PDF_AUDIT_LOG_GROUP", raising=False)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("PDF_API_KEY", "a" * 32 if fault != "missing auth" else "")
    monkeypatch.setenv(
        "PDF_AUDIT_HMAC_KEY",
        {"missing key": "", "weak key": "x", "equal keys": "a" * 32}.get(
            fault, "b" * 32
        ),
    )
    monkeypatch.setenv(
        "PDF_AUDIT_DB", "" if fault == "missing store" else str(tmp_path / "audit.db")
    )
    with pytest.raises(RuntimeError), TestClient(main.FastAPI(lifespan=main.lifespan)):
        pass
    assert "CONFIG_INVALID" in caplog.text
    setting = {"missing auth": "PDF_API_KEY", "missing store": "PDF_AUDIT_LOG_GROUP"}.get(fault, "PDF_AUDIT_HMAC_KEY")
    assert setting in caplog.text
    assert "a" * 32 not in caplog.text and "b" * 32 not in caplog.text


@pytest.mark.parametrize("fault", ["missing", "mismatch", "expired"])
def test_approval(client, approved_root, monkeypatch, tmp_path, fault):
    """Exercise template approval checks against altered test resources."""
    import shutil

    monkeypatch.setenv("REQUIRE_TEMPLATE_APPROVAL", "1" if fault == "missing" else "0")
    source = TemplateManager(approved_root)
    candidate = TemplateManager(tmp_path)
    for old, new in zip(
        source.paths("TW_KFS", "hindi"), candidate.paths("TW_KFS", "hindi")
    ):
        new.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(old, new)
    approval = candidate.paths("TW_KFS", "hindi")[2]
    if fault == "missing":
        approval.unlink()
    else:
        record = json.loads(approval.read_text())
        if fault == "mismatch":
            record["mapping_sha256"] = "0" * 64
        else:
            record["expires_at"] = (
                datetime.now(UTC) + timedelta(milliseconds=300)
            ).isoformat()
        approval.write_text(json.dumps(record))
        if fault == "expired":
            candidate.resolve("TW_KFS", "hindi")
            time.sleep(0.31)
    monkeypatch.setitem(main.app.state._state, "templates", candidate)
    response = send(client)
    assert (
        response.status_code == 409
        and response.json()["errorCode"] == "MAPPING_NOT_VERIFIED"
    )
    candidate.preload()
    health = Health(candidate, main.app.state.sink, "test")
    health.refresh()
    assert (
        health.registry["TW_KFS"]["availability"]["hindi"] == "MAPPING_NOT_VERIFIED"
    )
    assert "TEMPLATE_UNAVAILABLE" in health.snapshot["reasons"]


@pytest.mark.parametrize(
    "reason",
    [
        "AUDIT_STORE_UNWRITABLE",
        "TEMPLATE_UNAVAILABLE",
        "SHUTTING_DOWN",
        "CONFIG_INVALID",
        "RECENT_RENDER_FAILURES",
    ],
)
def test_health_reasons(client, monkeypatch, caplog, reason, tmp_path):
    """Check public health reasons and their corresponding log events."""
    h = Health(main.app.state.templates, main.app.state.sink, "health-test")

    def fail():
        """Simulate an unavailable dependency during a health refresh."""
        raise OSError()

    if reason == "TEMPLATE_UNAVAILABLE":
        h.manager = TemplateManager(tmp_path)
        h.manager.preload()
    if reason == "AUDIT_STORE_UNWRITABLE":
        monkeypatch.setattr(h.sink, "probe", fail)
    if reason == "CONFIG_INVALID":
        monkeypatch.setattr(h.manager, "cached_document_types", fail)
    h.stopping = reason == "SHUTTING_DOWN"
    if reason == "RECENT_RENDER_FAILURES":
        h.failed_at = time.monotonic()
    caplog.set_level(logging.INFO)
    h.refresh()
    monkeypatch.setitem(main.app.state._state, "health", h)
    response = client.get("/health")
    assert response.status_code == 503 and reason in response.json()["reasons"]
    assert any(
        reason in json.loads(r.message)["reasons"]
        for r in caplog.records
        if '"health_state"' in r.message
    )


def test_watchdog(tmp_path):
    """Verify that the generation deadline terminates a stalled worker."""
    script = """
import main,time
from api import generation
from fastapi.testclient import TestClient
from pathlib import Path
generation.route_and_generate=lambda *args:time.sleep(15)
with TestClient(main.app) as client:
    client.post('/generate-pdf?language=hindi',content=Path('tests/fixtures/application-full.json').read_bytes())
"""
    env = {
        **os.environ,
        "APP_ENV": "development",
        "ALLOW_UNAUTHENTICATED_DEV": "1",
        "PDF_API_KEY": "",
        "GENERATION_TIMEOUT_SECONDS": "1",
        "PDF_AUDIT_DB": str(tmp_path / "log"),
    }
    res = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(main.__file__).parent,
        env=env,
        capture_output=True,
        timeout=12,
    )
    assert res.returncode == 124 and b"worker_timeout" in res.stderr


def test_invalid_bounds():
    """Check that invalid numeric settings are rejected."""
    res = subprocess.run(
        [sys.executable, "-c", "import settings"],
        cwd=Path(main.__file__).parent,
        env={**os.environ, "MAX_KFS_ROWS": "0"},
        capture_output=True,
    )
    assert (
        res.returncode
        and b"CONFIG_INVALID" in res.stderr
        and b"MAX_KFS_ROWS" in res.stderr
    )


def test_health_repeats_after_a_minute(client, monkeypatch, caplog):
    """Verify that a persistent unhealthy state is logged again after one minute."""
    from services import health

    now = [100.0]
    monkeypatch.setattr(health, "monotonic", lambda: now[0])
    monitor = Health(main.app.state.templates, main.app.state.sink, "repeat")
    monitor.stopping = True
    caplog.set_level(logging.INFO)
    monitor.refresh()
    now[0] += 59
    monitor.refresh()
    now[0] += 1
    monitor.refresh()
    assert sum('"release": "repeat"' in r.message for r in caplog.records) == 2


def test_field_diagnostic(approved_root):
    """Check that a field diagnostic identifies the affected template entry."""
    from services.template_manager import validate_mapping
    import pymupdf

    template, mapping, _ = TemplateManager(approved_root).paths("TW_KFS", "hindi")
    spec = json.loads(mapping.read_bytes())
    spec["fields"]["borrower_name"]["alignment"] = "up"
    with (
        pymupdf.open(template) as doc,
        pytest.raises(ValueError, match="fields.borrower_name.*alignment"),
    ):
        validate_mapping(spec, doc, "TW_KFS", "hindi")


def test_concurrent_sqlite_startup(tmp_path):
    """Exercise SQLite schema setup across simultaneous worker startups."""
    database = tmp_path / "workers.db"
    barrier = threading.Barrier(4)

    def boot(index):
        """Initialize a separate audit sink against the shared test database."""
        sink = DatabaseSink(path=database)
        barrier.wait(timeout=5)
        sink.initialize(90)
        sink.write({"trace_id": str(index), "timestamp": datetime.now(UTC).isoformat()})

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(boot, range(4)))
    with sqlite3.connect(database) as db:
        assert db.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert db.execute("SELECT count(*) FROM pdf_audit").fetchone() == (4,)


@pytest.mark.parametrize("mode", [None, "0"])
def test_audit_off(monkeypatch, approved_root, tmp_path, mode):
    """Verify the permitted audit-off modes skip signing and storage."""
    # A nested lifespan must not replace the module fixture’s running worker.
    monkeypatch.setattr(main.app, "state", State())
    monkeypatch.delenv("PDF_AUDIT_ENABLED", raising=False)
    if mode is not None:
        monkeypatch.setenv("PDF_AUDIT_ENABLED", mode)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("PDF_API_KEY", "test")
    monkeypatch.delenv("PDF_AUDIT_HMAC_KEY", raising=False)
    monkeypatch.delenv("PDF_AUDIT_DB", raising=False)
    path = tmp_path / "audit.sqlite"
    if mode == "0":
        monkeypatch.setenv("PDF_AUDIT_DB", str(path))
        monkeypatch.setenv("PDF_AUDIT_RETENTION_DAYS", "unused")
    monkeypatch.setattr(lifecycle, "TemplateManager", lambda: TemplateManager(approved_root))

    def unexpected(*args):
        """Fail if disabled auditing still initializes a sink or signs an event."""
        pytest.fail("Disabled audit attempted initialization or signing")

    monkeypatch.setattr(lifecycle, "configured_sink", unexpected)
    monkeypatch.setattr(generation, "signature", unexpected)
    with TestClient(main.app) as api:
        assert api.get("/health").status_code == 200
        assert api.post("/generate-pdf", json={}).status_code == 401
        api.headers.update({"X-API-Key": "test", "X-Request-Id": "sample"})
        assert api.post("/generate-pdf", json={}).status_code == 422
        assert send(api).content.startswith(b"%PDF-")
        assert send(api, "/generate-pdf-base64").json()["pdfBase64"]
    assert not path.exists()


def test_production_refuses_disabled_audit(monkeypatch):
    """Prevent production startup when auditing is explicitly disabled."""
    # A nested lifespan must not replace the module fixture’s running worker.
    monkeypatch.setattr(main.app, "state", State())
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("PDF_API_KEY", "test")
    monkeypatch.setenv("PDF_AUDIT_ENABLED", "0")
    with pytest.raises(RuntimeError), TestClient(main.app):
        pass

@pytest.mark.parametrize("endpoint", ["/generate-pdf", "/generate-pdf-base64", "/ready", "/missing"])
def test_error_trace(client, endpoint):
    """Check that error responses expose a usable request trace."""
    call = client.post if "generate" in endpoint else client.get
    attempts = [call(endpoint, headers={"X-API-Key": "", "X-Request-Id": "retry"}) for _ in range(2)]
    for response in attempts:
        assert response.status_code in (401, 404)
        assert response.json()["traceId"] == response.headers["X-Trace-Id"]
        assert len(response.json()["traceId"]) == 32
    assert attempts[0].json()["traceId"] != attempts[1].json()["traceId"]
