#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""后台只读接入管理回归测试。"""
import os
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "house-keeper"))

import read_registry as rr
import admin_auth as aauth
import admin_web as aw
from admin_readonly import ReadOnlyConsole
from house_store import HouseStore
from test_admin import FakeHandler


class ReadOnlyConsoleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = HouseStore(os.path.join(self.tmp, "house.db"))
        self.console = ReadOnlyConsole(self.store)

    def tearDown(self):
        self.store.close()

    def test_defaults(self):
        ov = self.console.overview()
        self.assertTrue(ov["ok"])
        self.assertEqual(ov["code"], "0000")
        self.assertEqual(ov["tokens"], [])
        self.assertEqual(ov["stats"]["active"], 0)

    def test_set_code_validation(self):
        self.assertFalse(self.console.set_code("12")["ok"])
        self.assertFalse(self.console.set_code("abc1")["ok"])
        self.assertFalse(self.console.set_code("123456789")["ok"])
        res = self.console.set_code("6789")
        self.assertTrue(res["ok"])
        self.assertEqual(rr.get_code(self.store.path.parent), "6789")

    def test_issue_and_revoke(self):
        res = self.console.issue("微信插件")
        self.assertTrue(res["ok"])
        token = res["item"]["token"]
        self.assertEqual(len(token), 48)
        self.assertTrue(rr.verify_token(self.store.path.parent, token))
        self.assertEqual(self.console.overview()["stats"]["active"], 1)
        self.assertTrue(self.console.revoke(res["item"]["id"])["ok"])
        self.assertFalse(rr.verify_token(self.store.path.parent, token))
        self.assertEqual(self.console.overview()["stats"]["active"], 0)
        self.assertTrue(self.console.delete(res["item"]["id"])["ok"])
        self.assertEqual(self.console.overview()["tokens"], [])

    def test_delete_active_is_refused(self):
        res = self.console.issue("调试")
        out = self.console.delete(res["item"]["id"])
        self.assertFalse(out["ok"])
        self.assertEqual(out["error"], "active")

    def test_robot_token_reuse_and_touch(self):
        first = rr.issue_token(self.store.path.parent, "微信推送机器人", ("robot",),
                               reuse_existing=True)
        second = rr.issue_token(self.store.path.parent, "微信推送机器人", ("robot",),
                                reuse_existing=True)
        self.assertEqual(first["token"], second["token"])
        self.assertEqual(self.console.overview()["stats"]["active"], 1)
        rr.touch_token(self.store.path.parent, first["token"])
        item = self.console.overview()["tokens"][0]
        self.assertTrue(item["lastUsedAt"])

    def test_legacy_text_is_migrated(self):
        legacy = Path(self.tmp) / "public_read_token.txt"
        legacy.write_text("a" * 48 + "\n", encoding="utf-8")
        ov = self.console.overview()
        self.assertEqual(len(ov["tokens"]), 1)
        self.assertTrue(ov["tokens"][0]["active"])
        self.assertIn("历史令牌", ov["tokens"][0]["device"])
        tid = ov["tokens"][0]["id"]
        self.console.revoke(tid)
        self.console.delete(tid)
        self.assertEqual(self.console.overview()["tokens"], [])
        self.assertNotIn("a" * 48, legacy.read_text(encoding="utf-8"))


class ReadOnlyRoutesTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.auth = aauth.AdminAuth(self.tmp)
        self.store = HouseStore(os.path.join(self.tmp, "house.db"))
        self.console = ReadOnlyConsole(self.store)
        self.admin = type("A", (), {"auth": self.auth, "readonly": self.console,
                                    "sys": None, "meter": None, "house": None,
                                    "hub": None})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "change-this-password"})
        aw.route_request(login, "POST", "/admin/api/login", self.admin)
        self.cookie = f"admin_session={login.cookies['admin_session']}"

    def tearDown(self):
        self.store.close()

    def test_route_flow(self):
        h = FakeHandler("/admin/api/readonly", cookie=self.cookie)
        self.assertTrue(aw.route_request(h, "GET", "/admin/api/readonly", self.admin))
        self.assertEqual(h.status, 200)
        self.assertEqual(h.json_body()["code"], "0000")

        h = FakeHandler("/admin/api/readonly/code", {"code": "6789"}, cookie=self.cookie)
        aw.route_request(h, "POST", "/admin/api/readonly/code", self.admin)
        self.assertEqual(h.status, 200)
        self.assertEqual(h.json_body()["code"], "6789")

        h = FakeHandler("/admin/api/readonly/code", {"code": "12"}, cookie=self.cookie)
        aw.route_request(h, "POST", "/admin/api/readonly/code", self.admin)
        self.assertEqual(h.status, 400)

        h = FakeHandler("/admin/api/readonly/tokens", {"device": "微信插件"}, cookie=self.cookie)
        aw.route_request(h, "POST", "/admin/api/readonly/tokens", self.admin)
        self.assertEqual(h.status, 200)
        item = h.json_body()["item"]

        h = FakeHandler("/admin/api/readonly/tokens/revoke", {"id": item["id"]}, cookie=self.cookie)
        aw.route_request(h, "POST", "/admin/api/readonly/tokens/revoke", self.admin)
        self.assertEqual(h.status, 200)

        h = FakeHandler("/admin/api/readonly/tokens/delete", {"id": item["id"]}, cookie=self.cookie)
        aw.route_request(h, "POST", "/admin/api/readonly/tokens/delete", self.admin)
        self.assertEqual(h.status, 200)
        self.assertEqual(self.console.overview()["tokens"], [])


if __name__ == "__main__":
    unittest.main()
