"""Guardian: LOKI's security and permission layer.

Everything privileged goes through here: cloud inference, filesystem access,
tool execution and any operation with side effects.  Guardian decisions are
always audited, including denials.
"""

from __future__ import annotations

import os
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..errors import PermissionDenied, SecurityError
from ..logging_setup import get_logger
from ..paths import LokiPaths
from ..utils import is_loopback, utc_now_iso

log = get_logger("services.guardian")

RISK_LEVELS = ("low", "medium", "high", "critical")


@dataclass
class Decision:
    allowed: bool
    risk: str = "low"
    reason: str = ""
    requires_confirmation: bool = False
    approval_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "allowed": self.allowed,
            "risk": self.risk,
            "reason": self.reason,
            "requires_confirmation": self.requires_confirmation,
            "approval_id": self.approval_id,
        }


@dataclass
class ApprovalRequest:
    id: str
    action: str
    target: Optional[str]
    details: Dict[str, Any]
    created_at: str
    status: str = "pending"
    decided_at: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "action": self.action,
            "target": self.target,
            "details": self.details,
            "created_at": self.created_at,
            "status": self.status,
            "decided_at": self.decided_at,
        }


class Guardian:
    """Policy engine.  Fails closed: unknown operations are denied."""

    def __init__(self, config: Any, paths: LokiPaths, audit: Any = None) -> None:
        self.config = config
        self.paths = paths
        self.audit = audit
        self._lock = threading.RLock()
        self._approvals: Dict[str, ApprovalRequest] = {}
        self._denials = 0
        self._approvals_granted = 0
        self._started_at = utc_now_iso()

    # ------------------------------------------------------------------ #
    # properties
    # ------------------------------------------------------------------ #
    @property
    def mode(self) -> str:
        mode = str(self.config.get("security.guardian_mode", "standard")).lower()
        return mode if mode in ("strict", "standard", "permissive") else "standard"

    @property
    def cloud_allowed(self) -> bool:
        return bool(self.config.cloud_enabled)

    @property
    def sandbox_roots(self) -> List[Path]:
        raw = self.config.get("security.sandbox_roots") or []
        roots: List[Path] = [self.paths.root]
        for entry in raw:
            try:
                roots.append(Path(str(entry)).expanduser().resolve())
            except OSError:  # pragma: no cover
                continue
        unique: List[Path] = []
        for root in roots:
            if root not in unique:
                unique.append(root)
        return unique

    # ------------------------------------------------------------------ #
    # cloud
    # ------------------------------------------------------------------ #
    def authorize_cloud(self, endpoint: str, operation: str, provider: str = "unknown") -> None:
        """Raise unless the user granted explicit cloud permission."""
        if is_loopback(endpoint):
            return
        if not self.cloud_allowed:
            self._audit(
                "cloud.blocked",
                target=endpoint,
                outcome="denied",
                severity="warning",
                operation=operation,
                provider=provider,
            )
            raise SecurityError(
                "Cloud inference is disabled. LOKI will not send data to a remote endpoint "
                "without explicit permission (AI SYSTEM → Cloud access).",
                endpoint=endpoint,
                provider=provider,
            )
        self._audit(
            "cloud.authorized",
            target=endpoint,
            outcome="success",
            severity="info",
            operation=operation,
            provider=provider,
        )

    def set_cloud_consent(self, allowed: bool, actor: str = "user") -> None:
        if allowed:
            self.config.grant_cloud_consent()
        else:
            self.config.revoke_cloud_consent()
        self._audit(
            "cloud.consent",
            actor=actor,
            target="cloud",
            outcome="success" if allowed else "revoked",
            severity="warning",
            allowed=allowed,
        )

    # ------------------------------------------------------------------ #
    # filesystem
    # ------------------------------------------------------------------ #
    def validate_path(self, path: str | os.PathLike[str], write: bool = False) -> Path:
        try:
            candidate = Path(str(path)).expanduser()
            resolved = candidate.resolve(strict=False)
        except OSError as exc:
            raise SecurityError("Invalid path", path=str(path), error=str(exc)) from exc
        roots = self.sandbox_roots
        for root in roots:
            try:
                resolved.relative_to(root)
                if write and not _writable(resolved):
                    raise PermissionDenied("Path is not writable", path=str(resolved))
                return resolved
            except ValueError:
                continue
        self._audit(
            "filesystem.denied",
            target=str(resolved),
            outcome="denied",
            severity="warning",
            write=write,
            roots=[str(root) for root in roots],
        )
        raise SecurityError(
            "Path is outside the LOKI sandbox",
            path=str(resolved),
            allowed_roots=[str(root) for root in roots],
            hint="Add the directory to security.sandbox_roots in the LOKI configuration.",
        )

    # ------------------------------------------------------------------ #
    # tools
    # ------------------------------------------------------------------ #
    def check_tool(
        self,
        tool_name: str,
        risk: str = "low",
        side_effects: bool = False,
        arguments: Optional[Dict[str, Any]] = None,
    ) -> Decision:
        mode = self.mode
        arguments = arguments or {}
        if mode == "strict":
            if risk in {"high", "critical"}:
                return Decision(
                    False, risk, f"Guardian (strict) blocks {risk} risk tools", False
                )
            if side_effects:
                return self._needs_approval(tool_name, arguments, risk)
            return Decision(True, risk, "read-only tool allowed in strict mode")
        if mode == "permissive":
            if risk == "critical":
                return self._needs_approval(tool_name, arguments, risk)
            return Decision(True, risk, "permissive mode")
        # standard
        if risk in {"high", "critical"} or side_effects:
            return self._needs_approval(tool_name, arguments, risk)
        return Decision(True, risk, "standard mode allows read-only tools")

    def _needs_approval(self, action: str, arguments: Dict[str, Any], risk: str) -> Decision:
        requires_confirmation = bool(
            self.config.get("security.require_confirmation_for_tools", True)
        )
        if not requires_confirmation:
            return Decision(True, risk, "confirmation disabled in configuration")
        request = ApprovalRequest(
            id=f"apr-{uuid.uuid4().hex[:10]}",
            action=action,
            target=str(arguments.get("path") or arguments.get("target") or ""),
            details={"arguments": arguments, "risk": risk},
            created_at=utc_now_iso(),
        )
        with self._lock:
            self._approvals[request.id] = request
        self._audit(
            "tool.approval_required",
            target=action,
            outcome="pending",
            severity="info",
            risk=risk,
            approval_id=request.id,
        )
        return Decision(
            False,
            risk,
            "This action needs your confirmation",
            requires_confirmation=True,
            approval_id=request.id,
        )

    def approve(self, approval_id: str, actor: str = "user") -> ApprovalRequest:
        with self._lock:
            request = self._approvals.get(approval_id)
            if request is None:
                raise SecurityError("Unknown approval request", approval_id=approval_id)
            if request.status != "pending":
                raise SecurityError(
                    "Approval request already decided",
                    approval_id=approval_id,
                    status=request.status,
                )
            request.status = "approved"
            request.decided_at = utc_now_iso()
            self._approvals_granted += 1
        self._audit(
            "tool.approved",
            actor=actor,
            target=request.action,
            outcome="approved",
            severity="warning",
            approval_id=approval_id,
        )
        return request

    def deny(self, approval_id: str, actor: str = "user", reason: str = "") -> ApprovalRequest:
        with self._lock:
            request = self._approvals.get(approval_id)
            if request is None:
                raise SecurityError("Unknown approval request", approval_id=approval_id)
            request.status = "denied"
            request.decided_at = utc_now_iso()
            self._denials += 1
        self._audit(
            "tool.denied",
            actor=actor,
            target=request.action,
            outcome="denied",
            severity="warning",
            approval_id=approval_id,
            reason=reason,
        )
        return request

    def pending_approvals(self) -> List[Dict[str, Any]]:
        with self._lock:
            return [
                request.to_dict()
                for request in self._approvals.values()
                if request.status == "pending"
            ]

    # ------------------------------------------------------------------ #
    def _audit(self, action: str, **kwargs: Any) -> None:
        if self.audit is None:
            return
        try:
            self.audit.record(action, **kwargs)
        except Exception:  # pragma: no cover - auditing must not break policy
            pass

    def status(self) -> Dict[str, Any]:
        with self._lock:
            pending = len([a for a in self._approvals.values() if a.status == "pending"])
        return {
            "active": True,
            "mode": self.mode,
            "cloud_allowed": self.cloud_allowed,
            "sandbox_roots": [str(root) for root in self.sandbox_roots],
            "pending_approvals": pending,
            "approvals_granted": self._approvals_granted,
            "denials": self._denials,
            "started_at": self._started_at,
            "allow_shell": bool(self.config.get("security.allow_shell", False)),
        }


def _writable(path: Path) -> bool:
    probe = path if path.exists() else path.parent
    return os.access(probe, os.W_OK) if probe.exists() else False


__all__ = ["Guardian", "Decision", "ApprovalRequest", "RISK_LEVELS"]
