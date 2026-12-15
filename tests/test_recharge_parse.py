#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""公众号充值通知解析规则回归测试。

这里的正则必须与 Tweak.xm 的 HBRechargeParse 保持一致；改插件解析时同步改这里。
"""
import re
import unittest


def first(text, pattern):
    m = re.search(pattern, text, re.I)
    return m.group(1) if m else ""


def parse(text):
    uid = first(text, r'(?:房源地址|户号|电表号|电表)[^0-9]{0,60}(0[12][0-9]{4})')
    if not uid:
        uid = first(text, r'\b(0[12][0-9]{4})\b')
    amount = first(text, r'(?:充值金额|到账金额|金额)[^0-9]{0,60}([0-9]+(?:\.[0-9]+)?)')
    if not amount:
        amount = first(text, r'([0-9]+(?:\.[0-9]+)?)\s*元')
    order = first(text, r'(?:交易单号|订单号|单号)[^A-Za-z0-9]{0,80}([A-Za-z0-9]{6,})')
    if not order:
        order = first(text, r'\b(KDE[0-9]{6,})\b')
    if not order:
        order = first(text, r'\b([0-9]{12,})\b')
    paid = first(text, r'(?:交易时间|充值时间|到账时间)[^0-9]{0,40}([0-9]{4}-[0-9]{1,2}-[0-9]{1,2}[^<\n]{0,20})')
    return uid, amount, order, paid


class RechargeParseTests(unittest.TestCase):
    def test_notification_with_title_does_not_grab_uid_as_amount(self):
        text = """充值成功通知
房源地址：012112
充值金额：100元
交易单号：KDE121002255117968
到账时间：2026-12-10 03:07:00"""
        self.assertEqual(parse(text), ("012112", "100", "KDE121002255117968",
                                       "2026-12-10 03:07:00"))

    def test_decimal_amount(self):
        text = "充值到账\n户号：012348\n充值金额：100.50元\n订单号：KDE20261211001"
        self.assertEqual(parse(text)[:3], ("012348", "100.50", "KDE20261211001"))

    def test_amount_fallback_without_label(self):
        text = "充值成功\n房源地址：010464\n100元\n交易单号：KDE888888888"
        self.assertEqual(parse(text)[:3], ("010464", "100", "KDE888888888"))


if __name__ == "__main__":
    unittest.main()
