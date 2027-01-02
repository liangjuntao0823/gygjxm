#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""娱乐玩法单测：每日一签复用、谜语/脑筋急转弯抢答状态机、群菜单与指令注册。

全部使用虚构昵称 / 群号 / 房号与临时目录，不读写真实麻将账本。
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

import mahjong_fortunes as mf
import mahjong_query as mq
import mahjong_riddles as mr
from robot_commands import RobotCommandStore
from test_mahjong_watch import match_record

GROUP = "testmj@chatroom"


class FunTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.q = mq.MahjongQuery(self.dir)

    def tearDown(self):
        self.tmp.cleanup()

    def _write_match(self, code="819036"):
        rec = match_record(code=code)
        rec["data"]["startedAt"] = int(time.time())
        rec["data"]["endedAt"] = int(time.time())
        (self.dir / "matches.jsonl").write_text(
            "\n".join(json.dumps(rec, ensure_ascii=False) for _ in range(2)) + "\n",
            encoding="utf-8")

    def _state(self):
        return json.loads(self.q.fun_state_path.read_text(encoding="utf-8"))

    def _save_state(self, state):
        self.q.fun_state_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")

    def _say(self, text, sender="u1", name="阿甲", group=GROUP):
        return self.q.answer(text, group_id=group, sender_id=sender, sender_name=name)


class DailyFortuneTests(FunTestBase):
    def test_same_person_same_day_reuses_original_fortune(self):
        first = self._say("抽签", sender="u1", name="阿甲")
        self.assertEqual(first.get("command"), "group.fortune")
        self.assertFalse(first.get("fortuneReused"))
        idx = first.get("fortuneIndex")
        self.assertTrue((first.get("reply") or "").startswith("@阿甲 你抽到了第"))

        second = self._say("求签", sender="u1", name="阿甲")
        self.assertTrue(second.get("fortuneReused"))
        self.assertEqual(second.get("fortuneIndex"), idx)
        reply = second.get("reply") or ""
        self.assertIn("今天的签已经抽过", reply)
        # 复用提示行在前，原签文仍完整保留。
        self.assertIn("你抽到了第", reply)
        self.assertIn("签文：", reply)
        self.assertIn("解签：", reply)
        # 同一人当天只有一条 fortune 记录。
        fortunes = self._state()["fortunes"]
        self.assertEqual(len(fortunes), 1)

    def test_different_people_have_independent_fortune(self):
        a = self._say("抽签", sender="u1", name="阿甲")
        b = self._say("抽签", sender="u2", name="阿乙")
        self.assertFalse(a.get("fortuneReused"))
        self.assertFalse(b.get("fortuneReused"))
        # 阿甲再抽仍复用自己的签，不受阿乙抽签影响。
        a2 = self._say("抽签", sender="u1", name="阿甲")
        self.assertTrue(a2.get("fortuneReused"))
        self.assertEqual(a2.get("fortuneIndex"), a.get("fortuneIndex"))
        self.assertEqual(len(self._state()["fortunes"]), 2)

    def test_fortune_resets_next_day(self):
        first = self._say("抽签", sender="u1", name="阿甲")
        state = self._state()
        for rec in state["fortunes"].values():
            rec["date"] = "2000-01-01"
        self._save_state(state)

        again = self._say("抽签", sender="u1", name="阿甲")
        self.assertFalse(again.get("fortuneReused"))
        self.assertGreaterEqual(again.get("fortuneIndex"), 1)
        today = time.strftime("%Y-%m-%d", time.localtime())
        for rec in self._state()["fortunes"].values():
            self.assertEqual(rec["date"], today)

    def test_fortune_without_name_keeps_direct_opening(self):
        d = self.q.answer("抽签")
        self.assertTrue((d.get("reply") or "").startswith("你抽到了第"))
        self.assertEqual(d.get("mentionName"), "")


class DailyLuckTests(FunTestBase):
    """抽签附带的每日牌运 / 手气指数 / 财神方位：当天确定、重复抽签复用、财位当日全群一致。"""

    VALID_DIRECTIONS = {"正东", "东南", "正南", "西南", "正西", "西北", "正北", "东北"}

    def _luck(self, sender="u1", name="阿甲", group=GROUP):
        d = self._say("抽签", sender=sender, name=name, group=group)
        self.assertEqual(d.get("command"), "group.fortune")
        return d

    def test_fortune_reply_contains_daily_luck_block(self):
        d = self._luck()
        reply = d.get("reply") or ""
        self.assertIn("今日牌运", reply)
        self.assertIn("手气指数", reply)
        self.assertIn("财神方位", reply)
        luck = d.get("dailyLuck")
        self.assertIsInstance(luck, dict)
        self.assertIn(luck.get("direction"), self.VALID_DIRECTIONS)
        self.assertIsInstance(luck.get("score"), int)
        self.assertTrue(55 <= luck["score"] <= 99, luck)
        self.assertTrue(luck.get("grade"))
        self.assertTrue(luck.get("tag"))
        self.assertTrue(luck.get("tip"))

    def test_luck_stable_and_reused_same_day(self):
        first = self._luck("u1", "阿甲")
        self.assertFalse(first.get("fortuneReused"))
        luck1 = first.get("dailyLuck")
        score1 = luck1["score"]
        direction1 = luck1["direction"]

        second = self._say("求签", sender="u1", name="阿甲")
        self.assertTrue(second.get("fortuneReused"))
        # 重复抽签：签不变，牌运/指数/财位整套复用。
        self.assertEqual(second.get("fortuneIndex"), first.get("fortuneIndex"))
        self.assertEqual(second.get("dailyLuck"), luck1)
        reply2 = second.get("reply") or ""
        self.assertIn(f"手气指数 {score1}/100", reply2)
        self.assertIn(direction1, reply2)

    def test_wealth_direction_shared_by_all_players_same_day(self):
        a = self._luck("u1", "阿甲").get("dailyLuck")
        b = self._luck("u2", "阿乙").get("dailyLuck")
        c = self._luck("u3", "阿丙").get("dailyLuck")
        self.assertEqual(a.get("direction"), b.get("direction"))
        self.assertEqual(b.get("direction"), c.get("direction"))

    def test_score_always_matches_grade_tier_range(self):
        day = time.strftime("%Y-%m-%d", time.localtime())
        for i in range(30):
            luck = mf.daily_luck(day, f"{GROUP}|u{i}")
            tier = next(t for t in mf.LUCK_TIERS if t["grade"] == luck["grade"])
            lo, hi = tier["range"]
            self.assertTrue(lo <= luck["score"] <= hi, (luck, tier))

    def test_daily_luck_is_deterministic_pure_function(self):
        day = "2027-01-02"
        a = mf.daily_luck(day, f"{GROUP}|u1")
        b = mf.daily_luck(day, f"{GROUP}|u1")
        self.assertEqual(a, b)
        # 财神方位只取决于日期：同日不同玩家一致。
        self.assertEqual(a["direction"], mf.wealth_direction(day))
        self.assertEqual(mf.wealth_direction(day), mf.wealth_direction(day))

    def test_wealth_direction_ganzhi_anchors(self):
        from datetime import date
        # 2027-01-02 辛巳日：多个黄历源标注财神正东；庚辛正东。
        self.assertEqual(mf.day_ganzhi(date(2027, 1, 2))["gan"], "辛")
        self.assertEqual(mf.day_ganzhi(date(2027, 1, 2))["zhi"], "巳")
        self.assertEqual(mf.wealth_direction_for_date(date(2027, 1, 2)), "正东")
        # 2027-01-01 庚辰日（万年历锚点），庚日正东。
        self.assertEqual(mf.day_ganzhi(date(2027, 1, 1))["gan"], "庚")
        self.assertEqual(mf.wealth_direction_for_date(date(2027, 1, 1)), "正东")
        # 2025-10-20 壬戌日（黄历文章锚点），壬日正南。
        self.assertEqual(mf.day_ganzhi(date(2025, 10, 20))["gan"], "壬")
        self.assertEqual(mf.wealth_direction_for_date(date(2025, 10, 20)), "正南")
        # 《玉匣记》财神歌：甲日东北、丙日西南（2027-01-05 甲申、2027-01-07 丙戌）。
        self.assertEqual(mf.wealth_direction_for_date(date(2027, 1, 5)), "东北")
        self.assertEqual(mf.wealth_direction_for_date(date(2027, 1, 7)), "西南")

    def test_luck_block_text_has_all_three_items(self):
        block = mf.format_luck_block(mf.daily_luck("2027-01-02", f"{GROUP}|u1"))
        self.assertIn("今日牌运", block)
        self.assertIn("手气指数", block)
        self.assertIn("财神方位", block)
        self.assertIn("正东", block)  # 2027-01-02 辛巳日


class RiddleFlowTests(FunTestBase):
    def _start(self, sender="u1", name="阿甲"):
        d = self._say("猜谜语", sender=sender, name=name)
        self.assertEqual(d.get("command"), "group.riddle")
        self.assertIn("谜面", d.get("reply") or "")
        # 出题不能提前泄底：提示内容只能在主动要提示或连错 3 次后出现。
        self.assertNotIn("💡 提示：", d.get("reply") or "")
        pending = self._state()["riddles"][GROUP]
        return d, pending

    def test_start_and_correct_answer_wins(self):
        _, pending = self._start()
        answer = pending["answer"]

        win = self._say(f"答案 {answer}", sender="u3", name="阿丙")
        self.assertEqual(win.get("command"), "group.riddle")
        self.assertTrue(win.get("riddleCorrect"))
        reply = win.get("reply") or ""
        self.assertIn("恭喜猜中", reply)
        self.assertIn(answer, reply)
        self.assertTrue(reply.startswith("@阿丙 "))
        # 本局结束、答对榜累计。
        self.assertNotIn(GROUP, self._state()["riddles"])
        score = self._state()["riddleScores"][GROUP]["u3"]
        self.assertEqual(score["correct"], 1)
        self.assertEqual(score["name"], "阿丙")
        self.assertEqual(score["date"], time.strftime("%Y-%m-%d", time.localtime()))

    def test_wrong_then_registered_hint_then_bare_reveal(self):
        _, pending = self._start()
        answer = pending["answer"]

        wrong = self._say("不知道呀", sender="u2", name="阿乙")
        self.assertIn("再想想", wrong.get("reply") or "")
        self.assertIn(GROUP, self._state()["riddles"])  # 题还在

        hint = self._say("谜语提示", sender="u1", name="阿甲")
        self.assertEqual(hint.get("command"), "group.riddle_hint")
        self.assertIn("提示", hint.get("reply") or "")

        reveal = self._say("谜底", sender="u2", name="阿乙")
        self.assertEqual(reveal.get("command"), "group.riddle_reveal")
        self.assertIn("谜底是", reveal.get("reply") or "")
        self.assertIn(answer, reveal.get("reply") or "")
        self.assertNotIn(GROUP, self._state()["riddles"])

    def test_bare_hint_word_is_captured_by_answer_flow(self):
        self._start()
        d = self._say("提示", sender="u1", name="阿甲")
        self.assertEqual(d.get("command"), "group.riddle_hint")
        self.assertIn("💡 提示", d.get("reply") or "")
        self.assertIn(GROUP, self._state()["riddles"])

    def test_timeout_auto_reveals(self):
        _, pending = self._start()
        state = self._state()
        state["riddles"][GROUP]["expiresAt"] = 1
        self._save_state(state)

        d = self._say("随便猜一个", sender="u2", name="阿乙")
        self.assertEqual(d.get("command"), "group.riddle_reveal")
        self.assertIn("时间到", d.get("reply") or "")
        self.assertNotIn(GROUP, self._state()["riddles"])

    def test_replace_question_changes_riddle(self):
        _, first = self._start()
        d = self._say("换一题", sender="u1", name="阿甲")
        self.assertEqual(d.get("command"), "group.riddle")
        second = self._state()["riddles"][GROUP]
        self.assertNotEqual(second["rid"], first["rid"])
        self.assertIn("谜面", d.get("reply") or "")

    def test_known_command_takes_priority_while_riddle_open(self):
        self._start()
        d = self._say("今日战绩", sender="u1", name="阿甲")
        self.assertEqual(d.get("command"), "group.today_summary")
        # 谜语状态不能被指令回复清掉。
        self.assertIn(GROUP, self._state()["riddles"])

    def test_unknown_group_message_replies_menu(self):
        # 群聊里 @机器人 但指令无法识别：回群菜单并 @ 发起人（前缀由 answer() 统一加）。
        d = self._say("今天吃什么", sender="u1", name="阿甲")
        self.assertEqual(d.get("command"), "group.menu")
        self.assertIn("指令菜单", d.get("reply") or "")
        self.assertTrue((d.get("reply") or "").startswith("@阿甲 "))
        # 裸“谜底”在没有进行中抢答时同样回菜单，而不是静默。
        d2 = self._say("谜底", sender="u1", name="阿甲")
        self.assertEqual(d2.get("command"), "group.menu")

    def test_unknown_private_or_other_group_stays_silent(self):
        # 没有 group_id（私聊直调/测试）时保持 ignored，不回群菜单。
        d = self.q.answer("今天吃什么", sender_id="u1", sender_name="阿甲")
        self.assertTrue(d.get("ignored"))
        # 已配置麻将群时，其他群里的未知文本也保持静默，不打扰。
        self.q.watcher = type("FakeMahjong", (),
                              {"config": {"groupId": "mj@chatroom"}})()
        other = self.q.answer("今天吃什么", group_id="other@chatroom",
                              sender_id="u1", sender_name="阿甲")
        self.assertTrue(other.get("ignored"))

    def test_group_whitelist(self):
        self.q.watcher = type("FakeMahjong", (),
                              {"config": {"groupId": "mj@chatroom"}})()
        other = self.q.answer("猜谜语", group_id="other@chatroom",
                              sender_id="u1", sender_name="阿甲")
        self.assertTrue(other.get("ignored"))
        ok = self.q.answer("猜谜语", group_id="mj@chatroom",
                           sender_id="u1", sender_name="阿甲")
        self.assertEqual(ok.get("command"), "group.riddle")

    def test_riddle_alias_can_be_disabled(self):
        with tempfile.TemporaryDirectory() as home:
            RobotCommandStore(home).save(
                {"commands": {"group.riddle": {"enabled": False}}})
            q = mq.MahjongQuery(self.dir, command_home=home)
            d = q.answer("猜谜语", group_id=GROUP,
                         sender_id="u1", sender_name="阿甲")
            # 指令停用后该词无法识别，群里改为回菜单；菜单里也同步隐藏猜谜语入口。
            self.assertEqual(d.get("command"), "group.menu")
            self.assertNotIn("猜谜语", d.get("reply") or "")

    def test_same_sender_wrong_answer_cooldown_silences_second(self):
        self._start()
        first = self._say("错错错", sender="u1", name="阿甲")
        self.assertFalse(first.get("ignored"))
        second = self._say("还是错", sender="u1", name="阿甲")
        self.assertTrue(second.get("ignored"))

    def test_three_wrong_answers_auto_give_hint(self):
        self._start()
        self._say("不对甲", sender="u1", name="阿甲")
        self._say("不对乙", sender="u2", name="阿乙")
        third = self._say("不对丙", sender="u3", name="阿丙")
        self.assertIn("差一点点", third.get("reply") or "")
        self.assertIn("提示", third.get("reply") or "")
        self.assertTrue(self._state()["riddles"][GROUP]["hintGiven"])

    def test_score_accumulates_across_rounds(self):
        _, p1 = self._start(sender="u1", name="阿甲")
        self._say(f"答案 {p1['answer']}", sender="u1", name="阿甲")
        _, p2 = self._start(sender="u1", name="阿甲")
        self._say(f"答案 {p2['answer']}", sender="u2", name="阿乙")
        _, p3 = self._start(sender="u1", name="阿甲")
        self._say(f"答案 {p3['answer']}", sender="u1", name="阿甲")

        scores = self._state()["riddleScores"][GROUP]
        self.assertEqual(scores["u1"]["correct"], 2)
        self.assertEqual(scores["u2"]["correct"], 1)

    def test_score_resets_next_day(self):
        _, p1 = self._start(sender="u1", name="阿甲")
        win1 = self._say(f"答案 {p1['answer']}", sender="u1", name="阿甲")
        self.assertIn("已猜中 1 题", win1.get("reply") or "")

        # 模拟昨天已累计 5 题（旧记录即使没有 date 字段，也按过期处理）。
        state = self._state()
        state["riddleScores"][GROUP]["u1"] = {
            "date": "2000-01-01", "name": "阿甲", "correct": 5}
        self._save_state(state)

        _, p2 = self._start(sender="u1", name="阿甲")
        win2 = self._say(f"答案 {p2['answer']}", sender="u1", name="阿甲")
        # 跨自然日重新从 1 开始，不能把昨天的 5 题带进“今天”。
        self.assertIn("已猜中 1 题", win2.get("reply") or "")
        score = self._state()["riddleScores"][GROUP]["u1"]
        self.assertEqual(score["correct"], 1)
        self.assertEqual(score["date"], time.strftime("%Y-%m-%d", time.localtime()))

    def test_riddle_library_is_served(self):
        # 题库自身的完整性在 mahjong_riddles 自检里覆盖，这里确认服务端可出题。
        item = mr.draw_riddle()
        self.assertIn("answer", item)
        self.assertTrue(mr.judge(item, item["answer"]))

    def test_wechat_at_prefix_is_stripped_for_commands_and_answers(self):
        # 线上插件转发的文本带「@机器人昵称 」前缀（  为 U+2005 四分之一空格），
        # 必须先剥掉 @ 前缀再做指令解析与抢答判题。
        bot = "@麻将小助手" + chr(0x2005)

        def say_prefixed(text, sender="u1", name="阿甲"):
            return self.q.answer(bot + text, group_id=GROUP,
                                 sender_id=sender, sender_name=name)

        start = say_prefixed("猜谜语")
        self.assertEqual(start.get("command"), "group.riddle")
        answer = self._state()["riddles"][GROUP]["answer"]

        # 答案同样带 @ 前缀和“我猜是”引导词，仍要判对，并 @ 答题人。
        win = say_prefixed("我猜是" + answer, sender="u2", name="阿乙")
        self.assertTrue(win.get("riddleCorrect"))
        self.assertTrue((win.get("reply") or "").startswith("@阿乙 "))

        # 其他指令带同一前缀也能正常命中。
        self.assertEqual(say_prefixed("抽签").get("command"), "group.fortune")
        self.assertEqual(say_prefixed("脑筋急转弯").get("command"), "group.brain")


class CommandRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.book = mq.RobotCommandBook()

    def test_new_group_commands_resolve(self):
        cases = {
            "猜谜语": "group.riddle",
            "谜语": "group.riddle",
            "来个谜语": "group.riddle",
            "脑筋急转弯": "group.brain",
            "急转弯": "group.brain",
            "来个急转弯": "group.brain",
            "菜单": "group.menu",
            "帮助": "group.menu",
            "指令": "group.menu",
            "功能": "group.menu",
            "谜语提示": "group.riddle_hint",
            "给个提示": "group.riddle_hint",
            "提示一下": "group.riddle_hint",
            "急转弯提示": "group.riddle_hint",
            "谜语谜底": "group.riddle_reveal",
            "公布谜底": "group.riddle_reveal",
            "不猜了": "group.riddle_reveal",
            "急转弯答案": "group.riddle_reveal",
        }
        for text, cid in cases.items():
            hit = self.book.resolve("group", text)
            self.assertIsNotNone(hit, text)
            self.assertEqual(hit[0], cid, text)

    def test_bare_control_words_fall_through_to_quiz_flow(self):
        # 裸控制词与换题词不注册成指令，留给抢答状态机判定（换题需保持当前题型）。
        for text in ("提示", "谜底", "答案", "换一题", "再来一题", "下一题"):
            self.assertIsNone(self.book.resolve("group", text), text)

    def test_backend_can_disable_new_commands(self):
        with tempfile.TemporaryDirectory() as home:
            res = RobotCommandStore(home).save({"commands": {
                "group.brain": {"enabled": False},
                "group.riddle": {"enabled": False},
            }})
            self.assertTrue(res.get("ok"))
            book = mq.RobotCommandBook(home)
            self.assertIsNone(book.resolve("group", "脑筋急转弯"))
            self.assertIsNone(book.resolve("group", "猜谜语"))
            # 未禁用的抽签仍可用。
            self.assertEqual(book.resolve("group", "抽签")[0], "group.fortune")


class BrainTeaserTests(FunTestBase):
    def _start_brain(self, sender="u1", name="阿甲"):
        d = self._say("脑筋急转弯", sender=sender, name=name)
        self.assertEqual(d.get("command"), "group.brain")
        self.assertIn("脑筋急转弯", d.get("reply") or "")
        self.assertIn("题目", d.get("reply") or "")
        self.assertNotIn("💡 提示：", d.get("reply") or "")
        pending = self._state()["riddles"][GROUP]
        self.assertEqual(pending.get("kind"), "brain")
        return d, pending

    def test_start_and_correct_answer_wins(self):
        _, pending = self._start_brain()
        answer = pending["answer"]
        win = self._say(f"答案 {answer}", sender="u3", name="阿丙")
        self.assertEqual(win.get("command"), "group.brain")
        self.assertTrue(win.get("riddleCorrect"))
        reply = win.get("reply") or ""
        self.assertIn("恭喜猜中", reply)
        self.assertIn(answer, reply)
        self.assertTrue(reply.startswith("@阿丙 "))
        self.assertNotIn(GROUP, self._state()["riddles"])
        score = self._state()["riddleScores"][GROUP]["u3"]
        self.assertEqual(score["correct"], 1)

    def test_replace_question_keeps_brain_kind(self):
        _, first = self._start_brain()
        d = self._say("换一题", sender="u1", name="阿甲")
        self.assertEqual(d.get("command"), "group.brain")
        second = self._state()["riddles"][GROUP]
        self.assertEqual(second.get("kind"), "brain")
        self.assertNotEqual(second["rid"], first["rid"])
        self.assertIn("题目", d.get("reply") or "")

    def test_hint_and_reveal(self):
        _, pending = self._start_brain()
        hint = self._say("提示", sender="u1", name="阿甲")
        self.assertEqual(hint.get("command"), "group.riddle_hint")
        self.assertIn("💡 提示", hint.get("reply") or "")
        reveal = self._say("谜底", sender="u2", name="阿乙")
        self.assertEqual(reveal.get("command"), "group.riddle_reveal")
        self.assertIn("答案是", reveal.get("reply") or "")
        self.assertIn(pending["answer"], reveal.get("reply") or "")

    def test_whitelist_blocks_brain_in_other_group(self):
        self.q.watcher = type("FakeMahjong", (),
                              {"config": {"groupId": "mj@chatroom"}})()
        other = self.q.answer("脑筋急转弯", group_id="other@chatroom",
                              sender_id="u1", sender_name="阿甲")
        self.assertTrue(other.get("ignored"))
        ok = self.q.answer("脑筋急转弯", group_id="mj@chatroom",
                           sender_id="u1", sender_name="阿甲")
        self.assertEqual(ok.get("command"), "group.brain")


class GroupMenuTests(FunTestBase):
    def test_menu_lists_core_entries(self):
        d = self._say("菜单", sender="u1", name="阿甲")
        self.assertEqual(d.get("command"), "group.menu")
        reply = d.get("reply") or ""
        self.assertTrue(reply.startswith("@阿甲 "))
        for keyword in ("指令菜单", "今日战绩", "昨日战绩", "今日排行",
                        "查房", "抽签", "猜谜语", "脑筋急转弯", "直接开房"):
            self.assertIn(keyword, reply, keyword)

    def test_menu_help_alias_resolves(self):
        d = self._say("帮助", sender="u1", name="阿甲")
        self.assertEqual(d.get("command"), "group.menu")

    def test_menu_hides_disabled_entries(self):
        with tempfile.TemporaryDirectory() as home:
            RobotCommandStore(home).save(
                {"commands": {"group.brain": {"enabled": False}}})
            q = mq.MahjongQuery(self.dir, command_home=home)
            d = q.answer("菜单", group_id=GROUP,
                         sender_id="u1", sender_name="阿甲")
            self.assertEqual(d.get("command"), "group.menu")
            self.assertNotIn("脑筋急转弯", d.get("reply") or "")
            self.assertIn("猜谜语", d.get("reply") or "")


class RiddleLibraryTests(unittest.TestCase):
    def test_libraries_have_enough_items_and_valid_fields(self):
        self.assertGreaterEqual(len(mr.RIDDLES), 40)
        self.assertGreaterEqual(len(mr.BRAIN_TEASERS), 40)
        for pool in (mr.RIDDLES, mr.BRAIN_TEASERS):
            answers = set()
            for item in pool:
                self.assertTrue(str(item.get("q") or "").strip())
                self.assertTrue(str(item.get("answer") or "").strip())
                self.assertTrue(str(item.get("hint") or "").strip())
                self.assertTrue(str(item.get("explain") or "").strip())
                self.assertIsInstance(item.get("aliases"), list)
                self.assertTrue(item["aliases"])
                self.assertNotIn(item["answer"], answers, item["answer"])
                answers.add(item["answer"])

    def test_draw_and_judge_roundtrip(self):
        for kind, pool in (("riddle", mr.RIDDLES), ("brain", mr.BRAIN_TEASERS)):
            item = mr.draw_quiz(kind)
            self.assertGreaterEqual(item["rid"], 1)
            self.assertLessEqual(item["rid"], len(pool))
            self.assertEqual(pool[item["rid"] - 1]["answer"], item["answer"])
            self.assertTrue(mr.judge(item, item["answer"]))
            self.assertTrue(mr.judge(item, "我猜是" + item["answer"]))
        self.assertTrue(mr.draw_riddle())
        self.assertTrue(mr.draw_brain())

    def test_generic_riddles_contain_no_mahjong_terms(self):
        blob = "".join(
            str(x.get(k) or "") for x in mr.RIDDLES
            for k in ("q", "answer", "hint", "explain")
        )
        for banned in ("麻将", "胡牌", "杠上", "番型", "幺鸡", "刻子",
                       "顺子", "筒子", "万子", "清一色", "碰牌", "吃牌"):
            self.assertNotIn(banned, blob, banned)

    def test_brain_answers_are_short_core_words(self):
        for item in mr.BRAIN_TEASERS:
            self.assertLessEqual(len(str(item["answer"])), 6, item["answer"])


if __name__ == "__main__":
    unittest.main()
