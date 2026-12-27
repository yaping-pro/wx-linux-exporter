#!/usr/bin/env python3
"""WeChat Export API - Standalone HTTP service for exporting WeChat message archives.

Conforms to the Muse WeChat Export specification.
"""
from __future__ import annotations

import argparse
import base64
import fcntl
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import sqlite3
import sys
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

# Ensure local scripts dir is on sys.path
_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import wx_contract  # noqa: E402
import wx_doctor  # noqa: E402
import wx_extras  # noqa: E402
import wx_storage_audit  # noqa: E402
import wx_store  # noqa: E402
import wechat_appmsg  # noqa: E402
try:
    from wechat_shards import message_db_paths
except ImportError:
    SHARD_RE = re.compile(r"^(?:message|biz_message)_\d+\.db$")

    def message_db_paths(decrypted_dir: Path) -> list[Path]:
        d = Path(decrypted_dir) / "message"
        if not d.is_dir():
            return []
        return sorted(p for p in d.iterdir() if p.is_file() and SHARD_RE.match(p.name))

try:
    import zstandard
except ImportError:
    zstandard = None

# Constants
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
SHANGHAI_TZ = timezone(timedelta(hours=8))

# Bounded SQLite busy timeout (mirrors the deployed 11-10 build). The vault is a
# read-only snapshot published atomically every 5 minutes by another process; a
# bounded wait avoids both instant "database is locked" failures and unbounded
# stalls in a request thread.
SQLITE_BUSY_TIMEOUT_SEC = 5.0

# Per-socket-operation timeout for accepted connections. 30s bounds the single
# blocking readline() in handle_one_request() (and stalled chunked writes)
# without limiting the total duration of a long export, which is CPU-bound.
CLIENT_SOCKET_TIMEOUT_SEC = 30.0

# accept() backlog. Must reach listen() at bind time, hence a class attribute.
LISTEN_BACKLOG = 64

# 家服巡检简报快照：由 /home/steven/.agents/scripts/generate-report.py 每日
# 09:00 生成简报时原子写入，本服务只读转发（不触发采集、不修改简报）。
DEFAULT_BRIEFING_PATH = os.environ.get(
    "HOMELAB_BRIEFING_PATH", "/var/lib/homelab-inspector/briefing.json"
)

# 滚动 6 小时导出快照：由 wechat-decrypt 触发后原子写入，提供亚毫秒免锁只读响应。
DEFAULT_SNAPSHOT_PATH = os.environ.get(
    "WECHAT_ROLLING_SNAPSHOT_PATH", "/var/lib/wechat-export/rolling-6h.json"
)
DEFAULT_SNAPSHOT_LOCK = os.environ.get(
    "WECHAT_ROLLING_SNAPSHOT_LOCK", "/var/lib/wechat-export/.snapshot.lock"
)

# generate_rolling_snapshot() outcomes. The two skip statuses are benign: the
# decrypt sync skipped as well, so the systemd unit must not be marked failed.
SNAPSHOT_OK = "ok"
SNAPSHOT_SKIP_LOCKED = "skipped-locked"
SNAPSHOT_SKIP_VAULT_NOT_READY = "skipped-vault-not-ready"

# ── 媒体富化（可选，默认关闭）──────────────────────────────────────────────────
# 设计原则：不新增响应字段、不新增端点、不改任何既有键名。
# 富化结果只做两件事：
#   1) 把已解析文本注入既有 `text`（图片/语音原本为空 → 填入；文件原本是 appmsg XML → 追加）
#   2) 未就绪的媒体消息暂不推进 watermark，避免下游永久错过内容
# 详见 docs/MEDIA_ENRICHMENT.md 与 docs/DATA_CONTRACT.md（v1.1 语义变更）。
MEDIA_VAULT_ROOT = Path(
    os.environ.get("WECHAT_VAULT_ROOT", str(Path.home() / ".local/share" / "wechat-vault"))
).expanduser()
MEDIA_POLICY_PATH = Path(
    os.environ.get("WECHAT_MEDIA_POLICY", str(MEDIA_VAULT_ROOT / "config" / "media_policy.json"))
).expanduser()
MEDIA_LEDGER_PATH = Path(
    os.environ.get("WECHAT_MEDIA_LEDGER", str(MEDIA_VAULT_ROOT / "state" / "media_ledger.json"))
).expanduser()
_MEDIA_CACHE: dict[str, tuple[float, dict]] = {}
ALLOWED_MEDIA_EXTS = {"jpg", "jpeg", "png", "gif", "webp", "mp4", "mov"}
ALLOWED_IMAGE_EXTS = ALLOWED_MEDIA_EXTS

def trim_memory_if_possible() -> bool:
    """Invokes garbage collection and glibc malloc_trim to return free heaps to OS."""
    import gc
    gc.collect()
    try:
        import ctypes
        libc = ctypes.CDLL("libc.so.6")
        if hasattr(libc, "malloc_trim"):
            return bool(libc.malloc_trim(0))
    except Exception:
        pass
    return False

def get_media_paths(server_context: dict[str, Any] | None = None) -> tuple[Path, Path, Path]:
    """解析 (media_vault_root, media_policy_path, media_ledger_path)。"""
    ctx = server_context or {}
    if ctx.get("media_vault_root"):
        vroot = Path(ctx["media_vault_root"]).expanduser()
        pol = Path(ctx.get("media_policy_path") or (vroot / "config" / "media_policy.json"))
        led = Path(ctx.get("media_ledger_path") or (vroot / "state" / "media_ledger.json"))
        return vroot, pol, led
    if ctx.get("media_policy_path") or ctx.get("media_ledger_path"):
        vroot = Path(ctx.get("vault_dir", MEDIA_VAULT_ROOT)).expanduser()
        pol = Path(ctx.get("media_policy_path") or (vroot / "config" / "media_policy.json"))
        led = Path(ctx.get("media_ledger_path") or (vroot / "state" / "media_ledger.json"))
        return vroot, pol, led

    vdir = Path(ctx.get("vault_dir", MEDIA_VAULT_ROOT)).expanduser()
    if (vdir / "state" / "media_ledger.json").exists():
        return vdir, vdir / "config" / "media_policy.json", vdir / "state" / "media_ledger.json"
    if (vdir.parent / "state" / "media_ledger.json").exists():
        return vdir.parent, vdir.parent / "config" / "media_policy.json", vdir.parent / "state" / "media_ledger.json"
    if (vdir.parent.parent / "state" / "media_ledger.json").exists():
        return (
            vdir.parent.parent,
            vdir.parent.parent / "config" / "media_policy.json",
            vdir.parent.parent / "state" / "media_ledger.json",
        )

    return MEDIA_VAULT_ROOT, MEDIA_POLICY_PATH, MEDIA_LEDGER_PATH


def load_json_cached(path: Path) -> dict[str, Any]:
    """按 mtime 缓存的 JSON 读取：既避免每请求 IO，又保证改策略后即时生效。"""
    try:
        st = path.stat()
    except OSError:
        return {}
    key = str(path)
    hit = _MEDIA_CACHE.get(key)
    if hit is not None and hit[0] == st.st_mtime:
        return hit[1]
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    if not isinstance(data, dict):
        data = {}
    _MEDIA_CACHE[key] = (st.st_mtime, data)
    return data


def load_media_context(server_context: dict[str, Any] | None = None) -> dict[str, Any]:
    """汇总媒体注入所需的策略与账本上下文；任何异常都退化为「不注入、不挂水位」。"""
    _vroot, policy_path, ledger_path = get_media_paths(server_context)
    policy = load_json_cached(policy_path)
    render = policy.get("render") or {}
    readiness = policy.get("readiness") or {}
    kinds = policy.get("kinds") or {}
    image_cfg = policy.get("image") or {}
    enabled = bool(policy.get("enabled"))
    if not enabled:
        return {"enabled": False}
    ledger = load_json_cached(ledger_path)
    return {
        "enabled": True,
        "assets": ledger.get("assets") or {},
        "index": ledger.get("by_message") or {},
        "anchors": ledger.get("anchors") or {},
        "allow_chats": {c for c in (policy.get("chat_allowlist") or []) if c},
        "allow_ext": {str(e).lower().lstrip(".") for e in (policy.get("file_ext_allow") or [])},
        "skip_ext": {str(e).lower().lstrip(".") for e in (policy.get("skip_ext") or [])},
        "max_chars": int(render.get("max_chars_per_doc") or 4000),
        "inject_into_text": bool(render.get("inject_into_text")),
        "pending_window": int(readiness.get("max_pending_age_s") or 1800),
        "max_bytes": int(policy.get("max_bytes") or 0),
        "voice": bool(kinds.get("voice")),
        "image": bool(kinds.get("image") or image_cfg.get("enabled")),
    }


def format_rfc3339(epoch_sec: float | int) -> str:
    """Format an epoch timestamp in seconds to RFC3339 string in Asia/Shanghai timezone."""
    dt = datetime.fromtimestamp(epoch_sec, tz=SHANGHAI_TZ)
    return dt.isoformat(timespec="seconds")


# ── /health source freshness ──────────────────────────────────────────────────
# 2026-11-13: a WeChat desktop logout made the export degrade to ``chats=[]`` and
# ``watermark = range.to = now``, so "watermark == now" cannot prove freshness.
# /health therefore reports the published snapshot's own age. Default limit is
# 6 hours (21600 s); override with WECHAT_EXPORT_FRESHNESS_SEC.
DEFAULT_FRESHNESS_SEC = 21600
_SOURCE_STATS_TTL_SEC = 60
_SOURCE_STATS_CACHE: dict[str, tuple[float, tuple[int, float | None]]] = {}


def freshness_limit_sec() -> int:
    """Freshness limit in seconds; defaults to 6h when env is absent/invalid."""
    raw = os.environ.get("WECHAT_EXPORT_FRESHNESS_SEC")
    if raw is None:
        return DEFAULT_FRESHNESS_SEC
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_FRESHNESS_SEC
    return value if value > 0 else DEFAULT_FRESHNESS_SEC


def _vault_root_from_snapshot(vault_dir: Path | str, server_context: dict[str, Any] | None = None) -> Path:
    """Resolve the vault root (parent of decrypted/ and state/) from a snapshot dir."""
    ctx = server_context or {}
    if ctx.get("vault_root"):
        return Path(str(ctx["vault_root"])).expanduser()
    p = Path(vault_dir).expanduser()
    # <vault>/decrypted/current -> <vault>
    if p.name == "current" and p.parent.name == "decrypted":
        return p.parent.parent
    if p.parent.name == "decrypted":
        return p.parent.parent
    return p


def _snapshot_message_stats(snapshot_dir: Path) -> tuple[int, float | None]:
    """Count message rows and find the max create_time in the published snapshot.

    Read-only over the vault's message shards; never touches the live WeChat DBs.
    """
    rows = 0
    max_ts: float | None = None
    for shard in message_db_paths(snapshot_dir):
        try:
            with wx_store.open_ro_db(shard, timeout=SQLITE_BUSY_TIMEOUT_SEC) as con:
                tables = [
                    r[0]
                    for r in con.execute(
                        "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg\\_%' ESCAPE '\\'"
                    )
                ]
                for table in tables:
                    try:
                        row = con.execute(
                            f"SELECT COUNT(*), MAX(create_time) FROM [{table}]"
                        ).fetchone()
                    except sqlite3.Error:
                        continue
                    rows += int(row[0] or 0)
                    if row[1] is not None:
                        ts = float(row[1])
                        max_ts = ts if max_ts is None else max(max_ts, ts)
        except sqlite3.Error:
            continue
    return rows, max_ts


def _snapshot_message_stats_cached(snapshot_dir: Path) -> tuple[int, float | None]:
    """Cache snapshot stats briefly so the unauthenticated health probe stays cheap."""
    try:
        key = str(snapshot_dir.resolve())
    except OSError:
        key = str(snapshot_dir)
    now = time.time()
    hit = _SOURCE_STATS_CACHE.get(key)
    if hit is not None and (now - hit[0]) < _SOURCE_STATS_TTL_SEC:
        return hit[1]
    stats = _snapshot_message_stats(Path(key))
    _SOURCE_STATS_CACHE[key] = (now, stats)
    return stats


def _read_published_at(snapshot_dir: Path, vault_root: Path) -> tuple[str | None, float | None]:
    """Read last_publish.json published_at; fall back to the snapshot dir mtime."""
    candidates = (
        vault_root / "state" / "last_publish.json",
        snapshot_dir / "state" / "last_publish.json",
        snapshot_dir.parent / "state" / "last_publish.json",
    )
    for path in candidates:
        try:
            info = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeError):
            continue
        if not isinstance(info, dict):
            continue
        published_at = info.get("published_at")
        if not isinstance(published_at, str) or not published_at.strip():
            continue
        try:
            epoch = datetime.fromisoformat(published_at.replace("Z", "+00:00")).timestamp()
        except ValueError:
            continue
        return published_at, epoch
    try:
        mtime = snapshot_dir.stat().st_mtime
    except OSError:
        return None, None
    return format_rfc3339(mtime), mtime


def get_source_freshness(
    vault_dir: Path | str,
    server_context: dict[str, Any] | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Describe how old the published vault snapshot is, for /health.

    Returns additive fields only; callers keep ``status: "ok"`` untouched so existing
    liveness probes ("非 000 即活") never regress into false failures.
    """
    now_epoch = time.time() if now is None else float(now)
    snapshot_dir = Path(vault_dir).expanduser()
    vault_root = _vault_root_from_snapshot(snapshot_dir, server_context)
    published_at, _published_epoch = _read_published_at(snapshot_dir, vault_root)
    rows, max_ts = _snapshot_message_stats_cached(snapshot_dir)
    limit = freshness_limit_sec()
    stale = rows == 0 or max_ts is None or (now_epoch - max_ts) > limit
    return {
        "published_at": published_at,
        "source_max_ts": format_rfc3339(max_ts) if max_ts is not None else None,
        "source_rows": int(rows),
        "source_status": "stale" if stale else "fresh",
    }


def parse_time_param(val: str | None, default_epoch: float) -> float:
    """Parse time string (epoch or RFC3339/ISO8601) to epoch seconds."""
    if not val:
        return default_epoch
    val = val.strip()
    try:
        return float(val)
    except ValueError:
        pass
    val_fixed = val.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(val_fixed)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=SHANGHAI_TZ)
        return dt.timestamp()
    except Exception as e:
        raise ValueError(f"Invalid time format: {val!r}") from e


def canonical_json_bytes(obj: Any) -> bytes:
    """Serialize object to canonical UTF-8 JSON bytes (sorted keys, compact separators)."""
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def encode_cursor(ts: int, chat_id: str, local_id: int) -> str:
    """Encodes cursor tuple to base64url string without padding."""
    payload = {"ts": int(ts), "chat_id": str(chat_id), "local_id": int(local_id)}
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def parse_cursor(cursor_str: str) -> tuple[int, str, int]:
    """Parses base64url encoded cursor string into (ts, chat_id, local_id).

    Raises ValueError if invalid.
    """
    if not isinstance(cursor_str, str) or not cursor_str.strip():
        raise ValueError("Cursor must be a non-empty string")
    s = cursor_str.strip()
    rem = len(s) % 4
    if rem > 0:
        s += "=" * (4 - rem)
    try:
        raw = base64.urlsafe_b64decode(s.encode("ascii"))
        obj = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise ValueError(f"Malformed base64url cursor: {cursor_str!r}") from e

    if not isinstance(obj, dict):
        raise ValueError("Cursor payload must be a JSON object")
    for k in ("ts", "chat_id", "local_id"):
        if k not in obj:
            raise ValueError(f"Cursor payload missing required key: {k!r}")

    ts_val = obj["ts"]
    chat_id_val = obj["chat_id"]
    lid_val = obj["local_id"]

    if not isinstance(ts_val, int) or isinstance(ts_val, bool):
        raise ValueError("Cursor 'ts' must be an integer")
    if not isinstance(chat_id_val, str) or not chat_id_val:
        raise ValueError("Cursor 'chat_id' must be a non-empty string")
    if not isinstance(lid_val, int) or isinstance(lid_val, bool):
        raise ValueError("Cursor 'local_id' must be an integer")

    return int(ts_val), str(chat_id_val), int(lid_val)


def decode_content(message_content: Any, compress_content: Any) -> str:
    """Decode message text from message_content or compress_content, handling zstd decompression."""
    raw = (
        compress_content
        if (compress_content is not None and compress_content != "" and compress_content != b"")
        else message_content
    )
    if raw is None:
        return ""

    if isinstance(raw, (bytes, bytearray, memoryview)):
        raw_bytes = bytes(raw)
        if raw_bytes.startswith(ZSTD_MAGIC):
            if zstandard is not None:
                try:
                    decomp = zstandard.ZstdDecompressor().decompress(raw_bytes)
                    return decomp.decode("utf-8", errors="replace")
                except Exception:
                    pass
        return raw_bytes.decode("utf-8", errors="replace")

    if isinstance(raw, str):
        return raw

    return str(raw)


def map_message_type(local_type: int, raw_text: str) -> tuple[str, str, str]:
    """Maps local_type to (kind, text, note) per Muse spec.

    Kinds: "text" | "image" | "voice" | "video" | "link" | "file" | "other"
    """
    base_type = local_type & 0xFFFFFFFF if local_type is not None else 0

    if base_type == 1:
        return "text", raw_text, ""
    elif base_type == 3:
        return "image", "", "图片"
    elif base_type == 34:
        return "voice", "", "语音"
    elif base_type == 43:
        return "video", "", "视频"
    elif base_type == 49:
        return wechat_appmsg.parse_appmsg(raw_text)
    elif base_type == 47:
        em = wechat_appmsg.parse_emoji(raw_text)
        desc = em.get("desc") or ""
        text = f"{em['prefix']}[动画表情: {desc}]" if desc else em["prefix"]
        note = f"动画表情（{desc}）" if desc else "动画表情"
        return "other", text, note
    elif base_type == 48:
        return "other", raw_text, "位置"
    elif base_type == 10000:
        return "other", raw_text, "系统消息"
    else:
        return "other", raw_text, "其他"


def media_note(asset: dict[str, Any] | None, kind: str = "image") -> str:
    """向后兼容转发至 wx_contract.media_note。"""
    return wx_contract.media_note(asset, kind=kind)


def image_note(asset: dict[str, Any] | None) -> str:
    """向后兼容的 image_note 别名。"""
    return wx_contract.media_note(asset, kind="image")

def load_contacts(vault_dir: Path) -> dict[str, dict[str, Any]]:
    """Loads contacts from contact/contact.db."""
    contacts: dict[str, dict[str, Any]] = {}
    contact_path = vault_dir / "contact" / "contact.db"
    if not contact_path.exists():
        return contacts

    with wx_store.open_ro_db(contact_path, timeout=SQLITE_BUSY_TIMEOUT_SEC) as con:
        cursor = con.execute("PRAGMA table_info(contact)")
        cols = {r[1].lower(): r[1] for r in cursor.fetchall()}

        u_col = cols.get("username", "username")
        r_col = cols.get("remark", "remark")
        n_col = cols.get("nick_name", cols.get("nickname", "nick_name"))
        a_col = cols.get("alias", "alias")
        t_col = cols.get("local_type", cols.get("type", "local_type"))
        crt_col = cols.get("chat_room_type", "chat_room_type")

        query = f"SELECT {u_col}, {r_col}, {n_col}, {a_col}, {t_col}, {crt_col} FROM contact"
        for row in con.execute(query):
            username = str(row[0] or "")
            if not username:
                continue
            remark = str(row[1] or "").strip()
            nick_name = str(row[2] or "").strip()
            alias = str(row[3] or "").strip()
            chat_room_type = row[5] or 0

            display_name = remark or nick_name or alias or username
            is_group = username.endswith("@chatroom") or chat_room_type != 0

            contacts[username] = {
                "username": username,
                "remark": remark,
                "nick_name": nick_name,
                "alias": alias,
                "display_name": display_name,
                "is_group": is_group,
            }

    return contacts


_CONTACTS_CACHE: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}


def get_cached_contacts(vault_dir: Path) -> dict[str, dict[str, Any]]:
    """按 mtime 缓存的联系人与会话列表读取。"""
    c_path = vault_dir / "contact" / "contact.db"
    s_path = vault_dir / "session" / "session.db"
    mtime = 0.0
    for p in (c_path, s_path):
        if p.exists():
            try:
                mtime = max(mtime, p.stat().st_mtime)
            except OSError:
                pass
    key = str(vault_dir.resolve())
    hit = _CONTACTS_CACHE.get(key)
    if hit is not None and hit[0] == mtime and mtime > 0:
        return hit[1]

    contacts = load_contacts(vault_dir)
    if s_path.exists():
        try:
            with wx_store.open_ro_db(s_path, timeout=SQLITE_BUSY_TIMEOUT_SEC) as con:
                cursor = con.execute("PRAGMA table_info(SessionTable)")
                cols = {r[1].lower(): r[1] for r in cursor.fetchall()}
                if "username" in cols:
                    u_col = cols["username"]
                    d_col = (
                        cols.get("display_name")
                        or cols.get("remark")
                        or cols.get("nick_name")
                        or cols.get("last_sender_display_name")
                    )
                    if d_col:
                        for row in con.execute(f"SELECT {u_col}, {d_col} FROM SessionTable"):
                            u = str(row[0] or "")
                            d = str(row[1] or "").strip()
                            if u and d and u not in contacts:
                                contacts[u] = {
                                    "username": u,
                                    "display_name": d,
                                    "is_group": u.endswith("@chatroom"),
                                }
        except Exception:
            pass

    _CONTACTS_CACHE[key] = (mtime, contacts)
    return contacts


def resolve_chat_name(
    chat_id: str,
    vault_dir: Path,
    contacts: dict[str, Any] | None = None,
) -> str:
    """解析会话可读显示名：优先 contact.db 备注/群名，次选 session.db，取不到回退 chat_id。"""
    if contacts is None:
        contacts = get_cached_contacts(vault_dir)
    cinfo = contacts.get(chat_id)
    if cinfo and cinfo.get("display_name"):
        return str(cinfo["display_name"])
    return chat_id


def _resolve_sender_display(
    is_group: bool,
    text: str,
    real_sender_id: Any,
    n2id: dict[int, str],
    chat_id: str,
    chat_display_name: str,
    contacts: dict[str, dict[str, Any]],
) -> tuple[str, str]:
    """Resolve human-readable sender name and strip group sender prefix if present."""
    if is_group:
        match_sender = re.match(r"^([a-zA-Z0-9_\-]+):\n(.*)$", text, re.DOTALL)
        if match_sender:
            sender_user = match_sender.group(1)
            text = match_sender.group(2)
            s_cinfo = contacts.get(sender_user)
            return (s_cinfo.get("display_name", sender_user) if s_cinfo else sender_user), text
        if real_sender_id and int(real_sender_id) in n2id:
            sender_user = n2id[int(real_sender_id)]
            s_cinfo = contacts.get(sender_user)
            return (s_cinfo.get("display_name", sender_user) if s_cinfo else sender_user), text
        return "我", text

    if real_sender_id and int(real_sender_id) in n2id:
        sender_user = n2id[int(real_sender_id)]
        if sender_user == chat_id:
            return chat_display_name, text
        s_cinfo = contacts.get(sender_user)
        return (s_cinfo.get("display_name", sender_user) if s_cinfo else sender_user), text
    if real_sender_id == 0:
        return "我", text
    return (chat_display_name or "我"), text


def fetch_message_context(
    vault_dir: Path,
    chat_id: str,
    target_local_id: int,
    target_ts: int,
    contacts: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """在同一 chat_id 内按 local_id/ts 获取紧邻的前后最多各 2 条消息。"""
    if contacts is None:
        contacts = get_cached_contacts(vault_dir)

    table_md5 = hashlib.md5(chat_id.encode("utf-8")).hexdigest()
    table_name = f"Msg_{table_md5}"
    shards = message_db_paths(vault_dir)

    target_shard = None
    for shard in shards:
        with wx_store.open_ro_db(shard, timeout=SQLITE_BUSY_TIMEOUT_SEC) as con:
            cur = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,))
            if cur.fetchone():
                target_shard = shard
                break

    if not target_shard:
        return [], []

    n2id: dict[int, str] = {}
    with wx_store.open_ro_db(target_shard, timeout=SQLITE_BUSY_TIMEOUT_SEC) as con:
        cur = con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Name2Id'")
        if cur.fetchone():
            for r in con.execute("SELECT rowid, user_name FROM Name2Id"):
                if r[1]:
                    n2id[int(r[0])] = str(r[1])

        is_group = chat_id.endswith("@chatroom")
        chat_info = contacts.get(chat_id)
        chat_display_name = chat_info.get("display_name", chat_id) if chat_info else chat_id

        def _row_to_context_item(row: tuple) -> dict[str, Any]:
            _lid, _srv_id, ltype, rsid, ct, mc, cc = row
            decoded = decode_content(mc, cc)
            _kind, text, _note = map_message_type(ltype, decoded)
            sender_display, text = _resolve_sender_display(
                is_group, text, rsid, n2id, chat_id, chat_display_name, contacts
            )
            if len(text) > 200:
                text = text[:200] + "…"
            return {
                "ts": format_rfc3339(ct),
                "sender": sender_display,
                "text": text,
            }

        q_before = (
            f"SELECT local_id, server_id, local_type, real_sender_id, "
            f"create_time, message_content, compress_content FROM [{table_name}] "
            f"WHERE (create_time < ? OR (create_time = ? AND local_id < ?)) "
            f"ORDER BY create_time DESC, local_id DESC LIMIT 2"
        )
        before_rows = con.execute(q_before, (target_ts, target_ts, target_local_id)).fetchall()
        before = [_row_to_context_item(r) for r in reversed(before_rows)]

        q_after = (
            f"SELECT local_id, server_id, local_type, real_sender_id, "
            f"create_time, message_content, compress_content FROM [{table_name}] "
            f"WHERE (create_time > ? OR (create_time = ? AND local_id > ?)) "
            f"ORDER BY create_time ASC, local_id ASC LIMIT 2"
        )
        after_rows = con.execute(q_after, (target_ts, target_ts, target_local_id)).fetchall()
        after = [_row_to_context_item(r) for r in after_rows]

        return before, after


def is_chat_allowed(
    chat_id: str,
    contact_info: dict[str, Any] | None,
    allowlist: list[str] | None,
    blocklist: list[str] | None,
) -> bool:
    """Checks if a chat is allowed according to allowlist and blocklist."""
    names: set[str] = {chat_id}
    if contact_info:
        for k in ("display_name", "remark", "nick_name", "alias", "username"):
            val = contact_info.get(k)
            if val:
                names.add(str(val))

    if blocklist:
        block_set = set(blocklist)
        if any(n in block_set for n in names):
            return False

    if allowlist:
        allow_set = set(allowlist)
        if not any(n in allow_set for n in names):
            return False

    return True


def _collect_shard_name2id(
    shards: list[Path],
    md5_to_user: dict[str, str],
) -> dict[Path, dict[int, str]]:
    """Collect Name2Id mappings across message shards and enrich md5_to_user."""
    name2id_by_shard: dict[Path, dict[int, str]] = {}
    for shard in shards:
        with wx_store.open_ro_db(shard, timeout=SQLITE_BUSY_TIMEOUT_SEC) as con:
            cursor = con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='Name2Id'")
            n2id: dict[int, str] = {}
            if cursor.fetchone():
                for r in con.execute("SELECT rowid, user_name FROM Name2Id"):
                    rid = int(r[0])
                    uname = str(r[1] or "")
                    if uname:
                        n2id[rid] = uname
                        md5_to_user[hashlib.md5(uname.encode("utf-8")).hexdigest()] = uname
            name2id_by_shard[shard] = n2id
    return name2id_by_shard


def _apply_media_to_message(
    *,
    kind: str,
    decoded: str,
    text: str,
    note: str | None,
    chat_id: str,
    chat_display_name: str,
    local_id: int,
    create_time: int,
    sender_display: str,
    media: dict[str, Any],
    media_filter: str,
    media_chats: set[str] | None,
    ocr_mode: str,
    now_epoch: float,
    hold_epoch: float | None,
) -> tuple[str, str | None, dict[str, Any] | None, float | None]:
    """Inject ready media/OCR into message or hold watermark for pending media."""
    if not media.get("enabled"):
        return text, note, None, hold_epoch

    mkey = f"{chat_id}|{local_id}"
    asset = media["assets"].get(media["index"].get(mkey) or "")
    in_allow_chats = chat_id in media["allow_chats"]
    if kind in ("image", "video") and in_allow_chats:
        note = media_note(asset, kind=kind)

    chat_in_filter = media_chats is None or chat_id in media_chats
    allow_kind_media = (
        (media_filter == "all" and kind in ("image", "video"))
        or (media_filter == "image" and kind == "image")
        or (media_filter == "video" and kind == "video")
    )

    if asset and asset.get("state") == "ready" and in_allow_chats and chat_in_filter and allow_kind_media:
        anchor = dict(media.get("anchors", {}).get(mkey) or asset.get("anchor") or {})
        anchor.update({
            "chat_id": chat_id,
            "chat_name": chat_display_name,
            "local_id": int(local_id),
            "ts": int(create_time),
            "sender": sender_display,
        })
        asset_kind = asset.get("kind")
        if asset_kind in ("image", "video"):
            media_obj = wx_contract.build_media_object(
                asset=asset, kind=asset_kind, anchor=anchor, ocr_mode=ocr_mode,
            )
            if asset_kind == "image":
                text = "" if ocr_mode == "none" else wx_contract.ocr_projection(asset, max_chars=2000)
            return text, note, media_obj, hold_epoch
        if media.get("inject_into_text"):
            head = str(asset.get("text_head") or "")[: media["max_chars"]]
            if head:
                text = head if not text else f"{text}\n\n{head}"
        return text, note, None, hold_epoch

    if not in_allow_chats or create_time <= now_epoch - media["pending_window"]:
        return text, note, None, hold_epoch

    should_hold = False
    if kind == "file":
        mm = re.search(r"<md5>([0-9a-f]{32})</md5>", decoded or "")
        if mm:
            settled = (media["assets"].get(mm.group(1).lower()) or {}).get("state") in ("ready", "skipped", "failed")
            if not settled:
                mext = re.search(r"<fileext>(.*?)</fileext>", decoded or "")
                ext = re.sub(r"[^a-z0-9]", "", (mext.group(1) if mext else "").lower())
                mlen = re.search(r"<totallen>(\d+)</totallen>", decoded or "")
                size = int(mlen.group(1)) if mlen else 0
                should_hold = (
                    (not media["skip_ext"] or ext not in media["skip_ext"])
                    and (not media["allow_ext"] or ext in media["allow_ext"])
                    and (not media["max_bytes"] or not size or size <= media["max_bytes"])
                )
    elif kind == "voice" and media.get("voice"):
        should_hold = not (asset and asset.get("state") == "ready")
    elif kind in ("image", "video") and media.get(kind):
        should_hold = not (asset and asset.get("state") in ("ready", "skipped", "failed"))

    if should_hold and (hold_epoch is None or create_time < hold_epoch):
        hold_epoch = create_time
    return text, note, None, hold_epoch


def _build_export_response(
    all_candidates: list[dict[str, Any]],
    chat_meta: dict[str, dict[str, Any]],
    since_epoch: float,
    to_epoch: float,
    limit: int,
    cursor_tuple: tuple[int, str, int] | None,
    hold_epoch: float | None,
    ocr_mode: str,
) -> dict[str, Any]:
    """Sort, paginate, group into chats, and compute manifest/watermark/stats."""
    all_candidates.sort(key=lambda x: (x["ts"], x["chat_id"], x["local_id"]))

    if cursor_tuple is not None:
        c_ts, c_chat, c_lid = cursor_tuple
        all_candidates = [
            c for c in all_candidates
            if (c["ts"], c["chat_id"], c["local_id"]) > (c_ts, c_chat, c_lid)
        ]

    truncated = False
    next_cursor: str | None = None
    if limit > 0 and len(all_candidates) > limit:
        truncated = True
        served_candidates = all_candidates[:limit]
        last_served = served_candidates[-1]
        next_cursor = encode_cursor(last_served["ts"], last_served["chat_id"], last_served["local_id"])
    else:
        served_candidates = all_candidates

    chats_data: dict[str, dict[str, Any]] = {}
    for item in served_candidates:
        cid = item["chat_id"]
        if cid not in chats_data:
            meta = chat_meta.get(cid, {"name": cid, "kind": "single"})
            chats_data[cid] = {
                "chat_id": cid, "name": meta["name"], "kind": meta["kind"], "messages": [],
            }
        chats_data[cid]["messages"].append(item["msg_dict"])

    chats_list: list[dict[str, Any]] = []
    for chat_id in sorted(chats_data.keys()):
        chat_item = chats_data[chat_id]
        chat_item["messages"].sort(key=lambda m: m["ts"])
        chats_list.append(chat_item)

    manifest_sha256 = hashlib.sha256(canonical_json_bytes(chats_list)).hexdigest()
    total_served_count = len(served_candidates)

    if next_cursor is not None:
        watermark_epoch = since_epoch
    else:
        max_message_time = max((c["ts"] for c in served_candidates), default=since_epoch)
        watermark_epoch = max_message_time if total_served_count > 0 else to_epoch
        if hold_epoch is not None:
            watermark_epoch = min(watermark_epoch, hold_epoch - 1.0)

    media_included_count = 0
    ocr_chars_count = 0
    for c in chats_list:
        for m in c.get("messages", []):
            m_obj = m.get("media")
            if m_obj is not None:
                media_included_count += 1
            if ocr_mode == "full":
                ocr_info = m_obj.get("ocr") if m_obj else None
                if isinstance(ocr_info, dict) and ocr_info.get("text"):
                    ocr_chars_count += len(str(ocr_info["text"]))
            elif ocr_mode == "head" and m.get("kind") == "image" and m.get("text"):
                ocr_chars_count += len(str(m["text"]))

    return {
        "exported_at": format_rfc3339(time.time()),
        "range": {"from": format_rfc3339(since_epoch), "to": format_rfc3339(to_epoch)},
        "watermark": format_rfc3339(watermark_epoch),
        "next_cursor": next_cursor,
        "chats": chats_list,
        "manifest": {"sha256": manifest_sha256, "message_count": total_served_count},
        "payload_stats": {
            "messages": total_served_count,
            "media_included": media_included_count,
            "ocr_chars": ocr_chars_count if ocr_mode != "none" else 0,
            "truncated": truncated,
        },
    }


def export_wechat_data(
    vault_dir: Path,
    since_epoch: float,
    to_epoch: float,
    allowlist: list[str] | None = None,
    blocklist: list[str] | None = None,
    server_context: dict[str, Any] | None = None,
    media_filter: str = "all",
    media_chats: set[str] | None = None,
    ocr_mode: str = "head",
    limit: int = 0,
    cursor_tuple: tuple[int, str, int] | None = None,
) -> dict[str, Any]:
    """Exports decrypted WeChat messages within the specified time range."""
    contacts = get_cached_contacts(vault_dir)
    now_epoch = time.time()
    media = load_media_context(server_context)
    hold_epoch: float | None = None

    md5_to_user = {hashlib.md5(u.encode("utf-8")).hexdigest(): u for u in contacts}
    shards = message_db_paths(vault_dir)
    name2id_by_shard = _collect_shard_name2id(shards, md5_to_user)

    all_candidates: list[dict[str, Any]] = []
    chat_meta: dict[str, dict[str, Any]] = {}

    for shard in shards:
        n2id = name2id_by_shard.get(shard, {})
        with wx_store.open_ro_db(shard, timeout=SQLITE_BUSY_TIMEOUT_SEC) as con:
            tables = [
                r[0]
                for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
                ).fetchall()
            ]
            for table in tables:
                chat_id = md5_to_user.get(table[4:]) or table
                contact_info = contacts.get(chat_id)
                if not is_chat_allowed(chat_id, contact_info, allowlist, blocklist):
                    continue

                is_group = contact_info.get("is_group", False) if contact_info else chat_id.endswith("@chatroom")
                chat_display_name = contact_info.get("display_name", chat_id) if contact_info else chat_id
                if chat_id not in chat_meta:
                    chat_meta[chat_id] = {
                        "name": chat_display_name,
                        "kind": "group" if is_group else "single",
                    }

                query = (
                    f"SELECT local_id, server_id, local_type, real_sender_id, "
                    f"create_time, message_content, compress_content FROM [{table}] "
                    f"WHERE create_time >= ? AND create_time <= ? ORDER BY create_time"
                )
                rows = con.execute(query, (int(since_epoch), int(to_epoch))).fetchall()
                for row in rows:
                    local_id, _server_id, local_type, real_sender_id, create_time, msg_content, comp_content = row
                    decoded = decode_content(msg_content, comp_content)
                    kind, text, note = map_message_type(local_type, decoded)
                    sender_display, text = _resolve_sender_display(
                        is_group, text, real_sender_id, n2id, chat_id, chat_display_name, contacts
                    )
                    text, note, media_obj, hold_epoch = _apply_media_to_message(
                        kind=kind, decoded=decoded, text=text, note=note,
                        chat_id=chat_id, chat_display_name=chat_display_name,
                        local_id=int(local_id), create_time=int(create_time),
                        sender_display=sender_display, media=media,
                        media_filter=media_filter, media_chats=media_chats,
                        ocr_mode=ocr_mode, now_epoch=now_epoch, hold_epoch=hold_epoch,
                    )
                    msg_dict: dict[str, Any] = {
                        "ts": format_rfc3339(create_time),
                        "sender": sender_display,
                        "kind": kind,
                        "text": text,
                        "note": note,
                    }
                    if media_obj is not None:
                        msg_dict["media"] = media_obj
                    all_candidates.append({
                        "ts": int(create_time),
                        "chat_id": chat_id,
                        "local_id": int(local_id),
                        "msg_dict": msg_dict,
                    })

    return _build_export_response(
        all_candidates=all_candidates,
        chat_meta=chat_meta,
        since_epoch=since_epoch,
        to_epoch=to_epoch,
        limit=limit,
        cursor_tuple=cursor_tuple,
        hold_epoch=hold_epoch,
        ocr_mode=ocr_mode,
    )


def generate_rolling_snapshot(
    config_path: Path | str | None = None,
    output_path: Path | str | None = None,
    window_hours: float = 6.0,
    lock_path: Path | str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Generates a pre-aggregated 6-hour export snapshot and writes it atomically.

    Returns ``(status, payload)`` where status is SNAPSHOT_OK (payload is the
    export result), SNAPSHOT_SKIP_LOCKED (another run holds the lock) or
    SNAPSHOT_SKIP_VAULT_NOT_READY (no decrypted messages yet); payload is None
    for both skips. Real failures (corrupt config, export/write errors) raise,
    so callers cannot mistake them for a benign skip.
    """
    default_cfg = MEDIA_VAULT_ROOT / "config" / "export_service.json"
    cfg_file = Path(config_path or default_cfg).expanduser()
    cfg: dict[str, Any] = {}
    if cfg_file.is_file():
        try:
            with open(cfg_file, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except Exception as e:
            # A corrupt config must fail the worker instead of silently falling
            # back to default paths (which would publish from/skip for the wrong
            # vault and look like a benign skip).
            raise RuntimeError(f"Failed to load config {cfg_file}: {e}") from e
        if not isinstance(cfg, dict):
            raise RuntimeError(f"Config file must contain a JSON object: {cfg_file}")

    out_file = Path(output_path or cfg.get("snapshot_path") or DEFAULT_SNAPSHOT_PATH).expanduser()
    out_file.parent.mkdir(parents=True, exist_ok=True)

    # Concurrency control via file lock
    lpath = Path(lock_path or cfg.get("snapshot_lock") or DEFAULT_SNAPSHOT_LOCK).expanduser()
    lpath.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(lpath), os.O_CREAT | os.O_RDWR)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except (BlockingIOError, OSError):
        sys.stderr.write(f"[INFO] Another snapshot generation is in progress (lock {lpath}), skipping.\n")
        os.close(lock_fd)
        return SNAPSHOT_SKIP_LOCKED, None

    try:
        vault_dir = Path(cfg.get("vault_dir", "~/.local/share/wechat-vault/decrypted/current")).expanduser()
        if not (vault_dir / "message").is_dir():
            sys.stderr.write(
                f"[WARN] Vault not ready: decrypted message dir not found "
                f"({vault_dir / 'message'}), skipping.\n"
            )
            return SNAPSHOT_SKIP_VAULT_NOT_READY, None

        now_epoch = time.time()
        to_epoch = now_epoch
        since_epoch = now_epoch - float(window_hours) * 3600.0

        allowlist = cfg.get("allowlist", [])
        blocklist = cfg.get("blocklist", [])

        # Reuse the repo's current export implementation (pagination/watermark/media
        # semantics) instead of re-implementing the export path here.
        result = export_wechat_data(
            vault_dir=vault_dir,
            since_epoch=since_epoch,
            to_epoch=to_epoch,
            allowlist=allowlist,
            blocklist=blocklist,
            server_context=cfg,
            media_filter="image",
            ocr_mode="none",
            limit=0,
            cursor_tuple=None,
        )

        # Byte-compatible schema plus staleness tracking fields
        gen_rfc = format_rfc3339(now_epoch)
        since_rfc = format_rfc3339(since_epoch)
        to_rfc = format_rfc3339(to_epoch)

        # Place generated_at, since, to at top for fast header inspection
        enriched_result = {
            "generated_at": gen_rfc,
            "since": since_rfc,
            "to": to_rfc,
            **result,
        }

        body_bytes = json.dumps(enriched_result, ensure_ascii=False, indent=2).encode("utf-8")

        # Atomic write: temp file in same directory + replace
        tmp_file = out_file.parent / f".tmp_{out_file.name}_{os.getpid()}_{int(now_epoch)}"
        with open(tmp_file, "wb") as f:
            f.write(body_bytes)
            f.flush()
            os.fsync(f.fileno())

        os.replace(tmp_file, out_file)
        sys.stderr.write(
            f"[INFO] Rolling snapshot generated at {out_file} "
            f"(size={len(body_bytes)} bytes, messages={result['payload_stats']['messages']}, "
            f"window={window_hours}h, generated_at={gen_rfc})\n"
        )
        return SNAPSHOT_OK, result
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
            os.close(lock_fd)
        except OSError:
            pass


class WeChatExportHandler(BaseHTTPRequestHandler):
    """HTTP request handler for WeChat export API."""

    # StreamRequestHandler.setup() applies this to the accepted socket via
    # self.connection.settimeout(self.timeout). It bounds each blocking socket
    # operation, not the whole request, so long chunked exports are unaffected.
    timeout = CLIENT_SOCKET_TIMEOUT_SEC

    def __init__(self, *args: Any, server_context: dict[str, Any] | None = None, **kwargs: Any) -> None:
        self.server_context = server_context or {}
        super().__init__(*args, **kwargs)

    def log_message(self, format: str, *args: Any) -> None:
        """Custom log message formatting.

        Includes the client address so journal logs can distinguish the local
        docker container (172.x) from tailnet peers (100.x). The address is read
        defensively: logging must never raise and abort request handling, and
        client_address may be unavailable in very early error paths.
        Never logs Authorization headers or tokens.
        """
        try:
            addr = self.client_address
            source = f"{addr[0]}:{addr[1]}"
        except Exception:
            source = "-"
        try:
            message = format % args
        except Exception:
            message = format
        try:
            sys.stderr.write(f"[{self.log_date_time_string()}] [{source}] {message}\n")
        except Exception:
            pass

    def send_json(self, status_code: int, data: dict[str, Any]) -> None:
        """Send a JSON HTTP response."""
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def write_chunk(self, data: bytes) -> None:
        """Writes a chunk in HTTP chunked transfer coding."""
        if not data:
            return
        self.wfile.write(f"{len(data):X}\r\n".encode("ascii"))
        self.wfile.write(data)
        self.wfile.write(b"\r\n")
        self.wfile.flush()

    def end_chunked(self) -> None:
        """Writes the final empty chunk terminating chunked transfer coding."""
        self.wfile.write(b"0\r\n\r\n")
        self.wfile.flush()

    def check_auth(self) -> bool:
        """Validates Bearer token in Authorization header when auth is enabled.

        Auth is disabled only when the operator explicitly starts with
        ``--insecure-no-auth`` (and no token). In that case any request passes,
        which is intentionally fail-open but gated behind an explicit opt-in flag.
        """
        if not self.server_context.get("auth_enabled", True):
            return True
        expected_token = self.server_context.get("token")
        if not expected_token:
            # Defensive: auth_enabled without a token must never silently pass.
            return False
        auth_header = self.headers.get("Authorization", "")
        parts = auth_header.strip().split()
        if (
            len(parts) == 2
            and parts[0].lower() == "bearer"
            and hmac.compare_digest(parts[1].encode("utf-8"), expected_token.encode("utf-8"))
        ):
            return True
        return False

    def _vault_dir(self) -> Path:
        """Resolve configured decrypted vault directory."""
        return Path(
            self.server_context.get(
                "vault_dir", "~/.local/share/wechat-vault/decrypted/current"
            )
        ).expanduser()

    def _require_auth(self) -> bool:
        """Send 401 and return False if request fails Bearer auth."""
        if not self.check_auth():
            self.send_json(401, {"error": "Unauthorized"})
            return False
        return True

    def do_GET(self) -> None:
        """Route GET requests to per-endpoint handlers."""
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")
        query = parse_qs(parsed.query)

        if path in ("/health", "/api/wechat/health"):
            self._handle_health()
            return
        if path == "/api/wechat/status":
            self._handle_status(query)
            return
        if path == "/api/wechat/storage":
            self._handle_storage(query)
            return
        if path == "/api/wechat/favorites":
            self._handle_favorites(query)
            return
        if path == "/api/wechat/announcements":
            self._handle_announcements(query)
            return
        if path == "/api/wechat/sns/notifications":
            self._handle_sns_notifications(query)
            return
        if path == "/api/health/briefing":
            self._handle_health_briefing()
            return
        if path == "/api/wechat/export/rolling":
            self._handle_rolling_export()
            return
        if path == "/api/wechat/export":
            self._handle_export(query)
            return
        if path == "/api/wechat/media":
            self._handle_media_search(query)
            return

        m_media_file = re.fullmatch(r"^/api/wechat/media/([0-9a-f]{32})/([^/]+)$", path)
        if m_media_file:
            self._handle_media_file(m_media_file.group(1).lower(), m_media_file.group(2))
            return

        self.send_json(404, {"error": "Not Found"})

    def _handle_health(self) -> None:
        """Unauthenticated liveness probe with additive source freshness fields."""
        payload: dict[str, Any] = {"status": "ok"}
        try:
            payload.update(get_source_freshness(self._vault_dir(), self.server_context))
        except Exception as e:  # never fail the liveness probe
            self.log_message("health freshness probe failed: %s", e)
            payload.update({
                "published_at": None,
                "source_max_ts": None,
                "source_rows": 0,
                "source_status": "stale",
            })
        self.send_json(200, payload)

    def _handle_status(self, query: dict[str, list[str]]) -> None:
        """Serve detailed read-only vault diagnostics (Bearer auth required)."""
        if not self._require_auth():
            return
        qc_raw = (query.get("quick_check", ["0"])[0] or "0").strip().lower()
        quick_check = qc_raw in ("1", "true", "yes")
        stale_raw = query.get("stale_after_sec", ["3600"])[0]
        try:
            stale_after_sec = max(60, min(86400 * 30, int(stale_raw)))
        except (TypeError, ValueError):
            stale_after_sec = 3600
        try:
            report = wx_doctor.run_doctor(
                self._vault_dir(),
                quick_check=quick_check,
                stale_after_sec=stale_after_sec,
            )
            self.send_json(200, report)
        except Exception as e:
            self.send_json(500, {"error": f"Failed to run status check: {e}"})

    def _handle_storage(self, query: dict[str, list[str]]) -> None:
        """Serve read-only vault storage usage summary (Bearer auth required)."""
        if not self._require_auth():
            return
        top_raw = query.get("top", ["10"])[0]
        try:
            top_n = max(1, min(50, int(top_raw)))
        except (TypeError, ValueError):
            top_n = 10
        try:
            summary = wx_storage_audit.audit_storage(self._vault_dir(), top_n=top_n)
            self.send_json(200, summary)
        except Exception as e:
            self.send_json(500, {"error": f"Failed to audit storage: {e}"})

    def _parse_bounded_limit(self, query: dict[str, list[str]], default: int = 30, maximum: int = 100) -> int:
        raw = query.get("limit", [str(default)])[0]
        try:
            return max(1, min(maximum, int(raw)))
        except (TypeError, ValueError):
            return default

    def _handle_favorites(self, query: dict[str, list[str]]) -> None:
        """Serve read-only WeChat favorites (Bearer auth required)."""
        if not self._require_auth():
            return
        q = (query.get("query", [""])[0] or "").strip()
        limit = self._parse_bounded_limit(query)
        try:
            self.send_json(200, wx_extras.query_favorites(self._vault_dir(), query=q, limit=limit))
        except Exception as e:
            self.send_json(500, {"error": f"Failed to query favorites: {e}"})

    def _handle_announcements(self, query: dict[str, list[str]]) -> None:
        """Serve read-only group announcements (Bearer auth required)."""
        if not self._require_auth():
            return
        chat_id = (query.get("chat_id", [""])[0] or "").strip()
        q = (query.get("query", [""])[0] or "").strip()
        limit = self._parse_bounded_limit(query)
        try:
            self.send_json(
                200,
                wx_extras.query_group_announcements(
                    self._vault_dir(), chat_id=chat_id, query=q, limit=limit
                ),
            )
        except Exception as e:
            self.send_json(500, {"error": f"Failed to query announcements: {e}"})

    def _handle_sns_notifications(self, query: dict[str, list[str]]) -> None:
        """Serve read-only Moments interaction notifications (Bearer auth required)."""
        if not self._require_auth():
            return
        q = (query.get("query", [""])[0] or "").strip()
        limit = self._parse_bounded_limit(query)
        try:
            self.send_json(
                200,
                wx_extras.query_sns_notifications(self._vault_dir(), query=q, limit=limit),
            )
        except Exception as e:
            self.send_json(500, {"error": f"Failed to query sns notifications: {e}"})

    def _handle_health_briefing(self) -> None:
        """Serve host health briefing snapshot (Bearer auth required)."""
        if not self._require_auth():
            return
        briefing_path = Path(
            self.server_context.get("briefing_path") or DEFAULT_BRIEFING_PATH
        ).expanduser()
        try:
            with open(briefing_path, "r", encoding="utf-8") as f:
                briefing = json.load(f)
            self.send_json(200, briefing)
        except FileNotFoundError:
            self.send_json(503, {"error": "Briefing snapshot not available yet"})
        except (OSError, ValueError) as e:
            self.send_json(500, {"error": f"Failed to read briefing snapshot: {e}"})

    def _handle_rolling_export(self) -> None:
        """Stream pre-computed rolling export snapshot (Bearer auth required)."""
        if not self._require_auth():
            return
        snapshot_path = Path(
            self.server_context.get("snapshot_path") or DEFAULT_SNAPSHOT_PATH
        ).expanduser()
        if not snapshot_path.is_file():
            self.send_json(503, {
                "error": {
                    "code": "snapshot_unavailable",
                    "message": "Rolling export snapshot not available yet",
                    "path": str(snapshot_path),
                }
            })
            return

        try:
            file_size = snapshot_path.stat().st_size
            header_gen_at = None
            with open(snapshot_path, "rb") as f:
                header_chunk = f.read(2048)
                m = re.search(rb'"generated_at":\s*"([^"]+)"', header_chunk)
                if m:
                    header_gen_at = m.group(1).decode("utf-8")

            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(file_size))
            if header_gen_at:
                self.send_header("X-Snapshot-Generated-At", header_gen_at)
            self.end_headers()

            with open(snapshot_path, "rb") as f:
                shutil.copyfileobj(f, self.wfile, length=65536)
        except Exception as e:
            self.send_json(500, {"error": f"Failed to stream rolling snapshot: {e}"})

    def _send_ndjson_export(self, result: dict[str, Any]) -> None:
        """Stream export payload as chunked NDJSON rows."""
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()

        manifest_row = {
            "type": "manifest",
            "exported_at": result["exported_at"],
            "range": result["range"],
            "watermark": result["watermark"],
            "manifest": result["manifest"],
        }
        self.write_chunk(json.dumps(manifest_row, ensure_ascii=False).encode("utf-8") + b"\n")

        for chat in result.get("chats", []):
            cid = chat.get("chat_id") or chat.get("name")
            chat_row = {
                "type": "chat",
                "chat_id": cid,
                "name": chat["name"],
                "kind": chat["kind"],
            }
            self.write_chunk(json.dumps(chat_row, ensure_ascii=False).encode("utf-8") + b"\n")
            for msg in chat.get("messages", []):
                msg_row = dict(msg)
                msg_row["type"] = "message"
                msg_row["chat_id"] = cid
                self.write_chunk(json.dumps(msg_row, ensure_ascii=False).encode("utf-8") + b"\n")

        end_row = {
            "type": "end",
            "next_cursor": result["next_cursor"],
            "payload_stats": result["payload_stats"],
        }
        self.write_chunk(json.dumps(end_row, ensure_ascii=False).encode("utf-8") + b"\n")
        self.end_chunked()

    def _handle_export(self, query: dict[str, list[str]]) -> None:
        """Export messages within a time range as JSON or chunked NDJSON."""
        if not self._require_auth():
            return

        now = time.time()
        since_val = query.get("since", [None])[0]
        to_val = query.get("to", [None])[0]

        media_param = query.get("media", ["all"])[0]
        if media_param not in ("none", "image", "video", "all"):
            self.send_json(400, {
                "error": {
                    "code": "invalid_param",
                    "message": f"Invalid media parameter: {media_param!r}",
                    "hint": "media ∈ none|image|video|all",
                }
            })
            return

        ocr_param = query.get("ocr", ["head"])[0]
        if ocr_param not in ("none", "head", "full"):
            self.send_json(400, {
                "error": {
                    "code": "invalid_param",
                    "message": f"Invalid ocr parameter: {ocr_param!r}",
                    "hint": "ocr ∈ none|head|full",
                }
            })
            return

        format_param = query.get("format", ["json"])[0]
        if format_param not in ("json", "ndjson"):
            self.send_json(400, {
                "error": {
                    "code": "invalid_param",
                    "message": f"Invalid format parameter: {format_param!r}",
                    "hint": "format ∈ json|ndjson",
                }
            })
            return

        limit_val = query.get("limit", [None])[0]
        limit = 0
        if limit_val is not None:
            try:
                limit = int(limit_val)
                if limit < 0:
                    raise ValueError()
            except ValueError:
                self.send_json(400, {
                    "error": {
                        "code": "invalid_param",
                        "message": f"Invalid limit parameter: {limit_val!r}",
                        "hint": "limit must be a non-negative integer (0 = unlimited)",
                    }
                })
                return

        cursor_val = query.get("cursor", [None])[0]
        cursor_tuple: tuple[int, str, int] | None = None
        if cursor_val is not None:
            try:
                cursor_tuple = parse_cursor(cursor_val)
            except ValueError as e:
                self.send_json(400, {
                    "error": {
                        "code": "invalid_cursor",
                        "message": f"Invalid cursor: {e}",
                        "hint": "cursor must be base64url-encoded JSON {'ts':int,'chat_id':str,'local_id':int}",
                    }
                })
                return

        media_chats_val = query.get("media_chats", [None])[0]
        media_chats_set: set[str] | None = None
        if media_chats_val is not None:
            media_chats_set = {c.strip() for c in media_chats_val.split(",") if c.strip()}

        try:
            since_epoch = parse_time_param(since_val, default_epoch=now - 86400.0)
            to_epoch = parse_time_param(to_val, default_epoch=now)
        except ValueError as e:
            self.send_json(400, {"error": str(e)})
            return

        try:
            result = export_wechat_data(
                vault_dir=self._vault_dir(),
                since_epoch=since_epoch,
                to_epoch=to_epoch,
                allowlist=self.server_context.get("allowlist", []),
                blocklist=self.server_context.get("blocklist", []),
                server_context=self.server_context,
                media_filter=media_param,
                media_chats=media_chats_set,
                ocr_mode=ocr_param,
                limit=limit,
                cursor_tuple=cursor_tuple,
            )
            if format_param == "ndjson":
                self._send_ndjson_export(result)
            else:
                self.send_json(200, result)
        except Exception as e:
            self.send_json(500, {"error": str(e)})
        finally:
            trim_memory_if_possible()

    def _build_media_search_item(
        self,
        asset: dict[str, Any],
        anchor: dict[str, Any],
        m_chat: str,
        vault_dir: Path,
        contacts: dict[str, Any],
        allowlist: list[str],
        blocklist: list[str],
        target_kinds: set[str],
        chat_id: str,
        since_ts: float,
        until_ts: float,
        quality: str,
        q: str,
    ) -> dict[str, Any] | None:
        """Filter a single media asset against search criteria and format response item."""
        if not asset or asset.get("state") != "ready":
            return None
        akind = asset.get("kind")
        if akind not in target_kinds:
            return None
        if not m_chat:
            return None
        if not is_chat_allowed(m_chat, contacts.get(m_chat), allowlist, blocklist):
            return None
        if chat_id and m_chat != chat_id:
            return None
        ts = int(anchor.get("ts") or asset.get("create_time") or 0)
        if ts < since_ts or ts > until_ts:
            return None
        if quality and asset.get("quality") != quality:
            return None
        ocr_dict = asset.get("ocr") or {}
        if q and q.lower() not in str(ocr_dict.get("text") or "").lower():
            return None

        anchor["chat_id"] = m_chat
        anchor["chat_name"] = resolve_chat_name(m_chat, vault_dir, contacts)
        aid = asset.get("md5") or asset.get("asset_id") or ""
        fmt = asset.get("format", "jpg" if akind == "image" else "mp4")
        item: dict[str, Any] = {
            "asset_id": aid,
            "anchor": anchor,
            "format": fmt,
            "width": asset.get("width"),
            "height": asset.get("height"),
            "bytes": int(asset.get("bytes") or 0),
            "url": asset.get("url") or f"/api/wechat/media/{aid}/{akind}.{fmt}",
        }
        if akind == "image":
            item["quality"] = asset.get("quality", "full")
            item["ocr"] = ocr_dict
        elif akind == "video":
            item["duration_s"] = asset.get("duration_s")
            item["poster"] = (
                asset.get("poster")
                or (f"/api/wechat/media/{aid}/thumb.jpg" if asset.get("thumb") else None)
            )
        return item

    def _handle_media_search(self, query: dict[str, list[str]]) -> None:
        """Search indexed images and videos in the media ledger."""
        if not self._require_auth():
            return

        q = query.get("q", [""])[0].strip()
        chat_id = query.get("chat_id", [""])[0].strip()
        since_val = query.get("since", [None])[0]
        until_val = query.get("until", [None])[0]
        quality = query.get("quality", [""])[0].strip()
        kind_val = query.get("kind", ["image,video"])[0].strip()
        target_kinds = {k.strip() for k in kind_val.split(",") if k.strip()} or {"image", "video"}
        include_val = query.get("include", [""])[0].strip()
        include_context = "context" in [x.strip() for x in include_val.split(",") if x.strip()]

        limit_val = query.get("limit", [None])[0]
        offset_val = query.get("offset", ["0"])[0]
        max_limit = 50 if include_context else 100
        try:
            limit = min(max(1, int(limit_val) if limit_val is not None else 20), max_limit)
            offset = max(0, int(offset_val))
        except ValueError:
            self.send_json(400, {"error": "Invalid limit or offset parameter"})
            return

        try:
            since_ts = parse_time_param(since_val, default_epoch=0.0) if since_val else 0.0
            until_ts = parse_time_param(until_val, default_epoch=float("inf")) if until_val else float("inf")
        except ValueError as e:
            self.send_json(400, {"error": str(e)})
            return

        vault_dir = self._vault_dir()
        contacts = get_cached_contacts(vault_dir)
        allowlist = self.server_context.get("allowlist", [])
        blocklist = self.server_context.get("blocklist", [])

        _vroot, _pol_path, ledger_path = get_media_paths(self.server_context)
        ledger = load_json_cached(ledger_path)
        assets = ledger.get("assets") or {}
        by_message = ledger.get("by_message") or {}
        anchors_map = ledger.get("anchors") or {}

        matches: list[dict[str, Any]] = []
        seen_instances: set[str] = set()

        for mkey, aid in by_message.items():
            seen_instances.add(mkey)
            asset = assets.get(aid or "")
            if not asset:
                continue
            anchor = dict(anchors_map.get(mkey) or asset.get("anchor") or {})
            m_chat = anchor.get("chat_id") or (mkey.split("|")[0] if "|" in mkey else "")
            if "|" in mkey and "local_id" not in anchor:
                try:
                    anchor["local_id"] = int(mkey.split("|")[1])
                except (ValueError, IndexError):
                    pass
            anchor.setdefault("ts", int(anchor.get("ts") or asset.get("create_time") or 0))
            anchor.setdefault("sender", "我")
            item = self._build_media_search_item(
                asset, anchor, m_chat, vault_dir, contacts, allowlist, blocklist,
                target_kinds, chat_id, since_ts, until_ts, quality, q,
            )
            if item is not None:
                matches.append(item)

        for _aid, asset in assets.items():
            if not asset:
                continue
            anchor = dict(asset.get("anchor") or {})
            m_chat = anchor.get("chat_id", "")
            mkey = f"{m_chat}|{anchor.get('local_id', 0)}"
            if mkey in seen_instances:
                continue
            item = self._build_media_search_item(
                asset, anchor, m_chat, vault_dir, contacts, allowlist, blocklist,
                target_kinds, chat_id, since_ts, until_ts, quality, q,
            )
            if item is not None:
                matches.append(item)

        matches.sort(
            key=lambda x: (
                int(x["anchor"].get("ts") or 0),
                int(x["anchor"].get("local_id") or 0),
            ),
            reverse=True,
        )

        paged = matches[offset: offset + limit]
        if include_context:
            for item in paged:
                anc = item["anchor"]
                before, after = fetch_message_context(
                    vault_dir=vault_dir,
                    chat_id=anc["chat_id"],
                    target_local_id=int(anc["local_id"]),
                    target_ts=int(anc["ts"]),
                    contacts=contacts,
                )
                item["context"] = {"before": before, "after": after}

        self.send_json(200, {
            "items": paged,
            "total": len(matches),
            "limit": limit,
            "offset": offset,
        })

    def _handle_media_file(self, asset_id: str, filename: str) -> None:
        """Serve a materialized media asset with ETag and HTTP Range support."""
        if not self._require_auth():
            return

        ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext not in ALLOWED_MEDIA_EXTS or not re.fullmatch(r"^[a-zA-Z0-9_.-]+$", filename):
            self.send_json(400, {"error": "Invalid filename or extension"})
            return

        vault_dir = self._vault_dir()
        blocklist = self.server_context.get("blocklist", [])
        allowlist = self.server_context.get("allowlist", [])
        contacts = get_cached_contacts(vault_dir)

        _vroot, _pol_path, ledger_path = get_media_paths(self.server_context)
        ledger = load_json_cached(ledger_path)
        assets = ledger.get("assets") or {}
        by_message = ledger.get("by_message") or {}
        anchors_map = ledger.get("anchors") or {}

        # 安全校验：若所属会话均被 blocklist 屏蔽或未在白名单，拒绝访问
        associated_chats = set()
        for mkey, aid in by_message.items():
            if aid == asset_id and "|" in mkey:
                associated_chats.add(mkey.split("|")[0])
        for _mkey, anc in anchors_map.items():
            if anc.get("asset_id") == asset_id and anc.get("chat_id"):
                associated_chats.add(anc["chat_id"])
        if asset_id in assets and assets[asset_id].get("anchor", {}).get("chat_id"):
            associated_chats.add(assets[asset_id]["anchor"]["chat_id"])

        if associated_chats and not any(
            is_chat_allowed(c, contacts.get(c), allowlist, blocklist) for c in associated_chats
        ):
            self.send_json(404, {"error": "Not Found"})
            return

        vroot_media = (_vroot / "media").resolve()
        target_path = (vroot_media / asset_id / filename).resolve()
        try:
            target_path.relative_to(vroot_media)
        except ValueError:
            self.send_json(403, {"error": "Forbidden: path traversal detected"})
            return

        if not target_path.is_file():
            asset_dir = (vroot_media / asset_id).resolve()
            if asset_dir.is_dir():
                cands = [
                    p for p in asset_dir.iterdir()
                    if p.is_file() and p.suffix.lstrip(".").lower() in ALLOWED_MEDIA_EXTS
                ]
                if cands:
                    target_path = cands[0]
                    ext = target_path.suffix.lstrip(".").lower()
        if not target_path.is_file():
            self.send_json(404, {"error": "Not Found"})
            return

        file_size = target_path.stat().st_size
        sha256 = (assets.get(asset_id) or {}).get("sha256")
        if not sha256:
            try:
                h = hashlib.sha256()
                with open(target_path, "rb") as f:
                    while chunk := f.read(65536):
                        h.update(chunk)
                sha256 = h.hexdigest()
            except OSError:
                self.send_json(500, {"error": "Failed to read media file"})
                return

        etag_header = f'"{sha256}"'
        if_none_match = self.headers.get("If-None-Match", "").strip()
        if if_none_match:
            client_tags = [t.strip(' "') for t in if_none_match.split(",")]
            if sha256 in client_tags:
                self.send_response(304)
                self.send_header("ETag", etag_header)
                self.end_headers()
                return

        content_types = {
            "jpg": "image/jpeg",
            "jpeg": "image/jpeg",
            "png": "image/png",
            "gif": "image/gif",
            "webp": "image/webp",
            "mp4": "video/mp4",
            "mov": "video/quicktime",
        }
        ct = content_types.get(ext, "application/octet-stream")
        is_video = ext in ("mp4", "mov")

        def _stream_file_range(start_byte: int, end_byte: int) -> None:
            try:
                with open(target_path, "rb") as f:
                    f.seek(start_byte)
                    to_send = end_byte - start_byte + 1
                    while to_send > 0:
                        buf = f.read(min(65536, to_send))
                        if not buf:
                            break
                        self.wfile.write(buf)
                        to_send -= len(buf)
            finally:
                trim_memory_if_possible()

        def _send_full_file() -> None:
            self.send_response(200)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Length", str(file_size))
            if is_video:
                self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag_header)
            self.end_headers()
            _stream_file_range(0, file_size - 1)

        range_header = self.headers.get("Range", "").strip()
        m_range = re.fullmatch(r"^bytes=(\d*)-(\d*)$", range_header) if range_header else None
        if m_range and file_size > 0:
            start_str, end_str = m_range.group(1), m_range.group(2)
            if not start_str and not end_str:
                _send_full_file()
                return
            if not start_str:
                start = max(0, file_size - int(end_str))
                end = file_size - 1
            elif not end_str:
                start = int(start_str)
                end = file_size - 1
            else:
                start = int(start_str)
                end = int(end_str)

            if start > end or start >= file_size:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{file_size}")
                self.end_headers()
                return

            end = min(end, file_size - 1)
            part_len = end - start + 1
            self.send_response(206)
            self.send_header("Content-Type", ct)
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.send_header("Content-Length", str(part_len))
            if is_video:
                self.send_header("Accept-Ranges", "bytes")
            self.send_header("ETag", etag_header)
            self.end_headers()
            _stream_file_range(start, end)
            return

        _send_full_file()


def create_server(
    host: str,
    port: int,
    vault_dir: Path | str,
    token: str | None = None,
    auth_enabled: bool = True,
    allowlist: list[str] | None = None,
    blocklist: list[str] | None = None,
    briefing_path: str | None = None,
    snapshot_path: str | None = None,
    media_vault_root: str | None = None,
    media_policy_path: str | None = None,
    media_ledger_path: str | None = None,
) -> HTTPServer:
    """Creates an HTTPServer instance with configured server context."""
    server_context = {
        "vault_dir": str(vault_dir),
        "token": token,
        "auth_enabled": auth_enabled,
        "allowlist": allowlist or [],
        "blocklist": blocklist or [],
        "briefing_path": briefing_path or DEFAULT_BRIEFING_PATH,
        "snapshot_path": snapshot_path or DEFAULT_SNAPSHOT_PATH,
        "media_vault_root": media_vault_root,
        "media_policy_path": media_policy_path,
        "media_ledger_path": media_ledger_path,
    }
    # TCPServer.__init__ calls server_bind()/server_activate(), and the latter
    # calls listen(self.request_queue_size) immediately. Assigning the value to
    # the instance afterwards would be ignored, so it must be a class attribute.
    class _ConfiguredHTTPServer(ThreadingHTTPServer):
        request_queue_size = LISTEN_BACKLOG

    def handler_factory(*args: Any, **kwargs: Any) -> WeChatExportHandler:
        return WeChatExportHandler(*args, server_context=server_context, **kwargs)

    server = _ConfiguredHTTPServer((host, port), handler_factory)
    server.daemon_threads = True
    return server


def load_config_file(config_path: Path) -> dict[str, Any]:
    """Loads JSON configuration file."""
    if not config_path.is_file():
        raise FileNotFoundError(f"Config file not found: {config_path}")
    with open(config_path, "r", encoding="utf-8") as f:
        data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"Config file must contain a JSON object, got {type(data).__name__}")
        return data


def main() -> None:
    parser = argparse.ArgumentParser(description="WeChat Export API HTTP Service")
    parser.add_argument("--config", type=str, help="Path to JSON configuration file")
    parser.add_argument("--host", type=str, help="Host/IP to bind to (default: 127.0.0.1)")
    parser.add_argument("--port", type=int, help="Port to bind to (default: 8765)")
    parser.add_argument("--vault-dir", type=str, help="Path to decrypted WeChat vault directory")
    parser.add_argument(
        "--token",
        type=str,
        help="Bearer token for API authorization. REQUIRED (fail-closed): the service refuses "
             "to start without this (or a 'token' in config) unless --insecure-no-auth is given.",
    )
    parser.add_argument(
        "--insecure-no-auth",
        action="store_true",
        help="Run the API WITHOUT authentication. Dangerous: any client that can reach the "
             "bound port can read all exported chat data. Use only on trusted loopback/dev. "
             "Required to start when no token is configured (fail-closed default otherwise).",
    )
    parser.add_argument(
        "--generate-snapshot",
        action="store_true",
        help="Generate a rolling export snapshot to disk and exit (runs as worker). "
             "Exit 0 on success or benign skip (lock held / vault not ready); "
             "exit 1 on real failure.",
    )
    parser.add_argument(
        "--snapshot-output",
        type=str,
        default=None,
        help="Custom output path for the rolling snapshot.",
    )
    parser.add_argument(
        "--window-hours",
        type=float,
        default=6.0,
        help="Window size in hours for the rolling snapshot (default: 6.0).",
    )

    args = parser.parse_args()

    # Worker mode must run before the fail-closed token check: it never starts the
    # HTTP server, so it needs no token.
    if args.generate_snapshot:
        try:
            status, _payload = generate_rolling_snapshot(
                config_path=args.config,
                output_path=args.snapshot_output,
                window_hours=args.window_hours,
            )
        except Exception as exc:
            # Real failure: ExecStartPost must fail, with a greppable ERROR line
            # plus the traceback in the journal for diagnosis.
            sys.stderr.write(f"[ERROR] Rolling snapshot generation failed: {exc}\n")
            traceback.print_exc()
            sys.exit(1)
        if status == SNAPSHOT_OK:
            sys.exit(0)
        if status in (SNAPSHOT_SKIP_LOCKED, SNAPSHOT_SKIP_VAULT_NOT_READY):
            # Benign skips: another run holds the lock, or the vault has no
            # decrypted messages yet (the decrypt sync skipped too). Failing the
            # unit here would only paint a healthy sync red; the reason is
            # already on stderr as an [INFO]/[WARN] line.
            sys.exit(0)
        # Fail closed on a status this worker does not understand instead of
        # reporting success for something that produced no snapshot.
        sys.stderr.write(f"[ERROR] Rolling snapshot returned unknown status: {status!r}\n")
        sys.exit(1)

    config: dict[str, Any] = {
        "host": "127.0.0.1",
        "port": 8765,
        "vault_dir": os.path.expanduser("~/.local/share/wechat-vault/decrypted/current"),
        "token": None,
        "allowlist": [],
        "blocklist": [],
    }

    if args.config:
        cfg_data = load_config_file(Path(args.config).expanduser())
        config.update(cfg_data)

    if args.host:
        config["host"] = args.host
    if args.port:
        config["port"] = args.port
    if args.vault_dir:
        config["vault_dir"] = args.vault_dir
    if args.token:
        config["token"] = args.token

    host = config["host"]
    port = int(config["port"])
    vault_dir = Path(config["vault_dir"]).expanduser()
    token = config.get("token")
    placeholder_tokens = {"REPLACE_WITH_YOUR_AUTH_TOKEN", "CHANGE_ME", "YOUR_TOKEN_HERE"}
    # Fail-closed auth policy: refuse to start without a real token unless the operator
    # explicitly opts out with --insecure-no-auth. A token-less or placeholder-token
    # server would otherwise expose all exported chat data.
    if (not token or token.strip() in placeholder_tokens) and not args.insecure_no_auth:
        if token and token.strip() in placeholder_tokens:
            print(
                f"[FATAL] Auth token is still set to placeholder value ({token.strip()!r}). "
                "Refusing to start with a publicly known token.",
                file=sys.stderr,
            )
        else:
            print(
                "[FATAL] No auth token configured (--token / config 'token'). "
                "Refusing to start with fail-open auth.",
                file=sys.stderr,
            )
        print(
            "[FATAL] Set a high-entropy token (e.g. `openssl rand -hex 32`) in config or "
            "`--token`, or pass `--insecure-no-auth` to run unauthenticated on trusted loopback only.",
            file=sys.stderr,
        )
        sys.exit(2)

    auth_enabled = bool(token)
    if args.insecure_no_auth and not token:
        print(
            "[WARN] Authentication DISABLED via --insecure-no-auth. The export endpoint is "
            "open to anyone who can reach the bound port. Bind 127.0.0.1 only.",
            file=sys.stderr,
        )
    allowlist = config.get("allowlist", [])
    blocklist = config.get("blocklist", [])

    print(f"[INFO] Starting WeChat Export API on {host}:{port}")
    print(f"[INFO] Vault directory: {vault_dir}")
    print(f"[INFO] Token auth enabled: {bool(token)}")
    if allowlist:
        print(f"[INFO] Allowlist: {allowlist}")
    if blocklist:
        print(f"[INFO] Blocklist: {blocklist}")

    server = create_server(
        host=host,
        port=port,
        vault_dir=vault_dir,
        token=token,
        auth_enabled=auth_enabled,
        allowlist=allowlist,
        blocklist=blocklist,
        snapshot_path=config.get("snapshot_path"),
    )

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        print("\n[INFO] Received SIGTERM, shutting down WeChat Export API server...")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[INFO] Shutting down WeChat Export API server...")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
