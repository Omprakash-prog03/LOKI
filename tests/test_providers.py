"""Provider adapter tests against faithful fake HTTP APIs.

Nothing here is mocked at the Python level: each adapter talks to a real
HTTP server that implements the provider's documented endpoints, so the
requests, payloads and parsers are all exercised for real.
"""

from __future__ import annotations

import unittest

from loki.errors import CapabilityNotSupported, ProviderError
from loki.hardware import detect_hardware
from loki.runtime.supervisor import ProcessSupervisor

from .support.env import SUPPORT_DIR, LokiTestEnv, make_gguf
from .support.fake_servers import (
    FakeLlamaServer,
    FakeOllama,
    FakeOpenAI,
    free_port,
    ollama_model,
)


class ProviderTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.env.only("ollama")
        self.hardware = detect_hardware()
        self.supervisor = ProcessSupervisor(self.env.paths)

    def tearDown(self) -> None:
        self.supervisor.shutdown()
        self.env.shutdown()

    def registry(self):
        from loki.providers.registry import build_registry

        return build_registry(self.env.config, self.env.paths, self.hardware, self.supervisor)


class OllamaAdapterTests(ProviderTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.models = [
            ollama_model("llama3.2:3b", size=2_000_000_000, parameter_size="3.2B"),
            ollama_model("qwen2.5:7b", size=4_700_000_000, parameter_size="7.6B"),
            ollama_model("nomic-embed-text", size=274_000_000, parameter_size="137M", capabilities=["embedding"]),
        ]
        self.fake = FakeOllama(models=self.models)
        self.fake.start()
        self.env.provider("ollama", endpoint=self.fake.endpoint, binary="/nonexistent/ollama")

    def tearDown(self) -> None:
        self.fake.stop()
        super().tearDown()

    def test_discovery_reports_running_server_and_models(self) -> None:
        adapter = self.registry().get("ollama")
        status = adapter.discover(deep=True)
        self.assertTrue(status.running)
        self.assertTrue(status.reachable)
        self.assertEqual(status.version, "0.5.7")
        self.assertEqual(len(status.models), 3)
        by_id = {model.id: model for model in status.models}
        self.assertIn("llama3.2:3b", by_id)
        self.assertEqual(by_id["llama3.2:3b"].parameter_size, "3.2B")
        self.assertEqual(by_id["llama3.2:3b"].quantization, "Q4_K_M")
        self.assertEqual(by_id["llama3.2:3b"].context_window, 8192)
        self.assertTrue(by_id["llama3.2:3b"].tools)
        self.assertTrue(by_id["nomic-embed-text"].embeddings)
        self.assertGreater(by_id["llama3.2:3b"].memory_required_bytes or 0, 2_000_000_000)

    def test_health_and_loaded_models(self) -> None:
        adapter = self.registry().get("ollama")
        self.assertTrue(adapter.health().healthy)
        self.assertEqual(adapter.loaded_models(), [])
        adapter.load_model("llama3.2:3b")
        self.assertIn("llama3.2:3b", adapter.loaded_models())
        result = adapter.unload_model("llama3.2:3b")
        self.assertTrue(result.get("unloaded"))

    def test_generate_and_stream(self) -> None:
        adapter = self.registry().get("ollama")
        result = adapter.generate(
            "llama3.2:3b", [{"role": "user", "content": "Say hi"}], temperature=0.2
        )
        self.assertEqual(result.text, "LOKI")
        self.assertEqual(result.finish_reason, "stop")
        chunks = list(adapter.stream("llama3.2:3b", [{"role": "user", "content": "hi"}]))
        self.assertTrue(chunks)
        self.assertEqual("".join(chunk["delta"] for chunk in chunks), "LOKI")
        self.assertTrue(chunks[-1]["done"])
        paths = [path for method, path in self.fake.requests]
        self.assertIn("/api/chat", paths)

    def test_embed(self) -> None:
        adapter = self.registry().get("ollama")
        vectors = adapter.embed("nomic-embed-text", ["hello", "world"])
        self.assertEqual(len(vectors), 2)
        self.assertTrue(all(len(vector) == 3 for vector in vectors))

    def test_inference_test_detects_broken_model(self) -> None:
        adapter = self.registry().get("ollama")
        self.assertTrue(adapter.test_inference("llama3.2:3b").passed)
        self.fake.empty_chat = True
        failed = adapter.test_inference("llama3.2:3b")
        self.assertFalse(failed.passed)
        self.assertTrue(failed.error)

    def test_server_down(self) -> None:
        self.fake.stop()
        adapter = self.registry().get("ollama")
        status = adapter.discover(deep=False)
        self.assertFalse(status.running)
        self.assertFalse(status.reachable)
        self.assertFalse(adapter.health().healthy)

    def test_start_runtime_uses_real_executable(self) -> None:
        """`ollama serve` is spawned for real and its HTTP API is waited on."""
        self.fake.stop()
        port = free_port()
        binary = self.env.fake_binary("ollama", str(SUPPORT_DIR / "fake_ollama_cli.py"))
        self.env.provider(
            "ollama", endpoint=f"http://127.0.0.1:{port}", binary=binary, start_timeout=25
        )
        adapter = self.registry().get("ollama")
        self.assertFalse(adapter.health().healthy)
        result = adapter.start_runtime(timeout=25)
        self.assertTrue(result.get("started"), result)
        self.assertTrue(adapter.health().healthy)
        self.assertGreaterEqual(len(adapter.discover(deep=False).models), 1)
        process = self.supervisor.get("ollama")
        self.assertIsNotNone(process)
        self.assertEqual(process.status, "running")
        adapter.stop_runtime()
        self.assertFalse(adapter.health().healthy)

    def test_start_runtime_without_binary_is_honest(self) -> None:
        self.fake.stop()
        self.env.provider("ollama", endpoint=f"http://127.0.0.1:{free_port()}")
        adapter = self.registry().get("ollama")
        with self.assertRaises(CapabilityNotSupported) as context:
            adapter.start_runtime(timeout=3)
        self.assertIn("not installed", context.exception.message.lower())


class OpenAIStyleProviderTests(ProviderTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.fake = FakeOpenAI(
            models=[{"id": "qwen2.5-7b-instruct", "owned_by": "qwen", "size": 4_700_000_000}]
        )
        self.fake.start()

    def tearDown(self) -> None:
        self.fake.stop()
        super().tearDown()

    def test_lmstudio_discovery_and_generate(self) -> None:
        self.env.only("lmstudio")
        self.env.provider("lmstudio", endpoint=self.fake.endpoint)
        adapter = self.registry().get("lmstudio")
        status = adapter.discover(deep=True)
        self.assertTrue(status.reachable)
        self.assertEqual(len(status.models), 1)
        model = status.models[0]
        self.assertEqual(model.id, "qwen2.5-7b-instruct")
        result = adapter.generate(model.id, [{"role": "user", "content": "hi"}])
        self.assertEqual(result.text, "LOKI")
        self.assertGreater(result.total_tokens or 0, 0)

    def test_lmstudio_native_endpoint_detection(self) -> None:
        native = FakeOpenAI(
            models=[
                {
                    "id": "qwen2.5-7b-instruct",
                    "state": "loaded",
                    "type": "llm",
                    "arch": "qwen2",
                    "max_context_length": 32768,
                    "quantization": "Q4_K_M",
                    "publisher": "Qwen",
                }
            ],
            native_lmstudio=True,
        )
        native.start()
        try:
            self.env.only("lmstudio")
            self.env.provider("lmstudio", endpoint=native.endpoint)
            status = self.registry().get("lmstudio").discover(deep=True)
            paths = [path for _method, path in native.requests]
            self.assertTrue(any("/api/v0/models" in path for path in paths))
            self.assertTrue(status.reachable)
            self.assertEqual(status.models[0].id, "qwen2.5-7b-instruct")
        finally:
            native.stop()

    def test_local_openai_endpoint_needs_no_consent(self) -> None:
        self.env.only("localai")
        self.env.provider("localai", endpoint=self.fake.endpoint)
        status = self.registry().get("localai").discover(deep=True)
        self.assertTrue(status.reachable)

    def test_cloud_provider_requires_explicit_consent(self) -> None:
        self.env.only()
        self.env.provider(
            "openai",
            enabled=True,
            endpoint=f"{self.fake.endpoint}/v1",
            api_key="test-key",
        )
        adapter = self.registry().get("openai")
        self.assertTrue(adapter.requires_consent)
        self.assertFalse(adapter.consent_granted())

        status = adapter.discover(deep=True)
        self.assertFalse(status.reachable)
        self.assertIn("cloud inference is disabled", (status.error or "").lower())
        # No network traffic may happen before consent.
        self.assertEqual(self.fake.requests, [])
        with self.assertRaises(CapabilityNotSupported):
            adapter.generate("gpt-4o-mini", [{"role": "user", "content": "hi"}])
        self.assertEqual(self.fake.requests, [])

        self.env.config.grant_cloud_consent()
        adapter = self.registry().get("openai")
        self.assertTrue(adapter.consent_granted())
        queried = adapter.discover(deep=True)
        self.assertTrue(queried.reachable)
        self.assertEqual([m.id for m in queried.models], ["qwen2.5-7b-instruct"])
        self.assertEqual(
            adapter.generate("gpt-4o-mini", [{"role": "user", "content": "hi"}]).text, "LOKI"
        )
        authorization = [headers.get("Authorization") for _m, _p, headers in self.fake.raw_requests]
        self.assertTrue(any(value == "Bearer test-key" for value in authorization))

    def test_cloud_provider_without_key_is_dormant(self) -> None:
        self.env.only()
        self.env.config.grant_cloud_consent()
        self.env.provider("openai", enabled=True, endpoint=f"{self.fake.endpoint}/v1", api_key=None)
        adapter = self.registry().get("openai")
        status = adapter.discover(deep=True)
        self.assertFalse(status.reachable)
        self.assertIn("api key", (status.error or "").lower())
        self.assertEqual(self.fake.requests, [])
        # The rest of LOKI is unaffected by an unusable cloud provider.
        self.assertFalse(adapter.capabilities().can_start_runtime)

    def test_custom_endpoint_from_config(self) -> None:
        self.env.only()
        entry = self.env.config.add_custom_endpoint(
            {"label": "My Box", "endpoint": self.fake.endpoint, "kind": "openai"}
        )
        registry = self.registry()
        adapter = registry.get(entry["id"])
        self.assertIsNotNone(adapter)
        self.assertTrue(adapter.discover(deep=True).reachable)

    def test_api_key_header_is_sent_when_configured(self) -> None:
        self.env.only("lmstudio")
        self.env.provider("lmstudio", endpoint=self.fake.endpoint, api_key="secret")
        adapter = self.registry().get("lmstudio")
        adapter.discover(deep=False)
        headers = [headers for _m, _p, headers in self.fake.raw_requests]
        self.assertTrue(any(item.get("Authorization") == "Bearer secret" for item in headers))


class LlamaCppAdapterTests(ProviderTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.env.only("llamacpp")
        self.models_dir = self.env.root / "gguf"
        self.model_path = make_gguf(self.models_dir, "tinyllama-1.1b.Q4_K_M.gguf")
        self.env.provider(
            "llamacpp",
            model_dirs=[str(self.models_dir)],
            endpoint=f"http://127.0.0.1:{free_port()}",
            binary="/nonexistent/llama-server",
        )

    def test_discovers_gguf_files_on_disk(self) -> None:
        status = self.registry().get("llamacpp").discover(deep=True)
        self.assertEqual(len(status.models), 1)
        model = status.models[0]
        self.assertEqual(model.name, "tinyllama-1.1b.Q4_K_M")
        self.assertTrue(model.id.endswith("tinyllama-1.1b.Q4_K_M.gguf"))
        self.assertEqual(model.quantization, "Q4_K_M")
        self.assertAlmostEqual(model.parameter_count or 0, 1.1, places=2)
        self.assertTrue(model.id.endswith(".gguf"))
        self.assertGreater(model.size_bytes or 0, 0)

    def test_load_requires_started_server(self) -> None:
        adapter = self.registry().get("llamacpp")
        with self.assertRaises(Exception):
            adapter.load_model("tinyllama-1.1b.Q4_K_M.gguf", timeout=3)

    def test_start_server_with_model(self) -> None:
        port = free_port()
        binary = self.env.fake_binary("llama-server", str(SUPPORT_DIR / "fake_llama_server.py"))
        self.env.provider(
            "llamacpp",
            model_dirs=[str(self.models_dir)],
            endpoint=f"http://127.0.0.1:{port}",
            binary=binary,
            load_timeout=25,
            start_timeout=25,
        )
        adapter = self.registry().get("llamacpp")
        status = adapter.discover(deep=True)
        self.assertEqual(len(status.models), 1)
        try:
            result = adapter.load_model(status.models[0].id, timeout=25)
            self.assertTrue(result.get("loaded"), result)
            self.assertTrue(adapter.health().healthy)
            self.assertEqual(
                adapter.generate(status.models[0].id, [{"role": "user", "content": "hi"}]).text,
                "LOKI",
            )
        finally:
            adapter.stop_runtime()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
