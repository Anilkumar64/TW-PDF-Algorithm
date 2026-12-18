"""Regression coverage for startup, probe isolation and local load testing."""

import argparse
from http.server import BaseHTTPRequestHandler, HTTPServer
import socket
from threading import Thread

import pytest

from scripts.load import local_port, send_pdf
from server import bind_address
from services import health_supervisor


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid",
        "http://localhost.example.invalid",
        "http://localhost@other.invalid",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://127.0.0.1:8000/path",
        "http://localhost?x=y",
        "file:///tmp/example",
        "http://localhost\n",
    ],
)
def test_load_rejects_nonlocal_origins(url):
    """Reject load-test targets outside the supported loopback origins."""
    with pytest.raises(argparse.ArgumentTypeError):
        local_port(url)


def test_load_uses_loopback_without_redirects(monkeypatch):
    """Ensure the load client stays on loopback and does not follow redirects."""
    paths = []

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self):
            """Record each local request and issue a redirect to test the client's behavior."""
            paths.append(self.path)
            self.send_response(307)
            self.send_header("Location", "/other")
            self.end_headers()

    monkeypatch.setenv("PDF_API_KEY", "synthetic-test-key")
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
    with HTTPServer(("127.0.0.1", 0), Redirect) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            port = local_port(f"http://localhost:{server.server_port}/")
            assert send_pdf(port, b"{}") == "HTTP_307"
            assert paths == ["/generate-pdf?language=hindi"]
        finally:
            server.shutdown()
            thread.join()


def test_listener_does_not_inherit_credentials(monkeypatch, tmp_path):
    """Check that listener startup excludes credentials from the child environment."""
    monkeypatch.setenv("PDF_API_KEY", "synthetic-test-key")
    monkeypatch.setenv("PDF_AUDIT_HMAC_KEY", "unused")
    monkeypatch.setenv("HEALTH_REFRESH_SECONDS", "3")
    monkeypatch.delenv("PDF_SERVICE_RELEASE", raising=False)
    monkeypatch.setattr(
        health_supervisor.subprocess, "Popen", lambda cmd, **kw: (cmd, kw)
    )
    with socket.socket() as listener:
        cmd, options = health_supervisor._start_listener(listener, str(tmp_path), 1)
        assert options["env"] == {"HEALTH_REFRESH_SECONDS": "3"}
        assert options["pass_fds"] == (listener.fileno(),)
        assert "services.health_listener" in cmd
        assert "-E" in cmd


def test_bind_address():
    """Check bind address validation and IPv6 formatting."""
    assert bind_address("0.0.0.0", 8000) == "0.0.0.0:8000"
    assert bind_address("::1", 8000) == "[::1]:8000"
    with pytest.raises(ValueError):
        bind_address("--config", 8000)
