#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把米兰公馆全部户号批量绑定到指定微信身份（机器人微信）。

用法：
  python3 meter_bind_all.py --open-id-file /tmp/robot_openid --interval 1.0

设计要点：
- 只调用公众号“添加绑定”页同一个接口 /kddz/electricmeterpost/addBindmeter，
  因此绑定会真实写入平台账号，公众号页面与 App 导入都能看到。
- 串行、限速、每 100 个额外停顿，尽量不触发平台风控；用户要求慢一点。
- 已绑定（平台返回“请勿重复绑定”）直接计为已存在，不报错。
- 进度写入 JSON，可断点续跑；失败清单单独输出，最后只补失败项。
- 不打印 openId，不修改本机数据库，不动用户已有绑定。
"""

from __future__ import annotations

import argparse
import json
import random
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from meter_room import format_uid_room, iter_master_rows

BASE = "http://wy.mlh-china.com"
PATH_INDEX = "kddz/electricmeterpost/index"
PATH_ADD = "kddz/electricmeterpost/addBindmeter"
PATH_LIST = "kddz/electricmeterpost/getBindList"
UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Mobile/15E148 MicroMessenger/8.0.38(0x1800262b) "
    "NetType/WIFI Language/zh_CN"
)


def post(path: str, fields: dict[str, str], timeout: float = 15.0) -> dict[str, Any]:
    req = urllib.request.Request(
        f"{BASE}/{path}",
        data=urllib.parse.urlencode(fields).encode("utf-8"),
        headers={
            "User-Agent": UA,
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded",
            "Origin": BASE,
            "Accept": "application/json, text/plain, */*",
        },
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
        raw = resp.read()
    return json.loads(raw.decode("utf-8", "replace"))


def bind_ids(open_id: str) -> list[str]:
    idx = post(PATH_INDEX, {"openId": open_id})
    data = idx.get("data") if isinstance(idx.get("data"), dict) else {}
    wid = str((data or {}).get("wechatId") or "")
    if idx.get("code") != 0 or not wid:
        raise RuntimeError(f"建立会话失败 code={idx.get('code')} msg={idx.get('msg')}")
    rows = post(PATH_LIST, {"wechatUserId": wid}).get("data") or []
    out: list[str] = []
    for row in rows:
        if isinstance(row, dict):
            uid = str(row.get("bindMeterId") or row.get("electricUserUid") or row.get("meterId") or "").strip()
        else:
            uid = str(row or "").strip()
        if uid and uid not in out:
            out.append(uid)
    return out, wid


def load_state(path: Path) -> dict[str, Any]:
    if path.is_file():
        try:
            return json.loads(path.read_text())
        except Exception:
            pass
    return {"ok": [], "already": [], "failed": [], "no_device": [], "done": 0}


def save_state(path: Path, state: dict[str, Any], wid: str) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    payload = dict(state)
    payload["wechatUserId"] = wid
    payload["updatedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
    tmp.write_text(json.dumps(payload, ensure_ascii=False))
    tmp.replace(path)


def is_no_device(msg: str) -> bool:
    """平台没有该户号对应设备：属于数据事实，不是风控，不应中断全量任务。"""
    return "未查到绑定设备" in msg


def classify(resp: dict[str, Any]) -> str:
    msg = str(resp.get("msg") or "")
    if resp.get("code") == 0 or "操作成功" in msg:
        return "ok"
    if "重复" in msg:
        return "already"
    return "failed"


def add_one(wid: str, uid: str, retries: int = 3) -> tuple[str, str]:
    last_msg = ""
    for attempt in range(retries + 1):
        try:
            resp = post(PATH_ADD, {"meterId": uid, "wechatUserId": wid})
            kind = classify(resp)
            if kind in ("ok", "already"):
                return kind, str(resp.get("msg") or "")
            last_msg = str(resp.get("msg") or f"code={resp.get('code')}")
            # 平台明确业务失败，不重试，避免放大请求
            return "failed", last_msg
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as e:
            last_msg = f"{type(e).__name__}: {e}"
            if attempt < retries:
                time.sleep(2 * (attempt + 1))
    return "failed", last_msg


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--open-id-file", required=True)
    ap.add_argument("--interval", type=float, default=1.0, help="每个请求之间的基础间隔秒")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 个，0=全部")
    ap.add_argument("--state", default="/tmp/meter_bind_progress.json")
    ap.add_argument("--max-streak", type=int, default=12, help="连续非‘无设备’失败多少次后停止")
    args = ap.parse_args()

    open_id = Path(args.open_id_file).read_text().strip()
    state_path = Path(args.state)
    state = load_state(state_path)
    state.setdefault("no_device", [])
    # 老进度里已经把‘无设备’记进 failed 的，迁移出来，续跑时不再重复请求
    for item in list(state.get("failed", [])):
        if isinstance(item, dict) and is_no_device(str(item.get("msg") or "")):
            state["no_device"].append(item["uid"])
    state["failed"] = [x for x in state.get("failed", []) if isinstance(x, dict) and not is_no_device(str(x.get("msg") or ""))]

    existing, wid = bind_ids(open_id)
    row_uids = [r["uid"] for r in iter_master_rows()]
    todo = [
        u for u in row_uids
        if u not in existing
        and u not in state["ok"]
        and u not in state["already"]
        and u not in state["no_device"]
    ]
    if args.limit:
        todo = todo[: args.limit]

    print(f"平台已有 {len(existing)} 个；总户号 {len(row_uids)} 个；本轮待绑 {len(todo)} 个", flush=True)
    print(f"间隔 {args.interval:.2f}s，预计 {len(todo) * (args.interval + 0.25) / 60:.1f} 分钟", flush=True)

    hard_fail_streak = 0
    for i, uid in enumerate(todo, 1):
        kind, msg = add_one(wid, uid)
        if kind == "ok":
            state["ok"].append(uid)
            hard_fail_streak = 0
        elif kind == "already":
            state["already"].append(uid)
            hard_fail_streak = 0
        elif is_no_device(msg):
            state["no_device"].append(uid)
            hard_fail_streak = 0
            print(f"[无设备] {uid} {format_uid_room(uid)} {msg}", flush=True)
        else:
            state["failed"].append({"uid": uid, "room": format_uid_room(uid), "msg": msg})
            hard_fail_streak += 1
            print(f"[失败] {uid} {format_uid_room(uid)} {msg}", flush=True)
            if hard_fail_streak >= args.max_streak:
                print(f"连续 {args.max_streak} 个业务失败，疑似平台上限或风控，已停止。", flush=True)
                break
        state["done"] = i
        if i % 20 == 0 or i == len(todo):
            save_state(state_path, state, wid)
            print(
                f"进度 {i}/{len(todo)} 成功 {len(state['ok'])} 已存在 {len(state['already'])} "
                f"失败 {len(state['failed'])} 无设备 {len(state['no_device'])} | {uid} {format_uid_room(uid)}",
                flush=True,
            )
        # 慢一点：基础间隔 + 随机抖动；每 100 个再停 5 秒
        time.sleep(max(0.1, args.interval + random.uniform(-0.15, 0.25)))
        if i % 100 == 0:
            time.sleep(5)

    save_state(state_path, state, wid)
    final, _ = bind_ids(open_id)
    print(
        f"完成：平台现有绑定 {len(final)} 个；成功 {len(state['ok'])} 已存在 {len(state['already'])} "
        f"失败 {len(state['failed'])} 无设备 {len(state['no_device'])}",
        flush=True,
    )
    if state["failed"]:
        print("失败清单前 20 条：", flush=True)
        for x in state["failed"][:20]:
            print(f"  {x['uid']} {x['room']} {x['msg']}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
