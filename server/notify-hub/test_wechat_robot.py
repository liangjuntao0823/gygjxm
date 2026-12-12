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

    def test_health_no_auth(self):
        h = FakeHandler("/api/robot/health")
        self.assertTrue(wr.route_request(h, "GET", "/api/robot/health", self.q))
        self.assertEqual(h.code, 200)
        self.assertTrue(h.sent["tokenConfigured"])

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
        cfg = {"group": ""}
        self.q.house_group_getter = lambda: cfg["group"]

        def setter(group, source="plugin"):
            cfg["group"] = group
            return {"ok": True, "groupId": group, "source": source}

        self.q.house_group_setter = setter
        h = FakeHandler("/api/robot/house/group", token="test-token")
        self.assertTrue(wr.route_request(h, "GET", "/api/robot/house/group", self.q))
        self.assertEqual(h.code, 200)
        self.assertEqual(h.sent["groupId"], "")

        h = FakeHandler("/api/robot/house/group", token="test-token",
                        body={"groupId": "45349751208@chatroom"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/house/group", self.q))
        self.assertEqual(h.code, 200)
        self.assertTrue(h.sent["ok"])
        self.assertEqual(h.sent["groupId"], "45349751208@chatroom")
        self.assertEqual(h.sent["source"], "plugin")

        h = FakeHandler("/api/robot/house/group", token="test-token",
                        body={"groupId": "wxid_tao"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/house/group", self.q))
        self.assertEqual(h.code, 400)

    def test_mahjong_group_query_route(self):
        self.q.mahjong_query = lambda text: {"ok": True, "reply": "【战绩】" + text}
        h = FakeHandler("/api/robot/mahjong/query", token="test-token",
                        body={"groupId": "123@chatroom", "text": "战绩"})
        self.assertTrue(wr.route_request(h, "POST", "/api/robot/mahjong/query", self.q))
        self.assertEqual(h.code, 200)
        self.assertIn("【战绩】战绩", h.sent["reply"])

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


if __name__ == "__main__":
    unittest.main()
