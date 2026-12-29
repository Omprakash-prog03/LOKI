"""Engine lifecycle commands, PATH integration and the uninstall workflow.

These tests run the real ``loki`` command functions against a real engine
process where that matters (start/stop/restart/status), and against the
filesystem where the command is pure bookkeeping (PATH, uninstall).
"""

from __future__ import annotations

import io
import json
import os
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from loki.cli import pathenv
from loki.cli import uninstall as uninstall_module
from loki.cli.main import main
from loki.daemon import engine_status, stop_engine

from .support.env import LokiTestEnv

EXIT_NOT_RUNNING = 3


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


class EngineCommandTests(unittest.TestCase):
    """A real engine, driven purely through the CLI."""

    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.home = str(self.env.root)

    def tearDown(self) -> None:
        stop_engine(self.env.paths)
        self.env.shutdown()

    def test_status_without_an_engine_exits_3(self) -> None:
        code, out, _ = run_cli("status", "--home", self.home)
        self.assertEqual(code, EXIT_NOT_RUNNING)
        self.assertIn("not running", out)

    def test_status_json_without_an_engine(self) -> None:
        code, out, _ = run_cli("status", "--home", self.home, "--json")
        self.assertEqual(code, EXIT_NOT_RUNNING)
        self.assertFalse(json.loads(out)["running"])

    def test_start_status_stop_cycle(self) -> None:
        code, out, err = run_cli("start", "--home", self.home, "--wait", "90")
        self.assertEqual(code, 0, out + err)
        self.assertIn("engine running", out)
        self.assertTrue(engine_status(self.env.paths).running)

        code, out, _ = run_cli("status", "--home", self.home)
        self.assertEqual(code, 0)
        self.assertIn("loopback only", out)
        self.assertIn("active model", out)

        code, out, _ = run_cli("status", "--home", self.home, "--json")
        self.assertEqual(code, 0)
        payload = json.loads(out)
        self.assertEqual(payload["engine"]["pid"], payload["status"]["app"]["pid"])
        self.assertNotIn('"token":', json.dumps(payload))
        self.assertNotIn("Bearer", json.dumps(payload))

        code, out, _ = run_cli("stop", "--home", self.home)
        self.assertEqual(code, 0)
        self.assertIn("stopped", out)
        self.assertFalse(engine_status(self.env.paths).running)

    def test_start_is_idempotent(self) -> None:
        run_cli("start", "--home", self.home, "--wait", "90")
        first = engine_status(self.env.paths).payload["pid"]
        code, out, _ = run_cli("start", "--home", self.home, "--wait", "90")
        self.assertEqual(code, 0)
        self.assertIn("already running", out)
        self.assertEqual(engine_status(self.env.paths).payload["pid"], first)

    def test_restart_replaces_the_engine(self) -> None:
        run_cli("start", "--home", self.home, "--wait", "90")
        before = engine_status(self.env.paths).payload["pid"]
        code, out, _ = run_cli("restart", "--home", self.home, "--wait", "90")
        self.assertEqual(code, 0, out)
        after = engine_status(self.env.paths).payload["pid"]
        self.assertNotEqual(before, after)

    def test_stop_when_idle_is_success(self) -> None:
        code, out, _ = run_cli("stop", "--home", self.home)
        self.assertEqual(code, 0)
        self.assertIn("not running", out)

    def test_models_and_providers_work_without_an_engine(self) -> None:
        code, out, _ = run_cli("models", "--home", self.home)
        self.assertEqual(code, 0)
        self.assertIn("models", out.lower())
        code, out, _ = run_cli("providers", "--home", self.home)
        self.assertEqual(code, 0)
        self.assertIn("PROVIDER", out)
        self.assertIn("local probe", out)

    def test_models_active_without_an_engine_exits_3(self) -> None:
        code, _, err = run_cli("models", "active", "--home", self.home)
        self.assertEqual(code, EXIT_NOT_RUNNING)
        self.assertIn("not running", err)

    def test_models_active_with_an_engine_says_none(self) -> None:
        run_cli("start", "--home", self.home, "--wait", "90")
        code, out, _ = run_cli("models", "active", "--home", self.home)
        self.assertEqual(code, 0)
        self.assertIn("No AI model is active", out)

    def test_models_select_requires_the_engine(self) -> None:
        code, _, err = run_cli("models", "select", "ollama::nope", "--home", self.home)
        self.assertEqual(code, EXIT_NOT_RUNNING)
        self.assertIn("not running", err)

    def test_bare_loki_without_qt_explains_the_options(self) -> None:
        with mock.patch("loki.desktop.main._qt_available", return_value=(False, "no Qt")):
            code, _, err = run_cli()
        self.assertEqual(code, 4)
        self.assertIn("desktop application", err)
        self.assertIn("loki start", err)


class DownloadCommandTests(unittest.TestCase):
    """Downloads must never start without an explicit confirmation."""

    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.home = str(self.env.root)

    def tearDown(self) -> None:
        stop_engine(self.env.paths)
        self.env.shutdown()

    def test_list_shows_recommendations(self) -> None:
        run_cli("start", "--home", self.home, "--wait", "90")
        code, out, _ = run_cli("models", "download", "--list", "--home", self.home, "--yes")
        self.assertEqual(code, 0)
        self.assertIn("inference budget", out)

    def test_refuses_without_a_yes_flag_and_without_a_terminal(self) -> None:
        run_cli("start", "--home", self.home, "--wait", "90")
        with mock.patch("sys.stdin") as fake_stdin:
            fake_stdin.isatty.return_value = False
            code, _, err = run_cli("models", "download", "llama3.2-1b", "--home", self.home)
        self.assertIn(code, {1, 2}, err)  # plan may fail first; never a silent download
        self.assertTrue(err.strip())

    def test_unknown_model_is_refused(self) -> None:
        run_cli("start", "--home", self.home, "--wait", "90")
        code, _, err = run_cli("models", "download", "definitely-not-a-model", "--home", self.home, "--yes")
        self.assertEqual(code, 1)
        self.assertIn("Unknown model", err)


class PathIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.tmp = Path(self.env.root) / "bin"
        self.tmp.mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.env.shutdown()

    def test_path_state_reports_the_directory(self) -> None:
        state = pathenv.path_state(self.tmp)
        self.assertEqual(state["directory"], str(self.tmp))
        self.assertFalse(state["on_current_path"])
        self.assertTrue(state["hint"] or state["persisted"])

    def test_add_to_path_dry_run_changes_nothing(self) -> None:
        result = pathenv.add_to_path(self.tmp, confirm=False)
        self.assertFalse(result["changed"])
        self.assertTrue(result["dry_run"])
        self.assertFalse(pathenv.path_state(self.tmp)["on_current_path"])

    def test_add_to_path_with_confirmation(self) -> None:
        original = os.environ.get("PATH", "")
        try:
            result = pathenv.add_to_path(self.tmp, confirm=True)
            self.assertTrue(result["changed"])
            self.assertTrue(pathenv.path_state(self.tmp)["on_current_path"])
            self.assertIn(str(self.tmp), os.environ["PATH"])
            self.assertTrue(result["hint"], "existing shells need an instruction")
        finally:
            os.environ["PATH"] = original

    def test_write_launcher_creates_a_runnable_shim(self) -> None:
        result = pathenv.write_launcher(self.tmp)
        written = [Path(p) for p in result["written"]]
        self.assertTrue(written)
        for path in written:
            self.assertTrue(path.exists(), path)
        text = written[0].read_text()
        self.assertIn("-m loki", text)

    def test_remove_from_path_is_dry_by_default(self) -> None:
        result = pathenv.remove_from_path(self.tmp)
        self.assertFalse(result["changed"])

    def test_cli_path_command(self) -> None:
        with mock.patch.object(pathenv, "default_launcher_dir", return_value=self.tmp):
            code, out, _ = run_cli("path", "--home", str(self.env.root))
        self.assertEqual(code, 0)
        self.assertIn(str(self.tmp), out)

    def test_cli_path_add_without_a_terminal_is_refused(self) -> None:
        with mock.patch.object(pathenv, "default_launcher_dir", return_value=self.tmp):
            with mock.patch("sys.stdin") as fake_stdin:
                fake_stdin.isatty.return_value = False
                code, _, err = run_cli("path", "--add", "--home", str(self.env.root))
        self.assertEqual(code, 2)
        self.assertIn("Refusing", err)


class UninstallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.home = str(self.env.root)
        self.data_marker = Path(self.env.paths.root) / "data" / "loki.db"
        Path(self.env.paths.root).mkdir(parents=True, exist_ok=True)
        self.data_marker.parent.mkdir(parents=True, exist_ok=True)
        self.data_marker.write_text("keep me", encoding="utf-8")

    def tearDown(self) -> None:
        self.env.shutdown()

    def test_plan_keeps_user_data_by_default(self) -> None:
        plan = uninstall_module.plan(self.env.paths)
        self.assertFalse(plan["data_removed"])
        self.assertTrue(plan["data_preserved"])
        self.assertIn(str(self.env.paths.root), plan["data_dir"])

    def test_dry_run_changes_nothing(self) -> None:
        code, out, _ = run_cli("uninstall", "--dry-run", "--home", self.home)
        self.assertEqual(code, 0)
        self.assertIn("nothing has been changed", out.lower())
        self.assertTrue(self.data_marker.exists())

    def test_uninstall_keeps_data_unless_asked(self) -> None:
        with mock.patch.object(pathenv, "default_launcher_dir", return_value=Path(self.env.root) / "bin"):
            result = uninstall_module.run(self.env.paths, confirm=True, remove_data=False)
        self.assertTrue(result["performed"])
        self.assertTrue(self.data_marker.exists(), "user data must survive")
        self.assertIn(str(self.env.paths.root), result["data_dir"])

    def test_remove_data_deletes_user_data(self) -> None:
        with mock.patch.object(pathenv, "default_launcher_dir", return_value=Path(self.env.root) / "bin"):
            result = uninstall_module.run(self.env.paths, confirm=True, remove_data=True)
        self.assertTrue(result["data_removed"])
        self.assertFalse(self.data_marker.exists())

    def test_engine_is_stopped_by_the_uninstaller(self) -> None:
        from loki.daemon import start_engine

        start_engine(self.env.paths, timeout=90)
        with mock.patch.object(pathenv, "default_launcher_dir", return_value=Path(self.env.root) / "bin"):
            result = uninstall_module.run(self.env.paths, confirm=True, remove_data=False)
        self.assertFalse(engine_status(self.env.paths).running)
        self.assertEqual(result["engine"]["stopped"], True)

    def test_cli_uninstall_without_confirmation_is_refused(self) -> None:
        with mock.patch("sys.stdin") as fake_stdin:
            fake_stdin.isatty.return_value = False
            code, _, err = run_cli("uninstall", "--home", self.home)
        self.assertEqual(code, 2)
        self.assertIn("Refusing", err)
        self.assertTrue(self.data_marker.exists())


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
