"""Unit tests for bin/wx_schema_probe.py and bin/wx_extras.py (synthetic fixtures)."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

BIN_DIR = Path(__file__).resolve().parents[1] / "bin"
if str(BIN_DIR) not in sys.path:
    sys.path.insert(0, str(BIN_DIR))

import wx_extras  # noqa: E402
import wx_schema_probe  # noqa: E402


def _init_db(path: Path, ddl: list[str], rows: list[tuple[str, tuple]] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(path))
    for stmt in ddl:
        con.execute(stmt)
    for sql, params in rows or []:
        con.execute(sql, params)
    con.commit()
    con.close()


def test_schema_probe_metadata_only(tmp_path: Path) -> None:
    secret_msg = "SUPER_SECRET_PRIVATE_CHAT_TEXT"
    _init_db(
        tmp_path / "favorite" / "favorite.db",
        ["CREATE TABLE fav_db_item (local_id INTEGER, type INTEGER, update_time INTEGER, xml TEXT)"],
        [("INSERT INTO fav_db_item VALUES (?, ?, ?, ?)", (1, 5, 1700000000, secret_msg))],
    )
    report = wx_schema_probe.probe_vault_schema(tmp_path)
    assert report["databases"]["favorite"]["present"] is True
    assert report["databases"]["favorite"]["tables"]["fav_db_item"]["row_count"] == 1
    assert report["databases"]["sns"]["present"] is False
    assert secret_msg not in json.dumps(report)


def test_query_favorites_and_missing(tmp_path: Path) -> None:
    assert wx_extras.query_favorites(tmp_path)["available"] is False

    fav_xml = (
        "<favitem type='5'><title>Rust Guide</title><desc>Memory safety notes</desc>"
        "<source><fromusr>wxid_alice</fromusr></source>"
        "<weburlitem><link>https://example.com/rust</link></weburlitem></favitem>"
    )
    _init_db(
        tmp_path / "favorite" / "favorite.db",
        ["CREATE TABLE fav_db_item (local_id INTEGER, type INTEGER, update_time INTEGER, xml TEXT)"],
        [
            ("INSERT INTO fav_db_item VALUES (?, ?, ?, ?)", (1, 5, 1700000100, fav_xml)),
            ("INSERT INTO fav_db_item VALUES (?, ?, ?, ?)", (2, 1, 1700000200, "<!DOCTYPE bad><broken")),
        ],
    )
    res = wx_extras.query_favorites(tmp_path, query="rust")
    assert res["available"] is True
    assert res["count"] == 1
    assert res["items"][0]["title"] == "Rust Guide"
    assert res["items"][0]["url"] == "https://example.com/rust"
    assert res["items"][0]["from_user"] == "wxid_alice"


def test_query_group_announcements_real_4x_schema(tmp_path: Path) -> None:
    _init_db(
        tmp_path / "contact" / "contact.db",
        [
            "CREATE TABLE chat_room (id INTEGER, username TEXT, owner TEXT, ext_buffer BLOB)",
            (
                "CREATE TABLE chat_room_info_detail ("
                "room_id_ INTEGER, username_ TEXT, announcement_ TEXT, "
                "announcement_editor_ TEXT, announcement_publish_time_ INTEGER)"
            ),
        ],
        [
            ("INSERT INTO chat_room VALUES (?, ?, ?, ?)", (1, "g1@chatroom", "wxid_boss", b"")),
            (
                "INSERT INTO chat_room_info_detail VALUES (?, ?, ?, ?, ?)",
                (1, "g1@chatroom", "每周五例会 15:00", "wxid_boss", 1700000300),
            ),
            (
                "INSERT INTO chat_room_info_detail VALUES (?, ?, ?, ?, ?)",
                (2, "g2@chatroom", "", "", 0),
            ),
        ],
    )
    res = wx_extras.query_group_announcements(tmp_path, query="例会")
    assert res["available"] is True
    assert res["table"] == "chat_room_info_detail"
    assert res["count"] == 1
    assert res["items"][0]["chat_id"] == "g1@chatroom"
    assert res["items"][0]["editor"] == "wxid_boss"

    filtered = wx_extras.query_group_announcements(tmp_path, chat_id="g2@chatroom")
    assert filtered["count"] == 0


def test_query_sns_notifications(tmp_path: Path) -> None:
    _init_db(
        tmp_path / "sns" / "sns.db",
        [
            "CREATE TABLE SnsMessage_tmp3 ("
            "local_id INTEGER, feed_id TEXT, type INTEGER, from_username TEXT, "
            "to_username TEXT, create_time INTEGER, content TEXT)"
        ],
        [
            ("INSERT INTO SnsMessage_tmp3 VALUES (?, ?, ?, ?, ?, ?, ?)", (1, "999", 2, "wxid_bob", "wxid_me", 1700000400, "赞！")),
            ("INSERT INTO SnsMessage_tmp3 VALUES (?, ?, ?, ?, ?, ?, ?)", (2, "888", 1, "wxid_carol", "wxid_me", 1700000200, "")),
        ],
    )
    res = wx_extras.query_sns_notifications(tmp_path, query="赞")
    assert res["available"] is True
    assert res["table"] == "SnsMessage_tmp3"
    assert res["count"] == 1
    assert res["items"][0]["tid"] == "999"
    assert res["items"][0]["from_user"] == "wxid_bob"
    assert res["items"][0]["content"] == "赞！"
