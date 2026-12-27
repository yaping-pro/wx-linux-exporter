"""Tests for Bearer-authenticated status, storage, and extras endpoints (stdlib unittest)."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wechat_export_api  # noqa: E402


def _make_vault(tmp_path: Path) -> Path:
    vault = tmp_path / "vault"
    msg_db = vault / "decrypted" / "current" / "message" / "message_0.db"
    msg_db.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(msg_db))
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
    con.execute("INSERT INTO t (body) VALUES ('ok')")
    con.commit()
    con.close()
    return vault / "decrypted" / "current"


def _get(url: str, token: str | None = None) -> tuple[int, dict]:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    req = urllib.request.Request(url, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


class ApiStatusStorageExtrasTests(unittest.TestCase):
    def test_status_storage_and_extras_require_auth_and_return_data(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            dec_dir = _make_vault(Path(td))
            token = "test-secret-token-12345"
            server = wechat_export_api.create_server(
                host="127.0.0.1",
                port=0,
                vault_dir=dec_dir,
                token=token,
            )
            port = server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{port}"

                code_s_noauth, _ = _get(f"{base}/api/wechat/status")
                self.assertEqual(code_s_noauth, 401)

                code_st_noauth, _ = _get(f"{base}/api/wechat/storage")
                self.assertEqual(code_st_noauth, 401)

                code_s, data_s = _get(f"{base}/api/wechat/status?quick_check=1", token=token)
                self.assertEqual(code_s, 200)
                self.assertTrue(data_s["ok"])
                self.assertEqual(data_s["database_count"], 1)
                self.assertEqual(data_s["databases"]["message/message_0.db"]["quick_check"], "ok")

                code_st, data_st = _get(f"{base}/api/wechat/storage?top=5", token=token)
                self.assertEqual(code_st, 200)
                self.assertTrue(data_st["ok"])
                self.assertGreater(data_st["unique_bytes"], 0)
                self.assertIn("database", data_st["by_category"])

                for ep in (
                    "/api/wechat/favorites",
                    "/api/wechat/announcements",
                    "/api/wechat/sns/notifications",
                ):
                    code_noauth, _ = _get(f"{base}{ep}")
                    self.assertEqual(code_noauth, 401)
                    code_ok, data_ok = _get(f"{base}{ep}?limit=5", token=token)
                    self.assertEqual(code_ok, 200)
                    self.assertIn("available", data_ok)
                    self.assertIn("items", data_ok)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
