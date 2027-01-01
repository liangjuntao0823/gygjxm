#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 管理后台 —— HTTP 路由装配（admin_web）
=================================================
挂载在现有 8082 CloudHandler 下，独立于 App 业务 Bearer 令牌的会话鉴权：
- 除登录接口与静态页外，所有 /admin/api/* 都需 Cookie `admin_session`。
- 后端模块实例由 ctx.admin 注入（auth / sys / meter / house / hub），便于单测替换。

通知范围选择（涉及 App 端的改动）：
- 请求体可带 notifyScope: "none" | "self" | "all"；
  * self：推给对应绑定用户（电表账户操作用），需 notifyUser（hub userToken 或脱敏串）；
  * all：广播给所有参与该模块管理的用户（房源删除/改数据等）；
  * none：不推送。
- 模块归属：电表改动 module="meter"。
- 房源改动只写 outbox，由 house_api.deliver_pending 统一投递；后台不再二次直推。
"""

from __future__ import annotations

import ipaddress
import json
import logging
import re
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

try:  # 生产环境与 notify_hub.py 同目录；源码树测试时由 test_admin.py 加入 notify-hub 路径。
    import notify_hub as nh
except Exception:  # pragma: no cover - 后台核心审计不能因通知模板模块缺失而中断
    nh = None

log = logging.getLogger("admin-web")

PREFIX = "/admin"
SESSION_COOKIE = "admin_session"


# ---------------------------------------------------------------------------
# 小工具（与 handler 解耦，单测可直接调用）
# ---------------------------------------------------------------------------

def _cookies(handler: Any) -> dict[str, str]:
    raw = handler.headers.get("Cookie", "")
    out: dict[str, str] = {}
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def _send_json(handler: Any, status: int, obj: dict[str, Any],
               cookies: dict[str, str] | None = None) -> None:
    body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    if cookies is not None:
        for k, v in cookies.items():
            handler.send_header("Set-Cookie", f"{k}={v}; Path=/; HttpOnly; SameSite=Lax")
    handler.end_headers()
    handler.wfile.write(body)
    _complete_audit(handler, status, obj)


def _send_file(handler: Any, status: int, body: bytes, filename: str,
               content_type: str) -> None:
    handler.send_response(status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header(
        "Content-Disposition",
        f"attachment; filename*=UTF-8''{urllib.parse.quote(filename)}")
    handler.end_headers()
    handler.wfile.write(body)
    _complete_audit(handler, status, {"ok": status < 400})


def _send_inline_file(handler: Any, status: int, body: bytes, filename: str,
                      content_type: str) -> None:
    """浏览器内联预览：图片/视频直接渲染，不触发下载；视频支持 Range 以便拖进度/取首帧。"""
    total = len(body)
    start, end = 0, total - 1
    partial = False
    range_header = handler.headers.get("Range", "")
    if range_header.startswith("bytes=") and total > 0:
        try:
            spec = range_header[len("bytes="):].split(",", 1)[0]
            a, _, b = spec.partition("-")
            if a:
                start = int(a)
                end = int(b) if b else total - 1
            elif b:
                start = max(0, total - int(b))
                end = total - 1
            if start <= end and start < total:
                end = min(end, total - 1)
                partial = True
            else:
                start, end = 0, total - 1
        except Exception:
            start, end, partial = 0, total - 1, False
    payload = body[start:end + 1] if partial else body
    handler.send_response(206 if partial else status)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(payload)))
    handler.send_header("Accept-Ranges", "bytes")
    if partial:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{total}")
    handler.send_header(
        "Content-Disposition",
        f"inline; filename*=UTF-8''{urllib.parse.quote(filename)}")
    handler.send_header("Cache-Control", "private, max-age=300")
    handler.end_headers()
    handler.wfile.write(payload)
    _complete_audit(handler, status, {"ok": status < 400})


def _send_media_file(handler: Any, path: Path, filename: str, content_type: str,
                    inline: bool) -> None:
    """流式发送下载/预览文件；视频支持 Range，避免整文件读入内存和大文件 413/超时。"""
    total = path.stat().st_size
    start, end = 0, max(0, total - 1)
    partial = False
    range_header = handler.headers.get("Range", "")
    if inline and range_header.startswith("bytes=") and total > 0:
        try:
            spec = range_header[len("bytes="):].split(",", 1)[0]
            a, _, b = spec.partition("-")
            if a:
                start = int(a)
                end = int(b) if b else total - 1
            elif b:
                start = max(0, total - int(b))
                end = total - 1
            if 0 <= start <= end < total:
                partial = True
                end = min(end, total - 1)
            else:
                start, end = 0, total - 1
        except Exception:
            start, end, partial = 0, total - 1, False

    length = end - start + 1 if total else 0
    disposition = "inline" if inline else "attachment"
    handler.send_response(206 if partial else 200)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(length))
    handler.send_header("Accept-Ranges", "bytes")
    if partial:
        handler.send_header("Content-Range", f"bytes {start}-{end}/{total}")
    handler.send_header(
        "Content-Disposition",
        f"{disposition}; filename*=UTF-8''{urllib.parse.quote(filename)}")
    handler.send_header("Cache-Control", "private, max-age=300")
    handler.end_headers()

    if handler.command == "HEAD" or length == 0:
        return
    with path.open("rb") as fh:
        fh.seek(start)
        remaining = length
        while remaining > 0:
            chunk = fh.read(min(1024 * 1024, remaining))
            if not chunk:
                break
            handler.wfile.write(chunk)
            remaining -= len(chunk)
    _complete_audit(handler, 206 if partial else 200, {"ok": True})


def _read_body(handler: Any) -> dict[str, Any]:
    # 每个请求体只读取一次：POST 路由统一预读后，各业务分支再取时直接复用缓存。
    # 否则 keep-alive 连接里残留的 "{}" 会被下一次请求行拼成 "{}GET ..."，触发 501。
    if hasattr(handler, "_admin_json_body"):
        return handler._admin_json_body
    body: dict[str, Any] = {}
    try:
        length = int(handler.headers.get("Content-Length") or 0)
        if length > 0:
            raw = handler.rfile.read(min(length, 1_000_000))
            obj = json.loads(raw.decode("utf-8", "replace"))
            if isinstance(obj, dict):
                body = obj
    except Exception:
        body = {}
    handler._admin_json_body = body
    return body


def _notify(admin: Any, scope: str, module: str, title: str, body: str,
            notify_user: str = "", data: dict[str, Any] | None = None) -> dict[str, Any]:
    """按推送范围下发 Bark。返回投递摘要；hub 缺失时返回 not_configured。"""
    hub = getattr(admin, "hub", None)
    if hub is None:
        return {"sent": 0, "total": 0, "reason": "hub_unavailable"}
    scope = str(scope or "none")
    if scope == "none":
        return {"sent": 0, "total": 0, "reason": "not_requested"}
    if scope == "self":
        user_token = _resolve_user_token(admin, notify_user)
        if not user_token:
            return {"sent": 0, "total": 0, "reason": "user_not_found"}
        res = hub.dispatch(user_token, module, "admin_action", title, body, data=data)
        return {"sent": int(res.get("sent") or 0), "total": int(res.get("total") or 0),
                "reason": "dispatched"}
    # all：广播
    res = hub.broadcast(module, "admin_action", title, body, data=data)
    return {"sent": int(res.get("sent") or 0), "total": int(res.get("total") or 0),
            "reason": "broadcast"}


def _resolve_user_token(admin: Any, hint: str) -> str:
    """self 推送：hint 可能是 hub userToken 原文或 username，也可能是电表脱敏 token。"""
    hint = str(hint or "").strip()
    if not hint:
        return ""
    hub = getattr(admin, "hub", None)
    if hub is not None:
        user = hub.store.get_user(hint)
        if user is not None:
            return hint
        # 按用户名回查
        for token, u in hub.store.doc()["users"].items():
            if isinstance(u, dict) and str(u.get("username") or "") == hint:
                return token
    meter = getattr(admin, "meter", None)
    if meter is not None:
        full = meter.resolve_token(hint)
        if full:
            tenant = meter.store.load_tenants().get(full)
            if isinstance(tenant, dict):
                return str(tenant.get("notify_user_token") or "")
    return ""


# ---------------------------------------------------------------------------
# 路由
# ---------------------------------------------------------------------------

def _spawn_house_delivery(admin: Any, notify_scope: str) -> None:
    """后台房源写完后只触发 outbox 投递，不直接调用 hub 广播。"""
    if notify_scope == "none":
        return
    house = getattr(admin, "house", None)
    if house is None:
        return
    t = threading.Thread(target=house.deliver_pending, daemon=True)
    t.start()


_SENSITIVE_KEY_RE = re.compile(
    r"(password|passwd|secret|token|authorization|cookie|api[_-]?key|"
    r"private[_-]?key|access[_-]?key|enroll[_-]?code|read[_-]?code|access[_-]?code)",
    re.IGNORECASE,
)
_SENSITIVE_PATH_RE = re.compile(
    r"(/login$|/password$|/readonly/code$|/meter/code/rotate$|"
    r"/meter/robot-code/rotate$|/readonly/tokens(?:/|$))",
    re.IGNORECASE,
)
_SECURITY_EVENT_LABELS = {
    "admin_login_success": "后台登录成功",
    "admin_login_failed": "后台登录失败",
    "admin_password_changed": "后台密码修改",
    "admin_access_code_rotated": "接入码轮换",
    "readonly_token_changed": "只读令牌变更",
    "backup_downloaded": "数据库备份下载",
    "backup_restored": "数据库备份还原",
    "backup_deleted": "数据库备份删除",
    "data_exported": "后台数据导出",
    "ip_banned": "后台手动封禁 IP",
    "ip_unbanned": "后台解除 IP 封禁",
    "admin_unauthorized": "未授权访问后台接口",
}


def _sanitize_audit_body(value: Any, path: str = "", key: str = "") -> Any:
    """递归脱敏凭据字段；普通业务字段保留明文，便于事后核对。"""
    key_name = str(key or "")
    if key_name and (_SENSITIVE_KEY_RE.search(key_name) or
                     (key_name.lower() == "code" and _SENSITIVE_PATH_RE.search(path or ""))):
        return "[REDACTED]"
    if isinstance(value, dict):
        return {str(k): _sanitize_audit_body(v, path, str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_audit_body(v, path, key_name) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


def _normalize_ip(raw: Any) -> str:
    try:
        return str(ipaddress.ip_address(str(raw or "").strip()))
    except (ValueError, TypeError):
        return ""


def _client_ip(handler: Any) -> str:
    """Nginx 同机反代时信任本机对端写入的 X-Real-IP/X-Forwarded-For；
    公网直连 8082 时不信任可伪造的转发头，避免审计 IP 被伪造。"""
    client = getattr(handler, "client_address", None)
    peer_ip = _normalize_ip(client[0]) if isinstance(client, (tuple, list)) and client else ""
    headers = getattr(handler, "headers", None)

    def header(name: str) -> str:
        return str(headers.get(name, "") or "") if headers is not None else ""

    real_ip = header("X-Real-IP").strip()
    forwarded_for = header("X-Forwarded-For").strip()
    if peer_ip in ("127.0.0.1", "::1"):
        candidates = [real_ip] + [part.strip() for part in forwarded_for.split(",")]
        for candidate in candidates:
            ip = _normalize_ip(candidate)
            if ip:
                return ip
    return peer_ip


def _request_context(handler: Any, method: str = "", body: Any = None) -> dict[str, Any]:
    parsed = urllib.parse.urlparse(getattr(handler, "path", "") or "")
    headers = getattr(handler, "headers", None)

    def header(name: str, limit: int = 1000) -> str:
        if headers is None:
            return ""
        return str(headers.get(name, "") or "")[:limit]

    client = getattr(handler, "client_address", None)
    peer_ip = _normalize_ip(client[0]) if isinstance(client, (tuple, list)) and client else ""
    started = getattr(handler, "_admin_audit_started", None)
    duration_ms = 0
    if isinstance(started, (int, float)):
        duration_ms = max(0, int((time.monotonic() - float(started)) * 1000))
    return {
        "ip": _client_ip(handler),
        "remoteAddr": peer_ip,
        "forwardedFor": header("X-Forwarded-For", 500),
        "realIp": header("X-Real-IP", 128),
        "method": str(method or getattr(handler, "command", "") or "").upper(),
        "path": parsed.path,
        "query": parsed.query,
        "url": str(getattr(handler, "path", "") or ""),
        "userAgent": header("User-Agent", 1200),
        "referer": header("Referer", 1000),
        "acceptLanguage": header("Accept-Language", 200),
        "contentType": header("Content-Type", 200),
        "requestBody": _sanitize_audit_body(body, parsed.path) if body is not None else "",
        "durationMs": duration_ms,
    }


def _audit_record(admin: Any, actor: str, action: str, target: str,
                  detail: str = "", context: dict[str, Any] | None = None,
                  notify: bool = True) -> str:
    """统一写后台操作日志；审计失败不能影响业务请求。"""
    board = getattr(admin, "sys", None)
    record = getattr(board, "record", None)
    if not callable(record):
        return ""
    try:
        record_id = str(record(actor, action, target, detail, context=context) or "")
        if notify and record_id:
            item = board.get_record(record_id) if hasattr(board, "get_record") else {}
            if item:
                _maybe_notify_security(admin, item)
        return record_id
    except Exception:
        log.exception("write admin audit failed")
        return ""


def _security_event_for(item: dict[str, Any]) -> str:
    action = str(item.get("action") or "")
    target = str(item.get("target") or "")
    detail = str(item.get("detail") or "")
    path = str(item.get("path") or "")
    method = str(item.get("method") or "").upper()
    ok = item.get("responseOk")

    if action == "login":
        if ok is False or "失败" in detail or "过多" in detail:
            return "admin_login_failed"
        return "admin_login_success"
    if action == "password":
        return "admin_password_changed"
    if "接入码" in target and action in ("rotate", "update"):
        return "admin_access_code_rotated"
    if target == "只读令牌":
        if action == "create":
            return "readonly_token_changed"
        if action in ("stop", "delete"):
            return "readonly_token_changed"
    if target == "数据库备份":
        if action == "download":
            return "backup_downloaded"
        if action == "restore":
            return "backup_restored"
        if action == "delete":
            return "backup_deleted"
    if target == "IP 封禁":
        return "ip_unbanned" if action == "unban" else "ip_banned"
    if action == "export":
        return "data_exported"
    if action == "unauthorized":
        # GET 页面/资源过期会话只留审计；写操作、备份导出和令牌列表仍推送。
        sensitive_get = any(key in path for key in (
            "backup/download", "/export", "/readonly"))
        if method != "GET" or sensitive_get:
            return "admin_unauthorized"
    return ""


def _maybe_notify_security(admin: Any, item: dict[str, Any]) -> dict[str, Any]:
    """关键安全事件复用 system 系统通知订阅；通道和事件开关由后台订阅管理控制。"""
    event = _security_event_for(item)
    if not event:
        return {"ok": False, "reason": "not_security_event"}
    hub = getattr(admin, "hub", None)
    system_notice = getattr(hub, "system_notice", None)
    if not callable(system_notice):
        return {"ok": False, "reason": "notify_hub_unavailable"}

    label = _SECURITY_EVENT_LABELS.get(event, event)
    ip = str(item.get("ip") or item.get("remoteAddr") or "未知")
    ua = str(item.get("userAgent") or "未知")
    ip_location = ""
    ip_location_error = ""
    ipban = getattr(admin, "ipban", None)
    if ipban is not None and ip not in ("", "未知"):
        try:
            location_info = ipban.location_for(ip) or {}
            ip_location = str(location_info.get("location") or "")
            ip_location_error = str(location_info.get("error") or "")
        except Exception as exc:
            ip_location = "归属地查询失败"
            ip_location_error = str(exc)[:200]
    status_raw = item.get("responseStatus")
    status = "" if status_raw in (None, "", "—") else str(status_raw)
    if item.get("responseOk") is True:
        result = "成功"
    elif item.get("responseOk") is False:
        result = "失败"
    else:
        result = "未记录"

    request_body_raw = item.get("requestBody")
    if request_body_raw in ("", None, {}, []):
        request_body_text = ""
    elif isinstance(request_body_raw, str):
        request_body_text = request_body_raw
    else:
        request_body_text = json.dumps(request_body_raw, ensure_ascii=False, separators=(",", ":"))
    detail_text = str(item.get("detail") or "")
    error_text = str(item.get("responseError") or "")
    security_data = {
        "event": event,
        "eventLabel": label,
        "kind": "admin_security",
        "actor": str(item.get("actor") or ""),
        "ip": ip,
        "ipLocation": ip_location,
        "ipLocationError": ip_location_error,
        "userAgent": ua,
        "device": nh.friendly_user_agent(ua) if nh is not None else "",
        "method": str(item.get("method") or ""),
        "path": str(item.get("path") or item.get("url") or ""),
        "status": status,
        "result": result,
        "detail": detail_text[:1000],
        "requestBody": request_body_text[:1000],
        "error": error_text,
        "source": str(item.get("source") or "后台审计"),
        "banStatus": str(item.get("banStatus") or ""),
        "banId": str(item.get("banId") or ""),
        "time": str(item.get("ts") or ""),
    }

    if nh is not None:
        title = nh.security_notice_title(event, label, result)
        body = nh.format_security_event_body(security_data)
    else:  # pragma: no cover - 仅在通知模块缺失的异常部署中使用
        request_line = " ".join(x for x in (item.get("method"), item.get("path") or item.get("url")) if x)
        body_parts = [
            f"时间：{security_data['time'] or '—'}",
            f"操作人：{security_data['actor'] or '未知'}",
            f"事件：{label}",
            f"来源 IP：{ip}",
            f"IP 归属地：{ip_location or '未查询'}",
            f"设备/浏览器：{ua[:300]}",
            f"请求：{request_line or '—'}",
            f"结果：{result}（HTTP {status or '—'}）",
        ]
        if detail_text:
            body_parts.append(f"详情：{detail_text}")
        if error_text:
            body_parts.append(f"错误：{error_text}")
        if request_body_text:
            body_parts.append("请求参数：" + request_body_text[:500])
        body = "\n".join(body_parts)[:1000]
        title = f"【安全事件】{label}"

    data = dict(security_data)
    data.update({"title": title, "body": body})
    try:
        return system_notice(title, body, event=event, data=data)
    except Exception:
        log.exception("send admin security notice failed")
        return {"ok": False, "reason": "notify_exception"}


def _complete_audit(handler: Any, status: int, obj: dict[str, Any] | None = None) -> None:
    """响应结束后补全状态码和业务结果；审计/通知失败不影响响应。"""
    admin = getattr(handler, "_admin_ctx", None)
    record_id = str(getattr(handler, "_admin_audit_pending_id", "") or "")
    if admin is None or not record_id:
        return
    board = getattr(admin, "sys", None)
    update = getattr(board, "update_record", None)
    if not callable(update):
        return
    if isinstance(obj, dict) and "ok" in obj:
        ok = bool(obj.get("ok"))
        error = str(obj.get("error") or "")[:300]
    else:
        ok = int(status or 0) < 400
        error = ""
    try:
        item = update(record_id, responseStatus=int(status or 0),
                      responseOk=ok, responseError=error)
        handler._admin_audit_pending_id = ""
        if item:
            _maybe_notify_security(admin, item)
    except Exception:
        log.exception("complete admin audit failed")


def _audit_write_request(admin: Any, actor: str, method: str, path: str,
                         handler: Any = None) -> str:
    """记录已鉴权的后台写请求；凭据字段在上下文里脱敏，其余业务参数明文保留。"""
    if str(method or "").upper() in ("GET", "HEAD", "OPTIONS"):
        return ""
    if path in (PREFIX + "/api/sys/control", PREFIX + "/api/password"):
        return ""  # sys/control 由 SystemBoard 记录真实结果；改密单独记录
    body = _read_body(handler) if handler is not None else None
    context = _request_context(handler, method, body) if handler is not None else None
    rest = path[len(PREFIX + "/api/"):] if path.startswith(PREFIX + "/api/") else path
    action, target = "update", "后台设置"

    if rest == "config":
        target = "远程配置"
    elif rest == "meter/code/rotate":
        action, target = "rotate", "接入码"
    elif rest == "meter/robot-code/rotate":
        action, target = "rotate", "机器人绑定码"
    elif rest.startswith("meter/tenants/"):
        target = "电表值守"
    elif rest.startswith("share-records/"):
        action = "enable" if rest.endswith("/enable") else "revoke"
        target = "获客分享链接"
    elif rest.startswith("house/users/"):
        target = "房源接入"
    elif rest == "house/houses":
        action, target = "create", "房源"
    elif rest.startswith("house/houses/"):
        tail = rest[len("house/houses/"):].strip("/")
        room = urllib.parse.unquote(tail.split("/")[0]) if tail else ""
        target = "房源 " + room if room else "房源"
        action = "delete" if tail.endswith("/delete") else "update"
    elif rest.startswith("robot/queue/"):
        target = "机器人队列"
        if rest.endswith("/cancel"):
            action = "cancel"
        elif rest.endswith("/delete"):
            action = "delete"
        elif rest.endswith("/clear-terminal"):
            action = "clear"
    elif rest.startswith("push/users/"):
        if rest.endswith("/role"):
            target = "用户身份"
        elif rest.endswith("/prefs"):
            target = "用户推送设置"
        elif "/devices" in rest:
            target = "用户推送设备"
        else:
            target = "推送用户"
        action = "delete" if rest.endswith("/remove") else "update"
    elif rest.startswith("push/wecom/users/"):
        target = "企微接入"
        action = "delete" if rest.endswith("/remove") else "update"
    elif rest == "push/send" or rest.endswith("/test"):
        action, target = "send", "推送消息"
    elif rest.startswith("push/"):
        target = "推送设置"
    elif rest == "users" or rest.startswith("users/"):
        action, target = "delete", "App 用户"
    elif rest == "readonly/code":
        action, target = "update", "只读接入码"
    elif rest == "readonly/tokens":
        action, target = "create", "只读令牌"
    elif rest == "readonly/tokens/reset":
        action, target = "delete", "只读令牌（全部清空）"
    elif rest.startswith("readonly/tokens/"):
        tail = rest[len("readonly/tokens/"):].strip("/")
        action = "delete" if tail.startswith("delete") else "stop"
        target = "只读令牌"
    elif rest.startswith("ip-ban/"):
        if rest.endswith("/unban"):
            action, target = "unban", "IP 封禁"
        elif rest.endswith("/config"):
            action, target = "update", "IP 封禁规则/白名单"
        elif rest.endswith("/reconcile"):
            action, target = "update", "IP 防火墙同步"
        else:
            action, target = "ban", "IP 封禁"
    elif rest == "backup/create":
        action, target = "backup", "数据库备份"
    elif rest.startswith("backup/restore/"):
        action, target = "restore", "数据库备份"
    elif rest.startswith("backup/delete/"):
        action, target = "delete", "数据库备份"
    elif rest.startswith("backup/"):
        target = "数据库备份"

    record_id = _audit_record(
        admin, actor, action, target, f"{str(method).upper()} {path}",
        context=context, notify=False)
    if handler is not None and record_id:
        handler._admin_audit_pending_id = record_id
    return record_id


def _audit_sensitive_read(admin: Any, actor: str, method: str, path: str,
                          handler: Any) -> str:
    """审计高风险 GET：备份下载、数据导出、文件下载、只读令牌列表。"""
    if str(method or "").upper() != "GET":
        return ""
    action = target = ""
    if path.startswith(PREFIX + "/api/backup/download/"):
        action, target = "download", "数据库备份"
    elif path == PREFIX + "/api/meter/export":
        action, target = "export", "电表数据导出"
    elif path == PREFIX + "/api/house/export":
        action, target = "export", "房源数据导出"
    elif path == PREFIX + "/api/files/download":
        action, target = "download", "服务器文件"
    elif path == PREFIX + "/api/readonly":
        action, target = "view", "只读令牌列表"
    if not action:
        return ""
    context = _request_context(handler, method, None)
    record_id = _audit_record(
        admin, actor, action, target, f"GET {path}", context=context, notify=False)
    if record_id:
        handler._admin_audit_pending_id = record_id
    return record_id


def route_request(handler: Any, method: str, path: str, admin: Any) -> bool:
    """返回 True 表示已处理；False 表示路径不属于后台，交给上层 404。"""
    if not path.startswith(PREFIX):
        return False

    handler._admin_ctx = admin
    handler._admin_audit_started = time.monotonic()

    # POST 请求统一先消费请求体，避免 keep-alive 复用连接时污染下一条请求行。
    if str(method).upper() == "POST":
        _read_body(handler)

    # 静态页
    if method == "GET" and path in (PREFIX, PREFIX + "/", PREFIX + "/index.html"):
        _serve_static(handler)
        return True

    if not path.startswith(PREFIX + "/api/"):
        return True

    # ---- 鉴权 ----
    auth = admin.auth
    cookies = _cookies(handler)
    token = cookies.get(SESSION_COOKIE, "")

    # 登录 / 退出 免鉴权
    if path == PREFIX + "/api/login" and method == "POST":
        body = _read_body(handler)
        context = _request_context(handler, "POST", body)
        client_ip = str(context.get("ip") or "")
        res = auth.login(str(body.get("username") or ""),
                         str(body.get("password") or ""), client_ip)
        if res.get("ok"):
            context.update(responseStatus=200, responseOk=True, responseError="")
            _audit_record(admin, str(res.get("username") or body.get("username") or ""),
                          "login", "后台", "登录成功", context=context, notify=True)
            _send_json(handler, 200, res,
                       cookies={SESSION_COOKIE: res["token"]})
        else:
            status = 429 if res.get("error") == "too_many_attempts" else 401
            context.update(responseStatus=status, responseOk=False,
                           responseError=str(res.get("error") or "invalid_credentials"))
            _audit_record(admin, str(body.get("username") or "unknown"),
                          "login", "后台",
                          "登录尝试过多" if res.get("error") == "too_many_attempts" else "登录失败",
                          context=context, notify=True)
            _send_json(handler, status, res)
        return True

    if path == PREFIX + "/api/logout" and method == "POST":
        logout_user = auth.verify(token)
        auth.logout(token)
        if logout_user:
            context = _request_context(handler, "POST", _read_body(handler))
            context.update(responseStatus=200, responseOk=True)
            _audit_record(admin, logout_user, "logout", "后台", "退出登录",
                          context=context, notify=False)
        _send_json(handler, 200, {"ok": True}, cookies={SESSION_COOKIE: ""})
        return True

    # 会话探针（公开）：未登录也返回 200，由前端决定展示登录页，避免 401 触发前端刷新循环
    if path == PREFIX + "/api/meta" and method == "GET":
        uname = auth.verify(token)
        if not uname:
            _send_json(handler, 200, {"ok": True, "authenticated": False,
                                      "username": None, "mustChange": False})
        else:
            _send_json(handler, 200, {"ok": True, "authenticated": True,
                                      "username": uname,
                                      "mustChange": auth.must_change(uname)})
        return True

    username = auth.verify(token)
    if not username:
        context = _request_context(handler, method, _read_body(handler) if method == "POST" else None)
        context.update(responseStatus=401, responseOk=False, responseError="unauthorized")
        _audit_record(admin, "unknown", "unauthorized", "后台接口",
                     f"{method} {path} 未登录或会话已过期", context=context, notify=True)
        _send_json(handler, 401, {"ok": False, "error": "unauthorized"})
        return True

    _audit_sensitive_read(admin, username, method, path, handler)
    _audit_write_request(admin, username, method, path, handler)

    # 改密
    if path == PREFIX + "/api/password" and method == "POST":
        body = _read_body(handler)
        res = auth.change_password(token, str(body.get("newPassword") or ""))
        if res.get("ok"):
            context = _request_context(handler, "POST", body)
            context.update(responseStatus=200, responseOk=True)
            _audit_record(admin, username, "password", "后台账号", "修改登录密码",
                          context=context, notify=True)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 远程配置 / 获客分析 / 分享记录（后台与 App 同源）----
    if path == PREFIX + "/api/config" and method == "GET":
        _send_json(handler, 200, admin.house.config_get())
        return True
    if path == PREFIX + "/api/config" and method == "PUT":
        body = _read_body(handler)
        _send_json(handler, 200, admin.house.config_set(body))
        return True
    if path == PREFIX + "/api/share-stats" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            days = int((q.get("days") or ["30"])[0])
        except ValueError:
            days = 30
        owner = str((q.get("owner") or [""])[0] or "").strip()
        _send_json(handler, 200, admin.house.share_stats(days, owner))
        return True
    if path == PREFIX + "/api/share-records" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            limit = int((q.get("limit") or ["200"])[0])
        except ValueError:
            limit = 200
        owner = str((q.get("owner") or [""])[0] or "").strip()
        _send_json(handler, 200, admin.house.share_records(limit, owner))
        return True
    if path == PREFIX + "/api/share-ips" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            days = int((q.get("days") or ["30"])[0])
        except ValueError:
            days = 30
        owner = str((q.get("owner") or [""])[0] or "").strip()
        _send_json(handler, 200, admin.house.share_visit_ips(days, owner))
        return True
    if path.startswith(PREFIX + "/api/share-records/") and method == "POST":
        segs = [urllib.parse.unquote(s) for s in
                path[len(PREFIX + "/api/share-records/"):].strip("/").split("/") if s]
        if len(segs) != 2 or segs[1] not in {"revoke", "enable"} or not segs[0].isdigit():
            _send_json(handler, 400, {"ok": False, "error": "bad_request"})
            return True
        body = _read_body(handler)
        owner = str(body.get("owner") or "").strip() if isinstance(body, dict) else ""
        share_id = int(segs[0])
        if segs[1] == "revoke":
            res = admin.house.revoke_share(share_id, owner)
        else:
            res = admin.house.enable_share(share_id, owner)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 服务器管理 ----
    if path == PREFIX + "/api/sys/overview" and method == "GET":
        _send_json(handler, 200, {"ok": True, "overview": admin.sys.overview()})
        return True
    if path == PREFIX + "/api/sys/services" and method == "GET":
        _send_json(handler, 200, {"ok": True, "services": admin.sys.services()})
        return True
    if path == PREFIX + "/api/sys/audit" and method == "GET":
        query = urllib.parse.parse_qs(urllib.parse.urlparse(getattr(handler, "path", "")).query)
        try:
            limit = int((query.get("limit") or ["500"])[0])
        except (TypeError, ValueError):
            limit = 500
        _send_json(handler, 200, {"ok": True, "audit": admin.sys.audit_log(limit=limit)})
        return True
    if path == PREFIX + "/api/sys/control" and method == "POST":
        body = _read_body(handler)
        res = admin.sys.control(str(body.get("unit") or ""),
                                str(body.get("action") or ""), username)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 电表总库 / 充值记录 ----
    if path == PREFIX + "/api/meter/empty/status" and method == "GET":
        empty = getattr(admin, "empty", None)
        if empty is None:
            _send_json(handler, 503, {"ok": False, "error": "empty_unavailable"})
            return True
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            limit = int((q.get("reportLimit") or ["10"])[0])
        except (TypeError, ValueError):
            limit = 10
        _send_json(handler, 200, empty.status(report_limit=limit))
        return True
    if path == PREFIX + "/api/meter/empty/progress" and method == "GET":
        empty = getattr(admin, "empty", None)
        if empty is None:
            _send_json(handler, 503, {"ok": False, "error": "empty_unavailable"})
            return True
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        state = str((q.get("state") or ["all"])[0])
        try:
            plimit = int((q.get("limit") or ["5000"])[0])
            poffset = int((q.get("offset") or ["0"])[0])
        except (TypeError, ValueError):
            plimit, poffset = 5000, 0
        _send_json(handler, 200, empty.progress(
            status_filter=state, limit=plimit, offset=poffset))
        return True
    if path.startswith(PREFIX + "/api/meter/empty/report/") and method == "GET":
        empty = getattr(admin, "empty", None)
        if empty is None:
            _send_json(handler, 503, {"ok": False, "error": "empty_unavailable"})
            return True
        raw = urllib.parse.unquote(
            path[len(PREFIX + "/api/meter/empty/report/"):].strip("/"))
        # /report/<id>/pdf 走文件下载；其余按 JSON 报告详情处理。
        if raw.endswith("/pdf"):
            rid = raw[:-4].strip("/")
            try:
                pdf_bytes = empty.report_pdf(rid)
            except (RuntimeError, ImportError) as exc:
                # reportlab 未安装时 build_report_pdf 抛 ImportError，统一转成可读的 503。
                _send_json(handler, 503, {
                    "ok": False, "error": "pdf_unavailable", "detail": str(exc)})
                return True
            if not pdf_bytes:
                _send_json(handler, 404, {"ok": False, "error": "report_not_found"})
                return True
            _send_file(handler, 200, pdf_bytes,
                       f"空房检测报告-{rid}.pdf", "application/pdf")
            return True
        rid = raw
        res = empty.report(rid)
        _send_json(handler, 200 if res.get("ok") else 404, res)
        return True
    if path == PREFIX + "/api/meter/empty/settings" and method == "POST":
        empty = getattr(admin, "empty", None)
        if empty is None:
            _send_json(handler, 503, {"ok": False, "error": "empty_unavailable"})
            return True
        body = _read_body(handler)
        res = empty.save_settings(body if isinstance(body, dict) else {})
        if res.get("ok"):
            _audit_record(admin, username, "update", "空房检测",
                          "保存空房检测轮询设置")
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path in (PREFIX + "/api/meter/empty/start", PREFIX + "/api/meter/empty/pause",
                PREFIX + "/api/meter/empty/resume", PREFIX + "/api/meter/empty/stop") \
            and method == "POST":
        empty = getattr(admin, "empty", None)
        if empty is None:
            _send_json(handler, 503, {"ok": False, "error": "empty_unavailable"})
            return True
        action = path.rsplit("/", 1)[-1]
        body = _read_body(handler)
        if action == "start":
            res = empty.start(body if isinstance(body, dict) else {},
                              operator=username, trigger="manual")
        else:
            res = getattr(empty, action)()
        if res.get("ok"):
            _audit_record(admin, username, action, "空房检测", f"{action} 空房检测任务")
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/meter/library/summary" and method == "GET":
        res = admin.meter.library_summary()
        _send_json(handler, 200 if res.get("ok") else 503, res)
        return True
    if path == PREFIX + "/api/meter/library/masters" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        def _int(name: str, default: int) -> int:
            try:
                return int((q.get(name) or [default])[0])
            except (TypeError, ValueError):
                return default
        res = admin.meter.library_master(
            q=str((q.get("q") or [""])[0]),
            tower=str((q.get("tower") or [""])[0]),
            floor=str((q.get("floor") or [""])[0]),
            limit=_int("limit", 80), offset=_int("offset", 0),
            page=_int("page", 0),
            bind_filter=str((q.get("bind") or [""])[0]))
        _send_json(handler, 200 if res.get("ok") else 503, res)
        return True
    if path == PREFIX + "/api/meter/library/recharge-stats" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            days = int((q.get("days") or ["365"])[0])
        except (TypeError, ValueError):
            days = 365
        res = admin.meter.recharge_stats(
            days=days,
            start_date=str((q.get("start") or [""])[0]),
            end_date=str((q.get("end") or [""])[0]),
            year=str((q.get("year") or [""])[0]))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/meter/library/masters/add" and method == "POST":
        body = _read_body(handler)
        body = body if isinstance(body, dict) else {}
        res = admin.meter.add_library_masters(body.get("uids") or [])
        if res.get("ok"):
            _audit_record(admin, username, "meter-master-add", "电表总库",
                          f"批量绑定公众号 {res.get('bound') or 0} 块"
                          f"，已绑定 {res.get('already') or 0} 块"
                          f"，失败 {len(res.get('failed') or [])} 块"
                          f"，底表外 {len(res.get('notInBase') or [])} 个")
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/meter/library/masters/delete" and method == "POST":
        body = _read_body(handler)
        body = body if isinstance(body, dict) else {}
        res = admin.meter.delete_library_masters(body.get("uids") or [])
        if res.get("ok"):
            _audit_record(admin, username, "meter-master-delete", "电表总库",
                          f"批量解绑公众号 {res.get('unbound') or 0} 块"
                          f"，原本未绑定 {res.get('notBound') or 0} 块"
                          f"；底表保留不删除；解绑失败 {len(res.get('failed') or [])} 块")
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/meter/library/config" and method == "GET":
        res = admin.meter.library_config()
        _send_json(handler, 200 if res.get("ok") else 503, res)
        return True
    if path == PREFIX + "/api/meter/library/config" and method == "POST":
        body = _read_body(handler)
        body = body if isinstance(body, dict) else {}
        res = admin.meter.set_library_config(body)
        if res.get("ok"):
            sync = res.get("sync") or {}
            _audit_record(admin, username, "meter-master-config", "电表总库",
                          f"更新总库配置链接并同步绑定状态 {sync.get('count') or 0} 块"
                          f"（底表 {sync.get('total') or 0} 块保持不变）："
                          f"{res.get('masterLink')}")
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/meter/library/sync-bindings" and method == "POST":
        res = admin.meter.sync_library_bindings()
        if res.get("ok"):
            sync = res.get("sync") or {}
            _audit_record(admin, username, "meter-master-sync", "电表总库",
                          f"手动同步绑定状态 {sync.get('count') or 0} 块，"
                          f"未绑定 {sync.get('unbound') or 0} 块；底表不删除")
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path.startswith(PREFIX + "/api/meter/library/meters/") and method == "GET":
        tail = path[len(PREFIX + "/api/meter/library/meters/"):].strip("/")
        parts = [urllib.parse.unquote(x) for x in tail.split("/") if x]
        if len(parts) == 2 and parts[1] == "recharges":
            res = admin.meter.meter_recharges(parts[0])
            _send_json(handler, 200 if res.get("ok") else 404, res)
            return True
        if len(parts) == 2 and parts[1] == "history":
            res = admin.meter.library_meter_history(parts[0])
            _send_json(handler, 200 if res.get("ok") else 404, res)
            return True
        _send_json(handler, 404, {"ok": False, "error": "not_found"})
        return True
    if path.startswith(PREFIX + "/api/meter/library/meters/") and method == "POST":
        tail = path[len(PREFIX + "/api/meter/library/meters/"):].strip("/")
        parts = [urllib.parse.unquote(x) for x in tail.split("/") if x]
        if len(parts) == 2 and parts[1] == "recharge":
            body = _read_body(handler)
            body = body if isinstance(body, dict) else {}
            body["uid"] = parts[0]
            res = admin.meter.manual_recharge(body)
            if res.get("ok"):
                _audit_record(admin, username, "manual-recharge", "电表充值总库",
                              f"补录 {parts[0]} {body.get('amount')} 元"
                              f" 订单 {res.get('orderNo') or ''}")
            _send_json(handler, 200 if res.get("ok") else 400, res)
            return True
        _send_json(handler, 404, {"ok": False, "error": "not_found"})
        return True
    if path == PREFIX + "/api/meter/recharges" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        def _int2(name: str, default: int) -> int:
            try:
                return int((q.get(name) or [default])[0])
            except (TypeError, ValueError):
                return default
        res = admin.meter.recharges(
            q=str((q.get("q") or [""])[0]),
            status=str((q.get("status") or [""])[0]),
            limit=_int2("limit", 60), offset=_int2("offset", 0),
            date=str((q.get("date") or [""])[0]))
        _send_json(handler, 200 if res.get("ok") else 503, res)
        return True
    if path == PREFIX + "/api/meter/recharges/simulate" and method == "POST":
        body = _read_body(handler)
        res = admin.meter.simulate_recharge(body if isinstance(body, dict) else {})
        _audit_record(admin, username, "simulate", "电表充值总库",
                      f"模拟充值 {body.get('uid') if isinstance(body, dict) else ''}")
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path.startswith(PREFIX + "/api/meter/recharges/") and method == "POST":
        tail = path[len(PREFIX + "/api/meter/recharges/"):].strip("/")
        parts = [urllib.parse.unquote(x) for x in tail.split("/") if x]
        if len(parts) == 2 and parts[1] == "repush" and parts[0].isdigit():
            body = _read_body(handler)
            res = admin.meter.repush_recharge(int(parts[0]),
                                              str((body or {}).get("userToken") or ""))
            _audit_record(admin, username, "repush", "电表充值总库",
                          f"补发充值记录 #{parts[0]}")
            _send_json(handler, 200 if res.get("ok") else 400, res)
            return True
        _send_json(handler, 404, {"ok": False, "error": "not_found"})
        return True
    if path.startswith(PREFIX + "/api/meter/recharges/") and method == "DELETE":
        tail = path[len(PREFIX + "/api/meter/recharges/"):].strip("/")
        if tail.isdigit():
            res = admin.meter.delete_recharge(int(tail))
            if res.get("ok"):
                _audit_record(admin, username, "delete", "电表充值总库",
                              f"删除充值记录 #{tail}")
            _send_json(handler, 200 if res.get("ok") else 404, res)
            return True
        _send_json(handler, 404, {"ok": False, "error": "not_found"})
        return True
    if path.startswith(PREFIX + "/api/meter/recharges/") and method == "GET":
        tail = path[len(PREFIX + "/api/meter/recharges/"):].strip("/")
        parts = [urllib.parse.unquote(x) for x in tail.split("/") if x]
        if len(parts) == 2 and parts[1] == "pushes" and parts[0].isdigit():
            res = admin.meter.recharge_pushes(int(parts[0]))
            _send_json(handler, 200 if res.get("ok") else 404, res)
            return True
        _send_json(handler, 404, {"ok": False, "error": "not_found"})
        return True

    # ---- 电表值守 ----
    if path == PREFIX + "/api/meter/tenants" and method == "GET":
        _send_json(handler, 200, admin.meter.tenants())
        return True
    if path == PREFIX + "/api/meter/code" and method == "GET":
        _send_json(handler, 200, {"ok": True, **admin.meter.code_info()})
        return True
    if path == PREFIX + "/api/meter/code/rotate" and method == "POST":
        _send_json(handler, 200, {"ok": True, **admin.meter.rotate_code()})
        return True
    if path == PREFIX + "/api/meter/robot-code/rotate" and method == "POST":
        _send_json(handler, 200, {"ok": True, **admin.meter.rotate_robot_code()})
        return True
    if path == PREFIX + "/api/meter/export" and method == "GET":
        data, fname = admin.meter.snapshot_export()
        _send_file(handler, 200, data, fname, "application/json; charset=utf-8")
        return True

    meter_tenants_prefix = PREFIX + "/api/meter/tenants"
    if path.startswith(meter_tenants_prefix):
        rest = path[len(meter_tenants_prefix):]
        segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
    else:
        rest = ""
        segs = []
    if len(segs) == 1 and method == "DELETE":
        res = admin.meter.delete_tenant(segs[0])
        if res.get("ok"):
            _audit_record(admin, username, "delete", "电表值守账户",
                          f"移除账户 {res.get('username') or res.get('device') or segs[0]}"
                          f"（仅移出电表值守，不删登录账户与房源）")
        _send_json(handler, 200 if res.get("ok") else 404, res)
        return True
    if (len(segs) == 4 and segs[1] == "meters" and segs[3] == "history"
            and method == "GET"):
        res = admin.meter.meter_history(segs[0], segs[2])
        _send_json(handler, 200 if res.get("ok") else 404, res)
        return True
    if len(segs) == 4 and segs[1] == "meters" and segs[3] == "room" and method == "POST":
        body = _read_body(handler)
        res = admin.meter.set_meter_room(segs[0], segs[2], str(body.get("room") or ""))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 2 and segs[1] == "enabled":
        body = _read_body(handler)
        res = admin.meter.set_enabled(segs[0], bool(body.get("enabled")))
        if res.get("ok"):
            notify = _notify(admin, body.get("notifyScope", "self"), "meter",
                              "电表值守状态变更",
                              f"账户 {segs[0]} 值守已{'开启' if body.get('enabled') else '暂停'}",
                              body.get("notifyUser", ""), {"action": "set_enabled"})
            res["notify"] = notify
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 2 and segs[1] == "settings":
        body = _read_body(handler)
        res = admin.meter.update_settings(segs[0], body.get("settings") or {})
        if res.get("ok"):
            notify = _notify(admin, body.get("notifyScope", "self"), "meter",
                             "电表值守配置变更", f"账户 {segs[0]} 阈值/轮询已更新",
                             body.get("notifyUser", ""), {"action": "update_settings"})
            res["notify"] = notify
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 麻将助手（只读战绩、群播报，不新增推送通道） ----
    if path == PREFIX + "/api/mahjong/overview" and method == "GET":
        _send_json(handler, 200, admin.mahjong.overview())
        return True
    if path == PREFIX + "/api/mahjong/settings" and method == "POST":
        body = _read_body(handler)
        res = admin.mahjong.save(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/mahjong/test" and method == "POST":
        res = admin.mahjong.test()
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- IP 封禁：后台名单、自动规则、白名单和防火墙同步状态 ----
    ipban = getattr(admin, "ipban", None)
    if path == PREFIX + "/api/ip-ban/overview" and method == "GET":
        if ipban is None:
            _send_json(handler, 503, {"ok": False, "error": "ipban_unavailable"})
            return True
        _send_json(handler, 200, ipban.overview())
        return True
    if path == PREFIX + "/api/ip-ban/ban" and method == "POST":
        if ipban is None:
            _send_json(handler, 503, {"ok": False, "error": "ipban_unavailable"})
            return True
        body = _read_body(handler)
        try:
            res = ipban.ban(
                str(body.get("ip") or ""),
                actor=username,
                source="admin",
                reason=str(body.get("reason") or ""),
                duration_minutes=body.get("durationMinutes"),
                scope=str(body.get("scope") or "all"),
                force=bool(body.get("force")),
            )
        except Exception as exc:  # noqa: BLE001 - 后台需要看到可操作错误
            res = {"ok": False, "error": "ban_failed", "message": str(exc)[:300]}
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/ip-ban/unban" and method == "POST":
        if ipban is None:
            _send_json(handler, 503, {"ok": False, "error": "ipban_unavailable"})
            return True
        body = _read_body(handler)
        res = ipban.unban(
            str(body.get("ip") or ""),
            actor=username,
            source="admin",
            reason=str(body.get("reason") or ""),
        )
        _send_json(handler, 200 if res.get("ok") else 404, res)
        return True
    if path == PREFIX + "/api/ip-ban/config" and method == "POST":
        if ipban is None:
            _send_json(handler, 503, {"ok": False, "error": "ipban_unavailable"})
            return True
        body = _read_body(handler)
        payload = body.get("config") if isinstance(body.get("config"), dict) else body
        try:
            res = ipban.save_config(payload, actor=username)
        except ValueError as exc:
            res = {"ok": False, "error": str(exc), "message": "规则或白名单格式不正确"}
            _send_json(handler, 400, res)
        except Exception as exc:  # noqa: BLE001
            _send_json(handler, 400, {"ok": False, "error": "save_failed", "message": str(exc)[:300]})
        else:
            _send_json(handler, 200, res)
        return True
    if path == PREFIX + "/api/ip-ban/reconcile" and method == "POST":
        if ipban is None:
            _send_json(handler, 503, {"ok": False, "error": "ipban_unavailable"})
            return True
        try:
            res = ipban.reconcile_firewall()
        except Exception as exc:  # noqa: BLE001
            res = {"ok": False, "error": "reconcile_failed", "message": str(exc)[:300]}
        _send_json(handler, 200 if res.get("ok", True) else 500, res)
        return True

    # ---- 机器人指令（只改触发词与启停，不改功能）----
    if path == PREFIX + "/api/robot/commands" and method == "GET":
        _send_json(handler, 200, admin.robot_commands.overview())
        return True
    if path == PREFIX + "/api/robot/commands" and method == "POST":
        body = _read_body(handler)
        res = admin.robot_commands.save(body)
        if res.get("ok") and body.get("commands"):
            _audit_record(admin, username, "update", "机器人指令",
                          f"更新 {len(body.get('commands') or {})} 条指令触发词")
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/robot/commands/reset" and method == "POST":
        body = _read_body(handler)
        res = admin.robot_commands.reset(body)
        if res.get("ok"):
            _audit_record(admin, username, "update", "机器人指令",
                          "恢复默认：" + (str(body.get("id") or "全部")))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 机器人云端配置（插件/看门狗下发口径）----
    if path == PREFIX + "/api/robot/cloud-config" and method == "GET":
        robot_obj = getattr(admin, "robot", None)
        cs = getattr(robot_obj, "config_store", None) if robot_obj is not None else None
        if cs is None:
            _send_json(handler, 503, {"ok": False, "error": "config_unavailable"})
            return True
        _send_json(handler, 200, cs.device_config())
        return True
    if path == PREFIX + "/api/robot/cloud-config" and method == "POST":
        robot_obj = getattr(admin, "robot", None)
        cs = getattr(robot_obj, "config_store", None) if robot_obj is not None else None
        if cs is None:
            _send_json(handler, 503, {"ok": False, "error": "config_unavailable"})
            return True
        body = _read_body(handler)
        patch = body.get("config") if isinstance(body.get("config"), dict) else body
        try:
            res = cs.admin_update(patch or {}, by=username)
        except ValueError as exc:
            _send_json(handler, 400, {"ok": False, "error": str(exc)})
            return True
        if res.get("ok"):
            _audit_record(admin, username, "update", "机器人云端配置",
                          "更新机器人/看门狗下发配置 v" + str(res.get("configVersion")))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 机器人/看门狗上报日志查询（默认脱敏落盘）----
    if path == PREFIX + "/api/robot/logs" and method == "GET":
        robot_obj = getattr(admin, "robot", None)
        ls = getattr(robot_obj, "log_store", None) if robot_obj is not None else None
        if ls is None:
            _send_json(handler, 503, {"ok": False, "error": "log_unavailable"})
            return True
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)

        def _q(name: str) -> str:
            return str((q.get(name) or [""])[0]).strip()

        try:
            limit = int(_q("limit") or "200")
        except ValueError:
            limit = 200
        res = ls.query(date=_q("date"), device=_q("device"), source=_q("source"),
                       level=_q("level"), event=_q("event"),
                       keyword=_q("q") or _q("keyword"), limit=limit)
        _send_json(handler, 200, res)
        return True

    # ---- 机器人队列最近记录（后台“投递记录 → 机器人队列”用）----
    if path == PREFIX + "/api/robot/queue" and method == "GET":
        robot_obj = getattr(admin, "robot", None)
        if robot_obj is None or not hasattr(robot_obj, "snapshot"):
            _send_json(handler, 503, {"ok": False, "error": "queue_unavailable"})
            return True
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            page = int((q.get("page") or ["1"])[0])
        except ValueError:
            page = 1
        try:
            page_size = int((q.get("pageSize") or q.get("limit") or ["100"])[0])
        except ValueError:
            page_size = 100
        status_filter = str((q.get("status") or [""])[0] or "").strip()
        active_only = str((q.get("active") or ["0"])[0]).lower() in ("1", "true", "yes")
        try:
            if hasattr(robot_obj, "snapshot_page"):
                data = robot_obj.snapshot_page(page, page_size,
                                               status=status_filter, active_only=active_only)
                data["ok"] = True
                if not data.get("lastPullAt"):
                    data["lastPullAt"] = str(getattr(robot_obj, "last_pull_at", "") or "")
                _send_json(handler, 200, data)
            else:
                items = robot_obj.snapshot(page_size)
                _send_json(handler, 200, {"ok": True, "items": items,
                                          "total": len(items), "page": 1,
                                          "pageSize": page_size, "pages": 1,
                                          "lastPullAt": str(getattr(robot_obj, "last_pull_at", "") or
                                                            (robot_obj.doc.get("lastPullAt") if hasattr(robot_obj, "doc") else "") or "")})
        except Exception as exc:  # 只影响展示，不影响收发
            _send_json(handler, 503, {"ok": False, "error": "queue_error",
                                      "message": str(exc)[:80]})
        return True

    # ---- 机器人队列后台管理：人工作废 / 删除 / 清理已终结（均走运行中队列实例）----
    if path == PREFIX + "/api/robot/queue/cancel" and method == "POST":
        body = _read_body(handler)
        robot_obj = getattr(admin, "robot", None)
        if robot_obj is None or not hasattr(robot_obj, "admin_cancel"):
            _send_json(handler, 503, {"ok": False, "error": "queue_unavailable"})
            return True
        try:
            item_id = int(body.get("id") or 0)
        except (TypeError, ValueError):
            item_id = 0
        res = robot_obj.admin_cancel(
            item_id, actor=username, reason=str(body.get("reason") or "admin_cancel")[:80])
        if res.get("ok"):
            try:
                admin.sys.record(username, "robot.queue_cancel", "机器人队列", f"#{item_id}")
            except Exception:
                pass
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    if path == PREFIX + "/api/robot/queue/delete" and method == "POST":
        body = _read_body(handler)
        robot_obj = getattr(admin, "robot", None)
        if robot_obj is None or not hasattr(robot_obj, "admin_delete"):
            _send_json(handler, 503, {"ok": False, "error": "queue_unavailable"})
            return True
        try:
            item_id = int(body.get("id") or 0)
        except (TypeError, ValueError):
            item_id = 0
        res = robot_obj.admin_delete(item_id, actor=username)
        if res.get("ok"):
            try:
                admin.sys.record(username, "robot.queue_delete", "机器人队列", f"#{item_id}")
            except Exception:
                pass
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    if path == PREFIX + "/api/robot/queue/clear-terminal" and method == "POST":
        _read_body(handler)
        robot_obj = getattr(admin, "robot", None)
        if robot_obj is None or not hasattr(robot_obj, "admin_clear_terminal"):
            _send_json(handler, 503, {"ok": False, "error": "queue_unavailable"})
            return True
        res = robot_obj.admin_clear_terminal(actor=username)
        if res.get("ok") and int(res.get("removed") or 0) > 0:
            try:
                admin.sys.record(username, "robot.queue_clear", "机器人队列",
                                 f"清理已终结 {res.get('removed')} 条")
            except Exception:
                pass
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 服务器文件管理（只读）----
    if path == PREFIX + "/api/files/list" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        res = admin.files.list_dir((q.get("path") or [""])[0])
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/files/search" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            limit = int((q.get("limit") or ["100"])[0])
        except ValueError:
            limit = 100
        res = admin.files.search((q.get("q") or [""])[0], limit)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/files/thumb" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        res = admin.files.thumb_file((q.get("path") or [""])[0])
        if not res.get("ok"):
            _send_json(handler, 403 if res.get("error") == "locked" else 404, res)
            return True
        try:
            body = Path(res["path"]).read_bytes()
        except OSError:
            _send_json(handler, 404, {"ok": False, "error": "thumb_missing"})
            return True
        _send_inline_file(handler, 200, body, "thumb.jpg", res.get("mime") or "image/jpeg")
        return True
    if path in (PREFIX + "/api/files/raw", PREFIX + "/api/files/download") and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        rel = (q.get("path") or [""])[0]
        inline = path.endswith("/raw")
        res = admin.files.read_file(rel, inline=inline)
        if not res.get("ok"):
            _send_json(handler, 403 if res.get("error") == "locked" else 404, res)
            return True
        file_path = Path(res["path"])
        if not file_path.is_file():
            _send_json(handler, 404, {"ok": False, "error": "read_failed"})
            return True
        try:
            admin.sys.record(username, "download" if not inline else "preview", "服务器文件",
                             rel[:240])
        except Exception:
            pass
        try:
            _send_media_file(handler, file_path, res["name"], res["mime"], inline)
        except (BrokenPipeError, ConnectionResetError):
            pass
        return True

    # ---- 推送中心 ----
    if path == PREFIX + "/api/push/overview" and method == "GET":
        _send_json(handler, 200, admin.push.overview())
        return True

    if path == PREFIX + "/api/push/settings" and method == "GET":
        _send_json(handler, 200, admin.push.settings())
        return True
    if path == PREFIX + "/api/push/settings" and method == "POST":
        body = _read_body(handler)
        res = admin.push.save_settings(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/channels" and method == "GET":
        _send_json(handler, 200, admin.push.channels_status())
        return True
    if path == PREFIX + "/api/push/deliveries" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        try:
            limit = int((q.get("limit") or q.get("pageSize") or ["100"])[0])
        except ValueError:
            limit = 100
        try:
            page = int((q.get("page") or ["1"])[0])
        except ValueError:
            page = 1
        undelivered = str((q.get("undelivered") or ["0"])[0]).lower() in ("1", "true", "yes")
        result_filter = str((q.get("result") or [""])[0]).strip()
        module_filter = str((q.get("module") or [""])[0]).strip()
        try:
            days = int((q.get("days") or ["0"])[0])
        except ValueError:
            days = 0
        _send_json(handler, 200, admin.push.deliveries(limit, undelivered, days,
                                                       result_filter, page, limit,
                                                       module_filter))
        return True
    if path == PREFIX + "/api/push/deliveries/delete" and method == "POST":
        body = _read_body(handler)
        res = admin.push.delete_delivery(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/deliveries/resend" and method == "POST":
        body = _read_body(handler)
        res = admin.push.resend_delivery(body, actor=username)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/subscriptions/readiness" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        module = str((q.get("module") or [""])[0])
        _send_json(handler, 200, admin.push.subscription_readiness(module))
        return True
    if path == PREFIX + "/api/push/subscriptions/test" and method == "POST":
        body = _read_body(handler)
        res = admin.push.test_subscription(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/template/preview" and method == "POST":
        body = _read_body(handler)
        res = admin.push.preview_template(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/template/test" and method == "POST":
        body = _read_body(handler)
        res = admin.push.test_template(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/bark/test" and method == "POST":
        body = _read_body(handler)
        res = admin.push.test_bark(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/bark/users/remove" and method == "POST":
        body = _read_body(handler)
        res = admin.push.remove_bark_user(str(body.get("userToken") or ""))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/bark/devices/remove" and method == "POST":
        body = _read_body(handler)
        res = admin.push.remove_bark_device(str(body.get("userToken") or ""),
                                            str(body.get("deviceId") or ""))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/wechat/test" and method == "POST":
        body = _read_body(handler)
        res = admin.push.test_wechat(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path.startswith(PREFIX + "/api/push/wechat/users/") and path.endswith("/remove") and method == "POST":
        token = urllib.parse.unquote(path[len(PREFIX + "/api/push/wechat/users/"):-len("/remove")].strip("/"))
        res = admin.push.remove_wechat_user(token)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path.startswith(PREFIX + "/api/push/wecom/users/") and path.endswith("/remove") and method == "POST":
        token = urllib.parse.unquote(path[len(PREFIX + "/api/push/wecom/users/"):-len("/remove")].strip("/"))
        res = admin.push.remove_wecom_user(token)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/robot" and method == "GET":
        _send_json(handler, 200, admin.push.robot_info())
        return True
    if path == PREFIX + "/api/push/robot" and method == "POST":
        body = _read_body(handler)
        res = admin.push.save_robot(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/robot/test" and method == "POST":
        body = _read_body(handler)
        res = admin.push.test_robot(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/robot/unbind" and method == "POST":
        body = _read_body(handler)
        res = admin.push.unbind_robot(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/robot/remove" and method == "POST":
        body = _read_body(handler)
        res = admin.push.remove_robot(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/wecom" and method == "GET":
        _send_json(handler, 200, admin.push.wecom_info())
        return True
    if path == PREFIX + "/api/push/wecom" and method == "POST":
        body = _read_body(handler)
        res = admin.push.save_wecom(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/wecom/qr" and method == "GET":
        res = admin.push.wecom_qr()
        _send_json(handler, 200 if res.get("ok") else 404, res)
        return True
    if path == PREFIX + "/api/push/wecom/test" and method == "POST":
        body = _read_body(handler)
        res = admin.push.wecom_test(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/wecom/robot-alert/test" and method == "POST":
        res = admin.push.test_robot_offline_alert()
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path.startswith(PREFIX + "/api/push/wecom/users/") and method == "POST":
        token = urllib.parse.unquote(path[len(PREFIX + "/api/push/wecom/users/"):].strip("/"))
        body = _read_body(handler)
        res = admin.push.set_wecom_user(token, body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    if path == PREFIX + "/api/push/reminders" and method == "GET":
        q = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        module = str((q.get("module") or ["todo"])[0])[:20]
        _send_json(handler, 200, admin.push.reminder_board(module))
        return True
    if path == PREFIX + "/api/push/send" and method == "POST":
        body = _read_body(handler)
        res = admin.push.send_custom(body.get("userToken"), body.get("deviceIds"),
                                     body.get("title"), body.get("body"),
                                     body.get("channels"))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # b42：定向推送 / 服务器备份完成通知
    if path == PREFIX + "/api/push/backup-notify" and method == "GET":
        _send_json(handler, 200, admin.push.backup_notify_settings())
        return True
    if path == PREFIX + "/api/push/backup-notify" and method == "POST":
        body = _read_body(handler)
        res = admin.push.save_backup_notify(body)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/push/backup-notify/test" and method == "POST":
        latest = admin.backup.list().get("items") or []
        item = latest[0] if latest else {"name": "manual-test.db", "size": 0, "stats": {}}
        res = admin.push.send_backup_notice(item, test=True)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- b54：用户管理：删除 App 用户并撤销全部令牌 ----
    if path.startswith(PREFIX + "/api/users/") and method == "DELETE":
        token = urllib.parse.unquote(path[len(PREFIX + "/api/users/"):].strip("/"))
        res = admin.push.delete_user(token)
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    rest = path[len(PREFIX + "/api/push"):]
    segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
    if len(segs) == 3 and segs[0] == "users" and segs[2] == "role" and method == "POST":
        body = _read_body(handler)
        res = admin.push.set_user_role(segs[1], body.get("role"))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 3 and segs[0] == "users" and segs[2] == "prefs" and method == "POST":
        body = _read_body(handler)
        push_enabled = body["pushEnabled"] if "pushEnabled" in body else body.get("enabled")
        res = admin.push.set_user(segs[1], push_enabled=push_enabled,
                                  modules=body.get("modules"))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 4 and segs[0] == "users" and segs[2] == "devices" and method == "POST":
        body = _read_body(handler)
        res = admin.push.set_device(segs[1], segs[3], enabled=body.get("enabled"),
                                    modules=body.get("modules"), name=body.get("name"))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 5 and segs[0] == "users" and segs[2] == "devices" \
            and segs[4] == "remove" and method == "POST":
        res = admin.push.remove_device(segs[1], segs[3])
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 数据库备份与还原 ----
    if path == PREFIX + "/api/backup/list" and method == "GET":
        _send_json(handler, 200, admin.backup.list())
        return True
    if path == PREFIX + "/api/backup/create" and method == "POST":
        res = admin.backup.create()
        if res.get("ok"):
            # b42：按后台“服务器数据备份通知”接收人发 Bark；未启用/未选人不发。
            try:
                res["notify"] = admin.push.send_backup_notice(res.get("item") or {})
            except Exception as e:
                res["notify"] = {"ok": False, "reason": "exception", "error": str(e)}
        _send_json(handler, 200, res)
        return True
    rest = path[len(PREFIX + "/api/backup"):]
    segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
    if len(segs) == 2 and segs[0] == "restore" and method == "POST":
        body = _read_body(handler)
        res = admin.backup.restore(segs[1], actor=str(body.get("actor") or "涛"))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 2 and segs[0] == "download" and method == "GET":
        data = admin.backup.read(segs[1])
        if data:
            _send_file(handler, 200, data, segs[1], "application/x-sqlite3")
        else:
            _send_json(handler, 404, {"ok": False, "error": "backup_not_found"})
        return True
    if len(segs) == 2 and segs[0] == "delete" and method == "POST":
        ok = admin.backup.delete(segs[1])
        _send_json(handler, 200 if ok else 404, {"ok": ok})
        return True

    # ---- 只读接入（微信插件 / 第三方工具）----
    board = getattr(admin, "readonly", None)
    if path == PREFIX + "/api/readonly" and method == "GET":
        if board is None:
            _send_json(handler, 501, {"ok": False, "error": "not_supported"})
        else:
            _send_json(handler, 200, board.overview())
        return True
    if path == PREFIX + "/api/readonly/code" and method == "POST":
        body = _read_body(handler)
        if board is None:
            _send_json(handler, 501, {"ok": False, "error": "not_supported"})
        else:
            res = board.set_code(str(body.get("code") or ""))
            _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/readonly/tokens/reset" and method == "POST":
        if board is None:
            _send_json(handler, 501, {"ok": False, "error": "not_supported"})
        else:
            _send_json(handler, 200, board.reset())
        return True
    if path == PREFIX + "/api/readonly/tokens" and method == "POST":
        body = _read_body(handler)
        if board is None:
            _send_json(handler, 501, {"ok": False, "error": "not_supported"})
        else:
            res = board.issue(str(body.get("device") or ""))
            _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/readonly/tokens/revoke" and method == "POST":
        body = _read_body(handler)
        res = board.revoke(str(body.get("id") or "")) if board else {"ok": False, "error": "not_supported"}
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if path == PREFIX + "/api/readonly/tokens/delete" and method == "POST":
        body = _read_body(handler)
        res = board.delete(str(body.get("id") or "")) if board else {"ok": False, "error": "not_supported"}
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 房源板块接入用户 ----
    if path == PREFIX + "/api/house/users" and method == "GET":
        _send_json(handler, 200, admin.push.house_users())
        return True
    rest = path[len(PREFIX + "/api/house/users"):]
    segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
    if len(segs) == 2 and segs[1] == "access" and method == "POST":
        body = _read_body(handler)
        res = admin.push.set_house_access(segs[0], bool(body.get("enabled")))
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    # ---- 房源管理 ----
    if path == PREFIX + "/api/house/export" and method == "GET":
        q = urllib.parse.urlparse(handler.path).query
        fmt = "csv" if "format=csv" in q else "json"
        data, fname = (admin.house.export_csv() if fmt == "csv"
                       else admin.house.export_json())
        ctype = "text/csv; charset=utf-8" if fmt == "csv" else "application/json; charset=utf-8"
        _send_file(handler, 200, data, fname, ctype)
        return True
    if path.startswith(PREFIX + "/api/house/media/"):
        if method != "GET":
            _send_json(handler, 405, {"ok": False, "error": "method_not_allowed"})
            return True
        rest = path[len(PREFIX + "/api/house/media/"):]
        segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
        if len(segs) != 2:
            _send_json(handler, 404, {"ok": False, "error": "not_found"})
            return True
        body, ctype = admin.house.media_bytes(segs[0], segs[1])
        if body is None:
            _send_json(handler, 404, {"ok": False, "error": "not_found"})
        else:
            _send_inline_file(handler, 200, body, segs[1], ctype or "application/octet-stream")
        return True

    if path == PREFIX + "/api/house/houses" and method == "GET":
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        def _int(name: str, default: int) -> int:
            try:
                return int((qs.get(name) or [str(default)])[0])
            except (TypeError, ValueError):
                return default
        _send_json(handler, 200, admin.house.list(
            q=(qs.get("q") or [""])[0], tower=(qs.get("tower") or [""])[0],
            status=(qs.get("status") or [""])[0],
            page=_int("page", 1), page_size=_int("limit", 0)))
        return True

    if path == PREFIX + "/api/house/houses" and method == "POST":
        body = _read_body(handler)
        room_key = str(body.get("roomKey") or "").strip()
        fields = body.get("fields") or {}
        if not room_key:
            _send_json(handler, 400, {"ok": False, "error": "room_key_required"})
            return True
        scope = str(body.get("notifyScope") or "all").lower()
        notify_user_token = ""
        if scope == "self":
            notify_user_token = _resolve_user_token(admin, body.get("notifyUser", ""))
            if not notify_user_token:
                scope = "none"
        res = admin.house.create(
            room_key, fields, notify_scope=scope, notify_user_token=notify_user_token)
        if res.get("ok"):
            _spawn_house_delivery(admin, scope)
            res["notify"] = {"queued": scope != "none", "scope": scope}
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True

    if not path.startswith(PREFIX + "/api/house/houses"):
        _send_json(handler, 404, {"ok": False, "error": "not_found"})
        return True
    rest = path[len(PREFIX + "/api/house/houses"):]
    segs = [urllib.parse.unquote(s) for s in rest.strip("/").split("/") if s]
    if len(segs) == 1 and method == "GET":
        doc = admin.house.detail(segs[0])
        if doc is None:
            _send_json(handler, 404, {"ok": False, "error": "not_found"})
        else:
            _send_json(handler, 200, {"ok": True, "house": doc})
        return True
    if len(segs) == 1 and method == "PUT":
        body = _read_body(handler)
        scope = str(body.get("notifyScope") or "all").lower()
        notify_user_token = ""
        if scope == "self":
            notify_user_token = _resolve_user_token(admin, body.get("notifyUser", ""))
            if not notify_user_token:
                scope = "none"
        res = admin.house.update(
            segs[0], body.get("fields") or {},
            notify_scope=scope, notify_user_token=notify_user_token)
        if res.get("ok"):
            _spawn_house_delivery(admin, scope)
            res["notify"] = {"queued": scope != "none", "scope": scope}
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 2 and segs[1] == "delete" and method == "POST":
        body = _read_body(handler)
        scope = str(body.get("notifyScope") or "all").lower()
        notify_user_token = ""
        if scope == "self":
            notify_user_token = _resolve_user_token(admin, body.get("notifyUser", ""))
            if not notify_user_token:
                scope = "none"
        res = admin.house.delete(
            segs[0], notify_scope=scope, notify_user_token=notify_user_token)
        if res.get("ok"):
            _spawn_house_delivery(admin, scope)
            res["notify"] = {"queued": scope != "none", "scope": scope}
        _send_json(handler, 200 if res.get("ok") else 400, res)
        return True
    if len(segs) == 2 and segs[1] == "restore" and method == "POST":
        _send_json(handler, 410, {"ok": False, "error": "recycle_bin_removed",
                                  "note": "后台删除已改为永久删除，不再提供恢复"})
        return True
    if len(segs) == 2 and segs[1] == "ledger" and method == "GET":
        _send_json(handler, 200, {"ok": True, "ledger": admin.house.ledger(segs[0])})
        return True

    _send_json(handler, 404, {"ok": False, "error": "not_found"})
    return True


def _serve_static(handler: Any) -> None:
    static_dir = Path(__file__).resolve().parent / "admin_static"
    page = static_dir / "index.html"
    try:
        body = page.read_bytes()
    except OSError:
        body = b"<h1>admin console missing</h1>"
    handler.send_response(200)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Cache-Control", "no-store, max-age=0")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)
