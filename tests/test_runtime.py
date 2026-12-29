"""Runtime supervision, lifecycle and resource-management tests.

The supervisor really spawns processes and really terminates them; the
"runtimes" it starts are the fake HTTP servers from ``tests/support``, executed
through generated wrapper scripts so discovery, PID tracking and the PID-reuse
guard are exercised exactly as they are in production.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest

from loki.errors import LokiError
from loki.hardware import detect_hardware
from loki.runtime import lifecycle as lc
from loki.runtime.lifecycle import ModelLifecycle
from loki.runtime.resources import ResourceMonitor
from loki.runtime.supervisor import ProcessSupervisor

from .support.env import SUPPORT_DIR, LokiTestEnv
from .support.fake_servers import FakeOllama, free_port, ollama_model


def wait_until(predicate, timeout: float = 8.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class SupervisorTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.supervisor = ProcessSupervisor(self.env.paths)
        self.binary = self.env.fake_binary("ollama", str(SUPPORT_DIR / "fake_ollama_cli.py"))

    def tearDown(self) -> None:
        self.supervisor.shutdown()
        self.env.shutdown()

    def test_spawn_wait_and_stop(self) -> None:
        port = free_port()
        record = self.supervisor.spawn(
            name="ollama",
            command=[self.binary, "serve"],
            env={"OLLAMA_HOST": f"127.0.0.1:{port}"},
            port=port,
            host="127.0.0.1",
            health_url=f"http://127.0.0.1:{port}/api/version",
        )
        self.assertGreater(record.pid, 0)
        self.assertEqual(record.status, "starting")
        self.assertTrue(self.supervisor.wait_healthy("ollama", timeout=20))
        self.assertEqual(self.supervisor.get("ollama").status, "running")
        self.assertTrue(any(item["name"] == "ollama" for item in self.supervisor.list()))
        self.assertTrue(self.supervisor.stop("ollama", timeout=10))
        self.assertIsNone(self.supervisor.get("ollama"))

    def test_second_spawn_reuses_the_running_process(self) -> None:
        port = free_port()
        command = [self.binary, "serve"]
        first = self.supervisor.spawn(
            name="ollama",
            command=command,
            env={"OLLAMA_HOST": f"127.0.0.1:{port}"},
            health_url=f"http://127.0.0.1:{port}/api/version",
        )
        self.assertTrue(self.supervisor.wait_healthy("ollama", timeout=20))
        second = self.supervisor.spawn(
            name="ollama",
            command=command,
            health_url=f"http://127.0.0.1:{port}/api/version",
        )
        self.assertEqual(first.pid, second.pid)
        self.assertEqual(len(self.supervisor.list()), 1)

    def test_does_not_start_a_duplicate_when_the_port_is_taken(self) -> None:
        with FakeOllama() as foreign:
            with self.assertRaises(RuntimeError):
                self.supervisor.spawn(
                    name="ollama",
                    command=[self.binary, "serve"],
                    health_url=f"{foreign.endpoint}/api/version",
                )

    def test_refuses_to_terminate_a_foreign_process(self) -> None:
        """A recycled PID must never be signalled, even if it is in our state file."""
        unrelated = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(45)"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        try:
            state = {
                "updated_at": "2025-01-01T00:00:00Z",
                "processes": [
                    {
                        "name": "ollama",
                        "pid": unrelated.pid,
                        "command": ["/usr/bin/ollama", "serve"],
                        "log_path": str(self.env.paths.log_dir / "ollama.log"),
                        "started_at": "2025-01-01T00:00:00Z",
                        "display_name": "Ollama",
                        "status": "running",
                        "managed": True,
                        "token": "ollama",
                    }
                ],
            }
            self.env.paths.supervisor_file.write_text(json.dumps(state))
            supervisor = ProcessSupervisor(self.env.paths)
            supervisor.stop("ollama", timeout=3)
            # The unrelated process is untouched and keeps running.
            self.assertIsNone(unrelated.poll())
        finally:
            unrelated.terminate()
            unrelated.wait(timeout=10)

    def test_shutdown_stops_everything(self) -> None:
        port = free_port()
        self.supervisor.spawn(
            name="ollama",
            command=[self.binary, "serve"],
            env={"OLLAMA_HOST": f"127.0.0.1:{port}"},
            health_url=f"http://127.0.0.1:{port}/api/version",
        )
        self.assertTrue(self.supervisor.wait_healthy("ollama", timeout=20))
        report = self.supervisor.shutdown()
        self.assertIn("ollama", report.get("stopped", []))
        self.assertEqual(self.supervisor.list(), [])


class LifecycleTests(unittest.TestCase):
    def test_happy_path_is_ordered(self) -> None:
        flow = [
            lc.VALIDATING,
            lc.RUNTIME_STARTING,
            lc.RUNTIME_READY,
            lc.MODEL_LOADING,
            lc.MODEL_READY,
            lc.INFERENCE_TESTING,
            lc.ACTIVE,
        ]
        machine = ModelLifecycle("ollama::llama3.2:3b", provider="ollama", model="llama3.2:3b")
        for state in flow:
            machine.transition(state, detail=f"to {state}")
        self.assertEqual(machine.state, lc.ACTIVE)
        self.assertEqual([event.state for event in machine.events], [lc.DISCOVERING, *flow])
        machine.transition(lc.STOPPING)
        machine.transition(lc.UNAVAILABLE)
        self.assertEqual(machine.state, lc.UNAVAILABLE)

    def test_illegal_transition_raises(self) -> None:
        machine = ModelLifecycle("x::y")
        with self.assertRaises(ValueError):
            machine.transition(lc.ACTIVE)

    def test_error_is_reachable_from_every_state(self) -> None:
        machine = ModelLifecycle("x::y")
        machine.transition(lc.VALIDATING)
        machine.transition(lc.ERROR, error="boom")
        self.assertEqual(machine.state, lc.ERROR)
        snapshot = machine.snapshot()
        self.assertEqual(snapshot["state"], lc.ERROR)
        self.assertEqual(len(snapshot["events"]), 3)
        self.assertEqual(snapshot["events"][-1]["error"], "boom")

    def test_observers_receive_events(self) -> None:
        seen = []
        machine = ModelLifecycle("x::y", on_event=lambda event: seen.append(event.state))
        machine.transition(lc.VALIDATING)
        self.assertEqual(seen, [lc.VALIDATING])

    def test_describe_state_is_human_readable(self) -> None:
        for state in lc.STATES:
            self.assertTrue(lc.describe_state(state))


class ResourceMonitorTests(unittest.TestCase):
    def test_snapshot_and_pressure(self) -> None:
        monitor = ResourceMonitor(detect_hardware())
        snapshot = monitor.snapshot()
        self.assertGreater(snapshot.ram_total_bytes or 0, 0)
        self.assertIn(snapshot.pressure, {"low", "moderate", "high", "critical"})
        self.assertIn("pressure", monitor.pressure_report())

    def test_can_load_rejects_impossible_requests(self) -> None:
        monitor = ResourceMonitor(detect_hardware())
        fits, reason = monitor.can_load(1024)
        self.assertTrue(fits, reason)
        fits, reason = monitor.can_load(10**15)
        self.assertFalse(fits)
        self.assertIn("available", reason.lower())

    def test_out_of_memory_events_raise_the_system_reserve(self) -> None:
        monitor = ResourceMonitor(detect_hardware())
        monitor.snapshot()
        before = monitor.reserve_bytes
        monitor.record_out_of_memory()
        after = monitor.reserve_bytes
        self.assertGreater(after, before)
        required = int((before + after) / 2)
        monitor.record_out_of_memory()
        monitor.record_out_of_memory()
        fits, reason = monitor.can_load(max(required, 1))
        self.assertIn("available", reason.lower())


class RuntimeManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.env.only("ollama")
        self.models = [
            ollama_model("llama3.2:1b", size=1_300_000_000, parameter_size="1.2B"),
            ollama_model("qwen2.5:1.5b", size=1_500_000_000, parameter_size="1.5B"),
        ]
        self.fake = FakeOllama(models=self.models)
        self.fake.start()
        self.env.provider(
            "ollama",
            endpoint=self.fake.endpoint,
            binary="/nonexistent/ollama",
            start_timeout=5,
            load_timeout=15,
            inference_test_timeout_seconds=15,
        )
        self.hardware = detect_hardware()
        self.supervisor = ProcessSupervisor(self.env.paths)
        self.manager = self.build_manager()

    def build_manager(self):
        from loki.discovery.engine import DiscoveryEngine
        from loki.providers.registry import build_registry
        from loki.runtime.manager import RuntimeManager

        registry = build_registry(self.env.config, self.env.paths, self.hardware, self.supervisor)
        discovery = DiscoveryEngine(registry, self.hardware, self.env.config)
        return RuntimeManager(
            config=self.env.config,
            paths=self.env.paths,
            providers=registry,
            discovery=discovery,
            supervisor=self.supervisor,
            hardware=self.hardware,
        )

    def tearDown(self) -> None:
        try:
            self.manager.shutdown()
        finally:
            self.fake.stop()
            self.env.shutdown()

    # ------------------------------------------------------------------ #
    def test_initialise_reaches_active_after_a_real_inference_test(self) -> None:
        outcome = self.manager.initialize(deep=True)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertEqual(outcome.status, "ready")
        self.assertEqual(outcome.provider, "ollama")
        self.assertIn(outcome.model, {"llama3.2:1b", "qwen2.5:1.5b"})
        self.assertTrue(outcome.inference and outcome.inference.passed)
        self.assertTrue(self.manager.is_ready)
        states = [event["state"] for event in outcome.lifecycle]
        self.assertEqual(states[-1], lc.ACTIVE)
        self.assertEqual(self.env.config.get("preferred.provider"), "ollama")
        # The registry is the real one from discovery.
        self.assertEqual(len(self.manager.last_discovery.registry.models), 2)

    def test_progress_events_are_reported(self) -> None:
        events = []
        self.manager.initialize(deep=True, progress=lambda state, detail, fraction: events.append(state))
        self.assertIn(lc.ACTIVE, events)
        self.assertIn(lc.VALIDATING, events)

    def test_warm_start_reuses_cached_discovery(self) -> None:
        first = self.manager.initialize(deep=True)
        self.assertTrue(first.ok)
        self.fake.requests.clear()
        outcome = self.manager.initialize(deep=False, use_cache=True)
        self.assertTrue(outcome.ok)
        self.assertEqual(outcome.model, first.model)
        # A warm start reuses the cached inventory: no /api/show metadata calls.
        self.assertEqual([p for _m, p in self.fake.requests if p == "/api/show"], [])

    def test_failed_inference_is_never_reported_as_success(self) -> None:
        self.fake.empty_chat = True
        outcome = self.manager.initialize(deep=True)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.status, "failed")
        self.assertTrue(outcome.attempts)
        self.assertTrue(all(attempt.outcome != "success" for attempt in outcome.attempts))
        self.assertIn("inference", (outcome.reason or "").lower())
        self.assertFalse(self.manager.is_ready)

    def test_recovers_after_the_backend_is_fixed(self) -> None:
        self.fake.empty_chat = True
        self.assertFalse(self.manager.initialize(deep=True).ok)
        self.fake.empty_chat = False
        self.assertTrue(self.manager.recover().ok)
        self.assertTrue(self.manager.is_ready)

    def test_no_engine_means_honest_degradation(self) -> None:
        self.fake.stop()
        manager = self.build_manager()
        outcome = manager.initialize(deep=True)
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.status, "no_model")
        self.assertIn("no ai inference engine", outcome.reason.lower())
        self.assertTrue(outcome.guidance)
        self.assertIn("provider", outcome.guidance[0])
        manager.shutdown()

    def test_engine_without_models_is_reported_clearly(self) -> None:
        empty = FakeOllama(models=[])
        empty.start()
        try:
            self.env.provider("ollama", endpoint=empty.endpoint)
            manager = self.build_manager()
            outcome = manager.initialize(deep=True)
            self.assertFalse(outcome.ok)
            self.assertIn("no models installed", outcome.reason.lower())
            manager.shutdown()
        finally:
            empty.stop()

    def test_switch_model_and_unload(self) -> None:
        first = self.manager.initialize(deep=True)
        self.assertTrue(first.ok)
        other = "qwen2.5:1.5b" if first.model == "llama3.2:1b" else "llama3.2:1b"
        switched = self.manager.switch_model(other)
        self.assertTrue(switched.ok, switched.reason)
        self.assertEqual(self.manager.active.model_id, other)
        unloaded = self.manager.unload_active()
        self.assertTrue(unloaded.get("unloaded"), unloaded)
        self.assertFalse(self.manager.is_ready)

    def test_switch_to_unknown_model_raises(self) -> None:
        with self.assertRaises(LokiError):
            self.manager.switch_model("does-not-exist")

    def test_explicit_switch_never_silently_picks_another_model(self) -> None:
        """Asking for an oversized model must fail loudly, not load something else."""
        self.assertTrue(self.manager.initialize(deep=True).ok)
        active_key = self.manager.active.key
        # 9B Q4 weights are far beyond this machine's inference budget.
        self.fake.add_model(
            ollama_model("llama3.1:9b", size=5_600_000_000, parameter_size="8.0B")
        )
        self.manager.discovery.run(deep=False, use_cache=False)
        outcome = self.manager.switch_model("ollama::llama3.1:9b")
        self.assertFalse(outcome.ok)
        self.assertEqual(outcome.model, "llama3.1:9b")
        self.assertIn("memory", outcome.reason.lower())
        # The previously active model is untouched by a refused switch.
        self.assertEqual(self.manager.active.key, active_key)
        self.assertEqual(self.manager.lifecycle.state, lc.ACTIVE)

    def test_failed_explicit_switch_keeps_the_previous_model_active(self) -> None:
        """Even a mid-switch failure must not strand the user without a model."""
        self.assertTrue(self.manager.initialize(deep=True).ok)
        active_key = self.manager.active.key
        self.fake.fail_chat = True  # the requested model cannot complete
        self.fake.add_model(
            ollama_model("tinyllama:1.1b", size=650_000_000, parameter_size="1.1B")
        )
        self.manager.discovery.run(deep=False, use_cache=False)
        outcome = self.manager.switch_model("ollama::tinyllama:1.1b")
        self.fake.fail_chat = False
        self.assertFalse(outcome.ok)
        self.assertIn("still active", outcome.hint)
        self.assertEqual(self.manager.active.key, active_key)
        self.assertTrue(self.manager.is_ready)

    def test_monitor_reports_health_and_resources(self) -> None:
        self.assertTrue(self.manager.initialize(deep=True).ok)
        report = self.manager.monitor()
        self.assertIn("resources", report)
        self.assertTrue(report["active"]["healthy"])
        self.assertIsInstance(report["checked"], list)

    def test_monitor_recovers_when_the_provider_dies(self) -> None:
        self.assertTrue(self.manager.initialize(deep=True).ok)
        self.fake.stop()
        report = self.manager.monitor()
        self.assertIn("recovery", report)
        # Recovery cannot succeed without a backend, and says so honestly.
        self.assertFalse(report["recovery"]["ok"])
        self.assertFalse(self.manager.is_ready)

    def test_status_shape(self) -> None:
        self.assertTrue(self.manager.initialize(deep=True).ok)
        status = self.manager.status()
        for key in ("ready", "active", "lifecycle", "selection", "resources", "supervised_processes"):
            self.assertIn(key, status)
        self.assertTrue(status["ready"])
        json.dumps(status)  # must be serialisable for the API

    def test_config_preference_survives_reload(self) -> None:
        outcome = self.manager.initialize(deep=True)
        self.assertTrue(outcome.ok)
        from loki.config import Config

        reloaded = Config(self.env.paths)
        self.assertEqual(reloaded.get("preferred.model"), outcome.model)

    def test_partial_metadata_failure_is_tolerated(self) -> None:
        self.fake.fail_show = True  # /api/show fails, the listing still works
        outcome = self.manager.initialize(deep=True)
        self.assertTrue(outcome.ok, outcome.reason)
        self.assertTrue(outcome.inference and outcome.inference.passed)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
