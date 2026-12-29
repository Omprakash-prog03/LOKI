"""Assistant service: conversation pipeline that ties every LOKI subsystem together.

Flow per turn: persist the user message → recall memory → build bounded context →
call the active model (with tool calling) → execute tools under Guardian policy →
persist the reply → record an episodic memory.  When no model is available the
assistant degrades honestly: it can still answer with tools/REA and explains how
to enable inference instead of pretending to think.
"""

from __future__ import annotations

import json
import threading
import time
from typing import Any, Dict, Iterator, List, Optional

from ..errors import InferenceError, ProviderError, ProviderUnavailable
from ..logging_setup import get_logger
from ..utils import human_bytes, utc_now_iso
from ..version import __version__

log = get_logger("core.assistant")

MAX_TOOL_ROUNDS = 3
NO_MODEL_MESSAGE = (
    "LOKI has no AI model initialised right now, so I cannot generate a free-form answer. "
    "Open AI SYSTEM to install/select a local model, or connect an OpenAI compatible endpoint. "
    "Everything else (memory, diagnostics, tools, REA) keeps working."
)


class AssistantService:
    """The single entry point for producing assistant replies."""

    def __init__(
        self,
        config: Any,
        conversations: Any,
        memory: Any,
        tools: Any,
        runtime: Any,
        rea: Any = None,
        guardian: Any = None,
        audit: Any = None,
        notifications: Any = None,
        hardware: Any = None,
    ) -> None:
        self.config = config
        self.conversations = conversations
        self.memory = memory
        self.tools = tools
        self.runtime = runtime
        self.rea = rea
        self.guardian = guardian
        self.audit = audit
        self.notifications = notifications
        self.hardware = hardware
        self._lock = threading.RLock()
        self._turns = 0
        self._failures = 0

    # ------------------------------------------------------------------ #
    @property
    def model_ready(self) -> bool:
        return bool(self.runtime and getattr(self.runtime, "is_ready", False))

    def system_prompt(self, memory_context: str = "") -> str:
        parts = [
            "You are LOKI, a private AI assistant running locally on the user's computer.",
            "Be direct, practical and honest. If you do not know something, say so.",
        ]
        if self.model_ready and self.tools is not None:
            tool_names = ", ".join(self.tools.names())
            if tool_names:
                parts.append(
                    "You can call tools when they genuinely help: "
                    f"{tool_names}. Do not invent tool results."
                )
        if self.hardware is not None:
            gpu = self.hardware.gpus[0].name if self.hardware.gpus else "CPU only"
            parts.append(
                "Environment: "
                f"{self.hardware.os_name} on {self.hardware.arch}, "
                f"{self.hardware.cpu_threads} CPU threads, "
                f"{human_bytes(self.hardware.total_ram_bytes)} RAM, GPU: {gpu}. "
                f"LOKI version {__version__}."
            )
        active = self.runtime.active if self.runtime else None
        if active is not None:
            parts.append(f"Active model: {active.model_id} via {active.provider}.")
        if memory_context:
            parts.append(memory_context)
        parts.append(f"Current time: {utc_now_iso()}.")
        return "\n".join(parts)

    # ------------------------------------------------------------------ #
    def chat(
        self,
        message: str,
        conversation_id: Optional[str] = None,
        use_tools: bool = True,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        metadata: Optional[Dict[str, Any]] = None,
        allow_rea: bool = True,
    ) -> Dict[str, Any]:
        started = time.monotonic()
        message = (message or "").strip()
        if not message:
            raise ValueError("Message cannot be empty")
        conversation = self.conversations.ensure(conversation_id, title=message[:60])
        conversation_id = conversation["id"]
        user_message = self.conversations.add_message(
            conversation_id, "user", message, metadata=metadata or {}
        )

        memory_context = ""
        try:
            memory_context = self.memory.context_for(message, limit=5)
        except Exception as exc:  # noqa: BLE001 - memory is additive
            log.debug("Memory recall failed: %s", exc)

        tool_trace: List[Dict[str, Any]] = []
        reply = ""
        provider = None
        model = None
        error = None
        pending_approval = None

        if self.model_ready:
            messages = self.conversations.history_for_model(
                conversation_id,
                system_prompt=self.system_prompt(memory_context),
            )
            try:
                reply, tool_trace, pending_approval = self._run_with_tools(
                    messages,
                    use_tools=use_tools,
                    max_tokens=max_tokens,
                    temperature=temperature,
                )
                active = self.runtime.active
                provider = active.provider if active else None
                model = active.model_id if active else None
            except (InferenceError, ProviderError, ProviderUnavailable) as exc:
                error = str(exc)
                log.warning("Chat inference failed: %s", exc)
        else:
            # Degraded mode.  REA can still *do* things with tools, so run it for
            # actionable goals; for everything else answer honestly instead of
            # dressing up a canned plan as an answer.
            actionable = bool(
                allow_rea
                and self.rea is not None
                and (
                    self.rea.looks_actionable(message)
                    if hasattr(self.rea, "looks_actionable")
                    else False
                )
            )
            if actionable:
                try:
                    run = self.rea.execute(message)
                    if run.status in {"completed", "awaiting_approval"} and run.steps:
                        reply = run.summary
                        tool_trace = [
                            {"tool": step.tool, "status": step.status, "output": step.output}
                            for step in run.steps
                        ]
                except Exception as exc:  # noqa: BLE001
                    log.info("REA fallback failed: %s", exc)
            if not reply:
                reply = NO_MODEL_MESSAGE
                if memory_context:
                    excerpt = memory_context.strip()
                    if len(excerpt) > 600:
                        excerpt = excerpt[:600].rstrip() + "…"
                    reply += f"\n\nRelevant local memory:\n{excerpt}"
            if error is None:
                error = "no_active_model"

        assistant_message = self.conversations.add_message(
            conversation_id,
            "assistant",
            reply,
            metadata={
                "provider": provider,
                "model": model,
                "tools": tool_trace,
                "error": error,
                "duration_ms": round((time.monotonic() - started) * 1000, 2),
                "degraded": not self.model_ready,
            },
        )
        self._remember_turn(message, reply)
        with self._lock:
            self._turns += 1
            if error:
                self._failures += 1
        if self.audit is not None:
            self.audit.record(
                "assistant.reply",
                actor="assistant",
                target=conversation_id,
                outcome="degraded" if not self.model_ready else "success",
                severity="info",
                provider=provider,
                model=model,
                tools=len(tool_trace),
                duration_ms=round((time.monotonic() - started) * 1000, 2),
            )
        return {
            "conversation_id": conversation_id,
            "reply": reply,
            "user_message": user_message.to_dict(),
            "message": assistant_message.to_dict(),
            "provider": provider,
            "model": model,
            "tools": tool_trace,
            "pending_approval": pending_approval,
            "degraded": not self.model_ready,
            "error": error,
            "duration_ms": round((time.monotonic() - started) * 1000, 2),
        }

    # ------------------------------------------------------------------ #
    def _run_with_tools(
        self,
        messages: List[Dict[str, Any]],
        use_tools: bool = True,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
    ) -> tuple[str, List[Dict[str, Any]], Optional[Dict[str, Any]]]:
        definitions = self.tools.definitions() if (use_tools and self.tools) else None
        trace: List[Dict[str, Any]] = []
        working = [dict(item) for item in messages]
        temperature = 0.7 if temperature is None else temperature
        for round_index in range(MAX_TOOL_ROUNDS + 1):
            result = self.runtime.generate(
                messages=working,
                temperature=temperature,
                max_tokens=max_tokens,
                tools=definitions if round_index < MAX_TOOL_ROUNDS else None,
                timeout=300.0,
            )
            if not result.tool_calls or round_index >= MAX_TOOL_ROUNDS:
                return (result.text or "").strip(), trace, None
            executed = self.tools.execute_tool_calls(result.tool_calls)
            pending = next((item for item in executed if item.get("requires_approval")), None)
            if pending is not None:
                approval_id = pending.get("approval_id")
                note = (
                    "I need your confirmation before running "
                    f"`{pending.get('tool_name')}`. Approve it in the LOKI interface and ask me again."
                )
                trace.append({"tool": pending.get("tool_name"), "status": "awaiting_approval"})
                return note, trace, {
                    "approval_id": approval_id,
                    "tool": pending.get("tool_name"),
                }
            assistant_entry: Dict[str, Any] = {
                "role": "assistant",
                "content": result.text or "",
                "tool_calls": result.tool_calls,
            }
            working.append(assistant_entry)
            for item in executed:
                working.append(
                    {
                        "role": "tool",
                        "content": item["content"],
                        "tool_call_id": item.get("tool_call_id"),
                        "tool_name": item.get("tool_name"),
                    }
                )
                trace.append(
                    {
                        "tool": item.get("tool_name"),
                        "status": "ok" if item.get("ok") else "error",
                        "ok": item.get("ok"),
                    }
                )
        return "", trace, None

    # ------------------------------------------------------------------ #
    def stream_chat(
        self,
        message: str,
        conversation_id: Optional[str] = None,
        temperature: Optional[float] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Server-Sent-Events friendly generator of chat deltas."""
        message = (message or "").strip()
        if not message:
            yield {"type": "error", "error": "empty message"}
            return
        conversation = self.conversations.ensure(conversation_id, title=message[:60])
        conversation_id = conversation["id"]
        self.conversations.add_message(conversation_id, "user", message)
        if not self.model_ready:
            payload = self.chat(message, conversation_id=conversation_id)
            yield {"type": "conversation", "conversation_id": conversation_id}
            yield {"type": "delta", "text": payload["reply"]}
            yield {"type": "done", "message": payload["message"], "degraded": True}
            return
        try:
            memory_context = self.memory.context_for(message, limit=5)
        except Exception:  # noqa: BLE001
            memory_context = ""
        messages = self.conversations.history_for_model(
            conversation_id, system_prompt=self.system_prompt(memory_context)
        )
        yield {"type": "conversation", "conversation_id": conversation_id}
        chunks: List[str] = []
        try:
            for chunk in self.runtime.stream(
                messages=messages,
                temperature=0.7 if temperature is None else temperature,
                timeout=600.0,
            ):
                delta = chunk.get("delta") or ""
                if delta:
                    chunks.append(delta)
                    yield {"type": "delta", "text": delta}
                if chunk.get("done"):
                    break
        except Exception as exc:  # noqa: BLE001
            log.warning("Streaming failed: %s", exc)
            yield {"type": "error", "error": str(exc)}
            return
        reply = "".join(chunks).strip()
        assistant_message = self.conversations.add_message(
            conversation_id,
            "assistant",
            reply,
            metadata={"streamed": True, "model": (self.runtime.active.model_id if self.runtime.active else None)},
        )
        self._remember_turn(message, reply)
        yield {"type": "done", "message": assistant_message.to_dict(), "conversation_id": conversation_id}

    # ------------------------------------------------------------------ #
    def _remember_turn(self, user_message: str, reply: str) -> None:
        """Record a compact episodic memory so LOKI remembers interactions."""
        try:
            summary = f"User: {user_message[:300]}\nLOKI: {reply[:400]}"
            self.memory.remember(
                summary,
                kind="event",
                importance=0.35,
                source="assistant",
                tags=["conversation"],
            )
        except Exception as exc:  # noqa: BLE001 - memory must never break chat
            log.debug("Could not store episodic memory: %s", exc)

    # ------------------------------------------------------------------ #
    def handle_phone_message(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Adapter used by the phone communication service."""
        message = str(payload.get("message") or "")
        conversation_id = payload.get("conversation_id")
        device = payload.get("device") or {}
        result = self.chat(
            message,
            conversation_id=conversation_id,
            metadata={"channel": "phone", "device": device.get("name")},
        )
        return {
            "reply": result["reply"],
            "conversation_id": result["conversation_id"],
            "model": result.get("model"),
            "metadata": {"device": device.get("name"), "degraded": result.get("degraded")},
        }

    # ------------------------------------------------------------------ #
    def status(self) -> Dict[str, Any]:
        with self._lock:
            turns, failures = self._turns, self._failures
        return {
            "ready": self.model_ready,
            "turns": turns,
            "failures": failures,
            "degraded_mode": not self.model_ready,
            "tools_available": len(self.tools.names()) if self.tools else 0,
            "rea_available": bool(self.rea and getattr(self.rea, "enabled", False)),
        }


__all__ = ["AssistantService", "NO_MODEL_MESSAGE"]
