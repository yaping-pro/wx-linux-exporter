#!/usr/bin/env python3
"""Unit & integration tests for bin/wechat_appmsg.py and map_message_type."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT / "bin") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "bin"))

import wechat_appmsg  # noqa: E402
import wechat_export_api  # noqa: E402


class TestWechatAppmsg(unittest.TestCase):
    def test_quote_reply_type_57(self):
        xml = (
            "<msg><appmsg>"
            "<title>好的，明天十点开会</title>"
            "<type>57</type>"
            "<refermsg>"
            "<type>1</type>"
            "<displayname>张三</displayname>"
            "<content>明天几点同步？</content>"
            "</refermsg>"
            "</appmsg></msg>"
        )
        kind, text, note = wechat_appmsg.parse_appmsg(xml)
        self.assertEqual(kind, "text")
        self.assertEqual(note, "引用回复")
        self.assertIn("> 引用 张三: 明天几点同步？", text)
        self.assertIn("好的，明天十点开会", text)

    def test_quote_reply_preserves_group_sender_prefix(self):
        xml = (
            "wxid_sender123:\n"
            "<msg><appmsg>"
            "<title>收到</title>"
            "<type>57</type>"
            "<refermsg><type>3</type><displayname>李四</displayname><content>raw</content></refermsg>"
            "</appmsg></msg>"
        )
        kind, text, note = wechat_export_api.map_message_type(49, xml)
        self.assertEqual(kind, "text")
        self.assertTrue(text.startswith("wxid_sender123:\n"))
        self.assertIn("> 引用 李四: [图片]", text)
        self.assertIn("收到", text)

    def test_merged_forward_type_19_escaped_recorditem(self):
        inner = (
            "<recordinfo><datalist>"
            "<dataitem datatype='1'><sourcename>Alice</sourcename>"
            "<sourcetime>2026-12-19 10:00</sourcetime><datadesc>需求已确认</datadesc></dataitem>"
            "<dataitem datatype='2'><sourcename>Bob</sourcename>"
            "<sourcetime>2026-12-19 10:01</sourcetime></dataitem>"
            "</datalist></recordinfo>"
        )
        escaped = inner.replace("<", "&lt;").replace(">", "&gt;")
        xml = f"<msg><appmsg><title>群聊的聊天记录</title><type>19</type><recorditem>{escaped}</recorditem></appmsg></msg>"
        kind, text, note = wechat_appmsg.parse_appmsg(xml)
        self.assertEqual(kind, "link")
        self.assertEqual(note, "合并转发")
        self.assertIn("[合并转发] 群聊的聊天记录", text)
        self.assertIn("- Alice (2026-12-19 10:00): 需求已确认", text)
        self.assertIn("- Bob (2026-12-19 10:01): [图片]", text)

    def test_file_type_6(self):
        xml = (
            "<msg><appmsg><title>report.pdf</title><type>6</type>"
            "<appattach><totallen>1048576</totallen><fileext>pdf</fileext></appattach>"
            "</appmsg></msg>"
        )
        kind, text, note = wechat_appmsg.parse_appmsg(xml)
        self.assertEqual(kind, "file")
        self.assertEqual(note, "文件")
        self.assertIn("[文件] report.pdf", text)
        self.assertIn("1.0 MB", text)

    def test_link_and_miniprogram(self):
        xml = (
            "<msg><appmsg><title>架构设计文档</title><des>详细说明</des>"
            "<type>5</type><url>https://example.com/doc</url>"
            "<sourcedisplayname>技术周刊</sourcedisplayname></appmsg></msg>"
        )
        kind, text, note = wechat_appmsg.parse_appmsg(xml)
        self.assertEqual(kind, "link")
        self.assertEqual(note, "链接")
        self.assertIn("[链接] 架构设计文档", text)
        self.assertIn("来源: 技术周刊", text)
        self.assertIn("https://example.com/doc", text)

        mp_xml = "<msg><appmsg><title>点餐助手</title><type>33</type></appmsg></msg>"
        kind2, text2, note2 = wechat_appmsg.parse_appmsg(mp_xml)
        self.assertEqual(kind2, "link")
        self.assertEqual(note2, "小程序")
        self.assertIn("[小程序] 点餐助手", text2)

    def test_transfer_type_2000(self):
        xml = (
            "<msg><appmsg><type>2000</type><title>微信转账</title>"
            "<wcpayinfo><feedesc>￥88.00</feedesc><pay_memo>午饭AA</pay_memo></wcpayinfo>"
            "</appmsg></msg>"
        )
        kind, text, note = wechat_appmsg.parse_appmsg(xml)
        self.assertEqual(kind, "other")
        self.assertEqual(note, "转账")
        self.assertIn("[转账] ￥88.00 午饭AA", text)

        structured = wechat_appmsg.parse_wcpay_structured(xml)
        self.assertIsNotNone(structured)
        self.assertEqual(structured["kind"], "transfer")
        self.assertEqual(structured["amount"], 88.0)
        self.assertEqual(structured["currency"], "CNY")
        self.assertEqual(structured["memo"], "午饭AA")

    def test_red_packet_structured_and_non_pay(self):
        xml = (
            "wxid_sender:\n<msg><appmsg><type>2001</type><title>微信红包</title>"
            "<wcpayinfo><sendertitle>恭喜发财</sendertitle></wcpayinfo>"
            "</appmsg></msg>"
        )
        structured = wechat_appmsg.parse_wcpay_structured(xml)
        self.assertIsNotNone(structured)
        self.assertEqual(structured["kind"], "red_packet")
        self.assertIsNone(structured["amount"])
        self.assertEqual(structured["memo"], "恭喜发财")
        self.assertIsNone(wechat_appmsg.parse_wcpay_structured("plain text"))

        hk_xml = (
            "<msg><appmsg><type>2000</type><title>转账</title>"
            "<wcpayinfo><feedesc>HK$1,234.50</feedesc><paysubtype>1</paysubtype>"
            "<transferid>tx_42</transferid></wcpayinfo></appmsg></msg>"
        )
        hk = wechat_appmsg.parse_wcpay_structured(hk_xml)
        self.assertEqual(hk["currency"], "HKD")
        self.assertEqual(hk["amount"], 1234.5)
        self.assertEqual(hk["paysubtype"], "1")
        self.assertEqual(hk["transfer_id"], "tx_42")

    def test_emoji_type_47(self):
        xml = 'wxid_u1:\n<msg><emoji md5="abc123" productid="p1" desc="大笑" /></msg>'
        kind, text, note = wechat_export_api.map_message_type(47, xml)
        self.assertEqual(kind, "other")
        self.assertEqual(text, "wxid_u1:\n[动画表情: 大笑]")
        self.assertEqual(note, "动画表情（大笑）")

        xml_no_desc = '<msg><emoji md5="abc123" /></msg>'
        kind2, text2, note2 = wechat_export_api.map_message_type(47, xml_no_desc)
        self.assertEqual(kind2, "other")
        self.assertEqual(text2, "")
        self.assertEqual(note2, "动画表情")

    def test_malformed_and_oversized_xml_do_not_crash(self):
        bad = "<!DOCTYPE foo [<!ENTITY xxe SYSTEM 'file:///etc/passwd'>]><msg><broken"
        kind, text, note = wechat_appmsg.parse_appmsg(bad)
        self.assertEqual(kind, "link")
        self.assertEqual(text, bad)

        huge = "<msg><appmsg><title>" + ("a" * (600 * 1024)) + "</title></appmsg></msg>"
        kind2, text2, _ = wechat_appmsg.parse_appmsg(huge)
        self.assertEqual(kind2, "link")
        self.assertEqual(text2, huge)


if __name__ == "__main__":
    unittest.main()
