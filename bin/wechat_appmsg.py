"""wechat_appmsg: Clean-room, pure-stdlib parser for WeChat 4.x appmsg (type=49) & emoji (type=47).

Zero I/O, zero third-party dependencies, defensive against malformed or oversized XML.
"""
from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from typing import Any

# Cap XML input size to avoid CPU/memory spikes on pathological payloads.
_MAX_XML_BYTES = 512 * 1024
_MAX_RECORD_ITEMS = 50
_SENDER_PREFIX_RE = re.compile(r"^([a-zA-Z0-9_\-]+):\n(.*)$", re.DOTALL)
_DOCTYPE_RE = re.compile(r"<!(?:DOCTYPE|ENTITY)[^>]*>", re.IGNORECASE)


def split_sender_prefix(raw_text: str) -> tuple[str, str]:
    """Preserve group-chat ``wxid_xxx:\\n`` prefix if present."""
    if not raw_text:
        return "", ""
    m = _SENDER_PREFIX_RE.match(raw_text)
    if m:
        return f"{m.group(1)}:\n", m.group(2)
    return "", raw_text


def _safe_parse_xml(xml_text: str) -> ET.Element | None:
    """Parse XML safely without DTD/entity expansion or crashes on malformed input."""
    if not xml_text or len(xml_text.encode("utf-8", errors="ignore")) > _MAX_XML_BYTES:
        return None
    cleaned = xml_text.replace("\x00", "").strip()
    if "<" not in cleaned:
        return None
    # Strip any DOCTYPE / ENTITY declarations defensively
    cleaned = _DOCTYPE_RE.sub("", cleaned)
    # Trim leading noise before first '<' (e.g. stray headers)
    first_lt = cleaned.find("<")
    if first_lt > 0:
        cleaned = cleaned[first_lt:]
    try:
        return ET.fromstring(cleaned)
    except ET.ParseError:
        return None


def _child_text(node: ET.Element | None, path: str) -> str:
    if node is None:
        return ""
    found = node.find(path)
    if found is None or found.text is None:
        return ""
    return found.text.strip()


def _format_bytes(size_str: str) -> str:
    try:
        size = int(size_str)
    except (TypeError, ValueError):
        return ""
    if size <= 0:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{size} B"
        size /= 1024.0
    return ""


def _summarize_refer_content(refer_type: str, content: str) -> str:
    """Summarize referenced message content, avoiding raw XML leakage."""
    c = (content or "").strip()
    if refer_type in ("3", "image"):
        return "[图片]"
    if refer_type in ("34", "voice"):
        return "[语音]"
    if refer_type in ("43", "video"):
        return "[视频]"
    if refer_type in ("47", "emoji"):
        return "[动画表情]"
    if refer_type in ("48", "location"):
        return "[位置]"
    if c.startswith("<"):
        sub_root = _safe_parse_xml(c)
        if sub_root is not None:
            appmsg = sub_root.find("appmsg") if sub_root.tag != "appmsg" else sub_root
            sub_title = _child_text(appmsg, "title")
            if sub_title:
                return sub_title
        return "[引用卡片]"
    # Collapse multi-line quote into single compact line
    return re.sub(r"\s+", " ", c)[:200]


def _parse_record_items(appmsg: ET.Element) -> list[str]:
    """Extract readable lines from a merged chat-history forward (type=19)."""
    record_node = appmsg.find("recordinfo")
    if record_node is None:
        raw_record = _child_text(appmsg, "recorditem")
        if raw_record:
            # WeChat often XML-escapes <recordinfo> inside <recorditem>
            unescaped = html.unescape(raw_record)
            record_node = _safe_parse_xml(unescaped)
    if record_node is None:
        return []

    datalist = record_node.find("datalist")
    if datalist is None:
        return []

    lines: list[str] = []
    items = datalist.findall("dataitem")
    for idx, item in enumerate(items):
        if idx >= _MAX_RECORD_ITEMS:
            lines.append(f"…（其余 {len(items) - _MAX_RECORD_ITEMS} 条已省略）")
            break
        src_name = _child_text(item, "sourcename") or "未知"
        src_time = _child_text(item, "sourcetime")
        desc = _child_text(item, "datadesc") or _child_text(item, "datatitle")
        datatype = item.attrib.get("datatype", "") or _child_text(item, "datatype")
        if not desc:
            desc = {
                "2": "[图片]",
                "3": "[语音]",
                "4": "[视频]",
                "5": "[链接]",
                "8": "[文件]",
                "17": "[合并转发]",
            }.get(datatype, "[消息]")
        desc_compact = re.sub(r"\s+", " ", desc)[:300]
        header = f"{src_name} ({src_time})" if src_time else src_name
        lines.append(f"- {header}: {desc_compact}")
    return lines


def parse_appmsg(raw_text: str) -> tuple[str, str, str]:
    """Parse WeChat local_type=49 XML into ``(kind, text, note)``.

    Preserves any leading ``wxid:\\n`` group sender prefix in ``text``.
    Falls back gracefully on non-XML or malformed XML.
    """
    prefix, body = split_sender_prefix(raw_text)
    root = _safe_parse_xml(body)
    if root is None:
        kind = "file" if ("<type>6</type>" in body or "<type>74</type>" in body) else "link"
        return kind, raw_text, "卡片/链接/文件"

    appmsg = root.find("appmsg") if root.tag != "appmsg" else root
    if appmsg is None:
        return "link", raw_text, "卡片/链接/文件"

    msg_type = _child_text(appmsg, "type")
    title = _child_text(appmsg, "title")
    des = _child_text(appmsg, "des")
    url = _child_text(appmsg, "url")
    source_name = (
        _child_text(appmsg, "sourcedisplayname")
        or _child_text(root, "appinfo/appname")
    )

    # 1. File attachment (type=6 normal file, type=74 uploading/partial file)
    if msg_type in ("6", "74"):
        totallen = _child_text(appmsg, "appattach/totallen")
        size_label = _format_bytes(totallen)
        parts = [f"[文件] {title}" if title else "[文件]"]
        if size_label:
            parts.append(f"({size_label})")
        formatted = " ".join(parts)
        return "file", f"{prefix}{formatted}", "文件"

    # 2. Quote reply (type=57)
    if msg_type == "57":
        refer = appmsg.find("refermsg")
        refer_name = _child_text(refer, "displayname") or "未知"
        refer_type = _child_text(refer, "type")
        refer_content = _summarize_refer_content(refer_type, _child_text(refer, "content"))
        lines = []
        if refer_content:
            lines.append(f"> 引用 {refer_name}: {refer_content}")
        else:
            lines.append(f"> 引用 {refer_name}")
        if title:
            lines.append(title)
        return "text", f"{prefix}" + "\n".join(lines), "引用回复"

    # 3. Merged forward / chat history (type=19)
    if msg_type == "19":
        header = f"[合并转发] {title}" if title else "[合并转发]"
        items = _parse_record_items(appmsg)
        if items:
            formatted = header + "\n" + "\n".join(items)
        elif des:
            formatted = header + "\n" + des
        else:
            formatted = header
        return "link", f"{prefix}{formatted}", "合并转发"

    # 4. Transfer / Red packet (type=2000 / 2001)
    if msg_type in ("2000", "2001"):
        label = "转账" if msg_type == "2000" else "红包"
        feedesc = _child_text(appmsg, "wcpayinfo/feedesc")
        memo = _child_text(appmsg, "wcpayinfo/pay_memo") or _child_text(appmsg, "wcpayinfo/sendertitle")
        parts = [f"[{label}]"]
        if feedesc:
            parts.append(feedesc)
        if memo:
            parts.append(memo)
        elif title:
            parts.append(title)
        return "other", f"{prefix}" + " ".join(parts), label

    # 5. Links, articles, mini-programs, finder videos (type=5, 4, 33, 36, 51, etc.)
    tag = "小程序" if msg_type in ("33", "36") else "链接"
    summary_parts: list[str] = []
    if title:
        summary_parts.append(f"[{tag}] {title}")
    else:
        summary_parts.append(f"[{tag}]")
    if source_name:
        summary_parts.append(f"来源: {source_name}")
    if des and des != title:
        summary_parts.append(re.sub(r"\s+", " ", des)[:240])
    if url:
        summary_parts.append(url)

    # If we couldn't extract anything meaningful at all, keep original text
    if not title and not des and not url:
        return "link", raw_text, "卡片/链接/文件"
    return "link", f"{prefix}" + "\n".join(summary_parts), tag


def parse_wcpay_structured(raw_text: str) -> dict[str, Any] | None:
    """Extract structured transfer (type=2000) or red-packet (type=2001) metadata.

    Returns None when raw_text is not a WeChat Pay appmsg card.
    """
    _prefix, body = split_sender_prefix(raw_text)
    root = _safe_parse_xml(body)
    if root is None:
        return None
    appmsg = root.find("appmsg") if root.tag != "appmsg" else root
    if appmsg is None:
        return None
    msg_type = _child_text(appmsg, "type")
    if msg_type not in ("2000", "2001"):
        return None

    feedesc = _child_text(appmsg, "wcpayinfo/feedesc")
    amount: float | None = None
    currency = ""
    if feedesc:
        upper = feedesc.upper()
        if "HK$" in upper or "HKD" in upper:
            currency = "HKD"
        elif "US$" in upper or "USD" in upper:
            currency = "USD"
        elif "CA$" in upper or "CAD" in upper:
            currency = "CAD"
        elif "AU$" in upper or "AUD" in upper:
            currency = "AUD"
        elif "￥" in feedesc or "¥" in feedesc or "CNY" in upper or "RMB" in upper:
            currency = "CNY"
        m = re.search(r"(\d+(?:\.\d{1,2})?)", feedesc.replace(",", ""))
        if m:
            try:
                amount = float(m.group(1))
            except ValueError:
                amount = None

    memo = (
        _child_text(appmsg, "wcpayinfo/pay_memo")
        or _child_text(appmsg, "wcpayinfo/sendertitle")
    )
    paysubtype = _child_text(appmsg, "wcpayinfo/paysubtype")
    transfer_id = _child_text(appmsg, "wcpayinfo/transferid")
    return {
        "kind": "transfer" if msg_type == "2000" else "red_packet",
        "msg_type": msg_type,
        "feedesc": feedesc,
        "amount": amount,
        "currency": currency,
        "memo": memo,
        "title": _child_text(appmsg, "title"),
        "paysubtype": paysubtype,
        "transfer_id": transfer_id,
    }


def parse_emoji(raw_text: str) -> dict[str, Any]:
    """Extract metadata from WeChat local_type=47 emoji XML."""
    prefix, body = split_sender_prefix(raw_text)
    root = _safe_parse_xml(body)
    if root is None:
        return {"prefix": prefix, "md5": "", "cdnurl": "", "productid": "", "desc": ""}
    emoji_node = root.find("emoji") if root.tag != "emoji" else root
    if emoji_node is None:
        return {"prefix": prefix, "md5": "", "cdnurl": "", "productid": "", "desc": ""}
    attrib = emoji_node.attrib
    return {
        "prefix": prefix,
        "md5": attrib.get("md5", "").strip(),
        "cdnurl": attrib.get("cdnurl", "").strip(),
        "productid": attrib.get("productid", "").strip(),
        "desc": (attrib.get("desc", "") or attrib.get("meaning", "")).strip(),
    }
