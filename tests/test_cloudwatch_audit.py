"""Offline checks of the locked CloudWatch Logs protocol and signed event delivery."""

from datetime import datetime
from contextlib import closing
from unittest.mock import Mock

from botocore.session import get_session
from botocore.stub import Stubber
import pytest

from services.audit import canonical, signature
from services.cloudwatch_audit import CloudWatchAuditSink
from settings import ConfigurationError

GROUP = "/tw-pdf/test"
OK = {"ResponseMetadata": {"HTTPStatusCode": 200}}
EVENT = {"timestamp": "2026-12-17T00:00:00.123456+00:00", "trace_id": "fixture"}
SIGNED = {**EVENT, "event_hmac": signature(b"test", EVENT)}


@pytest.fixture
def cloud(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "ap-south-1")
    monkeypatch.setenv("PDF_AUDIT_LOG_GROUP", GROUP)
    monkeypatch.delenv("PDF_AUDIT_LOG_STREAM", raising=False)
    client = Mock()
    client.describe_log_streams.return_value = {
        **OK,
        "logStreams": [{"logStreamName": "issuance"}],
    }
    monkeypatch.setattr("services.cloudwatch_audit._client", lambda region: client)
    return client


@pytest.mark.parametrize(
    "name,value",
    [
        ("PDF_AUDIT_LOG_GROUP", ""),
        ("PDF_AUDIT_LOG_GROUP", "a" * 513),
        ("PDF_AUDIT_LOG_STREAM", "*bad"),
        ("PDF_AUDIT_LOG_STREAM", ""),
        ("AWS_REGION", "invalid."),
    ],
)
def test_bad_destination(cloud, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ConfigurationError, match=name):
        CloudWatchAuditSink()


def test_cloudwatch_model_and_signature(cloud):
    """Serialize exactly one event and check parameters with the real SDK model."""
    sink = CloudWatchAuditSink()
    with (
        closing(
            get_session().create_client(
                "logs",
                region_name="ap-south-1",
                aws_access_key_id="test",
                aws_secret_access_key="fixture",
            )
        ) as client,
        Stubber(client) as stub,
    ):
        sink.client = client
        stub.add_response(
            "describe_log_streams",
            cloud.describe_log_streams.return_value,
            {"logGroupName": GROUP, "logStreamNamePrefix": "issuance", "limit": 1},
        )
        ms = int(datetime.fromisoformat(EVENT["timestamp"]).timestamp() * 1000)
        stub.add_response(
            "put_log_events",
            OK,
            {
                "logGroupName": GROUP,
                "logStreamName": "issuance",
                "logEvents": [{"timestamp": ms, "message": canonical(SIGNED)}],
            },
        )
        sink.probe()
        sink.write(SIGNED)
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(
    "response",
    [
        {},
        {"ResponseMetadata": {"HTTPStatusCode": 503}},
        {**OK, "rejectedLogEventsInfo": {"tooNewLogEventStartIndex": 0}},
        {**OK, "rejectedLogEventsInfo": {"expiredLogEventEndIndex": 0}},
        {**OK, "rejectedEntityInfo": {"errorType": "InvalidTypeValue"}},
        TimeoutError("synthetic timeout"),
    ],
)
def test_unconfirmed_until_next_accepted_write(cloud, response):
    sink = CloudWatchAuditSink()
    cloud.put_log_events.side_effect = [response, OK]
    with pytest.raises(OSError):
        sink.write(SIGNED)
    with pytest.raises(OSError):
        sink.probe()
    assert cloud.put_log_events.call_count == 1
    sink.write(SIGNED)
    sink.probe()
    assert not sink.failed


def test_prefix_match_is_insufficient(cloud):
    cloud.describe_log_streams.return_value = {
        **OK,
        "logStreams": [{"logStreamName": "issuance-dev"}],
    }
    with pytest.raises(OSError):
        CloudWatchAuditSink().probe()


def test_unsigned_event_rejected(cloud):
    with pytest.raises(ValueError):
        CloudWatchAuditSink().write(EVENT)
    cloud.put_log_events.assert_not_called()
