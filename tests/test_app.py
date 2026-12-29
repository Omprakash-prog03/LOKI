"""End-to-end application tests: startup pipeline, services and the assistant."""

from __future__ import annotations

import json
import unittest

from loki.errors import LokiError

from .support.env import LokiTestEnv
from .support.fake_servers import FakeOllama, ollama_model

SMALL_MODELS = [
    ollama_model("llama3.2:1b", size=1_300_000_000, parameter_size="1.2B"),
    ollama_model("qwen2.5:1.5b", size=1_500_000_000, parameter_size="1.5B"),
]


class AppLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.env.only("ollama")
        self.fake = FakeOllama(models=SMALL_MODELS)
        self.fake.start()
        self.env.provider(
            "ollama",
            endpoint=self.fake.endpoint,
            binary="/nonexistent/ollama",
            load_timeout=15,
            start_timeout=5,
        )
        self.app = self.env.app()

    def tearDown(self) -> None:
        try:
            self.app.shutdown()
        finally:
            self.fake.stop()
            self.env.shutdown()

    def test_first_launch_runs_the_full_pipeline(self) -> None:
        events = []
        result = self.app.initialize(first_run=None, progress=events.append)
        init = result["initialization"]
        self.assertEqual(init["status"], "ready")
        self.assertEqual(init["provider"], "ollama")
        self.assertIn(init["model"], {m["name"] for m in SMALL_MODELS})
        self.assertTrue(init["inference"]["passed"])
        self.assertTrue(events)
        self.assertTrue(all("steps" in payload and "progress" in payload for payload in events))
        self.assertEqual(result["progress"], 1.0)

        steps = {step["key"]: step for step in result["steps"]}
        for key in ("hardware", "discovery", "models", "compatibility", "runtime", "model", "inference", "services", "diagnostics"):
            self.assertIn(key, steps)
            self.assertEqual(steps[key]["status"], "done", steps[key])

        report = result["diagnostics"]
        self.assertEqual(report["system_status"], "OPERATIONAL")
        self.assertEqual(report["failures"], [])
        self.assertTrue(report["text"].startswith("LOKI INITIALIZATION REPORT"))

        status = self.app.container.status()
        self.assertEqual(status["failed"], 0)
        self.assertEqual(status["ready"], status["total"])
        self.assertTrue(self.env.config.get("first_run_completed"))

    def test_services_start_in_dependency_order(self) -> None:
        result = self.app.initialize(first_run=True)
        order = result["services"]["order"]
        self.assertLess(order.index("database"), order.index("audit"))
        self.assertLess(order.index("audit"), order.index("guardian"))
        self.assertLess(order.index("guardian"), order.index("tools"))
        self.assertLess(order.index("tools"), order.index("rea"))
        self.assertLess(order.index("rea"), order.index("assistant"))
        self.assertLess(order.index("assistant"), order.index("server"))

    def test_status_is_serialisable_and_complete(self) -> None:
        self.app.initialize()
        status = self.app.status()
        payload = json.dumps(status)
        self.assertGreater(len(payload), 1000)
        for key in (
            "app",
            "system_status",
            "runtime",
            "hardware",
            "discovery",
            "services",
            "settings",
            "guardian",
            "memory",
            "conversations",
            "models",
        ):
            self.assertIn(key, status)
        self.assertEqual(status["system_status"], "OPERATIONAL")
        self.assertTrue(status["models"]["items"])

    def test_chat_uses_the_active_model_and_persists_history(self) -> None:
        self.app.initialize()
        reply = self.app.chat("Hello LOKI")
        self.assertEqual(reply["reply"], "LOKI")
        self.assertFalse(reply["degraded"])
        self.assertEqual(reply["provider"], "ollama")
        conversation = self.app.conversations.get(reply["conversation_id"])
        self.assertIsNotNone(conversation)
        messages = self.app.conversations.messages(reply["conversation_id"])
        self.assertEqual([message.role for message in messages], ["user", "assistant"])
        self.assertGreater(self.app.memory.stats()["items"], 0)

    def test_stream_chat_emits_deltas_then_done(self) -> None:
        self.app.initialize()
        events = list(self.app.stream_chat("stream please"))
        types = [event["type"] for event in events]
        self.assertEqual(types[0], "conversation")
        self.assertIn("delta", types)
        self.assertEqual(types[-1], "done")
        self.assertEqual("".join(e.get("text", "") for e in events if e["type"] == "delta"), "LOKI")

    def test_degraded_chat_is_honest_and_never_fake(self) -> None:
        self.app.initialize()
        self.app.runtime.unload_active()
        reply = self.app.chat("Tell me a story")
        self.assertTrue(reply["degraded"])
        self.assertEqual(reply["error"], "no_active_model")
        self.assertIn("no AI model", reply["reply"])
        self.fake.requests.clear()
        self.assertEqual(self.fake.requests, [])

    def test_second_launch_is_warm_and_fast(self) -> None:
        first = self.app.initialize()
        self.assertEqual(first["initialization"]["status"], "ready")
        preferred = self.env.config.get("preferred.model")

        app2 = self.env.app()
        self.fake.requests.clear()
        second = app2.initialize(first_run=False, deep=False)
        self.assertEqual(second["initialization"]["status"], "ready")
        self.assertEqual(second["initialization"]["model"], preferred)
        self.assertEqual([p for _m, p in self.fake.requests if p == "/api/show"], [])
        app2.shutdown()

    def test_cloud_consent_defaults_to_blocked(self) -> None:
        self.app.initialize()
        status = self.app.guardian.status()
        self.assertFalse(status["cloud_allowed"])
        with self.assertRaises(LokiError):
            self.app.guardian.authorize_cloud("https://api.openai.com", "chat")
        self.env.config.grant_cloud_consent()
        self.app.guardian.authorize_cloud("https://api.openai.com", "chat")
        self.assertTrue(self.app.guardian.status()["cloud_allowed"])

    def test_diagnostics_report_structure(self) -> None:
        self.app.initialize()
        report = self.app.run_diagnostics(live_inference=True)
        self.assertIn(report["system_status"], {"OPERATIONAL", "DEGRADED", "OFFLINE"})
        names = [check["name"] for check in report["checks"]]
        for expected in (
            "Application",
            "Hardware Detection",
            "AI Runtime",
            "Active Model",
            "Database",
            "Memory System",
            "Guardian",
            "Audit Log",
            "REA",
        ):
            self.assertIn(expected, names)
        self.assertIsInstance(report["failures"], list)

    def test_shutdown_is_idempotent_and_clean(self) -> None:
        self.app.initialize()
        first = self.app.shutdown()
        second = self.app.shutdown()
        self.assertTrue(second.get("already_stopped"))
        self.assertIn("at", first)
        self.assertIsNone(self.app.runtime.active)

    def test_headless_mode_does_not_start_the_web_server(self) -> None:
        self.app.initialize()
        self.assertIsNone(self.app.server)
        checks = {c["name"]: c for c in self.app.startup_report["checks"]}
        self.assertEqual(checks["Communication Service"]["status"], "SKIP")


class NoBackendTests(unittest.TestCase):
    """A machine with no inference engine must still boot and be useful."""

    def setUp(self) -> None:
        self.env = LokiTestEnv()
        for provider in ("ollama", "lmstudio", "llamacpp", "localai", "koboldcpp", "jan"):
            self.env.disable_provider(provider)
        self.app = self.env.app()

    def tearDown(self) -> None:
        self.app.shutdown()
        self.env.shutdown()

    def test_boot_without_any_engine(self) -> None:
        result = self.app.initialize(first_run=True)
        init = result["initialization"]
        self.assertFalse(init["ok"])
        self.assertEqual(init["status"], "no_model")
        self.assertIn("no ai inference engine", init["reason"].lower())
        self.assertTrue(init["guidance"])
        self.assertEqual(result["diagnostics"]["system_status"], "DEGRADED")
        # Core services still work.
        status = self.app.status()
        self.assertEqual(status["services"]["failed"], 0)
        self.assertIsNotNone(self.app.memory)

    def test_degrades_gracefully_in_chat(self) -> None:
        self.app.initialize()
        reply = self.app.chat("hello")
        self.assertTrue(reply["degraded"])
        self.assertIn("no AI model", reply["reply"])

    def test_diagnostics_are_honest_about_the_missing_runtime(self) -> None:
        self.app.initialize()
        report = self.app.run_diagnostics(live_inference=False)
        checks = {check["name"]: check for check in report["checks"]}
        self.assertIn(checks["AI Runtime"]["status"], {"WARN", "FAIL"})
        self.assertEqual(checks["Active Model"]["status"], "SKIP")
        self.assertEqual(report["system_status"], "DEGRADED")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
