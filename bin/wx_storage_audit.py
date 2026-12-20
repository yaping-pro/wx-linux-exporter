#!/usr/bin/env python3
"""wx_storage_audit: Read-only disk usage audit for wx-linux-exporter vaults.

Pure Python standard library. Deduplicates hardlinks via (st_dev, st_ino).
Never deletes, moves, or modifies any file.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import os
from pathlib import Path
import stat
from typing import Any


def _human_bytes(num_bytes: int) -> str:
    size = float(max(0, num_bytes))
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024.0
    return f"{int(size)} B"


def _classify_file(path: Path) -> str:
    suffix = path.suffix.lower()
    if suffix == ".db" or path.name.endswith((".db-wal", ".db-shm")):
        return "database"
    if suffix in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".wxgf", ".dat"):
        return "image"
    if suffix in (".mp4", ".mov", ".mkv", ".avi", ".webm"):
        return "video"
    if suffix in (".silk", ".slk", ".amr", ".mp3", ".wav", ".m4a", ".ogg"):
        return "voice"
    if suffix in (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".zip", ".rar", ".7z", ".tar", ".gz"):
        return "document"
    return "other"


def audit_storage(
    root_dir: Path | str,
    *,
    top_n: int = 15,
    max_files: int = 200_000,
) -> dict[str, Any]:
    """Walk root_dir read-only and summarize disk usage by category and top-level subdir."""
    root = Path(root_dir).expanduser()
    if not root.is_dir():
        return {
            "ok": False,
            "root": str(root),
            "error": "directory_not_found",
            "total_bytes": 0,
            "unique_bytes": 0,
            "file_count": 0,
            "by_category": {},
            "by_group": [],
            "largest_files": [],
            "truncated": False,
        }

    top_n = max(1, min(100, int(top_n)))
    seen_inodes: set[tuple[int, int]] = set()
    by_category: dict[str, dict[str, int]] = defaultdict(lambda: {"files": 0, "bytes": 0, "unique_bytes": 0})
    by_group: dict[str, dict[str, int]] = defaultdict(lambda: {"files": 0, "bytes": 0, "unique_bytes": 0})
    largest: list[tuple[int, str, str]] = []

    total_bytes = 0
    unique_bytes = 0
    file_count = 0
    entries_seen = 0
    max_entries = max_files * 2
    truncated = False
    unreadable_count = 0

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        entries_seen += len(dirnames)
        if entries_seen >= max_entries:
            truncated = True
            break
        dir_p = Path(dirpath)
        for fname in filenames:
            if file_count >= max_files or entries_seen >= max_entries:
                truncated = True
                break
            entries_seen += 1
            path = dir_p / fname
            try:
                st = os.lstat(path)
            except OSError:
                unreadable_count += 1
                continue
            if not stat.S_ISREG(st.st_mode):
                continue

            size = int(st.st_size)
            ino_key = (int(st.st_dev), int(st.st_ino))
            is_unique = ino_key not in seen_inodes
            if is_unique:
                seen_inodes.add(ino_key)
                unique_bytes += size

            total_bytes += size
            file_count += 1

            cat = _classify_file(path)
            cat_bucket = by_category[cat]
            cat_bucket["files"] += 1
            cat_bucket["bytes"] += size
            if is_unique:
                cat_bucket["unique_bytes"] += size

            try:
                rel = path.relative_to(root)
                group_key = rel.parts[0] if len(rel.parts) > 1 else "."
                rel_str = str(rel)
            except ValueError:
                group_key = "."
                rel_str = str(path)

            grp_bucket = by_group[group_key]
            grp_bucket["files"] += 1
            grp_bucket["bytes"] += size
            if is_unique:
                grp_bucket["unique_bytes"] += size

            if is_unique and (len(largest) < top_n or size > largest[-1][0]):
                largest.append((size, cat, rel_str))
                largest.sort(key=lambda item: item[0], reverse=True)
                if len(largest) > top_n:
                    del largest[top_n:]
        if truncated:
            break

    groups_sorted = [
        {
            "group": name,
            "files": vals["files"],
            "bytes": vals["bytes"],
            "unique_bytes": vals["unique_bytes"],
            "human": _human_bytes(vals["unique_bytes"]),
        }
        for name, vals in sorted(by_group.items(), key=lambda kv: kv[1]["unique_bytes"], reverse=True)[:top_n]
    ]

    categories_out = {
        name: {
            "files": vals["files"],
            "bytes": vals["bytes"],
            "unique_bytes": vals["unique_bytes"],
            "human": _human_bytes(vals["unique_bytes"]),
        }
        for name, vals in sorted(by_category.items(), key=lambda kv: kv[1]["unique_bytes"], reverse=True)
    }

    return {
        "ok": True,
        "root": str(root),
        "total_bytes": total_bytes,
        "unique_bytes": unique_bytes,
        "human_unique": _human_bytes(unique_bytes),
        "file_count": file_count,
        "unreadable_count": unreadable_count,
        "truncated": truncated,
        "by_category": categories_out,
        "by_group": groups_sorted,
        "largest_files": [
            {"path": rel_path, "category": cat, "bytes": sz, "human": _human_bytes(sz)}
            for sz, cat, rel_path in largest
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only storage audit for wx-linux-exporter.")
    parser.add_argument(
        "--root",
        type=Path,
        default=Path.home() / ".local/share/wechat-vault",
        help="Directory to audit (read-only)",
    )
    parser.add_argument("--top", type=int, default=15, help="Top N groups and largest files")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    result = audit_storage(args.root, top_n=args.top)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if not result["ok"]:
            print(f"[ERROR] {result['error']}: {result['root']}")
            return 1
        print(f"Root: {result['root']}")
        print(f"Files: {result['file_count']} | Unique: {result['human_unique']} | Logical: {_human_bytes(result['total_bytes'])}")
        for cat, vals in result["by_category"].items():
            print(f"  - {cat:10s}: {vals['human']:>10s} ({vals['files']} files)")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
