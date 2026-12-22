"""Unit tests for bin/wx_doctor.py (pure stdlib unittest)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wx_doctor  # noqa: E402


def _make_sqlite(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    con.execute("CREATE TABLE t (id INTEGER PRIMARY KEY, body TEXT)")
    con.execute("INSERT INTO t (body) VALUES ('hello')")
    con.commit()
    con.close()


class WxDoctorTests(unittest.TestCase):
    def test_doctor_healthy_vault(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "vault"
            cur = vault / "decrypted" / "current"
            _make_sqlite(cur / "message" / "message_0.db")
            _make_sqlite(cur / "contact" / "contact.db")
            (vault / "state").mkdir(parents=True, exist_ok=True)
            now_iso = datetime.now(timezone.utc).isoformat()
            (vault / "state" / "last_publish.json").write_text(json.dumps({
                "version": "20261221T000000Z-1",
                "published_at": now_iso,
                "wal_summary": {"merged": 1, "frames": 3, "hmac_failed": 0},
            }), encoding="utf-8")
            (vault / "state" / "media_ledger.json").write_text(json.dumps({
                "schema": 1,
                "watermark": 42,
                "assets": {"a1": {}},
                "by_message": {"c|1": "a1"},
            }), encoding="utf-8")

            report = wx_doctor.run_doctor(vault, quick_check=True)
            self.assertTrue(report["ok"])
            self.assertEqual(report["database_count"], 2)
            self.assertEqual(report["unreadable_count"], 0)
            self.assertEqual(report["warnings"], [])
            self.assertFalse(report["publish"]["is_stale"])
            self.assertEqual(report["media_ledger"]["assets_count"], 1)
            self.assertEqual(report["databases"]["message/message_0.db"]["quick_check"], "ok")

    def test_doctor_flags_stale_and_hmac_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "vault"
            cur = vault / "decrypted" / "current"
            _make_sqlite(cur / "message" / "message_0.db")
            (vault / "state").mkdir(parents=True, exist_ok=True)
            old_iso = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
            (vault / "state" / "last_publish.json").write_text(json.dumps({
                "version": "old",
                "published_at": old_iso,
                "wal_summary": {"merged": 1, "frames": 2, "hmac_failed": 1},
            }), encoding="utf-8")

            report = wx_doctor.run_doctor(vault, stale_after_sec=1800)
            self.assertFalse(report["ok"])
            self.assertIn("snapshot_stale", report["warnings"])
            self.assertIn("wal_hmac_mismatch", report["warnings"])

    def test_doctor_missing_vault(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            report = wx_doctor.run_doctor(Path(td) / "does-not-exist")
            self.assertFalse(report["ok"])
            self.assertIn("vault_dir_missing", report["warnings"])

    def test_doctor_never_leaks_key_contents(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "vault"
            _make_sqlite(vault / "decrypted" / "current" / "message" / "message_0.db")
            keys_dir = vault / "keys"
            keys_dir.mkdir(parents=True, exist_ok=True)
            secret = "deadbeef" * 8
            (keys_dir / "all_keys.json").write_text(json.dumps({"message_0": secret}), encoding="utf-8")

            report = wx_doctor.run_doctor(vault)
            self.assertTrue(report["keys_file_present"])
            self.assertNotIn(secret, json.dumps(report))

    def test_doctor_does_not_scan_raw_or_versions_when_current_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            vault = Path(td) / "vault"
            (vault / "raw").mkdir(parents=True)
            (vault / "raw" / "encrypted.db").write_bytes(b"not sqlite")
            _make_sqlite(vault / "decrypted" / "versions" / "old-1" / "message" / "message_0.db")

            report = wx_doctor.run_doctor(vault)
            self.assertFalse(report["ok"])
            self.assertEqual(report["database_count"], 0)
            self.assertIn("current_snapshot_missing", report["warnings"])

    def test_doctor_handles_dangling_symlink_and_bad_publish_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            vault = tmp_path / "vault"
            cur = vault / "decrypted" / "current"
            cur.mkdir(parents=True)
            (cur / "dangling.db").symlink_to(tmp_path / "nonexistent.db")
            (vault / "state").mkdir(parents=True)
            (vault / "state" / "last_publish.json").write_text(
                json.dumps({"version": "v1", "wal_summary": {"hmac_failed": "oops"}}),
                encoding="utf-8",
            )

            report = wx_doctor.run_doctor(vault)
            self.assertFalse(report["ok"])
            self.assertEqual(report["unreadable_count"], 1)
            self.assertFalse(report["databases"]["dangling.db"]["readable"])


if __name__ == "__main__":
    unittest.main()
