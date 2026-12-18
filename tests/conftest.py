from datetime import UTC, datetime, timedelta
from hashlib import sha256
import json
import os
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import main
from api import lifecycle
from services.template_manager import TemplateManager


@pytest.fixture(scope="session")
def approved_root(tmp_path_factory):
    """Create temporary approval receipts matching the test templates and field maps."""
    root = tmp_path_factory.mktemp("approved")
    base = Path(main.__file__).parent
    for sub in ("config", "templates"):
        shutil.copytree(base / sub, root / sub, copy_function=os.link)
    for mapping in root.rglob("*_fields.json"):
        approval = mapping.with_name(mapping.name.replace("_fields.", "_approval."))
        # Never overwrite a real approval via a test fixture's hard link.
        approval.unlink(missing_ok=True)
        metadata = json.loads(mapping.read_bytes())
        record = dict(
            reviewer="synthetic test fixture",
            template_sha256=metadata["template_sha256"],
            mapping_sha256=sha256(mapping.read_bytes()).hexdigest(),
            expires_at=(datetime.now(UTC) + timedelta(days=1)).isoformat(),
        )
        approval.write_text(json.dumps(record))
    return root


@pytest.fixture(scope="module")
def client(tmp_path_factory, approved_root):
    """Run the API with synthetic credentials, approved templates and an isolated audit database."""
    with pytest.MonkeyPatch.context() as env:
        env.setenv("PDF_AUDIT_ENABLED", "1")
        env.setenv("APP_ENV", "production")
        env.setenv("PDF_API_KEY", "test")
        env.setenv("PDF_AUDIT_BACKEND", "local")
        env.setenv("PDF_AUDIT_DB", str(tmp_path_factory.mktemp("audit") / "events.db"))
        env.setenv("PDF_AUDIT_HMAC_KEY", "x" * 32)
        env.setattr(lifecycle, "TemplateManager", lambda: TemplateManager(approved_root))
        with TestClient(main.app, headers={"X-API-Key": "test"}) as api:
            yield api
