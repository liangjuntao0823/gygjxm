# -*- coding: utf-8 -*-
"""机器人设备侧配置下发与日志归集（P1.2）。

设计边界：
- 只存“可下发给插件/看门狗”的非敏感配置；服务器地址、接入码、机器人令牌、
  绑定身份等永远不进这个文件、不下发。
- 日志默认脱敏、限长、限流、按天落盘、到期清理；不存消息正文与密钥。
- 纯标准库，便于在服务器和本地直接单测；不 import meter_api/notify_hub，
  避免与收发主链路产生循环依赖。
"""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from typing import Any

# 机器人掉线判定的唯一权威范围：距离上一次 /api/robot/pull 握手超过该秒数即掉线。
OFFLINE_AFTER_SEC_DEFAULT = 60
OFFLINE_AFTER_SEC_MIN = 60
OFFLINE_AFTER_SEC_MAX = 3600

# 设备端默认配置。旧插件不识别的字段会忽略；0.5.10+ 才真正消费。
DEFAULT_DEVICE_CONFIG: dict[str, Any] = {
    "pollIntervalSec": 3,
    # 多少秒没来拉队列算机器人掉线（后台可改，60–3600）
    "offlineAfterSec": OFFLINE_AFTER_SEC_DEFAULT,
    # 消息入队后多少秒没人领/没发出去就撤销并转备选通道（后台可改，10–3600）
    "unclaimedFallbackSec": 20,
    # 发送失败渐进退避（秒）：15s -> 60s -> 300s。
    "backoffSec": [15, 60, 300],
    # 0.5.19 pull 弱网快速恢复：请求不死等、失败短退避、切网/回前台立即探测。
    "network": {
        "timeoutSec": 12,
        "resourceTimeoutSec": 25,
        "forceCancelSec": 18,
        "foregroundCancelSec": 12,
        "pullBackoffSec": [1, 2, 5, 10],
        "outageFailCount": 5,
        "outageAlertSec": 300,
        "networkChangeKick": True,
    },
    "log": {
        "level": "info",        # debug / info / warn / error
        "upload": True,         # 是否允许插件批量上报日志
        "batchMax": 50,         # 单批最多条数
        "flushSec": 30,         # 最多隔多久刷一次
        "retainDays": 14,       # 服务器保留天数
    },
    "watchdog": {
        # 看门狗日志静默归集（不推送）；掉线/恢复通知仍由机器人主通道负责，
        # 因此看门狗自己的告警推送保持关闭，避免重复刷屏。
        "uploadLogs": True,
        "alertPush": False,
        # 锁屏不强行拉起；只有亮屏且确认进程不存在时才由看门狗拉起。
        "screenOffRelaunch": False,
    },
    "features": {
        "groupCard": True,      # 设置页群名+群号尾号+重新抓取卡片
        "nickReport": True,     # 昵称/机型/版本上报
        "serialSend": True,     # 发送串行化，避免并发重入
    },
    # 临时详细日志：只对列出的设备、在到期时间前额外上报 debug 事件；
    # 到期自动失效（端上按 until 判断），不会长期泄漏正文。
    "debug": {"devices": [], "until": ""},
}

_LEVELS = {"debug", "info", "warn", "error"}
_SOURCES = {"plugin", "watchdog", "unknown"}
_DEVICE_RE = re.compile(r"[^A-Za-z0-9_.\-]")
# 手机号、长令牌、群/私聊 id 等兜底脱敏。
_RE_PHONE = re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")
_RE_CHATROOM = re.compile(r"(\d{6,})@chatroom")
_RE_WXID = re.compile(r"wxid_[A-Za-z0-9_\-]{6,}")
_RE_LONG_SECRET = re.compile(r"\b[A-Za-z0-9_\-]{24,}\b")
_RE_KV_SECRET = re.compile(
    r"(?i)((?:token|code|secret|password|passwd|apikey|api_key|access_code)"
    r"\s*[=:]\s*)([^\s,&\"']{3,})")
_MAX_MSG = 2000
_MAX_CTX_CHARS = 1500
_MAX_EVENTS_PER_REQ = 100
_RATE_WINDOW_SEC = 60
_RATE_MAX_EVENTS = 600


def _now_iso() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        try:
            os_fsync = getattr(__import__("os"), "fsync", None)
            if os_fsync:
                os_fsync(f.fileno())
        except Exception:
            pass
    tmp.replace(path)
    try:
        path.chmod(0o600)
    except Exception:
        pass


def mask_text(text: str) -> str:
    """对一段自由文本做兜底脱敏；群 id 保留末 10 位便于辨认是哪个群。"""
    s = str(text or "")
    if not s:
        return ""
    s = _RE_KV_SECRET.sub(lambda m: m.group(1) + "***", s)
    s = _RE_PHONE.sub(lambda m: m.group(0)[:3] + "****" + m.group(0)[-4:], s)
    s = _RE_WXID.sub(lambda m: m.group(0)[:6] + "***", s)

    def _chat(m: re.Match) -> str:
        gid = m.group(1)
        tail = gid[-10:] if len(gid) > 10 else gid
        return "…" + tail + "@chatroom"

    s = _RE_CHATROOM.sub(_chat, s)
    s = _RE_LONG_SECRET.sub("***", s)
    return s


def _safe_device(raw: Any) -> str:
    d = _DEVICE_RE.sub("_", str(raw or "").strip())[:64]
    return d or "unknown"


def _as_int(v: Any, lo: int, hi: int, default: int) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def normalize_offline_after_sec(value: Any,
                                 default: int = OFFLINE_AFTER_SEC_DEFAULT) -> int:
    """所有服务端展示、看门狗和在线状态共用的秒级掉线阈值归一化。"""
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    if n <= 0:
        return default
    return max(OFFLINE_AFTER_SEC_MIN, min(OFFLINE_AFTER_SEC_MAX, n))


class RobotConfigStore:
    """机器人设备配置：白名单 schema 校验 + 版本号 + 审计字段。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.lock = threading.RLock()
        self._stamp = self._file_stamp()
        self._doc = self._load()

    def _file_stamp(self):
        """文件指纹（mtime_ns+size）：外部改配置文件后进程内缓存要能感知。"""
        try:
            st = self.path.stat()
            return (st.st_mtime_ns, st.st_size)
        except Exception:
            return None

    def _maybe_reload(self) -> None:
        """配置文件被别的进程改过就重新加载，避免后台改配置不生效（需重启）。"""
        stamp = self._file_stamp()
        if stamp is None or stamp == self._stamp:
            return
        doc = self._load()
        if isinstance(doc, dict) and isinstance(doc.get("data"), dict):
            self._doc = doc
        self._stamp = stamp

    def _load(self) -> dict[str, Any]:
        if self.path.exists():
            try:
                doc = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(doc, dict) and isinstance(doc.get("data"), dict):
                    doc["version"] = int(doc.get("version") or 1)
                    return doc
            except Exception:
                pass
        return {"version": 1, "updatedAt": "", "updatedBy": "", "data": {}}

    @staticmethod
    def _validate(patch: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """按 DEFAULT_SCHEMA 裁剪/校验补丁，返回(合法嵌套补丁, 忽略字段说明)。"""
        ignored: list[str] = []
        out: dict[str, Any] = {}

        def walk(src: dict[str, Any], schema: dict[str, Any], dst: dict[str, Any],
                 prefix: str) -> None:
            for key, spec in schema.items():
                if key not in src:
                    continue
                val = src[key]
                path = f"{prefix}.{key}" if prefix else key
                if isinstance(spec, dict):
                    if not isinstance(val, dict):
                        ignored.append(path)
                        continue
                    sub: dict[str, Any] = {}
                    walk(val, spec, sub, path)
                    if sub:
                        dst[key] = sub
                elif spec == "bool":
                    if isinstance(val, bool):
                        dst[key] = val
                    else:
                        ignored.append(path)
                elif spec == "level":
                    if str(val) in _LEVELS:
                        dst[key] = str(val)
                    else:
                        ignored.append(path)
                elif isinstance(spec, tuple) and spec and spec[0] == "int":
                    _, lo, hi = spec
                    try:
                        dst[key] = max(lo, min(hi, int(val)))
                    except (TypeError, ValueError):
                        ignored.append(path)
                elif spec == "strlist":
                    if isinstance(val, list):
                        items: list[str] = []
                        for x in val:
                            if isinstance(x, str) and 0 < len(x) <= 40 and x not in items:
                                items.append(x)
                            else:
                                ignored.append(path)
                        dst[key] = items[:20]
                    else:
                        ignored.append(path)
                elif spec == "str":
                    if isinstance(val, str) and len(val) <= 40:
                        dst[key] = val
                    else:
                        ignored.append(path)
                elif spec == "backoff":
                    if (isinstance(val, list) and len(val) == 3 and
                            all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                for x in val)):
                        nums = [int(x) for x in val]
                        if all(5 <= x <= 3600 for x in nums) and nums[0] <= nums[1] <= nums[2]:
                            dst[key] = nums
                        else:
                            ignored.append(path)
                    else:
                        ignored.append(path)
                elif spec == "pullbackoff":
                    if (isinstance(val, list) and 1 <= len(val) <= 6 and
                            all(isinstance(x, (int, float)) and not isinstance(x, bool)
                                for x in val)):
                        nums = [int(x) for x in val]
                        ordered = all(nums[i] <= nums[i + 1] for i in range(len(nums) - 1))
                        if ordered and all(1 <= x <= 120 for x in nums):
                            dst[key] = nums
                        else:
                            ignored.append(path)
                    else:
                        ignored.append(path)

        schema = {
            "pollIntervalSec": ("int", 2, 60),
            "offlineAfterSec": ("int", OFFLINE_AFTER_SEC_MIN, OFFLINE_AFTER_SEC_MAX),
            "unclaimedFallbackSec": ("int", 10, 3600),
            "backoffSec": "backoff",
            "network": {
                "timeoutSec": ("int", 5, 30),
                "resourceTimeoutSec": ("int", 10, 90),
                "forceCancelSec": ("int", 8, 90),
                "foregroundCancelSec": ("int", 6, 60),
                "pullBackoffSec": "pullbackoff",
                "outageFailCount": ("int", 2, 30),
                "outageAlertSec": ("int", 60, 3600),
                "networkChangeKick": "bool",
            },
            "log": {
                "level": "level",
                "upload": "bool",
                "batchMax": ("int", 1, 200),
                "flushSec": ("int", 5, 600),
                "retainDays": ("int", 1, 90),
            },
            "watchdog": {
                "uploadLogs": "bool",
                "alertPush": "bool",
                "screenOffRelaunch": "bool",
            },
            "features": {
                "groupCard": "bool",
                "nickReport": "bool",
                "serialSend": "bool",
            },
            "debug": {
                "devices": "strlist",
                "until": "str",
            },
        }
        walk(patch, schema, out, "")
        # 顶层未知键记录但不接收，尤其防止 token/url/code 被塞进下发配置。
        known = set(schema.keys())
        for k in patch.keys():
            if k not in known:
                ignored.append(str(k))
        return out, ignored

    @staticmethod
    def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
        res = json.loads(json.dumps(base))
        for k, v in (override or {}).items():
            if isinstance(v, dict) and isinstance(res.get(k), dict):
                res[k] = RobotConfigStore._deep_merge(res[k], v)
            else:
                res[k] = v
        return res

    def data(self) -> dict[str, Any]:
        with self.lock:
            self._maybe_reload()
            return self._deep_merge(DEFAULT_DEVICE_CONFIG, self._doc.get("data") or {})

    def device_config(self) -> dict[str, Any]:
        data = self.data()
        with self.lock:
            version = int(self._doc.get("version") or 1)
        return {"ok": True, "configVersion": version, "serverTime": _now_iso(), **data}

    def admin_update(self, patch: dict[str, Any], by: str = "admin") -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("patch_must_be_object")
        clean, ignored = self._validate(patch)
        with self.lock:
            self._maybe_reload()
            merged = self._deep_merge(self._doc.get("data") or {}, clean)
            self._doc["data"] = merged
            self._doc["version"] = int(self._doc.get("version") or 1) + 1
            self._doc["updatedAt"] = _now_iso()
            self._doc["updatedBy"] = str(by or "admin")[:64]
            _atomic_write_json(self.path, self._doc)
            return {"ok": True, "configVersion": self._doc["version"],
                    "updatedAt": self._doc["updatedAt"], "ignored": ignored,
                    "config": self.device_config()}


class RobotLogStore:
    """按天/设备追加 jsonl，内存限流，到期清理；可按条件查询。"""

    # 允许进入 ctx 的标量字段（其余自由字段也只保留标量并限量）。
    _CTX_WHITELIST = {
        "id", "msgId", "room", "roomId", "group", "groupIdTail", "target",
        "status", "reason", "action", "state", "attempt", "claimCount",
        "failCount", "ageSec", "screen", "pid", "version", "build", "source",
        "event", "level", "intervalSec", "backoffSec", "lastPullAgeSec",
        # 0.5.15 插件轻量状态埋点字段（前后台/保活/拉取耗时/心跳）。
        "bgRemain", "kaPlaying", "playing", "pollAge", "lastOkAge", "retry",
        "costMs", "gapSec", "timeout", "code", "http", "items", "since",
    }

    def __init__(self, root: str | Path, retain_days: int = 14):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            self.root.chmod(0o700)
        except Exception:
            pass
        self.retain_days = max(1, min(90, int(retain_days or 14)))
        self.lock = threading.RLock()
        self._rate: dict[str, list[float]] = {}
        self._last_cleanup_day = ""

    def set_retain_days(self, days: int) -> None:
        self.retain_days = max(1, min(90, int(days or 14)))

    def _rate_ok(self, device: str, now: float, weight: int = 1) -> bool:
        window = [t for t in self._rate.get(device, []) if now - t < _RATE_WINDOW_SEC]
        if len(window) + max(1, int(weight)) > _RATE_MAX_EVENTS:
            self._rate[device] = window
            return False
        window.extend([now] * max(1, int(weight)))
        self._rate[device] = window
        return True

    @staticmethod
    def _scalar_ctx(body: dict[str, Any]) -> dict[str, Any]:
        ctx: dict[str, Any] = {}
        for k, v in body.items():
            if k in {"events", "logs", "deviceId", "source", "model", "appVersion",
                      "osVersion", "wxName", "wxid", "token", "code"}:
                continue
            if isinstance(v, (str, int, float, bool)) or v is None:
                key = str(k)[:40]
                if isinstance(v, str):
                    v = mask_text(v)[:300]
                ctx[key] = v
        # 白名单字段即使上面被跳过也不特殊处理；限制总键数。
        if len(ctx) > 24:
            ctx = dict(list(ctx.items())[:24])
        return ctx

    def _normalize_event(self, raw: Any, common: dict[str, Any],
                         now_iso: str) -> dict[str, Any] | None:
        if not isinstance(raw, dict):
            return None
        level = str(raw.get("level") or raw.get("lvl") or "info").lower()
        if level not in _LEVELS:
            level = "info"
        event = str(raw.get("event") or raw.get("action") or raw.get("type")
                    or "log")[:60]
        msg = raw.get("msg") or raw.get("message") or raw.get("text") or ""
        msg = mask_text(str(msg))[:_MAX_MSG]
        ts = raw.get("ts") or raw.get("time") or now_iso
        if isinstance(ts, (int, float)):
            try:
                ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(float(ts)))
            except Exception:
                ts = now_iso
        rec = {
            "ts": str(ts)[:32],
            "recvAt": now_iso,
            "source": common["source"],
            "device": common["device"],
            "model": common["model"][:60],
            "appVersion": common["appVersion"][:40],
            "osVersion": common["osVersion"][:40],
            "wxName": mask_text(common["wxName"])[:40],
            "level": level,
            "event": mask_text(event)[:80],
            "msg": msg,
        }
        ctx = self._scalar_ctx(raw)
        if ctx:
            try:
                rec["ctx"] = json.dumps(ctx, ensure_ascii=False)[:_MAX_CTX_CHARS]
            except Exception:
                pass
        return rec

    def ingest(self, body: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(body, dict):
            return {"ok": False, "error": "bad_json"}
        source = str(body.get("source") or "plugin").lower()
        if source not in _SOURCES:
            source = "unknown"
        device = _safe_device(body.get("deviceId") or body.get("device")
                              or body.get("model") or "unknown")
        common = {
            "source": source,
            "device": device,
            "model": str(body.get("model") or ""),
            "appVersion": str(body.get("appVersion") or body.get("version") or ""),
            "osVersion": str(body.get("osVersion") or ""),
            "wxName": str(body.get("wxName") or ""),
        }
        raw_events = body.get("events")
        if not isinstance(raw_events, list):
            raw_events = body.get("logs") if isinstance(body.get("logs"), list) else [body]
        raw_events = raw_events[:_MAX_EVENTS_PER_REQ]

        now = time.time()
        now_iso = _now_iso()
        if not self._rate_ok(device, now, len(raw_events)):
            return {"ok": True, "accepted": 0, "dropped": len(raw_events),
                    "rateLimited": True}

        day = time.strftime("%Y-%m-%d", time.localtime(now))
        day_dir = self.root / day
        day_dir.mkdir(parents=True, exist_ok=True)
        fname = f"{source}-{device}.jsonl"
        path = day_dir / fname
        accepted = 0
        with self.lock:
            try:
                with open(path, "a", encoding="utf-8") as f:
                    for raw in raw_events:
                        rec = self._normalize_event(raw, common, now_iso)
                        if rec is None:
                            continue
                        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                        accepted += 1
                try:
                    path.chmod(0o600)
                except Exception:
                    pass
            except Exception:
                return {"ok": False, "error": "write_failed", "accepted": accepted}
            self._maybe_cleanup_locked(day)
        return {"ok": True, "accepted": accepted, "dropped": len(raw_events) - accepted,
                "serverTime": now_iso}

    def _maybe_cleanup_locked(self, today: str) -> None:
        # 每天最多清理一次。
        if self._last_cleanup_day == today:
            return
        self._last_cleanup_day = today
        try:
            cutoff = time.time() - self.retain_days * 86400
            for child in self.root.iterdir():
                if not child.is_dir():
                    continue
                try:
                    # 目录名 YYYY-MM-DD；无法解析的不动。
                    t = time.mktime(time.strptime(child.name, "%Y-%m-%d"))
                except Exception:
                    continue
                if t < cutoff:
                    for f in child.glob("*.jsonl"):
                        try:
                            f.unlink()
                        except Exception:
                            pass
                    try:
                        child.rmdir()
                    except Exception:
                        pass
        except Exception:
            pass

    def query(self, date: str = "", device: str = "", source: str = "",
              level: str = "", event: str = "", keyword: str = "",
              limit: int = 200) -> dict[str, Any]:
        """按天查询（默认今天），最多回溯 7 天；倒序返回。供后台/排查使用。"""
        limit = max(1, min(1000, int(limit or 200)))
        device = _safe_device(device) if device else ""
        source = str(source or "").lower()
        level = str(level or "").lower()
        event = str(event or "").lower()
        keyword = str(keyword or "").lower()
        if date:
            days = [date]
        else:
            days = [time.strftime("%Y-%m-%d", time.localtime(time.time() - i * 86400))
                    for i in range(7)]
        rows: list[dict[str, Any]] = []
        with self.lock:
            for day in days:
                d = self.root / day
                if not d.is_dir():
                    continue
                files = sorted(d.glob("*.jsonl"), reverse=True)
                for fp in files:
                    if device and device not in fp.name:
                        continue
                    if source and not fp.name.startswith(source + "-"):
                        continue
                    try:
                        lines = fp.read_text(encoding="utf-8", errors="replace").splitlines()
                    except Exception:
                        continue
                    for line in reversed(lines[-5000:]):
                        try:
                            rec = json.loads(line)
                        except Exception:
                            continue
                        if level and rec.get("level") != level:
                            continue
                        if event and event not in str(rec.get("event") or "").lower():
                            continue
                        if keyword:
                            blob = (str(rec.get("msg") or "") +
                                    str(rec.get("event") or "") +
                                    str(rec.get("ctx") or "")).lower()
                            if keyword not in blob:
                                continue
                        rows.append(rec)
                        if len(rows) >= limit:
                            break
                    if len(rows) >= limit:
                        break
                if len(rows) >= limit:
                    break
        rows.sort(key=lambda r: str(r.get("recvAt") or r.get("ts") or ""), reverse=True)
        return {"ok": True, "count": len(rows[:limit]), "items": rows[:limit]}
