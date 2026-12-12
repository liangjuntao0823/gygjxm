#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""麻将查询单测：最近战绩、今日汇总、查房、排行榜、管理员概览。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import mahjong_query as mq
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
    def test_ignores_unrelated(self):
        self.assertTrue(self.q.answer("今天吃什么")["ignored"])


if __name__ == "__main__":
    unittest.main()
