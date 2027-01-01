#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""娱乐玩法单测：每日一签复用、抢答谜语状态机、战绩搞笑称号、新指令注册。

全部使用虚构昵称 / 群号 / 房号与临时目录，不读写真实麻将账本。
"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path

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

    def test_no_pending_riddle_does_not_intercept_chat(self):
        d = self._say("今天吃什么", sender="u1", name="阿甲")
        self.assertTrue(d.get("ignored"))
        self.assertFalse((d.get("reply") or "").startswith("@阿甲"))
        # 裸“谜底”在没有题时也必须静默，不能乱揭晓。
        d2 = self._say("谜底", sender="u1", name="阿甲")
        self.assertTrue(d2.get("ignored"))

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
            self.assertTrue(d.get("ignored"))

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
        self.assertEqual(say_prefixed("今日称号").get("command"), "group.titles")


class TitlesTests(FunTestBase):
    def test_titles_from_real_fixture(self):
        self._write_match()
        d = self._say("今日称号", sender="u1", name="涛")
        self.assertEqual(d.get("command"), "group.titles")
        reply = d.get("reply") or ""
        self.assertTrue(reply.startswith("@涛 "))
        self.assertIn("今日搞笑称号", reply)
        self.assertIn("阿强", reply)
        self.assertIn("今日财神", reply)
        self.assertIn("胡牌机器", reply)
        self.assertIn("番王", reply)
        self.assertIn("清一色", reply)
        # 只有 1 场时不发“劳模”，避免人人有份。
        self.assertNotIn("劳模", reply)

    def test_titles_aliases_resolve(self):
        book = self.q.book
        for text in ("搞笑称号", "称号", "今日头衔", "搞笑奖状", "奖状"):
            self.assertEqual(book.resolve("group", text)[0],
                             "group.titles", text)

    def test_titles_empty_day_friendly(self):
        d = self._say("今日称号", sender="u1", name="阿甲")
        self.assertEqual(d.get("command"), "group.titles")
        self.assertIn("今天还没有战绩", d.get("reply") or "")


class CommandRegistrationTests(unittest.TestCase):
    def setUp(self):
        self.book = mq.RobotCommandBook()

    def test_new_group_commands_resolve(self):
        cases = {
            "猜谜语": "group.riddle",
            "谜语": "group.riddle",
            "来个谜语": "group.riddle",
            "换一题": "group.riddle",
            "再来一题": "group.riddle",
            "谜语提示": "group.riddle_hint",
            "给个提示": "group.riddle_hint",
            "提示一下": "group.riddle_hint",
            "谜语谜底": "group.riddle_reveal",
            "公布谜底": "group.riddle_reveal",
            "不猜了": "group.riddle_reveal",
            "今日称号": "group.titles",
            "搞笑称号": "group.titles",
            "奖状": "group.titles",
        }
        for text, cid in cases.items():
            hit = self.book.resolve("group", text)
            self.assertIsNotNone(hit, text)
            self.assertEqual(hit[0], cid, text)

    def test_bare_hint_and_answer_words_fall_through_to_riddle_flow(self):
        # 裸“提示/谜底/答案”不注册成指令，必须留给抢答状态机判定。
        for text in ("提示", "谜底", "答案"):
            self.assertIsNone(self.book.resolve("group", text), text)

    def test_backend_can_disable_new_commands(self):
        with tempfile.TemporaryDirectory() as home:
            res = RobotCommandStore(home).save({"commands": {
                "group.titles": {"enabled": False},
                "group.riddle": {"enabled": False},
            }})
            self.assertTrue(res.get("ok"))
            book = mq.RobotCommandBook(home)
            self.assertIsNone(book.resolve("group", "今日称号"))
            self.assertIsNone(book.resolve("group", "猜谜语"))
            # 未禁用的抽签仍可用。
            self.assertEqual(book.resolve("group", "抽签")[0], "group.fortune")


if __name__ == "__main__":
    unittest.main()
