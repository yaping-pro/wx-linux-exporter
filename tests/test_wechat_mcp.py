#!/usr/bin/env python3
"""End-to-End stdio MCP subprocess tests for bin/wechat_mcp.py."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tests.e2e.fixtures_builder import (  # noqa: E402
    BLOCKED_CHAT,
    SYNTH_CHAT,
    build_synthetic_vault,
)


def _create_synthetic_sns_db(vault_dir: Path) -> None:
    sns_dir = vault_dir / "sns"
    sns_dir.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(sns_dir / "sns.db"))
    try:
        con.execute(
            "CREATE TABLE SnsTimeLine ("
            "tid INTEGER PRIMARY KEY, user_name TEXT, content TEXT)"
        )
        xml = (
            "<TimelineObject>"
            f"<username>{SYNTH_CHAT}</username>"
            "<createTime>1761500000</createTime>"
            "<contentDesc>周末去爬山，天气真好</contentDesc>"
            "<ContentObject><title>山顶风景</title></ContentObject>"
            "</TimelineObject>"
        )
        con.execute(
            "INSERT INTO SnsTimeLine (tid, user_name, content) VALUES (?, ?, ?)",
            (1001, SYNTH_CHAT, xml),
        )
        con.commit()
    finally:
        con.close()


class TestWeChatMCPE2E(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls.tmp_path = Path(cls._tmp_dir.name)
        cls.info = build_synthetic_vault(cls.tmp_path, include_packed_info_data=True)
        cls.decrypted_dir = cls.info.vault_dir / "decrypted" / "current"
        _create_synthetic_sns_db(cls.decrypted_dir)

    @classmethod
    def tearDownClass(cls):
        cls._tmp_dir.cleanup()

    def _run_mcp_session(
        self, requests: list[str], extra_args: list[str] | None = None
    ) -> list[dict]:
        cmd = [
            sys.executable,
            str(REPO_ROOT / "bin" / "wechat_mcp.py"),
            "--vault-dir",
            str(self.decrypted_dir),
        ]
        if extra_args:
            cmd.extend(extra_args)

        proc = subprocess.run(
            cmd,
            input="\n".join(requests) + "\n",
            capture_output=True,
            text=True,
            timeout=15,
        )
        self.assertEqual(
            proc.returncode,
            0,
            f"MCP process exited {proc.returncode}\nstderr:\n{proc.stderr}",
        )
        responses = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if line:
                responses.append(json.loads(line))
        return responses

    def test_01_initialize_list_and_read_messages(self):
        reqs = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_conversations", "arguments": {}},
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "read_messages",
                    "arguments": {"chat_id": SYNTH_CHAT, "limit": 2},
                },
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "search_sns",
                    "arguments": {"query": "爬山"},
                },
            }),
        ]
        resps = self._run_mcp_session(reqs)
        by_id = {r["id"]: r for r in resps}

        # Notification must not produce a response
        self.assertEqual(len(resps), 5)

        # initialize
        self.assertEqual(by_id[1]["result"]["serverInfo"]["name"], "wx-linux-exporter-mcp")

        # tools/list
        tool_names = {t["name"] for t in by_id[2]["result"]["tools"]}
        self.assertEqual(
            tool_names,
            {
                "list_conversations",
                "read_messages",
                "search_sns",
                "get_status",
                "list_contacts",
                "search_messages",
                "list_favorites",
                "list_group_announcements",
                "list_sns_notifications",
                "get_storage_summary",
            },
        )

        # list_conversations
        conv_data = json.loads(by_id[3]["result"]["content"][0]["text"])
        chat_ids = {c["chat_id"] for c in conv_data["conversations"]}
        self.assertIn(SYNTH_CHAT, chat_ids)
        self.assertIn(BLOCKED_CHAT, chat_ids)

        # read_messages with pagination
        msg_data = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertFalse(by_id[4]["result"]["isError"])
        self.assertEqual(msg_data["chat_id"], SYNTH_CHAT)
        self.assertEqual(msg_data["count"], 2)
        self.assertIsNotNone(msg_data["next_cursor"])

        # Follow next_cursor to fetch remaining messages
        resps2 = self._run_mcp_session([
            json.dumps({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "read_messages",
                    "arguments": {
                        "chat_id": SYNTH_CHAT,
                        "limit": 10,
                        "cursor": msg_data["next_cursor"],
                    },
                },
            })
        ])
        msg_data2 = json.loads(resps2[0]["result"]["content"][0]["text"])
        self.assertGreaterEqual(msg_data2["count"], 1)
        self.assertIsNone(msg_data2["next_cursor"])

        # search_sns
        self.assertFalse(by_id[5]["result"]["isError"])
        sns_data = json.loads(by_id[5]["result"]["content"][0]["text"])
        self.assertEqual(sns_data["count"], 1)
        self.assertIn("爬山", sns_data["posts"][0]["content"])

    def test_02_allow_chat_isolation_and_error_handling(self):
        reqs = [
            "not-valid-json",
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_conversations", "arguments": {}},
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "read_messages",
                    "arguments": {"chat_id": BLOCKED_CHAT},
                },
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "unknown/method",
            }),
        ]
        resps = self._run_mcp_session(reqs, extra_args=["--allow-chat", SYNTH_CHAT])
        self.assertEqual(resps[0]["error"]["code"], -32700)

        by_id = {r["id"]: r for r in resps if r.get("id") is not None}
        conv_data = json.loads(by_id[1]["result"]["content"][0]["text"])
        chat_ids = {c["chat_id"] for c in conv_data["conversations"]}
        self.assertEqual(chat_ids, {SYNTH_CHAT})

        # Blocked chat must return isError=True
        self.assertTrue(by_id[2]["result"]["isError"])
        self.assertIn("allow_chats", by_id[2]["result"]["content"][0]["text"])

        # Unknown method -> -32601
        self.assertEqual(by_id[3]["error"]["code"], -32601)

    def _add_group_chat(
        self,
        chat_id: str,
        display_name: str,
        total_msgs: int,
        num_speakers: int,
        self_msgs: int,
    ) -> None:
        contact_db = self.decrypted_dir / "contact" / "contact.db"
        con_c = sqlite3.connect(str(contact_db))
        try:
            con_c.execute(
                "INSERT OR REPLACE INTO contact (username, nick_name, remark, alias) "
                "VALUES (?, ?, '', '')",
                (chat_id, display_name),
            )
            con_c.commit()
        finally:
            con_c.close()

        msg_db = self.decrypted_dir / "message" / "message_0.db"
        table = f"Msg_{hashlib.md5(chat_id.encode('utf-8')).hexdigest()}"
        con_m = sqlite3.connect(str(msg_db))
        try:
            con_m.execute(
                f"CREATE TABLE IF NOT EXISTS [{table}] ("
                "local_id INTEGER PRIMARY KEY, server_id INTEGER, local_type INTEGER, "
                "real_sender_id INTEGER, create_time INTEGER, "
                "message_content BLOB, compress_content BLOB)"
            )
            base_ts = 1761500000
            for i in range(total_msgs):
                if i < self_msgs:
                    rsid = 0
                    content = f"my msg {i}".encode("utf-8")
                else:
                    speaker = f"wxid_spk_{i % num_speakers}"
                    rsid = 100 + (i % num_speakers)
                    content = f"{speaker}:\nhi {i}".encode("utf-8")
                con_m.execute(
                    f"INSERT INTO [{table}] VALUES (?, ?, 1, ?, ?, ?, NULL)",
                    (i + 1, i + 1, rsid, base_ts + i * 60, content),
                )
            con_m.commit()
        finally:
            con_m.close()

    def test_03_noisy_group_filtering_and_overrides(self):
        noisy_gid = "noisy_001@chatroom"
        active_gid = "active_002@chatroom"
        quiet_gid = "quiet_003@chatroom"

        self._add_group_chat(noisy_gid, "大水群", total_msgs=120, num_speakers=20, self_msgs=0)
        self._add_group_chat(active_gid, "核心项目群", total_msgs=120, num_speakers=20, self_msgs=15)
        self._add_group_chat(quiet_gid, "小众讨论群", total_msgs=30, num_speakers=5, self_msgs=0)

        # Default mode: noisy_gid filtered out; active_gid & quiet_gid kept
        resps = self._run_mcp_session([
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_conversations", "arguments": {}},
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "read_messages", "arguments": {"chat_id": noisy_gid}},
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "read_messages", "arguments": {"chat_id": active_gid, "limit": 2}},
            }),
        ])
        by_id = {r["id"]: r for r in resps}
        conv_data = json.loads(by_id[1]["result"]["content"][0]["text"])
        chat_ids = {c["chat_id"] for c in conv_data["conversations"]}
        self.assertNotIn(noisy_gid, chat_ids)
        self.assertIn(active_gid, chat_ids)
        self.assertIn(quiet_gid, chat_ids)
        self.assertGreaterEqual(conv_data["filtered_noisy_count"], 1)

        # Reading filtered noisy group returns isError=True
        self.assertTrue(by_id[2]["result"]["isError"])
        self.assertIn("noisy group", by_id[2]["result"]["content"][0]["text"])

        # Reading active group succeeds
        self.assertFalse(by_id[3]["result"]["isError"])

        # --include-noisy-groups disables filtering
        resps_inc = self._run_mcp_session(
            [json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "list_conversations", "arguments": {}},
            })],
            extra_args=["--include-noisy-groups"],
        )
        inc_ids = {
            c["chat_id"]
            for c in json.loads(resps_inc[0]["result"]["content"][0]["text"])["conversations"]
        }
        self.assertIn(noisy_gid, inc_ids)

        # Explicit --allow-chat overrides noisy-group filter
        resps_allow = self._run_mcp_session(
            [json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "read_messages", "arguments": {"chat_id": noisy_gid, "limit": 2}},
            })],
            extra_args=["--allow-chat", noisy_gid],
        )
        self.assertFalse(resps_allow[0]["result"]["isError"])

    def test_04_extended_readonly_tools(self):
        resps = self._run_mcp_session([
            json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/list",
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "get_status", "arguments": {"quick_check": True}},
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_contacts", "arguments": {"limit": 10}},
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "search_messages",
                    "arguments": {"query": "hello", "start": "2020-01-01T00:00:00+08:00", "limit": 5},
                },
            }),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {"name": "get_storage_summary", "arguments": {"top": 5}},
            }),
        ])
        by_id = {r["id"]: r for r in resps}

        tool_names = {t["name"] for t in by_id[1]["result"]["tools"]}
        self.assertTrue(
            {"get_status", "list_contacts", "search_messages", "get_storage_summary"}.issubset(tool_names)
        )

        status_data = json.loads(by_id[2]["result"]["content"][0]["text"])
        self.assertTrue(status_data["ok"])
        self.assertGreaterEqual(status_data["database_count"], 1)

        contacts_data = json.loads(by_id[3]["result"]["content"][0]["text"])
        self.assertIn("contacts", contacts_data)
        self.assertGreaterEqual(contacts_data["total"], 1)

        search_data = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertEqual(search_data["query"], "hello")
        self.assertIn("scanned_chats", search_data)
        self.assertIn("truncated", search_data)

        storage_data = json.loads(by_id[5]["result"]["content"][0]["text"])
        self.assertTrue(storage_data["ok"])
        self.assertGreater(storage_data["unique_bytes"], 0)

    def test_05_untrusted_notice_chat_scoped_search_and_extras(self):
        # Populate synthetic favorites & group announcement tables for read-only MCP parity
        fav_dir = self.decrypted_dir / "favorite"
        fav_dir.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(str(fav_dir / "favorite.db")) as con:
            con.execute(
                "CREATE TABLE fav_db_item ("
                "local_id INTEGER PRIMARY KEY, type INTEGER, update_time INTEGER, xml TEXT, fromusr TEXT)"
            )
            con.execute(
                "INSERT INTO fav_db_item VALUES (?, ?, ?, ?, ?)",
                (
                    1,
                    1,
                    1761500000,
                    "<favitem><desc>Architecture checklist note</desc></favitem>",
                    SYNTH_CHAT,
                ),
            )
            con.commit()

        contact_db = self.decrypted_dir / "contact" / "contact.db"
        with sqlite3.connect(str(contact_db)) as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS chat_room_info_detail ("
                "username_ TEXT PRIMARY KEY, announcement_ TEXT, "
                "announcement_editor_ TEXT, announcement_publish_time_ INTEGER)"
            )
            con.execute(
                "INSERT OR REPLACE INTO chat_room_info_detail VALUES (?, ?, ?, ?)",
                ("allowed@chatroom", "Welcome to allowed room", "admin", 1761500100),
            )
            con.execute(
                "INSERT OR REPLACE INTO chat_room_info_detail VALUES (?, ?, ?, ?)",
                ("blocked@chatroom", "Secret blocked room notice", "admin", 1761500200),
            )
            con.commit()

        resps = self._run_mcp_session(
            [
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": "search_messages",
                        "arguments": {
                            "query": "hello",
                            "chat_id": SYNTH_CHAT,
                            "start": "2020-01-01T00:00:00+08:00",
                            "limit": 5,
                        },
                    },
                }),
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "search_messages",
                        "arguments": {
                            "query": "hello",
                            "chat_id": BLOCKED_CHAT,
                        },
                    },
                }),
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "list_favorites", "arguments": {"query": "checklist"}},
                }),
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {"name": "list_group_announcements", "arguments": {}},
                }),
                json.dumps({
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {"name": "list_sns_notifications", "arguments": {"limit": 5}},
                }),
            ],
            extra_args=["--allow-chat", SYNTH_CHAT, "--allow-chat", "allowed@chatroom"],
        )
        by_id = {r["id"]: r for r in resps}

        tools_by_name = {t["name"]: t for t in by_id[1]["result"]["tools"]}
        content_tools = (
            "list_conversations",
            "read_messages",
            "search_sns",
            "list_contacts",
            "search_messages",
            "list_favorites",
            "list_group_announcements",
            "list_sns_notifications",
        )
        for name in content_tools:
            self.assertIn(name, tools_by_name)
            self.assertIn("untrusted external data", tools_by_name[name]["description"].lower())

        scoped_data = json.loads(by_id[2]["result"]["content"][0]["text"])
        self.assertFalse(by_id[2]["result"]["isError"])
        self.assertEqual(scoped_data["scanned_chats"], 1)
        self.assertEqual(scoped_data["eligible_chats"], 1)

        self.assertTrue(by_id[3]["result"]["isError"])

        fav_data = json.loads(by_id[4]["result"]["content"][0]["text"])
        self.assertTrue(fav_data["available"])
        self.assertEqual(fav_data["count"], 1)
        self.assertIn("checklist", fav_data["items"][0]["desc"].lower())

        ann_data = json.loads(by_id[5]["result"]["content"][0]["text"])
        self.assertTrue(ann_data["available"])
        self.assertEqual([it["chat_id"] for it in ann_data["items"]], ["allowed@chatroom"])

        sns_notif_data = json.loads(by_id[6]["result"]["content"][0]["text"])
        self.assertIn("available", sns_notif_data)


if __name__ == "__main__":
    unittest.main()
