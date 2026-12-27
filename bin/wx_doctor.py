#!/usr/bin/env python3
"""wx_doctor: Read-only health & freshness diagnostic for wx-linux-exporter vaults.

Pure Python standard library. Never modifies data and never emits key material.
Reusable by CLI (`status --json`) and MCP (`get_status`).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import wx_store  # noqa: E402

SCHEMA_VERSION = 1


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _check_sqlite_db(path: Path, *, quick_check: bool = False) -> dict[str, Any]:
    info: dict[str, Any] = {
        "name": path.name,
        "bytes": 0,
        "readable": False,
        "tables": 0,
    }
    try:
        info["bytes"] = path.stat().st_size
        with wx_store.open_ro_db(path, timeout=3.0) as con:
            row = con.execute("SELECT count(*) FROM sqlite_master WHERE type='table'").fetchone()
            info["tables"] = int(row[0] if row else 0)
            info["readable"] = True
            if quick_check:
                qc = con.execute("PRAGMA quick_check(1)").fetchone()
                info["quick_check"] = str(qc[0]) if qc else "unknown"
    except (OSError, sqlite3.Error) as exc:
        info["error"] = str(exc)
    return info


def _resolve_decrypted_dir(vault_dir: Path) -> tuple[Path, bool]:
    """Resolve decrypted snapshot dir without accidentally scanning raw/ or versions/."""
    for candidate in (vault_dir / "decrypted" / "current", vault_dir / "current"):
        if candidate.is_dir():
            return candidate, True
    # If vault_dir looks like a vault root missing decrypted/current, do NOT scan raw/ or versions/.
    if (vault_dir / "decrypted").is_dir() or (vault_dir / "raw").is_dir():
        return vault_dir / "decrypted" / "current", False
    return vault_dir, vault_dir.is_dir()


def _resolve_vault_root(vault_dir: Path) -> Path:
    norm = Path(os.path.abspath(str(vault_dir)))
    if norm.name == "current" and norm.parent.name == "decrypted":
        return norm.parent.parent
    if norm.name == "decrypted":
        return norm.parent
    return norm


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def run_doctor(
    vault_dir: Path | str,
    *,
    quick_check: bool = False,
    stale_after_sec: int = 3600,
) -> dict[str, Any]:
    """Inspect decrypted snapshot, publish freshness, and optional state files (read-only)."""
    now = datetime.now(timezone.utc)
    given = Path(vault_dir).expanduser()
    vault_root = _resolve_vault_root(given)
    dec_dir, snapshot_present = _resolve_decrypted_dir(given)

    warnings: list[str] = []
    if not given.exists():
        return {
            "schema": SCHEMA_VERSION,
            "ok": False,
            "checked_at": now.isoformat(),
            "vault_root": str(vault_root),
            "decrypted_dir": str(dec_dir),
            "warnings": ["vault_dir_missing"],
            "databases": {},
            "publish": None,
            "media_ledger": None,
        }

    if not snapshot_present:
        warnings.append("current_snapshot_missing")

    # Databases
    db_files = sorted(
        p for p in dec_dir.rglob("*.db")
        if not p.name.endswith("-wal") and not p.name.endswith("-shm")
    ) if (snapshot_present and dec_dir.is_dir()) else []

    databases: dict[str, Any] = {}
    unreadable: list[str] = []
    for db in db_files:
        rel = str(db.relative_to(dec_dir))
        entry = _check_sqlite_db(db, quick_check=quick_check)
        databases[rel] = entry
        if not entry["readable"]:
            unreadable.append(rel)
        elif quick_check and entry.get("quick_check") not in (None, "ok"):
            warnings.append(f"quick_check_failed:{rel}")

    if not db_files:
        warnings.append("no_decrypted_databases")
    if unreadable:
        warnings.append(f"unreadable_databases:{len(unreadable)}")

    # Key presence (never read or expose contents)
    keys_path = vault_root / "keys" / "all_keys.json"
    keys_present = keys_path.is_file()

    # Publish metadata & freshness
    last_pub = _read_json_safe(vault_root / "state" / "last_publish.json")
    publish_info: dict[str, Any] | None = None
    if last_pub:
        pub_dt = _parse_iso_utc(last_pub.get("published_at"))
        age_sec = int((now - pub_dt).total_seconds()) if pub_dt else None
        is_stale = age_sec is not None and age_sec > stale_after_sec
        if is_stale:
            warnings.append("snapshot_stale")
        wal_sum = last_pub.get("wal_summary") if isinstance(last_pub.get("wal_summary"), dict) else None
        try:
            hmac_failed = int((wal_sum or {}).get("hmac_failed") or 0)
        except (TypeError, ValueError):
            hmac_failed = 0
        if hmac_failed > 0:
            warnings.append("wal_hmac_mismatch")
        publish_info = {
            "version": last_pub.get("version"),
            "published_at": last_pub.get("published_at"),
            "age_sec": age_sec,
            "is_stale": is_stale,
            "wal_summary": wal_sum,
        }

    # Media ledger summary (read-only)
    ledger_path = vault_root / "state" / "media_ledger.json"
    media_info: dict[str, Any] | None = None
    ledger_data = _read_json_safe(ledger_path)
    if ledger_data is not None:
        assets = ledger_data.get("assets") or {}
        by_message = ledger_data.get("by_message") or {}
        media_info = {
            "schema": ledger_data.get("schema"),
            "assets_count": len(assets) if isinstance(assets, dict) else 0,
            "linked_messages": len(by_message) if isinstance(by_message, dict) else 0,
            "watermark": ledger_data.get("watermark"),
        }

    ok = bool(db_files) and not unreadable and "wal_hmac_mismatch" not in warnings
    return {
        "schema": SCHEMA_VERSION,
        "ok": ok,
        "checked_at": now.isoformat(),
        "vault_root": str(vault_root),
        "decrypted_dir": str(dec_dir),
        "keys_file_present": keys_present,
        "database_count": len(db_files),
        "unreadable_count": len(unreadable),
        "databases": databases,
        "publish": publish_info,
        "media_ledger": media_info,
        "warnings": warnings,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only health check for wx-linux-exporter vault.")
    parser.add_argument(
        "--vault-dir",
        type=Path,
        default=Path.home() / ".local/share/wechat-vault",
        help="Vault root or decrypted/current directory",
    )
    parser.add_argument("--quick-check", action="store_true", help="Run PRAGMA quick_check(1) on each DB")
    parser.add_argument("--stale-after-sec", type=int, default=3600, help="Stale threshold in seconds")
    parser.add_argument("--json", action="store_true", help="Emit JSON output")
    args = parser.parse_args()

    report = run_doctor(
        args.vault_dir,
        quick_check=args.quick_check,
        stale_after_sec=max(60, args.stale_after_sec),
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        status = "OK" if report["ok"] else "WARN"
        print(f"[{status}] vault={report['decrypted_dir']} dbs={report.get('database_count', 0)}")
        if report.get("publish"):
            pub = report["publish"]
            print(f"  publish: version={pub.get('version')} age_sec={pub.get('age_sec')} stale={pub.get('is_stale')}")
        if report["warnings"]:
            print(f"  warnings: {', '.join(report['warnings'])}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
