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

    def _run_uid(self, uid, times):
        task = self.sc._task()
        for _ in range(times):
            with self.sc._conn() as conn:
                plan = dict(conn.execute(
                    "SELECT * FROM eh_plan WHERE task_id=? AND uid=?",
                    (task["id"], uid)).fetchone())
            if plan["done"]:
                break
            self.sc._execute(task, plan)

    def _install_fail_for(self, fail_uid):
        normal = self.sc._read_one

        def fake_read(open_id, uid):
            if uid == fail_uid:
                raise RuntimeError("连接超时")
            return normal(open_id, uid)
        self.sc._read_one = fake_read

    def test_report_carries_operator_scope_duration_and_params(self):
        self.sc.save_settings({"mode": "all", "refreshCount": 1})
        r = self.sc.start({"mode": "all"}, operator="涛", trigger="manual")
        self.assertTrue(r["ok"])
        self.sc._stop.set()
        time.sleep(0.1)
        for uid in ["010401", "010402", "010403"]:
            self._run_uid(uid, 1)
        reports = self.sc.status()["reports"]
        self.assertEqual(len(reports), 1)
        rep = self.sc.report(reports[0]["id"])["report"]
        self.assertEqual(rep["operator"], "涛")
        self.assertEqual(rep["trigger"], "manual")
        self.assertEqual(rep["triggerName"], "手动触发")
        self.assertIn("全库", rep["scope"]["text"])
        self.assertGreaterEqual(rep["durationSec"], 0)
        self.assertTrue(rep["durationText"])
        self.assertEqual(rep["params"]["refreshCount"], 1)
        self.assertEqual(rep["statusName"], "已完成")

    def test_progress_groups_completed_failed_waiting(self):
        self.sc.save_settings({"mode": "all", "refreshCount": 2,
                               "singleFailLimit": 2})
        self.sc.start({"mode": "all"})
        self.sc._stop.set()
        time.sleep(0.1)
        self._install_fail_for("010402")
        self._run_uid("010401", 2)   # 刷满 -> completed
        self._run_uid("010402", 2)   # 连续失败到上限 -> failed
        # 010403 一次未跑 -> waiting
        prog = self.sc.progress()
        self.assertEqual(prog["counts"]["completed"], 1)
        self.assertEqual(prog["counts"]["failed"], 1)
        self.assertEqual(prog["counts"]["waiting"], 1)
        self.assertEqual(prog["counts"]["retrying"], 0)
        by_uid = {x["uid"]: x for x in prog["items"]}
        self.assertEqual(by_uid["010401"]["state"], "completed")
        self.assertEqual(by_uid["010402"]["state"], "failed")
        self.assertTrue(by_uid["010402"]["lastError"])
        self.assertEqual(by_uid["010403"]["state"], "waiting")
        only_failed = self.sc.progress(status_filter="failed")
        self.assertEqual([x["uid"] for x in only_failed["items"]], ["010402"])

    def test_progress_retrying_before_fail_limit(self):
        self.sc.save_settings({"mode": "all", "refreshCount": 2,
                               "singleFailLimit": 5})
        self.sc.start({"mode": "all"})
        self.sc._stop.set()
        time.sleep(0.1)
        self._install_fail_for("010402")
        self._run_uid("010402", 1)
        prog = self.sc.progress(status_filter="retrying")
        self.assertEqual(len(prog["items"]), 1)
        self.assertEqual(prog["items"][0]["state"], "retrying")
        self.assertEqual(prog["items"][0]["failStreak"], 1)

    def test_report_pdf_renders_chinese(self):
        self.sc.save_settings({"mode": "all", "refreshCount": 1})
        self.sc.start({"mode": "all"}, operator="涛")
        self.sc._stop.set()
        time.sleep(0.1)
        for uid in ["010401", "010402", "010403"]:
            self._run_uid(uid, 1)
        rid = self.sc.status()["reports"][0]["id"]
        pdf = self.sc.report_pdf(rid)
        self.assertIsNotNone(pdf)
        self.assertTrue(pdf.startswith(b"%PDF-"))
        self.assertGreater(len(pdf), 2000)
        self.assertIsNone(self.sc.report_pdf("not-exist"))


class TestEnrichLegacyReport(unittest.TestCase):
    def test_legacy_report_missing_base_info_is_filled(self):
        rep = {
            "mode": "area",
            "status": "completed",
            "startedAt": 1000.0,
            "endedAt": 1000.0 + 3661,
            "settings": {
                "area": {"1座": [4, 5, 6, 7, 8]},
                "refreshCount": 3,
                "totalThreshold": 5,
                "singleThreshold": 1,
            },
            "summary": {"total": 64},
        }
        out = eh.enrich_report(rep)
        self.assertEqual(out["scope"]["text"], "1座 4-8层（命中 64 块表）")
        self.assertEqual(out["durationText"], "1 小时 1 分")
        self.assertEqual(out["trigger"], "manual")
        self.assertEqual(out["triggerName"], "手动触发")
        self.assertEqual(out["statusName"], "已完成")
        self.assertEqual(out["params"]["refreshCount"], 3)
        self.assertEqual(out["params"]["totalThreshold"], 5)
        self.assertEqual(out["operator"], "")

    def test_existing_new_fields_are_not_overwritten(self):
        rep = {
            "mode": "all",
            "status": "stopped",
            "scope": {"text": "全库所有电表（共 9 块）"},
            "durationText": "2 分钟",
            "triggerName": "定时触发",
            "statusName": "已停止",
            "params": {"refreshCount": 2},
            "operator": "涛",
        }
        out = eh.enrich_report(rep)
        self.assertEqual(out["scope"]["text"], "全库所有电表（共 9 块）")
        self.assertEqual(out["durationText"], "2 分钟")
        self.assertEqual(out["triggerName"], "定时触发")
        self.assertEqual(out["operator"], "涛")


if __name__ == "__main__":
    unittest.main()
