"""Exercise listener supervision without signalling real application workers."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import os
import subprocess
import sys

from gunicorn.errors import HaltServer
import pytest

from services import health_supervisor as guard


@pytest.fixture
def master(monkeypatch):
    """Use a real ephemeral bind and simulated listener processes."""
    monkeypatch.setenv("HEALTH_PORT", "0")
    monkeypatch.setenv("HOST", "127.0.0.1")
    monkeypatch.setenv("_PDF_HEALTH_DIRECTORY", "")
    monkeypatch.setattr(guard, "_start_listener", lambda *args: Mock(**{"poll.return_value": None}))
    server = SimpleNamespace(cfg=SimpleNamespace(workers=1), log=Mock(), manage_workers=Mock())
    guard.on_starting(server)
    directory = Path(server.probe_directory.name)
    try:
        yield server, directory
    finally:
        guard.on_exit(server)
        assert not directory.exists()


def test_restart_budget(master):
    """Bound repeated failure and preserve normal worker maintenance."""
    server, _ = master
    for _ in range(3):
        old = server.probe_process
        old.poll.return_value = 1
        server.manage_workers()
        assert server.probe_process is not old
    server.probe_process.poll.return_value = 1
    with pytest.raises(HaltServer):
        server.manage_workers()


def test_stall_and_progress(master):
    """A changed heartbeat rescues a late tick, a frozen one forces replacement."""
    server, directory = master
    process = server.probe_process
    server.probe_seen -= 10
    (directory / "listener").touch()
    server.manage_workers()
    process.kill.assert_not_called()
    server.probe_seen -= 10
    server.manage_workers()
    process.kill.assert_called_once()
    assert server.probe_process is not process


@pytest.mark.skipif(not hasattr(os, "fork"), reason="Gunicorn fork semantics")
def test_worker_exit_keeps_registry():
    """Run inherited interpreter finalizers in a dedicated subprocess."""
    program = """
from types import SimpleNamespace
from pathlib import Path
import os, sys
from services import health_supervisor as guard
guard._start_listener = lambda *args: None
server = SimpleNamespace(cfg=SimpleNamespace(workers=1), manage_workers=lambda: None)
guard.on_starting(server)
pid = os.fork()
if not pid:
    sys.exit(0)
assert os.waitpid(pid, 0)[1] == 0
assert Path(server.probe_directory.name).is_dir()
server.probe_directory.cleanup()
"""
    subprocess.run(
        [sys.executable, "-B", "-c", program],
        cwd=Path(__file__).resolve().parents[1],
        env={"HOST": "127.0.0.1", "HEALTH_PORT": "0"},
        timeout=10,
        check=True,
    )


def test_cold_listener_has_bounded_startup_grace(master):
    """Wait for cold imports, but replace a child that never publishes."""
    server, _ = master
    process = server.probe_process
    server.probe_seen -= 20
    server.manage_workers()
    process.kill.assert_not_called()
    server.probe_seen -= guard.LISTENER_STARTUP_SECONDS
    server.manage_workers()
    process.kill.assert_called_once()


def test_replacement_requires_fresh_heartbeat(master):
    """A dead listener's heartbeat cannot shorten its successor's grace period."""
    server, directory = master
    heartbeat = directory / "listener"
    heartbeat.touch()
    server.manage_workers()
    server.probe_process.poll.return_value = 1
    server.manage_workers()
    successor = server.probe_process
    assert not heartbeat.exists()
    server.probe_seen -= 10
    server.manage_workers()
    successor.kill.assert_not_called()
    heartbeat.touch()
    server.manage_workers()
    heartbeat.unlink()
    server.probe_seen -= guard.LISTENER_STALL_SECONDS + 1
    server.manage_workers()
    successor.kill.assert_called_once()
