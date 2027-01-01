#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理后台（admin-console）单测：鉴权会话、电表聚合/控制、房源管理、通知范围、路由。"""

from __future__ import annotations

import json
import sys
import tempfile
import time
import unittest
from unittest.mock import patch
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "house-keeper"))
sys.path.insert(0, str(HERE.parent / "meter-watch"))
sys.path.insert(0, str(HERE.parent / "notify-hub"))

import admin_auth as aauth          # noqa: E402
import admin_sys as asym            # noqa: E402
import admin_meter as amet          # noqa: E402
import admin_house as ahou          # noqa: E402
import admin_push as apush        # noqa: E402
import admin_web as aw              # noqa: E402
import house_store as hs            # noqa: E402


# ---------------------------------------------------------------------------
# 假数据源
# ---------------------------------------------------------------------------

def _recent_delivery_at(minutes_ago: int = 30) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S",
                         time.localtime(time.time() - minutes_ago * 60))


class FakeMeterStore:
    def __init__(self, tenants: dict[str, Any], state: dict[str, Any], svc: dict[str, Any]):
        self._tenants = tenants
        self._state = state
        self.svc = svc

    def load_tenants(self) -> dict[str, Any]:
        return self._tenants

    def save_tenants(self, tenants: dict[str, Any]) -> None:
        self._tenants = tenants

    def load_state_doc(self) -> dict[str, Any]:
        return self._state

    def save_state_doc(self, doc: dict[str, Any]) -> None:
        self._state = doc

    def save_service(self, svc: dict[str, Any]) -> None:
        self.svc = svc

    def upsert_config(self, token: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        t = self._tenants.get(token)
        if t is None:
            return None
        if "enabled" in payload:
            t["enabled"] = bool(payload["enabled"])
        s = payload.get("settings")
        if isinstance(s, dict):
            cur = t.setdefault("settings", {})
            cur.update({k: v for k, v in s.items() if v is not None})
        if "meters" in payload:
            t["meters"] = payload["meters"]
        if "notify_user_token" in payload:
            t["notify_user_token"] = payload["notify_user_token"]
        return t


class FakeHubStore:
    def __init__(self, users: dict[str, Any]):
        self._users = users
        self.lock = None

    def doc(self) -> dict[str, Any]:
        return {"users": self._users}

    def get_user(self, token: str) -> dict[str, Any] | None:
        return self._users.get(token)

    def save(self, doc: dict[str, Any]) -> None:
        self._users = doc.get("users") or {}


class FakeHub:
    def __init__(self, users: dict[str, Any]):
        self.users = users
        self.store = FakeHubStore(users)
        self.dispatch_calls: list[dict[str, Any]] = []
        self.broadcast_calls: list[dict[str, Any]] = []
        self.system_notice_calls: list[dict[str, Any]] = []
        self.test_calls: list[dict[str, Any]] = []

    def admin_tokens(self):
        return [t for t, u in self.users.items()
                if isinstance(u, dict) and u.get("role") == "admin"]

    def send_test(self, token, channels=None):
        self.test_calls.append({"token": token, "channels": channels})
        return {"ok": True, "sent": 1, "total": 1}

    def test_wechat(self, token):
        self.test_calls.append({"token": token, "channels": ["wechat"]})
        return {"ok": True, "sent": 1, "total": 1}

    def test_wecom(self, token):
        self.test_calls.append({"token": token, "channels": ["wecom"]})
        return {"ok": True, "sent": 1, "total": 1}

    def test_template(self, token, module, event, channel=""):
        self.test_calls.append({"token": token, "module": module,
                                "event": event, "channel": channel})
        return {"ok": True, "sent": 1, "total": 1,
                "channel": channel or "wecom"}

    def dispatch(self, user_token, module, event_type, title, body, data=None, **kw):
        self.dispatch_calls.append({"user": user_token, "module": module,
                                    "title": title, "body": body, "data": data})
        return {"ok": True, "sent": 1, "total": 1}

    def broadcast(self, module, event_type, title, body, **kw):
        self.broadcast_calls.append({"module": module, "event": event_type,
                                     "title": title, "body": body, "data": kw.get("data")})
        return {"ok": True, "sent": 2, "total": 2, "users": 1}

    def system_notice(self, title, body, event="system", data=None):
        self.system_notice_calls.append({"title": title, "body": body,
                                         "event": event, "data": data or {}})
        return {"ok": True, "sent": 1, "users": 1, "route": "subscription"}

    def clear_bark_devices(self, token):
        user = self.users.get(str(token or ""))
        if not isinstance(user, dict):
            return None
        user["devices"] = []
        return {"username": user.get("username", ""), "devices": []}

    def _wechat_provider_configured(self, key, cfg):
        return False


# ---------------------------------------------------------------------------
# 鉴权
# ---------------------------------------------------------------------------

class AuthTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.auth = aauth.AdminAuth(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_initial_admin_must_change(self) -> None:
        res = self.auth.login("admin", "admin")
        self.assertTrue(res["ok"])
        self.assertTrue(res["mustChange"])
        self.assertEqual(res["username"], "admin")

    def test_wrong_password_rejected(self) -> None:
        self.assertFalse(self.auth.login("admin", "nope")["ok"])

    def test_repeated_login_failures_lock_ip_username_pair(self) -> None:
        for _ in range(aauth.LOGIN_MAX_FAILURES):
            res = self.auth.login("admin", "bad", "203.0.113.9")
            self.assertEqual(res["error"], "invalid_credentials")
        locked = self.auth.login("admin", "admin", "203.0.113.9")
        self.assertFalse(locked["ok"])
        self.assertEqual(locked["error"], "too_many_attempts")
        self.assertGreater(int(locked.get("retryAfter") or 0), 0)

        # 另一来源 IP 不受该 IP+账号锁定影响。
        other = self.auth.login("admin", "admin", "203.0.113.10")
        self.assertTrue(other["ok"])

    def test_change_password_clears_flag_and_old_fails(self) -> None:
        login = self.auth.login("admin", "admin")
        token = login["token"]
        res = self.auth.change_password(token, "newpass123")
        self.assertTrue(res["ok"])
        self.assertFalse(self.auth.must_change("admin"))
        self.assertFalse(self.auth.login("admin", "admin")["ok"])
        self.assertTrue(self.auth.login("admin", "newpass123")["ok"])

    def test_empty_password_rejected(self) -> None:
        token = self.auth.login("admin", "admin")["token"]
        res = self.auth.change_password(token, "   ")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "password_required")

    def test_session_verify_and_logout(self) -> None:
        token = self.auth.login("admin", "admin")["token"]
        self.assertEqual(self.auth.verify(token), "admin")
        self.auth.logout(token)
        self.assertIsNone(self.auth.verify(token))


# ---------------------------------------------------------------------------
# 电表值守后台
# ---------------------------------------------------------------------------

class MeterConsoleTests(unittest.TestCase):
    def _build(self) -> tuple[FakeMeterStore, FakeHub, amet.MeterConsole]:
        tenants = {
            "tok_aaaa1111": {
                "enabled": True, "device": "iPhone-甲",
                "created_at": "2026-11-25T01:00:00", "updated_at": "2026-11-25T02:00:00",
                "settings": {"openId": "oid-1", "lowThreshold": 30.0,
                             "lowAlertEnabled": True, "pollIntervalSeconds": 3600},
                "meters": [{"uid": "m1", "room": "2-1006"}, {"uid": "m2", "room": "1-1761"}],
                "bark_keys": ["k1"], "notify_user_token": "hub-u1",
            },
            "tok_bbbb2222": {
                "enabled": False, "device": "iPhone-乙",
                "created_at": "2026-11-25T01:10:00", "updated_at": "2026-11-25T01:10:00",
                "settings": {"openId": "oid-2", "lowThreshold": 25.0,
                             "lowAlertEnabled": False, "pollIntervalSeconds": 1800},
                "meters": [{"uid": "m3", "room": "1-2219"}],
                "bark_keys": [], "notify_user_token": "hub-u2",
            },
        }
        state = {"tenants": {
            "tok_aaaa1111": {"last_round_at": 1000.0, "last_ok_at": 1000.0,
                             "consecutive_failures": 0, "last_error": "",
                             "meters": {"m1": {"shengyu": 15.8, "leiji": 100, "zhuangtai": "正常", "shijian": "02:40"}}},
            "tok_bbbb2222": {"meters": {}},
        }}
        svc = {"enroll_code": "code-init", "enroll_code_rotated_at": 0.0}
        store = FakeMeterStore(tenants, state, svc)
        hub = FakeHub({"hub-u1": {"username": "涛", "devices": [{"bark_key": "k1"}],
                                  "prefs": {"enabled": True, "modules": {"meter": True}}},
                        "hub-u2": {"username": "乙", "devices": [],
                                   "prefs": {"enabled": True, "modules": {"meter": False}}}})
        return store, hub, amet.MeterConsole(store, hub)

    def test_summary_counts(self) -> None:
        _, _, mc = self._build()
        d = mc.tenants()
        s = d["summary"]
        self.assertEqual(s["tenants"], 2)
        self.assertEqual(s["active"], 1)
        self.assertEqual(s["paused"], 1)
        self.assertEqual(s["meters"], 3)
        self.assertEqual(s["pushOk"], 1)
        self.assertEqual(s["pushBad"], 1)

    def test_detail_fields_and_low_flag(self) -> None:
        store, _, mc = self._build()
        doc = store.load_state_doc()
        doc["tenants"]["tok_aaaa1111"]["meters"]["m1"]["history"] = [
            {"t": 1699999000.0, "s": 18.0, "l": 90.0},
            {"t": 1700000000.0, "s": 15.8, "l": 100.0},
        ]
        store.save_state_doc(doc)
        t0 = mc.tenants()["tenants"][0]
        self.assertEqual(t0["settings"]["lowThreshold"], 30.0)
        self.assertEqual(t0["settings"]["pollIntervalSeconds"], 3600)
        self.assertEqual(t0["hub"]["username"], "涛")
        self.assertTrue(t0["meters"][0]["low"])  # 15.8 <= 30
        hist = mc.meter_history("tok_aaaa1111", "m1")
        self.assertTrue(hist["ok"])
        self.assertEqual(hist["count"], 2)
        self.assertEqual(hist["history"][-1]["s"], 15.8)
        self.assertEqual(mc.meter_history("tok_aaaa1111", "m404")["history"], [])

    def test_add_meter_queries_then_saves_and_updates_state(self) -> None:
        store, _, mc = self._build()
        reading = {
            "ok": True, "uid": "m4", "room": "1-2400上", "roomDisplay": "1-2400上",
            "reading": {"shengyu": "88.8", "leiji": "1200", "zhuangtai": "正常",
                        "shijian": "2026-12-09 12:00:00"},
            "shengyu": 88.8, "low": False, "threshold": 30.0,
        }
        with patch.object(mc, "_query_platform_meter", return_value=reading):
            res = mc.add_meter("tok_aaaa1111", "m4", "1-2400上")
        self.assertTrue(res["ok"])
        self.assertTrue(res["added"])
        self.assertEqual(res["shengyu"], 88.8)
        meters = store.load_tenants()["tok_aaaa1111"]["meters"]
        self.assertIn("m4", [m["uid"] for m in meters])
        state = store.load_state_doc()["tenants"]["tok_aaaa1111"]["meters"]["m4"]
        self.assertEqual(state["shengyu"], 88.8)
        self.assertEqual(state["room"], "1-2400上")

        res = mc.add_meter("tok_aaaa1111", "m4", "1-2400上")
        self.assertTrue(res["duplicate"])
        self.assertFalse(res["added"])

    def test_add_meter_rejects_when_platform_query_fails(self) -> None:
        store, _, mc = self._build()
        with patch.object(mc, "_query_platform_meter", return_value={
                "ok": False, "error": "meter_query_failed", "message": "平台查不到这块表"}):
            res = mc.add_meter("tok_aaaa1111", "m9", "1-2400上")
        self.assertFalse(res["ok"])
        self.assertIn("平台查不到", res["message"])
        self.assertNotIn("m9", [m["uid"] for m in store.load_tenants()["tok_aaaa1111"]["meters"]])

    def test_query_meter_once_requires_open_id_without_network(self) -> None:
        store, _, mc = self._build()
        tenants = store.load_tenants()
        tenants["tok_bbbb2222"]["settings"]["openId"] = ""
        tenants["tok_bbbb2222"]["settings"]["queryLink"] = ""
        store.save_tenants(tenants)
        res = mc.query_meter_once("tok_bbbb2222", "m3")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "missing_query_link")

    def test_delete_tenant_removes_tenant_and_state_only(self) -> None:
        store, _, mc = self._build()
        res = mc.delete_tenant("tok_bbbb2222")
        self.assertTrue(res["ok"])
        self.assertNotIn("tok_bbbb2222", store.load_tenants())
        self.assertNotIn("tok_bbbb2222", store.load_state_doc()["tenants"])
        self.assertIn("tok_aaaa1111", store.load_tenants())
        self.assertIn("tok_aaaa1111", store.load_state_doc()["tenants"])
        self.assertFalse(mc.delete_tenant("tok_bbbb2222")["ok"])

    def test_delete_tenant_by_masked_token(self) -> None:
        store, _, mc = self._build()
        masked = mc.tenants()["tenants"][1]["token"]
        self.assertTrue(mc.delete_tenant(masked)["ok"])
        self.assertNotIn("tok_bbbb2222", store.load_tenants())

    def test_set_enabled(self) -> None:
        store, _, mc = self._build()
        res = mc.set_enabled("tok_bbbb2222", True)
        self.assertTrue(res["ok"])
        self.assertTrue(store.load_tenants()["tok_bbbb2222"]["enabled"])

    def test_update_settings(self) -> None:
        store, _, mc = self._build()
        res = mc.update_settings("tok_aaaa1111", {"lowThreshold": 20.0, "pollIntervalSeconds": 7200})
        self.assertTrue(res["ok"])
        self.assertEqual(store.load_tenants()["tok_aaaa1111"]["settings"]["lowThreshold"], 20.0)

    def test_resolve_token_masked(self) -> None:
        _, _, mc = self._build()
        masked = mc.tenants()["tenants"][0]["token"]
        self.assertEqual(mc.resolve_token(masked), "tok_aaaa1111")
        # 机器人绑定的是 notify-hub 用户令牌，也要能落到电表租户。
        self.assertEqual(mc.resolve_token("hub-u1"), "tok_aaaa1111")

    def test_code_rotate_and_expiry(self) -> None:
        store, _, mc = self._build()
        info = mc.code_info()
        self.assertEqual(info["enrollCode"], "code-init")
        # 把轮换时间置为 25 小时前 -> 惰性自动换新
        store.svc["enroll_code_rotated_at"] = __import__("time").time() - 25 * 3600
        info2 = mc.code_info()
        self.assertNotEqual(info2["enrollCode"], "code-init")
        self.assertGreater(info2["remainingSec"], 0)
        self.assertRegex(info2["enrollCode"], r"^\d{8}$")
        # 手动轮换再次换新
        before = info2["enrollCode"]
        res = mc.rotate_code()
        self.assertTrue(res["ok"])
        self.assertNotEqual(res["enrollCode"], before)
        self.assertRegex(res["enrollCode"], r"^\d{8}$")
        # 机器人绑定码独立 8 位、可单独轮换
        self.assertRegex(info2["robotBindCode"], r"^\d{8}$")
        before_robot = info2["robotBindCode"]
        r2 = mc.rotate_robot_code()
        self.assertTrue(r2["ok"])
        self.assertNotEqual(r2["robotBindCode"], before_robot)
        self.assertRegex(r2["robotBindCode"], r"^\d{8}$")
        # 25 小时不轮换时自动换新
        store.svc["robot_bind_code_rotated_at"] = time.time() - 25 * 3600
        self.assertNotEqual(mc.code_info()["robotBindCode"], r2["robotBindCode"])

    def test_snapshot_export(self) -> None:
        _, _, mc = self._build()
        data, fname = mc.snapshot_export()
        self.assertTrue(fname.startswith("meter-snapshot-"))
        doc = json.loads(data.decode("utf-8"))
        self.assertEqual(doc["summary"]["tenants"], 2)


# ---------------------------------------------------------------------------
# 房源后台
# ---------------------------------------------------------------------------

class HouseConsoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = hs.HouseStore(Path(self.tmp.name) / "house.db")
        self.console = ahou.HouseConsole(self.store)
        self.store.upsert_house({"roomKey": "1-2059", "roomNo": "2059", "tower": 1,
                                  "landlord": "康", "layout": "单间", "price": 1000,
                                  "status": "available"}, operator="t")
        self.store.upsert_house({"roomKey": "2-1006", "roomNo": "1006", "tower": 2,
                                  "landlord": "业主", "layout": "复式", "price": 1300,
                                  "status": "rented"}, operator="t")

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_list_filters(self) -> None:
        all_h = self.console.list()["houses"]
        self.assertEqual(len(all_h), 2)
        self.assertEqual(len(self.console.list(tower="1")["houses"]), 1)
        self.assertEqual(len(self.console.list(status="rented")["houses"]), 1)
        self.assertEqual(len(self.console.list(q="2059")["houses"]), 1)

    def test_list_pagination(self) -> None:
        page = self.console.list(page=1, page_size=1)
        self.assertEqual(page["total"], 2)
        self.assertEqual(page["returned"], 1)
        self.assertEqual(page["totalPages"], 2)
        self.assertEqual(len(page["houses"]), 1)

    def test_create_new_and_reject_duplicate(self) -> None:
        res = self.console.create("1-1888", {"landlord": "康", "layout": "单间",
                                              "price": 900, "status": "available"})
        self.assertTrue(res["ok"])
        self.assertIsNotNone(self.console.detail("1-1888"))
        dup = self.console.create("1-1888", {"landlord": "康"})
        self.assertFalse(dup["ok"])
        self.assertEqual(dup["error"], "exists")

    def test_detail_has_ledger(self) -> None:
        doc = self.console.detail("1-2059")
        self.assertIsNotNone(doc)
        self.assertTrue(len(doc["ledger"]) >= 1)

    def test_update_fields(self) -> None:
        res = self.console.update("1-2059", {"price": 1100, "landlord": "康师傅"})
        self.assertTrue(res["ok"])
        doc = self.console.detail("1-2059")
        self.assertEqual(doc["price"], 1100)
        self.assertEqual(doc["landlord"], "康师傅")

    def test_not_found_update(self) -> None:
        res = self.console.update("9-9999", {"price": 1})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "not_found")

    def test_update_writes_notify_scope_to_outbox(self) -> None:
        res = self.console.update("1-2059", {"price": 1100},
                                  notify_scope="self", notify_user_token="nt_x")
        self.assertTrue(res["ok"])
        last = self.store.pending_outbox()[-1]
        self.assertEqual(last["data"]["notifyScope"], "self")
        self.assertEqual(last["data"]["notifyUserToken"], "nt_x")

    def test_delete_is_permanent_and_queues_scope(self) -> None:
        before = len(self.store.pending_outbox(500))
        res = self.console.delete("2-1006", notify_scope="none")
        self.assertTrue(res["ok"])
        self.assertEqual(res["hardDelete"], True)
        self.assertIsNone(self.console.detail("2-1006"))
        self.assertEqual([h["roomKey"] for h in self.console.list()["houses"]], ["1-2059"])
        # b82 口径：notifyScope=none 只同步、不推送，连 outbox 行都不写。
        self.assertEqual(len(self.store.pending_outbox(500)), before)

    def test_export_json_and_csv(self) -> None:
        jdata, jname = self.console.export_json()
        self.assertTrue(jname.endswith(".json"))
        self.assertIn(b"2059", jdata)
        cdata, cname = self.console.export_csv()
        self.assertTrue(cname.endswith(".csv"))
        self.assertIn("2059", cdata.decode("utf-8-sig"))

    def test_share_insight_is_global_across_owners(self) -> None:
        owner_a = self.store.share_records_add(
            "1-2059", "wechat", "A 分享", "康", owner="ownerA")
        owner_b = self.store.share_records_add(
            "2-1006", "wechat", "B 分享", "涛", owner="ownerB")
        self.store.share_visit_add(
            int(owner_a["id"]), "1-2059", "masked", "wechat", "", "hash-a", "ua-a")
        self.store.share_visit_add(
            int(owner_b["id"]), "2-1006", "masked", "wechat", "", "hash-b", "ua-b")

        stats = self.console.share_stats(30)
        self.assertTrue(stats["ok"])
        self.assertEqual(stats["visits"], 2)
        self.assertEqual(stats["visitors"], 2)
        self.assertEqual(stats["shares"], 2)

        records = self.console.share_records(200)["records"]
        self.assertEqual({r["owner"] for r in records}, {"ownerA", "ownerB"})

    def test_share_revoke_and_enable_keep_owner_isolation(self) -> None:
        owner_a = self.store.share_records_add(
            "1-2059", "wechat", "A 分享", "康", owner="ownerA")
        owner_b = self.store.share_records_add(
            "2-1006", "wechat", "B 分享", "涛", owner="ownerB")
        sid_a = int(owner_a["id"])
        sid_b = int(owner_b["id"])

        self.assertTrue(self.console.revoke_share(sid_a, "ownerA")["ok"])
        self.assertFalse(self.console.enable_share(sid_a, "ownerB")["ok"])
        self.assertTrue(self.console.enable_share(sid_a, "ownerA")["ok"])
        self.assertFalse(self.console.revoke_share(sid_b, "ownerA")["ok"])
        self.assertFalse(self.console.enable_share(sid_b, "ownerA")["ok"])
        records = {r["id"]: r for r in self.console.share_records(200)["records"]}
        self.assertFalse(records[sid_a]["revoked"])
        self.assertFalse(records[sid_b]["revoked"])


# ---------------------------------------------------------------------------
# 通知范围
# ---------------------------------------------------------------------------

class NotifyScopeTests(unittest.TestCase):
    def _admin(self, hub: FakeHub) -> Any:
        return type("A", (), {"hub": hub, "meter": None, "house": None, "auth": None,
                              "sys": None})()

    def test_none_does_not_call(self) -> None:
        hub = FakeHub({})
        res = aw._notify(self._admin(hub), "none", "house", "t", "b")
        self.assertEqual(res["reason"], "not_requested")
        self.assertEqual(hub.dispatch_calls, [])
        self.assertEqual(hub.broadcast_calls, [])

    def test_self_dispatches_to_user(self) -> None:
        hub = FakeHub({"hub-u1": {"username": "涛", "devices": []}})
        res = aw._notify(self._admin(hub), "self", "meter", "t", "b", "hub-u1")
        self.assertEqual(res["reason"], "dispatched")
        self.assertEqual(len(hub.dispatch_calls), 1)
        self.assertEqual(hub.dispatch_calls[0]["user"], "hub-u1")
        self.assertEqual(hub.broadcast_calls, [])

    def test_all_broadcasts(self) -> None:
        hub = FakeHub({})
        res = aw._notify(self._admin(hub), "all", "house", "t", "b")
        self.assertEqual(res["reason"], "broadcast")
        self.assertEqual(len(hub.broadcast_calls), 1)


# ---------------------------------------------------------------------------
# 路由（轻量 fake handler）
# ---------------------------------------------------------------------------

class FakeHandler:
    def __init__(self, path: str, body: dict[str, Any] | None = None, cookie: str = "",
                 headers: dict[str, str] | None = None):
        import io
        self.path = path
        self._body = body
        raw = json.dumps(body or {}).encode("utf-8")
        self.headers = {"Cookie": cookie, "Content-Type": "application/json",
                        "Content-Length": str(len(raw))}
        if headers:
            self.headers.update(headers)
        self.status = 0
        self.sent: dict[str, Any] = {}
        self.cookies: dict[str, str] = {}
        self._raw = raw
        self._buf = io.BytesIO()

    def send_response(self, code: int) -> None:
        self.status = code

    def send_header(self, k: str, v: str) -> None:
        if k == "Set-Cookie":
            kk, vv = v.split("=", 1)
            self.cookies[kk] = vv.split(";")[0]
        self.sent[k] = v

    def end_headers(self) -> None:
        pass

    @property
    def rfile(self) -> Any:
        import io
        return io.BytesIO(self._raw)

    @property
    def wfile(self) -> Any:
        return self._buf

    def json_body(self) -> dict[str, Any]:
        return json.loads(self._buf.getvalue().decode("utf-8"))


class SystemBoardTests(unittest.TestCase):
    def test_mahjong_service_is_visible_and_controllable(self) -> None:
        meta = asym.SERVICES["jianli-majiang.service"]
        self.assertEqual(meta["display"], "jianli-majiang（麻将服务 · 8878）")
        self.assertTrue(meta["can_control"])
        self.assertIn("麻将", meta["desc"])

    def test_home_watch_services_are_visible(self) -> None:
        nginx = asym.SERVICES["nginx.service"]
        web = asym.SERVICES["home-watch.service"]
        coturn = asym.SERVICES["home-watch-coturn.service"]
        self.assertIn("8443", nginx["display"])
        self.assertIn("3100", nginx["desc"])
        self.assertTrue(nginx["can_control"])
        self.assertIn("3100", web["desc"])
        self.assertTrue(web["can_control"])
        self.assertIn("WebRTC", coturn["desc"])
        self.assertTrue(coturn["can_control"])

    def test_monthly_traffic_accumulates_persists_and_rolls_over(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / asym.TRAFFIC_FILE
            board = asym.SystemBoard(traffic_path=path, monthly_quota_bytes=10_000_000)
            first = board.update_traffic(1_000_000, 2_000_000, "2026-12", seed_current=True)
            self.assertEqual(first["usedOutBytes"], 2_000_000)
            self.assertEqual(first["remainingBytes"], 8_000_000)
            second = board.update_traffic(1_500_000, 2_500_000, "2026-12")
            self.assertEqual(second["usedOutBytes"], 2_500_000)
            self.assertEqual(second["remainingBytes"], 7_500_000)
            again = asym.SystemBoard(traffic_path=path, monthly_quota_bytes=10_000_000)
            third = again.update_traffic(2_000_000, 3_000_000, "2026-12")
            self.assertEqual(third["usedOutBytes"], 3_000_000)
            rolled = again.update_traffic(100_000, 100_000, "2027-01", seed_current=False)
            self.assertEqual(rolled["usedOutBytes"], 0)
            self.assertEqual(rolled["remainingBytes"], 10_000_000)
            # 重启后计数器变小：当前值即本次开机后的用量，不能算成负数。
            after_reboot = again.update_traffic(50_000, 80_000, "2027-01")
            self.assertEqual(after_reboot["usedOutBytes"], 80_000)

    def test_release_info_current_and_backfill(self) -> None:
        info = asym.release_info()
        self.assertEqual(info["version"], asym.SERVER_VERSION)
        self.assertTrue(str(info["version"]).startswith("v"))
        self.assertTrue(info["releasedAt"])
        releases = info["releases"]
        self.assertTrue(releases)
        current = [r for r in releases if r.get("current")]
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]["version"], asym.SERVER_VERSION)
        backfill = [r for r in releases if r.get("backfilled")]
        self.assertTrue(any(r.get("date") == "2026-12-31" for r in backfill))
        for item in releases:
            self.assertTrue(item.get("date"))
            self.assertTrue(item.get("title"))
            self.assertTrue(item.get("changes"))

    @unittest.skipUnless(sys.platform.startswith("linux"), "overview 采样依赖 /proc")
    def test_overview_includes_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            board = asym.SystemBoard(audit_path=Path(tmp) / "audit.json",
                                     traffic_path=Path(tmp) / "traffic.json")
            overview = board.overview()
            self.assertEqual(overview["release"]["version"], asym.SERVER_VERSION)
            self.assertTrue(overview["release"]["releases"])


class AdminAuditTests(unittest.TestCase):
    def test_audit_survives_reload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admin_audit.json"
            board = asym.SystemBoard(path)
            board.record("涛", "login", "后台", "登录成功")
            board.record("涛", "update", "房源 1-2334", "PUT /admin/api/house/houses/1-2334")
            again = asym.SystemBoard(path)
            rows = again.audit_log()
            self.assertEqual([x["action"] for x in rows], ["update", "login"])
            self.assertEqual(rows[0]["actor"], "涛")
            self.assertEqual(rows[0]["target"], "房源 1-2334")
            self.assertIn("修改设置", rows[0]["description"])
            self.assertIn("房源 1-2334", rows[0]["description"])

    def test_audit_description_explains_parameters_in_plain_chinese(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            board = asym.SystemBoard(Path(tmp) / "admin_audit.json")
            rid = board.record(
                "涛", "update", "房源 1-2334", "PUT /admin/api/house/houses/1-2334",
                context={
                    "method": "PUT",
                    "path": "/admin/api/house/houses/1-2334",
                    "requestBody": {"fields": {"price": 1100, "layout": "单间", "status": "available"}},
                },
            )
            board.update_record(rid, responseStatus=200, responseOk=True)
            row = board.audit_log(limit=1)[0]
            self.assertIn("涛执行了「修改设置」", row["description"])
            self.assertIn("租金：1100", row["description"])
            self.assertIn("户型：单间", row["description"])
            self.assertIn("结果：HTTP 200，成功", row["description"])
            self.assertEqual(row["requestBody"]["fields"]["price"], 1100)

    def test_external_security_audit_is_not_overwritten_by_long_lived_board(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admin_audit.json"
            board = asym.SystemBoard(path)
            board.record("涛", "login", "后台", "登录成功")

            external = asym.SystemBoard(path)
            external.record(
                "security-watch", "ssh_bruteforce", "服务器安全告警", "10 分钟内 10 次失败",
                context={
                    "event": "ssh_bruteforce",
                    "eventLabel": "SSH 爆破尝试",
                    "ip": "203.0.113.20",
                    "ipLocation": "测试归属地",
                    "count": 10,
                    "source": "/var/log/auth.log",
                },
            )

            # 长驻进程再次写审计前必须重读磁盘，不能用旧内存列表覆盖巡检进程记录。
            board.record("涛", "update", "后台设置", "保存设置")
            rows = board.audit_log()
            actions = [row["action"] for row in rows]
            self.assertIn("ssh_bruteforce", actions)
            self.assertIn("update", actions)
            security_row = next(row for row in rows if row["action"] == "ssh_bruteforce")
            self.assertEqual(security_row["ip"], "203.0.113.20")
            self.assertEqual(security_row["count"], 10)
            self.assertIn("SSH 爆破尝试", security_row["description"])
            self.assertIn("测试归属地", security_row["description"])

    def test_login_and_house_write_are_logged(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        self.addCleanup(store.close)
        store.upsert_house({"roomKey": "1-2334", "roomNo": "2334", "tower": 1,
                            "landlord": "康", "layout": "单间", "price": 1100,
                            "status": "available"}, operator="t")
        admin = type("A", (), {"auth": auth, "sys": asym.SystemBoard(),
                               "meter": None, "house": ahou.HouseConsole(store),
                               "hub": FakeHub({})})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        h = FakeHandler("/admin/api/house/houses/1-2334",
                        {"fields": {"price": 1200}, "notifyScope": "none"}, cookie=cookie)
        aw.route_request(h, "PUT", "/admin/api/house/houses/1-2334", admin)
        rows = admin.sys.audit_log()
        self.assertEqual(rows[0]["action"], "update")
        self.assertEqual(rows[0]["target"], "房源 1-2334")
        self.assertEqual(rows[0]["method"], "PUT")
        self.assertEqual(rows[0]["responseStatus"], 200)
        self.assertTrue(rows[0]["responseOk"])
        self.assertEqual(rows[0]["requestBody"]["fields"]["price"], 1200)
        self.assertTrue(any(x["action"] == "login" for x in rows))
        self.assertFalse(any("1200" in x["detail"] for x in rows))

    def test_write_request_classifies_push_and_backup(self) -> None:
        admin = type("A", (), {"sys": asym.SystemBoard()})()
        aw._audit_write_request(admin, "涛", "POST", "/admin/api/push/users/tk/prefs")
        aw._audit_write_request(admin, "涛", "POST", "/admin/api/backup/create")
        rows = admin.sys.audit_log()
        self.assertEqual(rows[0]["action"], "backup")
        self.assertEqual(rows[1]["target"], "用户推送设置")

    def test_audit_context_persists_and_completes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "admin_audit.json"
            board = asym.SystemBoard(path)
            rid = board.record("涛", "update", "房源 1-2334", "PUT /admin/api/house/houses/1-2334",
                               context={"ip": "203.0.113.10", "method": "PUT",
                                        "path": "/admin/api/house/houses/1-2334",
                                        "userAgent": "iPhone",
                                        "reason": "测试原因",
                                        "durationLabel": "10 分钟",
                                        "requestBody": {"fields": {"price": 1200}}})
            board.update_record(rid, responseStatus=200, responseOk=True, durationMs=18)
            loaded = asym.SystemBoard(path).audit_log(limit=1)[0]
            self.assertEqual(loaded["ip"], "203.0.113.10")
            self.assertEqual(loaded["method"], "PUT")
            self.assertEqual(loaded["requestBody"]["fields"]["price"], 1200)
            self.assertEqual(loaded["responseStatus"], 200)
            self.assertTrue(loaded["responseOk"])
            self.assertEqual(loaded["durationMs"], 18)
            self.assertEqual(loaded["reason"], "测试原因")
            self.assertEqual(loaded["durationLabel"], "10 分钟")
            self.assertIn("原因：测试原因", loaded["description"])

    def test_security_notice_is_readable_and_keeps_all_fields(self) -> None:
        class FakeIpBan:
            def location_for(self, ip):
                return {"location": "中国·上海市·上海·China Unicom Network"}

        hub = FakeHub({})
        admin = type("A", (), {"hub": hub, "ipban": FakeIpBan()})()
        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36 Edg/159.0.0.0")
        item = {
            "ts": "2026-12-28 23:58:56", "actor": "unknown",
            "action": "unauthorized", "target": "后台接口",
            "detail": "GET /admin/api/readonly 未登录或会话已过期",
            "ip": "203.0.113.10", "method": "GET", "path": "/admin/api/readonly",
            "userAgent": ua, "responseStatus": 401, "responseOk": False,
            "responseError": "unauthorized", "requestBody": {},
        }
        res = aw._maybe_notify_security(admin, item)
        self.assertTrue(res["ok"])
        call = hub.system_notice_calls[-1]
        self.assertEqual(call["event"], "admin_unauthorized")
        self.assertIn("后台敏感访问被拦截", call["title"])
        body = call["body"]
        for expected in (
            "请求已拦截（HTTP 401）", "2026-12-28 23:58:56",
            "未登录/未知（unknown）", "203.0.113.10",
            "中国·上海市·上海·China Unicom Network",
            "Windows 电脑 · Edge 159", ua,
            "GET /admin/api/readonly", "未登录或会话已过期", "unauthorized",
            "未授权访问后台接口（admin_unauthorized）", "说明：",
            "日志来源：后台审计",
        ):
            self.assertIn(expected, body)
        self.assertEqual(call["data"]["ipLocation"], "中国·上海市·上海·China Unicom Network")
        self.assertEqual(call["data"]["userAgent"], ua)

        success_item = {
            "ts": "2026-12-28 23:55:00", "actor": "涛",
            "action": "stop", "target": "只读令牌", "detail": "吊销只读令牌",
            "ip": "203.0.113.11", "method": "POST",
            "path": "/admin/api/readonly/tokens/revoke",
            "userAgent": ua, "responseStatus": 200, "responseOk": True,
            "requestBody": {"id": "rk_demo0001"},
        }
        aw._maybe_notify_security(admin, success_item)
        success_call = hub.system_notice_calls[-1]
        self.assertEqual(success_call["event"], "readonly_token_changed")
        self.assertIn("只读令牌已变更", success_call["title"])
        self.assertIn("成功（HTTP 200）", success_call["body"])
        self.assertIn('{"id":"rk_demo0001"}', success_call["body"])
        self.assertIn("POST /admin/api/readonly/tokens/revoke", success_call["body"])

    def test_failed_login_records_ip_ua_and_redacts_password(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            auth = aauth.AdminAuth(tmp)
            hub = FakeHub({})
            admin = type("A", (), {"auth": auth, "sys": asym.SystemBoard(),
                                   "meter": None, "house": None, "hub": hub})()
            h = FakeHandler("/admin/api/login",
                            {"username": "admin", "password": "wrong-password"},
                            headers={"X-Forwarded-For": "203.0.113.10, 10.0.0.1",
                                     "User-Agent": "Mozilla/5.0 MicroMessenger"})
            h.client_address = ("127.0.0.1", 51000)
            aw.route_request(h, "POST", "/admin/api/login", admin)
            self.assertEqual(h.status, 401)
            row = admin.sys.audit_log(limit=1)[0]
            self.assertEqual(row["action"], "login")
            self.assertFalse(row["responseOk"])
            self.assertEqual(row["responseStatus"], 401)
            self.assertEqual(row["ip"], "203.0.113.10")
            self.assertEqual(row["remoteAddr"], "127.0.0.1")
            self.assertIn("MicroMessenger", row["userAgent"])
            self.assertEqual(row["requestBody"]["username"], "admin")
            self.assertEqual(row["requestBody"]["password"], "[REDACTED]")
            self.assertEqual(len(hub.system_notice_calls), 1)
            notice = hub.system_notice_calls[0]
            self.assertEqual(notice["event"], "admin_login_failed")
            self.assertEqual(notice["data"]["ip"], "203.0.113.10")

    def test_sensitive_backup_download_completes_and_notifies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            hub = FakeHub({})
            admin = type("A", (), {"sys": asym.SystemBoard(), "hub": hub})()
            h = FakeHandler("/admin/api/backup/download/house.db", headers={
                "User-Agent": "curl/8.0", "X-Real-IP": "198.51.100.7"})
            h.client_address = ("127.0.0.1", 51001)
            h._admin_ctx = admin
            rid = aw._audit_sensitive_read(
                admin, "涛", "GET", "/admin/api/backup/download/house.db", h)
            self.assertTrue(rid)
            aw._complete_audit(h, 200, {"ok": True})
            row = admin.sys.audit_log(limit=1)[0]
            self.assertEqual(row["action"], "download")
            self.assertEqual(row["target"], "数据库备份")
            self.assertEqual(row["ip"], "198.51.100.7")
            self.assertEqual(row["responseStatus"], 200)
            self.assertEqual(hub.system_notice_calls[0]["event"], "backup_downloaded")


class RouteTests(unittest.TestCase):
    def _admin(self) -> Any:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        meter = amet.MeterConsole(FakeMeterStore({}, {"tenants": {}}, {"enroll_code": "x"}),
                                   FakeHub({}))
        house = ahou.HouseConsole(store)
        return type("A", (), {"auth": auth, "sys": asym.SystemBoard(),
                              "meter": meter, "house": house, "hub": FakeHub({})})()

    def test_static_page(self) -> None:
        h = FakeHandler("/admin/")
        self.assertTrue(aw.route_request(h, "GET", "/admin/", self._admin()))
        self.assertEqual(h.status, 200)

    def test_meta_public_when_unauthenticated(self) -> None:
        h = FakeHandler("/admin/api/meta")
        done = aw.route_request(h, "GET", "/admin/api/meta", self._admin())
        self.assertTrue(done)
        self.assertEqual(h.status, 200)
        doc = h.json_body()
        self.assertFalse(doc["authenticated"])
        self.assertIsNone(doc["username"])
        self.assertFalse(doc["mustChange"])

    def test_post_body_is_read_once_and_cached(self) -> None:
        h = FakeHandler("/admin/api/mahjong/test", {"probe": 1})
        self.assertEqual(aw._read_body(h), {"probe": 1})
        self.assertEqual(aw._read_body(h), {"probe": 1})

    def test_login_then_meta(self) -> None:
        admin = self._admin()
        h = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(h, "POST", "/admin/api/login", admin)
        self.assertEqual(h.status, 200)
        cookie = f"admin_session={h.cookies['admin_session']}"
        h2 = FakeHandler("/admin/api/meta", cookie=cookie)
        aw.route_request(h2, "GET", "/admin/api/meta", admin)
        self.assertEqual(h2.status, 200)
        doc = h2.json_body()
        self.assertTrue(doc["authenticated"])
        self.assertEqual(doc["username"], "admin")
        self.assertTrue(doc["mustChange"])

    def test_house_update_queues_outbox_without_direct_broadcast(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        self.addCleanup(store.close)
        store.upsert_house({"roomKey": "1-2059", "roomNo": "2059", "tower": 1,
                            "landlord": "康", "layout": "单间", "price": 1000,
                            "status": "available"}, operator="t")
        hub = FakeHub({})
        admin = type("A", (), {"auth": auth, "sys": None, "meter": None,
                               "house": ahou.HouseConsole(store), "hub": hub})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        h = FakeHandler("/admin/api/house/houses/1-2059",
                        {"fields": {"price": 1100}, "notifyScope": "all"}, cookie=cookie)
        self.assertTrue(aw.route_request(h, "PUT", "/admin/api/house/houses/1-2059", admin))
        self.assertEqual(h.status, 200)
        self.assertEqual(hub.broadcast_calls, [])       # 后台不再直接广播
        last = store.pending_outbox()[-1]
        self.assertEqual(last["data"]["notifyScope"], "all")  # 只留一条待发事件

    def test_house_create_route_creates_and_rejects_duplicate(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        self.addCleanup(store.close)
        hub = FakeHub({})
        admin = type("A", (), {"auth": auth, "sys": None, "meter": None,
                               "house": ahou.HouseConsole(store), "hub": hub})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        body = {"roomKey": "1-3001", "notifyScope": "none",
                "fields": {"landlord": "康", "layout": "单间", "price": 1000,
                           "status": "available"}}
        h = FakeHandler("/admin/api/house/houses", body, cookie=cookie)
        self.assertTrue(aw.route_request(h, "POST", "/admin/api/house/houses", admin))
        self.assertEqual(h.status, 200)
        self.assertEqual(store.get_house("1-3001")["price"], 1000)
        dup = FakeHandler("/admin/api/house/houses", body, cookie=cookie)
        aw.route_request(dup, "POST", "/admin/api/house/houses", admin)
        self.assertEqual(dup.status, 400)
        self.assertEqual(dup.json_body()["error"], "exists")

    def test_share_revoke_and_enable_routes(self) -> None:
        admin = self._admin()
        sid = int(admin.house.store.share_records_add(
            "1-2059", "wechat", "测试分享", "涛", owner="ownerA")["id"])
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"

        revoke = FakeHandler(f"/admin/api/share-records/{sid}/revoke",
                             {"owner": "ownerA"}, cookie=cookie)
        self.assertTrue(aw.route_request(
            revoke, "POST", f"/admin/api/share-records/{sid}/revoke", admin))
        self.assertEqual(revoke.status, 200)
        self.assertTrue(revoke.json_body()["ok"])
        self.assertTrue(admin.house.store.share_records_list(owner="ownerA")[0]["revoked"])

        enable = FakeHandler(f"/admin/api/share-records/{sid}/enable",
                             {"owner": "ownerA"}, cookie=cookie)
        self.assertTrue(aw.route_request(
            enable, "POST", f"/admin/api/share-records/{sid}/enable", admin))
        self.assertEqual(enable.status, 200)
        self.assertTrue(enable.json_body()["ok"])
        self.assertFalse(admin.house.store.share_records_list(owner="ownerA")[0]["revoked"])

    def test_house_delete_is_permanent_and_restore_is_gone(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        self.addCleanup(store.close)
        store.upsert_house({"roomKey": "1-2059", "roomNo": "2059", "tower": 1,
                            "landlord": "康", "layout": "单间", "price": 1000,
                            "status": "available"}, operator="t")
        hub = FakeHub({})
        admin = type("A", (), {"auth": auth, "sys": None, "meter": None,
                               "house": ahou.HouseConsole(store), "hub": hub})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        before = len(store.pending_outbox(500))
        h = FakeHandler("/admin/api/house/houses/1-2059/delete",
                        {"notifyScope": "none"}, cookie=cookie)
        self.assertTrue(aw.route_request(h, "POST", "/admin/api/house/houses/1-2059/delete", admin))
        self.assertEqual(h.status, 200)
        self.assertIsNone(store.get_house("1-2059"))
        self.assertEqual(hub.broadcast_calls, [])
        self.assertEqual(len(store.pending_outbox(500)), before)
        h2 = FakeHandler("/admin/api/house/houses/1-2059/restore", {}, cookie=cookie)
        self.assertTrue(aw.route_request(h2, "POST", "/admin/api/house/houses/1-2059/restore", admin))
        self.assertEqual(h2.status, 410)
        self.assertEqual(h2.json_body()["error"], "recycle_bin_removed")

    def test_house_media_route_serves_inline_and_range(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        store = hs.HouseStore(Path(tmp.name) / "house.db")
        self.addCleanup(store.close)
        rel = store.media.save_house_media("1-2059", "a.jpg", b"0123456789")
        self.assertEqual(rel, "houses/1-2059/a.jpg")
        admin = type("A", (), {"auth": auth, "sys": None, "meter": None,
                               "house": ahou.HouseConsole(store), "hub": FakeHub({})})()
        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        h = FakeHandler("/admin/api/house/media/1-2059/a.jpg", cookie=cookie)
        self.assertTrue(aw.route_request(h, "GET", "/admin/api/house/media/1-2059/a.jpg", admin))
        self.assertEqual(h.status, 200)
        self.assertEqual(h._buf.getvalue(), b"0123456789")
        self.assertEqual(h.sent.get("Content-Type"), "image/jpeg")
        r = FakeHandler("/admin/api/house/media/1-2059/a.jpg", cookie=cookie,
                        headers={"Range": "bytes=2-4"})
        self.assertTrue(aw.route_request(r, "GET", "/admin/api/house/media/1-2059/a.jpg", admin))
        self.assertEqual(r.status, 206)
        self.assertEqual(r._buf.getvalue(), b"234")
        self.assertEqual(r.sent.get("Content-Range"), "bytes 2-4/10")
        missing = FakeHandler("/admin/api/house/media/1-2059/none.jpg", cookie=cookie)
        self.assertTrue(aw.route_request(missing, "GET", "/admin/api/house/media/1-2059/none.jpg", admin))
        self.assertEqual(missing.status, 404)

    def test_delete_app_user_is_not_misrouted_to_meter_tenant_delete(self) -> None:
        admin = self._admin()
        deleted: list[str] = []

        def delete_user(token: str) -> dict[str, Any]:
            deleted.append(token)
            return {"ok": True, "removedTenants": 1, "revokedTokens": 2}

        admin.push = type("PushStub", (), {"delete_user": staticmethod(delete_user)})()

        login = FakeHandler("/admin/api/login", {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        cookie = f"admin_session={login.cookies['admin_session']}"
        token = "nt_" + "a" * 40
        handler = FakeHandler(f"/admin/api/users/{token}", cookie=cookie)

        self.assertTrue(aw.route_request(
            handler, "DELETE", f"/admin/api/users/{token}", admin))

        self.assertEqual(handler.status, 200)
        self.assertEqual(deleted, [token])
        self.assertEqual(handler.json_body()["removedTenants"], 1)

    def test_non_admin_path_returns_false(self) -> None:
        self.assertFalse(aw.route_request(FakeHandler("/api/meter/health"), "GET",
                                          "/api/meter/health", self._admin()))


class ReminderBoardTests(unittest.TestCase):
    def test_business_and_todo_split(self) -> None:
        now = time.time()
        users = {"tk1": {"username": "涛", "reminders": {"dev1": [
            {"id": "biz-rent-1", "module": "business", "title": "收租提醒",
             "body": "1-101 本月租金", "due_at": now + 3600},
            {"id": "todo-1", "module": "todo", "title": "待办提醒",
             "body": "换门锁", "due_at": now - 10},
        ]}}}
        hub = FakeHub(users)
        pc = apush.PushConsole(hub, None)
        biz = pc.reminder_board("business")
        self.assertTrue(biz["ok"])
        self.assertEqual(biz["summary"]["total"], 1)
        self.assertEqual(biz["summary"]["upcoming"], 1)
        self.assertEqual(biz["items"][0]["title"], "收租提醒")
        todo = pc.reminder_board("todo")
        self.assertEqual(todo["summary"]["total"], 1)
        self.assertEqual(todo["items"][0]["status"], "due")


class PushAdminOnlyTests(unittest.TestCase):
    """b64：后台所有测试推送只发管理员；模板支持逐条测试。"""

    def _build(self, with_admin=True):
        users = {
            "hub-admin": {"username": "涛", "role": "admin",
                          "prefs": {"enabled": True, "modules": {"meter": True}}},
            "hub-normal": {"username": "小李", "role": "user",
                           "prefs": {"enabled": True, "modules": {"meter": True}}},
        }
        if not with_admin:
            users["hub-admin"]["role"] = "user"
        hub = FakeHub(users)
        return hub, apush.PushConsole(hub, None)

    def test_bark_test_ignores_payload_and_only_goes_to_admin(self):
        hub, pc = self._build()
        res = pc.test_bark({"userToken": "hub-normal"})
        self.assertTrue(res["ok"])
        self.assertEqual([c["token"] for c in hub.test_calls], ["hub-admin"])
        self.assertEqual(res["recipients"][0]["username"], "涛")

    def test_wechat_and_wecom_tests_only_go_to_admin(self):
        hub, pc = self._build()
        pc.test_wechat({"userToken": "hub-normal"})
        pc.wecom_test({"touser": "hub-normal"})
        self.assertEqual([c["token"] for c in hub.test_calls],
                         ["hub-admin", "hub-admin"])

    def test_no_admin_does_not_fall_back_to_normal_user(self):
        hub, pc = self._build(with_admin=False)
        res = pc.test_bark({})
        self.assertFalse(res["ok"])
        self.assertEqual(res["error"], "no_admin")
        self.assertEqual(hub.test_calls, [])

    def test_template_test_key_and_channel(self):
        hub, pc = self._build()
        res = pc.test_template({"key": "meter:low", "channel": "wechat"})
        self.assertTrue(res["ok"])
        self.assertEqual(hub.test_calls, [{"token": "hub-admin", "module": "meter",
                                           "event": "low", "channel": "wechat"}])
        self.assertEqual((res["module"], res["event"], res["channel"]),
                         ("meter", "low", "wechat"))

    def test_template_test_rejects_bad_input(self):
        _, pc = self._build()
        self.assertEqual(pc.test_template({"key": "meter"})["error"], "bad_template_key")
        self.assertEqual(pc.test_template({"key": "meter:low", "channel": "sms"})["error"],
                         "bad_channel")

    def test_template_without_channel_is_accepted_for_auto_pick(self):
        hub, pc = self._build()
        res = pc.test_template({"key": "house:新增房源"})
        self.assertTrue(res["ok"])
        # 显式通道为空时由服务端自动挑可达通道；测试假 Hub 固定回报 wecom。
        self.assertEqual(res["channel"], "wecom")
        self.assertEqual(hub.test_calls[-1]["channel"], "")

    def test_delivery_row_has_title_reason_and_actions(self):
        hub = FakeHub({"hub-admin": {
            "username": "涛", "role": "admin",
            "events": [
                {"id": "ev_fail", "module": "house", "type": "新增房源",
                 "title": "新增房源", "at": _recent_delivery_at(30),
                 "status": "user_disabled", "sent": 0, "total": 0, "results": []},
                {"id": "ev_ok", "module": "house", "type": "新增房源",
                 "title": "已送达房源", "at": _recent_delivery_at(25),
                 "status": "sent", "sent": 1, "total": 1,
                 "route": {"used": "robot"}, "robotFinal": "delivered",
                 "results": [{"channel": "robot", "ok": True}]},
            ]}})
        pc = apush.PushConsole(hub, None)
        res = pc.deliveries(100, False, 7)
        self.assertTrue(res["ok"])
        fail = next(r for r in res["rows"] if r["id"] == "ev_fail")
        self.assertEqual(fail["title"], "新增房源")
        self.assertEqual(fail["reason"], "用户推送总开关已关闭")
        self.assertTrue(fail["ref"])
        ok = next(r for r in res["rows"] if r["id"] == "ev_ok")
        self.assertEqual(ok["reason"], "")

    def test_delivery_filters_delivered_and_skipped(self):
        hub = FakeHub({"hub-admin": {
            "username": "涛", "role": "admin",
            "events": [
                {"id": "ev_fail", "module": "house", "type": "新增房源",
                 "title": "失败房源", "at": _recent_delivery_at(30),
                 "status": "user_disabled", "sent": 0, "total": 0, "results": []},
                {"id": "ev_ok", "module": "house", "type": "新增房源",
                 "title": "已送达房源", "at": _recent_delivery_at(25),
                 "status": "sent", "sent": 1, "total": 1,
                 "route": {"used": "robot"}, "robotFinal": "delivered",
                 "results": [{"channel": "robot", "ok": True}]},
                {"id": "ev_fb", "module": "house", "type": "新增房源",
                 "title": "备选送达房源", "at": _recent_delivery_at(24),
                 "status": "sent", "sent": 1, "total": 1,
                 "route": {"used": "wecom"}, "results": [{"channel": "wecom", "ok": True}]},
            ]}})
        pc = apush.PushConsole(hub, None)
        delivered = pc.deliveries(100, False, 7, "delivered")
        self.assertEqual(delivered["total"], 2)
        self.assertEqual(delivered["allTotal"], 3)
        self.assertEqual({r["id"] for r in delivered["rows"]}, {"ev_ok", "ev_fb"})
        skipped = pc.deliveries(100, False, 7, "skipped")
        self.assertEqual(skipped["total"], 1)
        self.assertEqual(skipped["rows"][0]["id"], "ev_fail")
        bad = pc.deliveries(100, True, 7)
        self.assertEqual(bad["total"], 1)

    def test_delivery_module_filter_all_history_and_group_pagination(self):
        old_at = time.strftime("%Y-%m-%d %H:%M:%S",
                               time.localtime(time.time() - 400 * 86400))
        events = []
        for i in range(5):
            events.append({
                "id": f"ev_house_{i}", "module": "house", "type": "新增房源",
                "title": f"房源通知 {i}", "body": f"1-{100+i}",
                "at": _recent_delivery_at(100 - i),
                "status": "sent", "sent": 1, "total": 1,
                "route": {"used": "robot"}, "robotFinal": "delivered",
                "results": [{"channel": "robot", "ok": True}],
            })
        events.append({
            "id": "ev_meter_old", "module": "meter", "type": "low",
            "title": "很早的电表记录", "at": old_at,
            "status": "sent", "sent": 1, "total": 1,
            "route": {"used": "robot"}, "robotFinal": "delivered",
            "results": [{"channel": "robot", "ok": True}],
        })
        hub = FakeHub({"hub-admin": {"username": "涛", "role": "admin", "events": events}})
        pc = apush.PushConsole(hub, None)

        page1 = pc.deliveries(page=1, page_size=2)
        self.assertEqual(page1["groupTotal"], 6)
        self.assertEqual(page1["pages"], 3)
        self.assertEqual(len(page1["groups"]), 2)
        self.assertEqual(page1["page"], 1)

        page3 = pc.deliveries(page=3, page_size=2)
        self.assertEqual(len(page3["groups"]), 2)
        self.assertEqual(page3["groups"][0]["title"], "房源通知 0")

        meter = pc.deliveries(module_filter="meter")
        self.assertEqual(meter["total"], 1)
        self.assertEqual(meter["groups"][0]["title"], "很早的电表记录")

    def test_delete_and_resend_failed_delivery(self):
        hub = FakeHub({"hub-admin": {
            "username": "涛", "role": "admin",
            "events": [{"id": "ev_fail", "module": "house", "type": "新增房源",
                        "title": "新增房源", "body": "1-101", "at": _recent_delivery_at(30),
                        "status": "user_disabled", "sent": 0, "total": 0,
                        "results": [], "data": {"roomKey": "1-101"}}],
        }})
        pc = apush.PushConsole(hub, None)
        row = pc.deliveries(100, False, 7)["rows"][0]
        resend = pc.resend_delivery({"ref": row["ref"]})
        self.assertTrue(resend["ok"])
        self.assertEqual(hub.dispatch_calls[-1]["user"], "hub-admin")
        self.assertEqual(hub.dispatch_calls[-1]["module"], "house")
        deleted = pc.delete_delivery({"ref": row["ref"]})
        self.assertTrue(deleted["ok"])
        self.assertEqual(hub.users["hub-admin"]["events"], [])

    def test_set_user_writes_push_permission_not_bark_switch(self):
        hub, pc = self._build()
        calls = []
        hub.set_prefs = lambda token, **kw: (calls.append((token, kw)) or ({"ok": True}, None))
        res = pc.set_user("hub-normal", push_enabled=False)
        self.assertTrue(res["ok"])
        self.assertEqual(calls[0][0], "hub-normal")
        self.assertIs(calls[0][1].get("push_enabled"), False)
        self.assertNotIn("enabled", calls[0][1])


class UserListMergeTests(unittest.TestCase):
    """纯 App 租户不能在“全部用户”里重复出现，也不能在 Bark 通道里假移除。"""

    def _build(self):
        tenants = {
            "tenant-pc-8f32de1d2effe417e4022dce2385cac9ce11f489aa6ddd3e": {
                "username": "PC端", "device": "Windows", "enabled": False,
                "house_access": True, "notify_user_token": "",
                "created_at": "2026-12-04T13:22:01+0800",
                "updated_at": "2026-12-04T13:22:01+0800",
            },
        }
        meter = type("M", (), {"store": FakeMeterStore(tenants, {"tenants": {}}, {})})()
        hub = FakeHub({})
        return hub, apush.PushConsole(hub, meter), tenants

    def test_overview_returns_four_channel_modules(self):
        _, pc, _ = self._build()
        doc = pc.overview()
        self.assertEqual(set(doc["channelModules"]), {"bark", "wechat", "wecom", "robot"})
        for ch in ("bark", "wechat", "wecom", "robot"):
            self.assertEqual(set(doc["channelModules"][ch]),
                             {"system", "meter", "house", "todo", "business"})
            self.assertTrue(all(doc["channelModules"][ch].values()))

    def test_tenant_only_user_is_marked_unbound_and_listed_once(self):
        _, pc, _ = self._build()
        doc = pc.overview()
        rows = [x for x in doc["users"] if x["username"] == "PC端"]
        self.assertEqual(len(rows), 1)
        self.assertFalse(rows[0]["notifyBound"])
        self.assertEqual(rows[0]["tokenMasked"], apush._mask(
            "tenant-pc-8f32de1d2effe417e4022dce2385cac9ce11f489aa6ddd3e"))
        self.assertEqual(rows[0]["tenantTokenMasked"], rows[0]["tokenMasked"])
        self.assertEqual(rows[0]["devicesCount"], 0)
        self.assertEqual(doc["summary"]["devices"], 0)

    def test_remove_bark_user_on_tenant_only_is_idempotent(self):
        hub, pc, tenants = self._build()
        res = pc.remove_bark_user("tenant-pc-8f32de1d2effe417e4022dce2385cac9ce11f489aa6ddd3e")
        self.assertTrue(res["ok"])
        self.assertEqual(res["removed"], 0)
        self.assertIn("tenant-pc-8f32de1d2effe417e4022dce2385cac9ce11f489aa6ddd3e", tenants)
        self.assertFalse(hub.users)

    def test_remove_bark_user_still_clears_real_devices(self):
        hub = FakeHub({"hub-1": {"username": "涛", "devices": [{"device_id": "d1"}]}})
        pc = apush.PushConsole(hub, None)
        res = pc.remove_bark_user("hub-1")
        self.assertTrue(res["ok"])
        self.assertEqual(hub.users["hub-1"]["devices"], [])

    def test_unknown_bark_user_still_rejected(self):
        _, pc, _ = self._build()
        self.assertFalse(pc.remove_bark_user("nope")["ok"])

    def test_overview_with_delivery_event_keeps_at_and_sent(self):
        """回归：概览遍历用户投递事件时不能引用未定义的 at/sent，否则整页 500。"""
        delivered_at = _recent_delivery_at(20)
        hub = FakeHub({"hub-1": {
            "username": "涛", "role": "admin", "devices": [],
            "events": [{
                "module": "meter", "status": "sent", "title": "低电量提醒",
                "at": delivered_at, "sent": 1, "total": 1,
                "route": {"used": "bark"},
                "results": [{"channel": "bark", "ok": True}],
            }],
        }})
        pc = apush.PushConsole(hub, None)
        doc = pc.overview()
        self.assertTrue(doc["ok"])
        row = doc["users"][0]
        self.assertEqual(row["lastDelivery"]["meter"]["at"], delivered_at)
        self.assertEqual(row["lastDelivery"]["meter"]["sent"], 1)
        self.assertEqual(doc["delivery"]["bad"], 0)
        self.assertEqual(doc["delivery"]["total"], 1)


class MeterDetailRoomTests(unittest.TestCase):
    """b64：后台电表明细的自动房号、最后抄表时间和手动改房号。"""

    def setUp(self):
        tenants = {
            "tok_room": {
                "enabled": True, "device": "iPhone-房号",
                "settings": {"openId": "oid", "lowThreshold": 30,
                             "pollIntervalSeconds": 3600, "pollMode": "fixed",
                             "fixedPollTime": "08:30"},
                "meters": [{"uid": "011064", "room": ""},
                           {"uid": "012334", "room": "1座2334上"}],
                "notify_user_token": "hub-room",
            },
        }
        state = {"tenants": {"tok_room": {"meters": {
            "011064": {"shengyu": 5, "leiji": 30, "zhuangtai": "正常",
                       "shijian": "2026-11-30 10:20:00"},
            "012334": {"shengyu": 50, "leiji": 80, "zhuangtai": "正常",
                       "shijian": "2026-11-30 11:00:00"},
        }}}}
        self.store = FakeMeterStore(tenants, state, {})
        self.hub = FakeHub({"hub-room": {"username": "涛"}})
        self.mc = amet.MeterConsole(self.store, self.hub)

    def test_detail_auto_room_and_last_read(self):
        t = self.mc.tenants()["tenants"][0]
        row = next(m for m in t["meters"] if m["uid"] == "011064")
        self.assertEqual(row["roomAuto"], "1座1043A")
        self.assertEqual(row["room"], "1座1043A")
        self.assertEqual(row["roomSource"], "auto")
        self.assertEqual(row["lastReadAt"], "2026-11-30 10:20:00")
        manual = next(m for m in t["meters"] if m["uid"] == "012334")
        self.assertEqual(manual["room"], "1座2334上")
        self.assertEqual(manual["roomManual"], "1座2334上")
        self.assertEqual(manual["roomSource"], "manual")

    def test_settings_expose_poll_mode(self):
        s = self.mc.tenants()["tenants"][0]["settings"]
        self.assertEqual(s["pollMode"], "fixed")
        self.assertEqual(s["fixedPollTime"], "08:30")

    def test_set_room_manual_and_clear(self):
        res = self.mc.set_meter_room("tok_room", "011064", "1座1043A手改")
        self.assertTrue(res["ok"])
        self.assertEqual(res["roomManual"], "1座1043A手改")
        self.assertEqual(res["room"], "1座1043A手改")
        res2 = self.mc.set_meter_room("tok_room", "011064", "")
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["roomManual"], "")
        self.assertEqual(res2["room"], "1座1043A")
        self.assertEqual(res2["roomSource"], "auto")

    def test_set_room_uid_is_cleared(self):
        res = self.mc.set_meter_room("tok_room", "011064", "011064")
        self.assertTrue(res["ok"])
        self.assertEqual(res["roomManual"], "")
        self.assertEqual(res["room"], "1座1043A")


class MeterLibraryAdminTests(unittest.TestCase):
    """后台“电表监控 → 总库/充值记录”的读写与补发。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        tenants = {
            "tok_a": {"enabled": True, "username": "涛", "notify_user_token": "hub_a",
                      "meters": [{"uid": "012348", "room": ""}]},
            "tok_b": {"enabled": True, "username": "康", "notify_user_token": "hub_b",
                      "meters": [{"uid": "012348", "room": ""}]},
        }
        self.store = FakeMeterStore(tenants, {"tenants": {}}, {})
        self.hub = FakeHub({"hub_a": {"username": "涛"}, "hub_b": {"username": "康"}})
        import meter_library as mlib  # noqa: E402
        self.lib = mlib.MeterLibrary(self.tmp.name + "/lib.db", self.store, self.hub)
        self.mc = amet.MeterConsole(self.store, self.hub, library=self.lib)

    def test_manual_recharge_and_meter_ledger(self):
        today = time.strftime("%Y-%m-%d %H:%M:%S")
        ten_days_ago = time.strftime(
            "%Y-%m-%d %H:%M:%S", time.localtime(time.time() - 10 * 86400))
        r1 = self.mc.manual_recharge({"uid": "012348", "amount": 100,
                                      "orderNo": "MAN-1", "paidAt": today,
                                      "push": False})
        r2 = self.mc.manual_recharge({"uid": "012348", "amount": 200,
                                      "orderNo": "MAN-2", "paidAt": ten_days_ago,
                                      "push": False})
        self.assertTrue(r1["ok"] and r2["ok"])
        self.assertEqual(self.hub.dispatch_calls, [])
        ledger = self.mc.meter_recharges("012348")
        self.assertTrue(ledger["ok"])
        self.assertEqual(ledger["room"], "1座2348")
        self.assertEqual(ledger["count"], 2)
        self.assertEqual(ledger["amount"], 300)
        self.assertEqual(len(ledger["rows"]), 2)
        stats = self.mc.recharge_stats(days=365)
        self.assertEqual(stats["total"]["count"], 2)
        self.assertEqual(stats["total"]["amount"], 300)
        self.assertTrue(any(x["date"] == today[:10] and x["amount"] == 100
                            for x in stats["daily"]))
        bad = self.mc.manual_recharge({"uid": "012348", "amount": 99})
        self.assertFalse(bad["ok"])
        missing = self.mc.manual_recharge({"uid": "999999", "amount": 100})
        self.assertFalse(missing["ok"])

    def test_summary_and_master_search(self):
        summary = self.mc.library_summary()
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["count"], 1654)
        self.assertEqual(summary["towers"]["1座"], 1216)
        self.assertEqual(summary["towers"]["2座"], 438)
        self.assertEqual(summary["special"], 31)
        res = self.mc.library_master(q="012348")
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["rows"][0]["room"], "1座2348")
        self.assertIn("lastCheckResult", res["rows"][0])
        self.assertEqual(res["rows"][0]["lastCheckResult"], "—")
        page = self.mc.library_master(page=1, limit=500)
        self.assertEqual(page["currentFloor"]["label"], "1座4楼")
        self.assertEqual(page["total"], 64)

    def test_delete_recharge_removes_row_and_pushes(self):
        r = self.mc.manual_recharge({"uid": "012348", "amount": 100,
                                     "orderNo": "DEL-1", "paidAt": "2026-12-11 10:00:00",
                                     "push": False})
        self.assertTrue(r["ok"])
        rec = self.mc.recharges(q="DEL-1")
        self.assertEqual(rec["total"], 1)
        self.assertEqual(rec["rows"][0]["sourceName"], "后台补录")
        rid = rec["rows"][0]["id"]
        res = self.mc.delete_recharge(rid)
        self.assertTrue(res["ok"])
        self.assertEqual(self.mc.recharges(q="DEL-1")["total"], 0)
        self.assertFalse(self.mc.delete_recharge(rid)["ok"])

    def test_master_runtime_defaults_to_unmonitored(self):
        res = self.mc.library_master(q="012348")
        self.assertTrue(res["ok"])
        self.assertEqual(res["rows"][0]["status"], "未监控")
        self.assertEqual(res["rows"][0]["lastReadAt"], "—")

    def test_simulate_default_no_push_and_push_both_users(self):
        r = self.mc.simulate_recharge({"uid": "012348", "amount": 100,
                                        "orderNo": "SIM-ADMIN-1"})
        self.assertTrue(r["ok"])
        self.assertFalse(r["queued"])
        self.assertEqual(self.hub.dispatch_calls, [])
        r2 = self.mc.simulate_recharge({"uid": "012348", "amount": 100,
                                         "orderNo": "SIM-ADMIN-2", "push": True})
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["queued"])
        # report 是异步线程推送，等它落库后再断言
        time.sleep(0.5)
        self.assertEqual({c["user"] for c in self.hub.dispatch_calls}, {"hub_a", "hub_b"})
        recs = self.mc.recharges(q="SIM-ADMIN-2")
        self.assertEqual(recs["total"], 1)
        pushes = self.mc.recharge_pushes(recs["rows"][0]["id"])
        self.assertEqual(len(pushes["pushes"]), 2)
        rep = self.mc.repush_recharge(recs["rows"][0]["id"])
        self.assertEqual(rep["sent"], 2)


class FakeEmptyHouse:
    def __init__(self) -> None:
        self.start_kwargs: dict[str, Any] | None = None
        self.progress_kwargs: dict[str, Any] | None = None
        self.pdf_calls: list[str] = []

    def status(self, report_limit: int = 10) -> dict[str, Any]:
        return {"ok": True, "task": None, "reports": [], "settings": {}}

    def start(self, payload: dict[str, Any] | None = None, *,
              operator: str = "", trigger: str = "manual") -> dict[str, Any]:
        self.start_kwargs = {"payload": payload, "operator": operator,
                            "trigger": trigger}
        return {"ok": True, "task": {"id": "t1"}}

    def pause(self) -> dict[str, Any]:
        return {"ok": True}

    def resume(self) -> dict[str, Any]:
        return {"ok": True}

    def stop(self) -> dict[str, Any]:
        return {"ok": True}

    def save_settings(self, body: dict[str, Any]) -> dict[str, Any]:
        return {"ok": True, "settings": body}

    def progress(self, **kwargs: Any) -> dict[str, Any]:
        self.progress_kwargs = kwargs
        return {"ok": True, "task": None, "counts": {}, "items": []}

    def report(self, rid: str) -> dict[str, Any]:
        if rid == "missing":
            return {"ok": False, "error": "report_not_found"}
        return {"ok": True, "report": {"id": rid, "rows": [], "summary": {}}}

    def report_pdf(self, rid: str) -> bytes | None:
        self.pdf_calls.append(rid)
        if rid == "missing":
            return None
        return b"%PDF-1.4 fake-bytes"


class EmptyHouseRouteTests(unittest.TestCase):
    def _login(self, empty: FakeEmptyHouse):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        auth = aauth.AdminAuth(tmp.name)
        admin = type("A", (), {"auth": auth, "sys": None, "empty": empty})()
        login = FakeHandler("/admin/api/login",
                            {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", admin)
        self.assertEqual(login.status, 200)
        cookie = f"admin_session={login.cookies['admin_session']}"
        return admin, cookie

    def test_start_passes_login_username_as_operator(self) -> None:
        empty = FakeEmptyHouse()
        admin, cookie = self._login(empty)
        h = FakeHandler("/admin/api/meter/empty/start", {"mode": "all"},
                        cookie=cookie)
        aw.route_request(h, "POST", "/admin/api/meter/empty/start", admin)
        self.assertEqual(h.status, 200)
        self.assertEqual(empty.start_kwargs["operator"], "admin")
        self.assertEqual(empty.start_kwargs["trigger"], "manual")
        self.assertEqual(empty.start_kwargs["payload"], {"mode": "all"})

    def test_progress_route(self) -> None:
        empty = FakeEmptyHouse()
        admin, cookie = self._login(empty)
        h = FakeHandler("/admin/api/meter/empty/progress", cookie=cookie)
        aw.route_request(h, "GET", "/admin/api/meter/empty/progress", admin)
        self.assertEqual(h.status, 200)
        self.assertTrue(h.json_body()["ok"])
        self.assertIn("status_filter", empty.progress_kwargs)

    def test_report_pdf_download_and_json(self) -> None:
        empty = FakeEmptyHouse()
        admin, cookie = self._login(empty)
        pdf_h = FakeHandler("/admin/api/meter/empty/report/r-1/pdf", cookie=cookie)
        aw.route_request(pdf_h, "GET",
                         "/admin/api/meter/empty/report/r-1/pdf", admin)
        self.assertEqual(pdf_h.status, 200)
        self.assertEqual(pdf_h.sent.get("Content-Type"), "application/pdf")
        self.assertIn(".pdf", pdf_h.sent.get("Content-Disposition", ""))
        self.assertTrue(pdf_h.wfile.getvalue().startswith(b"%PDF"))

        missing = FakeHandler("/admin/api/meter/empty/report/missing/pdf",
                              cookie=cookie)
        aw.route_request(missing, "GET",
                         "/admin/api/meter/empty/report/missing/pdf", admin)
        self.assertEqual(missing.status, 404)

        json_h = FakeHandler("/admin/api/meter/empty/report/r-1", cookie=cookie)
        aw.route_request(json_h, "GET",
                         "/admin/api/meter/empty/report/r-1", admin)
        self.assertEqual(json_h.status, 200)
        self.assertEqual(json_h.json_body()["report"]["id"], "r-1")


class AdminStaticMobileScrollTests(unittest.TestCase):
    def test_empty_house_report_sheet_scrolls_as_whole_on_mobile(self) -> None:
        css = (HERE / "admin_static" / "src" / "admin.css").read_text(encoding="utf-8")
        built = (HERE / "admin_static" / "index.html").read_text(encoding="utf-8")
        mobile_section = css.split("/* ===== 手机端收口", 1)[1]

        self.assertRegex(
            mobile_section,
            r"\.modal \.box\.wide\.eh-fit\{[^}]*overflow-y:auto",
        )
        self.assertRegex(
            mobile_section,
            r"\.modal \.box\.wide\.eh-fit>\.table-wrap\{[^}]*max-height:none",
        )
        # 构建产物必须包含同一修复，避免只改源码忘记 build。
        self.assertIn("overflow-y:auto", built)
        self.assertIn(".modal .box.wide.eh-fit>.table-wrap", built)

    def test_account_meter_detail_has_library_recharge_entry(self) -> None:
        source = (HERE / "admin_static" / "src" / "meter.js").read_text(encoding="utf-8")
        core = (HERE / "admin_static" / "src" / "core.js").read_text(encoding="utf-8")
        css = (HERE / "admin_static" / "src" / "admin.css").read_text(encoding="utf-8")
        built = (HERE / "admin_static" / "index.html").read_text(encoding="utf-8")

        self.assertIn("box.scrollTop=0", core)
        self.assertIn("meterMeterRecords('${esc(m.uid)}',${i})", source)
        self.assertIn("async function meterMeterRecords(uid,accountIndex=null)", source)
        self.assertIn("meterDetail(${accountIndex})", source)
        self.assertIn("null,true,false,true", source)
        self.assertNotIn('<div class="table-wrap" style="max-height:420px">', source)
        self.assertIn(".modal .box.wide.fill", css)
        self.assertIn("meterMeterRecords('", built)
        self.assertIn("METER_RECHARGE_RETURN", built)
        self.assertIn("scrollTop=0", built)

    def test_share_enable_action_is_built_into_admin_page(self) -> None:
        source = (HERE / "admin_static" / "src" / "ops.js").read_text(encoding="utf-8")
        built = (HERE / "admin_static" / "index.html").read_text(encoding="utf-8")

        self.assertIn("async function enableInsightShare(id)", source)
        self.assertIn("/enable", source)
        self.assertIn("重新启用", source)
        self.assertIn("enableInsightShare", built)


class DeliveryResendTests(unittest.TestCase):
    """补发闭环：原事件回写 resends，列表按补发新事件的最新状态派生结果。"""

    def _console_with_failed(self):
        hub = FakeHub({"hub-admin": {
            "username": "涛", "role": "admin",
            "events": [{
                "id": "ev_fail", "module": "house", "type": "新增房源",
                "title": "新增房源", "body": "1-2334",
                "at": _recent_delivery_at(30),
                "status": "failed", "sent": 0, "total": 0, "results": [],
            }]}})
        return hub, apush.PushConsole(hub, None)

    def _fail_ref(self) -> str:
        return apush._delivery_ref("hub-admin", "ev_fail")

    def _append_new_event(self, hub, event_id, status, sent, total, results=None):
        hub.users["hub-admin"]["events"].append({
            "id": event_id, "module": "house", "type": "新增房源",
            "title": "新增房源", "body": "1-2334",
            "at": _recent_delivery_at(1),
            "status": status, "sent": sent, "total": total,
            "results": results or [],
        })

    def test_resend_links_new_event_and_marks_failed(self):
        hub, pc = self._console_with_failed()

        def fake_dispatch(*a, **k):
            return {"ok": True, "sent": 0, "total": 0, "robotOk": True,
                    "robotId": "q-1", "event_id": "ev_new"}

        hub.dispatch = fake_dispatch
        r = pc.resend_delivery({"ref": self._fail_ref()}, actor="涛")
        self.assertTrue(r["ok"])
        self.assertEqual(r["resend"]["newEventId"], "ev_new")
        self.assertEqual(hub.users["hub-admin"]["events"][0]["resends"][0]["by"], "涛")
        # 补发产生的新事件最终仍失败（机器人未送达）。
        self._append_new_event(hub, "ev_new", "failed", 0, 0)
        res = pc.deliveries(100, False, 7)
        row = next(x for x in res["rows"] if x["id"] == "ev_fail")
        self.assertEqual(row["resend"]["state"], "failed")
        group = next(g for g in res["groups"]
                     if self._fail_ref() in (g.get("refs") or []))
        self.assertEqual(group["resend"]["state"], "failed")

    def test_resend_new_event_sent_marks_ok(self):
        hub, pc = self._console_with_failed()
        hub.dispatch = lambda *a, **k: {
            "ok": True, "sent": 1, "total": 1, "event_id": "ev_ok"}
        pc.resend_delivery({"ref": self._fail_ref()})
        self._append_new_event(hub, "ev_ok", "sent", 1, 1,
                               [{"channel": "bark", "ok": True}])
        res = pc.deliveries(100, False, 7)
        row = next(x for x in res["rows"] if x["id"] == "ev_fail")
        self.assertEqual(row["resend"]["state"], "ok")

    def test_resend_without_new_event_uses_sync_and_exception(self):
        # FakeHub 默认 dispatch 同步成功但不返回 event_id：按同步结果判成功。
        hub, pc = self._console_with_failed()
        r = pc.resend_delivery({"ref": self._fail_ref()})
        self.assertTrue(r["ok"])
        res = pc.deliveries(100, False, 7)
        row = next(x for x in res["rows"] if x["id"] == "ev_fail")
        self.assertEqual(row["resend"]["state"], "ok")

        # dispatch 抛异常：补发失败也回写，列表派生“补发仍失败”。
        hub2, pc2 = self._console_with_failed()

        def boom(*a, **k):
            raise RuntimeError("boom")

        hub2.dispatch = boom
        r2 = pc2.resend_delivery({"ref": self._fail_ref()})
        self.assertFalse(r2["ok"])
        self.assertFalse(r2["resend"]["ok"])
        res2 = pc2.deliveries(100, False, 7)
        row2 = next(x for x in res2["rows"] if x["id"] == "ev_fail")
        self.assertEqual(row2["resend"]["state"], "failed")


class RobotQueueRouteTests(unittest.TestCase):
    """后台机器人队列管理路由：筛选查询 + 作废/删除/清理 + 鉴权与审计。"""

    def setUp(self) -> None:
        import wechat_robot as wr
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.auth = aauth.AdminAuth(self.tmp.name)
        self.sys = asym.SystemBoard()
        self.q = wr.RobotQueue(Path(self.tmp.name) / "robot_queue.json",
                               token="test-token", codes=["9823"])
        # 与队列单测一致：补上默认目标群，避免 pull 的“无目标群直接终结”兜底干扰 claimed 构造。
        self.q.group_provider = lambda: "test@chatroom"
        self.hub = FakeHub({})
        self.push = apush.PushConsole(self.hub, None)
        self.admin = type("A", (), {
            "auth": self.auth, "sys": self.sys, "robot": self.q,
            "push": self.push, "hub": self.hub,
        })()
        login = FakeHandler("/admin/api/login",
                           {"username": "admin", "password": "admin"})
        aw.route_request(login, "POST", "/admin/api/login", self.admin)
        self.assertEqual(login.status, 200)
        self.cookie = f"admin_session={login.cookies['admin_session']}"

    def _call(self, path_with_query: str, method: str = "GET", body=None):
        from urllib.parse import urlsplit
        route_path = urlsplit(path_with_query).path
        h = FakeHandler(path_with_query, body, cookie=self.cookie)
        done = aw.route_request(h, method, route_path, self.admin)
        return h, done

    def test_queue_list_filter_and_counts(self) -> None:
        self.q.enqueue("house", "x", "在途消息", "b")
        h, done = self._call("/admin/api/robot/queue?page=1&pageSize=10&active=1")
        self.assertTrue(done)
        self.assertEqual(h.status, 200)
        doc = h.json_body()
        self.assertTrue(doc["ok"])
        self.assertEqual(doc["active"], 1)
        self.assertEqual(doc["total"], 1)
        self.assertEqual(len(doc["items"]), 1)

    def test_cancel_delete_clear_routes_and_audit(self) -> None:
        eid = self.q.enqueue("house", "x", "卡死消息", "b")
        self.q.pull(0, 10)  # 进入 claimed
        h, _ = self._call("/admin/api/robot/queue/cancel", "POST", {"id": eid})
        self.assertEqual(h.status, 200)
        self.assertTrue(h.json_body()["ok"])
        self.assertEqual(self.q.item(eid)["status"], "cancelled")

        h, _ = self._call("/admin/api/robot/queue/delete", "POST", {"id": eid})
        self.assertEqual(h.status, 200)
        self.assertTrue(h.json_body()["ok"])
        self.assertIsNone(self.q.item(eid))

        eid2 = self.q.enqueue("house", "x", "已送达", "b")
        self.q.pull(0, 10)
        self.q.ack([eid2])
        h, _ = self._call("/admin/api/robot/queue/clear-terminal", "POST", {})
        self.assertEqual(h.status, 200)
        self.assertEqual(h.json_body()["removed"], 1)

        actions = [r.get("action") for r in self.sys.audit_log(limit=100)]
        self.assertIn("robot.queue_cancel", actions)
        self.assertIn("robot.queue_delete", actions)
        self.assertIn("robot.queue_clear", actions)

    def test_queue_requires_auth(self) -> None:
        h = FakeHandler("/admin/api/robot/queue")
        aw.route_request(h, "GET", "/admin/api/robot/queue", self.admin)
        self.assertEqual(h.status, 401)


class WeComRemovalListTests(unittest.TestCase):
    def setUp(self) -> None:
        import notify_hub as nh
        self.tmp = tempfile.TemporaryDirectory()
        self.hub = nh.HubRuntime(Path(self.tmp.name) / "notify.json")
        self.push = apush.PushConsole(self.hub, None)
        view, err = self.hub.provision_meter_tenant_user("meter-token", "房东")
        self.assertIsNone(err)
        self.token = view["token"]

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_removed_wecom_user_disappears_from_admin_list(self) -> None:
        self.assertEqual(self.push.wecom_info()["users"], [])

        saved = self.push.set_wecom_user(self.token, {
            "enabled": True,
            "userId": "LandlordWx",
            "modules": {"meter": True},
        })
        self.assertTrue(saved["enabled"])
        self.assertEqual(len(self.push.wecom_info()["users"]), 1)

        removed = self.push.remove_wecom_user(self.token)
        self.assertTrue(removed["ok"])
        self.assertTrue(removed["removed"])
        self.assertEqual(self.push.wecom_info()["users"], [])

    def test_robot_remove_wrapper_clears_robot_access(self) -> None:
        result = self.push.remove_robot({"userToken": self.token})
        self.assertTrue(result["ok"])
        self.assertTrue(result["removed"])
        self.assertEqual(self.push.robot_info()["users"], [])

    def test_meter_placeholder_name_falls_back_to_wecom_nickname(self) -> None:
        self.hub.set_wecom(self.token, {
            "enabled": True,
            "userId": "LandlordWx",
            "nickname": "AA米兰公馆梁涛",
            "modules": {"meter": True},
        })

        row = next(x for x in self.push.overview()["users"]
                   if x["userToken"] == self.token)
        self.assertEqual(row["username"], "AA米兰公馆梁涛")
        self.assertTrue(row["accountName"].startswith("meter_"))

    def test_delivery_row_uses_resolved_meter_name(self) -> None:
        self.hub.set_wecom(self.token, {
            "enabled": True,
            "userId": "LandlordWx",
            "nickname": "AA米兰公馆梁涛",
            "modules": {"meter": True},
        })
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        with self.hub.store.lock:
            doc = self.hub.store.doc()
            doc["users"][self.token]["events"] = [{
                "id": "ev-meter-name",
                "module": "meter",
                "type": "low_balance",
                "title": "低电量提醒",
                "at": now,
                "status": "sent",
                "sent": 1,
                "total": 1,
            }]
            self.hub.store.save(doc)

        row = self.push.deliveries()["rows"][0]
        self.assertEqual(row["username"], "AA米兰公馆梁涛")
        self.assertTrue(row["accountName"].startswith("meter_"))


if __name__ == "__main__":
    unittest.main()
