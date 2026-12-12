#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""电表户号 → 房源房号的统一识别规则（米兰公馆 2026-12 规则）。

规则由用户给定：
- 6 位纯数字，前两位是座号：01 = 1 座，02 = 2 座；
- 中间两位是楼层，最后两位是房号序号；
- 1 座：4–24 楼，每层 64 间；01–63 正常，64 映射为 43A；
- 2 座 4–9 楼：每层 23 间，01–23；
- 2 座 10–21 楼：每层 25 间，01–24 正常，25 映射为 11A；
- 房号统一紧凑写法：1座401、1座443A、2座1011A。

这个模块同时被 meter-watch、admin-console 使用，App 端在 MeterModels.swift
里保留同样规则的轻量实现；改规则时必须两边一起改。
"""

from __future__ import annotations

from typing import Any, Iterator

TOWER_NAMES = {"01": "1座", "02": "2座"}
MASTER_ROW_COUNT = 1654


def _rule_parts(uid: str) -> tuple[str, int, int, str, str] | None:
    """返回 (座号, 楼层, 尾号, 房号, 备注)；规则外返回 None。"""
    u = str(uid or "").strip()
    if len(u) != 6 or not u.isdigit() or u[:2] not in TOWER_NAMES:
        return None
    tower = u[:2]
    floor = int(u[2:4])
    unit = int(u[4:6])
    if tower == "01":
        if not (4 <= floor <= 24):
            return None
        if not (1 <= unit <= 64):
            return None
        if unit == 64:
            return tower, floor, unit, f"{floor}43A", "64=43A"
        return tower, floor, unit, f"{floor}{unit:02d}", ""
    # 2 座
    if 4 <= floor <= 9:
        if not (1 <= unit <= 23):
            return None
        return tower, floor, unit, f"{floor}{unit:02d}", ""
    if 10 <= floor <= 21:
        if not (1 <= unit <= 25):
            return None
        if unit == 25:
            return tower, floor, unit, f"{floor}11A", "25=11A"
        return tower, floor, unit, f"{floor}{unit:02d}", ""
    return None


def format_uid_room(uid: str) -> str:
    """按户号推导房号；无法识别时返回空串。"""
    parts = _rule_parts(uid)
    if parts is None:
        return ""
    tower, _floor, _unit, room, _note = parts
    return TOWER_NAMES[tower] + room


def legacy_format_uid_room(uid: str) -> str:
    """旧规则（2026-12 前）的房号：后四位原样拼接，1 座 64 才映射 43A。"""
    u = str(uid or "").strip()
    if len(u) != 6 or not u.isdigit() or u[:2] not in TOWER_NAMES:
        return ""
    if u[:2] == "01" and u[-2:] == "64":
        return TOWER_NAMES[u[:2]] + u[2:4] + "43A"
    return TOWER_NAMES[u[:2]] + u[2:]


def is_legacy_auto_room(uid: str, room: str) -> bool:
    """判断某条房号备注是否只是旧规则的自动结果，应迁回空值按新规则显示。"""
    stored = str(room or "").strip()
    legacy = legacy_format_uid_room(uid)
    current = format_uid_room(uid)
    return bool(stored) and stored == legacy and legacy != current


def iter_master_rows() -> Iterator[dict[str, Any]]:
    """按规则枚举全部 1782 个户号，供总库初始化和双方测试共用。"""
    for tower, floors, units in (
        # 用户 2026-12-12 定稿：1 座 8 楼、18 楼整层不再纳入总库底表。
        ("01", [f for f in range(4, 25) if f not in (8, 18)], range(1, 65)),
        ("02", range(4, 10), range(1, 24)),
        ("02", range(10, 22), range(1, 26)),
    ):
        for floor in floors:
            for unit in units:
                uid = f"{tower}{floor:02d}{unit:02d}"
                parts = _rule_parts(uid)
                if parts is None:  # 防御：规则与枚举不一致时直接暴露
                    raise RuntimeError(f"规则枚举出现无效户号: {uid}")
                _t, _f, _u, room, note = parts
                yield {
                    "uid": uid,
                    "tower": TOWER_NAMES[tower],
                    "floor": floor,
                    "roomSeq": f"{unit:02d}",
                    "room": TOWER_NAMES[tower] + room,
                    "note": note,
                    "inRule": True,
                }


def normalize_room(uid: str, manual: str = "") -> tuple[str, str, str]:
    """返回 (显示房号, 来源, 自动识别房号)。

    来源：manual（App/后台手填优先）、auto（按户号识别）、none（无法识别）。
    """
    manual = str(manual or "").strip()
    auto = format_uid_room(uid)
    # 旧数据/误操作可能把户号原样写进房号备注；这种情况按未备注处理，
    # 否则推送模板里的“房号”会变成一串户号。
    if manual and manual == str(uid or "").strip() and manual.isdigit():
        manual = ""
    if manual:
        return manual, "manual", auto
    if auto:
        return auto, "auto", auto
    return "", "none", ""


def room_fields(uid: str, manual: str = "") -> dict[str, Any]:
    """给后台/API 输出统一字段，避免每个调用方自己拼。"""
    display, source, auto = normalize_room(uid, manual)
    clean_manual = str(manual or "").strip()
    if clean_manual and clean_manual == str(uid or "").strip() and clean_manual.isdigit():
        clean_manual = ""
    return {
        "room": display,
        "roomDisplay": display,
        "roomAuto": auto,
        "roomManual": clean_manual,
        "roomSource": source,
    }
