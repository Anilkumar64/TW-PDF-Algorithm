"""FastAPI entry point for health checks and PDF generation."""

from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from api.generation import authorized, pipeline
from api.lifecycle import lifespan
from services.health import health_log
from settings import VERSION


app = FastAPI(
    title="TCL PDF Generator",
    version=VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


# Build a JSON response and attach a trace ID to errors.
def api_response(body, status, headers=None):
    # Dependency snapshots and per-request trace IDs must stay out of HTTP caches.
    headers = {**(headers or {}), "Cache-Control": "no-store"}
    if status >= 400:
        trace = uuid4().hex
        body = {**body, "traceId": trace}
        headers["X-Trace-Id"] = trace
    return JSONResponse(body, status_code=status, headers=headers)


# Apply the response policy to framework errors while preserving their HTTP headers.
@app.exception_handler(HTTPException)
async def http_error(request, exc):
    return api_response({"detail": exc.detail}, exc.status_code, exc.headers)


# Return public worker health and signal unavailable service with HTTP 503.
@app.get("/health")
async def health():
    try:
        snapshot = app.state.health.snapshot
        return api_response(
            snapshot, status=200 if snapshot["status"] == "UP" else 503
        )
    except Exception as exc:
        health_log(VERSION, ["CONFIG_INVALID"], [type(exc).__name__])
        return api_response(
            dict(status="DOWN", reasons=["CONFIG_INVALID"]), status=503
        )


# Return the authenticated dependency snapshot, template registry and release details.
@app.get("/ready")
async def ready(request: Request):
    if not app.state.key or not authorized(request):
        return api_response({"errorCode": "AUTHENTICATION_FAILED"}, 401)
    snapshot, registry = app.state.health.readiness()
    return api_response(
        {**snapshot, "documentTypes": registry,
         "release": app.state.release, "auditEnabled": app.state.sink is not None},
        status=200 if snapshot["status"] == "UP" else 503,
    )


# Download a PDF. Agreements carry their signing areas in a separate response header.
@app.post("/generate-pdf")
def generate_pdf(request: Request):
    return pipeline(request, False)


# Return eSign JSON for agreements and the standard Base64 envelope for other documents.
@app.post("/generate-pdf-base64")
def generate_pdf_base64(request: Request):
    return pipeline(request, True)
