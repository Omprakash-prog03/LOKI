"""Isolated LOKI environment for the automated tests."""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any, Dict, Optional

from loki.config import Config, reset_config_singleton
from loki.hardware.detect import clear_hardware_cache
from loki.logging_setup import reset_logging
from loki.paths import loki_paths

REPO_ROOT = Path(__file__).resolve().parents[2]
SUPPORT_DIR = Path(__file__).resolve().parent
ALL_PROVIDERS = (
    "ollama",
    "lmstudio",
    "llamacpp",
    "localai",
    "koboldcpp",
    "jan",
    "openai",
    "groq",
    "together",
    "openrouter",
)
_ORIGINAL_HOME = os.environ.get("HOME"), os.environ.get("USERPROFILE")


class LokiTestEnv:
    """A throw-away LOKI home plus configuration helpers."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root or tempfile.mkdtemp(prefix="loki-test-"))
        os.environ["LOKI_HOME"] = str(self.root)
        os.environ.setdefault("LOKI_LOG_LEVEL", "WARNING")
        # Isolate home-directory scans (~/.ollama, ~/.lmstudio, ~/models …)
        fake_home = self.root / "home"
        fake_home.mkdir(parents=True, exist_ok=True)
        os.environ["HOME"] = str(fake_home)
        os.environ["USERPROFILE"] = str(fake_home)
        reset_config_singleton()
        reset_logging()
        clear_hardware_cache()
        self.paths = loki_paths(self.root)
        self.config = Config(self.paths)
        # Hermetic default: no test may accidentally reach a real AI runtime
        # that happens to be running on this machine.  Tests that need a
        # provider point it at a FakeOllama/FakeOpenAI endpoint explicitly.
        for provider_id in ALL_PROVIDERS:
            self.config.set_provider_settings(
                provider_id,
                {
                    "endpoint": "http://127.0.0.1:9",
                    "binary": str(self.root / "no-such-binary"),
                },
            )

    # ------------------------------------------------------------------ #
    def provider(self, provider_id: str, **values: Any) -> None:
        self.config.set_provider_settings(provider_id, values)

    def disable_provider(self, provider_id: str) -> None:
        self.provider(provider_id, enabled=False)

    def only(self, *keep: str) -> None:
        """Disable every built-in provider except the ones named."""
        for provider_id in ALL_PROVIDERS:
            self.provider(provider_id, enabled=provider_id in keep)

    def app(self, **kwargs: Any):
        from loki.core.app import LokiApplication

        enable_interface = bool(kwargs.pop("enable_interface", False))
        app = LokiApplication(paths=self.paths, config=self.config, **kwargs)
        app.enable_interface = enable_interface
        return app

    def shutdown(self) -> None:
        os.environ.pop("LOKI_HOME", None)
        for key, value in zip(("HOME", "USERPROFILE"), _ORIGINAL_HOME):
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        reset_config_singleton()
        reset_logging()
        clear_hardware_cache()
        shutil.rmtree(self.root, ignore_errors=True)

    # ------------------------------------------------------------------ #
    @staticmethod
    def fake_binary(name: str, script: str) -> str:
        """Create an executable wrapper that runs one of the fake servers.

        This is how the tests exercise ``start_runtime`` without installing
        Ollama or llama.cpp: the adapter discovers a real executable on disk,
        spawns it, and waits for its real HTTP API.
        """
        directory = Path(tempfile.mkdtemp(prefix=f"loki-bin-{name}-"))
        # The extra argument keeps the wrapper's command line recognisable by
        # ProcessSupervisor's PID-reuse guard (it matches the executable name).
        if sys.platform.startswith("win"):  # pragma: no cover - windows only
            path = directory / f"{name}.cmd"
            content = (
                f'@echo off\r\n"{sys.executable}" "{script}" --loki-service {name} %*\r\n'
            )
        else:
            path = directory / name
            content = (
                "#!/bin/sh\n"
                f'exec "{sys.executable}" "{script}" --loki-service {name} "$@"\n'
            )
        path.write_text(content, encoding="utf-8")
        path.chmod(0o755)
        return str(path)


def make_gguf(directory: Path, name: str, size_bytes: int = 3 * 1024 * 1024) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    with open(path, "wb") as handle:
        handle.write(b"GGUF" + b"\x00" * (size_bytes - 4))
    return path


__all__ = ["LokiTestEnv", "make_gguf", "REPO_ROOT", "SUPPORT_DIR"]
