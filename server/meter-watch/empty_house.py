#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""空房检测轮询（服务器后台任务）。

不依赖 App，也不改现有电表值守轮询：单独用指定公众号身份按计划逐台抄表，
把每次读数写进自己的 SQLite，任务结束后生成报告。

口径（2026-12-11 用户确认）：
- 指定区域：先按“表间隔”把选中楼层各刷第 1 次；之后每块表按“单表间隔”
  重复刷，直到每块表成功达到设定次数。
- 全库：按户号顺序每次刷一台，全库循环，直到每块表成功达到设定次数。
- 单次刷新连续失败达到设定次数就跳过这块表；这个次数只做占位提示，不设上限。
- 单表成功读数 <2 或平台离线：数据不足/读取失败；累计用电 >= 总阈值，或
  任意相邻两次读数差 >= 单次阈值：有人居住；两者都低于阈值：疑似空房。
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import meter_watch as mw
from meter_room import iter_master_rows

log = logging.getLogger("empty-house")

# 用户确认默认使用机器人公众号身份；后台可随时改。
DEFAULT_OPEN_ID = "oSLw0uB3aiThpbMIRO6Jgs93oeeE"
DEFAULT_QUERY_LINK = "http://wy.mlh-china.com/electricmeter/?openId=oSLw0uB3aiThpbMIRO6Jgs93oeeE"
REPORT_KEEP_SECONDS = 30 * 86400

DEFAULT_SETTINGS: dict[str, Any] = {
    "openId": DEFAULT_OPEN_ID,
    "queryLink": DEFAULT_QUERY_LINK,
    "mode": "area",
    "area": {
        "1座": list(range(4, 25)),
        "2座": list(range(4, 22)),
    },
    "areaRefreshDays": 2.0,
    "meterGapMinutes": 3,
    "fullGapMinutes": 1,
    "refreshCount": 3,
    "singleFailLimit": 10,
    "totalThreshold": 5.0,
    "singleThreshold": 1.0,
}


def _now_iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts if ts is not None else time.time()))


def _int_at_least(v: Any, default: int) -> int:
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        n = default
    return max(1, n)


def _float_at_least(v: Any, default: float) -> float:
    try:
        n = float(v)
    except (TypeError, ValueError):
        n = default
    return n if n >= 0 else default


class EmptyHouseScanner:
    def __init__(self, home: str | Path, store: Any, library: Any,
                 run_worker: bool = True) -> None:
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.db_path = self.home / "empty_house.db"
        self.store = store
        self.library = library
        self.run_worker = bool(run_worker)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._client: mw.MeterPlatformClient | None = None
        self._wechat_id = ""
        self._client_open_id = ""
        self.notify_admins: Any = None
        self._init_db()
        self._cleanup_reports()
        self._backfill_last_results()

    # ---- 存储 ----
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS eh_settings (
                    id INTEGER PRIMARY KEY,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS eh_task (
                    id TEXT PRIMARY KEY,
                    data TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS eh_plan (
                    task_id TEXT NOT NULL,
                    uid TEXT NOT NULL,
                    room TEXT NOT NULL,
                    next_at REAL NOT NULL DEFAULT 0,
                    success INTEGER NOT NULL DEFAULT 0,
                    fail_streak INTEGER NOT NULL DEFAULT 0,
                    done INTEGER NOT NULL DEFAULT 0,
                    last_status TEXT NOT NULL DEFAULT '',
                    PRIMARY KEY(task_id, uid)
                );
                CREATE INDEX IF NOT EXISTS idx_eh_plan_due
                    ON eh_plan(task_id, done, next_at);
                CREATE TABLE IF NOT EXISTS eh_read (
                    task_id TEXT NOT NULL,
                    uid TEXT NOT NULL,
                    ts REAL NOT NULL,
                    remain REAL NOT NULL DEFAULT 0,
                    total REAL NOT NULL DEFAULT 0,
                    status TEXT NOT NULL DEFAULT '',
                    error TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_eh_read_task_uid
                    ON eh_read(task_id, uid, ts);
                CREATE INDEX IF NOT EXISTS idx_eh_read_uid
                    ON eh_read(uid, ts DESC);
                CREATE TABLE IF NOT EXISTS eh_report (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    data TEXT NOT NULL
                );
                -- 总库“最后检测结果”独立保留，不受 30 天报告清理影响。
                CREATE TABLE IF NOT EXISTS eh_last_result (
                    uid TEXT PRIMARY KEY,
                    result TEXT NOT NULL DEFAULT '',
                    reason TEXT NOT NULL DEFAULT '',
                    checked_at REAL NOT NULL DEFAULT 0,
                    report_id TEXT NOT NULL DEFAULT ''
                );
                """
            )

    def _cleanup_reports(self) -> None:
        cutoff = time.time() - REPORT_KEEP_SECONDS
        with self._lock, self._conn() as conn:
            conn.execute("DELETE FROM eh_report WHERE created_at < ?", (cutoff,))
            # 报告保留 30 天；仍在运行/暂停的任务不能因为服务重启被清掉。
            active: list[str] = []
            for row in conn.execute("SELECT id,data FROM eh_task"):
                try:
                    d = json.loads(row["data"])
                except Exception:
                    continue
                if d.get("status") in ("running", "paused"):
                    active.append(str(row["id"]))
            keep_ids = [r["task_id"] for r in conn.execute(
                "SELECT DISTINCT task_id FROM eh_report")] + active
            keep_ids = list(dict.fromkeys(keep_ids))
            if not keep_ids:
                conn.execute("DELETE FROM eh_plan")
                conn.execute("DELETE FROM eh_read")
                conn.execute("DELETE FROM eh_task")
            else:
                placeholders = ",".join("?" for _ in keep_ids)
                conn.execute(f"DELETE FROM eh_plan WHERE task_id NOT IN ({placeholders})", keep_ids)
                conn.execute(f"DELETE FROM eh_read WHERE task_id NOT IN ({placeholders})", keep_ids)
                conn.execute(f"DELETE FROM eh_task WHERE id NOT IN ({placeholders})", keep_ids)

    def _backfill_last_results(self) -> None:
        """新表首次上线时，从仍在保留期内的报告回填最后一次检测结果。"""
        with self._lock, self._conn() as conn:
            if int(conn.execute("SELECT COUNT(*) FROM eh_last_result").fetchone()[0]) > 0:
                return
            latest: dict[str, dict[str, Any]] = {}
            for rep in conn.execute(
                    "SELECT id,created_at,data FROM eh_report ORDER BY created_at ASC"):
                try:
                    d = json.loads(rep["data"] or "{}")
                except Exception:
                    continue
                for row in d.get("rows") or []:
                    if not isinstance(row, dict):
                        continue
                    uid = str(row.get("uid") or "").strip()
                    if len(uid) != 6:
                        continue
                    latest[uid] = {
                        "result": str(row.get("result") or ""),
                        "reason": str(row.get("reason") or ""),
                        "checked_at": float(d.get("endedAt") or rep["created_at"] or 0),
                        "report_id": str(rep["id"] or ""),
                    }
            for uid, row in latest.items():
                conn.execute(
                    "INSERT OR REPLACE INTO eh_last_result"
                    " (uid,result,reason,checked_at,report_id) VALUES (?,?,?,?,?)",
                    (uid, row["result"], row["reason"],
                     row["checked_at"], row["report_id"]))

    # ---- 设置 ----
    def get_settings(self) -> dict[str, Any]:
        with self._lock, self._conn() as conn:
            row = conn.execute("SELECT data FROM eh_settings WHERE id=1").fetchone()
        saved = json.loads(row["data"]) if row else {}
        return self._normalize_settings({**DEFAULT_SETTINGS, **(saved if isinstance(saved, dict) else {})})

    def _normalize_settings(self, raw: dict[str, Any]) -> dict[str, Any]:
        out = dict(DEFAULT_SETTINGS)
        query_link = str(raw.get("queryLink") or "").strip()
        if not query_link:
            query_link = DEFAULT_QUERY_LINK
        open_id = str(raw.get("openId") or "").strip()
        if query_link:
            parsed = mw.parse_open_id(query_link)
            if parsed:
                open_id = parsed
        out["queryLink"] = query_link[:600]
        out["openId"] = open_id[:128]
        mode = str(raw.get("mode") or "area").strip().lower()
        out["mode"] = mode if mode in ("area", "all") else "area"
        area_raw = raw.get("area") if isinstance(raw.get("area"), dict) else {}
        area: dict[str, list[int]] = {}
        allowed = {"1座": range(4, 25), "2座": range(4, 22)}
        for tower, floors in allowed.items():
            values = area_raw.get(tower)
            if values is None:  # 前端未传该楼栋时默认全选，避免误判成空选区
                area[tower] = list(floors)
                continue
            clean: list[int] = []
            for f in (values if isinstance(values, list) else []):
                try:
                    n = int(f)
                except (TypeError, ValueError):
                    continue
                if n in floors and n not in clean:
                    clean.append(n)
            area[tower] = sorted(clean)
        out["area"] = area
        out["areaRefreshDays"] = _float_at_least(raw.get("areaRefreshDays"),
                                                float(DEFAULT_SETTINGS["areaRefreshDays"])) or 1.0
        out["meterGapMinutes"] = _int_at_least(raw.get("meterGapMinutes"),
                                              int(DEFAULT_SETTINGS["meterGapMinutes"]))
        out["fullGapMinutes"] = _int_at_least(raw.get("fullGapMinutes"),
                                             int(DEFAULT_SETTINGS["fullGapMinutes"]))
        out["refreshCount"] = _int_at_least(raw.get("refreshCount"),
                                           int(DEFAULT_SETTINGS["refreshCount"]))
        out["singleFailLimit"] = _int_at_least(raw.get("singleFailLimit"),
                                              int(DEFAULT_SETTINGS["singleFailLimit"]))
        out["totalThreshold"] = _float_at_least(raw.get("totalThreshold"),
                                               float(DEFAULT_SETTINGS["totalThreshold"]))
        out["singleThreshold"] = _float_at_least(raw.get("singleThreshold"),
                                                 float(DEFAULT_SETTINGS["singleThreshold"]))
        return out

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        with self._lock:
            cur = self.get_settings()
            merged = {**cur, **payload}
            if isinstance(payload.get("area"), dict):
                merged["area"] = payload["area"]
            settings = self._normalize_settings(merged)
            with self._conn() as conn:
                conn.execute(
                    "INSERT INTO eh_settings (id,data) VALUES (1,?)"
                    " ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                    (json.dumps(settings, ensure_ascii=False),))
        return {"ok": True, "settings": settings}

    # ---- 任务读取 ----
    def _task(self) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT data FROM eh_task ORDER BY rowid DESC LIMIT 1").fetchone()
        if row is None:
            return None
        try:
            task = json.loads(row["data"])
        except Exception:
            return None
        return task if isinstance(task, dict) else None

    def _save_task(self, task: dict[str, Any]) -> None:
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO eh_task (id,data) VALUES (?,?)"
                " ON CONFLICT(id) DO UPDATE SET data=excluded.data",
                (str(task["id"]), json.dumps(task, ensure_ascii=False)))

    def _plan_count(self, task_id: str) -> tuple[int, int]:
        with self._conn() as conn:
            total = int(conn.execute(
                "SELECT COUNT(*) FROM eh_plan WHERE task_id=?", (task_id,)).fetchone()[0])
            done = int(conn.execute(
                "SELECT COUNT(*) FROM eh_plan WHERE task_id=? AND done=1",
                (task_id,)).fetchone()[0])
        return done, total

    # ---- 平台客户端 ----
    def _ensure_client(self, open_id: str) -> mw.MeterPlatformClient:
        if self._client is None:
            base = str((self.store.svc or {}).get("platform_base") or mw.DEFAULT_BASE)
            interval = float((self.store.svc or {}).get("request_interval_seconds", 1.5) or 1.5)
            self._client = mw.MeterPlatformClient(base=base, request_interval=max(1.0, interval))
        if open_id and open_id != self._client_open_id:
            self._wechat_id = ""
            self._client_open_id = open_id
        return self._client

    def _ensure_wechat(self, client: mw.MeterPlatformClient, open_id: str) -> str:
        if not open_id:
            raise mw.PlatformError("未配置检测专用公众号 openId")
        if not self._wechat_id:
            self._wechat_id = client.index_open_id(open_id)
        return self._wechat_id

    def _read_one(self, open_id: str, uid: str) -> dict[str, Any]:
        client = self._ensure_client(open_id)
        try:
            wid = self._ensure_wechat(client, open_id)
            return client.query_meter(wid, uid)
        except mw.PlatformMeterError:
            raise
        except mw.PlatformError:
            # 会话过期/网络抖动：只重建一次，避免把一次偶发网络错误算成 10 次失败。
            self._wechat_id = ""
            wid = self._ensure_wechat(client, open_id)
            return client.query_meter(wid, uid)

    # ---- 任务控制 ----
    def start(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        settings = self.get_settings()
        mode = str(payload.get("mode") or settings["mode"]).strip().lower()
        if mode not in ("area", "all"):
            return {"ok": False, "error": "bad_mode"}
        with self._lock:
            cur = self._task()
            if cur and cur.get("status") in ("running", "paused"):
                return {"ok": False, "error": "task_running", "task": self._task_summary(cur)}
            if not settings["openId"]:
                return {"ok": False, "error": "missing_open_id"}
            targets = self._targets_for_mode(mode, settings)
            if not targets:
                return {"ok": False, "error": "no_targets"}
            task_id = "eh-" + time.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3)
            now = time.time()
            task = {
                "id": task_id,
                "mode": mode,
                "status": "running",
                "createdAt": now,
                "startedAt": now,
                "endedAt": 0.0,
                "nextAt": now,
                "nextIndex": 0,
                "settings": settings,
                "total": len(targets),
                "currentUid": "",
                "currentRoom": "",
                "lastError": "",
                "lastReadAt": 0.0,
                "reportId": "",
            }
            with self._conn() as conn:
                # 旧任务的计划清掉，避免和新任务混在一起；读数保留给总库刷新记录。
                conn.execute("DELETE FROM eh_plan")
                for idx, target in enumerate(targets):
                    first_at = now
                    if mode == "area":
                        first_at = now + idx * settings["meterGapMinutes"] * 60
                    conn.execute(
                        "INSERT INTO eh_plan (task_id,uid,room,next_at,success,fail_streak,done,last_status)"
                        " VALUES (?,?,?,?,0,0,0,'')",
                        (task_id, target["uid"], target["room"], first_at))
            self._save_task(task)
        self._ensure_worker()
        return {"ok": True, "task": self._task_summary(task)}

    def _targets_for_mode(self, mode: str, settings: dict[str, Any]) -> list[dict[str, str]]:
        if mode == "area":
            floors_by_tower = settings.get("area") or {}
            out = []
            for row in iter_master_rows():
                tower, floor = row["tower"], row["floor"]
                if floor in (floors_by_tower.get(tower) or []):
                    out.append({"uid": row["uid"], "room": row["room"]})
            return out
        out = []
        q = ""
        offset = 0
        while True:
            res = self.library.search_master(limit=500, offset=offset)
            rows = res.get("rows") or []
            for row in rows:
                out.append({"uid": str(row.get("uid") or ""),
                            "room": str(row.get("room") or "")})
            if len(rows) < 500:
                break
            offset += 500
        return [r for r in out if r["uid"]]

    def pause(self) -> dict[str, Any]:
        with self._lock:
            task = self._task()
            if not task or task.get("status") != "running":
                return {"ok": False, "error": "not_running"}
            task["status"] = "paused"
            task["nextAt"] = 0
            self._save_task(task)
        return {"ok": True, "task": self._task_summary(task)}

    def resume(self) -> dict[str, Any]:
        with self._lock:
            task = self._task()
            if not task or task.get("status") != "paused":
                return {"ok": False, "error": "not_paused"}
            task["status"] = "running"
            task["nextAt"] = time.time()
            self._save_task(task)
        self._ensure_worker()
        return {"ok": True, "task": self._task_summary(task)}

    def stop(self) -> dict[str, Any]:
        with self._lock:
            task = self._task()
            if not task or task.get("status") not in ("running", "paused"):
                return {"ok": False, "error": "not_running"}
            task["status"] = "stopped"
            task["endedAt"] = time.time()
            task["nextAt"] = 0
            self._save_task(task)
            report = self._finalize(task, status="stopped")
        return {"ok": True, "task": self._task_summary(task), "report": report}

    # ---- worker ----
    def start_worker(self) -> None:
        self._ensure_worker()

    def _ensure_worker(self) -> None:
        if not self.run_worker:
            return
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="empty-house", daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        log.info("空房检测 worker 启动")
        while not self._stop.is_set():
            try:
                self._tick()
            except Exception:
                log.exception("空房检测 tick 异常")
            self._stop.wait(1.0)

    def _tick(self) -> None:
        with self._lock:
            task = self._task()
            if not task or task.get("status") != "running":
                return
            now = time.time()
            if float(task.get("nextAt") or 0) > now:
                return
            due = self._due_target(task)
            if due is None:
                self._complete(task)
                return
            self._execute(task, due)

    def _due_target(self, task: dict[str, Any]) -> dict[str, Any] | None:
        task_id = str(task["id"])
        mode = str(task.get("mode") or "area")
        with self._conn() as conn:
            if mode == "area":
                row = conn.execute(
                    "SELECT * FROM eh_plan WHERE task_id=? AND done=0 AND next_at<=?"
                    " ORDER BY next_at, uid LIMIT 1", (task_id, time.time())).fetchone()
                return dict(row) if row else None
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM eh_plan WHERE task_id=? AND done=0 ORDER BY uid", (task_id,))]
        if not rows:
            return None
        if not rows:
            return None
        idx = int(task.get("nextIndex") or 0) % len(rows)
        # nextIndex 按已排序 plan 的绝对位置存；重排后仍用 uid 定位，避免删除行错位。
        uid = str(task.get("nextUid") or "")
        current = next((r for r in rows if r["uid"] == uid), None)
        if current is None:
            current = rows[idx]
        return current

    def _execute(self, task: dict[str, Any], plan: dict[str, Any]) -> None:
        task_id = str(task["id"])
        uid = str(plan["uid"])
        room = str(plan.get("room") or "")
        settings = task.get("settings") if isinstance(task.get("settings"), dict) else {}
        open_id = str(settings.get("openId") or "")
        task["currentUid"] = uid
        task["currentRoom"] = room
        self._save_task(task)
        ok = False
        remain = total = 0.0
        status = ""
        error = ""
        try:
            data = self._read_one(open_id, uid)
            remain = mw.to_float(data.get("shengyu"), 0.0)
            total = mw.to_float(data.get("leiji"), 0.0)
            status = str(data.get("zhuangtai") or "")
            ok = True
        except Exception as exc:
            error = str(exc)[:300]
            status = "读取失败"
        now = time.time()
        with self._lock:
            with self._conn() as conn:
                conn.execute(
                    "INSERT INTO eh_read (task_id,uid,ts,remain,total,status,error)"
                    " VALUES (?,?,?,?,?,?,?)",
                    (task_id, uid, now, remain, total, status if ok else "读取失败", error))
            if ok:
                success = int(plan.get("success") or 0) + 1
                fail_streak = 0
                done = success >= int(settings.get("refreshCount") or 3)
                mode = str(task.get("mode") or "area")
                if mode == "area":
                    next_at = now + max(1.0, float(settings.get("areaRefreshDays") or 2)) * 86400
                else:
                    next_at = now + int(settings.get("fullGapMinutes") or 1) * 60
                with self._conn() as conn:
                    conn.execute(
                        "UPDATE eh_plan SET next_at=?,success=?,fail_streak=?,done=?,last_status=?"
                        " WHERE task_id=? AND uid=?",
                        (next_at, success, fail_streak, 1 if done else 0, status, task_id, uid))
                task["lastReadAt"] = now
                task["lastError"] = ""
                if mode == "all":
                    self._advance_full(task)
            else:
                fail_streak = int(plan.get("fail_streak") or 0) + 1
                done = fail_streak >= int(settings.get("singleFailLimit") or 10)
                mode = str(task.get("mode") or "area")
                next_at = now + (
                    int(settings.get("meterGapMinutes") or 3) * 60 if mode == "area"
                    else int(settings.get("fullGapMinutes") or 1) * 60)
                with self._conn() as conn:
                    conn.execute(
                        "UPDATE eh_plan SET next_at=?,fail_streak=?,done=?,last_status=?"
                        " WHERE task_id=? AND uid=?",
                        (next_at, fail_streak, 1 if done else 0, "读取失败", task_id, uid))
                task["lastError"] = error
                if mode == "all" and done:
                    self._advance_full(task)
            task["nextAt"] = self._next_task_at(task_id, str(task.get("mode") or "area"))
            self._save_task(task)
            total_done, _ = self._plan_count(task_id)
            if total_done >= int(task.get("total") or 0):
                self._complete(task)

    def _advance_full(self, task: dict[str, Any]) -> None:
        task_id = str(task["id"])
        with self._conn() as conn:
            uids = [str(r["uid"]) for r in conn.execute(
                "SELECT uid FROM eh_plan WHERE task_id=? AND done=0 ORDER BY uid", (task_id,))]
        if not uids:
            task["nextUid"] = ""
            task["nextIndex"] = 0
            return
        cur = str(task.get("currentUid") or "")
        if cur in uids:
            idx = uids.index(cur)
            task["nextUid"] = uids[(idx + 1) % len(uids)]
        else:
            task["nextUid"] = uids[0]

    def _next_task_at(self, task_id: str, mode: str) -> float:
        with self._conn() as conn:
            if mode == "area":
                row = conn.execute(
                    "SELECT MIN(next_at) AS t FROM eh_plan WHERE task_id=? AND done=0",
                    (task_id,)).fetchone()
                return float(row["t"] or 0.0) if row else 0.0
        task = self._task() or {}
        return time.time() + int((task.get("settings") or {}).get("fullGapMinutes") or 1) * 60

    def _complete(self, task: dict[str, Any]) -> None:
        if task.get("status") not in ("running", "paused"):
            return
        task["status"] = "completed"
        task["endedAt"] = time.time()
        task["nextAt"] = 0
        self._save_task(task)
        report = self._finalize(task, status="completed")
        if report and callable(self.notify_admins):
            try:
                self.notify_admins(
                    "空房检测完成",
                    f"任务 {task['id']} 已完成：疑似空房 {report['summary'].get('empty', 0)} 间，"
                    f"有人居住 {report['summary'].get('occupied', 0)} 间，"
                    f"数据不足 {report['summary'].get('insufficient', 0)} 间。请到后台查看报告。",
                    event="empty_report",
                )
            except Exception:
                log.exception("空房检测完成通知失败")

    # ---- 报告 ----
    def _finalize(self, task: dict[str, Any], status: str) -> dict[str, Any] | None:
        task_id = str(task["id"])
        settings = task.get("settings") if isinstance(task.get("settings"), dict) else {}
        total_threshold = float(settings.get("totalThreshold") or 5)
        single_threshold = float(settings.get("singleThreshold") or 1)
        rows: list[dict[str, Any]] = []
        summary = {"empty": 0, "occupied": 0, "insufficient": 0, "failed": 0, "total": 0}
        with self._conn() as conn:
            plans = [dict(r) for r in conn.execute(
                "SELECT * FROM eh_plan WHERE task_id=? ORDER BY uid", (task_id,))]
        for plan in plans:
            uid = str(plan["uid"])
            with self._conn() as conn:
                reads = [dict(r) for r in conn.execute(
                    "SELECT ts,remain,total,status,error FROM eh_read"
                    " WHERE task_id=? AND uid=? ORDER BY ts", (task_id, uid))]
            good = [r for r in reads if r["status"] != "读取失败"]
            if not good:
                result, reason = "读取失败", (reads[-1]["error"] if reads else "没有成功读数")
                summary["failed"] += 1
            elif len(good) < 2:
                result, reason = "数据不足", f"仅成功 {len(good)} 次，不足以判断"
                summary["insufficient"] += 1
            else:
                first = float(good[0]["total"] or 0)
                last = float(good[-1]["total"] or 0)
                delta = last - first
                diffs = [float(good[i]["total"] or 0) - float(good[i - 1]["total"] or 0)
                         for i in range(1, len(good))]
                max_diff = max(diffs) if diffs else 0.0
                if delta < -0.01:
                    result = "数据不足"
                    reason = f"累计电量从 {first:g} 降到 {last:g}，读数异常"
                    summary["insufficient"] += 1
                elif delta >= total_threshold or max_diff >= single_threshold:
                    result = "有人居住"
                    reason = (f"累计用电 {delta:.2f} 度（阈值 {total_threshold:g}）；"
                              f"单次最大 {max_diff:.2f} 度（阈值 {single_threshold:g}）")
                    summary["occupied"] += 1
                else:
                    result = "疑似空房"
                    reason = (f"累计用电 {delta:.2f} 度 < {total_threshold:g}；"
                              f"单次最大 {max_diff:.2f} 度 < {single_threshold:g}")
                    summary["empty"] += 1
            rows.append({
                "uid": uid, "room": str(plan["room"] or ""),
                "result": result, "reason": reason,
                "success": int(plan.get("success") or 0),
                "failStreak": int(plan.get("fail_streak") or 0),
                "done": bool(plan.get("done")),
                "reads": [{"t": float(r["ts"]), "remain": float(r["remain"] or 0),
                          "total": float(r["total"] or 0), "status": r["status"],
                          "error": str(r["error"] or "")} for r in reads],
            })
        summary["total"] = len(rows)
        report_id = "r-" + time.strftime("%Y%m%d%H%M%S") + "-" + secrets.token_hex(3)
        ended_at = float(task.get("endedAt") or time.time())
        report = {
            "id": report_id, "taskId": task_id,
            "mode": str(task.get("mode") or ""),
            "modeName": "指定区域轮询" if task.get("mode") == "area" else "全库轮询",
            "status": status,
            "startedAt": float(task.get("startedAt") or 0),
            "endedAt": ended_at,
            "settings": settings,
            "summary": summary,
            "rows": rows,
        }
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO eh_report (id,task_id,created_at,data)"
                " VALUES (?,?,?,?)",
                (report_id, task_id, time.time(), json.dumps(report, ensure_ascii=False)))
            conn.execute("DELETE FROM eh_report WHERE created_at < ?",
                         (time.time() - REPORT_KEEP_SECONDS,))
            # 最后一次检测结果独立保留，总库直接读这一张表。
            for row in rows:
                conn.execute(
                    "INSERT INTO eh_last_result (uid,result,reason,checked_at,report_id)"
                    " VALUES (?,?,?,?,?) ON CONFLICT(uid) DO UPDATE SET"
                    " result=excluded.result,reason=excluded.reason,"
                    " checked_at=excluded.checked_at,report_id=excluded.report_id"
                    " WHERE excluded.checked_at >= eh_last_result.checked_at",
                    (str(row.get("uid") or ""), str(row.get("result") or ""),
                     str(row.get("reason") or ""), ended_at, report_id))
        task["reportId"] = report_id
        self._save_task(task)
        return report

    # ---- 后台查询 ----
    def _task_summary(self, task: dict[str, Any] | None = None) -> dict[str, Any] | None:
        task = task if task is not None else self._task()
        if not task:
            return None
        done, total = self._plan_count(str(task["id"]))
        rows = []
        with self._conn() as conn:
            for r in conn.execute(
                    "SELECT uid,room,success,fail_streak,done,next_at,last_status"
                    " FROM eh_plan WHERE task_id=? ORDER BY next_at, uid LIMIT 8",
                    (str(task["id"]),)):
                rows.append({"uid": r["uid"], "room": r["room"], "success": r["success"],
                             "failStreak": r["fail_streak"], "done": bool(r["done"]),
                             "nextAt": float(r["next_at"] or 0),
                             "lastStatus": r["last_status"]})
        return {
            "id": task["id"], "mode": task["mode"], "modeName": "指定区域轮询" if task["mode"] == "area" else "全库轮询",
            "status": task["status"], "startedAt": task["startedAt"],
            "endedAt": task["endedAt"], "nextAt": task.get("nextAt"),
            "total": total, "done": done, "pending": max(0, total - done),
            "currentUid": task.get("currentUid"), "currentRoom": task.get("currentRoom"),
            "lastError": task.get("lastError"), "reportId": task.get("reportId"),
            "nextItems": rows,
        }

    def status(self, report_limit: int = 10) -> dict[str, Any]:
        # 报告只保留最近 30 天；即使服务长期不重启，打开后台时也会顺手清理过期报告。
        self._cleanup_reports()
        reports = []
        with self._conn() as conn:
            for r in conn.execute(
                    "SELECT id,task_id,created_at,data FROM eh_report"
                    " ORDER BY created_at DESC LIMIT ?", (max(1, min(int(report_limit or 10), 50)),)):
                try:
                    d = json.loads(r["data"])
                except Exception:
                    continue
                reports.append({"id": r["id"], "taskId": r["task_id"],
                                "createdAt": float(r["created_at"] or 0),
                                "mode": d.get("mode"), "status": d.get("status"),
                                "summary": d.get("summary")})
        return {"ok": True, "settings": self.get_settings(),
                "task": self._task_summary(), "reports": reports}

    def report(self, report_id: str) -> dict[str, Any]:
        rid = str(report_id or "").strip()
        if not rid:
            return {"ok": False, "error": "bad_id"}
        with self._conn() as conn:
            row = conn.execute("SELECT data FROM eh_report WHERE id=?", (rid,)).fetchone()
        if row is None:
            return {"ok": False, "error": "report_not_found"}
        return {"ok": True, "report": json.loads(row["data"])}

    def last_results_map(self) -> dict[str, dict[str, Any]]:
        """总库“最后检测结果”列：每块表最后一次空房检测结果。"""
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT uid,result,reason,checked_at,report_id FROM eh_last_result").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            ts = float(r["checked_at"] or 0)
            out[str(r["uid"])] = {
                "result": str(r["result"] or ""),
                "reason": str(r["reason"] or ""),
                "checkedAt": ts,
                "checkedAtText": _now_iso(ts) if ts > 0 else "",
                "reportId": str(r["report_id"] or ""),
            }
        return out

    def snapshot_map(self) -> dict[str, dict[str, Any]]:
        """总库状态列：每块表在所有任务里最后一次成功读数。"""
        out: dict[str, dict[str, Any]] = {}
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT uid,ts,remain,total,status FROM eh_read"
                " WHERE status <> '读取失败' ORDER BY ts").fetchall()
        for r in rows:
            uid = str(r["uid"])
            ts = float(r["ts"] or 0)
            out[uid] = {"ts": ts, "lastReadAt": _now_iso(ts),
                        "status": str(r["status"] or "合闸"),
                        "remain": float(r["remain"] or 0),
                        "total": float(r["total"] or 0)}
        return out

    def history_for(self, uid: str) -> list[dict[str, float]]:
        uid = str(uid or "").strip()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT ts,remain,total FROM eh_read WHERE uid=? AND status <> '读取失败'"
                " ORDER BY ts DESC LIMIT 200", (uid,)).fetchall()
        return [{"t": float(r["ts"]), "s": float(r["remain"] or 0),
                 "l": float(r["total"] or 0)} for r in reversed(rows)]
