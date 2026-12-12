#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""麻将战绩观察器单测：最后一局即时总结、双模式、去重、群配置。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import mahjong_watch as mw  # noqa: E402


class FakeQueue:
    def __init__(self):
        self.items = []

    def enqueue(self, module, event_type, title, body, **kwargs):
        self.items.append({"module": module, "type": event_type, "title": title,
                           "body": body, **kwargs})
        return len(self.items)


def match_record(round_no=8, total=8, code="819036", drawn=False):
    hist = []
    for i in range(1, round_no + 1):
        hist.append({
            "roundIndex": i, "drawnGame": drawn and i == round_no,
            "winner": 0 if i == round_no and not drawn else 3,
            "winnerName": "阿强",
            "fanName": "清一色" if i == round_no and not drawn else "屁胡",
            "mult": 4 if i == round_no and not drawn else 1,
            "delta": [60, -20, -20, -20],
            "scores": [60 + i, -20 - i, -20 - i, -20 - i],
            "payments": [{"seat": 1, "name": "老李", "amount": 20},
                         {"seat": 2, "name": "小美", "amount": 20},
                         {"seat": 3, "name": "阿明", "amount": 20}],
        })
    return {
        "code": code, "t0": 1000000, "t1": 1000000,
        "updated": 1000000, "ended": False, "rounds": round_no,
        "data": {
            "code": code, "names": ["阿强", "老李", "小美", "阿明"],
            "bots": [False, False, False, False],
            "scores": hist[-1]["scores"], "rounds": round_no,
            "roundsTotal": total, "mode": "倒1 · 红中 · 自由加增",
            "startedAt": 1000000, "endedAt": 0, "ended": False,
            "stats": {"wins": [round_no, 0, 0, 0], "fan": [4, 0, 0, 0]},
            "history": hist,
        },
    }


class TestMahjongWatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.path = self.dir / "matches.jsonl"
        self.path.touch()
        self.queue = FakeQueue()
        self.watcher = mw.MahjongWatcher(
            self.dir, self.queue, self.dir / "mahjong.json",
            self.dir / "mahjong_state.json", poll_sec=1)
        self.watcher.update_config({"enabled": True, "roundEnabled": True,
                                    "matchEnabled": True,
                                    "groupId": "123@chatroom"})

    def tearDown(self):
        self.tmp.cleanup()

    def append(self, obj):
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(obj, ensure_ascii=False) + "\n")

    def test_last_round_immediately_sends_summary_without_next_click(self):
        self.append(match_record(round_no=7))
        self.watcher.start()
        self.watcher.stop()
        self.watcher.offset = self.path.stat().st_size
        self.append(match_record(round_no=8))
        self.watcher._scan()
        self.assertEqual(len(self.queue.items), 2)
        kinds = [x["type"] for x in self.queue.items]
        self.assertEqual(kinds, ["round", "match"])
        self.assertIn("第 8/8 局", self.queue.items[0]["title"])
        self.assertIn("「开局时间：", self.queue.items[1]["title"])
        self.assertTrue(self.queue.items[1]["body"].startswith("\n☺️"))
        self.assertIn("☺️ <阿强  +68分> ，【胡 8 局，共 4 番】", self.queue.items[1]["body"])
        self.assertIn("🀄️当场最高番型：玩家<阿强>", self.queue.items[1]["body"])
        self.assertNotIn("【房号：819036】", self.queue.items[1]["body"])
        self.assertTrue(all(x["target_group"] == "123@chatroom" for x in self.queue.items))

    def test_match_only_mode(self):
        self.watcher.update_config({"roundEnabled": False, "matchEnabled": True})
        self.watcher.start()
        self.watcher.stop()
        self.watcher.offset = self.path.stat().st_size
        self.append(match_record(round_no=8))
        self.watcher._scan()
        self.assertEqual([x["type"] for x in self.queue.items], ["match"])

    def test_no_group_does_not_enqueue(self):
        self.watcher.update_config({"groupId": ""})
        self.watcher.start()
        self.watcher.stop()
        self.watcher.offset = self.path.stat().st_size
        self.append(match_record(round_no=8))
        self.watcher._scan()
        self.assertEqual(self.queue.items, [])
        self.assertEqual(self.watcher.feed[-1]["reason"], "group_not_configured")

    def test_custom_round_and_match_templates(self):
        self.watcher.update_config({
            "groupId": "123@chatroom",
            "roundTemplate": {"title": "第{round}局/{total}", "body": "{lead}\n{roundScores}"},
            "matchTemplate": {"title": "{code}结束", "body": "{ranking}\n{duration}"},
        })
        rec = match_record(8, 8, "819036")
        rec["data"]["endedAt"] = rec["data"]["startedAt"] + 17 * 60
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        self.watcher._scan()
        titles = [x["title"] for x in self.queue.items]
        self.assertIn("第8局/8", titles)
        self.assertIn("819036结束", titles)
        match = [x for x in self.queue.items if x["type"] == "match"][0]
        self.assertIn("用时约", match["body"])

    def test_duplicate_line_not_repeated(self):
        self.watcher.start()
        self.watcher.stop()
        self.watcher.offset = self.path.stat().st_size
        rec = match_record(round_no=8)
        self.append(rec)
        self.append(rec)
        self.watcher._scan()
        self.assertEqual(len(self.queue.items), 2)

    def test_duration_uses_millisecond_timestamps(self):
        self.watcher.update_config({
            "matchTemplate": {"title": "本场结束", "body": "{matchBlock}\n{duration}"},
        })
        self.watcher.start()
        self.watcher.stop()
        self.watcher.offset = self.path.stat().st_size
        rec = match_record(round_no=8)
        rec["data"]["startedAt"] = 1796060986593
        rec["data"]["endedAt"] = 1796062006448
        rec["updated"] = 1796062006448
        self.append(rec)
        self.watcher._scan()
        self.assertIn("用时约 17 分钟", self.queue.items[-1]["body"])

    def test_partial_line_waits_for_newline(self):
        self.watcher.start()
        self.watcher.stop()
        self.watcher.offset = self.path.stat().st_size
        line = json.dumps(match_record(round_no=8), ensure_ascii=False)
        with self.path.open("ab") as fh:
            fh.write(line[:100].encode())
        self.watcher._scan()
        self.assertEqual(self.queue.items, [])
        self.assertEqual(self.watcher.offset, self.path.stat().st_size - 100)
        with self.path.open("ab") as fh:
            fh.write(line[100:].encode() + b"\n")
        self.watcher._scan()
        self.assertEqual(len(self.queue.items), 2)


if __name__ == "__main__":
    unittest.main()
