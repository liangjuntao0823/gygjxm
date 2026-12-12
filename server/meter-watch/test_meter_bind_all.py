#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""meter_bind_all 的离线规则测试：不联网。"""

import unittest

import meter_bind_all as mb


class BindClassifyTests(unittest.TestCase):
    def test_success(self):
        self.assertEqual(mb.classify({"code": 0, "msg": "操作成功"}), "ok")

    def test_duplicate_is_already(self):
        self.assertEqual(mb.classify({"code": 500, "msg": "请勿重复绑定"}), "already")

    def test_business_error_is_failed(self):
        self.assertEqual(mb.classify({"code": 500, "msg": "用户号不存在"}), "failed")

    def test_no_device_is_data_not_risk(self):
        self.assertTrue(mb.is_no_device("未查到绑定设备！"))
        self.assertFalse(mb.is_no_device("请勿重复绑定"))


if __name__ == "__main__":
    unittest.main()
