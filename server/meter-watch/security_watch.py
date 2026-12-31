#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""服务器日志型安全事件巡检。

后台应用内操作（登录、改密、备份下载等）由 admin_web 直接写入审计和通知中心；
本脚本只补充系统日志里的 SSH、Nginx 扫描和敏感文件下载事件。

设计约束：
- 只读 /var/log 下的当前日志，不读取、不移动、不删除日志文件；
- 状态文件只保存文件偏移、滚动窗口和去重时间，不保存日志正文；
- 通知复用 notify_hub 的 system 板块与安全事件订阅，不另建推送通道。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path
from typing import Any

try:  # 生产环境与 notify_hub.py 同目录；源码树运行时回退到 ../notify-hub。
    import notify_hub as nh
except ImportError:  # pragma: no cover - 源码树/单测环境
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "notify-hub"))
    import notify_hub as nh

try:  # 生产环境与 admin_sys.py 同目录；源码树运行时回退到 ../admin-console。
    import admin_sys as asym
except ImportError:  # pragma: no cover - 源码树/单测环境
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "admin-console"))
    import admin_sys as asym

HOME = Path("/opt/meter-watch")
STATE_NAME = "security_watch_state.json"
AUTH_LOG = Path("/var/log/auth.log")
NGINX_ACCESS_LOG = Path("/var/log/nginx/access.log")

WINDOW_SECONDS = 600
SSH_FAIL_THRESHOLD = 8
ADMIN_UNAUTH_THRESHOLD = 10
# 浏览器旧页面会话过期时，会在同一秒并发拉取多个后台只读接口。
# 只有同时满足“大量不同 GET 路径 + 同一 UA + 2 秒内集中出现”才降级为审计，不推送。
ADMIN_SESSION_BURST_MIN_PATHS = 8
ADMIN_SESSION_BURST_MIN_RATIO = 0.8
ADMIN_SESSION_BURST_WINDOW_SECONDS = 2
WEB_SCAN_THRESHOLD = 80
ALERT_COOLDOWN = 1800
SENSITIVE_COOLDOWN = 3600
SSH_PASSWORD_COOLDOWN = 3600

IP_RE = r"(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9a-fA-F:]+)"
AUTH_FAIL_RE = re.compile(
    r"Failed password for (?:invalid user )?(?P<user>\S+) from (?P<ip>" + IP_RE + r") port (?P<port>\d+)"
)
AUTH_INVALID_RE = re.compile(
    r"Invalid user (?P<user>\S+) from (?P<ip>" + IP_RE + r")(?: port (?P<port>\d+))?"
)
AUTH_ACCEPTED_RE = re.compile(
    r"Accepted (?P<method>publickey|password) for (?P<user>\S+) from (?P<ip>" + IP_RE + r") port \d+"
)
AUTH_RHOST_RE = re.compile(r"rhost=(?P<ip>" + IP_RE + r")")

NGINX_RE = re.compile(
    r'^(?P<ip>\S+) \S+ \S+ \[(?P<time>[^\]]+)\] '
    r'"(?P<method>[A-Z]+) (?P<path>[^" ]+)(?: [^"]*)?" '
    r'(?P<status>\d{3}) (?P<bytes>\S+) "[^"]*" "(?P<ua>[^"]*)"'
)
SENSITIVE_PATH_RE = re.compile(
    r"(?i)(?:\.(?:db|sqlite|sqlite3|sql|zip|tar\.gz|tgz|bak)(?:\.gz)?(?:$|\?))"
    r"|(?:/backups?/download(?:/|$))"
    r"|(?:/download/[^?]*(?:backup|db|sqlite|sql|zip))"
)
ADMIN_PATH_RE = re.compile(r"^/admin/api/")

EVENT_LABELS = {
    "ssh_bruteforce": "SSH 爆破尝试",
    "ssh_auto_banned": "SSH 爆破自动封禁",
    "ssh_password_login": "SSH 密码或 root 登录",
    "sensitive_file_download": "敏感文件下载",
    "web_scan_detected": "网站扫描或接口爆破",
    "admin_session_expired_burst": "后台会话过期并发请求",
}


def now_ts() -> float:
    return time.time()


def iso_time(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts if ts is not None else time.time()))


def load_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(value, dict):
            return value
    except FileNotFoundError:
        pass
    except Exception:
        # 状态文件损坏不能影响日志巡检；下一轮从文件末尾重新建立位置。
        pass
    return dict(default)


def save_json_atomic(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)
    os.chmod(path, 0o600)


def default_state() -> dict[str, Any]:
    return {"version": 1, "positions": {}, "windows": {}, "alerts": {}, "lastRunAt": ""}


def _window(state: dict[str, Any], bucket: str, key: str) -> list[float]:
    windows = state.setdefault("windows", {})
    item = windows.setdefault(bucket, {}).setdefault(key, [])
    return [float(x) for x in item if isinstance(x, (int, float))]


def _remember(state: dict[str, Any], bucket: str, key: str, ts: float,
              window_seconds: int = WINDOW_SECONDS) -> int:
    values = _window(state, bucket, key)
    cutoff = ts - window_seconds
    values = [x for x in values if x >= cutoff]
    values.append(float(ts))
    state.setdefault("windows", {}).setdefault(bucket, {})[key] = values
    return len(values)


def _should_alert(state: dict[str, Any], fingerprint: str, ts: float, cooldown: int) -> bool:
    alerts = state.setdefault("alerts", {})
    last = float(alerts.get(fingerprint) or 0)
    if ts - last < cooldown:
        return False
    alerts[fingerprint] = ts
    # 清理超过 24 小时的去重键，避免状态文件无限增长。
    stale = [k for k, v in alerts.items() if isinstance(v, (int, float)) and ts - v > 86400]
    for key in stale:
        alerts.pop(key, None)
    return True


def _count_window(state: dict[str, Any], bucket: str, key: str, ts: float, seconds: int) -> int:
    values = _window(state, bucket, key)
    cutoff = ts - seconds
    return len([x for x in values if x >= cutoff])


def _remember_admin_unauth(
    state: dict[str, Any], *, ip: str, ts: float, method: str,
    path: str, user_agent: str, status: str,
) -> tuple[int, list[dict[str, Any]]]:
    """同时保留计数窗口和请求明细，用于区分扫描器与浏览器会话过期并发拉取。"""
    count = _remember(state, "admin_unauth", ip, ts)
    details_bucket = state.setdefault("adminUnauthDetails", {})
    records = details_bucket.setdefault(ip, [])
    cutoff = ts - WINDOW_SECONDS
    records = [
        item for item in records
        if isinstance(item, dict) and float(item.get("ts") or 0) >= cutoff
    ]
    records.append({
        "ts": float(ts),
        "method": str(method or "").upper(),
        "path": str(path or "").split("?", 1)[0],
        "userAgent": str(user_agent or ""),
        "status": str(status or ""),
    })
    details_bucket[ip] = records
    return count, records


def _looks_like_expired_admin_session(records: list[dict[str, Any]]) -> bool:
    if len(records) < ADMIN_UNAUTH_THRESHOLD:
        return False

    # 先找出 2 秒内最集中的一簇；旧的零星 401 不应掩盖本次浏览器并发加载特征。
    ordered = sorted(records, key=lambda item: float(item.get("ts") or 0))
    left = 0
    best_cluster: list[dict[str, Any]] = []
    for right, item in enumerate(ordered):
        while float(item.get("ts") or 0) - float(ordered[left].get("ts") or 0) > \
                ADMIN_SESSION_BURST_WINDOW_SECONDS:
            left += 1
        cluster = ordered[left:right + 1]
        if len(cluster) > len(best_cluster):
            best_cluster = cluster

    if len(best_cluster) < ADMIN_UNAUTH_THRESHOLD:
        return False

    get_count = sum(1 for item in best_cluster if item.get("method") == "GET")
    if get_count / len(best_cluster) < ADMIN_SESSION_BURST_MIN_RATIO:
        return False

    paths = {str(item.get("path") or "") for item in best_cluster if item.get("path")}
    if len(paths) < ADMIN_SESSION_BURST_MIN_PATHS:
        return False

    uas = [str(item.get("userAgent") or "") for item in best_cluster if item.get("userAgent")]
    if not uas:
        return False
    ua_counts: dict[str, int] = {}
    for ua in uas:
        ua_counts[ua] = ua_counts.get(ua, 0) + 1
    return max(ua_counts.values()) / len(best_cluster) >= ADMIN_SESSION_BURST_MIN_RATIO


def _remember_ssh_attempt(
    state: dict[str, Any],
    *,
    ip: str,
    user: str,
    port: str = "",
    ts: float,
) -> tuple[bool, int, int]:
    """按“同一连接端口 + 用户 + 秒级时间”去重。

    sshd 对一次失败连接通常会先写 Invalid user，再写 Failed password；
    两条日志的源端口相同，不能算成两次独立连接。
    """
    keys = state.setdefault("attemptKeys", {})
    dedupe_key = f"{ip}|{port or '-'}|{user}|{int(ts)}"
    now = time.time()
    stale = [k for k, v in keys.items() if isinstance(v, (int, float)) and now - float(v) > 3600]
    for old_key in stale:
        keys.pop(old_key, None)
    if dedupe_key in keys:
        return False, _count_window(state, "ssh_attempts", ip, ts, WINDOW_SECONDS), \
            _count_window(state, "ssh_user_attempts", f"{ip}|{user}", ts, WINDOW_SECONDS)

    keys[dedupe_key] = ts
    _remember(state, "ssh_attempts", ip, ts, 3600)
    _remember(state, "ssh_user_attempts", f"{ip}|{user}", ts, 3600)
    count_10m = _count_window(state, "ssh_attempts", ip, ts, WINDOW_SECONDS)
    user_count_10m = _count_window(state, "ssh_user_attempts", f"{ip}|{user}", ts, WINDOW_SECONDS)
    return True, count_10m, user_count_10m


def parse_auth_time(line: str, fallback: float) -> float:
    raw = line[:32].strip()
    try:
        return datetime.fromisoformat(raw).timestamp()
    except Exception:
        return fallback


def parse_nginx_time(raw: str, fallback: float) -> float:
    try:
        return datetime.strptime(raw.strip(), "%d/%b/%Y:%H:%M:%S %z").timestamp()
    except Exception:
        return fallback


def _make_event(event: str, *, ts: float, ip: str = "", actor: str = "",
                method: str = "", path: str = "", status: str = "",
                user_agent: str = "", source: str = "", detail: str = "",
                count: int | None = None, result: str = "已记录") -> dict[str, Any]:
    return {
        "event": event,
        "time": iso_time(ts),
        "timestamp": ts,
        "ip": ip or "未知",
        "actor": actor or "unknown",
        "method": method,
        "path": path,
        "status": status,
        "userAgent": user_agent,
        "source": source,
        "detail": detail,
        "count": count,
        "result": result,
    }


def process_auth_lines(lines: list[str], state: dict[str, Any], now: float | None = None) -> list[dict[str, Any]]:
    ts_now = now_ts() if now is None else now
    events: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        ts = parse_auth_time(line, ts_now)
        source = str(AUTH_LOG)

        accepted = AUTH_ACCEPTED_RE.search(line)
        if accepted:
            method = accepted.group("method")
            user = accepted.group("user")
            ip = accepted.group("ip")
            if method == "password" or user == "root":
                fp = f"ssh_password:{user}:{ip}"
                if _should_alert(state, fp, ts, SSH_PASSWORD_COOLDOWN):
                    events.append(_make_event(
                        "ssh_password_login", ts=ts, ip=ip, actor=user, source=source,
                        detail=f"SSH {method} 登录成功（用户：{user}）", result="登录成功",
                    ))
            continue

        failed = AUTH_FAIL_RE.search(line) or AUTH_INVALID_RE.search(line)
        if failed:
            user = failed.group("user")
            ip = failed.group("ip")
            port = failed.groupdict().get("port") or ""
            is_new_attempt, count, _user_count = _remember_ssh_attempt(
                state, ip=ip, user=user, port=port, ts=ts
            )
            # 兼容旧状态文件里的 ssh_fail 计数，避免升级后窗口突然归零。
            legacy_count = _count_window(state, "ssh_fail", ip, ts, WINDOW_SECONDS)
            count = max(count, legacy_count)
            if is_new_attempt and count >= SSH_FAIL_THRESHOLD:
                fp = f"ssh_bruteforce:{ip}"
                if _should_alert(state, fp, ts, ALERT_COOLDOWN):
                    events.append(_make_event(
                        "ssh_bruteforce", ts=ts, ip=ip, actor=user, source=source,
                        detail=f"10 分钟内出现 {count} 次独立 SSH 失败连接/密码尝试",
                        count=count, result="爆破尝试",
                    ))

        # 部分 PAM 失败行没有 “Failed password”，但会带 rhost；只计入窗口，不单独告警。
        if "authentication failure" in line and "sshd" in line:
            rhost = AUTH_RHOST_RE.search(line)
            if rhost:
                ip = rhost.group("ip")
                count = _remember(state, "ssh_fail", ip, ts)
                if count >= SSH_FAIL_THRESHOLD:
                    fp = f"ssh_bruteforce:{ip}"
                    if _should_alert(state, fp, ts, ALERT_COOLDOWN):
                        events.append(_make_event(
                            "ssh_bruteforce", ts=ts, ip=ip, source=source,
                            detail=f"10 分钟内出现 {count} 次 SSH 认证失败",
                            count=count, result="爆破尝试",
                        ))
    return events


def process_nginx_lines(lines: list[str], state: dict[str, Any], now: float | None = None) -> list[dict[str, Any]]:
    ts_now = now_ts() if now is None else now
    events: list[dict[str, Any]] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        match = NGINX_RE.match(line)
        if not match:
            continue
        ts = parse_nginx_time(match.group("time"), ts_now)
        ip = match.group("ip")
        method = match.group("method")
        raw_path = match.group("path")
        path = raw_path.split("?", 1)[0]
        status = match.group("status")
        ua = match.group("ua")
        source = str(NGINX_ACCESS_LOG)

        if status in ("200", "206") and SENSITIVE_PATH_RE.search(path):
            fp = f"sensitive:{ip}:{path}:{status}"
            if _should_alert(state, fp, ts, SENSITIVE_COOLDOWN):
                events.append(_make_event(
                    "sensitive_file_download", ts=ts, ip=ip, method=method, path=raw_path,
                    status=status, user_agent=ua, source=source,
                    detail="Nginx 记录到敏感文件或备份下载成功", result="下载成功",
                ))

        if ADMIN_PATH_RE.match(path) and status in ("401", "403"):
            count, admin_records = _remember_admin_unauth(
                state, ip=ip, ts=ts, method=method, path=path,
                user_agent=ua, status=status,
            )
            if count >= ADMIN_UNAUTH_THRESHOLD:
                if _looks_like_expired_admin_session(admin_records):
                    fp = f"admin_session_expired:{ip}"
                    if _should_alert(state, fp, ts, ALERT_COOLDOWN):
                        event = _make_event(
                            "admin_session_expired_burst", ts=ts, ip=ip,
                            method=method, path=raw_path, status=status,
                            user_agent=ua, source=source,
                            detail=("同一浏览器在 2 秒内并发请求多个后台只读接口且均返回 401，"
                                    "符合旧页面会话过期后的前端轮询/并发加载特征；只记录审计，不按扫描爆破推送"),
                            count=count, result="会话过期并发请求",
                        )
                        event["notify"] = False
                        events.append(event)
                else:
                    fp = f"admin_unauth:{ip}"
                    if _should_alert(state, fp, ts, ALERT_COOLDOWN):
                        events.append(_make_event(
                            "web_scan_detected", ts=ts, ip=ip, method=method, path=raw_path,
                            status=status, user_agent=ua, source=source,
                            detail=f"10 分钟内后台接口未授权/越权请求 {count} 次",
                            count=count, result="未授权请求",
                        ))

        if status in ("403", "404"):
            count = _remember(state, "web_scan", ip, ts)
            if count >= WEB_SCAN_THRESHOLD:
                fp = f"web_scan:{ip}"
                if _should_alert(state, fp, ts, ALERT_COOLDOWN):
                    events.append(_make_event(
                        "web_scan_detected", ts=ts, ip=ip, method=method, path=raw_path,
                        status=status, user_agent=ua, source=source,
                        detail=f"10 分钟内出现 {count} 次 403/404 扫描请求",
                        count=count, result="扫描探测",
                    ))
    return events


def read_new_lines(path: Path, state: dict[str, Any]) -> list[str]:
    positions = state.setdefault("positions", {})
    key = str(path)
    old = positions.get(key) if isinstance(positions.get(key), dict) else {}
    try:
        stat = path.stat()
    except FileNotFoundError:
        return []

    inode = stat.st_ino
    size = stat.st_size
    old_inode = old.get("inode")
    old_offset = int(old.get("offset") or 0)
    if old_inode != inode or size < old_offset:
        offset = 0
    else:
        offset = old_offset

    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            data = handle.read()
            new_offset = handle.tell()
    except FileNotFoundError:
        return []
    except PermissionError:
        # 定时器以 ubuntu 运行且在 adm 组；若个别日志权限变化，明确跳过而不是崩溃。
        return []

    if data and not data.endswith(b"\n"):
        last_newline = data.rfind(b"\n")
        if last_newline >= 0:
            complete = data[:last_newline + 1]
            new_offset = offset + last_newline + 1
        else:
            complete = b""
            new_offset = offset
    else:
        complete = data

    positions[key] = {"inode": inode, "offset": new_offset, "size": size}
    return complete.decode("utf-8", "replace").splitlines()


def format_event_body(event: dict[str, Any]) -> str:
    label = EVENT_LABELS.get(event.get("event"), "安全事件")
    payload = dict(event)
    payload.setdefault("eventLabel", label)
    return nh.format_security_event_body(payload)[:1900]


def load_service_config(home: Path) -> dict[str, Any]:
    data = load_json(home / "service.json", {})
    return data if isinstance(data, dict) else {}


def build_hub(home: Path):
    try:
        import notify_hub as nh  # type: ignore
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "notify-hub"))
        import notify_hub as nh  # type: ignore
    return nh.HubRuntime(str(home / "notify.json"), config=load_service_config(home))


def _load_ip_ban_store(home: Path, ipban: Any | None = None) -> Any | None:
    if ipban is not None:
        return ipban
    try:
        import ip_ban  # type: ignore
    except ImportError:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        try:
            import ip_ban  # type: ignore
        except Exception:
            return None
    try:
        return ip_ban.IpBanStore(home)
    except Exception:
        return None


def write_security_audit(home: Path, event: dict[str, Any]) -> str:
    """把日志型安全事件写入后台操作日志；审计失败不能影响巡检和通知。"""
    event_key = str(event.get("event") or "security_event")
    label = EVENT_LABELS.get(event_key, str(event.get("eventLabel") or "安全事件"))
    ip = str(event.get("ip") or "")
    location = str(event.get("location") or event.get("ipLocation") or "")
    status = str(event.get("status") or "")
    result = str(event.get("result") or "")
    detail = str(event.get("detail") or "").strip()
    if result and result not in detail:
        detail = f"{result}；{detail}" if detail else result
    event_ts = ""
    try:
        event_ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(float(event.get("timestamp") or 0)))
    except (TypeError, ValueError):
        event_ts = ""
    raw_source = str(event.get("source") or "")
    if "auth.log" in raw_source:
        source_label = "系统 SSH 登录日志"
    elif "access.log" in raw_source or "nginx" in raw_source.lower():
        source_label = "系统网站访问日志"
    elif raw_source:
        source_label = raw_source
    else:
        source_label = "security-watch"
    if raw_source.startswith("/") and raw_source not in detail:
        detail = f"{detail}（日志文件：{raw_source}）" if detail else f"日志文件：{raw_source}"
    attempt_user = str(event.get("actor") or "")
    if event_key.startswith("ssh_") and attempt_user and attempt_user != "unknown" and "用户：" not in detail:
        detail = f"{detail}（尝试账号：{attempt_user}）" if detail else f"尝试账号：{attempt_user}"
    # 日志里的 actor 是被尝试/登录的系统账号，不是后台操作人；审计操作人统一记巡检服务。
    audit_actor = "security-watch"

    context = {
        "ts": event_ts,
        "event": event_key,
        "eventLabel": label,
        "eventTime": str(event.get("time") or event_ts),
        "eventResult": result,
        "eventData": event,
        "ip": ip,
        "ipLocation": location,
        "location": location,
        "userAgent": str(event.get("userAgent") or ""),
        "method": str(event.get("method") or ""),
        "path": str(event.get("path") or ""),
        "responseStatus": status,
        "source": source_label,
        "count": event.get("count"),
        "banStatus": str(event.get("banStatus") or ""),
        "banId": str(event.get("banId") or ""),
    }
    if event_key == "ssh_auto_banned" or "已自动封禁" in result:
        context["responseOk"] = True

    board = asym.SystemBoard(Path(home) / asym.AUDIT_FILE)
    return board.record(
        audit_actor,
        event_key,
        "服务器安全告警",
        detail,
        context=context,
    )


def run_once(home: Path = HOME, hub: Any | None = None, now: float | None = None,
             sources: dict[str, Path] | None = None, ipban: Any | None = None) -> list[dict[str, Any]]:
    home = Path(home)
    state_path = home / STATE_NAME
    state = load_json(state_path, default_state())
    state.setdefault("positions", {})
    state.setdefault("windows", {})
    state.setdefault("alerts", {})
    state.setdefault("attemptKeys", {})
    ts_now = now_ts() if now is None else now
    sources = sources or {"auth": AUTH_LOG, "nginx": NGINX_ACCESS_LOG}

    events: list[dict[str, Any]] = []
    auth_lines = read_new_lines(sources["auth"], state)
    events.extend(process_auth_lines(auth_lines, state, ts_now))
    nginx_lines = read_new_lines(sources["nginx"], state)
    events.extend(process_nginx_lines(nginx_lines, state, ts_now))

    ipban_store = _load_ip_ban_store(home, ipban)
    ban_records: list[dict[str, Any]] = []
    if ipban_store is not None:
        try:
            ban_records = ipban_store.evaluate_ssh(state, ts_now)
            if ban_records and hasattr(ipban_store, "request_firewall_sync"):
                ipban_store.request_firewall_sync()
        except Exception:
            # 自动封禁异常不能影响日志巡检和通知。
            ban_records = []

    bans_by_ip = {str(r.get("ip")): r for r in ban_records if isinstance(r, dict) and r.get("ip")}
    for event in events:
        ip = str(event.get("ip") or "")
        if ip and ip != "未知" and ipban_store is not None:
            try:
                location = ipban_store.location_for(ip)
                event["location"] = location.get("location") or "未知归属地"
            except Exception:
                event["location"] = "归属地查询失败"
        ban = bans_by_ip.get(ip)
        if ban:
            event["banStatus"] = ban.get("firewallMessage") or "已自动封禁"
            event["banId"] = ban.get("id")

    for record in ban_records:
        ip = str(record.get("ip") or "")
        event = _make_event(
            "ssh_auto_banned",
            ts=ts_now,
            ip=ip,
            actor=str(record.get("actor") or "security-watch"),
            source=str(AUTH_LOG),
            detail=(
                f"命中规则：{record.get('reason') or record.get('ruleId') or '自动规则'}；"
                f"命中 {record.get('hitCount') or 0} 次；"
                f"封禁时长：{record.get('durationLabel') or '7 天'}；"
                f"到期：{record.get('expiresAtText') or '永久'}"
            ),
            count=record.get("hitCount"),
            result="已自动封禁",
        )
        event["location"] = record.get("location") or "未知归属地"
        event["banStatus"] = record.get("firewallMessage") or "等待防火墙同步"
        event["banId"] = record.get("id")
        events.append(event)

    if hub is None and events:
        hub = build_hub(home)

    for event in events:
        try:
            write_security_audit(home, event)
        except Exception as exc:  # 审计失败不能影响通知和巡检状态保存
            print(f"write security audit failed: {exc}", file=sys.stderr)

        # 明确标记为“只审计不推送”的事件（例如浏览器会话过期并发请求）仍保留审计。
        if event.get("notify") is False:
            continue

        body = format_event_body(event)
        label = EVENT_LABELS.get(event["event"], "安全事件")
        title = nh.security_notice_title(
            event["event"], label, str(event.get("result") or "")
        )
        if hub is not None:
            hub.system_notice(
                title,
                body,
                event=event["event"],
                data={**event, "title": title, "body": body},
            )

    state["lastRunAt"] = iso_time(ts_now)
    save_json_atomic(state_path, state)
    return events


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="服务器日志型安全事件巡检")
    parser.add_argument("--home", default=str(HOME), help="notify.json 和状态文件所在目录")
    parser.add_argument("--dry-run", action="store_true", help="只解析和打印，不发送通知、不写状态")
    args = parser.parse_args(argv)

    if args.dry_run:
        home = Path(args.home)
        state = default_state()
        events = []
        for kind, path in (("auth", AUTH_LOG), ("nginx", NGINX_ACCESS_LOG)):
            lines = read_new_lines(path, state)
            if kind == "auth":
                events.extend(process_auth_lines(lines, state))
            else:
                events.extend(process_nginx_lines(lines, state))
        for event in events:
            print(json.dumps(event, ensure_ascii=False))
        print(f"events={len(events)}")
        return 0

    events = run_once(Path(args.home))
    print(f"security_watch events={len(events)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
