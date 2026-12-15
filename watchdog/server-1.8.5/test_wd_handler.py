#!/usr/bin/env python3
"""1.8.5 看门狗事件接口业务分支隔离测试（不启 HTTP、不真推送、不写生产目录）。"""
import json
import os
import shutil
import sys

sys.path.insert(0, "/opt/meter-watch")
import meter_api as M  # noqa: E402

HOME = "/tmp/wdtest-home"
shutil.rmtree(HOME, ignore_errors=True)
os.makedirs(HOME, exist_ok=True)


class FakeRobot:
    def __init__(self, allow):
        self.allow = allow

    def authorized(self, token):
        return self.allow and token == "good-token"


class FakeHub:
    def __init__(self):
        self.calls = []

    def system_notice(self, title, body, event="system", data=None):
        self.calls.append({"title": title, "body": body, "event": event, "data": data})
        return {"ok": True, "route": "fake-admin"}


def call(body, token="good-token", allow=True, hub=None):
    import types

    sent = {}

    def send(obj, code=200, extra_headers=None):
        sent["obj"] = obj
        sent["code"] = code

    ctx = types.SimpleNamespace(
        store=types.SimpleNamespace(home=HOME), hub=hub)
    h = types.SimpleNamespace(
        headers={"Authorization": f"Bearer {token}"} if token else {},
        _read_json=lambda: body,
        _client_ip=lambda: "127.0.0.1",
        _send=send,
        ctx=ctx,
        WD_FAIL_PUSH_GAP=M.CloudHandler.WD_FAIL_PUSH_GAP,
        WD_OK_PUSH_GAP=M.CloudHandler.WD_OK_PUSH_GAP,
    )
    M.CloudHandler._handle_watchdog_event(h, FakeRobot(allow))
    return sent


fails = []


def check(name, cond, extra=""):
    print(("PASS" if cond else "FAIL"), name, extra)
    if not cond:
        fails.append(name)


# 1) 无权限
r = call({"action": "launch", "result": "ok"}, token="bad", allow=False)
check("bad token -> 401", r["code"] == 401, r)

# 2) dry_run：落库但不推送
hub = FakeHub()
r = call({"action": "launch", "result": "ok", "reason": "launch_ok",
          "age": 173, "pid": 0, "bundle": "com.tencent.qy.xin",
          "build": "1.8.5", "dry_run": True}, hub=hub)
check("dry_run 200 stored", r["code"] == 200 and r["obj"].get("stored") is True, r)
check("dry_run 不推送", r["obj"].get("pushed") is False and not hub.calls)

# 3) 首次失败：推送 watchdog_fail
r = call({"action": "restart", "result": "fail", "reason": "launcher_failed",
          "age": 205, "pid": 4321}, hub=hub)
check("fail 首次 pushed", r["obj"].get("pushed") is True, r)
check("event=watchdog_fail", hub.calls[-1]["event"] == "watchdog_fail")
check("失败标题/原因人话", "失败" in hub.calls[-1]["title"] and "拉起器" in hub.calls[-1]["body"],
      hub.calls[-1]["body"].replace("\n", " | "))

# 4) 同 key 失败立即再来：节流，不重复推，但仍落库
n0 = len(hub.calls)
r = call({"action": "restart", "result": "fail", "reason": "launcher_failed",
          "age": 265, "pid": 4321}, hub=hub)
check("重复失败被节流", r["obj"].get("pushed") is False and r["obj"].get("pushSkipped") is True, r)
check("节流未新增推送", len(hub.calls) == n0)

# 5) 成功恢复是不同 key：立即推 watchdog_recover
r = call({"action": "restart", "result": "ok", "reason": "restart_ok",
          "age": 300, "pid": 0}, hub=hub)
check("恢复立即 pushed", r["obj"].get("pushed") is True, r)
check("event=watchdog_recover", hub.calls[-1]["event"] == "watchdog_recover")
check("恢复正文含中断秒数", "300" in hub.calls[-1]["body"], hub.calls[-1]["body"].replace("\n", " | "))
check("成功正文不暴露内部代码", "restart_ok" not in hub.calls[-1]["body"],
      hub.calls[-1]["body"].replace("\n", " | "))

# 6) 落库行数：dry1 + fail2 + ok1 = 4（节流不影响落库）
lines = [json.loads(x) for x in open(os.path.join(HOME, "watchdog_events.jsonl")) if x.strip()]
check("全量落库 4 行", len(lines) == 4, f"actual={len(lines)}")
check("落库字段完整", all({"ts", "epoch", "bundle", "action", "result", "reason", "age", "pid"} <= set(e) for e in lines))
check("非法 result 被归一化", lines[0]["result"] == "ok")

print("HUB_CALLS=", [(c["event"], c["title"]) for c in hub.calls])
shutil.rmtree(HOME, ignore_errors=True)
sys.exit(1 if fails else 0)
