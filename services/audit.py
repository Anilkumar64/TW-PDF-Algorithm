"""Shared event signing and local development audit sinks."""

from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
import fcntl
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import tempfile
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from settings import ConfigurationError


def canonical(value):
    """Serialize audit data deterministically so key order cannot change the signature."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def signature(key, value):
    """Compute the HMAC-SHA256 digest of the canonical audit data."""
    return hmac.new(key, canonical(value).encode(), hashlib.sha256).hexdigest()


class AuditSink(Protocol):
    # Deliver one audit event or raise an error if delivery fails.
    def write(self, event: dict) -> None: ...
    # Check sink availability without retaining a customer event.
    def probe(self) -> None: ...


class DatabaseSink:
    """SQLite store for explicit local paths, including the isolated test suite."""

    insert = "INSERT INTO pdf_audit(trace_id,timestamp,event) VALUES (?,?,?)"

    def __init__(self, path):
        self.path = path
        self.pending_initialization = None

    def connect(self):
        """Open the existing local audit file with bounded lock waits."""
        if not os.access(self.path, os.W_OK):
            raise PermissionError("Audit database is not writable")
        uri = Path(self.path).absolute().as_uri() + "?mode=rw"
        db = sqlite3.connect(uri, uri=True, timeout=0.25)
        try:
            # sqlite3.connect(timeout=0.25) already sets the 250 ms busy timeout.
            db.execute("PRAGMA synchronous=FULL")
        except sqlite3.Error:
            db.close()
            raise
        return db

    def initialize(self, days):
        """Prepare the audit schema and apply the event retention window."""
        with ExitStack() as stack:
            # Serialize WAL initialization across concurrently booting workers.
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
            stack.callback(os.close, fd)
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.fchmod(fd, 0o600)
            db = stack.enter_context(closing(self.connect()))
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise OSError("SQLite WAL required")
            db.execute(
                "CREATE TABLE IF NOT EXISTS pdf_audit(trace_id TEXT PRIMARY KEY,timestamp TEXT NOT NULL,event TEXT NOT NULL)"
            )
            db.execute(
                "CREATE INDEX IF NOT EXISTS pdf_audit_timestamp ON pdf_audit(timestamp)"
            )
            cutoff = (datetime.now(UTC) - timedelta(days=days)).isoformat()
            db.execute(
                "DELETE FROM pdf_audit WHERE timestamp < ?",
                (cutoff,),
            )
            db.commit()

    def probe(self):
        """Retry deferred initialization and check the selected database for availability."""
        if self.pending_initialization is not None:
            self.initialize(self.pending_initialization)
            self.pending_initialization = None
        # Reject missing or locked stores before doing unrelated volume I/O.
        with closing(self.connect()) as db:
            db.execute(
                self.insert, (uuid4().hex, datetime.now(UTC).isoformat(), "{}")
            )
            db.rollback()
        # A rollback alone can fit entirely in the page cache on a full volume.
        with tempfile.TemporaryFile(dir=Path(self.path).parent) as f:
            f.write(bytes(4096))
            f.flush()
            os.fsync(f.fileno())

    def write(self, event):
        """Persist a single audit event using the configured database connection."""
        with closing(self.connect()) as db:
            db.execute(
                self.insert, (event["trace_id"], event["timestamp"], canonical(event))
            )
            db.commit()


class DevelopmentLogSink:
    def write(self, event):
        """Emit the canonical event to the development logger."""
        logging.getLogger("uvicorn.error").info(canonical(event))

    def probe(self):
        """Skip database checks for the development logger."""
        pass


def configured_sink(production) -> AuditSink:
    """Validate retention and select a database sink or the development-only logger."""
    path = os.getenv("PDF_AUDIT_DB")
    try:
        days = int(os.getenv("PDF_AUDIT_RETENTION_DAYS", "90"))
        if not 1 <= days <= 36500:
            raise ValueError
    except ValueError:
        raise ConfigurationError("PDF_AUDIT_RETENTION_DAYS must be an integer from 1 to 36500.") from None
    if path:
        sink = DatabaseSink(path)
        try:
            sink.initialize(days)
        except (OSError, sqlite3.Error):
            sink.pending_initialization = days
        return sink
    if production:
        raise ConfigurationError("Set PDF_AUDIT_DB for local auditing.")
    return DevelopmentLogSink()
