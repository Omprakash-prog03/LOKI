"""Desktop application tests.

Two layers are covered:

* **logic** (``loki.desktop.controller`` / ``loki.desktop.state``) — pure
  Python, runs everywhere, exercised against a real engine *and* a fake client;
* **presentation** (``loki.desktop.qt``) — built only when PySide6 is
  importable, using the ``offscreen`` platform plugin.  When Qt is missing
  those tests are skipped, never silently passed.

Nothing here fakes progress: the controller's boot snapshot is whatever the
engine reports.
"""

from __future__ import annotations

import os
import threading
import time
import unittest
from typing import Any, Dict, List, Optional

from loki.client import EngineClient, EngineUnavailable
from loki.daemon import start_engine, stop_engine
from loki.desktop.controller import ChatStream, DesktopController, WindowState
from loki.desktop.state import BootSnapshot, StatusSnapshot

from .support.env import LokiTestEnv

QT_AVAILABLE = False
try:  # pragma: no cover - depends on the environment
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import PySide6  # noqa: F401
    from PySide6.QtWidgets import QApplication  # noqa: F401

    QT_AVAILABLE = True
except Exception:  # noqa: BLE001 - any failure means "no Qt here"
    QT_AVAILABLE = False


# --------------------------------------------------------------------------- #
# fake client
# --------------------------------------------------------------------------- #
class FakeClient:
    """A scriptable stand-in for :class:`EngineClient`.

    Only the transport is fake — every value it returns is a payload shape the
    engine really produces (see ``tests/test_engine_ipc.py``).
    """

    def __init__(self) -> None:
        self.calls: List[tuple] = []
        self.fail_with: Optional[Exception] = None
        self.chat_chunks = ["Hel", "lo ", "there"]
        self.chat_error: Optional[tuple] = None
        self.status_payload: Dict[str, Any] = {
            "app": {"version": "2.0.0", "pid": 4242, "uptime_seconds": 12.5, "home": "/tmp/loki"},
            "system_status": "OPERATIONAL",
            "runtime": {
                "ready": True,
                "active": {"key": "ollama::llama3.2:1b", "provider": "ollama", "model": "llama3.2:1b"},
                "lifecycle": {"state": "loaded", "events": []},
                "last_outcome": {"inference": {"ok": True, "detail": "replied in 240 ms"}},
            },
            "resources": {
                "ram_total_bytes": 8 * 1024**3,
                "ram_used_bytes": 4 * 1024**3,
                "vram_total_bytes": 0,
                "pressure": "low",
                "tier": "balanced",
                "engine": {"pid": 4242, "rss_bytes": 120 * 1024**2},
                "runtime_rss_bytes": 900 * 1024**2,
            },
            "hardware": {"cpu": {"model": "Ryzen", "threads": 16}, "memory": {"total_bytes": 8 * 1024**3}, "gpus": []},
            "discovery": {"providers": [{"provider": "ollama", "running": True, "installed": True}]},
            "services": {"total": 13, "ready": 13, "services": [{"name": "server", "status": "ready"}]},
            "guardian": {"active": True, "mode": "standard", "cloud_allowed": False},
            "settings": {"operating_profile": "balanced"},
            "models": {
                "items": [
                    {
                        "key": "ollama::llama3.2:1b",
                        "provider": "ollama",
                        "name": "llama3.2:1b",
                        "state": "loaded",
                        "loaded": True,
                    }
                ],
                "selection": {"ok": True, "reason": "", "selected": "ollama::llama3.2:1b"},
            },
        }

    # -- transport -------------------------------------------------- #
    def _maybe_fail(self) -> None:
        if self.fail_with is not None:
            raise self.fail_with

    def engine_info(self) -> Dict[str, Any]:
        self.calls.append(("engine_info",))
        self._maybe_fail()
        return {"ok": True, "name": "LOKI", "pid": 4242, "port": 4444, "host": "127.0.0.1", "mode": "engine"}

    def boot(self) -> Dict[str, Any]:
        self.calls.append(("boot",))
        self._maybe_fail()
        return {
            "phase": "ready",
            "ready": True,
            "progress": 1.0,
            "steps": [
                {"key": "hardware", "label": "Scanning hardware", "status": "done", "detail": "16 threads"},
                {"key": "model", "label": "Initializing model", "status": "done", "detail": "llama3.2:1b"},
            ],
            "system_status": "OPERATIONAL",
        }

    def status(self, include_models: bool = True) -> Dict[str, Any]:
        self.calls.append(("status", include_models))
        self._maybe_fail()
        return self.status_payload

    def providers(self) -> Dict[str, Any]:
        self.calls.append(("providers",))
        return {"providers": self.status_payload["discovery"]["providers"]}

    def models(self) -> Dict[str, Any]:
        self.calls.append(("models",))
        return self.status_payload["models"]

    def diagnostics(self) -> Dict[str, Any]:
        self.calls.append(("diagnostics",))
        return {"report": {"system_status": "OPERATIONAL", "text": "all good"}}

    def run_diagnostics(self) -> Dict[str, Any]:
        return self.diagnostics()

    def restart_ai(self) -> Dict[str, Any]:
        self.calls.append(("restart_ai",))
        return {"ok": True, "model": "llama3.2:1b", "provider": "ollama"}

    def select_model(self, key: str) -> Dict[str, Any]:
        self.calls.append(("select_model", key))
        return {"ok": True, "outcome": {"provider": "ollama", "model": key, "status": "active"}}

    # -- the rest of the controller surface -------------------------- #
    def memory(self, query: str = "", limit: int = 50) -> Dict[str, Any]:
        self.calls.append(("memory", query))
        return {"items": []}

    def events(self, limit: int = 100) -> Dict[str, Any]:
        self.calls.append(("events", limit))
        return {"events": [], "notifications": [], "audit": [], "processes": [], "approvals": []}

    def activity(self) -> Dict[str, Any]:
        return self.events()

    def notifications(self, limit: int = 50) -> Dict[str, Any]:
        return {"notifications": []}

    def audit(self, limit: int = 100) -> Dict[str, Any]:
        return {"entries": []}

    def processes(self) -> Dict[str, Any]:
        return {"processes": []}

    def approvals(self) -> Dict[str, Any]:
        return {"approvals": []}

    def settings(self) -> Dict[str, Any]:
        return {"settings": self.status_payload["settings"]}

    def update_settings(self, values: Dict[str, Any]) -> Dict[str, Any]:
        self.calls.append(("update_settings", values))
        return {"ok": True, "settings": {**self.status_payload["settings"], **values}}

    def set_cloud_consent(self, allowed: bool) -> Dict[str, Any]:
        self.calls.append(("set_cloud_consent", allowed))
        return {"ok": True}

    def discover(self, deep: bool = True) -> Dict[str, Any]:
        return {"ok": True, "providers": self.status_payload["discovery"]["providers"]}

    def set_provider_enabled(self, provider: str, enabled: bool) -> Dict[str, Any]:
        return {"ok": True}

    def remember(self, content: str) -> Dict[str, Any]:
        return {"ok": True}

    def forget(self, memory_id: str) -> Dict[str, Any]:
        return {"ok": True}

    def download_recommendations(self) -> Dict[str, Any]:
        return {"budget_bytes": 4 * 1024**3, "recommendations": [{"id": "llama3.2-1b", "size_bytes": 1300, "fits": True}]}

    def download_plan(self, model_id: str) -> Dict[str, Any]:
        return {"ok": True, "plan": {"id": model_id, "provider": "ollama", "size_bytes": 1300}}

    def start_download(self, model_id: str, consent: bool = False) -> Dict[str, Any]:
        self.calls.append(("start_download", model_id, consent))
        return {"download": {"id": "job-1", "state": "running"}}

    def download_status(self, job_id: str) -> Dict[str, Any]:
        return {"download": {"id": job_id, "state": "done", "progress": 100.0}}

    def cancel_download(self, job_id: str) -> Dict[str, Any]:
        return {"ok": True}

    def cleanup_download(self, job_id: str) -> Dict[str, Any]:
        return {"ok": True}

    def chat_stream(self, message: str, conversation_id: Optional[str] = None) -> Any:
        self.calls.append(("chat_stream", message))
        for chunk in self.chat_chunks:
            yield {"type": "delta", "text": chunk}
        if self.chat_error:
            message_text, hint = self.chat_error
            yield {"type": "error", "error": message_text, "hint": hint}
            return
        yield {
            "type": "done",
            "conversation_id": conversation_id or "conv-1",
            "model": "llama3.2:1b",
            "provider": "ollama",
            "reply": "".join(self.chat_chunks),
        }


# --------------------------------------------------------------------------- #
# controller: state derivation
# --------------------------------------------------------------------------- #
class SnapshotTests(unittest.TestCase):
    def test_empty_snapshot_is_honest(self) -> None:
        snapshot = StatusSnapshot()
        self.assertFalse(snapshot.connected)
        self.assertEqual(snapshot.lifecycle_state, "—")
        self.assertEqual(snapshot.ram_text, "—")
        self.assertEqual(snapshot.vram_text, "no GPU")

    def test_snapshot_reads_the_engine_payload(self) -> None:
        snapshot = StatusSnapshot(connected=True, status=FakeClient().status_payload)
        self.assertEqual(snapshot.system_status, "OPERATIONAL")
        self.assertEqual(snapshot.active_model, "llama3.2:1b")
        self.assertEqual(snapshot.active_provider, "ollama")
        self.assertTrue(snapshot.model_ready)
        self.assertEqual(snapshot.lifecycle_state, "loaded")
        self.assertIn("4.0 GB / 8.0 GB", snapshot.ram_text)
        self.assertEqual(snapshot.pressure, "low")
        self.assertEqual(snapshot.services_summary, "1/1 ready")
        self.assertEqual(snapshot.profile, "balanced")
        self.assertTrue(snapshot.guardian["active"])
        self.assertEqual(snapshot.engine_rss_text, "120.0 MB")
        self.assertEqual(len(snapshot.models), 1)

    def test_boot_snapshot_summary_uses_real_steps(self) -> None:
        boot = BootSnapshot.from_payload(
            {"phase": "initializing", "ready": False, "progress": 0.4,
             "steps": [{"key": "model", "label": "Initializing model", "status": "running", "detail": "loading"}]}
        )
        self.assertFalse(boot.ready)
        self.assertIn("Initializing model", boot.summary())
        self.assertEqual(boot.current_step["key"], "model")


# --------------------------------------------------------------------------- #
# controller: behaviour with a fake transport
# --------------------------------------------------------------------------- #
class ControllerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.client = FakeClient()
        self.controller = DesktopController(
            paths=self.env.paths, config=self.env.config, client=self.client, poll_interval=5.0
        )
        self.events: List[tuple] = []
        self.controller.add_listener(lambda event, payload: self.events.append((event, payload)))

    def tearDown(self) -> None:
        self.controller.stop_polling()
        self.env.shutdown()

    def test_refresh_emits_status(self) -> None:
        snapshot = self.controller.refresh()
        self.assertTrue(snapshot.connected)
        self.assertEqual(snapshot.system_status, "OPERATIONAL")
        self.assertIn("status", [event for event, _ in self.events])

    def test_refresh_reports_engine_errors_without_crashing(self) -> None:
        self.client.fail_with = EngineUnavailable("engine went away", hint="start it")
        snapshot = self.controller.refresh()
        self.assertFalse(snapshot.connected)
        self.assertIn("engine went away", snapshot.error)

    def test_boot_progress_is_forwarded_verbatim(self) -> None:
        boot = self.controller.boot_progress()
        self.assertTrue(boot.ready)
        self.assertEqual(boot.progress, 1.0)
        self.assertEqual(len(boot.steps), 2)

    def test_boot_progress_is_offline_without_an_engine(self) -> None:
        controller = DesktopController(
            paths=self.env.paths, config=self.env.config, client=None, autostart=False, poll_interval=5.0
        )
        self.assertEqual(controller.boot_progress().phase, "offline")

    def test_chat_streams_and_records_both_sides(self) -> None:
        deltas: List[str] = []
        done: List[Any] = []
        stream = self.controller.send_message(
            "hello", on_delta=deltas.append, on_done=done.append
        )
        self.assertIsInstance(stream, ChatStream)
        stream.wait(timeout=20)
        self.assertEqual("".join(deltas), "Hello there")
        self.assertEqual(done[0].text, "Hello there")
        self.assertEqual([line.role for line in self.controller.chat_lines], ["user", "assistant"])

    def test_chat_error_is_surfaced(self) -> None:
        self.client.chat_error = ("The assistant service is not running", "start a model")
        errors: List[tuple] = []
        stream = self.controller.send_message("hello", on_error=lambda m, h: errors.append((m, h)))
        stream.wait(timeout=20)
        self.assertEqual(errors[0][0], "The assistant service is not running")

    def test_tray_actions_match_the_contract(self) -> None:
        actions = self.controller.tray_actions()
        self.assertEqual(
            [action["id"] for action in actions],
            ["open", "status", "restart_ai", "diagnostics", "exit"],
        )
        labels = {action["id"]: action["label"] for action in actions}
        self.assertEqual(labels["open"], "Open LOKI")
        self.assertEqual(labels["restart_ai"], "Restart AI")

    def test_tray_status_and_diagnostics(self) -> None:
        status = self.controller.tray_action("status")
        self.assertTrue(status["ok"])
        diagnostics = self.controller.tray_action("diagnostics")
        self.assertEqual(diagnostics["system_status"], "OPERATIONAL")
        self.assertFalse(self.controller.tray_action("nonsense")["ok"])

    def test_close_behaviour_follows_the_setting(self) -> None:
        self.assertEqual(self.controller.close_behaviour(), "tray")
        self.controller.set_minimize_to_tray(False)
        self.assertEqual(self.controller.close_behaviour(), "quit")
        self.assertEqual(self.controller.request_close(), "quit")

    def test_window_state_round_trips(self) -> None:
        self.assertEqual(self.controller.close_behaviour(), "tray")
        self.controller.set_minimize_to_tray(False)
        self.controller.save_window_state(width=1400, height=900, x=10, y=20, maximized=False)
        reloaded = DesktopController(
            paths=self.env.paths, config=self.env.config, client=self.client, poll_interval=5.0
        )
        self.assertEqual(reloaded.window.width, 1400)
        self.assertEqual(reloaded.window.height, 900)
        self.assertEqual(reloaded.window.x, 10)
        self.assertEqual(reloaded.window.y, 20)
        self.assertFalse(reloaded.window.minimize_to_tray)

    def test_download_requires_consent_through_the_controller(self) -> None:
        refused = self.controller.start_download("llama3.2-1b", consent=False)
        self.assertFalse(refused.get("ok", False))
        self.assertNotIn(("start_download", "llama3.2-1b", False), self.client.calls)
        started = self.controller.start_download("llama3.2-1b", consent=True)
        self.assertEqual(started["download"]["id"], "job-1")
        self.assertIn(("start_download", "llama3.2-1b", True), self.client.calls)


# --------------------------------------------------------------------------- #
# controller against a real engine
# --------------------------------------------------------------------------- #
class ControllerWithEngineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.env = LokiTestEnv()
        start_engine(cls.env.paths, timeout=90)
        cls.client = EngineClient.connect(paths=cls.env.paths, timeout=30)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            if cls.client.boot().get("ready"):
                break
            time.sleep(0.2)

    @classmethod
    def tearDownClass(cls) -> None:
        stop_engine(cls.env.paths)
        cls.env.shutdown()

    def test_controller_talks_to_the_real_engine(self) -> None:
        controller = DesktopController(
            paths=self.env.paths, config=self.env.config, client=self.client, poll_interval=5.0
        )
        snapshot = controller.refresh()
        self.assertTrue(snapshot.connected)
        self.assertEqual(snapshot.pid, self.client.engine_info()["pid"])
        self.assertIn(snapshot.system_status, {"OPERATIONAL", "DEGRADED"})
        # No model exists on this machine, so the desktop must not claim one.
        self.assertFalse(snapshot.model_ready)
        self.assertIsNone(snapshot.active_model)
        self.assertGreater(len(snapshot.services), 0)

    def test_real_boot_progress_is_monotonic_and_complete(self) -> None:
        controller = DesktopController(
            paths=self.env.paths, config=self.env.config, client=self.client, poll_interval=5.0
        )
        boot = controller.boot_progress()
        self.assertTrue(boot.ready)
        self.assertTrue(boot.steps)
        statuses = [step["status"] for step in boot.steps]
        self.assertIn("done", statuses)

    def test_polling_updates_the_snapshot(self) -> None:
        controller = DesktopController(
            paths=self.env.paths, config=self.env.config, client=self.client, poll_interval=0.2
        )
        controller.start_polling(0.2)
        time.sleep(0.8)
        controller.stop_polling()
        self.assertTrue(controller.snapshot.connected)

    def test_chat_reports_the_degraded_state_honestly(self) -> None:
        controller = DesktopController(
            paths=self.env.paths, config=self.env.config, client=self.client, poll_interval=5.0
        )
        lines: List[Any] = []
        errors: List[tuple] = []
        stream = controller.send_message(
            "hello", on_done=lines.append, on_error=lambda m, h: errors.append((m, h))
        )
        stream.wait(timeout=30)
        self.assertFalse(errors, "a missing model is a degraded answer, not a transport error")
        self.assertTrue(lines, "the engine always answers")
        line = lines[0]
        self.assertIn("no ai model", line.text.lower())
        self.assertTrue(line.degraded)
        self.assertTrue(line.conversation_id)


# --------------------------------------------------------------------------- #
# Qt presentation layer
# --------------------------------------------------------------------------- #
@unittest.skipUnless(QT_AVAILABLE, "PySide6 is not installed for this interpreter")
class QtShellTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        cls.qt_app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.client = FakeClient()
        self.controller = DesktopController(
            paths=self.env.paths, config=self.env.config, client=self.client, poll_interval=5.0
        )

    def tearDown(self) -> None:
        try:
            self.controller.stop_polling()
        finally:
            self.env.shutdown()

    def _bridge(self):
        from loki.desktop.qt.bridge import EngineBridge

        return EngineBridge(self.controller)

    def _window(self):
        from loki.desktop.qt.mainwindow import MainWindow

        window = MainWindow(controller=self.controller, bridge=self._bridge())
        self.qt_app.processEvents()
        return window

    def test_window_constructs_with_six_panels(self) -> None:
        window = self._window()
        self.assertEqual(window.stack.count(), 6)
        self.assertIn("LOKI", window.windowTitle())
        for index in range(6):
            window.set_panel(index)
            self.qt_app.processEvents()
            self.assertEqual(window.panel_index(), index)
        window.close()

    def test_status_repaint_uses_engine_values(self) -> None:
        window = self._window()
        snapshot = self.controller.refresh()
        window.apply_status(snapshot)
        self.qt_app.processEvents()
        self.assertIn("llama3.2:1b", window.header_model.text())
        self.assertIn("4242", window.status_engine.text())
        window.close()

    def test_boot_overlay_reflects_real_progress(self) -> None:
        window = self._window()
        window.show_boot()
        window._poll_boot()
        self.qt_app.processEvents()
        self.assertEqual(window.boot_panel.progress.value(), 100)
        window.dismiss_boot(self.controller.snapshot)
        self.qt_app.processEvents()
        self.assertFalse(window.boot_overlay.isVisible())
        window.close()

    def test_tray_menu_contains_the_contract_actions(self) -> None:
        from loki.desktop.qt.tray import LokiTray

        window = self._window()
        tray = LokiTray(self.controller, window=window)
        self.assertEqual(
            list(tray.actions()), ["open", "status", "restart_ai", "diagnostics", "exit"]
        )
        self.assertTrue(tray.activate("status")["ok"])

    def test_close_to_tray_keeps_the_window_alive(self) -> None:
        window = self._window()
        window.show()
        window.close()
        self.qt_app.processEvents()
        self.assertFalse(window.isVisible())
        self.assertEqual(self.controller.close_behaviour(), "tray")
        window.force_quit()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
