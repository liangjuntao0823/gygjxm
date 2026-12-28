#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""电表总库 + 充值记录 + 定向推送（meter_library）。

职责边界：
- 总库只按户号规则生成，1782 块表，不依赖机器人实际绑定了多少表；
- 机器人插件捕获到“充值成功通知”后调用 /api/robot/recharge/report，
  这里负责入库、按订单号去重、按服务器电表轮询登记关系找用户；
- 推送完全复用 notify-hub 的现有通道规则（channels=None），不新增通道、
  不新增订阅开关；同一块表多人登记就推多人。

数据库放在服务器 /opt/meter-watch/meter_library.db，不写代码仓库。
"""

from __future__ import annotations

import json
import logging
import secrets
import sqlite3
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

from meter_room import (MASTER_ROW_COUNT, TOWER_NAMES, _rule_parts,
                        format_uid_room, iter_master_rows)

def _now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())


def _as_float(v: Any, default: float = 0.0) -> float:
    try:
        return float(str(v).strip())
    except (TypeError, ValueError):
        return default


DEFAULT_MASTER_LINK = "http://wy.mlh-china.com/electricmeter/?openId=oSLw0uB3aiThpbMIRO6Jgs93oeeE"

_SOURCE_NAMES = {
    "plugin": "机器人",
    "admin-manual": "后台补录",
    "admin-sim": "后台模拟",
    "manual": "后台补录",
}


def _source_name(source: Any) -> str:
    raw = str(source or "").strip()
    return _SOURCE_NAMES.get(raw, raw or "未知")


def _parse_day(value: Any):
    text = str(value or "").strip()
    try:
        return time.strptime(text, "%Y-%m-%d")
    except (TypeError, ValueError):
        return None


class MeterLibrary:
    def __init__(self, db_path: str | Path, store: Any, hub: Any,
                 platform_factory: Any = None) -> None:
        self.path = Path(db_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.store = store
        self.hub = hub
        self._platform_factory = platform_factory
        self._lock = threading.RLock()
        self._init_db()
        self.seed_master()

    # ---- 数据库 ----
    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS meter_master (
                    uid TEXT PRIMARY KEY,
                    tower TEXT NOT NULL,
                    floor INTEGER NOT NULL,
                    room_seq TEXT NOT NULL,
                    room TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    in_rule INTEGER NOT NULL DEFAULT 1,
                    bound INTEGER NOT NULL DEFAULT 0,
                    bind_checked_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_master_room ON meter_master(room);
                CREATE INDEX IF NOT EXISTS idx_master_tower_floor ON meter_master(tower, floor);

                -- 手动删除规则内户号后留墓碑，服务重启 seed_master 不会又把它加回来。
                CREATE TABLE IF NOT EXISTS meter_master_tombstone (
                    uid TEXT PRIMARY KEY,
                    deleted_at REAL NOT NULL
                );

                -- 总库配置：目前只保存“总库配置链接”，后续换数据源从这里切换。
                CREATE TABLE IF NOT EXISTS meter_library_config (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    data TEXT NOT NULL DEFAULT '{}',
                    updated_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS meter_recharge (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    uid TEXT NOT NULL,
                    room TEXT NOT NULL DEFAULT '',
                    amount REAL NOT NULL DEFAULT 0,
                    order_no TEXT NOT NULL UNIQUE,
                    paid_at TEXT NOT NULL DEFAULT '',
                    captured_at TEXT NOT NULL DEFAULT '',
                    raw TEXT NOT NULL DEFAULT '',
                    source TEXT NOT NULL DEFAULT 'plugin',
                    parse_status TEXT NOT NULL DEFAULT 'ok',
                    is_test INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_recharge_uid ON meter_recharge(uid);
                CREATE INDEX IF NOT EXISTS idx_recharge_created ON meter_recharge(created_at DESC);

                CREATE TABLE IF NOT EXISTS recharge_push (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    recharge_id INTEGER NOT NULL,
                    user_token TEXT NOT NULL,
                    channel TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    reason TEXT NOT NULL DEFAULT '',
                    sent_at REAL NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    UNIQUE(recharge_id, user_token)
                );
                CREATE INDEX IF NOT EXISTS idx_push_recharge ON recharge_push(recharge_id);

                CREATE TABLE IF NOT EXISTS robot_recharge_state (
                    id INTEGER PRIMARY KEY CHECK (id=1),
                    last_seen_at REAL NOT NULL DEFAULT 0,
                    last_seen_text TEXT NOT NULL DEFAULT '',
                    last_capture_at REAL NOT NULL DEFAULT 0,
                    last_capture_text TEXT NOT NULL DEFAULT '',
                    last_error TEXT NOT NULL DEFAULT ''
                );
                INSERT OR IGNORE INTO robot_recharge_state (id) VALUES (1);
                """
            )
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(meter_master)")}
            if "bound" not in cols:
                conn.execute("ALTER TABLE meter_master ADD COLUMN bound INTEGER NOT NULL DEFAULT 0")
            if "bind_checked_at" not in cols:
                conn.execute("ALTER TABLE meter_master ADD COLUMN bind_checked_at REAL NOT NULL DEFAULT 0")

    def seed_master(self) -> dict[str, Any]:
        """确保固定底表存在：只补缺失，不复活已删除户号；1座8/18楼整层移除。

        总库底表永远保留，不再按公众号绑定数重建。公众号绑定只更新
        meter_master.bound 状态，因此换链接不会丢总库、充值历史也不受影响。
        """
        with self._lock, self._conn() as conn:
            # 用户定稿的底表范围：1座8楼、18楼整层退出总库。
            conn.execute(
                "DELETE FROM meter_master WHERE tower=? AND floor IN (8,18)",
                (TOWER_NAMES["01"],),
            )
            existing = {r["uid"] for r in conn.execute("SELECT uid FROM meter_master")}
            inserted = 0
            now = time.time()
            for row in iter_master_rows():
                if row["uid"] in existing:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO meter_master"
                    " (uid,tower,floor,room_seq,room,note,in_rule,bound,bind_checked_at,created_at)"
                    " VALUES (?,?,?,?,?,?,?,0,0,?)",
                    (row["uid"], row["tower"], row["floor"], row["roomSeq"],
                     row["room"], row["note"], 1, now),
                )
                inserted += 1
            # 规则收缩只清理规则行；底表本身不再支持手工删除，因此没有墓碑逻辑。
            valid = {r["uid"] for r in iter_master_rows()}
            stale = [r["uid"] for r in conn.execute(
                "SELECT uid FROM meter_master WHERE in_rule=1")
                     if r["uid"] not in valid]
            for uid in stale:
                conn.execute("DELETE FROM meter_master WHERE uid=?", (uid,))
            count = int(conn.execute("SELECT COUNT(*) FROM meter_master").fetchone()[0])
        return {"ok": True, "count": count, "inserted": inserted,
                "expected": MASTER_ROW_COUNT, "removed": len(stale)}

    # ---- 总库查询 ----
    def master_summary(self) -> dict[str, Any]:
        with self._conn() as conn:
            count = int(conn.execute("SELECT COUNT(*) FROM meter_master").fetchone()[0])
            towers = {r["tower"]: int(r["n"]) for r in conn.execute(
                "SELECT tower, COUNT(*) AS n FROM meter_master GROUP BY tower")}
            special = int(conn.execute(
                "SELECT COUNT(*) FROM meter_master WHERE note<>''").fetchone()[0])
            bound = int(conn.execute(
                "SELECT COUNT(*) FROM meter_master WHERE bound=1").fetchone()[0])
            checked = float(conn.execute(
                "SELECT COALESCE(MAX(bind_checked_at),0) FROM meter_master").fetchone()[0])
        cfg = self.master_config()
        return {"count": count, "expected": MASTER_ROW_COUNT,
                "towers": towers, "special": special,
                "bound": bound, "unbound": max(0, count - bound),
                "bindCheckedAt": checked,
                "linkSyncedAt": float(cfg.get("linkSyncedAt") or 0.0),
                "linkCount": int(cfg.get("linkCount") or 0),
                "boundCount": int(cfg.get("boundCount") or 0),
                "unboundCount": int(cfg.get("unboundCount") or 0),
                "ignoredCount": int(cfg.get("ignoredCount") or 0)}

    def master_floor_pages(self) -> list[dict[str, Any]]:
        """总库浏览分页：一页一层楼，按座号/楼层自然排序。"""
        with self._conn() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT tower,floor,COUNT(*) AS count FROM meter_master"
                " GROUP BY tower,floor ORDER BY"
                " CASE tower WHEN '1座' THEN 1 WHEN '2座' THEN 2 ELSE 3 END, floor")]
        pages = []
        for r in rows:
            pages.append({"tower": str(r["tower"]), "floor": int(r["floor"]),
                          "count": int(r["count"]),
                          "label": f"{r['tower']}{int(r['floor'])}楼"})
        return pages

    def _clean_uids(self, uids: list[str]) -> tuple[list[str], list[str]]:
        cleaned: list[str] = []
        invalid: list[str] = []
        for item in uids or []:
            uid = "".join(ch for ch in str(item or "") if ch.isdigit())[:6]
            if len(uid) == 6:
                if uid not in cleaned:
                    cleaned.append(uid)
            elif str(item or "").strip() and str(item).strip() not in invalid:
                invalid.append(str(item).strip())
        return cleaned, invalid

    def add_master(self, uids: list[str]) -> dict[str, Any]:
        """把底表内户号单向绑定到当前公众号查询链接，不再新增/恢复总库行。"""
        cleaned, invalid = self._clean_uids(uids)
        if not cleaned:
            return {"ok": True, "bound": 0, "already": 0, "failed": [],
                    "invalid": invalid, "notInBase": [], "added": 0}
        with self._conn() as conn:
            base = {r["uid"] for r in conn.execute(
                "SELECT uid FROM meter_master")}
        not_in_base = [uid for uid in cleaned if uid not in base]
        targets = [uid for uid in cleaned if uid in base]
        if not targets:
            return {"ok": True, "bound": 0, "already": 0, "failed": [],
                    "invalid": invalid, "notInBase": not_in_base, "added": 0,
                    "message": "户号不在固定底表内；底表不再新增，仅能绑定已有户号"}
        try:
            client, wechat_id, items = self._master_binding_context()
        except Exception as exc:
            return {"ok": False, "error": "bind_failed", "detail": str(exc),
                    "bound": 0, "already": 0,
                    "failed": [{"uid": uid, "error": str(exc)} for uid in targets],
                    "invalid": invalid, "notInBase": not_in_base, "added": 0}
        bind_by_uid = {row["uid"]: str(row.get("bindId") or "") for row in items}
        now = time.time()
        bound_n = 0
        already_n = 0
        failed: list[dict[str, str]] = []
        with self._lock, self._conn() as conn:
            for uid in targets:
                if bind_by_uid.get(uid):
                    conn.execute(
                        "UPDATE meter_master SET bound=1,bind_checked_at=? WHERE uid=?",
                        (now, uid))
                    already_n += 1
                    continue
                try:
                    status = client.bind_meter(wechat_id, uid)
                except Exception as exc:
                    logging.warning("一键绑定公众号失败 uid=%s: %s", uid, exc)
                    failed.append({"uid": uid, "error": str(exc)})
                    conn.execute(
                        "UPDATE meter_master SET bind_checked_at=? WHERE uid=?",
                        (now, uid))
                    continue
                conn.execute(
                    "UPDATE meter_master SET bound=1,bind_checked_at=? WHERE uid=?",
                    (now, uid))
                if status == "already":
                    already_n += 1
                else:
                    bound_n += 1
            # 本次没点到的底表户号不强行改成未绑定，保留上次同步状态。
        return {"ok": True, "bound": bound_n, "already": already_n,
                "failed": failed, "invalid": invalid, "notInBase": not_in_base,
                "added": bound_n, "uids": targets}

    def _master_platform_client_for_link(self, link: str):
        parsed = urllib.parse.urlparse(str(link or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("总库链接格式不正确")
        from meter_watch import MeterPlatformClient, parse_open_id
        open_id = parse_open_id(str(link or "").strip())
        if not open_id:
            raise ValueError("总库链接缺少 openId")
        base = f"{parsed.scheme}://{parsed.netloc}"
        if self._platform_factory is not None:
            client = self._platform_factory(base)
        else:
            client = MeterPlatformClient(base=base)
        return client, open_id

    def _master_platform_client(self):
        """按当前总库链接创建只读平台客户端，并解析出公众号 openId/base。"""
        return self._master_platform_client_for_link(
            str(self.master_config().get("masterLink") or "").strip())

    def _master_binding_context(self):
        client, open_id = self._master_platform_client()
        wechat_id = client.index_open_id(open_id)
        items = client.fetch_binding_items(wechat_id)
        return client, wechat_id, items

    def delete_master(self, uids: list[str]) -> dict[str, Any]:
        """单向解绑当前公众号查询链接，不删除总库底表行、不写墓碑。

        充值历史、电表值守登记、底表行全部保留；解绑失败则保持已绑定状态。
        """
        cleaned, invalid = self._clean_uids(uids)
        if not cleaned:
            return {"ok": True, "removed": 0, "unbound": 0, "notBound": 0,
                    "failed": [], "uids": [], "invalid": invalid}
        try:
            client, wechat_id, items = self._master_binding_context()
        except Exception as exc:
            return {"ok": False, "error": "unbind_failed", "detail": str(exc),
                    "removed": 0, "unbound": 0, "notBound": 0,
                    "failed": [{"uid": uid, "error": str(exc)} for uid in cleaned],
                    "uids": [], "invalid": invalid}
        bind_by_uid = {row["uid"]: str(row.get("bindId") or "") for row in items}
        now = time.time()
        unbound_n = 0
        not_bound_n = 0
        succeeded: list[str] = []
        failed: list[dict[str, str]] = []
        with self._lock, self._conn() as conn:
            alive = {r["uid"] for r in conn.execute("SELECT uid FROM meter_master")}
            for uid in cleaned:
                if uid not in alive:
                    invalid.append(uid)
                    continue
                bind_id = bind_by_uid.get(uid) or ""
                if bind_id:
                    try:
                        client.unbind_meter(wechat_id, bind_id, uid)
                    except Exception as exc:
                        logging.warning("总库解绑公众号失败 uid=%s: %s", uid, exc)
                        failed.append({"uid": uid, "error": str(exc)})
                        conn.execute(
                            "UPDATE meter_master SET bind_checked_at=? WHERE uid=?",
                            (now, uid))
                        continue
                    conn.execute(
                        "UPDATE meter_master SET bound=0,bind_checked_at=? WHERE uid=?",
                        (now, uid))
                    unbound_n += 1
                else:
                    conn.execute(
                        "UPDATE meter_master SET bound=0,bind_checked_at=? WHERE uid=?",
                        (now, uid))
                    not_bound_n += 1
                succeeded.append(uid)
        return {"ok": True, "removed": 0, "unbound": unbound_n,
                "notBound": not_bound_n, "failed": failed, "uids": succeeded,
                "invalid": invalid}

    def _read_config_data(self) -> tuple[dict[str, Any], float]:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT data,updated_at FROM meter_library_config WHERE id=1").fetchone()
        data: dict[str, Any] = {}
        if row:
            try:
                data = json.loads(row["data"] or "{}")
            except (TypeError, ValueError):
                data = {}
        return (data if isinstance(data, dict) else {}), (float(row["updated_at"] or 0) if row else 0.0)

    def _write_config_data(self, data: dict[str, Any], now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO meter_library_config(id,data,updated_at) VALUES (1,?,?)"
                " ON CONFLICT(id) DO UPDATE SET data=excluded.data,"
                " updated_at=excluded.updated_at",
                (json.dumps(data, ensure_ascii=False), now))

    def master_config(self) -> dict[str, Any]:
        data, updated = self._read_config_data()
        link = str(data.get("masterLink") or "").strip() or DEFAULT_MASTER_LINK
        return {"ok": True, "masterLink": link,
                # 保留字段兼容旧页面；底表已固定，不再用这个标志跳过 seed。
                "linkAuthoritative": False,
                "linkSyncedAt": float(data.get("linkSyncedAt") or 0.0),
                "linkCount": int(data.get("linkCount") or 0),
                "boundCount": int(data.get("boundCount") or 0),
                "unboundCount": int(data.get("unboundCount") or 0),
                "ignoredCount": int(data.get("ignoredCount") or 0),
                "updatedAt": updated}

    def _apply_binding_status(self, items: list[dict[str, str]]) -> dict[str, Any]:
        """只更新底表 bound 状态，绝不删除底表行。"""
        with self._conn() as conn:
            base_count = int(conn.execute("SELECT COUNT(*) FROM meter_master").fetchone()[0])
            base_uids = {r["uid"] for r in conn.execute("SELECT uid FROM meter_master")}
        seen: set[str] = set()
        bound_uids: list[str] = []
        ignored: list[str] = []
        invalid: list[str] = []
        for item in items or []:
            raw = str(item.get("uid") or "").strip()
            uid = "".join(ch for ch in raw if ch.isdigit())[:6]
            if len(uid) != 6:
                if raw:
                    invalid.append(raw)
                continue
            if uid in seen:
                continue
            seen.add(uid)
            if uid in base_uids:
                bound_uids.append(uid)
            else:
                ignored.append(uid)
        now = time.time()
        with self._lock, self._conn() as conn:
            conn.execute("UPDATE meter_master SET bound=0,bind_checked_at=?", (now,))
            if bound_uids:
                placeholders = ",".join("?" for _ in bound_uids)
                conn.execute(
                    f"UPDATE meter_master SET bound=1,bind_checked_at=? WHERE uid IN ({placeholders})",
                    [now] + bound_uids)
        return {"count": len(bound_uids), "total": base_count,
                "bound": len(bound_uids), "unbound": max(0, base_count - len(bound_uids)),
                "ignored": len(ignored), "invalid": invalid,
                "notInBase": ignored, "checkedAt": now}

    def _sync_link_bindings(self, link: str) -> dict[str, Any]:
        client, open_id = self._master_platform_client_for_link(link)
        wechat_id = client.index_open_id(open_id)
        items = client.fetch_binding_items(wechat_id)
        if not items:
            raise ValueError("查询链接没有绑定电表，未更新底表绑定状态")
        return self._apply_binding_status(items)

    def set_master_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        """保存总库链接，并立即把新链接绑定情况同步到底表状态；不重建/不删底表。"""
        payload = payload if isinstance(payload, dict) else {}
        link = str(payload.get("masterLink") or "").strip()
        if not (link.startswith("http://") or link.startswith("https://")):
            return {"ok": False, "error": "bad_master_link"}
        if len(link) > 2000:
            return {"ok": False, "error": "master_link_too_long"}
        old_data, _ = self._read_config_data()
        old_link = str(old_data.get("masterLink") or "").strip() or DEFAULT_MASTER_LINK
        try:
            sync = self._sync_link_bindings(link)
        except Exception as exc:
            logging.warning("总库链接同步失败 link=%s: %s", link, exc)
            return {"ok": False, "error": "master_link_sync_failed",
                    "detail": str(exc), "masterLink": old_link}
        now = time.time()
        self._write_config_data({
            "masterLink": link,
            "linkSyncedAt": now,
            "linkCount": int(sync["count"]),
            "boundCount": int(sync["bound"]),
            "unboundCount": int(sync["unbound"]),
            "ignoredCount": int(sync["ignored"]),
        }, now)
        return {"ok": True, "masterLink": link, "oldMasterLink": old_link,
                "updatedAt": now, "sync": sync,
                "message": f"已同步公众号绑定 {sync['count']} 块；底表 {sync['total']} 块保持不变"}

    def sync_master_bindings(self) -> dict[str, Any]:
        """手动同步当前已保存链接：只刷新绑定状态，不换链接、不删底表。"""
        cfg = self.master_config()
        link = str(cfg.get("masterLink") or "").strip()
        try:
            sync = self._sync_link_bindings(link)
        except Exception as exc:
            logging.warning("手动同步总库绑定状态失败 link=%s: %s", link, exc)
            return {"ok": False, "error": "master_link_sync_failed",
                    "detail": str(exc), "masterLink": link}
        now = time.time()
        data, _ = self._read_config_data()
        data.update({
            "masterLink": link,
            "linkSyncedAt": now,
            "linkCount": int(sync["count"]),
            "boundCount": int(sync["bound"]),
            "unboundCount": int(sync["unbound"]),
            "ignoredCount": int(sync["ignored"]),
        })
        self._write_config_data(data, now)
        return {"ok": True, "masterLink": link, "sync": sync,
                "message": f"已同步 {sync['count']} 块绑定，未绑定 {sync['unbound']} 块"}

    def search_master(self, q: str = "", tower: str = "", floor: str = "",
                      limit: int = 80, offset: int = 0,
                      page: int = 0, bind_filter: str = "") -> dict[str, Any]:
        limit = max(1, min(int(limit or 80), 500))
        offset = max(0, int(offset or 0))
        q = str(q or "").strip()
        tower = str(tower or "").strip()
        floor_text = str(floor or "").strip()
        bind_filter = str(bind_filter or "").strip().lower()
        # 无搜索/筛选时按“一层楼一页”浏览；搜索、未绑定筛选时走普通列表。
        browse = bool(page and not q and not bind_filter
                      and tower not in ("1座", "2座") and not floor_text)
        pages: list[dict[str, Any]] = []
        current: dict[str, Any] | None = None
        if browse:
            pages = self.master_floor_pages()
            if pages:
                page = max(1, min(int(page), len(pages)))
                current = pages[page - 1]
                tower, floor_text = current["tower"], str(current["floor"])
            else:
                page = 1
        where: list[str] = []
        args: list[Any] = []
        if q:
            where.append("(uid LIKE ? OR room LIKE ?)")
            args.extend([f"%{q}%", f"%{q}%"])
        if tower in ("1座", "2座"):
            where.append("tower=?")
            args.append(tower)
        if floor_text.isdigit():
            where.append("floor=?")
            args.append(int(floor_text))
        if bind_filter == "unbound":
            where.append("bound=0")
        elif bind_filter == "bound":
            where.append("bound=1")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._conn() as conn:
            total = int(conn.execute(
                f"SELECT COUNT(*) FROM meter_master{clause}", args).fetchone()[0])
            rows = [dict(r) for r in conn.execute(
                f"SELECT uid,tower,floor,room_seq AS roomSeq,room,note,"
                f"in_rule AS inRule,bound,bind_checked_at AS bindCheckedAt"
                f" FROM meter_master{clause}"
                f" ORDER BY tower,floor,room_seq,uid LIMIT ? OFFSET ?", args + [limit, offset])]
        return {"ok": True, "total": total, "limit": limit, "offset": offset,
                "rows": rows, "page": page,
                "pageCount": len(pages) if browse else 0,
                "floorPages": pages if browse else [],
                "currentFloor": current,
                "bindFilter": bind_filter}

    # ---- 机器人心跳 ----
    def heartbeat(self, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        now = time.time()
        text = json.dumps(payload, ensure_ascii=False)[:200]
        with self._lock, self._conn() as conn:
            conn.execute(
                "INSERT INTO robot_recharge_state (id,last_seen_at,last_seen_text)"
                " VALUES (1,?,?) ON CONFLICT(id) DO UPDATE SET"
                " last_seen_at=excluded.last_seen_at,last_seen_text=excluded.last_seen_text",
                (now, text))
        return {"ok": True, "lastSeenAt": now}

    def heartbeat_state(self) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM robot_recharge_state WHERE id=1").fetchone()
        if row is None:
            return {"lastSeenAt": 0, "lastCaptureAt": 0, "lastError": ""}
        return {"lastSeenAt": float(row["last_seen_at"] or 0),
                "lastCaptureAt": float(row["last_capture_at"] or 0),
                "lastError": str(row["last_error"] or "")}

    # ---- 充值入库 ----
    def report(self, payload: dict[str, Any], source: str = "plugin",
               push: bool = True) -> dict[str, Any]:
        if not isinstance(payload, dict):
            return {"ok": False, "error": "bad_payload"}
        uid = str(payload.get("uid") or payload.get("meterUid") or "").strip()
        uid = "".join(ch for ch in uid if ch.isdigit())[:6]
        amount = _as_float(payload.get("amount"))
        order_no = str(payload.get("orderNo") or payload.get("order_no") or "").strip()
        paid_at = str(payload.get("paidAt") or payload.get("paid_at") or "").strip()
        if not paid_at:
            # 米兰公馆的卡片不一定带“到账时间”字段；插件会带 capturedAt。
            # 没有就用捕获时间兜底，避免推送和后台出现空白时间。
            try:
                captured_ts = float(payload.get("capturedAt") or 0)
            except (TypeError, ValueError):
                captured_ts = 0
            paid_at = time.strftime("%Y-%m-%d %H:%M:%S",
                                    time.localtime(captured_ts or time.time()))
        raw = payload.get("raw") or payload
        raw_text = raw if isinstance(raw, str) else json.dumps(raw, ensure_ascii=False)
        is_test = bool(payload.get("test") or payload.get("isTest"))
        parse_status = "ok"
        if not uid or len(uid) != 6:
            parse_status = "bad_uid"
        if not order_no:
            # 没有订单号也入库，但用一次性占位号避免 UNIQUE 冲突；
            # 这类记录不能可靠去重，后台会标成“缺订单号”。
            order_no = f"NOORDER-{int(time.time())}-{secrets.token_hex(4)}"
            parse_status = "missing_order"
        room = format_uid_room(uid)
        if not room:
            parse_status = "bad_uid" if parse_status == "ok" else parse_status
        captured_at = _now_iso()
        now = time.time()
        with self._lock, self._conn() as conn:
            dup = conn.execute(
                "SELECT * FROM meter_recharge WHERE order_no=?", (order_no,)
            ).fetchone()
            if dup is not None:
                return {"ok": True, "duplicate": True, "id": int(dup["id"]),
                        "uid": dup["uid"], "room": dup["room"],
                        "amount": float(dup["amount"]), "orderNo": dup["order_no"],
                        "pushed": self._push_summary(int(dup["id"]))}
            cur = conn.execute(
                "INSERT INTO meter_recharge"
                " (uid,room,amount,order_no,paid_at,captured_at,raw,source,parse_status,is_test,created_at)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (uid, room, amount, order_no, paid_at, captured_at, raw_text,
                 source, parse_status, 1 if is_test else 0, now),
            )
            rid = int(cur.lastrowid)
            conn.execute(
                "UPDATE robot_recharge_state SET last_capture_at=?,"
                " last_capture_text=? WHERE id=1",
                (now, json.dumps({"uid": uid, "orderNo": order_no,
                                 "amount": amount}, ensure_ascii=False)))
        accepted = parse_status == "ok" and bool(room) and not is_test and bool(push)
        if accepted:
            self._push_async(rid)
        return {"ok": True, "duplicate": False, "id": rid, "uid": uid, "room": room,
                "amount": amount, "orderNo": order_no,
                "parseStatus": parse_status, "queued": accepted}

    # ---- 定向推送 ----
    def _match_users(self, uid: str) -> list[dict[str, str]]:
        """按服务器电表轮询登记关系找用户；同一块表多人登记就返回多人。

        只认 tenants.json 里的 meters[].uid，不依赖机器人绑了多少表。
        同一个 notify_user_token 在多个租户里重复出现时只推一次。
        """
        uid = str(uid or "").strip()
        out: dict[str, dict[str, str]] = {}
        try:
            tenants = self.store.load_tenants()
        except Exception:
            return []
        for token, tenant in (tenants or {}).items():
            if not isinstance(tenant, dict):
                continue
            user_token = str(tenant.get("notify_user_token") or "").strip()
            if not user_token:
                continue
            for m in tenant.get("meters") or []:
                if not isinstance(m, dict):
                    continue
                if str(m.get("uid") or "").strip() == uid:
                    out.setdefault(user_token, {
                        "userToken": user_token,
                        "username": str(tenant.get("username") or ""),
                        "device": str(tenant.get("device") or ""),
                    })
                    break
        return list(out.values())

    def _push_body(self, rec: dict[str, Any]) -> tuple[str, str]:
        room = str(rec.get("room") or rec.get("uid") or "")
        uid = str(rec.get("uid") or "")
        amount = _as_float(rec.get("amount"))
        order_no = str(rec.get("orderNo") or rec.get("order_no") or "")
        paid_at = str(rec.get("paidAt") or rec.get("paid_at") or "") or \
            str(rec.get("capturedAt") or rec.get("captured_at") or "")
        title = "电表充值到账"
        body = (f"{room}（{uid}）\n"
                f"充值金额：{amount:g} 元\n"
                f"交易单号：{order_no}\n"
                f"到账时间：{paid_at or '—'}")
        return title, body

    def _push_summary(self, recharge_id: int) -> dict[str, Any]:
        with self._conn() as conn:
            rows = [dict(r) for r in conn.execute(
                "SELECT status, COUNT(*) AS n FROM recharge_push"
                " WHERE recharge_id=? GROUP BY status", (recharge_id,))]
        total = sum(int(r["n"]) for r in rows)
        ok = sum(int(r["n"]) for r in rows if r["status"] == "success")
        fail = sum(int(r["n"]) for r in rows if r["status"] == "failed")
        return {"total": total, "success": ok, "failed": fail,
                "pending": max(0, total - ok - fail)}

    def _push_async(self, recharge_id: int) -> None:
        threading.Thread(target=self._push_record, args=(recharge_id,),
                         name=f"recharge-push-{recharge_id}", daemon=True).start()

    def _push_record(self, recharge_id: int, only_user: str | None = None,
                     force: bool = False) -> dict[str, Any]:
        with self._conn() as conn:
            rec = conn.execute("SELECT * FROM meter_recharge WHERE id=?",
                               (recharge_id,)).fetchone()
        if rec is None:
            return {"ok": False, "error": "recharge_not_found"}
        recd = dict(rec)
        title, body = self._push_body(recd)
        users = self._match_users(recd["uid"])
        if only_user:
            users = [u for u in users if u["userToken"] == only_user]
        if not users:
            return {"ok": True, "sent": 0, "total": 0, "reason": "no_registered_user"}
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}

        sent = 0
        failed = 0
        results: list[dict[str, Any]] = []
        for u in users:
            token = u["userToken"]
            now = time.time()
            with self._lock, self._conn() as conn:
                existing = conn.execute(
                    "SELECT * FROM recharge_push WHERE recharge_id=? AND user_token=?",
                    (recharge_id, token)).fetchone()
                if existing is None:
                    conn.execute(
                        "INSERT INTO recharge_push"
                        " (recharge_id,user_token,status,created_at)"
                        " VALUES (?,?,?,?)", (recharge_id, token, "pending", now))
                elif existing["status"] == "success" and not force:
                    results.append({"userToken": token, "status": "success",
                                    "skipped": True})
                    sent += 1
                    continue
                else:
                    conn.execute(
                        "UPDATE recharge_push SET status='pending', reason=''"
                        " WHERE recharge_id=? AND user_token=?",
                        (recharge_id, token))
            try:
                res = self.hub.dispatch(
                    token, "meter", "recharge", title, body,
                    data={"kind": "recharge", "uid": recd["uid"],
                          "room": recd["room"], "label": recd["room"],
                          "amount": recd["amount"], "orderNo": recd["order_no"],
                          "paidAt": recd["paid_at"], "rechargeId": recharge_id},
                    idem_key=f"meter-recharge-{recd['order_no']}-{token}"
                    if not force else
                    f"meter-recharge-repush-{recharge_id}-{token}-{int(now)}",
                    channels=None,
                    dedup=not force,
                )
            except Exception as exc:  # 单个用户失败不影响其他用户
                logging.getLogger("meter-library").exception("充值推送失败")
                res = {"ok": False, "reason": str(exc)[:200]}
            ok = bool(res.get("ok")) or int(res.get("sent") or 0) > 0 \
                or bool((res.get("wecom") or {}).get("ok")) \
                or bool((res.get("wechat") or {}).get("ok"))
            channel = "bark" if int(res.get("sent") or 0) > 0 else (
                "wecom" if (res.get("wecom") or {}).get("ok") else (
                    "wechat" if (res.get("wechat") or {}).get("ok") else ""))
            status = "success" if ok else "failed"
            reason = "" if ok else str(res.get("reason") or res.get("error") or "").strip()
            with self._lock, self._conn() as conn:
                conn.execute(
                    "UPDATE recharge_push SET channel=?,status=?,reason=?,sent_at=?"
                    " WHERE recharge_id=? AND user_token=?",
                    (channel, status, reason[:300], time.time(), recharge_id, token))
            if ok:
                sent += 1
            else:
                failed += 1
            results.append({"userToken": token, "username": u.get("username", ""),
                            "status": status, "channel": channel,
                            "reason": reason, "dispatch": res})
        return {"ok": failed == 0, "sent": sent, "failed": failed,
                "total": len(users), "results": results}

    def repush(self, recharge_id: int, user_token: str = "") -> dict[str, Any]:
        """后台补发：同一订单再推一次，绕过原有成功去重。"""
        return self._push_record(int(recharge_id), only_user=user_token or None,
                                 force=True)

    # ---- 后台列表 ----
    def list_recharges(self, q: str = "", status: str = "", limit: int = 60,
                       offset: int = 0, date: str = "") -> dict[str, Any]:
        limit = max(1, min(int(limit or 60), 300))
        offset = max(0, int(offset or 0))
        where: list[str] = []
        args: list[Any] = []
        q = str(q or "").strip()
        if q:
            where.append("(r.uid LIKE ? OR r.room LIKE ? OR r.order_no LIKE ?)")
            args.extend([f"%{q}%", f"%{q}%", f"%{q}%"])
        day = str(date or "").strip()
        if day:
            if _parse_day(day) is None:
                return {"ok": False, "error": "bad_date"}
            where.append(f"{self._DAY_EXPR}=?")
            args.append(day)
        if status == "success":
            where.append("EXISTS (SELECT 1 FROM recharge_push p WHERE p.recharge_id=r.id"
                         " AND p.status='success')")
        elif status == "failed":
            where.append("EXISTS (SELECT 1 FROM recharge_push p WHERE p.recharge_id=r.id"
                         " AND p.status='failed') AND NOT EXISTS (SELECT 1 FROM recharge_push p2"
                         " WHERE p2.recharge_id=r.id AND p2.status='success')")
        clause = (" WHERE " + " AND ".join(where)) if where else ""
        with self._conn() as conn:
            total = int(conn.execute(
                f"SELECT COUNT(*) FROM meter_recharge r{clause}", args).fetchone()[0])
            rows = [dict(r) for r in conn.execute(
                f"SELECT r.*,"
                f" (SELECT COUNT(*) FROM recharge_push p WHERE p.recharge_id=r.id) AS push_total,"
                f" (SELECT COUNT(*) FROM recharge_push p WHERE p.recharge_id=r.id AND p.status='success') AS push_ok,"
                f" (SELECT COUNT(*) FROM recharge_push p WHERE p.recharge_id=r.id AND p.status='failed') AS push_failed"
                f" FROM meter_recharge r{clause}"
                f" ORDER BY CASE WHEN r.paid_at <> '' THEN r.paid_at ELSE r.captured_at END DESC,"
                f" r.id DESC LIMIT ? OFFSET ?", args + [limit, offset])]
        items = []
        for r in rows:
            items.append({
                "id": int(r["id"]), "uid": r["uid"], "room": r["room"],
                "amount": float(r["amount"]), "orderNo": r["order_no"],
                "paidAt": r["paid_at"], "capturedAt": r["captured_at"],
                "source": r["source"], "sourceName": _source_name(r["source"]),
                "parseStatus": r["parse_status"],
                "isTest": bool(r["is_test"]),
                "pushTotal": int(r["push_total"] or 0),
                "pushOk": int(r["push_ok"] or 0),
                "pushFailed": int(r["push_failed"] or 0),
            })
        return {"ok": True, "total": total, "limit": limit, "offset": offset,
                "rows": items}

    # ---- 统计 / 单表账本 / 后台补录 ----
    _DAY_EXPR = ("(CASE WHEN r.paid_at <> '' THEN substr(r.paid_at,1,10)"
                 " ELSE substr(r.captured_at,1,10) END)")

    def recharge_stats(self, days: int = 365, start_date: str = "",
                       end_date: str = "", year: str = "") -> dict[str, Any]:
        """按天汇总真实充值（不含模拟/测试单）。

        默认统计最近 365 个自然日；前端可按年份查看全年，也保留 start/end
        区间参数兼容旧调用。单次区间最长 366 天。
        """
        day_expr = self._DAY_EXPR
        today = time.strftime("%Y-%m-%d")
        month = time.strftime("%Y-%m")
        year_text = str(year or "").strip()
        start_text = str(start_date or "").strip()
        end_text = str(end_date or "").strip()
        mode = "default"
        range_days = 0

        if year_text:
            if not (year_text.isdigit() and len(year_text) == 4
                    and 2000 <= int(year_text) <= 2100):
                return {"ok": False, "error": "bad_year"}
            mode = "year"
            start_text = f"{year_text}-01-01"
            end_text = f"{year_text}-12-31"
            st = _parse_day(start_text)
            en = _parse_day(end_text)
            range_days = int(round((time.mktime(en) - time.mktime(st)) / 86400)) + 1
        elif start_text or end_text:
            mode = "range"
            st = _parse_day(start_text)
            en = _parse_day(end_text)
            if st is None or en is None:
                return {"ok": False, "error": "bad_date_range"}
            if start_text > end_text:
                return {"ok": False, "error": "date_range_reversed"}
            range_days = int(round((time.mktime(en) - time.mktime(st)) / 86400)) + 1
            if range_days > 366:
                return {"ok": False, "error": "date_range_too_large",
                        "message": "单次筛选最长 1 年"}
        else:
            try:
                days = max(1, min(int(days or 365), 366))
            except (TypeError, ValueError):
                days = 365
            start_text = time.strftime(
                "%Y-%m-%d", time.localtime(time.time() - (days - 1) * 86400))
            end_text = today
            range_days = days

        where = f" AND {day_expr} BETWEEN ? AND ?"
        args = [start_text, end_text]
        with self._conn() as conn:
            all_total_n, all_total_amount = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(amount),0) FROM meter_recharge"
                " WHERE is_test=0 AND source <> 'admin-sim'").fetchone()
            total_n, total_amount = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(r.amount),0) FROM meter_recharge r"
                f" WHERE r.is_test=0 AND r.source <> 'admin-sim'{where}", args).fetchone()
            today_n, today_amount = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(amount),0) FROM meter_recharge r"
                f" WHERE r.is_test=0 AND r.source <> 'admin-sim' AND {day_expr}=?", (today,)).fetchone()
            month_n, month_amount = conn.execute(
                f"SELECT COUNT(*), COALESCE(SUM(amount),0) FROM meter_recharge r"
                f" WHERE r.is_test=0 AND r.source <> 'admin-sim' AND substr({day_expr},1,7)=?", (month,)).fetchone()
            daily = [dict(r) for r in conn.execute(
                f"SELECT {day_expr} AS day, COUNT(*) AS count,"
                f" COALESCE(SUM(r.amount),0) AS amount"
                f" FROM meter_recharge r WHERE r.is_test=0 AND r.source <> 'admin-sim'{where}"
                f" GROUP BY {day_expr} ORDER BY day DESC LIMIT 366", args)]
            by_tower = [dict(r) for r in conn.execute(
                "SELECT substr(uid,1,2) AS code, COUNT(*) AS count,"
                " COALESCE(SUM(amount),0) AS amount FROM meter_recharge r"
                f" WHERE r.is_test=0 AND r.source <> 'admin-sim'{where}"
                " GROUP BY code ORDER BY code", args)]
            years = [str(r[0] or "") for r in conn.execute(
                f"SELECT DISTINCT substr({day_expr},1,4) AS y FROM meter_recharge r"
                " WHERE r.is_test=0 AND r.source <> 'admin-sim'"
                f" AND {day_expr} <> '' ORDER BY y DESC").fetchall()]
        tower_name = {"01": "1座", "02": "2座"}
        return {
            "ok": True,
            "filtered": mode != "default",
            "mode": mode,
            "filters": {"mode": mode, "year": year_text,
                        "startDate": start_text, "endDate": end_text,
                        "days": range_days},
            "total": {"count": int(total_n or 0), "amount": float(total_amount or 0)},
            "allTotal": {"count": int(all_total_n or 0),
                         "amount": float(all_total_amount or 0)},
            "today": {"date": today, "count": int(today_n or 0),
                      "amount": float(today_amount or 0)},
            "month": {"month": month, "count": int(month_n or 0),
                      "amount": float(month_amount or 0)},
            "years": years,
            "daily": [{"date": str(r["day"] or ""), "count": int(r["count"] or 0),
                       "amount": float(r["amount"] or 0)} for r in daily],
            "towers": [{"tower": tower_name.get(str(r["code"]), str(r["code"])),
                        "count": int(r["count"] or 0),
                        "amount": float(r["amount"] or 0)} for r in by_tower],
        }

    def meter_recharges(self, uid: str, limit: int = 200,
                        require_master: bool = True) -> dict[str, Any]:
        """单块表：累计金额、笔数、全部真实充值订单。

        App 租户接口已先校验户号归属；总库底表暂时缺该户号时，仍应返回其充值记录，
        避免新表因底表未同步而被误显示成“无权限/不存在”。
        """
        uid = "".join(ch for ch in str(uid or "") if ch.isdigit())[:6]
        if len(uid) != 6:
            return {"ok": False, "error": "bad_uid"}
        limit = max(1, min(int(limit or 200), 300))
        day_expr = self._DAY_EXPR
        with self._conn() as conn:
            master = conn.execute(
                "SELECT uid,tower,floor,room,note FROM meter_master WHERE uid=?",
                (uid,)).fetchone()
            if master is None and require_master:
                return {"ok": False, "error": "meter_not_found"}
            summary = conn.execute(
                f"SELECT COUNT(*) AS count, COALESCE(SUM(amount),0) AS amount,"
                f" MIN({day_expr}) AS first_at, MAX({day_expr}) AS last_at"
                f" FROM meter_recharge r WHERE r.is_test=0 AND r.source <> 'admin-sim' AND r.uid=?", (uid,)).fetchone()
            rows = [dict(r) for r in conn.execute(
                "SELECT r.*,"
                " (SELECT COUNT(*) FROM recharge_push p WHERE p.recharge_id=r.id) AS push_total,"
                " (SELECT COUNT(*) FROM recharge_push p WHERE p.recharge_id=r.id AND p.status='success') AS push_ok,"
                " (SELECT COUNT(*) FROM recharge_push p WHERE p.recharge_id=r.id AND p.status='failed') AS push_failed"
                " FROM meter_recharge r WHERE r.is_test=0 AND r.source <> 'admin-sim' AND r.uid=?"
                " ORDER BY r.created_at DESC LIMIT ?", (uid, limit))]
        items = [{
            "id": int(r["id"]), "amount": float(r["amount"]),
            "orderNo": r["order_no"], "paidAt": r["paid_at"],
            "capturedAt": r["captured_at"], "source": r["source"],
            "sourceName": _source_name(r["source"]),
            "parseStatus": r["parse_status"],
            "pushTotal": int(r["push_total"] or 0),
            "pushOk": int(r["push_ok"] or 0),
            "pushFailed": int(r["push_failed"] or 0),
        } for r in rows]
        master_room = str(master["room"] or "") if master is not None else ""
        master_tower = str(master["tower"] or "") if master is not None else ""
        master_floor = int(master["floor"] or 0) if master is not None else 0
        master_note = str(master["note"] or "") if master is not None else ""
        return {
            "ok": True, "uid": uid,
            "room": master_room or format_uid_room(uid) or "",
            "tower": master_tower, "floor": master_floor,
            "note": master_note,
            "count": int(summary["count"] or 0),
            "amount": float(summary["amount"] or 0),
            "firstAt": str(summary["first_at"] or ""),
            "lastAt": str(summary["last_at"] or ""),
            "rows": items,
        }

    def delete_recharge(self, recharge_id: int) -> dict[str, Any]:
        """删除一条充值记录及其推送明细；用于清理误抓/测试单。"""
        try:
            rid = int(recharge_id)
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad_id"}
        with self._lock, self._conn() as conn:
            rec = conn.execute(
                "SELECT id,uid,room,amount,order_no FROM meter_recharge WHERE id=?",
                (rid,)).fetchone()
            if rec is None:
                return {"ok": False, "error": "recharge_not_found"}
            conn.execute("DELETE FROM recharge_push WHERE recharge_id=?", (rid,))
            conn.execute("DELETE FROM meter_recharge WHERE id=?", (rid,))
        return {"ok": True, "deleted": dict(rec)}

    def manual_recharge(self, body: dict[str, Any]) -> dict[str, Any]:
        """后台补录一笔真实充值：用于机器人漏抓时手工补齐。

        这条记录按真实单处理（is_test=0），可立即按登记关系推送；不实际扣款，
        真实支付仍只在米兰公馆公众号完成。
        """
        body = body if isinstance(body, dict) else {}
        uid = "".join(ch for ch in str(body.get("uid") or "") if ch.isdigit())[:6]
        if len(uid) != 6:
            return {"ok": False, "error": "bad_uid"}
        amount = _as_float(body.get("amount"))
        if amount < 100 or amount > 100000:
            return {"ok": False, "error": "bad_amount"}
        with self._conn() as conn:
            exists = conn.execute("SELECT 1 FROM meter_master WHERE uid=?", (uid,)).fetchone()
        if exists is None:
            return {"ok": False, "error": "meter_not_found"}
        order_no = str(body.get("orderNo") or "").strip() or \
            f"MAN-{int(time.time())}-{secrets.token_hex(3).upper()}"
        paid_at = str(body.get("paidAt") or "").strip() or _now_iso()
        push = body.get("push", True)
        if isinstance(push, str):
            push = push.strip().lower() in ("1", "true", "yes", "on")
        payload = {
            "uid": uid, "amount": amount, "orderNo": order_no,
            "paidAt": paid_at, "capturedAt": time.time(),
            "raw": json.dumps({"source": "admin-manual", "operator": body.get("operator") or ""},
                              ensure_ascii=False),
        }
        res = self.report(payload, source="admin-manual", push=bool(push))
        if res.get("ok"):
            res["manual"] = True
        return res

    def recharge_pushes(self, recharge_id: int) -> dict[str, Any]:
        with self._conn() as conn:
            rec = conn.execute("SELECT * FROM meter_recharge WHERE id=?",
                               (recharge_id,)).fetchone()
            rows = [dict(r) for r in conn.execute(
                "SELECT * FROM recharge_push WHERE recharge_id=? ORDER BY id",
                (recharge_id,))]
        if rec is None:
            return {"ok": False, "error": "recharge_not_found"}
        out = []
        for p in rows:
            name = ""
            try:
                if self.hub is not None:
                    user = self.hub.store.get_user(str(p["user_token"]))
                    if isinstance(user, dict):
                        name = str(user.get("username") or "")
            except Exception:
                name = ""
            out.append({"id": int(p["id"]), "userToken": str(p["user_token"])[:6] + "…",
                        "username": name, "channel": p["channel"],
                        "status": p["status"], "reason": p["reason"],
                        "sentAt": float(p["sent_at"] or 0)})
        return {"ok": True, "recharge": dict(rec), "pushes": out}

    def stats(self) -> dict[str, Any]:
        with self._conn() as conn:
            total = int(conn.execute("SELECT COUNT(*) FROM meter_recharge"
                           " WHERE is_test=0 AND source <> 'admin-sim'").fetchone()[0])
            success = int(conn.execute(
                "SELECT COUNT(*) FROM meter_recharge r WHERE EXISTS"
                " (SELECT 1 FROM recharge_push p WHERE p.recharge_id=r.id AND p.status='success')"
            ).fetchone()[0])
            failed = int(conn.execute(
                "SELECT COUNT(*) FROM meter_recharge r WHERE EXISTS"
                " (SELECT 1 FROM recharge_push p WHERE p.recharge_id=r.id AND p.status='failed')"
                " AND NOT EXISTS (SELECT 1 FROM recharge_push p2"
                " WHERE p2.recharge_id=r.id AND p2.status='success')"
            ).fetchone()[0])
        return {"recharges": total, "pushSuccess": success, "pushFailed": failed}
