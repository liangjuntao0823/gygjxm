#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "meter-watch"))
sys.path.insert(0, str(HERE.parent / "notify-hub"))

import admin_auth as aauth  # noqa: E402
import admin_sys as asym  # noqa: E402
import admin_web as aw  # noqa: E402
import ip_ban  # noqa: E402
from test_admin import FakeHandler, FakeHub  # noqa: E402


class AdminIpBanRouteTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.auth = aauth.AdminAuth(str(root))
        self.board = asym.SystemBoard(traffic_path=root / "traffic.json")
        self.hub = FakeHub({})
        self.ipban = ip_ban.IpBanStore(
            root,
            geo_fetcher=lambda ip: {"ok": True, "location": "测试归属地"},
            ssh_peers_provider=set,
            local_ips_provider=set,
        )
        self.admin = SimpleNamespace(
            auth=self.auth,
            sys=self.board,
            hub=self.hub,
            ipban=self.ipban,
            meter=None,
            house=None,
            push=None,
        )
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", self.admin)
        self.cookie = f"admin_session={login.cookies['admin_session']}"

    def test_overview_ban_unban_and_config_routes(self) -> None:
        overview = FakeHandler("/admin/api/ip-ban/overview", cookie=self.cookie)
        self.assertTrue(aw.route_request(overview, "GET", "/admin/api/ip-ban/overview", self.admin))
        self.assertEqual(overview.status, 200)
        self.assertTrue(overview.json_body()["ok"])

        ban = FakeHandler("/admin/api/ip-ban/ban", {
            "ip": "43.153.27.77",
            "durationMinutes": 1440,
            "reason": "测试爆破",
        }, cookie=self.cookie)
        self.assertTrue(aw.route_request(ban, "POST", "/admin/api/ip-ban/ban", self.admin))
        self.assertEqual(ban.status, 200)
        self.assertTrue(ban.json_body()["ok"])

        listed = self.ipban.overview()
        self.assertEqual(listed["counts"]["active"], 1)
        self.assertEqual(listed["bans"][0]["location"], "测试归属地")

        config = FakeHandler("/admin/api/ip-ban/config", {
            "autoBlockEnabled": False,
            "defaultDurationMinutes": 10080,
            "whitelist": ["198.51.100.1"],
            "rules": [],
        }, cookie=self.cookie)
        aw.route_request(config, "POST", "/admin/api/ip-ban/config", self.admin)
        self.assertEqual(config.status, 200)
        self.assertFalse(self.ipban.overview()["config"]["autoBlockEnabled"])

        unban = FakeHandler("/admin/api/ip-ban/unban", {"ip": "43.153.27.77"}, cookie=self.cookie)
        aw.route_request(unban, "POST", "/admin/api/ip-ban/unban", self.admin)
        self.assertEqual(unban.status, 200)
        self.assertEqual(self.ipban.overview()["counts"]["active"], 0)

    def test_invalid_ip_returns_400(self) -> None:
        h = FakeHandler("/admin/api/ip-ban/ban", {"ip": "not-an-ip"}, cookie=self.cookie)
        aw.route_request(h, "POST", "/admin/api/ip-ban/ban", self.admin)
        self.assertEqual(h.status, 400)
        self.assertFalse(h.json_body()["ok"])

    def test_unauthenticated_is_rejected(self) -> None:
        h = FakeHandler("/admin/api/ip-ban/overview")
        aw.route_request(h, "GET", "/admin/api/ip-ban/overview", self.admin)
        self.assertEqual(h.status, 401)


if __name__ == "__main__":
    unittest.main()
