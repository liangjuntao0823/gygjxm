#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读插件接口回归测试。

覆盖：无令牌 401、数字码换令牌、错码 403、有效令牌 200、
密码/房东字段返回、状态过滤、单房查询。
"""
import os
import tempfile
import unittest

import house_api
from house_store import HouseStore


class FakeHandler:
    def __init__(self, path: str, key: str = "", body=None):
        self.path = path
        self.headers = {}
        if key:
            self.headers["X-Read-Token"] = key
        self._body = body
        self.client_address = ("127.0.0.1", 0)
        self.sent = []
        self.wfile = self

    def _read_json(self):
        return self._body

    def _send(self, obj, code=200):
        self.sent.append((code, obj))

    def send_response(self, code):
        pass

    def send_header(self, key, value):
        pass

    def end_headers(self):
        pass

    def write(self, data):
        pass


class ReadOnlyApiTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.store = HouseStore(os.path.join(self.tmp, "house.db"))
        self.store.upsert_house({
            "roomKey": "1-1001", "roomNo": "1001", "tower": 1,
            "layout": "单间", "price": 900, "password": "8888",
            "landlord": "康", "remark": "包网络", "status": "available",
        }, operator="测试")
        self.store.upsert_house({
            "roomKey": "2-2002", "roomNo": "2002", "tower": 2,
            "layout": "单间", "price": 1000, "password": "9999",
            "landlord": "业主", "remark": "", "status": "rented",
        }, operator="测试")

    def tearDown(self):
        self.store.close()

    def _request(self, path, method="GET", key="", body=None):
        h = FakeHandler(path, key, body)
        house_api.route_request(h, method, path.split("?", 1)[0], self.store, None)
        return h.sent[-1]

    def test_no_key_is_401(self):
        code, body = self._request("/api/public/houses")
        self.assertEqual(code, 401)
        self.assertEqual(body["error"], "invalid_read_key")

    def test_enroll_with_code_9823(self):
        code, body = self._request("/api/public/read/enroll", "POST",
                                   body={"code": "9823", "device": "微信插件"})
        self.assertEqual(code, 200)
        token = body["token"]
        self.assertEqual(len(token), 48)
        code2, body2 = self._request("/api/public/houses", key=token)
        self.assertEqual(code2, 200)
        self.assertEqual(body2["count"], 2)

    def test_enroll_wrong_code_is_403(self):
        code, body = self._request("/api/public/read/enroll", "POST",
                                   body={"code": "0000"})
        self.assertEqual(code, 403)
        self.assertEqual(body["error"], "invalid_code")

    def test_list_returns_password_and_landlord(self):
        code, body = self._request("/api/public/read/enroll", "POST",
                                   body={"code": "9823"})
        token = body["token"]
        code, body = self._request("/api/public/houses", key=token)
        self.assertEqual(code, 200)
        self.assertEqual(body["count"], 2)
        item = body["houses"][0]
        self.assertEqual(item["password"], "8888")
        self.assertEqual(item["landlord"], "康")

    def test_status_filter(self):
        code, body = self._request("/api/public/read/enroll", "POST",
                                   body={"code": "9823"})
        token = body["token"]
        code, body = self._request("/api/public/houses?status=available", key=token)
        self.assertEqual(code, 200)
        self.assertEqual(body["count"], 1)
        self.assertEqual(body["houses"][0]["roomKey"], "1-1001")

    def test_single_house(self):
        code, body = self._request("/api/public/read/enroll", "POST",
                                   body={"code": "9823"})
        token = body["token"]
        code, body = self._request("/api/public/houses/1-1001", key=token)
        self.assertEqual(code, 200)
        self.assertEqual(body["house"]["price"], 900)
        self.assertEqual(body["house"]["password"], "8888")


if __name__ == "__main__":
    unittest.main()
