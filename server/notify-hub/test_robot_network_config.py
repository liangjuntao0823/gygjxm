# -*- coding: utf-8 -*-
"""机器人云端弱网恢复配置与生产热修口径测试。"""

import json
import tempfile
import unittest
from pathlib import Path

from robot_telemetry import (
    DEFAULT_DEVICE_CONFIG,
    OFFLINE_AFTER_SEC_DEFAULT,
    RobotConfigStore,
    normalize_offline_after_sec,
)


class RobotNetworkConfigTest(unittest.TestCase):
    def test_production_defaults_are_second_based(self):
        self.assertEqual(DEFAULT_DEVICE_CONFIG["offlineAfterSec"], OFFLINE_AFTER_SEC_DEFAULT)
        self.assertEqual(OFFLINE_AFTER_SEC_DEFAULT, 60)
        self.assertEqual(normalize_offline_after_sec(10), 60)
        self.assertEqual(normalize_offline_after_sec(300), 300)
        self.assertEqual(normalize_offline_after_sec(99999), 3600)
        self.assertEqual(DEFAULT_DEVICE_CONFIG["unclaimedFallbackSec"], 20)
        net = DEFAULT_DEVICE_CONFIG["network"]
        self.assertEqual(net["timeoutSec"], 12)
        self.assertEqual(net["forceCancelSec"], 18)
        self.assertEqual(net["pullBackoffSec"], [1, 2, 5, 10])
        self.assertTrue(net["networkChangeKick"])

    def test_admin_update_accepts_network_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RobotConfigStore(Path(tmp) / "robot.json")
            res = store.admin_update({
                "unclaimedFallbackSec": 25,
                "network": {
                    "timeoutSec": 15,
                    "forceCancelSec": 22,
                    "pullBackoffSec": [2, 4, 8],
                    "networkChangeKick": False,
                },
            }, by="test")
            self.assertTrue(res["ok"])
            data = store.data()
            self.assertEqual(data["unclaimedFallbackSec"], 25)
            self.assertEqual(data["network"]["timeoutSec"], 15)
            self.assertEqual(data["network"]["forceCancelSec"], 22)
            self.assertEqual(data["network"]["pullBackoffSec"], [2, 4, 8])
            self.assertFalse(data["network"]["networkChangeKick"])
            self.assertEqual(data["network"]["outageAlertSec"], 300)

    def test_offline_threshold_accepts_60_seconds_and_clamps_old_values(self):
        clean, ignored = RobotConfigStore._validate({"offlineAfterSec": 60})
        self.assertEqual(clean["offlineAfterSec"], 60)
        self.assertEqual(ignored, [])

        clean, _ = RobotConfigStore._validate({"offlineAfterSec": 10})
        self.assertEqual(clean["offlineAfterSec"], 60)

    def test_invalid_network_values_are_rejected_or_clamped(self):
        clean, ignored = RobotConfigStore._validate({
            "offlineAfterSec": "bad",
            "network": {
                "timeoutSec": "bad",
                "pullBackoffSec": [9, 3, 1],
                "outageFailCount": 999,
            }
        })
        self.assertNotIn("offlineAfterSec", clean)
        self.assertIn("offlineAfterSec", ignored)
        self.assertNotIn("timeoutSec", clean["network"])
        self.assertNotIn("pullBackoffSec", clean["network"])
        self.assertEqual(clean["network"]["outageFailCount"], 30)
        self.assertIn("network.timeoutSec", ignored)
        self.assertIn("network.pullBackoffSec", ignored)

    def test_external_json_change_is_reloaded(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "robot.json"
            store = RobotConfigStore(path)
            store.admin_update({"pollIntervalSec": 4}, by="test")

            doc = json.loads(path.read_text(encoding="utf-8"))
            doc["data"]["unclaimedFallbackSec"] = 30
            path.write_text(json.dumps(doc), encoding="utf-8")

            self.assertEqual(store.data()["unclaimedFallbackSec"], 30)

    def test_network_block_survives_unrelated_save(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "robot.json"
            store = RobotConfigStore(path)
            store.admin_update({"network": {"timeoutSec": 14}}, by="test")
            store.admin_update({"pollIntervalSec": 5}, by="test")

            reloaded = RobotConfigStore(path).data()
            self.assertEqual(reloaded["network"]["timeoutSec"], 14)
            self.assertEqual(reloaded["pollIntervalSec"], 5)


if __name__ == "__main__":
    unittest.main()
