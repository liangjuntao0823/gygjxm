#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""麻将战绩查询（mahjong_query）

只读 matches.jsonl，给微信群 @机器人 查询用；不写麻将目录、不启动麻将进程。
群聊入口由插件转发文本，服务端只负责按房号/今日汇总生成回复。
"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from robot_commands import RobotCommandBook
except ImportError:  # 本地按 meter-watch 目录跑测试时，从仓库 server/ 根导入
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from robot_commands import RobotCommandBook

_CURRENT_DIR = Path(__file__).resolve().parent
if str(_CURRENT_DIR) not in sys.path:
    sys.path.insert(0, str(_CURRENT_DIR))

try:
    from mahjong_fortunes import draw_fortune, format_fortune
except ImportError:  # 兼容从 server/ 根目录按包路径启动
    from meter_watch.mahjong_fortunes import draw_fortune, format_fortune

try:
    from mahjong_riddles import (
        judge as judge_riddle,
        random_praise,
        draw_riddle,
        compact_text,
        normalize_answer,
    )
except ImportError:  # 兼容从 server/ 根目录按包路径启动
    from meter_watch.mahjong_riddles import (
        judge as judge_riddle,
        random_praise,
        draw_riddle,
        compact_text,
        normalize_answer,
    )


DIRECT_OPEN_ROOM_ID = "group.direct_open_room"
DIRECT_OPEN_ROOM_TTL_MS = 10 * 60 * 1000
DIRECT_OPEN_BOT_NAME = "开房助手"
DEFAULT_MAHJONG_API_BASE = "http://127.0.0.1:8878"
DEFAULT_MAHJONG_PUBLIC_BASE = "https://114.132.200.210:8878"
DEFAULT_MAHJONG_ADMIN_PASSWORD_FILE = "/opt/jianli-majiang/admin.password"
_MAHJONG_TZ = timezone(timedelta(hours=8))

# 抢答谜语玩法参数
RIDDLE_TTL_SEC = 180          # 一道谜语 3 分钟未答出自动揭晓
RIDDLE_WRONG_HINT = 3         # 全群累计答错 3 次自动给提示
RIDDLE_WRONG_COOLDOWN_SEC = 15  # 同一人答错后 15 秒内静默，防刷屏


class MahjongRoomError(RuntimeError):
    def __init__(self, message: str, status: int = 0, data: Any = None) -> None:
        super().__init__(message)
        self.status = int(status or 0)
        self.data = data if isinstance(data, dict) else {}


class MahjongRoomClient:
    """麻将服务端 HTTP 客户端；只封装建房、退出和只读管理员查房。"""

    def __init__(
        self,
        api_base: str | None = None,
        public_base: str | None = None,
        admin_password: str | None = None,
        admin_password_file: str | Path | None = None,
        timeout: float = 4.0,
        opener: Any = None,
    ) -> None:
        self.api_base = str(api_base or os.environ.get("MAHJONG_API_BASE")
                            or DEFAULT_MAHJONG_API_BASE).rstrip("/")
        self.public_base = str(public_base or os.environ.get("MAHJONG_PUBLIC_BASE")
                               or DEFAULT_MAHJONG_PUBLIC_BASE).rstrip("/")
        self.timeout = float(timeout)
        self._opener = opener or urllib.request.build_opener()
        password = admin_password
        if password is None:
            password = os.environ.get("MAHJONG_ADMIN_PASSWORD")
        if not password:
            path = Path(admin_password_file
                        or os.environ.get("MAHJONG_ADMIN_PASSWORD_FILE")
                        or DEFAULT_MAHJONG_ADMIN_PASSWORD_FILE)
            try:
                if path.is_file():
                    password = path.read_text(encoding="utf-8").strip()
            except OSError:
                password = ""
        self.admin_password = str(password or "").strip()

    @staticmethod
    def current_password() -> str:
        # 麻将服务端按 UTC+8 的当前 HHMM 校验建房密码。
        return datetime.now(_MAHJONG_TZ).strftime("%H%M")

    def _request(self, method: str, path: str, payload: dict[str, Any] | None = None,
                 headers: dict[str, str] | None = None, timeout: float | None = None) -> dict[str, Any]:
        url = self.api_base + path
        body = None
        req_headers = {"Accept": "application/json"}
        if payload is not None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            req_headers["Content-Type"] = "application/json"
        if headers:
            req_headers.update(headers)
        req = urllib.request.Request(url, data=body, headers=req_headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout or self.timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
                status = int(getattr(resp, "status", 200) or 200)
        except urllib.error.HTTPError as exc:
            raw = ""
            try:
                raw = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            try:
                data = json.loads(raw) if raw else {}
            except (json.JSONDecodeError, ValueError):
                data = {}
            message = str(data.get("error") or f"HTTP {exc.code}")
            raise MahjongRoomError(message, exc.code, data) from exc
        except urllib.error.URLError as exc:
            raise MahjongRoomError(f"麻将服务连接失败：{exc.reason}", 0, {}) from exc
        except OSError as exc:
            raise MahjongRoomError(f"麻将服务请求失败：{exc}", 0, {}) from exc

        if not raw:
            return {}
        try:
            data = json.loads(raw)
        except (json.JSONDecodeError, ValueError) as exc:
            raise MahjongRoomError("麻将服务返回了无法解析的内容", 200, {}) from exc
        if not isinstance(data, dict):
            raise MahjongRoomError("麻将服务返回格式不正确", 200, {})
        if data.get("ok") is False:
            raise MahjongRoomError(str(data.get("error") or "麻将服务返回失败"), 200, data)
        return data

    def create_room(self, password: str, name: str = DIRECT_OPEN_BOT_NAME) -> dict[str, Any]:
        # 不传 rule：机器人不锁定房规，邀请文案明确由首位房主进房后设置。
        return self._request("POST", "/api/create", {"name": name, "password": password})

    def leave_room(self, code: str, token: str,
                   headers: dict[str, str] | None = None) -> dict[str, Any]:
        # 麻将服务在读取 POST body 前会先用 X-Room-Code/query 定位房间；
        # 只在 body 里带 code 会被通用前置逻辑判成 401。
        request_headers = {"X-Room-Code": code}
        if headers:
            request_headers.update(headers)
        return self._request(
            "POST", "/api/leave", {"code": code, "token": token},
            headers=request_headers,
        )

    def admin_rooms(self) -> list[dict[str, Any]]:
        if not self.admin_password:
            raise MahjongRoomError("未配置麻将管理员密码", 401, {})
        data = self._request(
            "GET", "/api/admin/rooms",
            headers={"x-admin-password": self.admin_password},
        )
        rooms = data.get("rooms")
        return [r for r in rooms if isinstance(r, dict)] if isinstance(rooms, list) else []

    def admin_room(self, code: str) -> dict[str, Any] | None:
        target = str(code or "").strip()
        for room in self.admin_rooms():
            if str(room.get("code") or "").strip() == target:
                return room
        return None

    def admin_dissolve(self, code: str) -> dict[str, Any]:
        if not self.admin_password:
            raise MahjongRoomError("未配置麻将管理员密码", 401, {})
        return self._request(
            "POST", "/api/admin/dissolve", {"code": code},
            headers={"x-admin-password": self.admin_password},
        )


def _num(value: Any, default: int = 0) -> int:
    try:
        return int(round(float(value)))
    except (TypeError, ValueError):
        return default


def _clip(text: str, limit: int = 1100) -> str:
    text = str(text or "").strip()
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _signed(value: Any) -> str:
    n = _num(value)
    return f"+{n}" if n > 0 else str(n)


def _short(name: Any, limit: int = 12) -> str:
    text = str(name or "").strip().replace("\n", " ")
    return text[:limit] if text else "—"


def _sender_name(value: Any) -> str:
    """群成员展示名；插件可能上报“备注(昵称)”，@ 文案只取一个名字。"""
    text = str(value or "").replace("\u200b", "").strip()
    text = text.lstrip("@").splitlines()[0].strip() if text else ""
    if "(" in text:
        text = text.split("(", 1)[0].strip()
    elif "（" in text:
        text = text.split("（", 1)[0].strip()
    return text[:32]


def _strip_group_sender_prefix(text: str) -> tuple[str, str]:
    """旧版插件可能把群消息原始前缀 `wxid:\\n正文` 一起转发。"""
    match = re.match(
        r"^\s*([A-Za-z0-9][A-Za-z0-9_\-]{5,})(?::|：)[ \t]*\r?\n([\s\S]+)$",
        text,
    )
    if not match:
        return "", text
    return match.group(1), match.group(2).strip()


def _to_sec(value: Any) -> int:
    ts = _num(value)
    if ts >= 10_000_000_000:
        ts //= 1000
    return ts


def _day(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else ""


def _clock(ts: int) -> str:
    return time.strftime("%H:%M", time.localtime(ts)) if ts else "—"


def _match_time(rec: dict[str, Any]) -> int:
    data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
    return _to_sec(data.get("startedAt") or rec.get("t0") or rec.get("updated") or 0)


def _is_complete(rec: dict[str, Any]) -> bool:
    data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
    history = data.get("history") if isinstance(data.get("history"), list) else []
    total = max(1, _num(data.get("roundsTotal") or 8, 8))
    last = history[-1] if history and isinstance(history[-1], dict) else {}
    round_no = _num(last.get("roundIndex") or len(history), len(history))
    return bool(history) and len(history) >= total and round_no >= total


def _names(data: dict[str, Any]) -> list[str]:
    raw = data.get("names") if isinstance(data.get("names"), list) else []
    out = [_short(raw[i] if i < len(raw) else "") for i in range(4)]
    return out


def _scores(data: dict[str, Any], history: list[Any]) -> list[int]:
    last = history[-1] if history and isinstance(history[-1], dict) else {}
    raw = last.get("scores") if isinstance(last.get("scores"), list) else data.get("scores") or []
    return [_num(raw[i] if i < len(raw) else 0) for i in range(4)]


def _stats(data: dict[str, Any]) -> tuple[list[int], list[float]]:
    stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
    wins = stats.get("wins") if isinstance(stats.get("wins"), list) else []
    fans = stats.get("fan") if isinstance(stats.get("fan"), list) else []
    w = [_num(wins[i] if i < len(wins) else 0) for i in range(4)]
    f: list[float] = []
    for i in range(4):
        try:
            f.append(float(fans[i] if i < len(fans) else 0))
        except (TypeError, ValueError):
            f.append(0.0)
    return w, f


def _fan_text(fan: float) -> str:
    return f"{fan:g}" if fan else "—"


def _code(rec: dict[str, Any]) -> str:
    data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
    return str(data.get("code") or rec.get("code") or "").strip()


_RANK_ICONS = ("☺️", "🙂", "🙁", "😭")


def _ordinal_cn(value: int) -> str:
    n = int(value or 0)
    digits = "零一二三四五六七八九"
    if 0 <= n < 10:
        return digits[n]
    if 10 <= n < 20:
        return "十" + (digits[n % 10] if n % 10 else "")
    if 20 <= n < 100:
        return digits[n // 10] + "十" + (digits[n % 10] if n % 10 else "")
    return str(n)


def _top_fan(history: list[Any], names: list[str]) -> tuple[str, str, int] | None:
    """本场番数最高的一局：返回胡家、番型、胡家本局得分。"""
    best: tuple[int, str, str, int] | None = None
    for h in history:
        if not isinstance(h, dict) or h.get("drawnGame"):
            continue
        fan_name = str(h.get("fanName") or "").strip()
        mult = _num(h.get("mult") or 0)
        if not fan_name and mult <= 0:
            continue
        winner = _num(h.get("winner"), -1)
        name = _short(h.get("winnerName") or (names[winner] if 0 <= winner < len(names) else ""))
        delta = h.get("delta") if isinstance(h.get("delta"), list) else []
        if 0 <= winner < len(delta):
            gain = _num(delta[winner])
        elif delta:
            gain = max(_num(x) for x in delta)
        else:
            gain = 0
        key = (mult, 1 if fan_name else 0)
        if best is None or key > best[0]:
            best = (key, name, fan_name or "—", gain)
    return (best[1], best[2], best[3]) if best else None


def match_player_lines(data: dict[str, Any], history: list[Any] | None = None,
                       bracket: bool = False) -> list[str]:
    """整场玩家一人一行；按分数从高到低，1-4 名配不同表情。"""
    hist = history if isinstance(history, list) else (
        data.get("history") if isinstance(data.get("history"), list) else [])
    names = _names(data)
    scores = _scores(data, hist)
    wins, fans = _stats(data)
    ranked = sorted(range(4), key=lambda i: scores[i], reverse=True)
    lines = []
    for pos, i in enumerate(ranked):
        icon = _RANK_ICONS[pos] if pos < len(_RANK_ICONS) else "•"
        fan = _fan_text(fans[i])
        fan_text = "0" if fan == "—" else fan
        score_text = f"{names[i]}  {_signed(scores[i])}分"
        if bracket:
            score_text = f"<{score_text}>"
        lines.append(f"{icon} {score_text} ，【胡 {wins[i]} 局，共 {fan_text} 番】")
    return lines


def match_top_fan_line(data: dict[str, Any], history: list[Any] | None = None,
                       bracket: bool = False) -> str:
    hist = history if isinstance(history, list) else (
        data.get("history") if isinstance(data.get("history"), list) else [])
    top = _top_fan(hist, _names(data))
    if not top:
        return "🀄️当场最高番型：— 👉 —，💰0分"
    name, fan, gain = top
    who = f"玩家<{name}>" if bracket else name
    return f"🀄️当场最高番型：{who} 👉 {fan}，💰{_signed(gain)}分"


def format_match_block(data: dict[str, Any], history: list[Any] | None = None,
                       code: str = "", prefix: str | None = None,
                       index: int | None = None) -> str:
    """场次房号模板：查询今日汇总和群内整场播报共用。"""
    hist = history if isinstance(history, list) else (
        data.get("history") if isinstance(data.get("history"), list) else [])
    names = _names(data)
    scores = _scores(data, hist)
    total = max(1, _num(data.get("roundsTotal") or 8, 8))
    last = hist[-1] if hist and isinstance(hist[-1], dict) else {}
    round_no = _num(last.get("roundIndex") or len(hist), len(hist))
    complete = bool(hist) and len(hist) >= total and round_no >= total
    code_text = str(code or data.get("code") or "—").strip()
    start = _clock(_to_sec(data.get("startedAt") or 0))
    if prefix is None:
        prefix = f"第{_ordinal_cn(index)}场：" if index else "本场："
    lines = [
        prefix,
        f"【房号：{code_text}】【开局时间：{start}】",
        f"【进度：{round_no}/{total}】【状态：{'已结束' if complete else '进行中'}】",
    ]
    lines.extend(match_player_lines(data, hist))
    lines.append(match_top_fan_line(data, hist))
    return "\n".join(lines)


class MahjongQuery:
    def __init__(self, ledger_dir: str | Path, watcher: Any = None,
                 command_home: str | Path | None = None,
                 room_client: MahjongRoomClient | None = None,
                 state_path: str | Path | None = None,
                 sleep: Any = None) -> None:
        self.matches_path = Path(ledger_dir) / "matches.jsonl"
        self.watcher = watcher
        self.book = RobotCommandBook(command_home)
        state_home = Path(command_home) if command_home else Path(ledger_dir)
        self.open_room_state_path = Path(state_path) if state_path else (
            state_home / "mahjong_open_rooms.json")
        # 娱乐玩法状态（每日一签、抢答谜语、当日猜中榜），与开房状态分开存、原子写。
        self.fun_state_path = state_home / "mahjong_fun_state.json"
        self.room_client = room_client or MahjongRoomClient()
        self._sleep = sleep or time.sleep
        self._state_lock = threading.RLock()
        self._group_locks: dict[str, threading.RLock] = {}
        self._group_locks_guard = threading.Lock()

    def _group_lock(self, group_id: str) -> threading.RLock:
        key = str(group_id or "")
        with self._group_locks_guard:
            lock = self._group_locks.get(key)
            if lock is None:
                lock = threading.RLock()
                self._group_locks[key] = lock
            return lock

    def _primary(self, command_id: str) -> str:
        for item in self.book.items("group"):
            if item.get("id") == command_id:
                aliases = item.get("aliases") or []
                return str(aliases[0]) if aliases else str(item.get("title") or "指令")
        return "指令"

    def _records(self) -> list[dict[str, Any]]:
        if not self.matches_path.exists():
            return []
        out: list[dict[str, Any]] = []
        try:
            with self.matches_path.open("r", encoding="utf-8", errors="ignore") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    if not isinstance(obj, dict):
                        continue
                    data = obj.get("data") if isinstance(obj.get("data"), dict) else obj
                    if not isinstance(data, dict):
                        continue
                    history = data.get("history") if isinstance(data.get("history"), list) else []
                    if not history:
                        continue
                    out.append(obj)
        except Exception:
            return out
        out.sort(key=_match_time)
        return out

    def _latest(self, code: str = "") -> dict[str, Any] | None:
        records = self._records()
        if code:
            records = [r for r in records if _code(r) == code]
        return records[-1] if records else None

    @staticmethod
    def _summary(rec: dict[str, Any], title_prefix: str = "战绩") -> str:
        data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
        history = data.get("history") if isinstance(data.get("history"), list) else []
        names = _names(data)
        scores = _scores(data, history)
        wins, fans = _stats(data)
        total = max(1, _num(data.get("roundsTotal") or 8, 8))
        last = history[-1] if history and isinstance(history[-1], dict) else {}
        round_no = _num(last.get("roundIndex") or len(history), len(history))
        code = _code(rec) or "—"
        complete = _is_complete(rec)
        lines = [f"【{title_prefix} · 房号 {code}】",
                 f"第 {round_no}/{total} 局｜{'已结束' if complete else '进行中'}｜{_clock(_match_time(rec))} 开始"]
        rows = []
        for i in range(4):
            rows.append((scores[i], f"{i + 1}. {names[i]} {_signed(scores[i])}（胡{wins[i]}局 · {_fan_text(fans[i])}番）"))
        rows.sort(key=lambda x: x[0], reverse=True)
        lines.extend(text for _, text in rows)
        started, ended = _to_sec(data.get("startedAt") or 0), _to_sec(data.get("endedAt") or data.get("updated") or 0)
        if started and ended and ended > started:
            lines.append(f"用时约 {max(1, int(round((ended - started) / 60)))} 分钟")
        else:
            lines.append(f"共 {round_no} 局已记录")
        return "\n".join(lines)

    def _day_records(self, day_offset: int = 0) -> list[dict[str, Any]]:
        """指定自然日场次；同一场多次追加快照时，按房号+开局时间只留最新一份。"""
        target_ts = time.time() - max(0, int(day_offset)) * 86400
        target_day = time.strftime("%Y-%m-%d", time.localtime(target_ts))
        latest: dict[tuple[str, int], tuple[int, dict[str, Any]]] = {}
        for rec in self._records():
            if _day(_match_time(rec)) != target_day:
                continue
            data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
            start = _to_sec(data.get("startedAt") or rec.get("t0") or 0)
            key = (_code(rec), start)
            updated = _to_sec(rec.get("updated") or data.get("endedAt") or 0)
            prev = latest.get(key)
            if prev is None or updated >= prev[0]:
                latest[key] = (updated, rec)
        return sorted((v[1] for v in latest.values()), key=_match_time)

    def _today_records(self) -> list[dict[str, Any]]:
        return self._day_records(0)

    def _today_summary(self) -> str:
        records = self._today_records()
        today = time.strftime("%m-%d")
        if not records:
            return f"【今日战绩 · {today}】\n今天还没有整场对局记录。"
        totals = [0, 0, 0, 0]
        wins = [0, 0, 0, 0]
        names = ["—", "—", "—", "—"]
        rounds = 0
        complete = 0
        for rec in records:
            data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
            hist = data.get("history") if isinstance(data.get("history"), list) else []
            ns = _names(data)
            for i in range(4):
                if names[i] == "—" and ns[i] != "—":
                    names[i] = ns[i]
            sc = _scores(data, hist)
            w, _ = _stats(data)
            rounds += len(hist)
            complete += 1 if _is_complete(rec) else 0
            for i in range(4):
                totals[i] += sc[i]
                wins[i] += w[i]
        rows = sorted([(totals[i], i) for i in range(4)], reverse=True)
        lines = [f"【今日战绩 · {today}】", f"整场 {complete} 场｜记录 {rounds} 局｜活跃 {sum(1 for n in names if n != '—')} 人"]
        for idx, (score, i) in enumerate(rows, 1):
            lines.append(f"{idx}. {names[i]} {_signed(score)}（胡{wins[i]}局）")
        return "\n".join(lines)

    def _today_rank(self) -> str:
        records = self._today_records()
        today = time.strftime("%m-%d")
        if not records:
            return f"【今日排行榜 · {today}】\n今天还没有战绩。"
        totals = [0, 0, 0, 0]
        wins = [0, 0, 0, 0]
        names = ["—", "—", "—", "—"]
        top_fan = (-1.0, "", "")
        for rec in records:
            data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
            hist = data.get("history") if isinstance(data.get("history"), list) else []
            ns = _names(data)
            for i in range(4):
                if names[i] == "—" and ns[i] != "—":
                    names[i] = ns[i]
            sc = _scores(data, hist)
            w, _ = _stats(data)
            for i in range(4):
                totals[i] += sc[i]
                wins[i] += w[i]
            for h in hist:
                if not isinstance(h, dict):
                    continue
                fan_name = str(h.get("fanName") or "").strip()
                mult = _num(h.get("mult") or 0)
                if fan_name and mult >= top_fan[0]:
                    top_fan = (float(mult), fan_name, str(h.get("winnerName") or ""))
        best = max(range(4), key=lambda i: totals[i])
        most = max(range(4), key=lambda i: wins[i])
        lines = [f"【今日排行榜 · {today}】", f"最高分：{names[best]} {_signed(totals[best])}", f"胡最多：{names[most]} {wins[most]} 局"]
        if top_fan[0] >= 0:
            who = top_fan[2] or "—"
            lines.append(f"最高番：{top_fan[1]} {_fan_text(top_fan[0])} 番（{who}）")
        return "\n".join(lines)

    def _rounds(self, code: str, only_round: int = 0) -> str:
        if not code:
            return "查局要带房号，例如：@机器人 查局 819036"
        rec = self._latest(code)
        if not rec:
            return f"没找到房号 {code} 的记录。"
        data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
        history = data.get("history") if isinstance(data.get("history"), list) else []
        names = _names(data)
        total = max(1, _num(data.get("roundsTotal") or 8, 8))
        if only_round:
            rows = [h for h in history if _num(h.get("roundIndex")) == only_round]
            if not rows:
                return f"房号 {code} 没有第 {only_round} 局的记录（当前记录到第 {len(history)} 局）。"
        else:
            rows = history
        lines = [f"【逐局战况 · 房号 {code}】",
                 f"本场 {len(history)}/{total} 局｜{'已结束' if _is_complete(rec) else '进行中'}"]
        if not only_round:
            seat = "｜".join(f"{i + 1}{names[i]}" for i in range(4))
            lines.append("座位：" + seat)
        prev = None
        for h in rows:
            if not isinstance(h, dict):
                continue
            ri = _num(h.get("roundIndex") or (history.index(h) + 1), 0)
            if h.get("drawnGame"):
                lead = "流局"
            else:
                winner = _short(h.get("winnerName"), 6)
                fan = str(h.get("fanName") or "").strip()
                mult = _num(h.get("mult") or 0)
                lead = (winner or "—") + "胡"
                if fan:
                    lead += " " + fan + (f"{mult}番" if mult else "")
            delta = h.get("delta") if isinstance(h.get("delta"), list) else None
            if delta is None:
                scores = h.get("scores") if isinstance(h.get("scores"), list) else []
                base = prev if isinstance(prev, list) else [0, 0, 0, 0]
                delta = [_num(scores[i] if i < len(scores) else 0) - _num(base[i] if i < len(base) else 0)
                         for i in range(4)]
                prev = [_num(scores[i] if i < len(scores) else 0) for i in range(4)]
            vals = "/".join(_signed(delta[i] if i < len(delta) else 0) for i in range(4))
            lines.append(f"第{ri}局 {lead}｜{vals}")
        if not only_round and len(rows) > 16:
            shown = 16
            lines = lines[:2] + lines[3:]  # drop seat header when truncated
            tail = lines[-shown:]
            lines = lines[:2] + [f"仅显示最后 {shown} 局（共 {len(rows)} 局）："] + tail
        return "\n".join(lines)

    def _room(self, code: str) -> str:
        if not code:
            return "查房要带房号，例如：@机器人 查房 819036"
        rec = self._latest(code)
        if not rec:
            return f"没找到房号 {code} 的记录。"
        return self._summary(rec, f"查房 {code}")

    def _admin_overview(self, include_watcher: bool = True,
                        ranking_only: bool = False, day_offset: int = 0) -> str:
        day_offset = max(0, int(day_offset))
        records = self._records()
        if day_offset == 0 and not records:
            return "【麻将助手】\n还没有战绩记录。"
        day_records = self._day_records(day_offset)
        label_ts = time.time() - day_offset * 86400
        label = time.strftime("%m-%d", time.localtime(label_ts))
        day_word = "昨日" if day_offset == 1 else "今日"
        time_word = "昨天" if day_offset == 1 else "今天"
        if not day_records:
            title = f"【{day_word}战绩 · {label}】" if ranking_only else f"【{day_word}麻将 · {label}】"
            return f"{title}\n{time_word}还没有对局记录。"

        players: dict[str, dict[str, Any]] = {}
        blocks: list[str] = []
        rounds = 0
        for idx, rec in enumerate(day_records, 1):
            data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
            hist = data.get("history") if isinstance(data.get("history"), list) else []
            rounds += len(hist)
            if not ranking_only:
                blocks.append(format_match_block(data, hist, code=_code(rec), index=idx))

            names = _names(data)
            scores = _scores(data, hist)
            wins, fans = _stats(data)
            for i in range(4):
                name = names[i]
                if name == "—":
                    continue
                p = players.setdefault(name, {"score": 0, "wins": 0, "games": 0, "fan": 0.0})
                p["score"] += scores[i]
                p["wins"] += wins[i]
                p["games"] += 1
                p["fan"] += float(fans[i] or 0)

        title = f"【{day_word}战绩 · {label}】" if ranking_only else f"【{day_word}麻将 · {label}】"
        lines = [
            title,
            f"场次 {len(day_records)} 场，共 {rounds} 小局，参与玩家 {len(players)} 人",
            "",
        ]
        if not ranking_only:
            lines.extend(["\n\n".join(blocks), ""])
        lines.append("【玩家收支汇总（按分数从高到低）】")
        ranked_players = sorted(players.items(),
                                key=lambda kv: (kv[1]["score"], kv[1]["wins"]), reverse=True)
        for pos, (name, p) in enumerate(ranked_players, 1):
            fan = _fan_text(p["fan"])
            fan = "0" if fan == "—" else fan
            lines.append(f"✅{pos}.{name} {_signed(p['score'])}，参与 {p['games']} 场，"
                         f"胡 {p['wins']} 局，共 {fan} 番")
        if ranked_players:
            champion = ranked_players[0]
            loser = ranked_players[-1]
            lines.append("")
            lines.append(f"总结：🤠赌神→ {champion[0]} {_signed(champion[1]['score'])}  "
                         f"：🤦书记→ {loser[0]} {_signed(loser[1]['score'])}")
        if include_watcher and not ranking_only and self.watcher is not None:
            lines.append(f"【观察器】{'开启' if getattr(self.watcher, 'config', {}).get('enabled') else '关闭'}")
        return "\n".join(lines)

    def _configured_group_id(self) -> str:
        if self.watcher is None:
            return ""
        config = getattr(self.watcher, "config", None)
        if isinstance(config, dict):
            return str(config.get("groupId") or "").strip()
        return ""

    def _group_allowed(self, group_id: str) -> bool:
        configured_group = self._configured_group_id()
        current_group = str(group_id or "").strip()
        return not configured_group or not current_group or configured_group == current_group

    def _load_open_room_state(self) -> dict[str, dict[str, Any]]:
        with self._state_lock:
            try:
                obj = json.loads(self.open_room_state_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return {}
            except (OSError, json.JSONDecodeError, ValueError):
                return {}
            rooms = obj.get("rooms") if isinstance(obj, dict) else None
            if not isinstance(rooms, dict):
                return {}
            return {str(k): v for k, v in rooms.items() if isinstance(v, dict)}

    def _save_open_room_state(self, rooms: dict[str, dict[str, Any]]) -> None:
        with self._state_lock:
            self.open_room_state_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self.open_room_state_path.name}.", suffix=".tmp",
                dir=str(self.open_room_state_path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump({"version": 1, "rooms": rooms}, fh,
                              ensure_ascii=False, indent=2)
                os.replace(tmp_name, self.open_room_state_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    @staticmethod
    def _prune_open_room_state(rooms: dict[str, dict[str, Any]], now_ms: int) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for group_id, record in rooms.items():
            code = str(record.get("code") or "").strip()
            created_at = _num(record.get("createdAt"), 0)
            if re.fullmatch(r"\d{6}", code) and created_at > 0 and 0 <= now_ms - created_at <= DIRECT_OPEN_ROOM_TTL_MS:
                out[group_id] = record
        return out

    # ------------------------------------------------------------------
    # 娱乐玩法：每日一签 / 搞笑称号 / 抢答谜语（状态独立存 mahjong_fun_state.json）
    # ------------------------------------------------------------------
    @staticmethod
    def _default_fun_state() -> dict[str, Any]:
        return {"version": 1, "fortunes": {}, "riddles": {}, "riddleScores": {}}

    def _load_fun_state(self) -> dict[str, Any]:
        with self._state_lock:
            try:
                obj = json.loads(self.fun_state_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                return self._default_fun_state()
            except (OSError, json.JSONDecodeError, ValueError):
                return self._default_fun_state()
            if not isinstance(obj, dict):
                return self._default_fun_state()
            out = self._default_fun_state()
            for key in ("fortunes", "riddles", "riddleScores"):
                if isinstance(obj.get(key), dict):
                    out[key] = obj[key]
            return out

    def _save_fun_state(self, state: dict[str, Any]) -> None:
        with self._state_lock:
            self.fun_state_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                prefix=f".{self.fun_state_path.name}.", suffix=".tmp",
                dir=str(self.fun_state_path.parent),
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as fh:
                    json.dump(state, fh, ensure_ascii=False, indent=2)
                os.replace(tmp_name, self.fun_state_path)
            except Exception:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

    @staticmethod
    def _fun_scope(group_id: str) -> str:
        g = str(group_id or "").strip()
        return g if g.endswith("@chatroom") else "_private_"

    @staticmethod
    def _fun_sender(sender_id: str, sender_name: str) -> str:
        return (str(sender_id or "").strip()
                or str(sender_name or "").strip() or "anon")

    @staticmethod
    def _fun_today() -> str:
        # 与 _day_records 的“今日”口径保持一致：服务器本地自然日，避免两套日期。
        return time.strftime("%Y-%m-%d", time.localtime())

    # ---------------- 每日一签（每人每天一支，重复抽签复用原签） ----------------
    FORTUNE_REUSED_HINT = "今天的签已经抽过啦，每天一支、明天自动刷新～"

    # 群聊上报可能只有 wxid、没有昵称（插件取不到非好友群成员昵称）；用中性称呼兜底，
    # 拼出 @ 前缀以满足插件 0.5.17+ 的真实 @ 发送条件，at 列表仍指向本人 wxid。
    FALLBACK_MENTION_NAME = "牌友"

    def _fortune_daily(self, group_id: str, sender_id: str, sender_name: str) -> dict[str, Any]:
        scope = self._fun_scope(group_id)
        skey = self._fun_sender(sender_id, sender_name)
        fkey = f"{scope}|{skey}"
        today = self._fun_today()
        with self._state_lock:
            state = self._load_fun_state()
            fortunes = state.setdefault("fortunes", {})
            rec = fortunes.get(fkey)
            reused = False
            idx = 0
            if isinstance(rec, dict) and str(rec.get("date") or "") == today:
                idx = _num(rec.get("index"), 0)
                if idx >= 1:
                    reused = True
            if not reused:
                drawn = draw_fortune()
                idx = int(drawn.get("index") or 0)
                fortunes[fkey] = {"date": today, "index": idx}
                # 顺手清掉非今天的旧记录，避免状态文件无限增长。
                for old_key in [k for k, v in fortunes.items()
                                if not (isinstance(v, dict)
                                        and str(v.get("date") or "") == today)]:
                    fortunes.pop(old_key, None)
                self._save_fun_state(state)
        fortune = format_fortune(idx)
        reply = str(fortune.get("reply") or "")
        if reused:
            reply = f"{self.FORTUNE_REUSED_HINT}\n{reply}"
        return {
            "ok": True,
            "reply": reply,
            "command": "group.fortune",
            "fortuneIndex": fortune.get("index"),
            "fortuneReused": reused,
            "mentionWxid": sender_id,
            "mentionName": sender_name,
        }

    # ---------------- 战绩搞笑称号（只用已核实字段：总分/胡牌局数/番型/场数） ----------------
    def _day_player_stats(self, day_offset: int = 0) -> dict[str, Any]:
        records = self._day_records(day_offset)
        players: dict[str, dict[str, Any]] = {}
        top_fan = {"mult": -1.0, "fanName": "", "winnerName": ""}
        for rec in records:
            data = rec.get("data") if isinstance(rec.get("data"), dict) else rec
            hist = data.get("history") if isinstance(data.get("history"), list) else []
            names = _names(data)
            scores = _scores(data, hist)
            wins, fans = _stats(data)
            for i in range(4):
                name = names[i]
                if name == "—":
                    continue
                player = players.setdefault(
                    name, {"score": 0, "wins": 0, "games": 0, "fan": 0.0})
                player["score"] += scores[i]
                player["wins"] += wins[i]
                player["games"] += 1
                player["fan"] += float(fans[i] or 0)
            for h in hist:
                if not isinstance(h, dict):
                    continue
                fan_name = str(h.get("fanName") or "").strip()
                mult = _num(h.get("mult") or 0)
                if fan_name and float(mult) >= top_fan["mult"]:
                    top_fan = {
                        "mult": float(mult),
                        "fanName": fan_name,
                        "winnerName": str(h.get("winnerName") or "").strip(),
                    }
        return {"records": records, "players": players, "topFan": top_fan}

    def _today_titles(self) -> str:
        stats = self._day_player_stats(0)
        players = stats["players"]
        top = stats["topFan"]
        today = time.strftime("%m-%d")
        if not stats["records"] or not players:
            return f"【今日搞笑称号 · {today}】\n今天还没有战绩，先开一局打打看～"

        by_score = sorted(players.items(),
                           key=lambda kv: (kv[1]["score"], kv[1]["wins"]), reverse=True)
        by_wins = sorted(players.items(), key=lambda kv: kv[1]["wins"], reverse=True)
        by_games = sorted(players.items(), key=lambda kv: kv[1]["games"], reverse=True)
        titles: dict[str, list[str]] = {name: [] for name in players}

        champion, cp = by_score[0]
        if cp["score"] > 0:
            titles[champion].append(f"🏆 今日财神（{_signed(cp['score'])}分）")
        else:
            titles[champion].append(f"🛡️ 保本大师（{_signed(cp['score'])}分，全场最稳）")

        win_name, wp = by_wins[0]
        if wp["wins"] > 0:
            titles[win_name].append(f"🤖 胡牌机器（{wp['wins']}局）")

        if top["fanName"]:
            fan_who = top["winnerName"] if top["winnerName"] in players else champion
            mult_text = f"{_fan_text(top['mult'])}番" if top["mult"] > 0 else ""
            fan_label = top["fanName"] + (f" {mult_text}" if mult_text else "")
            titles[fan_who].append(f"🌟 番王（{fan_label}）")

        game_name, gp = by_games[0]
        if gp["games"] >= 2:
            titles[game_name].append(f"🔥 劳模（参与{gp['games']}场）")

        lines = [f"【今日搞笑称号 · {today}】"]
        for name, _player in by_score:
            if titles.get(name):
                lines.append(f"{name}：" + "、".join(titles[name]))
        lines.append("🀄️ 纯属娱乐，输赢看淡，明天再战～")
        return "\n".join(lines)

    # ---------------- 抢答谜语状态机 ----------------
    def _riddle_create(self, state: dict[str, Any], scope: str,
                       sender_id: str, sender_name: str,
                       exclude_rid: int | None = None) -> str | None:
        item = draw_riddle(exclude_rid=exclude_rid)
        if not item:
            return None
        now_ms = int(time.time() * 1000)
        pending = {
            "rid": item["rid"],
            "q": item["q"],
            "answer": item["answer"],
            "aliases": list(item.get("aliases") or []),
            "hint": item.get("hint") or "",
            "explain": item.get("explain") or "",
            "expiresAt": now_ms + RIDDLE_TTL_SEC * 1000,
            "askedBy": sender_id or "",
            "askedByName": sender_name or "",
            "wrong": 0,
            "hintGiven": False,
            "lastWrong": {},
        }
        state.setdefault("riddles", {})[scope] = pending
        # 出题不提前泄露 hint；提示只能由「谜语提示」指令或连错 3 次自动给出。
        return (
            "🀄️ 猜谜语时间到！\n"
            f"【谜面】{item['q']}\n"
            "直接 @机器人 发答案抢答；卡住发「谜语提示」，放弃发「谜语谜底」，"
            f"换一题发「换一题」。{RIDDLE_TTL_SEC // 60} 分钟内有效。"
        )

    @staticmethod
    def _riddle_reveal_text(pending: dict[str, Any], expired: bool) -> str:
        prefix = "⏰ 时间到，谜底是" if expired else "🀄️ 谜底是"
        return (
            f"{prefix}「{pending.get('answer')}」。{pending.get('explain') or ''}\n"
            "本局结束，发「猜谜语」再来一题～"
        )

    def _riddle_start(self, group_id: str, sender_id: str, sender_name: str) -> dict[str, Any]:
        scope = self._fun_scope(group_id)
        with self._state_lock:
            state = self._load_fun_state()
            old = state.get("riddles", {}).get(scope)
            exclude = _num(old.get("rid"), 0) if isinstance(old, dict) else None
            reply = self._riddle_create(state, scope, sender_id, sender_name, exclude)
            if reply is None:
                return {"ok": True, "reply": "谜语题库还没准备好，稍后再试～",
                        "command": "group.riddle"}
            self._save_fun_state(state)
        return {"ok": True, "reply": reply, "command": "group.riddle"}

    def _riddle_hint(self, group_id: str, sender_id: str, sender_name: str) -> dict[str, Any]:
        scope = self._fun_scope(group_id)
        now_ms = int(time.time() * 1000)
        with self._state_lock:
            state = self._load_fun_state()
            pending = state.get("riddles", {}).get(scope)
            if not isinstance(pending, dict) or _num(pending.get("expiresAt"), 0) < now_ms:
                if isinstance(pending, dict):
                    state["riddles"].pop(scope, None)
                    self._save_fun_state(state)
                reply = "现在没有进行中的谜语，发「猜谜语」我出题～"
            else:
                pending["hintGiven"] = True
                self._save_fun_state(state)
                reply = (f"💡 提示：{pending.get('hint') or '再想想，答案是麻将里常见的牌名或术语。'}\n"
                         "继续 @机器人 发答案；发「谜语谜底」直接揭晓。")
        return {"ok": True, "reply": reply, "command": "group.riddle_hint"}

    def _riddle_reveal(self, group_id: str, sender_id: str, sender_name: str) -> dict[str, Any]:
        scope = self._fun_scope(group_id)
        now_ms = int(time.time() * 1000)
        with self._state_lock:
            state = self._load_fun_state()
            pending = state.get("riddles", {}).get(scope)
            if not isinstance(pending, dict):
                reply = "现在没有进行中的谜语，发「猜谜语」我出题～"
            else:
                expired = _num(pending.get("expiresAt"), 0) < now_ms
                state["riddles"].pop(scope, None)
                self._save_fun_state(state)
                reply = self._riddle_reveal_text(pending, expired)
        return {"ok": True, "reply": reply, "command": "group.riddle_reveal"}

    def _riddle_try_answer(self, raw: str, group_id: str,
                           sender_id: str, sender_name: str) -> dict[str, Any] | None:
        """非指令文本的抢答入口；没有进行中的谜语时返回 None，维持原静默 ignored。"""
        if not self._group_allowed(group_id):
            return None
        scope = self._fun_scope(group_id)
        now_ms = int(time.time() * 1000)
        compact = compact_text(raw)
        if not compact:
            return None
        with self._state_lock:
            state = self._load_fun_state()
            riddles = state.setdefault("riddles", {})
            pending = riddles.get(scope)
            if not isinstance(pending, dict):
                return None

            # 懒过期：超时直接揭晓并清局。
            if _num(pending.get("expiresAt"), 0) < now_ms:
                riddles.pop(scope, None)
                self._save_fun_state(state)
                return {"ok": True, "command": "group.riddle_reveal",
                        "reply": self._riddle_reveal_text(pending, True)}

            # 控制词：换一题（在当前 state 上重建，避免重复读盘覆盖）。
            if any(k in compact for k in
                   ("换一题", "再来一题", "下一题", "换一个", "换道题", "换题")):
                old_rid = _num(pending.get("rid"), 0)
                reply = self._riddle_create(state, scope, sender_id, sender_name, old_rid)
                self._save_fun_state(state)
                return {"ok": True, "command": "group.riddle", "reply": reply or ""}

            # 控制词：要提示（精确集合 + 结尾兜底，避免误伤“答案是…”）。
            if (compact in ("提示", "提示一下", "给个提示", "要提示",
                            "谜语提示", "猜谜提示", "hint")
                    or compact.endswith("提示")):
                pending["hintGiven"] = True
                self._save_fun_state(state)
                return {"ok": True, "command": "group.riddle_hint",
                        "reply": (f"💡 提示：{pending.get('hint') or '再想想～'}\n"
                                 "继续 @机器人 发答案；发「谜语谜底」直接揭晓。")}

            # 控制词：揭晓/放弃（必须是完整词，“答案东风”这类走判题）。
            if compact in ("谜底", "答案", "公布谜底", "公布答案", "揭晓谜底",
                           "揭晓答案", "放弃", "不猜了", "放弃猜谜", "放弃谜语", "揭晓"):
                riddles.pop(scope, None)
                self._save_fun_state(state)
                return {"ok": True, "command": "group.riddle_reveal",
                        "reply": self._riddle_reveal_text(pending, False)}

            # 判答案：剥掉“答案是/我猜是”等引导词后再比对。
            core = normalize_answer(raw)
            if not core:
                return None
            if judge_riddle(pending, core):
                sk = self._fun_sender(sender_id, sender_name)
                today = self._fun_today()
                scores = state.setdefault("riddleScores", {}).setdefault(scope, {})
                # 当天猜中榜：清掉本群非今天的记录（含旧版无 date 字段），避免无限增长。
                for old_sk in [k for k, v in scores.items()
                               if not (isinstance(v, dict)
                                       and str(v.get("date") or "") == today)]:
                    scores.pop(old_sk, None)
                entry = scores.get(sk)
                if not isinstance(entry, dict):
                    entry = {"date": today, "name": sender_name or "牌友", "correct": 0}
                entry["correct"] = _num(entry.get("correct"), 0) + 1
                if sender_name:
                    entry["name"] = sender_name
                scores[sk] = entry
                riddles.pop(scope, None)
                self._save_fun_state(state)
                praise = random_praise()
                return {
                    "ok": True,
                    "command": "group.riddle",
                    "riddleCorrect": True,
                    "reply": (
                        f"🎉 恭喜猜中！谜底是「{pending.get('answer')}」。"
                        f"{pending.get('explain') or ''}\n"
                        f"{praise}（你今天已猜中 {entry['correct']} 题）"
                    ),
                }

            # 答错：同一人冷却期内静默，防止连刷；全群累计答错 3 次自动提示。
            sk = self._fun_sender(sender_id, sender_name)
            last_wrong = pending.setdefault("lastWrong", {})
            now_s = now_ms // 1000
            if now_s - _num(last_wrong.get(sk), 0) < RIDDLE_WRONG_COOLDOWN_SEC:
                return None
            last_wrong[sk] = now_s
            pending["wrong"] = _num(pending.get("wrong"), 0) + 1
            if pending["wrong"] >= RIDDLE_WRONG_HINT and not pending.get("hintGiven"):
                pending["hintGiven"] = True
                self._save_fun_state(state)
                return {"ok": True, "command": "group.riddle",
                        "reply": (f"差一点点～给个提示：{pending.get('hint') or '再想想'}\n"
                                 "继续 @机器人 发答案，或发「谜语谜底」揭晓。")}
            self._save_fun_state(state)
            return {"ok": True, "command": "group.riddle",
                    "reply": "不对哦，再想想～ 卡住发「谜语提示」，放弃发「谜语谜底」。"}

    def _direct_invite_text(self, code: str) -> str:
        invite_url = f"{self.room_client.public_base}/?join={code}&net=server"
        return (
            "🀄️噶试噶试，是兄弟就来大战300回合，"
            "机器人房已开好，第一位进房的玩家当房主👋\n\n"
            f"🏠房号：{code}\n"
            "🎮模式：进房后设置\n\n"
            "怕死别来🫵\n\n"
            f"点击链接自动填好房号：{invite_url}"
        )

    @staticmethod
    def _room_is_waiting(room: dict[str, Any] | None) -> bool:
        if not isinstance(room, dict):
            return False
        return not any(bool(room.get(key)) for key in ("started", "ended", "over"))

    @staticmethod
    def _room_is_empty_waiting(room: dict[str, Any] | None) -> bool:
        if not MahjongQuery._room_is_waiting(room):
            return False
        if _num(room.get("humans"), 0) != 0 or _num(room.get("bots"), 0) != 0:
            return False
        players = room.get("players")
        if isinstance(players, list) and players:
            return False
        return True

    def _reusable_open_room(self, record: dict[str, Any] | None, now_ms: int) -> dict[str, Any] | None:
        if not isinstance(record, dict):
            return None
        code = str(record.get("code") or "").strip()
        created_at = _num(record.get("createdAt"), 0)
        if not re.fullmatch(r"\d{6}", code) or created_at <= 0:
            return None
        if now_ms - created_at > DIRECT_OPEN_ROOM_TTL_MS:
            return None
        try:
            room = self.room_client.admin_room(code)
        except MahjongRoomError:
            # 管理员查房不可用时，10 分钟内仍按本地群映射做幂等复用，避免重复建房。
            return {"code": code, "unverified": True}
        if room is None or not self._room_is_empty_waiting(room):
            return None
        return room

    def _leave_with_retry(self, code: str, token: str) -> tuple[bool, str]:
        last_error = "退出临时座位失败"
        for attempt in range(3):
            try:
                data = self.room_client.leave_room(
                    code, token, headers={"X-Room-Code": code})
                if data.get("ok") is not False and (data.get("released") or data.get("ok")):
                    return True, ""
                last_error = str(data.get("error") or last_error)
            except MahjongRoomError as exc:
                # 401 表示 token 已没有座位；对“机器人不占座”目标而言可按已退出处理，
                # 后续管理员查房会再兜底核验。
                if exc.status == 401:
                    return True, ""
                last_error = str(exc)
                if exc.status in (404, 410):
                    return False, last_error
            except Exception as exc:  # 网络抖动等：重试后仍失败再走管理员清理。
                last_error = str(exc) or last_error
            if attempt < 2:
                self._sleep(0.25 * (attempt + 1))
        return False, last_error

    def _room_has_bot_seat(self, room: dict[str, Any] | None) -> bool:
        if not isinstance(room, dict):
            return False
        players = room.get("players")
        if not isinstance(players, list):
            return False
        return any(isinstance(p, dict) and str(p.get("name") or "") == DIRECT_OPEN_BOT_NAME
                   for p in players)

    def _cleanup_failed_room(self, code: str) -> str:
        try:
            room = self.room_client.admin_room(code)
        except MahjongRoomError as exc:
            return f"管理员查房失败：{exc}"
        if not self._room_is_waiting(room):
            return "房间已开局或已结束，未执行清理"
        players = room.get("players") if isinstance(room, dict) else None
        players = players if isinstance(players, list) else []
        humans = _num(room.get("humans"), len(players))
        only_bot = bool(players) and all(
            isinstance(p, dict) and str(p.get("name") or "") == DIRECT_OPEN_BOT_NAME
            for p in players
        )
        if humans <= 1 and only_bot:
            try:
                self.room_client.admin_dissolve(code)
                return "已自动解散机器人临时房"
            except MahjongRoomError as exc:
                return f"管理员解散失败：{exc}"
        return "房间内已有玩家或状态不明，未自动解散，请管理员检查"

    def _verify_room_after_leave(self, code: str) -> tuple[bool, str]:
        try:
            room = self.room_client.admin_room(code)
        except MahjongRoomError:
            # 退出接口已成功时，管理员查房失败不阻断邀请；麻将服务自身也有超时回收。
            return True, ""
        if room is None:
            return False, "房间创建后立即消失"
        if not self._room_is_waiting(room):
            return False, "房间已开局或已结束"
        if self._room_has_bot_seat(room):
            cleanup_note = self._cleanup_failed_room(code)
            return False, f"机器人临时座位未退出；{cleanup_note}"
        return True, ""

    def _direct_open_room(self, group_id: str, sender_id: str, sender_name: str) -> dict[str, Any]:
        current_group = str(group_id or "").strip()
        if not current_group.endswith("@chatroom"):
            return {
                "ok": True,
                "command": DIRECT_OPEN_ROOM_ID,
                "reply": "请在麻将群里 @机器人 发送“直接开房”，机器人会自动建好公网房间。",
            }
        if not self._group_allowed(current_group):
            return {"ok": True, "reply": "", "ignored": True}

        with self._group_lock(current_group):
            now_ms = int(time.time() * 1000)
            rooms = self._prune_open_room_state(self._load_open_room_state(), now_ms)
            record = rooms.get(current_group)
            reusable = self._reusable_open_room(record, now_ms)
            if reusable is not None:
                code = str(reusable.get("code") or record.get("code") or "").strip()
                record["lastUsedAt"] = now_ms
                rooms[current_group] = record
                self._save_open_room_state(rooms)
                return {
                    "ok": True,
                    "command": DIRECT_OPEN_ROOM_ID,
                    "reply": self._direct_invite_text(code),
                    "roomCode": code,
                    "reused": True,
                    "mentionWxid": sender_id,
                    "mentionName": sender_name,
                }

            if record is not None:
                rooms.pop(current_group, None)

            try:
                try:
                    created = self.room_client.create_room(self.room_client.current_password())
                except MahjongRoomError as exc:
                    if exc.status != 403:
                        raise
                    # 跨分钟边界时服务器密码可能刚切换，重新取一次当前 HHMM。
                    created = self.room_client.create_room(self.room_client.current_password())
            except MahjongRoomError as exc:
                return {
                    "ok": False,
                    "command": DIRECT_OPEN_ROOM_ID,
                    "reply": f"麻将房创建失败：{exc}。请稍后再发一次“直接开房”。",
                    "mentionWxid": sender_id,
                    "mentionName": sender_name,
                }

            code = str(created.get("code") or "").strip()
            token = str(created.get("token") or "").strip()
            if not re.fullmatch(r"\d{6}", code) or not token:
                return {
                    "ok": False,
                    "command": DIRECT_OPEN_ROOM_ID,
                    "reply": "麻将服务返回的房号或令牌不完整，未发送邀请，请稍后重试。",
                    "mentionWxid": sender_id,
                    "mentionName": sender_name,
                }

            left_ok, leave_error = self._leave_with_retry(code, token)
            if not left_ok:
                cleanup_note = self._cleanup_failed_room(code)
                return {
                    "ok": False,
                    "command": DIRECT_OPEN_ROOM_ID,
                    "reply": (
                        f"房号 {code} 已创建，但机器人退出临时座位失败（{leave_error}）。"
                        f"{cleanup_note}，请稍后重试或联系管理员。"
                    ),
                    "roomCode": code,
                    "mentionWxid": sender_id,
                    "mentionName": sender_name,
                }

            verified, verify_error = self._verify_room_after_leave(code)
            if not verified:
                return {
                    "ok": False,
                    "command": DIRECT_OPEN_ROOM_ID,
                    "reply": f"房号 {code} 暂不满足发送条件：{verify_error}。请稍后重试。",
                    "roomCode": code,
                    "mentionWxid": sender_id,
                    "mentionName": sender_name,
                }

            rooms[current_group] = {
                "code": code,
                "createdAt": now_ms,
                "lastUsedAt": now_ms,
            }
            self._save_open_room_state(rooms)
            return {
                "ok": True,
                "command": DIRECT_OPEN_ROOM_ID,
                "reply": self._direct_invite_text(code),
                "roomCode": code,
                "reused": False,
                "mentionWxid": sender_id,
                "mentionName": sender_name,
            }

    def _answer_impl(self, text: str, admin: bool = False, group_id: str = "",
                     sender_id: str = "", sender_name: str = "") -> dict[str, Any]:
        # 微信 @ 文本可能带零宽字符或没有分隔空格，不能整段吞掉后面的指令。
        raw = str(text or "").replace("\u200b", "").replace("\u2005", " ")
        prefix_sender, raw = _strip_group_sender_prefix(raw)
        sender_id = str(sender_id or prefix_sender or "").strip()
        sender_name = _sender_name(sender_name)
        raw = re.sub(r"@(?:微信推送机器人|公寓管家|机器人)", " ", raw)
        raw = re.sub(r"@[^\s:：]{1,32}[\s:：]+", " ", raw)
        if raw.startswith("@"):
            cuts = [raw.find(alias) for item in self.book.items("group")
                    for alias in (item.get("aliases") or [])
                    if item.get("enabled") and raw.find(alias) > 0]
            if cuts:
                raw = raw[min(cuts):]
        raw = re.sub(r"\s+", " ", raw).strip()
        raw = re.sub(r"^[：:,，]+", "", raw).strip()
        if not raw:
            return {"ok": True, "reply": "", "ignored": True}
        if admin and raw in ("麻将", "麻将助手"):
            return {"ok": True, "reply": self._admin_overview(), "command": "admin.mahjong"}

        hit = self.book.resolve("group", raw)
        if not hit:
            # 抢答谜语：仅当本群有未结束的谜语时接管普通文本（答案 / 裸“提示”“谜底”）；
            # 没有进行中的谜语必须维持静默 ignored，不打扰正常群聊。
            riddle_result = self._riddle_try_answer(
                raw, group_id, sender_id, sender_name)
            if riddle_result is not None:
                return riddle_result
            return {"ok": True, "reply": "", "ignored": True}
        cid, arg = hit

        if cid == DIRECT_OPEN_ROOM_ID:
            return self._direct_open_room(group_id, sender_id, sender_name)
        if cid == "group.open_room":
            if not self._group_allowed(group_id):
                return {"ok": True, "reply": "", "ignored": True}
            game_url = str(
                os.environ.get("MAHJONG_GAME_URL")
                or "http://114.132.200.210:8878/"
            ).strip()
            return {
                "ok": True,
                "reply": f"麻将开房链接：\n{game_url}",
                "command": cid,
                "mentionWxid": sender_id,
                "mentionName": sender_name,
            }
        if cid == "group.fortune":
            # 已配置麻将群时，抽签只在该群响应；未配置时保留可测试性。
            if not self._group_allowed(group_id):
                return {"ok": True, "reply": "", "ignored": True}
            # 每人每天一支，重复抽签复用当天原签；@ 由 answer() 外层统一添加。
            return self._fortune_daily(group_id, sender_id, sender_name)
        if cid == "group.titles":
            return {"ok": True, "reply": self._today_titles(), "command": cid}
        if cid == "group.riddle":
            if not self._group_allowed(group_id):
                return {"ok": True, "reply": "", "ignored": True}
            return self._riddle_start(group_id, sender_id, sender_name)
        if cid == "group.riddle_hint":
            if not self._group_allowed(group_id):
                return {"ok": True, "reply": "", "ignored": True}
            return self._riddle_hint(group_id, sender_id, sender_name)
        if cid == "group.riddle_reveal":
            if not self._group_allowed(group_id):
                return {"ok": True, "reply": "", "ignored": True}
            return self._riddle_reveal(group_id, sender_id, sender_name)
        if cid == "group.today_overview":
            return {"ok": True, "reply": self._admin_overview(include_watcher=False),
                    "command": cid}
        if cid == "group.today_rank":
            return {"ok": True, "reply": self._today_rank(), "command": cid}
        if cid == "group.today_summary":
            return {"ok": True,
                    "reply": self._admin_overview(include_watcher=False, ranking_only=True),
                    "command": cid}
        if cid == "group.yesterday_summary":
            return {"ok": True,
                    "reply": self._admin_overview(include_watcher=False,
                                                   ranking_only=True, day_offset=1),
                    "command": cid}
        if cid == "group.today":
            return {"ok": True, "reply": self._today_summary(), "command": cid}
        if cid == "group.round_single":
            m = re.search(r"([0-9]{1,2})\s*局\s*([0-9]{3,8})", arg)
            if not m:
                return {"ok": True, "command": cid,
                        "reply": f"{self._primary(cid)}要写局数和房号，例如：@机器人 {self._primary(cid)} 2 局 819036"}
            return {"ok": True, "reply": self._rounds(m.group(2), int(m.group(1))), "command": cid}
        if cid == "group.rounds":
            m = re.search(r"([0-9]{3,8})(?:\s*第?\s*([0-9]{1,2})\s*局?)?", arg)
            if not m:
                return {"ok": True, "command": cid,
                        "reply": f"{self._primary(cid)}要带房号，例如：@机器人 {self._primary(cid)} 819036"}
            return {"ok": True, "reply": self._rounds(m.group(1), _num(m.group(2)) if m.group(2) else 0),
                    "command": cid}
        if cid == "group.room":
            m = re.search(r"([0-9]{3,8})", arg)
            if not m:
                return {"ok": True, "command": cid,
                        "reply": f"{self._primary(cid)}要带房号，例如：@机器人 {self._primary(cid)} 819036"}
            return {"ok": True, "reply": self._room(m.group(1)), "command": cid}
        if cid == "group.latest":
            rec = self._latest()
            if not rec:
                return {"ok": True, "reply": "还没有战绩记录。", "command": cid}
            return {"ok": True, "reply": self._summary(rec, "最近战绩"), "command": cid}
        return {"ok": True, "reply": "", "ignored": True}

    def answer(self, text: str, admin: bool = False, group_id: str = "",
               sender_id: str = "", sender_name: str = "") -> dict[str, Any]:
        """群指令统一出口：有效群回复只在开头 @ 发起人一次。

        插件负责把开头的“@昵称”和 mentionWxid 转成微信群 @ 提醒；服务端不重复
        拼接，也不给 ignored/空回复加 @，避免机器人自言自语或误伤其他群消息。
        """
        result = self._answer_impl(
            text, admin=admin, group_id=group_id,
            sender_id=sender_id, sender_name=sender_name,
        )
        if not isinstance(result, dict) or result.get("ignored"):
            return result
        if not str(group_id or "").endswith("@chatroom"):
            return result
        reply = result.get("reply")
        if not isinstance(reply, str) or not reply.strip():
            return result

        name = _sender_name(sender_name)
        raw = str(text or "").replace(chr(0x200b), "").replace(chr(0x2005), " ")
        prefix_sender, _ = _strip_group_sender_prefix(raw)
        resolved_sender = str(sender_id or prefix_sender or "").strip()

        # 插件 0.5.17+ 只有在回复以“@”开头时才会设置 m_nsAtUserList 真正 @ 发起人；
        # 群聊上报可能只有 wxid、没有昵称（非好友/通讯录未缓存）。有昵称用昵称，
        # 无昵称但有 wxid 时用中性称呼兜底拼出 @ 前缀，at 列表仍指向真实 wxid。
        if resolved_sender:
            result["mentionWxid"] = resolved_sender
        if name:
            result["mentionName"] = name
        label = name or (self.FALLBACK_MENTION_NAME if resolved_sender else "")
        if label and not reply.startswith("@"):
            prefix = f"@{label}"
            first_line, sep, rest = reply.partition('\n')
            result["reply"] = f"{prefix} {first_line}" + (sep + rest if sep else "")
        return result
