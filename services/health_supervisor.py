"""Gunicorn master hooks for the optional independent probe listener."""

import os
import socket
import subprocess
import sys
import tempfile


def on_starting(server):
    """Prepare the optional probe listener when the Gunicorn master starts."""
    port = os.getenv("HEALTH_PORT")
    if not port:
        return
    listener = socket.create_server((os.getenv("HOST", "0.0.0.0"), int(port)))
    listener.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        server.probe_directory = tempfile.TemporaryDirectory(prefix="pdf-health-")
        directory = server.probe_directory.name
        os.environ["_PDF_HEALTH_DIRECTORY"] = directory
        server.probe_process = subprocess.Popen(
            [
                sys.executable,
                "-m",
                "services.health_listener",
                str(listener.fileno()),
                directory,
                str(os.getpid()),
                str(server.cfg.workers),
            ],
            pass_fds=(listener.fileno(),),
        )
    finally:
        listener.close()


def on_exit(server):
    """Clean up the listener and its working directory on master shutdown."""
    process = getattr(server, "probe_process", None)
    if process is not None:
        process.terminate()
        process.wait(timeout=5)
        server.probe_directory.cleanup()


def child_exit(server, worker):
    """Remove the departed worker's heartbeat from the probe directory."""
    directory = getattr(server, "probe_directory", None)
    if directory:
        from pathlib import Path

        (Path(directory.name) / str(worker.pid)).unlink(missing_ok=True)
