"""Durable, append-only generation events. Retention runs at worker startup."""

from contextlib import ExitStack, closing
from datetime import UTC, datetime, timedelta
import fcntl
import hashlib
import hmac
import json
import logging
import os
import sqlite3
import select
import tempfile
from pathlib import Path
from time import monotonic
from psycopg import pq
from typing import Protocol
from uuid import uuid4

import psycopg
from settings import ConfigurationError, positive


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
    def __init__(self, path=None, url=None):
        """Select the insert syntax and probe timeout for the configured database."""
        self.path = path
        self.url = url
        self.probe_timeout = positive("PDF_AUDIT_PROBE_TIMEOUT_MS", 350, maximum=10000) / 1000
        self.pending_initialization = None
        marker = "%s" if url else "?"
        self.insert = (
            "INSERT INTO pdf_audit(trace_id,timestamp,event) VALUES ("
            + ",".join([marker] * 3)
            + ")"
        )

    def connect(self):
        """Open a connection to the configured PostgreSQL or SQLite database."""
        if self.url:
            return psycopg.connect(
                self.url,
                connect_timeout=3,
                options="-c statement_timeout=3000 -c lock_timeout=2000",
            )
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
            if not self.url:
                # Serialize WAL initialization across concurrently booting Gunicorn workers.
                fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600)
                stack.callback(os.close, fd)
                fcntl.flock(fd, fcntl.LOCK_EX)
                os.fchmod(fd, 0o600)
            db = stack.enter_context(closing(self.connect()))
            if self.url:
                # Serialize schema creation and retention across starting replicas.
                db.execute("SELECT pg_advisory_xact_lock(728319507)")
            else:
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
                "DELETE FROM pdf_audit WHERE timestamp < "
                + ("%s" if self.url else "?"),
                (cutoff,),
            )
            db.commit()

    def probe(self):
        """Retry deferred initialization and check the selected database for availability."""
        if self.url:
            self._pg_probe(self.pending_initialization is None)
        if self.pending_initialization is not None:
            self.initialize(self.pending_initialization)
            self.pending_initialization = None
        if not self.url:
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

    def _pg_probe(self, check_table):
        """Probe PostgreSQL within a deadline even if the database stops responding."""
        # libpq's server-side statement timeout cannot fire in a suspended backend.
        # Poll the socket with an absolute client deadline, including startup/TLS.
        deadline = monotonic() + self.probe_timeout
        conn = pq.PGconn.connect_start(self.url.encode())

        def wait(write=False):
            """Wait for socket readiness using only the time left in the probe budget."""
            timeout = deadline - monotonic()
            if timeout <= 0:
                raise TimeoutError
            rd, wr, _ = select.select(
                [] if write else [conn.socket],
                [conn.socket] if write else [],
                [],
                timeout,
            )
            if not (rd or wr):
                raise TimeoutError

        try:
            while (status := conn.connect_poll()) != pq.PollingStatus.OK:
                if status not in (pq.PollingStatus.READING, pq.PollingStatus.WRITING):
                    raise ConnectionError
                wait(status == pq.PollingStatus.WRITING)
            conn.nonblocking = 1
            query = (
                (
                    b"BEGIN; INSERT INTO pdf_audit VALUES ('"
                    + uuid4().hex.encode()
                    + b"', 'probe', '{}'); ROLLBACK"
                )
                if check_table
                else b"SELECT 1"
            )
            conn.send_query(query)
            while conn.flush():
                wait(True)
            while True:
                while conn.is_busy():
                    wait()
                    conn.consume_input()
                result = conn.get_result()
                if result is None:
                    break
                if result.status not in (
                    pq.ExecStatus.COMMAND_OK,
                    pq.ExecStatus.TUPLES_OK,
                ):
                    raise OSError("Audit transaction failed")
        finally:
            conn.finish()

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
    path, url = os.getenv("PDF_AUDIT_DB"), os.getenv("PDF_AUDIT_DB_URL")
    try:
        days = int(os.getenv("PDF_AUDIT_RETENTION_DAYS", "90"))
        if not 1 <= days <= 36500:
            raise ValueError
    except ValueError:
        raise ConfigurationError("PDF_AUDIT_RETENTION_DAYS must be an integer from 1 to 36500.") from None
    if path or url:
        sink = DatabaseSink(path, url)
        try:
            sink.initialize(days)
        except (OSError, sqlite3.Error, psycopg.Error):
            sink.pending_initialization = days
        return sink
    if production:
        raise ConfigurationError("Set PDF_AUDIT_DB_URL or PDF_AUDIT_DB for production auditing.")
    return DevelopmentLogSink()
