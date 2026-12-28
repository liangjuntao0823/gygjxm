#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""电表总库与充值定向推送单测。"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from meter_library import MeterLibrary  # noqa: E402


class FakeStore:
    def __init__(self, tenants):
        self._tenants = tenants

    def load_tenants(self):
        return self._tenants


class FakeHubStore:
    def get_user(self, token):
        return {"username": {"nt_a": "阿康", "nt_b": "业主"}.get(token, "")}


class FakeHub:
    def __init__(self):
        self.store = FakeHubStore()
        self.calls = []

    def dispatch(self, user_token, module, event_type, title, body, **kwargs):
        self.calls.append({"user": user_token, "module": module,
                           "type": event_type, "title": title,
                           "body": body, "kwargs": kwargs})
        return {"ok": True, "sent": 1, "total": 1}


class MeterLibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = FakeStore({
            "t1": {"notify_user_token": "nt_a", "username": "康",
                   "meters": [{"uid": "012348"}]},
            "t2": {"notify_user_token": "nt_b", "username": "业主",
                   "meters": [{"uid": "012348"}]},
            # 同一用户重复登记同一块表，只推一次
            "t3": {"notify_user_token": "nt_a", "username": "康",
                   "meters": [{"uid": "012348"}, {"uid": "010401"}]},
        })
        self.hub = FakeHub()
        self.lib = MeterLibrary(os.path.join(self.tmp.name, "lib.db"),
                                self.store, self.hub)

    def test_master_seed(self):
        s = self.lib.master_summary()
        self.assertEqual(s["count"], 1654)
        self.assertEqual(s["towers"]["1座"], 1216)
        self.assertEqual(s["towers"]["2座"], 438)
        self.assertEqual(s["special"], 31)
        # 1座8、18楼不再入底表
        self.assertEqual(self.lib.search_master(q="010801")["total"], 0)
        self.assertEqual(self.lib.search_master(q="011801")["total"], 0)
        rows = self.lib.search_master(q="012348")
        self.assertEqual(rows["total"], 1)
        self.assertEqual(rows["rows"][0]["room"], "1座2348")

    def test_report_duplicate_and_push(self):
        r = self.lib.report({"uid": "012348", "amount": 100,
                             "orderNo": "KDE-TEST-1", "paidAt": "2026-12-10 19:40"},
                            push=False)
        self.assertTrue(r["ok"])
        self.assertFalse(r["duplicate"])
        self.assertEqual(r["room"], "1座2348")
        # 同一订单重复上报只入库一次，不再推
        r2 = self.lib.report({"uid": "012348", "amount": 100,
                              "orderNo": "KDE-TEST-1"})
        self.assertTrue(r2["duplicate"])
        # 两个不同用户登记了同一块表；同一用户跨租户只算一次
        res = self.lib._push_record(r["id"])
        self.assertEqual(res["total"], 2)
        self.assertEqual(res["sent"], 2)
        self.assertEqual({c["user"] for c in self.hub.calls}, {"nt_a", "nt_b"})
        self.assertIn("1座2348（012348）", self.hub.calls[0]["body"])
        self.assertIn("100 元", self.hub.calls[0]["body"])
        # 补发绕过成功去重，两个用户再各推一次
        res2 = self.lib.repush(r["id"])
        self.assertEqual(res2["sent"], 2)
        self.assertEqual(len(self.hub.calls), 4)
        pushes = self.lib.recharge_pushes(r["id"])
        self.assertEqual(len(pushes["pushes"]), 2)
        self.assertTrue(all(p["status"] == "success" for p in pushes["pushes"]))

    def test_invalid_uid_and_test_record_do_not_push(self):
        bad = self.lib.report({"uid": "010301", "amount": 100,
                               "orderNo": "KDE-BAD-1"})
        self.assertEqual(bad["parseStatus"], "bad_uid")
        self.assertFalse(bad["queued"])
        test = self.lib.report({"uid": "012348", "amount": 100,
                                "orderNo": "KDE-TEST-2", "test": True})
        self.assertFalse(test["queued"])
        self.assertEqual(self.hub.calls, [])

    def test_meter_recharges_can_skip_missing_master_for_app(self):
        reported = self.lib.report({"uid": "039999", "amount": 100,
                                    "orderNo": "KDE-NO-MASTER-1"}, push=False)
        self.assertTrue(reported["ok"])
        missing = self.lib.meter_recharges("039999")
        self.assertFalse(missing["ok"])
        self.assertEqual(missing["error"], "meter_not_found")

        result = self.lib.meter_recharges("039999", require_master=False)
        self.assertTrue(result["ok"])
        self.assertEqual(result["uid"], "039999")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["rows"][0]["orderNo"], "KDE-NO-MASTER-1")


class RechargePaidAtFallbackTests(unittest.TestCase):
    def test_missing_paid_at_uses_captured_at(self):
        import tempfile, time as _time
        import meter_library as mlib
        class S:
            def load_tenants(self): return {}
        with tempfile.TemporaryDirectory() as d:
            lib = mlib.MeterLibrary(d + "/lib.db", S(), None)
            res = lib.report({"uid": "012348", "amount": 100,
                              "orderNo": "T-PAID-1", "test": True,
                              "capturedAt": 1765393800})
            self.assertTrue(res["ok"])
            row = lib.list_recharges(q="T-PAID-1")["rows"][0]
            self.assertEqual(row["paidAt"], _time.strftime(
                "%Y-%m-%d %H:%M:%S", _time.localtime(1765393800)))


if __name__ == "__main__":
    unittest.main()


class FakePlatform:
    """模拟公众号平台：绑定列表 + 解绑。"""

    def __init__(self, items=None, fail_uids=None):
        self.items = items if items is not None else [
            {"uid": "012348", "bindId": "b-012348"},
            {"uid": "010401", "bindId": "b-010401"},
        ]
        self.fail_uids = set(fail_uids or [])
        self.fail_bind_uids = set()
        self.fail_index = False
        self.unbound = []

    def index_open_id(self, open_id):
        if self.fail_index:
            raise RuntimeError("公众号会话失败")
        return "wid-1"

    def fetch_binding_items(self, wechat_id):
        return [dict(x) for x in self.items]

    def bind_meter(self, wechat_id, uid):
        if uid in self.fail_bind_uids:
            raise RuntimeError("平台拒绝绑定")
        if any(str(x.get("uid")) == str(uid) for x in self.items):
            return "already"
        self.items.append({"uid": str(uid), "bindId": "b-" + str(uid)})
        return "created"

    def unbind_meter(self, wechat_id, bind_id, uid=""):
        if uid in self.fail_uids:
            raise RuntimeError("平台拒绝解绑")
        self.unbound.append((uid, bind_id))
        return "deleted"


class MasterManagementTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        class S:
            def load_tenants(self): return {}

        self.db = self.tmp.name + "/lib.db"
        self.platform = FakePlatform()
        self.lib = MeterLibrary(self.db, S(), None,
                                platform_factory=lambda _base: self.platform)

    def test_fixed_base_and_binding_add(self):
        self.assertEqual(self.lib.master_summary()["count"], 1654)
        add = self.lib.add_master(["012348", "010401", "bad", "012348"])
        self.assertEqual(add["bound"], 0)
        self.assertEqual(add["already"], 2)
        self.assertEqual(len(add["invalid"]), 1)
        self.assertEqual(add["notInBase"], [])
        # 只改绑定状态，不新增行
        self.assertEqual(self.lib.master_summary()["count"], 1654)
        self.assertEqual(self.lib.master_summary()["bound"], 2)
        self.assertEqual(self.lib.search_master(q="012348")["rows"][0]["bound"], 1)

    def test_delete_is_unbind_only_and_keeps_row(self):
        self.lib.add_master(["012348", "010401"])
        deleted = self.lib.delete_master(["012348", "010401"])
        self.assertEqual(deleted["removed"], 0)
        self.assertEqual(deleted["unbound"], 2)
        self.assertEqual(sorted(deleted["uids"]), ["010401", "012348"])
        self.assertEqual(sorted(uid for uid, _bid in self.platform.unbound),
                         ["010401", "012348"])
        # 底表不删、充值历史不丢
        self.assertEqual(self.lib.master_summary()["count"], 1654)
        self.assertEqual(self.lib.search_master(q="012348")["total"], 1)
        self.assertEqual(self.lib.search_master(q="012348")["rows"][0]["bound"], 0)
        self.lib.seed_master()
        self.assertEqual(self.lib.master_summary()["count"], 1654)

    def test_unbind_failure_keeps_bound_state(self):
        self.lib.add_master(["012348", "010401"])
        self.platform.fail_uids = {"012348"}
        res = self.lib.delete_master(["012348", "010401"])
        self.assertEqual(res["unbound"], 1)
        self.assertEqual([x["uid"] for x in res["failed"]], ["012348"])
        self.assertEqual(self.lib.search_master(q="012348")["rows"][0]["bound"], 1)
        self.assertEqual(self.lib.search_master(q="010401")["rows"][0]["bound"], 0)

    def test_add_outside_base_does_not_insert(self):
        res = self.lib.add_master(["010301", "012348"])
        self.assertIn("010301", res["notInBase"])
        self.assertEqual(self.lib.search_master(q="010301")["total"], 0)
        self.assertEqual(self.lib.master_summary()["count"], 1654)

    def test_unbound_filter_returns_all_unbound_not_one_floor(self):
        self.lib.add_master(["012348", "010401"])
        self.lib.delete_master(["012348"])
        res = self.lib.search_master(bind_filter="unbound", limit=500)
        self.assertEqual(res["total"], 1653)
        self.assertEqual(res["floorPages"], [])
        one = self.lib.search_master(q="012348", bind_filter="unbound")
        self.assertEqual(one["total"], 1)
        self.assertEqual(one["rows"][0]["uid"], "012348")
        self.assertEqual(one["rows"][0]["bound"], 0)
        bound = self.lib.search_master(bind_filter="bound", limit=500)
        self.assertEqual(bound["total"], 1)
        self.assertEqual(bound["rows"][0]["uid"], "010401")

    def test_master_config_updates_status_only(self):
        self.assertIn("electricmeter", self.lib.master_config()["masterLink"])
        self.assertFalse(self.lib.set_master_config({"masterLink": "ftp://x"})["ok"])
        ok = self.lib.set_master_config({"masterLink": "https://example.com/new?openId=ox"})
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["sync"]["count"], 2)
        self.assertEqual(ok["sync"]["total"], 1654)
        self.assertEqual(self.lib.master_config()["masterLink"],
                         "https://example.com/new?openId=ox")
        self.assertFalse(self.lib.master_config()["linkAuthoritative"])
        # 底表恒定 1654，链接同步不再重建总库
        self.assertEqual(self.lib.master_summary()["count"], 1654)
        self.assertEqual(self.lib.master_summary()["bound"], 2)
        self.lib.seed_master()
        self.assertEqual(self.lib.master_summary()["count"], 1654)

    def test_manual_sync_bindings(self):
        self.lib.set_master_config({"masterLink": "https://example.com/new?openId=ox"})
        self.platform.items.append({"uid": "010402", "bindId": "b-010402"})
        res = self.lib.sync_master_bindings()
        self.assertTrue(res["ok"])
        self.assertEqual(res["sync"]["count"], 3)
        self.assertEqual(self.lib.master_summary()["bound"], 3)

    def test_config_sync_failure_keeps_old_master_and_link(self):
        old_link = self.lib.master_config()["masterLink"]
        self.platform.fail_index = True
        res = self.lib.set_master_config(
            {"masterLink": "https://example.com/bad?openId=bad"})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "master_link_sync_failed")
        self.assertEqual(self.lib.master_config()["masterLink"], old_link)
        self.assertEqual(self.lib.master_summary()["count"], 1654)

    def test_floor_pagination(self):
        res = self.lib.search_master(page=1, limit=500)
        self.assertEqual(res["page"], 1)
        self.assertEqual(res["currentFloor"]["label"], "1座4楼")
        self.assertEqual(res["currentFloor"]["count"], 64)
        self.assertEqual(res["total"], 64)
        self.assertGreaterEqual(res["pageCount"], 30)
        last = self.lib.search_master(page=999, limit=500)
        self.assertEqual(last["page"], last["pageCount"])
        self.assertEqual(last["total"], last["currentFloor"]["count"])

class RechargeStatsFilterTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        class S:
            def load_tenants(self): return {}

        self.lib = MeterLibrary(self.tmp.name + "/lib.db", S(), None)
        for order, uid, amount, paid in [
            ("F-1", "012348", 100, "2026-12-09 09:00:00"),
            ("F-2", "012348", 200, "2026-12-10 18:00:00"),
            ("F-3", "010401", 300, "2026-12-10 08:00:00"),
            ("F-4", "010402", 400, "2025-12-01 10:00:00"),
        ]:
            self.lib.report({"uid": uid, "amount": amount, "orderNo": order,
                             "paidAt": paid}, push=False)

    def test_filter_daily_desc_and_total(self):
        r = self.lib.recharge_stats(start_date="2026-12-09", end_date="2026-12-10")
        self.assertTrue(r["ok"])
        self.assertTrue(r["filtered"])
        self.assertEqual([d["date"] for d in r["daily"]], ["2026-12-10", "2026-12-09"])
        self.assertEqual(r["total"], {"count": 3, "amount": 600.0})
        self.assertEqual(r["allTotal"], {"count": 4, "amount": 1000.0})

    def test_year_filter_and_available_years(self):
        r = self.lib.recharge_stats(year="2026")
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "year")
        self.assertEqual(r["filters"]["startDate"], "2026-01-01")
        self.assertEqual(r["filters"]["endDate"], "2026-12-31")
        self.assertEqual(r["total"], {"count": 3, "amount": 600.0})
        self.assertEqual([d["date"] for d in r["daily"]], ["2026-12-10", "2026-12-09"])
        self.assertEqual(r["years"], ["2026", "2025"])

        old_year = self.lib.recharge_stats(year="2025")
        self.assertEqual(old_year["total"], {"count": 1, "amount": 400.0})

        bad = self.lib.recharge_stats(year="202")
        self.assertFalse(bad["ok"])
        self.assertEqual(bad["error"], "bad_year")

    def test_default_stats_use_last_365_days(self):
        old_day = time.strftime(
            "%Y-%m-%d", time.localtime(time.time() - 400 * 86400))
        self.lib.report({"uid": "010403", "amount": 500, "orderNo": "OLD-400D",
                         "paidAt": old_day + " 10:00:00"}, push=False)
        r = self.lib.recharge_stats()
        self.assertTrue(r["ok"])
        self.assertEqual(r["mode"], "default")
        expected_start = time.strftime(
            "%Y-%m-%d", time.localtime(time.time() - 364 * 86400))
        self.assertEqual(r["filters"]["startDate"], expected_start)
        self.assertEqual(r["filters"]["endDate"], time.strftime("%Y-%m-%d"))
        self.assertNotIn(old_day, [d["date"] for d in r["daily"]])
        self.assertGreaterEqual(r["allTotal"]["count"], 5)
        self.assertLess(r["total"]["count"], r["allTotal"]["count"])

    def test_range_too_large(self):
        r = self.lib.recharge_stats(start_date="2025-01-01", end_date="2026-12-12")
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "date_range_too_large")

    def test_bad_and_reversed_range(self):
        self.assertEqual(self.lib.recharge_stats(start_date="2026-02-30",
                                                 end_date="2026-03-01")["error"],
                         "bad_date_range")
        self.assertEqual(self.lib.recharge_stats(start_date="2026-12-10",
                                                 end_date="2026-12-09")["error"],
                         "date_range_reversed")

    def test_detail_date_and_time_desc(self):
        rows = self.lib.list_recharges(date="2026-12-10")["rows"]
        self.assertEqual([x["orderNo"] for x in rows], ["F-2", "F-3"])
        self.assertEqual(self.lib.list_recharges(date="bad")["error"], "bad_date")
