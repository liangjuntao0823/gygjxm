# -*- coding: utf-8 -*-
"""机器人绑定码：8 位数字，24 小时惰性轮换。

和 App 设备授权码分开存 service.json：
- robot_bind_code           当前 8 位数字码，允许前导 0
- robot_bind_code_rotated_at 上次轮换时间（秒）

后台打开“服务器与文件”时调用 code_state 会自动检查轮换；机器人确认绑定
时也会调用同一个函数，因此后台不常开也能按时换新。
"""

from __future__ import annotations

import secrets
import time
from typing import Any, Callable

ROTATE_SEC = 24 * 3600


def new_code() -> str:
    """8 位随机数字绑定码（允许前导 0，固定 8 位）。"""
    return f"{secrets.randbelow(10 ** 8):08d}"


def code_state(svc: dict[str, Any], save: Callable[[dict[str, Any]], None] | None = None,
               force: bool = False, now: float | None = None) -> dict[str, Any]:
    """读取当前机器人绑定码，按需惰性轮换并落盘。"""
    now = time.time() if now is None else float(now)
    last = float(svc.get("robot_bind_code_rotated_at") or 0.0)
    changed = False
    if force:
        svc["robot_bind_code"] = new_code()
        svc["robot_bind_code_rotated_at"] = now
        changed = True
    elif last <= 0:
        # 首次启用：已有码只补记轮换时间；没有码才生成，避免部署时无谓换码。
        if not str(svc.get("robot_bind_code") or "").strip():
            svc["robot_bind_code"] = new_code()
        svc["robot_bind_code_rotated_at"] = now
        changed = True
    elif now - last >= ROTATE_SEC:
        svc["robot_bind_code"] = new_code()
        svc["robot_bind_code_rotated_at"] = now
        changed = True
    if changed and save is not None:
        save(svc)
    code = str(svc.get("robot_bind_code") or "")
    rotated = float(svc.get("robot_bind_code_rotated_at") or 0.0)
    remaining = max(0, int(ROTATE_SEC - (now - rotated))) if rotated else ROTATE_SEC
    return {
        "robotBindCode": code,
        "robotBindRotatedAt": rotated,
        "robotBindRemainingSec": remaining,
        "robotBindRotateIntervalSec": ROTATE_SEC,
    }
