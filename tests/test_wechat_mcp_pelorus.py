#!/usr/bin/env python3
"""Unit and loopback HTTP tests for opt-in Pelorus write tools in bin/wechat_mcp.py."""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wechat_mcp  # noqa: E402


class _FakePelorusClient:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict | None]] = []

    def request(self, method: str, path: str, payload: dict | None = None):
        self.calls.append((method, path, payload))
        return {"ok": True, "method": method, "path": path, "payload": payload}


class _MockPelorusHandler(BaseHTTPRequestHandler):
    expected_auth = "Basic " + base64.b64encode(b"abc:secret-pw").decode("ascii")

    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return

    def _check_auth(self) -> bool:
        if self.headers.get("Authorization") != self.expected_auth:
            self.send_response(401)
            self.end_headers()
            self.wfile.write(b'{"error":"unauthorized"}')
            return False
        return True

    def _send_json(self, status: int, body: dict) -> None:
        raw = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        if not self._check_auth():
            return
        if self.path == "/api/pelorus/desktop":
            self._send_json(200, {"windows": [{"id": 7, "app_id": "wechat", "title": "WeChat"}]})
        elif self.path == "/api/pelorus/window/7/tree":
            self._send_json(200, {"window": 7, "nodes": [{"ref": "e1", "name": "filehelper"}]})
        else:
            self._send_json(404, {"error": "not_found"})

    def do_POST(self) -> None:
        if not self._check_auth():
            return
        length = int(self.headers.get("Content-Length", "0"))
        payload = json.loads(self.rfile.read(length).decode("utf-8"))
        if self.path == "/api/pelorus/tool":
            self._send_json(200, {"failed": False, "received": payload})
        else:
            self._send_json(404, {"error": "not_found"})


class WeChatMCPPelorusTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_disabled_by_default(self) -> None:
        srv = wechat_mcp.WeChatMCPServer(vault_dir=self.vault)
        names = {t["name"] for t in srv.list_tools()}
        self.assertNotIn("pelorus_list_windows", names)
        self.assertNotIn("pelorus_get_window_tree", names)
        self.assertNotIn("pelorus_call_tool", names)
        with self.assertRaises(KeyError):
            srv.call_tool("pelorus_list_windows", {})

    def test_enabled_and_send_guard(self) -> None:
        fake = _FakePelorusClient()
        srv = wechat_mcp.WeChatMCPServer(
            vault_dir=self.vault,
            enable_pelorus_write=True,
            pelorus_client=fake,  # type: ignore[arg-type]
        )
        names = {t["name"] for t in srv.list_tools()}
        self.assertTrue({"pelorus_list_windows", "pelorus_get_window_tree", "pelorus_call_tool"} <= names)

        # Pressing Return / KP_Enter without confirm_send=true must be blocked
        for key in ("Return", "ctrl+Enter", "KP_Enter"):
            with self.assertRaises(PermissionError):
                srv.call_tool("pelorus_call_tool", {"name": "key", "arguments": {"keys": key}})
        self.assertEqual(fake.calls, [])

        # Typing a draft works without confirm_send
        srv.call_tool("pelorus_call_tool", {"name": "type", "arguments": {"text": "draft"}})
        self.assertEqual(len(fake.calls), 1)
        self.assertEqual(fake.calls[0][0], "POST")

        # Pressing Return with confirm_send=true is allowed
        srv.call_tool(
            "pelorus_call_tool",
            {"name": "key", "arguments": {"keys": "Return"}, "confirm_send": True},
        )
        self.assertEqual(len(fake.calls), 2)

    def test_loopback_http_auth_and_jsonrpc(self) -> None:
        httpd = HTTPServer(("127.0.0.1", 0), _MockPelorusHandler)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            base = f"http://127.0.0.1:{port}"
            # Wrong password must raise RuntimeError with HTTP 401
            bad_client = wechat_mcp.PelorusClient(base, username="abc", password="wrong")
            with self.assertRaises(RuntimeError) as ctx:
                bad_client.request("GET", "desktop")
            self.assertIn("401", str(ctx.exception))

            # Valid credentials work end-to-end via JSON-RPC handle_request
            good_client = wechat_mcp.PelorusClient(base, username="abc", password="secret-pw")
            srv = wechat_mcp.WeChatMCPServer(
                vault_dir=self.vault,
                enable_pelorus_write=True,
                pelorus_client=good_client,
            )
            r_win = srv.handle_request(
                {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "pelorus_list_windows"}}
            )
            self.assertFalse(r_win["result"]["isError"])
            self.assertIn("WeChat", r_win["result"]["content"][0]["text"])

            r_tree = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "pelorus_get_window_tree", "arguments": {"window_id": 7}},
                }
            )
            self.assertFalse(r_tree["result"]["isError"])
            self.assertIn("filehelper", r_tree["result"]["content"][0]["text"])

            # JSON-RPC call blocked by confirm_send guard returns isError=True (not crash)
            r_block = srv.handle_request(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "pelorus_call_tool",
                        "arguments": {"name": "key", "arguments": {"keys": "Return"}},
                    },
                }
            )
            self.assertTrue(r_block["result"]["isError"])
            self.assertIn("confirm_send=true", r_block["result"]["content"][0]["text"])
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
