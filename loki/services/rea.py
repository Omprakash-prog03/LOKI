"""REA: LOKI's Reasoning and Execution Agent.

REA turns a natural language goal into a plan of tool calls, executes the plan
under Guardian supervision, and synthesises an answer from the real results.
When no model is available it falls back to a deterministic plan built from the
same tool registry, so REA keeps working (in a limited way) without a backend.
"""

from __future__ import annotations

import json
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from ..logging_setup import get_logger
from ..utils import utc_now_iso
from .conversations import estimate_tokens
from .database import Database, new_id
from .tools import ToolRegistry

log = get_logger("services.rea")

PLANNER_SYSTEM = (
    "You are REA, LOKI's planning engine. Break the user's goal into a short sequence of "
    "tool calls. Reply with JSON only, no prose, in this exact shape:\n"
    '{{"steps":[{{"tool":"tool.name","arguments":{{}},"reason":"why"}}]}}\n'
    "Use at most {max_steps} steps. Only use the tools listed. If no tool is needed, "
    'reply with {{"steps":[]}}.'
)


# Verbs that indicate the user wants something *done*, not just discussed.
# Used to decide whether the deterministic REA plan is worth running when no
# language model is available (the plan is a fixed recall/status sequence).
_ACTION_PATTERN = re.compile(
    r"\b(open|launch|run|execut\w*|start|stop|restart|search|find|look ?up|organi[sz]e|"
    r"move|copy|rename|delete|remove|create|write|save|list|show|inspect|scan|check|"
    r"remember|recall|summari[sz]e|plan|schedule|download|install|read|diagnos\w*|audit)\b",
    re.IGNORECASE,
)


def looks_actionable(goal: str) -> bool:
    """True when a goal reads like a task REA could actually perform with tools."""
    return bool(_ACTION_PATTERN.search(goal or ""))


@dataclass
class ReaStep:
    index: int
    tool: str
    arguments: Dict[str, Any] = field(default_factory=dict)
    reason: str = ""
    status: str = "pending"  # pending | done | failed | awaiting_approval | skipped
    output: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    duration_ms: float = 0.0
    approval_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "index": self.index,
            "tool": self.tool,
            "arguments": self.arguments,
            "reason": self.reason,
            "status": self.status,
            "output": self.output,
            "error": self.error,
            "duration_ms": round(self.duration_ms, 2),
            "approval_id": self.approval_id,
        }


@dataclass
class ReaRun:
    id: str
    goal: str
    steps: List[ReaStep]
    status: str
    summary: str = ""
    started_at: str = field(default_factory=utc_now_iso)
    duration_ms: float = 0.0
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "goal": self.goal,
            "status": self.status,
            "summary": self.summary,
            "steps": [step.to_dict() for step in self.steps],
            "started_at": self.started_at,
            "duration_ms": round(self.duration_ms, 2),
            "error": self.error,
        }


class ReaEngine:
    """Plan, execute, verify and explain."""

    def __init__(
        self,
        database: Database,
        tools: ToolRegistry,
        config: Any,
        audit: Any = None,
        runtime: Any = None,
        notifications: Any = None,
    ) -> None:
        self.db = database
        self.tools = tools
        self.config = config
        self.audit = audit
        self.runtime = runtime
        self.notifications = notifications
        self._lock = threading.RLock()
        self._runs = 0
        self._failures = 0

    # ------------------------------------------------------------------ #
    @property
    def enabled(self) -> bool:
        return bool(self.config.get("rea.enabled", True))

    def _max_steps(self) -> int:
        return max(1, min(20, int(self.config.get("rea.max_steps", 8))))

    @staticmethod
    def looks_actionable(goal: str) -> bool:
        """Public helper so the assistant only runs REA for actionable goals."""
        return looks_actionable(goal)

    def _model_available(self) -> bool:
        return bool(self.runtime and getattr(self.runtime, "is_ready", False))

    # ------------------------------------------------------------------ #
    # planning
    # ------------------------------------------------------------------ #
    def plan(self, goal: str, context: str = "") -> List[ReaStep]:
        if self._model_available():
            steps = self._model_plan(goal, context)
            if steps:
                return steps
        return self._fallback_plan(goal)

    def _model_plan(self, goal: str, context: str) -> Optional[List[ReaStep]]:
        tool_descriptions = "\n".join(
            f"- {spec['name']}: {spec['description']}"
            for spec in self.tools.describe()
        )
        prompt = (
            f"Goal: {goal}\n\nContext:\n{context[:2000]}\n\nAvailable tools:\n{tool_descriptions}"
        )
        system = PLANNER_SYSTEM.format(max_steps=self._max_steps())
        try:
            result = self.runtime.generate(
                messages=[
                    {"role": "system", "content": system},
                    {"role": "user", "content": prompt},
                ],
                temperature=0.1,
                max_tokens=600,
                timeout=120.0,
            )
        except Exception as exc:  # noqa: BLE001 - planning must degrade gracefully
            log.info("Model planning unavailable (%s); using heuristic plan", exc)
            return None
        payload = _extract_json(result.text)
        if not payload or not isinstance(payload.get("steps"), list):
            log.info("Model returned no usable plan; using heuristic plan")
            return None
        steps: List[ReaStep] = []
        for index, raw in enumerate(payload["steps"][: self._max_steps()]):
            if not isinstance(raw, dict):
                continue
            tool = str(raw.get("tool") or raw.get("name") or "").strip()
            if not tool:
                continue
            arguments = raw.get("arguments") or raw.get("args") or {}
            if not isinstance(arguments, dict):
                arguments = {}
            steps.append(
                ReaStep(
                    index=index + 1,
                    tool=tool,
                    arguments=arguments,
                    reason=str(raw.get("reason") or raw.get("why") or ""),
                )
            )
        return steps or None

    def _fallback_plan(self, goal: str) -> List[ReaStep]:
        """Deterministic plan: recall context, gather system facts, answer."""
        steps: List[ReaStep] = []
        available = set(self.tools.names())
        if "memory.search" in available:
            steps.append(
                ReaStep(
                    index=1,
                    tool="memory.search",
                    arguments={"query": _keywords(goal), "limit": 5},
                    reason="Recall anything LOKI already knows about this goal",
                )
            )
        if "time.now" in available:
            steps.append(
                ReaStep(
                    index=len(steps) + 1,
                    tool="time.now",
                    arguments={},
                    reason="Anchor the answer in the current time",
                )
            )
        if "ai.status" in available:
            steps.append(
                ReaStep(
                    index=len(steps) + 1,
                    tool="ai.status",
                    arguments={},
                    reason="Report which model is serving the request",
                )
            )
        return steps[: self._max_steps()]

    # ------------------------------------------------------------------ #
    # execution
    # ------------------------------------------------------------------ #
    def execute(
        self,
        goal: str,
        context: str = "",
        auto_approve: bool = False,
        steps: Optional[List[ReaStep]] = None,
    ) -> ReaRun:
        started = time.monotonic()
        run_id = new_id("rea-")
        if not self.enabled:
            return ReaRun(
                id=run_id,
                goal=goal,
                steps=[],
                status="disabled",
                summary="REA is disabled in the LOKI configuration.",
                duration_ms=(time.monotonic() - started) * 1000,
            )
        plan = steps if steps is not None else self.plan(goal, context)
        status = "completed"
        error = None
        for step in plan:
            if step.status not in ("pending", "awaiting_approval"):
                continue
            result = self.tools.execute(
                step.tool,
                step.arguments,
                approved=auto_approve or step.status == "awaiting_approval",
                approval_id=step.approval_id,
            )
            step.duration_ms = result.duration_ms
            if result.requires_approval:
                step.status = "awaiting_approval"
                step.approval_id = result.approval_id
                step.error = result.error
                status = "awaiting_approval"
                break
            if not result.ok:
                step.status = "failed"
                step.error = result.error
                status = "failed"
                error = result.error
                break
            step.status = "done"
            step.output = result.output
            # A step can span multiple requests on resume; clear the ticket.
            step.approval_id = None

        summary = self._summarise(goal, plan) if status != "awaiting_approval" else (
            "Execution paused: a tool requires your confirmation."
        )
        run = ReaRun(
            id=run_id,
            goal=goal,
            steps=plan,
            status=status,
            summary=summary,
            duration_ms=(time.monotonic() - started) * 1000,
            error=error,
        )
        self._persist(run)
        with self._lock:
            self._runs += 1
            if status == "failed":
                self._failures += 1
        if self.audit is not None:
            self.audit.record(
                "rea.run",
                actor="assistant",
                target=goal[:120],
                outcome=status,
                severity="info" if status == "completed" else "warning",
                steps=len(plan),
                duration_ms=run.duration_ms,
            )
        if self.notifications is not None and status != "completed":
            self.notifications.notify(
                "warning" if status == "awaiting_approval" else "error",
                f"REA {status}",
                f"Goal: {goal[:160]}",
                {"run_id": run_id},
            )
        return run

    def resume(self, run_id: str, approve: bool = True) -> Optional[ReaRun]:
        """Resume a paused run after the user approves or denies the tool call."""
        row = self.db.query_one("SELECT * FROM rea_runs WHERE id=?", (run_id,))
        if row is None:
            return None
        try:
            raw_steps = json.loads(row["plan"] or "[]")
        except json.JSONDecodeError:
            raw_steps = []
        steps = [
            ReaStep(
                index=int(item.get("index", index + 1)),
                tool=str(item.get("tool") or ""),
                arguments=item.get("arguments") or {},
                reason=str(item.get("reason") or ""),
                status=str(item.get("status") or "pending"),
                output=item.get("output"),
                error=item.get("error"),
                approval_id=item.get("approval_id"),
            )
            for index, item in enumerate(raw_steps)
            if isinstance(item, dict)
        ]
        pending = next((step for step in steps if step.status == "awaiting_approval"), None)
        if pending is None:
            return None
        if not approve:
            pending.status = "skipped"
            run = ReaRun(
                id=run_id,
                goal=row["goal"],
                steps=steps,
                status="cancelled",
                summary="The action was denied, so REA stopped.",
            )
            self._persist(run)
            return run
        pending.status = "pending"
        return self.execute(goal=row["goal"], steps=steps, auto_approve=True)

    # ------------------------------------------------------------------ #
    # summarisation
    # ------------------------------------------------------------------ #
    def _summarise(self, goal: str, steps: List[ReaStep]) -> str:
        completed = [step for step in steps if step.status == "done"]
        failed = [step for step in steps if step.status == "failed"]
        if self._model_available():
            payload = [
                {
                    "tool": step.tool,
                    "arguments": step.arguments,
                    "result": step.output,
                }
                for step in completed
            ]
            try:
                result = self.runtime.generate(
                    messages=[
                        {
                            "role": "system",
                            "content": (
                                "You are LOKI. Answer the user's goal using ONLY the tool results "
                                "provided. Be concise and factual. If the results are insufficient, "
                                "say what is missing."
                            ),
                        },
                        {
                            "role": "user",
                            "content": (
                                f"Goal: {goal}\n\nTool results:\n"
                                f"{json.dumps(payload, default=str)[:6000]}"
                            ),
                        },
                    ],
                    temperature=0.3,
                    max_tokens=500,
                    timeout=120.0,
                )
                text = (result.text or "").strip()
                if text:
                    return text
            except Exception as exc:  # noqa: BLE001
                log.info("REA summary via model failed: %s", exc)
        if failed:
            return (
                f"REA could not complete the goal. {len(failed)} step(s) failed; "
                f"first error: {failed[0].error}"
            )
        if not completed:
            return "REA found no tools to run for this goal."
        lines = [f"REA completed {len(completed)} step(s) for: {goal}"]
        for step in completed:
            snippet = json.dumps(step.output, default=str)
            lines.append(f"- {step.tool}: {snippet[:300]}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ #
    def _persist(self, run: ReaRun) -> None:
        try:
            self.db.execute(
                "INSERT INTO rea_runs(id, at, goal, plan, status, result, duration_ms) "
                "VALUES (?,?,?,?,?,?,?)",
                (
                    run.id,
                    run.started_at,
                    run.goal,
                    json.dumps([step.to_dict() for step in run.steps], default=str),
                    run.status,
                    json.dumps({"summary": run.summary, "error": run.error}, default=str),
                    run.duration_ms,
                ),
            )
        except Exception as exc:  # pragma: no cover - persistence is best effort
            log.warning("Could not persist REA run: %s", exc)

    def runs(self, limit: int = 20) -> List[Dict[str, Any]]:
        rows = self.db.query("SELECT * FROM rea_runs ORDER BY at DESC LIMIT ?", (limit,))
        results = []
        for row in rows:
            try:
                plan = json.loads(row["plan"] or "[]")
                result = json.loads(row["result"] or "{}")
            except json.JSONDecodeError:  # pragma: no cover
                plan, result = [], {}
            results.append(
                {
                    "id": row["id"],
                    "at": row["at"],
                    "goal": row["goal"],
                    "status": row["status"],
                    "summary": result.get("summary", ""),
                    "steps": plan,
                    "duration_ms": row["duration_ms"],
                }
            )
        return results

    def status(self) -> Dict[str, Any]:
        with self._lock:
            return {
                "enabled": self.enabled,
                "runs": self._runs,
                "failures": self._failures,
                "max_steps": self._max_steps(),
                "require_approval_for_writes": bool(
                    self.config.get("rea.require_approval_for_writes", True)
                ),
                "model_available": self._model_available(),
            }


# --------------------------------------------------------------------------- #
def _extract_json(text: str) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    candidates = re.findall(r"\{.*\}", text, flags=re.DOTALL)
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(value, dict):
            return value
    return None


def _keywords(goal: str) -> str:
    words = re.findall(r"[A-Za-z][A-Za-z0-9_-]{2,}", goal or "")
    stop = {
        "the", "and", "for", "with", "that", "this", "what", "when", "where", "how",
        "please", "could", "would", "should", "into", "from", "about", "your", "have",
    }
    kept = [word for word in words if word.lower() not in stop]
    return " ".join(kept[:8]) or (goal or "")[:100]


__all__ = ["ReaEngine", "ReaRun", "ReaStep"]
