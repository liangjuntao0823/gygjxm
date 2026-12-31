#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""后台机器人指令配置测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "house-keeper"))
sys.path.insert(0, str(HERE.parent / "meter-watch"))
sys.path.insert(0, str(HERE.parent / "notify-hub"))

import admin_auth as aauth
import admin_robot_commands as arc
import admin_sys as asym
import admin_web as aw
from test_admin import FakeHandler


class RobotCommandConsoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.console = arc.RobotCommandConsole(self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_overview_has_all_scenes_and_menus(self) -> None:
        data = self.console.overview()
        self.assertTrue(data["ok"])
        scopes = [g["key"] for g in data["groups"]]
        self.assertEqual(scopes, ["private_admin", "private_user", "group", "plugin"])
        self.assertIn("12 新增电表", data["menus"]["admin"])
        self.assertIn("9 新增电表", data["menus"]["user"])

    def test_save_persists_aliases_and_menu_preview(self) -> None:
        res = self.console.save({"commands": {
            "admin.meter_detail": {"aliases": ["电表查询", "查表"], "enabled": True},
            "user.overview": {"aliases": ["我的总览"]},
        }})
        self.assertTrue(res["ok"])
        menu = res["menus"]["admin"]
        self.assertIn("5 电表查询", menu)
        self.assertIn("电表查询 1-2334上", menu)
        self.assertNotIn("5 查电表", menu)
        self.assertIn("1 我的总览", res["menus"]["user"])
        saved = json.loads((self.home / "robot_commands.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["commands"]["admin.meter_detail"]["aliases"][0], "电表查询")

    def test_reset_one_and_all(self) -> None:
        self.console.save({"commands": {"admin.users": {"aliases": ["账号"]}}})
        res = self.console.reset({"id": "admin.users"})
        self.assertTrue(res["ok"])
        self.assertIn("6 用户", res["menus"]["admin"])
        self.console.save({"commands": {"admin.users": {"aliases": ["账号"]}}})
        res = self.console.reset({})
        data = json.loads((self.home / "robot_commands.json").read_text(encoding="utf-8"))
        self.assertEqual(data["commands"], {})

    def test_invalid_alias_and_readonly(self) -> None:
        self.assertFalse(self.console.save({"commands": {"admin.users": {"aliases": ["5"]}}})["ok"])
        self.assertFalse(self.console.save({"commands": {"plugin.bind": {"aliases": ["绑我"]}}})["ok"])


    def test_admin_routes_get_and_save(self) -> None:
        auth = aauth.AdminAuth(self.home)
        admin = type("A", (), {"auth": auth, "sys": asym.SystemBoard(self.home / "audit.json"),
                               "robot_commands": self.console})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        h = FakeHandler("/admin/api/robot/commands", cookie=cookie)
        self.assertTrue(aw.route_request(h, "GET", "/admin/api/robot/commands", admin))
        self.assertEqual(h.status, 200)
        self.assertEqual(len(h.json_body()["groups"]), 4)

        h2 = FakeHandler("/admin/api/robot/commands",
                         {"commands": {"admin.logs": {"aliases": ["记录"]}}}, cookie=cookie)
        self.assertTrue(aw.route_request(h2, "POST", "/admin/api/robot/commands", admin))
        self.assertEqual(h2.status, 200)
        self.assertIn("9 记录", h2.json_body()["menus"]["admin"])

if __name__ == "__main__":
    unittest.main()
