#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""房号识别规则单测：python3 -m unittest -v test_meter_room"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from meter_room import (  # noqa: E402
    MASTER_ROW_COUNT, format_uid_room, is_legacy_auto_room, iter_master_rows,
    normalize_room, room_fields,
)


class MeterRoomRuleTests(unittest.TestCase):
    def test_format_uid_room(self):
        # 紧凑写法：楼层 4–9 不再补前导 0
        self.assertEqual(format_uid_room("010401"), "1座401")
        self.assertEqual(format_uid_room("010443"), "1座443")
        self.assertEqual(format_uid_room("010464"), "1座443A")
        self.assertEqual(format_uid_room("011064"), "1座1043A")
        self.assertEqual(format_uid_room("012348"), "1座2348")
        # 2 座 4–9 楼
        self.assertEqual(format_uid_room("020401"), "2座401")
        self.assertEqual(format_uid_room("020923"), "2座923")
        # 2 座 10–21 楼，尾号 25 -> 11A
        self.assertEqual(format_uid_room("021011"), "2座1011")
        self.assertEqual(format_uid_room("021025"), "2座1011A")
        self.assertEqual(format_uid_room("022125"), "2座2111A")
        # 规则外
        for uid in ("abc", "010301", "012501", "020424", "021064",
                    "021026", "022126", "031064"):
            self.assertEqual(format_uid_room(uid), "", uid)

    def test_normalize_manual_first(self):
        self.assertEqual(normalize_room("011064", "1座2334上"),
                         ("1座2334上", "manual", "1座1043A"))
        self.assertEqual(normalize_room("011064", ""),
                         ("1座1043A", "auto", "1座1043A"))
        self.assertEqual(normalize_room("abc", "手工房号"),
                         ("手工房号", "manual", ""))

    def test_uid_written_as_room_is_ignored(self):
        self.assertEqual(normalize_room("011064", "011064"),
                         ("1座1043A", "auto", "1座1043A"))

    def test_room_fields_include_manual(self):
        auto = room_fields("011064", "")
        self.assertEqual(auto["room"], "1座1043A")
        self.assertEqual(auto["roomAuto"], "1座1043A")
        self.assertEqual(auto["roomManual"], "")
        self.assertEqual(auto["roomSource"], "auto")
        manual = room_fields("011064", "1座2334上")
        self.assertEqual(manual["room"], "1座2334上")
        self.assertEqual(manual["roomManual"], "1座2334上")
        self.assertEqual(manual["roomSource"], "manual")

    def test_legacy_auto_room_detection(self):
        # 旧规则：后四位原样拼，所以会多一个前导 0；这类值要迁回空值按新规则显示。
        self.assertTrue(is_legacy_auto_room("010411", "1座0411"))
        self.assertTrue(is_legacy_auto_room("020502", "2座0502"))
        self.assertTrue(is_legacy_auto_room("021025", "2座1025"))
        # 已经是新规则、用户手填、或规则外，都不算旧自动值。
        self.assertFalse(is_legacy_auto_room("010411", "1座411"))
        self.assertFalse(is_legacy_auto_room("010411", "1座411手改"))
        self.assertFalse(is_legacy_auto_room("010464", "1座1043A"))  # 新旧相同
        self.assertFalse(is_legacy_auto_room("010411", ""))

    def test_master_rows_count_and_uniqueness(self):
        rows = list(iter_master_rows())
        self.assertEqual(len(rows), MASTER_ROW_COUNT)
        self.assertEqual(len({r["uid"] for r in rows}), MASTER_ROW_COUNT)
        self.assertEqual(sum(1 for r in rows if r["tower"] == "1座"), 1216)
        self.assertEqual(sum(1 for r in rows if r["tower"] == "2座"), 438)
        self.assertEqual(sum(1 for r in rows if r["note"] == "64=43A"), 19)
        self.assertFalse(any(r["tower"] == "1座" and r["floor"] in (8, 18) for r in rows))
        self.assertEqual(sum(1 for r in rows if r["note"] == "25=11A"), 12)
        self.assertEqual(next(r for r in rows if r["uid"] == "012348")["room"],
                         "1座2348")


if __name__ == "__main__":
    unittest.main()
