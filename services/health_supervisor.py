"""Gunicorn master hooks for the optional independent probe listener."""

import logging
import os
import re
import signal
import time
from collections import deque
from gunicorn.errors import HaltServer
from pathlib import Path
import socket
import subprocess
import sys
import tempfile


# Cold imports can take longer than a normal heartbeat interval on shared CPUs.
LISTENER_STARTUP_SECONDS = 45
LISTENER_STALL_SECONDS = 5


def _start_listener(listener, directory, workers):
    """Launch the health listener with its bound socket and restricted environment."""
    fd = listener.fileno()
    if fd < 0 or workers < 1:
        raise ValueError("Invalid listener or worker count")
    # Keep the virtualenv interpreter path and exclude API keys, database
    # credentials and Python environment overrides from the listener.
    interpreter = Path(sys.executable)
    if not interpreter.is_absolute() or not interpreter.is_file():
        raise RuntimeError("Invalid health listener interpreter")
    return subprocess.Popen(
        [
            interpreter,
            "-B",
            "-E",
            "-s",
            "-m",
            "services.health_listener",
            str(fd),
            directory,
            str(os.getpid()),
            str(workers),
        ],
        cwd=Path(__file__).resolve().parents[1],
        env={
            key: os.environ[key]
            for key in ("HEALTH_REFRESH_SECONDS", "PDF_SERVICE_RELEASE")
            if key in os.environ
        },
        pass_fds=(fd,),
    )


def post_fork(server, worker):
    """Arrange a graceful SIGTERM if the Linux master disappears unexpectedly."""
    # Rendering competes with the refresher each time a stat or audit call
    # releases the GIL. Bound the normal Python scheduling quantum per worker.
    sys.setswitchinterval(min(sys.getswitchinterval(), 0.001))
    if sys.platform == "linux":
        import ctypes

        # PR_SET_PDEATHSIG is reset on fork. Arm it in each worker, then
        # close the race if the parent exited before the call.
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(1, signal.SIGTERM, 0, 0, 0) != 0:
            raise OSError(ctypes.get_errno(), "Cannot monitor worker parent")
        if os.getppid() != worker.ppid:
            raise SystemExit(1)


def _launch(server, host, port):
    """Bind a fresh socket so workers never inherit the listener descriptor."""
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.create_server((host, port), family=family) as listener:
        listener.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        directory = server.probe_directory.name
        # A replacement must publish its own first heartbeat.
        (Path(directory) / "listener").unlink(missing_ok=True)
        server.probe_process = _start_listener(listener, directory, server.cfg.workers)
        server.probe_seen = time.monotonic()
        server.probe_stamp = None
        server.probe_started = False


def _supervise(server, host, port):
    """Replace lost or stalled listeners with bounded retries on the master thread."""
    process = server.probe_process
    now = time.monotonic()
    if process.poll() is None:
        try:
            stamp = (Path(server.probe_directory.name) / "listener").stat().st_mtime_ns
        except OSError:
            stamp = None
        if stamp is not None and stamp != server.probe_stamp:
            server.probe_started = True
            server.probe_stamp, server.probe_seen = stamp, now
        timeout = LISTENER_STALL_SECONDS if server.probe_started else LISTENER_STARTUP_SECONDS
        if now - server.probe_seen < timeout:
            return
        process.kill()
        process.wait(timeout=2)
    attempts = server.probe_restarts
    while attempts and now - attempts[0] >= 60:
        attempts.popleft()
    if len(attempts) >= 3:
        raise HaltServer("Health listener restart budget exhausted", 1)
    attempts.append(now)
    server.log.warning("Replacing unavailable health listener pid=%s", process.pid)
    try:
        _launch(server, host, port)
    except OSError as exc:
        raise HaltServer("Health listener could not rebind", 1) from exc


def _reclaim_abandoned(prefix):
    """On restart remove only private registries whose master is confirmed gone."""
    for path in Path(tempfile.gettempdir()).glob(prefix + "*"):
        match = re.fullmatch(r"([1-9][0-9]{0,8})-[a-z0-9_]{8}", path.name[len(prefix):])
        if not match:
            continue
        try:
            try:
                os.kill(int(match[1]), 0)
            except ProcessLookupError:
                pass  # The recorded master no longer exists in this PID namespace.
            else:
                continue
            fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW)
            try:
                owner = os.fstat(fd)
                if owner.st_uid != os.getuid() or owner.st_mode & 0o077:
                    continue
                with os.scandir(fd) as entries:
                    files = list(entries)
                if not all(
                    re.fullmatch(r"listener|[0-9]+(?:[.]tmp)?", entry.name)
                    and entry.is_file(follow_symlinks=False)
                    for entry in files
                ):
                    continue
                for entry in files:
                    os.unlink(entry.name, dir_fd=fd)
                path.rmdir()
            finally:
                os.close(fd)
        except FileNotFoundError:
            continue  # Another startup has already reclaimed this registry.
        except OSError as exc:
            logging.getLogger("gunicorn.error").warning(
                "Skipped unavailable heartbeat registry (%s)", type(exc).__name__
            )


def on_starting(server):
    """Supervise the listener on Gunicorn's regular master maintenance tick."""
    port = os.getenv("HEALTH_PORT")
    if not port:
        return
    port = int(port)
    host = os.getenv("HOST", "0.0.0.0").strip("[]")
    # Worker interpreter shutdown runs inherited weakref finalizers. Only
    # the master may remove this directory, explicitly in on_exit.
    namespace = os.stat("/proc/self/ns/pid").st_ino
    prefix = f"pdf-health-v1-{os.getuid()}-{namespace}-{port}-"
    server.probe_directory = tempfile.TemporaryDirectory(
        prefix=f"{prefix}{os.getpid()}-", delete=False
    )
    os.environ["_PDF_HEALTH_DIRECTORY"] = server.probe_directory.name
    server.probe_restarts = deque()
    try:
        _launch(server, host, port)
    except Exception:
        server.probe_directory.cleanup()
        raise
    _reclaim_abandoned(prefix)
    # Gunicorn 27 reaps non-worker children without dispatching child_exit.
    # Chain this instance's maintenance call rather than fork with a watchdog thread.
    manage_workers = server.manage_workers

    def maintain():
        """Check the listener after normal worker maintenance."""
        manage_workers()
        _supervise(server, host, port)

    server.manage_workers = maintain


def on_exit(server):
    """Reap the listener even when it stopped responding to termination."""
    process = getattr(server, "probe_process", None)
    if process is not None:
        try:
            process.terminate()
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=2)
        finally:
            server.probe_directory.cleanup()


def child_exit(server, worker):
    """Remove the departed worker's heartbeat from the probe directory."""
    directory = getattr(server, "probe_directory", None)
    if directory:
        (Path(directory.name) / str(worker.pid)).unlink(missing_ok=True)
