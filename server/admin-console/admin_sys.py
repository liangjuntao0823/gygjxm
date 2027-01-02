#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 管理后台 —— 服务器看板与进程控制（admin_sys）
=========================================================
- 纯标准库读取 /proc、/proc/meminfo、/proc/stat、/proc/net/dev、shutil.disk_usage；
  CPU/网络速率用短采样计算，不依赖 psutil。
- 进程控制只开放白名单内、为 App 服务的 unit；命令参数取自白名单 dict，
  绝不接受前端传入任意服务名或 shell 串。
- 边界（用户既定口径）：
    * meter-watch（8082，本服务）：允许 start / restart / stop。
    * bark-server（8081，v2.4.0）：只读展示状态，不提供启停/重启。
    * wecom-push（8090，企业微信中继）：允许 start / restart / stop。
    * jianli-majiang（8878）：只展示运行状态并允许 start / restart / stop。

流量 KPI 口径：按服务器出网流量（tx）累计，套餐默认 300GB/月；累计状态落盘
admin_traffic.json，服务重启不丢，跨月自动归零。
- 所有控制动作与后台写操作写入审计记录，落盘到 admin_audit.json，
  跨服务重启保留，供后台「操作日志」查看。
"""

from __future__ import annotations

import fcntl
import json
import os
import secrets
import shutil
import subprocess
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any

# 白名单：key=systemd unit；can_control=False 的只展示不操作
SERVICES: dict[str, dict[str, Any]] = {
    "meter-watch.service": {
        "display": "meter-watch（值守 + 同步 API · 8082）",
        "can_control": True,
        "desc": "电表云端值守、房源同步 API、通知中心、管理后台入口",
    },
    "bark-server.service": {
        "display": "bark-server（自建推送 · 8081）",
        "can_control": False,
        "desc": "APNs 投递层，v2.4.0 锁定版本，仅展示状态",
    },
    "wecom-push.service": {
        "display": "wecom-push（企业微信中继 · 8090）",
        "can_control": True,
        "desc": "企业微信应用消息中继；后台「推送通道」里的企微配置和测试都经过它",
    },
    "jianli-majiang.service": {
        "display": "jianli-majiang（麻将服务 · 8878）",
        "can_control": True,
        "desc": "监利红中麻将服务，systemd 常驻；与公寓管家数据相互独立",
    },
    "nginx.service": {
        "display": "nginx（看家系统 · 8443 HTTPS 入口）",
        "can_control": True,
        "desc": "实际监听 8443 的 Nginx，HTTPS 反向代理到 home-watch 本机 3100；重启会短暂影响本机其他 Nginx 站点",
    },
    "home-watch.service": {
        "display": "home-watch（看家系统 Web 后端 · 3100）",
        "can_control": True,
        "desc": "看家系统 Web 进程，本机监听 3100；由 Nginx 8443 反向代理对外提供访问",
    },
    "home-watch-coturn.service": {
        "display": "home-watch-coturn（看家系统 · 视频中继）",
        "can_control": True,
        "desc": "看家系统 WebRTC 音视频中继，是 8443 看家页面的配套辅助服务",
    },
}

SYSTEMCTL_TIMEOUT = 10.0
NET_SAMPLE_SEC = 0.25
AUDIT_CAP = 2000
AUDIT_DEFAULT_LIMIT = 500
AUDIT_FILE = "admin_audit.json"
AUDIT_EXTRA_FIELDS = (
    "ip", "remoteAddr", "forwardedFor", "realIp",
    "method", "path", "query", "url",
    "userAgent", "referer", "acceptLanguage", "contentType",
    "requestBody", "responseStatus", "responseOk", "responseError",
    "durationMs", "event", "eventLabel", "eventTime", "eventResult", "eventData",
    "ipLocation", "location", "count", "source", "banStatus", "banId",
    "reason", "durationLabel",
)
AUDIT_INT_FIELDS = {"responseStatus", "durationMs", "seq", "count"}
AUDIT_BOOL_FIELDS = {"responseOk"}
AUDIT_ACTION_LABELS = {
    "start": "启动服务",
    "restart": "重启服务",
    "stop": "停止服务",
    "update": "修改设置",
    "create": "新增",
    "delete": "删除",
    "backup": "创建备份",
    "restore": "还原备份",
    "login": "登录",
    "logout": "退出登录",
    "password": "修改密码",
    "send": "发送消息",
    "rotate": "轮换密钥/接入码",
    "upload": "上传文件",
    "download": "下载文件",
    "export": "导出数据",
    "view": "查看",
    "preview": "预览",
    "enable": "启用",
    "revoke": "停用/吊销",
    "ban": "封禁 IP",
    "unban": "解封 IP",
    "unauthorized": "未授权访问",
    "ssh_bruteforce": "SSH 爆破尝试",
    "ssh_auto_banned": "SSH 爆破自动封禁",
    "ssh_password_login": "SSH 密码/root 登录",
    "sensitive_file_download": "敏感文件下载",
    "web_scan_detected": "网站扫描/接口爆破",
}
AUDIT_SECURITY_ACTIONS = {
    "unauthorized", "ban", "unban", "ssh_bruteforce", "ssh_auto_banned",
    "ssh_password_login", "sensitive_file_download", "web_scan_detected",
}
AUDIT_PARAM_LABELS = {
    "ip": "IP 地址", "reason": "原因", "durationMinutes": "封禁时长（分钟）",
    "durationLabel": "封禁时长", "actor": "操作人", "source": "来源",
    "banId": "封禁记录编号", "id": "记录编号", "ruleId": "规则编号",
    "hitCount": "命中次数", "count": "次数", "roomKey": "房号",
    "roomNo": "房号", "tower": "座", "layout": "户型", "price": "租金",
    "landlord": "房东", "status": "状态", "name": "名称", "title": "标题",
    "body": "内容", "content": "内容", "enabled": "是否启用",
    "autoBlockEnabled": "自动封禁", "whitelist": "白名单", "rules": "封禁规则",
    "config": "配置", "userToken": "用户标识", "token": "令牌",
    "channel": "通知通道", "module": "模块", "event": "事件", "days": "天数",
    "limit": "条数", "owner": "归属用户", "scope": "范围", "method": "请求方法",
    "path": "请求路径", "query": "查询参数", "url": "完整地址",
    "username": "用户名", "role": "角色", "phone": "手机号",
    "remark": "备注", "note": "备注", "address": "地址", "expiresAtText": "到期时间",
    "firewallMessage": "防火墙状态", "location": "归属地", "ipLocation": "归属地",
    "banStatus": "封禁状态", "eventLabel": "事件类型",
}
AUDIT_SENSITIVE_PARAM_KEYS = {
    "password", "oldPassword", "newPassword", "confirmPassword", "secret",
    "token", "accessToken", "refreshToken", "cookie", "authorization",
    "code", "verifyCode", "captcha",
}
AUDIT_VALUE_LABELS = {
    "status": {
        "available": "待租/已上架",
        "rented": "已出租",
        "offline": "已下架",
        "active": "生效中",
        "revoked": "已解封",
        "expired": "已到期",
        "disabled": "已停用",
        "enabled": "已启用",
    },
    "scope": {"all": "全部来源", "ssh": "仅 SSH"},
}
TRAFFIC_FILE = "admin_traffic.json"
MONTHLY_TRAFFIC_QUOTA_BYTES = 300_000_000_000  # 300GB/月（出网流量）
BOOT_SEED_WINDOW_SEC = 24 * 3600

# ---------------------------------------------------------------------------
# 服务端版本与发布记录（后端运行时统一版本号）
# 与后台网页版本 ADMIN_VERSION（build_admin.py）相互独立：后者只随前端构建递增。
# 每次部署 meter-watch / notify-hub 等后端运行时：
#   1) 递增 SERVER_VERSION（常规 +0.1，紧急热修 +0.0.1）并更新 SERVER_RELEASED_AT；
#   2) 在 SERVER_RELEASES 顶部追加一条（日期 / 版本 / 对应提交 / 摘要）；
#   3) 走本地测试 → commit+push → 备份部署 → 冒烟，严禁先部署后补提交。
# /api/meter/health 返回 serverVersion；后台「系统 → 服务器与文件」读 overview.release。
# ---------------------------------------------------------------------------
SERVER_VERSION = "v1.4"
SERVER_RELEASED_AT = "2027-01-02"
SERVER_RELEASES: list[dict[str, Any]] = [
    {
        "version": "v1.4",
        "date": "2027-01-02",
        "commit": "2f5bf51+",
        "current": True,
        "backfilled": False,
        "title": "电表房东端改为手机号账号登录，旧免登录链接作废，后台新增账号管理",
        "changes": [
            "房东统一从固定地址 /m/ 用 11 位手机号 + 密码登录；邀请码开通改为三步：验证邀请码 → 注册手机号密码 → 开通绑定，原电表、邀请码、服务期、企微/微信绑定、BD 码、推送与机器人查询等功能全部保留",
            "旧版 /m/manage?k= 免登录专属链接全部作废，管理接口改为登录会话并按账号绑定的租户做归属校验，防止越权访问；后台可一键批量作废所有历史旧链接",
            "超管后台「邀请/电表」页新增房东登录账号管理：为已开通租户开号、重置密码（可随机且仅显示一次）、改手机号、停用/启用、删除登录凭证（不删电表与业务数据）",
            "登录失败按手机号与 IP 限流锁定，密码使用 PBKDF2 哈希存储、账号文件 0600 权限；修改密码后其他设备会话退出，停用账号立即失效",
            "兼容早期直接建档、没有邀请码的存量租户：后台打开「邀请/电表」页会幂等补建一条仅作登录锚点的已开通记录，沿用原租户及全部电表、轮询、推送配置，不重新建档、不丢数据，随后即可在账号管理里为其开号；另提供同步接口供运维兜底",
        ],
    },
    {
        "version": "v1.3",
        "date": "2027-01-02",
        "commit": "858adab+",
        "current": False,
        "backfilled": False,
        "title": "抽签新增每日牌运、手气指数与财神方位",
        "changes": [
            "「抽签」结果在签文后新增今日牌运等级、手气指数（55–99）、当日财神方位与一句牌桌提示；运势按日期+玩家确定性生成，同一天重复抽签整套复用，不改变原有每日一签规则",
            "财神方位按当日日干支依传统《玉匣记》财神歌推算（甲乙东北、丙丁西南、戊己正北、庚辛正东、壬癸正南），当天全群一致，文案标注娱乐参考；群菜单与后台指令说明同步更新",
        ],
    },
    {
        "version": "v1.2",
        "date": "2027-01-02",
        "commit": "e8f33cb+",
        "current": False,
        "backfilled": False,
        "title": "麻将群谜语换通用题库并新增脑筋急转弯，错误指令回群菜单，移除搞笑称号",
        "changes": [
            "「猜谜语」题库移除麻将主题，整体换成通用物谜/动物/日常谜语；新增「脑筋急转弯」玩法：@机器人 发「脑筋急转弯」或「急转弯」出题，抢答、提示、揭晓、换一题与谜语一致，猜中计入当天榜单",
            "群里 @机器人 发出无法识别的指令时改为回复「麻将群指令菜单」；新增「菜单/帮助/指令/功能」指令随时查看，菜单按后台启用状态与自定义触发词动态生成",
            "移除「今日搞笑称号/奖状」玩法（原 @机器人 发「今日称号/搞笑称号/奖状」）",
        ],
    },
    {
        "version": "v1.1",
        "date": "2027-01-02",
        "commit": "9df7869+",
        "current": False,
        "backfilled": False,
        "title": "投递记录补发闭环，机器人待拉队列新增管理入口",
        "changes": [
            "投递记录点「补发」后，原异常记录直接显示补发结果：成功转绿色「已补发成功」，仍失败显示原因，机器人通道显示「补发中」并自动刷新；首次失败原因保留可查",
            "「推送中心 → 投递记录 → 机器人队列」新增状态筛选、在途消息「作废/强制作废」、已终结记录「删除」与「清理已终结」，机器人指令页顶部加入口和在途数量角标，可处理长期卡在领取中的消息",
        ],
    },
    {
        "version": "v1.0",
        "date": "2027-01-01",
        "commit": "566e286",
        "current": False,
        "backfilled": False,
        "title": "麻将群新增抢答谜语与战绩称号，抽签改为每人每天一签；撤回引发闪退的@补丁",
        "changes": [
            "群内新增「猜谜语」抢答：出题不提前泄露提示，猜中累计按自然日清零",
            "新增战绩搞笑称号",
            "「抽签」改为每人每天一签，当天重复抽签复用同一支签",
            "撤回当日傍晚的群回复强制@发起人补丁（1271f78）：该补丁触发微信插件 0.5.19 真@发送路径闪退，已由 566e286 精确撤回，线上恢复稳定版",
        ],
    },
    {
        "version": "历史补登",
        "date": "2026-12-31",
        "commit": "4e85423 / 28ec633",
        "current": False,
        "backfilled": True,
        "title": "机器人掉线阈值与误报修复、管理员「查在线」指令、后台推送状态展示",
        "changes": [
            "修复机器人掉线判定阈值与误报，掉线/恢复通知与后台推送状态展示优化（4e85423）",
            "微信机器人与企业微信插件新增管理员「查在线」，返回最近握手时间（4e85423、28ec633）",
            "安全巡检与推送中继同步更新（4e85423）",
        ],
    },
]


def release_info() -> dict[str, Any]:
    """服务端版本与发布记录（纯内存常量，供 health 与后台看板共用）。"""
    return {
        "version": SERVER_VERSION,
        "releasedAt": SERVER_RELEASED_AT,
        "releases": [dict(item) for item in SERVER_RELEASES],
    }


def _read_lines(path: str) -> list[str]:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.readlines()
    except OSError:
        return []


def _cpu_totals() -> tuple[int, int]:
    """返回 (空闲 jiffies, 总 jiffies)，取自 /proc/stat 首行 cpu。"""
    lines = _read_lines("/proc/stat")
    if not lines:
        return 0, 1
    parts = lines[0].split()
    if len(parts) < 5 or parts[0] != "cpu":
        return 0, 1
    vals = [int(x) for x in parts[1:] if x.isdigit()]
    idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
    return idle, sum(vals)


def _mem() -> dict[str, int]:
    info: dict[str, int] = {}
    for line in _read_lines("/proc/meminfo"):
        parts = line.split(":")
        if len(parts) == 2:
            try:
                info[parts[0].strip()] = int(parts[1].strip().split()[0]) * 1024
            except (ValueError, IndexError):
                pass
    total = info.get("MemTotal", 0)
    avail = info.get("MemAvailable", info.get("MemFree", 0))
    used = max(0, total - avail)
    return {"total": total, "used": used, "free": info.get("MemFree", 0),
            "available": avail}


def _net_counters() -> tuple[int, int]:
    """所有非回环网卡的累计收发字节；回环不算服务器对外流量。"""
    rx = tx = 0
    for line in _read_lines("/proc/net/dev")[2:]:
        if ":" not in line:
            continue
        iface, rest = line.split(":", 1)
        if iface.strip() == "lo":
            continue
        vals = rest.split()
        if len(vals) >= 10:
            try:
                rx += int(vals[0])
                tx += int(vals[8])
            except ValueError:
                pass
    return rx, tx


def _loadavg() -> list[float]:
    try:
        return [float(x) for x in os.getloadavg()]
    except OSError:
        return [0.0, 0.0, 0.0]


def _cpu_percent() -> float:
    idle1, total1 = _cpu_totals()
    time.sleep(NET_SAMPLE_SEC)
    idle2, total2 = _cpu_totals()
    idle_d, total_d = idle2 - idle1, total2 - total1
    if total_d <= 0:
        return 0.0
    return round(max(0.0, min(100.0, (1 - idle_d / total_d) * 100)), 1)


def _audit_value_text(value: Any, *, depth: int = 0) -> str:
    if value is None or value == "":
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        if not value:
            return "空列表"
        if all(not isinstance(item, (dict, list)) for item in value):
            text = "、".join(str(item) for item in value[:5])
            if len(value) > 5:
                text += f" 等 {len(value)} 项"
            return text
        return f"{len(value)} 项"
    if isinstance(value, dict):
        if depth >= 1:
            return f"{len(value)} 个字段"
        parts = []
        for key, sub in list(value.items())[:6]:
            label = AUDIT_PARAM_LABELS.get(str(key), str(key))
            text = _audit_value_text(sub, depth=depth + 1)
            if text:
                parts.append(f"{label}={text}")
        if len(value) > 6:
            parts.append(f"另有 {len(value) - 6} 个字段")
        return "，".join(parts)
    return str(value)


def _audit_param_summary(request_body: Any, *, limit: int = 420) -> str:
    if request_body in (None, "", {}, [], "{}"):
        return ""
    body = request_body
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except (TypeError, ValueError):
            return str(body)[:limit]
    if not isinstance(body, dict):
        return _audit_value_text(body)[:limit]

    merged: dict[str, Any] = {}
    fields = body.get("fields")
    if isinstance(fields, dict):
        for key, value in fields.items():
            merged.setdefault(str(key), value)
    for key, value in body.items():
        if key == "fields":
            continue
        merged.setdefault(str(key), value)

    pieces: list[str] = []
    for key, value in merged.items():
        if key in AUDIT_SENSITIVE_PARAM_KEYS:
            continue
        if value in (None, "", [], {}):
            continue
        label = AUDIT_PARAM_LABELS.get(key, key)
        if key == "rules" and isinstance(value, list):
            names = []
            for rule in value[:4]:
                if isinstance(rule, dict):
                    names.append(str(rule.get("name") or rule.get("id") or "规则"))
            text = f"{len(value)} 条（{'、'.join(names)}）" if names else f"{len(value)} 条"
        elif key == "config" and isinstance(value, dict):
            text = _audit_value_text(value)
        elif key in AUDIT_VALUE_LABELS and isinstance(value, str):
            text = AUDIT_VALUE_LABELS[key].get(value, value)
        else:
            text = _audit_value_text(value)
        if text:
            pieces.append(f"{label}：{text}")
    summary = "；".join(pieces)
    return summary[:limit]


def _audit_result_text(item: dict[str, Any]) -> str:
    status = item.get("responseStatus")
    ok = item.get("responseOk")
    has_status = status not in (None, "", 0, "0")
    has_result = ok is True or ok is False
    if not has_status and not has_result:
        return ""
    if ok is True:
        result = "成功"
    elif ok is False:
        result = "失败"
    else:
        result = "未记录结果"
    status_text = f"HTTP {status}" if has_status else ""
    return "，".join(part for part in (status_text, result) if part)


def describe_audit_item(item: dict[str, Any]) -> str:
    """把原始审计字段整理成房东也能看懂的一句话；原始字段仍完整保留。"""
    if not isinstance(item, dict):
        return ""

    action = str(item.get("action") or "")
    event = str(item.get("event") or "")
    event_label = str(item.get("eventLabel") or "")
    action_label = event_label or AUDIT_ACTION_LABELS.get(action, action or "操作")
    actor = str(item.get("actor") or "系统")
    target = str(item.get("target") or "")
    detail = str(item.get("detail") or "").strip()
    method = str(item.get("method") or "").upper()
    path = str(item.get("path") or item.get("url") or "")
    request_line = " ".join(part for part in (method, path) if part)
    result_text = _audit_result_text(item)
    ip = str(item.get("ip") or item.get("remoteAddr") or "")
    location = str(item.get("ipLocation") or item.get("location") or "")
    source = str(item.get("source") or "")
    count = item.get("count")
    ban_status = str(item.get("banStatus") or "")
    ban_id = str(item.get("banId") or "")
    reason = str(item.get("reason") or "")
    duration_label = str(item.get("durationLabel") or "")
    error = str(item.get("responseError") or "")
    params = _audit_param_summary(item.get("requestBody"))

    service_meta = SERVICES.get(target) if target.endswith(".service") else None
    target_text = service_meta["display"] if service_meta else target

    if action == "unauthorized" or event == "admin_unauthorized":
        head = "未登录或会话过期的访问被系统拦截"
        if target_text:
            head += f"，访问对象：{target_text}"
    elif action == "login":
        if item.get("responseOk") is False or "失败" in detail or "过多" in detail:
            head = f"{actor} 尝试登录管理后台但未成功"
        else:
            head = f"{actor} 成功登录管理后台"
    elif action in ("start", "restart", "stop") and service_meta:
        verb = {"start": "启动", "restart": "重启", "stop": "停止"}[action]
        head = f"{actor} {verb}了服务「{target_text}」"
    elif action in AUDIT_SECURITY_ACTIONS or event:
        head = f"安全事件：{action_label}"
        if target_text and target_text not in ("服务器安全告警", "后台接口", "IP 封禁"):
            head += f"（{target_text}）"
    elif target_text:
        head = f"{actor}执行了「{action_label}」，对象：{target_text}"
    else:
        head = f"{actor}执行了「{action_label}」"

    parts = [head]

    if request_line and request_line not in detail:
        parts.append(f"请求：{request_line}")

    if action in AUDIT_SECURITY_ACTIONS or event or action in ("ban", "unban"):
        if ip and ip != "未知":
            ip_text = f"来源 IP：{ip}"
            if location:
                ip_text += f"（归属地：{location}）"
            parts.append(ip_text)
        if source:
            parts.append(f"来源：{source}")
        if count not in (None, "", 0, "0"):
            parts.append(f"命中/次数：{count}")
        if ban_status:
            parts.append(f"封禁状态：{ban_status}")
        if ban_id:
            parts.append(f"封禁记录编号：{ban_id}")

    if reason:
        parts.append(f"原因：{reason}")
    if duration_label:
        parts.append(f"封禁时长：{duration_label}")

    if detail and detail != request_line and not detail.startswith(request_line + " "):
        parts.append(f"详情：{detail}")

    if params:
        parts.append(f"提交内容：{params}")

    if result_text:
        parts.append(f"结果：{result_text}")
    if error:
        parts.append(f"错误：{error}")

    return "；".join(part.rstrip("；。") for part in parts if part) + "。"


class SystemBoard:
    def __init__(self, audit_path: str | os.PathLike[str] | None = None,
                 traffic_path: str | os.PathLike[str] | None = None,
                 monthly_quota_bytes: int = MONTHLY_TRAFFIC_QUOTA_BYTES) -> None:
        self._audit_lock = threading.RLock()
        self._audit_path = Path(audit_path) if audit_path else None
        self._audit: list[dict[str, Any]] = self._load_audit()
        self._audit_seq = max((int(row.get("seq") or 0) for row in self._audit), default=0)
        self._traffic_lock = threading.Lock()
        self._traffic_path = Path(traffic_path) if traffic_path else None
        self._traffic: dict[str, Any] = self._load_traffic()
        self._monthly_quota_bytes = max(0, int(monthly_quota_bytes))

    # ---- 月流量累计（出网计费口径）----
    def _load_traffic(self) -> dict[str, Any]:
        path = self._traffic_path
        if path is None:
            return {}
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return {}
        if not isinstance(doc, dict):
            return {}
        return {
            "month": str(doc.get("month") or ""),
            "usedIn": max(0, int(doc.get("usedIn") or 0)),
            "usedOut": max(0, int(doc.get("usedOut") or 0)),
            "lastRx": max(0, int(doc.get("lastRx") or 0)),
            "lastTx": max(0, int(doc.get("lastTx") or 0)),
            "updatedAt": str(doc.get("updatedAt") or ""),
        }

    def _save_traffic_locked(self) -> None:
        path = self._traffic_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps({"version": 1, **self._traffic},
                                      ensure_ascii=False, indent=2),
                           encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
        except OSError:
            pass

    @staticmethod
    def _boot_epoch() -> float:
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                up = float(f.read().split()[0])
            return time.time() - up
        except (OSError, ValueError, IndexError):
            return time.time()

    def update_traffic(self, rx: int, tx: int, month: str | None = None,
                       seed_current: bool | None = None) -> dict[str, Any]:
        """累计本月出网流量。首次初始化时，若开机时间离月初不超过 24 小时，
        用当前计数器近似当月已用量；否则从本次采样开始计。"""
        now_month = month or time.strftime("%Y-%m")
        rx = max(0, int(rx))
        tx = max(0, int(tx))
        if seed_current is None:
            boot = self._boot_epoch()
            month_start = time.mktime(time.strptime(now_month + "-01 00:00:00",
                                                    "%Y-%m-%d %H:%M:%S"))
            seed_current = boot >= month_start - BOOT_SEED_WINDOW_SEC
        with self._traffic_lock:
            state = dict(self._traffic or {})
            if not state or state.get("month") != now_month:
                state = {
                    "month": now_month,
                    "usedIn": rx if seed_current else 0,
                    "usedOut": tx if seed_current else 0,
                    "lastRx": rx,
                    "lastTx": tx,
                    "updatedAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
            else:
                last_rx = int(state.get("lastRx") or 0)
                last_tx = int(state.get("lastTx") or 0)
                # 计数器变小说明重启过：从 0 起算，当前计数器就是本次开机后的流量。
                d_rx = rx - last_rx if rx >= last_rx else rx
                d_tx = tx - last_tx if tx >= last_tx else tx
                state["usedIn"] = int(state.get("usedIn") or 0) + max(0, d_rx)
                state["usedOut"] = int(state.get("usedOut") or 0) + max(0, d_tx)
                state["lastRx"] = rx
                state["lastTx"] = tx
                state["updatedAt"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            self._traffic = state
            self._save_traffic_locked()
        used_out = int(state["usedOut"])
        remaining = max(0, self._monthly_quota_bytes - used_out)
        pct = round(used_out / self._monthly_quota_bytes * 100, 1) if self._monthly_quota_bytes else 0.0
        return {
            "month": now_month,
            "quotaBytes": self._monthly_quota_bytes,
            "usedOutBytes": used_out,
            "usedInBytes": int(state["usedIn"]),
            "remainingBytes": remaining,
            "usedPercent": pct,
            "updatedAt": state["updatedAt"],
        }

    # ---- 审计（落盘，跨重启保留）----
    @staticmethod
    def _normalize_audit_value(key: str, value: Any) -> Any:
        if key in ("requestBody", "eventData"):
            if isinstance(value, (dict, list)):
                return value
            return str(value or "")
        if key in AUDIT_INT_FIELDS:
            try:
                return int(value or 0)
            except (TypeError, ValueError):
                return 0
        if key in AUDIT_BOOL_FIELDS:
            if value is None or value == "":
                return ""
            if isinstance(value, bool):
                return value
            if isinstance(value, str):
                return value.strip().lower() in ("1", "true", "yes", "ok")
            return bool(value)
        if value is None:
            return ""
        if isinstance(value, (dict, list)):
            return json.dumps(value, ensure_ascii=False, sort_keys=True)
        return str(value)

    def _load_audit(self) -> list[dict[str, Any]]:
        path = self._audit_path
        if path is None:
            return []
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return []
        rows = raw.get("items") if isinstance(raw, dict) else raw
        if not isinstance(rows, list):
            return []
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            item = {
                "id": str(row.get("id") or ""),
                "seq": self._normalize_audit_value("seq", row.get("seq")),
                "ts": str(row.get("ts") or ""),
                "actor": str(row.get("actor") or ""),
                "action": str(row.get("action") or ""),
                "target": str(row.get("target") or ""),
                "detail": str(row.get("detail") or ""),
            }
            for key in AUDIT_EXTRA_FIELDS:
                item[key] = self._normalize_audit_value(key, row.get(key))
            if item["ts"] or item["action"] or item["actor"]:
                out.append(item)
        return out[-AUDIT_CAP:]

    @contextmanager
    def _audit_file_lock(self):
        """跨进程锁：security_watch 等独立进程也会追加同一审计文件。"""
        path = self._audit_path
        if path is None:
            yield
            return
        lock_path = path.with_name(path.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with open(lock_path, "a+", encoding="utf-8") as lock_handle:
            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)

    def _reload_audit_locked(self) -> None:
        """在文件锁内以磁盘为准重载，避免长驻进程用旧内存覆盖巡检进程追加。"""
        disk = self._load_audit()
        if disk:
            self._audit = disk[-AUDIT_CAP:]
        elif not self._audit:
            self._audit = []
        # 磁盘文件暂时缺失或损坏时保留本进程内存，避免一次读取失败清空审计。
        self._audit_seq = max((int(row.get("seq") or 0) for row in self._audit), default=0)

    def _save_audit_locked(self) -> None:
        path = self._audit_path
        if path is None:
            return
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(path.name + ".tmp")
            tmp.write_text(json.dumps({"version": 2, "items": self._audit},
                                      ensure_ascii=False, indent=2),
                           encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            os.replace(tmp, path)
        except OSError:
            # 审计落盘失败不能影响后台主流程；内存记录仍然可用。
            pass

    def record(self, actor: str, action: str, target: str = "", detail: str = "",
               context: dict[str, Any] | None = None) -> str:
        """写一条后台操作审计。

        审计文件只保存后台操作上下文；密码、令牌、Cookie、Authorization 等
        凭据由 admin_web 层在写入前替换为 [REDACTED]，避免审计文件本身成为泄露源。
        """
        ctx = context if isinstance(context, dict) else {}
        event_ts = str(ctx.get("ts") or "").strip()
        item: dict[str, Any] = {
            "id": secrets.token_hex(8),
            "seq": 0,
            "ts": event_ts or time.strftime("%Y-%m-%dT%H:%M:%S"),
            "actor": str(actor or "system"),
            "action": str(action or "update"),
            "target": str(target or ""),
            "detail": str(detail or ""),
        }
        for key in AUDIT_EXTRA_FIELDS:
            item[key] = self._normalize_audit_value(key, ctx.get(key))
        with self._audit_lock, self._audit_file_lock():
            self._reload_audit_locked()
            self._audit_seq += 1
            item["seq"] = self._audit_seq
            self._audit.append(item)
            if len(self._audit) > AUDIT_CAP:
                self._audit = self._audit[-AUDIT_CAP:]
            self._save_audit_locked()
        return str(item["id"])

    def update_record(self, record_id: str, **updates: Any) -> dict[str, Any]:
        """补全响应状态等请求结束后才知道的审计字段。"""
        rid = str(record_id or "")
        if not rid:
            return {}
        with self._audit_lock, self._audit_file_lock():
            self._reload_audit_locked()
            for item in reversed(self._audit):
                if str(item.get("id") or "") != rid:
                    continue
                for key, value in updates.items():
                    if key in AUDIT_EXTRA_FIELDS:
                        item[key] = self._normalize_audit_value(key, value)
                self._save_audit_locked()
                return dict(item)
        return {}

    def get_record(self, record_id: str) -> dict[str, Any]:
        rid = str(record_id or "")
        if not rid:
            return {}
        with self._audit_lock:
            for item in reversed(self._audit):
                if str(item.get("id") or "") == rid:
                    return dict(item)
        return {}

    def _record_audit(self, actor: str, action: str, target: str, detail: str) -> None:
        self.record(actor, action, target, detail)

    def audit_log(self, limit: int = AUDIT_DEFAULT_LIMIT) -> list[dict[str, Any]]:
        try:
            limit = max(1, min(int(limit), AUDIT_CAP))
        except (TypeError, ValueError):
            limit = AUDIT_DEFAULT_LIMIT
        with self._audit_lock, self._audit_file_lock():
            self._reload_audit_locked()
            rows = [dict(item) for item in reversed(self._audit[-limit:])]
        for row in rows:
            row["description"] = describe_audit_item(row)
        return rows

    # ---- 看板 ----
    def overview(self) -> dict[str, Any]:
        mem = _mem()
        disk = shutil.disk_usage("/")
        cores = os.cpu_count() or 1
        idle1, total1 = _cpu_totals()
        time.sleep(NET_SAMPLE_SEC)
        idle2, total2 = _cpu_totals()
        rx2, tx2 = _net_counters()
        cpu_d, idle_d = total2 - total1, idle2 - idle1
        cpu_pct = round(max(0.0, min(100.0, (1 - idle_d / cpu_d) * 100)), 1) if cpu_d > 0 else 0.0
        traffic = self.update_traffic(rx2, tx2)
        return {
            "hostname": os.uname().nodename if hasattr(os, "uname") else "",
            "time": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "uptimeSec": self._uptime(),
            "cpuCores": cores,
            "cpuPercent": cpu_pct,
            "loadAvg": _loadavg(),
            "memTotal": mem["total"], "memUsed": mem["used"],
            "memAvailable": mem["available"],
            "memPercent": round(mem["used"] / mem["total"] * 100, 1) if mem["total"] else 0.0,
            "diskTotal": disk.total, "diskUsed": disk.used,
            "diskFree": disk.free,
            "diskPercent": round(disk.used / disk.total * 100, 1) if disk.total else 0.0,
            "traffic": traffic,
            "release": release_info(),
        }

    @staticmethod
    def _uptime() -> int:
        try:
            with open("/proc/uptime", "r", encoding="utf-8") as f:
                return int(float(f.read().split()[0]))
        except OSError:
            return 0

    # ---- 服务状态 ----
    def _systemctl_show(self, unit: str) -> dict[str, str]:
        fields = ["ActiveState", "SubState", "MainPID", "LoadState",
                  "UnitFileState", "MemoryCurrent"]
        try:
            out = subprocess.run(
                ["systemctl", "show", unit,
                 "--property=" + ",".join(fields)],
                capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT)
            if out.returncode != 0:
                return {"ActiveState": "unknown"}
            res: dict[str, str] = {}
            for line in out.stdout.splitlines():
                if "=" in line:
                    k, v = line.split("=", 1)
                    res[k] = v.strip()
            return res
        except Exception:
            return {"ActiveState": "unknown"}

    def services(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for unit, meta in SERVICES.items():
            info = self._systemctl_show(unit)
            pid = int(info.get("MainPID") or "0")
            rss = self._pid_rss(pid)
            out.append({
                "unit": unit,
                "display": meta["display"],
                "desc": meta["desc"],
                "canControl": meta["can_control"],
                "active": info.get("ActiveState", "unknown"),
                "subState": info.get("SubState", ""),
                "loadState": info.get("LoadState", ""),
                "unitFileState": info.get("UnitFileState", ""),
                "pid": pid,
                "memoryKb": rss,
            })
        return out

    @staticmethod
    def _pid_rss(pid: int) -> int:
        if pid <= 0:
            return 0
        try:
            for line in _read_lines(f"/proc/{pid}/status"):
                if line.startswith("VmRSS:"):
                    return int(line.split()[1])
        except OSError:
            pass
        return 0

    # ---- 控制（仅白名单 can_control）----
    CONTROL_ACTIONS = ("start", "restart", "stop")

    def control(self, unit: str, action: str, actor: str) -> dict[str, Any]:
        meta = SERVICES.get(unit)
        if not meta:
            return {"ok": False, "error": "unit_not_allowed"}
        if not meta["can_control"]:
            return {"ok": False, "error": "unit_readonly",
                    "hint": "该服务为锁定只读项，不允许后台操作"}
        if action not in self.CONTROL_ACTIONS:
            return {"ok": False, "error": "invalid_action"}
        try:
            cmd = ["systemctl", action, unit]
            if hasattr(os, "geteuid") and os.geteuid() != 0:
                # meter-watch 以 ubuntu 运行；生产已配置 NOPASSWD 的 systemctl 权限。
                cmd = ["sudo", "-n"] + cmd
            out = subprocess.run(
                cmd,
                capture_output=True, text=True, timeout=SYSTEMCTL_TIMEOUT)
            ok = out.returncode == 0
            output = (out.stderr or out.stdout or "").strip()[:200]
            self.record(
                actor, action, unit, output,
                context={
                    "responseStatus": 200 if ok else 500,
                    "responseOk": ok,
                    "responseError": "" if ok else output,
                    "source": "后台服务进程",
                },
            )
            if not ok:
                return {"ok": False, "error": "control_failed",
                        "detail": output}
            time.sleep(0.6)
            return {"ok": True, "action": action, "unit": unit,
                    "state": self._systemctl_show(unit)}
        except Exception as e:  # 超时/权限/缺失均不抛到 HTTP 层
            error = str(e)[:200]
            self.record(
                actor, action, unit, f"exception: {e}",
                context={
                    "responseStatus": 500,
                    "responseOk": False,
                    "responseError": error,
                    "source": "后台服务进程",
                },
            )
            return {"ok": False, "error": "control_exception", "detail": error}
