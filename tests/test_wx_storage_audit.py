"""Unit tests for bin/wx_storage_audit.py."""
from __future__ import annotations

import os
import sys
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wx_storage_audit  # noqa: E402


def test_audit_categories_and_hardlink_dedup(tmp_path: Path) -> None:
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
    assert result["ok"] is True
    assert result["file_count"] == 4
    assert result["total_bytes"] == 1000 + 2048 + 2048 + 4096
    assert result["unique_bytes"] == 1000 + 2048 + 4096
    assert result["by_category"]["video"]["unique_bytes"] == 4096
    assert result["by_category"]["image"]["unique_bytes"] == 2048
    assert result["by_category"]["database"]["unique_bytes"] == 1000
    assert result["largest_files"][0]["category"] == "video"
    # Hardlink duplicate must not appear twice in largest_files
    img_entries = [item for item in result["largest_files"] if item["category"] == "image"]
    assert len(img_entries) == 1


def test_audit_missing_dir(tmp_path: Path) -> None:
    result = wx_storage_audit.audit_storage(tmp_path / "missing")
    assert result["ok"] is False
    assert result["error"] == "directory_not_found"


def test_audit_truncation_limit(tmp_path: Path) -> None:
    for i in range(5):
        (tmp_path / f"f{i}.txt").write_bytes(b"a" * 10)
    result = wx_storage_audit.audit_storage(tmp_path, max_files=3)
    assert result["ok"] is True
    assert result["truncated"] is True
    assert result["file_count"] == 3
