"""Engine daemon + protected loopback IPC.

These tests start a **real** engine process (``python -m loki engine``) in a
throw-away home and talk to it over real HTTP.  Nothing is mocked except the
providers, which are pointed at closed ports so the engine honestly reports
"no AI backend".
"""

from __future__ import annotations

import json
import os
import time
import unittest
import urllib.error
import urllib.request

from loki.client import EngineClient, EngineRequestError, EngineUnavailable
from loki.daemon import EngineError, engine_status, restart_engine, start_engine, stop_engine
from loki.instance import EngineRegistry, is_loopback_endpoint, new_token

from .support.env import LokiTestEnv


class EngineIPCTests(unittest.TestCase):
    """One engine for the whole class: starting it costs ~1 s."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.env = LokiTestEnv()
        cls.endpoint = start_engine(cls.env.paths, timeout=90)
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

    # ------------------------------------------------------------------ #
    # identity / handshake
    # ------------------------------------------------------------------ #
    def test_endpoint_is_loopback_and_registered(self) -> None:
        self.assertTrue(is_loopback_endpoint(self.endpoint.host))
        registry = EngineRegistry(self.env.paths)
        stored = registry.read()
        self.assertIsNotNone(stored)
        self.assertEqual(stored.pid, self.endpoint.pid)

    def test_engine_endpoint_reports_the_same_process(self) -> None:
        info = self.client.engine_info()
        self.assertTrue(info["ok"])
        self.assertEqual(info["pid"], self.endpoint.pid)
        self.assertEqual(info["name"], "LOKI")
        self.assertIn(info["mode"], {"engine", "app"})
        self.assertTrue(info["token_required"])
        self.assertEqual(info["port"], self.endpoint.port)

    def test_token_is_never_in_the_endpoint_url(self) -> None:
        self.assertNotIn(self.endpoint.token, self.endpoint.url)

    def test_endpoint_file_permissions(self) -> None:
        if os.name == "nt":  # pragma: no cover - POSIX permission bits
            self.skipTest("POSIX permission bits")
        path = self.env.paths.endpoint_file
        mode = path.stat().st_mode & 0o777
        self.assertEqual(mode & 0o077, 0, f"endpoint file is too open: {oct(mode)}")

    # ------------------------------------------------------------------ #
    # authentication / origin checks
    # ------------------------------------------------------------------ #
    def _request(self, path: str, headers=None, method: str = "GET"):
        request = urllib.request.Request(
            f"{self.endpoint.url}{path}", method=method, headers=headers or {}
        )
        return urllib.request.urlopen(request, timeout=10)  # noqa: S310 - loopback only

    def test_protected_route_requires_the_token(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._request("/api/status")
        self.assertEqual(caught.exception.code, 401)

    def test_wrong_token_is_rejected(self) -> None:
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._request("/api/status", {"Authorization": "Bearer not-the-token"})
        self.assertEqual(caught.exception.code, 401)

    def test_token_via_query_parameter_is_accepted_for_streams(self) -> None:
        with self._request(f"/api/status?token={self.endpoint.token}") as response:
            self.assertEqual(response.status, 200)
            payload = json.loads(response.read().decode())
        self.assertIn("runtime", payload)

    def test_foreign_origin_is_refused(self) -> None:
        headers = {
            "Authorization": f"Bearer {self.endpoint.token}",
            "Origin": "https://evil.example",
        }
        with self.assertRaises(urllib.error.HTTPError) as caught:
            self._request("/api/status", headers)
        self.assertEqual(caught.exception.code, 403)

    def test_loopback_origin_is_allowed(self) -> None:
        headers = {
            "Authorization": f"Bearer {self.endpoint.token}",
            "Origin": f"http://127.0.0.1:{self.endpoint.port}",
        }
        with self._request("/api/status", headers) as response:
            self.assertEqual(response.status, 200)

    def test_public_routes_need_no_token(self) -> None:
        for path in ("/api/health", "/api/boot"):
            with self._request(path) as response:
                self.assertEqual(response.status, 200, path)

    def test_non_loopback_host_header_is_refused(self) -> None:
        # A DNS-rebinding style request carries a foreign Host header.
        request = urllib.request.Request(
            f"{self.endpoint.url}/api/health", headers={"Host": "attacker.example"}
        )
        with self.assertRaises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(request, timeout=10)  # noqa: S310 - loopback only
        self.assertIn(caught.exception.code, {400, 403})

    # ------------------------------------------------------------------ #
    # payloads the desktop relies on
    # ------------------------------------------------------------------ #
    def test_boot_payload_has_real_steps(self) -> None:
        boot = self.client.boot()
        self.assertTrue(boot["ready"])
        keys = [step["key"] for step in boot["steps"]]
        self.assertIn("hardware", keys)
        self.assertIn("discovery", keys)
        for step in boot["steps"]:
            self.assertIn(step["status"], {"done", "failed", "skipped", "pending", "running"})

    def test_status_payload_shape(self) -> None:
        status = self.client.status()
        for key in ("app", "runtime", "resources", "hardware", "discovery", "services", "guardian", "settings"):
            self.assertIn(key, status, key)
        self.assertEqual(status["app"]["home"], str(self.env.paths.root))
        self.assertIn("providers", status["discovery"])
        services = status["services"]
        self.assertEqual(services["ready"], services["total"])

    def test_no_model_means_no_active_model(self) -> None:
        status = self.client.status()
        runtime = status["runtime"]
        self.assertFalse(runtime["ready"])
        self.assertIsNone(runtime["active"])
        reason = (runtime.get("last_outcome") or {}).get("reason") or ""
        self.assertTrue(reason, "the engine must explain why nothing is active")

    def test_resource_snapshot_is_measured(self) -> None:
        payload = self.client.resources()
        self.assertGreater(payload.get("ram_total_bytes") or 0, 0)
        self.assertGreater(payload.get("ram_used_bytes") or 0, 0)
        self.assertIn(payload.get("pressure"), {"low", "medium", "high", "unknown"})
        self.assertEqual(payload["engine"]["pid"], self.endpoint.pid)
        self.assertGreater(payload["engine"]["rss_bytes"] or 0, 0)

    def test_diagnostics_are_available_over_the_api(self) -> None:
        payload = self.client.diagnostics()
        report = payload.get("report") or payload
        status = report.get("system_status") if isinstance(report, dict) else None
        self.assertIn(status, {"OPERATIONAL", "DEGRADED", "OFFLINE"})

    # ------------------------------------------------------------------ #
    # single instance
    # ------------------------------------------------------------------ #
    def test_second_engine_is_refused(self) -> None:
        # start_engine is idempotent: it returns the running endpoint.
        again = start_engine(self.env.paths, timeout=5)
        self.assertEqual(again.pid, self.endpoint.pid)

    def test_foreground_engine_exits_with_code_3(self) -> None:
        import subprocess
        import sys

        env = dict(os.environ)
        env["LOKI_HOME"] = str(self.env.paths.root)
        env["LOKI_LOG_LEVEL"] = "ERROR"
        result = subprocess.run(
            [sys.executable, "-m", "loki", "engine", "--port", "0"],
            capture_output=True,
            text=True,
            timeout=90,
            env=env,
        )
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)


class EngineRestartTests(unittest.TestCase):
    """Restart + graceful shutdown on a fresh home (its own engine)."""

    def setUp(self) -> None:
        self.env = LokiTestEnv()

    def tearDown(self) -> None:
        stop_engine(self.env.paths)
        self.env.shutdown()

    def test_restart_replaces_the_process(self) -> None:
        first = start_engine(self.env.paths, timeout=90)
        client = EngineClient.connect(paths=self.env.paths, timeout=30)
        self.assertTrue(client.health()["ok"])
        second = restart_engine(self.env.paths, timeout=90)
        self.assertNotEqual(first.pid, second.pid)
        self.assertNotEqual(first.port, second.port)
        fresh = EngineClient.connect(paths=self.env.paths, timeout=30)
        self.assertEqual(fresh.engine_info()["pid"], second.pid)

    def test_graceful_shutdown_removes_the_registry_entry(self) -> None:
        start_engine(self.env.paths, timeout=90)
        result = stop_engine(self.env.paths, timeout=30)
        self.assertTrue(result["stopped"])
        self.assertEqual(result["reason"], "graceful shutdown")
        self.assertFalse(engine_status(self.env.paths).running)
        self.assertIsNone(EngineRegistry(self.env.paths).read())

    def test_stop_without_an_engine_is_not_an_error(self) -> None:
        result = stop_engine(self.env.paths)
        self.assertFalse(result["stopped"])
        self.assertEqual(result["reason"], "no engine is running")

    def test_client_reports_unavailable_when_the_engine_is_down(self) -> None:
        with self.assertRaises(EngineUnavailable):
            EngineClient.connect(paths=self.env.paths, timeout=1)


class TokenTests(unittest.TestCase):
    def test_tokens_are_long_and_unique(self) -> None:
        tokens = {new_token() for _ in range(50)}
        self.assertEqual(len(tokens), 50)
        self.assertTrue(all(len(token) >= 32 for token in tokens))

    def test_loopback_detection(self) -> None:
        self.assertTrue(is_loopback_endpoint("127.0.0.1"))
        self.assertTrue(is_loopback_endpoint("::1"))
        self.assertTrue(is_loopback_endpoint("localhost"))
        self.assertFalse(is_loopback_endpoint("0.0.0.0"))
        self.assertFalse(is_loopback_endpoint("192.168.1.10"))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
