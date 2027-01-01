# -*- coding: utf-8 -*-
"""微信机器人转发队列。

设计目标：
- 服务器每次业务推送（房源、电表、备份等）落一条到 robot_queue.json；
- 越狱 iPhone 上的微信插件用 /api/robot/pull 长轮询拉取，发送到指定群；
- 插件发送成功后再 /api/robot/ack，服务器标记 delivered，避免重复。

不新开端口，挂在现有 8082 上；数据文件权限 600。
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

PREFIX = "/api/robot"
# 已终结消息（送达/撤销/过期/死信）保留条数；0 表示不自动裁剪，后台可分页查全部。
MAX_ITEMS = 0
# 未终结消息（pending/claimed）的硬上限，只用于极端情况下防止文件无限膨胀；
# 正常离线积压（几百到几千条）不会被删，超过硬顶的最旧消息会转死信文件并计数。
MAX_ACTIVE_ITEMS = 5000
# 插件在线但反复领取仍无法 ack（持续发送失败）时，最多允许的领取次数。
MAX_CLAIM_COUNT = 30
# 首次领取后超过该总时长仍未 ack，认为这条已无法靠原链路确认，可转备选/人工。
CLAIM_DEADLINE_SEC = 900
# 绑定确认：同一链接令牌、同一来源 IP 的失败尝试限制（链接本身 10 分钟有效）。
CONFIRM_WINDOW_SEC = 600
CONFIRM_TOKEN_MAX_FAILS = 10
CONFIRM_IP_MAX_FAILS = 40

TERMINAL_STATUSES = ("delivered", "cancelled", "expired", "dead", "fallback", "failed")
# 仍可能被插件领取/发送的在途状态（pending 与 queued 同义，均为尚未被领取）。
ACTIVE_STATUSES = ("pending", "queued", "claimed")
log = logging.getLogger(__name__)


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts or _now()))


def _atomic_write(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, separators=(",", ":"))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class PullDiary:
    """插件 pull 握手流水，按天 jsonl 落盘、保留 7 天。

    用来区分“锁屏后进程被系统挂起”和“只是网络断开”：
    - 间隔稳定 ≈ pollIntervalSec：链路正常；
    - 出现分钟级空洞：插件没来握手，是挂起或断网；
    - 空洞里插件日志有“拉取失败/超时”：网络问题；
    - 空洞里插件一条日志都没有：定时器整段停了，属挂起/被杀。
    """

    def __init__(self, root: str | Path, retain_days: int = 7):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            self.root.chmod(0o700)
        except Exception:
            pass
        self.retain_days = max(1, int(retain_days))
        self._lock = threading.Lock()
        self._day = ""
        self._fh = None
        self._last_cleanup = 0.0

    def _open(self, day: str):
        if self._fh is not None and self._day == day:
            return
        try:
            if self._fh is not None:
                self._fh.close()
        except Exception:
            pass
        path = self.root / f"pull-{day}.jsonl"
        self._fh = path.open("a", encoding="utf-8")
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
        self._day = day

    def _cleanup(self, now: float) -> None:
        if now - self._last_cleanup < 3600:
            return
        self._last_cleanup = now
        cutoff = now - self.retain_days * 86400
        for p in self.root.glob("pull-*.jsonl"):
            try:
                if p.stat().st_mtime < cutoff:
                    p.unlink()
            except Exception:
                pass

    def append(self, entry: dict[str, Any]) -> None:
        now = time.time()
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        with self._lock:
            try:
                self._open(day)
                self._fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                self._fh.flush()
            except Exception:
                log.exception("握手流水写入失败")
                return
            self._cleanup(now)

    @staticmethod
    def _read_tail(path: Path, max_bytes: int = 262144) -> list[dict[str, Any]]:
        try:
            size = path.stat().st_size
            with path.open("rb") as fh:
                if size > max_bytes:
                    fh.seek(size - max_bytes)
                    fh.readline()  # 丢弃可能被截断的第一行
                raw = fh.read().decode("utf-8", "replace")
        except FileNotFoundError:
            return []
        except Exception:
            log.exception("读取握手流水失败：%s", path)
            return []

        rows: list[dict[str, Any]] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(item, dict) and str(item.get("ts") or "").strip():
                rows.append(item)
        return rows

    def recent(self, limit: int = 10) -> list[dict[str, Any]]:
        """返回最近 N 次握手，按时间升序；跨天时最多向前找 3 个自然日。"""
        limit = max(1, min(int(limit or 10), 50))
        rows: list[dict[str, Any]] = []
        with self._lock:
            for day_offset in range(3):
                day = time.strftime(
                    "%Y-%m-%d",
                    time.localtime(time.time() - day_offset * 86400),
                )
                rows.extend(self._read_tail(self.root / f"pull-{day}.jsonl"))
                if len(rows) >= limit:
                    break
        rows.sort(key=lambda item: str(item.get("ts") or ""))
        return rows[-limit:]


def format_online_check(diary: Any = None, limit: int = 10) -> str:
    """「查在线」指令统一文案：最近 N 次握手时间升序，末行为查询时间。

    个人微信机器人（robot_admin）与企业微信插件（meter_invite_h5）共用，
    保证两端口径一致；只输出握手时间，不输出 IP、wxid、群 ID 等信息。
    """
    rows: list[dict[str, Any]] = []
    if diary is not None and hasattr(diary, "recent"):
        try:
            rows = diary.recent(limit) or []
        except Exception:
            rows = []
    lines = ["【查在线】最近10次握手时间（升序）"]
    times = [str(row.get("ts") or "").strip()
             for row in rows if isinstance(row, dict)]
    times = [item for item in times if item]
    if times:
        lines.extend(times)
    else:
        lines.append("暂无握手记录。")
    lines.append("查询时间：" + time.strftime("%Y-%m-%d %H:%M:%S"))
    return "\n".join(lines)


class RobotQueue:
    """线程安全的 JSON 队列；默认保留全部终态记录，显式配置 max_items 时才裁剪。"""

    _fail_lock = threading.Lock()
    _fails: dict[str, list[float]] = {}

    def __init__(self, path: str | Path, token: str = "", max_items: int = MAX_ITEMS,
                 codes: list[str] | tuple[str, ...] | None = None,
                 code_provider: Any = None,
                 token_verifier: Any = None, token_issuer: Any = None,
                 dead_letter_path: str | Path | None = None):
        self.path = Path(path)
        self.token = str(token or "").strip()
        self.max_items = int(max_items)
        # 极端溢出/耗尽的消息追加落盘，避免直接物理删除后无据可查；
        # 默认放在队列文件旁的 .deadletter.jsonl。
        self.dead_letter_path = Path(dead_letter_path) if dead_letter_path \
            else Path(str(self.path) + ".deadletter.jsonl")
        self.codes = [str(c).strip() for c in (codes or []) if str(c).strip()]
        # 只读码由 read_registry 动态提供；后台改码后无需重启机器人队列。
        self.code_provider = code_provider if callable(code_provider) else None
        # 机器人使用 read_registry 里的 robot 作用域令牌，不再用固定 token。
        self.token_verifier = token_verifier if callable(token_verifier) else None
        self.token_issuer = token_issuer if callable(token_issuer) else None
        self.lock = threading.RLock()
        self._last_pull_persist = 0.0
        self.bindings: RobotBindings | None = None
        # 管理员私聊指令处理器，由 meter_api 在启动时注入。
        self.command_handler: Any = None
        # 麻将播报群设置回调：插件在当前群点「设为麻将群」时写入后台配置。
        self.mahjong_setter: Any = None
        self.mahjong_tester: Any = None
        self.mahjong_getter: Any = None
        self.mahjong_query: Any = None
        # 电表充值捕获：由 meter_api 在启动时注入总库处理函数。
        self.recharge_reporter: Any = None
        self.recharge_heartbeat: Any = None
        # 房源播报群解析器：下发测试消息时用服务端配置的房源群补上明确目标，
        # 避免“空目标群”消息在插件端把整轮队列堵死。
        self.group_provider: Any = None
        # 握手流水：每次插件拉队列追加一行，用于锁屏挂起/断网取证。
        self.pull_diary: PullDiary | None = None
        self.doc = self._load()

    def default_group(self) -> str:
        """取服务端配置的房源播报群；没有则返回空串。"""
        try:
            group = self.group_provider() if callable(self.group_provider) else ""
        except Exception:
            group = ""
        group = str(group or "").strip()
        return group if group.endswith("@chatroom") else ""


    def _load(self) -> dict[str, Any]:
        try:
            if self.path.exists():
                with self.path.open("r", encoding="utf-8") as fh:
                    obj = json.load(fh)
                if isinstance(obj, dict):
                    items = obj.get("items")
                    if not isinstance(items, list):
                        items = []
                    # 重启裁剪同样不能删掉还没送达的 pending/claimed；
                    # 只截断已终结的历史记录。
                    items = self._trim_loaded(items)
                    # 最近拉取时间是掉线检测的唯一依据，重启后不能丢。
                    return {
                        "seq": int(obj.get("seq") or 0),
                        "items": items,
                        "lastPullAt": str(obj.get("lastPullAt") or ""),
                        "lastPullIp": str(obj.get("lastPullIp") or ""),
                        "lastPullTs": float(obj.get("lastPullTs") or 0),
                        "deadLettered": int(obj.get("deadLettered") or 0),
                        "overflowDropped": int(obj.get("overflowDropped") or 0),
                        "emptyTargetEnqueued": int(obj.get("emptyTargetEnqueued") or 0),
                    }
        except Exception:
            pass
        return {"seq": 0, "items": [], "deadLettered": 0, "overflowDropped": 0,
                "emptyTargetEnqueued": 0}

    @staticmethod
    def _trim_loaded(items: list[dict[str, Any]], terminal_keep: int = MAX_ITEMS) -> list[dict[str, Any]]:
        """保留全部未终结消息；terminal_keep>0 时终态只留最后 N 条，并按 id 排序。"""
        active = [it for it in items
                  if isinstance(it, dict) and it.get("status") not in TERMINAL_STATUSES]
        terminal = [it for it in items
                    if isinstance(it, dict) and it.get("status") in TERMINAL_STATUSES]
        if terminal_keep > 0:
            terminal = terminal[-terminal_keep:]
        kept = active + terminal
        kept.sort(key=lambda x: int(x.get("id") or 0))
        return kept

    def _save(self) -> None:
        _atomic_write(self.path, self.doc)

    @staticmethod
    def _fingerprint(module: str, event_type: str, title: str, body: str,
                     target: str = "", target_type: str = "group") -> str:
        raw = f"{module}|{event_type}|{title}|{body}|{target_type}|{target}".encode(
            "utf-8", "ignore")
        import hashlib
        return hashlib.sha256(raw).hexdigest()[:24]

    def enqueue(self, module: str, event_type: str, title: str, body: str,
                data: dict[str, Any] | None = None, idem_key: str = "",
                target_group: str = "", user_token: str = "",
                target_user: str = "", max_body: int = 1000,
                dedupe: bool = True) -> int | None:
        """写一条待转发事件；默认同一 idem_key 未投递前不重复、60 秒内同文案去重。

        target_group 是群聊 @chatroom，target_user 是微信好友 wxid。
        两者都有时优先 wxid（私聊），不会把私聊内容误发到群里。
        target_group 为空且没有 wxid 时，由插件回落到它自己保存的默认群。

        max_body：正文长度上限。普通推送保持 1000；指令回复可能是较长的战绩，
        可调大（插件端会自行分条发送）。
        dedupe：是否启用幂等/短时间同文案去重。用户主动重复查询指令时应传 False，
        否则 60 秒内相同回复会被当成重复通知而不再下发。
        """
        module = str(module or "generic")[:32]
        event_type = str(event_type or "alert")[:32]
        title = str(title or "")[:120]
        try:
            body_limit = max(200, min(int(max_body or 1000), 20000))
        except (TypeError, ValueError):
            body_limit = 1000
        body = str(body or "")[:body_limit]
        target_group = str(target_group or "").strip()[:256]
        target_user = str(target_user or "").strip()[:128]
        if target_user:
            target_type, target = "user", target_user
        else:
            target_type, target = "group", target_group
        if target_type == "group" and target and not target.endswith("@chatroom"):
            return None
        if target_type == "user" and target.endswith("@chatroom"):
            return None
        # 端到端测试必须带明确群目标。空目标的消息会让插件中断整轮发送，
        # 把后面所有房源/指令消息一起堵住，所以这里直接补配置群或拒绝入队。
        if target_type == "group" and not target and str(event_type) == "test":
            target = self.default_group()
            if not target:
                return None
        if not title and not body:
            return None
        key = str(idem_key or "").strip()[:120]
        if key and target:
            key = f"{key}|{target_type}|{target}"[:120]
        text = title if not body else (title + "\n" + body if title else body)
        fp = self._fingerprint(module, event_type, title, body, target, target_type)
        with self.lock:
            items = self.doc["items"]
            if dedupe:
                if key:
                    for it in items:
                        if it.get("key") == key and it.get("status") != "delivered":
                            # 同一事件按用户逐个 dispatch 时，群目标只需要一条；
                            # 返回已有 id，让后续用户的事件也能记录“已入队”。
                            return int(it["id"])
                # dispatch 会按用户逐个调用，同一文案在 60 秒内只入队一次。
                for it in items[-20:]:
                    if it.get("fp") == fp and _now() - float(it.get("ts") or 0) < 60:
                        return int(it["id"])
            self.doc["seq"] = int(self.doc.get("seq") or 0) + 1
            # 观测项：群消息没带明确群 id，将依赖插件本地默认群回落。
            # 不拦截（现网房源群可能正走默认回落），只计数便于后台/巡检发现配置缺失。
            if target_type == "group" and not target:
                self.doc["emptyTargetEnqueued"] = \
                    int(self.doc.get("emptyTargetEnqueued") or 0) + 1
            ev = {
                "id": self.doc["seq"],
                "ts": _now(),
                "at": _iso(),
                "module": module,
                "type": event_type,
                "title": title,
                "body": body,
                "text": text,
                "key": key,
                "fp": fp,
                "targetType": target_type,
                "target": target,
                "targetGroup": target if target_type == "group" else "",
                "targetUser": target if target_type == "user" else "",
                "user": str(user_token or "")[:32],
                "status": "pending",
                "data": data if isinstance(data, dict) else {},
            }
            items.append(ev)
            self._trim_locked()
            self._save()
            return int(ev["id"])

    def _write_dead_letter(self, it: dict[str, Any], reason: str) -> None:
        """把实在保不住/已耗尽的消息追加到 JSONL，而不是无声删除。"""
        try:
            rec = dict(it)
            rec["deadReason"] = reason
            rec["deadAt"] = _iso()
            with self.dead_letter_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception:
            log.exception("写机器人死信文件失败：%s", self.dead_letter_path)

    def _trim_locked(self) -> None:
        """裁剪队列：终态记录只留最近 max_items；未终结消息默认全部保留。

        只有未终结消息也超过 MAX_ACTIVE_ITEMS 硬顶（极端积压）时，才把最旧的
        未终结消息转死信文件并计数，避免磁盘被无限写爆。
        """
        items = self.doc["items"]
        active = [it for it in items if it.get("status") not in TERMINAL_STATUSES]
        terminal = [it for it in items if it.get("status") in TERMINAL_STATUSES]
        if self.max_items > 0 and len(terminal) > self.max_items:
            terminal = terminal[-self.max_items:]
        overflow = max(0, len(active) - MAX_ACTIVE_ITEMS)
        if overflow:
            # active 已按 id 递增（入队顺序），最旧的在前面；移出并落死信。
            for old in active[:overflow]:
                self._write_dead_letter(old, "overflow_active_hard_cap")
                self.doc["overflowDropped"] = int(self.doc.get("overflowDropped") or 0) + 1
            active = active[overflow:]
        kept = active + terminal
        kept.sort(key=lambda x: int(x.get("id") or 0))
        self.doc["items"] = kept

    def note_presence(self, self_usr: str = "", wx_name: str = "") -> None:
        """插件每轮拉队列顺带报自身微信号/昵称，后台据此显示“机器人是谁”。"""
        usr = str(self_usr or "").strip()[:80]
        name = str(wx_name or "").strip()[:60]
        if not usr and not name:
            return
        try:
            with self.lock:
                changed = False
                if usr and self.doc.get("lastSelfUsr") != usr:
                    self.doc["lastSelfUsr"] = usr
                    changed = True
                if name and self.doc.get("lastWxName") != name:
                    self.doc["lastWxName"] = name
                    changed = True
                if changed:
                    self.doc["lastPresenceAt"] = _iso()
                    self._save()
        except Exception:
            log.exception("记录插件自身信息失败")

    @staticmethod
    def _snapshot_item(it: dict[str, Any]) -> dict[str, Any]:
        raw = str(it.get("text") or it.get("title") or it.get("body") or "")
        title = raw.replace("\n", " ")[:40]
        return {
            "id": int(it.get("id") or 0),
            "status": str(it.get("status") or ""),
            "channel": str(it.get("channel") or ""),
            "module": str(it.get("module") or ""),
            "title": title,
            "target": str(it.get("target") or "")[-12:],
            "claimCount": int(it.get("claim_count") or 0),
            "failCount": int(it.get("fail_count") or 0),
            "lastError": str(it.get("last_error") or "")[:60],
            "at": str(it.get("at") or it.get("created_at") or ""),
            "claimedAt": str(it.get("claimed_at") or ""),
            "deliveredAt": str(it.get("delivered_at") or ""),
            "finishedAt": str(it.get("finished_at") or ""),
            "finishReason": str(it.get("finish_reason") or "")[:60],
        }

    def snapshot_page(self, page: int = 1, page_size: int = 100,
                      status: str = "", active_only: bool = False) -> dict[str, Any]:
        """后台机器人队列分页：在途优先、组内 id 倒序返回摘要，并给出全量状态计数。

        status 支持逗号分隔的多个状态；active_only=True 时只保留 pending/queued/claimed。
        pending/claimed/active/terminal 计数始终按全量计算，不受筛选与分页影响。
        """
        try:
            page = max(1, int(page or 1))
        except (TypeError, ValueError):
            page = 1
        try:
            page_size = max(1, min(200, int(page_size or 100)))
        except (TypeError, ValueError):
            page_size = 100
        with self.lock:
            all_items = list(self.doc.get("items") or [])
            pending = sum(1 for it in all_items
                          if str(it.get("status") or "") in ("pending", "queued"))
            claimed = sum(1 for it in all_items if str(it.get("status") or "") == "claimed")
            active = pending + claimed
            terminal = sum(1 for it in all_items
                           if str(it.get("status") or "") in TERMINAL_STATUSES)
            wanted = {s.strip() for s in str(status or "").split(",") if s.strip()}
            if active_only:
                items = [it for it in all_items
                         if str(it.get("status") or "") in ACTIVE_STATUSES]
            elif wanted:
                items = [it for it in all_items
                         if str(it.get("status") or "") in wanted]
            else:
                items = all_items

            def _sort_key(it: dict[str, Any]) -> tuple[int, int]:
                st = str(it.get("status") or "")
                return (1 if st in ACTIVE_STATUSES else 0, int(it.get("id") or 0))

            items.sort(key=_sort_key, reverse=True)
            total = len(items)
            pages = max(1, (total + page_size - 1) // page_size) if total else 1
            page = min(page, pages)
            start = (page - 1) * page_size
            page_items = items[start:start + page_size]
            return {
                "items": [self._snapshot_item(it) for it in page_items],
                "total": total,
                "page": page,
                "pageSize": page_size,
                "pages": pages,
                "pending": pending,
                "claimed": claimed,
                "active": active,
                "terminal": terminal,
                "statusFilter": sorted(wanted),
                "activeOnly": bool(active_only),
                "lastPullAt": str(self.doc.get("lastPullAt") or ""),
            }

    def snapshot(self, limit: int = 100) -> list[dict[str, Any]]:
        """兼容旧调用：返回第一页摘要，正文只留前 40 字。"""
        return self.snapshot_page(1, limit)["items"]

    def pull(self, since: int = 0, limit: int = 20, client_ip: str = "") -> list[dict[str, Any]]:
        limit = max(0, min(int(limit or 20), 50))
        started = time.time()
        with self.lock:
            now = time.time()
            prev_ts = float(self.doc.get("lastPullTs") or 0)
            self.doc["lastPullAt"] = _iso(now)
            self.doc["lastPullTs"] = now
            self.doc["lastPullIp"] = str(client_ip or "")
            # 插件 3 秒轮询一次，最近拉取时间只在内存更新，最多 60 秒落一次盘。
            if now - self._last_pull_persist >= 60:
                self._save()
                self._last_pull_persist = now
            out = []
            backlog = 0
            for it in self.doc["items"]:
                if int(it.get("id") or 0) <= int(since or 0):
                    continue
                if it.get("status") in TERMINAL_STATUSES:
                    continue
                # 群消息缺目标群：能补就补服务端配置的房源群；补不上直接终结，
                # 不能让它被反复领取后在插件端堵死整轮发送。
                if str(it.get("targetType") or "") == "group" \
                        and not str(it.get("targetGroup") or "").strip():
                    group = "" if str(it.get("type") or "") in ("test", "admin_robot_test") \
                        else self.default_group()
                    if group:
                        it["targetGroup"] = group
                        it["target"] = group
                    else:
                        it["status"] = "cancelled"
                        it["finished_at"] = _iso(now)
                        it["finish_reason"] = "no_target_group"
                        continue
                # 标记“已领取”：服务端据此区分“插件没来拉”和“插件已拉但还没 ack”。
                # claimed 但未 ack 的消息在插件下一轮仍会返回（插件发送失败、游标未推进时可重试），
                # 因此这里只刷新最近领取时间；first_claimed_at 记录第一次领取，用于耗尽裁决。
                if not it.get("first_claimed_at"):
                    it["first_claimed_at"] = float(it.get("claimed_at") or now)
                it["status"] = "claimed"
                it["claimed_at"] = now
                it["claim_count"] = int(it.get("claim_count") or 0) + 1
                out.append(dict(it))
                if len(out) >= limit:
                    break
            # 队列剩余在途条数（pending/claimed），配合握手指纹判断是否积压。
            for it in self.doc["items"]:
                if it.get("status") in ("pending", "claimed"):
                    backlog += 1
            if out:
                self._save()
            # 握手流水：每次 pull 一行。gapSec 是本次距上次握手的间隔，
            # 锁屏后出现百秒级 gap 即可定位为插件没来拉（挂起或断网）。
            try:
                if self.pull_diary is None:
                    self.pull_diary = PullDiary(Path(self.path).parent / "robot_pull_logs")
                self.pull_diary.append({
                    "ts": _iso(now),
                    "ip": str(client_ip or ""),
                    "gapSec": round(now - prev_ts, 1) if prev_ts else -1,
                    "since": int(since or 0),
                    "returned": len(out),
                    "claimed": sum(1 for it in out if it.get("status") == "claimed"),
                    "backlog": backlog,
                    "selfUsr": str(self.doc.get("lastSelfUsr") or "")[:40],
                    "wxName": str(self.doc.get("lastWxName") or "")[:60],
                    "costMs": int((time.time() - started) * 1000),
                })
            except Exception:
                log.exception("握手流水记录失败")
            return out

    def item(self, item_id: int) -> dict[str, Any] | None:
        with self.lock:
            for it in self.doc["items"]:
                if int(it.get("id") or 0) == int(item_id or 0):
                    return dict(it)
        return None

    def cancel(self, item_id: int, reason: str = "") -> bool:
        """撤销还没被插件领取的队列消息；标记为 cancelled，供事件侧切备选。

        已领取（claimed）或已终结的消息不能取消，返回 False；调用方必须检查
        返回值，不能在取消失败时仍走备选，否则可能和插件刚完成的发送撞车双发。
        """
        with self.lock:
            for it in self.doc["items"]:
                if int(it.get("id") or 0) != int(item_id or 0):
                    continue
                if it.get("status") == "claimed":
                    return False
                if it.get("status") in TERMINAL_STATUSES:
                    return False
                it["status"] = "cancelled"
                it["cancelled_at"] = _now()
                if reason:
                    it["cancel_reason"] = str(reason)[:80]
                self._save()
                return True
        return False

    def admin_cancel(self, item_id: int, actor: str = "",
                     reason: str = "admin_cancel") -> dict[str, Any]:
        """后台人工强制作废：与自动 cancel 不同，允许终结 claimed 卡死消息。

        典型场景：插件反复领取但一直发送失败、游标不推进，消息长期停在 claimed。
        终结后 pull() 会跳过该终态，插件不再重复领取；超时兜底的 CAS 也会因状态
        已不是 claimed 而失败，不会再触发备选补发。
        """
        try:
            ident = int(item_id or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad_id"}
        with self.lock:
            for it in self.doc["items"]:
                if int(it.get("id") or 0) != ident:
                    continue
                st = str(it.get("status") or "")
                if st in TERMINAL_STATUSES:
                    return {"ok": False, "error": "terminal", "status": st, "id": ident}
                it["status"] = "cancelled"
                it["finished_at"] = _iso()
                it["cancelled_at"] = _iso()
                it["cancelled_by"] = str(actor or "admin")[:40]
                it["cancel_reason"] = str(reason or "admin_cancel")[:80]
                if not it.get("finish_reason"):
                    it["finish_reason"] = "admin_cancel"
                self._save()
                return {"ok": True, "id": ident, "status": "cancelled"}
        return {"ok": False, "error": "not_found", "id": ident}

    def admin_delete(self, item_id: int, actor: str = "") -> dict[str, Any]:
        """后台物理删除一条已终结队列记录；在途消息需先作废，避免误删正在发送的消息。"""
        try:
            ident = int(item_id or 0)
        except (TypeError, ValueError):
            return {"ok": False, "error": "bad_id"}
        with self.lock:
            for idx, it in enumerate(self.doc["items"]):
                if int(it.get("id") or 0) != ident:
                    continue
                st = str(it.get("status") or "")
                if st not in TERMINAL_STATUSES:
                    return {"ok": False, "error": "not_terminal", "status": st, "id": ident}
                self.doc["items"].pop(idx)
                self._save()
                return {"ok": True, "id": ident, "removed": 1}
        return {"ok": False, "error": "not_found", "id": ident}

    def admin_clear_terminal(self, actor: str = "") -> dict[str, Any]:
        """批量清理所有已终结（delivered/cancelled/fallback/...）记录，保留在途消息。"""
        with self.lock:
            before = len(self.doc["items"])
            self.doc["items"] = [
                it for it in self.doc["items"]
                if str(it.get("status") or "") not in TERMINAL_STATUSES
            ]
            removed = before - len(self.doc["items"])
            if removed:
                self._save()
            return {"ok": True, "removed": removed}

    def claim_exhausted(self, item: dict[str, Any], now: float | None = None,
                        deadline_sec: int = CLAIM_DEADLINE_SEC,
                        max_claims: int = MAX_CLAIM_COUNT) -> bool:
        """一条 claimed 消息是否已耗尽自动确认希望，可转备选/人工。

        两条判定满足其一：
        - 被插件反复领取达到上限（在线但持续发送失败）；
        - 首次领取后超过 deadline 仍未 ack（领取后掉线/被杀，或 ack 长期丢失）。
        """
        if not isinstance(item, dict) or item.get("status") != "claimed":
            return False
        now = now if now is not None else time.time()
        try:
            claims = int(item.get("claim_count") or 0)
        except (TypeError, ValueError):
            claims = 0
        if claims >= max_claims:
            return True
        first = float(item.get("first_claimed_at")
                     or item.get("claimed_at") or item.get("ts") or 0)
        return bool(first) and now - first >= deadline_sec

    def cas_finish(self, item_id: int, from_statuses: tuple[str, ...] | list[str],
                   to_status: str, reason: str = "") -> bool:
        """状态比较并交换（CAS）：仅当当前状态在 from_statuses 内才终结。

        用于超时兜底在转企微备选前做最后确认：若插件刚好 ack 成 delivered，
        或已被其它巡检线程处理，返回 False，调用方不得再补发。
        """
        allowed = tuple(from_statuses)
        with self.lock:
            for it in self.doc["items"]:
                if int(it.get("id") or 0) != int(item_id or 0):
                    continue
                if it.get("status") not in allowed:
                    return False
                it["status"] = to_status
                it["finished_at"] = _iso()
                if reason:
                    it["finish_reason"] = str(reason)[:80]
                if to_status == "dead":
                    self._write_dead_letter(it, reason or "dead")
                    self.doc["deadLettered"] = int(self.doc.get("deadLettered") or 0) + 1
                self._save()
                return True
        return False

    def ack(self, ids: list[int]) -> int:
        want = {int(x) for x in ids if str(x).strip().isdigit()}
        if not want:
            return 0
        n = 0
        with self.lock:
            for it in self.doc["items"]:
                # 只有仍在途（待拉取/已领取）的消息才能被迟到 ack 转成送达；
                # 已被超时裁决/备选抢占的终态（cancelled/fallback/expired 等）
                # 不允许 ack 覆盖，否则会和企微备选补发形成状态与渠道双发混乱。
                if int(it.get("id") or 0) in want and \
                        it.get("status") in ("pending", "claimed"):
                    it["status"] = "delivered"
                    it["delivered_at"] = _now()
                    n += 1
            if n:
                self._save()
        return n

    def fail(self, results: list[dict[str, Any]]) -> dict[str, int]:
        """插件回传发送失败明细：记录原因与次数。

        只有“目标为空/目标非法”这类永久错误才立即终结并交备选；锁屏挂起、
        发送超时、微信短暂无响应等暂时失败不按固定次数砍单，保持在途，由领取
        租约（CLAIM_DEADLINE_SEC / MAX_CLAIM_COUNT）到期后统一 CAS 裁决，避免
        手机恢复发送与服务器企微备选补发形成双发。
        """
        out = {"failed": 0, "finished": 0, "retried": 0}
        if not isinstance(results, list):
            return out
        with self.lock:
            for rec in results:
                if not isinstance(rec, dict):
                    continue
                try:
                    ident = int(rec.get("id") or 0)
                except (TypeError, ValueError):
                    continue
                if not ident:
                    continue
                reason = str(rec.get("reason") or "send_failed")[:80]
                permanent = reason.startswith("no_target") or \
                    reason.startswith("invalid_target")
                for it in self.doc["items"]:
                    if int(it.get("id") or 0) != ident:
                        continue
                    if it.get("status") in TERMINAL_STATUSES:
                        break
                    fails = int(it.get("fail_count") or 0) + 1
                    it["fail_count"] = fails
                    it["last_error"] = reason
                    it["last_fail_at"] = _iso()
                    out["failed"] += 1
                    if permanent:
                        it["status"] = "cancelled"
                        it["finished_at"] = _iso()
                        it["finish_reason"] = reason[:60] or "invalid_target"
                        out["finished"] += 1
                    else:
                        # 暂时失败：维持已领取在途状态，等待插件下轮重试或租约裁决。
                        it["status"] = "claimed"
                        out["retried"] += 1
                    break
            if out["failed"]:
                self._save()
        return out

    def code_ok(self, code: str) -> bool:
        code = str(code or "").strip()
        if not code:
            return False
        dynamic = ""
        if self.code_provider is not None:
            try:
                dynamic = str(self.code_provider() or "").strip()
            except Exception:
                dynamic = ""
        for expected in ([dynamic] if dynamic else []) + self.codes:
            if hmac.compare_digest(code, expected):
                return True
        return False

    def authorized(self, token: str) -> bool:
        token = str(token or "").strip()
        if not token:
            return False
        if self.token and hmac.compare_digest(token, self.token):
            return True
        if self.token_verifier is not None:
            try:
                return bool(self.token_verifier(token))
            except Exception:
                return False
        return False

    def stats(self) -> dict[str, Any]:
        with self.lock:
            items = self.doc["items"]
            pending_only = sum(1 for x in items if x.get("status") == "pending")
            claimed_n = sum(1 for x in items if x.get("status") == "claimed")
            dead_n = sum(1 for x in items if x.get("status") in ("dead", "cancelled", "expired"))
            # 兼容旧字段：pending 仍表示“尚未确认送达”的 pending+claimed。
            pending = pending_only + claimed_n
            oldest_pending_age = 0
            oldest_claimed_age = 0
            now_ts = time.time()
            for x in items:
                st = x.get("status")
                if st == "pending":
                    oldest_pending_age = max(
                        oldest_pending_age, int(now_ts - float(x.get("ts") or now_ts)))
                elif st == "claimed":
                    base = float(x.get("first_claimed_at") or x.get("claimed_at") or now_ts)
                    oldest_claimed_age = max(oldest_claimed_age, int(now_ts - base))
            last_at = str(self.doc.get("lastPullAt") or "")
            last_ts = float(self.doc.get("lastPullTs") or 0)
            if not last_ts and last_at:
                try:
                    last_ts = time.mktime(time.strptime(last_at, "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    last_ts = 0
            age = int(max(0, time.time() - last_ts)) if last_ts > 0 else -1
            return {"ok": True, "service": "wx-robot", "total": len(items),
                    "pending": pending, "delivered": len(items) - pending,
                    "pendingOnly": pending_only, "claimed": claimed_n,
                    "terminalUnsent": dead_n,
                    "oldestPendingAgeSec": oldest_pending_age,
                    "oldestClaimedAgeSec": oldest_claimed_age,
                    "deadLettered": int(self.doc.get("deadLettered") or 0),
                    "overflowDropped": int(self.doc.get("overflowDropped") or 0),
                    "emptyTargetEnqueued": int(self.doc.get("emptyTargetEnqueued") or 0),
                    "tokenConfigured": bool(self.token or self.token_issuer or self.token_verifier),
                    "codesConfigured": len(self.codes) + (1 if self.code_provider else 0),
                    "lastPullAt": last_at,
                    "lastPullIp": str(self.doc.get("lastPullIp") or ""),
                    "lastPullTs": last_ts,
                    "pullAgeSec": age,
                    "neverPulled": age < 0,
                    "time": _iso()}

    def liveness(self) -> dict[str, Any]:
        """免鉴权存活探针：只给最小字段，不暴露 IP、队列规模和配置情况。"""
        return {"ok": True, "service": "wx-robot", "time": _iso()}


def _bearer(handler: Any) -> str:
    raw = ""
    try:
        raw = str(handler.headers.get("Authorization") or "")
    except Exception:
        pass
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    try:
        return str(handler.headers.get("X-Robot-Token") or "").strip()
    except Exception:
        return ""


class RobotBindings:
    """微信好友 wxid 与公寓管家通知用户的绑定关系。

    绑定流程：
    1. 用户私聊机器人发送「绑定」；
    2. 插件把 wxid 交给 /api/robot/bind/request，服务端生成一条不展示的
       链接令牌，返回 /bind?t=xxx；
    3. 插件只回复链接，不再自动下发绑定码；
    4. 用户打开链接，填写管理员提供的 8 位机器人绑定码和公寓管家用户名，服务端同时校验链接令牌与全局绑定码；绑定链接 10 分钟有效。
    5. 确认后保存 wxid ↔ userToken，并入队一条私聊「绑定成功」。
    """

    TOKEN_TTL = 10 * 60

    def __init__(self, path: str | Path, user_lookup: Any = None,
                 code_provider: Any = None):
        self.path = Path(path)
        self.user_lookup = user_lookup if callable(user_lookup) else None
        self.code_provider = code_provider if callable(code_provider) else None
        self.lock = threading.RLock()
        # 绑定码/用户名尝试失败计数（进程内即可；链接本身只有 10 分钟有效期）。
        self._token_fails: dict[str, list[float]] = {}
        self._ip_fails: dict[str, list[float]] = {}
        self.doc = self._load()

    def _recent_fails(self, bucket: dict[str, list[float]], key: str,
                      now: float, window: int = CONFIRM_WINDOW_SEC) -> list[float]:
        if not key:
            return []
        hits = [t for t in bucket.get(key, []) if now - t < window]
        bucket[key] = hits
        return hits

    def _record_fail(self, token: str, client_ip: str, now: float) -> None:
        if token:
            self._token_fails.setdefault(token, []).append(now)
        if client_ip:
            self._ip_fails.setdefault(client_ip, []).append(now)

    def _clear_fails(self, token: str, client_ip: str) -> None:
        self._token_fails.pop(token, None)
        if client_ip:
            self._ip_fails.pop(client_ip, None)

    def _load(self) -> dict[str, Any]:
        try:
            if self.path.exists():
                with self.path.open("r", encoding="utf-8") as fh:
                    obj = json.load(fh)
                if isinstance(obj, dict):
                    codes = obj.get("codes") if isinstance(obj.get("codes"), dict) else {}
                    # 旧版本令牌有效期 30 天；现在统一按 10 分钟收口，避免已发出的长链接一直有效。
                    for rec in codes.values():
                        if not isinstance(rec, dict):
                            continue
                        try:
                            created = float(rec.get("createdAt") or 0)
                            expires = float(rec.get("expiresAt") or 0)
                            if created > 0 and expires > created + self.TOKEN_TTL:
                                rec["expiresAt"] = created + self.TOKEN_TTL
                        except Exception:
                            pass
                    return {
                        "version": 1,
                        "bindings": obj.get("bindings") if isinstance(obj.get("bindings"), dict) else {},
                        "codes": codes,
                    }
        except Exception:
            pass
        return {"version": 1, "bindings": {}, "codes": {}}

    def _save(self) -> None:
        _atomic_write(self.path, self.doc)

    def _purge_codes(self) -> None:
        now = _now()
        codes = self.doc.get("codes") or {}
        for key in list(codes.keys()):
            if float((codes.get(key) or {}).get("expiresAt") or 0) <= now:
                codes.pop(key, None)

    def binding_for_user(self, user_token: str) -> dict[str, Any] | None:
        token = str(user_token or "").strip()
        if not token:
            return None
        with self.lock:
            b = (self.doc.get("bindings") or {}).get(token)
            if not isinstance(b, dict):
                return None
            if not str(b.get("wxid") or "").strip():
                return None
            if b.get("enabled", True) is False:
                return None
            return dict(b)

    def binding_by_wxid(self, wxid: str) -> dict[str, Any] | None:
        wxid = str(wxid or "").strip()
        if not wxid:
            return None
        with self.lock:
            for token, b in (self.doc.get("bindings") or {}).items():
                if isinstance(b, dict) and str(b.get("wxid") or "") == wxid:
                    out = dict(b)
                    out["userToken"] = token
                    return out
        return None

    def list_bindings(self) -> list[dict[str, Any]]:
        with self.lock:
            out = []
            for token, b in (self.doc.get("bindings") or {}).items():
                if not isinstance(b, dict):
                    continue
                wxid = str(b.get("wxid") or "")
                out.append({
                    "userToken": str(token),
                    "username": str(b.get("username") or ""),
                    "wxid": wxid,
                    "wxidMasked": (wxid[:6] + "…" + wxid[-4:]) if len(wxid) > 12 else wxid,
                    "wxName": str(b.get("wxName") or ""),
                    "enabled": b.get("enabled", True) is not False,
                    "boundAt": str(b.get("boundAt") or ""),
                })
            return sorted(out, key=lambda x: x.get("boundAt") or "")

    def request_code(self, wxid: str, wx_name: str = "") -> dict[str, Any]:
        """为这个微信生成绑定链接令牌；不生成/返回任何绑定码。"""
        wxid = str(wxid or "").strip()
        if not wxid or wxid.endswith("@chatroom"):
            return {"ok": False, "error": "invalid_wxid", "message": "请用微信私聊机器人，不要发在群里"}
        existing = self.binding_by_wxid(wxid)
        if existing:
            return {"ok": True, "already": True, "username": existing.get("username") or "",
                    "userToken": existing.get("userToken") or ""}
        with self.lock:
            self._purge_codes()
            codes = self.doc.setdefault("codes", {})
            # 同一微信重复发「绑定」复用同一条仍有效的链接，避免旧链接提前失效。
            token = ""
            for key, rec in codes.items():
                if isinstance(rec, dict) and str(rec.get("wxid") or "") == wxid \
                        and float(rec.get("expiresAt") or 0) > _now():
                    token = key
                    break
            if not token:
                token = secrets.token_urlsafe(24)
                while token in codes:
                    token = secrets.token_urlsafe(24)
                now = _now()
                codes[token] = {"wxid": wxid, "wxName": str(wx_name or "")[:80],
                                "createdAt": now, "expiresAt": now + self.TOKEN_TTL}
                self._save()
        return {"ok": True, "already": False, "bindToken": token,
                "expiresIn": self.TOKEN_TTL}

    def confirm(self, code: str, username: str, token: str = "",
                client_ip: str = "") -> dict[str, Any]:
        code = str(code or "").strip()
        username = str(username or "").strip()
        token = str(token or "").strip()
        client_ip = str(client_ip or "").strip()
        if not code or not username:
            return {"ok": False, "error": "missing_fields",
                    "message": "机器人绑定码和用户名都要填"}
        now = time.time()
        with self.lock:
            self._purge_codes()
            rec = (self.doc.get("codes") or {}).get(token)
            if not isinstance(rec, dict):
                return {"ok": False, "error": "link_invalid",
                        "message": "绑定链接已失效，回微信重新发「绑定」"}
            wxid = str(rec.get("wxid") or "")
            wx_name = str(rec.get("wxName") or "")
            token_fails = self._recent_fails(self._token_fails, token, now)
            ip_fails = self._recent_fails(self._ip_fails, client_ip, now)
            if len(token_fails) >= CONFIRM_TOKEN_MAX_FAILS or \
                    len(ip_fails) >= CONFIRM_IP_MAX_FAILS:
                # 失败过多直接作废这条链接，用户需要回微信重新获取，避免在线暴力猜 8 位码。
                self.doc.get("codes", {}).pop(token, None)
                self._save()
                return {"ok": False, "error": "confirm_locked",
                        "message": "错误次数过多，本条绑定链接已失效，请回微信重新发「绑定」"}
        expected = ""
        if self.code_provider is not None:
            try:
                expected = str(self.code_provider() or "").strip()
            except Exception:
                expected = ""
        if not expected or not hmac.compare_digest(code, expected):
            with self.lock:
                self._record_fail(token, client_ip, now)
                left = max(0, CONFIRM_TOKEN_MAX_FAILS
                           - len(self._recent_fails(self._token_fails, token, now)))
            hint = f"，还可尝试 {left} 次" if left else ""
            return {"ok": False, "error": "robot_code_invalid",
                    "message": "机器人绑定码不对或已过期，请到服务器后台查看最新的 8 位码" + hint}
        matches: list[dict[str, Any]] = []
        if self.user_lookup is not None:
            try:
                raw = self.user_lookup(username) or []
            except Exception:
                raw = []
            for item in raw:
                if isinstance(item, dict) and str(item.get("token") or "").strip():
                    matches.append(item)
                elif isinstance(item, str) and item.strip():
                    matches.append({"token": item.strip(), "username": username})
        if not matches or len(matches) > 1:
            # 不区分“用户不存在”和“存在同名用户”，避免持有有效链接者枚举后台用户名。
            if not matches:
                with self.lock:
                    self._record_fail(token, client_ip, now)
            return {"ok": False, "error": "invalid_identity",
                    "message": "绑定信息不正确，请核对用户名后重试；"
                               "用户名需与公寓管家后台显示的一致，仍不行请联系管理员"}
        # 用户名匹配成功，清掉本条链接/来源的失败计数（此时 token 仍是链接令牌）。
        with self.lock:
            self._clear_fails(token, client_ip)
        token = str(matches[0].get("token") or "").strip()
        real_name = str(matches[0].get("username") or username).strip()
        with self.lock:
            self._purge_codes()
            # 同一个微信只允许绑定一个用户；同一个用户也只保留最新微信。
            for old_token, b in list((self.doc.get("bindings") or {}).items()):
                if not isinstance(b, dict):
                    continue
                if old_token == token or str(b.get("wxid") or "") == wxid:
                    self.doc["bindings"].pop(old_token, None)
            self.doc.setdefault("bindings", {})[token] = {
                "wxid": wxid,
                "wxName": wx_name[:80],
                "username": real_name[:80],
                "enabled": True,
                "boundAt": _iso(),
            }
            for key in [k for k, v in (self.doc.get("codes") or {}).items()
                        if (v or {}).get("wxid") == wxid]:
                self.doc["codes"].pop(key, None)
            self._save()
        return {"ok": True, "username": real_name, "wxid": wxid,
                "userToken": token}

    def unbind_user(self, user_token: str) -> dict[str, Any]:
        token = str(user_token or "").strip()
        with self.lock:
            b = (self.doc.get("bindings") or {}).pop(token, None)
            if b:
                self._save()
        return {"ok": bool(b), "removed": bool(b)}

    def unbind_wxid(self, wxid: str) -> dict[str, Any]:
        wxid = str(wxid or "").strip()
        removed = 0
        with self.lock:
            for token, b in list((self.doc.get("bindings") or {}).items()):
                if isinstance(b, dict) and str(b.get("wxid") or "") == wxid:
                    self.doc["bindings"].pop(token, None)
                    removed += 1
            if removed:
                self._save()
        return {"ok": bool(removed), "removed": removed}


def _send_html(handler: Any, text: str, code: int = 200) -> bool:
    body = str(text or "").encode("utf-8")
    try:
        handler.send_response(code)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)
    except Exception:
        pass
    return True


def bind_page_html(token: str = "") -> str:
    token = html.escape(str(token or ""))
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>绑定微信通知</title>
<style>
body{{margin:0;background:#f2f2f7;font:16px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;color:#1c1c1e}}
.wrap{{max-width:520px;margin:0 auto;padding:28px 18px}}
.card{{background:#fff;border-radius:18px;padding:22px;box-shadow:0 2px 12px rgba(0,0,0,.05)}}
h1{{font-size:21px;margin:0 0 8px}}
p{{color:#6e6e73;margin:8px 0}}
label{{display:block;margin:18px 0 6px;font-weight:600}}
input{{width:100%;box-sizing:border-box;border:1px solid #d1d1d6;border-radius:10px;padding:13px;font-size:17px}}
button{{width:100%;margin-top:18px;border:0;border-radius:12px;padding:14px;background:#007aff;color:#fff;font-size:17px;font-weight:600}}
#msg{{margin-top:14px;min-height:24px;color:#2c8a4b}}
#msg.err{{color:#c62828}}
</style></head><body><div class="wrap"><div class="card">
<h1>绑定微信通知</h1>
<p>填写机器人绑定码（8 位，联系管理员获取）和你在公寓管家里的用户名即可绑定。链接 10 分钟内有效，过期回微信重新发送「绑定」获取最新链接。绑定后，电表、经营、待办等通知会直接发到这个微信。</p>
<input id="token" type="hidden" value="{token}">
<label>机器人绑定码（8 位）</label><input id="code" maxlength="8" inputmode="numeric" placeholder="输入 8 位绑定码" autocomplete="off">
<label>公寓管家用户名</label><input id="username" placeholder="输入你的用户名" autocomplete="off">
<button id="ok">确认绑定</button><div id="msg"></div>
</div></div>
<script>
document.getElementById('ok').onclick=async function(){{
  const msg=document.getElementById('msg'); msg.className=''; msg.textContent='提交中…';
  try{{
    const r=await fetch('/api/robot/bind/confirm',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{token:document.getElementById('token').value.trim(),code:document.getElementById('code').value.trim(),username:document.getElementById('username').value.trim()}})}});
    const d=await r.json();
    if(d.ok){{msg.textContent='绑定成功：'+d.username+'。机器人会再发一条确认消息给你。';}}
    else{{msg.className='err'; msg.textContent=d.message||d.error||'绑定失败';}}
  }}catch(e){{msg.className='err'; msg.textContent='网络失败：'+e.message;}}
}};
</script></body></html>"""


def route_bind_page(handler: Any, queue: RobotQueue) -> bool:
    raw = str(getattr(handler, "path", "") or "")
    parsed = urllib.parse.urlparse(raw)
    clean = parsed.path.rstrip("/") or "/"
    if clean != "/bind":
        return False
    qs = urllib.parse.parse_qs(parsed.query)
    # 新链接用不展示的 t=令牌；旧 code= 链接在过渡期仍可打开。
    token = (qs.get("t") or qs.get("code") or [""])[0]
    return _send_html(handler, bind_page_html(token))



def route_request(handler: Any, method: str, path: str, queue: RobotQueue) -> bool:
    """返回 True 表示已处理；False 表示不是机器人路由。"""
    raw = str(getattr(handler, "path", "") or "")
    parsed = urllib.parse.urlparse(raw)
    clean = parsed.path.rstrip("/") or "/"
    if clean != PREFIX and not clean.startswith(PREFIX + "/"):
        return False

    def send(code: int, obj: dict[str, Any]) -> bool:
        try:
            handler._send(obj, code)
        except Exception:
            pass
        return True

    method = method.upper()
    sub = clean[len(PREFIX):].strip("/")

    if sub == "health" and method == "GET":
        # 匿名只给存活探针；带有效机器人令牌才返回队列明细/最近拉取 IP，
        # 避免未授权者探测在线状态、服务器 IP 和积压规模。
        bearer = _bearer(handler)
        if bearer and queue.authorized(bearer):
            return send(200, queue.stats())
        return send(200, queue.liveness())

    # 绑定确认页是公开的：链接令牌只用来识别哪个微信，绑定码必须填后台 8 位码。
    if sub == "bind/confirm" and method == "POST":
        if queue.bindings is None:
            return send(503, {"ok": False, "error": "bindings_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        confirm_ip = str(getattr(handler, "client_address", ("",))[0] or "")
        res = queue.bindings.confirm(body.get("code"), body.get("username"),
                                     body.get("token") or "",
                                     client_ip=confirm_ip)
        if res.get("ok"):
            # 绑定成功通知也走队列，由插件以私聊形式发回给用户。
            try:
                queue.enqueue("system", "robot_bind_ok", "微信通知绑定成功",
                              f"已绑定公寓管家用户：{res.get('username')}。\n"
                              "之后电表、经营、待办、系统通知会直接发到这个微信；房源动态仍发到房源播报群。",
                              data={"source": "robot-bind", "username": res.get("username")},
                              idem_key=f"robot-bind-ok-{res.get('userToken')}",
                              target_user=str(res.get("wxid") or ""),
                              user_token=str(res.get("userToken") or ""))
            except Exception:
                pass
        return send(200 if res.get("ok") else 400, res)

    # 接入码换令牌：插件只填后台的只读接入码（默认 4 位 9823），不把固定令牌暴露在设置页。
    if sub == "token" and method == "POST":
        if not queue.token and not queue.token_issuer:
            return send(503, {"ok": False, "error": "robot_token_not_configured"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        code = str(body.get("code") or "").strip()
        ip = str(getattr(handler, "client_address", ("",))[0] or "")
        now = _now()
        with RobotQueue._fail_lock:
            fails = [t for t in RobotQueue._fails.get(ip, []) if now - t < 600]
            RobotQueue._fails[ip] = fails
            if len(fails) >= 10:
                return send(429, {"ok": False, "error": "too_many_attempts"})
            if not queue.code_ok(code):
                fails.append(now)
                RobotQueue._fails[ip] = fails
                return send(401, {"ok": False, "error": "invalid_enroll_code"})
        if queue.token_issuer is not None:
            try:
                token = str(queue.token_issuer("微信推送机器人") or "").strip()
            except Exception:
                token = ""
            if not token:
                return send(503, {"ok": False, "error": "robot_token_issue_failed"})
        else:
            token = queue.token
        return send(200, {"ok": True, "token": token, "scope": "robot"})

    if not queue.token and not queue.token_verifier and not queue.token_issuer:
        return send(503, {"ok": False, "error": "robot_token_not_configured"})
    got = _bearer(handler)
    if not queue.authorized(got):
        return send(401, {"ok": False, "error": "invalid_robot_token"})

    # 云端下发配置（插件/看门狗拉取）：只含非敏感开关与节奏参数。
    if sub == "config" and method == "GET":
        cs = getattr(queue, "config_store", None)
        if cs is not None:
            try:
                return send(200, cs.device_config())
            except Exception:
                log.exception("读取机器人云端配置失败，回落内置默认")
        try:
            from robot_telemetry import DEFAULT_DEVICE_CONFIG
            return send(200, {"ok": True, "configVersion": 1, **DEFAULT_DEVICE_CONFIG})
        except Exception:
            return send(200, {"ok": True, "configVersion": 1})

    # 插件/看门狗批量日志上报：只落盘排查，不触发任何推送。
    if sub == "logs" and method == "POST":
        ls = getattr(queue, "log_store", None)
        if ls is None:
            return send(503, {"ok": False, "error": "log_store_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        try:
            res = ls.ingest(body)
        except Exception:
            log.exception("机器人日志入库失败")
            return send(500, {"ok": False, "error": "log_ingest_failed"})
        return send(200 if res.get("ok") else 400, res)

    # 管理员私聊指令：插件把好友发来的文本原样转给服务端，服务端判定角色后回文案。
    if sub == "command" and method == "POST":
        if queue.command_handler is None:
            return send(503, {"ok": False, "error": "command_handler_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        wxid = str(body.get("wxid") or "").strip()
        try:
            res = queue.command_handler(wxid,
                                        str(body.get("wxName") or ""),
                                        str(body.get("text") or ""))
        except Exception as exc:
            log.exception("机器人指令处理失败")
            return send(500, {"ok": False, "error": "command_failed",
                              "message": str(exc)[:120]})
        if not isinstance(res, dict):
            return send(200, {"ok": False})

        # 指令回复也走统一下行队列：插件发送失败/锁屏/ack 丢失时可由队列重试与补签收，
        # 不再“HTTP 回一次、插件直发失败就丢”。入队后把响应里的 reply 清空，
        # 旧版插件看到空 reply 不会同步直发，实际消息由 pull 通道按私聊下发，避免双发。
        reply = res.get("reply")
        can_queue = (not res.get("ignored") and wxid and
                     isinstance(reply, str) and reply.strip())
        if can_queue:
            try:
                rid = queue.enqueue(
                    "robot_command", "command_reply", "", reply,
                    target_user=wxid, dedupe=False, max_body=8000)
            except Exception:
                log.exception("指令回复入队失败，降级为同步返回")
                rid = None
            if rid:
                out = dict(res)
                out["queued"] = True
                out["robotId"] = rid
                out["reply"] = ""
                return send(200, out)
        return send(200, res)

    # 房源播报群：插件在房源群打开设置页，点「抓当前群」时读/写服务器。
    if sub == "house/group" and method == "GET":
        detail = {"groupId": "", "groupName": "", "updatedAt": "", "source": ""}
        detail_getter = getattr(queue, "house_group_detail_getter", None)
        if detail_getter is not None:
            try:
                got = detail_getter()
                if isinstance(got, dict):
                    for key in detail:
                        detail[key] = str(got.get(key) or "")[:80] if key != "groupId" \
                            else str(got.get(key) or "")[:256]
            except Exception:
                detail = {key: "" for key in detail}
        if not detail.get("groupId"):
            # 兼容只注入字符串 getter 的旧宿主。
            getter = getattr(queue, "house_group_getter", None)
            if getter is not None:
                try:
                    detail["groupId"] = str(getter() or "")
                except Exception:
                    detail["groupId"] = ""
        return send(200, {"ok": True, **detail})
    if sub == "house/group" and method == "POST":
        setter = getattr(queue, "house_group_setter", None)
        if setter is None:
            return send(503, {"ok": False, "error": "house_group_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        group = str(body.get("groupId") or "").strip()
        if not group.endswith("@chatroom"):
            return send(400, {"ok": False, "error": "bad_group_id"})
        group_name = str(body.get("groupName") or "").strip()[:80]
        res = setter(group, "plugin", group_name)
        if not isinstance(res, dict):
            res = {"ok": False, "error": "house_group_save_failed"}
        return send(200 if res.get("ok") else 400, res)

    # 麻将群：插件在麻将群打开设置页，点「设为麻将播报群」时调用。
    if sub == "mahjong/group" and method == "GET":
        getter = getattr(queue, "mahjong_getter", None)
        group = ""
        if getter is not None:
            try:
                group = str(getter() or "")
            except Exception:
                group = ""
        return send(200, {"ok": True, "groupId": group})
    if sub == "mahjong/group" and method == "POST":
        if queue.mahjong_setter is None:
            return send(503, {"ok": False, "error": "mahjong_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        group = str(body.get("groupId") or "").strip()
        if not group.endswith("@chatroom"):
            return send(400, {"ok": False, "error": "bad_group_id"})
        res = queue.mahjong_setter(group, "plugin")
        return send(200 if res.get("ok") else 400, res)
    # 群聊 @机器人 查询：插件只转发命中的文本，服务端只读账本生成回复。
    if sub == "mahjong/query" and method == "POST":
        query_handler = getattr(queue, "mahjong_query", None)
        if query_handler is None:
            return send(503, {"ok": False, "error": "mahjong_query_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        group = str(body.get("groupId") or "").strip()
        text = str(body.get("text") or "").strip()
        sender_id = str(body.get("senderWxid") or body.get("fromWxid") or "").strip()
        sender_name = str(body.get("senderName") or body.get("wxName") or "").strip()
        if not group.endswith("@chatroom") or not text:
            return send(400, {"ok": False, "error": "bad_query"})
        try:
            res = query_handler(text, group_id=group,
                                sender_id=sender_id, sender_name=sender_name)
        except Exception as exc:
            log.exception("麻将群查询失败 text=%r", text[:40])
            return send(500, {"ok": False, "error": "query_failed",
                              "message": str(exc)[:120]})
        if isinstance(res, dict):
            reply_text = str(res.get("reply") or "")
            log.info(
                "麻将群查询 group=…%s text=%r cmd=%s reply_len=%d ok=%s "
                "sender_wxid=%s sender_name_len=%d mention_wxid=%s mention_name_len=%d reply_at=%s",
                group[-8:], text[:40], res.get("command") or "-",
                len(reply_text), res.get("ok"),
                "yes" if sender_id else "no", len(sender_name),
                "yes" if str(res.get("mentionWxid") or "").strip() else "no",
                len(str(res.get("mentionName") or "").strip()),
                reply_text.startswith("@"),
            )
        return send(200, res if isinstance(res, dict) else {"ok": False})
    if sub == "mahjong/test" and method == "POST":
        if queue.mahjong_tester is None:
            return send(503, {"ok": False, "error": "mahjong_unavailable"})
        res = queue.mahjong_tester()
        return send(200 if res.get("ok") else 400, res)

    # 米兰公馆公众号「充值成功通知」：机器人插件捕获后上报，写总库并按登记关系推送。
    if sub == "recharge/report" and method == "POST":
        if queue.recharge_reporter is None:
            return send(503, {"ok": False, "error": "recharge_library_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        try:
            res = queue.recharge_reporter(body)
        except Exception as exc:
            log.exception("充值上报失败")
            return send(500, {"ok": False, "error": "recharge_report_failed",
                              "message": str(exc)[:120]})
        return send(200 if res.get("ok") else 400, res)

    if sub == "recharge/heartbeat" and method == "POST":
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        res = {"ok": True, "at": _iso()}
        if queue.recharge_heartbeat is not None:
            try:
                extra = queue.recharge_heartbeat(body)
                if isinstance(extra, dict):
                    res.update(extra)
            except Exception:
                log.exception("充值心跳处理失败")
        return send(200, res)

    # 插件在私聊收到「绑定」后调用这里；只返回链接令牌和手机可打开的链接，不下发绑定码。
    if sub == "bind/request" and method == "POST":
        if queue.bindings is None:
            return send(503, {"ok": False, "error": "bindings_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        res = queue.bindings.request_code(body.get("wxid"), body.get("wxName") or "")
        if not res.get("ok"):
            return send(400, res)
        if not res.get("already"):
            host = str(handler.headers.get("X-Forwarded-Host")
                       or handler.headers.get("Host") or "").strip()
            if host and all(c.isalnum() or c in ".-:_" for c in host):
                res["url"] = f"http://{host}/bind?t={urllib.parse.quote(str(res.get('bindToken') or ''))}"
        return send(200, res)

    # 私聊收到「解绑」：按 wxid 解绑，不需要用户知道内部 token。
    if sub == "bind/unbind" and method == "POST":
        if queue.bindings is None:
            return send(503, {"ok": False, "error": "bindings_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        wxid = str(body.get("wxid") or "").strip()
        token = str(body.get("userToken") or "").strip()
        if token:
            res = queue.bindings.unbind_user(token)
        elif wxid:
            res = queue.bindings.unbind_wxid(wxid)
        else:
            res = {"ok": False, "error": "missing_wxid"}
        return send(200 if res.get("ok") else 400, res)

    # 插件设置页/管理台查当前微信绑定的是谁。
    if sub == "bind/status" and method == "GET":
        if queue.bindings is None:
            return send(503, {"ok": False, "error": "bindings_unavailable"})
        q = urllib.parse.parse_qs(parsed.query)
        wxid = str((q.get("wxid") or [""])[0]).strip()
        b = queue.bindings.binding_by_wxid(wxid) if wxid else None
        if not b:
            return send(200, {"ok": True, "bound": False})
        return send(200, {"ok": True, "bound": True,
                          "username": b.get("username") or "",
                          "wxName": b.get("wxName") or "",
                          "boundAt": b.get("boundAt") or ""})

    if sub == "pull" and method == "GET":
        q = urllib.parse.parse_qs(parsed.query)
        try:
            since = int((q.get("since") or ["0"])[0])
        except Exception:
            since = 0
        try:
            limit = int((q.get("limit") or ["20"])[0])
        except Exception:
            limit = 20
        ip = str(getattr(handler, "client_address", ("",))[0] or "")
        # 插件顺带上报自身微信号与昵称（0.5.13+），只用于后台展示，不参与推送。
        self_usr = (q.get("self") or [""])[0]
        wx_name = (q.get("wxName") or [""])[0]
        if self_usr or wx_name:
            queue.note_presence(self_usr, wx_name)
        return send(200, {"ok": True, "items": queue.pull(since, limit, ip), "now": _iso()})

    if sub in ("ack", "fail") and method == "POST":
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        ids = body.get("ids")
        if not isinstance(ids, list):
            ids = []
        n = queue.ack(ids)
        fails = body.get("fails")
        if not isinstance(fails, list):
            fails = body.get("results")
        f = queue.fail(fails if isinstance(fails, list) else [])
        return send(200, {"ok": True, "acked": n,
                          "failed": f.get("failed", 0),
                          "finished": f.get("finished", 0)})

    # 手动投一条测试事件到队列；插件拉到后会转发到群，用于端到端验收。
    if sub == "test" and method == "POST":
        stamp = _iso()
        group = queue.default_group()
        if not group:
            # 没有明确群目标就不要入队：这条消息会让插件中断整轮发送，
            # 把后面的房源/指令消息一起堵死，后台看起来就是“在线但不推送”。
            return send(409, {"ok": False, "error": "robot_house_group_not_configured",
                              "message": "还没有设置房源播报群，先在插件里抓群或后台配置群 ID"})
        eid = queue.enqueue("robot", "test", "机器人通道测试",
                            f"这是一条来自公寓管家服务器的测试消息。\n时间：{stamp}",
                            data={"source": "robot-test", "at": stamp},
                            idem_key=f"robot-test-{time.time():.3f}",
                            target_group=group)
        return send(200, {"ok": True, "id": eid, "queued": eid is not None,
                          "targetGroup": group})

    return send(404, {"ok": False, "error": "not_found"})
