#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""麻将查询单测：最近战绩、今日汇总、查房、排行榜、管理员概览。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

import mahjong_query as mq
import mahjong_fortunes as mf
from robot_commands import RobotCommandStore
from test_mahjong_watch import match_record


class MahjongQueryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "matches.jsonl"
        import time
        rec = match_record(code="819036")
        rec["data"]["startedAt"] = int(time.time())
        rec["data"]["endedAt"] = int(time.time())
        self.path.write_text("\n".join(json.dumps(rec, ensure_ascii=False) for _ in range(2)) + "\n",
                             encoding="utf-8")
        self.q = mq.MahjongQuery(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_latest_and_room(self):
        d = self.q.answer("战绩")
        self.assertIn("房号 819036", d["reply"])
        d = self.q.answer("查房 819036")
        self.assertIn("查房 819036", d["reply"])
        self.assertIn("阿强", d["reply"])

    def test_mention_without_space_or_with_zero_width(self):
        for text in ("@机器人今日战绩", "@机器人\u200b今日战绩", "@机器人\u2005今日战绩",
                     "@机器人：今日战绩"):
            d = self.q.answer(text)
            self.assertEqual(d.get("command"), "group.today_summary", text)
            self.assertIn("玩家收支汇总", d.get("reply") or "")

    def test_open_room_replies_game_link_and_mention(self):
        d = self.q.answer("@机器人 开房", group_id="123@chatroom",
                          sender_id="wxid_test", sender_name="涛")
        self.assertEqual(d.get("command"), "group.open_room")
        self.assertIn("http://114.132.200.210:8878/", d.get("reply") or "")
        self.assertTrue((d.get("reply") or "").startswith("@涛 "))
        self.assertEqual(d.get("mentionWxid"), "wxid_test")

    def test_today_and_rank(self):
        d = self.q.answer("今日战绩")
        self.assertIn("今日战绩", d["reply"])
        self.assertIn("玩家收支汇总", d["reply"])
        self.assertIn("🤠赌神→ 阿强 +68", d["reply"])
        self.assertNotIn("第一场：", d["reply"])
        self.assertNotIn("房号 819036", d["reply"])
        self.assertNotIn("【观察器】", d["reply"])
        d = self.q.answer("今日排行榜")
        self.assertIn("最高分", d["reply"])
        self.assertIn("最高番", d["reply"])

    def test_yesterday_summary_uses_only_yesterday_records(self):
        d = self.q.answer("昨日战绩")
        self.assertEqual(d.get("command"), "group.yesterday_summary")
        self.assertIn("【昨日战绩", d.get("reply") or "")
        self.assertIn("昨天还没有对局记录", d.get("reply") or "")

        old = json.loads(self.path.read_text(encoding="utf-8").splitlines()[0])
        yesterday = int(time.time() - 86400)
        old["data"]["startedAt"] = yesterday
        old["data"]["endedAt"] = yesterday + 1800
        old["data"]["names"] = ["昨一", "昨二", "昨三", "昨四"]
        if old["data"].get("history"):
            old["data"]["history"][-1]["scores"] = [10, -2, -3, -5]
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(old, ensure_ascii=False) + "\n")

        q = mq.MahjongQuery(Path(self.tmp.name))
        d = q.answer("@机器人 昨日战绩")
        reply = d.get("reply") or ""
        self.assertEqual(d.get("command"), "group.yesterday_summary")
        self.assertIn(time.strftime("%m-%d", time.localtime(yesterday)), reply)
        self.assertIn("场次 1 场", reply)
        self.assertIn("昨一 +10", reply)
        self.assertNotIn("阿强", reply)
        self.assertIn("玩家收支汇总", reply)

    def test_rounds_by_room_and_single_round(self):
        d = self.q.answer("查局 819036")
        self.assertIn("逐局战况", d["reply"])
        self.assertIn("第1局", d["reply"])
        self.assertIn("阿强", d["reply"])
        self.assertIn("+60", d["reply"])

        d = self.q.answer("查第8局 819036")
        self.assertIn("第8局", d["reply"])
        self.assertIn("清一色", d["reply"])
        self.assertIn("4番", d["reply"])
        self.assertNotIn("第1局", d["reply"])

        d = self.q.answer("查局 819036 5")
        self.assertIn("第5局", d["reply"])
        self.assertNotIn("第8局", d["reply"])

        d = self.q.answer("逐局 819036")
        self.assertIn("逐局战况", d["reply"])

    def test_rounds_need_room_code(self):
        d = self.q.answer("查局")
        self.assertIn("要带房号", d["reply"])

    def test_room_missing(self):
        d = self.q.answer("查房 999999")
        self.assertIn("没找到", d["reply"])

    def test_admin_overview(self):
        d = self.q.answer("麻将", admin=True)
        self.assertIn("今日麻将", d["reply"])
        self.assertIn("第一场：", d["reply"])
        self.assertIn("【房号：819036】", d["reply"])
        self.assertIn("【进度：8/8】【状态：已结束】", d["reply"])
        self.assertIn("☺️ 阿强  +68分 ，【胡 8 局，共 4 番】", d["reply"])
        self.assertIn("🀄️当场最高番型：阿强 👉 清一色，💰+60分", d["reply"])
        self.assertIn("✅1.阿强 +68，参与 1 场，胡 8 局，共 4 番", d["reply"])
        self.assertIn("总结：🤠赌神→ 阿强 +68  ：🤦书记→", d["reply"])
        self.assertNotIn("赌神为赢最多的", d["reply"])
        self.assertNotIn("｜", d["reply"])
        # 账本里同一场会有多次追加快照，今日统计不能重复计算。
        self.assertEqual(len(self.q._today_records()), 1)

    def test_group_today_summary_open_to_all(self):
        d = self.q.answer("今日汇总")
        self.assertIn("今日麻将", d["reply"])
        self.assertIn("☺️ 阿强  +68分 ，【胡 8 局，共 4 番】", d["reply"])
        self.assertNotIn("【观察器】", d["reply"])
        self.assertNotIn("赌神为赢最多的", d["reply"])


    def test_group_alias_from_backend(self):
        with tempfile.TemporaryDirectory() as home:
            res = RobotCommandStore(home).save({"commands": {
                "group.today_overview": {"aliases": ["今日统计"], "enabled": True},
                "group.room": {"aliases": ["看房"], "enabled": True},
            }})
            self.assertTrue(res["ok"])
            q = mq.MahjongQuery(Path(self.tmp.name), command_home=home)
            self.assertIn("今日麻将", q.answer("今日统计")["reply"])
            self.assertIn("查房 819036", q.answer("看房 819036")["reply"])
            self.assertTrue(q.answer("今日汇总")["ignored"])
    def test_fortune_library_has_60_unique_positive_signs(self):
        self.assertGreaterEqual(len(mf.FORTUNES), 60)
        titles = [item[0] for item in mf.FORTUNES]
        poems = [item[1] for item in mf.FORTUNES]
        meanings = [item[2] for item in mf.FORTUNES]
        self.assertEqual(len(titles), len(set(titles)))
        self.assertEqual(len(poems), len(set(poems)))
        self.assertEqual(len(meanings), len(set(meanings)))
        forbidden = ("输钱", "亏钱", "破财", "必输", "大败", "点炮", "放炮")
        for title, poem, meaning in mf.FORTUNES:
            text = f"{title}{poem}{meaning}"
            for word in forbidden:
                self.assertNotIn(word, text)

    def test_draw_fortune_command(self):
        for text in ("抽签", "求签", "抽个签", "@机器人 抽签", "@机器人：抽签"):
            d = self.q.answer(text)
            self.assertEqual(d.get("command"), "group.fortune", text)
            self.assertTrue(d.get("ok"))
            reply = d.get("reply") or ""
            self.assertIn("你抽到了第", reply)
            self.assertIn("签文：", reply)
            self.assertIn("解签：", reply)
            self.assertNotIn("祝各位牌友", reply)
            self.assertGreaterEqual(d.get("fortuneIndex"), 1)
            self.assertLessEqual(d.get("fortuneIndex"), len(mf.FORTUNES))

    def test_fortune_only_responds_in_configured_mahjong_group(self):
        self.q.watcher = type("FakeMahjong", (), {"config": {"groupId": "mj@chatroom"}})()
        self.assertTrue(self.q.answer("抽签", group_id="other@chatroom")["ignored"])
        d = self.q.answer("抽签", group_id="mj@chatroom")
        self.assertEqual(d.get("command"), "group.fortune")
        self.assertIn("你抽到了第", d.get("reply") or "")

    def test_fortune_reply_mentions_only_requester(self):
        d = self.q.answer("抽签", group_id="mj@chatroom",
                          sender_id="wxid_tao", sender_name="梁涛")
        reply = d.get("reply") or ""
        self.assertTrue(reply.startswith("@梁涛 你抽到了第"))
        self.assertNotIn("祝各位牌友", reply)
        self.assertEqual(d.get("mentionWxid"), "wxid_tao")
        self.assertEqual(d.get("mentionName"), "梁涛")

    def test_fortune_strips_legacy_group_sender_prefix(self):
        d = self.q.answer("wxid_tao:\n@机器人 抽签", group_id="mj@chatroom",
                          sender_name="梁涛")
        self.assertEqual(d.get("command"), "group.fortune")
        self.assertTrue((d.get("reply") or "").startswith("@梁涛 你抽到了第"))
        self.assertEqual(d.get("mentionWxid"), "wxid_tao")

    def test_fortune_without_sender_name_uses_direct_opening(self):
        d = self.q.answer("抽签")
        self.assertTrue((d.get("reply") or "").startswith("你抽到了第"))
        self.assertEqual(d.get("mentionName"), "")

    def test_every_group_command_mentions_only_requester(self):
        for command in ("昨日战绩", "今日战绩", "查房 819036"):
            with self.subTest(command=command):
                d = self.q.answer(
                    command,
                    group_id="34819733396@chatroom",
                    sender_id="wxid_tao",
                    sender_name="梁涛",
                )
                reply = d.get("reply") or ""
                self.assertTrue(reply.startswith("@梁涛 "), reply)
                self.assertEqual(d.get("mentionWxid"), "wxid_tao")
                self.assertEqual(d.get("mentionName"), "梁涛")

    def test_ignored_group_message_is_not_mention_wrapped(self):
        d = self.q.answer(
            "今天吃什么",
            group_id="34819733396@chatroom",
            sender_id="wxid_tao",
            sender_name="梁涛",
        )
        self.assertTrue(d.get("ignored"))
        self.assertFalse((d.get("reply") or "").startswith("@梁涛"))

    def test_fortune_alias_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as home:
            RobotCommandStore(home).save({"commands": {
                "group.fortune": {"enabled": False},
            }})
            q = mq.MahjongQuery(Path(self.tmp.name), command_home=home)
            self.assertTrue(q.answer("抽签")["ignored"])

    def test_ignores_unrelated(self):
        self.assertTrue(self.q.answer("今天吃什么")["ignored"])


if __name__ == "__main__":
    unittest.main()
