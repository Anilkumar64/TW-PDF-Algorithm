"""Protect both delivery formats and verify that cached mappings are private to a render."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

ROUTES = ("/generate-pdf", "/generate-pdf-base64")


@pytest.mark.parametrize("route", ROUTES)
@pytest.mark.parametrize("status", [200, 401, 422])
def test_document_response_policy(client, route, status):
    """Keep MIME types explicit and disable caching on document and error responses."""
    body = json.loads((Path(__file__).parent / "fixtures/kfs.json").read_bytes())
    if status == 422:
        body.pop("repaymentSchedule")
    headers = {"X-API-Key": ""} if status == 401 else {}
    response = client.post(route, params={"language": "telugu"}, json=body, headers=headers)
    assert response.status_code == status
    expected = "application/pdf" if status == 200 and route == ROUTES[0] else "application/json"
    assert response.headers["content-type"] == expected
    assert response.headers["cache-control"] == "no-store"
    assert response.headers.get("x-content-type-options") == "nosniff"


@pytest.mark.parametrize("kind,single", [
    ("TW_KFS", False), ("TW_APPLICATION_FORM", False), ("TW_APPLICATION_FORM", True)
])
def test_private_mapping(client, kind, single):
    """Prevent per-request field annotations from reaching a subsequent borrower."""
    templates = client.app.state.templates
    _, first = templates.resolve(kind, "hindi", single)
    pristine = deepcopy(first)
    next(iter(first["fields"].values()))["marker"] = "synthetic"
    _, second = templates.resolve(kind, "hindi", single)
    assert second == pristine
