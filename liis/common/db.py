"""SQLite persistence layer (stdlib ``sqlite3``, no ORM)."""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Iterator, Optional

SCHEMA = """
CREATE TABLE IF NOT EXISTS groups (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    name        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS apps (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    name          TEXT NOT NULL UNIQUE,
    path          TEXT NOT NULL,
    venv_path     TEXT NOT NULL,
    module        TEXT NOT NULL,
    callable      TEXT NOT NULL DEFAULT 'app',
    system_user   TEXT NOT NULL,
    workers       INTEGER NOT NULL DEFAULT 1,
    idle_timeout  INTEGER NOT NULL DEFAULT 60,
    group_id      INTEGER REFERENCES groups(id) ON DELETE SET NULL,
    state         TEXT NOT NULL DEFAULT 'deploying'
                  CHECK (state IN ('deploying','active','stopped','failed')),
    last_error    TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS bindings (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    app_id    INTEGER NOT NULL REFERENCES apps(id) ON DELETE CASCADE,
    listener  TEXT NOT NULL,
    host      TEXT,
    port      INTEGER NOT NULL,
    UNIQUE (app_id)
);

CREATE TABLE IF NOT EXISTS admin_users (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    username       TEXT NOT NULL UNIQUE,
    password_hash  TEXT NOT NULL,
    created_at     TEXT NOT NULL,
    last_login_at  TEXT
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ts         TEXT NOT NULL,
    username   TEXT NOT NULL,
    action     TEXT NOT NULL,
    target     TEXT NOT NULL,
    outcome    TEXT NOT NULL CHECK (outcome IN ('success','failure')),
    detail     TEXT
);

CREATE INDEX IF NOT EXISTS idx_audit_ts ON audit_logs(ts DESC);
CREATE INDEX IF NOT EXISTS idx_bindings_listener ON bindings(listener);
"""


def utcnow() -> str:
    """Return the current UTC time as an ISO-8601 string."""
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class Database:
    """Thin thread-safe wrapper around a SQLite file.

    A single lock serialises writers; each call opens its own short-lived
    connection which keeps the code simple and safe across threads.
    """

    def __init__(self, path: str) -> None:
        self.path = path
        self._lock = threading.RLock()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        return conn

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """Context manager providing an atomic transaction (commit/rollback)."""
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
            finally:
                conn.close()

    def init_schema(self) -> None:
        """Create all tables if they do not exist."""
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(SCHEMA)
                conn.commit()
            finally:
                conn.close()

    # -- generic helpers -------------------------------------------------
    def query(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        """Run a read query and return all rows."""
        with self._lock:
            conn = self._connect()
            try:
                return conn.execute(sql, params).fetchall()
            finally:
                conn.close()

    def query_one(self, sql: str, params: tuple[Any, ...] = ()) -> Optional[sqlite3.Row]:
        """Run a read query and return the first row or ``None``."""
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> int:
        """Run a single write statement in its own transaction; return lastrowid."""
        with self.transaction() as conn:
            return conn.execute(sql, params).lastrowid or 0

    # -- audit -----------------------------------------------------------
    def audit(self, username: str, action: str, target: str, outcome: str, detail: str = "") -> None:
        """Append an audit record. ``detail`` must never contain secrets."""
        self.execute(
            "INSERT INTO audit_logs (ts, username, action, target, outcome, detail) "
            "VALUES (?,?,?,?,?,?)",
            (utcnow(), username, action, target, outcome, detail[:2000]),
        )
