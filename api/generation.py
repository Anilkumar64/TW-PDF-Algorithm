"""Run one document generation per worker and record its audit outcome."""

import base64
from dataclasses import asdict
from datetime import UTC, datetime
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

from adapters.salesforce_topup import TOPUP_TYPE, TERMS_TYPE
from api.validation import read_body, validate_request
from models.schemas import GeneratePdfBase64Response
from services.audit import signature
from services.document_router import route_and_generate, uses_applicant_only
from services.errors import DocumentError
from services.health import log
from services.timing import timed_generation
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
    return not request.app.state.key or hmac.compare_digest(
        request.app.state.key, request.headers.get("x-api-key", "").encode()
    )


def pipeline(request, as_json):
    """Coordinate admission, validation, rendering, audit delivery and response encoding."""
    state = request.app.state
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

    def audit(status, code=None):
        """Record the request outcome when the worker has an audit sink."""
        if state.sink is None:
            return
        event.update(
            timestamp=datetime.now(UTC).isoformat(),
            http_status=status,
            outcome="SUCCESS" if status == 200 else "ERROR",
            error_code=code,
        )
        event["durations"]["totalMs"] = round((time.monotonic() - started) * 1000, 2)
        state.sink.write({**event, "event_hmac": signature(state.audit_secret, event)})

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
        req = validate_request(from_thread.run(read_body, request), request)
        request_id = req.requestId or trace
        event.update(form_type=req.formType, language=req.language)
        if state.sink is not None and not caller_id:
            event["request_hmac"] = signature(
                state.audit_secret, {"requestId": request_id}
            )
        event["durations"]["requestValidationMs"] = round(
            (time.monotonic() - started) * 1000, 2
        )
        try:
            applicant_only = uses_applicant_only(req)
            manager = state.templates.current(req.formType, req.language, applicant_only)
            (pdf, count, unmapped), stages = timed_generation(
                route_and_generate, req, manager, applicant_only
            )
        except Exception as exc:
            if not isinstance(exc, DocumentError) or exc.status >= 500:
                state.health.record_render_failure()
            raise
        event.update(
            page_count=count,
            size_bytes=len(pdf),
            unmapped_fields_count=len(unmapped or ()),
        )
        event["durations"].update(stages)
        event["template_sha256"], event["mapping_sha256"], event["approval_sha256"] = (
            manager.versions[req.formType, req.language, applicant_only]
        )
        pdf_headers = {**headers, "X-Template-SHA256": event["template_sha256"],
                       "X-Mapping-SHA256": event["mapping_sha256"]}
        reference = req.recordId or request_id
        document_label = {TOPUP_TYPE: "Top_Up_TC", TERMS_TYPE: "Terms_Conditions"}.get(req.formType, "KFS")
        if req.formType == "TW_APPLICATION_FORM":
            event["application_variant"] = "applicant_only" if applicant_only else "with_co_applicant"
            document_label = "Application_Applicant" if applicant_only else "Application_Joint"
            case_id = req.data.get("case_id")
            if isinstance(case_id, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}", case_id):
                reference = case_id
        filename = f"{reference}_{document_label}_{req.language.title()}.pdf"
        if as_json:
            result = GeneratePdfBase64Response(
                requestId=request_id,
                language=req.language,
                fileName=filename,
                pageCount=count,
                processingMs=int((time.monotonic() - started) * 1000),
                sizeBytes=len(pdf),
                unmappedFields=unmapped,
                pdfBase64=base64.b64encode(pdf).decode("ascii"),
            )
            response = JSONResponse(result.model_dump(), headers=pdf_headers)
        else:
            response = Response(
                pdf,
                media_type="application/pdf",
                headers={
                    **pdf_headers,
                    "Content-Disposition": f'attachment; filename="{filename}"',
                },
            )
        try:
            audit(200)
        except Exception as failure:
            raise DocumentError(
                "AUDIT_WRITE_FAILED", "Audit write failed.", 500
            ) from failure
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
        try:
            audit(exc.status, exc.code)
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
