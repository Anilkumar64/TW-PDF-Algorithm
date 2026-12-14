"""Cached worker readiness. Only the probe writes snapshots."""

import json
import logging
import os
from time import monotonic
from datetime import UTC, datetime
from threading import RLock
from pathlib import Path
from services.resource_monitor import ResourceMonitor

log = logging.getLogger("pdf.service")
log.setLevel(logging.INFO)
if not log.hasHandlers():
    log.addHandler(logging.StreamHandler())


def health_log(release, reasons, details):
    """Write a structured health event with the release and dependency failure reasons."""
    log.info(
        json.dumps(
            dict(
                event="health_state",
                timestamp=datetime.now(UTC).isoformat(),
                pid=os.getpid(),
                release=release,
                status="DOWN" if reasons else "UP",
                reasons=reasons,
                details=details,
            )
        )
    )


class Health:
    def __init__(self, manager, sink, release, interval=5):
        """Set up per-worker health state, dependency references and synchronization."""
        self.manager, self.sink, self.release = manager, sink, release
        self.interval = interval
        self.elapsed = lambda: monotonic()
        self.monitor = ResourceMonitor(manager)
        self.lock = RLock()
        self.last_refresh = float("-inf")
        self.refresher_alive = lambda: True
        directory = os.getenv("_PDF_HEALTH_DIRECTORY")
        self.publication = Path(directory) / str(os.getpid()) if directory else None
        self.published = None
        self.base = []
        self.details = []
        self.failed_at = float("-inf")
        self.stopping = False
        self.last_log = float("-inf")
        self._snapshot = None
        self.registry = {}

    def refresh(self):
        """Check dependencies and publish the latest worker health state."""
        reasons, details = [], []
        try:
            from services.template_manager import (
                APP_FORM_TYPE,
                KFS_FORM_TYPE,
                TOPUP_TYPE, TERMS_TYPE, LANGUAGES,
                REGIONAL_LANGUAGES,
            )

            if self.monitor.manager is not self.manager:
                self.monitor = ResourceMonitor(self.manager)
            self.registry = self.monitor.registry(self.manager.wall_now())
            for kind, variant in (
                (KFS_FORM_TYPE, "availability"),
                (TOPUP_TYPE, "availability"),
                (TERMS_TYPE, "availability"),
                (APP_FORM_TYPE, "availability"),
                (APP_FORM_TYPE, "applicantOnlyAvailability"),
            ):
                states = self.registry[kind][variant]
                for lang in (LANGUAGES if kind in (TOPUP_TYPE, TERMS_TYPE) else REGIONAL_LANGUAGES):
                    if states.get(lang) != "READY":
                        info_key = (
                            "applicantOnlyResources"
                            if variant.startswith("applicant")
                            else "resources"
                        )
                        resource = self.registry[kind][info_key].get(lang, {})
                        details.append(
                            resource.get("diagnostic")
                            or self.manager.paths(
                                kind, lang, variant.startswith("applicant")
                            )[2].name
                        )
            if details:
                reasons.append("TEMPLATE_UNAVAILABLE")
        except Exception as exc:
            reasons.append("CONFIG_INVALID")
            details.append(type(exc).__name__)
        try:
            if self.sink is not None:
                self.sink.probe()
        except Exception as exc:
            reasons.append("AUDIT_STORE_UNWRITABLE")
            details.append(type(exc).__name__)
        with self.lock:
            self.base, self.details = reasons, details
            self.last_refresh = monotonic()
            self._publish()

    def _publish(self):
        """Publish the combined health state and report changes to the worker's status."""
        reasons = list(self.base)
        if (
            monotonic() - self.last_refresh > 3 * self.interval
            or not self.refresher_alive()
        ):
            reasons.append("HEALTH_STATE_STALE")
        if self.elapsed() - self.failed_at < 60:
            reasons.append("RECENT_RENDER_FAILURES")
        if self.stopping:
            reasons.append("SHUTTING_DOWN")
        reasons = sorted(set(reasons))
        snapshot = dict(status="DOWN" if reasons else "UP", reasons=reasons)
        if (
            snapshot != self._snapshot
            or reasons
            and self.elapsed() - self.last_log >= 60
        ):
            self._snapshot = snapshot
            self.last_log = self.elapsed()
            try:
                health_log(self.release, reasons, self.details)
            except (OSError, ValueError):
                pass
        revision = self.last_refresh, tuple(reasons)
        if self.publication is not None and revision != self.published:
            # A missing or stale heartbeat makes the isolated listener fail closed.
            temp = self.publication.with_suffix(".tmp")
            try:
                temp.write_text(json.dumps(revision))
                temp.replace(self.publication)
                self.published = revision
            except OSError:
                pass
        return snapshot

    @property
    def snapshot(self):
        """Read the current public health state under the worker lock."""
        with self.lock:
            return self._publish()
