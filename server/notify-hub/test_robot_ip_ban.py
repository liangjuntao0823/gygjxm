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

import ip_ban  # noqa: E402
import robot_admin  # noqa: E402
from robot_commands import RobotCommandBook  # noqa: E402


class RobotIpBanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.ipban = ip_ban.IpBanStore(
            root,
            geo_fetcher=lambda ip: {"ok": True, "location": "测试归属地"},
            ssh_peers_provider=set,
            local_ips_provider=set,
        )
        hub = SimpleNamespace(store=SimpleNamespace(home=root))
        self.audit_calls = []
        self.admin = robot_admin.RobotAdmin(
            hub, ipban=self.ipban,
            audit_writer=lambda actor, action, target, detail, context=None:
                self.audit_calls.append((actor, action, target, detail, context or {})),
        )
        self.binding = {"userToken": "u1", "userName": "涛", "role": "admin"}

    def test_command_book_resolves_ban_unban_and_list(self) -> None:
        book = RobotCommandBook(Path(self.tmp.name))
        self.assertEqual(book.resolve("private_admin", "封 43.153.27.239")[0], "admin.ip_ban")
        self.assertEqual(book.resolve("private_admin", "封IP43.153.27.239")[0], "admin.ip_ban")
        self.assertEqual(book.resolve("private_admin", "解封 43.153.27.239")[0], "admin.ip_unban")
        self.assertEqual(book.resolve("private_admin", "封禁列表")[0], "admin.ip_ban_list")

    def test_ban_reply_and_unban(self) -> None:
        reply = self.admin._ip_ban_reply(self.binding, "43.153.27.239")
        self.assertIn("IP 封禁成功", reply)
        self.assertIn("43.153.27.239", reply)
        self.assertEqual(self.ipban.overview()["counts"]["active"], 1)
        self.assertEqual(len(self.audit_calls), 1)
        self.assertEqual(self.audit_calls[0][1], "ban")
        self.assertEqual(self.audit_calls[0][4]["source"], "wechat_robot")
        self.assertEqual(self.audit_calls[0][4]["ip"], "43.153.27.239")

        reply = self.admin._ip_ban_reply(self.binding, "43.153.27.239", unban=True)
        self.assertIn("解除封禁成功", reply)
        self.assertEqual(self.ipban.overview()["counts"]["active"], 0)
        self.assertEqual(len(self.audit_calls), 2)
        self.assertEqual(self.audit_calls[1][1], "unban")
        self.assertTrue(self.audit_calls[1][4]["responseOk"])

    def test_invalid_ip_returns_usage(self) -> None:
        reply = self.admin._ip_ban_reply(self.binding, "abc")
        self.assertIn("请发送「封 IP」", reply)


if __name__ == "__main__":
    unittest.main()
