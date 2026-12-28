#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""notify-hub 离线单元测试：python3 -m unittest -v test_notify_hub"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import notify_hub as nh  # noqa: E402
import wechat_robot as wr  # noqa: E402

KEY_A = "aaaaaaaaaaaaaaaaaaaaaa"   # 22 位 base62，模拟 Bark device key
KEY_B = "bbbbbbbbbbbbbbbbbbbbbb"
KEY_C = "cccccccccccccccccccccc"


class FakeSender:
    """记录所有投递但不发真实网络。"""
    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []

    def __call__(self, base: str, key: str, payload: dict, timeout: float = 8.0):
        self.calls.append((base, key, payload))
        return True, 200, {"code": 200}

    def keys(self) -> list[str]:
        return [k for _, k, _ in self.calls]


def make_hub(sender: FakeSender | None = None, config: dict | None = None):
    tmp = tempfile.TemporaryDirectory()
    sender = sender or FakeSender()
    cfg = {"enroll_code": "123456", "bark_base": "http://bark.local",
           "device_interval_seconds": 0}
    if config:
        cfg.update(config)
    hub = nh.HubRuntime(os.path.join(tmp.name, "notify.json"), config=cfg, sender=sender)
    # 旧用例覆盖“显式/旧多通道”行为；统一主备订阅由 TestSubscriptions 单独开启验证。
    hub.set_admin_settings({"subscriptions": {"enabled": False}})
    return tmp, hub, sender


class TestParseBarkKey(unittest.TestCase):
    def test_plain_key(self):
        self.assertEqual(nh.parse_bark_key(KEY_A), KEY_A)

    def test_full_push_url(self):
        url = f"http://114.132.93.85:8081/{KEY_A}/%E6%A0%87%E9%A2%98/%E6%AD%A3%E6%96%87"
        self.assertEqual(nh.parse_bark_key(url), KEY_A)

    def test_host_key_title_without_scheme(self):
        self.assertEqual(nh.parse_bark_key(f"114.132.93.85:8081/{KEY_B}/标题/正文"), KEY_B)

    def test_url_inside_text(self):
        self.assertEqual(nh.parse_bark_key(f"复制 Bark 链接 https://api.day.app/{KEY_C} 查看"), KEY_C)

    def test_invalid(self):
        self.assertEqual(nh.parse_bark_key("push"), "")
        self.assertEqual(nh.parse_bark_key("abc"), "")
        self.assertEqual(nh.parse_bark_key(""), "")


class TestRegisterAndProfile(unittest.TestCase):
    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()

    def tearDown(self):
        self.tmp.cleanup()

    def test_code_and_key_validation(self):
        view, err = self.hub.register(code="000000", username="涛", bark_key=KEY_A)
        self.assertIsNone(view)
        self.assertEqual(err, "invalid_code")

        view, err = self.hub.register(code="123456", username="涛", bark_key="不是key")
        self.assertIsNone(view)
        self.assertEqual(err, "invalid_bark_key")

    def test_register_ok_and_masked(self):
        view, err = self.hub.register(code="123456", username="涛", bark_key=KEY_A,
                                      device_name="我的 iPhone")
        self.assertIsNone(err)
        self.assertTrue(view["token"].startswith("nt_"))
        self.assertEqual(view["username"], "涛")
        self.assertEqual(view["devicesCount"], 1)
        dev = view["devices"][0]
        self.assertIn("…", dev["keyMasked"])
        self.assertNotIn(KEY_A, str(view))   # 出参不得含完整 key

        me = self.hub.public_view(self.hub.store.get_user(view["token"]))
        self.assertEqual(me["devices"][0]["name"], "我的 iPhone")
        self.assertEqual(me["role"], "normal")
        doc = self.hub.store.doc()
        doc["users"][view["token"]]["role"] = "admin"
        self.hub.store.save(doc)
        self.assertEqual(
            self.hub.public_view(self.hub.store.get_user(view["token"]))["role"],
            "admin")

    def test_source_device_mapping_for_single_device(self):
        view, err = self.hub.register(code="123456", username="涛", bark_key=KEY_A,
                                      device_name="我的 iPhone")
        self.assertIsNone(err)
        token = view["token"]
        # 已绑定旧账号没有 source；带 token + source 调一次 register 即补上
        view2, err2 = self.hub.register(token=token, source_device_id="dev_abc123")
        self.assertIsNone(err2)
        dev = view2["devices"][0]
        self.assertEqual(dev.get("sourceDeviceId"), "dev_abc123")

    def test_source_mapping_does_not_guess_between_two_unnamed_devices(self):
        v1, _ = self.hub.register(code="123456", username="涛", bark_key=KEY_A,
                                  device_name="我的 iPhone")
        t1 = v1["token"]
        self.hub.register(token=t1, bark_key=KEY_B, device_name="我的 iPhone")
        v2, err = self.hub.register(token=t1, source_device_id="dev_abc123",
                                    device_name="我的 iPhone")
        self.assertIsNone(err)
        self.assertEqual(v2["devices"][0].get("sourceDeviceId"), "")
        self.assertEqual(v2["devices"][1].get("sourceDeviceId"), "")

    def test_rename_device(self):
        view, _ = self.hub.register(code="123456", username="涛", bark_key=KEY_A,
                                    device_name="我的 iPhone")
        token, dev_id = view["token"], view["devices"][0]["deviceId"]
        view2, err = self.hub.set_device_prefs(token, dev_id, name="涛的测试机")
        self.assertIsNone(err)
        self.assertEqual(view2["devices"][0]["name"], "涛的测试机")
        # 空白名称不改动原名称
        view3, err = self.hub.set_device_prefs(token, dev_id, name="   ")
        self.assertIsNone(err)
        self.assertEqual(view3["devices"][0]["name"], "涛的测试机")
        view4, err = self.hub.set_device_prefs(token, "dv_not_exist", name="x")
        self.assertIsNone(view4)
        self.assertEqual(err, "device_not_found")

    def test_stale_pending_event_displayed_as_stale(self):
        view, _ = self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        token = view["token"]
        doc = self.hub.store.doc()
        doc["users"][token]["events"].append({
            "id": "ev_old", "ts": 1.0, "at": "old", "module": "house", "type": "edit",
            "title": "旧事件", "body": "", "data": {}, "status": "pending",
            "sent": 0, "total": 1, "results": [],
        })
        self.hub.store.save(doc)
        ev = self.hub.public_view(self.hub.store.get_user(token))["events"][0]
        self.assertEqual(ev["status"], "stale")

    def test_username_conflict_then_token_update(self):
        v1, _ = self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        t1 = v1["token"]
        # 无原 token：同名再次注册（新手机/冒名）必须拒绝，防止把设备绑到别人账号
        v2, err = self.hub.register(code="123456", username="涛", bark_key=KEY_B)
        self.assertIsNone(v2)
        self.assertEqual(err, "username_exists")
        # 持原 token 可以加绑第二台设备
        v3, err = self.hub.register(token=t1, username="涛", bark_key=KEY_B)
        self.assertIsNone(err)
        self.assertEqual(v3["devicesCount"], 2)
        # 同一 key 再同步只更新，不新增
        v4, err = self.hub.register(token=t1, username="涛", bark_key=KEY_B, device_name="备用机")
        self.assertIsNone(err)
        self.assertEqual(v4["devicesCount"], 2)
        self.assertEqual(v4["devices"][1]["name"], "备用机")


class TestDispatchIsolation(unittest.TestCase):
    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()
        self.u1, _ = self.hub.register(code="123456", username="房东甲", bark_key=KEY_A)
        self.u2, _ = self.hub.register(code="123456", username="房东乙", bark_key=KEY_B)
        self.t1, self.t2 = self.u1["token"], self.u2["token"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_each_user_only_gets_own_device(self):
        r1 = self.hub.dispatch(self.t1, "meter", "low", "甲的低电量", "只给甲")
        self.assertEqual((r1["sent"], r1["total"]), (1, 1))
        self.assertEqual(self.sender.keys()[-1], KEY_A)
        self.assertNotIn(KEY_B, self.sender.keys())

        r2 = self.hub.dispatch(self.t2, "meter", "off", "乙的拉闸", "只给乙")
        self.assertEqual((r2["sent"], r2["total"]), (1, 1))
        self.assertEqual(self.sender.keys()[-1], KEY_B)
        self.assertEqual(self.sender.keys().count(KEY_A), 1)  # 甲只收到自己那一条

        r3 = self.hub.dispatch("nt_not_exist", "meter", "low", "x", "y")
        self.assertEqual(r3["reason"], "unknown_user")
        self.assertEqual(len(self.sender.calls), 2)

    def test_user_and_module_switch_suppress(self):
        self.hub.set_prefs(self.t1, enabled=False)
        r = self.hub.dispatch(self.t1, "meter", "low", "标题", "正文")
        self.assertEqual(r["reason"], "user_disabled")
        self.assertEqual(self.sender.calls, [])

        self.hub.set_prefs(self.t1, enabled=True, modules={"meter": False})
        r = self.hub.dispatch(self.t1, "meter", "low", "电表事件", "应被模块开关拦截")
        self.assertEqual(r["reason"], "module_disabled")
        self.assertEqual(self.sender.calls, [])

        # 关掉 meter 模块不影响 system 通道测试
        rt = self.hub.send_test(self.t1)
        self.assertEqual((rt["sent"], rt["total"]), (1, 1))
        self.assertEqual(self.sender.calls[-1][2]["group"], "")

    def test_fingerprint_dedup_window(self):
        a = self.hub.dispatch(self.t1, "meter", "low", "同标题", "同正文")
        b = self.hub.dispatch(self.t1, "meter", "low", "同标题", "同正文")
        self.assertFalse(a.get("dedup"))
        self.assertTrue(b.get("dedup"))
        self.assertEqual(len(self.sender.calls), 1)
        self.hub.dispatch(self.t1, "meter", "low", "同标题", "不同正文")
        self.assertEqual(len(self.sender.calls), 2)

    def test_remove_device_then_no_device(self):
        dev_id = self.u1["devices"][0]["deviceId"]
        view = self.hub.remove_device(self.t1, device_id=dev_id)
        self.assertEqual(view["devicesCount"], 0)
        r = self.hub.dispatch(self.t1, "meter", "low", "t", "b")
        self.assertEqual(r["reason"], "no_device")

    def test_device_module_switch_filters(self):
        d1 = self.u1["devices"][0]["deviceId"]
        view, err = self.hub.set_device_prefs(self.t1, d1, modules={"house": False})
        self.assertIsNone(err)
        self.assertFalse(view["devices"][0]["modules"]["house"])
        r = self.hub.broadcast("house", "house_add", "房源新增", "只应发给乙")
        self.assertEqual((r["sent"], r["total"]), (1, 1))
        self.assertEqual(self.sender.keys(), [KEY_B])

    def test_broadcast_excludes_source_device(self):
        token = self.u1["token"]
        self.hub.register(token=token, source_device_id="dev_abc123")
        r = self.hub.broadcast("house", "house_edit", "房源修改", "不应发给本机",
                               exclude_source_device_id="dev_abc123")
        self.assertEqual((r["sent"], r["total"]), (1, 1))
        self.assertEqual(self.sender.keys(), [KEY_B])
        self.sender.calls.clear()
        # 没有映射时按 device_id 排除仍然有效
        r2 = self.hub.broadcast("house", "house_edit", "房源修改", "按设备排除",
                                exclude_device_id=self.u1["devices"][0]["deviceId"])
        self.assertEqual((r2["sent"], r2["total"]), (1, 1))
        self.assertEqual(self.sender.keys(), [KEY_B])

    def test_dispatch_excludes_source_device(self):
        token = self.u1["token"]
        self.hub.register(token=token, source_device_id="dev_abc123")
        r = self.hub.dispatch(token, "house", "house_edit", "本机不发", "只给其他设备",
                              exclude_source_device_id="dev_abc123")
        self.assertEqual(r["reason"], "no_device")
        self.assertEqual(self.sender.keys(), [])

    def test_house_access_checker_overrides_push_switch(self):
        hub = self.hub
        hub.access_checker = lambda token, module: token != self.t2
        r = hub.dispatch(self.t2, "house", "house_add", "标题", "正文")
        self.assertEqual(r["reason"], "module_access_denied")
        self.assertEqual(self.sender.calls, [])
        r2 = hub.broadcast("house", "house_add", "广播", "只发甲")
        self.assertEqual(r2["sent"], 1)
        self.assertEqual(self.sender.keys(), [KEY_A])

    def test_event_history_masked(self):
        self.hub.dispatch(self.t1, "meter", "low", "历史事件", "正文")
        me = self.hub.public_view(self.hub.store.get_user(self.t1))
        self.assertTrue(me["events"])
        ev = me["events"][0]
        self.assertEqual(ev["module"], "meter")
        self.assertNotIn(KEY_A, str(ev))
        self.assertTrue(ev["results"][0]["ok"])


class TestTodoReminders(unittest.TestCase):
    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()
        self.u, _ = self.hub.register(code="123456", username="待办用户", bark_key=KEY_A)
        self.token = self.u["token"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_replace_by_source_keeps_other_device(self):
        now = nh.now_ts()
        v, err = self.hub.replace_reminders(self.token, "dev_a", [
            {"id": "a1", "dueAt": now + 10, "body": "交房租"},
        ])
        self.assertIsNone(err)
        self.assertEqual(v["count"], 1)
        v2, err = self.hub.replace_reminders(self.token, "dev_b", [
            {"id": "b1", "dueAt": now + 20, "body": "抄水表"},
        ])
        self.assertIsNone(err)
        u = self.hub.store.get_user(self.token)
        self.assertEqual(set(u["reminders"].keys()), {"dev_a", "dev_b"})
        self.assertEqual(u["reminders"]["dev_a"][0]["body"], "交房租")

    def test_run_due_sends_once_and_preserves_sent(self):
        now = nh.now_ts()
        self.hub.replace_reminders(self.token, "dev_a", [
            {"id": "due1", "dueAt": now - 5, "body": "今天收租"},
            {"id": "future1", "dueAt": now + 60, "body": "明天抄表"},
        ])
        sent = self.hub.run_due_reminders(now=now)
        self.assertEqual(sent, 1)
        self.assertEqual(len(self.sender.calls), 1)
        self.assertEqual(self.sender.calls[0][2]["body"], "今天收租")
        self.assertEqual(self.sender.calls[0][2]["group"], "")
        # 第二次扫描不重复发送
        self.assertEqual(self.hub.run_due_reminders(now=now + 1), 0)
        # 客户端再次同步同一 dueAt，保留 sent_at
        self.hub.replace_reminders(self.token, "dev_a", [
            {"id": "due1", "dueAt": now - 5, "body": "今天收租"},
            {"id": "future1", "dueAt": now + 60, "body": "明天抄表"},
        ])
        self.assertEqual(self.hub.run_due_reminders(now=now + 2), 0)
        u = self.hub.store.get_user(self.token)
        self.assertTrue(u["reminders"]["dev_a"][0]["sent_at"])

    def test_module_switch_and_expired(self):
        now = nh.now_ts()
        self.hub.replace_reminders(self.token, "dev_a", [
            {"id": "old", "dueAt": now - nh.REMINDER_EXPIRE_SEC - 60, "body": "很旧的待办"},
            {"id": "soon", "dueAt": now + 5, "body": "快到了"},
        ])
        self.hub.set_prefs(self.token, modules={"todo": False})
        self.assertEqual(self.hub.run_due_reminders(now=now), 0)
        self.assertEqual(self.sender.calls, [])
        self.hub.set_prefs(self.token, modules={"todo": True})
        # 关闭待办时服务端已清空待发提醒；重新打开后需要 App 重新上报才会再推
        self.assertEqual(self.hub.run_due_reminders(now=now + 6), 0)
        self.hub.replace_reminders(self.token, "dev_a", [
            {"id": "soon", "dueAt": now + 5, "body": "快到了"},
        ])
        self.assertEqual(self.hub.run_due_reminders(now=now + 6), 1)
        u = self.hub.store.get_user(self.token)
        ids = {r["id"]: r for r in u["reminders"]["dev_a"]}
        self.assertNotIn("old", ids)   # 超过过期窗口的提醒在上报时就被丢弃
        self.assertEqual(ids["soon"]["status"], "sent")


class FakeHandler:
    def __init__(self, body=None, headers=None, ip="127.0.0.1"):
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.client_address = (ip, 9999)
        self.sent: list[tuple[int, dict]] = []

    def _send(self, obj: dict, code: int = 200, extra=None):
        self.sent.append((code, obj))

    def _read_json(self):
        return self._body


class TestHttpRoute(unittest.TestCase):
    def setUp(self):
        nh._fails.clear()
        self.tmp, self.hub, self.sender = make_hub()

    def tearDown(self):
        self.tmp.cleanup()

    def _call(self, method, sub, handler):
        return nh.route_request(handler, method, f"{nh.PREFIX}/{sub}", self.hub)

    def test_prefix_not_owned(self):
        h = FakeHandler()
        self.assertFalse(nh.route_request(h, "GET", "/api/meter/health", self.hub))
        self.assertEqual(h.sent, [])

    def test_health_open(self):
        h = FakeHandler()
        self.assertTrue(self._call("GET", "health", h))
        code, obj = h.sent[-1]
        self.assertEqual(code, 200)
        self.assertEqual(obj["service"], "notify-hub")

    def test_register_flow_and_auth(self):
        # 错误接入码 403
        h = FakeHandler(body={"code": "x", "username": "涛", "barkKey": KEY_A})
        self._call("POST", "register", h)
        self.assertEqual(h.sent[-1][0], 403)

        # 正确注册 200
        h = FakeHandler(body={"code": "123456", "username": "涛", "barkKey": KEY_A})
        self._call("POST", "register", h)
        code, obj = h.sent[-1]
        self.assertEqual(code, 200)
        token = obj["token"]
        self.assertTrue(token.startswith("nt_"))

        # 无 token 访问 me → 401
        h = FakeHandler()
        self._call("GET", "me", h)
        self.assertEqual(h.sent[-1][0], 401)

        # 带 token me → 200
        h = FakeHandler(headers={"Authorization": f"Bearer {token}"})
        self._call("GET", "me", h)
        self.assertEqual(h.sent[-1][0], 200)
        self.assertEqual(h.sent[-1][1]["username"], "涛")

        # test → 真实走 fake sender，sent=1
        h = FakeHandler(body={}, headers={"Authorization": f"Bearer {token}"})
        self._call("POST", "test", h)
        code, obj = h.sent[-1]
        self.assertEqual(code, 200)
        self.assertEqual(obj["sent"], 1)

    def test_prefs_requires_auth(self):
        h = FakeHandler(body={"enabled": False})
        self._call("POST", "prefs", h)
        self.assertEqual(h.sent[-1][0], 401)

    def test_prefs_accepts_wechat_modules(self):
        h = FakeHandler(body={"code": "123456", "username": "涛", "barkKey": KEY_A})
        self._call("POST", "register", h)
        token = h.sent[-1][1]["token"]
        h = FakeHandler(body={"wechatModules": {"meter": False, "house": True}},
                        headers={"Authorization": f"Bearer {token}"})
        self._call("POST", "prefs", h)
        code, obj = h.sent[-1]
        self.assertEqual(code, 200)
        self.assertFalse(obj["prefs"]["wechatModules"]["meter"])
        self.assertTrue(obj["prefs"]["wechatModules"]["house"])
        self.assertEqual(obj["prefs"]["wechatModules"]["todo"], True)


class TestMeterTemplates(unittest.TestCase):
    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()
        view, _ = self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        self.token = view["token"]

    def tearDown(self):
        self.tmp.cleanup()

    def test_render_text_placeholder_and_cleanup(self):
        self.assertEqual(
            nh.render_text("{label} 剩余 {remain} 度", {"label": "101", "remain": "12.5"}),
            "101 剩余 12.5 度")
        # 时间隐藏后遗留的空括号 / 悬空空格与标点要清理干净
        self.assertEqual(nh.render_text("（{x}）", {"x": ""}), "")
        self.assertEqual(nh.render_text("充值。 {time}", {"time": ""}), "充值。")
        # 正文换行要保留：占位符替换后按行渲染，不把换行压成空格
        self.assertEqual(
            nh.render_text("{label}\n剩余 {remain} 度", {"label": "101", "remain": "12.5"}),
            "101\n剩余 12.5 度")
        # 占位符清空后整行剔除，不留下空行
        self.assertEqual(
            nh.render_text("{label}\n{time}", {"label": "101", "time": ""}), "101")

    def test_render_room_alias(self):
        """b64：电表模板支持 {room} 和旧模板的 {房号}，不再只能靠 {label} 显示房号。"""
        self.assertEqual(
            nh.render_text("{room} 剩 {remain} 度", {"room": "1座1043A", "remain": "12.5"}),
            "1座1043A 剩 12.5 度")
        self.assertEqual(
            nh.render_text("{房号} 剩 {remain} 度", {"room": "1座1043A", "remain": "12.5"}),
            "1座1043A 剩 12.5 度")
        dflt = nh.DEFAULT_TEMPLATES["meter"]["low"]
        tpl = nh.normalize_template({}, dflt)
        self.assertEqual(tpl["title"], dflt["title"])
        self.assertEqual(tpl["subtitle"], "")
        self.assertTrue(tpl["showTime"])
        custom = nh.normalize_template({"title": "  自定义标题  ", "subtitle": "快处理"}, dflt)
        self.assertEqual(custom["title"], "自定义标题")
        self.assertEqual(custom["subtitle"], "快处理")

    def test_get_default_templates(self):
        tpls = self.hub.get_templates(self.token)
        self.assertEqual(set(tpls.keys()), {"low", "off"})
        self.assertEqual(tpls["low"]["title"], "【电表低电量】")

    def test_set_and_render_custom_template(self):
        res = self.hub.set_templates(self.token, "meter", {
            "low": {"title": "自定义低电", "body": "{label} 剩 {remain} 度", "showTime": False}})
        self.assertEqual(res["low"]["title"], "自定义低电")
        # 未改动的 off 仍回默认
        self.assertEqual(res["off"]["title"], "【电表拉闸】")
        title, subtitle, body = self.hub.render_meter(
            self.token, "low", {"label": "201", "remain": "8", "threshold": "30"})
        self.assertEqual(title, "自定义低电")
        self.assertEqual(subtitle, "")
        self.assertEqual(body, "201 剩 8 度")

    def test_render_unknown_user_returns_none(self):
        self.assertIsNone(self.hub.render_meter("nt_nope", "low", {}))
        self.assertIsNone(self.hub.get_templates("nt_nope"))
        self.assertIsNone(self.hub.set_templates("nt_nope", "meter", {}))

    def test_preview_dispatches_one_event(self):
        before = len(self.sender.calls)
        res = self.hub.preview_template(self.token, "meter", "low")
        self.assertTrue(res.get("ok"))
        self.assertEqual(len(self.sender.calls), before + 1)
        base, key, payload = self.sender.calls[-1]
        self.assertEqual(payload["title"], "【电表低电量】")
        self.assertIn("示例房号", payload["body"])


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestBusinessReminders(unittest.TestCase):
    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()

    def tearDown(self):
        self.tmp.cleanup()

    def _user(self):
        view, err = self.hub.register(code="123456", username="涛", bark_key=KEY_A,
                                      device_name="我的 iPhone")
        self.assertIsNone(err)
        return view["token"]

    def test_business_module_and_cross_device_dedupe(self):
        token = self._user()
        due = __import__("time").time() - 1
        item = [{"id": "biz-expiry-20261120-p1", "dueAt": due,
                 "title": "租期到期提醒", "body": "🟢1-2059房20号到期，还剩5天"}]
        self.hub.replace_reminders(token, "dev1", item, module="business")
        self.hub.replace_reminders(token, "dev2", item, module="business")
        # 两台设备上报同一条业务提醒：同一 id 本轮只发一次
        sent = self.hub.run_due_reminders(now=due + 1, limit=10)
        self.assertEqual(sent, 1)
        self.assertEqual(len(self.sender.calls), 1)

    def test_business_module_off_clears_and_skips(self):
        token = self._user()
        due = __import__("time").time() - 1
        self.hub.replace_reminders(token, "dev1", [
            {"id": "biz-rent-20261120-p1", "dueAt": due,
             "title": "收租提醒", "body": "交租"}], module="business")
        self.hub.set_prefs(token, modules={"business": False})
        user = self.hub.store.get_user(token)
        self.assertFalse(user["reminders"].get("dev1"))
        self.hub.run_due_reminders(now=due + 1, limit=10)
        self.assertEqual(self.sender.calls, [])


class TestAdminPushCustomization(unittest.TestCase):
    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()

    def tearDown(self):
        self.tmp.cleanup()

    def test_templates_icon_only_without_grouping(self):
        self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        token = next(iter(self.hub.store.doc()["users"]))
        d = self.hub.store.doc()
        d["adminPush"] = {
            "templates": {"house:change": {"title": "改房提醒-{event}",
                                            "body": "原：{body}", "group": "旧分组"}},
            "groupMode": "custom", "icon": "https://x/icon.png",
            "groupIcons": {"旧分组": "https://x/group.png"},
        }
        self.hub.store.save(d)
        title, body, _sub, group, icon = self.hub._customize(
            "bark", "house", "change", "原标题", "原正文", "")
        self.assertEqual(title, "改房提醒-change")
        self.assertEqual(body, "原：原正文")
        self.assertEqual(group, "")
        self.assertEqual(icon, "https://x/icon.png")
        saved = self.hub.admin_catalog()["settings"]
        self.assertNotIn("groupMode", saved)
        self.assertNotIn("groupIcons", saved)

    def test_business_reminder_template_alias(self):
        self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        d = self.hub.store.doc()
        d["adminPush"] = {
            "templates": {"business:rent": {"title": "收租自定义", "body": "提醒：{body}"}},
            "groupMode": "event", "icon": "", "groupIcons": {},
        }
        self.hub.store.save(d)
        title, body, _sub, group, _icon = self.hub._customize(
            "bark", "business", "business_biz-rent-20261129-house1", "收租提醒", "1-101 交租", "")
        self.assertEqual(title, "收租自定义")
        self.assertEqual(body, "提醒：1-101 交租")
        catalog = self.hub.admin_catalog()
        keys = {e["key"] for m in catalog["modules"] for e in m["events"]}
        self.assertIn("business:rent", keys)
        self.assertIn("business:expiry", keys)
        self.assertIn("business:payout", keys)
        self.assertIn("todo:reminder", keys)

    def test_admin_catalog_documents_every_placeholder(self):
        """后台每个占位符都必须带说明，避免只看到 {xxx} 不知道引用什么数据。"""
        catalog = self.hub.admin_catalog()
        meter = next(m for m in catalog["modules"] if m["module"] == "meter")
        self.assertEqual([e["event"] for e in meter["events"]], [
            "low", "recharge", "service_expiring", "service_expired"])
        recharge = next(e for e in meter["events"] if e["event"] == "recharge")
        self.assertEqual(recharge["name"], "充值提醒")
        self.assertIn("电表充值到账", recharge["previewTitle"])
        self.assertIn("充值金额：100 元", recharge["previewBody"])
        checked = 0
        for module in catalog["modules"]:
            for event in module["events"]:
                docs = {d["key"]: d["desc"] for d in event.get("placeholderDocs", [])}
                for ph in event["placeholders"]:
                    checked += 1
                    self.assertIn(ph, docs, f"{event['key']} 缺少 {ph} 的说明")
                    self.assertTrue(docs[ph].strip(), f"{event['key']} 的 {ph} 说明为空")
        self.assertGreater(checked, 0)
        low = next(e for m in catalog["modules"] for e in m["events"]
                   if e["key"] == "meter:low")
        low_docs = {d["key"]: d["desc"] for d in low["placeholderDocs"]}
        self.assertIn("剩余电量", low_docs["{remain}"])
        self.assertIn("阈值", low_docs["{threshold}"])

    def test_security_events_are_in_catalog_and_default_subscriptions(self):
        catalog = self.hub.admin_catalog()
        system = next(m for m in catalog["modules"] if m["module"] == "system")
        events = {e["event"]: e for e in system["events"]}
        for event in nh.SECURITY_SYSTEM_EVENTS:
            self.assertIn(event, events)
            self.assertTrue(events[event]["placeholderDocs"])
            self.assertIn("203.0.113.10", events[event]["previewBody"])
        subscriptions = self.hub._admin_push()["subscriptions"]
        system_events = subscriptions["modules"]["system"]["events"]
        for event in nh.SECURITY_SYSTEM_EVENTS:
            self.assertIs(system_events[event]["enabled"], True)
        for event in ("ip_banned", "ip_unbanned", "ssh_auto_banned"):
            self.assertIn(event, nh.SECURITY_SYSTEM_EVENTS)
            self.assertIs(system_events[event]["enabled"], True)
        sample = self.hub._admin_template_sample("system", "admin_login_failed")
        self.assertIn("后台登录失败", sample["title"])
        self.assertIn("203.0.113.10", sample["body"])

    def test_house_template_exposes_each_field(self):
        """房源模板要把每个字段拆开，后台可自己排版。"""
        self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        res = self.hub.set_admin_settings({"channels": {"bark": {
            "house:编辑保存": {
                "title": "{房号} {操作类型}",
                "body": ("房号：{房号}\n房号不含座：{房号不含座号}\n座：{座}\n"
                         "房东：{房东}\n户型：{户型}\n租金：{租金}\n密码：{密码}\n"
                         "备注：{备注}\n状态：{状态}\n操作人：{操作人}\n"
                         "操作时间：{操作时间}\n变更：{变更详情}\n"
                         "媒体：+{新增媒体}/-{删除媒体}\n"
                         "原房号：{原房号} 新房号：{新房号}"),
            }}}})
        self.assertTrue(res["ok"])
        data = {"roomKey": "1-2334上",
                "fields": {"roomNo": "2334上", "tower": 1, "landlord": "康",
                           "layout": "单间", "price": 1100, "password": "1234",
                           "remark": "近地铁", "status": "available"},
                "operator": "涛(iPhone)", "eventTime": "2026-12-02 19:38",
                "action": "编辑保存", "changeSummary": "租金 1000→1100",
                "mediaChanged": {"added": 2, "removed": 1},
                "oldRoomKey": "1-2334", "newRoomKey": "1-2334上"}
        title, body, _sub, _group, _icon = self.hub._customize(
            "bark", "house", "编辑保存", "原题", "原文", "", data)
        self.assertEqual(title, "1-2334上 编辑保存")
        for expected in ("房号：1-2334上", "房号不含座：2334上", "座：1座",
                         "房东：康", "户型：单间", "租金：1100", "密码：1234",
                         "备注：近地铁", "状态：待租", "操作人：涛(iPhone)",
                         "操作时间：2026-12-02 19:38", "变更：租金 1000→1100",
                         "媒体：+2/-1", "原房号：1-2334 新房号：1-2334上"):
            self.assertIn(expected, body)

    def test_house_media_action_uses_edit_template_and_split_counts(self):
        """纯媒体动作也要能命中「编辑保存」模板，并区分图片/视频。"""
        self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        res = self.hub.set_admin_settings({"channels": {"bark": {
            "house:编辑保存": {
                "title": "{操作类型}｜{房号}",
                "body": "新增图{新增图片}/视频{新增视频} 删除图{删除图片}/视频{删除视频}",
            }}}})
        self.assertTrue(res["ok"])
        data = {"roomKey": "1-2131下", "action": "删除媒体",
                "mediaChanged": {"added": 2, "removed": 3,
                                 "addedImages": 1, "addedVideos": 1,
                                 "removedImages": 2, "removedVideos": 1}}
        title, body, _sub, _group, _icon = self.hub._customize(
            "bark", "house", "删除媒体", "原题", "原文", "", data)
        self.assertEqual(title, "删除媒体｜1-2131下")
        self.assertEqual(body, "新增图1/视频1 删除图2/视频1")

    def test_house_template_test_matches_each_action(self):
        """测试这条必须按动作选模板，并带上该动作的变更数据。"""
        self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        token = next(iter(self.hub.store.doc()["users"]))
        templates = {}
        for event in ("新增房源", "编辑保存", "修改房号", "删除房源"):
            templates[f"house:{event}"] = {
                "title": "{操作类型}｜{房号}",
                "body": ("动作：{操作类型}\n变更：{变更详情}\n"
                         "原房号：{原房号}\n新房号：{新房号}\n"
                         "媒体：+{新增媒体}/-{删除媒体}"),
            }
        res = self.hub.set_admin_settings({"channels": {"bark": templates}})
        self.assertTrue(res["ok"])

        expected = {
            "新增房源": ("新增房源｜1-2334上", "变更：新增房源", "+2/-0", "", ""),
            "编辑保存": ("编辑保存｜1-2334上", "变更：租金 1000→1100；备注 近地铁",
                         "+1/-0", "", ""),
            "修改房号": ("修改房号｜1-2334上", "变更：房号 1-2334→1-2334上",
                         "+0/-0", "1-2334", "1-2334上"),
            "删除房源": ("删除房源｜1-2334上", "变更：彻底删除房源", "+0/-0", "", ""),
        }
        for event, (want_title, want_change, want_media, old_key, new_key) in expected.items():
            result = self.hub.test_template(token, "house", event, "bark")
            self.assertTrue(result["ok"], event)
            self.assertTrue(result["templateApplied"], event)
            self.assertEqual(result["templateKey"], f"house:{event}")
            payload = self.sender.calls[-1][2]
            self.assertEqual(payload["title"], want_title)
            body = payload["body"]
            self.assertIn(f"动作：{event}", body)
            self.assertIn(want_change, body)
            self.assertIn(f"原房号：{old_key}", body)
            self.assertIn(f"新房号：{new_key}", body)
            self.assertIn(f"媒体：{want_media}", body)

    def test_house_template_test_default_body_follows_action(self):
        """没配自定义模板时，测试正文也不能固定成“新增房源”。"""
        self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        token = next(iter(self.hub.store.doc()["users"]))
        result = self.hub.test_template(token, "house", "删除房源", "bark")
        self.assertTrue(result["ok"])
        self.assertFalse(result["templateApplied"])
        payload = self.sender.calls[-1][2]
        self.assertIn("删除", payload["title"])
        self.assertIn("删除房源", payload["body"])

    def test_house_catalog_lists_each_field_with_docs(self):
        catalog = self.hub.admin_catalog()
        house = next(m for m in catalog["modules"] if m["module"] == "house")
        edit = next(e for e in house["events"] if e["key"] == "house:编辑保存")
        rename = next(e for e in house["events"] if e["key"] == "house:修改房号")
        for ph in ("{房号}", "{房号不含座号}", "{座}", "{房东}", "{户型}",
                   "{租金}", "{密码}", "{备注}", "{状态}", "{操作人}",
                   "{操作时间}", "{操作类型}", "{变更详情}", "{新增媒体}",
                   "{删除媒体}"):
            self.assertIn(ph, edit["placeholders"])
            self.assertTrue(next(d["desc"] for d in edit["placeholderDocs"]
                                 if d["key"] == ph).strip())
        for ph in ("{原房号}", "{新房号}"):
            self.assertIn(ph, rename["placeholders"])
            self.assertTrue(next(d["desc"] for d in rename["placeholderDocs"]
                                 if d["key"] == ph).strip())

    def test_channel_templates_are_unified(self):
        """b74：四通道只维护一份模板，任一通道写入后所有通道共用。"""
        self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        res = self.hub.set_admin_settings({"template": {
            "meter:low": {"title": "统一低电", "body": "房{label}剩{remain}度"},
        }})
        self.assertTrue(res["ok"])
        bark = self.hub._customize("bark", "meter", "low", "原标题", "原正文", "",
                                   {"label": "1-101", "remain": "9"})
        wx = self.hub._customize("wechat", "meter", "low", "原标题", "原正文", "",
                                 {"label": "1-101", "remain": "9"})
        self.assertEqual(bark[0], "统一低电")
        self.assertEqual(bark[1], "房1-101剩9度")
        self.assertEqual(wx[0], "统一低电")
        self.assertEqual(wx[1], "房1-101剩9度")
        robot = self.hub._customize("robot", "meter", "low", "原标题", "原正文", "",
                                    {"label": "1-101", "remain": "9"})
        self.assertEqual(robot[0], "统一低电")
        self.assertEqual(robot[1], "房1-101剩9度")
        # 没配模板的事件仍用原始文案
        wx2 = self.hub._customize("wechat", "meter", "off", "原拉闸", "原拉闸正文", "")
        self.assertEqual(wx2[0], "原拉闸")
        self.assertEqual(wx2[1], "原拉闸正文")
        # 统一模板清空即恢复默认
        cleared = self.hub.set_admin_settings({"template": {"meter:low": {
            "title": "", "body": "", "subtitle": ""}}})
        self.assertTrue(cleared["ok"])
        wx3 = self.hub._customize("wechat", "meter", "low", "原标题", "原正文", "")
        self.assertEqual(wx3[0], "原标题")

    def test_wechat_config_roundtrip(self):
        self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        token = next(iter(self.hub.store.doc()["users"]))
        res = self.hub.set_wechat(token, {"enabled": True, "providers": {
            "serverChan": {"enabled": True, "sendKey": "SCT123"},
            "miao": {"enabled": True, "id": "ABC"},
        }})
        self.assertTrue(res["ok"])
        view = self.hub.get_wechat(token)
        self.assertTrue(view["enabled"])
        self.assertTrue(view["providers"]["serverChan"]["enabled"])
        self.assertEqual(view["providers"]["miao"]["id"], "ABC")

    def test_backup_notify_only_selected_users(self):
        self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        self.hub.register(code="123456", username="阿康", bark_key=KEY_B)
        users = self.hub.store.doc()["users"]
        tokens = list(users.keys())
        self.assertEqual(len(tokens), 2)
        res = self.hub.set_backup_notify_settings({
            "enabled": True, "userTokens": [tokens[0]],
            "title": "备份完成 {file}",
            "body": "房源 {houses} 套，账本 {ledger} 条，媒体 {media} 个",
        })
        self.assertTrue(res["ok"])
        item = {"name": "house_v2-2026-11-30.db", "size": 2048,
                "stats": {"houses": 12, "ledger_events": 34, "media_refs": 56}}
        out = self.hub.send_backup_notice(item)
        self.assertTrue(out["ok"])
        self.assertEqual(out["total"], 1)
        self.assertEqual(len(self.sender.calls), 1)
        payload = self.sender.calls[0][2]
        self.assertIn("house_v2-2026-11-30.db", payload.get("title", ""))
        self.assertIn("12", payload.get("body", ""))
        self.assertIn("34", payload.get("body", ""))

    def test_backup_notify_disabled_and_no_recipient(self):
        self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        out = self.hub.send_backup_notice({"name": "x.db"})
        self.assertEqual(out["reason"], "disabled")
        self.hub.set_backup_notify_settings({"enabled": True, "userTokens": []})
        out = self.hub.send_backup_notice({"name": "x.db"})
        self.assertEqual(out["reason"], "no_recipient")
        self.assertEqual(self.sender.calls, [])


class TestDualChannelModules(unittest.TestCase):
    """b43：每个板块 Bark / 微信公众号独立开关。"""
    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()
        self.view, _ = self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        self.token = self.view["token"]
        self.wx_calls: list[tuple[str, str, str]] = []
        self.hub.set_wechat(self.token, {"enabled": True, "providers": {
            "serverChan": {"enabled": True, "sendKey": "SCT123"},
        }})
        self.hub.wechat_deliver = self._fake_wechat

    def _fake_wechat(self, token: str, title: str, body: str):
        self.wx_calls.append((token, title, body))
        return {"ok": True, "sent": 1, "errors": []}

    def tearDown(self):
        self.tmp.cleanup()

    def test_bark_off_wechat_on_sends_wechat_independently(self):
        """b64：微信是独立副本，Bark 板块关掉/总开关关掉仍能单独发。"""
        self.hub.set_prefs(self.token, modules={"meter": False},
                           wechat_modules={"meter": True})
        r = self.hub.dispatch(self.token, "meter", "low", "只发微信", "Bark 已关")
        self.assertTrue(r["ok"])
        self.assertEqual(r["sent"], 0)
        self.assertEqual(len(self.sender.calls), 0)
        self.assertEqual(len(self.wx_calls), 1)
        ev = self.hub.public_view(self.hub.store.get_user(self.token))["events"][0]
        self.assertEqual(ev["status"], "wechat")
        self.assertEqual([x["key"] for x in ev["channels"]], ["wechat"])

    def test_channels_status_and_explicit_wechat_after_bark_off(self):
        """b62：Bark 总开关关闭后，显式选微信仍可独立投递。"""
        self.hub.set_prefs(self.token, enabled=False,
                           modules={"meter": True}, wechat_modules={"meter": True})
        status = self.hub.channels_status(self.token)
        self.assertTrue(status["ok"])
        self.assertEqual([c["key"] for c in status["channels"]], ["bark", "wechat", "wecom", "robot"])
        bark = next(c for c in status["channels"] if c["key"] == "bark")
        self.assertEqual(bark["state"], "gray")
        self.assertFalse(bark["enabled"])
        r = self.hub.dispatch(self.token, "meter", "low", "只发微信", "Bark 总开关已关",
                              channels=["wechat"])
        self.assertTrue(r["ok"])
        self.assertEqual(len(self.wx_calls), 1)
        self.assertEqual(self.sender.calls, [])
        ev = self.hub.public_view(self.hub.store.get_user(self.token))["events"][0]
        self.assertEqual(ev["status"], "wechat")
        self.assertEqual([x["key"] for x in ev["channels"]], ["wechat"])

    def test_wecom_remains_available_when_bark_switch_off(self):
        """b62：Bark 总开关关闭不能连坐企业微信。"""
        self.hub.set_admin_settings({"wecom": {"enabled": True,
                                               "relayUrl": "http://127.0.0.1:8090"}})
        r = self.hub.set_wecom(self.token, {"enabled": True, "userId": "YongHu4436"})
        self.assertTrue(r["ok"])
        self.hub.wecom_deliver = lambda *a, **k: {"ok": True, "sent": 1, "configured": True}
        self.hub.set_prefs(self.token, enabled=False)
        out = self.hub.dispatch(self.token, "meter", "low", "只发企微", "Bark 已关闭",
                                channels=["wecom"])
        self.assertTrue(out["ok"])
        self.assertEqual(self.sender.calls, [])
        self.assertEqual(self.wx_calls, [])
        ev = self.hub.public_view(self.hub.store.get_user(self.token))["events"][0]
        self.assertEqual(ev["status"], "wecom")
        self.assertEqual([x["key"] for x in ev["channels"]], ["wecom"])
        status = self.hub.channels_status(self.token)
        bark = next(c for c in status["channels"] if c["key"] == "bark")
        wecom = next(c for c in status["channels"] if c["key"] == "wecom")
        self.assertEqual(bark["state"], "gray")
        self.assertTrue(wecom["configured"])
        self.assertTrue(wecom["enabled"])

    def test_push_permission_closes_all_channels(self):
        """用户级推送权限关闭后，Bark/微信/企微全部停止；重新开启后恢复。"""
        self.hub.set_prefs(self.token, push_enabled=False)
        status = self.hub.channels_status(self.token)
        self.assertFalse(status["pushEnabled"])
        for ch in status["channels"]:
            self.assertEqual(ch["state"], "gray")
            self.assertIn("推送权限", ch["reason"])
        r = self.hub.dispatch(self.token, "meter", "low", "权限关闭",
                              "三通道都不应发送", channels=["bark", "wechat", "wecom"])
        self.assertFalse(r["ok"])
        self.assertEqual(r["reason"], "push_disabled")
        self.assertEqual(self.sender.calls, [])
        self.assertEqual(self.wx_calls, [])
        self.hub.set_prefs(self.token, push_enabled=True)
        self.assertTrue(self.hub.channels_status(self.token)["pushEnabled"])

    def test_push_permission_defaults_on(self):
        """旧档案没有 pushEnabled 时默认开启，不能因升级断掉推送。"""
        status = self.hub.channels_status(self.token)
        self.assertTrue(status["pushEnabled"])

    def test_channel_configured_requires_credentials(self):
        """b62：渠道开关打开但关键参数为空，不算已配置，板块开关应保持不可用。"""
        self.hub.set_wechat(self.token, {"enabled": True, "providers": {
            "serverChan": {"enabled": True, "sendKey": ""},
        }})
        status = self.hub.channels_status(self.token)
        wx = next(c for c in status["channels"] if c["key"] == "wechat")
        self.assertFalse(wx["configured"])
        self.assertTrue(wx["enabled"])  # 总开关是开的，但关键参数不完整
        self.assertEqual(wx["state"], "gray")
        self.assertIn("关键参数", wx["reason"])

    def test_wechat_off_bark_on_only_sends_bark(self):
        self.hub.set_prefs(self.token, modules={"meter": True},
                           wechat_modules={"meter": False})
        r = self.hub.dispatch(self.token, "meter", "low", "只发 Bark", "微信已关")
        self.assertTrue(r["ok"])
        self.assertEqual((r["sent"], r["total"]), (1, 1))
        self.assertEqual(len(self.sender.calls), 1)
        self.assertEqual(self.wx_calls, [])

    def test_bark_on_wechat_on_sends_bark_and_wechat_copy(self):
        self.hub.set_prefs(self.token, modules={"meter": True},
                           wechat_modules={"meter": True})
        r = self.hub.dispatch(self.token, "meter", "low", "双通道", "Bark 为主，微信副本")
        self.assertTrue(r["ok"])
        self.assertEqual((r["sent"], r["total"]), (1, 1))
        self.assertEqual(len(self.sender.calls), 1)
        self.assertEqual(len(self.wx_calls), 1)
        ev = self.hub.public_view(self.hub.store.get_user(self.token))["events"][0]
        self.assertEqual(ev["status"], "sent")
        self.assertEqual(ev["wechat"]["ok"], True)

    def test_no_bark_device_still_sends_wechat_copy(self):
        """b64：没有 Bark 设备时，微信副本仍独立发送。"""
        dev = self.view["devices"][0]["deviceId"]
        self.hub.remove_device(self.token, device_id=dev)
        r = self.hub.dispatch(self.token, "meter", "low", "无设备", "微信兜底")
        self.assertTrue(r["ok"])
        self.assertEqual((r["sent"], r["total"]), (0, 0))
        self.assertEqual(len(self.wx_calls), 1)
        self.assertEqual(self.sender.calls, [])
        ev = self.hub.public_view(self.hub.store.get_user(self.token))["events"][0]
        self.assertEqual(ev["status"], "wechat")

    def test_broadcast_house_bark_off_still_sends_wechat_copy(self):
        """b64：房源广播的微信副本也不再依赖 Bark 开关。"""
        self.hub.set_prefs(self.token, modules={"house": False},
                           wechat_modules={"house": True})
        r = self.hub.broadcast("house", "house_edit", "房源变更", "只发微信副本")
        self.assertEqual(r["sent"], 0)
        self.assertEqual(r["wechatUsers"], 1)
        self.assertTrue(r["ok"])
        self.assertEqual(len(self.wx_calls), 1)
        self.assertEqual(self.sender.calls, [])

    def test_broadcast_house_bark_on_sends_wechat_copy(self):
        self.hub.set_prefs(self.token, modules={"house": True},
                           wechat_modules={"house": True})
        r = self.hub.broadcast("house", "house_edit", "房源变更", "双通道")
        self.assertEqual(r["sent"], 1)
        self.assertEqual(r["wechatUsers"], 1)
        self.assertTrue(r["ok"])
        self.assertEqual(len(self.wx_calls), 1)
        self.assertEqual(len(self.sender.calls), 1)

    def test_old_profile_defaults_wechat_modules_on(self):
        doc = self.hub.store.doc()
        token = self.token
        doc["users"][token]["prefs"].pop("wechatModules", None)
        self.hub.store.save(doc)
        me = self.hub.public_view(self.hub.store.get_user(token))
        self.assertEqual(me["prefs"]["wechatModules"],
                         {"meter": True, "house": True, "todo": True, "business": True})

    def test_four_channel_modules_default_on_and_independent(self):
        cfg = self.hub._admin_push()
        self.assertEqual(set(cfg["channelModules"]), {"bark", "wechat", "wecom", "robot"})
        for ch in ("bark", "wechat", "wecom", "robot"):
            self.assertTrue(all(cfg["channelModules"][ch].values()), ch)

        self.hub.set_admin_settings({"channelModules": {"bark": {"meter": False}}})
        cfg = self.hub._admin_push()["channelModules"]
        self.assertFalse(cfg["bark"]["meter"])
        self.assertTrue(cfg["bark"]["house"])
        self.assertTrue(cfg["wechat"]["meter"])
        self.assertTrue(cfg["wecom"]["meter"])
        self.assertTrue(cfg["robot"]["meter"])

    def test_dispatch_respects_channel_scope_independently(self):
        """Bark 不订阅电表时，微信仍按自己的订阅发；反向同理。"""
        self.hub.set_admin_settings({"channelModules": {
            "bark": {"meter": False}, "wechat": {"meter": True}}})
        r = self.hub.dispatch(self.token, "meter", "low", "Bark 不订阅", "微信照发")
        self.assertEqual(r["sent"], 0)
        self.assertEqual(len(self.sender.calls), 0)
        self.assertEqual(len(self.wx_calls), 1)

        self.hub.set_admin_settings({"channelModules": {
            "bark": {"meter": True}, "wechat": {"meter": False}}})
        r = self.hub.dispatch(self.token, "meter", "low", "微信不订阅", "Bark 照发")
        self.assertEqual(r["sent"], 1)
        self.assertEqual(len(self.sender.calls), 1)
        self.assertEqual(len(self.wx_calls), 1)

    def test_broadcast_respects_channel_scope(self):
        self.hub.set_admin_settings({"channelModules": {
            "bark": {"house": True}, "wechat": {"house": False}}})
        r = self.hub.broadcast("house", "house_add", "房源新增", "只走 Bark")
        self.assertEqual(r["sent"], 1)
        self.assertEqual(len(self.wx_calls), 0)

        self.hub.set_admin_settings({"channelModules": {
            "bark": {"house": False}, "wechat": {"house": True}}})
        r = self.hub.broadcast("house", "house_add", "房源新增二", "只走微信")
        self.assertEqual(r["sent"], 0)
        self.assertEqual(len(self.wx_calls), 1)

    def test_robot_modules_keeps_channel_modules_in_sync(self):
        self.hub.set_admin_settings({"robot": {"modules": {"meter": False}}})
        cfg = self.hub._admin_push()
        self.assertFalse(cfg["channelModules"]["robot"]["meter"])
        self.assertFalse(cfg["robot"]["modules"]["meter"])
        self.hub.set_admin_settings({"channelModules": {"robot": {"meter": True}}})
        cfg = self.hub._admin_push()
        self.assertTrue(cfg["channelModules"]["robot"]["meter"])
        self.assertTrue(cfg["robot"]["modules"]["meter"])


class TestWeComChannel(unittest.TestCase):
    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()
        self.u1, _ = self.hub.register(code="123456", username="涛", bark_key=KEY_A,
                                       device_name="涛的手机")
        self.u2, _ = self.hub.register(code="123456", username="康", bark_key=KEY_B,
                                       device_name="康的手机")
        self.t1, self.t2 = self.u1["token"], self.u2["token"]
        self.hub.set_admin_settings({"wecom": {"enabled": True,
                                               "relayUrl": "http://relay.local"}})

    def tearDown(self):
        self.tmp.cleanup()

    def _bind(self, token, user_id):
        return self.hub.set_wecom(token, {"enabled": True, "userId": user_id})

    def test_template_auto_picks_wecom_when_bark_switch_off(self):
        """后台模板测试不传 channel 时，Bark 关了也要自动走仍可用的企微。"""
        self._bind(self.t1, "tao")
        self.hub.set_prefs(self.t1, enabled=False)
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True, "msgid": "m2"}) as relay:
            res = self.hub.test_template(self.t1, "house", "新增房源", "")
        self.assertTrue(res["ok"])
        self.assertEqual(res["channel"], "wecom")
        self.assertTrue(res["wecom"]["ok"])
        self.assertEqual(self.sender.calls, [])
        relay.assert_called_once()

    def test_template_auto_reports_reasons_when_no_channel(self):
        self.hub.set_prefs(self.t1, enabled=False)
        res = self.hub.test_template(self.t1, "house", "新增房源", "")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "no_ready_channel")
        self.assertIn("bark", res["channelReasons"])
        self.assertIn("管理员没有可用通道", res["message"])

    def test_dispatch_without_bark_still_sends_wecom(self):
        self._bind(self.t1, "tao")
        dev = self.u1["devices"][0]["deviceId"]
        self.hub.remove_device(self.t1, device_id=dev)
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True, "msgid": "m1"}) as relay:
            r = self.hub.dispatch(self.t1, "meter", "low", "电表低电量", "只剩企微")
        self.assertTrue(r["ok"])
        self.assertEqual((r["sent"], r["total"]), (0, 0))
        self.assertTrue(r["wecom"]["ok"])
        self.assertEqual(self.sender.calls, [])
        relay.assert_called_once()
        self.assertEqual(relay.call_args.args[1], "/push")
        ev = self.hub.public_view(self.hub.store.get_user(self.t1))["events"][0]
        self.assertEqual(ev["status"], "wecom")
        self.assertTrue(ev["wecom"]["ok"])

    def test_broadcast_to_two_users_each_wecom(self):
        self._bind(self.t1, "tao")
        self._bind(self.t2, "kang")
        for token, user in ((self.t1, self.u1), (self.t2, self.u2)):
            self.hub.remove_device(token, device_id=user["devices"][0]["deviceId"])
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            r = self.hub.broadcast("house", "编辑保存", "房源变更 · 1-2036", "改好了")
        self.assertEqual(r["wecomUsers"], 2)
        self.assertEqual(r["sent"], 0)
        self.assertEqual(r["total"], 0)
        self.assertEqual(relay.call_count, 2)
        targets = sorted(call.args[2]["touser"] for call in relay.call_args_list)
        self.assertEqual(targets, ["kang", "tao"])

    def test_bark_off_house_still_sends_wecom(self):
        self._bind(self.t1, "tao")
        self.hub.set_prefs(self.t1, modules={"house": False})
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            r = self.hub.broadcast("house", "编辑保存", "房源变更", "只开企微")
        self.assertTrue(r["ok"])
        self.assertEqual(r["wecomUsers"], 1)
        self.assertEqual(relay.call_count, 1)
        self.assertNotIn(KEY_A, self.sender.keys())

    def test_origin_user_skipped_for_wecom_in_broadcast(self):
        self._bind(self.t1, "tao")
        self._bind(self.t2, "kang")
        src = "dev_origin_tao"
        self.hub.register(token=self.t1, source_device_id=src)
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            self.hub.broadcast("house", "编辑保存", "房源变更", "编辑方本机不重复",
                               exclude_source_device_id=src)
        self.assertEqual(relay.call_count, 1)
        self.assertEqual(relay.call_args.args[2]["touser"], "kang")

    def test_only_wecom_keeps_todo_reminders_until_channel_off(self):
        self._bind(self.t1, "tao")
        self.hub.set_prefs(self.t1, modules={"todo": False},
                           wechat_modules={"todo": False})
        res, err = self.hub.replace_reminders(self.t1, "dev1", [{
            "id": "r1", "dueAt": 9999999999, "title": "待办", "body": "只走企微"}])
        self.assertIsNone(err)
        self.assertEqual(res["count"], 1)
        self.hub.set_wecom(self.t1, {"enabled": False})
        doc = self.hub.store.doc()
        self.assertEqual(doc["users"][self.t1].get("reminders", {}), {})

    def test_wecom_public_and_qr(self):
        self._bind(self.t1, "tao")
        me = self.hub.public_view(self.hub.store.get_user(self.t1))
        self.assertTrue(me["wecom"]["enabled"])
        self.assertEqual(me["wecom"]["userId"], "tao")
        self.assertTrue(me["wecom"]["globalEnabled"])
        self.assertTrue(me["wecom"]["modules"]["house"])
        self.assertNotIn("secret", str(me["wecom"]).lower())
        self.assertTrue(self.hub.get_wecom(self.t1)["pushEnabled"])
        self.hub.set_prefs(self.t1, push_enabled=False)
        self.assertFalse(self.hub.get_wecom(self.t1)["pushEnabled"])
        self.hub.set_admin_settings({"wecom": {
            "followQrData": "data:image/png;base64,AAAA",
            "followQrUpdatedAt": "2026-11-30 18:00:00"}})
        qr = self.hub.wecom_qr()
        self.assertTrue(qr["ok"])
        self.assertEqual(qr["data"], "data:image/png;base64,AAAA")

    def test_wecom_system_module_is_forced_on(self):
        """b64：企微系统通知不再单独开关，老档案 system=False 也会被纠正为开启。"""
        self._bind(self.t1, "tao")
        self.hub.set_wecom(self.t1, {"enabled": True, "userId": "tao",
                                     "modules": {"system": False, "meter": True}})
        me = self.hub.public_view(self.hub.store.get_user(self.t1))
        self.assertTrue(me["wecom"]["modules"]["system"])
        user = self.hub.store.get_user(self.t1)
        self.assertTrue(user["wecom"]["modules"]["system"])

    def test_wecom_user_id_required_when_enabling(self):
        r = self.hub.set_wecom(self.t1, {"enabled": True})
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "wecom_user_id_required")

    def test_clear_wecom_user_removes_binding_instead_of_only_disabling(self):
        self._bind(self.t1, "tao")
        self.hub.set_wecom(self.t1, {"nickname": "涛"})

        result = self.hub.clear_wecom_user(self.t1)

        self.assertTrue(result["ok"])
        self.assertTrue(result["removed"])
        user = self.hub.store.get_user(self.t1)
        self.assertNotIn("wecom", user)
        cfg = self.hub._wecom_user_cfg(user)
        self.assertEqual(cfg["userId"], "")
        self.assertFalse(cfg["enabled"])

    def test_wecom_global_off_does_not_send_even_if_user_on(self):
        self._bind(self.t1, "tao")
        self.hub.set_admin_settings({"wecom": {"enabled": False}})
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            r = self.hub.dispatch(self.t1, "meter", "low", "标题", "正文")
        # Bark 仍正常，只是不发企微
        self.assertTrue(r["ok"])
        relay.assert_not_called()
        self.hub.set_prefs(self.t1, modules={"meter": False})
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            r2 = self.hub.dispatch(self.t1, "meter", "low", "标题2", "正文2")
        self.assertFalse(r2["ok"])
        self.assertEqual(r2["reason"], "module_disabled")
        relay.assert_not_called()


class TestRobotRoutingAndBindings(unittest.TestCase):
    """房源进全局群；电表/经营等按 App 用户绑定的微信私聊。"""

    def setUp(self):
        import wechat_robot as wr
        self.tmp, self.hub, _ = make_hub()
        view, err = self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        self.assertIsNone(err)
        self.token = view["token"]
        self.q = wr.RobotQueue(os.path.join(self.tmp.name, "robot_queue.json"),
                               token="robot-token", codes=["9823"])
        self.bindings = wr.RobotBindings(
            os.path.join(self.tmp.name, "robot_bindings.json"),
            user_lookup=lambda name: ([{"token": self.token, "username": "涛"}]
                                      if name == "涛" else []),
            code_provider=lambda: "87654321")
        self.q.bindings = self.bindings
        self.hub.robot_queue = self.q
        self.hub.set_robot({"houseGroupId": "house123@chatroom", "enabled": True})

    def test_house_goes_group_others_go_bound_wxid(self):
        self.assertEqual(self.hub._robot_route(self.token, "house")["type"], "group")
        self.assertEqual(self.hub._robot_route(self.token, "house")["id"], "house123@chatroom")
        self.assertIsNone(self.hub._robot_route(self.token, "meter"))  # 未绑定私聊

        res = self.bindings.request_code("wxid_tao", "")
        self.assertTrue(res["ok"])
        ok = self.bindings.confirm("87654321", "涛", res["bindToken"])
        self.assertTrue(ok["ok"])
        self.assertEqual(ok["wxid"], "wxid_tao")

        route = self.hub._robot_route(self.token, "meter")
        self.assertEqual(route, {"type": "user", "id": "wxid_tao"})

    def test_push_writes_group_and_private_targets(self):
        res = self.bindings.request_code("wxid_tao", "")
        self.bindings.confirm("87654321", "涛", res["bindToken"])
        self.hub._robot_push("house", "change", "房源", "1座2334上架", target_group="",
                             user_token=self.token)
        self.hub._robot_push("meter", "low", "电表", "1座2334余额低",
                             user_token=self.token, target_group="")
        items = self.q.pull(0, 20)["items"] if isinstance(self.q.pull(0, 20), dict) else self.q.pull(0, 20)
        by_module = {it["module"]: it for it in items}
        self.assertEqual(by_module["house"]["targetType"], "group")
        self.assertEqual(by_module["house"]["target"], "house123@chatroom")
        self.assertEqual(by_module["meter"]["targetType"], "user")
        self.assertEqual(by_module["meter"]["target"], "wxid_tao")

    def test_house_dispatch_marks_queued_until_plugin_ack(self):
        """入队只算 queued，不能提前显示已送达。"""
        self.hub.set_prefs(self.token, modules={"house": True})
        r = self.hub.dispatch(self.token, "house", "change", "房源更新", "1座2334上架",
                              channels=["robot"])
        self.assertTrue(r["ok"])
        self.assertTrue(r["robotOk"])
        ev = self.hub.public_view(self.hub.store.get_user(self.token))["events"][0]
        self.assertEqual(ev["status"], "queued")
        # 插件已领取但未 ack 时也不能当作已送达
        rid = int(r["robotId"])
        self.q.pull(0, 20)
        ev2 = self.hub.public_view(self.hub.store.get_user(self.token))["events"][0]
        self.assertEqual(ev2["status"], "queued")

    def test_admin_test_private_needs_binding(self):
        r = self.hub.test_robot("测试", "正文", self.token)
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "robot_user_not_bound")
        res = self.bindings.request_code("wxid_tao", "")
        self.bindings.confirm("87654321", "涛", res["bindToken"])
        r2 = self.hub.test_robot("测试", "正文", self.token)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["target"], "wxid_tao")
        self.assertEqual(r2["targetType"], "user")


class TestRobotAppChannel(unittest.TestCase):
    """App 专用机器人通道：本人绑定、订阅、测试、立即解绑。"""
    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()
        self.view, _ = self.hub.register(code="123456", username="涛", bark_key=KEY_A)
        self.token = self.view["token"]
        q = wr.RobotQueue(Path(self.tmp.name) / "robot.json", token="test-token", codes=["9823"])
        q.bindings = wr.RobotBindings(Path(self.tmp.name) / "bind.json",
                                      code_provider=lambda: "87654321")
        self.hub.robot_queue = q
        self.hub.set_admin_settings({"robot": {
            "enabled": True, "houseGroupId": "12345678@chatroom",
            "robotWxId": "wxid_robot_demo", "robotName": "公寓管家机器人",
            "modules": {"system": True, "meter": True, "house": True,
                        "todo": True, "business": True},
            "users": [],
        }})
        res = q.bindings.request_code("wxid_tao_demo_123456", "涛")
        q.bindings.confirm("87654321", "涛", res["bindToken"])
        # confirm 返回 userToken 可能按用户名查；直接写入当前 nt_ 令牌，模拟绑定链接落库。
        q.bindings.doc["bindings"][self.token] = {
            "wxid": "wxid_tao_demo_123456", "wxName": "涛",
            "username": "涛", "enabled": True, "boundAt": "2026-12-08 10:00:00",
        }
        q.bindings._save()
        self.q = q

    def tearDown(self):
        self.tmp.cleanup()

    def test_robot_app_view_and_user_subscription(self):
        self.q.pull(0, 10)  # 最近拉取，插件判在线
        v = self.hub.robot_app_view(self.token)
        self.assertTrue(v["ok"])
        self.assertTrue(v["configured"])
        self.assertEqual(v["binding"]["label"], "涛")
        self.assertEqual(v["robot"]["wxid"], "wxid_robot_demo")
        self.assertTrue(v["healthy"])
        out = self.hub.set_robot_user(self.token, {"modules": {"meter": False}})
        self.assertFalse(out["modules"]["meter"])
        self.assertTrue(out["modules"]["todo"])
        # 其他用户/全局配置不被影响
        self.assertTrue(out["globalModules"]["meter"])

    def test_house_group_name_lifecycle_and_invalid_mark(self):
        r = self.hub.set_robot_house_group("111@chatroom", name="米兰房源一群")
        self.assertTrue(r["ok"])
        self.assertEqual(r["groupName"], "米兰房源一群")
        info = self.hub.robot_info()
        self.assertEqual(info["houseGroupId"], "111@chatroom")
        self.assertEqual(info["houseGroupName"], "米兰房源一群")
        self.assertTrue(info["houseConfigured"])
        self.assertFalse(info["houseGroupInvalid"])

        # 后台手工换成另一个群但没带群名：旧群名不能继续挂在新群 ID 上。
        self.hub.set_admin_settings({"robot": {"houseGroupId": "222@chatroom"}})
        info = self.hub.robot_info()
        self.assertEqual(info["houseGroupId"], "222@chatroom")
        self.assertEqual(info["houseGroupName"], "")

        # 填了非法 ID：原始内容保留并标记异常，不能静默当成“未设置”。
        self.hub.set_admin_settings({"robot": {"houseGroupId": "wxid_oops"}})
        info = self.hub.robot_info()
        self.assertTrue(info["houseGroupInvalid"])
        self.assertFalse(info["houseConfigured"])
        self.assertEqual(info["houseGroupRawId"], "wxid_oops")

        # 插件写入入口同样拒绝非群 ID。
        self.assertFalse(self.hub.set_robot_house_group("wxid_bad")["ok"])

    def test_bind_wx_name_persisted(self):
        # 插件在「绑定」请求里上报的备注/昵称，先随绑定码记录保存，confirm 成功后转入绑定表。
        code = self.q.bindings.request_code("wxid_nick_1", "康(阿康)")
        rec = self.q.bindings.doc["codes"][code["bindToken"]]
        self.assertEqual(rec["wxid"], "wxid_nick_1")
        self.assertEqual(rec["wxName"], "康(阿康)")

    def test_robot_test_and_unbind(self):
        self.q.pull(0, 10)
        r = self.hub.test_robot(user_token=self.token)
        self.assertTrue(r["ok"])
        self.assertEqual(r["targetType"], "user")
        pending = self.q.pull(0, 10)
        self.assertEqual(len(pending), 1)
        u = self.hub.unbind_robot_user(self.token)
        self.assertTrue(u["ok"])
        v = self.hub.robot_app_view(self.token)
        self.assertFalse(v["configured"])
        self.assertEqual(v["state"], "gray")

    def test_meter_invite_only_user_hidden_from_robot_list(self):
        meter_view, err = self.hub.provision_meter_tenant_user("tenant-meter", "网页房东")
        self.assertIsNone(err)

        info = self.hub.robot_info()
        tokens = {u["userToken"] for u in info["users"]}
        self.assertIn(self.token, tokens)
        self.assertNotIn(meter_view["token"], tokens)
        self.assertEqual(info["configuredUsers"], 1)

    def test_remove_robot_user_unbinds_hides_and_allows_rebind(self):
        result = self.hub.remove_robot_user(self.token)

        self.assertTrue(result["ok"])
        self.assertTrue(result["removed"])
        self.assertTrue(result["bindingRemoved"])
        self.assertIsNone(self.q.bindings.binding_for_user(self.token))
        self.assertEqual(self.hub.robot_info()["users"], [])

        raw_robot = self.hub._admin_push().get("robot") or {}
        self.assertNotIn(self.token, raw_robot.get("users") or {})
        self.assertIn(self.token, raw_robot.get("removedUsers") or {})

        # 后台保存其他机器人设置时，不能把“已移除”标记冲掉。
        self.hub.set_robot({"enabled": True, "users": []})
        raw_robot = self.hub._admin_push().get("robot") or {}
        self.assertIn(self.token, raw_robot.get("removedUsers") or {})

        # 用户以后重新完成微信绑定，应作为新的真实接入重新显示。
        self.q.bindings.doc["bindings"][self.token] = {
            "wxid": "wxid_rebound", "wxName": "涛", "enabled": True,
            "boundAt": "2026-12-22 16:30:00",
        }
        self.q.bindings._save()
        tokens = {u["userToken"] for u in self.hub.robot_info()["users"]}
        self.assertIn(self.token, tokens)


class TestSubscriptions(unittest.TestCase):
    """统一订阅：板块主/备通道、接收人和故障切换。"""

    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()
        self.u1, _ = self.hub.register(code="123456", username="涛", bark_key=KEY_A,
                                       device_name="涛的手机")
        self.u2, _ = self.hub.register(code="123456", username="康", bark_key=KEY_B,
                                       device_name="康的手机")
        self.t1, self.t2 = self.u1["token"], self.u2["token"]
        self.hub.set_admin_settings({"subscriptions": {"enabled": True}})

    def tearDown(self):
        self.tmp.cleanup()

    def _bind(self, token, user_id):
        self.hub.set_wecom(token, {"enabled": True, "userId": user_id})

    def test_default_routes_and_admin_recipients(self):
        cfg = self.hub._admin_push()["subscriptions"]
        self.assertTrue(cfg["enabled"])
        self.assertEqual(cfg["modules"]["house"]["primary"], "robot")
        self.assertEqual(cfg["modules"]["house"]["backup"], "wecom")
        for module in ("meter", "todo", "business", "system"):
            self.assertEqual(cfg["modules"][module]["primary"], "wecom")
            self.assertEqual(cfg["modules"][module]["backup"], "bark")
        self.assertEqual(cfg["modules"]["system"]["recipients"]["mode"], "admins")

    def test_house_robot_offline_falls_back_to_wecom(self):
        self._bind(self.t1, "tao")
        self.hub.set_admin_settings({"wecom": {"enabled": True,
                                               "relayUrl": "http://relay.local"}})
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            r = self.hub.dispatch(self.t1, "house", "house_add", "房源新增", "机器人离线")
        self.assertTrue(r["ok"])
        self.assertEqual(r["route"]["used"], "wecom")
        self.assertTrue(r["route"]["primaryUnavailable"])
        relay.assert_called_once()
        self.assertEqual(self.sender.calls, [])

    def test_house_backup_ignores_legacy_channel_modules(self):
        """生产曾出现 channelModules.wecom.house=false，不能因此废掉企微备选。"""
        self._bind(self.t1, "tao")
        self.hub.set_admin_settings({
            "channelModules": {"wecom": {"house": False}},
            "wecom": {"enabled": True, "relayUrl": "http://relay.local"},
        })
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            r = self.hub.dispatch(self.t1, "house", "house_add", "房源新增", "机器人离线")
        self.assertTrue(r["ok"])
        self.assertEqual(r["route"]["used"], "wecom")
        self.assertEqual(r["route"]["backup"], "wecom")
        self.assertTrue(r["route"]["primaryUnavailable"])
        relay.assert_called_once()

    def test_meter_wecom_failure_falls_back_to_bark(self):
        self._bind(self.t1, "tao")
        self.hub.set_admin_settings({"wecom": {"enabled": True,
                                               "relayUrl": "http://relay.local"}})
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": False, "error": "relay down"}):
            r = self.hub.dispatch(self.t1, "meter", "low", "电表低电量", "企微失败")
        self.assertTrue(r["ok"])
        self.assertEqual(r["route"]["used"], "wecom")
        self.assertEqual(r["route"]["backupUsed"], "bark")
        self.assertEqual(len(self.sender.calls), 1)

    def test_custom_recipients_filter(self):
        self.hub.set_admin_settings({"subscriptions": {
            "enabled": True,
            "modules": {"business": {"recipients": {"mode": "custom",
                                                    "tokens": [self.t1]}}},
        }})
        r1 = self.hub.dispatch(self.t1, "business", "rent", "收租", "只给涛")
        r2 = self.hub.dispatch(self.t2, "business", "rent", "收租", "不给康")
        self.assertTrue(r1["ok"])
        self.assertEqual(r2["reason"], "not_in_recipients")
        self.assertEqual(self.sender.keys(), [KEY_A])

    def test_system_notice_goes_to_admin_only(self):
        doc = self.hub.store.doc()
        doc["users"][self.t1]["role"] = "admin"
        self.hub.store.save(doc)
        self._bind(self.t1, "tao")
        self.hub.set_admin_settings({"wecom": {"enabled": True,
                                               "relayUrl": "http://relay.local"}})
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            r1 = self.hub.dispatch(self.t1, "system", "robot_offline", "机器人掉线", "通知")
            r2 = self.hub.dispatch(self.t2, "system", "robot_offline", "机器人掉线", "通知")
        self.assertTrue(r1["ok"])
        self.assertEqual(r2["reason"], "not_in_recipients")
        relay.assert_called_once()

    def test_security_system_notice_uses_subscription_channel(self):
        doc = self.hub.store.doc()
        doc["users"][self.t1]["role"] = "admin"
        self.hub.store.save(doc)
        self._bind(self.t1, "tao")
        self.hub.set_admin_settings({"wecom": {"enabled": True,
                                               "relayUrl": "http://relay.local"}})
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True, "msgid": "m-sec"}) as relay:
            result = self.hub.system_notice(
                "【安全事件】后台登录失败",
                "来源 IP：203.0.113.10\n请求：POST /admin/api/login",
                event="admin_login_failed",
                data={"actor": "admin", "ip": "203.0.113.10",
                      "path": "/admin/api/login", "status": "401"})
        self.assertTrue(result["ok"])
        relay.assert_called_once()
        payload = relay.call_args.kwargs.get("payload") or relay.call_args.args[2]
        self.assertEqual(payload["event"], "admin_login_failed")
        self.assertIn("203.0.113.10", payload["body"])

    def test_ops_alias_uses_system_module_recipients(self):
        """旧 ops_disk_low 归一到 disk_low；系统子事件接收人已下线，统一用板块接收人。"""
        self.hub.set_admin_settings({"subscriptions": {"enabled": True, "modules": {
            "system": {"recipients": {"mode": "custom", "tokens": [self.t2]},
                      "events": {"disk_low": {"enabled": True}}}}}})
        self._bind(self.t2, "kang")
        self.hub.set_admin_settings({"wecom": {"enabled": True,
                                               "relayUrl": "http://relay.local"}})
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            r = self.hub.dispatch(self.t2, "system", "ops_disk_low", "磁盘不足", "测试")
        self.assertTrue(r["ok"])
        relay.assert_called_once()

    def test_robot_group_event_only_enqueues_once(self):
        q = wr.RobotQueue(os.path.join(self.tmp.name, "queue.json"),
                          token="robot-token", codes=["9823"])
        q.pull(0, 10)
        self.hub.robot_queue = q
        self.hub.set_admin_settings({"robot": {"enabled": True,
                                               "houseGroupId": "123@chatroom"}})
        r = self.hub.broadcast("house", "house_add", "房源新增", "同一条群消息")
        self.assertEqual(r["robotUsers"], 2)
        pending = q.pull(0, 20)
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["target"], "123@chatroom")
        self.assertEqual(pending[0]["status"], "claimed")


class TestRobotFallback(unittest.TestCase):
    def setUp(self):
        self.tmp, self.hub, self.sender = make_hub()
        self.u1, _ = self.hub.register(code="123456", username="涛", bark_key=KEY_A,
                                       device_name="涛的手机")
        self.t1 = self.u1["token"]
        self.hub.set_wecom(self.t1, {"enabled": True, "userId": "tao"})
        self.hub.set_admin_settings({"subscriptions": {"enabled": True}})
        self.hub.set_admin_settings({"wecom": {"enabled": True,
                                               "relayUrl": "http://relay.local"}})
        self.q = wr.RobotQueue(os.path.join(self.tmp.name, "queue.json"),
                               token="robot-token", codes=["9823"])
        self.q.pull(0, 10)
        self.hub.robot_queue = self.q
        self.hub.set_admin_settings({"robot": {"enabled": True,
                                               "houseGroupId": "123@chatroom"}})

    def tearDown(self):
        self.tmp.cleanup()

    def test_unclaimed_robot_message_falls_back_to_wecom(self):
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            res = self.hub.dispatch(self.t1, "house", "house_add", "房源新增", "插件离线")
            rid = int(res["robotId"])
            for it in self.q.doc["items"]:
                if int(it["id"]) == rid:
                    it["ts"] = 1
                    it["status"] = "pending"
            self.q._save()
            out = self.hub.fallback_unclaimed_robot_events(ttl=30)
        self.assertGreaterEqual(out["fallback"], 1)
        relay.assert_called()
        self.assertEqual(self.q.item(rid)["status"], "cancelled")

    def test_fresh_claimed_message_is_not_duplicated_to_wecom(self):
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            res = self.hub.dispatch(self.t1, "house", "house_add", "房源新增", "插件已领取")
            rid = int(res["robotId"])
            # 插件已拉取但还没 ack，属于“发送中”，不能立刻切企微造成双发。
            self.q.pull(0, 10)
            out = self.hub.fallback_unclaimed_robot_events(ttl=1)
        self.assertEqual(self.q.item(rid)["status"], "claimed")
        self.assertGreaterEqual(out["claimed"], 1)
        relay.assert_not_called()

    def test_exhausted_claimed_message_falls_back_after_cas(self):
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            res = self.hub.dispatch(self.t1, "house", "house_add", "房源新增", "反复失败")
            rid = int(res["robotId"])
            self.q.pull(0, 10)
            with self.q.lock:
                for it in self.q.doc["items"]:
                    if int(it["id"]) == rid:
                        it["claim_count"] = wr.MAX_CLAIM_COUNT
                self.q._save()
            out = self.hub.fallback_unclaimed_robot_events(ttl=1)
        self.assertGreaterEqual(out["exhausted"], 1)
        relay.assert_called()
        self.assertEqual(self.q.item(rid)["status"], "cancelled")

    def test_claimed_that_acked_delivered_does_not_fallback(self):
        with mock.patch.object(self.hub, "_wecom_relay",
                               return_value={"ok": True}) as relay:
            res = self.hub.dispatch(self.t1, "house", "house_add", "房源新增", "刚好送达")
            rid = int(res["robotId"])
            self.q.pull(0, 10)
            # 耗尽条件成立，但兜底前插件补来了 ack。
            self.q.ack([rid])
            out = self.hub.fallback_unclaimed_robot_events(ttl=1)
        self.assertEqual(self.q.item(rid)["status"], "delivered")
        relay.assert_not_called()
        self.assertEqual(out["fallback"], 0)
