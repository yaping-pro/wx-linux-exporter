#!/usr/bin/env python3
"""wx_schema_probe: Privacy-safe, read-only schema inspector for WeChat 4.x decrypted DBs.

Outputs ONLY table names, column names/types, and approximate row counts.
Never prints message content, contact names, or any user data.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import sys
from typing import Any

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import wx_store  # noqa: E402

TARGET_DBS = (
    ("favorite", "favorite/favorite.db"),
    ("contact", "contact/contact.db"),
    ("sns", "sns/sns.db"),
    ("session", "session/session.db"),
    ("message_fts", "message/message_fts.db"),
    ("message_0", "message/message_0.db"),
)


def _inspect_db(path: Path, *, max_tables: int = 80) -> dict[str, Any]:
    if not path.is_file():
        return {"present": False, "path": str(path)}
    tables: dict[str, Any] = {}
    try:
        with wx_store.open_ro_db(path, timeout=3.0) as con:
            cur = con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' ORDER BY name LIMIT ?",
                (max_tables,),
            )
            names = [str(r[0]) for r in cur.fetchall() if r[0]]
            for name in names:
                safe_name = name.replace('"', '""')
                try:
                    cols = [
                        {"name": str(c[1]), "type": str(c[2] or "")}
                        for c in con.execute(f'PRAGMA table_info("{safe_name}")').fetchall()
                    ]
                except sqlite3.Error as exc:
                    tables[name] = {"error": str(exc)}
                    continue
                try:
                    cnt_row = con.execute(f'SELECT count(*) FROM "{safe_name}"').fetchone()
                    row_count = int(cnt_row[0]) if cnt_row else 0
                except sqlite3.Error:
                    row_count = -1
                tables[name] = {"columns": cols, "row_count": row_count}
        return {
            "present": True,
            "bytes": path.stat().st_size,
            "table_count": len(tables),
            "tables": tables,
        }
    except sqlite3.Error as exc:
        return {"present": True, "error": str(exc), "tables": {}}


def probe_vault_schema(vault_dir: Path | str, *, max_tables: int = 80) -> dict[str, Any]:
    """Probe key WeChat 4.x decrypted databases for schema metadata only."""
    root = Path(vault_dir).expanduser()
    for candidate in (root / "decrypted" / "current", root / "current", root):
        if candidate.is_dir() and any((candidate / rel).exists() for _, rel in TARGET_DBS):
            root = candidate
            break

    results: dict[str, Any] = {}
    for alias, rel in TARGET_DBS:
        results[alias] = _inspect_db(root / rel, max_tables=max_tables)

    return {
        "schema": 1,
        "vault_dir": str(root),
        "privacy": "metadata_only_no_row_contents",
        "databases": results,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only, metadata-only WeChat 4.x schema probe.")
    parser.add_argument(
        "--vault-dir",
        type=Path,
        default=Path.home() / ".local/share/wechat-vault/decrypted/current",
        help="Path to decrypted/current vault or vault root",
    )
    parser.add_argument("--max-tables", type=int, default=80, help="Max tables per database")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    report = probe_vault_schema(args.vault_dir, max_tables=max(1, min(300, args.max_tables)))
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"Vault: {report['vault_dir']} ({report['privacy']})")
        for alias, info in report["databases"].items():
            if not info.get("present"):
                print(f"  - {alias:12s}: absent")
            elif info.get("error"):
                print(f"  - {alias:12s}: ERROR {info['error']}")
            else:
                print(f"  - {alias:12s}: {info['table_count']} tables ({info['bytes']} B)")
                for tname, tinfo in list(info["tables"].items())[:12]:
                    col_names = ", ".join(c["name"] for c in tinfo["columns"][:8])
                    print(f"      {tname} ({tinfo['row_count']} rows): [{col_names}]")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
