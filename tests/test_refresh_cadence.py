"""Alternate states keep the nominal rate and leave time for the next probe."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from api import lifecycle


def test_balanced_polling_after_recovery(monkeypatch):
    """Verify that accelerated recovery checks are balanced by subsequent polling delays."""
    async def exercise():
        """Run the worker lifecycle with a controlled sequence of dependency states."""
        health = SimpleNamespace(
            interval=5, base=[], snapshot={"reasons": []}, stopping=False
        )
        app = SimpleNamespace(state=SimpleNamespace(health=health))
        monkeypatch.setattr(lifecycle, "initialize_worker", lambda app: None)
        loop = asyncio.get_running_loop()
        transitions = iter([["TEMPLATE_UNAVAILABLE"], []])
        scheduled = []
        completed = asyncio.Event()

        def refresh():
            """Advance the simulated health state on each scheduled check."""
            if not health.stopping:
                health.base = next(transitions)

        health.refresh = refresh

        @asynccontextmanager
        async def observe(deadline):
            """Record the requested delay before the next probe."""
            scheduled.append(deadline - loop.time())
            if len(scheduled) < 3:
                raise TimeoutError
            completed.set()
            yield

        monkeypatch.setattr(asyncio, "timeout_at", observe)
        async with lifecycle.lifespan(app):
            await asyncio.wait_for(completed.wait(), timeout=3)
        assert len(scheduled) == 3
        for actual, expected in zip(scheduled, [5, 3.75, 6.25], strict=True):
            assert expected - 1 < actual <= expected

    asyncio.run(exercise())
