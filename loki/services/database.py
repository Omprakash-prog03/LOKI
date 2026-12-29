"""SQLite storage for LOKI (WAL, foreign keys, FTS5, migrations).

The database is the single durable store for conversations, memory, audit log,
notifications and REA runs.  Migrations are forward-only and idempotent; an
existing database is never recreated, so upgrades preserve user data.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence

from ..errors import DatabaseError
from ..logging_setup import get_logger
from ..paths import LokiPaths
from ..utils import utc_now_iso
from ..version import __version__

log = get_logger("services.database")

SCHEMA_VERSION = 2


def new_id(prefix: str = "") -> str:
    raw = uuid.uuid4().hex[:16]
    return f"{prefix}{raw}" if prefix else raw


class Database:
    """Thread safe SQLite wrapper."""

    def __init__(self, paths: LokiPaths) -> None:
        self.paths = paths
        self.path = paths.database_file
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None
        self.fts_available = False
        self.schema_version = 0
        self._connect()
        self.migrate()

    # ------------------------------------------------------------------ #
    def _connect(self) -> None:
        try:
            conn = sqlite3.connect(
                str(self.path),
                check_same_thread=False,
                timeout=15.0,
                isolation_level=None,
            )
        except sqlite3.Error as exc:  # pragma: no cover - disk problems
            raise DatabaseError("Cannot open the LOKI database", path=str(self.path), error=str(exc)) from exc
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=10000")
        except sqlite3.Error as exc:  # pragma: no cover
            log.warning("Could not apply some SQLite pragmas: %s", exc)
        self._conn = conn
        self.fts_available = self._probe_fts(conn)

    @staticmethod
    def _probe_fts(conn: sqlite3.Connection) -> bool:
        try:
            conn.execute("CREATE VIRTUAL TABLE IF NOT EXISTS __loki_fts_probe USING fts5(x)")
            conn.execute("DROP TABLE IF EXISTS __loki_fts_probe")
            return True
        except sqlite3.Error:
            log.warning("SQLite FTS5 is unavailable; falling back to LIKE search")
            return False

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:  # pragma: no cover - reconnect after close
            self._connect()
        assert self._conn is not None
        return self._conn

    # ------------------------------------------------------------------ #
    # migrations
    # ------------------------------------------------------------------ #
    def migrate(self) -> int:
        with self._lock:
            conn = self.conn
            current = int(conn.execute("PRAGMA user_version").fetchone()[0])
            conn.execute(
                """CREATE TABLE IF NOT EXISTS schema_migrations (
                       version INTEGER PRIMARY KEY,
                       applied_at TEXT NOT NULL,
                       app_version TEXT,
                       description TEXT
                   )"""
            )
            if current < 1:
                self._migrate_v1(conn)
                current = 1
            if current < 2:
                self._migrate_v2(conn)
                current = 2
            conn.execute(f"PRAGMA user_version={current}")
            self.schema_version = current
            row = conn.execute("SELECT MAX(version) FROM schema_migrations").fetchone()
            applied = int(row[0] or 0)
            if applied < current:
                conn.execute(
                    "INSERT OR REPLACE INTO schema_migrations(version, applied_at, app_version, description) VALUES (?,?,?,?)",
                    (current, utc_now_iso(), __version__, f"schema v{current}"),
                )
            log.info("Database schema at version %s (%s)", current, self.path)
            return current

    def _migrate_v1(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id TEXT PRIMARY KEY,
                title TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                archived INTEGER DEFAULT 0,
                metadata TEXT DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS messages (
                id TEXT PRIMARY KEY,
                conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                tokens INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                metadata TEXT DEFAULT '{}'
            );
            CREATE INDEX IF NOT EXISTS idx_messages_conversation ON messages(conversation_id, created_at);
            CREATE TABLE IF NOT EXISTS memory_items (
                id TEXT PRIMARY KEY,
                kind TEXT DEFAULT 'fact',
                key TEXT,
                content TEXT NOT NULL,
                importance REAL DEFAULT 0.5,
                tags TEXT DEFAULT '',
                source TEXT DEFAULT 'user',
                embedding TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_accessed TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_memory_created ON memory_items(created_at DESC);
            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                actor TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT,
                outcome TEXT NOT NULL,
                severity TEXT DEFAULT 'info',
                details TEXT DEFAULT '{}',
                prev_hash TEXT,
                hash TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_audit_at ON audit_log(at);
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS models_seen (
                key TEXT PRIMARY KEY,
                provider TEXT NOT NULL,
                model TEXT NOT NULL,
                first_seen TEXT NOT NULL,
                last_seen TEXT NOT NULL,
                metadata TEXT DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS runtime_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                kind TEXT NOT NULL,
                payload TEXT DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS notifications (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                level TEXT NOT NULL,
                title TEXT NOT NULL,
                body TEXT DEFAULT '',
                read INTEGER DEFAULT 0,
                metadata TEXT DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS phone_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                at TEXT NOT NULL,
                direction TEXT NOT NULL,
                peer TEXT,
                content TEXT,
                metadata TEXT DEFAULT '{}'
            );
            CREATE TABLE IF NOT EXISTS rea_runs (
                id TEXT PRIMARY KEY,
                at TEXT NOT NULL,
                goal TEXT NOT NULL,
                plan TEXT DEFAULT '[]',
                status TEXT NOT NULL,
                result TEXT DEFAULT '{}',
                duration_ms REAL DEFAULT 0
            );
            CREATE TABLE IF NOT EXISTS devices (
                id TEXT PRIMARY KEY,
                name TEXT,
                token_hash TEXT NOT NULL,
                created_at TEXT NOT NULL,
                last_seen TEXT,
                metadata TEXT DEFAULT '{}'
            );
            """
        )

    def _migrate_v2(self, conn: sqlite3.Connection) -> None:
        if self.fts_available:
            conn.executescript(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memory_fts USING fts5(
                    content, tags, kind,
                    content='memory_items', content_rowid='rowid'
                );
                CREATE TRIGGER IF NOT EXISTS memory_ai AFTER INSERT ON memory_items BEGIN
                    INSERT INTO memory_fts(rowid, content, tags, kind)
                    VALUES (new.rowid, new.content, new.tags, new.kind);
                END;
                CREATE TRIGGER IF NOT EXISTS memory_ad AFTER DELETE ON memory_items BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, content, tags, kind)
                    VALUES('delete', old.rowid, old.content, old.tags, old.kind);
                END;
                CREATE TRIGGER IF NOT EXISTS memory_au AFTER UPDATE ON memory_items BEGIN
                    INSERT INTO memory_fts(memory_fts, rowid, content, tags, kind)
                    VALUES('delete', old.rowid, old.content, old.tags, old.kind);
                    INSERT INTO memory_fts(rowid, content, tags, kind)
                    VALUES (new.rowid, new.content, new.tags, new.kind);
                END;
                CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                    content, conversation_id UNINDEXED,
                    content='messages', content_rowid='rowid'
                );
                CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                    INSERT INTO messages_fts(rowid, content, conversation_id)
                    VALUES (new.rowid, new.content, new.conversation_id);
                END;
                CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                    INSERT INTO messages_fts(messages_fts, rowid, content, conversation_id)
                    VALUES('delete', old.rowid, old.content, old.conversation_id);
                END;
                """
            )
        conn.execute("ALTER TABLE memory_items ADD COLUMN use_count INTEGER DEFAULT 0") if not self._has_column(conn, "memory_items", "use_count") else None
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_hash ON audit_log(hash)")

    @staticmethod
    def _has_column(conn: sqlite3.Connection, table: str, column: str) -> bool:
        try:
            rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
        except sqlite3.Error:  # pragma: no cover
            return False
        return any(row[1] == column for row in rows)

    # ------------------------------------------------------------------ #
    # query helpers
    # ------------------------------------------------------------------ #
    @contextmanager
    def transaction(self):
        with self._lock:
            conn = self.conn
            conn.execute("BEGIN IMMEDIATE")
            try:
                yield conn
            except Exception:
                conn.execute("ROLLBACK")
                raise
            else:
                conn.execute("COMMIT")

    def execute(self, sql: str, params: Sequence[Any] = ()) -> sqlite3.Cursor:
        with self._lock:
            try:
                return self.conn.execute(sql, tuple(params))
            except sqlite3.Error as exc:
                raise DatabaseError("Database write failed", sql=sql[:120], error=str(exc)) from exc

    def executemany(self, sql: str, rows: Iterable[Sequence[Any]]) -> None:
        with self._lock:
            try:
                self.conn.executemany(sql, [tuple(row) for row in rows])
            except sqlite3.Error as exc:
                raise DatabaseError("Database bulk write failed", sql=sql[:120], error=str(exc)) from exc

    def query(self, sql: str, params: Sequence[Any] = ()) -> List[sqlite3.Row]:
        with self._lock:
            try:
                return list(self.conn.execute(sql, tuple(params)).fetchall())
            except sqlite3.Error as exc:
                raise DatabaseError("Database query failed", sql=sql[:120], error=str(exc)) from exc

    def query_one(self, sql: str, params: Sequence[Any] = ()) -> Optional[sqlite3.Row]:
        rows = self.query(sql, params)
        return rows[0] if rows else None

    def scalar(self, sql: str, params: Sequence[Any] = (), default: Any = None) -> Any:
        row = self.query_one(sql, params)
        if row is None:
            return default
        return row[0]

    # ------------------------------------------------------------------ #
    # key/value settings
    # ------------------------------------------------------------------ #
    def set_setting(self, key: str, value: Any) -> None:
        self.execute(
            "INSERT INTO settings(key, value, updated_at) VALUES (?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value), utc_now_iso()),
        )

    def get_setting(self, key: str, default: Any = None) -> Any:
        row = self.query_one("SELECT value FROM settings WHERE key=?", (key,))
        if row is None:
            return default
        try:
            return json.loads(row["value"])
        except (json.JSONDecodeError, TypeError):  # pragma: no cover
            return default

    # ------------------------------------------------------------------ #
    # health
    # ------------------------------------------------------------------ #
    def integrity_check(self) -> Dict[str, Any]:
        try:
            result = self.scalar("PRAGMA integrity_check", default="unknown")
            fk = self.query("PRAGMA foreign_key_check")
            ok = str(result).lower() == "ok" and not fk
            return {
                "ok": ok,
                "integrity": str(result),
                "foreign_key_violations": len(fk),
                "schema_version": self.schema_version,
                "fts5": self.fts_available,
                "path": str(self.path),
                "size_bytes": self.path.stat().st_size if self.path.exists() else 0,
                "journal_mode": str(self.scalar("PRAGMA journal_mode", default="unknown")),
            }
        except (DatabaseError, OSError) as exc:
            return {"ok": False, "integrity": f"error: {exc}", "schema_version": self.schema_version}

    def stats(self) -> Dict[str, Any]:
        counts = {}
        for table in (
            "conversations",
            "messages",
            "memory_items",
            "audit_log",
            "notifications",
            "rea_runs",
            "runtime_events",
        ):
            try:
                counts[table] = int(self.scalar(f"SELECT COUNT(*) FROM {table}", default=0) or 0)
            except DatabaseError:  # pragma: no cover
                counts[table] = -1
        return {"counts": counts, "schema_version": self.schema_version, "fts5": self.fts_available}

    def vacuum(self) -> None:
        with self._lock:
            self.conn.execute("VACUUM")

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                except sqlite3.Error:  # pragma: no cover
                    pass
                try:
                    self._conn.close()
                except sqlite3.Error:  # pragma: no cover
                    pass
                self._conn = None


__all__ = ["Database", "new_id", "SCHEMA_VERSION"]
