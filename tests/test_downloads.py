"""Model download workflow: consent, verification, cancellation, limits.

The HTTP strategy is exercised against a **real** local HTTP server: real
sockets, real chunked reads, real byte accounting.  Because this sandbox has no
trusted TLS certificate, the transport for these tests is a plain loopback
connection standing in for TLS (see :class:`LoopbackTransport`); everything
after the socket read — ``.part`` files, SHA-256 verification, the size cap,
cancellation, cleanup and the host allow-list — is the production code path.

The allow-list is relaxed to ``127.0.0.1`` for those tests only; the shipped
default trusts `registry.ollama.ai` and other first-party hosts exclusively.
"""

from __future__ import annotations

import hashlib
import http.server
import os
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Dict, Optional

from loki.download import catalog
from loki.download.manager import (
    ConsentRequired,
    DownloadError,
    DownloadManager,
    get_manager,
    reset_managers,
)

from .support.env import LokiTestEnv


# --------------------------------------------------------------------------- #
# a real file server
# --------------------------------------------------------------------------- #
class _FileHandler(http.server.BaseHTTPRequestHandler):
    payloads: Dict[str, bytes] = {}
    delay: float = 0.0
    status_override: Optional[int] = None

    def do_GET(self) -> None:  # noqa: N802 - http.server API
        path = self.path.lstrip("/")
        body = self.payloads.get(path)
        if self.status_override is not None:
            self.send_error(self.status_override)
            return
        if body is None:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.delay:
            for index in range(0, len(body), 4096):
                self.wfile.write(body[index : index + 4096])
                self.wfile.flush()
                time.sleep(self.delay)
        else:
            self.wfile.write(body)

    def log_message(self, *args: Any) -> None:  # silence the test output
        return


class FileServer:
    def __init__(self) -> None:
        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FileHandler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class LoopbackTransport:
    """Route the manager's HTTPS requests to the local plain-HTTP test server.

    Only the TLS layer is substituted: the request still travels over a real
    socket, and the manager's response handling, digesting and progress code is
    unchanged.  The URL returned by ``geturl`` stays the https one LOKI asked
    for, so the redirect/host checks are still evaluated.
    """

    def __init__(self) -> None:
        self._original = None

    def __enter__(self) -> "LoopbackTransport":
        import urllib.parse
        import urllib.request

        from loki.download import manager as manager_module

        self._urllib_request = urllib.request
        self._original = manager_module.urllib.request.urlopen

        class Response:
            def __init__(self, raw, url: str) -> None:
                self._raw = raw
                self._url = url

            @property
            def headers(self):
                return self._raw.headers

            def read(self, amount: int = -1) -> bytes:
                return self._raw.read(amount)

            def geturl(self) -> str:
                return self._url

            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *exc: Any) -> None:
                self._raw.close()

        original = self._original

        def fake_urlopen(request, timeout=None):
            url = request.full_url
            parsed = urllib.parse.urlparse(url)
            plain = parsed._replace(scheme="http").geturl()
            inner = self._urllib_request.Request(plain, headers=dict(request.header_items()))
            return Response(original(inner, timeout=timeout), url)

        manager_module.urllib.request.urlopen = fake_urlopen
        return self

    def __exit__(self, *exc: Any) -> None:
        from loki.download import manager as manager_module

        if self._original is not None:
            manager_module.urllib.request.urlopen = self._original


# --------------------------------------------------------------------------- #
# catalogue
# --------------------------------------------------------------------------- #
class CatalogTests(unittest.TestCase):
    def test_catalog_entries_state_their_source(self) -> None:
        for entry in catalog.CATALOG:
            self.assertTrue(entry.source_url, entry.id)
            self.assertIn(entry.strategy, {"ollama-pull", "http-gguf"})
            self.assertGreater(entry.size_bytes, 0, entry.id)

    def test_recommendation_prefers_the_largest_model_that_fits(self) -> None:
        budget = 3 * 1024**3
        items = catalog.recommend(budget, limit=3)
        self.assertTrue(items)
        fitting = [item for item in items if item["fits"]]
        self.assertTrue(fitting)
        largest = max(item["size_bytes"] for item in fitting)
        self.assertGreaterEqual(fitting[0]["size_bytes"], largest * 0.5)

    def test_tiny_budget_reports_too_large(self) -> None:
        budget = 100 * 1024**2
        self.assertEqual(catalog.recommend(budget, limit=5), [])
        oversized = catalog.recommend(budget, limit=5, allow_unsafe=True)
        self.assertTrue(oversized)
        self.assertTrue(all(not item["fits"] for item in oversized))
        self.assertTrue(catalog.too_large(budget))

    def test_http_entries_never_ship_without_a_checksum(self) -> None:
        for entry in catalog.CATALOG:
            if entry.strategy == "http-gguf":
                self.assertTrue(entry.sha256, f"{entry.id} needs a published sha256")


# --------------------------------------------------------------------------- #
# manager
# --------------------------------------------------------------------------- #
class DownloadManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.server = FileServer()
        _FileHandler.payloads = {}
        _FileHandler.delay = 0.0
        _FileHandler.status_override = None
        self.manager = DownloadManager(paths=self.env.paths, config=self.env.config)
        self.transport = LoopbackTransport()
        self.transport.__enter__()

    def tearDown(self) -> None:
        self.transport.__exit__(None, None, None)
        self.server.close()
        reset_managers()
        self.env.shutdown()

    # -- helpers ------------------------------------------------------ #
    def _entry(self, entry_id: str) -> Dict[str, Any]:
        for entry in catalog.CATALOG:
            if entry.id == entry_id:
                return entry.to_dict()
        raise KeyError(entry_id)

    def _http_catalog(self, body: bytes, sha256: str = "") -> str:
        """Add a temporary http-gguf catalogue entry served by the local server."""
        model_id = "test-gguf-1b"
        digest = sha256 or hashlib.sha256(body).hexdigest()
        entry = catalog.CatalogModel(
            id=model_id,
            name="Test GGUF 1B",
            provider="llamacpp",
            strategy="http-gguf",
            size_bytes=len(body),
            min_ram_bytes=0,
            source_url=f"https://127.0.0.1:{self.server.port}/model.gguf",
            sha256=digest,
            license="Apache-2.0",
        )
        catalog.CATALOG.append(entry)
        catalog.BY_ID[model_id] = entry

        def _forget() -> None:
            if entry in catalog.CATALOG:
                catalog.CATALOG.remove(entry)
            catalog.BY_ID.pop(model_id, None)

        self.addCleanup(_forget)
        _FileHandler.payloads["model.gguf"] = body
        self.env.config.set("downloads.allowed_hosts", ["127.0.0.1", "localhost"])
        return model_id

    # -- consent ------------------------------------------------------ #
    def test_recommendations_reflect_the_real_budget(self) -> None:
        payload = self.manager.recommendations(budget_bytes=3 * 1024**3)
        self.assertGreater(payload["budget_bytes"], 0)
        self.assertTrue(payload["recommendations"])
        self.assertIn("downloads_enabled", payload)

    def test_start_refuses_without_consent(self) -> None:
        model_id = self._http_catalog(b"GGUF" + os.urandom(4096))
        with self.assertRaises(ConsentRequired) as caught:
            self.manager.start(model_id, consent=False)
        plan = caught.exception.plan
        self.assertEqual(plan["model_id"], model_id)
        self.assertEqual(plan["size_bytes"], 4100)
        self.assertTrue(plan["source"])
        self.assertTrue(plan["destination"])
        # Nothing was written, downloaded or registered.
        self.assertFalse(Path(plan["destination"]).exists())
        self.assertEqual(self.manager.jobs(), [])

    def test_plan_describes_source_size_and_destination(self) -> None:
        model_id = self._http_catalog(b"GGUF" + os.urandom(2048))
        plan = self.manager.plan(model_id)
        self.assertEqual(plan.strategy, "http-gguf")
        self.assertEqual(plan.size_bytes, 2052)
        self.assertTrue(plan.source)
        self.assertTrue(plan.destination)
        self.assertTrue(plan.sha256)

    def test_ollama_strategy_requires_ollama_to_be_present(self) -> None:
        # Honest failure: LOKI will not pretend it can pull through a registry
        # client that is not installed.
        with self.assertRaises(DownloadError) as caught:
            self.manager.plan("llama3.2-1b")
        self.assertIn("ollama", caught.exception.message.lower())

    def test_unknown_model_is_reported(self) -> None:
        with self.assertRaises(DownloadError) as caught:
            self.manager.plan("does-not-exist")
        self.assertEqual(caught.exception.code, "unknown_model")

    # -- real HTTP transfer ------------------------------------------- #
    def test_http_download_verifies_and_moves_into_place(self) -> None:
        body = b"GGUF" + os.urandom(64 * 1024)
        model_id = self._http_catalog(body)
        job = self.manager.start(model_id, consent=True, activate=False)
        done = self.manager.wait(job["id"], timeout=60)
        self.assertEqual(done["status"], "completed", done)
        self.assertEqual(done["bytes_done"], len(body))
        self.assertTrue(done["sha256_actual"])
        target = Path(done["destination"])
        self.assertTrue(target.exists())
        self.assertEqual(target.read_bytes(), body)
        self.assertFalse(target.with_suffix(target.suffix + ".part").exists())

    def test_progress_is_reported_from_real_bytes(self) -> None:
        body = b"GGUF" + os.urandom(256 * 1024)
        model_id = self._http_catalog(body)
        _FileHandler.delay = 0.01
        job = self.manager.start(model_id, consent=True, activate=False)
        seen = []
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = self.manager.status(job["id"])
            if status["bytes_done"]:
                seen.append(status["bytes_done"])
            if status["status"] in {"completed", "failed", "cancelled"}:
                break
            time.sleep(0.02)
        self.assertTrue(seen, "no byte progress was ever reported")
        self.assertEqual(seen, sorted(seen), "progress must not go backwards")

    def test_checksum_mismatch_deletes_the_file(self) -> None:
        body = b"GGUF" + os.urandom(32 * 1024)
        model_id = self._http_catalog(body, sha256="0" * 64)
        job = self.manager.start(model_id, consent=True, activate=False)
        failed = self.manager.wait(job["id"], timeout=60)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("checksum", failed["error"].lower())
        self.assertFalse(Path(failed["destination"]).exists())
        self.assertFalse(Path(failed["destination"] + ".part").exists())

    def test_server_error_marks_the_job_failed(self) -> None:
        model_id = self._http_catalog(b"GGUF" + os.urandom(1024))
        _FileHandler.status_override = 500
        job = self.manager.start(model_id, consent=True, activate=False)
        failed = self.manager.wait(job["id"], timeout=60)
        self.assertEqual(failed["status"], "failed")
        self.assertTrue(failed["error"])

    def test_cancel_stops_the_transfer_and_cleans_up(self) -> None:
        body = b"GGUF" + os.urandom(512 * 1024)
        model_id = self._http_catalog(body)
        _FileHandler.delay = 0.02
        job = self.manager.start(model_id, consent=True, activate=False)
        time.sleep(0.05)
        self.manager.cancel(job["id"])
        cancelled = self.manager.wait(job["id"], timeout=30)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertFalse(Path(cancelled["destination"]).exists())
        self.assertFalse(Path(cancelled["destination"] + ".part").exists())

    def test_cleanup_removes_the_job(self) -> None:
        body = b"GGUF" + os.urandom(4 * 1024)
        model_id = self._http_catalog(body)
        job = self.manager.start(model_id, consent=True, activate=False)
        self.manager.wait(job["id"], timeout=30)
        self.manager.cleanup(job["id"])
        self.assertNotIn(job["id"], [item["id"] for item in self.manager.jobs()])

    def test_duplicate_start_is_deduplicated(self) -> None:
        body = b"GGUF" + os.urandom(64 * 1024)
        model_id = self._http_catalog(body)
        _FileHandler.delay = 0.01
        first = self.manager.start(model_id, consent=True, activate=False)
        second = self.manager.start(model_id, consent=True, activate=False)
        self.assertEqual(first["id"], second["id"])
        self.manager.cancel(first["id"])

    # -- policy ------------------------------------------------------- #
    def test_http_sources_must_be_https(self) -> None:
        self.env.config.set("downloads.allowed_hosts", ["127.0.0.1"])
        with self.assertRaises(DownloadError) as caught:
            self.manager._check_url("http://127.0.0.1/model.gguf")
        self.assertEqual(caught.exception.code, "insecure_source")

    def test_hosts_outside_the_allow_list_are_refused(self) -> None:
        self.env.config.set("downloads.allowed_hosts", ["registry.ollama.ai"])
        with self.assertRaises(DownloadError) as caught:
            self.manager._check_url("https://evil.example/model.gguf")
        self.assertEqual(caught.exception.code, "host_not_allowed")

    def test_allow_list_matches_subdomains(self) -> None:
        self.env.config.set("downloads.allowed_hosts", ["ollama.ai"])
        self.assertEqual(self.manager._check_url("https://registry.ollama.ai/x"), "registry.ollama.ai")

    def test_oversized_download_is_aborted(self) -> None:
        body = b"GGUF" + os.urandom(96 * 1024)
        model_id = self._http_catalog(body)
        self.env.config.set("downloads.max_bytes", 4096)
        job = self.manager.start(model_id, consent=True, activate=False)
        failed = self.manager.wait(job["id"], timeout=60)
        self.assertEqual(failed["status"], "failed")
        self.assertIn("limit", failed["error"].lower())
        self.assertFalse(Path(failed["destination"]).exists())

    def test_downloads_can_be_disabled(self) -> None:
        self.env.config.set("downloads.enabled", False)
        manager = DownloadManager(paths=self.env.paths, config=self.env.config)
        self.assertFalse(manager.enabled)


class ManagerSingletonTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()

    def tearDown(self) -> None:
        reset_managers()
        self.env.shutdown()

    def test_singleton_is_per_home(self) -> None:
        first = get_manager(self.env.paths, self.env.config)
        second = get_manager(self.env.paths, self.env.config)
        self.assertIs(first, second)
        reset_managers()
        third = get_manager(self.env.paths, self.env.config)
        self.assertIsNot(first, third)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
