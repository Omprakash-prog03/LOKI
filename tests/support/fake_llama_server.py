#!/usr/bin/env python3
"""Stand-in for `llama-server` used by the llama.cpp runtime tests."""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.support.fake_servers import FakeLlamaServer  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--model", default="/tmp/model.gguf")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--ctx-size", default="4096")
    parser.add_argument("--n-gpu-layers", default="0")
    args, _unknown = parser.parse_known_args()
    server = FakeLlamaServer(model_path=args.model, port=args.port)
    server.start()
    print(f"fake llama-server listening on {args.port} for {args.model}", flush=True)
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
