#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""掉线看门狗节流/恢复重试/积压文案的隔离测试（不真 sleep、不真推送）。"""
import importlib.machinery
import sys
from pathlib import Path
from unittest.mock import MagicMock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

# 被测的掉线看门狗只依赖注入的 hub。作为 import 链最后一环，
# 把本地缺失的电表/后台/绑定等生产配套模块统一 mock，标准库与已装第三方包不受影响。
class _MockMissingFinder:
    def find_spec(self, fullname, path=None, target=None):
        return importlib.machinery.ModuleSpec(fullname, self)

    def create_module(self, spec):
        mod = MagicMock(name=spec.name)
        mod.__path__ = []  # 允许作为包
        return mod

    def exec_module(self, module):
        return None


sys.meta_path.append(_MockMissingFinder())

import meter_api as M  # noqa: E402


class FakeHub:
    def __init__(self, online_until=None, alert_results=None, queue=None):
        self.calls = []
        self.online_until = online_until  # 假时钟 >= 该值后恢复在线；None 表示一直离线
        self.alert_results = list(alert_results or [])
        self.queue = queue or {}
        self.clock = 0.0

    def fallback_unclaimed_robot_events(self, ttl=180):
        return {"ok": True}

    def robot_info(self):
        online = self.online_until is not None and self.clock >= self.online_until
        q = {
            "tokenConfigured": True,
            "pullAgeSec": 9999 if not online else 2,
            "lastPullAt": "2026-12-15 10:00:00",
            "pending": 5,
            "pendingOnly": 3,
            "claimed": 2,
            "oldestPendingAgeSec": 420,
            "oldestClaimedAgeSec": 300,
            "deadLettered": 1,
            "overflowDropped": 0,
        }
        q.update(self.queue)
        return {"enabled": True, "online": online, "queue": q}

    def wecom_admin_alert(self, title, body, event="robot_offline"):
        idx = len(self.calls)
        ok = self.alert_results[idx] if idx < len(self.alert_results) else True
        self.calls.append({"title": title, "body": body, "event": event,
                           "ok": ok, "clock": self.clock})
        return {"ok": ok, "route": "fake-admin" if ok else "",
                "error": "" if ok else "wecom_fail"}


def run_watch(hub, cycles, step=10):
    clock = [1000.0]
    hub.clock = clock[0]
    real_time, real_sleep = M.time.time, M.time.sleep
    try:
        M.time.time = lambda: clock[0]
        def fake_sleep(s):
            clock[0] += step
            hub.clock = clock[0]
        M.time.sleep = fake_sleep
        M._robot_offline_watch(hub, robot=object(), interval=step,
                               max_cycles=cycles)
    finally:
        M.time.time, M.time.sleep = real_time, real_sleep


def test_failed_alert_retries_in_120s_then_success_back_to_30min():
    # 首次失败，120s 重试成功；成功后进入 30 分钟长间隔。
    hub = FakeHub(online_until=None, alert_results=[False, True])
    run_watch(hub, cycles=20)  # 假时钟到 1200s

    offline_calls = [c for c in hub.calls if "掉线" in c["title"]]
    assert len(offline_calls) == 2, offline_calls
    # 首次立即发；失败后约 120s 重试，而不是等 1800s。
    assert offline_calls[0]["clock"] == 1010
    assert offline_calls[1]["clock"] - offline_calls[0]["clock"] == 120
    # 成功后 30 分钟内不再发，200s 窗口内没有第三次。
    assert all(c["ok"] for c in offline_calls[1:])
    body = offline_calls[0]["body"]
    assert "等待手机领取 3" in body and "已领取待确认 2" in body
    assert "等待领取：7 分钟" in body
    assert "死信/溢出留底：1 条" in body
    print("PASS test_failed_alert_retries_in_120s")


def test_recovery_failure_keeps_offline_and_retries():
    # 首次掉线告警成功；1100s 恢复；恢复通知先失败，120s 后成功。
    hub = FakeHub(online_until=1100, alert_results=[True, False, True])
    run_watch(hub, cycles=30)  # 到 1300s

    titles = [("恢复" in c["title"], c["ok"], c["clock"]) for c in hub.calls]
    assert len(hub.calls) == 3, titles
    assert "掉线" in hub.calls[0]["title"] and hub.calls[0]["ok"]
    rec1, rec2 = hub.calls[1], hub.calls[2]
    assert "恢复" in rec1["title"] and not rec1["ok"]
    assert "恢复" in rec2["title"] and rec2["ok"]
    assert rec2["clock"] - rec1["clock"] == 120
    # 恢复成功后不再重复发恢复通知。
    assert len([c for c in hub.calls if "恢复" in c["title"]]) == 2
    print("PASS test_recovery_failure_keeps_offline_and_retries")


def test_no_backlog_lines_when_empty():
    q = {"pendingOnly": 0, "claimed": 0}
    assert M._robot_backlog_lines(q) == []
    assert M._robot_fmt_age(0) == ""
    assert "小时" in M._robot_fmt_age(3900)
    print("PASS test_no_backlog_lines_when_empty")


if __name__ == "__main__":
    test_failed_alert_retries_in_120s_then_success_back_to_30min()
    test_recovery_failure_keeps_offline_and_retries()
    test_no_backlog_lines_when_empty()
    print("ALL OFFLINE WATCH TESTS PASSED")
