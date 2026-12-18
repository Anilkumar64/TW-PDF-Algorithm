"""Lambda-specific health and time limits for a single synchronous invocation."""

from time import monotonic

from services.errors import DocumentError
from services.health import Health
from settings import TIMEOUT


class LambdaHealth(Health):
    """Check the complete registry on probes, without a background polling thread."""

    def invalidate(self):
        """Force the next probe to check an audit failure or recovery on this worker."""
        self.last_refresh = float("-inf")

    def _refresh_if_due(self):
        """Populate any missing editions before the first full dependency check."""
        if monotonic() - self.last_refresh >= self.interval:
            self.manager.preload()
            self.refresh()

    @property
    def snapshot(self):
        self._refresh_if_due()
        return super().snapshot

    def readiness(self):
        self._refresh_if_due()
        return super().readiness()


def check_deadline(context, started, *, reserve_ms=1000):
    """Keep a response budget and allow extra time for synchronous storage calls."""
    if monotonic() - started >= TIMEOUT or (
        context is not None and context.get_remaining_time_in_millis() <= reserve_ms
    ):
        raise DocumentError(
            "GENERATION_TIMEOUT", "PDF generation deadline reached.", 504
        )
