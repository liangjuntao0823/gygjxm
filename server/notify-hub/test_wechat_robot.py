# -*- coding: utf-8 -*-
import json
import tempfile
import unittest
from pathlib import Path

import wechat_robot as wr


class RobotQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "robot_queue.json"
        self.q = wr.RobotQueue(self.path, token="test-token", codes=["9823"])
        self.q.group_provider = lambda: "test@chatroom"

    def tearDown(self):
        self.tmp.cleanup()

    def test_enqueue_pull_ack(self):
        eid = self.q.enqueue("house", "change", "房源变更", "1座2334已上架")
        self.assertIsNotNone(eid)
        items = self.q.pull(0, 10)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["id"], eid)
        self.assertEqual(items[0]["status"], "claimed")
        self.assertEqual(self.q.ack([eid]), 1)
        self.assertEqual(self.q.pull(0, 10), [])
        self.assertEqual(self.q.stats()["pending"], 0)

    def test_dedupe_same_key_and_same_text(self):
        first = self.q.enqueue("house", "change", "标题", "正文", idem_key="k1")
        self.assertIsNotNone(first)
        # 同一 idem_key 返回已有队列 id，供按用户逐个 dispatch 时复用同一条群消息。
        self.assertEqual(self.q.enqueue("house", "change", "标题", "正文", idem_key="k1"),
                         first)
        self.assertEqual(self.q.enqueue("house", "change", "标题", "正文"), first)
        self.assertIsNotNone(self.q.enqueue("house", "change", "标题2", "正文2"))
        self.assertEqual(len(self.q.pull(0, 10)), 2)

    def test_persist_and_seq(self):
        eid = self.q.enqueue("meter", "low", "低电量", "2-1418")
        q2 = wr.RobotQueue(self.path, token="test-token", codes=["9823"])
        q2.group_provider = lambda: "test@chatroom"
        self.assertEqual(q2.pull(0, 10)[0]["id"], eid)
        self.assertEqual(q2.doc["seq"], eid)
        eid2 = q2.enqueue("meter", "low", "低电量2", "2-1418")
        self.assertEqual(eid2, eid + 1)

    def test_dynamic_read_code(self):
        code = {"v": "9823"}
        q = wr.RobotQueue(self.path, token="test-token", codes=[], code_provider=lambda: code["v"])
        self.assertTrue(q.code_ok("9823"))
        self.assertFalse(q.code_ok("90684585"))
        code["v"] = "4321"
        self.assertTrue(q.code_ok("4321"))
        self.assertFalse(q.code_ok("9823"))

    def test_since_filters_old(self):
        a = self.q.enqueue("a", "x", "A", "1")
        b = self.q.enqueue("a", "x", "B", "2")
        self.assertEqual([x["id"] for x in self.q.pull(a, 10)], [b])

    def test_claimed_lease_fields_and_exhaustion_by_count(self):
        eid = self.q.enqueue("house", "x", "T", "B")
        item = self.q.pull(0, 10)[0]
        self.assertEqual(item["status"], "claimed")
        self.assertIn("first_claimed_at", item)
        self.assertEqual(item["claim_count"], 1)
        # 刚领取、次数低，不算耗尽。
        self.assertFalse(self.q.claim_exhausted(item))
        # 插件持续发送失败、反复领取到上限，判定耗尽。
        item["claim_count"] = wr.MAX_CLAIM_COUNT
        self.assertTrue(self.q.claim_exhausted(item))
        # CAS 终结成功后状态变为 cancelled。
        self.assertTrue(self.q.cas_finish(eid, ("claimed",), "cancelled", "test"))
        self.assertEqual(self.q.item(eid)["status"], "cancelled")
        # 已不是 claimed，不能再次 CAS，防止重复补发。
        self.assertFalse(self.q.cas_finish(eid, ("claimed",), "cancelled", "test"))

    def test_exhaustion_by_first_claim_deadline(self):
        eid = self.q.enqueue("house", "x", "T", "B")
        item = self.q.pull(0, 10)[0]
        item["first_claimed_at"] = wr.time.time() - wr.CLAIM_DEADLINE_SEC - 1
        self.assertTrue(self.q.claim_exhausted(item))

    def test_cas_finish_fails_after_ack_delivered(self):
        eid = self.q.enqueue("house", "x", "T", "B")
        self.q.pull(0, 10)
        self.assertEqual(self.q.ack([eid]), 1)
        # 插件其实已发送并补 ack，兜底不能再把它取消去走企微。
        self.assertFalse(self.q.cas_finish(eid, ("claimed",), "cancelled", "race"))
        self.assertEqual(self.q.item(eid)["status"], "delivered")

    def test_cancel_refuses_claimed(self):
        eid = self.q.enqueue("house", "x", "T", "B")
        self.q.pull(0, 10)
        self.assertFalse(self.q.cancel(eid))
        self.assertEqual(self.q.item(eid)["status"], "claimed")

    def test_trim_keeps_active_while_capping_terminal(self):
        q = wr.RobotQueue(self.path, token="t", codes=["9823"], max_items=50)
        active_id = q.enqueue("house", "x", "未送达", "B")
        # 直接构造大量已终结历史，模拟长期运行后的队列文件。
        with q.lock:
            for i in range(300):
                q.doc["items"].append({
                    "id": 10000 + i, "status": "delivered", "ts": wr.time.time(),
                    "title": "old", "body": str(i)})
            q._trim_locked()
            q._save()
        statuses = [x["status"] for x in q.doc["items"]]
        # 未送达消息绝不能被 500/50 上限连带删掉。
        self.assertTrue(any(x["id"] == active_id for x in q.doc["items"]))
        self.assertLessEqual(sum(1 for s in statuses if s == "delivered"), 50)
        # 重启后同样保留 active。
        q2 = wr.RobotQueue(self.path, token="t", codes=["9823"], max_items=50)
        self.assertIsNotNone(q2.item(active_id))

    def test_default_keeps_all_terminal_records_and_paginates(self):
        with self.q.lock:
            for i in range(250):
                self.q.doc["items"].append({
                    "id": 20000 + i, "status": "delivered", "ts": wr.time.time(),
                    "title": f"history-{i}", "body": str(i)})
            self.q._trim_locked()
        self.assertEqual(len(self.q.doc["items"]), 250)

        page1 = self.q.snapshot_page(1, 100)
        self.assertEqual(page1["total"], 250)
        self.assertEqual(page1["pages"], 3)
        self.assertEqual(len(page1["items"]), 100)
        self.assertEqual(page1["items"][0]["id"], 20249)
        page3 = self.q.snapshot_page(3, 100)
        self.assertEqual(len(page3["items"]), 50)
        self.assertEqual(page3["items"][-1]["id"], 20000)

    def test_stats_exposes_claimed_breakdown(self):
        self.q.enqueue("house", "x", "T1", "B1")
        self.q.enqueue("house", "x", "T2", "B2")
        self.q.pull(0, 1)  # 只领取一条
        st = self.q.stats()
        self.assertEqual(st["pendingOnly"], 1)
        self.assertEqual(st["claimed"], 1)
        self.assertEqual(st["pending"], 2)

    def test_admin_cancel_terminates_claimed_while_auto_cancel_refuses(self):
        eid = self.q.enqueue("house", "x", "T", "B")
        self.q.pull(0, 10)
        # 自动 cancel 仍拒绝 claimed（防止与插件正在发送撞车双发）；人工强制作废可以。
        self.assertFalse(self.q.cancel(eid))
        res = self.q.admin_cancel(eid, actor="涛")
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "cancelled")
        item = self.q.item(eid)
        self.assertEqual(item["status"], "cancelled")
        self.assertEqual(item["cancelled_by"], "涛")
        self.assertEqual(item["finish_reason"], "admin_cancel")
        # 已终结不能重复作废。
        again = self.q.admin_cancel(eid, actor="涛")
        self.assertFalse(again["ok"])
        self.assertEqual(again["error"], "terminal")

    def test_admin_delete_only_terminal(self):
        first = self.q.enqueue("house", "x", "P", "B")
        second = self.q.enqueue("house", "x", "C", "B")
        self.q.pull(0, 10)  # 两条都进入 claimed
        # 在途消息禁止物理删除，需先作废。
        self.assertEqual(self.q.admin_delete(second)["error"], "not_terminal")
        self.q.admin_cancel(second, actor="涛")
        self.assertTrue(self.q.admin_delete(second)["ok"])
        self.assertIsNone(self.q.item(second))
        # 另一条仍在途，也不能直接删。
        self.assertEqual(self.q.admin_delete(first)["error"], "not_terminal")
        self.assertEqual(self.q.admin_delete(999999)["error"], "not_found")

    def test_admin_clear_terminal_keeps_active(self):
        active = self.q.enqueue("house", "x", "A", "B")
        done = self.q.enqueue("house", "x", "B", "B")
        cancelled = self.q.enqueue("house", "x", "C", "B")
        self.q.pull(0, 10)
        self.q.ack([done])
        self.q.admin_cancel(cancelled, actor="涛")
        res = self.q.admin_clear_terminal(actor="涛")
        self.assertEqual(res["removed"], 2)
        self.assertEqual([x["id"] for x in self.q.doc["items"]], [active])
        self.assertEqual(self.q.admin_clear_terminal()["removed"], 0)

    def test_snapshot_filter_and_active_first_order(self):
        with self.q.lock:
            self.q.doc["items"] = [
                {"id": 1, "status": "claimed", "title": "c1", "body": "x", "claim_count": 3},
                {"id": 2, "status": "pending", "title": "c2", "body": "x"},
                {"id": 3, "status": "delivered", "title": "c3", "body": "x"},
            ]
            self.q._save()
        allp = self.q.snapshot_page(1, 100)
        # 在途优先；同为在途按 id 倒序；终态即使 id 最大也排最后。
        self.assertEqual([x["id"] for x in allp["items"]], [2, 1, 3])
        self.assertEqual(allp["active"], 2)
        self.assertEqual(allp["pending"], 1)
        self.assertEqual(allp["claimed"], 1)
        self.assertEqual(allp["terminal"], 1)
        active = self.q.snapshot_page(1, 100, active_only=True)
        self.assertEqual([x["id"] for x in active["items"]], [2, 1])
        self.assertTrue(active["activeOnly"])
        claimed = self.q.snapshot_page(1, 100, status="claimed")
        self.assertEqual([x["id"] for x in claimed["items"]], [1])
        pending = self.q.snapshot_page(1, 100, status="pending,queued")
        self.assertEqual([x["id"] for x in pending["items"]], [2])


class PullDiaryTest(unittest.TestCase):
    def test_recent_returns_last_ten_ascending_and_skips_bad_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            diary = wr.PullDiary(Path(tmp) / "logs")
            for i in range(12):
                diary.append({"ts": f"2026-12-31 14:25:{i:02d}", "gapSec": 3})
            with diary.root.joinpath("pull-2026-12-31.jsonl").open("a", encoding="utf-8") as fh:
                fh.write("not-json\n")
            rows = diary.recent(10)
            self.assertEqual([r["ts"] for r in rows],
                             [f"2026-12-31 14:25:{i:02d}" for i in range(2, 12)])

    def test_recent_reads_previous_day_when_today_has_too_few(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "logs"
            root.mkdir()
            yesterday = wr.time.strftime(
                "%Y-%m-%d", wr.time.localtime(wr.time.time() - 86400)
            )
            today = wr.time.strftime("%Y-%m-%d")
            root.joinpath(f"pull-{yesterday}.jsonl").write_text(
                json.dumps({"ts": "2026-12-30 23:59:58"}) + "\n"
                + json.dumps({"ts": "2026-12-30 23:59:59"}) + "\n",
                encoding="utf-8",
            )
            root.joinpath(f"pull-{today}.jsonl").write_text(
                json.dumps({"ts": "2026-12-31 00:00:00"}) + "\n",
                encoding="utf-8",
            )
            rows = wr.PullDiary(root).recent(10)
            self.assertEqual(
                [r["ts"] for r in rows],
                ["2026-12-30 23:59:58", "2026-12-30 23:59:59", "2026-12-31 00:00:00"],
            )


class FakeHandler:
    def __init__(self, path, token="", body=None):
        self.path = path
        self.headers = {"Authorization": "Bearer " + token} if token else {}
        self.body = body
        self.sent = None
        self.code = None

    def _send(self, obj, code=200, extra_headers=None):
        self.sent = obj
        self.code = code

    def _read_json(self):
        return self.body


class RobotRouteTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.q = wr.RobotQueue(Path(self.tmp.name) / "q.json", token="test-token", codes=["9823"])

    def tearDown(self):
        self.tmp.cleanup()

    def test_auth_fail_and_ok(self):
        h = FakeHandler("/api/robot/pull?since=0")
        self.assertTrue(wr.route_request(h, "GET", "/api/robot/pull", self.q))
        self.assertEqual(h.code, 401)

        h = FakeHandler("/api/robot/pull?since=0", token="test-token")
        self.assertTrue(wr.route_request(h, "GET", "/api/robot/pull", self.q))
        self.assertEqual(h.code, 200)
        self.assertTrue(h.sent["ok"])

    def test_ack_route(self):
        eid = self.q.enqueue("house", "x", "T", "B")
        h = FakeHandler("/api/robot/ack", token="test-token", body={"ids": [eid]})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/ack", self.q))
        self.assertEqual(h.code, 200)
        self.assertEqual(h.sent["acked"], 1)

    def test_health_anonymous_minimal(self):
        h = FakeHandler("/api/robot/health")
        self.assertTrue(wr.route_request(h, "GET", "/api/robot/health", self.q))
        self.assertEqual(h.code, 200)
        self.assertTrue(h.sent["ok"])
        # 匿名探针不得暴露队列规模、最近拉取 IP、令牌配置等运行信息。
        self.assertNotIn("tokenConfigured", h.sent)
        self.assertNotIn("pending", h.sent)
        self.assertNotIn("lastPullIp", h.sent)

    def test_health_with_token_full_stats(self):
        h = FakeHandler("/api/robot/health", token="test-token")
        self.assertTrue(wr.route_request(h, "GET", "/api/robot/health", self.q))
        self.assertEqual(h.code, 200)
        self.assertIn("tokenConfigured", h.sent)
        self.assertIn("pendingOnly", h.sent)
        self.assertIn("claimed", h.sent)

    def test_command_reply_is_queued_not_inline(self):
        long_reply = "战绩" * 800  # 1600 字，超过普通推送 1000 截断
        self.q.command_handler = lambda wxid, name, text: {
            "ok": True, "reply": long_reply}
        h = FakeHandler("/api/robot/command", token="test-token",
                        body={"wxid": "wxid_tao", "text": "战绩"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/command", self.q))
        self.assertEqual(h.code, 200)
        self.assertTrue(h.sent["queued"])
        self.assertNotIn(long_reply, json.dumps(h.sent, ensure_ascii=False))
        self.assertEqual(h.sent["reply"], "")
        items = self.q.pull(0, 10)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["targetType"], "user")
        self.assertEqual(items[0]["targetUser"], "wxid_tao")
        self.assertEqual(items[0]["text"], long_reply)

    def test_command_repeated_query_not_deduped(self):
        self.q.command_handler = lambda wxid, name, text: {"ok": True, "reply": "同样的菜单"}
        ids = []
        for _ in range(2):
            h = FakeHandler("/api/robot/command", token="test-token",
                            body={"wxid": "wxid_tao", "text": "菜单"})
            wr.route_request(h, "POST", "/api/robot/command", self.q)
            ids.append(h.sent["robotId"])
        self.assertEqual(len(set(ids)), 2)
        self.assertEqual(len(self.q.pull(0, 10)), 2)

    def test_command_ignored_is_not_queued(self):
        self.q.command_handler = lambda wxid, name, text: {"ok": True, "ignored": True}
        h = FakeHandler("/api/robot/command", token="test-token",
                        body={"wxid": "wxid_tao", "text": "在吗"})
        wr.route_request(h, "POST", "/api/robot/command", self.q)
        self.assertTrue(h.sent.get("ignored"))
        self.assertNotIn("queued", h.sent)
        self.assertEqual(self.q.pull(0, 10), [])

    def test_command_without_wxid_falls_back_inline(self):
        self.q.command_handler = lambda wxid, name, text: {"ok": True, "reply": "原文回复"}
        h = FakeHandler("/api/robot/command", token="test-token",
                        body={"wxid": "", "text": "战绩"})
        wr.route_request(h, "POST", "/api/robot/command", self.q)
        # 没有私聊目标无法入队，保留旧的同步返回，避免回复丢失。
        self.assertEqual(h.sent["reply"], "原文回复")
        self.assertEqual(self.q.pull(0, 10), [])

    def test_token_by_enroll_code(self):
        h = FakeHandler("/api/robot/token", body={"code": "9823"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/token", self.q))
        self.assertEqual(h.code, 200)
        self.assertEqual(h.sent["token"], "test-token")

    def test_token_rejects_wrong_code(self):
        h = FakeHandler("/api/robot/token", body={"code": "1111"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/token", self.q))
        self.assertEqual(h.code, 401)

    def test_house_group_read_write(self):
        cfg = {"group": "", "name": ""}
        self.q.house_group_getter = lambda: cfg["group"]
        self.q.house_group_detail_getter = lambda: {
            "groupId": cfg["group"], "groupName": cfg["name"],
            "updatedAt": "2026-12-15 10:00:00", "source": "plugin"}

        def setter(group, source="plugin", name=""):
            cfg["group"] = group
            cfg["name"] = name
            return {"ok": True, "groupId": group, "groupName": name, "source": source}

        self.q.house_group_setter = setter
        h = FakeHandler("/api/robot/house/group", token="test-token")
        self.assertTrue(wr.route_request(h, "GET", "/api/robot/house/group", self.q))
        self.assertEqual(h.code, 200)
        self.assertEqual(h.sent["groupId"], "")
        self.assertEqual(h.sent["groupName"], "")

        h = FakeHandler("/api/robot/house/group", token="test-token",
                        body={"groupId": "45349751208@chatroom",
                              "groupName": "米兰房源一群"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/house/group", self.q))
        self.assertEqual(h.code, 200)
        self.assertTrue(h.sent["ok"])
        self.assertEqual(h.sent["groupId"], "45349751208@chatroom")
        self.assertEqual(h.sent["groupName"], "米兰房源一群")
        self.assertEqual(cfg["name"], "米兰房源一群")
        self.assertEqual(h.sent["source"], "plugin")

        # GET 应把群名/更新时间回给插件设置页。
        h = FakeHandler("/api/robot/house/group", token="test-token")
        self.assertTrue(wr.route_request(h, "GET", "/api/robot/house/group", self.q))
        self.assertEqual(h.sent["groupName"], "米兰房源一群")
        self.assertEqual(h.sent["updatedAt"], "2026-12-15 10:00:00")

        h = FakeHandler("/api/robot/house/group", token="test-token",
                        body={"groupId": "wxid_tao"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/house/group", self.q))
        self.assertEqual(h.code, 400)

    def test_mahjong_group_query_route(self):
        calls = []

        def query_handler(text, group_id="", sender_id="", sender_name=""):
            calls.append((text, group_id, sender_id, sender_name))
            return {"ok": True, "reply": "【战绩】" + text}

        self.q.mahjong_query = query_handler
        h = FakeHandler("/api/robot/mahjong/query", token="test-token",
                        body={"groupId": "123@chatroom", "text": "战绩",
                              "senderWxid": "wxid_tao", "senderName": "梁涛"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/mahjong/query", self.q))
        self.assertEqual(h.code, 200)
        self.assertIn("【战绩】战绩", h.sent["reply"])
        self.assertEqual(calls, [("战绩", "123@chatroom", "wxid_tao", "梁涛")])

        h = FakeHandler("/api/robot/mahjong/query", token="test-token",
                        body={"groupId": "wxid_tao", "text": "战绩"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/mahjong/query", self.q))
        self.assertEqual(h.code, 400)

    def test_bind_request_confirm_status_unbind(self):
        self.q.bindings = wr.RobotBindings(
            Path(self.tmp.name) / "b.json",
            user_lookup=lambda name: [{"token": "nt_tao", "username": "涛"}]
            if name == "涛" else [],
            code_provider=lambda: "87654321")
        h = FakeHandler("/api/robot/bind/request", token="test-token",
                        body={"wxid": "wxid_tao", "wxName": "涛的微信"})
        h.headers["Host"] = "114.132.200.210:8082"
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/bind/request", self.q))
        self.assertEqual(h.code, 200)
        self.assertTrue(h.sent["ok"])
        self.assertNotIn("code", h.sent)
        self.assertRegex(h.sent["bindToken"], r"^[A-Za-z0-9_-]{20,}$")
        self.assertIn("/bind?t=", h.sent["url"])

        token = h.sent["bindToken"]
        h = FakeHandler("/api/robot/bind/confirm",
                        body={"token": token, "code": "87654321", "username": "涛"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/bind/confirm", self.q))
        self.assertEqual(h.code, 200)
        self.assertTrue(h.sent["ok"])
        # 绑定成功通知已以私聊目标入队
        items = self.q.pull(0, 20)
        self.assertTrue(any(i.get("targetType") == "user" and i.get("target") == "wxid_tao"
                            for i in items))

        h = FakeHandler("/api/robot/bind/status?wxid=wxid_tao", token="test-token")
        self.assertTrue(wr.route_request(h, "GET", "/api/robot/bind/status", self.q))
        self.assertTrue(h.sent["bound"])
        self.assertEqual(h.sent["username"], "涛")

        h = FakeHandler("/api/robot/bind/unbind", token="test-token",
                        body={"wxid": "wxid_tao"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/bind/unbind", self.q))
        self.assertEqual(h.code, 200)
        self.assertIsNone(self.q.bindings.binding_by_wxid("wxid_tao"))


class RobotBindSecurityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.users = [{"token": "ut_tao", "username": "涛"}]

        def lookup(name):
            if name == "涛":
                return list(self.users)
            if name == "重名":
                return [{"token": "a", "username": "重名"},
                        {"token": "b", "username": "重名"}]
            return []

        self.b = wr.RobotBindings(
            Path(self.tmp.name) / "bind.json",
            user_lookup=lookup, code_provider=lambda: "87654321")

    def tearDown(self):
        self.tmp.cleanup()

    def _token(self, wxid="wxid_x"):
        return self.b.request_code(wxid, "x")["bindToken"]

    def test_wrong_code_locks_link_after_limit(self):
        token = self._token()
        for _ in range(wr.CONFIRM_TOKEN_MAX_FAILS):
            res = self.b.confirm("00000000", "涛", token, client_ip="1.2.3.4")
            self.assertEqual(res["error"], "robot_code_invalid")
        # 超过上限后链接作废，即使再给正确码也锁定。
        locked = self.b.confirm("87654321", "涛", token, client_ip="1.2.3.4")
        self.assertEqual(locked["error"], "confirm_locked")

    def test_unknown_and_ambiguous_username_same_error(self):
        t1 = self._token("wxid_a")
        r1 = self.b.confirm("87654321", "不存在的人", t1)
        t2 = self._token("wxid_b")
        r2 = self.b.confirm("87654321", "重名", t2)
        self.assertEqual(r1["error"], "invalid_identity")
        self.assertEqual(r2["error"], "invalid_identity")
        self.assertNotIn("user_not_found", json.dumps(r1, ensure_ascii=False))
        self.assertNotIn("user_ambiguous", json.dumps(r2, ensure_ascii=False))

    def test_success_clears_fail_counter(self):
        token = self._token()
        self.b.confirm("11111111", "涛", token)  # 一次失败
        ok = self.b.confirm("87654321", "涛", token, client_ip="1.2.3.4")
        self.assertTrue(ok["ok"])
        self.assertEqual(self.b._token_fails.get(token), None)


if __name__ == "__main__":
    unittest.main()
