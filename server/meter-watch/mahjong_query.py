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
import time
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
    from mahjong_fortunes import draw_fortune
except ImportError:  # 兼容从 server/ 根目录按包路径启动
    from meter_watch.mahjong_fortunes import draw_fortune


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
                 command_home: str | Path | None = None) -> None:
        self.matches_path = Path(ledger_dir) / "matches.jsonl"
        self.watcher = watcher
        self.book = RobotCommandBook(command_home)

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
            return {"ok": True, "reply": "", "ignored": True}
        cid, arg = hit

        if cid == "group.open_room":
            configured_group = ""
            if self.watcher is not None:
                config = getattr(self.watcher, "config", None)
                if isinstance(config, dict):
                    configured_group = str(config.get("groupId") or "").strip()
            current_group = str(group_id or "").strip()
            if configured_group and current_group and current_group != configured_group:
                return {"ok": True, "reply": "", "ignored": True}
            game_url = str(
                os.environ.get("MAHJONG_GAME_URL")
                or "http://114.132.200.210:8878/"
            ).strip()
            return {
                "ok": True,
                "reply": f"麻将开房链接：\n{game_url}",
                "command": cid,
                "mentionWxid": sender_id if sender_name and sender_id else "",
                "mentionName": sender_name,
            }
        if cid == "group.fortune":
            configured_group = ""
            if self.watcher is not None:
                config = getattr(self.watcher, "config", None)
                if isinstance(config, dict):
                    configured_group = str(config.get("groupId") or "").strip()
            current_group = str(group_id or "").strip()
            # 已配置麻将群时，抽签只在该群响应；未配置时保留可测试性。
            if configured_group and current_group and current_group != configured_group:
                return {"ok": True, "reply": "", "ignored": True}
            fortune = draw_fortune()
            reply = str(fortune["reply"])
            if sender_name:
                first_line, rest = reply.split("\n", 1)
                reply = f"@{sender_name} {first_line}\n{rest}"
            return {
                "ok": True,
                "reply": reply,
                "command": cid,
                "fortuneIndex": fortune["index"],
                "mentionWxid": sender_id if sender_name and sender_id else "",
                "mentionName": sender_name,
            }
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
        name = _sender_name(sender_name)
        if not name or not isinstance(reply, str) or not reply.strip():
            return result

        prefix = f"@{name}"
        if not reply.startswith(prefix + " "):
            first_line, sep, rest = reply.partition("\n")
            reply = f"{prefix} {first_line}" + (sep + rest if sep else "")
            result["reply"] = reply

        raw = str(text or "").replace("\u200b", "").replace("\u2005", " ")
        prefix_sender, _ = _strip_group_sender_prefix(raw)
        resolved_sender = str(sender_id or prefix_sender or "").strip()
        result["mentionName"] = name
        if resolved_sender:
            result["mentionWxid"] = resolved_sender
        return result
