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

HOME = Path("/opt/meter-watch")
STATE_NAME = "security_watch_state.json"
AUTH_LOG = Path("/var/log/auth.log")
NGINX_ACCESS_LOG = Path("/var/log/nginx/access.log")

WINDOW_SECONDS = 600
SSH_FAIL_THRESHOLD = 8
ADMIN_UNAUTH_THRESHOLD = 10
WEB_SCAN_THRESHOLD = 80
ALERT_COOLDOWN = 1800
SENSITIVE_COOLDOWN = 3600
SSH_PASSWORD_COOLDOWN = 3600

IP_RE = r"(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9a-fA-F:]+)"
AUTH_FAIL_RE = re.compile(
    r"Failed password for (?:invalid user )?(?P<user>\S+) from (?P<ip>" + IP_RE + r") port \d+"
)
AUTH_INVALID_RE = re.compile(
    r"Invalid user (?P<user>\S+) from (?P<ip>" + IP_RE + r")"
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
    "ssh_password_login": "SSH 密码或 root 登录",
    "sensitive_file_download": "敏感文件下载",
    "web_scan_detected": "网站扫描或接口爆破",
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
            count = _remember(state, "ssh_fail", ip, ts)
            if count >= SSH_FAIL_THRESHOLD:
                fp = f"ssh_bruteforce:{ip}"
                if _should_alert(state, fp, ts, ALERT_COOLDOWN):
                    events.append(_make_event(
                        "ssh_bruteforce", ts=ts, ip=ip, actor=user, source=source,
                        detail=f"10 分钟内出现 {count} 次 SSH 密码/用户尝试失败",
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
            count = _remember(state, "admin_unauth", ip, ts)
            if count >= ADMIN_UNAUTH_THRESHOLD:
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
    lines = [
        f"时间：{event.get('time') or iso_time()}",
        f"来源：{event.get('source') or '系统日志'}",
        f"IP：{event.get('ip') or '未知'}",
        f"事件：{label}",
        f"结果：{event.get('result') or '已记录'}",
    ]
    if event.get("actor") and event["actor"] != "unknown":
        lines.append(f"操作人/用户：{event['actor']}")
    if event.get("method") or event.get("path"):
        lines.append(f"请求：{event.get('method') or '-'} {event.get('path') or '-'}")
    if event.get("status"):
        lines.append(f"状态码：{event['status']}")
    if event.get("count") is not None:
        lines.append(f"窗口次数：{event['count']}")
    if event.get("userAgent"):
        lines.append(f"设备/浏览器：{event['userAgent']}")
    if event.get("detail"):
        lines.append(f"详情：{event['detail']}")
    return "\n".join(lines)[:1900]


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


def run_once(home: Path = HOME, hub: Any | None = None, now: float | None = None,
             sources: dict[str, Path] | None = None) -> list[dict[str, Any]]:
    home = Path(home)
    state_path = home / STATE_NAME
    state = load_json(state_path, default_state())
    state.setdefault("positions", {})
    state.setdefault("windows", {})
    state.setdefault("alerts", {})
    ts_now = now_ts() if now is None else now
    sources = sources or {"auth": AUTH_LOG, "nginx": NGINX_ACCESS_LOG}

    events: list[dict[str, Any]] = []
    auth_lines = read_new_lines(sources["auth"], state)
    events.extend(process_auth_lines(auth_lines, state, ts_now))
    nginx_lines = read_new_lines(sources["nginx"], state)
    events.extend(process_nginx_lines(nginx_lines, state, ts_now))

    if hub is None and events:
        hub = build_hub(home)

    for event in events:
        body = format_event_body(event)
        label = EVENT_LABELS.get(event["event"], "安全事件")
        if hub is not None:
            hub.system_notice(
                f"【安全事件】{label}",
                body,
                event=event["event"],
                data={**event, "title": f"【安全事件】{label}", "body": body},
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
