"""Keep operational snapshots and request-specific diagnostics out of HTTP caches."""

import pytest


@pytest.mark.parametrize("path", ["/health", "/ready"])
@pytest.mark.parametrize("down", [False, True])
def test_live_status_is_not_cacheable(client, path, down, monkeypatch):
    """Require live status responses to disable caching in both healthy and unhealthy states."""
    if down:
        monkeypatch.setattr(client.app.state.health, "stopping", True)
    response = client.get(path)
    assert response.status_code == (503 if down else 200)
    assert response.headers.get("cache-control") == "no-store"


@pytest.mark.parametrize("path,status", [("/ready", 401), ("/missing", 404), ("/generate-pdf", 405)])
def test_http_errors_are_not_cacheable(client, path, status):
    """Require HTTP errors to disable caching and follow the trace policy."""
    response = client.get(path, headers={"X-API-Key": ""})
    assert response.status_code == status
    assert response.json()["traceId"] == response.headers["x-trace-id"]
    if status == 405:
        assert "POST" in response.headers["allow"]
    assert response.headers.get("cache-control") == "no-store"
