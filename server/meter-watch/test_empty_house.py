#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""空房检测任务引擎单元测试（不联网，不写生产库）。"""

import tempfile
import time
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
import empty_house as eh


class FakeLibrary:
    def __init__(self, rows):
        self.rows = rows

    def search_master(self, q="", tower="", floor="", limit=500, offset=0):
        return {"ok": True, "rows": self.rows[offset:offset + limit],
                "total": len(self.rows)}


class FakeStore:
    svc = {"platform_base": "http://127.0.0.1"}

    def load_tenants(self):
        return {}

    def load_state_doc(self):
        return {"tenants": {}}


class EmptyHouseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.lib = FakeLibrary([
            {"uid": "010401", "room": "1座401"},
            {"uid": "010402", "room": "1座402"},
            {"uid": "010403", "room": "1座403"},
        ])
        self.sc = eh.EmptyHouseScanner(self.tmp.name, FakeStore(), self.lib)
        self.addCleanup(self.sc.close)
        self.values = {
            "010401": [100.0, 108.0],
            "010402": [100.0, 100.4],
            "010403": [100.0, 100.8],
        }
        self.calls = {k: 0 for k in self.values}

        def fake_read(open_id, uid):
            i = self.calls[uid]
            self.calls[uid] = i + 1
            total = self.values[uid][min(i, len(self.values[uid]) - 1)]
            return {"shengyu": "50", "leiji": str(total),
                    "zhuangtai": "合闸", "shijian": "x"}
        self.sc._read_one = fake_read

    def test_settings_accept_out_of_old_range_values(self):
        s = self.sc.save_settings({
            "refreshCount": 99, "singleFailLimit": 999,
            "meterGapMinutes": 999, "fullGapMinutes": 0,
            "areaRefreshDays": 0.1,
        })["settings"]
        self.assertEqual(s["refreshCount"], 99)
        self.assertEqual(s["singleFailLimit"], 999)
        self.assertEqual(s["meterGapMinutes"], 999)
        self.assertEqual(s["fullGapMinutes"], 1)  # 只兜底大于 0，不设上限
        self.assertEqual(s["areaRefreshDays"], 0.1)

    def test_all_mode_two_rounds_report_and_notification(self):
        self.sc.save_settings({"mode": "all", "refreshCount": 2,
                               "totalThreshold": 5, "singleThreshold": 1})
        r = self.sc.start({"mode": "all"})
        self.assertTrue(r["ok"])
        self.sc._stop.set()
        time.sleep(0.2)
        uids = ["010401", "010402", "010403"]
        for _ in range(2):
            for uid in uids:
                task = self.sc._task()
                with self.sc._conn() as conn:
                    plan = dict(conn.execute(
                        "SELECT * FROM eh_plan WHERE task_id=? AND uid=?",
                        (task["id"], uid)).fetchone())
                self.sc._execute(task, plan)
        status = self.sc.status()
        self.assertEqual(status["task"]["status"], "completed")
        reports = status["reports"]
        self.assertEqual(len(reports), 1)
        self.assertEqual(reports[0]["summary"]["empty"], 2)
        self.assertEqual(reports[0]["summary"]["occupied"], 1)
        rep = self.sc.report(reports[0]["id"])["report"]
        by_uid = {row["uid"]: row for row in rep["rows"]}
        self.assertEqual(by_uid["010401"]["result"], "有人居住")
        self.assertEqual(by_uid["010402"]["result"], "疑似空房")
        # 最后检测结果持久化，报告被 30 天清理后仍可查
        last = self.sc.last_results_map()
        self.assertEqual(last["010401"]["result"], "有人居住")
        self.assertEqual(last["010402"]["result"], "疑似空房")
        with self.sc._conn() as conn:
            conn.execute("UPDATE eh_report SET created_at=0")
        self.sc._cleanup_reports()
        self.assertTrue(self.sc.status()["reports"] == [] or
                        all(r["createdAt"] > 0 for r in self.sc.status()["reports"]))
        self.assertEqual(self.sc.last_results_map()["010402"]["result"], "疑似空房")

    def test_worker_can_be_disabled_for_admin_process(self):
        sc = eh.EmptyHouseScanner(self.tmp.name, FakeStore(), self.lib,
                                  run_worker=False)
        self.addCleanup(sc.close)
        sc.start_worker()
        self.assertIsNone(sc._thread)

    def test_pause_resume_stop(self):
        self.sc.save_settings({"mode": "all", "refreshCount": 3})
        self.sc.start({"mode": "all"})
        self.sc._stop.set()
        time.sleep(0.2)
        self.assertTrue(self.sc.pause()["ok"])
        self.assertEqual(self.sc.status()["task"]["status"], "paused")
        self.assertTrue(self.sc.resume()["ok"])
        self.assertEqual(self.sc.status()["task"]["status"], "running")
        self.sc._stop.set()
        time.sleep(0.2)
        self.assertTrue(self.sc.stop()["ok"])
        self.assertEqual(self.sc.status()["task"]["status"], "stopped")
        self.assertEqual(len(self.sc.status()["reports"]), 1)


if __name__ == "__main__":
    unittest.main()
