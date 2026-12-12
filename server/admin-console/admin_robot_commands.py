#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理后台 · 机器人指令（admin_robot_commands）

后台只改触发词和启停，不改功能实现；配置写到 store.home/robot_commands.json，
RobotAdmin 和 MahjongQuery 每次收到指令都会重新读取，不需要重启服务。
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

try:
    from robot_commands import RobotCommandStore
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from robot_commands import RobotCommandStore


class RobotCommandConsole:
    def __init__(self, home: str | Path) -> None:
        self.store = RobotCommandStore(home)

    def overview(self) -> dict[str, Any]:
        return self.store.overview()

    def save(self, body: dict[str, Any]) -> dict[str, Any]:
        return self.store.save(body or {})

    def reset(self, body: dict[str, Any]) -> dict[str, Any]:
        command_id = str((body or {}).get("id") or "").strip()
        return self.store.reset(command_id)
