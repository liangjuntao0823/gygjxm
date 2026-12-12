#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""麻将助手后台：配置校验、在线判定、路由鉴权。"""

import tempfile
import unittest
from pathlib import Path

import admin_auth as aauth
import admin_mahjong as amah
import admin_web as aw
from test_admin import FakeHandler


class FakeQueue:
    def stats(self):
        return {"ok": True, "total": 3, "pending": 1, "delivered": 2,
                "pullAgeSec": 0, "lastPullAt": "2026-12-08 16:25:52"}

    def enqueue(self, *a, **kw):
        return 9


class FakeWatcher:
    def __init__(self):
        self.config = {"enabled": True, "roundEnabled": True,
                       "matchEnabled": True, "groupId": "123@chatroom",
                       "updatedAt": ""}
        self.queue = FakeQueue()
        self.updated = []

    def snapshot(self):
        return {"ok": True, "settings": dict(self.config),
                "watcher": {"running": True, "sourceExists": True},
                "recent": []}

    def update_config(self, patch):
        self.updated.append(patch)
        self.config.update(patch)
        return dict(self.config)


class MahjongConsoleTests(unittest.TestCase):
    def test_overview_online_at_zero_age(self):
        c = amah.MahjongConsole(FakeWatcher())
        d = c.overview()
        self.assertTrue(d["robot"]["online"])
        self.assertTrue(d["groupConfigured"])

    def test_save_requires_group_when_enabled(self):
        c = amah.MahjongConsole(FakeWatcher())
        d = c.save({"enabled": True, "groupId": ""})
        self.assertFalse(d["ok"])
        self.assertEqual(d["error"], "group_required")

    def test_save_rejects_private_chat_id(self):
        c = amah.MahjongConsole(FakeWatcher())
        self.assertEqual(c.save({"groupId": "wxid_abc"})["error"], "bad_group_id")

    def test_set_group_accepts_chatroom(self):
        c = amah.MahjongConsole(FakeWatcher())
        self.assertTrue(c.set_group("456@chatroom")["ok"])

    def test_test_requires_group(self):
        w = FakeWatcher()
        w.config["groupId"] = ""
        d = amah.MahjongConsole(w).test()
        self.assertEqual(d["error"], "group_not_configured")

    def test_route_overview_requires_login(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        admin = type("A", (), {"auth": auth,
                               "mahjong": amah.MahjongConsole(FakeWatcher())})()
        h = FakeHandler("/admin/api/login", {"username": "admin", "password": "change-this-password"})
        aw.route_request(h, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={h.cookies['admin_session']}"
        h2 = FakeHandler("/admin/api/mahjong/overview", cookie=cookie)
        self.assertTrue(aw.route_request(h2, "GET", "/admin/api/mahjong/overview", admin))
        self.assertEqual(h2.status, 200)
        self.assertTrue(h2.json_body()["ok"])


if __name__ == "__main__":
    unittest.main()
