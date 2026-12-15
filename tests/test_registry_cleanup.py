"""Protect live masters and unrelated files during startup recovery."""
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from services.health_supervisor import _reclaim_abandoned


def test_only_abandoned_private_registries_removed(tmp_path, monkeypatch):
    """Recover a dead process's files without touching foreign entries or links."""
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    assert child.wait(timeout=5) == 0
    prefix = "pdf-health-v1-test-"

    def registry(pid=child.pid, scope=prefix):
        path = Path(tempfile.mkdtemp(prefix=f"{scope}{pid}-"))
        for name in ("listener", "123", "456.tmp"):
            (path / name).touch()
        return path

    old = registry()
    live = registry(os.getpid())
    foreign = registry(scope=prefix + "different-")
    shared = registry()
    shared.chmod(0o755)
    extra = registry()
    (extra / "unrelated").touch()
    linked = registry()
    (linked / "999").symlink_to(live / "listener")
    alias = tmp_path / f"{prefix}{child.pid}-abcdefgh"
    alias.symlink_to(live, target_is_directory=True)
    _reclaim_abandoned(prefix)
    assert not old.exists()
    for path in (live, foreign, shared, extra, linked, alias):
        assert (path / "listener").is_file()
    assert (extra / "unrelated").exists() and (linked / "999").is_symlink()
