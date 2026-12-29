"""Discovery, normalisation, compatibility and selection tests."""

from __future__ import annotations

import unittest
from dataclasses import replace

from loki.discovery.registry import ModelRegistry
from loki.hardware.detect import GPUInfo, HardwareProfile, detect_hardware
from loki.providers.base import ModelInfo, ProviderStatus
from loki.selection.compatibility import evaluate_fit, estimate_tokens_per_second, explain
from loki.selection.selector import PROFILE_RULES, rank_models, select_model, selection_preview

from .support.env import LokiTestEnv, make_gguf
from .support.fake_servers import FakeOllama, ollama_model


def hardware(ram_gb: float = 16.0, vram_gb: float = 0.0, cores: int = 8) -> HardwareProfile:
    gpus = []
    if vram_gb:
        gpus.append(
            GPUInfo(
                index=0,
                name="Test GPU",
                vendor="nvidia",
                vram_total_bytes=int(vram_gb * 1024**3),
                vram_free_bytes=int(vram_gb * 1024**3),
                source="test",
            )
        )
    return HardwareProfile(
        os_family="linux",
        os_name="Linux",
        os_version="test",
        kernel="6.1",
        arch="x86_64",
        machine="x86_64",
        cpu_model="Test CPU",
        cpu_cores=cores,
        cpu_threads=cores,
        total_ram_bytes=int(ram_gb * 1024**3),
        available_ram_bytes=int(ram_gb * 0.9 * 1024**3),
        gpus=gpus,
        python_version="3.11",
    )


def model(
    name: str = "llama3.2:3b",
    provider: str = "ollama",
    *,
    params: float | None = 3.2,
    size: int = 2_000_000_000,
    context: int = 8192,
    tools: bool = True,
    embeddings: bool = False,
    quantization: str = "Q4_K_M",
) -> ModelInfo:
    return ModelInfo(
        provider=provider,
        id=name,
        name=name,
        parameter_count=params,
        parameter_size=f"{params}B" if params else None,
        size_bytes=size,
        context_window=context,
        quantization=quantization,
        tools=tools,
        embeddings=embeddings,
    )


class RegistryTests(unittest.TestCase):
    @staticmethod
    def status(provider: str, *models: ModelInfo) -> ProviderStatus:
        return ProviderStatus(
            provider=provider,
            display_name=provider.title(),
            installed=True,
            running=True,
            reachable=True,
            models=list(models),
        )

    def test_deduplicates_identical_models(self) -> None:
        registry = ModelRegistry(hardware())
        registry.rebuild([self.status("ollama", model("llama3.2:3b"), model("llama3.2:3b"))])
        self.assertEqual(len(registry.models), 1)

    def test_same_weights_on_two_providers_are_merged(self) -> None:
        registry = ModelRegistry(hardware())
        registry.rebuild(
            [
                self.status("ollama", model("llama3.2:3b")),
                self.status("lmstudio", model("llama3.2:3b")),
            ]
        )
        self.assertEqual(len(registry.models), 1)
        self.assertIn("duplicates", registry.models[0].metadata)
        duplicates = registry.cross_provider_duplicates()
        self.assertEqual(duplicates, [])

    def test_different_models_stay_separate(self) -> None:
        registry = ModelRegistry(hardware())
        registry.rebuild(
            [
                self.status("ollama", model("llama3.2:3b")),
                self.status("lmstudio", model("qwen2.5:7b", "lmstudio", size=4_700_000_000, params=7.6)),
            ]
        )
        self.assertEqual(len(registry.models), 2)
        self.assertEqual([m.id for m in registry.by_provider("lmstudio")], ["qwen2.5:7b"])

    def test_summary_and_filters(self) -> None:
        registry = ModelRegistry(hardware())
        registry.rebuild(
            [
                self.status(
                    "ollama",
                    model("llama3.2:3b"),
                    model("nomic-embed-text", params=0.137, size=274_000_000, embeddings=True, tools=False),
                )
            ]
        )
        summary = registry.summary()
        self.assertEqual(summary["total"], 2)
        self.assertEqual(summary["usable"], 2)
        chat = registry.filter(lambda entry: not entry.embeddings)
        embeddings = registry.filter(lambda entry: entry.embeddings)
        self.assertEqual(len(chat), 1)
        self.assertEqual(len(embeddings), 1)

    def test_impossible_models_are_marked_incompatible(self) -> None:
        registry = ModelRegistry(hardware(ram_gb=4))
        registry.rebuild([self.status("ollama", model("llama3.2:70b", params=70.0, size=40 * 1024**3))])
        entry = registry.models[0]
        self.assertFalse(entry.metadata["compatibility"]["compatible"])
        self.assertEqual(entry.state, "incompatible")
        self.assertFalse(entry.available)

    def test_remote_models_do_not_consume_local_memory(self) -> None:
        registry = ModelRegistry(hardware(ram_gb=4))
        hosted = model("gpt-4o-mini", "openai", params=8.0, size=0)
        hosted.state = "api"
        hosted.endpoint = "https://api.openai.com/v1"
        registry.rebuild([self.status("openai", hosted)])
        compatibility = registry.models[0].metadata["compatibility"]
        self.assertTrue(compatibility["compatible"])

    def test_provider_errors_are_recorded(self) -> None:
        registry = ModelRegistry(hardware())
        error_status = ProviderStatus(
            provider="ollama", display_name="Ollama", error="connection refused"
        )
        registry.rebuild([error_status])
        self.assertEqual(registry.summary()["provider_errors"]["ollama"], "connection refused")


class CompatibilityTests(unittest.TestCase):
    def test_small_model_fits_small_machine(self) -> None:
        fit = evaluate_fit(model(size=1_300_000_000, params=1.2), hardware(ram_gb=4))
        self.assertTrue(fit.fits)
        self.assertGreater(fit.required_bytes or 0, 1_300_000_000)

    def test_large_model_rejected(self) -> None:
        fit = evaluate_fit(model(params=70.0, size=40 * 1024**3), hardware(ram_gb=8))
        self.assertFalse(fit.fits)
        self.assertIn("requires", fit.reason)

    def test_gpu_offload_detected(self) -> None:
        fit = evaluate_fit(model(size=4 * 1024**3, params=7.0), hardware(ram_gb=16, vram_gb=24))
        self.assertTrue(fit.in_vram)

    def test_speed_estimate_scales_with_size(self) -> None:
        small = estimate_tokens_per_second(model(params=1.0, size=800_000_000), hardware(ram_gb=16))
        large = estimate_tokens_per_second(model(params=70.0, size=40 * 1024**3), hardware(ram_gb=64))
        self.assertIsNotNone(small)
        self.assertIsNotNone(large)
        self.assertGreater(small or 0, large or 0)

    def test_insufficient_vram_means_no_gpu_offload(self) -> None:
        # A GPU is present but too small: the model must not be treated as
        # GPU-resident, and the reason must still be actionable.
        fit = evaluate_fit(model(size=14 * 1024**3, params=13.0), hardware(ram_gb=64, vram_gb=8))
        self.assertTrue(fit.fits, "it still fits in system RAM")
        self.assertFalse(fit.in_vram, "8 GB of VRAM cannot hold a 14 GB model")
        slow = estimate_tokens_per_second(
            model(params=13.0, size=14 * 1024**3), hardware(ram_gb=64, vram_gb=8)
        )
        fast = estimate_tokens_per_second(
            model(params=13.0, size=14 * 1024**3), hardware(ram_gb=64, vram_gb=24)
        )
        self.assertLess(slow or 0, fast or 0)

    def test_too_large_for_ram_is_reported_with_the_real_numbers(self) -> None:
        profile = hardware(ram_gb=8, vram_gb=0)
        fit = evaluate_fit(model(size=30 * 1024**3, params=34.0), profile)
        self.assertFalse(fit.fits)
        self.assertIn("budget", fit.reason)
        self.assertGreater(fit.required_bytes or 0, fit.budget_bytes)

    def test_explain_is_json_friendly(self) -> None:
        payload = explain(model(), hardware())
        for key in ("required_gb", "budget_gb", "utilization", "fits", "in_vram", "reason"):
            self.assertIn(key, payload)


class SelectionTests(unittest.TestCase):
    def build(self, *models: ModelInfo) -> ModelRegistry:
        registry = ModelRegistry(hardware(ram_gb=16))
        by_provider: dict[str, list[ModelInfo]] = {}
        for item in models:
            by_provider.setdefault(item.provider, []).append(item)
        registry.rebuild(
            [
                ProviderStatus(
                    provider=provider,
                    display_name=provider.title(),
                    installed=True,
                    running=True,
                    reachable=True,
                    models=items,
                )
                for provider, items in by_provider.items()
            ]
        )
        return registry

    def test_balanced_prefers_the_better_fit(self) -> None:
        registry = self.build(
            model("llama3.2:1b", params=1.2, size=800_000_000),
            model("qwen2.5:7b", params=7.6, size=4_700_000_000),
        )
        result = select_model(registry, hardware(ram_gb=16), profile="balanced")
        self.assertTrue(result.ok)
        self.assertEqual(result.model.id, "qwen2.5:7b")

    def test_lightweight_profile_picks_small_model(self) -> None:
        registry = self.build(
            model("llama3.2:1b", params=1.2, size=800_000_000),
            model("qwen2.5:7b", params=7.6, size=4_700_000_000),
        )
        result = select_model(registry, hardware(ram_gb=16), profile="lightweight")
        self.assertEqual(result.model.id, "llama3.2:1b")

    def test_performance_profile_prefers_capability(self) -> None:
        registry = self.build(
            model("llama3.2:3b", params=3.2, size=2_000_000_000),
            model("qwen2.5:14b", params=14.0, size=9_000_000_000, context=32768),
        )
        result = select_model(registry, hardware(ram_gb=48), profile="performance")
        self.assertEqual(result.model.id, "qwen2.5:14b")

    def test_incompatible_models_are_excluded_with_reasons(self) -> None:
        registry = self.build(
            model("tiny", params=0.5, size=400_000_000),
            model("huge", params=70.0, size=40 * 1024**3),
        )
        result = select_model(registry, hardware(ram_gb=8), profile="balanced")
        self.assertTrue(result.ok)
        self.assertEqual(result.model.id, "tiny")
        self.assertTrue(result.excluded)
        self.assertIn("needs", result.excluded[0].excluded_reason or "")

    def test_embedding_only_models_are_not_chat_models(self) -> None:
        registry = self.build(model("nomic-embed-text", params=0.137, size=274_000_000, embeddings=True, tools=False))
        result = select_model(registry, hardware(ram_gb=16), profile="balanced")
        self.assertFalse(result.ok)
        self.assertIn("embedding", (result.excluded[0].excluded_reason or "").lower())

    def test_cloud_models_require_consent(self) -> None:
        hosted = model("gpt-4o-mini", "openai", params=8.0, size=0)
        hosted.state = "api"
        hosted.endpoint = "https://api.openai.com/v1"
        registry = self.build(hosted)
        env = LokiTestEnv()
        try:
            result = select_model(registry, hardware(ram_gb=16), profile="balanced", config=env.config)
            self.assertFalse(result.ok)
            self.assertIn("cloud", (result.excluded[0].excluded_reason or "").lower())

            env.config.grant_cloud_consent()
            allowed = select_model(registry, hardware(ram_gb=16), profile="balanced", config=env.config)
            self.assertTrue(allowed.ok)
        finally:
            env.shutdown()

    def test_preference_breaks_ties(self) -> None:
        registry = self.build(
            model("llama3.2:3b", "ollama", params=3.2, size=2_000_000_000),
            model("llama-3.2-3b-instruct", "lmstudio", params=3.2, size=2_000_000_000),
        )
        env = LokiTestEnv()
        try:
            baseline = select_model(registry, hardware(ram_gb=16), profile="balanced")
            other = "lmstudio" if baseline.provider == "ollama" else "ollama"
            other_model = (
                "llama-3.2-3b-instruct" if other == "lmstudio" else "llama3.2:3b"
            )
            env.config.set_preferred(other, other_model, None)
            result = select_model(registry, hardware(ram_gb=16), profile="balanced", config=env.config)
            self.assertEqual(result.provider, other)
            self.assertIn("preferred", result.reason)
        finally:
            env.shutdown()

    def test_unreachable_provider_is_penalised_not_excluded(self) -> None:
        registry = self.build(model("llama3.2:3b", "ollama"))
        registry.statuses.append(
            ProviderStatus(provider="ollama", display_name="Ollama", reachable=False)
        )
        result = select_model(registry, hardware(ram_gb=16), profile="balanced")
        self.assertTrue(result.ok)

    def test_selection_preview_lists_ranked_models(self) -> None:
        registry = self.build(
            model("a", params=1.0, size=700_000_000),
            model("b", params=3.0, size=1_900_000_000),
        )
        preview = selection_preview(registry, hardware(ram_gb=16))
        self.assertEqual(set(preview), set(PROFILE_RULES))
        top = preview["balanced"]["top"]
        self.assertTrue(top)
        self.assertGreaterEqual(top[0]["score"], top[-1]["score"])
        self.assertTrue(preview["balanced"]["selected"])

    def test_unknown_sizes_are_not_rejected(self) -> None:
        unknown = ModelInfo(provider="jan", id="mystery", name="mystery")
        registry = self.build(unknown)
        result = select_model(registry, hardware(ram_gb=8), profile="balanced")
        self.assertTrue(result.ok)

    def test_profile_rules_are_complete(self) -> None:
        for profile in ("lightweight", "balanced", "performance"):
            self.assertIn(profile, PROFILE_RULES)
            weights = PROFILE_RULES[profile]["weights"]
            self.assertAlmostEqual(sum(weights.values()), 1.0, places=6)


class DiscoveryEngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.env.only("ollama")

    def tearDown(self) -> None:
        self.env.shutdown()

    def test_engine_builds_registry_and_statuses(self) -> None:
        from loki.discovery.engine import DiscoveryEngine
        from loki.providers.registry import build_registry
        from loki.runtime.supervisor import ProcessSupervisor

        models = [
            ollama_model("llama3.2:3b", size=2_000_000_000, parameter_size="3.2B"),
            ollama_model("llama3.2:3b", size=2_000_000_000, parameter_size="3.2B"),
        ]
        with FakeOllama(models=models) as fake:
            self.env.provider("ollama", endpoint=fake.endpoint)
            hardware = detect_hardware()
            supervisor = ProcessSupervisor(self.env.paths)
            registry = build_registry(self.env.config, self.env.paths, hardware, supervisor)
            engine = DiscoveryEngine(registry, hardware, self.env.config)
            report = engine.run(deep=True)
            self.assertEqual(len(report.registry.models), 1)  # duplicates merged
            self.assertTrue(any(status.provider == "ollama" and status.reachable for status in report.statuses))
            summary = report.summary()
            self.assertEqual(summary["models_total"], 1)
            self.assertEqual(summary["providers_usable"], 1)
            # Every adapter is represented; disabled ones are reported without
            # being probed so the UI can offer an enable switch.
            self.assertGreaterEqual(summary["providers_total"], 1)
            disabled = [s for s in report.statuses if s.metadata.get("disabled")]
            self.assertTrue(disabled)
            self.assertTrue(all(not status.reachable for status in disabled))
            self.assertNotIn("ollama", [s.provider for s in disabled])
            self.assertGreaterEqual(report.duration_ms, 0)
            # Cached report is reused unless a refresh is forced.
            again = engine.run(deep=False, use_cache=True)
            self.assertEqual(again.started_at, report.started_at)
            supervisor.shutdown()

    def test_llamacpp_models_join_the_registry(self) -> None:
        from loki.discovery.engine import DiscoveryEngine
        from loki.providers.registry import build_registry
        from loki.runtime.supervisor import ProcessSupervisor

        self.env.only("llamacpp")
        models_dir = self.env.root / "gguf"
        make_gguf(models_dir, "phi3-mini.Q4_K_M.gguf", size_bytes=2 * 1024 * 1024)
        self.env.provider("llamacpp", model_dirs=[str(models_dir)])
        hardware = detect_hardware()
        supervisor = ProcessSupervisor(self.env.paths)
        registry = build_registry(self.env.config, self.env.paths, hardware, supervisor)
        report = DiscoveryEngine(registry, hardware, self.env.config).run(deep=True)
        self.assertEqual(len(report.registry.models), 1)
        self.assertEqual(report.registry.models[0].provider, "llamacpp")
        supervisor.shutdown()

    def test_environment_variable_endpoint_is_discovered(self) -> None:
        import os

        from loki.discovery.engine import DiscoveryEngine
        from loki.providers.registry import build_registry
        from loki.runtime.supervisor import ProcessSupervisor

        # An explicitly configured endpoint beats the environment variable, so
        # put Ollama back on its default port first (the test env is hermetic).
        self.env.provider("ollama", endpoint="http://127.0.0.1:11434")
        with FakeOllama() as fake:
            os.environ["OLLAMA_HOST"] = fake.endpoint.replace("http://", "")
            try:
                hardware = detect_hardware()
                supervisor = ProcessSupervisor(self.env.paths)
                registry = build_registry(self.env.config, self.env.paths, hardware, supervisor)
                report = DiscoveryEngine(registry, hardware, self.env.config).run(deep=False)
                ollama = next(s for s in report.statuses if s.provider == "ollama")
                self.assertTrue(ollama.reachable)
                supervisor.shutdown()
            finally:
                os.environ.pop("OLLAMA_HOST", None)


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
