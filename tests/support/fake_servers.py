"""Fake inference servers that speak the *real* provider HTTP APIs.

These are used only by the automated tests: they implement Ollama's REST
endpoints and the OpenAI compatible endpoints faithfully enough to exercise the
production adapters (discovery, model metadata, loading, streaming, inference,
failure handling) without needing a GPU or a multi-gigabyte model.
"""

from __future__ import annotations

import json
import socket
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def ollama_model(
    name: str,
    *,
    size: int = 4_100_000_000,
    parameter_size: str = "7.6B",
    quantization: str = "Q4_K_M",
    family: str = "llama",
    context: int = 8192,
    capabilities: Optional[List[str]] = None,
) -> Dict[str, Any]:
    return {
        "name": name,
        "size": size,
        "parameter_size": parameter_size,
        "quantization": quantization,
        "family": family,
        "context": context,
        "capabilities": capabilities if capabilities is not None else ["completion", "tools"],
    }


class _BaseFakeServer:
    """Threaded HTTP server on an ephemeral port with request recording."""

    handler_class: Any = None

    def __init__(self, port: int = 0) -> None:
        self.requests: List[Tuple[str, str]] = []
        self.raw_requests: List[Tuple[str, str, Dict[str, str]]] = []
        self.lock = threading.Lock()
        self._httpd = ThreadingHTTPServer(("127.0.0.1", int(port)), self.handler_class)
        self._httpd.daemon_threads = True
        self._httpd.owner = self  # type: ignore[attr-defined]
        self.port = int(self._httpd.server_address[1])
        self._thread: Optional[threading.Thread] = None

    @property
    def endpoint(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def record(self, method: str, path: str, headers: Optional[Dict[str, str]] = None) -> None:
        with self.lock:
            self.requests.append((method, path))
            self.raw_requests.append((method, path, dict(headers or {})))

    def called(self, path: str) -> bool:
        with self.lock:
            return any(entry[1] == path for entry in self.requests)

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, *exc):
        self.stop()

    def start(self) -> "._BaseFakeServer":
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.02)
        return self

    def stop(self) -> None:
        if self._thread is None:
            # Never started: shutdown() would block forever waiting for a loop.
            try:
                self._httpd.server_close()
            except Exception:  # pragma: no cover
                pass
            return
        try:
            self._httpd.shutdown()
            self._httpd.server_close()
        except Exception:  # pragma: no cover
            pass
        self._thread.join(timeout=3)


class _JSONHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "FakeInference/1"

    # -- plumbing ------------------------------------------------------- #
    @property
    def owner(self) -> Any:
        return self.server.owner  # type: ignore[attr-defined]

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        return

    def _body(self) -> Dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except json.JSONDecodeError:  # pragma: no cover
            return {}

    def _send_json(self, payload: Any, status: int = 200) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
            pass

    def _send_ndjson(self, chunks: List[Dict[str, Any]]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Connection", "close")
        self.end_headers()
        for chunk in chunks:
            try:
                self.wfile.write((json.dumps(chunk) + "\n").encode("utf-8"))
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
                return
        self.close_connection = True

    def _send_sse(self, chunks: List[Dict[str, Any]]) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            for chunk in chunks:
                self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode("utf-8"))
                self.wfile.flush()
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):  # pragma: no cover
            pass
        self.close_connection = True


# --------------------------------------------------------------------------- #
# Ollama
# --------------------------------------------------------------------------- #
class FakeOllama(_BaseFakeServer):
    handler_class = type("OllamaHandler", (_JSONHandler,), {})

    def __init__(
        self,
        models: Optional[List[Dict[str, Any]]] = None,
        version: str = "0.5.7",
        port: int = 0,
    ) -> None:
        super().__init__(port=port)
        self.models: Dict[str, Dict[str, Any]] = {}
        self.loaded: Dict[str, Dict[str, Any]] = {}
        self.version = version
        self.fail_chat = False
        self.fail_show = False
        self.empty_chat = False
        self.chat_delay = 0.0
        self.fail_generate = False
        self.reply_text = "LOKI"
        default_models = [
            ollama_model("llama3.2:3b", size=2_000_000_000, parameter_size="3.2B", context=8192)
        ]
        for model in default_models if models is None else models:
            self.add_model(model)
        self._install()

    def add_model(self, spec: Dict[str, Any]) -> None:
        self.models[spec["name"]] = spec

    def unload_all(self) -> None:
        self.loaded.clear()

    def _install(self) -> None:
        owner = self

        class Handler(_JSONHandler):
            def do_GET(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                owner.record("GET", path, dict(self.headers))
                if path == "/api/version":
                    self._send_json({"version": owner.version})
                elif path == "/api/tags":
                    self._send_json(
                        {
                            "models": [
                                {
                                    "name": spec["name"],
                                    "model": spec["name"],
                                    "size": spec["size"],
                                    "digest": f"sha256:{abs(hash(spec['name'])) % 10**12}",
                                    "modified_at": "2025-01-01T00:00:00Z",
                                    "details": {
                                        "family": spec["family"],
                                        "parameter_size": spec["parameter_size"],
                                        "quantization_level": spec["quantization"],
                                        "format": "gguf",
                                    },
                                }
                                for spec in owner.models.values()
                            ]
                        }
                    )
                elif path == "/api/ps":
                    self._send_json(
                        {
                            "models": [
                                {
                                    "name": name,
                                    "size": owner.models.get(name, {}).get("size", 0) + 400_000_000,
                                    "size_vram": owner.models.get(name, {}).get("size", 0),
                                    "expires_at": "2026-01-01T00:00:00Z",
                                }
                                for name in owner.loaded
                            ]
                        }
                    )
                else:
                    self._send_json({"error": "not found"}, 404)

            def do_POST(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                payload = self._body()
                owner.record("POST", path, dict(self.headers))
                if path == "/api/show":
                    if owner.fail_show:
                        self._send_json({"error": "model not found"}, 404)
                        return
                    spec = owner.models.get(payload.get("model"))
                    if spec is None:
                        self._send_json({"error": "model not found"}, 404)
                        return
                    self._send_json(
                        {
                            "details": {
                                "family": spec["family"],
                                "parameter_size": spec["parameter_size"],
                                "quantization_level": spec["quantization"],
                                "format": "gguf",
                            },
                            "model_info": {
                                "general.architecture": spec["family"],
                                f"{spec['family']}.context_length": spec["context"],
                            },
                            "capabilities": spec["capabilities"],
                            "modelfile": f"FROM {spec['name']}",
                            "template": "{{ .Prompt }}",
                        }
                    )
                elif path == "/api/generate":
                    if owner.fail_generate:
                        self._send_json({"error": "failed to load model"}, 500)
                        return
                    model = payload.get("model")
                    keep_alive = payload.get("keep_alive", "5m")
                    if str(keep_alive) in {"0", 0}:
                        owner.loaded.pop(model, None)
                    elif model in owner.models:
                        owner.loaded[model] = {}
                    if payload.get("prompt"):
                        self._send_json({"model": model, "response": "ok", "done": True})
                    else:
                        self._send_json({"model": model, "done": True})
                elif path == "/api/chat":
                    if owner.chat_delay:
                        time.sleep(owner.chat_delay)
                    if owner.fail_chat:
                        self._send_json({"error": "model crashed"}, 500)
                        return
                    model = payload.get("model")
                    if model not in owner.models:
                        self._send_json({"error": f"model '{model}' not found"}, 404)
                        return
                    owner.loaded.setdefault(model, {})
                    text = "" if owner.empty_chat else owner.reply_text
                    messages = payload.get("messages") or []
                    prompt_chars = sum(len(str(m.get("content") or "")) for m in messages)
                    if payload.get("stream"):
                        chunks = [
                            {"model": model, "message": {"role": "assistant", "content": text[:1]}, "done": False},
                            {"model": model, "message": {"role": "assistant", "content": text[1:]}, "done": False},
                            {
                                "model": model,
                                "message": {"role": "assistant", "content": ""},
                                "done": True,
                                "done_reason": "stop",
                                "prompt_eval_count": max(1, prompt_chars // 4),
                                "eval_count": max(1, len(text) // 4),
                            },
                        ]
                        self._send_ndjson(chunks)
                        return
                    self._send_json(
                        {
                            "model": model,
                            "created_at": "2026-01-01T00:00:00Z",
                            "message": {"role": "assistant", "content": text},
                            "done": True,
                            "done_reason": "stop",
                            "prompt_eval_count": max(1, prompt_chars // 4),
                            "eval_count": max(1, len(text) // 4),
                            "total_duration": 1_000_000,
                            "load_duration": 500_000,
                        }
                    )
                elif path == "/api/embed":
                    inputs = payload.get("input") or []
                    if isinstance(inputs, str):
                        inputs = [inputs]
                    self._send_json(
                        {
                            "model": payload.get("model"),
                            "embeddings": [
                                [float(len(str(text)) % 7 + 1), 0.5, 0.25] for text in inputs
                            ],
                        }
                    )
                elif path == "/api/embeddings":
                    text = str(payload.get("prompt") or "")
                    self._send_json({"embedding": [float(len(text) % 7 + 1), 0.5, 0.25]})
                else:
                    self._send_json({"error": "not found"}, 404)

        self._httpd.RequestHandlerClass = Handler


def fake_ollama(models: Optional[List[Dict[str, Any]]] = None, **kwargs: Any) -> FakeOllama:
    return FakeOllama(models=models, **kwargs)


# --------------------------------------------------------------------------- #
# OpenAI compatible (LM Studio / LocalAI / vLLM / custom)
# --------------------------------------------------------------------------- #
class FakeOpenAI(_BaseFakeServer):
    handler_class = type("OpenAIHandler", (_JSONHandler,), {})

    def __init__(
        self,
        models: Optional[List[Dict[str, Any]]] = None,
        *,
        native_lmstudio: bool = False,
        reply_text: str = "LOKI",
        port: int = 0,
    ) -> None:
        super().__init__(port=port)
        self.models: Dict[str, Dict[str, Any]] = {}
        self.native_lmstudio = native_lmstudio
        self.loaded: set = set()
        self.reply_text = reply_text
        self.fail_chat = False
        self.require_api_key: Optional[str] = None
        for spec in models or [{"id": "local-model", "state": "loaded", "type": "llm"}]:
            self.models[spec["id"]] = spec
        if native_lmstudio:
            self._install_lmstudio()
        else:
            self._install_standard()

    def _install_standard(self) -> None:
        owner = self

        class Handler(_JSONHandler):
            def _authorized(self) -> bool:
                if not owner.require_api_key:
                    return True
                return self.headers.get("Authorization") == f"Bearer {owner.require_api_key}"

            def do_GET(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                owner.record("GET", path, dict(self.headers))
                if path == "/v1/models":
                    if not self._authorized():
                        self._send_json({"error": "unauthorized"}, 401)
                        return
                    self._send_json(
                        {
                            "object": "list",
                            "data": [
                                {
                                    "id": key,
                                    "object": "model",
                                    "owned_by": spec.get("owned_by", "local"),
                                    "size": spec.get("size"),
                                }
                                for key, spec in owner.models.items()
                            ],
                        }
                    )
                elif path in {"/health", "/v1/health"}:
                    self._send_json({"status": "ok"})
                elif path == "/props":
                    self._send_json({"model_path": "", "default_generation_settings": {"n_ctx": 4096}})
                elif path == "/v1/version":
                    self._send_json({"version": "fake-1.0"})
                else:
                    self._send_json({"error": "not found"}, 404)

            def do_POST(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                payload = self._body()
                owner.record("POST", path, dict(self.headers))
                if not self._authorized():
                    self._send_json({"error": "unauthorized"}, 401)
                    return
                if path == "/v1/chat/completions":
                    if owner.fail_chat:
                        self._send_json({"error": "inference failed"}, 500)
                        return
                    model = payload.get("model")
                    if payload.get("stream"):
                        self._send_sse(
                            [
                                {
                                    "id": "chatcmpl-1",
                                    "choices": [{"delta": {"content": owner.reply_text[:2]}, "index": 0}],
                                    "model": model,
                                },
                                {
                                    "id": "chatcmpl-1",
                                    "choices": [
                                        {"delta": {"content": owner.reply_text[2:]}, "index": 0},
                                    ],
                                    "model": model,
                                },
                                {
                                    "id": "chatcmpl-1",
                                    "choices": [{"delta": {}, "finish_reason": "stop", "index": 0}],
                                    "model": model,
                                },
                            ]
                        )
                        return
                    self._send_json(
                        {
                            "id": "chatcmpl-1",
                            "object": "chat.completion",
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": owner.reply_text},
                                    "finish_reason": "stop",
                                }
                            ],
                            "usage": {"prompt_tokens": 12, "completion_tokens": 2, "total_tokens": 14},
                        }
                    )
                elif path == "/v1/embeddings":
                    inputs = payload.get("input") or []
                    if isinstance(inputs, str):
                        inputs = [inputs]
                    self._send_json(
                        {
                            "object": "list",
                            "data": [
                                {"index": i, "embedding": [float(len(str(t)) % 5 + 1), 0.4]}
                                for i, t in enumerate(inputs)
                            ],
                        }
                    )
                else:
                    self._send_json({"error": "not found"}, 404)

        self._httpd.RequestHandlerClass = Handler

    def _install_lmstudio(self) -> None:
        owner = self
        base = self._httpd.RequestHandlerClass

        class Handler(_JSONHandler):
            def do_GET(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                owner.record("GET", path, dict(self.headers))
                if path == "/api/v0/models":
                    self._send_json(
                        {
                            "data": [
                                {
                                    "id": key,
                                    "object": "model",
                                    "type": spec.get("type", "llm"),
                                    "publisher": spec.get("publisher", "lmstudio-community"),
                                    "arch": spec.get("arch", "llama"),
                                    "compatibility_type": spec.get("compatibility_type", "gguf"),
                                    "quantization": spec.get("quantization", "Q4_K_M"),
                                    "state": "loaded" if key in owner.loaded else "not-loaded",
                                    "max_context_length": spec.get("max_context_length", 8192),
                                    "size_bytes": spec.get("size", 4_000_000_000),
                                }
                                for key, spec in owner.models.items()
                            ]
                        }
                    )
                elif path == "/v1/models":
                    self._send_json(
                        {"object": "list", "data": [{"id": key, "object": "model"} for key in owner.models]}
                    )
                else:
                    self._send_json({"error": "not found"}, 404)

            def do_POST(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                payload = self._body()
                owner.record("POST", path, dict(self.headers))
                if path in {"/v1/chat/completions", "/api/v0/chat/completions"}:
                    model = payload.get("model")
                    owner.loaded.add(model)
                    if payload.get("stream"):
                        self._send_sse(
                            [{"choices": [{"delta": {"content": owner.reply_text}, "index": 0}]}]
                        )
                        return
                    self._send_json(
                        {
                            "model": model,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": owner.reply_text},
                                    "finish_reason": "stop",
                                }
                            ],
                        }
                    )
                else:
                    self._send_json({"error": "not found"}, 404)

        self._httpd.RequestHandlerClass = Handler


# --------------------------------------------------------------------------- #
# llama.cpp server
# --------------------------------------------------------------------------- #
class FakeLlamaServer(_BaseFakeServer):
    """Mimics ``llama-server`` started with ``--model <path>``."""

    handler_class = type("LlamaHandler", (_JSONHandler,), {})

    def __init__(self, model_path: str = "/tmp/model.gguf", port: int = 0) -> None:
        super().__init__(port=port)
        self.model_path = model_path
        self.reply_text = "LOKI"
        self._install()

    def _install(self) -> None:
        owner = self

        class Handler(_JSONHandler):
            def do_GET(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                owner.record("GET", path, dict(self.headers))
                if path == "/health":
                    self._send_json({"status": "ok"})
                elif path == "/v1/models":
                    self._send_json(
                        {
                            "object": "list",
                            "data": [{"id": owner.model_path, "object": "model"}],
                        }
                    )
                elif path == "/props":
                    self._send_json(
                        {
                            "model_path": owner.model_path,
                            "default_generation_settings": {"n_ctx": 8192},
                        }
                    )
                else:
                    self._send_json({"error": "not found"}, 404)

            def do_POST(self) -> None:  # noqa: N802
                path = urllib.parse.urlparse(self.path).path
                payload = self._body()
                owner.record("POST", path, dict(self.headers))
                if path == "/v1/chat/completions":
                    self._send_json(
                        {
                            "model": owner.model_path,
                            "choices": [
                                {
                                    "index": 0,
                                    "message": {"role": "assistant", "content": owner.reply_text},
                                    "finish_reason": "stop",
                                }
                            ],
                        }
                    )
                else:
                    self._send_json({"error": "not found"}, 404)

        self._httpd.RequestHandlerClass = Handler


__all__ = [
    "FakeOllama",
    "FakeOpenAI",
    "FakeLlamaServer",
    "fake_ollama",
    "ollama_model",
    "free_port",
]
