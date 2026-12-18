"""Local RIE only. Mount as /opt/sitecustomize.py inside a disconnected worker."""

from datetime import datetime
import json
import os
from pathlib import Path
from types import SimpleNamespace

from botocore.awsrequest import AWSResponse
from botocore.httpsession import URLLib3Session


def send(self, request):
    """Intercept signed SDK requests at the HTTP boundary without contacting AWS."""
    if not request.url.startswith("https://logs.ap-south-1.amazonaws.com/"):
        raise RuntimeError("Unexpected destination")
    if b"/logs/aws4_request" not in request.headers.get("Authorization", b""):
        raise RuntimeError("Missing Logs SigV4 scope")
    op = request.headers["X-Amz-Target"].decode().split(".")[-1]
    payload = json.loads(request.body)
    if payload.pop("logGroupName") != "/tw-pdf/sandbox/audit":
        raise RuntimeError("Wrong log group")
    flag = Path("/tmp/fault")
    fault = flag.read_text() if flag.exists() else ""
    status = 200
    if op == "DescribeLogStreams" and payload == {
        "logStreamNamePrefix": "issuance",
        "limit": 1,
    }:
        result = {"logStreams": [{"logStreamName": "issuance"}]}
    elif op == "PutLogEvents" and payload.get("logStreamName") == "issuance":
        (item,) = payload["logEvents"]
        message = json.loads(item["message"])
        ms = int(datetime.fromisoformat(message["timestamp"]).timestamp() * 1000)
        if item["timestamp"] != ms or not message["event_hmac"]:
            raise RuntimeError("Incorrect event envelope")
        with Path("/tmp/attempts").open("a") as f:
            print(message["trace_id"], file=f)
        if fault == "denied":
            status = 400
            result = {"__type": "AccessDeniedException", "message": "synthetic-denial"}
        elif fault == "rejected":
            result = {"rejectedLogEventsInfo": {"tooNewLogEventStartIndex": 0}}
        elif fault == "timeout":
            from botocore.exceptions import ReadTimeoutError

            raise ReadTimeoutError(endpoint_url=request.url)
        elif not fault:
            with Path("/tmp/accepted").open("a") as f:
                print(item["message"], file=f)
            result = {"nextSequenceToken": "fixture"}
        else:
            raise RuntimeError("Unknown simulation")
    else:
        raise RuntimeError("Unexpected Logs request")
    data = json.dumps(result).encode()
    return AWSResponse(
        request.url,
        status,
        {"content-type": "application/x-amz-json-1.1"},
        SimpleNamespace(stream=lambda: iter([data])),
    )


if __name__ == "sitecustomize" and os.getenv("AWS_ACCESS_KEY_ID") == "LOCALFIXTURE":
    URLLib3Session.send = send
