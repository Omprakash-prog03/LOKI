#!/usr/bin/env python3
"""Stand-in for `ollama serve` used by the supervisor tests.

Reads OLLAMA_HOST (as the real Ollama service does) and serves the fake Ollama
REST API until it is terminated.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.support.fake_servers import FakeOllama, ollama_model  # noqa: E402


def main() -> int:
    host = os.environ.get("OLLAMA_HOST", "127.0.0.1:11434")
    port = int(host.rsplit(":", 1)[1]) if ":" in host else 11434
    server = FakeOllama(
        port=port,
        models=[
            ollama_model("llama3.2:3b", size=2_000_000_000, parameter_size="3.2B"),
            ollama_model("qwen2.5:7b", size=4_700_000_000, parameter_size="7.6B"),
        ],
    )
    server.start()
    print(f"fake ollama listening on {port}", flush=True)
    try:
        while True:
            time.sleep(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        server.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
