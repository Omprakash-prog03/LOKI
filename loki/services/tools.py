"""Tool registry: the actions LOKI's assistant and REA engine can perform.

Every tool declares its risk and whether it has side effects.  Execution is
always mediated by :class:`~loki.services.guardian.Guardian`, so a tool can be
blocked or require explicit user confirmation.  Handlers validate their own
arguments and return plain JSON serialisable dictionaries.
"""

from __future__ import annotations

import ast
import math
import os
import platform
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from ..logging_setup import get_logger
from ..utils import human_bytes, human_duration, utc_now_iso
from .guardian import Decision, Guardian

log = get_logger("services.tools")

MAX_READ_BYTES = 256 * 1024


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: Dict[str, Any]
    handler: Callable[[Dict[str, Any]], Dict[str, Any]]
    risk: str = "low"
    side_effects: bool = False
    category: str = "general"

    def definition(self) -> Dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "risk": self.risk,
            "side_effects": self.side_effects,
            "category": self.category,
        }


@dataclass
class ToolResult:
    ok: bool
    tool: str
    output: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    decision: Optional[Dict[str, Any]] = None
    requires_approval: bool = False
    approval_id: Optional[str] = None
    duration_ms: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "tool": self.tool,
            "output": self.output,
            "error": self.error,
            "decision": self.decision,
            "requires_approval": self.requires_approval,
            "approval_id": self.approval_id,
            "duration_ms": round(self.duration_ms, 2),
        }


class ToolRegistry:
    """Registers and executes tools under Guardian policy."""

    def __init__(
        self,
        config: Any,
        guardian: Guardian,
        memory: Any = None,
        runtime: Any = None,
        conversations: Any = None,
        hardware: Any = None,
        paths: Any = None,
        notifications: Any = None,
        audit: Any = None,
    ) -> None:
        self.config = config
        self.guardian = guardian
        self.memory = memory
        self.runtime = runtime
        self.conversations = conversations
        self.hardware = hardware
        self.paths = paths
        self.audit = audit
        self.notifications = notifications
        self._tools: Dict[str, ToolSpec] = {}
        self._executions = 0
        self._failures = 0
        self._register_builtins()

    # ------------------------------------------------------------------ #
    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            log.debug("Replacing tool %s", spec.name)
        self._tools[spec.name] = spec

    def unregister(self, name: str) -> bool:
        return self._tools.pop(name, None) is not None

    def get(self, name: str) -> Optional[ToolSpec]:
        return self._tools.get(name)

    def names(self) -> List[str]:
        return sorted(self._tools)

    def definitions(self) -> List[Dict[str, Any]]:
        return [spec.definition() for spec in self._tools.values()]

    def describe(self) -> List[Dict[str, Any]]:
        return [spec.to_dict() for spec in sorted(self._tools.values(), key=lambda s: s.name)]

    # ------------------------------------------------------------------ #
    def execute(
        self,
        name: str,
        arguments: Optional[Dict[str, Any]] = None,
        approved: bool = False,
        approval_id: Optional[str] = None,
    ) -> ToolResult:
        started = time.monotonic()
        arguments = arguments or {}
        spec = self._tools.get(name)
        if spec is None:
            return ToolResult(
                ok=False,
                tool=name,
                error=f"Unknown tool: {name}",
                duration_ms=(time.monotonic() - started) * 1000,
            )
        decision: Decision = self.guardian.check_tool(
            name, risk=spec.risk, side_effects=spec.side_effects, arguments=arguments
        )
        if not decision.allowed:
            if decision.requires_confirmation and (approved or approval_id):
                try:
                    if approval_id:
                        self.guardian.approve(approval_id)
                    decision = Decision(True, spec.risk, "approved by user")
                except Exception as exc:  # noqa: BLE001
                    self._failures += 1
                    return ToolResult(
                        ok=False,
                        tool=name,
                        error=f"Approval failed: {exc}",
                        decision=decision.to_dict(),
                        duration_ms=(time.monotonic() - started) * 1000,
                    )
            else:
                self._failures += 1
                return ToolResult(
                    ok=False,
                    tool=name,
                    error=decision.reason,
                    decision=decision.to_dict(),
                    requires_approval=decision.requires_confirmation,
                    approval_id=decision.approval_id,
                    duration_ms=(time.monotonic() - started) * 1000,
                )
        self._executions += 1
        try:
            output = spec.handler(arguments)
            ok = True
            error = None
        except Exception as exc:  # noqa: BLE001 - tool failures are data, not crashes
            output = None
            ok = False
            error = f"{type(exc).__name__}: {exc}"
            self._failures += 1
            log.warning("Tool %s failed: %s", name, error)
        result = ToolResult(
            ok=ok,
            tool=name,
            output=output,
            error=error,
            decision=decision.to_dict(),
            duration_ms=(time.monotonic() - started) * 1000,
        )
        if self.audit is not None:
            self.audit.record(
                "tool.execute",
                actor="assistant",
                target=name,
                outcome="success" if ok else "failed",
                severity="warning" if not ok else "info",
                risk=spec.risk,
                side_effects=spec.side_effects,
                duration_ms=round(result.duration_ms, 2),
                error=error,
            )
        return result

    def execute_tool_calls(self, tool_calls: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Normalise provider tool calls and execute them.

        Accepts both OpenAI and Ollama shapes; returns messages ready to be fed
        back to the model as ``role: tool`` entries.
        """
        results: List[Dict[str, Any]] = []
        for call in tool_calls:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict):
                continue
            name = str(function.get("name") or "")
            raw_args = function.get("arguments") or {}
            if isinstance(raw_args, str):
                import json

                try:
                    raw_args = json.loads(raw_args)
                except json.JSONDecodeError:
                    raw_args = {}
            if not isinstance(raw_args, dict):
                raw_args = {}
            result = self.execute(name, raw_args)
            import json

            results.append(
                {
                    "role": "tool",
                    "tool_name": name,
                    "tool_call_id": call.get("id") or name,
                    "content": json.dumps(
                        result.output if result.ok else {"error": result.error},
                        default=str,
                    )[:8000],
                    "ok": result.ok,
                    "requires_approval": result.requires_approval,
                    "approval_id": result.approval_id,
                }
            )
        return results

    # ------------------------------------------------------------------ #
    def status(self) -> Dict[str, Any]:
        return {
            "tools": len(self._tools),
            "executions": self._executions,
            "failures": self._failures,
            "names": self.names(),
        }

    # ------------------------------------------------------------------ #
    # builtin tools
    # ------------------------------------------------------------------ #
    def _register_builtins(self) -> None:
        self.register(
            ToolSpec(
                name="time.now",
                description="Current date and time in UTC and local time.",
                parameters={"type": "object", "properties": {}, "required": []},
                handler=self._tool_time,
                risk="low",
                category="system",
            )
        )
        self.register(
            ToolSpec(
                name="system.hardware",
                description="Summary of the machine's CPU, memory and GPU resources.",
                parameters={"type": "object", "properties": {}, "required": []},
                handler=self._tool_hardware,
                risk="low",
                category="system",
            )
        )
        self.register(
            ToolSpec(
                name="ai.status",
                description="Current AI provider, active model and runtime resource usage.",
                parameters={"type": "object", "properties": {}, "required": []},
                handler=self._tool_ai_status,
                risk="low",
                category="system",
            )
        )
        self.register(
            ToolSpec(
                name="math.evaluate",
                description="Evaluate a simple arithmetic expression safely (no variables).",
                parameters={
                    "type": "object",
                    "properties": {
                        "expression": {"type": "string", "description": "e.g. (3+4)*12/7"}
                    },
                    "required": ["expression"],
                },
                handler=self._tool_math,
                risk="low",
                category="utility",
            )
        )
        if self.memory is not None:
            self.register(
                ToolSpec(
                    name="memory.search",
                    description="Search LOKI's long term memory for relevant facts.",
                    parameters={
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
                        },
                        "required": ["query"],
                    },
                    handler=self._tool_memory_search,
                    risk="low",
                    category="memory",
                )
            )
            self.register(
                ToolSpec(
                    name="memory.store",
                    description="Store a durable fact or preference in LOKI's memory.",
                    parameters={
                        "type": "object",
                        "properties": {
                            "content": {"type": "string"},
                            "kind": {
                                "type": "string",
                                "enum": ["fact", "preference", "event", "task", "note"],
                            },
                            "importance": {"type": "number", "minimum": 0, "maximum": 1},
                        },
                        "required": ["content"],
                    },
                    handler=self._tool_memory_store,
                    risk="medium",
                    side_effects=True,
                    category="memory",
                )
            )
        if self.paths is not None:
            self.register(
                ToolSpec(
                    name="filesystem.list",
                    description="List files inside the LOKI sandbox directory.",
                    parameters={
                        "type": "object",
                        "properties": {"path": {"type": "string"}},
                        "required": [],
                    },
                    handler=self._tool_fs_list,
                    risk="low",
                    category="filesystem",
                )
            )
            self.register(
                ToolSpec(
                    name="filesystem.read",
                    description="Read a UTF-8 text file inside the LOKI sandbox (max 256 KB).",
                    parameters={
                        "type": "object",
                        "properties": {
                            "path": {"type": "string"},
                            "max_bytes": {"type": "integer", "maximum": MAX_READ_BYTES},
                        },
                        "required": ["path"],
                    },
                    handler=self._tool_fs_read,
                    risk="low",
                    category="filesystem",
                )
            )

    # -- handlers ------------------------------------------------------- #
    def _tool_time(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        local = time.localtime()
        return {
            "utc": utc_now_iso(),
            "local": time.strftime("%Y-%m-%d %H:%M:%S %Z", local),
            "timezone": time.strftime("%Z", local) or "unknown",
            "epoch": int(time.time()),
        }

    def _tool_hardware(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.hardware is None:
            return {"error": "hardware profile unavailable"}
        profile = self.hardware
        return {
            "os": f"{profile.os_name} ({profile.arch})",
            "cpu": f"{profile.cpu_model} — {profile.cpu_threads} threads",
            "ram_total": human_bytes(profile.total_ram_bytes),
            "ram_available": human_bytes(profile.available_ram_bytes),
            "gpus": [gpu.name for gpu in profile.gpus],
            "acceleration": profile.acceleration,
            "inference_budget": human_bytes(profile.inference_budget_bytes()),
            "tier": profile.tier(),
        }

    def _tool_ai_status(self, _arguments: Dict[str, Any]) -> Dict[str, Any]:
        if self.runtime is None:
            return {"error": "runtime manager unavailable"}
        status = self.runtime.status()
        resources = status.get("resources", {})
        return {
            "ready": status.get("ready"),
            "active": status.get("active"),
            "in_use": status.get("in_use"),
            "hardware_tier": status.get("hardware_tier"),
            "ram_available": resources.get("ram_available_human"),
            "free_vram": resources.get("vram_human"),
            "pressure": resources.get("pressure"),
        }

    def _tool_math(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        expression = str(arguments.get("expression") or "").strip()
        if not expression:
            return {"error": "expression is required"}
        value = _safe_arithmetic(expression)
        return {"expression": expression, "result": value}

    def _tool_memory_search(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        query = str(arguments.get("query") or "")
        limit = int(arguments.get("limit") or 5)
        records = self.memory.recall(query, limit=max(1, min(20, limit)))
        return {"results": [record.to_dict() for record in records]}

    def _tool_memory_store(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        record = self.memory.remember(
            content=str(arguments.get("content") or ""),
            kind=str(arguments.get("kind") or "fact"),
            importance=float(arguments.get("importance") or 0.6),
            source="assistant",
        )
        return {"stored": record.to_dict()}

    def _tool_fs_list(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        raw = arguments.get("path") or str(self.paths.data_dir)
        target = self.guardian.validate_path(raw)
        if not target.exists():
            return {"error": f"No such directory: {target}"}
        entries = []
        for entry in sorted(target.iterdir(), key=lambda item: item.name)[:200]:
            try:
                stat = entry.stat()
                entries.append(
                    {
                        "name": entry.name,
                        "type": "dir" if entry.is_dir() else "file",
                        "size": stat.st_size,
                    }
                )
            except OSError:
                continue
        return {"path": str(target), "entries": entries}

    def _tool_fs_read(self, arguments: Dict[str, Any]) -> Dict[str, Any]:
        raw = arguments.get("path")
        if not raw:
            return {"error": "path is required"}
        target = self.guardian.validate_path(raw)
        if not target.is_file():
            return {"error": f"Not a file: {target}"}
        limit = min(int(arguments.get("max_bytes") or MAX_READ_BYTES), MAX_READ_BYTES)
        with open(target, "rb") as handle:
            data = handle.read(limit)
        return {
            "path": str(target),
            "bytes": len(data),
            "truncated": target.stat().st_size > len(data),
            "content": data.decode("utf-8", errors="replace"),
        }


# --------------------------------------------------------------------------- #
# safe arithmetic
# --------------------------------------------------------------------------- #
_ALLOWED_FUNCS = {
    "abs": abs,
    "round": round,
    "min": min,
    "max": max,
    "sum": sum,
    "sqrt": math.sqrt,
    "log": math.log,
    "log10": math.log10,
    "exp": math.exp,
    "sin": math.sin,
    "cos": math.cos,
    "tan": math.tan,
    "floor": math.floor,
    "ceil": math.ceil,
    "pi": math.pi,
    "e": math.e,
}


def _safe_arithmetic(expression: str) -> Any:
    if len(expression) > 400:
        raise ValueError("expression too long")
    tree = ast.parse(expression, mode="eval")

    def _eval(node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return _eval(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)):
                return node.value
            raise ValueError("only numbers are allowed")
        if isinstance(node, ast.BinOp):
            left, right = _eval(node.left), _eval(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Div):
                return left / right
            if isinstance(node.op, ast.FloorDiv):
                return left // right
            if isinstance(node.op, ast.Mod):
                return left % right
            if isinstance(node.op, ast.Pow):
                if abs(right) > 64:
                    raise ValueError("exponent too large")
                return left**right
            raise ValueError("unsupported operator")
        if isinstance(node, ast.UnaryOp):
            value = _eval(node.operand)
            if isinstance(node.op, ast.USub):
                return -value
            if isinstance(node.op, ast.UAdd):
                return +value
            raise ValueError("unsupported unary operator")
        if isinstance(node, ast.Call):
            if not isinstance(node.func, ast.Name) or node.func.id not in _ALLOWED_FUNCS:
                raise ValueError("function not allowed")
            if node.keywords:
                raise ValueError("keyword arguments are not allowed")
            args = [_eval(argument) for argument in node.args]
            return _ALLOWED_FUNCS[node.func.id](*args)
        if isinstance(node, ast.Name):
            if node.id in _ALLOWED_FUNCS and isinstance(_ALLOWED_FUNCS[node.id], float):
                return _ALLOWED_FUNCS[node.id]
            raise ValueError("unknown name")
        raise ValueError(f"unsupported syntax: {type(node).__name__}")

    return _eval(tree)


__all__ = ["ToolSpec", "ToolResult", "ToolRegistry", "MAX_READ_BYTES"]
