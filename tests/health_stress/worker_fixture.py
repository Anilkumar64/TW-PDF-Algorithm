"""Test-only Gunicorn entry point. Select temp resources and inject clocks and render I/O."""

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, UTC, timedelta
import mmap
import os
from pathlib import Path
import struct
from time import monotonic

import main
from api import generation, lifecycle
from services.template_manager import TemplateManager

ROOT = Path(os.environ["STRESS_ROOT"])
if os.getenv("STRESS_LOG_PIPE"):
    import logging
    from services.health import log

    channel = open(ROOT / "log.fifo", "w", buffering=1)
    log.handlers[:] = [logging.StreamHandler(channel)]
    log.propagate = False

with (ROOT / "clock").open("rb") as f:
    clock = mmap.mmap(f.fileno(), 16, access=mmap.ACCESS_READ)


def manager():
    """Build a template manager with the scenario's adjustable approval clock."""
    value = TemplateManager(ROOT)
    value.wall_now = lambda: (
        datetime.now(UTC) + timedelta(seconds=struct.unpack_from("d", clock)[0])
    )
    return value


lifecycle.TemplateManager = manager
generate = generation.route_and_generate


def render(*args):
    """Pause a render at the optional FIFO gate before calling the real generator."""
    gate = ROOT / "render.fifo"
    if gate.exists():
        (ROOT / f"entered-{os.getpid()}").touch()
        with gate.open("rb") as stream:
            stream.read(1)
    return generate(*args)


generation.route_and_generate = render
app = main.app
original = app.router.lifespan_context


@asynccontextmanager
async def lifespan(application):
    """Attach the adjustable elapsed clock and monitor cancellation signal to the worker."""
    async with original(application):
        application.state.health.elapsed = lambda: (
            monotonic() + struct.unpack_from("d", clock, 8)[0]
        )

        def cancel_monitor():
            """Cancel only the health refresher to simulate stalled monitoring."""
            for task in asyncio.all_tasks():
                if task.get_name() == "health-refresher":
                    task.cancel()

        # A test-only OS signal cancels the actual asyncio refresher task.
        import signal

        asyncio.get_running_loop().add_signal_handler(signal.SIGUSR2, cancel_monitor)
        yield


app.router.lifespan_context = lifespan
