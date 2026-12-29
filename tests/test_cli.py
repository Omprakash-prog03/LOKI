"""CLI behaviour: every subcommand is exercised through ``main()``."""

from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stderr, redirect_stdout

from loki.cli.main import main
from loki.config import Config

from .support.env import LokiTestEnv
from .support.fake_servers import FakeOllama, ollama_model


def run_cli(*argv: str) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = main(list(argv))
    return code, out.getvalue(), err.getvalue()


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.env.only("ollama")
        self.home = str(self.env.root)

    def tearDown(self) -> None:
        self.env.shutdown()

    def test_version(self) -> None:
        code, out, _ = run_cli("version")
        self.assertEqual(code, 0)
        self.assertIn("LOKI 2.0.0", out)

    def test_doctor(self) -> None:
        code, out, _ = run_cli("doctor", "--home", self.home)
        self.assertEqual(code, 0)
        self.assertIn("LOKI", out)
        self.assertIn("python", out)

    def test_config_show_and_set(self) -> None:
        code, out, _ = run_cli("config", "--home", self.home)
        self.assertEqual(code, 0)
        self.assertIn("operating_profile", out)
        code, out, _ = run_cli(
            "config", "--home", self.home, "--set", "operating_profile=lightweight"
        )
        self.assertEqual(code, 0)
        # The CLI process wrote the change to disk; reload to verify it persisted.
        self.assertEqual(Config(self.env.paths).operating_profile, "lightweight")

    def test_discover_without_engine(self) -> None:
        code, out, _ = run_cli("discover", "--home", self.home)
        self.assertEqual(code, 0)
        self.assertIn("ollama", out.lower())

    def test_discover_and_models_with_a_real_endpoint(self) -> None:
        with FakeOllama(
            models=[ollama_model("llama3.2:1b", size=1_300_000_000, parameter_size="1.2B")]
        ) as fake:
            self.env.provider("ollama", endpoint=fake.endpoint, binary="/nonexistent/ollama")
            code, out, _ = run_cli("discover", "--home", self.home, "--json")
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertIn("providers", payload)

            code, out, _ = run_cli("models", "--home", self.home)
            self.assertEqual(code, 0)
            self.assertIn("llama3.2:1b", out)

            code, out, _ = run_cli("models", "--home", self.home, "--json")
            self.assertEqual(code, 0)
            self.assertIn("selection", json.loads(out))

    def test_diagnostics_skip_inference(self) -> None:
        code, out, _ = run_cli("diagnostics", "--home", self.home, "--skip-inference")
        self.assertEqual(code, 0)
        self.assertIn("LOKI INITIALIZATION REPORT", out)
        self.assertIn("SYSTEM STATUS", out)

    def test_diagnostics_json(self) -> None:
        code, out, _ = run_cli("diagnostics", "--home", self.home, "--skip-inference", "--json")
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertIn(report["system_status"], {"OPERATIONAL", "DEGRADED", "OFFLINE"})
        self.assertTrue(report["checks"])

    def test_select_model(self) -> None:
        with FakeOllama(
            models=[ollama_model("llama3.2:1b", size=1_300_000_000, parameter_size="1.2B")]
        ) as fake:
            self.env.provider("ollama", endpoint=fake.endpoint, binary="/nonexistent/ollama")
            code, out, _ = run_cli(
                "select", "--home", self.home, "ollama::llama3.2:1b"
            )
            self.assertEqual(code, 0, out)
            self.assertIn("ACTIVE", out)
            self.assertEqual(Config(self.env.paths).get("preferred.model"), "llama3.2:1b")

    def test_select_unknown_model_fails_cleanly(self) -> None:
        code, out, err = run_cli("select", "--home", self.home, "ollama::not-a-model")
        self.assertNotEqual(code, 0)
        self.assertTrue("not-a-model" in (out + err) or "not found" in (out + err).lower())

    def test_chat_without_backend_explains_the_problem(self) -> None:
        # Point Ollama at a closed port so the result does not depend on
        # whatever happens to be running on this machine's real 11434.
        self.env.provider("ollama", endpoint="http://127.0.0.1:9", binary="/nonexistent/ollama")
        code, out, err = run_cli("chat", "--home", self.home)
        self.assertEqual(code, 2)
        self.assertIn("no", (out + err).lower())

    def test_unknown_command_is_rejected(self) -> None:
        with self.assertRaises(SystemExit):
            run_cli("frobnicate")


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
