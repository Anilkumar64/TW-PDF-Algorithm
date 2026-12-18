import contextlib
from datetime import UTC, datetime, timedelta
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time

from services.template_manager import TemplateManager

SERVICE = Path(__file__).resolve().parents[2]
INTERVAL = 0.5
REASONS = set(
    "CONFIG_INVALID TEMPLATE_UNAVAILABLE AUDIT_STORE_UNWRITABLE RECENT_RENDER_FAILURES SHUTTING_DOWN HEALTH_STATE_STALE".split()
)


def port():
    """Ask the OS for an available loopback port."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def atomic(path, data):
    """Replace a fixture atomically so readers never see a partial update."""
    tmp = path.with_suffix(".stress-tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


class Rig:
    def __init__(self, root):
        """Prepare the isolated resources, worker settings and probe history for one scenario."""
        self.root = root
        self.port = port()
        self.health_port = None
        self.cmd_prefix = []
        self.log = root / "service.log"
        self.db = root / "store" / "audit.db"
        self.db.parent.mkdir()
        self.proc = None
        self.samples = []
        self.edges = []
        self.fault_windows = []
        self.propagation = []
        self.stop_probe = threading.Event()
        self.clock(0, 0)
        for folder in ("templates", "config"):
            shutil.copytree(SERVICE / folder, root / folder)
        m = TemplateManager(root)
        for mapping in (root / "config").rglob("*_fields.json"):
            record = json.loads(mapping.read_bytes())
            approval = mapping.with_name(mapping.name.replace("_fields", "_approval"))
            approval.write_text(
                json.dumps(
                    dict(
                        reviewer="fixture",
                        template_sha256=record["template_sha256"],
                        mapping_sha256=hashlib.sha256(mapping.read_bytes()).hexdigest(),
                        expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
                    )
                )
            )
        self.paths = m.paths("TW_KFS", "hindi")
        self.extra = {}
        self.workers = 1

    def clock(self, wall, elapsed):
        """Set independent wall-clock and elapsed-time offsets for the test workers."""
        with (self.root / "clock").open(
            "r+b" if (self.root / "clock").exists() else "wb"
        ) as f:
            f.write(struct.pack("dd", wall, elapsed))

    def start(self, expected=(), workers=1, recycle=50000, invalid=False):
        """Launch the service with the requested worker count and fault settings."""
        self.workers = workers
        env = {
            **os.environ,
            "APP_ENV": "production",
            "REQUIRE_TEMPLATE_APPROVAL": "1",
            "PDF_API_KEY": "fixture-key",
            "PDF_AUDIT_ENABLED": "1",
            "PDF_AUDIT_BACKEND": "local",
            "PDF_AUDIT_HMAC_KEY": "z" * 40,
            "PDF_AUDIT_DB": str(self.db),
            "PDF_SERVICE_RELEASE": "stress-test",
            "HEALTH_REFRESH_SECONDS": str(INTERVAL),
            "STRESS_ROOT": str(self.root),
            "PYTHONPATH": os.pathsep.join((str(SERVICE), str(Path(__file__).parent))),
            **self.extra,
        }
        with self.log.open("ab") as log:
            self.proc = subprocess.Popen(
                [
                    *self.cmd_prefix,
                    sys.executable,
                    "-m",
                    "gunicorn",
                    "--no-control-socket",
                    "-c",
                    "python:services.health_supervisor",
                    "-k",
                    "uvicorn.workers.UvicornWorker",
                    "-w",
                    str(workers),
                    "--max-requests",
                    str(recycle),
                    "--bind",
                    f"127.0.0.1:{self.port}",
                    "worker_fixture:app",
                ],
                env=env,
                cwd=SERVICE,
                start_new_session=True,
                stdout=log,
                stderr=log,
            )
        if invalid:
            return
        self.wait(expected, 10)
        if not getattr(self, "thread", None):
            self.thread = threading.Thread(target=self.probes, daemon=True)
            self.thread.start()

    def probes(self):
        """Collect health samples until the scenario signals completion."""
        while not self.stop_probe.is_set():
            self.sample()
            self.stop_probe.wait(0.025)

    def request(self, path="/health", data=None, headers=None, timeout=5):
        """Send one loopback HTTP request with a bounded wait for the response."""
        conn = http.client.HTTPConnection(
            "127.0.0.1",
            (self.health_port or self.port) if path == "/health" else self.port,
            timeout=timeout,
        )
        try:
            conn.request(
                "GET" if data is None else "POST",
                path,
                body=data,
                headers=headers or {},
            )
            r = conn.getresponse()
            return r.status, r.read()
        finally:
            conn.close()

    def sample(self):
        """Measure a probe and record its status and reported failure reasons."""
        start = time.monotonic()
        status = 0
        try:
            status, raw = self.request(timeout=3)
            body = json.loads(raw)
            reasons = body["reasons"]
            valid = (
                set(body) == ({"status", "reasons", "traceId"} if reasons else {"status", "reasons"})
                and (not reasons or len(body["traceId"]) == 32)
                and sorted(set(reasons)) == reasons
                and set(reasons) <= REASONS
                and status == (503 if reasons else 200)
                and body["status"] == ("DOWN" if reasons else "UP")
            )
        except (OSError, ValueError, KeyError, http.client.HTTPException):
            reasons, valid = [], False
        row = (
            start,
            time.time(),
            (time.monotonic() - start) * 1000,
            status,
            reasons,
            valid,
        )
        self.samples.append(row)
        return row

    def wait(self, wanted, limit=2, start=None):
        """Wait for the expected health reasons within the transition deadline."""
        begin = time.monotonic() if start is None else start
        while time.monotonic() - begin <= limit:
            r = self.sample()
            if r[5] and r[4] == sorted(wanted):
                return time.monotonic() - begin
            time.sleep(0.008)
        raise AssertionError(
            f"expected {wanted} within {limit}s; last status/reasons {r[3:5]}"
        )

    def logs(self):
        """Read structured events from the captured worker log."""
        return [
            json.loads(line)
            for line in self.log.read_text(errors="replace").splitlines()
            if line.startswith("{")
        ]

    def event(self, reasons):
        """Filter recorded health events by their reported reasons."""
        return [
            entry
            for entry in self.logs()
            if entry.get("event") == "health_state"
            and entry["reasons"] == sorted(reasons)
        ]

    def transition(self, change, reasons, limit):
        """Apply a state change and measure how long it takes to become visible."""
        before = len(self.event(reasons))
        start = time.monotonic()
        change()
        injected = time.monotonic()
        delta = self.wait(reasons, limit, start)
        self.propagation.append((injected, time.monotonic(), sorted(reasons)))
        self.edges.append([sorted(reasons), round(1000 * delta, 2)])
        end = time.monotonic() + 0.25
        while len(self.event(reasons)) == before and time.monotonic() < end:
            time.sleep(0.005)
        assert len(self.event(reasons)) == before + 1, "missing or duplicate transition"
        return delta

    def cycle(self, break_it, repair, reasons=("TEMPLATE_UNAVAILABLE",), hold=None):
        """Inject a fault, hold it for observation and verify recovery after repair."""
        self.transition(break_it, reasons, 2)
        stable = time.monotonic()
        try:
            if hold:
                hold()
            time.sleep(0.035)
            assert self.sample()[4] == sorted(reasons)
        finally:
            self.fault_windows.append((stable, time.monotonic(), sorted(reasons)))
            self.transition(repair, (), INTERVAL)

    def ready(self):
        """Check readiness authentication before retrieving the protected registry."""
        assert self.request("/ready")[0] == 401
        return json.loads(
            self.request("/ready", headers={"X-API-Key": "fixture-key"})[1]
        )

    def children(self):
        """Read the master process's current child IDs from Linux procfs."""
        return [
            int(x)
            for x in Path(f"/proc/{self.proc.pid}/task/{self.proc.pid}/children")
            .read_text()
            .split()
        ]

    def stop(self):
        """Shut down the test service if it is still running."""
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(8)
            except subprocess.TimeoutExpired:
                os.killpg(self.proc.pid, signal.SIGKILL)
                self.proc.wait()

    def finish(self, folder):
        """Stop sampling and save the scenario results in the evidence directory."""
        self.stop_probe.set()
        if getattr(self, "thread", None):
            self.thread.join(4)
        self.stop()
        folder.mkdir(parents=True, exist_ok=True)
        flood = self.root / "flood.jsonl"
        if flood.exists():
            shutil.copy(flood, folder / "flood.jsonl")
        if self.log.exists():
            shutil.copy(self.log, folder / "service.log")
        with (folder / "probes.jsonl").open("w") as out:
            for row in self.samples:
                out.write(json.dumps(row) + "\n")
        rows = [r for r in self.samples if r[3]]
        latency = sorted(r[2] for r in rows)
        wrong = sum(not r[5] for r in rows) + sum(
            r[4] != want
            for a, b, want in self.fault_windows
            for r in rows
            if a <= r[0] < b
        )
        false_up = sum(
            r[3] == 200
            for a, b, want in self.propagation
            if want
            for r in rows
            if a <= r[0] <= b
        )
        false_down = sum(
            r[3] == 503
            for a, b, want in self.propagation
            if not want
            for r in rows
            if a <= r[0] <= b
        )
        info = dict(
            cached_up_during_detection=false_up,
            cached_down_during_recovery=false_down,
            probes=len(rows),
            unavailable_samples=len(self.samples) - len(rows),
            p50=0,
            p99=0,
            max=0,
            wrong=wrong,
            edges=self.edges,
            propagation_windows=self.propagation,
            stable_fault_windows=self.fault_windows,
            logs=0,
            **getattr(self, "extra_metrics", {}),
        )
        if latency:
            info.update(
                p50=latency[len(latency) // 2],
                p99=latency[math.ceil(0.99 * len(latency)) - 1],
                max=max(latency),
            )
        logs = self.logs() if self.log.exists() else []
        health = [entry for entry in logs if entry.get("event") == "health_state"]
        info["logs"] = len(health)
        (folder / "metrics.json").write_text(json.dumps(info))
        assert not wrong
        previous = {}
        for entry in health:
            pid = entry["pid"]
            if pid in previous and previous[pid]["reasons"] == entry["reasons"]:
                assert entry["reasons"], "Duplicate healthy transition"
                if not folder.name.startswith("test_repeat"):
                    age = datetime.fromisoformat(
                        entry["timestamp"]
                    ) - datetime.fromisoformat(previous[pid]["timestamp"])
                    assert age.total_seconds() >= 59.99, (
                        "Duplicate DOWN log without 60s interval"
                    )
            previous[pid] = entry
        for entry in health:
            assert (
                entry["release"] == "stress-test"
                and entry["pid"]
                and entry["timestamp"]
                and entry["reasons"] == sorted(set(entry["reasons"]))
            )
            assert entry["status"] == ("DOWN" if entry["reasons"] else "UP")
            assert not any(
                k in json.dumps(entry)
                for k in (
                    "fixture-key",
                    "Ravi",
                    "pdfBase64",
                    "accountName",
                    "9999999999",
                )
            )


@contextlib.contextmanager
def locking_process(db):
    """Hold a SQLite lock in another process for the duration of a contention test."""
    cmd = "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute('BEGIN IMMEDIATE'); print('locked',flush=True);sys.stdin.read()"
    with subprocess.Popen(
        [sys.executable, "-c", cmd, str(db)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as p:
        assert p.stdout.readline() == b"locked\n"
        try:
            yield
        finally:
            p.stdin.close()
