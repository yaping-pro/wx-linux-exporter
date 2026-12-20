#!/usr/bin/env python3
"""wx_extras: Read-only, schema-adaptive parsers for Favorites, Group Announcements,
and SNS interaction notifications in decrypted WeChat 4.x vaults.

Pure Python standard library. Introspects actual table/column names via PRAGMA
before querying so minor WeChat 4.x schema variations degrade gracefully instead
of crashing. Run `bin/wx_schema_probe.py --json` on a live vault to confirm
exact column layouts on your target WeChat version.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import re
import sqlite3
import sys
from typing import Any
import xml.etree.ElementTree as ET

_BIN_DIR = Path(__file__).resolve().parent
if str(_BIN_DIR) not in sys.path:
    sys.path.insert(0, str(_BIN_DIR))

import wx_store  # noqa: E402

_MAX_XML_BYTES = 512 * 1024
_DOCTYPE_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)[^>]*>", re.IGNORECASE)


def _safe_parse_xml(raw: Any) -> ET.Element | None:
    if raw is None:
        return None
    if isinstance(raw, bytes):
        text = raw.decode("utf-8", errors="ignore")
    else:
        text = str(raw)
    if not text or len(text.encode("utf-8", errors="ignore")) > _MAX_XML_BYTES:
        return None
    cleaned = _DOCTYPE_RE.sub("", text.replace("\x00", "")).strip()
    lt = cleaned.find("<")
    if lt < 0:
        return None
    if lt > 0:
        cleaned = cleaned[lt:]
    try:
        return ET.fromstring(cleaned)
    except ET.ParseError:
        return None


def _xml_text(node: ET.Element | None, path: str) -> str:
    if node is None:
        return ""
    found = node.find(path)
    if found is None or found.text is None:
        return ""
    return found.text.strip()


def _table_columns(con: sqlite3.Connection, table: str) -> list[str]:
    safe = table.replace('"', '""')
    return [str(r[1]) for r in con.execute(f'PRAGMA table_info("{safe}")').fetchall()]


def _pick_table(
    con: sqlite3.Connection,
    candidates: tuple[str, ...],
    *,
    prefixes: tuple[str, ...] = (),
) -> str | None:
    rows = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    existing = {str(r[0]): str(r[0]) for r in rows if r[0]}
    lower_map = {k.lower(): k for k in existing}
    for cand in candidates:
        if cand in existing:
            return existing[cand]
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    if prefixes:
        lower_prefixes = tuple(p.lower() for p in prefixes)
        for name in sorted(existing):
            if name.lower().startswith(lower_prefixes):
                return name
    return None


def _pick_col(cols: list[str], candidates: tuple[str, ...]) -> str | None:
    lower_map = {c.lower(): c for c in cols}
    for cand in candidates:
        if cand in cols:
            return cand
        if cand.lower() in lower_map:
            return lower_map[cand.lower()]
    return None


def _to_int(val: Any) -> int | None:
    if val is None:
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _to_str(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bytes):
        return val.decode("utf-8", errors="ignore").strip()
    return str(val).strip()


def _parse_fav_xml(xml_raw: Any) -> dict[str, Any]:
    root = _safe_parse_xml(xml_raw)
    if root is None:
        return {}
    fav = root if root.tag == "favitem" else root.find("favitem")
    if fav is None:
        fav = root
    return {
        "title": _xml_text(fav, "title") or _xml_text(fav, "datalist/dataitem/datatitle"),
        "desc": _xml_text(fav, "desc") or _xml_text(fav, "datalist/dataitem/datadesc"),
        "source_name": _xml_text(fav, "source/fromusr") or _xml_text(fav, "source/realchatname"),
        "url": _xml_text(fav, "weburlitem/link") or _xml_text(fav, "source/link"),
        "fav_type": fav.attrib.get("type", "").strip(),
    }


def query_favorites(
    vault_dir: Path | str,
    *,
    query: str = "",
    limit: int = 30,
) -> dict[str, Any]:
    """Read favorites from favorite/favorite.db using schema-adaptive column detection."""
    fav_db = Path(vault_dir) / "favorite" / "favorite.db"
    if not fav_db.is_file():
        return {"available": False, "reason": "favorite_db_missing", "items": [], "count": 0}

    limit = max(1, min(100, int(limit)))
    q_lower = query.strip().lower()
    table_candidates = ("fav_db_item", "FavItems", "favorite_item", "fav_item")

    try:
        with wx_store.open_ro_db(fav_db, timeout=3.0) as con:
            table = _pick_table(con, table_candidates)
            if not table:
                return {"available": False, "reason": "favorite_table_not_found", "items": [], "count": 0}
            cols = _table_columns(con, table)
            c_id = _pick_col(cols, ("local_id", "localId", "fav_id", "id", "rowid"))
            c_type = _pick_col(cols, ("type", "fav_type"))
            c_time = _pick_col(cols, ("update_time", "updateTime", "create_time", "time"))
            c_xml = _pick_col(cols, ("xml", "content", "fav_xml", "data"))
            c_src = _pick_col(cols, ("fromusr", "from_user", "fromUser", "realchatname", "source_id", "real_chat_name"))

            select_cols = [c for c in (c_id, c_type, c_time, c_xml, c_src) if c]
            if not select_cols:
                return {"available": False, "reason": "favorite_columns_unrecognized", "items": [], "count": 0}

            safe_tbl = table.replace('"', '""')
            col_sql = ", ".join(f'"{c}"' for c in select_cols)
            order_sql = f' ORDER BY "{c_time}" DESC' if c_time else ""
            # Scan a bounded window when filtering by keyword
            fetch_limit = min(500, limit * 10) if q_lower else limit
            rows = con.execute(f'SELECT {col_sql} FROM "{safe_tbl}"{order_sql} LIMIT ?', (fetch_limit,)).fetchall()
    except sqlite3.Error as exc:
        return {"available": False, "reason": f"sqlite_error:{exc}", "items": [], "count": 0}

    col_idx = {c: i for i, c in enumerate(select_cols)}
    items: list[dict[str, Any]] = []
    for r in rows:
        raw_xml = r[col_idx[c_xml]] if c_xml else ""
        parsed = _parse_fav_xml(raw_xml)
        entry = {
            "id": r[col_idx[c_id]] if c_id else None,
            "type": _to_str(r[col_idx[c_type]]) if c_type else parsed.get("fav_type", ""),
            "update_time": _to_int(r[col_idx[c_time]]) if c_time else None,
            "from_user": _to_str(r[col_idx[c_src]]) if c_src else parsed.get("source_name", ""),
            "title": parsed.get("title", ""),
            "desc": parsed.get("desc", ""),
            "url": parsed.get("url", ""),
        }
        if not entry["title"] and not entry["desc"] and raw_xml and "<" not in _to_str(raw_xml):
            entry["desc"] = _to_str(raw_xml)[:500]
        if q_lower:
            hay = " ".join(
                str(entry.get(k) or "") for k in ("title", "desc", "url", "from_user")
            ).lower()
            if q_lower not in hay:
                continue
        items.append(entry)
        if len(items) >= limit:
            break

    return {"available": True, "table": table, "items": items, "count": len(items)}


def query_group_announcements(
    vault_dir: Path | str,
    *,
    chat_id: str = "",
    query: str = "",
    limit: int = 30,
) -> dict[str, Any]:
    """Read group announcements from contact/contact.db (schema-adaptive)."""
    contact_db = Path(vault_dir) / "contact" / "contact.db"
    if not contact_db.is_file():
        return {"available": False, "reason": "contact_db_missing", "items": [], "count": 0}

    limit = max(1, min(100, int(limit)))
    q_lower = query.strip().lower()
    cid_filter = chat_id.strip()
    table_candidates = ("chat_room_info_detail", "chat_room_info", "chatroom_info", "chat_room", "chatroom")

    try:
        with wx_store.open_ro_db(contact_db, timeout=3.0) as con:
            table = _pick_table(con, table_candidates)
            if not table:
                return {"available": False, "reason": "chatroom_table_not_found", "items": [], "count": 0}
            cols = _table_columns(con, table)
            c_room = _pick_col(cols, ("username_", "username", "chat_room_id", "room_id_", "room_id", "chatroom_name", "name"))
            c_notice = _pick_col(cols, ("announcement_", "announcement", "notice", "chat_room_notice", "announcement_content"))
            c_editor = _pick_col(cols, ("announcement_editor_", "announcement_editor", "notice_editor", "owner"))
            c_time = _pick_col(cols, ("announcement_publish_time_", "announcement_time", "announcement_publish_time", "notice_time", "update_time"))

            if not c_room or not c_notice:
                return {
                    "available": False,
                    "reason": "announcement_column_not_found",
                    "table": table,
                    "columns": cols,
                    "items": [],
                    "count": 0,
                }

            select_cols = [c for c in (c_room, c_notice, c_editor, c_time) if c]
            safe_tbl = table.replace('"', '""')
            col_sql = ", ".join(f'"{c}"' for c in select_cols)
            where_parts = [f'"{c_notice}" IS NOT NULL AND TRIM("{c_notice}") != ""']
            params: list[Any] = []
            if cid_filter:
                where_parts.append(f'"{c_room}" = ?')
                params.append(cid_filter)
            order_sql = f' ORDER BY "{c_time}" DESC' if c_time else ""
            fetch_limit = min(500, limit * 10) if q_lower else limit
            params.append(fetch_limit)
            rows = con.execute(
                f'SELECT {col_sql} FROM "{safe_tbl}" WHERE {" AND ".join(where_parts)}{order_sql} LIMIT ?',
                params,
            ).fetchall()
    except sqlite3.Error as exc:
        return {"available": False, "reason": f"sqlite_error:{exc}", "items": [], "count": 0}

    col_idx = {c: i for i, c in enumerate(select_cols)}
    items: list[dict[str, Any]] = []
    for r in rows:
        text = _to_str(r[col_idx[c_notice]])
        room = _to_str(r[col_idx[c_room]])
        if not text:
            continue
        if q_lower and q_lower not in text.lower() and q_lower not in room.lower():
            continue
        items.append({
            "chat_id": room,
            "announcement": text,
            "editor": _to_str(r[col_idx[c_editor]]) if c_editor else "",
            "time": _to_int(r[col_idx[c_time]]) if c_time else None,
        })
        if len(items) >= limit:
            break

    return {"available": True, "table": table, "items": items, "count": len(items)}


def query_sns_notifications(
    vault_dir: Path | str,
    *,
    query: str = "",
    limit: int = 30,
) -> dict[str, Any]:
    """Read Moments (朋友圈) interaction notifications from sns/sns.db (schema-adaptive)."""
    sns_db = Path(vault_dir) / "sns" / "sns.db"
    if not sns_db.is_file():
        return {"available": False, "reason": "sns_db_missing", "items": [], "count": 0}

    limit = max(1, min(100, int(limit)))
    q_lower = query.strip().lower()
    table_candidates = ("SnsMessage", "SnsMessage_tmp3", "SnsComment", "sns_message", "sns_comment", "SnsNotify")

    try:
        with wx_store.open_ro_db(sns_db, timeout=3.0) as con:
            table = _pick_table(con, table_candidates, prefixes=("SnsMessage", "sns_message"))
            if not table:
                return {"available": False, "reason": "sns_notification_table_not_found", "items": [], "count": 0}
            cols = _table_columns(con, table)
            c_tid = _pick_col(cols, ("feed_id", "tid", "sns_id", "local_id", "id"))
            c_type = _pick_col(cols, ("type", "msg_type", "action_type"))
            c_from = _pick_col(cols, ("from_username", "from_user", "user_name", "talker"))
            c_to = _pick_col(cols, ("to_username", "to_user"))
            c_time = _pick_col(cols, ("create_time", "createTime", "time", "timestamp"))
            c_content = _pick_col(cols, ("content", "comment", "cur_action_buf", "text"))

            select_cols = [c for c in (c_tid, c_type, c_from, c_to, c_time, c_content) if c]
            if not select_cols:
                return {"available": False, "reason": "sns_notification_columns_unrecognized", "items": [], "count": 0}

            safe_tbl = table.replace('"', '""')
            col_sql = ", ".join(f'"{c}"' for c in select_cols)
            order_sql = f' ORDER BY "{c_time}" DESC' if c_time else ""
            fetch_limit = min(500, limit * 10) if q_lower else limit
            rows = con.execute(f'SELECT {col_sql} FROM "{safe_tbl}"{order_sql} LIMIT ?', (fetch_limit,)).fetchall()
    except sqlite3.Error as exc:
        return {"available": False, "reason": f"sqlite_error:{exc}", "items": [], "count": 0}

    col_idx = {c: i for i, c in enumerate(select_cols)}
    items: list[dict[str, Any]] = []
    for r in rows:
        raw_content = r[col_idx[c_content]] if c_content else ""
        content_text = _to_str(raw_content)
        if content_text.startswith("<"):
            node = _safe_parse_xml(content_text)
            if node is not None:
                content_text = _xml_text(node, "content") or _xml_text(node, "text") or content_text
        entry = {
            "tid": _to_str(r[col_idx[c_tid]]) if c_tid else "",
            "type": _to_str(r[col_idx[c_type]]) if c_type else "",
            "from_user": _to_str(r[col_idx[c_from]]) if c_from else "",
            "to_user": _to_str(r[col_idx[c_to]]) if c_to else "",
            "create_time": _to_int(r[col_idx[c_time]]) if c_time else None,
            "content": content_text[:500],
        }
        if q_lower:
            hay = f"{entry['from_user']} {entry['to_user']} {entry['content']}".lower()
            if q_lower not in hay:
                continue
        items.append(entry)
        if len(items) >= limit:
            break

    return {"available": True, "table": table, "items": items, "count": len(items)}


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only WeChat 4.x extras (favorites/announcements/sns-notifications).")
    parser.add_argument(
        "--vault-dir",
        type=Path,
        default=Path.home() / ".local/share/wechat-vault/decrypted/current",
        help="Path to decrypted/current vault directory",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ("favorites", "announcements", "sns-notifications"):
        p = sub.add_parser(name)
        p.add_argument("--query", default="", help="Optional keyword filter")
        p.add_argument("--limit", type=int, default=30)
        if name == "announcements":
            p.add_argument("--chat-id", default="", help="Optional group chat_id filter")
    args = parser.parse_args()

    if args.cmd == "favorites":
        res = query_favorites(args.vault_dir, query=args.query, limit=args.limit)
    elif args.cmd == "announcements":
        res = query_group_announcements(args.vault_dir, chat_id=args.chat_id, query=args.query, limit=args.limit)
    else:
        res = query_sns_notifications(args.vault_dir, query=args.query, limit=args.limit)

    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
