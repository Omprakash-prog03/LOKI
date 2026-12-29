"""Tamper evident audit log.

Every audit entry is chained: ``hash = sha256(prev_hash + canonical_json(entry))``.
``verify_chain`` recomputes the chain, so deleting or editing an entry is
detectable.  Entries are written to SQLite *and* appended to a text log for
external collection.
"""

from __future__ import annotations

import hashlib
import json
import threading
from dataclasses import dataclass
from typing import Any, Dict, List, Optional

from ..logging_setup import get_logger
from ..paths import LokiPaths
from ..utils import utc_now_iso
from .database import Database

log = get_logger("services.audit")

GENESIS = "0" * 64


@dataclass
class AuditEntry:
    id: Optional[int]
    at: str
    actor: str
    action: str
    target: Optional[str]
    outcome: str
    severity: str
    details: Dict[str, Any]
    prev_hash: str
    hash: str

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "at": self.at,
            "actor": self.actor,
            "action": self.action,
            "target": self.target,
            "outcome": self.outcome,
            "severity": self.severity,
            "details": self.details,
            "prev_hash": self.prev_hash,
            "hash": self.hash,
        }


class AuditLogger:
    """Append-only, hash chained audit trail."""

    def __init__(self, database: Database, paths: LokiPaths, enabled: bool = True) -> None:
        self.db = database
        self.paths = paths
        self.enabled = enabled
        self._lock = threading.RLock()
        self._last_hash = self._load_last_hash()
        self._file = paths.audit_log
        self._file.parent.mkdir(parents=True, exist_ok=True)

    def _load_last_hash(self) -> str:
        try:
            row = self.db.query_one("SELECT hash FROM audit_log ORDER BY id DESC LIMIT 1")
            return str(row["hash"]) if row else GENESIS
        except Exception:  # pragma: no cover - fresh database
            return GENESIS

    # ------------------------------------------------------------------ #
    def record(
        self,
        action: str,
        actor: str = "system",
        target: Optional[str] = None,
        outcome: str = "success",
        severity: str = "info",
        **details: Any,
    ) -> AuditEntry:
        at = utc_now_iso()
        payload = {
            "at": at,
            "actor": actor,
            "action": action,
            "target": target,
            "outcome": outcome,
            "severity": severity,
            "details": _jsonable(details),
            "prev_hash": self._last_hash,
        }
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
        digest = hashlib.sha256((self._last_hash + canonical).encode("utf-8")).hexdigest()
        entry = AuditEntry(
            id=None,
            at=at,
            actor=actor,
            action=action,
            target=target,
            outcome=outcome,
            severity=severity,
            details=payload["details"],
            prev_hash=self._last_hash,
            hash=digest,
        )
        if not self.enabled:
            return entry
        with self._lock:
            try:
                cursor = self.db.execute(
                    "INSERT INTO audit_log(at, actor, action, target, outcome, severity, details, prev_hash, hash) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (
                        at,
                        actor,
                        action,
                        target,
                        outcome,
                        severity,
                        json.dumps(payload["details"], default=str),
                        entry.prev_hash,
                        entry.hash,
                    ),
                )
                entry.id = cursor.lastrowid
            except Exception as exc:  # pragma: no cover - audit must not break the app
                log.error("Could not write audit entry %s: %s", action, exc)
                return entry
            self._last_hash = digest
            try:
                with open(self._file, "a", encoding="utf-8") as handle:
                    handle.write(json.dumps(entry.to_dict(), default=str) + "\n")
            except OSError:  # pragma: no cover
                pass
        if severity in {"warning", "error", "critical"}:
            log.warning("AUDIT %s %s -> %s: %s", severity, action, outcome, entry.details)
        return entry

    # ------------------------------------------------------------------ #
    def recent(self, limit: int = 50, severity: Optional[str] = None) -> List[Dict[str, Any]]:
        if severity:
            rows = self.db.query(
                "SELECT * FROM audit_log WHERE severity=? ORDER BY id DESC LIMIT ?",
                (severity, limit),
            )
        else:
            rows = self.db.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))
        return [_row_to_dict(row) for row in rows]

    def verify_chain(self, limit: int = 5000) -> Dict[str, Any]:
        rows = self.db.query("SELECT * FROM audit_log ORDER BY id ASC LIMIT ?", (limit,))
        previous = GENESIS
        checked = 0
        for row in rows:
            payload = {
                "at": row["at"],
                "actor": row["actor"],
                "action": row["action"],
                "target": row["target"],
                "outcome": row["outcome"],
                "severity": row["severity"],
                "details": json.loads(row["details"] or "{}"),
                "prev_hash": row["prev_hash"],
            }
            canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
            expected = hashlib.sha256((row["prev_hash"] + canonical).encode("utf-8")).hexdigest()
            if row["prev_hash"] != previous or expected != row["hash"]:
                return {
                    "ok": False,
                    "checked": checked,
                    "broken_at_id": row["id"],
                    "reason": "hash chain mismatch",
                }
            previous = row["hash"]
            checked += 1
        return {"ok": True, "checked": checked, "head": previous}

    def stats(self) -> Dict[str, Any]:
        try:
            total = int(self.db.scalar("SELECT COUNT(*) FROM audit_log", default=0) or 0)
            latest = self.db.query_one("SELECT at, action FROM audit_log ORDER BY id DESC LIMIT 1")
        except Exception:  # pragma: no cover
            total = 0
            latest = None
        return {
            "enabled": self.enabled,
            "entries": total,
            "chain_head": self._last_hash,
            "log_file": str(self._file),
            "latest": dict(latest) if latest else None,
        }


def _row_to_dict(row: Any) -> Dict[str, Any]:
    return {
        "id": row["id"],
        "at": row["at"],
        "actor": row["actor"],
        "action": row["action"],
        "target": row["target"],
        "outcome": row["outcome"],
        "severity": row["severity"],
        "details": json.loads(row["details"] or "{}"),
        "prev_hash": row["prev_hash"],
        "hash": row["hash"],
    }


def _jsonable(values: Dict[str, Any]) -> Dict[str, Any]:
    safe: Dict[str, Any] = {}
    for key, value in values.items():
        if isinstance(value, (str, int, float, bool)) or value is None:
            safe[key] = value
        elif isinstance(value, (list, tuple, dict)):
            safe[key] = value
        else:
            safe[key] = str(value)
    return safe


__all__ = ["AuditLogger", "AuditEntry", "GENESIS"]
