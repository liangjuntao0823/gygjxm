#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""麻将战绩播报观察器（mahjong_watch）

只读监听监利红中服务器的 matches.jsonl：每局结束、整场打满都会各追加一行。
不改麻将进程、不写它的目录，只把新局格式化后写进微信机器人队列，发到指定群。

整场判断不依赖玩家点「下一局」或解散：
- 每局结束 trackStats() 会同步 saveArchive()；
- 因此最后一小局落盘时 rounds == roundsTotal，已经可以发整场总结。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any

from mahjong_query import format_match_block, match_player_lines, match_top_fan_line

log = logging.getLogger("mahjong-watch")

DEFAULT_ROUND_TEMPLATE = {
    "title": "🀄 房号 {code} · 第 {round}/{total} 局",
    "body": "{lead}\n本局：{roundScores}\n累计：{totalScores}",
}
DEFAULT_MATCH_TEMPLATE = {
    "title": "🏁 房号 {code} · 「开局时间：{startTime}」",
    "body": "\n{players}\n{topFan}",
}
DEFAULT_TEST_TEMPLATE = {
    "title": "🀄 麻将助手测试",
    "body": ("这是一条测试播报。\n"
             "正式效果：每局结束发房号/胡家/本局分/累计分；打满 8/16/32 局立即发整场排名。\n"
             "时间 {time}"),
}
ROUND_PLACEHOLDERS = ("{code}", "{round}", "{total}", "{lead}", "{roundScores}",
                      "{totalScores}", "{mode}", "{time}")
MATCH_PLACEHOLDERS = ("{code}", "{total}", "{startTime}", "{ranking}", "{duration}",
                      "{minutes}", "{mode}", "{time}", "{matchBlock}", "{players}", "{topFan}")
TEST_PLACEHOLDERS = ("{code}", "{group}", "{time}")

DEFAULT_CONFIG = {
    "enabled": True,
    "roundEnabled": True,
    "matchEnabled": True,
    "groupId": "",
    "roundTemplate": dict(DEFAULT_ROUND_TEMPLATE),
    "matchTemplate": dict(DEFAULT_MATCH_TEMPLATE),
    "testTemplate": dict(DEFAULT_TEST_TEMPLATE),
    "updatedAt": "",
}
MAX_KEYS = 200
MAX_FEED = 40


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts or time.time()))


def _atomic_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, path)


def _num(v: Any, default: int = 0) -> int:
    try:
        return int(round(float(v)))
    except (TypeError, ValueError):
        return default


def _signed(v: Any) -> str:
    n = _num(v)
    return f"+{n}" if n > 0 else str(n)


def _clean_template(raw: Any, default: dict[str, str]) -> dict[str, str]:
    raw = raw if isinstance(raw, dict) else {}
    return {
        "title": str(raw.get("title") or default["title"]).strip()[:120],
        "body": str(raw.get("body") or default["body"])[:1000].rstrip(),
    }


def _render_template(text: str, values: dict[str, Any], keep_blank: bool = False) -> str:
    out = str(text or "")
    for key, val in values.items():
        out = out.replace("{" + key + "}", str(val if val is not None else ""))
    # 默认删掉占位符被清空后留下的空行；整场模板允许保留开头空行分隔标题与明细。
    lines = [line.rstrip() for line in out.split("\n")]
    if keep_blank:
        while lines and not lines[-1].strip():
            lines.pop()
        return "\n".join(lines)
    return "\n".join(line for line in lines if line.strip()).strip()


def _short(name: Any, limit: int = 12) -> str:
    text = str(name or "").strip().replace("\n", " ")
    return text[:limit] if text else "—"


class MahjongWatcher:
    def __init__(self, ledger_dir: str | Path, robot_queue: Any,
                 config_path: str | Path, state_path: str | Path | None = None,
                 poll_sec: float = 2.0) -> None:
        self.ledger_dir = Path(ledger_dir)
        self.matches_path = self.ledger_dir / "matches.jsonl"
        self.queue = robot_queue
        self.config_path = Path(config_path)
        self.state_path = Path(state_path) if state_path else self.config_path.with_name("mahjong_state.json")
        self.poll_sec = max(1.0, float(poll_sec))
        self.lock = threading.RLock()
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.offset = 0
        self.seen: list[str] = []
        self.feed: list[dict[str, Any]] = []
        self.scanCount = 0
        self.eventCount = 0
        self.roundCount = 0
        self.matchCount = 0
        self.lastScanAt = ""
        self.lastEventAt = ""
        self.lastError = ""
        self.config = self._load_config()
        self._load_state()

    # ---- 配置/状态 ----
    def _load_config(self) -> dict[str, Any]:
        cfg = dict(DEFAULT_CONFIG)
        try:
            if self.config_path.exists():
                raw = json.loads(self.config_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cfg.update({k: raw[k] for k in DEFAULT_CONFIG if k in raw})
        except Exception as exc:
            log.warning("麻将配置读取失败：%s", exc)
        cfg["enabled"] = bool(cfg.get("enabled", True))
        cfg["roundEnabled"] = bool(cfg.get("roundEnabled", True))
        cfg["matchEnabled"] = bool(cfg.get("matchEnabled", True))
        cfg["groupId"] = str(cfg.get("groupId") or "").strip()[:256]
        cfg["roundTemplate"] = _clean_template(cfg.get("roundTemplate"), DEFAULT_ROUND_TEMPLATE)
        cfg["matchTemplate"] = _clean_template(cfg.get("matchTemplate"), DEFAULT_MATCH_TEMPLATE)
        cfg["testTemplate"] = _clean_template(cfg.get("testTemplate"), DEFAULT_TEST_TEMPLATE)
        return cfg

    def _load_state(self) -> None:
        try:
            if self.state_path.exists():
                raw = json.loads(self.state_path.read_text(encoding="utf-8"))
                self.offset = max(0, int(raw.get("offset") or 0))
                self.seen = [str(x) for x in (raw.get("seen") or []) if x][-MAX_KEYS:]
                self.feed = [x for x in (raw.get("feed") or []) if isinstance(x, dict)][-MAX_FEED:]
                self.roundCount = max(0, int(raw.get("roundCount") or 0))
                self.matchCount = max(0, int(raw.get("matchCount") or 0))
                self.lastEventAt = str(raw.get("lastEventAt") or "")
        except Exception as exc:
            log.warning("麻将状态读取失败：%s", exc)

    def _save_state(self) -> None:
        with self.lock:
            _atomic_json(self.state_path, {
                "offset": self.offset,
                "seen": self.seen[-MAX_KEYS:],
                "feed": self.feed[-MAX_FEED:],
                "roundCount": self.roundCount,
                "matchCount": self.matchCount,
                "lastEventAt": self.lastEventAt,
            })

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cfg = dict(self.config)
            if "enabled" in patch:
                cfg["enabled"] = bool(patch["enabled"])
            if "roundEnabled" in patch:
                cfg["roundEnabled"] = bool(patch["roundEnabled"])
            if "matchEnabled" in patch:
                cfg["matchEnabled"] = bool(patch["matchEnabled"])
            if "groupId" in patch:
                cfg["groupId"] = str(patch.get("groupId") or "").strip()
            for name, default in (("roundTemplate", DEFAULT_ROUND_TEMPLATE),
                                  ("matchTemplate", DEFAULT_MATCH_TEMPLATE),
                                  ("testTemplate", DEFAULT_TEST_TEMPLATE)):
                if name in patch:
                    cfg[name] = _clean_template(patch.get(name), default)
            cfg["updatedAt"] = _iso()
            self.config = cfg
            _atomic_json(self.config_path, cfg)
            return dict(cfg)

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            size = self.matches_path.stat().st_size if self.matches_path.exists() else 0
            return {
                "ok": True,
                "settings": dict(self.config),
                "watcher": {
                    "running": bool(self.thread and self.thread.is_alive()),
                    "ledgerDir": str(self.ledger_dir),
                    "source": str(self.matches_path),
                    "sourceExists": self.matches_path.exists(),
                    "sourceSize": size,
                    "offset": self.offset,
                    "lagBytes": max(0, size - self.offset),
                    "lastScanAt": self.lastScanAt,
                    "lastEventAt": self.lastEventAt,
                    "lastError": self.lastError,
                    "scanCount": self.scanCount,
                    "eventCount": self.eventCount,
                    "roundCount": self.roundCount,
                    "matchCount": self.matchCount,
                },
                "recent": list(reversed(self.feed[-MAX_FEED:])),
            }

    # ---- 生命周期 ----
    def start(self) -> None:
        if self.thread and self.thread.is_alive():
            return
        self._reset_offset_if_needed()
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, daemon=True, name="mahjong-watch")
        self.thread.start()
        log.info("麻将观察器已启动：%s", self.matches_path)

    def stop(self) -> None:
        self.stop_event.set()

    def _reset_offset_if_needed(self) -> None:
        """首次安装只跟新行；文件被清空/轮换时也回到末尾，避免重放历史。"""
        try:
            size = self.matches_path.stat().st_size
        except OSError:
            self.offset = 0
            return
        if self.offset <= 0 or self.offset > size:
            self.offset = size

    def _loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                self._scan()
            except Exception as exc:
                self.lastError = str(exc)[:200]
                log.exception("麻将观察器扫描失败")
            self.stop_event.wait(self.poll_sec)

    # ---- 读取与解析 ----
    def _scan(self) -> None:
        self.scanCount += 1
        self.lastScanAt = _iso()
        try:
            size = self.matches_path.stat().st_size
        except OSError:
            return
        if size < self.offset:
            # 文件被替换/截断，从头会重放旧战绩；直接跳到新文件末尾。
            self.offset = size
            self._save_state()
            return
        if size == self.offset:
            return
        with self.matches_path.open("rb") as fh:
            fh.seek(self.offset)
            chunk = fh.read(size - self.offset)
        if not chunk:
            return
        lines = chunk.split(b"\n")
        # 最后一段可能还没写完，留在下一次；正常追加都有换行。
        if lines and lines[-1]:
            for idx in range(len(lines) - 2, -1, -1):
                if lines[idx].strip():
                    lines = lines[:idx + 1]
                    break
            else:
                return
        consumed = b"\n".join(lines)
        if lines and consumed:
            consumed += b"\n"
        if not consumed:
            return
        for raw in lines:
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "ignore"))
            except Exception:
                continue
            try:
                self._handle_match(obj)
            except Exception as exc:
                self.lastError = str(exc)[:200]
                log.exception("处理麻将战绩失败")
        self.offset += len(consumed)
        self._save_state()

    def _handle_match(self, obj: dict[str, Any]) -> None:
        data = obj.get("data") if isinstance(obj.get("data"), dict) else {}
        history = data.get("history") if isinstance(data.get("history"), list) else []
        if not history:
            return
        code = str(data.get("code") or obj.get("code") or "").strip()
        started = _num(data.get("startedAt") or obj.get("t0"))
        total = max(1, _num(data.get("roundsTotal") or 8, 8))
        last = history[-1] if isinstance(history[-1], dict) else {}
        round_no = _num(last.get("roundIndex") or len(history), len(history))
        key = f"{code}|{started}|{round_no}"
        with self.lock:
            if key in self.seen:
                return
            self.seen.append(key)
            if len(self.seen) > MAX_KEYS:
                del self.seen[:-MAX_KEYS]

        complete = len(history) >= total and round_no >= total
        cfg = dict(self.config)
        if not cfg.get("enabled"):
            self._record("skip", "disabled", code, round_no, "", "")
            return
        group = str(cfg.get("groupId") or "").strip()
        if not group.endswith("@chatroom"):
            self._record("skip", "group_not_configured", code, round_no, "", "")
            return

        names = data.get("names") if isinstance(data.get("names"), list) else []
        if cfg.get("roundEnabled"):
            title, body = self._round_text(code, round_no, total, data, last, names)
            qid = self.queue.enqueue(
                module="mahjong", event_type="round", title=title, body=body,
                target_group=group, idem_key=f"mj-{key}-round",
                data={"code": code, "round": round_no, "total": total,
                      "kind": "round", "startedAt": started},
            )
            self._record("queued" if qid else "skip", "" if qid else "duplicate",
                         code, round_no, title, body, qid, "round")

        if complete and cfg.get("matchEnabled"):
            title, body = self._summary_text(code, total, data, history, names)
            qid = self.queue.enqueue(
                module="mahjong", event_type="match", title=title, body=body,
                target_group=group, idem_key=f"mj-{key}-match",
                data={"code": code, "round": round_no, "total": total,
                      "kind": "match", "startedAt": started},
            )
            self._record("queued" if qid else "skip", "" if qid else "duplicate",
                         code, round_no, title, body, qid, "match")

    def _record(self, status: str, reason: str, code: str, round_no: int,
                title: str, body: str, qid: Any = None, kind: str = "") -> None:
        item = {"at": _iso(), "code": code, "round": round_no, "kind": kind,
                "status": status, "reason": reason, "queueId": qid,
                "title": title, "body": body[:600]}
        with self.lock:
            self.feed.append(item)
            if len(self.feed) > MAX_FEED:
                del self.feed[:-MAX_FEED]
            self.eventCount += 1
            if status == "queued":
                self.roundCount += 1 if kind == "round" else 0
                self.matchCount += 1 if kind == "match" else 0
                self.lastEventAt = item["at"]
        log.info("麻将播报 %s %s 第%s局 queue=%s", status, code, round_no, qid)

    # ---- 文案 ----
    def _round_values(self, code: str, round_no: int, total: int,
                      data: dict[str, Any], last: dict[str, Any],
                      names: list[Any]) -> dict[str, Any]:
        deltas = last.get("delta") if isinstance(last.get("delta"), list) else []
        scores = last.get("scores") if isinstance(last.get("scores"), list) else []
        labels = []
        for i in range(4):
            name = _short(names[i] if i < len(names) else "")
            delta = _signed(deltas[i] if i < len(deltas) else 0)
            labels.append(f"{name} {delta}")
        if last.get("drawnGame"):
            lead = "流局，杠分已结算"
        else:
            winner = _num(last.get("winner"), -1)
            winner_name = _short(last.get("winnerName") or (
                names[winner] if 0 <= winner < len(names) else ""))
            fan_name = str(last.get("fanName") or "").strip()
            mult = last.get("mult")
            main = f"胡家：{winner_name}"
            if fan_name:
                main += f" · {fan_name}"
            if mult not in (None, "", 0):
                main += f"（{mult} 番）"
            lead = main
        totals_text = ""
        if scores:
            totals = []
            for i in range(4):
                name = _short(names[i] if i < len(names) else "")
                totals.append(f"{name} {_signed(scores[i] if i < len(scores) else 0)}")
            totals_text = "｜".join(totals)
        values = {
            "code": code, "round": round_no, "total": total,
            "lead": lead, "roundScores": "｜".join(labels),
            "totalScores": totals_text, "mode": str(data.get("mode") or ""),
            "time": _iso(),
        }
        return values

    def _round_text(self, code: str, round_no: int, total: int, data: dict[str, Any],
                    last: dict[str, Any], names: list[Any]) -> tuple[str, str]:
        values = self._round_values(code, round_no, total, data, last, names)
        tpl = _clean_template(self.config.get("roundTemplate"), DEFAULT_ROUND_TEMPLATE)
        title = _render_template(tpl["title"], values) or DEFAULT_ROUND_TEMPLATE["title"]
        body = _render_template(tpl["body"], values) or DEFAULT_ROUND_TEMPLATE["body"]
        return _render_template(title, values), _render_template(body, values)

    def _summary_values(self, code: str, total: int, data: dict[str, Any],
                        history: list[Any], names: list[Any]) -> dict[str, Any]:
        last = history[-1] if history and isinstance(history[-1], dict) else {}
        scores = last.get("scores") if isinstance(last.get("scores"), list) else data.get("scores") or []
        stats = data.get("stats") if isinstance(data.get("stats"), dict) else {}
        wins = stats.get("wins") if isinstance(stats.get("wins"), list) else []
        fans = stats.get("fan") if isinstance(stats.get("fan"), list) else []
        rows = []
        for i in range(4):
            name = _short(names[i] if i < len(names) else "")
            score = _num(scores[i] if i < len(scores) else 0)
            win = _num(wins[i] if i < len(wins) else 0)
            fan = fans[i] if i < len(fans) else 0
            try:
                fan_text = f"{float(fan):g}"
            except (TypeError, ValueError):
                fan_text = str(fan or "—")
            rows.append((score, f"{name} {_signed(score)}（胡{win}局 · {fan_text}番）"))
        rows.sort(key=lambda x: x[0], reverse=True)
        ranking = "\n".join(f"{idx + 1}. {text}" for idx, (_, text) in enumerate(rows))
        # 历史账本里 startedAt/endedAt 多为毫秒，也有旧行是秒；统一折算成秒。
        started = _num(data.get("startedAt") or 0)
        ended = _num(data.get("endedAt") or data.get("updated") or 0) or _num(last.get("t") or 0)
        if started >= 10_000_000_000:
            started //= 1000
        if ended >= 10_000_000_000:
            ended //= 1000
        duration = ""
        minutes = ""
        if started and ended and ended > started:
            mins = max(1, int(round((ended - started) / 60)))
            minutes = str(mins)
            duration = f"用时约 {mins} 分钟"
        match_block = format_match_block(data, history, code=code, prefix="本场：")
        player_text = "\n".join(match_player_lines(data, history, bracket=True))
        top_fan = match_top_fan_line(data, history, bracket=True)
        return {
            "code": code, "total": total, "ranking": ranking,
            "matchBlock": match_block, "players": player_text, "topFan": top_fan,
            "duration": duration, "minutes": minutes,
            "startTime": (time.strftime("%H:%M", time.localtime(started))
                          if started else "—"),
            "mode": str(data.get("mode") or ""), "time": _iso(),
        }

    def _summary_text(self, code: str, total: int, data: dict[str, Any],
                      history: list[Any], names: list[Any]) -> tuple[str, str]:
        values = self._summary_values(code, total, data, history, names)
        tpl = _clean_template(self.config.get("matchTemplate"), DEFAULT_MATCH_TEMPLATE)
        title = _render_template(tpl["title"], values) or DEFAULT_MATCH_TEMPLATE["title"]
        body = _render_template(tpl["body"], values, keep_blank=True) or DEFAULT_MATCH_TEMPLATE["body"]
        return title, body

    def test_text(self) -> tuple[str, str]:
        tpl = _clean_template(self.config.get("testTemplate"), DEFAULT_TEST_TEMPLATE)
        values = {"code": "819036", "group": str(self.config.get("groupId") or "未设置"),
                  "time": _iso()}
        return (_render_template(tpl["title"], values) or DEFAULT_TEST_TEMPLATE["title"],
                _render_template(tpl["body"], values) or DEFAULT_TEST_TEMPLATE["body"])

    def template_view(self) -> dict[str, Any]:
        """后台展示：当前模板、系统默认、占位符和一条样例预览。"""
        sample_data = {
            "code": "819036", "names": ["阿强", "老李", "小美", "阿明"],
            "mode": "倒1 · 红中 · 自由加增", "roundsTotal": 8,
            "scores": [520, -180, -160, -180],
            "stats": {"wins": [3, 2, 2, 1], "fan": [8, 4, 3, 2]},
            "startedAt": int(time.time()) - 17 * 60,
            "endedAt": int(time.time()),
        }
        last = {"roundIndex": 8, "drawnGame": False, "winner": 0, "winnerName": "阿强",
                "fanName": "清一色", "mult": 4, "delta": [60, -20, -20, -20],
                "scores": sample_data["scores"]}
        history = [{"roundIndex": i, "scores": [520, -180, -160, -180]}
                   for i in range(1, 9)]
        rv = self._round_values("819036", 8, 8, sample_data, last, sample_data["names"])
        sv = self._summary_values("819036", 8, sample_data, history, sample_data["names"])
        tv = {"code": "819036", "group": str(self.config.get("groupId") or "未设置"),
              "time": _iso()}
        def view(key: str, default: dict[str, str], values: dict[str, Any],
                 placeholders: tuple[str, ...], keep_blank: bool = False) -> dict[str, Any]:
            tpl = _clean_template(self.config.get(key), default)
            return {
                "title": tpl["title"], "body": tpl["body"],
                "defaultTitle": default["title"], "defaultBody": default["body"],
                "previewTitle": _render_template(tpl["title"], values, keep_blank),
                "previewBody": _render_template(tpl["body"], values, keep_blank),
                "placeholders": list(placeholders),
            }
        return {
            "round": view("roundTemplate", DEFAULT_ROUND_TEMPLATE, rv, ROUND_PLACEHOLDERS),
            "match": view("matchTemplate", DEFAULT_MATCH_TEMPLATE, sv, MATCH_PLACEHOLDERS,
                          keep_blank=True),
            "test": view("testTemplate", DEFAULT_TEST_TEMPLATE, tv, TEST_PLACEHOLDERS),
        }
