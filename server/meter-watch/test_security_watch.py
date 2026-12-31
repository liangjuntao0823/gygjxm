#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import security_watch as sw  # noqa: E402


class FakeHub:
    def __init__(self):
        self.calls = []

    def system_notice(self, title, body, event="system", data=None):
        self.calls.append({"title": title, "body": body, "event": event, "data": data or {}})
        return {"ok": True, "sent": 1, "route": "subscription"}


class SecurityWatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        self.auth = self.home / "auth.log"
        self.nginx = self.home / "access.log"
        self.now = 1_790_000_000.0
        self.ts = time.strftime("%Y-%m-%dT%H:%M:%S+08:00", time.localtime(self.now))
        self.nginx_ts = time.strftime("%d/%b/%Y:%H:%M:%S +0800", time.localtime(self.now))

    def tearDown(self):
        self.tmp.cleanup()

    def test_ssh_bruteforce_threshold_and_dedupe(self):
        state = sw.default_state()
        lines = [
            f"{self.ts} localhost sshd[1]: Failed password for invalid user root from 203.0.113.9 port 1234 ssh2"
            for _ in range(8)
        ]
        events = sw.process_auth_lines(lines, state, self.now)
        self.assertEqual([e["event"] for e in events], ["ssh_bruteforce"])
        self.assertEqual(events[0]["ip"], "203.0.113.9")
        self.assertEqual(events[0]["count"], 8)

        # 冷却窗口内重复扫描不重复推送。
        again = sw.process_auth_lines(lines, state, self.now + 60)
        self.assertEqual(again, [])

    def test_ssh_password_login_alert(self):
        state = sw.default_state()
        line = (f"{self.ts} localhost sshd[1]: Accepted password for ubuntu from "
                "203.0.113.10 port 2222 ssh2")
        events = sw.process_auth_lines([line], state, self.now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "ssh_password_login")
        self.assertEqual(events[0]["actor"], "ubuntu")

    def test_nginx_sensitive_download_only_success(self):
        state = sw.default_state()
        ok = (f'203.0.113.11 - - [{self.nginx_ts}] "GET /backup/db.zip HTTP/1.1" '
              '200 1234 "-" "curl/8.0"')
        missing = (f'203.0.113.11 - - [{self.nginx_ts}] "GET /backup/db.zip HTTP/1.1" '
                   '404 1234 "-" "curl/8.0"')
        events = sw.process_nginx_lines([ok, missing], state, self.now)
        self.assertEqual([e["event"] for e in events], ["sensitive_file_download"])
        self.assertEqual(events[0]["status"], "200")

    def test_nginx_admin_unauthorized_burst(self):
        state = sw.default_state()
        lines = [
            f'203.0.113.12 - - [{self.nginx_ts}] "GET /admin/api/audit HTTP/1.1" '
            '401 12 "-" "Mozilla/5.0"'
            for _ in range(10)
        ]
        events = sw.process_nginx_lines(lines, state, self.now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "web_scan_detected")
        self.assertIn("后台接口", events[0]["detail"])

    def test_nginx_expired_browser_session_fanout_is_audit_only(self):
        state = sw.default_state()
        paths = [
            "/admin/api/meter/tenants",
            "/admin/api/meter/code",
            "/admin/api/push/overview",
            "/admin/api/house/houses?limit=1",
            "/admin/api/sys/overview",
            "/admin/api/share-stats?days=7",
            "/admin/api/push/reminders?module=todo",
            "/admin/api/sys/services",
            "/admin/api/push/settings",
            "/admin/api/push/reminders?module=business",
            "/admin/api/push/deliveries?undelivered=1&limit=50",
            "/admin/api/sys/audit",
            "/admin/api/push/overview",
            "/admin/api/meter/tenants",
        ]
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0")
        lines = [
            f'203.0.113.12 - - [{self.nginx_ts}] "GET {path} HTTP/1.1" '
            f'401 12 "-" "{ua}"'
            for path in paths
        ]
        events = sw.process_nginx_lines(lines, state, self.now)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "admin_session_expired_burst")
        self.assertFalse(events[0].get("notify", True))
        self.assertIn("会话过期", events[0]["detail"])

        # 巡检仍写审计，但不调用推送中心。
        self.nginx.write_text("\n".join(lines) + "\n", encoding="utf-8")
        hub = FakeHub()
        run_events = sw.run_once(
            self.home, hub=hub, now=self.now,
            sources={"auth": self.auth, "nginx": self.nginx},
        )
        self.assertEqual(run_events[0]["event"], "admin_session_expired_burst")
        self.assertEqual(hub.calls, [])
        audit_rows = sw.asym.SystemBoard(self.home / "admin_audit.json").audit_log()
        self.assertTrue(any(row.get("event") == "admin_session_expired_burst"
                            for row in audit_rows))

    def test_format_event_body_is_readable_and_keeps_technical_fields(self):
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0")
        event = {
            "event": "ssh_auto_banned", "time": "2026-12-28 23:58:56",
            "source": "/var/log/auth.log", "ip": "203.0.113.12",
            "location": "中国·上海市·上海·China Unicom Network",
            "actor": "security-watch", "method": "", "path": "", "status": "",
            "userAgent": ua, "detail": "命中规则：10 分钟爆破；命中 10 次",
            "count": 10, "result": "已自动封禁",
            "banStatus": "已自动封禁，防火墙规则已同步", "banId": "ban_demo0001",
        }
        body = sw.format_event_body(event)
        for expected in (
            "已自动封禁", "2026-12-28 23:58:56", "security-watch",
            "203.0.113.12", "中国·上海市·上海·China Unicom Network",
            "Windows 电脑 · Edge 159", ua, "窗口次数：10",
            "封禁状态：已自动封禁，防火墙规则已同步",
            "命中规则：10 分钟爆破；命中 10 次",
            "日志来源：/var/log/auth.log", "封禁 ID：ban_demo0001",
            "ssh_auto_banned",
        ):
            self.assertIn(expected, body)

    def test_read_new_lines_handles_incomplete_line_and_rotation(self):
        self.auth.write_text("first line\nsecond partial", encoding="utf-8")
        state = sw.default_state()
        first = sw.read_new_lines(self.auth, state)
        self.assertEqual(first, ["first line"])
        self.auth.write_text("first line\nsecond partial\nthird line\n", encoding="utf-8")
        second = sw.read_new_lines(self.auth, state)
        self.assertEqual(second, ["second partial", "third line"])

        # 模拟 logrotate 后 inode 变化、文件变小，应从新文件开头读取。
        self.auth.unlink()
        self.auth.write_text("rotated line\n", encoding="utf-8")
        third = sw.read_new_lines(self.auth, state)
        self.assertEqual(third, ["rotated line"])

    def test_run_once_sends_through_system_notice_and_persists_state(self):
        self.auth.write_text(
            f"{self.ts} localhost sshd[1]: Accepted password for ubuntu from 203.0.113.13 port 1 ssh2\n",
            encoding="utf-8",
        )
        self.nginx.write_text("", encoding="utf-8")
        hub = FakeHub()
        events = sw.run_once(
            self.home, hub=hub, now=self.now,
            sources={"auth": self.auth, "nginx": self.nginx},
        )
        self.assertEqual(len(events), 1)
        self.assertEqual(hub.calls[0]["event"], "ssh_password_login")
        self.assertIn("203.0.113.13", hub.calls[0]["body"])
        audit_rows = sw.asym.SystemBoard(self.home / "admin_audit.json").audit_log()
        self.assertEqual(len(audit_rows), 1)
        self.assertEqual(audit_rows[0]["action"], "ssh_password_login")
        self.assertEqual(audit_rows[0]["actor"], "security-watch")
        self.assertEqual(audit_rows[0]["ip"], "203.0.113.13")
        self.assertEqual(audit_rows[0]["eventLabel"], "SSH 密码或 root 登录")
        self.assertIn("SSH 密码或 root 登录", audit_rows[0]["description"])
        self.assertEqual(audit_rows[0]["eventData"]["ip"], "203.0.113.13")
        self.assertEqual(audit_rows[0]["eventResult"], "登录成功")
        self.assertEqual(audit_rows[0]["source"], "系统 SSH 登录日志")
        self.assertIn("/var/log/auth.log", audit_rows[0]["description"])
        self.assertIn("2026-", audit_rows[0]["eventTime"])
        state = json.loads((self.home / sw.STATE_NAME).read_text(encoding="utf-8"))
        self.assertIn(str(self.auth), state["positions"])
        self.assertEqual(state["lastRunAt"], sw.iso_time(self.now))

    def test_run_once_without_events_does_not_create_hub(self):
        self.auth.write_text("", encoding="utf-8")
        self.nginx.write_text("", encoding="utf-8")
        events = sw.run_once(
            self.home, hub=None, now=self.now,
            sources={"auth": self.auth, "nginx": self.nginx},
        )
        self.assertEqual(events, [])
        self.assertTrue((self.home / sw.STATE_NAME).exists())


if __name__ == "__main__":
    unittest.main()
