"""Run one document generation per worker and record its audit outcome."""

import base64
from dataclasses import asdict
from datetime import UTC, datetime
from hashlib import sha256
import hmac
import json
import os
import re
from threading import Lock, Timer
import time
import traceback
from pathlib import Path
import uuid

from anyio import from_thread
from fastapi.responses import JSONResponse, Response

from adapters.salesforce_topup import ANNEXURES, TERMS_TYPE, TOPUP_TYPE
from api.lambda_runtime import check_deadline
from api.validation import read_body, validate_request
from models.schemas import AgreementResponse, GeneratePdfBase64Response
from services.audit import signature
from services.cloudwatch_audit import CloudWatchAuditSink
from services.document_router import route_and_generate, uses_applicant_only
from services.errors import DocumentError
from services.health import log
from services.s3_audit import AlreadyCommitted, S3AuditSink
from services.timing import render_budget, timed_generation
from settings import TIMEOUT

generation_lock = Lock()


def log_failure(trace, code, exc):
    """Log the trace ID and failure location without recording request values."""
    frames = [
        {"file": Path(frame.filename).name, "line": frame.lineno, "function": frame.name}
        for frame in traceback.extract_tb(exc.__traceback__)
    ]
    log.error(json.dumps({
        "event": "generation_error", "trace_id": trace, "error_code": code,
        "error_type": type(exc).__name__, "frames": frames,
    }))


def authorized(request):
    """Compare the supplied API key in constant time when authentication is configured."""
    keys = request.headers.getlist("x-api-key")
    return not request.app.state.key or (
        len(keys) == 1 and hmac.compare_digest(request.app.state.key, keys[0].encode())
    )


def download_name(req, request_id, applicant_only):
    """Name the requested document using a validated reference and language."""
    reference = req.recordId or request_id
    if req.formType == "TW_APPLICATION_FORM":
        label = "Application_Applicant" if applicant_only else "Application_Joint"
        case_id = req.data.get("case_id")
        if isinstance(case_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", case_id):
            reference = case_id
    elif req.formType == TERMS_TYPE:
        label = "Terms_Conditions"
    elif req.formType == TOPUP_TYPE:
        label = "Top_Up_Terms_Conditions"
    else:
        label = "KFS"
    return f"{reference}_{label}_{req.language.title()}.pdf"


def pipeline(request, as_json):
    """Coordinate admission, validation, rendering, audit delivery and response encoding."""
    state = request.app.state
    # Only Mangum can populate these ASGI scope keys.
    on_lambda = "aws.event" in request.scope
    started = time.monotonic()
    trace = request.state.trace_id = uuid.uuid4().hex
    request_id = trace
    event = dict(
        trace_id=trace,
        release=state.release,
        form_type=None,
        language=None,
        template_sha256=None,
        mapping_sha256=None,
        approval_sha256=None,
        audit_key_id=state.audit_key_id,
        durations={},
        error_code=None,
    )

    journal = isinstance(state.sink, S3AuditSink)
    remote = journal or isinstance(state.sink, CloudWatchAuditSink)
    committed = False
    status, code = 500, "PDF_GENERATION_FAILED"
    if on_lambda:
        gateway = request.scope["aws.event"].get("requestContext", {})
        invocation = getattr(request.scope["aws.context"], "aws_request_id", None)
        for label, value in (
            ("invocation_id", invocation),
            ("gateway_id", gateway.get("extendedRequestId") or gateway.get("requestId")),
        ):
            if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_+=/-]{1,100}", value):
                event[label] = value

    def retry_allowed():
        context = request.scope.get("aws.context")
        return (
            context is not None
            and context.get_remaining_time_in_millis() > 3500
            and time.monotonic() - started + 3.5 < TIMEOUT
        )

    def audit(status, code=None):
        """Record the request outcome when the worker has an audit sink."""
        if state.sink is None:
            return
        # A warm Lambda can receive only POST requests, with no scheduled
        # health probe to retry a failed audit database initialization.
        if on_lambda and getattr(state.sink, "pending_initialization", None) is not None:
            state.sink.probe()
        record = dict(
            event,
            timestamp=datetime.now(UTC).isoformat(),
            http_status=status,
            outcome="STARTED" if status is None else "SUCCESS" if status == 200 else "ERROR",
            error_code=code,
            durations={
                **event["durations"],
                "totalMs": round((time.monotonic() - started) * 1000, 2),
            },
        )
        recovering = on_lambda and remote and state.sink.failed
        try:
            signed = {**record, "event_hmac": signature(state.audit_secret, record)}
            if isinstance(state.sink, CloudWatchAuditSink) and on_lambda:
                state.sink.write(signed, retry_allowed=retry_allowed)
            else:
                state.sink.write(signed)
        except AlreadyCommitted:
            raise
        except Exception:
            if on_lambda:
                state.health.invalidate()
            raise
        if recovering:
            state.health.invalidate()

    def required_write(status):
        """Withhold the document if a durable attempt or commitment cannot be confirmed."""
        try:
            audit(status)
        except AlreadyCommitted:
            raise DocumentError(
                "ISSUANCE_CONFLICT", "Issuance key already in use. Reconcile the original request.", 409
            ) from None
        except Exception as failure:
            raise DocumentError("AUDIT_WRITE_FAILED", "Audit write failed.", 500) from failure

    held = False
    timer = None
    armed = True
    timer_guard = Lock()

    def terminate():
        """Exit the worker if generation is still active when its deadline expires."""
        with timer_guard:
            if armed:
                log.critical(
                    json.dumps(
                        dict(
                            event="worker_timeout",
                            reason="generation_deadline",
                            trace_id=trace,
                        )
                    )
                )
                os._exit(124)

    headers = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Trace-Id": trace,
    }
    try:
        if not authorized(request):
            raise DocumentError("AUTHENTICATION_FAILED", "Authentication failed.", 401)
        held = generation_lock.acquire(blocking=False)
        if not held:
            raise DocumentError("SERVICE_BUSY", "Generation capacity reached.", 503)
        if on_lambda:
            check_deadline(request.scope["aws.context"], started)
        else:
            timer = Timer(TIMEOUT, terminate)
            timer.daemon = True
            timer.start()
        caller_id = request.headers.get("X-Request-Id")
        if caller_id is not None and not re.fullmatch(
            r"[a-zA-Z0-9_.-]{1,100}", caller_id
        ):
            raise DocumentError("INVALID_REQUEST", "Invalid request ID header.")
        if caller_id and state.sink is not None:
            event["request_hmac"] = signature(
                state.audit_secret, {"requestId": caller_id}
            )
        raw = from_thread.run(read_body, request)
        if state.sink is not None:
            event["payload_hmac"] = hmac.digest(state.audit_secret, raw, "sha256").hex()
        req = validate_request(raw, request)
        request_id = req.requestId or trace
        event.update(form_type=req.formType, language=req.language)
        if state.sink is not None and not caller_id:
            event["request_hmac"] = signature(
                state.audit_secret, {"requestId": request_id}
            )
        event["durations"]["requestValidationMs"] = round(
            (time.monotonic() - started) * 1000, 2
        )
        applicant_only = uses_applicant_only(req)
        if req.formType == "TW_APPLICATION_FORM":
            event["application_variant"] = "applicant_only" if applicant_only else "with_co_applicant"
        if journal:
            event["caller"] = state.sink.caller
            event["issuance_id"] = state.sink.issuance_id(request.headers)
            check_deadline(request.scope["aws.context"], started, reserve_ms=5000)
            required_write(None)

        def check_render_budget():
            check_deadline(request.scope["aws.context"], started, reserve_ms=3000 if remote else 1000)

        if on_lambda:
            check_render_budget()
        try:
            with render_budget(check_render_budget if on_lambda else None):
                manager = state.templates.current(req.formType, req.language, applicant_only)
                (pdf, count, unmapped), stages = timed_generation(
                    route_and_generate, req, manager, applicant_only
                )
        except Exception as exc:
            if not isinstance(exc, DocumentError) or (exc.status >= 500 and exc.code != "GENERATION_TIMEOUT"):
                state.health.record_render_failure()
            raise
        event.update(
            page_count=count,
            size_bytes=len(pdf),
            pdf_sha256=sha256(pdf).hexdigest(),
            unmapped_fields_count=len(unmapped or ()),
        )
        event["durations"].update(stages)
        event["template_sha256"], event["mapping_sha256"], event["approval_sha256"] = (
            manager.versions[req.formType, req.language, applicant_only]
        )
        if getattr(req, "warnings", None):
            event["kfs_warnings"] = sorted(set(req.warnings))
            headers["X-KFS-Warnings"] = ",".join(event["kfs_warnings"])
        pdf_headers = {**headers, "X-PDF-SHA256": event["pdf_sha256"],
                       "X-Template-SHA256": event["template_sha256"],
                       "X-Mapping-SHA256": event["mapping_sha256"]}
        coordinates = (
            manager.signing_areas(req.formType, req.language)
            if req.formType in ANNEXURES else None
        )
        if coordinates is not None:
            # Both agreement routes expose the same Base64-encoded JSON array.
            areas = json.dumps(
                [area.model_dump() for area in coordinates], separators=(",", ":")
            ).encode("utf-8")
            pdf_headers["X-Signature-Coordinates-Base64"] = base64.b64encode(areas).decode("ascii")
        if not as_json:
            filename = download_name(req, request_id, applicant_only)
            response = Response(
                pdf,
                media_type="application/pdf",
                headers={
                    **pdf_headers,
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )
        elif coordinates is not None:
            result = AgreementResponse(
                base64Data=base64.b64encode(pdf).decode("ascii"),
                coordinates=coordinates,
            )
            response = JSONResponse(result.model_dump(mode="json"), headers=pdf_headers)
        else:
            result = GeneratePdfBase64Response(
                requestId=request_id,
                language=req.language,
                fileName=download_name(req, request_id, applicant_only),
                pageCount=count,
                processingMs=int((time.monotonic() - started) * 1000),
                sizeBytes=len(pdf),
                unmappedFields=unmapped,
                pdfBase64=base64.b64encode(pdf).decode("ascii"),
            )
            response = JSONResponse(result.model_dump(), headers=pdf_headers)
        if on_lambda:
            check_deadline(request.scope["aws.context"], started, reserve_ms=3000 if remote else 1000)
        required_write(200)
        committed = state.sink is not None
        if on_lambda:
            check_deadline(request.scope["aws.context"], started)
        status, code = 200, None
        return response
    except Exception as exc:
        if isinstance(exc, DocumentError):
            if exc.status >= 500 and exc.code != "SERVICE_BUSY":
                log_failure(trace, exc.code, exc.__cause__ or exc.__context__ or exc)
        else:
            log_failure(trace, "PDF_GENERATION_FAILED", exc)
            exc = DocumentError(
                "PDF_GENERATION_FAILED", "Document generation failed.", 500
            )
        status, code = exc.status, exc.code
        try:
            # An acknowledgement can be lost after storage commits. Never replace
            # a possible success with a contradictory terminal event for this trace.
            if not committed and code != "AUDIT_WRITE_FAILED":
                # A retention check plus a storage write can take several seconds.
                # Leave this trace unresolved for reconciliation on a hard deadline.
                if on_lambda and remote and request.scope["aws.context"] is not None and (
                    request.scope["aws.context"].get_remaining_time_in_millis() <= (5000 if journal else 3000)
                ):
                    raise TimeoutError("No time left for a durable error record")
                audit(status, code)
        except Exception as failure:
            log.error(
                json.dumps(
                    dict(
                        event="audit_write_failed",
                        trace_id=trace,
                        error=type(failure).__name__,
                    )
                )
            )
        if exc.code == "SERVICE_BUSY":
            headers["Retry-After"] = "1"
        return JSONResponse(
            dict(
                status="ERROR",
                traceId=trace,
                requestId=getattr(request.state, "correlation", request_id),
                errorCode=exc.code,
                message=str(exc),
                **({"errors": exc.errors, "errorDetails": [asdict(detail) for detail in exc.details]} if exc.status == 422 else {}),
            ),
            status_code=exc.status,
            headers=headers,
        )
    finally:
        with timer_guard:
            armed = False
            if timer:
                timer.cancel()
        if held:
            generation_lock.release()
        if on_lambda:
            log.info(json.dumps({
                "event": "pdf_request_completed",
                **{key: event.get(key) for key in (
                    "trace_id", "release", "invocation_id", "gateway_id", "form_type", "language"
                )},
                "http_status": status,
                "error_code": code,
                "commit_confirmed": committed,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
            }))
