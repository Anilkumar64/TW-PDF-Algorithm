"""Synthetic release checks. No external credentials, remote services or borrower data."""

import asyncio
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock

import pymupdf as fitz
import pytest

import lambda_handler
from adapters.salesforce_application import acceptance_date
from adapters.salesforce_kfs import to_date, co_borrower_disclosures
from adapters.salesforce_payload import normalize
from api.generation import authorized
from services import application_script, audit
from services.errors import DocumentError
from services.health_listener import Listener
from services.kfs_filler import _normalize
from services.pdf_filler import display


@pytest.mark.parametrize("elapsed, expected", [(4.99, 0), (5, 1), (60, 1)])
def test_warm_refresh(monkeypatch, elapsed, expected):
    """Check the refresh threshold for repeated warm Lambda invocations."""
    health = SimpleNamespace(last_refresh=10, interval=5, refresh=Mock())
    monkeypatch.setattr(
        lambda_handler, "app", SimpleNamespace(state=SimpleNamespace(health=health))
    )
    monkeypatch.setattr(lambda_handler, "monotonic", lambda: 10 + elapsed)
    adapter = Mock(return_value="reply")
    monkeypatch.setattr(lambda_handler, "_adapter", lambda: adapter)
    assert lambda_handler.handler("event", None) == "reply"
    adapter.assert_called_once_with("event", None)
    assert health.refresh.call_count == expected


@pytest.mark.parametrize(
    "header,allowed", [("", False), ("different", False), ("fixture", True)]
)
def test_key_boundary(header, allowed):
    """Verify API key comparison across missing, malformed and valid headers."""
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(key=b"fixture")),
        headers={"x-api-key": header},
    )
    assert authorized(request) is allowed


@pytest.mark.parametrize(
    "extra", [{"data": {}}, {"requestMetadata": {}}, {"formType": "TW_KFS"}]
)
def test_ambiguous_envelopes(extra):
    """Reject mixed Salesforce and flat request envelopes."""
    with pytest.raises(DocumentError, match="Ambiguous"):
        normalize({"metadata": {}, **extra}, "hindi", "test")


@pytest.mark.parametrize("language", [False, None, "tamil"])
def test_language_conflict(language):
    """Reject missing, invalid or conflicting language selections."""
    body = {
        "metadata": {
            "documentType": "TWO_WHEELER_LOAN_KFS",
            "PreferredLanguage": language,
        }
    }
    with pytest.raises(DocumentError) as failure:
        normalize(body, "hindi" if language is not None else None, "test")
    assert failure.value.code == "UNSUPPORTED_LANGUAGE"


def test_identity_and_shape():
    """Preserve non-Salesforce inputs for model validation and reject unknown document types."""
    for obj in ([], None, {"formType": "TW_KFS"}):
        assert normalize(obj, None, "test") is obj
    with pytest.raises(DocumentError) as failure:
        normalize({"metadata": {"documentType": "unknown"}}, "hindi", "test")
    assert failure.value.code == "UNSUPPORTED_DOCUMENT_TYPE"


def test_calendar_preservation():
    """Verify timestamp offsets preserve calendar dates and acceptance controls signature dates."""
    for value in ["29/2/2028", "29-02-2028", "2028-02-29", "2028-02-29T23:59:59-04:00"]:
        assert to_date(value) == "29/02/2028"
    for value in [None, "2026-02-29", "pending"]:
        assert to_date(value) == value
    assert acceptance_date({"accepted": False, "acceptedDateTime": "pending"}) is None
    assert acceptance_date({"accepted": True}) is None
    with pytest.raises(DocumentError):
        acceptance_date({"accepted": True, "acceptedDateTime": "pending"})


@pytest.mark.parametrize(
    "value",
    [42, {"applicantId": "fixture"}, [{"applicantName": "A"}, {"applicantName": "B"}]],
)
def test_party_rejection(value):
    """Reject invalid co-borrower data before mapping it to a KFS field."""
    with pytest.raises(DocumentError):
        co_borrower_disclosures({"coApplicants": value}, "hindi")


def test_overlay_display():
    """Check how overlay values handle whitespace, decimal precision and missing data."""
    assert [_normalize(v) for v in [None, " ", 5.0, False, True]] == [
        "NA",
        "NA",
        "5",
        "No",
        "Yes",
    ]
    assert display(Decimal("-1.50")) == "-1.50"
    assert display(Decimal("0.00")) == "0"
    assert display(" a ") == "a"


def test_regional_ink():
    """Verify script grouping, unsupported glyph rejection and searchable text within a fitted
    cell.
    """
    text = "क\u200dष"
    parts = application_script.runs(text, "name")
    assert parts == [("Devanagari", text)]
    with pytest.raises(DocumentError):
        application_script.runs("\uffff", "name")
    with fitz.open() as doc:
        page = doc.new_page()
        assert not application_script.draw_value(
            page, parts, text, fitz.Rect(0, 0, 1, 1), None, 10, 0
        )
        assert not page.get_contents()
        assert application_script.draw_value(
            page, parts, text, fitz.Rect(5, 5, 90, 30), None, 10, 1
        )
        assert text.encode("utf-16-be").hex().encode() in page.read_contents()


@pytest.mark.parametrize("days", ["0", "-1", "never", "36501"])
def test_retention_bounds(monkeypatch, days):
    """Reject invalid retention settings before initializing audit storage."""
    monkeypatch.setenv("PDF_AUDIT_RETENTION_DAYS", days)
    with pytest.raises(audit.ConfigurationError):
        audit.configured_sink(True)


def test_audit_recovery(monkeypatch, tmp_path):
    """Exercise database recovery after audit initialization fails."""
    for key in ("PDF_AUDIT_DB", "PDF_AUDIT_DB_URL", "PDF_AUDIT_RETENTION_DAYS"):
        monkeypatch.delenv(key, raising=False)
    with pytest.raises(audit.ConfigurationError):
        audit.configured_sink(True)
    assert isinstance(audit.configured_sink(False), audit.DevelopmentLogSink)
    monkeypatch.setenv("PDF_AUDIT_DB", str(tmp_path / "fixture.db"))
    initialize = Mock(side_effect=[OSError, None])
    monkeypatch.setattr(audit.DatabaseSink, "initialize", initialize)
    sink = audit.configured_sink(True)
    assert sink.pending_initialization == 90
    sink.url = "synthetic"
    sink._pg_probe = Mock()
    sink.probe()
    sink._pg_probe.assert_called_once_with(False)
    assert sink.pending_initialization is None and initialize.call_count == 2


@pytest.mark.parametrize("mode", ["connect", "deadline", "read", "write", "query"])
def test_probe_cleanup(monkeypatch, mode):
    """Check cleanup after a database probe cannot complete normally."""
    pq = audit.pq
    conn = Mock(socket=1)
    conn.connect_poll.return_value = {
        "connect": pq.PollingStatus.FAILED,
        "query": pq.PollingStatus.OK,
        "write": pq.PollingStatus.WRITING,
    }.get(mode, pq.PollingStatus.READING)
    conn.flush.return_value = conn.is_busy.return_value = False
    conn.get_result.return_value = SimpleNamespace(status=pq.ExecStatus.FATAL_ERROR)
    monkeypatch.setattr(pq, "PGconn", SimpleNamespace(connect_start=lambda url: conn))
    monkeypatch.setattr(audit.select, "select", lambda *args: ([], [], []))
    if mode == "deadline":
        monkeypatch.setattr(audit, "monotonic", iter([0, 100]).__next__)
    with pytest.raises(OSError):
        audit.DatabaseSink(url="synthetic")._pg_probe(True)
    conn.finish.assert_called_once()


def test_listener_replacement(tmp_path):
    """Require a fresh worker heartbeat and keep private readiness off the public listener."""
    listener = Listener(tmp_path, 1, 1)
    listener.children = tmp_path / "children"
    listener.children.write_text("123")
    listener.poll()
    assert listener.status == 503
    (tmp_path / "123").write_text("[0, []]")
    listener.poll()
    assert listener.status == 503
    messages = []

    async def send(message):
        """Capture the listener's ASGI response for trace checks."""
        messages.append(message)

    asyncio.run(
        listener({"type": "http", "method": "GET", "path": "/ready"}, None, send)
    )
    assert messages[0]["status"] == 404
    trace = dict(messages[0]["headers"])[b"x-trace-id"].decode()
    assert trace and json.loads(messages[1]["body"]) == {"traceId": trace}
