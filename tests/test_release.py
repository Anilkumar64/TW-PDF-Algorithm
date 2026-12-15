"""Local release contracts. All credentials and resources are synthetic."""

import asyncio
import hashlib
import json
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace


from services.health import Health
from services.health_listener import Listener
from services.resource_monitor import ResourceMonitor, stamp
from services.template_manager import REGIONAL_LANGUAGES


def registry():
    """Build a synthetic registry of ready regional templates."""
    ready = dict.fromkeys(REGIONAL_LANGUAGES, "READY")
    return {
        "TW_KFS": {"availability": dict(ready)},
        "TW_TERMS": {"availability": {**ready, "english": "READY"}},
        "TW_TOP_UP": {"availability": {**ready, "english": "READY"}},
        "TW_APPLICATION_FORM": {
            "availability": dict(ready),
            "applicantOnlyAvailability": dict(ready),
        },
    }


def make_health():
    """Create a worker health object with controlled test dependencies."""
    h = Health(SimpleNamespace(wall_now=lambda: None), None, "synthetic", 0.5)
    h.monitor.registry = lambda now: registry()
    h.refresh()
    return h


def test_readiness_is_one_completed_generation():
    """Verify that readiness pairs status and template availability from one completed refresh."""
    health = make_health()
    before = health.registry
    pending = registry()
    pending["TW_KFS"]["availability"]["hindi"] = "MAPPING_NOT_VERIFIED"
    pending["TW_KFS"]["resources"] = {"hindi": {"diagnostic": "fixture"}}
    health.monitor.registry = lambda now: pending
    entered, release = Event(), Event()

    def probe():
        """Pause the dependency check while the previous snapshot is read."""
        entered.set()
        assert release.wait(3)

    health.sink = SimpleNamespace(probe=probe)
    thread = Thread(target=health.refresh)
    thread.start()
    try:
        assert entered.wait(3)
        assert health.snapshot["status"] == "UP"
        assert health.registry is before
    finally:
        release.set()
        thread.join(4)
    assert not thread.is_alive()
    assert health.snapshot["reasons"] == ["TEMPLATE_UNAVAILABLE"]
    assert health.registry is pending


def test_failed_refresh_cannot_reuse_previous_registry():
    """Ensure a failed refresh cannot advertise the previous registry as current."""
    health = make_health()

    def unavailable(now):
        """Simulate an exception while collecting resource availability."""
        raise OSError()

    health.monitor.registry = unavailable
    health.refresh()
    assert health.snapshot["reasons"] == ["CONFIG_INVALID"]
    assert health.registry == {}


def test_refresh_age_includes_dependency_work(monkeypatch):
    """Include dependency probe time in the age of a health snapshot."""
    now = [1.0]
    monkeypatch.setattr("services.health.monotonic", lambda: now[0])
    health = make_health()
    health.sink = SimpleNamespace(probe=lambda: now.__setitem__(0, 3.0))
    health.refresh()
    assert health.snapshot["reasons"] == ["HEALTH_STATE_STALE"]


def test_listener_expires_if_polling_stops(tmp_path, monkeypatch):
    """Expire a cached healthy listener response when polling stops."""
    import services.health_listener as module

    clock = [1.0]
    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: clock[0]))
    monkeypatch.setenv("HEALTH_REFRESH_SECONDS", "0.5")
    listener = Listener(tmp_path, 1, 1)
    listener.children = tmp_path / "children"
    listener.children.write_text("2222222")
    (tmp_path / "2222222").write_text("[1, []]")
    listener.poll()
    assert listener.status == 200
    clock[0] = 3.0
    messages = []

    async def send(message):
        """Collect the response sent after the cached health result expires."""
        messages.append(message)

    asyncio.run(
        listener({"type": "http", "path": "/health", "method": "GET"}, None, send)
    )
    assert messages[0]["status"] == 503
    assert json.loads(messages[1]["body"])["reasons"] == ["HEALTH_STATE_STALE"]


def test_resource_validation_child_has_only_policy(tmp_path, monkeypatch):
    """Verify the resource checker subprocess receives only its required configuration."""
    monkeypatch.setenv("PDF_API_KEY", "synthetic")
    paths = [tmp_path / name for name in ("blank.pdf", "mapping.json", "approval.json")]
    paths[0].write_bytes(b"fixture")
    paths[1].write_text(
        json.dumps({"template_sha256": hashlib.sha256(b"fixture").hexdigest()})
    )
    manager = SimpleNamespace(root=tmp_path, require_approval=False, validated_pairs={})
    calls = []

    def child(command, **kwargs):
        """Capture the subprocess environment without launching the validator."""
        calls.append(kwargs.get("env"))
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr("services.resource_monitor.subprocess.run", child)
    assert ResourceMonitor(manager).inspect(
        ("TW_KFS", "hindi", False), paths, stamp(paths)
    )[2]
    assert calls == [{"REQUIRE_TEMPLATE_APPROVAL": "0"}]


def test_exec_healthcheck_and_locked_workflow():
    """Check the health probe command and pinned workflow installation steps."""
    root = Path(__file__).resolve().parents[1]
    workflow = (root / ".github/workflows/service.yml").read_text()
    assert "--require-hashes -r requirements.lock -r requirements-ci.lock" in workflow
    line = next(
        entry
        for entry in (root / "Dockerfile").read_text().splitlines()
        if entry.startswith("HEALTHCHECK ")
    )
    assert json.loads(line.split(" CMD ", 1)[1])[:2] == ["python", "-c"]


def test_server_entrypoint(monkeypatch):
    """Inspect Gunicorn startup arguments without starting a server."""
    import runpy
    import sys
    import dotenv
    import gunicorn.app.wsgiapp as gunicorn
    import server

    monkeypatch.setattr(dotenv, "load_dotenv", lambda **kw: None)
    monkeypatch.setenv("HOST", "localhost")
    monkeypatch.setenv("PORT", "8123")
    monkeypatch.setenv("WEB_CONCURRENCY", "2")
    monkeypatch.setattr(sys, "argv", ["server.py"])
    calls = []
    monkeypatch.setattr(gunicorn, "run", lambda: calls.append(sys.argv[:]))
    runpy.run_path(server.__file__, run_name="__main__")
    (args,) = calls
    assert args[args.index("--bind") + 1] == "localhost:8123"
    assert args[args.index("--workers") + 1] == "2"
    assert args[-1] == "main:app"


def test_numeric_configuration(monkeypatch, caplog):
    """Verify numeric setting bounds and safe configuration diagnostics."""
    from settings import ConfigurationError, positive
    import pytest

    for value in ("0", "4", "SYNTHETIC_BAD_VALUE"):
        monkeypatch.setenv("TEST_CAP", value)
        with pytest.raises(ConfigurationError):
            positive("TEST_CAP", 1, 1, 3)
    assert "SYNTHETIC_BAD_VALUE" not in caplog.text
    for value in ("1", "3"):
        monkeypatch.setenv("TEST_CAP", value)
        assert positive("TEST_CAP", 1, 1, 3) == int(value)


def test_startup_rejects_invalid_settings(monkeypatch, caplog):
    """Check that invalid configuration prevents worker initialization."""
    from api.lifecycle import initialize_worker
    import pytest

    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("PDF_API_KEY", "test-key")
    monkeypatch.setenv("PDF_AUDIT_ENABLED", "0")
    for name, value in [
        ("APP_ENV", "unknown"),
        ("PDF_API_KEY", " test-only-marker "),
        ("PDF_AUDIT_ENABLED", "unknown"),
        ("HEALTH_REFRESH_SECONDS", "none"),
        ("HEALTH_REFRESH_SECONDS", "0"),
        ("HEALTH_REFRESH_SECONDS", "NaN"),
    ]:
        with monkeypatch.context() as env:
            env.setenv(name, value)
            with pytest.raises(
                RuntimeError, match="Worker startup configuration failed"
            ):
                initialize_worker(SimpleNamespace(state=SimpleNamespace()))
    assert "test-only-marker" not in caplog.text


def test_private_error_and_body_budget(monkeypatch, caplog):
    """Check error redaction and enforce the body limit across streamed chunks."""
    from api import validation, generation
    from services.errors import DocumentError
    import pytest

    async def chunks():
        """Supply separate chunks that exercise the cumulative byte limit."""
        yield b"123"
        yield b"45"

    monkeypatch.setattr(validation, "MAX_REQUEST_BYTES", 4)
    with pytest.raises(DocumentError) as err:
        asyncio.run(validation.read_body(SimpleNamespace(headers={}, stream=chunks)))
    assert err.value.status == 413
    monkeypatch.setattr(validation, "MAX_REQUEST_BYTES", 5)
    assert asyncio.run(validation.read_body(SimpleNamespace(headers={}, stream=chunks))) == b"12345"
    try:
        raise ValueError("SYNTHETIC_PRIVATE_MARKER")
    except ValueError as exc:
        generation.log_failure("synthetic", "SYNTHETIC_FAILURE", exc)
    assert "SYNTHETIC_PRIVATE_MARKER" not in caplog.text
    assert "SYNTHETIC_FAILURE" in caplog.text


def test_heartbeat_publication(monkeypatch, tmp_path):
    """Check publication of worker state to the heartbeat directory."""
    import os

    monkeypatch.setenv("_PDF_HEALTH_DIRECTORY", str(tmp_path))
    h = make_health()
    path = tmp_path / str(os.getpid())
    assert json.loads(path.read_bytes())[1] == []
    h.record_render_failure()
    assert json.loads(path.read_bytes())[1] == ["RECENT_RENDER_FAILURES"]
    assert not path.with_suffix(".tmp").exists()


def test_listener_lifespan(tmp_path):
    """Exercise startup and shutdown of the dedicated probe listener."""
    listener = Listener(tmp_path, 1, 1)
    listener.children = tmp_path / "workers"
    listener.children.write_text("")
    listener.poll()
    assert listener.status == 503
    assert "HEALTH_STATE_STALE" in json.loads(listener.body)["reasons"]
    listener.children.unlink()
    listener.poll()
    assert "CONFIG_INVALID" in json.loads(listener.body)["reasons"]

    async def exercise():
        """Drive the listener with synthetic ASGI lifecycle events."""
        sent = []
        startup = asyncio.Event()
        count = 0

        async def receive():
            """Deliver startup and shutdown in sequence."""
            nonlocal count
            count += 1
            if count == 1:
                return {"type": "lifespan.startup"}
            await startup.wait()
            return {"type": "lifespan.shutdown"}

        async def send(event):
            """Record lifecycle acknowledgements in delivery order."""
            sent.append(event["type"])

        def poll():
            """Signal that the background polling task has started."""
            startup.set()

        listener.poll = poll
        await asyncio.wait_for(listener({"type": "lifespan"}, receive, send), 2)
        assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]

    asyncio.run(exercise())


def test_mismatched_receipt_and_state_transition(tmp_path):
    """Check health transitions when an approval receipt mismatches its resources."""
    from datetime import UTC, datetime
    from services.resource_monitor import receipt
    import pytest

    approval = dict(
        expires_at="2030-01-01T00:00:00+00:00",
        reviewer="fixture",
        template_sha256="a",
        mapping_sha256="b",
    )
    with pytest.raises(ValueError):
        receipt(json.dumps(approval), "a", "changed")
    paths = [tmp_path / n for n in ("pdf", "map", "review")]
    key = ("TW_KFS", "hindi", False)
    manager = SimpleNamespace(
        paths=lambda *args: paths,
        fingerprints={key: stamp(paths)},
        expires={},
        _cache={key: (1, 2)},
        cached_document_types=lambda: {
            "TW_KFS": {"availability": {"hindi": "READY"}, "resources": {}}
        },
    )
    monitor = ResourceMonitor(manager)
    now = datetime.now(UTC)
    assert monitor.registry(now)["TW_KFS"]["status"] == "READY"
    paths[0].write_bytes(b"unreviewed-fixture")
    assert monitor.registry(now)["TW_KFS"]["status"] == "UNAVAILABLE"
    assert monitor.registry(now)["TW_KFS"]["status"] == "UNAVAILABLE"
    paths[0].unlink()
    assert monitor.registry(now)["TW_KFS"]["status"] == "READY"
