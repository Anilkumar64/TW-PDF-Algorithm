"""Initialize worker resources and monitor readiness until shutdown."""

import asyncio
from contextlib import asynccontextmanager
import hmac
import math
import os
import re
import signal
import threading

from api.lambda_runtime import LambdaHealth
from services.audit import configured_sink
from services.cloudwatch_audit import CloudWatchAuditSink
from services.s3_audit import S3AuditSink
from services.health import Health, health_log
from services.template_manager import TemplateManager
from settings import VERSION, ConfigurationError


def initialize_worker(app, *, lambda_mode=False):
    """Load shared settings, audit storage and templates for one execution environment."""
    state = app.state
    state.release = (
        os.getenv("PDF_SERVICE_RELEASE") or os.getenv("RENDER_GIT_COMMIT") or VERSION
    )
    try:
        env = os.getenv("APP_ENV", "production")
        key = os.getenv("PDF_API_KEY", "")
        if env not in ("development", "production"):
            raise ConfigurationError("APP_ENV must be development or production.")
        if (
            not key
            and not (
                env == "development" and os.getenv("ALLOW_UNAUTHENTICATED_DEV") == "1"
            )
        ):
            raise ConfigurationError("PDF_API_KEY is required when authentication is enabled.")
        if key and (not key.isascii() or not key.isprintable() or key.strip() != key):
            raise ConfigurationError("PDF_API_KEY must be printable ASCII with no surrounding whitespace.")
        state.key = key.encode()
        production_lambda = lambda_mode and env == "production"
        if production_lambda and len(state.key) < 32:
            raise ConfigurationError("Production Lambda needs a PDF_API_KEY of at least 32 bytes.")
        audit_mode = os.getenv("PDF_AUDIT_ENABLED", "1" if env == "production" else "0")
        if audit_mode not in {"0", "1"} or (env == "production" and audit_mode != "1"):
            raise ConfigurationError("PDF_AUDIT_ENABLED must be 0 or 1 and must be 1 in production.")
        state.sink = state.audit_key_id = state.audit_secret = None
        if audit_mode == "1":
            secret = os.getenv("PDF_AUDIT_HMAC_KEY", "").encode()
            if env == "production" and (
                len(secret) < 32 or hmac.compare_digest(secret, state.key)
            ):
                raise ConfigurationError("PDF_AUDIT_HMAC_KEY must contain at least 32 bytes and differ from PDF_API_KEY.")
            state.audit_secret = secret or os.urandom(32)
            state.audit_key_id = os.getenv("PDF_AUDIT_KEY_ID", "v1")
            if not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", state.audit_key_id):
                raise ConfigurationError("PDF_AUDIT_KEY_ID must contain 1 to 64 letters, digits, dots, hyphens or underscores.")
            default = "cloudwatch" if env == "production" else "local"
            backend = os.getenv("PDF_AUDIT_BACKEND", default)
            if backend in {"cloudwatch", "s3"}:
                if os.getenv("PDF_AUDIT_DB"):
                    raise ConfigurationError("Remove PDF_AUDIT_DB when using remote auditing.")
                if len(secret) < 32 or hmac.compare_digest(secret, state.key):
                    raise ConfigurationError("Remote auditing requires an independent PDF_AUDIT_HMAC_KEY of at least 32 bytes.")
                if backend == "s3" and not lambda_mode:
                    raise ConfigurationError("S3 auditing requires Lambda.")
                state.sink = CloudWatchAuditSink() if backend == "cloudwatch" else S3AuditSink()
            elif backend == "local" and not production_lambda:
                state.sink = configured_sink(env == "production")
            else:
                raise ConfigurationError("Choose cloudwatch or s3 for production Lambda auditing, or local outside production Lambda.")
        try:
            interval = float(os.getenv("HEALTH_REFRESH_SECONDS", "5"))
        except ValueError:
            raise ConfigurationError("HEALTH_REFRESH_SECONDS must be a number from 0.1 to 60.") from None
        if not math.isfinite(interval) or not 0.1 <= interval <= 60:
            raise ConfigurationError("HEALTH_REFRESH_SECONDS must be a number from 0.1 to 60.")
        state.templates = TemplateManager()
        # The manager reads REQUIRE_TEMPLATE_APPROVAL for all runtimes.
        # Production still rejects test receipts if a receipt is supplied.
        state.templates.production_lambda = production_lambda
        if lambda_mode:
            state.health = LambdaHealth(state.templates, state.sink, state.release, interval)
        else:
            state.templates.preload()
            state.health = Health(state.templates, state.sink, state.release, interval)
            state.health.refresh()
    except Exception as exc:
        reason = (
            "CONFIG_INVALID"
            if isinstance(exc, (ValueError, RuntimeError))
            else "AUDIT_STORE_UNWRITABLE"
        )
        detail = str(exc) if isinstance(exc, ConfigurationError) else type(exc).__name__
        health_log(state.release, [reason], [detail])
        raise RuntimeError("Worker startup configuration failed.") from None


@asynccontextmanager
async def lifespan(app):
    """Manage worker initialization, periodic health checks and graceful shutdown."""
    initialize_worker(app)
    state = app.state
    interval = state.health.interval
    stopped = asyncio.Event()

    async def refresh():
        """Schedule dependency checks off the event loop and adjust polling during recovery."""
        loop = asyncio.get_running_loop()
        due = loop.time() + (
            interval / 2 if state.health.snapshot["reasons"] else interval
        )
        while not stopped.is_set():
            try:
                async with asyncio.timeout_at(due):
                    await stopped.wait()
            except TimeoutError:
                recovering = bool(state.health.base)
                started = loop.time()
                await asyncio.to_thread(state.health.refresh)
                # Balance a fast recovery check with the first healthy interval.
                # A quarter-period shift leaves room for the next audit probe
                # without increasing the average rate across alternating states.
                delay = interval
                if state.health.base:
                    delay -= interval / 4
                elif recovering:
                    delay += interval / 4
                due = max(started + delay, loop.time() + 0.01)

    monitor = asyncio.create_task(refresh(), name="health-refresher")
    state.health.refresher_alive = lambda: not monitor.done() or state.health.stopping
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGTERM)
    install = threading.current_thread() is threading.main_thread() and callable(
        previous
    )

    def drain(signum, frame):
        """Mark the worker as draining when it receives a shutdown signal."""
        if not state.health.stopping:
            state.health.stopping = True
            loop.call_soon_threadsafe(lambda: state.health.snapshot)
            loop.call_later(min(interval, 1), previous, signum, frame)

    if install:
        signal.signal(signal.SIGTERM, drain)
    try:
        yield
    finally:
        if install:
            signal.signal(signal.SIGTERM, previous)
        stopped.set()
        try:
            await monitor
        except asyncio.CancelledError:
            pass
        state.health.stopping = True
        state.health.refresh()
