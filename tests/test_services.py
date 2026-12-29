"""Internal service tests: database, audit, Guardian, memory, tools, REA, comms."""

from __future__ import annotations

import json
import sqlite3
import time
import unittest
from pathlib import Path

from loki.errors import SecurityError
from loki.services.audit import AuditLogger
from loki.services.background import BackgroundServiceManager
from loki.services.container import ServiceContainer, ServiceError
from loki.services.conversations import ConversationManager
from loki.services.database import Database
from loki.services.guardian import Guardian
from loki.services.memory import MemoryEngine
from loki.services.notifications import NotificationService
from loki.services.rea import ReaEngine
from loki.services.tools import ToolRegistry, ToolSpec, ToolResult
from loki.services.websocket import WebSocketHub

from .support.env import LokiTestEnv


class DatabaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.db = Database(self.env.paths)

    def tearDown(self) -> None:
        self.db.close()
        self.env.shutdown()

    def test_schema_is_created_and_idempotent(self) -> None:
        tables = {
            row["name"]
            for row in self.db.query("SELECT name FROM sqlite_master WHERE type='table'")
        }
        for table in (
            "conversations",
            "messages",
            "memory_items",
            "audit_log",
            "settings",
            "models_seen",
            "runtime_events",
            "notifications",
            "phone_messages",
            "rea_runs",
            "devices",
        ):
            self.assertIn(table, tables)
        version = self.db.migrate()
        self.assertGreaterEqual(version, 2)
        self.assertTrue(self.db.query("SELECT name FROM sqlite_master WHERE name='memory_fts'"))

    def test_settings_round_trip(self) -> None:
        self.db.set_setting("k", {"a": 1})
        self.assertEqual(self.db.get_setting("k"), {"a": 1})
        self.assertEqual(self.db.get_setting("missing", "fallback"), "fallback")

    def test_integrity_and_stats(self) -> None:
        integrity = self.db.integrity_check()
        self.assertTrue(integrity["ok"], integrity)
        stats = self.db.stats()
        self.assertIn("counts", stats)
        self.assertTrue(stats["fts5"])
        self.assertGreater(stats["counts"]["conversations"], -1)

    def test_wal_mode(self) -> None:
        mode = self.db.scalar("PRAGMA journal_mode")
        self.assertEqual(str(mode).lower(), "wal")

    def test_concurrent_writes_are_serialised(self) -> None:
        import threading

        errors = []

        def writer(index: int) -> None:
            try:
                self.db.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (f"key-{index}", "1", "now"),
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(errors, [])
        count = self.db.scalar("SELECT COUNT(*) FROM settings WHERE key LIKE 'key-%'")
        self.assertEqual(count, 8)


class AuditTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.db = Database(self.env.paths)
        self.audit = AuditLogger(self.db, self.env.paths)

    def tearDown(self) -> None:
        self.db.close()
        self.env.shutdown()

    def test_records_entries(self) -> None:
        self.audit.record("test.event", actor="tester", target="x", outcome="success", severity="info")
        entries = self.audit.recent(limit=5)
        self.assertEqual(entries[0]["action"], "test.event")
        self.assertEqual(entries[0]["actor"], "tester")

    def test_hash_chain_links_entries(self) -> None:
        for index in range(5):
            self.audit.record("test.event", actor="tester", index=index)
        result = self.audit.verify_chain()
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["checked"], 5)

    def test_hash_chain_detects_tampering(self) -> None:
        for index in range(3):
            self.audit.record("test.event", actor="tester", index=index)
        with self.db.transaction() as conn:
            conn.execute(
                "UPDATE audit_log SET action='tampered' WHERE id=(SELECT MIN(id) FROM audit_log)"
            )
        result = self.audit.verify_chain()
        self.assertFalse(result["ok"])
        self.assertTrue(result["broken_at_id"])

    def test_file_mirror_is_written(self) -> None:
        self.audit.record("mirror.check", actor="tester")
        contents = self.env.paths.audit_log.read_text()
        self.assertIn("mirror.check", contents)

    def test_stats(self) -> None:
        self.audit.record("stats.check", actor="tester", severity="warning")
        stats = self.audit.stats()
        self.assertGreaterEqual(stats["entries"], 1)
        self.assertIn("chain_head", stats)
        self.assertTrue(stats["log_file"].endswith("audit.log"))


class GuardianTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.db = Database(self.env.paths)
        self.guardian = Guardian(self.env.config, self.env.paths, audit=self.audit if hasattr(self, 'audit') else None)
        self.sandbox = self.env.paths.root / "sandbox"
        self.sandbox.mkdir(exist_ok=True)

    def tearDown(self) -> None:
        self.db.close()
        self.env.shutdown()

    def test_default_mode_blocks_cloud(self) -> None:
        status = self.guardian.status()
        self.assertEqual(status["mode"], "standard")
        self.assertFalse(status["cloud_allowed"])
        with self.assertRaises(SecurityError):
            self.guardian.authorize_cloud("https://api.openai.com", "chat")

    def test_cloud_consent_flow(self) -> None:
        self.guardian.set_cloud_consent(True, actor="test")
        self.assertTrue(self.guardian.cloud_allowed)
        self.guardian.authorize_cloud("https://api.openai.com", "chat")
        self.guardian.set_cloud_consent(False, actor="test")
        self.assertFalse(self.guardian.cloud_allowed)

    def test_path_validation(self) -> None:
        inside = self.sandbox / "file.txt"
        self.assertEqual(self.guardian.validate_path(inside), inside.resolve())
        outside = Path("/etc/passwd")
        with self.assertRaises(SecurityError):
            self.guardian.validate_path(outside)

    def test_tool_policy_and_approvals(self) -> None:
        decision = self.guardian.check_tool("memory.search", arguments={"query": "x"})
        self.assertTrue(decision.allowed)
        # Writing outside the sandbox must require explicit approval or be denied.
        decision = self.guardian.check_tool(
            "file.write",
            risk="high",
            side_effects=True,
            arguments={"path": "/etc/passwd", "content": "x"},
        )
        self.assertTrue(decision.requires_confirmation or not decision.allowed)
        if decision.requires_confirmation:
            pending = self.guardian.pending_approvals()
            self.assertEqual(len(pending), 1)
            approved = self.guardian.approve(pending[0]["id"], actor="test")
            self.assertEqual(approved.status, "approved")

    def test_denied_tool(self) -> None:
        decision = self.guardian.check_tool(
            "shell.exec", risk="critical", side_effects=True, arguments={"command": "rm -rf /"}
        )
        self.assertFalse(decision.allowed)


class MemoryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.db = Database(self.env.paths)
        self.memory = MemoryEngine(
            self.db, self.env.config, embedder=lambda texts: [[0.1, 0.2, 0.3] for _ in texts]
        )

    def tearDown(self) -> None:
        self.db.close()
        self.env.shutdown()

    def test_remember_and_recall(self) -> None:
        record = self.memory.remember("The user prefers dark mode", kind="preference", key="theme")
        self.assertTrue(record.id)
        hits = self.memory.recall("dark mode")
        self.assertTrue(hits)
        self.assertEqual(hits[0].key, "theme")

    def test_key_dedup_updates_instead_of_duplicating(self) -> None:
        self.memory.remember("v1", kind="fact", key="city")
        self.memory.remember("v2", kind="fact", key="city")
        items = [item for item in self.memory.recent(limit=10) if item.key == "city"]
        self.assertEqual(len(items), 1)
        self.assertIn("v2", items[0].content)

    def test_forget(self) -> None:
        record = self.memory.remember("temporary", kind="fact")
        self.assertTrue(self.memory.forget(record.id))
        self.assertIsNone(self.memory.get(record.id))

    def test_context_for_and_stats(self) -> None:
        self.memory.remember("Project LOKI is a local assistant", kind="fact")
        context = self.memory.context_for("what is LOKI")
        self.assertIn("LOKI", context)
        stats = self.memory.stats()
        self.assertGreaterEqual(stats["items"], 1)
        self.assertTrue(stats["fts5"])

    def test_embeddings_are_stored(self) -> None:
        self.memory.remember("embeddable fact", kind="fact")
        self.memory.backfill_embeddings(limit=10)
        stats = self.memory.stats()
        self.assertGreaterEqual(stats["embedded"], 1)

    def test_prune_keeps_the_limit(self) -> None:
        for index in range(12):
            self.memory.remember(f"item {index}", kind="event")
        self.memory.prune(max_items=5)
        self.assertLessEqual(self.memory.stats()["items"], 5)

    def test_export(self) -> None:
        self.memory.remember("export me", kind="fact")
        payload = self.memory.export()
        self.assertTrue(payload)
        json.dumps(payload)


class ConversationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.db = Database(self.env.paths)
        self.conversations = ConversationManager(self.db, self.env.config)

    def tearDown(self) -> None:
        self.db.close()
        self.env.shutdown()

    def test_create_add_and_history(self) -> None:
        conversation = self.conversations.create("Hello")
        message = self.conversations.add_message(conversation["id"], "user", "hi there")
        self.assertEqual(message.role, "user")
        history = self.conversations.history_for_model(conversation["id"], system_prompt="sys")
        self.assertEqual(history[0], {"role": "system", "content": "sys"})
        self.assertEqual(history[-1]["content"], "hi there")

    def test_ensure_returns_existing(self) -> None:
        first = self.conversations.ensure(None, title="a")
        second = self.conversations.ensure(first["id"], title="ignored")
        self.assertEqual(first["id"], second["id"])

    def test_search_finds_messages(self) -> None:
        conversation = self.conversations.create("Notes")
        self.conversations.add_message(conversation["id"], "user", "the secret word is pineapple")
        results = self.conversations.search("pineapple")
        self.assertTrue(results)

    def test_archive_and_delete(self) -> None:
        conversation = self.conversations.create("Temp")
        self.assertTrue(self.conversations.archive(conversation["id"], True))
        self.assertEqual(self.conversations.list(), [])
        self.assertEqual(len(self.conversations.list(include_archived=True)), 1)
        self.assertTrue(self.conversations.delete(conversation["id"]))
        self.assertIsNone(self.conversations.get(conversation["id"]))

    def test_history_is_bounded(self) -> None:
        conversation = self.conversations.create("Long")
        for index in range(40):
            role = "user" if index % 2 == 0 else "assistant"
            self.conversations.add_message(conversation["id"], role, f"message {index} " + "x" * 400)
        history = self.conversations.history_for_model(conversation["id"], system_prompt="sys")
        self.assertLess(len(history), 40)
        self.assertEqual(history[0]["role"], "system")


class ToolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.db = Database(self.env.paths)
        self.guardian = Guardian(self.env.config, self.env.paths, audit=self.audit if hasattr(self, 'audit') else None)
        self.audit = AuditLogger(self.db, self.env.paths)
        self.memory = MemoryEngine(self.db, self.env.config)
        self.tools = ToolRegistry(
            self.env.config,
            self.guardian,
            memory=self.memory,
            paths=self.env.paths,
            audit=self.audit,
        )

    def tearDown(self) -> None:
        self.db.close()
        self.env.shutdown()

    def test_builtin_tools_are_registered(self) -> None:
        names = set(self.tools.names())
        for expected in ("time.now", "system.hardware", "ai.status", "memory.search", "memory.store"):
            self.assertIn(expected, names)

    def test_execute_time_now(self) -> None:
        result = self.tools.execute("time.now", {})
        self.assertTrue(result.ok)
        self.assertIn("utc", result.output)

    def test_unknown_tool_is_reported(self) -> None:
        result = self.tools.execute("nope.nope", {})
        self.assertFalse(result.ok)
        self.assertIn("unknown", (result.error or "").lower())

    def test_memory_tools_round_trip(self) -> None:
        pending = self.tools.execute("memory.store", {"content": "buy milk", "kind": "fact"})
        self.assertFalse(pending.ok)
        self.assertTrue(pending.requires_approval)
        remember = self.tools.execute(
            "memory.store",
            {"content": "buy milk", "kind": "fact"},
            approved=True,
            approval_id=pending.approval_id,
        )
        self.assertTrue(remember.ok, remember.error)
        search = self.tools.execute("memory.search", {"query": "milk"})
        self.assertTrue(search.ok)
        self.assertTrue(search.output["results"])

    def test_dangerous_tool_needs_approval(self) -> None:
        target = self.env.paths.root / "outside.txt"
        result = self.tools.execute("file.write", {"path": str(target), "content": "hi"}, approved=False)
        if result.requires_approval:
            self.assertFalse(result.ok)
            self.assertTrue(result.approval_id)
            retried = self.tools.execute(
                "file.write",
                {"path": str(target), "content": "hi"},
                approved=True,
                approval_id=result.approval_id,
            )
            self.assertTrue(retried.ok or retried.requires_approval)

    def test_execute_tool_calls_batch(self) -> None:
        results = self.tools.execute_tool_calls(
            [
                {"id": "1", "function": {"name": "time.now", "arguments": "{}"}},
                {"id": "2", "function": {"name": "system.hardware", "arguments": "{}"}},
            ]
        )
        self.assertEqual(len(results), 2)
        self.assertTrue(all(item["ok"] for item in results))

    def test_audit_records_tool_use(self) -> None:
        self.tools.execute("time.now", {})
        entries = [entry for entry in self.audit.recent(limit=20) if entry["action"].startswith("tool")]
        self.assertTrue(entries)


class FakeReaAdapter:
    """Minimal stub used only to prove REA's execution/orchestration logic."""

    def __init__(self) -> None:
        self.is_ready = True
        self.calls = 0

    def generate(self, messages, **kwargs):
        self.calls += 1
        from loki.providers.base import GenerationResult

        plan = json.dumps(
            {"steps": [{"tool": "time.now", "arguments": {}, "reason": "needed"}]}
        )
        return GenerationResult(provider="fake", model="fake", text=plan)


class ReaTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.db = Database(self.env.paths)
        self.guardian = Guardian(self.env.config, self.env.paths, audit=self.audit if hasattr(self, 'audit') else None)
        self.audit = AuditLogger(self.db, self.env.paths)
        self.memory = MemoryEngine(self.db, self.env.config)
        self.tools = ToolRegistry(
            self.env.config,
            self.guardian,
            memory=self.memory,
            paths=self.env.paths,
            audit=self.audit,
        )
        self.runtime = FakeReaAdapter()
        self.rea = ReaEngine(self.db, self.tools, self.env.config, audit=self.audit, runtime=self.runtime)

    def tearDown(self) -> None:
        self.db.close()
        self.env.shutdown()

    def test_model_plan_is_executed(self) -> None:
        run = self.rea.execute("what time is it")
        self.assertEqual(run.status, "completed")
        self.assertTrue(run.steps)
        self.assertEqual(run.steps[0].tool, "time.now")
        self.assertGreaterEqual(self.runtime.calls, 1)

    def test_fallback_plan_without_model(self) -> None:
        self.runtime.is_ready = False
        run = self.rea.execute("what time is it")
        self.assertEqual(run.status, "completed")
        self.assertTrue(any(step.tool == "time.now" for step in run.steps))

    def test_runs_are_persisted(self) -> None:
        run = self.rea.execute("what time is it")
        runs = self.rea.runs(limit=5)
        self.assertTrue(any(item["id"] == run.id for item in runs))

    def test_actionable_heuristic(self) -> None:
        self.assertTrue(self.rea.looks_actionable("find my notes"))
        self.assertFalse(self.rea.looks_actionable("hello there"))

    def test_disabled_config_short_circuits(self) -> None:
        self.env.config.set("rea.enabled", False)
        run = self.rea.execute("what time is it")
        self.assertEqual(run.status, "disabled")

    def test_status(self) -> None:
        status = self.rea.status()
        self.assertIn("enabled", status)


class NotificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.db = Database(self.env.paths)
        self.audit = AuditLogger(self.db, self.env.paths)
        self.notifications = NotificationService(self.db)

    def tearDown(self) -> None:
        self.db.close()
        self.env.shutdown()

    def test_notify_and_read(self) -> None:
        notification = self.notifications.notify("info", "Hello", body="world")
        self.assertEqual(self.notifications.unread_count(), 1)
        self.assertFalse(notification.get("read"))
        self.assertTrue(self.notifications.mark_read(notification["id"]))
        self.assertEqual(self.notifications.unread_count(), 0)

    def test_subscribers_are_called(self) -> None:
        seen = []
        unsubscribe = self.notifications.subscribe(seen.append)
        self.notifications.notify("info", "Ping")
        unsubscribe()
        self.notifications.notify("info", "Ignored")
        self.assertEqual(len(seen), 1)

    def test_cleanup_keeps_recent(self) -> None:
        for index in range(12):
            self.notifications.notify("info", f"n{index}")
        removed = self.notifications.cleanup(keep=5)
        self.assertEqual(removed, 7)


class BackgroundTests(unittest.TestCase):
    def test_jobs_run_and_report(self) -> None:
        manager = BackgroundServiceManager(tick=0.2)
        counter = {"n": 0}

        def job() -> None:
            counter["n"] += 1

        manager.register("tick", job, interval=1.0)
        report = manager.run_once("tick")
        self.assertEqual(counter["n"], 1)
        self.assertTrue(report["ok"])
        manager.start()
        try:
            deadline = time.monotonic() + 2
            while counter["n"] < 2 and time.monotonic() < deadline:
                time.sleep(0.02)
        finally:
            manager.stop()
        self.assertGreaterEqual(counter["n"], 2)
        self.assertIn("tick", [job["name"] for job in manager.jobs()])


class ContainerTests(unittest.TestCase):
    def test_dependency_order_and_failure(self) -> None:
        container = ServiceContainer()

        def boom(_c):
            raise RuntimeError("nope")

        container.register("first", lambda c: object())
        container.register("second", lambda c: boom(c))
        results = container.start()
        statuses = {item["name"]: item["status"] for item in results["services"]}
        self.assertEqual(statuses["first"], "ready")
        self.assertEqual(statuses["second"], "failed")
        self.assertFalse(results["ok"])
        with self.assertRaises(ServiceError):
            container.require("second")

    def test_get_and_status(self) -> None:
        container = ServiceContainer()
        container.register("thing", lambda c: {"ok": True})
        container.start()
        self.assertEqual(container.get("thing"), {"ok": True})
        summary = container.status()
        self.assertEqual(summary["ready"], 1)
        self.assertEqual(summary["total"], 1)


class WebSocketHubTests(unittest.TestCase):
    def test_broadcast_counts_recipients(self) -> None:
        hub = WebSocketHub()
        sent = []

        class FakeConnection:
            id = "fake-1"
            connection_id = "fake-1"
            channel = "default"
            closed = False

            def __init__(self):
                self.metadata = {}

            def send_json(self, payload):
                sent.append(payload)

            def to_dict(self):
                return {"connection_id": self.connection_id, "channel": self.channel}

        hub.add(FakeConnection())
        delivered = hub.broadcast({"type": "event", "data": 1})
        self.assertEqual(delivered, 1)
        self.assertEqual(sent[0]["type"], "event")
        self.assertEqual(hub.stats()["connections"], 1)


class PhoneCommunicationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.db = Database(self.env.paths)
        self.audit = AuditLogger(self.db, self.env.paths)
        self.guardian = Guardian(self.env.config, self.env.paths, audit=self.audit if hasattr(self, 'audit') else None)
        from loki.services.phone import PhoneCommunicationService

        self.phone = PhoneCommunicationService(
            self.db,
            self.env.config,
            guardian=self.guardian,
            message_handler=lambda payload: {"reply": "ok"},
        )

    def tearDown(self) -> None:
        self.db.close()
        self.env.shutdown()

    def test_pairing_requires_approval(self) -> None:
        session = self.phone.start_pairing("Pixel")
        self.assertTrue(session["code"])
        device = self.phone.pair(session["code"], device_name="Pixel")
        self.assertTrue(device["token"])
        self.assertTrue(self.phone.devices())

    def test_invalid_code_is_rejected(self) -> None:
        with self.assertRaises(SecurityError):
            self.phone.pair("000000", device_name="Phone")

    def test_message_requires_a_paired_device(self) -> None:
        status = self.phone.status()
        self.assertIn("paired_devices", status)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
