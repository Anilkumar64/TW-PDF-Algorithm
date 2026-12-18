"""Lightweight entry point for API Gateway REST and HTTP proxy integrations."""

from functools import cache
import json
import logging
from uuid import uuid4


@cache
def _adapter():
    """Load PDF libraries only after admission, then reuse the worker between requests."""
    from mangum import Mangum

    from api.lifecycle import initialize_worker
    from main import app

    async def gateway_app(scope, receive, send):
        """Remove a named stage only when Gateway included it in the request path."""
        stage = scope["aws.event"]["requestContext"].get("stage")
        if stage and stage != "$default" and scope["path"].startswith(f"/{stage}/"):
            scope["path"] = scope["path"][len(stage) + 1 :]
        await app(scope, receive, send)

    initialize_worker(app, lambda_mode=True)
    return Mangum(gateway_app, lifespan="off")


def _out_of_time(context):
    """Reject before reading the payload, importing PDF code or starting an audit write."""
    trace = uuid4().hex
    code = "GENERATION_TIMEOUT"
    invocation = getattr(context, "aws_request_id", None)
    logging.getLogger(__name__).warning(json.dumps({
        "event": "lambda_admission_timeout",
        "trace_id": trace,
        "invocation_id": invocation if isinstance(invocation, str) else None,
        "http_status": 504,
        "error_code": code,
        "commit_confirmed": False,
    }))
    return {
        "statusCode": 504,
        "headers": {
            "content-type": "application/json",
            "cache-control": "no-store",
            "x-content-type-options": "nosniff",
            "x-trace-id": trace,
        },
        "body": json.dumps({
            "status": "ERROR", "requestId": trace, "traceId": trace,
            "errorCode": code, "message": "Insufficient time to start PDF service.",
        }),
        "isBase64Encoded": False,
    }


def handler(event, context):
    """Reserve cold initialization time and avoid starting work near the hard deadline."""
    if context is not None:
        reserve_ms = 1000 if _adapter.cache_info().currsize else 3000
        if context.get_remaining_time_in_millis() <= reserve_ms:
            return _out_of_time(context)
    return _adapter()(event, context)
