"""Focused lifecycle checks for the SQLite readiness probe."""

import sqlite3
from unittest.mock import Mock

import pytest

from services import audit


def test_missing_database_skips_unrelated_sync(tmp_path, monkeypatch):
    """An unavailable database must fail without waiting for a storage flush."""
    sink = audit.DatabaseSink(str(tmp_path / "missing.db"))
    sync = Mock()
    monkeypatch.setattr(audit.os, "fsync", sync)
    with pytest.raises(PermissionError):
        sink.probe()
    sync.assert_not_called()


def test_storage_failure_still_blocks_readiness(tmp_path, monkeypatch):
    """A successful rollback cannot hide a failed volume sync."""
    sink = audit.DatabaseSink(str(tmp_path / "audit.db"))
    sink.initialize(1)
    monkeypatch.setattr(audit.os, "fsync", Mock(side_effect=OSError("sync")))
    with pytest.raises(OSError, match="sync"):
        sink.probe()
    with audit.closing(sink.connect()) as db:
        assert db.execute("PRAGMA busy_timeout").fetchone() == (250,)
        assert db.execute("SELECT count(*) FROM pdf_audit").fetchone() == (0,)


def test_partial_connection_closed(tmp_path, monkeypatch):
    """A setup failure before return must release the connection immediately."""
    path = tmp_path / "audit.db"
    path.touch()
    db = Mock()
    db.execute.side_effect = sqlite3.OperationalError("pragma")
    monkeypatch.setattr(audit.sqlite3, "connect", lambda *a, **kw: db)
    with pytest.raises(sqlite3.OperationalError):
        audit.DatabaseSink(str(path)).connect()
    db.close.assert_called_once_with()
