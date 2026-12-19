"""Deliver one signed issuance record per generation attempt to CloudWatch Logs."""

from datetime import datetime
import os
import re
from time import sleep

from services.audit import canonical
from settings import ConfigurationError


def _client(region):
    """Use the execution role, AWS endpoints and one bounded attempt per request."""
    from botocore.config import Config
    from botocore.session import get_session

    return get_session().create_client(
        "logs",
        region_name=region,
        config=Config(
            connect_timeout=0.5,
            read_timeout=1.5,
            retries={"total_max_attempts": 1},
            ignore_configured_endpoint_urls=True,
        ),
    )


class CloudWatchAuditSink:
    """Require acknowledgement from an operator-provisioned group and stream."""

    def __init__(self):
        self.group = os.getenv("PDF_AUDIT_LOG_GROUP", "")
        self.stream = os.getenv("PDF_AUDIT_LOG_STREAM", "issuance")
        region = os.getenv("AWS_REGION") or os.getenv("AWS_DEFAULT_REGION", "")
        if not re.fullmatch(r"[A-Za-z0-9_./#-]{1,512}", self.group):
            raise ConfigurationError("Missing or invalid PDF_AUDIT_LOG_GROUP.")
        if not re.fullmatch(r"[A-Za-z0-9_./#-]{1,512}", self.stream):
            raise ConfigurationError("Missing or invalid PDF_AUDIT_LOG_STREAM.")
        if not re.fullmatch(r"[a-z]{2}(?:-[a-z0-9]+)+-[0-9]+", region):
            raise ConfigurationError("Missing or invalid AWS_REGION for CloudWatch.")
        self.client = _client(region)
        self.failed = False

    def probe(self):
        """Check the exact stream. A read cannot clear a failed delivery."""
        result = self.client.describe_log_streams(
            logGroupName=self.group, logStreamNamePrefix=self.stream, limit=1
        )
        if (
            self.failed
            or result.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
            or not any(
                s.get("logStreamName") == self.stream for s in result["logStreams"]
            )
        ):
            raise OSError("CloudWatch audit stream unavailable.")

    def write(self, event, *, retry_allowed=None):
        """Submit canonical signed JSON and withhold the PDF on uncertain delivery."""
        try:
            instant = datetime.fromisoformat(event["timestamp"])
            if instant.tzinfo is None or not event.get("event_hmac"):
                raise ValueError("Invalid signed event.")
            from botocore.exceptions import ClientError, ConnectTimeoutError, EndpointConnectionError

            params = dict(
                logGroupName=self.group,
                logStreamName=self.stream,
                logEvents=[{"timestamp": int(instant.timestamp() * 1000), "message": canonical(event)}],
            )
            try:
                result = self.client.put_log_events(**params)
            except (ClientError, ConnectTimeoutError, EndpointConnectionError) as exc:
                # No retry on ambiguous delivery, access denials or partial acceptance.
                if isinstance(exc, ClientError) and exc.response.get("Error", {}).get("Code") not in {
                    "Throttling", "ThrottlingException", "TooManyRequestsException"
                }:
                    raise
                if retry_allowed is None or not retry_allowed():
                    raise
                sleep(0.1)
                if not retry_allowed():
                    raise
                result = self.client.put_log_events(**params)
            # HTTP 200 can still reject event zero. An ambiguous acknowledgement
            # must never cause a second, contradictory record for the same trace.
            if (
                result.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
                or result.get("rejectedLogEventsInfo")
                or result.get("rejectedEntityInfo")
            ):
                raise OSError("Unconfirmed CloudWatch audit write.")
        except Exception:
            self.failed = True
            raise
        self.failed = False
