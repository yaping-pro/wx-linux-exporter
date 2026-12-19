#!/usr/bin/env python3
"""WeChat 媒体解析 worker（Linux 家服）。

职责：把「白名单会话内、实体存在的文件附件」解析成 Markdown，写进本地 ledger，
供 export API 注入到既有 text 字段。全程零凭据（走 MinerU 免 token agent 通道）。

设计约束（均来自实测）：
  * msg/file 是微信实时写入的**活动目录**，不在原子快照里 → 必须先复制到 staging
    并校验大小稳定，否则会把"下载中的半截 PDF"解析成残缺正文且无感知。
  * 消息 ↔ 磁盘路径的确定性关联只能靠 hardlink.db：appmsg `<md5>` →
    file_hardlink_info_v4.md5 → file_name + dir2id[dir1]（月份目录）。
    实测 68/78 可解；余下 10 条 dir1 是会话哈希，走同名文件唯一性兜底，仍不唯一则
    记 unresolved，不上传、不推进该媒体状态。
  * 幂等按内容 md5：同一文件转发到多个白名单群只解析一次。
  * 日预算硬闸：超限立即短路，不静默烧额度。

退出码：0 正常（含无事可做）；1 致命错误（配置/IO）。
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
try:
    import zstandard
except ImportError:
    zstandard = None
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SHANGHAI_TZ = timezone(timedelta(hours=8))
ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"
SCRIPT_DIR = Path(__file__).resolve().parent
try:
    import mineru_agent
    _mf = getattr(mineru_agent, "__file__", None)
    MINERU_CLIENT = Path(_mf).resolve() if _mf else SCRIPT_DIR / "mineru_agent.py"
except ImportError:
    MINERU_CLIENT = SCRIPT_DIR / "mineru_agent.py"
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import wx_store  # noqa: E402

DEFAULT_VAULT = Path.home() / ".local/share" / "wechat-vault"
DEFAULT_POLICY = DEFAULT_VAULT / "config" / "media_policy.json"
DEFAULT_WECHAT_GLOB = str(Path.home() / "Documents" / "xwechat_files" / "*" / "msg" / "file")

# MinerU 通道边界（与 mineru_agent.py 保持一致）
AGENT_MAX_BYTES = 10 * 1024 * 1024
PRECISE_MAX_BYTES = 200 * 1024 * 1024
# agent 轻量通道实测支持的扩展名；html/doc/xls/ppt 等需走 precise（要有 token）
AGENT_SUPPORTED_EXT = {"pdf", "docx", "pptx", "xlsx",
                       "png", "jpg", "jpeg", "jp2", "webp", "gif", "bmp"}


def precise_token_available(token_file: str | None) -> bool:
    """token 探测：只判断存在性，绝不读取内容到日志。"""
    if token_file:
        p = Path(token_file).expanduser()
        if p.is_file() and p.read_text(encoding="utf-8").strip():
            return True
    cred = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred:
        for name in ("mineru-token", "mineru_token", "mineru"):
            p = Path(cred) / name
            if p.is_file() and p.read_text(encoding="utf-8").strip():
                return True
    return bool(os.environ.get("MINERU_API_TOKEN", "").strip())


STATE_READY = "ready"
STATE_SKIPPED = "skipped"
STATE_FAILED = "failed"
STATE_PENDING = "pending"

# ── 微信自带语音转写（实测：转写文本落在 message 表 packed_info_data 列）────────
# 实测 blob（protobuf）：
#   未转写: 08 35 10 0d 58 00                      → field1=53, field2=13, field11=0
#   已转写: 08 35 10 0d 2a 7c 08 02 12 78 <120B文本> 58 00
#                                            ^^ field5 → 子消息 field2 = 转写文本
VOICE_TEXT_FIELD = 5
VOICE_TEXT_SUBFIELD = 2


def _pb_read_varint(buf: bytes, i: int) -> tuple[int, int]:
    shift = 0
    result = 0
    while True:
        if i >= len(buf):
            raise ValueError("varint 越界")
        b = buf[i]
        i += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, i
        shift += 7
        if shift > 63:
            raise ValueError("varint 过长")


def _pb_fields(buf: bytes):
    """极简 protobuf 字段迭代器，产出 (field_no, wire_type, value)。"""
    i = 0
    while i < len(buf):
        tag, i = _pb_read_varint(buf, i)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, i = _pb_read_varint(buf, i)
            yield fn, wt, v
        elif wt == 2:
            ln, i = _pb_read_varint(buf, i)
            if i + ln > len(buf):
                raise ValueError("length 越界")
            yield fn, wt, buf[i:i + ln]
            i += ln
        elif wt == 5:
            i += 4
            yield fn, wt, None
        elif wt == 1:
            i += 8
            yield fn, wt, None
        else:
            raise ValueError(f"不支持的 wire type {wt}")


def extract_voice_text(packed) -> str:
    """从语音消息的 packed_info_data 取微信自带转写文本；未转写/解析失败返回空串。"""
    if not packed:
        return ""
    b = bytes(packed) if isinstance(packed, (bytes, bytearray, memoryview)) else b""
    if not b:
        return ""
    if b[:4] == ZSTD_MAGIC and zstandard is not None:
        try:
            b = zstandard.ZstdDecompressor().decompress(b)
        except Exception:  # noqa: BLE001
            return ""
    try:
        for fn, wt, val in _pb_fields(b):
            if fn == VOICE_TEXT_FIELD and wt == 2:
                for sfn, swt, sval in _pb_fields(val):
                    if sfn == VOICE_TEXT_SUBFIELD and swt == 2:
                        return sval.decode("utf-8", "replace").strip()
    except Exception:  # noqa: BLE001
        return ""
    return ""


DEFAULT_POLICY_BODY = {
    "enabled": False,
    "chat_allowlist": [],
    "kinds": {"file": True, "image": False, "voice": True, "video": False},
    "video": {
        "max_bytes": 524_288_000,
        "copy_mode": "copy",
        "keep_thumb": True,
        "thumbnail": {"mode": "auto", "ffmpeg_timeout": 20},
    },
    "image": {
        "enabled": False,
        "quality_preference": ["hd", "full", "thumb", "bubble"],
        "max_pixels": 50_000_000,
        "allow_sudo_memscan": False,
        "wxgf": {"animated": "skip"},
        "ocr": {"enabled": True, "providers": ["rapidocr", "tesseract"], "timeout": 60},
    },
    "file_ext_allow": ["pdf", "docx", "doc", "xlsx", "xls", "pptx", "ppt",
                       "html", "htm", "md", "txt", "csv"],
    "skip_ext": ["zip", "rar", "7z", "gz", "svg", "m4a", "mp3", "mp4"],
    "max_bytes": AGENT_MAX_BYTES,
    "precise": {"enabled": True, "max_bytes": PRECISE_MAX_BYTES, "model": "vlm", "token_file": None},
    "max_items_per_run": 10,
    "daily_file_budget": 30,
    "lookback_hours": 72,
    "initial_since_days": 7,
    "dedupe": {"by": "md5", "ttl_days": 180},
    "readiness": {"max_pending_age_s": 1800, "max_parse_retries": 2},
    "render": {"max_chars_per_doc": 4000, "inject_into_text": False},
}

# Per-kind daily budgets. "file" is metered because each entry costs a MinerU cloud
# call; "image"/"video" are decrypted locally for free, so they must NOT be charged
# against the file budget -- otherwise a busy image day silently starves file parsing
# (observed: images pinned daily.parsed at 30/30 and every file run went no-op).
# "voice" is never charged: WeChat ships the transcript, so it costs nothing.
DEFAULT_KIND_BUDGETS = {"file": 30, "image": 2000, "video": 50}

BUDGET_BLOCKED_SUFFIX = "_budget_exhausted"


def defer_for_budget(ledger: dict, kind: str, key: str, ct: int, summary: dict) -> None:
    """Record that `kind`'s daily budget blocked this message, for tomorrow's retry.

    Writes a hint entry only (never a terminal state), so the message is re-examined
    once the daily counter resets. The `key` mapping is deliberately left unmoved.
    """
    blocked = ledger.setdefault("budget_blocked", {})
    entry = blocked.get(key)
    if entry is None:
        entry = {"kind": kind, "count": 0, "first_ct": ct, "last_ct": ct}
        blocked[key] = entry
    entry["count"] = int(entry.get("count") or 0) + 1
    entry["last_ct"] = ct
    entry["deny_reason"] = f"{kind}{BUDGET_BLOCKED_SUFFIX}"
    summary["deferred"] = summary.get("deferred", 0) + 1


def resolve_kind_budgets(policy: dict) -> dict[str, int]:
    """Return the per-kind daily budget map, tolerating the legacy single-key form.

    New form:  "daily_budget": {"file": 30, "image": 2000, "video": 50}
    Legacy:    "daily_file_budget": 30 -> file=30, image/video keep defaults.
    """
    budgets = dict(DEFAULT_KIND_BUDGETS)
    raw = policy.get("daily_budget")
    if isinstance(raw, dict):
        for kind, value in raw.items():
            try:
                budgets[str(kind)] = int(value)
            except (TypeError, ValueError):
                continue
    if "daily_budget" not in policy:
        legacy = policy.get("daily_file_budget")
        if legacy is not None:
            try:
                budgets["file"] = int(legacy)
            except (TypeError, ValueError):
                pass
    return budgets


def kind_used(daily: dict, kind: str) -> int:
    """Units of `kind` consumed today.

    Old ledgers predate `by_kind`; read those as 0 rather than migrating or rewriting
    history, so an upgraded worker never inherits a polluted counter.
    """
    by_kind = daily.get("by_kind")
    if not isinstance(by_kind, dict):
        return 0
    try:
        return int(by_kind.get(kind) or 0)
    except (TypeError, ValueError):
        return 0


def charge_kind(daily: dict, kind: str, amount: int = 1, nbytes: int = 0) -> None:
    """Charge one unit of `kind` to today's counters (per-kind + legacy aggregate)."""
    by_kind = daily.get("by_kind")
    if not isinstance(by_kind, dict):
        by_kind = {}
        daily["by_kind"] = by_kind
    by_kind[kind] = int(by_kind.get(kind) or 0) + amount
    # Aggregate fields stay in sync for dashboards/tests reading the old shape.
    daily["parsed"] = int(daily.get("parsed") or 0) + amount
    daily["bytes"] = int(daily.get("bytes") or 0) + nbytes




def log(msg: str, verbose: bool = True) -> None:
    if verbose:
        print(msg, file=sys.stderr)


def load_policy(path: Path) -> dict:
    if not path.is_file():
        log(f"[WARN] 策略文件不存在，使用安全默认（enabled=false）：{path}")
        return dict(DEFAULT_POLICY_BODY)
    body = dict(DEFAULT_POLICY_BODY)
    body.update(json.loads(path.read_text(encoding="utf-8")))
    for k, v in DEFAULT_POLICY_BODY.items():
        if isinstance(v, dict) and isinstance(body.get(k), dict):
            merged = dict(v)
            merged.update(body[k])
            body[k] = merged
    return body


def load_ledger(path: Path) -> dict:
    return wx_store.load_ledger(path)


def save_json_atomic(path: Path, obj: dict) -> None:
    wx_store.save_ledger_atomic(path, obj)

def resolve_decrypted(vault: Path) -> Path:
    cur = vault / "decrypted" / "current"
    if cur.is_dir():
        return cur
    versions = vault / "decrypted" / "versions"
    if versions.is_dir():
        cands = sorted((d for d in versions.iterdir() if d.is_dir()), key=lambda d: d.name)
        if cands:
            return cands[-1]
    return cur


def decompress(raw) -> str:
    if raw is None:
        return ""
    b = raw if isinstance(raw, (bytes, bytearray)) else str(raw).encode("utf-8", "replace")
    b = bytes(b)
    if b.startswith(ZSTD_MAGIC) and zstandard is not None:
        try:
            return zstandard.ZstdDecompressor().decompress(b).decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            pass
    return b.decode("utf-8", "replace")


def discover_wechat_files_root(pattern: str) -> Path | None:
    import glob as _glob
    for cand in sorted(_glob.glob(pattern)):
        p = Path(cand)
        if p.is_dir():
            return p
    return None


def _message_shards(decrypted: Path) -> list[Path]:
    """Return sorted message DB shards under decrypted/message."""
    return sorted(
        p for p in (decrypted / "message").glob("*.db")
        if re.fullmatch(r"(message|biz_message)_\d+\.db", p.name)
    )


def _resolve_msg_sender(
    is_group: bool,
    text: str,
    rsid: Any,
    n2id: dict[int, str],
    chat: str,
) -> str:
    """Resolve raw sender identifier for a decrypted message row."""
    if is_group:
        match_sender = re.match(r"^([a-zA-Z0-9_\-]+):\n", text)
        if match_sender:
            return match_sender.group(1)
        if rsid and int(rsid) in n2id:
            return n2id[int(rsid)]
        return "我"
    if rsid and int(rsid) in n2id:
        return n2id[int(rsid)]
    if rsid == 0:
        return "我"
    return chat


def load_hardlink(decrypted: Path) -> tuple[dict[int, str], dict[str, tuple]]:
    hl = decrypted / "hardlink" / "hardlink.db"
    if not hl.is_file():
        return {}, {}
    with wx_store.open_ro_db(hl) as con:
        dir2id = {r[0]: r[1] for r in con.execute("SELECT rowid, username FROM dir2id")}
        files = {}
        cursor = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='file_hardlink_info_v4'"
        )
        if cursor.fetchone():
            for md5, fn, d1, d2, size in con.execute(
                "SELECT md5, file_name, dir1, dir2, file_size FROM file_hardlink_info_v4"
            ):
                files[str(md5)] = (str(fn), d1, d2, int(size or 0))
        return dir2id, files


def resolve_source(files_root: Path, dir2id: dict, entry: tuple, name_hint: str) -> tuple[Path | None, str]:
    """返回 (路径, 判定说明)。dir1 为月份目录时直取；否则按同名唯一性兜底。"""
    fn, d1, d2, _size = entry
    month = dir2id.get(d1) or dir2id.get(d2) or ""
    if re.fullmatch(r"\d{4}-\d{2}", month or ""):
        p = files_root / month / fn
        if p.is_file():
            return p, "hardlink:month"
    # dir1 是会话哈希：在全部月份目录里找同名文件
    matches = [p for p in files_root.glob(f"*/{fn}") if p.is_file()]
    if len(matches) == 1:
        return matches[0], "hardlink:unique-name"
    if len(matches) > 1:
        return None, f"ambiguous:{len(matches)}"
    # 最后兜底：消息 XML 的 title 精确匹配（同名唯一时）
    if name_hint:
        matches = [p for p in files_root.glob(f"*/{name_hint}") if p.is_file()]
        if len(matches) == 1:
            return matches[0], "title:unique-name"
    return None, "unresolved"


def stage_file(src: Path, staging: Path, expected_size: int) -> tuple[Path, str, int]:
    """复制到 staging 并校验大小稳定，避免解析"下载中的半截文件"。"""
    staging.mkdir(parents=True, exist_ok=True)
    dst = staging / src.name
    shutil.copy2(src, dst)
    size = dst.stat().st_size
    if expected_size and size != expected_size:
        # 微信可能仍在写入：等一拍再看
        time.sleep(1.5)
        shutil.copy2(src, dst)
        size = dst.stat().st_size
        if size != expected_size:
            raise ValueError(f"size mismatch: got {size}, expect {expected_size}")
    s1 = dst.stat().st_size
    time.sleep(0.3)
    s2 = dst.stat().st_size
    if s1 != s2:
        raise ValueError(f"unstable size: {s1} -> {s2}")
    h = hashlib.sha256()
    with dst.open("rb") as fh:
        while chunk := fh.read(1 << 20):
            h.update(chunk)
    return dst, h.hexdigest(), size


def call_mineru(staged: Path, out_dir: Path, name: str, lang: str, timeout: int,
                pages: str | None = None, mode: str = "agent",
                token_file: str | None = None) -> tuple[dict, int]:
    cmd = [sys.executable, str(MINERU_CLIENT), str(staged), "-o", str(out_dir),
           "--name", name, "-l", lang, "--timeout", str(timeout), "--mode", mode]
    if pages:
        cmd += ["--pages", pages]
    if token_file:
        cmd += ["--token-file", token_file]
    p = subprocess.run(cmd, capture_output=True, text=True)
    payload: dict = {}
    for line in reversed((p.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
                break
            except Exception:  # noqa: BLE001
                continue
    if not payload:
        payload = {"state": "failed", "deny_reason": f"client_rc={p.returncode}",
                   "detail": (p.stderr or "")[-300:]}
    return payload, p.returncode


EXIT_PAGE_LIMIT = 3
EXIT_NO_CREDENTIAL = 9
AGENT_PAGE_CHUNK = 20
PRECISE_PAGE_CHUNK = 200
MAX_CHUNKS = 8


def call_mineru_chunked(staged: Path, out_dir: Path, name: str, lang: str,
                        timeout: int, mode: str = "agent",
                        token_file: str | None = None) -> tuple[dict, int]:
    """先整篇试；命中页数上限则按通道各自的页上限切片解析后拼接。"""
    payload, rc = call_mineru(staged, out_dir, name, lang, timeout, mode=mode,
                              token_file=token_file)
    if rc != EXIT_PAGE_LIMIT:
        return payload, rc

    chunk = AGENT_PAGE_CHUNK if mode == "agent" else PRECISE_PAGE_CHUNK
    log(f"[INFO] {name} 超过 {chunk} 页，改按页切片解析（{mode}）")
    parts: list[str] = []
    for i in range(MAX_CHUNKS):
        start = i * chunk + 1
        end = (i + 1) * chunk
        part_dir = out_dir / f"part{i + 1}"
        p2, rc2 = call_mineru(staged, part_dir, name, lang, timeout,
                              pages=f"{start}-{end}", mode=mode, token_file=token_file)
        md = part_dir / "full.md"
        if rc2 != 0 or not md.is_file():
            break
        body = md.read_text(encoding="utf-8", errors="replace").strip()
        if not body:
            break
        parts.append(body)

    if not parts:
        return payload, rc

    out_dir.mkdir(parents=True, exist_ok=True)
    merged = out_dir / "full.md"
    merged.write_text("\n\n".join(parts), encoding="utf-8")
    for i in range(MAX_CHUNKS):
        shutil.rmtree(out_dir / f"part{i + 1}", ignore_errors=True)
    return {
        "state": "ready",
        "md_path": str(merged),
        "chars": len(merged.read_text(encoding="utf-8", errors="replace")),
        "chunks": len(parts),
    }, 0


def iter_file_messages(decrypted: Path, allow_md5: set[str], since: int):
    """产出 (chat_id, local_id, create_time, appmsg_xml)。"""
    for shard in _message_shards(decrypted):
        with wx_store.open_ro_db(shard) as con:
            chat_by_table: dict[str, str] = {}
            try:
                for _rid, uname in con.execute("SELECT rowid, user_name FROM Name2Id"):
                    if not uname:
                        continue
                    h = hashlib.md5(str(uname).encode()).hexdigest()
                    if h in allow_md5:
                        chat_by_table[h] = str(uname)
            except sqlite3.Error:
                pass
            for tbl, in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
            ):
                chat = chat_by_table.get(tbl[4:])
                if not chat:
                    continue
                q = (f"SELECT local_id, create_time, message_content, compress_content "
                     f"FROM [{tbl}] WHERE (local_type & 0xFFFFFFFF) IN (49) "
                     f"AND create_time >= ? ORDER BY create_time DESC")
                for lid, ct, mc, cc in con.execute(q, (since,)):
                    text = decompress(mc) or decompress(cc)
                    if "<type>6</type>" not in text and "<type>74</type>" not in text:
                        continue
                    yield chat, int(lid), int(ct), text


def iter_voice_messages(decrypted: Path, allow_md5: set[str], since: int):
    """产出 (chat_id, local_id, create_time, packed_info_data)——仅语音消息。"""
    for shard in _message_shards(decrypted):
        with wx_store.open_ro_db(shard) as con:
            chat_by_table: dict[str, str] = {}
            try:
                for _rid, uname in con.execute("SELECT rowid, user_name FROM Name2Id"):
                    if not uname:
                        continue
                    h = hashlib.md5(str(uname).encode()).hexdigest()
                    if h in allow_md5:
                        chat_by_table[h] = str(uname)
            except sqlite3.Error:
                pass
            for tbl, in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
            ):
                chat = chat_by_table.get(tbl[4:])
                if not chat:
                    continue
                q = (f"SELECT local_id, create_time, packed_info_data FROM [{tbl}] "
                     f"WHERE (local_type & 0xFFFFFFFF) = 34 AND create_time >= ? "
                     f"ORDER BY create_time DESC")
                for lid, ct, packed in con.execute(q, (since,)):
                    yield chat, int(lid), int(ct), packed


def clean_asset_id(raw_name: str) -> str:
    """去除 _t / _h / _b 后缀及扩展名，获取规范的 32 位十六进制 asset_id。"""
    stem = Path(raw_name).stem.lower()
    base = re.sub(r"_[thb]$", "", stem)
    return base


def variant_of_path(path: Path) -> str:
    stem = path.stem.lower()
    if stem.endswith("_h"):
        return "_h"
    elif stem.endswith("_t"):
        return "_t"
    elif stem.endswith("_b"):
        return "_b"
    return ""


def quality_of_path(path: Path) -> str:
    try:
        import wechat_image
        return wechat_image.quality_of(path)
    except (ImportError, AttributeError):
        stem = path.stem.lower()
        if stem.endswith("_h"):
            return "hd"
        elif stem.endswith("_t"):
            return "thumb"
        elif stem.endswith("_b"):
            return "bubble"
        return "full"


def rank_image_variants(paths: list[Path]) -> list[Path]:
    try:
        import wechat_image
        return wechat_image.rank_variants(paths)
    except (ImportError, AttributeError):
        def _score(p: Path) -> int:
            s = p.stem.lower()
            if s.endswith("_h"):
                return 4
            elif s.endswith("_t"):
                return 2
            elif s.endswith("_b"):
                return 1
            return 3  # full (no suffix)

        return sorted(paths, key=_score, reverse=True)


def resolve_chat_name(chat_id: str, target: Path) -> str:
    decrypted = resolve_decrypted(target) if (target / "decrypted").is_dir() else target
    contact_path = decrypted / "contact" / "contact.db"
    if contact_path.is_file():
        try:
            with wx_store.open_ro_db(contact_path) as con:
                cursor = con.execute("PRAGMA table_info(contact)")
                cols = {r[1].lower(): r[1] for r in cursor.fetchall()}
                u_col = cols.get("username", "username")
                r_col = cols.get("remark", "remark")
                n_col = cols.get("nick_name", cols.get("nickname", "nick_name"))
                a_col = cols.get("alias", "alias")
                query = f"SELECT {r_col}, {n_col}, {a_col} FROM contact WHERE {u_col} = ?"
                row = con.execute(query, (chat_id,)).fetchone()
                if row:
                    display = str(row[0] or "").strip() or str(row[1] or "").strip() or str(row[2] or "").strip()
                    if display:
                        return display
        except Exception:  # noqa: BLE001
            pass

    session_path = decrypted / "session" / "session.db"
    if session_path.is_file():
        try:
            with wx_store.open_ro_db(session_path) as con:
                cursor = con.execute("PRAGMA table_info(SessionTable)")
                cols = {r[1].lower(): r[1] for r in cursor.fetchall()}
                if "username" in cols:
                    u_col = cols["username"]
                    d_col = (
                        cols.get("display_name")
                        or cols.get("remark")
                        or cols.get("nick_name")
                    )
                    if d_col:
                        query = f"SELECT {d_col} FROM SessionTable WHERE {u_col} = ?"
                        row = con.execute(query, (chat_id,)).fetchone()
                        if row and str(row[0] or "").strip():
                            return str(row[0]).strip()
        except Exception:  # noqa: BLE001
            pass

    return chat_id


def _load_media_hardlink(decrypted: Path, table_name: str) -> tuple[dict[int, str], dict[str, tuple]]:
    """Load dir2id and md5 -> (file_name, dir1, dir2) from hardlink.db."""
    hl = decrypted / "hardlink" / "hardlink.db"
    if not hl.is_file():
        return {}, {}
    with wx_store.open_ro_db(hl) as con:
        dir2id: dict[int, str] = {}
        try:
            dir2id = {r[0]: r[1] for r in con.execute("SELECT rowid, username FROM dir2id")}
        except sqlite3.Error:
            pass
        entries: dict[str, tuple] = {}
        try:
            cursor = con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            )
            if cursor.fetchone():
                for md5, fn, d1, d2 in con.execute(
                    f"SELECT md5, file_name, dir1, dir2 FROM [{table_name}]"
                ):
                    entries[str(md5).lower()] = (str(fn), d1, d2)
        except sqlite3.Error:
            pass
        return dir2id, entries


def load_image_hardlink(decrypted: Path) -> tuple[dict[int, str], dict[str, tuple]]:
    return _load_media_hardlink(decrypted, "image_hardlink_info_v4")


def load_video_hardlink(decrypted: Path) -> tuple[dict[int, str], dict[str, tuple]]:
    return _load_media_hardlink(decrypted, "video_hardlink_info_v4")


def find_video_source(
    video_root: Path | None,
    attach_root: Path | None,
    chat_md5: str,
    month: str | None,
    asset_id: str,
) -> tuple[Path | None, Path | None, str]:
    """Locate video file and optional thumbnail for asset_id.

    Returns (video_path, thumb_path, how).
    """
    thumb_path: Path | None = None
    if attach_root:
        # Look for thumbnail in attach_root
        candidates = []
        if month and re.fullmatch(r"\d{4}-\d{2}", month):
            t = attach_root / chat_md5 / month / "Img" / f"{asset_id}_t.dat"
            if t.is_file():
                candidates.append(t)
            p = attach_root / chat_md5 / month / "Img" / f"{asset_id}.dat"
            if p.is_file():
                candidates.append(p)
        if not candidates and (attach_root / chat_md5).is_dir():
            for m_dir in (attach_root / chat_md5).iterdir():
                if m_dir.is_dir() and re.fullmatch(r"\d{4}-\d{2}", m_dir.name):
                    t = m_dir / "Img" / f"{asset_id}_t.dat"
                    if t.is_file():
                        candidates.append(t)
                    p = m_dir / "Img" / f"{asset_id}.dat"
                    if p.is_file():
                        candidates.append(p)
        if candidates:
            thumb_path = candidates[0]

    if not video_root or not video_root.is_dir():
        return None, thumb_path, "missing_video_root"

    # 1. Direct month lookup if month known
    if month and re.fullmatch(r"\d{4}-\d{2}", month):
        m_dir = video_root / month
        if m_dir.is_dir():
            for p in m_dir.glob(f"{asset_id}.*"):
                if p.is_file():
                    return p, thumb_path, "hardlink:month"
            for p in (m_dir / chat_md5).glob(f"{asset_id}.*") if (m_dir / chat_md5).is_dir() else ():
                if p.is_file():
                    return p, thumb_path, "hardlink:month"

    # 2. Search by month directories in video_root
    found: list[Path] = []
    for m_dir in video_root.iterdir():
        if not m_dir.is_dir():
            continue
        for p in m_dir.glob(f"{asset_id}.*"):
            if p.is_file():
                found.append(p)
        c_dir = m_dir / chat_md5
        if c_dir.is_dir():
            for p in c_dir.glob(f"{asset_id}.*"):
                if p.is_file():
                    found.append(p)

    # Also check direct video_root / {asset_id}.*
    for p in video_root.glob(f"{asset_id}.*"):
        if p.is_file() and p not in found:
            found.append(p)

    if len(found) == 1:
        return found[0], thumb_path, "probe:unique"
    if len(found) > 1:
        return None, thumb_path, f"unresolved:ambiguous_{len(found)}"

    return None, thumb_path, "unresolved:not_found"

def find_image_dat(
    attach_root: Path | None,
    cache_root: Path | None,
    chat_md5: str,
    month: str | None,
    asset_id: str,
) -> tuple[list[Path], str]:
    """寻找与 asset_id 匹配的所有变体 .dat 文件。"""
    candidates: list[Path] = []
    if month and re.fullmatch(r"\d{4}-\d{2}", month):
        if attach_root:
            img_dir = attach_root / chat_md5 / month / "Img"
            if img_dir.is_dir():
                for suffix in ("_h.dat", ".dat", "_t.dat"):
                    p = img_dir / f"{asset_id}{suffix}"
                    if p.is_file():
                        candidates.append(p)
        if cache_root:
            bubble_file = cache_root / month / "Message" / chat_md5 / "Bubble" / f"{asset_id}_b.dat"
            if bubble_file.is_file():
                candidates.append(bubble_file)
        if candidates:
            return candidates, "hardlink:month"

    found_by_month: dict[str, list[Path]] = {}
    if attach_root and (attach_root / chat_md5).is_dir():
        for month_dir in (attach_root / chat_md5).iterdir():
            if month_dir.is_dir() and re.fullmatch(r"\d{4}-\d{2}", month_dir.name):
                img_dir = month_dir / "Img"
                if img_dir.is_dir():
                    for suffix in ("_h.dat", ".dat", "_t.dat"):
                        p = img_dir / f"{asset_id}{suffix}"
                        if p.is_file():
                            found_by_month.setdefault(month_dir.name, []).append(p)

    if cache_root and cache_root.is_dir():
        for month_dir in cache_root.iterdir():
            if month_dir.is_dir() and re.fullmatch(r"\d{4}-\d{2}", month_dir.name):
                bubble_file = month_dir / "Message" / chat_md5 / "Bubble" / f"{asset_id}_b.dat"
                if bubble_file.is_file():
                    found_by_month.setdefault(month_dir.name, []).append(bubble_file)

    if not found_by_month:
        # 兜底：转发图片可能保存在最初接收该文件的其他会话目录下
        if attach_root and attach_root.is_dir():
            for c_dir in attach_root.iterdir():
                if c_dir.is_dir() and c_dir.name != chat_md5:
                    for month_dir in c_dir.iterdir():
                        if month_dir.is_dir() and re.fullmatch(r"\d{4}-\d{2}", month_dir.name):
                            img_dir = month_dir / "Img"
                            if img_dir.is_dir():
                                for suffix in ("_h.dat", ".dat", "_t.dat"):
                                    p = img_dir / f"{asset_id}{suffix}"
                                    if p.is_file():
                                        found_by_month.setdefault(month_dir.name, []).append(p)

    if not found_by_month:
        return [], "unresolved:not_found"
    if len(found_by_month) > 1:
        return [], "unresolved:ambiguous_month"
    single_month = next(iter(found_by_month.keys()))
    return found_by_month[single_month], f"probe:{single_month}"


def iter_image_messages(decrypted: Path, allow_md5: set[str], since: int):
    """产出 (chat_id, local_id, create_time, sender, img_info)——仅图片消息。"""
    for shard in _message_shards(decrypted):
        with wx_store.open_ro_db(shard) as con:
            chat_by_table: dict[str, str] = {}
            n2id: dict[int, str] = {}
            try:
                for rid, uname in con.execute("SELECT rowid, user_name FROM Name2Id"):
                    if not uname:
                        continue
                    uname_str = str(uname)
                    n2id[int(rid)] = uname_str
                    h = hashlib.md5(uname_str.encode()).hexdigest()
                    if h in allow_md5:
                        chat_by_table[h] = uname_str
            except sqlite3.Error:
                pass

            for tbl, in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
            ):
                chat = chat_by_table.get(tbl[4:])
                if not chat:
                    continue
                is_group = chat.endswith("@chatroom")
                q = (f"SELECT local_id, real_sender_id, create_time, message_content, compress_content "
                     f"FROM [{tbl}] WHERE (local_type & 0xFFFFFFFF) = 3 AND create_time >= ? "
                     f"ORDER BY create_time DESC")
                for lid, rsid, ct, mc, cc in con.execute(q, (since,)):
                    text = decompress(mc) or decompress(cc)
                    sender = _resolve_msg_sender(is_group, text, rsid, n2id, chat)

                    m_md5 = (
                        re.search(r'md5=["\']([0-9a-fA-F]{32}(?:_[thb])?)["\']', text)
                        or re.search(r'<md5>([0-9a-fA-F]{32}(?:_[thb])?)</md5>', text)
                    )
                    m_len = (
                        re.search(r'length=["\'](\d+)["\']', text)
                        or re.search(r'<totallen>(\d+)</totallen>', text)
                    )
                    m_aes = re.search(r'aeskey=["\']([^"\']+)["\']', text)
                    img_info = {
                        "md5": (m_md5.group(1).lower() if m_md5 else ""),
                        "length": int(m_len.group(1)) if m_len else 0,
                        "aeskey": (m_aes.group(1) if m_aes else ""),
                        "raw_xml": text,
                    }
                    yield chat, int(lid), int(ct), sender, img_info


def iter_video_messages(decrypted: Path, allow_md5: set[str], since: int):
    """产出 (chat_id, local_id, create_time, sender, video_info)——仅视频消息 (local_type=43)。"""
    for shard in _message_shards(decrypted):
        with wx_store.open_ro_db(shard) as con:
            chat_by_table: dict[str, str] = {}
            n2id: dict[int, str] = {}
            try:
                for rid, uname in con.execute("SELECT rowid, user_name FROM Name2Id"):
                    if not uname:
                        continue
                    uname_str = str(uname)
                    n2id[int(rid)] = uname_str
                    h = hashlib.md5(uname_str.encode()).hexdigest()
                    if h in allow_md5:
                        chat_by_table[h] = uname_str
            except sqlite3.Error:
                pass

            for tbl, in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"
            ):
                chat = chat_by_table.get(tbl[4:])
                if not chat:
                    continue
                is_group = chat.endswith("@chatroom")
                q = (f"SELECT local_id, real_sender_id, create_time, message_content, compress_content "
                     f"FROM [{tbl}] WHERE (local_type & 0xFFFFFFFF) = 43 AND create_time >= ? "
                     f"ORDER BY create_time DESC")
                for lid, rsid, ct, mc, cc in con.execute(q, (since,)):
                    text = decompress(mc) or decompress(cc)
                    sender = _resolve_msg_sender(is_group, text, rsid, n2id, chat)

                    m_md5 = (
                        re.search(r'md5=["\']([0-9a-fA-F]{32})["\']', text)
                        or re.search(r'<md5>([0-9a-fA-F]{32})</md5>', text)
                    )
                    m_len = (
                        re.search(r'length=["\'](\d+)["\']', text)
                        or re.search(r'<totallen>(\d+)</totallen>', text)
                    )
                    m_playlen = (
                        re.search(r'playlength=["\'](\d+)["\']', text)
                        or re.search(r'<playlength>(\d+)</playlength>', text)
                    )
                    video_info = {
                        "md5": (m_md5.group(1).lower() if m_md5 else ""),
                        "length": int(m_len.group(1)) if m_len else 0,
                        "playlength": int(m_playlen.group(1)) if m_playlen else 0,
                        "raw_xml": text,
                    }
                    yield chat, int(lid), int(ct), sender, video_info


@dataclass
class _MediaRunContext:
    """Shared mutable state and configuration for a single wechat_media run."""

    args: argparse.Namespace
    policy: dict[str, Any]
    vault: Path
    decrypted: Path
    ledger: dict[str, Any]
    daily: dict[str, Any]
    budgets: dict[str, int]
    max_items: int
    since: int
    today: str
    allow_md5: set[str]
    files_root: Path | None
    account_dir: Path | None
    attach_root: Path | None
    cache_root: Path | None
    wxid: str
    staging_root: Path
    out_root: Path
    skip_ext: set[str]
    ext_allow: set[str]
    max_chars: int
    token_file: str | None
    token_ok: bool
    precise_max_bytes: int
    processed: int = 0
    settled_max: int = 0
    summary: dict[str, int] = field(
        default_factory=lambda: {"ready": 0, "skipped": 0, "failed": 0, "unresolved": 0}
    )

    def mark(self, key: str, value: Any, ts: int) -> None:
        """登记消息→资产映射，并把已结算水位推进到该消息时间。"""
        self.ledger["by_message"][key] = value
        if ts > self.settled_max:
            self.settled_max = ts


def _link_or_copy(src: Path, dst: Path, overwrite: bool = False) -> None:
    """Hardlink src -> dst when possible, falling back to shutil.copy2."""
    if overwrite and dst.exists():
        dst.unlink()
    if dst.exists():
        return
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def _load_wechat_image() -> Any:
    """Lazy-import wechat_image so environments without it can still run file/voice."""
    try:
        import wechat_image
        return wechat_image
    except ImportError:
        return None


def _resolve_image_keys(
    wechat_image: Any,
    policy: dict[str, Any],
    account_dir: Path | None,
    wxid: str,
    vault: Path,
) -> Any:
    """Resolve image decryption keys once per run, logging failures without crashing."""
    if not (wechat_image and account_dir):
        return None
    try:
        return wechat_image.resolve_keys(
            account_dir,
            wxid,
            templates=None,
            allow_sudo=bool((policy.get("image") or {}).get("allow_sudo_memscan", False)),
            cache_path=vault / "state" / "image_keys.json",
        )
    except Exception as e:  # noqa: BLE001
        log(f"[WARN] resolve_keys 失败: {type(e).__name__}: {e}")
        return None


def _process_files(ctx: _MediaRunContext) -> None:
    """Parse allowlisted file attachments via MinerU and update ledger."""
    dir2id, hl_files = load_hardlink(ctx.decrypted)
    for chat, lid, ct, text in iter_file_messages(ctx.decrypted, ctx.allow_md5, ctx.since):
        if ctx.processed >= ctx.max_items:
            log("[INFO] 达到本轮 max_items 上限，收工。")
            break
        key = f"{chat}|{lid}"
        if kind_used(ctx.daily, "file") >= ctx.budgets["file"]:
            defer_for_budget(ctx.ledger, "file", key, ct, ctx.summary)
            log("[INFO] 今日文件预算用尽，收工。")
            break

        m_md5 = re.search(r"<md5>([0-9a-f]{32})</md5>", text)
        m_title = re.search(r"<title>(.*?)</title>", text, re.S)
        m_ext = re.search(r"<fileext>(.*?)</fileext>", text)
        m_len = re.search(r"<totallen>(\d+)</totallen>", text)
        md5 = (m_md5.group(1) if m_md5 else "").lower()
        title = m_title.group(1).strip() if m_title else ""
        ext = re.sub(r"[^a-z0-9]", "", (m_ext.group(1).strip().lower() if m_ext else ""))
        declared = int(m_len.group(1)) if m_len else 0

        if not md5:
            ctx.mark(key, None, ct)
            ctx.summary["skipped"] += 1
            continue

        existing = ctx.ledger["assets"].get(md5)
        if existing and existing.get("state") in (STATE_READY, STATE_SKIPPED, STATE_FAILED):
            ctx.mark(key, md5, ct)
            ctx.summary["skipped"] += 1
            continue
        if existing and existing.get("state") == "pending":
            max_retries = int((ctx.policy.get("readiness") or {}).get("max_parse_retries") or 2)
            if int(existing.get("attempts") or 0) >= max_retries:
                existing["state"] = STATE_FAILED
                existing["deny_reason"] = "retries_exhausted"
                ctx.mark(key, md5, ct)
                ctx.summary["failed"] += 1
                continue

        def _skip_file(reason: str, *, unresolved: bool = False, extra: dict[str, Any] | None = None) -> None:
            rec: dict[str, Any] = {
                "md5": md5, "state": STATE_SKIPPED, "deny_reason": reason,
                "ext": ext, "name": title, "chat": chat, "local_id": lid,
                "create_time": ct, "bytes": declared,
            }
            if extra:
                rec.update(extra)
            ctx.ledger["assets"][md5] = rec
            ctx.mark(key, md5, ct)
            if unresolved:
                ctx.summary["unresolved"] += 1
            else:
                ctx.daily["skipped"] += 1
                ctx.summary["skipped"] += 1

        if ext in ctx.skip_ext:
            _skip_file("ext_denied")
            continue
        if ctx.ext_allow and ext not in ctx.ext_allow:
            _skip_file("ext_not_allowed")
            continue

        # 通道选择：agent 覆盖不到（格式或体积）则转 precise；无凭据时明确记因不静默丢
        if ext in AGENT_SUPPORTED_EXT and (not declared or declared <= AGENT_MAX_BYTES):
            channel = "agent"
        elif ctx.token_ok:
            channel = "precise"
        else:
            _skip_file("agent_unsupported" if ext not in AGENT_SUPPORTED_EXT else "oversize")
            continue

        limit = AGENT_MAX_BYTES if channel == "agent" else ctx.precise_max_bytes
        if declared and declared > limit:
            _skip_file("oversize", extra={"channel": channel})
            continue

        entry = hl_files.get(md5)
        if not entry:
            _skip_file("missing_source", unresolved=True)
            continue

        src, how = resolve_source(ctx.files_root, dir2id, entry, title)
        if not src:
            _skip_file(f"unresolved:{how}", unresolved=True)
            continue

        if ctx.args.dry_run:
            log(f"[DRY] {chat} lid={lid} {ext} {declared}B {src.name} ({how})")
            ctx.processed += 1
            continue

        ctx.processed += 1
        stage_dir = ctx.staging_root / md5
        out_dir = ctx.out_root / ctx.today / md5
        try:
            staged, sha, size = stage_file(src, stage_dir, declared or entry[3])
        except Exception as e:  # noqa: BLE001
            ctx.ledger["assets"][md5] = {
                "md5": md5, "state": STATE_FAILED, "deny_reason": "staging",
                "detail": str(e)[:200], "ext": ext, "name": title,
                "chat": chat, "local_id": lid, "create_time": ct,
            }
            ctx.mark(key, md5, ct)
            ctx.summary["failed"] += 1
            shutil.rmtree(stage_dir, ignore_errors=True)
            continue

        payload, rc = call_mineru_chunked(
            staged, out_dir, src.name, ctx.args.lang, ctx.args.timeout,
            mode=channel, token_file=ctx.token_file,
        )
        state = payload.get("state") or STATE_FAILED
        if rc == EXIT_PAGE_LIMIT and state != "ready":
            state = STATE_SKIPPED
            payload["deny_reason"] = "page_limit"
        if rc == EXIT_NO_CREDENTIAL:
            state = STATE_SKIPPED
            payload["deny_reason"] = "no_credential"
        prev_attempts = int((ctx.ledger["assets"].get(md5) or {}).get("attempts") or 0)
        rec = {
            "md5": md5, "sha256": sha, "ext": ext, "name": title,
            "chat": chat, "local_id": lid, "create_time": ct, "bytes": size,
            "source_kind": how, "state": state, "attempts": prev_attempts + 1,
            "channel": channel,
            "deny_reason": payload.get("deny_reason"),
            "detail": payload.get("detail"),
            "parsed_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
            "elapsed_s": payload.get("elapsed_s"),
        }
        if state == STATE_READY:
            rec["md_path"] = payload.get("md_path")
            rec["chars"] = payload.get("chars")
            rec["text_head"] = (out_dir / "full.md").read_text(encoding="utf-8", errors="replace")[:ctx.max_chars]
            charge_kind(ctx.daily, "file", 1, size)
            ctx.summary["ready"] += 1
            ctx.ledger["assets"][md5] = rec
            ctx.ledger["by_message"][key] = md5
            shutil.rmtree(stage_dir, ignore_errors=True)
            log(f"[OK] {src.name} -> {out_dir}/full.md ({rec['chars']} chars, {rec['elapsed_s']}s)")
            continue

        if state == "skipped":
            ctx.daily["skipped"] += 1
            ctx.summary["skipped"] += 1
            ctx.ledger["assets"][md5] = rec
            ctx.mark(key, md5, ct)
            shutil.rmtree(stage_dir, ignore_errors=True)
            log(f"[SKIP] {src.name}: {rec['deny_reason']}")
            continue

        # 可重试类错误不落终态，下轮再试
        reason = str(payload.get("deny_reason") or "")
        retryable = (
            reason.startswith("mineru:8")
            or reason in ("network", "timeout", "upload", "download", "throttled")
        )
        if retryable:
            rec["state"] = "pending"
        else:
            ctx.summary["failed"] += 1
        ctx.ledger["assets"][md5] = rec
        ctx.mark(key, md5, ct)
        shutil.rmtree(stage_dir, ignore_errors=True)
        log(f"[WARN] {src.name}: {rec['deny_reason']} {rec.get('detail') or ''}")


def _process_voices(ctx: _MediaRunContext) -> None:
    """Ingest WeChat native ASR transcriptions for voice messages."""
    v_window = int((ctx.policy.get("readiness") or {}).get("max_pending_age_s") or 1800)
    v_ready = v_pending = v_skipped = 0
    now_ts = time.time()
    for chat, lid, ct, packed in iter_voice_messages(ctx.decrypted, ctx.allow_md5, ctx.since):
        key = f"{chat}|{lid}"
        vkey = hashlib.md5(f"voice|{chat}|{lid}".encode()).hexdigest()
        text = extract_voice_text(packed)
        if text:
            ctx.ledger["assets"][vkey] = {
                "md5": vkey, "kind": "voice", "chat": chat, "local_id": lid,
                "create_time": ct, "state": STATE_READY, "channel": "wechat-asr",
                "chars": len(text), "text_head": text[:ctx.max_chars],
                "parsed_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
            }
            ctx.mark(key, vkey, ct)
            v_ready += 1
            log(f"[VOICE] {chat} lid={lid} -> {len(text)} 字")
        elif now_ts - ct > v_window:
            # 已过等待窗口仍无转写：落终态，避免永久挂住水位
            ctx.ledger["assets"][vkey] = {
                "md5": vkey, "kind": "voice", "chat": chat, "local_id": lid,
                "create_time": ct, "state": STATE_SKIPPED,
                "deny_reason": "voice_not_transcribed",
            }
            ctx.mark(key, vkey, ct)
            v_skipped += 1
        else:
            # 保持 pending：转写到达后下一轮自动转 ready
            prev = ctx.ledger["assets"].get(vkey) or {}
            ctx.ledger["assets"][vkey] = {
                "md5": vkey, "kind": "voice", "chat": chat, "local_id": lid,
                "create_time": ct, "state": STATE_PENDING,
                "deny_reason": "voice_awaiting_transcription",
                "attempts": int(prev.get("attempts") or 0),
            }
            ctx.ledger["by_message"].setdefault(key, vkey)
            v_pending += 1
    ctx.summary["voice_ready"] = v_ready
    ctx.summary["voice_pending"] = v_pending
    ctx.summary["voice_skipped"] = v_skipped
    log(f"[VOICE] ready={v_ready} pending={v_pending} skipped={v_skipped}")


def _record_image_outcome(
    ctx: _MediaRunContext,
    asset_id: str,
    key: str,
    anchor: dict[str, Any],
    ct: int,
    *,
    state: str,
    deny_reason: str,
    attempts: int | None = None,
    summary_bucket: str | None = None,
    advance_watermark: bool = True,
) -> None:
    """Persist an image skip/failed/pending record and link its message anchor."""
    rec: dict[str, Any] = {
        "asset_id": asset_id, "kind": "image", "state": state,
        "deny_reason": deny_reason, "anchor": anchor, "create_time": ct,
    }
    if attempts is not None:
        rec["attempts"] = attempts
    ctx.ledger["assets"][asset_id] = rec
    if advance_watermark:
        ctx.mark(key, asset_id, ct)
    else:
        ctx.ledger["by_message"].setdefault(key, asset_id)
    ctx.ledger.setdefault("anchors", {})[key] = anchor
    if summary_bucket:
        ctx.summary[summary_bucket] += 1


def _run_image_ocr(
    final_data: bytes,
    sha256_hex: str,
    ocr_enabled: bool,
    ocr_providers: tuple[str, ...],
    ocr_timeout: int,
) -> dict[str, Any]:
    """Run local OCR on decrypted image bytes if enabled."""
    ocr_record: dict[str, Any] = {
        "status": "skipped", "text": "", "provider": "none",
        "lang": "", "confidence": None, "version": 1, "sha256": sha256_hex,
    }
    if not ocr_enabled:
        return ocr_record
    try:
        import wechat_ocr
    except ImportError:
        wechat_ocr = None
    if not wechat_ocr:
        ocr_record["status"] = "unavailable"
        return ocr_record
    try:
        ores = wechat_ocr.ocr_image(final_data, providers=ocr_providers, timeout=ocr_timeout)
        return {
            "status": ores.status, "text": ores.text, "provider": ores.provider,
            "lang": ores.lang, "confidence": ores.confidence, "version": 1, "sha256": sha256_hex,
        }
    except Exception as e:  # noqa: BLE001
        return {
            "status": "failed", "text": "", "provider": "none",
            "lang": "", "confidence": None, "version": 1, "sha256": sha256_hex,
            "error": str(e)[:200],
        }


def _process_images(ctx: _MediaRunContext, wechat_image: Any, image_keys: Any) -> None:
    """Decrypt V2 AES+XOR images, convert WXGF if needed, run OCR, and export."""
    img_cfg = ctx.policy.get("image") or {}
    max_pixels = int(img_cfg.get("max_pixels") or 50_000_000)
    wxgf_animated = (img_cfg.get("wxgf") or {}).get("animated", "skip")
    ocr_cfg = img_cfg.get("ocr") or {}
    ocr_enabled = bool(ocr_cfg.get("enabled", True))
    ocr_providers = tuple(ocr_cfg.get("providers", ["rapidocr", "tesseract"]))
    ocr_timeout = int(ocr_cfg.get("timeout", 60))
    img_pending_window = int((ctx.policy.get("readiness") or {}).get("max_pending_age_s") or 1800)
    img_max_retries = int((ctx.policy.get("readiness") or {}).get("max_parse_retries") or 2)

    dir2id_img, hl_images = load_image_hardlink(ctx.decrypted)
    now_ts = time.time()

    for chat, lid, ct, sender, img_info in iter_image_messages(ctx.decrypted, ctx.allow_md5, ctx.since):
        if ctx.processed >= ctx.max_items:
            log("[INFO] 达到本轮 max_items 上限，收工。")
            break
        key = f"{chat}|{lid}"
        if kind_used(ctx.daily, "image") >= ctx.budgets["image"]:
            defer_for_budget(ctx.ledger, "image", key, ct, ctx.summary)
            log("[INFO] 今日图片预算用尽，收工。")
            break

        raw_md5 = img_info.get("md5", "")
        if not raw_md5:
            ctx.mark(key, None, ct)
            ctx.summary["skipped"] += 1
            continue

        asset_id = clean_asset_id(raw_md5)
        anchor = {
            "chat_id": chat, "chat_name": resolve_chat_name(chat, ctx.vault),
            "local_id": lid, "ts": ct, "sender": sender,
        }

        existing = ctx.ledger["assets"].get(asset_id)
        if existing and existing.get("state") in (STATE_READY, STATE_SKIPPED, STATE_FAILED):
            if existing.get("state") == STATE_READY and "text_head" not in existing:
                ocr_info = existing.get("ocr") or {}
                if ocr_info.get("status") == "ready" and ocr_info.get("text"):
                    raw_ocr = str(ocr_info["text"]).strip()
                    existing["text_head"] = (raw_ocr[:2000] + "…") if len(raw_ocr) > 2000 else raw_ocr
                else:
                    existing["text_head"] = ""
            ctx.mark(key, asset_id, ct)
            ctx.ledger.setdefault("anchors", {})[key] = anchor
            ctx.summary["skipped"] += 1
            continue

        if existing and existing.get("state") == STATE_PENDING:
            if int(existing.get("attempts") or 0) >= img_max_retries:
                existing["state"] = STATE_FAILED
                existing["deny_reason"] = "retries_exhausted"
                ctx.mark(key, asset_id, ct)
                ctx.ledger.setdefault("anchors", {})[key] = anchor
                ctx.summary["failed"] += 1
                continue

        hl_entry = hl_images.get(asset_id) or hl_images.get(raw_md5)
        month = (dir2id_img.get(hl_entry[1]) or dir2id_img.get(hl_entry[2])) if hl_entry else None
        disk_asset_id = clean_asset_id(hl_entry[0]) if hl_entry else asset_id

        chat_hash = hashlib.md5(chat.encode("utf-8")).hexdigest()
        candidates, how = find_image_dat(ctx.attach_root, ctx.cache_root, chat_hash, month, disk_asset_id)
        if not candidates and disk_asset_id != asset_id:
            candidates, how = find_image_dat(ctx.attach_root, ctx.cache_root, chat_hash, month, asset_id)
        asset_id = disk_asset_id

        existing = ctx.ledger["assets"].get(asset_id)
        if existing and existing.get("state") in (STATE_READY, STATE_SKIPPED, STATE_FAILED):
            ctx.mark(key, asset_id, ct)
            ctx.ledger.setdefault("anchors", {})[key] = anchor
            ctx.summary["skipped"] += 1
            continue

        if not candidates:
            if how.startswith("unresolved:ambiguous"):
                _record_image_outcome(
                    ctx, asset_id, key, anchor, ct,
                    state=STATE_SKIPPED, deny_reason=how, summary_bucket="unresolved",
                )
            elif now_ts - ct < img_pending_window:
                prev_att = int((existing or {}).get("attempts") or 0)
                _record_image_outcome(
                    ctx, asset_id, key, anchor, ct,
                    state=STATE_PENDING, deny_reason="image_not_on_disk",
                    attempts=prev_att + 1, advance_watermark=False,
                )
            else:
                _record_image_outcome(
                    ctx, asset_id, key, anchor, ct,
                    state=STATE_SKIPPED, deny_reason="missing_source", summary_bucket="skipped",
                )
            continue

        best_dat = rank_image_variants(candidates)[0]
        quality = quality_of_path(best_dat)
        variant = variant_of_path(best_dat)
        rel_dat_str = (
            str(best_dat.relative_to(ctx.account_dir))
            if (ctx.account_dir and best_dat.is_relative_to(ctx.account_dir))
            else str(best_dat)
        )

        if ctx.args.dry_run:
            log(f"[DRY] Image {chat} lid={lid} {asset_id} {best_dat.name} ({how}, {quality})")
            ctx.processed += 1
            continue

        if not wechat_image:
            _record_image_outcome(
                ctx, asset_id, key, anchor, ct,
                state=STATE_SKIPPED, deny_reason="skipped:decryptor_unavailable", summary_bucket="skipped",
            )
            continue
        if not image_keys:
            _record_image_outcome(
                ctx, asset_id, key, anchor, ct,
                state=STATE_SKIPPED, deny_reason="missing_keys", summary_bucket="skipped",
            )
            continue

        dec = wechat_image.decrypt_dat(best_dat, image_keys)
        if not dec or not dec.data:
            prev_att = int((existing or {}).get("attempts") or 0)
            _record_image_outcome(
                ctx, asset_id, key, anchor, ct,
                state=STATE_FAILED, deny_reason="decrypt_failed",
                attempts=prev_att + 1, summary_bucket="failed",
            )
            continue

        width, height = dec.width, dec.height
        if width and height and (width * height > max_pixels):
            _record_image_outcome(
                ctx, asset_id, key, anchor, ct,
                state=STATE_SKIPPED, deny_reason="max_pixels_exceeded", summary_bucket="skipped",
            )
            continue

        final_data = dec.data
        final_fmt = (dec.fmt or "jpg").lower()
        if final_fmt == "wxgf":
            staging_png = ctx.staging_root / f"{asset_id}.png"
            staging_png.parent.mkdir(parents=True, exist_ok=True)
            try:
                ok, is_anim = wechat_image.convert_wxgf(dec.data, staging_png, animated=wxgf_animated)
                if is_anim and wxgf_animated == "skip":
                    _record_image_outcome(
                        ctx, asset_id, key, anchor, ct,
                        state=STATE_SKIPPED, deny_reason="skipped:animated", summary_bucket="skipped",
                    )
                    continue
                if not ok or not staging_png.is_file():
                    _record_image_outcome(
                        ctx, asset_id, key, anchor, ct,
                        state=STATE_FAILED, deny_reason="wxgf_convert_failed", summary_bucket="failed",
                    )
                    continue
                final_data = staging_png.read_bytes()
                final_fmt = "png"
            finally:
                if staging_png.exists():
                    staging_png.unlink()

        sha256_hex = hashlib.sha256(final_data).hexdigest()
        ocr_record = _run_image_ocr(final_data, sha256_hex, ocr_enabled, ocr_providers, ocr_timeout)

        date_dir = ctx.out_root / ctx.today / asset_id
        date_dir.mkdir(parents=True, exist_ok=True)
        export_file = date_dir / f"image.{final_fmt}"
        export_file.write_bytes(final_data)

        vault_media_dir = ctx.vault / "media" / asset_id
        vault_media_dir.mkdir(parents=True, exist_ok=True)
        _link_or_copy(export_file, vault_media_dir / f"image.{final_fmt}")

        if ocr_record.get("status") == "ready" and ocr_record.get("text"):
            raw_ocr = str(ocr_record["text"]).strip()
            text_head = (raw_ocr[:2000] + "…") if len(raw_ocr) > 2000 else raw_ocr
        else:
            text_head = ""

        ctx.ledger["assets"][asset_id] = {
            "asset_id": asset_id, "kind": "image",
            "quality": getattr(dec, "quality", None) or quality,
            "format": final_fmt, "width": width, "height": height,
            "bytes": len(final_data), "sha256": sha256_hex,
            "text_head": text_head,
            "path": f"media/{asset_id}/image.{final_fmt}",
            "url": f"/api/wechat/media/{asset_id}/image.{final_fmt}",
            "anchor": anchor, "source": {"dat": rel_dat_str, "variant": variant},
            "ocr": ocr_record, "state": STATE_READY,
            "parsed_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        }
        ctx.mark(key, asset_id, ct)
        ctx.ledger.setdefault("anchors", {})[key] = anchor
        charge_kind(ctx.daily, "image", 1, len(final_data))
        ctx.summary["ready"] += 1
        ctx.processed += 1
        log(f"[OK] Image {chat} lid={lid} {asset_id} -> {export_file} "
            f"({len(final_data)}B, ocr={ocr_record['status']})")


def _record_video_skip(
    ctx: _MediaRunContext,
    asset_id: str,
    key: str,
    anchor: dict[str, Any],
    v_info: dict[str, Any],
    existing: dict[str, Any] | None,
    ct: int,
    *,
    deny_reason: str,
    size_bytes: int,
    source: str,
    fmt: str = "mp4",
) -> None:
    """Persist a skipped video record and advance watermark."""
    ctx.ledger["assets"][asset_id] = {
        "md5": asset_id, "kind": "video", "state": STATE_SKIPPED,
        "deny_reason": deny_reason, "format": fmt, "bytes": size_bytes,
        "duration_s": int(v_info.get("playlength") or 0) or None,
        "width": None, "height": None, "path": None, "thumb": None,
        "anchor": anchor, "source": source, "create_time": ct,
        "attempts": int((existing or {}).get("attempts") or 0) + 1,
        "parsed_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
    }
    ctx.mark(key, asset_id, ct)
    ctx.ledger.setdefault("anchors", {})[key] = anchor
    ctx.summary["skipped"] += 1


def _extract_video_thumbnail(
    export_video: Path,
    date_dir: Path,
    vault_media_dir: Path,
    today: str,
    asset_id: str,
    thumb_src: Path | None,
    thumb_mode: str,
    keep_thumb: bool,
    wechat_image: Any,
    image_keys: Any,
    ffmpeg_bin: str | None,
    ffmpeg_timeout: int,
) -> tuple[str | None, str | None]:
    """Extract or decrypt a video thumbnail and return (thumb_rel_path, thumb_error)."""
    if not keep_thumb:
        return None, None

    thumb_rel_path: str | None = None
    thumb_error: str | None = None

    # 1. WeChat native thumbnail (preferred when mode is auto/wechat)
    if thumb_mode in ("auto", "wechat") and thumb_src and thumb_src.is_file() and wechat_image and image_keys:
        dec_thumb = wechat_image.decrypt_dat(thumb_src, image_keys)
        if dec_thumb and dec_thumb.data:
            thumb_export = date_dir / "thumb.jpg"
            thumb_export.write_bytes(dec_thumb.data)
            thumb_rel_path = f"media/{today}/{asset_id}/thumb.jpg"
            _link_or_copy(thumb_export, vault_media_dir / "thumb.jpg")

    # 2. ffmpeg frame extraction fallback (if mode is auto or ffmpeg)
    need_ffmpeg = (thumb_mode == "auto" and thumb_rel_path is None) or thumb_mode == "ffmpeg"
    if not need_ffmpeg:
        return thumb_rel_path, thumb_error
    if not ffmpeg_bin:
        return None, "no_ffmpeg"

    thumb_export = date_dir / "thumb.jpg"
    cmd = [
        ffmpeg_bin, "-nostdin", "-loglevel", "error", "-ss", "1",
        "-i", str(export_video), "-frames:v", "1",
        "-vf", "scale='min(720,iw)':-2", "-y", str(thumb_export),
    ]
    try:
        res = subprocess.run(cmd, capture_output=True, timeout=ffmpeg_timeout)
        if res.returncode == 0 and thumb_export.is_file():
            thumb_rel_path = f"media/{today}/{asset_id}/thumb.jpg"
            _link_or_copy(thumb_export, vault_media_dir / "thumb.jpg")
        else:
            thumb_error = "failed"
    except subprocess.TimeoutExpired:
        thumb_error = "timeout"
    except Exception:  # noqa: BLE001
        thumb_error = "failed"
    return thumb_rel_path, thumb_error


def _process_videos(ctx: _MediaRunContext, wechat_image: Any, image_keys: Any) -> None:
    """Export plaintext MP4 videos, parse dimensions/duration, and attach thumbnails."""
    video_cfg = ctx.policy.get("video") or {}
    video_max_bytes = int(video_cfg.get("max_bytes") or 524_288_000)
    video_copy_mode = str(video_cfg.get("copy_mode") or "copy")
    keep_thumb = bool(video_cfg.get("keep_thumb", True))
    thumb_cfg = video_cfg.get("thumbnail") or {}
    thumb_mode = str(thumb_cfg.get("mode") or "auto").lower()
    ffmpeg_timeout = int(thumb_cfg.get("ffmpeg_timeout") or 20)
    ffmpeg_bin = shutil.which("ffmpeg")
    video_root = (
        Path(ctx.policy["wechat_video_root"]).expanduser()
        if ctx.policy.get("wechat_video_root")
        else ((ctx.account_dir / "msg" / "video") if ctx.account_dir else None)
    )
    dir2id_video, hl_video = load_video_hardlink(ctx.decrypted)
    video_skip_ext = {e for e in ctx.skip_ext if e not in ("mp4", "mov")}

    for chat, lid, ct, sender, v_info in iter_video_messages(ctx.decrypted, ctx.allow_md5, ctx.since):
        if ctx.processed >= ctx.max_items:
            log("[INFO] 达到本轮 max_items 上限，收工。")
            break
        key = f"{chat}|{lid}"
        if kind_used(ctx.daily, "video") >= ctx.budgets["video"]:
            defer_for_budget(ctx.ledger, "video", key, ct, ctx.summary)
            log("[INFO] 今日视频预算用尽，收工。")
            break

        raw_md5 = v_info.get("md5", "")
        if not raw_md5:
            ctx.mark(key, None, ct)
            ctx.summary["skipped"] += 1
            continue

        asset_id = clean_asset_id(raw_md5)
        anchor = {
            "chat_id": chat, "chat_name": resolve_chat_name(chat, ctx.vault),
            "local_id": lid, "ts": ct, "sender": sender,
        }
        existing = ctx.ledger["assets"].get(asset_id)
        if existing and existing.get("state") in (STATE_READY, STATE_SKIPPED, STATE_FAILED):
            ctx.mark(key, asset_id, ct)
            ctx.ledger.setdefault("anchors", {})[key] = anchor
            ctx.summary["skipped"] += 1
            continue

        decl_len = int(v_info.get("length") or 0)
        if decl_len > video_max_bytes:
            _record_video_skip(
                ctx, asset_id, key, anchor, v_info, existing, ct,
                deny_reason="oversize", size_bytes=decl_len, source="probe",
            )
            continue

        hl_entry = hl_video.get(asset_id)
        month = (dir2id_video.get(hl_entry[1]) or dir2id_video.get(hl_entry[2])) if hl_entry else None
        chat_hash = hashlib.md5(chat.encode("utf-8")).hexdigest()
        src_file: Path | None = None
        thumb_src: Path | None = None
        how = "probe"

        if hl_entry and video_root and month and re.fullmatch(r"\d{4}-\d{2}", month):
            p = video_root / month / hl_entry[0]
            if p.is_file():
                src_file = p
                how = "hardlink"
        if not src_file:
            src_file, thumb_src, p_how = find_video_source(video_root, ctx.attach_root, chat_hash, month, asset_id)
            how = "probe" if src_file else p_how

        if not src_file or not src_file.is_file():
            _record_video_skip(
                ctx, asset_id, key, anchor, v_info, existing, ct,
                deny_reason="missing_source", size_bytes=decl_len or 0, source=how,
            )
            continue

        actual_size = src_file.stat().st_size
        if actual_size > video_max_bytes:
            _record_video_skip(
                ctx, asset_id, key, anchor, v_info, existing, ct,
                deny_reason="oversize", size_bytes=actual_size, source=how,
            )
            continue

        ext = src_file.suffix.lstrip(".").lower()
        if ext in video_skip_ext:
            _record_video_skip(
                ctx, asset_id, key, anchor, v_info, existing, ct,
                deny_reason="ext_denied", size_bytes=actual_size, source=how, fmt=ext,
            )
            continue

        head = b""
        try:
            with open(src_file, "rb") as fh:
                head = fh.read(32)
        except OSError:
            pass

        is_plaintext_mp4 = (
            (len(head) >= 8 and head[4:8] == b"ftyp")
            or (wechat_image and wechat_image.detect_format(head) in ("mp4", "mov"))
        )
        # 本机实测 Linux 微信视频均为明文 MP4；非明文或 V1/V2 .dat 均记为未验证跳过。
        if not is_plaintext_mp4:
            _record_video_skip(
                ctx, asset_id, key, anchor, v_info, existing, ct,
                deny_reason="encrypted_video_unverified", size_bytes=actual_size, source=how,
            )
            continue

        date_dir = ctx.out_root / ctx.today / asset_id
        date_dir.mkdir(parents=True, exist_ok=True)
        export_video = date_dir / "video.mp4"
        if video_copy_mode == "hardlink":
            _link_or_copy(src_file, export_video, overwrite=True)
        else:
            shutil.copy2(src_file, export_video)

        vault_media_dir = ctx.vault / "media" / asset_id
        vault_media_dir.mkdir(parents=True, exist_ok=True)
        _link_or_copy(export_video, vault_media_dir / "video.mp4")

        w, h, dur = None, None, None
        if wechat_image and hasattr(wechat_image, "parse_mp4_metadata"):
            try:
                with open(export_video, "rb") as fh:
                    mp4_head = fh.read(1024 * 1024)
                w, h, dur = wechat_image.parse_mp4_metadata(mp4_head)
            except Exception:  # noqa: BLE001
                pass

        thumb_rel_path, thumb_error = _extract_video_thumbnail(
            export_video, date_dir, vault_media_dir, ctx.today, asset_id,
            thumb_src, thumb_mode, keep_thumb, wechat_image, image_keys, ffmpeg_bin, ffmpeg_timeout,
        )

        ctx.ledger["assets"][asset_id] = {
            "md5": asset_id, "kind": "video", "state": STATE_READY,
            "deny_reason": None, "format": "mp4", "bytes": actual_size,
            "duration_s": dur or int(v_info.get("playlength") or 0) or None,
            "width": w, "height": h,
            "path": f"media/{ctx.today}/{asset_id}/video.mp4",
            "thumb": thumb_rel_path, "thumb_error": thumb_error,
            "anchor": anchor,
            "source": "hardlink" if how == "hardlink" else "probe",
            "create_time": ct,
            "attempts": int((existing or {}).get("attempts") or 0) + 1,
            "parsed_at": datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds"),
        }
        ctx.mark(key, asset_id, ct)
        ctx.ledger.setdefault("anchors", {})[key] = anchor
        charge_kind(ctx.daily, "video", 1, actual_size)
        ctx.summary["ready"] += 1
        ctx.processed += 1
        log(f"[OK] Video {chat} lid={lid} {asset_id} -> {export_video} ({actual_size}B)")


def main() -> int:
    ap = argparse.ArgumentParser(description="WeChat 媒体解析 worker")
    ap.add_argument("--policy", default=str(DEFAULT_POLICY))
    ap.add_argument("--vault", default=str(DEFAULT_VAULT))
    ap.add_argument("--dry-run", action="store_true", help="只打印将解析的清单，不上传")
    ap.add_argument("--max-items", type=int, default=None)
    ap.add_argument("--since-days", type=int, default=None,
                    help="显式回溯天数（一次性回填用；不给则按 ledger 水位 − lookback_hours）")
    ap.add_argument("--timeout", type=int, default=900)
    ap.add_argument("--lang", default="ch")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()

    policy_path = Path(args.policy).expanduser()
    vault = Path(args.vault).expanduser()
    policy = load_policy(policy_path)

    if not policy.get("enabled"):
        log("[INFO] media_policy.enabled=false，无事可做。")
        return 0

    allow = [c for c in (policy.get("chat_allowlist") or []) if c]
    if not allow:
        log("[INFO] chat_allowlist 为空 = 媒体全关，无事可做。")
        return 0
    kinds = policy.get("kinds") or {}
    if not (kinds.get("file") or kinds.get("voice") or kinds.get("image") or kinds.get("video")):
        log("[INFO] kinds.file、kinds.voice、kinds.image 与 kinds.video 均关闭，无事可做。")
        return 0

    lock_path = vault / "state" / "media.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = lock_path.open("w")
    try:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("[INFO] 已有 worker 在运行，跳过本轮。")
            return 0

        decrypted = resolve_decrypted(vault)
        if not (decrypted / "message").is_dir():
            log(f"[ERROR] 解密库不可用：{decrypted}")
            return 1

        ledger_path = vault / "state" / "media_ledger.json"
        ledger = load_ledger(ledger_path)
        today = datetime.now(SHANGHAI_TZ).strftime("%Y-%m-%d")
        daily = ledger["daily"].setdefault(today, {"parsed": 0, "skipped": 0, "bytes": 0, "by_kind": {}})

        budgets = resolve_kind_budgets(policy)
        max_items = args.max_items if args.max_items is not None else int(policy.get("max_items_per_run") or 10)
        precise_cfg = policy.get("precise") or {}
        token_file = precise_cfg.get("token_file")
        token_ok = bool(precise_cfg.get("enabled", True)) and precise_token_available(token_file)

        files_root = discover_wechat_files_root(policy.get("wechat_files_glob") or DEFAULT_WECHAT_GLOB)
        if not files_root and kinds.get("file"):
            log("[ERROR] 未找到微信接收文件目录（msg/file）。")
            return 1

        account_dir = (
            Path(policy["wechat_account_dir"]).expanduser()
            if policy.get("wechat_account_dir")
            else (files_root.parent.parent if files_root else None)
        )
        attach_root = (
            Path(policy["wechat_attach_root"]).expanduser()
            if policy.get("wechat_attach_root")
            else ((account_dir / "msg" / "attach") if account_dir else None)
        )
        cache_root = (
            Path(policy["wechat_cache_root"]).expanduser()
            if policy.get("wechat_cache_root")
            else ((account_dir / "cache") if account_dir else None)
        )
        wxid = policy.get("wxid") or (account_dir.name if account_dir else "")
        log(f"[INFO] files_root={files_root}  attach_root={attach_root}  vault={vault}  allow={allow}")

        lookback = int(policy.get("lookback_hours") or 72) * 3600
        initial_days = int(policy.get("initial_since_days") or 7)
        wm = int(ledger.get("watermark") or 0)
        # 首次运行不做全历史回溯：只从最近 N 天开始，且按时间倒序（新内容优先）
        if args.since_days is not None:
            since = int(time.time()) - int(args.since_days) * 86400
        else:
            since = (wm - lookback) if wm else int(time.time()) - initial_days * 86400
        since = max(0, since)
        log(
            f"[INFO] since={datetime.fromtimestamp(since, SHANGHAI_TZ).isoformat()}  "
            f"budget=file:{kind_used(daily, 'file')}/{budgets['file']} "
            f"image:{kind_used(daily, 'image')}/{budgets['image']} "
            f"video:{kind_used(daily, 'video')}/{budgets['video']}  "
            f"max_items={max_items}  precise_token={'available' if token_ok else 'unavailable'}"
        )

        ctx = _MediaRunContext(
            args=args,
            policy=policy,
            vault=vault,
            decrypted=decrypted,
            ledger=ledger,
            daily=daily,
            budgets=budgets,
            max_items=max_items,
            since=since,
            today=today,
            allow_md5={hashlib.md5(c.encode()).hexdigest() for c in allow},
            files_root=files_root,
            account_dir=account_dir,
            attach_root=attach_root,
            cache_root=cache_root,
            wxid=wxid,
            staging_root=vault / "staging" / "media",
            out_root=vault / "exports" / "media",
            skip_ext={e.lower().lstrip(".") for e in policy.get("skip_ext") or []},
            ext_allow={e.lower().lstrip(".") for e in policy.get("file_ext_allow") or []},
            max_chars=int((policy.get("render") or {}).get("max_chars_per_doc") or 4000),
            token_file=token_file,
            token_ok=token_ok,
            precise_max_bytes=int(precise_cfg.get("max_bytes") or PRECISE_MAX_BYTES),
            settled_max=since,
        )

        if kinds.get("file"):
            _process_files(ctx)
        if kinds.get("voice"):
            _process_voices(ctx)

        if kinds.get("image") or kinds.get("video"):
            wechat_image = _load_wechat_image()
            image_keys = _resolve_image_keys(wechat_image, policy, account_dir, wxid, vault)
            if kinds.get("image"):
                _process_images(ctx, wechat_image, image_keys)
            if kinds.get("video"):
                _process_videos(ctx, wechat_image, image_keys)

        ledger["watermark"] = max(int(ledger.get("watermark") or 0), ctx.settled_max)
        ledger["updated_at"] = datetime.now(SHANGHAI_TZ).isoformat(timespec="seconds")
        if not args.dry_run:
            save_json_atomic(ledger_path, ledger)
        log(f"[DONE] {ctx.summary} daily={daily} watermark={ledger['watermark']}")
        return 0
    finally:
        lock_fh.close()


if __name__ == "__main__":
    sys.exit(main())
