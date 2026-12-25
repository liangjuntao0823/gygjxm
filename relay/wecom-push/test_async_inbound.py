#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import app as relay  # noqa: E402


def test_fast_query_sends_only_final_reply(monkeypatch):
    sent = []

    def fake_forward(message):
        return {"ok": True, "reply": "电量 12.3 度"}

    def fake_send_text(_token, content, user):
        sent.append((user, content))
        return {"ok": True}

    monkeypatch.setattr(relay, "forward_meter_inbound", fake_forward)
    monkeypatch.setattr(relay, "send_text", fake_send_text)

    relay.process_meter_message_async(
        {"userId": "u1", "content": "查 010401"}, wait_hint_sec=0.2)

    assert sent == [("u1", "电量 12.3 度")]


def test_slow_query_sends_wait_hint_then_final(monkeypatch):
    sent = []

    def fake_forward(message):
        time.sleep(0.12)
        return {"ok": True, "reply": "最终结果"}

    def fake_send_text(_token, content, user):
        sent.append(content)
        return {"ok": True}

    monkeypatch.setattr(relay, "forward_meter_inbound", fake_forward)
    monkeypatch.setattr(relay, "send_text", fake_send_text)

    relay.process_meter_message_async(
        {"userId": "u1", "content": "直接查 010401"}, wait_hint_sec=0.03)

    assert sent == ["正在查询，请稍等…", "最终结果"]


def test_duplicate_callback_does_not_reply(monkeypatch):
    sent = []
    monkeypatch.setattr(relay, "forward_meter_inbound",
                        lambda message: {"ok": True, "duplicate": True, "reply": "重复"})
    monkeypatch.setattr(relay, "send_text",
                        lambda *args: sent.append(args) or {"ok": True})

    relay.process_meter_message_async({"userId": "u1", "content": "x"}, 0.01)

    assert sent == []
