"""公寓管家机器人管理员指令测试。"""

from __future__ import annotations

import tempfile
import time
import unittest

from robot_admin import HELP_TEXT, RobotAdmin
from robot_commands import RobotCommandBook, RobotCommandStore


class FakeBindings:
    def __init__(self, wxid: str, token: str) -> None:
        self.wxid = wxid
        self.token = token

    def binding_by_wxid(self, wxid: str):
        if wxid != self.wxid:
            return None
        return {"wxid": self.wxid, "userToken": self.token, "wxName": "涛"}

    def binding_for_user(self, token: str):
        if token != self.token:
            return None
        return {"wxid": self.wxid, "userToken": self.token, "wxName": "涛"}


class FakePullDiary:
    def __init__(self, rows: list[dict]) -> None:
        self.rows = rows

    def recent(self, limit: int = 10):
        return self.rows[-limit:]


class FakeQueue:
    def __init__(self, wxid: str, token: str) -> None:
        self.bindings = FakeBindings(wxid, token)
        self.pull_diary = FakePullDiary([])


class FakeStore:
    def __init__(self, users: dict) -> None:
        self.users = users

    def doc(self):
        return {"users": self.users}


class FakeHub:
    def __init__(self, users: dict, wxid: str = "wxid_tao", token: str = "tk1") -> None:
        self.store = FakeStore(users)
        self.robot_queue = FakeQueue(wxid, token)
        self.wxid = wxid
        self.token = token

    def robot_info(self):
        return {
            "online": True,
            "queue": {"pending": 2, "pulled": 8},
            "houseConfigured": True,
            "boundUsers": 1,
            "serverTime": "2026-12-08 20:00:00",
            "bindings": [{"userToken": self.token, "wxName": "涛"}],
        }

    def channels_status(self, token: str):
        return {"channels": [
            {"key": "bark", "name": "BARK", "enabled": True},
            {"key": "robot", "name": "微信机器人", "enabled": True},
        ]}

    def test_robot(self, **kwargs):
        return {"ok": True, "id": 7}


class FakeHouse:
    def __init__(self) -> None:
        self.calls = []
        self.rows = [
            {"roomKey": "1-2334上", "tower": "1",
             "fields": {"tower": "1", "status": "available", "price": 1100,
                        "landlord": "康", "layout": "单间", "password": "abc123",
                        "remark": "全屋定制"}},
            {"roomKey": "2-1418下", "tower": "2",
             "fields": {"tower": "2", "status": "rented", "price": 900,
                        "landlord": "业主", "layout": "单间", "password": "xyz789"}},
            # 生产 HouseConsole.list 实际返回平铺字段，不是 fields 子对象。
            {"roomKey": "1-2325下", "tower": "1", "status": "available",
             "price": 1000, "landlord": "康", "layout": "单间", "password": "",
             "remark": "", "media": [{"id": 1}, {"id": 2}]},
        ]

    def list(self, q: str = "", tower: str = "", status: str = "", **kwargs):
        self.calls.append({"q": q, "tower": tower, "status": status})
        rows = []
        for h in self.rows:
            f = h.get("fields") if isinstance(h.get("fields"), dict) else h
            if q and q not in str(h.get("roomKey") or ""):
                continue
            if tower and str(f.get("tower")) != str(tower):
                continue
            if status and str(f.get("status")) != str(status):
                continue
            rows.append(h)
        return {"houses": rows, "stats": {"total": 2, "available": 1, "rented": 1,
                                         "tower1": 1, "tower2": 1}}


class FakeMeter:
    def __init__(self) -> None:
        self.queries: list[tuple[str, str]] = []
        self.add_calls: list[tuple[str, str, str]] = []
        self.rows = [
            {"device": "iPhone", "hub": {"username": "涛", "bound": True}, "meters": [
                {"room": "1-2334上", "uid": "012348", "shengyu": 3.2, "low": True, "lastOkTs": 100,
                 "time": "2026-12-09 10:00:00"},
                {"room": "1-2336下", "uid": "012999", "shengyu": 1.0, "low": True, "lastOkTs": 300,
                 "time": "2026-12-09 11:00:00"},
            ]},
            {"device": "Android", "hub": {"username": "康", "bound": True}, "meters": [
                {"room": "2-1418下", "uid": "021006", "shengyu": 20, "low": False, "lastOkTs": 200,
                 "time": "2026-12-09 09:30:00"},
            ]},
        ]

    def query_meter_once(self, token: str, uid: str):
        self.queries.append((token, uid))
        if uid == "999999":
            return {"ok": False, "error": "meter_query_failed",
                    "message": "平台查不到这块表"}
        return {"ok": True, "uid": uid, "room": "1-2400上", "roomDisplay": "1-2400上",
                "reading": {"shengyu": "88.8", "leiji": "1200", "zhuangtai": "正常",
                            "shijian": "2026-12-09 12:00:00"},
                "shengyu": 88.8, "low": False, "threshold": 30.0}

    def add_meter(self, token: str, uid: str, room: str = ""):
        self.add_calls.append((token, uid, room))
        for t in self.tenants()["tenants"]:
            if str((t.get("hub") or {}).get("username")) != "涛":
                continue
            for m in t.get("meters") or []:
                if str(m.get("uid")) == uid:
                    return {"ok": True, "added": False, "duplicate": True, "uid": uid,
                            "room": m.get("room") or room, "roomDisplay": m.get("room") or room}
            q = self.query_meter_once(token, uid)
            if not q.get("ok"):
                return q
            t.setdefault("meters", []).append({"uid": uid, "room": room or q["room"], "low": False})
            return {"ok": True, "added": True, "duplicate": False, "uid": uid,
                    "room": room or q["room"], "roomDisplay": room or q["room"],
                    "reading": q["reading"], "shengyu": q["shengyu"], "low": q["low"]}
        return {"ok": False, "error": "tenant_not_found", "message": "当前账号还没有电表账户"}

    def tenants(self):
        return {"summary": {"tenants": 2, "meters": sum(len(t.get("meters") or []) for t in self.rows)},
                "tenants": self.rows}


def _users_with_reminders(role: str = "admin") -> dict:
    now = time.time()
    return {"tk1": {
        "username": "涛", "role": role,
        "events": [{"module": "todo", "title": "旧事件待办", "createdAt": "10:00"}],
        "reminders": {
            "dev1": [
                {"id": "todo-1", "module": "todo", "title": "换门锁",
                 "body": "1-2334上 换门锁", "due_at": now - 60},
                {"id": "biz-rent-1", "module": "business", "title": "收租提醒",
                 "body": "1-2334上 本月租金 1100 元", "due_at": now + 3600},
            ],
            "dev2": [
                {"id": "todo-1", "module": "todo", "title": "换门锁",
                 "body": "1-2334上 换门锁", "due_at": now - 60},
            ],
        },
    }}


class RobotAdminTest(unittest.TestCase):
    def setUp(self) -> None:
        self.hub = FakeHub(_users_with_reminders())
        self.house = FakeHouse()
        self.admin = RobotAdmin(self.hub, house_admin=self.house, meter_admin=FakeMeter())

    def test_menu_lists_apartment_business_and_marks_mahjong_optional(self):
        self.assertIn("11 经营", HELP_TEXT)
        self.assertIn("麻将（附加功能）", HELP_TEXT)
        res = self.admin.handle(self.hub.wxid, "涛", "菜单")
        self.assertEqual(res["reply"], HELP_TEXT)

    def test_online_check_returns_last_ten_ascending_with_query_time_last(self):
        rows = [
            {"ts": f"2026-12-31 13:50:{sec:02d}"} for sec in range(12)
        ]
        self.hub.robot_queue.pull_diary = FakePullDiary(rows)
        res = self.admin.handle(self.hub.wxid, "涛", "查在线")
        self.assertEqual(res["command"], "admin.online_check")
        lines = res["reply"].splitlines()
        self.assertEqual(lines[0], "【查在线】最近10次握手时间（升序）")
        self.assertEqual(lines[1:11], [f"2026-12-31 13:50:{sec:02d}" for sec in range(2, 12)])
        self.assertTrue(lines[-1].startswith("查询时间："))
        self.assertEqual(len(lines), 12)
        self.assertNotIn("13:50:00", res["reply"])
        self.assertNotIn("13:50:01", res["reply"])
        self.assertNotIn("ip", res["reply"].lower())

    def test_online_check_numeric_14_and_empty_diary(self):
        res = self.admin.handle(self.hub.wxid, "涛", "14")
        self.assertEqual(res["command"], "admin.online_check")
        self.assertIn("暂无握手记录", res["reply"])
        self.assertTrue(res["reply"].splitlines()[-1].startswith("查询时间："))

    def test_todo_uses_reminders_and_shows_due_state(self):
        res = self.admin.handle(self.hub.wxid, "涛", "待办")
        self.assertIn("共 1 条", res["reply"])
        self.assertIn("换门锁", res["reply"])
        self.assertIn("已到点", res["reply"])
        self.assertNotIn("旧事件待办", res["reply"])

    def test_business_query_only_returns_business_reminders(self):
        res = self.admin.handle(self.hub.wxid, "涛", "经营")
        self.assertIn("收租提醒", res["reply"])
        self.assertIn("1-2334上", res["reply"])
        self.assertNotIn("换门锁", res["reply"])


    def test_custom_aliases_drive_same_function_and_menu(self):
        with tempfile.TemporaryDirectory() as home:
            store = RobotCommandStore(home)
            res = store.save({"commands": {
                "admin.meter_detail": {"aliases": ["电表查询"], "enabled": True},
                "admin.users": {"aliases": ["账号"], "enabled": True},
            }})
            self.assertTrue(res["ok"])
            self.admin.book = RobotCommandBook(home)
            hit = self.admin.handle(self.hub.wxid, "涛", "电表查询 012348")
            self.assertTrue(hit["ok"])
            self.assertIn("012348", hit["reply"])
            old = self.admin.handle(self.hub.wxid, "涛", "查电表 012348")
            self.assertIsNone(old.get("command"))
            self.assertIn("不认识的指令", old["reply"])
            menu = self.admin.handle(self.hub.wxid, "涛", "菜单")["reply"]
            self.assertIn("5 电表查询", menu)
            self.assertIn("6 账号", menu)

    def test_store_rejects_plugin_fixed_and_duplicate_alias(self):
        with tempfile.TemporaryDirectory() as home:
            store = RobotCommandStore(home)
            res = store.save({"commands": {"plugin.bind": {"aliases": ["绑定我"]}}})
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "readonly_command")
            res = store.save({"commands": {
                "admin.meter_detail": {"aliases": ["账号"]},
                "admin.users": {"aliases": ["账号"]},
            }})
            self.assertFalse(res["ok"])
            self.assertEqual(res["error"], "alias_duplicate")

    def test_numeric_keys_still_point_to_function_after_alias_change(self):
        with tempfile.TemporaryDirectory() as home:
            store = RobotCommandStore(home)
            store.save({"commands": {"admin.overview": {"aliases": ["总览"]}}})
            self.admin.book = RobotCommandBook(home)
            res = self.admin.handle(self.hub.wxid, "涛", "1")
            self.assertEqual(res["command"], "admin.overview")
            store.save({"commands": {"admin.overview": {"aliases": ["总览"], "enabled": False}}})
            self.admin.book = RobotCommandBook(home)
            off = self.admin.handle(self.hub.wxid, "涛", "1")
            self.assertIsNone(off.get("command"))
            self.assertTrue(off.get("ignored"))
            self.assertIn("概览", res["reply"])

    def test_admin_meter_lists_users_then_full_sorted_table(self):
        res = self.admin.handle(self.hub.wxid, "涛", "电表")
        self.assertIn("已接入用户", res["reply"])
        self.assertIn("涛", res["reply"])
        self.assertIn("康", res["reply"])

        res = self.admin.handle(self.hub.wxid, "涛", "查电表 涛")
        self.assertIn("电表 · 涛", res["reply"])
        self.assertIn("房号｜户号｜剩余电量｜抄表时间", res["reply"])
        self.assertIn("1-2336下｜012999｜1.0度｜12-09 11:00", res["reply"])
        self.assertIn("1-2334上｜012348｜3.2度｜12-09 10:00", res["reply"])
        self.assertNotIn("2-1418下", res["reply"])

    def test_menu_11_business_returns_reply(self):
        res = self.admin.handle(self.hub.wxid, "涛", "11")
        self.assertTrue(res.get("reply"))
        self.assertIn("经营提醒", res["reply"])

    def test_house_filter_accepts_tower_and_status(self):
        res = self.admin.handle(self.hub.wxid, "涛", "房源 2座 待租")
        self.assertIn("共 0 套", res["reply"])
        self.assertIn("没有符合条件的房源", res["reply"])
        self.assertEqual(self.house.calls[-1]["tower"], "2")
        self.assertEqual(self.house.calls[-1]["status"], "available")

    def test_house_detail_is_plaintext_and_blank_fields_use_dash(self):
        res = self.admin.handle(self.hub.wxid, "涛", "查房源 1-2334上")
        self.assertIn("密码：abc123", res["reply"])
        self.assertIn("租金：1100 元", res["reply"])
        self.assertIn("房东：康", res["reply"])
        self.assertIn("户型：单间", res["reply"])
        # 2-1418下 没有备注，空字段统一为 -
        res = self.admin.handle(self.hub.wxid, "涛", "查房源 2-1418下")
        self.assertIn("备注：-", res["reply"])
        self.assertIn("密码：xyz789", res["reply"])

        # 平铺字段同样要明文，空密码显示 -
        res = self.admin.handle(self.hub.wxid, "涛", "查房源 1-2325下")
        self.assertIn("租金：1000 元", res["reply"])
        self.assertIn("房东：康", res["reply"])
        self.assertIn("密码：-", res["reply"])
        self.assertIn("实拍：有（2 个文件）", res["reply"])

    def test_normal_user_gets_own_menu_and_only_own_data(self):
        hub = FakeHub(_users_with_reminders("user"))
        admin = RobotAdmin(hub, house_admin=self.house, meter_admin=FakeMeter())
        res = admin.handle(hub.wxid, "涛", "菜单")
        self.assertFalse(res["admin"])
        self.assertIn("用户菜单", res["reply"])
        self.assertNotIn("管理员菜单", res["reply"])

        res = admin.handle(hub.wxid, "涛", "1")
        self.assertIn("我的数据 · 涛", res["reply"])
        self.assertIn("电表：1 个账户｜2 台", res["reply"])

        res = admin.handle(hub.wxid, "涛", "我的电表")
        self.assertIn("房号｜户号｜剩余电量｜抄表时间", res["reply"])
        self.assertIn("1-2336下", res["reply"])
        self.assertNotIn("2-1418下", res["reply"])

        res = admin.handle(hub.wxid, "涛", "我的待办")
        self.assertIn("换门锁", res["reply"])

        res = admin.handle(hub.wxid, "涛", "我的经营")
        self.assertIn("收租提醒", res["reply"])
        self.assertNotIn("换门锁", res["reply"])

        res = admin.handle(hub.wxid, "涛", "房源")
        self.assertIn("共 3 套", res["reply"])

    def test_admin_direct_query_unbound_meter(self):
        res = self.admin.handle(self.hub.wxid, "涛", "直接查 012348")
        self.assertIn("直查电表 1-2400上", res["reply"])
        self.assertIn("户号：012348", res["reply"])
        self.assertIn("剩余：88.8 度", res["reply"])
        self.assertEqual(self.admin.meter.queries[-1], (self.hub.token, "012348"))

    def test_admin_add_meter_checks_then_saves(self):
        res = self.admin.handle(self.hub.wxid, "涛", "新增电表 1-2400上 654321")
        self.assertIn("已新增电表 · 涛", res["reply"])
        self.assertIn("户号：654321", res["reply"])
        self.assertIn("当前剩余：88.8 度", res["reply"])
        self.assertEqual(self.admin.meter.add_calls[-1], (self.hub.token, "654321", "1-2400上"))
        res = self.admin.handle(self.hub.wxid, "涛", "我的电表")
        self.assertIn("654321", res["reply"])

    def test_add_meter_rejects_unqueryable_uid(self):
        res = self.admin.handle(self.hub.wxid, "涛", "新增电表 1-2400上 999999")
        self.assertIn("未新增电表", res["reply"])
        self.assertIn("平台查不到这块表", res["reply"])

    def test_normal_user_can_direct_query_and_add_own_meter(self):
        hub = FakeHub(_users_with_reminders("user"))
        meter = FakeMeter()
        admin = RobotAdmin(hub, house_admin=self.house, meter_admin=meter)
        res = admin.handle(hub.wxid, "涛", "查电表 777777")
        self.assertIn("直查电表 1-2400上", res["reply"])
        self.assertIn("还没加入你的电表清单", res["reply"])
        self.assertEqual(meter.queries[-1], (hub.token, "777777"))

        res = admin.handle(hub.wxid, "涛", "9")
        self.assertIn("格式：新增电表", res["reply"])
        res = admin.handle(hub.wxid, "涛", "新增电表 1-2400上 777777")
        self.assertIn("已新增电表 · 涛", res["reply"])
        self.assertEqual(meter.add_calls[-1], (hub.token, "777777", "1-2400上"))

    def test_normal_user_cannot_use_global_admin_commands(self):
        hub = FakeHub(_users_with_reminders("user"))
        admin = RobotAdmin(hub, house_admin=self.house, meter_admin=FakeMeter())
        res = admin.handle(hub.wxid, "涛", "用户")
        self.assertFalse(res["admin"])
        self.assertIn("不认识的指令", res["reply"])
        self.assertNotIn("管理员", res["reply"].split("\n")[0])

    def test_overview_counts_reminders(self):
        res = self.admin.handle(self.hub.wxid, "涛", "1")
        self.assertIn("待办提醒 1 条", res["reply"])
        self.assertIn("经营提醒 1 条", res["reply"])

    def test_admin_casual_chat_is_ignored(self):
        res = self.admin.handle(self.hub.wxid, "涛", "今晚有空吗")
        self.assertTrue(res.get("ignored"))
        self.assertEqual(res.get("reply"), "")

    def test_unbound_wechat_meter_commands_are_denied_with_bind_guide(self):
        for text in ("我的电表", "直接查 011122", "查电表 011122"):
            with self.subTest(text=text):
                res = self.admin.handle("removed-wxid", "陌生人", text)
                self.assertFalse(res.get("ignored"))
                self.assertTrue(res.get("accessRequired"))
                self.assertIn("还没有接入", res["reply"])
                self.assertIn("发送「绑定」", res["reply"])

    def test_unbound_wechat_casual_chat_stays_silent(self):
        res = self.admin.handle("removed-wxid", "陌生人", "你好")
        self.assertTrue(res.get("ignored"))
        self.assertEqual(res.get("reply"), "")

    def test_unknown_command_like_text_gets_menu(self):
        res = self.admin.handle(self.hub.wxid, "涛", "房源 3座")
        self.assertIn("共", res["reply"])
        res = self.admin.handle(self.hub.wxid, "涛", "用户 列表")
        self.assertIn("不认识的指令", res["reply"])

    def test_new_command_needs_only_server_change(self):
        # 插件已不再维护指令白名单；这里模拟服务端新增一个指令别名。
        self.assertTrue(self.admin._commandish("经营"))
        self.assertTrue(self.admin._commandish("房源 2座 待租"))
        self.assertFalse(self.admin._commandish("今晚有空吗"))


if __name__ == "__main__":
    unittest.main()
