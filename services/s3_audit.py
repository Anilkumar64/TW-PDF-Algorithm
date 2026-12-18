"""Optional Lambda audit journal with one conditional commitment per business request."""

from base64 import b64encode
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import os
import re
from time import monotonic
from uuid import UUID

from services.audit import canonical
from services.errors import DocumentError
from settings import ConfigurationError, positive


class AlreadyCommitted(Exception):
    """An existing issuance or a concurrent writer prevents releasing another PDF."""


def _client(region):
    """Use the execution role and a bounded AWS SDK call, without application credentials."""
    from botocore.config import Config
    from botocore.session import get_session

    return get_session().create_client(
        "s3",
        region_name=region,
        config=Config(
            connect_timeout=0.5,
            read_timeout=1.5,
            retries={"total_max_attempts": 1},
            ignore_configured_endpoint_urls=True,
        ),
    )


def _setting(name, pattern):
    """Reject malformed storage settings without including their values in logs."""
    value = os.environ.get(name, "")
    if not re.fullmatch(pattern, value):
        raise ConfigurationError(f"Missing or invalid {name}.")
    return value


class S3AuditSink:
    """Keep signed attempts and errors by trace, and successful commitments by issuance ID."""

    def __init__(self):
        """Validate one explicitly provisioned caller, bucket, retention period and KMS key."""
        self.caller = _setting("PDF_AUDIT_CALLER", r"[A-Za-z0-9_-]{1,64}")
        self.bucket = _setting("PDF_AUDIT_BUCKET", r"[a-z0-9][a-z0-9-]{1,61}[a-z0-9]")
        self.owner = _setting("PDF_AUDIT_BUCKET_OWNER", r"[0-9]{12}")
        region = _setting("AWS_REGION", r"[a-z0-9-]+")
        self.kms = _setting(
            "PDF_AUDIT_KMS_KEY_ARN",
            rf"arn:aws:kms:{region}:{self.owner}:key/[A-Za-z0-9-]+",
        )
        self.days = positive("PDF_AUDIT_RETENTION_DAYS", "", maximum=36500)
        self.client = _client(region)
        self.failed = False
        self.retention_checked = float("-inf")

    def issuance_id(self, headers):
        """Scope the opaque retry token independently of audit signing-key rotation."""
        values = headers.getlist("idempotency-key")
        try:
            key = UUID(values[0])
            if len(values) != 1 or str(key) != values[0].lower() or key.version != 4:
                raise ValueError
        except (IndexError, ValueError):
            raise DocumentError(
                "INVALID_REQUEST", "Supply one UUID v4 Idempotency-Key header."
            ) from None
        return sha256(f"{self.caller}/{key}".encode()).hexdigest()

    def probe(self):
        """Verify retention without writing probe objects. A failed write needs a successful write."""
        self._validate_retention()
        if self.failed:
            raise OSError("Last journal write failed.")

    def _validate_retention(self):
        """Check the provisioned policy on probes and before the first write after idle."""
        self.retention_checked = float("-inf")
        response = self.client.get_object_lock_configuration(
            Bucket=self.bucket, ExpectedBucketOwner=self.owner
        )
        config = response["ObjectLockConfiguration"]
        retention = config.get("Rule", {}).get("DefaultRetention", {})
        if (
            config.get("ObjectLockEnabled") != "Enabled"
            or retention.get("Mode") != "COMPLIANCE"
            or retention.get("Days") != self.days
        ):
            raise OSError("Unexpected audit retention policy.")
        self.retention_checked = monotonic()

    def write(self, event):
        """Require a versioned, checksum-confirmed, KMS-encrypted write before success."""
        committed = event["outcome"] == "SUCCESS"
        if committed:
            suffix = "issued/" + event["issuance_id"]
        else:
            suffix = (
                "attempts/" if event["outcome"] == "STARTED" else "errors/"
            ) + event["trace_id"]
        data = canonical(event).encode()
        digest = b64encode(sha256(data).digest()).decode("ascii")
        try:
            if monotonic() - self.retention_checked >= 60:
                self._validate_retention()
            result = self.client.put_object(
                Bucket=self.bucket,
                ExpectedBucketOwner=self.owner,
                Key=f"tw-pdf/{self.caller}/{suffix}.json",
                Body=data,
                ContentType="application/json",
                ChecksumAlgorithm="SHA256",
                ChecksumSHA256=digest,
                IfNoneMatch="*",
                ServerSideEncryption="aws:kms",
                SSEKMSKeyId=self.kms,
                ObjectLockMode="COMPLIANCE",
                ObjectLockRetainUntilDate=datetime.now(UTC) + timedelta(days=self.days),
            )
            if (
                result.get("ResponseMetadata", {}).get("HTTPStatusCode") != 200
                or not result.get("VersionId")
                or result["VersionId"] == "null"
                or result.get("ChecksumSHA256") != digest
                or result.get("ServerSideEncryption") != "aws:kms"
                or result.get("SSEKMSKeyId") != self.kms
            ):
                raise OSError("Unconfirmed audit write.")
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if committed and code in {
                "PreconditionFailed",
                "ConditionalRequestConflict",
            }:
                raise AlreadyCommitted from None
            self.failed = True
            raise
        self.failed = False
