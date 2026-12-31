#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机器人掉线/恢复看门狗：必须走系统通知订阅，不受旧 alertTouser 限制。"""

from __future__ import annotations

import os
import sys
import unittest
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from meter_api import _robot_offline_watch  # noqa: E402


class DummyHub:
    def __init__(self, info_seq):
        self.info_seq = list(info_seq)
        self.alerts = []

    def fallback_unclaimed_robot_events(self, ttl=180):
        return {"fallback": 0}

    def robot_info(self):
        return self.info_seq.pop(0) if self.info_seq else {
            "enabled": True, "online": True,
            "queue": {"tokenConfigured": True, "pullAgeSec": 1, "pending": 0},
        }

    def _admin_push(self):
        # 故意保留旧配置：offlineAlert 关闭、alertTouser 为空。
        # 新逻辑必须完全不看这两个旧字段。
        return {"wecom": {"offlineAlert": False, "alertTouser": ""}}

    def wecom_admin_alert(self, title, body, event="robot_offline"):
        self.alerts.append((title, event, body))
        return {"ok": True, "route": "subscription"}


def _robot_config():
    return SimpleNamespace(config_store=SimpleNamespace(data=lambda: {
        "offlineAfterSec": 60,
        "unclaimedFallbackSec": 20,
    }))


def _info(online, age):
    return {
        "enabled": True,
        "online": online,
        "queue": {"tokenConfigured": True, "pullAgeSec": age,
                  "pending": 2, "lastPullAt": "2026-12-10 13:00:00",
                  "offlineAfterSec": 60},
    }


class TestRobotOfflineWatch(unittest.TestCase):
    def test_offline_without_alert_touser_still_notifies(self):
        hub = DummyHub([_info(False, 600), _info(False, 600)])
        with mock.patch("meter_api.time.sleep", return_value=None):
            _robot_offline_watch(hub, _robot_config(), interval=1, max_cycles=2)
        self.assertEqual(len(hub.alerts), 1)
        self.assertEqual(hub.alerts[0][1], "robot_offline")

    def test_first_sample_after_60_second_threshold_alerts_immediately(self):
        hub = DummyHub([_info(False, 61)])
        with mock.patch("meter_api.time.sleep", return_value=None):
            _robot_offline_watch(hub, _robot_config(), interval=3, max_cycles=1)
        self.assertEqual(len(hub.alerts), 1)
        self.assertEqual(hub.alerts[0][1], "robot_offline")
        self.assertIn("阈值 60 秒", hub.alerts[0][2])
        self.assertIn("1 分 1 秒", hub.alerts[0][2])

    def test_offline_then_online_sends_recovery(self):
        hub = DummyHub([_info(False, 600), _info(False, 600), _info(True, 1)])
        with mock.patch("meter_api.time.sleep", return_value=None):
            _robot_offline_watch(hub, _robot_config(), interval=1, max_cycles=3)
        self.assertEqual([x[1] for x in hub.alerts], ["robot_offline", "robot_online"])


if __name__ == "__main__":
    unittest.main()
