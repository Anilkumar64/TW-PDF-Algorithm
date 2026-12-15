from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import math
import time

import psycopg
import pytest
from harness import INTERVAL, atomic, locking_process, port
from scripts.load import bodies

T = ["TEMPLATE_UNAVAILABLE"]
A = ["AUDIT_STORE_UNWRITABLE"]
R = ["RECENT_RENDER_FAILURES"]
S = ["SHUTTING_DOWN"]
H = ["HEALTH_STATE_STALE"]


def file_cycle(r, p, broken, hold=None):
    """Temporarily remove or replace a resource and verify recovery after restoration."""
    original = p.read_bytes()
    r.cycle(
        (lambda: p.unlink()) if broken is None else lambda: atomic(p, broken),
        lambda: atomic(p, original),
        hold=hold,
    )


def test_01_delete(rig):
    """Check health transitions when a required PDF disappears."""
    rig.start()
    file_cycle(rig, rig.paths[0], None)


def test_02_corrupt(rig):
    """Verify that corrupt template bytes make the resource unavailable."""
    rig.start()
    file_cycle(rig, rig.paths[0], b"%PDF-broken")


def test_03_hash(rig):
    """Detect a changed template even when the PDF remains readable."""
    rig.start()
    p = rig.paths[0]
    file_cycle(rig, p, p.read_bytes() + b"\n% changed\n")


def test_04_mapping(rig):
    """Exercise missing, malformed and geometrically invalid field maps."""
    rig.start()
    pdf, p, approval = rig.paths
    for data in (None, b"{invalid"):
        file_cycle(rig, p, data)
    import hashlib

    source = p.read_bytes()
    receipt = approval.read_bytes()
    m = json.loads(source)
    m["fields"]["borrower_name"]["page"] = 999
    raw = json.dumps(m).encode()
    signed = json.loads(receipt)
    signed["mapping_sha256"] = hashlib.sha256(raw).hexdigest()

    def change():
        """Install an out-of-range page mapping with a matching approval hash."""
        atomic(p, raw)
        atomic(approval, json.dumps(signed).encode())

    def restore():
        """Restore the original field map and its approval together."""
        atomic(p, source)
        atomic(approval, receipt)

    rig.cycle(change, restore)


def test_05_approval(rig):
    """Check health when the template approval becomes unavailable."""
    rig.start()
    p = rig.paths[2]
    doc = json.loads(p.read_bytes())
    for bad in (None, b"{", json.dumps({**doc, "mapping_sha256": "0" * 64}).encode()):
        file_cycle(rig, p, bad)


def test_06_expiry(rig):
    """Advance the approval clock and verify recovery after renewal."""
    p = rig.paths[2]
    doc = json.loads(p.read_bytes())
    atomic(
        p,
        json.dumps(
            {
                **doc,
                "expires_at": (datetime.now(UTC) + timedelta(seconds=300)).isoformat(),
            }
        ).encode(),
    )
    rig.start()
    rig.cycle(lambda: rig.clock(600, 0), lambda: atomic(p, json.dumps(doc).encode()))


def test_07_variant(rig):
    """Check that a single applicant-only fault is isolated in readiness."""
    rig.start()
    p = next((rig.root / "config").rglob("*with_Applicant_hindi_fields.json"))

    def verify():
        """Confirm that only the Hindi applicant-only variant is unavailable."""
        details = rig.ready()["documentTypes"]
        down = [
            (kind, variant, lang)
            for kind, record in details.items()
            for variant in ("availability", "applicantOnlyAvailability")
            for lang, value in record.get(variant, {}).items()
            if value != "READY" and (kind == "TW_KFS" or lang != "english")
        ]
        assert down == [("TW_APPLICATION_FORM", "applicantOnlyAvailability", "hindi")]

    file_cycle(rig, p, None, verify)


def test_08_all(rig):
    """Exercise loss and restoration of the complete template set."""
    rig.start()
    p = rig.root / "templates"

    def verify():
        """Confirm no language or applicant-only variant remains ready."""
        for record in rig.ready()["documentTypes"].values():
            assert not record["languages"]
            assert "READY" not in record.get("applicantOnlyAvailability", {}).values()

    rig.cycle(
        lambda: p.rename(rig.root / "held"),
        lambda: (rig.root / "held").rename(p),
        hold=verify,
    )


def test_09_sqlite(rig):
    """Check audit health across SQLite access, locking and storage failures."""
    rig.start()
    db = rig.db
    held = db.with_suffix(".saved")
    rig.cycle(lambda: db.rename(held), lambda: held.rename(db), A)
    rig.cycle(lambda: db.chmod(0o400), lambda: db.chmod(0o600), A)
    rig.cycle(lambda: db.parent.chmod(0o500), lambda: db.parent.chmod(0o700), A)
    lock = locking_process(db)
    rig.cycle(lambda: lock.__enter__(), lambda: lock.__exit__(None, None, None), A)
    mount = rig.root / "small"
    mount.mkdir()
    # Mount an isolated tmpfs in a private mount namespace. It cannot fill the host volume.
    script = 'mount --make-rprivate / && mount -t tmpfs -o size=1m tmpfs "$1" && exec sleep 120'
    holder = subprocess.Popen(
        ["unshare", "-Urm", "sh", "-c", script, "tmpfs", str(mount)],
        stderr=subprocess.PIPE,
    )
    try:
        ns = Path(f"/proc/{holder.pid}/root") / mount.relative_to("/")
        end = time.monotonic() + 2
        while time.monotonic() < end and holder.poll() is None:
            if os.statvfs(ns).f_blocks * os.statvfs(ns).f_frsize <= 1048576:
                break
            time.sleep(0.02)
        if (
            holder.poll() is not None
            or os.statvfs(ns).f_blocks * os.statvfs(ns).f_frsize > 1048576
        ):
            pytest.skip(
                "Private 1 MiB tmpfs unavailable; preceding SQLite subcases executed"
            )
        rig.stop()
        rig.db = mount / "audit.db"
        # The database runs inside this private mount namespace; SQLite canonicalizes /proc paths.
        rig.cmd_prefix = [
            "nsenter",
            "-t",
            str(holder.pid),
            "-U",
            "-m",
            "--preserve-credentials",
        ]
        rig.start()

        def fill():
            """Fill the isolated test volume until the filesystem reports no space."""
            import errno

            try:
                with (ns / "ballast").open("wb", buffering=0) as f:
                    while True:
                        f.write(bytes(65536))
            except OSError as e:
                assert e.errno == errno.ENOSPC

        rig.cycle(fill, lambda: (ns / "ballast").unlink(), A)
    finally:
        holder.terminate()
        holder.wait()


class Pg:
    def __init__(self, rig):
        """Prepare a temporary PostgreSQL cluster for the audit scenarios."""
        self.r = rig
        paths = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"))
        if not paths:
            pytest.skip("PostgreSQL server binaries unavailable")
        self.bin = paths[-1].parent
        self.db = rig.root / "pg"
        self.port = port()
        self.cmd("initdb", "-D", self.db, "-U", "admin", "-A", "trust")
        self.start()
        self.admin = f"host=127.0.0.1 port={self.port} dbname=postgres user=admin"
        self.sql("CREATE USER pdfservice PASSWORD 'fixturepass'")
        self.sql("GRANT CREATE ON SCHEMA public TO pdfservice")
        with (self.db / "pg_hba.conf").open("r+") as f:
            orig = f.read()
            f.seek(0)
            f.write("host all pdfservice 127.0.0.1/32 scram-sha-256\n" + orig)
        self.cmd("pg_ctl", "-D", self.db, "reload")
        rig.extra["PDF_AUDIT_DB_URL"] = (
            f"postgresql://pdfservice:fixturepass@127.0.0.1:{self.port}/postgres"
        )

    def cmd(self, *args):
        """Run a PostgreSQL utility against the temporary cluster."""
        subprocess.run(
            [str(self.bin / args[0]), *args[1:]],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            check=True,
            timeout=15,
        )

    def sql(self, s):
        """Execute an administrative statement through the test connection."""
        with psycopg.connect(self.admin, autocommit=True) as db:
            db.execute(s)

    def start(self):
        """Start the cluster and wait for it to accept connections."""
        self.cmd(
            "pg_ctl",
            "-D",
            self.db,
            "-l",
            self.r.root / "pg.log",
            "-o",
            f"-h 127.0.0.1 -p {self.port} -k {self.r.root} -c max_connections=10",
            "start",
        )

    def stop(self):
        """Stop the temporary database with a fast shutdown."""
        self.cmd("pg_ctl", "-D", self.db, "-m", "fast", "stop")


@pytest.fixture
def pg(rig):
    """Provide a PostgreSQL instance scoped to the current test."""
    cluster = Pg(rig)
    yield cluster
    cluster.stop()


def test_10_pg_stop(rig, pg):
    """Check audit health as PostgreSQL stops and restarts."""
    rig.start()
    rig.cycle(pg.stop, pg.start, A)


def test_11_pg_hang(rig, pg):
    """Verify that stalled database probes do not block the health endpoint."""
    rig.start()
    pid = int((pg.db / "postmaster.pid").read_text().splitlines()[0])
    begin = time.monotonic()
    try:
        rig.cycle(
            lambda: os.kill(pid, signal.SIGSTOP),
            lambda: os.kill(pid, signal.SIGCONT),
            A,
        )
    finally:
        os.kill(pid, signal.SIGCONT)
    delays = [r[2] for r in rig.samples if r[0] > begin]
    assert max(delays) < 50


def test_12_pg_access(rig, pg):
    """Exercise database permission failures and subsequent recovery."""
    rig.start()
    rig.cycle(
        lambda: pg.sql("ALTER USER pdfservice PASSWORD 'different'"),
        lambda: pg.sql("ALTER USER pdfservice PASSWORD 'fixturepass'"),
        A,
    )
    rig.cycle(pg.stop, pg.start, A)
    rig.cycle(
        lambda: pg.sql("ALTER USER pdfservice CONNECTION LIMIT 0"),
        lambda: pg.sql("ALTER USER pdfservice CONNECTION LIMIT -1"),
        A,
    )


def post(r, body):
    """Send a Hindi PDF request with the harness credentials."""
    return r.request(
        "/generate-pdf?language=hindi",
        body,
        {"X-API-Key": "fixture-key", "Content-Type": "application/json"},
        timeout=30,
    )


def test_13_render(rig):
    """Observe worker health during a server-side rendering failure."""
    rig.start()
    # Force real KFS output validation failures with a configured byte ceiling.
    rig.stop()
    rig.extra["MAX_PDF_BYTES"] = "1000"
    rig.start()
    data = bodies()[1]

    def fail():
        """Submit the chosen render failure and check its error response."""
        response = post(rig, data)
        assert (
            response[0] == 500
            and json.loads(response[1])["errorCode"] == "PDF_VALIDATION_FAILED"
        )

    rig.transition(fail, R, 4)
    fail()
    fail()
    rig.transition(lambda: rig.clock(0, 61), (), 0.5)


def test_14_clients(rig):
    """Verify that rejected client requests do not mark the worker unhealthy."""
    rig.start()
    start = time.monotonic()

    def bad(i):
        """Choose a client error case and check that the service rejects it."""
        if i % 3 == 0:
            return rig.request("/generate-pdf", b"{}")[0] == 401
        if i % 3 == 1:
            return post(rig, b"{}")[0] == 422
        return (
            rig.request(
                "/generate-pdf",
                b"x",
                {"X-API-Key": "fixture-key", "Content-Length": "1200000"},
            )[0]
            == 413
        )

    # Sequential admission avoids conflating bad-input tests with the intentionally busy case.
    assert all(bad(i) for i in range(1000))
    assert all(r[3] == 200 for r in rig.samples if r[0] >= start)


def test_15_watchdog(rig):
    """Check that a timed-out worker is replaced and rendering resumes."""
    rig.extra["GENERATION_TIMEOUT_SECONDS"] = "2"
    rig.start()
    os.mkfifo(rig.root / "render.fifo")
    pid = rig.children()[0]
    try:
        post(rig, bodies()[0])
    except (OSError, __import__("http").client.HTTPException):
        pass
    assert any(entry.get("event") == "worker_timeout" for entry in rig.logs())
    rig.wait([], 6)
    assert pid not in rig.children()
    assert len(rig.event([])) == 2
    (rig.root / "render.fifo").unlink()
    assert post(rig, bodies()[0])[0] == 200


def test_16_shutdown(rig):
    """Verify graceful shutdown lets an active render finish."""
    for rendering in (False, True):
        rig.start()
        with ThreadPoolExecutor(1) as pool:
            if rendering:
                gate = rig.root / "render.fifo"
                os.mkfifo(gate)
                job = pool.submit(post, rig, bodies()[0])
                until = time.monotonic() + 4
                while not list(rig.root.glob("entered-*")) and time.monotonic() < until:
                    time.sleep(0.01)
                assert list(rig.root.glob("entered-*"))
            rig.transition(rig.proc.terminate, S, 2)
            if rendering:
                with gate.open("wb") as f:
                    f.write(b"x")
                assert job.result()[0] == 200
                gate.unlink()
        assert rig.proc.wait(8) == 0


def test_17_recycle(rig):
    """Observe probe responses and worker IDs during scheduled recycling."""
    rig.start(recycle=20)
    pid = rig.children()[0]
    start = time.monotonic()
    while time.monotonic() - start < 8 and len(rig.event([])) < 2:
        rig.sample()
        time.sleep(0.01)
    assert len(rig.event([])) >= 2 and pid != rig.event([])[-1]["pid"]
    assert all(r[3] in (0, 200, 503) for r in rig.samples)
    ups = [r[0] for r in rig.samples if r[3] == 200]
    rig.extra_metrics = {
        "max_up_gap_ms": 1000 * max(b - a for a, b in zip(sorted(ups), sorted(ups)[1:]))
    }


def test_18_startup(rig):
    """Check that invalid startup settings prevent a healthy worker from starting."""
    for env in (
        {"PDF_API_KEY": ""},
        {"PDF_AUDIT_HMAC_KEY": ""},
        {"PDF_AUDIT_HMAC_KEY": "weak"},
        {"PDF_API_KEY": "z" * 40},
        {"PDF_AUDIT_DB": ""},
        {"HEALTH_REFRESH_SECONDS": "0"},
    ):
        rig.extra = env
        before = len(rig.event(["CONFIG_INVALID"])) if rig.log.exists() else 0
        rig.start(invalid=True)
        assert (
            rig.proc.wait(10) != 0 and len(rig.event(["CONFIG_INVALID"])) == before + 1
        )
    rig.extra = {}
    original = rig.paths[2].read_bytes()
    rig.paths[2].unlink()
    rig.start(T)
    rig.transition(lambda: atomic(rig.paths[2], original), (), 0.5)
    rig.stop()
    target = rig.root / "absent" / "db"
    rig.extra = {"PDF_AUDIT_DB": str(target)}
    rig.start(A)
    rig.transition(lambda: target.parent.mkdir(), (), 0.5)


def test_19_refresher(rig):
    """Verify that a stopped health refresher eventually produces stale status."""
    rig.start()
    rig.transition(lambda: os.kill(rig.children()[0], signal.SIGUSR2), H, 1.5)
    rig.stop()
    rig.start()
    # Also block the actual refresher while it reads a changed receipt.
    p = rig.paths[2]
    data = p.read_bytes()
    p.unlink()
    os.mkfifo(p)
    rig.wait(H, 1.6)
    assert rig.event(H)
    with p.open("wb", buffering=0) as f:
        f.write(data)
        atomic(p, data)
    rig.wait([], 1)


def test_20_check_exception(rig):
    """Check that an unexpected dependency check failure is reported and recoverable."""
    rig.start()
    p = rig.paths[2]
    data = p.read_bytes()

    def fault():
        """Remove the resource needed by the dependency check."""
        p.unlink()
        p.symlink_to(p.name)

    rig.cycle(fault, lambda: atomic(p, data), ["CONFIG_INVALID"])
    lock = locking_process(rig.db)
    lock.__enter__()
    try:
        fault()
        rig.wait(sorted([*A, "CONFIG_INVALID"]))
        assert rig.event(sorted([*A, "CONFIG_INVALID"]))
    finally:
        atomic(p, data)
        lock.__exit__(None, None, None)
    rig.wait([], 1)


def test_21_combined(rig):
    """Check health reporting while multiple failures overlap."""
    rig.start()
    original = rig.paths[2].read_bytes()
    rig.paths[2].unlink()
    with locking_process(rig.db):
        rig.wait(T + A)
        rig.transition(rig.proc.terminate, T + A + S, 2)
        assert rig.proc.wait(8) == 0
    atomic(rig.paths[2], original)
    rig.start()


def test_22_flap(rig):
    """Bound repeated state-change logs during rapid dependency changes."""
    rig.start()
    p = rig.paths[2]
    data = p.read_bytes()
    begin = time.monotonic()
    i = 0
    while time.monotonic() - begin < 120:
        if i % 2:
            atomic(p, data)
        else:
            p.unlink(missing_ok=True)
        i += 1
        time.sleep(max(0, begin + 0.2 * i - time.monotonic()))
    atomic(p, data)
    rig.wait([], 1)
    events = [entry for entry in rig.logs() if entry.get("event") == "health_state"]
    assert 2 < len(events) <= 2 + math.ceil(120 / INTERVAL)
    assert all(a["reasons"] != b["reasons"] for a, b in zip(events, events[1:]))
    assert all(r[3] in (200, 503) for r in rig.samples if r[0] > begin)


def test_25_logs(rig):
    """Verify that failed log writes do not stop health monitoring."""
    rig.start()
    # /dev/full is a real failing log destination. Start another worker with its stderr there.
    rig.stop()
    original = rig.log
    data = rig.paths[2].read_bytes()
    rig.log = Path("/dev/full")
    try:
        rig.start()
        rig.paths[2].unlink()
        rig.wait(T, 2)
        atomic(rig.paths[2], data)
        rig.wait([], INTERVAL)
        assert rig.proc.poll() is None
    finally:
        rig.stop()
        rig.log = original
    fifo = rig.root / "log.fifo"
    os.mkfifo(fifo)
    reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
    rig.extra["STRESS_LOG_PIPE"] = "1"
    try:
        rig.start()
    finally:
        os.close(reader)
    rig.paths[2].unlink()
    rig.wait(T, 2)
    atomic(rig.paths[2], data)
    rig.wait([], INTERVAL)
    assert rig.proc.poll() is None


def test_26_clock(rig):
    """Separate wall-clock approval expiry from elapsed-time probe deadlines."""
    rig.start()
    for shift in (3600, -3600, 0):
        rig.clock(shift, 0)
        time.sleep(0.6)
        assert rig.sample()[3] == 200
    assert len(rig.event([])) == 1
    p = rig.paths[2]
    doc = json.loads(p.read_bytes())
    atomic(
        p,
        json.dumps(
            {
                **doc,
                "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            }
        ).encode(),
    )
    time.sleep(0.6)
    rig.cycle(lambda: rig.clock(3600, 0), lambda: rig.clock(-3600, 0))


def test_27_workers(rig):
    """Compare the health reports of two active workers."""
    rig.start(workers=2)
    deadline = time.monotonic() + 4
    while len(rig.event([])) < 2 and time.monotonic() < deadline:
        time.sleep(0.01)
    initial = {e["pid"] for e in rig.event([])}
    p = rig.paths[2]
    data = p.read_bytes()
    lock = locking_process(rig.db)
    for change, want in (
        (p.unlink, T),
        (lambda: atomic(p, data), []),
        (lambda: lock.__enter__(), A),
        (lambda: lock.__exit__(None, None, None), []),
    ):
        idx = len(rig.logs())
        start = time.monotonic()
        change()
        observed = set()
        while time.monotonic() - start < 2 * INTERVAL:
            observed = {e["pid"] for e in rig.logs()[idx:] if e.get("reasons") == want}
            if observed == initial and len(observed) == 2:
                break
            time.sleep(0.005)
        assert len(observed) == 2 and observed == initial
        rig.edges.append([want, 1000 * (time.monotonic() - start)])
        rig.wait(want, 1)


def test_28_pressure(rig):
    """Check health freshness under resource pressure."""
    rig.start()
    cpu = min(os.sched_getaffinity(0))
    pid = rig.children()[0]
    import resource

    address_space = int(Path(f"/proc/{pid}/statm").read_text().split()[0]) * os.sysconf(
        "SC_PAGE_SIZE"
    )
    _, hard = resource.prlimit(pid, resource.RLIMIT_AS)
    resource.prlimit(pid, resource.RLIMIT_AS, (address_space + 32 * 2**20, hard))
    os.sched_setaffinity(pid, {cpu})
    stress = []
    try:
        for _ in range(2):
            stress.append(
                subprocess.Popen(
                    [
                        "taskset",
                        "-c",
                        str(cpu),
                        sys.executable,
                        "-c",
                        "a=bytearray(80*1024*1024)\nwhile True: a[0]=(a[0]+1)%256",
                    ]
                )
            )
        for _ in range(20):
            assert rig.sample()[3] == 200
        os.kill(pid, signal.SIGUSR2)
        rig.wait(H, 1.5)
        assert rig.event(H)
    finally:
        for p in stress:
            p.terminate()
            p.wait()
    rig.stop()
    rig.start()


@pytest.fixture(scope="session")
def probe_binary(tmp_path_factory):
    """Compile the local probe generator once for the load scenarios."""
    probe = tmp_path_factory.mktemp("health-probe") / "probe"
    subprocess.run(
        ["go", "build", "-o", probe, Path(__file__).with_name("probe.go")],
        check=True,
    )
    return probe


def flood(rig, count, work, probe_binary):
    """Run concurrent probes and workload callbacks and measure latency and memory growth."""
    raw = rig.root / "flood.jsonl"
    pids = [
        i
        for i in rig.children()
        if "services.health_listener"
        not in Path(f"/proc/{i}/cmdline").read_bytes().decode(errors="replace")
    ]

    def rss():
        """Sum resident memory for the processes under observation."""
        return sum(
            int(Path(f"/proc/{pid}/statm").read_text().split()[1])
            * os.sysconf("SC_PAGE_SIZE")
            / 2**20
            for pid in pids
        )

    initial = rss()
    with subprocess.Popen(
        [
            probe_binary,
            str(rig.health_port or rig.port),
            str(raw),
            str(count),
        ]
    ) as p:
        work(p)
        assert p.wait(80) == 0
    final = rss()
    samples = [json.loads(entry) for entry in raw.read_text().splitlines()]
    delays = sorted(s["Latency"] for s in samples)
    bad = sum(not s["Valid"] for s in samples)
    rig.extra_metrics = dict(
        flood_count=len(samples),
        flood_p50=delays[len(delays) // 2],
        flood_p99=delays[math.ceil(0.99 * len(delays)) - 1],
        flood_max=max(delays),
        flood_wrong=bad,
        rss_delta_mib=round(final - initial, 2),
    )
    assert len(samples) == count and bad == 0
    assert rig.extra_metrics["flood_p99"] < 50 and final - initial < 64


def test_23_sustained(rig, probe_binary):
    """Measure health responses while documents render continuously."""
    rig.health_port = port()
    rig.extra["HEALTH_PORT"] = str(rig.health_port)
    rig.start(recycle=200000)
    data = bodies()
    for body in data:
        assert post(rig, body)[0] == 200

    def render(process):
        """Alternate document requests while the probe process runs."""
        i = 0
        while process.poll() is None:
            assert post(rig, data[i % 2])[0] == 200
            i += 1
        assert i >= 2

    flood(rig, 120000, render, probe_binary)


def test_24_all_busy(rig, probe_binary):
    """Check probe latency and admission control when both workers are busy."""
    rig.health_port = port()
    rig.extra["HEALTH_PORT"] = str(rig.health_port)
    rig.start(workers=2, recycle=200000)
    data = bodies()
    gate = rig.root / "render.fifo"
    os.mkfifo(gate)
    with ThreadPoolExecutor(8) as pool:
        jobs = []
        try:
            end = time.monotonic() + 4
            while len(list(rig.root.glob("entered-*"))) < 2 and time.monotonic() < end:
                # Admission is per worker. The same process may receive several
                # consecutive calls, so a busy response frees a client slot.
                if sum(not job.done() for job in jobs) < 8:
                    jobs.append(pool.submit(post, rig, data[len(jobs) % 2]))
                time.sleep(0.02)
            assert len(list(rig.root.glob("entered-*"))) == 2
            assert json.loads(post(rig, data[0])[1])["errorCode"] == "SERVICE_BUSY"

            def render(process):
                """Drive concurrent renders and distinguish successful responses from busy
                rejections.
                """
                # Release both blocked renderers into their real PDF workloads during the flood.
                time.sleep(0.1)
                with gate.open("wb", buffering=0) as f:
                    f.write(b"xx")
                gate.unlink()
                responses = [job.result() for job in jobs]
                assert sum(status == 200 for status, _ in responses) >= 2
                for status, body in responses:
                    if status != 200:
                        assert status == 503 and json.loads(body)["errorCode"] == "SERVICE_BUSY"

            flood(rig, 6000, render, probe_binary)
        finally:
            if gate.exists():
                fd = os.open(gate, os.O_RDWR | os.O_NONBLOCK)
                os.write(fd, b"xx")
                os.close(fd)
                gate.unlink()


def test_repeat_intervals(rig):
    """Check the interval between reminders for an unchanged dependency failure."""
    rig.start()
    p = rig.paths[2]
    data = p.read_bytes()
    rig.transition(p.unlink, T, 2)
    assert len(rig.event(T)) == 1
    rig.clock(0, 61)
    rig.wait(T, 0.5)
    assert len(rig.event(T)) == 2
    begin = time.monotonic()
    while time.monotonic() - begin < 60.3:
        assert rig.sample()[4] == T
        time.sleep(0.1)
    assert len(rig.event(T)) == 3
    rig.transition(lambda: atomic(p, data), (), 0.5)
