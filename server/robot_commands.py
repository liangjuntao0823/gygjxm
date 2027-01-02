#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""机器人指令目录与可编辑触发词。

后台「机器人指令」页面和运行时共用这一份目录：
- DEFAULT_COMMANDS 定义每个功能能做什么、默认触发词、参数形态、数字键；
- robot_commands.json 只保存用户改过的触发词和启停状态；
- RobotCommandBook.resolve() 按场景解析文本，RobotAdmin / MahjongQuery 都走它。

改触发词不需要改插件，也不需要重启进程：每次收到指令都会读一次配置。
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

CONFIG_FILENAME = "robot_commands.json"
MAX_ALIASES = 12
MAX_ALIAS_LEN = 16

HELP_TEXT = """【公寓管家 · 管理员菜单】
回复数字或关键词：
1 概览：房源/电表/待办/经营/用户/队列
2 房源：各座在租与待租，可加「1座/2座/待租/已租」
3 查房源：查房源 1-2334上
4 电表：先列已接入用户和各自电表数量
5 查电表：查电表 涛（列出该用户全部电表，按剩余电量从低到高）
   也可查单台：查电表 1-2334上；「我的电表」只看自己
6 用户：用户角色与微信绑定
7 推送：四通道与机器人状态
8 待办：未完成和已到点的待办提醒
9 日志：最近操作记录
10 麻将（附加功能）：今日各房总战绩、玩家收支排序
11 经营：近期收租、租期到期、包租付租提醒（显示最紧急 10 条）
12 新增电表：新增电表 1-2334上 012348（先查通，再保存到你的电表清单）
   也可：直接查 012348（只查一次，不保存）
13 IP封禁：封 43.153.27.239（兼容“封IP 43.153.27.239”；解封 43.153.27.239；封禁列表）
14 查在线：最近10次机器人握手时间（精确到秒，升序）
0 测试推送：给自己发一条
发送「菜单」随时再看。"""

HELP_USER_TEXT = """【公寓管家 · 用户菜单】
回复数字或关键词：
1 我的数据：账号、电表、待办、经营提醒
2 我的电表：自己账号下的电表读数
3 我的待办：自己账号下的待办提醒
4 我的经营：自己账号下的收租、租期、付租提醒
5 房源：各座在租与待租
6 查房源：查房源 1-2334上
7 查电表：查电表 1-2334上；不在你清单里的户号也会直查一次
8 我的绑定：查看当前微信绑定的账号
9 新增电表：新增电表 1-2334上 012348（先查通，再保存）
发送「菜单」随时再看。"""

SCOPES = [
    {"key": "private_admin", "name": "管理员私聊",
     "description": "绑定微信的后台角色为 admin，私聊机器人可用的全局查询与管理指令"},
    {"key": "private_user", "name": "普通用户私聊",
     "description": "普通用户只能查自己账号下的电表、待办、经营和房源，不能使用全局指令"},
    {"key": "group", "name": "群内 @机器人",
     "description": "麻将群或房源群里 @机器人 后由插件转发的查询指令；不改麻将进程"},
    {"key": "plugin", "name": "微信插件固定",
     "description": "绑定/解绑由越狱插件在手机上直接处理，服务端无法改写，列在这里方便对照"},
]


def _item(id: str, scope: str, title: str, description: str, aliases: list[str],
          mode: str = "exact", args_hint: str = "", numeric: str = "",
          order: int = 0, editable: bool = True) -> dict[str, Any]:
    return {
        "id": id, "scope": scope, "title": title, "description": description,
        "defaultAliases": list(aliases), "aliases": list(aliases),
        "mode": mode, "argsHint": args_hint, "numeric": numeric,
        "order": order, "editable": bool(editable), "enabled": True,
    }


DEFAULT_COMMANDS: list[dict[str, Any]] = [
    # 管理员私聊
    _item("admin.menu", "private_admin", "菜单", "查看管理员指令菜单",
          ["菜单", "帮助", "help", "?", "指令"], order=1),
    _item("admin.overview", "private_admin", "概览", "房源、电表、待办、经营、用户和队列总览",
          ["概览", "状态", "summary"], numeric="1", order=2),
    _item("admin.houses", "private_admin", "房源", "按座号、出租状态筛选房源",
          ["房源"], mode="regex_prefix", args_hint="房源 2座 待租 / 房源 1座", numeric="2", order=3),
    _item("admin.house_detail", "private_admin", "查房源", "查单套房源明细",
          ["查房源"], mode="regex_prefix", args_hint="查房源 1-2334上", numeric="3", order=4),
    _item("admin.meters", "private_admin", "电表", "列出已接入用户和电表数量；可继续查某个用户",
          ["电表"], mode="regex_prefix", args_hint="电表 / 电表 涛", numeric="4", order=5),
    _item("admin.meter_detail", "private_admin", "查电表", "查某个用户的全部电表，或单台电表",
          ["查电表"], mode="regex_prefix", args_hint="查电表 涛 / 查电表 012348", numeric="5", order=6),
    _item("admin.my_meters", "private_admin", "我的电表", "只看管理员自己账号下的电表",
          ["我的电表"], order=7),
    _item("admin.users", "private_admin", "用户", "查看用户角色、设备和微信绑定",
          ["用户", "用户列表"], numeric="6", order=8),
    _item("admin.push", "private_admin", "推送", "查看四通道与机器人状态",
          ["推送", "通道"], numeric="7", order=9),
    _item("admin.todo", "private_admin", "待办", "查看全部未完成和已到点的待办",
          ["待办", "待办提醒", "我的待办"], numeric="8", order=10),
    _item("admin.logs", "private_admin", "日志", "查看后台最近操作日志",
          ["日志"], numeric="9", order=11),
    _item("admin.mahjong", "private_admin", "麻将（附加功能）", "查看今日麻将房号、玩家和历史战绩",
          ["麻将", "麻将助手"], numeric="10", order=12),
    _item("admin.business", "private_admin", "经营", "查看收租、租期到期和包租付租提醒",
          ["经营", "经营提醒", "收租", "租期", "付租"], numeric="11", order=13),
    _item("admin.add_meter", "private_admin", "新增电表", "先向平台直查，查通后保存到自己的电表清单",
          ["新增电表", "绑定电表"], mode="regex_prefix", args_hint="新增电表 1-2334上 012348", numeric="12", order=14),
    _item("admin.meter_once", "private_admin", "直接查", "只查一次单表，不加入电表清单",
          ["直接查"], mode="regex_prefix", args_hint="直接查 012348 / 直接查 1-2334上 012348", order=15),
    _item("admin.test_push", "private_admin", "测试推送", "给自己发一条测试消息",
          ["测试推送"], numeric="0", order=16),
    _item("admin.ip_ban", "private_admin", "封禁 IP", "手动封禁攻击 IP，兼容“封 1.2.3.4”和“封IP 1.2.3.4”",
          ["封IP", "封"], mode="regex_prefix", args_hint="封 43.153.27.239", numeric="13", order=17),
    _item("admin.ip_unban", "private_admin", "解封 IP", "解除指定 IP 的封禁",
          ["解封IP", "解封"], mode="regex_prefix", args_hint="解封 43.153.27.239", order=18),
    _item("admin.ip_ban_list", "private_admin", "封禁列表", "查看当前生效中的 IP 封禁",
          ["封禁列表", "封禁IP列表", "黑名单"], order=19),
    _item("admin.online_check", "private_admin", "查在线", "查看最近10次机器人握手时间",
          ["查在线", "在线", "握手记录"], numeric="14", order=20),

    # 普通用户私聊
    _item("user.menu", "private_user", "菜单", "查看普通用户指令菜单",
          ["菜单", "帮助", "help", "?", "指令"], order=1),
    _item("user.overview", "private_user", "我的数据", "自己账号的电表、待办、经营和房源总览",
          ["我的数据", "概览", "状态", "summary"], numeric="1", order=2),
    _item("user.meters", "private_user", "我的电表", "自己账号下的全部电表",
          ["我的电表", "电表"], numeric="2", order=3),
    _item("user.todo", "private_user", "我的待办", "自己账号下的待办提醒",
          ["我的待办", "待办", "待办提醒"], numeric="3", order=4),
    _item("user.business", "private_user", "我的经营", "自己账号下的收租、租期和付租提醒",
          ["我的经营", "经营", "经营提醒", "收租", "租期", "付租"], numeric="4", order=5),
    _item("user.houses", "private_user", "房源", "查看房源库和上下架状态",
          ["房源"], mode="regex_prefix", args_hint="房源 2座 待租", numeric="5", order=6),
    _item("user.house_detail", "private_user", "查房源", "查单套房源明细",
          ["查房源"], mode="regex_prefix", args_hint="查房源 1-2334上", numeric="6", order=7),
    _item("user.meter_detail", "private_user", "查电表", "查自己清单内的表；不在清单里会直查一次",
          ["查电表"], mode="regex_prefix", args_hint="查电表 012348", numeric="7", order=8),
    _item("user.binding", "private_user", "我的绑定", "查看当前微信绑定的账号和角色",
          ["我的绑定", "绑定状态"], numeric="8", order=9),
    _item("user.add_meter", "private_user", "新增电表", "先直查校验，查通后保存到自己的清单",
          ["新增电表", "绑定电表"], mode="regex_prefix", args_hint="新增电表 1-2334上 012348", numeric="9", order=10),
    _item("user.meter_once", "private_user", "直接查", "只查一次单表，不保存",
          ["直接查"], mode="regex_prefix", args_hint="直接查 012348", order=11),

    # 群内 @机器人（麻将查询）
    _item("group.today_overview", "group", "今日汇总", "今日各房总战绩和玩家收支",
          ["今日汇总", "今日麻将", "麻将汇总"], order=1),
    _item("group.today_rank", "group", "今日排行榜", "今日最高分、胡牌最多和最高番型",
          ["今日排行榜", "今日排行"], order=2),
    _item("group.today_summary", "group", "今日战绩", "今日简版战绩汇总",
          ["今日战绩"], order=3),
    _item("group.yesterday_summary", "group", "昨日战绩", "昨日简版战绩汇总",
          ["昨日战绩", "昨天战绩"], order=4),
    _item("group.today", "group", "今日", "今日战绩概览（通用入口）",
          ["今日"], order=5),
    _item("group.round_single", "group", "查单局", "查指定房号的某一小局战况",
          ["查第"], mode="regex_prefix", args_hint="查第 2 局 819036 / 查第2局819036", order=6),
    _item("group.rounds", "group", "逐局明细", "查指定房号每一小局的战况",
          ["查局", "逐局", "小局"], mode="regex_prefix", args_hint="查局 819036 / 查局 819036 第2局", order=7),
    _item("group.room", "group", "查房", "查指定房号的整场战绩",
          ["查房"], mode="regex_prefix", args_hint="查房 819036", order=8),
    _item("group.latest", "group", "战绩", "看最近一场战绩",
          ["战绩"], mode="contains", order=9),
    _item("group.fortune", "group", "抽签", "抽每日发财签，附今日牌运、手气指数与财神方位",
          ["抽签", "求签", "抽个签", "发财签"], order=10),
    _item("group.open_room", "group", "开房", "回复麻将游戏入口链接",
          ["开房", "开局链接", "游戏链接"], order=11),
    _item("group.direct_open_room", "group", "直接开房", "机器人自动创建公网麻将房并发出邀请，第一位进房的玩家当房主",
          ["直接开房"], order=12),
    _item("group.menu", "group", "群菜单", "查看麻将群可用指令菜单",
          ["菜单", "帮助", "指令", "功能"], order=0),
    _item("group.riddle", "group", "猜谜语", "机器人出一道通用谜语，群友@机器人发答案抢答，答对有恭喜和今日猜中数",
          ["猜谜语", "谜语", "猜谜", "来个谜语", "出题"], order=14),
    _item("group.brain", "group", "脑筋急转弯", "机器人出一道脑筋急转弯，群友抢答，答对有恭喜和今日猜中数",
          ["脑筋急转弯", "急转弯", "来个急转弯", "脑经急转弯", "急转弯题"], order=15),
    _item("group.riddle_hint", "group", "谜语提示", "猜谜语或脑筋急转弯进行中时要一条提示",
          ["谜语提示", "猜谜提示", "急转弯提示", "给个提示", "提示一下"], order=16),
    _item("group.riddle_reveal", "group", "谜语谜底", "抢答进行中时公布答案并结束本局",
          ["谜语谜底", "公布谜底", "揭晓谜底", "急转弯谜底", "急转弯答案", "放弃猜谜", "不猜了"], order=17),

    # 插件固定（只展示，不可改）
    _item("plugin.bind", "plugin", "绑定", "插件收到「绑定」后回复绑定链接，用户在链接里填管理员提供的 8 位机器人绑定码",
          ["绑定"], editable=False, order=1),
    _item("plugin.unbind", "plugin", "解绑", "插件直接解除当前微信与账号的绑定",
          ["解绑"], editable=False, order=2),
]


def _normalise_aliases(raw: Any) -> list[str]:
    if isinstance(raw, str):
        raw = raw.replace("，", ",").split(",")
    if not isinstance(raw, list):
        return []
    out: list[str] = []
    for value in raw:
        alias = str(value or "").strip()
        if not alias or alias in out:
            continue
        out.append(alias)
    return out[:MAX_ALIASES]


def _config_path(home: str | Path | None) -> Path | None:
    if not home:
        return None
    return Path(home) / CONFIG_FILENAME


class RobotCommandBook:
    """读取默认目录 + 覆盖配置，并提供运行时解析。"""

    def __init__(self, home: str | Path | None = None) -> None:
        self.path = _config_path(home)

    def _load_overrides(self) -> dict[str, dict[str, Any]]:
        if not self.path or not self.path.exists():
            return {}
        try:
            obj = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return {}
        commands = obj.get("commands") if isinstance(obj, dict) else None
        return commands if isinstance(commands, dict) else {}

    def items(self, scope: str = "") -> list[dict[str, Any]]:
        overrides = self._load_overrides()
        out: list[dict[str, Any]] = []
        for base in DEFAULT_COMMANDS:
            if scope and base["scope"] != scope:
                continue
            item = dict(base)
            override = overrides.get(base["id"]) if isinstance(overrides.get(base["id"]), dict) else {}
            aliases = _normalise_aliases(override.get("aliases")) if "aliases" in override else list(base["defaultAliases"])
            item["aliases"] = aliases
            item["enabled"] = bool(override.get("enabled", True)) if override else True
            out.append(item)
        return sorted(out, key=lambda x: int(x.get("order") or 0))

    def number_id(self, scope: str, number: str) -> str | None:
        for item in self.items(scope):
            if str(item.get("numeric") or "") == str(number) and item.get("enabled"):
                return str(item["id"])
        return None

    def is_enabled(self, scope: str, command_id: str) -> bool:
        for item in self.items(scope):
            if item.get("id") == command_id:
                return bool(item.get("enabled"))
        return False

    def resolve(self, scope: str, text: str) -> tuple[str, str] | None:
        """返回 (功能 id, 参数文本)。同一场景下更长的触发词优先。"""
        raw = str(text or "").strip().lstrip("/").strip()
        if not raw:
            return None
        low = raw.casefold()
        candidates: list[tuple[int, int, int, str, str]] = []
        for item in self.items(scope):
            if not item.get("enabled"):
                continue
            for alias in item.get("aliases") or []:
                a = str(alias or "").strip()
                if not a:
                    continue
                al = a.casefold()
                mode = str(item.get("mode") or "exact")
                if mode == "exact":
                    if low == al:
                        candidates.append((0, -len(a), int(item.get("order") or 0), str(item["id"]), ""))
                elif mode in ("prefix", "regex_prefix"):
                    if not low.startswith(al):
                        continue
                    rest = raw[len(a):]
                    if mode == "prefix" and rest and not rest[0].isspace():
                        continue
                    candidates.append((1, -len(a), int(item.get("order") or 0), str(item["id"]), rest.strip()))
                elif mode == "contains":
                    if al in low:
                        candidates.append((2, -len(a), int(item.get("order") or 0), str(item["id"]), ""))
        if not candidates:
            return None
        candidates.sort()
        _, _, _, cid, arg = candidates[0]
        return cid, arg

    def render_help(self, template: str, scope: str) -> str:
        """只改菜单行首的命令名，不动冒号后面的说明文字。

        例如把「11 经营：近期收租…」里的触发词改成「账单」后，只把行首的
        「经营」换掉，说明里的「收租」不会被误替换。
        """
        items = self.items(scope)
        aliases_by_id = {item["id"]: item for item in items}
        lines: list[str] = []
        context: tuple[str, str] | None = None
        for line in str(template or "").splitlines():
            text = line
            m = re.match(r"^(\s*)([0-9]+)(\s+)(.+)$", text)
            if m:
                indent, number, gap, rest = m.groups()
                chosen = None
                for item in items:
                    if not item.get("editable", True) or not item.get("enabled"):
                        continue
                    for old in item.get("defaultAliases") or []:
                        old = str(old)
                        if not old or not rest.startswith(old):
                            continue
                        tail = rest[len(old):len(old) + 1]
                        if tail and tail not in ("：", ":"):
                            continue
                        if chosen is None or len(old) > len(chosen[0]):
                            chosen = (old, str((item.get("aliases") or [item["title"]])[0]))
                if chosen:
                    old, primary = chosen
                    context = (old, primary)
                    rest = primary + rest[len(old):]
                    # 同一行后面若还举了原触发词的例子（“5 查电表：查电表 涛”），
                    # 只替换这个功能的默认首词，不碰“近期收租”这类说明。
                    rest = rest.replace(old, primary)
                    text = indent + number + gap + rest
            elif context and context[0] in text:
                # 编号行的续行（“   也可查单台：查电表 1-2334上”）跟着同一个功能同步
                text = text.replace(context[0], context[1])
            elif "菜单" in text or "指令" in text:
                # 只处理「发送「菜单」随时再看」这类提示行
                menu_item = aliases_by_id.get("admin.menu") or aliases_by_id.get("user.menu")
                if menu_item and menu_item.get("enabled"):
                    primary = str((menu_item.get("aliases") or ["菜单"])[0])
                    for old in menu_item.get("defaultAliases") or []:
                        old = str(old)
                        if old and f"「{old}」" in text:
                            text = text.replace(f"「{old}」", f"「{primary}」", 1)
                            break
            lines.append(text)
        return "\n".join(lines)


# 群菜单只展示常用入口；未列出的指令（如今日汇总、今日）仍可直接触发，后台指令页也能管理。
GROUP_MENU_LAYOUT: list[tuple[str, list[tuple[str, str]]]] = [
    ("📊 战绩查询", [
        ("group.today_summary", "今日简版战绩"),
        ("group.yesterday_summary", "昨天战绩汇总"),
        ("group.today_rank", "今日玩家排行"),
        ("group.room", "查房号整场战绩，如 查房 819036"),
        ("group.round_single", "查某一小局，如 查第2局 819036"),
        ("group.rounds", "查逐局明细，如 查局 819036"),
        ("group.latest", "最近一场战绩"),
    ]),
    ("🎮 娱乐互动", [
        ("group.fortune", "每日一签，附牌运/手气指数/财神方位，当天复用"),
        ("group.riddle", "通用谜语抢答"),
        ("group.brain", "脑筋急转弯抢答"),
        ("group.open_room", "发麻将游戏入口链接"),
        ("group.direct_open_room", "机器人自动建房，首位进房当房主"),
    ]),
]


def render_group_help(book: "RobotCommandBook") -> str:
    """按当前启用指令与后台自定义主触发词，动态生成麻将群指令菜单。"""
    items = {item["id"]: item for item in book.items("group")}
    lines = ["【麻将群指令菜单】"]
    for title, rows in GROUP_MENU_LAYOUT:
        lines.append(title)
        for cid, desc in rows:
            item = items.get(cid)
            if not item or not item.get("enabled"):
                continue
            primary = str((item.get("aliases") or [item.get("title") or cid])[0])
            lines.append(f"· {primary} — {desc}")
    menu_item = items.get("group.menu")
    if menu_item and menu_item.get("enabled"):
        primary = str((menu_item.get("aliases") or ["菜单"])[0])
        lines.append(f"❓ 发「{primary}」随时看本菜单")
    lines.append("直接 @机器人 + 指令名即可；带房号的指令把房号跟在后面。")
    return "\n".join(lines)


class RobotCommandStore:
    """后台读写配置；运行时只读，不需要重启。"""

    def __init__(self, home: str | Path) -> None:
        self.path = _config_path(home)

    def overview(self) -> dict[str, Any]:
        book = RobotCommandBook(self.path.parent if self.path else None)
        groups = []
        for scope in SCOPES:
            items = book.items(scope["key"])
            groups.append({**scope, "commands": items})
        book = RobotCommandBook(self.path.parent if self.path else None)
        return {"ok": True, "groups": groups,
                "menus": {"admin": book.render_help(HELP_TEXT, "private_admin"),
                          "user": book.render_help(HELP_USER_TEXT, "private_user")},
                "updatedAt": self._updated_at()}

    def save(self, payload: dict[str, Any]) -> dict[str, Any]:
        incoming = payload.get("commands") if isinstance(payload.get("commands"), dict) else None
        if incoming is None:
            return {"ok": False, "error": "commands_required", "message": "没有收到指令配置"}
        by_id = {str(item["id"]): item for item in DEFAULT_COMMANDS}
        overrides = RobotCommandBook(self.path.parent if self.path else None)._load_overrides()
        for key, value in incoming.items():
            item = by_id.get(str(key))
            if not item:
                return {"ok": False, "error": "unknown_command", "message": f"未知功能：{key}"}
            if not item.get("editable", True):
                return {"ok": False, "error": "readonly_command", "message": f"「{item['title']}」由插件固定，不能改"}
            if not isinstance(value, dict):
                value = {"aliases": value}
            aliases = _normalise_aliases(value.get("aliases"))
            enabled = bool(value.get("enabled", True))
            if enabled and not aliases:
                return {"ok": False, "error": "alias_required",
                        "message": f"「{item['title']}」至少要保留一个触发词"}
            if len(aliases) > MAX_ALIASES:
                return {"ok": False, "error": "too_many_aliases",
                        "message": f"「{item['title']}」最多 {MAX_ALIASES} 个触发词"}
            for alias in aliases:
                if len(alias) > MAX_ALIAS_LEN:
                    return {"ok": False, "error": "alias_too_long",
                            "message": f"「{alias}」太长了，单个触发词最多 {MAX_ALIAS_LEN} 个字"}
                if any(ch.isspace() for ch in alias):
                    return {"ok": False, "error": "alias_space",
                            "message": f"触发词不能带空格：{alias}"}
                if alias.isdigit():
                    return {"ok": False, "error": "alias_digit",
                            "message": "纯数字会和菜单快捷键冲突，请用文字触发词"}
            # 同一场景内不允许两个功能抢同一个触发词。
            for other in DEFAULT_COMMANDS:
                if other["scope"] != item["scope"] or other["id"] == item["id"]:
                    continue
                other_value = incoming.get(other["id"])
                if isinstance(other_value, dict) and "aliases" in other_value:
                    other_aliases = _normalise_aliases(other_value.get("aliases"))
                else:
                    other_aliases = (overrides.get(other["id"], {}) or {}).get("aliases", other["defaultAliases"])
                if not isinstance(other_aliases, list):
                    other_aliases = other["defaultAliases"]
                clash = set(a.casefold() for a in aliases) & set(str(a).casefold() for a in other_aliases)
                if clash:
                    return {"ok": False, "error": "alias_duplicate",
                            "message": f"「{sorted(clash)[0]}」已经属于「{other['title']}」，不能重复"}
            overrides[str(key)] = {"aliases": aliases, "enabled": enabled}
        self._write(overrides)
        return {**self.overview(), "message": "已保存，机器人下一条指令立即生效"}

    def reset(self, command_id: str = "") -> dict[str, Any]:
        overrides = RobotCommandBook(self.path.parent if self.path else None)._load_overrides()
        if command_id:
            if command_id not in overrides:
                return {**self.overview(), "message": "这条指令本来就是默认，无需恢复"}
            overrides.pop(command_id, None)
        else:
            overrides = {}
        self._write(overrides)
        return {**self.overview(), "message": "已恢复默认" if command_id else "已全部恢复默认"}

    def _write(self, overrides: dict[str, Any]) -> None:
        if not self.path:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        obj = {"version": 1, "commands": overrides,
               "updatedAt": time.strftime("%Y-%m-%d %H:%M:%S")}
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(obj, ensure_ascii=False, indent=2), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def _updated_at(self) -> str:
        if not self.path or not self.path.exists():
            return ""
        try:
            obj = json.loads(self.path.read_text(encoding="utf-8"))
            return str(obj.get("updatedAt") or "")
        except Exception:
            return ""
