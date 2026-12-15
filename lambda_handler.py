"""AWS Lambda entry point for API Gateway HTTP API proxy events."""

from functools import cache
from time import monotonic

from mangum import Mangum

from api.lifecycle import initialize_worker
from main import app


@cache
def _adapter():
    """Initialize the worker once per Lambda environment and cache its ASGI adapter."""
    initialize_worker(app)
    # The standalone server owns its background health task and signal handlers.
    # Lambda can freeze between requests, so refresh on invocation instead.
    return Mangum(app, lifespan="off")


def handler(event, context):
    """Refresh stale health data before forwarding the API Gateway event to FastAPI."""
    adapter = _adapter()
    health = app.state.health
    if monotonic() - health.last_refresh >= health.interval:
        health.refresh()
    return adapter(event, context)
