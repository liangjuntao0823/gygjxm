"""微信机器人管理员指令（只读为主）。

绑定微信的用户如果后台角色是 admin，可以私聊机器人查询全局信息。
普通用户只认绑定/解绑，不会因为随便聊天被机器人骚扰。
"""

from __future__ import annotations

import ipaddress
import re
import time
from typing import Any

try:
    from robot_commands import HELP_TEXT, HELP_USER_TEXT, RobotCommandBook
except ImportError:  # 本地按 notify-hub 目录跑测试时，从仓库 server/ 根导入
    import sys
    from pathlib import Path as _Path
    sys.path.insert(0, str(_Path(__file__).resolve().parents[1]))
    from robot_commands import HELP_TEXT, HELP_USER_TEXT, RobotCommandBook


_COMMANDISH = re.compile(
    r"^(菜单|帮助|help|指令|概览|状态|summary|房源|查房源|电表|查电表|"
    r"用户|用户列表|推送|通道|待办|待办提醒|我的待办|经营|经营提醒|"
    r"我的数据|我的电表|我的经营|我的绑定|收租|租期|付租|日志|"
    r"测试推送|查在线|在线|握手记录|麻将|麻将助手|新增电表|绑定电表|直接查|"
    r"封禁列表|封禁IP列表|黑名单|解封IP|解封|封IP|封)(?:\s|$|\.)",
    re.IGNORECASE,
)
_METER_ACCESS_COMMAND = re.compile(
    r"^(?:我的电表|查电表|直接查|电表查询|电表余额|电表明细|新增电表|绑定电表|电表)(?:\s|$)",
    re.IGNORECASE,
)
ROBOT_ACCESS_DENIED_REPLY = (
    "你还没有接入公寓管家电表服务，暂时不能查询或管理电表。\n"
    "请先私聊机器人发送「绑定」，按回复的链接完成接入后再使用。"
)


def _clip(text: str, limit: int = 900) -> str:
    text = str(text or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _num(value: Any, digits: int = 0) -> str:
    try:
        if digits:
            return f"{float(value):.{digits}f}"
        return str(int(float(value)))
    except Exception:
        return "0"


def _house_value(house: dict[str, Any], key: str, default: Any = "") -> Any:
    """房源库接口可能返回 fields 子对象，也可能直接平铺；两种都兼容。"""
    fields = house.get("fields") if isinstance(house.get("fields"), dict) else {}
    if key in fields:
        return fields.get(key)
    return house.get(key, default)


def _plain(value: Any, suffix: str = "") -> str:
    text = str(value or "").strip()
    if not text or text.lower() in ("none", "null"):
        return "-"
    return text + suffix


class RobotAdmin:
    """把 hub、房源后台、电表后台组合成机器人可查询的信息面。"""

    def __init__(self, hub: Any, house_admin: Any = None,
                 meter_admin: Any = None, mahjong: Any = None,
                 ipban: Any = None, audit_writer: Any = None) -> None:
        self.hub = hub
        self.house = house_admin
        self.meter = meter_admin
        self.mahjong = mahjong
        self.ipban = ipban
        self.audit_writer = audit_writer
        home = getattr(getattr(hub, "store", None), "home", None)
        self.book = RobotCommandBook(home)

    def _help(self, admin: bool) -> str:
        return self.book.render_help(HELP_TEXT if admin else HELP_USER_TEXT,
                                     "private_admin" if admin else "private_user")

    # ---- 绑定与身份 ----
    def _binding(self, wxid: str) -> dict[str, Any] | None:
        q = getattr(self.hub, "robot_queue", None)
        bindings = getattr(q, "bindings", None) if q is not None else None
        if bindings is None:
            return None
        b = bindings.binding_by_wxid(wxid)
        if not isinstance(b, dict):
            return None
        token = str(b.get("userToken") or "")
        user = (self.hub.store.doc().get("users") or {}).get(token) or {}
        b["role"] = str(user.get("role") or "")
        b["username"] = str(user.get("username") or b.get("username") or user.get("name") or "")
        return b

    @staticmethod
    def _is_admin(binding: dict[str, Any] | None) -> bool:
        return bool(binding and str(binding.get("role") or "").lower() == "admin")

    @staticmethod
    def _commandish(cmd: str) -> bool:
        """判断文本是否像机器人指令。

        插件现在已经不再维护白名单，所有私聊文本都会送到这里；服务端必须
        自己把日常聊天和指令分开，避免管理员随便聊一句就收到一整页菜单。
        新增指令时只改本文件的正则和 handle，不需要重新编译插件。
        """
        return bool(_COMMANDISH.match(str(cmd or "").strip()))

    @staticmethod
    def _is_meter_access_command(cmd: str) -> bool:
        return bool(_METER_ACCESS_COMMAND.match(str(cmd or "").strip()))

    # ---- 格式化 ----
    def _house_stats(self) -> dict[str, Any]:
        try:
            return (self.house.list() if self.house is not None else {}).get("stats") or {}
        except Exception:
            return {}

    def _meter_view(self) -> dict[str, Any]:
        try:
            return self.meter.tenants() if self.meter is not None else {}
        except Exception:
            return {}

    def _reminder_rows(self, module: str, only_token: str = "") -> list[tuple[float, dict[str, Any], str]]:
        """汇总各账号各设备上报的待办/经营提醒，按业务 id 去重后按到点时间排序。

        服务端只存到点要推的文案，不存完整台账；这里只做只读汇总。同一提醒
        可能被同一账号多台设备各报一次，id 相同就只保留一条。
        """
        users = self.hub.store.doc().get("users") or {}
        rows: list[tuple[float, dict[str, Any], str]] = []
        seen: set[str] = set()
        for token, user in users.items():
            if not isinstance(user, dict):
                continue
            if only_token and str(token) != str(only_token):
                continue
            name = str(user.get("username") or user.get("name") or "未命名")
            all_rem = user.get("reminders")
            if not isinstance(all_rem, dict):
                continue
            for items in all_rem.values():
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    if str(item.get("module") or "") != module:
                        continue
                    rid = str(item.get("id") or "")
                    if rid and rid in seen:
                        continue
                    if rid:
                        seen.add(rid)
                    try:
                        due = float(item.get("due_at") or 0)
                    except (TypeError, ValueError):
                        continue
                    if due <= 0:
                        continue
                    rows.append((due, item, name))
        rows.sort(key=lambda x: x[0])
        return rows

    @staticmethod
    def _due_label(due: float, now: float) -> str:
        label = time.strftime("%m-%d %H:%M", time.localtime(due))
        if due < now:
            return "已到点 " + label
        if due - now < 86400:
            return "今天 " + label
        return label

    def _overview(self) -> str:
        st = self._house_stats()
        mt = self._meter_view()
        ms = mt.get("summary") or {}
        low_count = sum(1 for t in (mt.get("tenants") or [])
                        for m in (t.get("meters") or []) if m.get("low"))
        info = self.hub.robot_info()
        q = info.get("queue") or {}
        users = self.hub.store.doc().get("users") or {}
        admin_count = sum(1 for u in users.values()
                          if isinstance(u, dict) and str(u.get("role") or "") == "admin")
        todo_count = len(self._reminder_rows("todo"))
        biz_count = len(self._reminder_rows("business"))
        lines = [
            "【公寓管家 · 概览】",
            f"房源 {st.get('total', 0)} 套｜待租 {st.get('available', 0)}｜已租 {st.get('rented', 0)}",
            f"1座 {st.get('tower1', 0)} 套｜2座 {st.get('tower2', 0)} 套",
            f"电表账户 {ms.get('tenants', 0)} 个｜电表 {ms.get('meters', 0)} 台｜低电量 {low_count}",
            f"待办提醒 {todo_count} 条｜经营提醒 {biz_count} 条",
            f"用户 {len(users)} 个（管理员 {admin_count}）",
            f"机器人 {'在线' if info.get('online') else '离线'}｜待拉取 {q.get('pending', 0)} 条｜已绑定 {info.get('boundUsers', 0)} 人",
            f"服务器时间 {info.get('serverTime') or time.strftime('%Y-%m-%d %H:%M:%S')}",
        ]
        return "\n".join(lines)

    def _houses(self, arg: str = "") -> str:
        tower = ""
        status = ""
        if "2座" in arg or arg.strip() == "2":
            tower = "2"
        elif "1座" in arg or arg.strip() == "1":
            tower = "1"
        if "待租" in arg or "未租" in arg:
            status = "available"
        elif "已租" in arg or "出租" in arg:
            status = "rented"
        doc = self.house.list(tower=tower, status=status) if self.house is not None else {}
        rows = doc.get("houses") or []
        counts: dict[str, dict[str, int]] = {}
        for h in rows:
            tw = str(_house_value(h, "tower", "?") or "?")
            ss = str(_house_value(h, "status") or "")
            slot = counts.setdefault(tw, {"available": 0, "rented": 0})
            if ss in slot:
                slot[ss] += 1
        scope = []
        if tower:
            scope.append(f"{tower}座")
        if status:
            scope.append("待租" if status == "available" else "已租")
        title = "【房源" + (" · " + " · ".join(scope) if scope else "") + f"】共 {len(rows)} 套"
        lines = [title]
        for tw in ("1", "2"):
            if tw in counts:
                lines.append(f"{tw}座：待租 {counts[tw]['available']}｜已租 {counts[tw]['rented']}")
        sample = rows[:12]
        if sample:
            lines.append("最近/部分房源：")
            for h in sample:
                room = str(h.get("roomKey") or "")
                status_label = "待租" if str(_house_value(h, "status")) == "available" else "已租"
                price = _house_value(h, "price", "")
                landlord = _house_value(h, "landlord", "")
                lines.append(f"{room}｜{status_label}｜{_plain(price, '元')}｜{_plain(landlord)}")
        else:
            lines.append("没有符合条件的房源。")
        lines.append("查单套：查房源 1-2334上")
        return "\n".join(lines)

    def _find_house(self, query: str) -> dict[str, Any] | None:
        if self.house is None:
            return None
        q = str(query or "").strip()
        if not q:
            return None
        doc = self.house.list(q=q)
        rows = doc.get("houses") or []
        if not rows:
            return None
        # 优先完整房号命中，其次房号包含。
        exact = next((h for h in rows if str(h.get("roomKey") or "") == q), None)
        return exact or rows[0]

    def _house_detail(self, query: str) -> str:
        h = self._find_house(query)
        if not h:
            return f"没找到「{query}」。房号写法：1-2334上 / 2-1418下。"
        media = h.get("media") if isinstance(h.get("media"), list) else []
        room = str(h.get("roomKey") or "")
        status = "待租" if str(_house_value(h, "status")) == "available" else "已租"
        price = _house_value(h, "price", "")
        price_text = _plain(price, " 元") if str(price or "").strip() not in ("", "None") else "-"
        lines = [
            f"【{room}】",
            f"状态：{status}",
            f"租金：{price_text}",
            f"房东：{_plain(_house_value(h, 'landlord'))}",
            f"户型：{_plain(_house_value(h, 'layout'))}",
            f"密码：{_plain(_house_value(h, 'password'))}",
            f"备注：{_plain(_house_value(h, 'remark'))}",
            f"实拍：{'有（%d 个文件）' % len(media) if media else '无'}",
        ]
        return "\n".join(lines)

    @staticmethod
    def _meter_stamp(m: dict[str, Any]) -> str:
        value = str(m.get("time") or m.get("lastReadAt") or "").strip()
        if value:
            # 2026-12-09 11:00:00 / 2026-12-09T11:00 -> 12-09 11:00
            if len(value) >= 16 and value[4:5] == "-" and value[7:8] == "-":
                return value[5:16].replace("T", " ")
            return value
        try:
            ts = float(m.get("lastOkTs") or 0)
            if ts > 0:
                return time.strftime("%m-%d %H:%M", time.localtime(ts))
        except (TypeError, ValueError):
            pass
        return "—"

    @staticmethod
    def _meter_room(m: dict[str, Any]) -> str:
        return str(m.get("room") or m.get("roomAuto") or m.get("roomManual") or m.get("uid") or "—")

    @staticmethod
    def _meter_sort(m: dict[str, Any]) -> float:
        value = m.get("shengyu")
        if value in (None, ""):
            return float("inf")
        try:
            return float(value)
        except (TypeError, ValueError):
            return float("inf")

    def _format_meter_table(self, title: str, rows: list[dict[str, Any]], accounts: int) -> str:
        low = sum(1 for m in rows if m.get("low"))
        lines = [title,
                 f"账户 {accounts} 个｜电表 {len(rows)} 台｜低电量 {low}",
                 "房号｜户号｜剩余电量｜抄表时间"]
        if not rows:
            lines.append("没有电表记录。")
            return "\n".join(lines)
        for m in sorted(rows, key=self._meter_sort):
            lines.append("｜".join([
                self._meter_room(m),
                str(m.get("uid") or "—"),
                _num(m.get("shengyu"), 1) + "度",
                self._meter_stamp(m),
            ]))
        return "\n".join(lines)

    def _meter_users(self) -> str:
        doc = self._meter_view()
        users: dict[str, dict[str, Any]] = {}
        for t in doc.get("tenants") or []:
            hub = t.get("hub") if isinstance(t.get("hub"), dict) else {}
            name = str(hub.get("username") or "").strip()
            if not name:
                continue
            row = users.setdefault(name, {"accounts": 0, "meters": [], "devices": set()})
            row["accounts"] += 1
            row["meters"].extend(t.get("meters") or [])
            if t.get("device"):
                row["devices"].add(str(t.get("device") or ""))
        if not users:
            return "【电表】\n还没有已接入的电表用户。"
        lines = ["【电表 · 已接入用户】"]
        for name, row in sorted(users.items()):
            low = sum(1 for m in row["meters"] if m.get("low"))
            lines.append(f"{name}｜{len(row['meters'])} 台｜低电量 {low}｜账户 {row['accounts']}")
        lines.append("查看某个用户：查电表 用户名，例如「查电表 涛」")
        return "\n".join(lines)

    def _meter_user_match(self, query: str) -> str:
        q = str(query or "").strip()
        if not q:
            return ""
        names: list[str] = []
        for t in (self._meter_view().get("tenants") or []):
            hub = t.get("hub") if isinstance(t.get("hub"), dict) else {}
            name = str(hub.get("username") or "").strip()
            if name and name not in names:
                names.append(name)
        exact = next((n for n in names if n == q), "")
        if exact:
            return exact
        hits = [n for n in names if q in n]
        return hits[0] if len(hits) == 1 else ""

    def _meter_user_list(self, name: str) -> str:
        rows: list[dict[str, Any]] = []
        accounts = 0
        for t in (self._meter_view().get("tenants") or []):
            hub = t.get("hub") if isinstance(t.get("hub"), dict) else {}
            if str(hub.get("username") or "").strip() == name:
                accounts += 1
                rows.extend(t.get("meters") or [])
        if not rows:
            return f"【电表 · {name}】\n这个用户名下还没有电表。"
        return self._format_meter_table(f"【电表 · {name}】", rows, accounts)

    def _meters(self, arg: str = "") -> str:
        q = str(arg or "").strip()
        if q:
            return self._meter_detail(q)
        return self._meter_users()

    def _meter_detail(self, query: str, binding: dict[str, Any] | None = None) -> str:
        q = str(query or "").strip()
        if not q:
            return self._meter_users()
        user = self._meter_user_match(q)
        if user:
            return self._meter_user_list(user)
        needle = q.lower()
        for t in (self._meter_view().get("tenants") or []):
            for m in t.get("meters") or []:
                hay = f"{m.get('room') or ''} {m.get('uid') or ''}".lower()
                if needle and needle in hay:
                    return "\n".join([
                        f"【电表 {self._meter_room(m)}】",
                        f"房号：{self._meter_room(m)}",
                        f"户号：{m.get('uid') or '—'}",
                        f"剩余：{_num(m.get('shengyu'), 1)} 度",
                        f"累计：{_num(m.get('leiji'), 1)} 度",
                        f"状态：{m.get('zhuangtai') or '—'}",
                        f"抄表时间：{self._meter_stamp(m)}",
                    ])
        if q.isdigit() and binding:
            return self._meter_query_reply(binding, q, add_hint=False)
        return f"没找到「{query}」。先发「电表」看已接入用户；直查单表发「直接查 户号」。"

    def _user_meters(self, binding: dict[str, Any]) -> tuple[list[dict[str, Any]], int]:
        """只取绑定用户名下账户的电表；管理员视图不返回完整令牌，这里按用户名匹配。"""
        name = str(binding.get("username") or "").strip()
        rows: list[dict[str, Any]] = []
        accounts = 0
        for t in (self._meter_view().get("tenants") or []):
            hub = t.get("hub") if isinstance(t.get("hub"), dict) else {}
            if name and str(hub.get("username") or "") == name:
                accounts += 1
                rows.extend(t.get("meters") or [])
        return rows, accounts

    def _my_meters(self, binding: dict[str, Any]) -> str:
        rows, accounts = self._user_meters(binding)
        name = str(binding.get("username") or "—")
        if not rows:
            return f"【我的电表 · {name}】\n你名下还没有电表账户。"
        return self._format_meter_table(f"【我的电表 · {name}】", rows, accounts)

    def _my_meter_detail(self, binding: dict[str, Any], query: str) -> str:
        q = str(query or "").strip()
        if not q:
            return self._my_meters(binding)
        rows, _ = self._user_meters(binding)
        needle = q.lower()
        for m in rows:
            hay = f"{m.get('room') or ''} {m.get('uid') or ''}".lower()
            if needle in hay:
                return "\n".join([
                    f"【电表 {self._meter_room(m)}】",
                    f"房号：{self._meter_room(m)}",
                    f"户号：{m.get('uid') or '—'}",
                    f"剩余：{_num(m.get('shengyu'), 1)} 度",
                    f"累计：{_num(m.get('leiji'), 1)} 度",
                    f"状态：{m.get('zhuangtai') or '—'}",
                    f"抄表时间：{self._meter_stamp(m)}",
                ])
        if q.isdigit():
            return self._meter_query_reply(binding, q, add_hint=True)
        return f"你名下没找到「{query}」。直查单表请发「直接查 户号」，例如「直接查 012348」。"

    @staticmethod
    def _parse_meter_args(arg: str) -> tuple[str, str] | None:
        """解析「房号 户号」，也接受只给户号或顺序反过来。

        两个都是纯数字时按“房号在前、户号在后”；正常房号带「1-2334上」
        这类分隔符，不会和户号混淆。
        """
        parts = [x for x in str(arg or "").strip().split() if x]
        if not parts:
            return None
        if len(parts) == 1:
            return parts[0], ""
        a, b = parts[0], parts[1]
        a_num, b_num = a.isdigit(), b.isdigit()
        if a_num and not b_num:
            return a, b
        if b_num and not a_num:
            return b, a
        return b, a

    def _meter_query_reply(self, binding: dict[str, Any], arg: str,
                           add_hint: bool = False) -> str:
        parsed = self._parse_meter_args(arg)
        if not parsed:
            return "格式：直接查 户号，或 直接查 房号 户号"
        uid, room_arg = parsed
        token = str(binding.get("userToken") or "")
        fn = getattr(self.meter, "query_meter_once", None) if self.meter is not None else None
        if not callable(fn):
            return "电表单表直查暂不可用，请先在 App 电表页查看。"
        res = fn(token, uid)
        if not res.get("ok"):
            msg = str(res.get("message") or res.get("error") or "查询失败")
            return f"【直查电表 {uid}】\n{msg}\n没有加入你的电表清单。"
        room = str(room_arg or res.get("roomDisplay") or res.get("room") or "—")
        reading = res.get("reading") if isinstance(res.get("reading"), dict) else {}
        lines = [
            f"【直查电表 {room}】",
            f"房号：{room}",
            f"户号：{uid}",
            f"剩余：{_num(res.get('shengyu', reading.get('shengyu')), 1)} 度",
            f"累计：{_num(reading.get('leiji'), 1)} 度",
            f"状态：{reading.get('zhuangtai') or '—'}",
            f"抄表时间：{reading.get('shijian') or reading.get('time') or '刚刚'}",
        ]
        if res.get("low"):
            lines.append("低电量：是")
        if add_hint:
            lines.append("这块表还没加入你的电表清单。")
            lines.append(f"保存：发「新增电表 {room} {uid}」")
        return "\n".join(lines)

    def _add_meter_reply(self, binding: dict[str, Any], arg: str,
                         target_name: str = "") -> str:
        parsed = self._parse_meter_args(arg)
        if not parsed:
            return ("格式：新增电表 房号 户号\n"
                    "例如：新增电表 1-2334上 012348\n"
                    "也可以只发户号：新增电表 012348")
        uid, room = parsed
        token = str(binding.get("userToken") or "")
        fn = getattr(self.meter, "add_meter", None) if self.meter is not None else None
        if not callable(fn):
            return "新增电表暂不可用，请先在 App 电表页添加。"
        res = fn(token, uid, room)
        name = target_name or str(binding.get("username") or "你")
        if not res.get("ok"):
            msg = str(res.get("message") or res.get("error") or "新增失败")
            return f"【未新增电表】\n户号：{uid}\n{msg}\n请确认户号正确，且这块表已绑定你的微信查询链接。"
        if res.get("duplicate"):
            return (f"【已在你的电表里】\n"
                    f"房号：{res.get('roomDisplay') or res.get('room') or room or '—'}\n"
                    f"户号：{uid}\n不用重复新增。")
        reading = res.get("reading") if isinstance(res.get("reading"), dict) else {}
        room_show = str(res.get("roomDisplay") or res.get("room") or room or "—")
        lines = [
            f"【已新增电表 · {name}】",
            f"房号：{room_show}",
            f"户号：{uid}",
            f"当前剩余：{_num(res.get('shengyu', reading.get('shengyu')), 1)} 度",
            f"累计：{_num(reading.get('leiji'), 1)} 度",
            f"状态：{reading.get('zhuangtai') or '—'}",
            f"抄表时间：{reading.get('shijian') or reading.get('time') or '刚刚'}",
            ("低电量：是" if res.get("low") else "低电量：否"),
            "已加入你的电表清单；云端值守开启后按周期自动刷新。",
        ]
        return "\n".join(lines)

    def _my_overview(self, binding: dict[str, Any]) -> str:
        token = str(binding.get("userToken") or "")
        rows, accounts = self._user_meters(binding)
        low = sum(1 for m in rows if m.get("low"))
        todo = len(self._reminder_rows("todo", only_token=token))
        biz = len(self._reminder_rows("business", only_token=token))
        st = self._house_stats()
        name = str(binding.get("username") or "—")
        return "\n".join([
            f"【我的数据 · {name}】",
            f"电表：{accounts} 个账户｜{len(rows)} 台｜低电量 {low}",
            f"待办提醒：{todo} 条｜经营提醒：{biz} 条",
            f"房源库：{st.get('total', 0)} 套｜待租 {st.get('available', 0)}｜已租 {st.get('rented', 0)}",
            "发「我的电表」「我的待办」「我的经营」「房源」查看明细。",
        ])

    def _my_binding(self, binding: dict[str, Any]) -> str:
        name = str(binding.get("username") or "—")
        role = "管理员" if self._is_admin(binding) else "普通用户"
        wx = str(binding.get("wxName") or binding.get("wxidMasked") or "已绑定")
        return "\n".join([
            f"【我的绑定】",
            f"账号：{name}｜角色：{role}",
            f"微信：{wx}",
            "发「解绑」可解除这个微信与账号的绑定。",
        ])

    def _user_command(self, cid: str, arg: str, binding: dict[str, Any]) -> str | None:
        if cid == "user.overview":
            return self._my_overview(binding)
        if cid == "user.meters":
            return self._my_meters(binding)
        if cid == "user.meter_detail":
            return self._my_meter_detail(binding, arg)
        if cid == "user.add_meter":
            return self._add_meter_reply(binding, arg)
        if cid == "user.meter_once":
            return self._meter_query_reply(binding, arg, add_hint=False)
        if cid == "user.todo":
            return self._todos(only_token=str(binding.get("userToken") or ""))
        if cid == "user.business":
            return self._business(only_token=str(binding.get("userToken") or ""))
        if cid == "user.binding":
            return self._my_binding(binding)
        if cid == "user.houses":
            return self._houses(arg)
        if cid == "user.house_detail":
            return self._house_detail(arg)
        return None

    def _users(self) -> str:
        doc = self.hub.store.doc()
        users = doc.get("users") or {}
        bindings = self.hub.robot_info().get("bindings") or []
        by_token = {str(b.get("userToken") or ""): b for b in bindings}
        lines = ["【用户】"]
        for token, u in users.items():
            if not isinstance(u, dict):
                continue
            name = str(u.get("username") or u.get("name") or "未命名")
            role = "管理员" if str(u.get("role") or "") == "admin" else "普通"
            b = by_token.get(str(token)) or {}
            bound = f"微信 {b.get('wxName') or b.get('wxidMasked')}" if b else "未绑微信"
            lines.append(f"{name}｜{role}｜设备 {len(u.get('devices') or [])} 台｜{bound}")
        return "\n".join(lines)

    def _push(self) -> str:
        info = self.hub.robot_info()
        q = info.get("queue") or {}
        lines = [
            "【推送通道】",
            f"机器人：{'在线' if info.get('online') else '离线'}｜队列待拉 {q.get('pending', 0)}｜已拉 {q.get('pulled', 0)}",
            f"房源群：{'已设置' if info.get('houseConfigured') else '未设置'}",
            f"已绑定微信：{info.get('boundUsers', 0)} 人",
        ]
        try:
            # 任一管理员账号都能看四通道总开关；这里取当前机器人绑定用户。
            status = self.hub.channels_status(str((info.get("bindings") or [{}])[0].get("userToken") or ""))
            for ch in status.get("channels") or []:
                lines.append(f"{ch.get('name') or ch.get('key')}：{'开' if ch.get('enabled') else '关'}")
        except Exception:
            pass
        return "\n".join(lines)

    def _todos(self, only_token: str = "") -> str:
        now = time.time()
        rows = self._reminder_rows("todo", only_token=only_token)
        if not rows:
            return "【待办】当前没有待办提醒。"
        lines = [f"【待办】共 {len(rows)} 条"]
        for due, item, name in rows[:20]:
            title = str(item.get("title") or "待办提醒")
            body = str(item.get("body") or "")
            lines.append(f"{self._due_label(due, now)}｜{name}｜{title}｜{body[:60]}")
        return "\n".join(lines)

    def _business(self, only_token: str = "") -> str:
        now = time.time()
        rows = self._reminder_rows("business", only_token=only_token)
        if not rows:
            return "【经营提醒】当前没有收租、租期或包租提醒。"
        overdue = sum(1 for due, _, _ in rows if due < now)
        shown = rows[:10]
        lines = [f"【经营提醒】共 {len(rows)} 条｜已到点 {overdue} 条"]
        for due, item, name in shown:
            title = str(item.get("title") or "经营提醒")
            body = str(item.get("body") or "")
            lines.append(f"{self._due_label(due, now)}｜{name}｜{title}｜{body[:60]}")
        if len(rows) > len(shown):
            lines.append(f"其余 {len(rows) - len(shown)} 条请到后台经营台账查看。")
        return "\n".join(lines)

    def _logs(self) -> str:
        home = getattr(getattr(self.hub, "store", None), "home", None)
        rows: list[str] = []
        try:
            audit = home / "admin_audit.json" if home else None
            if audit and audit.exists():
                import json
                data = json.loads(audit.read_text(encoding="utf-8"))
                items = data if isinstance(data, list) else data.get("items") or []
                for it in items[-15:]:
                    if isinstance(it, dict):
                        rows.append(f"{it.get('time') or it.get('at') or ''}｜{it.get('action') or it.get('event') or ''}｜{it.get('user') or it.get('operator') or ''}")
        except Exception:
            pass
        if not rows:
            return "【日志】没有可读的后台操作日志。"
        return "【日志】最近操作：\n" + "\n".join(rows)

    def _online_check(self) -> str:
        queue = getattr(self.hub, "robot_queue", None)
        diary = getattr(queue, "pull_diary", None)
        rows: list[dict[str, Any]] = []
        if diary is not None and hasattr(diary, "recent"):
            try:
                rows = diary.recent(10) or []
            except Exception:
                rows = []
        lines = ["【查在线】最近10次握手时间（升序）"]
        times = [str(row.get("ts") or "").strip() for row in rows if isinstance(row, dict)]
        times = [item for item in times if item]
        if times:
            lines.extend(times)
        else:
            lines.append("暂无握手记录。")
        lines.append("查询时间：" + time.strftime("%Y-%m-%d %H:%M:%S"))
        return "\n".join(lines)

    def _test_push(self, binding: dict[str, Any]) -> str:
        token = str(binding.get("userToken") or "")
        res = self.hub.test_robot(title="管理员测试推送",
                                  body="这条是你在微信里发的「测试推送」。",
                                  user_token=token)
        if res.get("ok"):
            return f"已入队，稍后发到当前微信（队列 #{res.get('id')}）。"
        return "测试推送失败：" + str(res.get("message") or res.get("error") or "未知原因")

    @staticmethod
    def _extract_ip(text: str) -> str:
        candidates = re.findall(
            r"(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){2,})",
            str(text or ""),
        )
        for candidate in candidates:
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                continue
        return ""

    def _write_ip_ban_audit(self, actor: str, ip: str, *, unban: bool,
                            result: dict[str, Any]) -> None:
        writer = self.audit_writer
        if not callable(writer):
            return
        record = result.get("record") if isinstance(result.get("record"), dict) else {}
        ok = bool(result.get("ok"))
        action = "unban" if unban else "ban"
        target = "IP 封禁"
        fallback = f"{'解封' if unban else '封禁'} IP {ip}"
        detail = str(result.get("message") or fallback)
        context = {
            "ip": ip,
            "source": "wechat_robot",
            "event": "ip_unbanned" if unban else "ip_banned",
            "eventLabel": "微信机器人解封 IP" if unban else "微信机器人封禁 IP",
            "responseOk": ok,
            "responseStatus": 200 if ok else 400,
            "responseError": "" if ok else str(result.get("error") or result.get("message") or ""),
            "reason": record.get("revokeReason") or record.get("reason") or ("微信机器人指令解封" if unban else "微信机器人指令封禁"),
            "banId": record.get("id") or "",
            "location": record.get("location") or "",
            "banStatus": record.get("firewallMessage") or "",
            "durationLabel": record.get("durationLabel") or "",
        }
        try:
            writer(actor, action, target, detail, context)
        except Exception:
            # 审计失败不能影响机器人指令回复。
            pass

    def _ip_ban_reply(self, binding: dict[str, Any], arg: str, *, unban: bool = False) -> str:
        if self.ipban is None:
            return "IP 封禁服务尚未启用，请先更新服务端并重启 meter-watch。"
        ip = self._extract_ip(arg)
        if not ip:
            if unban:
                return ("请发送「解封 IP」，例如：解封 43.153.27.239。\n"
                        "封禁列表可查看当前名单。")
            return ("请发送「封 IP」，例如：封 43.153.27.239。\n"
                    "兼容写法：封IP 43.153.27.239；封禁列表查看当前名单。")
        actor = str(binding.get("userName") or binding.get("userToken") or "微信管理员")
        if unban:
            result = self.ipban.unban(ip, actor=actor, source="wechat_robot",
                                      reason="微信机器人指令解封")
            self._write_ip_ban_audit(actor, ip, unban=True, result=result)
            formatter = getattr(self.ipban, "format_unban_result", None)
            return formatter(result) if callable(formatter) else str(result.get("message") or result)
        result = self.ipban.ban(
            ip,
            actor=actor,
            source="wechat_robot",
            reason="微信机器人指令封禁",
        )
        self._write_ip_ban_audit(actor, ip, unban=False, result=result)
        formatter = getattr(self.ipban, "format_ban_result", None)
        return formatter(result) if callable(formatter) else str(result.get("message") or result)

    def _ip_ban_list_reply(self) -> str:
        if self.ipban is None:
            return "IP 封禁服务尚未启用，请先更新服务端并重启 meter-watch。"
        formatter = getattr(self.ipban, "format_list", None)
        if callable(formatter):
            return formatter()
        return "IP 封禁服务暂不支持列表查询。"

    # ---- 入口 ----
    def handle(self, wxid: str, wx_name: str, text: str) -> dict[str, Any]:
        raw = str(text or "").strip()
        cmd = raw.lstrip("/").strip()
        if not cmd:
            return {"ok": True, "reply": "", "admin": False, "ignored": True}

        binding = self._binding(str(wxid or ""))
        if not binding:
            if self._is_meter_access_command(cmd):
                return {"ok": True, "reply": ROBOT_ACCESS_DENIED_REPLY,
                        "admin": False, "ignored": False, "accessRequired": True}
            return {"ok": True, "reply": "", "admin": False, "ignored": True}
        admin = self._is_admin(binding)
        scope = "private_admin" if admin else "private_user"

        if cmd.isdigit():
            cid = self.book.number_id(scope, cmd)
            arg = ""
        else:
            hit = self.book.resolve(scope, cmd)
            cid, arg = (hit if hit else (None, ""))

        if cid in ("admin.menu", "user.menu"):
            return {"ok": True, "admin": admin, "command": cid,
                    "reply": self._help(admin)}

        if not admin:
            reply = self._user_command(cid or "", arg, binding) if cid else None
            if reply is not None:
                return {"ok": True, "admin": False, "command": cid, "reply": reply}
            # 普通用户只对明显的指令词回菜单；日常聊天静默。
            if self._commandish(cmd):
                return {"ok": True, "admin": False,
                        "reply": "不认识的指令。\n\n" + self._help(False)}
            return {"ok": True, "admin": False, "reply": "", "ignored": True}

        if cid == "admin.overview":
            reply = self._overview()
        elif cid == "admin.houses":
            reply = self._houses(arg)
        elif cid == "admin.house_detail":
            reply = self._house_detail(arg)
        elif cid == "admin.meters":
            reply = self._meters(arg)
        elif cid == "admin.meter_detail":
            reply = self._meter_detail(arg, binding=binding)
        elif cid == "admin.my_meters":
            reply = self._my_meters(binding)
        elif cid == "admin.add_meter":
            reply = self._add_meter_reply(binding, arg)
        elif cid == "admin.meter_once":
            reply = self._meter_query_reply(binding, arg, add_hint=False)
        elif cid == "admin.users":
            reply = self._users()
        elif cid == "admin.push":
            reply = self._push()
        elif cid == "admin.online_check":
            reply = self._online_check()
        elif cid == "admin.todo":
            reply = self._todos()
        elif cid == "admin.business":
            reply = self._business()
        elif cid == "admin.mahjong":
            answer = getattr(self.mahjong, "answer", None)
            reply = answer("麻将", admin=True).get("reply") if callable(answer) else "麻将查询暂不可用。"
        elif cid == "admin.logs":
            reply = self._logs()
        elif cid == "admin.test_push":
            reply = self._test_push(binding)
        elif cid == "admin.ip_ban":
            reply = self._ip_ban_reply(binding, arg, unban=False)
        elif cid == "admin.ip_unban":
            reply = self._ip_ban_reply(binding, arg, unban=True)
        elif cid == "admin.ip_ban_list":
            reply = self._ip_ban_list_reply()
        else:
            if not self._commandish(cmd):
                return {"ok": True, "admin": True, "reply": "", "ignored": True}
            reply = "不认识的指令。\n\n" + self._help(True)
        return {"ok": True, "admin": True, "command": cid, "reply": reply}
