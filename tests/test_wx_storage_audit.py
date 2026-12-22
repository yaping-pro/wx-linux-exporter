"""Unit tests for bin/wx_storage_audit.py (pure stdlib unittest)."""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wx_storage_audit  # noqa: E402


class WxStorageAuditTests(unittest.TestCase):
    def test_audit_categories_and_hardlink_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            (tmp_path / "db").mkdir()
            (tmp_path / "media").mkdir()
            db_file = tmp_path / "db" / "message_0.db"
            db_file.write_bytes(b"x" * 1000)

            img = tmp_path / "media" / "pic.jpg"
            img.write_bytes(b"y" * 2048)
            img_link = tmp_path / "media" / "pic_link.jpg"
            os.link(img, img_link)

            vid = tmp_path / "media" / "clip.mp4"
            vid.write_bytes(b"z" * 4096)

            result = wx_storage_audit.audit_storage(tmp_path, top_n=5)
            self.assertTrue(result["ok"])
            self.assertEqual(result["file_count"], 4)
            self.assertEqual(result["total_bytes"], 1000 + 2048 + 2048 + 4096)
            self.assertEqual(result["unique_bytes"], 1000 + 2048 + 4096)
            self.assertEqual(result["by_category"]["video"]["unique_bytes"], 4096)
            self.assertEqual(result["by_category"]["image"]["unique_bytes"], 2048)
            self.assertEqual(result["by_category"]["database"]["unique_bytes"], 1000)
            self.assertEqual(result["largest_files"][0]["category"], "video")
            img_entries = [item for item in result["largest_files"] if item["category"] == "image"]
            self.assertEqual(len(img_entries), 1)

    def test_audit_missing_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            result = wx_storage_audit.audit_storage(Path(td) / "missing")
            self.assertFalse(result["ok"])
            self.assertEqual(result["error"], "directory_not_found")

    def test_audit_truncation_limit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            for i in range(5):
                (tmp_path / f"f{i}.txt").write_bytes(b"a" * 10)
            result = wx_storage_audit.audit_storage(tmp_path, max_files=3)
            self.assertTrue(result["ok"])
            self.assertTrue(result["truncated"])
            self.assertEqual(result["file_count"], 3)


if __name__ == "__main__":
    unittest.main()
