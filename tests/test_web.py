"""HTTP + WebSocket interface tests against a real running server."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import threading
import time
import unittest
import urllib.error
import urllib.request

from .support.env import LokiTestEnv
from .support.fake_servers import FakeOllama, ollama_model

MODELS = [
    ollama_model("llama3.2:1b", size=1_300_000_000, parameter_size="1.2B"),
]


def http(method: str, url: str, payload=None, timeout: float = 20.0):
    data = json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(
        url, data=data, method=method, headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
            return response.status, body, dict(response.headers)
    except urllib.error.HTTPError as exc:  # pragma: no cover - error paths asserted
        return exc.code, exc.read(), dict(exc.headers)


class WebSocketClient:
    """Tiny RFC6455 client: enough for text frames plus ping/close."""

    def __init__(self, host: str, port: int, path: str = "/ws") -> None:
        self.sock = socket.create_connection((host, port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        self.sock.sendall(handshake.encode())
        response = b""
        while b"\r\n\r\n" not in response:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise AssertionError(f"handshake failed: {response!r}")
            response += chunk
        self.head, _, rest = response.partition(b"\r\n\r\n")
        assert b"101" in self.head.split(b"\r\n")[0], self.head
        self._buffer = rest

    def send_text(self, text: str) -> None:
        payload = text.encode()
        header = bytearray([0x81])
        length = len(payload)
        mask = os.urandom(4)
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack(">H", length))
        else:  # pragma: no cover
            header.append(0x80 | 127)
            header.extend(struct.pack(">Q", length))
        header.extend(mask)
        masked = bytes(byte ^ mask[index % 4] for index, byte in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def _read(self, count: int) -> bytes:
        while len(self._buffer) < count:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise AssertionError("socket closed")
            self._buffer += chunk
        data, self._buffer = self._buffer[:count], self._buffer[count:]
        return data

    def receive_json(self, timeout: float = 10.0) -> dict:
        self.sock.settimeout(timeout)
        first, second = self._read(2)
        opcode = first & 0x0F
        length = second & 0x7F
        if length == 126:
            length = struct.unpack(">H", self._read(2))[0]
        elif length == 127:  # pragma: no cover
            length = struct.unpack(">Q", self._read(8))[0]
        payload = self._read(length)
        if opcode == 0x8:  # close
            return {"type": "__close__"}
        return json.loads(payload.decode())

    def receive_until(self, wanted: str, limit: int = 12, timeout: float = 15.0) -> dict:
        deadline = time.monotonic() + timeout
        for _ in range(limit):
            if time.monotonic() > deadline:  # pragma: no cover
                break
            message = self.receive_json()
            if message.get("type") == wanted:
                return message
        raise AssertionError(f"did not receive {wanted}")

    def close(self) -> None:
        try:
            self.sock.sendall(b"\x88\x80" + os.urandom(4))
        except OSError:  # pragma: no cover
            pass
        self.sock.close()


class WebInterfaceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.env = LokiTestEnv()
        cls.env.only("ollama")
        cls.fake = FakeOllama(models=MODELS)
        cls.fake.start()
        cls.env.provider(
            "ollama", endpoint=cls.fake.endpoint, binary="/nonexistent/ollama", load_timeout=15
        )
        cls.app = cls.env.app(port=0, enable_interface=True)
        cls.app.open_browser = False
        cls.result = cls.app.initialize(first_run=True)
        assert cls.app.server is not None, "server should be running"
        cls.base = f"http://127.0.0.1:{cls.app.server.port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.app.shutdown()
        cls.fake.stop()
        cls.env.shutdown()

    # ------------------------------------------------------------------ #
    def test_boot_and_health(self) -> None:
        status, body, headers = http("GET", f"{self.base}/api/health")
        self.assertEqual(status, 200)
        self.assertIn("application/json", headers.get("Content-Type", ""))
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["version"].split()[0][0].isdigit(), True)

    def test_status_and_models(self) -> None:
        status, body, _ = http("GET", f"{self.base}/api/status")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["system_status"], "OPERATIONAL")
        self.assertEqual(payload["runtime"]["active"]["model"], "llama3.2:1b")

        status, body, _ = http("GET", f"{self.base}/api/models")
        self.assertEqual(status, 200)
        models = json.loads(body)
        self.assertTrue(models["models"])
        self.assertEqual(models["models"][0]["provider"], "ollama")

    def test_providers_and_hardware(self) -> None:
        status, body, _ = http("GET", f"{self.base}/api/providers")
        self.assertEqual(status, 200)
        providers = json.loads(body)["providers"]
        ollama = next(item for item in providers if item["provider"] == "ollama")
        self.assertTrue(ollama["reachable"])
        self.assertEqual(ollama["models"][0]["id"], "llama3.2:1b")

        status, body, _ = http("GET", f"{self.base}/api/hardware")
        self.assertEqual(status, 200)
        hardware = json.loads(body)["hardware"]
        self.assertIn("cpu", hardware)
        self.assertIn("memory", hardware)

    def test_chat_round_trip(self) -> None:
        status, body, _ = http("POST", f"{self.base}/api/chat", {"message": "hello"})
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["reply"], "LOKI")
        self.assertTrue(payload["conversation_id"])
        self.assertFalse(payload["degraded"])

    def test_chat_validation(self) -> None:
        status, body, _ = http("POST", f"{self.base}/api/chat", {"message": "   "})
        self.assertEqual(status, 400)
        self.assertIn("error", json.loads(body))

    def test_chat_stream_sse(self) -> None:
        request = urllib.request.Request(f"{self.base}/api/chat/stream?message=stream")
        events = []
        with urllib.request.urlopen(request, timeout=30) as response:
            self.assertIn("text/event-stream", response.headers.get("Content-Type", ""))
            for raw in response:
                line = raw.decode().strip()
                if not line.startswith("data: "):
                    continue
                data = line[6:]
                if data == "[DONE]":
                    break
                events.append(json.loads(data))
        types = [event["type"] for event in events]
        self.assertIn("delta", types)
        self.assertEqual(types[-1], "done")

    def test_diagnostics_endpoint(self) -> None:
        status, body, _ = http("GET", f"{self.base}/api/diagnostics")
        self.assertEqual(status, 200)
        report = json.loads(body)["report"]
        self.assertIn(report["system_status"], {"OPERATIONAL", "DEGRADED"})
        status, body, _ = http("POST", f"{self.base}/api/diagnostics/run", {})
        self.assertEqual(status, 200)

    def test_settings_update_and_profile(self) -> None:
        status, body, _ = http("POST", f"{self.base}/api/settings", {"operating_profile": "lightweight"})
        self.assertEqual(status, 200)
        self.assertEqual(self.env.config.operating_profile, "lightweight")
        status, body, _ = http("GET", f"{self.base}/api/settings")
        self.assertEqual(json.loads(body)["config"]["operating_profile"], "lightweight")
        http("POST", f"{self.base}/api/settings", {"operating_profile": "balanced"})

    def test_provider_enable_toggle(self) -> None:
        # Every provider is listed, including the disabled ones (so the UI can
        # offer a switch for them).
        status, body, _ = http("GET", f"{self.base}/api/providers")
        self.assertEqual(status, 200)
        providers = {p["provider"]: p for p in json.loads(body)["providers"]}
        self.assertTrue(providers["jan"]["metadata"].get("disabled"))
        self.assertFalse(providers["ollama"]["metadata"].get("disabled"))

        # Disabling a live provider flips it to the disabled state…
        status, body, _ = http("POST", f"{self.base}/api/providers/ollama/enable", {"enabled": False})
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["ok"])
        self.assertFalse(payload["enabled"])
        self.assertTrue(payload["provider"]["metadata"]["disabled"])
        self.assertFalse(self.env.config.provider_settings("ollama")["enabled"])

        # …and enabling it probes again and clears the marker.
        status, body, _ = http("POST", f"{self.base}/api/providers/ollama/enable", {"enabled": True})
        self.assertEqual(status, 200)
        self.assertFalse(json.loads(body)["provider"]["metadata"].get("disabled"))

    def test_cloud_provider_cannot_be_enabled_without_consent(self) -> None:
        status, body, _ = http("POST", f"{self.base}/api/providers/openai/enable", {"enabled": True})
        self.assertEqual(status, 409)  # CapabilityNotSupported → conflict
        payload = json.loads(body)
        message = (payload.get("error") or payload.get("message") or "").lower()
        self.assertIn("permission", message)
        self.assertIn("cloud", message)
        self.assertFalse(self.env.config.provider_settings("openai")["enabled"])

    def test_unknown_provider_enable_is_rejected(self) -> None:
        status, body, _ = http("POST", f"{self.base}/api/providers/nope/enable", {"enabled": True})
        self.assertEqual(status, 400)
        payload = json.loads(body)
        self.assertIn("unknown provider", str(payload).lower())

    def test_cloud_consent_endpoint(self) -> None:
        status, body, _ = http("POST", f"{self.base}/api/cloud/consent", {"allowed": True})
        self.assertEqual(status, 200)
        self.assertTrue(self.env.config.cloud_enabled)
        http("POST", f"{self.base}/api/cloud/consent", {"allowed": False})
        self.assertFalse(self.env.config.cloud_enabled)

    def test_memory_and_conversations(self) -> None:
        status, body, _ = http("GET", f"{self.base}/api/memory")
        self.assertEqual(status, 200)
        self.assertIn("items", json.loads(body))
        status, body, _ = http("POST", f"{self.base}/api/conversations", {"title": "API test"})
        self.assertEqual(status, 200)
        conversation = json.loads(body)["conversation"]
        status, body, _ = http("GET", f"{self.base}/api/conversations")
        self.assertTrue(any(c["id"] == conversation["id"] for c in json.loads(body)["conversations"]))

    def test_audit_and_tools(self) -> None:
        status, body, _ = http("GET", f"{self.base}/api/tools")
        self.assertEqual(status, 200)
        names = [tool["name"] for tool in json.loads(body)["tools"]]
        self.assertIn("time.now", names)
        status, body, _ = http("POST", f"{self.base}/api/tools/time.now", {})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])

        status, body, _ = http("GET", f"{self.base}/api/audit")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["entries"])
        self.assertTrue(payload["chain"]["ok"])
        actions = [entry["action"] for entry in payload["entries"]]
        self.assertIn("tool.execute", actions)

    def test_unknown_api_returns_json_404(self) -> None:
        status, body, headers = http("GET", f"{self.base}/api/does-not-exist")
        self.assertEqual(status, 404)
        self.assertIn("error", json.loads(body))

    def test_static_interface_is_served(self) -> None:
        status, body, headers = http("GET", f"{self.base}/")
        self.assertEqual(status, 200)
        self.assertIn("text/html", headers.get("Content-Type", ""))
        self.assertIn(b"LOKI", body)
        status, body, headers = http("GET", f"{self.base}/app.js")
        self.assertEqual(status, 200)
        self.assertIn(b"function", body)
        status, body, headers = http("GET", f"{self.base}/styles.css")
        self.assertEqual(status, 200)
        # SPA fallback for client-side routes.
        status, body, headers = http("GET", f"{self.base}/settings")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", body.lower())

    def test_path_traversal_is_blocked(self) -> None:
        status, body, _ = http("GET", f"{self.base}/../loki/config.py")
        self.assertIn(status, {400, 403, 404})

    def test_security_headers(self) -> None:
        _status, _body, headers = http("GET", f"{self.base}/")
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("frame-ancestors", headers.get("Content-Security-Policy", ""))

    def test_websocket_chat(self) -> None:
        client = WebSocketClient("127.0.0.1", self.app.server.port)
        try:
            hello = client.receive_json()
            self.assertEqual(hello["type"], "welcome")
            self.assertIn("status", hello)
            client.send_text(json.dumps({"type": "chat", "message": "over the socket"}))
            started = client.receive_until("chat.started")
            self.assertTrue(started["conversation_id"])
            reply = client.receive_until("chat.reply")
            self.assertEqual(reply["reply"], "LOKI")
            client.send_text(json.dumps({"type": "ping"}))
            pong = client.receive_until("pong")
            self.assertEqual(pong["type"], "pong")
        finally:
            client.close()

    def test_websocket_rejects_bad_messages(self) -> None:
        client = WebSocketClient("127.0.0.1", self.app.server.port)
        try:
            client.receive_json()
            client.send_text(json.dumps({"type": "nonsense"}))
            error = client.receive_until("error")
            self.assertIn("unsupported", error["error"])
        finally:
            client.close()


class EarlyBootTests(unittest.TestCase):
    """The progress screen must be served before initialization finishes."""

    def setUp(self) -> None:
        self.env = LokiTestEnv()
        self.env.only("ollama")
        self.app = self.env.app(port=0)
        self.app.enable_interface = True

    def tearDown(self) -> None:
        self.app.shutdown()
        self.env.shutdown()

    def test_early_interface_serves_boot_status(self) -> None:
        self.assertTrue(self.app.start_early_interface())
        base = f"http://127.0.0.1:{self.app.server.port}"
        # Health is honest while booting: either ready (200) or still starting (503).
        status, body, _ = http("GET", f"{base}/api/health")
        self.assertIn(status, {200, 503})
        self.assertIn("ok", json.loads(body))
        status, body, _ = http("GET", f"{base}/api/boot")
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertIn("phase", payload)
        self.assertFalse(payload["ready"])
        status, body, headers = http("GET", f"{base}/")
        self.assertIn(b"LOKI", body)

    def test_upgrade_to_full_api_keeps_the_same_port(self) -> None:
        self.assertTrue(self.app.start_early_interface())
        port = self.app.server.port
        self.app.initialize(first_run=True)
        self.assertEqual(self.app.server.port, port)
        status, body, _ = http("GET", f"{port and f'http://127.0.0.1:{port}'}/api/status")
        self.assertEqual(status, 200)
        self.assertIn("runtime", json.loads(body))


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
