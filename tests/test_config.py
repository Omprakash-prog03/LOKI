"""Unit tests for configuration, paths and model metadata helpers."""

from __future__ import annotations

import json
import unittest

from loki import modelmeta
from loki.config import Config, DEFAULTS
from loki.paths import LokiPaths, loki_paths
from loki.utils import human_bytes, is_loopback, parse_endpoint, parse_size

from .support.env import LokiTestEnv


class PathsAndConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.env = LokiTestEnv()

    def tearDown(self) -> None:
        self.env.shutdown()

    def test_paths_created(self) -> None:
        for directory in self.env.paths.all_dirs():
            self.assertTrue(directory.exists(), f"{directory} should exist")
        self.assertEqual(self.env.paths.config_file.name, "loki.json")
        self.assertEqual(self.env.paths.database_file.name, "loki.db")

    def test_defaults_are_persisted(self) -> None:
        config = self.env.config
        self.assertEqual(config.operating_profile, "balanced")
        self.assertFalse(config.cloud_enabled)
        saved = json.loads(self.env.paths.config_file.read_text())
        self.assertEqual(saved["schema_version"], DEFAULTS["schema_version"])
        # The table of defaults is the contract (the test environment overrides
        # endpoints to stay off any real runtime on the host).
        self.assertEqual(DEFAULTS["providers"]["ollama"]["endpoint"], "http://127.0.0.1:11434")
        self.assertIn("ollama", saved["providers"])
        self.assertEqual(set(saved["providers"]), set(DEFAULTS["providers"]))

    def test_unknown_keys_survive_reload(self) -> None:
        self.env.config.set("future_feature", {"enabled": True})
        reloaded = Config(self.env.paths)
        self.assertEqual(reloaded.get("future_feature.enabled"), True)

    def test_migration_from_v1(self) -> None:
        raw = {
            "schema_version": 1,
            "operating_profile": "performance",
            "preferred": {"provider": "ollama", "model": "llama3.2:3b"},
            "custom_key": "keep-me",
        }
        self.env.paths.config_file.write_text(json.dumps(raw))
        migrated = Config(self.env.paths)
        self.assertEqual(migrated.get("schema_version"), DEFAULTS["schema_version"])
        self.assertEqual(migrated.operating_profile, "performance")
        self.assertEqual(migrated.get("custom_key"), "keep-me")
        # v2 introduced the provider block
        self.assertIn("providers", migrated.snapshot())
        self.assertIn("lmstudio", migrated.snapshot()["providers"])

    def test_profile_validation(self) -> None:
        self.assertEqual(self.env.config.set_operating_profile("performance"), "performance")
        with self.assertRaises(Exception):
            self.env.config.set_operating_profile("turbo")

    def test_cloud_consent_round_trip(self) -> None:
        self.assertFalse(self.env.config.cloud_enabled)
        self.env.config.grant_cloud_consent()
        self.assertTrue(self.env.config.cloud_enabled)
        self.assertIsNotNone(self.env.config.get("cloud.consented_at"))
        self.env.config.revoke_cloud_consent()
        self.assertFalse(self.env.config.cloud_enabled)

    def test_provider_settings_merge_defaults(self) -> None:
        self.env.provider("ollama", endpoint="http://127.0.0.1:12345")
        settings = self.env.config.provider_settings("ollama")
        self.assertEqual(settings["endpoint"], "http://127.0.0.1:12345")
        self.assertTrue(settings["enabled"])  # default preserved

    def test_custom_endpoints(self) -> None:
        entry = self.env.config.add_custom_endpoint(
            {"id": "custom-a", "label": "A", "endpoint": "127.0.0.1:9999"}
        )
        self.assertEqual(entry["endpoint"], "http://127.0.0.1:9999")
        self.assertEqual(len(self.env.config.custom_endpoints()), 1)
        self.assertTrue(self.env.config.remove_custom_endpoint("custom-a"))
        self.assertEqual(self.env.config.custom_endpoints(), [])

    def test_helpers(self) -> None:
        self.assertEqual(parse_endpoint("http://127.0.0.1:11434"), ("127.0.0.1", 11434))
        self.assertTrue(is_loopback("http://localhost:1234"))
        self.assertFalse(is_loopback("https://api.example.com"))
        self.assertEqual(parse_size("4 GB"), 4 * 1024**3)
        self.assertEqual(human_bytes(1024**3), "1.0 GB")


class ModelMetaTests(unittest.TestCase):
    def test_parameter_parsing(self) -> None:
        self.assertEqual(modelmeta.parse_parameter_size("qwen2.5:7b-instruct")[1], 7.0)
        self.assertEqual(modelmeta.parse_parameter_size("llama-3.2-3B-Q4_K_M.gguf")[1], 3.0)
        label, count = modelmeta.parse_parameter_size("mixtral-8x7b")
        self.assertEqual(label, "8x7B")
        self.assertEqual(count, 56.0)
        label, count = modelmeta.parse_parameter_size("all-minilm-l6-v2")
        self.assertIsNone(count)

    def test_quantization(self) -> None:
        self.assertEqual(modelmeta.parse_quantization("model.Q4_K_M.gguf"), "Q4_K_M")
        self.assertEqual(modelmeta.canonical_quant("q8_0"), "Q8_0")
        self.assertGreater(modelmeta.quant_bits("F16"), modelmeta.quant_bits("Q4_K_M"))

    def test_memory_estimate(self) -> None:
        small = modelmeta.estimate_memory_requirement(3.0, "Q4_K_M", 8192)
        large = modelmeta.estimate_memory_requirement(13.0, "Q4_K_M", 8192)
        self.assertGreater(large, small)
        weights_only = modelmeta.estimate_memory_requirement(0.0, None, None, size_bytes=1_000_000_000)
        self.assertGreaterEqual(weights_only, 1_000_000_000)

    def test_family_and_capabilities(self) -> None:
        self.assertEqual(modelmeta.detect_family("qwen2.5-coder"), "qwen")
        hints = modelmeta.capability_hints("llava-vision")
        self.assertTrue(hints["vision"])
        embed = modelmeta.capability_hints("nomic-embed-text")
        self.assertTrue(embed["embeddings"])
        self.assertFalse(embed["tools"])


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
