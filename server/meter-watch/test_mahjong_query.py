#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""麻将查询单测：最近战绩、今日汇总、查房、排行榜、管理员概览。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

import mahjong_query as mq
import mahjong_fortunes as mf
from robot_commands import RobotCommandStore
from test_mahjong_watch import match_record


class FakeMahjongRoomClient:
    def __init__(self, rooms=None, leave_error=None):
        self.public_base = "https://mj.example"
        self.rooms = rooms or {}
        self.leave_error = leave_error
        self.calls = []
        self.create_calls = []
        self.leave_headers = []
        self._next_code = 628415

    def current_password(self):
        return "1200"

    def create_room(self, password, name="开房助手"):
        self.calls.append(("create", password, name))
        self.create_calls.append({"password": password, "name": name})
        code = str(self._next_code)
        self._next_code += 1
        self.rooms[code] = {
            "code": code,
            "createdAt": int(time.time() * 1000),
            "started": False,
            "ended": False,
            "over": False,
            "humans": 0,
            "online": 0,
            "bots": 0,
            "players": [],
        }
        return {"ok": True, "code": code, "token": f"tok-{code}",
                "seat": 0, "name": name, "isHost": True}

    def leave_room(self, code, token, headers=None):
        self.calls.append(("leave", code, token))
        self.leave_headers.append(headers or {})
        if self.leave_error is not None:
            error = self.leave_error(code, token) if callable(self.leave_error) else self.leave_error
            raise error
        room = self.rooms.get(code)
        if room:
            room["players"] = []
            room["humans"] = 0
            room["online"] = 0
        return {"ok": True, "released": True}

    def admin_room(self, code):
        self.calls.append(("admin_room", code))
        return self.rooms.get(code)

    def admin_dissolve(self, code):
        self.calls.append(("dissolve", code))
        self.rooms.pop(code, None)
        return {"ok": True, "code": code}


class MahjongQueryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "matches.jsonl"
        import time
        rec = match_record(code="819036")
        rec["data"]["startedAt"] = int(time.time())
        rec["data"]["endedAt"] = int(time.time())
        self.path.write_text("\n".join(json.dumps(rec, ensure_ascii=False) for _ in range(2)) + "\n",
                             encoding="utf-8")
        self.q = mq.MahjongQuery(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_latest_and_room(self):
        d = self.q.answer("战绩")
        self.assertIn("房号 819036", d["reply"])
        d = self.q.answer("查房 819036")
        self.assertIn("查房 819036", d["reply"])
        self.assertIn("阿强", d["reply"])

    def test_mention_without_space_or_with_zero_width(self):
        for text in ("@机器人今日战绩", "@机器人\u200b今日战绩", "@机器人\u2005今日战绩",
                     "@机器人：今日战绩"):
            d = self.q.answer(text)
            self.assertEqual(d.get("command"), "group.today_summary", text)
            self.assertIn("玩家收支汇总", d.get("reply") or "")

    def test_open_room_replies_game_link_and_mention(self):
        d = self.q.answer("@机器人 开房", group_id="123@chatroom",
                          sender_id="wxid_test", sender_name="涛")
        self.assertEqual(d.get("command"), "group.open_room")
        self.assertIn("http://114.132.200.210:8878/", d.get("reply") or "")
        self.assertTrue((d.get("reply") or "").startswith("@涛 "))
        self.assertEqual(d.get("mentionWxid"), "wxid_test")

    def _direct_query(self, client=None, state_path=None):
        return mq.MahjongQuery(
            Path(self.tmp.name),
            room_client=client or FakeMahjongRoomClient(),
            state_path=state_path or Path(self.tmp.name) / "mahjong-open-rooms.json",
            sleep=lambda _seconds: None,
        )

    def test_direct_open_command_is_separate_from_legacy_open(self):
        book = mq.RobotCommandBook()
        self.assertEqual(book.resolve("group", "直接开房")[0],
                         mq.DIRECT_OPEN_ROOM_ID)
        self.assertEqual(book.resolve("group", "开房")[0], "group.open_room")

    def test_direct_open_creates_leaves_and_sends_new_invite(self):
        client = FakeMahjongRoomClient()
        q = self._direct_query(client)
        d = q.answer("@机器人 直接开房", group_id="mj@chatroom",
                    sender_id="wxid_tao", sender_name="涛")

        self.assertEqual(d.get("command"), mq.DIRECT_OPEN_ROOM_ID)
        self.assertTrue(d.get("ok"), d)
        self.assertFalse(d.get("reused"))
        reply = d.get("reply") or ""
        self.assertTrue(reply.startswith("@涛 "), reply)
        self.assertIn("628415", reply)
        self.assertIn("机器人房已开好，第一位进房的玩家当房主", reply)
        self.assertIn("🎮模式：进房后设置", reply)
        self.assertIn("https://mj.example/?join=628415&net=server", reply)
        self.assertNotIn("倒1，红中", reply)
        self.assertEqual(d.get("mentionWxid"), "wxid_tao")
        self.assertEqual([call[0] for call in client.calls],
                         ["create", "leave", "admin_room"])
        self.assertEqual(client.create_calls, [{"password": "1200", "name": "开房助手"}])
        self.assertEqual(client.leave_headers, [{"X-Room-Code": "628415"}])
        self.assertTrue((Path(self.tmp.name) / "mahjong-open-rooms.json").exists())

    def test_direct_open_reuses_fresh_unstarted_room_and_persists_mapping(self):
        client = FakeMahjongRoomClient()
        state_path = Path(self.tmp.name) / "mahjong-open-rooms.json"
        q1 = self._direct_query(client, state_path)
        first = q1.answer("直接开房", group_id="mj@chatroom",
                          sender_id="wxid_tao", sender_name="涛")
        self.assertEqual(first.get("roomCode"), "628415")

        q2 = self._direct_query(client, state_path)
        before = len(client.calls)
        second = q2.answer("直接开房", group_id="mj@chatroom",
                           sender_id="wxid_tao", sender_name="涛")
        self.assertTrue(second.get("ok"), second)
        self.assertTrue(second.get("reused"))
        self.assertEqual(second.get("roomCode"), "628415")
        self.assertIn("628415", second.get("reply") or "")
        self.assertNotIn("create", [call[0] for call in client.calls[before:]])
        self.assertNotIn("leave", [call[0] for call in client.calls[before:]])

    def test_direct_open_creates_new_room_after_old_room_started(self):
        client = FakeMahjongRoomClient()
        q = self._direct_query(client)
        first = q.answer("直接开房", group_id="mj@chatroom",
                         sender_id="wxid_tao", sender_name="涛")
        code = first["roomCode"]
        client.rooms[code]["started"] = True

        second = q.answer("直接开房", group_id="mj@chatroom",
                          sender_id="wxid_tao", sender_name="涛")
        self.assertTrue(second.get("ok"), second)
        self.assertFalse(second.get("reused"))
        self.assertEqual(second.get("roomCode"), "628416")
        self.assertIn("628416", second.get("reply") or "")

    def test_direct_open_creates_new_room_when_waiting_room_already_has_player(self):
        client = FakeMahjongRoomClient()
        q = self._direct_query(client)
        first = q.answer("直接开房", group_id="mj@chatroom",
                         sender_id="wxid_tao", sender_name="涛")
        code = first["roomCode"]
        client.rooms[code]["humans"] = 1
        client.rooms[code]["online"] = 1
        client.rooms[code]["players"] = [
            {"seat": 0, "name": "玩家甲", "isBot": False, "online": True}]

        second = q.answer("直接开房", group_id="mj@chatroom",
                          sender_id="wxid_tao", sender_name="涛")
        self.assertTrue(second.get("ok"), second)
        self.assertFalse(second.get("reused"))
        self.assertEqual(second.get("roomCode"), "628416")

    def test_direct_open_respects_configured_group(self):
        client = FakeMahjongRoomClient()
        q = self._direct_query(client)
        q.watcher = type("FakeMahjongWatcher", (), {"config": {"groupId": "mj@chatroom"}})()
        d = q.answer("直接开房", group_id="other@chatroom",
                     sender_id="wxid_tao", sender_name="涛")
        self.assertTrue(d.get("ignored"))
        self.assertEqual(client.calls, [])

    def test_direct_open_leave_failure_does_not_send_link_and_cleans(self):
        client = FakeMahjongRoomClient()

        def fail_leave(code, token):
            room = client.rooms[code]
            room["humans"] = 1
            room["players"] = [{"name": "开房助手", "seat": 0, "isBot": False}]
            raise mq.MahjongRoomError("退出失败", 500)

        client.leave_error = fail_leave
        q = self._direct_query(client)
        d = q.answer("直接开房", group_id="mj@chatroom",
                     sender_id="wxid_tao", sender_name="涛")

        self.assertFalse(d.get("ok"))
        reply = d.get("reply") or ""
        self.assertIn("退出临时座位失败", reply)
        self.assertIn("已自动解散机器人临时房", reply)
        self.assertNotIn("点击链接", reply)
        self.assertIn("dissolve", [call[0] for call in client.calls])

    def test_direct_open_leave_401_is_treated_as_released(self):
        client = FakeMahjongRoomClient(
            leave_error=mq.MahjongRoomError("未入座", 401))
        q = self._direct_query(client)
        d = q.answer("直接开房", group_id="mj@chatroom",
                     sender_id="wxid_tao", sender_name="涛")
        self.assertTrue(d.get("ok"), d)
        self.assertIn("https://mj.example/?join=628415&net=server",
                      d.get("reply") or "")

    def test_today_and_rank(self):
        d = self.q.answer("今日战绩")
        self.assertIn("今日战绩", d["reply"])
        self.assertIn("玩家收支汇总", d["reply"])
        self.assertIn("🤠赌神→ 阿强 +68", d["reply"])
        self.assertNotIn("第一场：", d["reply"])
        self.assertNotIn("房号 819036", d["reply"])
        self.assertNotIn("【观察器】", d["reply"])
        d = self.q.answer("今日排行榜")
        self.assertIn("最高分", d["reply"])
        self.assertIn("最高番", d["reply"])

    def test_yesterday_summary_uses_only_yesterday_records(self):
        d = self.q.answer("昨日战绩")
        self.assertEqual(d.get("command"), "group.yesterday_summary")
        self.assertIn("【昨日战绩", d.get("reply") or "")
        self.assertIn("昨天还没有对局记录", d.get("reply") or "")

        old = json.loads(self.path.read_text(encoding="utf-8").splitlines()[0])
        yesterday = int(time.time() - 86400)
        old["data"]["startedAt"] = yesterday
        old["data"]["endedAt"] = yesterday + 1800
        old["data"]["names"] = ["昨一", "昨二", "昨三", "昨四"]
        if old["data"].get("history"):
            old["data"]["history"][-1]["scores"] = [10, -2, -3, -5]
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(old, ensure_ascii=False) + "\n")

        q = mq.MahjongQuery(Path(self.tmp.name))
        d = q.answer("@机器人 昨日战绩")
        reply = d.get("reply") or ""
        self.assertEqual(d.get("command"), "group.yesterday_summary")
        self.assertIn(time.strftime("%m-%d", time.localtime(yesterday)), reply)
        self.assertIn("场次 1 场", reply)
        self.assertIn("昨一 +10", reply)
        self.assertNotIn("阿强", reply)
        self.assertIn("玩家收支汇总", reply)

    def test_rounds_by_room_and_single_round(self):
        d = self.q.answer("查局 819036")
        self.assertIn("逐局战况", d["reply"])
        self.assertIn("第1局", d["reply"])
        self.assertIn("阿强", d["reply"])
        self.assertIn("+60", d["reply"])

        d = self.q.answer("查第8局 819036")
        self.assertIn("第8局", d["reply"])
        self.assertIn("清一色", d["reply"])
        self.assertIn("4番", d["reply"])
        self.assertNotIn("第1局", d["reply"])

        d = self.q.answer("查局 819036 5")
        self.assertIn("第5局", d["reply"])
        self.assertNotIn("第8局", d["reply"])

        d = self.q.answer("逐局 819036")
        self.assertIn("逐局战况", d["reply"])

    def test_rounds_need_room_code(self):
        d = self.q.answer("查局")
        self.assertIn("要带房号", d["reply"])

    def test_room_missing(self):
        d = self.q.answer("查房 999999")
        self.assertIn("没找到", d["reply"])

    def test_admin_overview(self):
        d = self.q.answer("麻将", admin=True)
        self.assertIn("今日麻将", d["reply"])
        self.assertIn("第一场：", d["reply"])
        self.assertIn("【房号：819036】", d["reply"])
        self.assertIn("【进度：8/8】【状态：已结束】", d["reply"])
        self.assertIn("☺️ 阿强  +68分 ，【胡 8 局，共 4 番】", d["reply"])
        self.assertIn("🀄️当场最高番型：阿强 👉 清一色，💰+60分", d["reply"])
        self.assertIn("✅1.阿强 +68，参与 1 场，胡 8 局，共 4 番", d["reply"])
        self.assertIn("总结：🤠赌神→ 阿强 +68  ：🤦书记→", d["reply"])
        self.assertNotIn("赌神为赢最多的", d["reply"])
        self.assertNotIn("｜", d["reply"])
        # 账本里同一场会有多次追加快照，今日统计不能重复计算。
        self.assertEqual(len(self.q._today_records()), 1)

    def test_group_today_summary_open_to_all(self):
        d = self.q.answer("今日汇总")
        self.assertIn("今日麻将", d["reply"])
        self.assertIn("☺️ 阿强  +68分 ，【胡 8 局，共 4 番】", d["reply"])
        self.assertNotIn("【观察器】", d["reply"])
        self.assertNotIn("赌神为赢最多的", d["reply"])


    def test_group_alias_from_backend(self):
        with tempfile.TemporaryDirectory() as home:
            res = RobotCommandStore(home).save({"commands": {
                "group.today_overview": {"aliases": ["今日统计"], "enabled": True},
                "group.room": {"aliases": ["看房"], "enabled": True},
            }})
            self.assertTrue(res["ok"])
            q = mq.MahjongQuery(Path(self.tmp.name), command_home=home)
            self.assertIn("今日麻将", q.answer("今日统计")["reply"])
            self.assertIn("查房 819036", q.answer("看房 819036")["reply"])
            self.assertTrue(q.answer("今日汇总")["ignored"])
    def test_fortune_library_has_60_unique_positive_signs(self):
        self.assertGreaterEqual(len(mf.FORTUNES), 60)
        titles = [item[0] for item in mf.FORTUNES]
        poems = [item[1] for item in mf.FORTUNES]
        meanings = [item[2] for item in mf.FORTUNES]
        self.assertEqual(len(titles), len(set(titles)))
        self.assertEqual(len(poems), len(set(poems)))
        self.assertEqual(len(meanings), len(set(meanings)))
        forbidden = ("输钱", "亏钱", "破财", "必输", "大败", "点炮", "放炮")
        for title, poem, meaning in mf.FORTUNES:
            text = f"{title}{poem}{meaning}"
            for word in forbidden:
                self.assertNotIn(word, text)

    def test_draw_fortune_command(self):
        for text in ("抽签", "求签", "抽个签", "@机器人 抽签", "@机器人：抽签"):
            d = self.q.answer(text)
            self.assertEqual(d.get("command"), "group.fortune", text)
            self.assertTrue(d.get("ok"))
            reply = d.get("reply") or ""
            self.assertIn("你抽到了第", reply)
            self.assertIn("签文：", reply)
            self.assertIn("解签：", reply)
            self.assertNotIn("祝各位牌友", reply)
            self.assertGreaterEqual(d.get("fortuneIndex"), 1)
            self.assertLessEqual(d.get("fortuneIndex"), len(mf.FORTUNES))

    def test_fortune_only_responds_in_configured_mahjong_group(self):
        self.q.watcher = type("FakeMahjong", (), {"config": {"groupId": "mj@chatroom"}})()
        self.assertTrue(self.q.answer("抽签", group_id="other@chatroom")["ignored"])
        d = self.q.answer("抽签", group_id="mj@chatroom")
        self.assertEqual(d.get("command"), "group.fortune")
        self.assertIn("你抽到了第", d.get("reply") or "")

    def test_fortune_reply_mentions_only_requester(self):
        d = self.q.answer("抽签", group_id="mj@chatroom",
                          sender_id="wxid_tao", sender_name="梁涛")
        reply = d.get("reply") or ""
        self.assertTrue(reply.startswith("@梁涛 你抽到了第"))
        self.assertNotIn("祝各位牌友", reply)
        self.assertEqual(d.get("mentionWxid"), "wxid_tao")
        self.assertEqual(d.get("mentionName"), "梁涛")

    def test_fortune_strips_legacy_group_sender_prefix(self):
        d = self.q.answer("wxid_tao:\n@机器人 抽签", group_id="mj@chatroom",
                          sender_name="梁涛")
        self.assertEqual(d.get("command"), "group.fortune")
        self.assertTrue((d.get("reply") or "").startswith("@梁涛 你抽到了第"))
        self.assertEqual(d.get("mentionWxid"), "wxid_tao")

    def test_fortune_without_sender_name_uses_direct_opening(self):
        d = self.q.answer("抽签")
        self.assertTrue((d.get("reply") or "").startswith("你抽到了第"))
        self.assertEqual(d.get("mentionName"), "")

    def test_every_group_command_mentions_only_requester(self):
        for command in ("昨日战绩", "今日战绩", "查房 819036"):
            with self.subTest(command=command):
                d = self.q.answer(
                    command,
                    group_id="34819733396@chatroom",
                    sender_id="wxid_tao",
                    sender_name="梁涛",
                )
                reply = d.get("reply") or ""
                self.assertTrue(reply.startswith("@梁涛 "), reply)
                self.assertEqual(d.get("mentionWxid"), "wxid_tao")
                self.assertEqual(d.get("mentionName"), "梁涛")

    def test_unknown_group_command_replies_menu_and_mentions(self):
        # 群里 @机器人 但指令无法识别：回群菜单，且只 @ 发起人一次（不碰 mention 闪退雷区）。
        d = self.q.answer(
            "今天吃什么",
            group_id="34819733396@chatroom",
            sender_id="wxid_tao",
            sender_name="梁涛",
        )
        self.assertEqual(d.get("command"), "group.menu")
        reply = d.get("reply") or ""
        self.assertIn("指令菜单", reply)
        self.assertTrue(reply.startswith("@梁涛 "), reply)
        self.assertEqual(d.get("mentionWxid"), "wxid_tao")
        self.assertEqual(d.get("mentionName"), "梁涛")

    def test_fortune_alias_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as home:
            RobotCommandStore(home).save({"commands": {
                "group.fortune": {"enabled": False},
            }})
            q = mq.MahjongQuery(Path(self.tmp.name), command_home=home)
            self.assertTrue(q.answer("抽签")["ignored"])

    def test_ignores_unrelated_without_group_id(self):
        # 无 group_id（私聊直调/测试）：保持静默，不回菜单、不加 @。
        d = self.q.answer("今天吃什么")
        self.assertTrue(d.get("ignored"))
        self.assertFalse(d.get("mentionWxid"))
        self.assertFalse(d.get("mentionName"))

    def test_ignored_other_group_is_not_mention_wrapped(self):
        # 已配置麻将群时，其他群的未知文本静默：answer() 不得加 @ 或回填 mention。
        self.q.watcher = type("FakeMahjong", (),
                              {"config": {"groupId": "mj@chatroom"}})()
        d = self.q.answer(
            "今天吃什么",
            group_id="other@chatroom",
            sender_id="wxid_tao",
            sender_name="梁涛",
        )
        self.assertTrue(d.get("ignored"))
        self.assertEqual(d.get("reply"), "")
        self.assertFalse(d.get("mentionWxid"))
        self.assertFalse(d.get("mentionName"))


if __name__ == "__main__":
    unittest.main()
