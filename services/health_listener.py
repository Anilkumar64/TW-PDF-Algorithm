"""Serve only GET /health on a separate port, independently of rendering and audit I/O."""

from uuid import uuid4

import asyncio
import json
import os
from pathlib import Path
import sys
import time
import uvicorn
from services.health import health_log


class Listener:
    def __init__(self, directory, master, workers, *, supervised=False):
        """Track the master process and the expected number of worker heartbeats."""
        self.directory = Path(directory)
        self.master = int(master) if supervised else None
        self.children = Path(f"/proc/{master}/task/{master}/children")
        self.workers = workers
        self.max_age = 3 * float(os.getenv("HEALTH_REFRESH_SECONDS", "5"))
        self.body = b'{"status":"DOWN","reasons":["HEALTH_STATE_STALE"]}'
        self.status = 503
        self.valid_until = float("-inf")
        self.last = None
        self.at = 0
        self.release = os.getenv("PDF_SERVICE_RELEASE", "3.0")

    def poll(self):
        """Combine worker heartbeat files into a single service health result."""
        reasons = set()
        valid_until = time.monotonic() + self.max_age
        try:
            children = set(self.children.read_text().split()) - {str(os.getpid())}
            if len(children) < self.workers:
                reasons.add("HEALTH_STATE_STALE")
            for pid in children:
                try:
                    updated, worker_reasons = json.loads(
                        (self.directory / pid).read_bytes()
                    )
                    reasons.update(worker_reasons)
                    valid_until = min(valid_until, updated + self.max_age)
                    if time.monotonic() > valid_until:
                        reasons.add("HEALTH_STATE_STALE")
                except (FileNotFoundError, ValueError):
                    reasons.add("HEALTH_STATE_STALE")
        except Exception:
            reasons.add("CONFIG_INVALID")
        reasons = sorted(reasons)
        self.valid_until = valid_until
        self.status = 503 if reasons else 200
        self.body = json.dumps(
            dict(status="DOWN" if reasons else "UP", reasons=reasons),
            separators=(",", ":"),
        ).encode()
        if reasons != self.last or reasons and time.monotonic() - self.at >= 60:
            health_log(self.release, reasons, ["worker aggregate"])
            self.last, self.at = reasons, time.monotonic()

    async def run(self):
        """Refresh the listener's view of worker health continuously."""
        heartbeat = self.directory / "listener"
        next_tick = 0
        while True:
            if self.master is not None and os.getppid() != self.master:
                # The master owns this socket. Release it on orphaning.
                os._exit(1)
            self.poll()
            if self.master is not None and time.monotonic() >= next_tick:
                try:
                    heartbeat.touch()
                except OSError:
                    # A dead poll task cannot detect parent loss. Relinquish
                    # the socket and let the master apply its retry budget.
                    health_log(self.release, ["CONFIG_INVALID"], ["listener heartbeat unavailable"])
                    os._exit(1)
                next_tick = time.monotonic() + 0.5
            await asyncio.sleep(0.01)

    async def __call__(self, scope, receive, send):
        """Handle ASGI lifecycle events and serve probes independently of PDF rendering."""
        if scope["type"] == "lifespan":
            await receive()
            task = asyncio.create_task(self.run())
            await send({"type": "lifespan.startup.complete"})
            await receive()
            task.cancel()
            await send({"type": "lifespan.shutdown.complete"})
            return
        available = scope["path"] == "/health" and scope["method"] == "GET"
        body = self.body if available else b"{}"
        status = self.status if available else 404
        # A stalled polling task cannot keep serving its last successful result.
        if status == 200 and time.monotonic() > self.valid_until:
            status = 503
            body = b'{"status":"DOWN","reasons":["HEALTH_STATE_STALE"]}'
        trace_headers = []
        if status >= 400:
            trace = uuid4().hex
            body = json.dumps({**json.loads(body), "traceId": trace}).encode()
            trace_headers.append((b"x-trace-id", trace.encode()))
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    *trace_headers,
                    (b"cache-control", b"no-store"),
                    (b"content-length", str(len(body)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body})


if __name__ == "__main__":
    fd, directory, master, count = sys.argv[1:]
    uvicorn.run(
        Listener(directory, master, int(count), supervised=True),
        fd=int(fd),
        access_log=False,
        log_level="warning",
        lifespan="on",
        server_header=False,
        date_header=False,
    )
