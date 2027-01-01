#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 管理后台 —— 推送中心 / 房源板块接入用户（admin_push）
================================================================
以 notify-hub 的用户/设备为唯一数据源，不另建表：
- 业务板块清单：system / meter / house / todo，并自动补上 prefs、设备、事件里出现的新板块；
- 用户级总开关与板块开关；
- 设备级总开关与「每台设备单独订阅哪些板块」；
- 房源板块接入用户：复用 meter tenants.json 的 house_access，后台可逐用户开关；
- 生效规则：业务板块准入（house_access）优先于推送中心开关。
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

MODULES: list[dict[str, str]] = [
    {"key": "system", "name": "系统通道", "desc": "接入码、通道测试等系统级通知"},
    {"key": "meter", "name": "电表值守", "desc": "低电量、拉闸、电表轮询异常"},
    {"key": "house", "name": "房源板块", "desc": "新增、修改、删除房源同步"},
    {"key": "todo", "name": "待办提醒", "desc": "待办事项到点提醒"},
    {"key": "business", "name": "经营提醒", "desc": "收租、租期到期、包租付租等经营事件"},
]

# b42：用户身份三档。当前只用于定向推送分组，不做任何功能权限限制。
ROLES: list[dict[str, str]] = [
    {"key": "admin", "name": "管理员"},
    {"key": "normal", "name": "普通用户"},
    {"key": "single", "name": "单一用户"},
]
ROLE_KEYS = {r["key"] for r in ROLES}
PUSH_MODULE_KEYS = ("system", "meter", "house", "todo", "business")
WX_PROVIDER_KEYS = ("serverChan", "pushPlus", "wxPusher", "miao")
WX_PROVIDER_NAMES = {
    "serverChan": "Server酱", "pushPlus": "PushPlus",
    "wxPusher": "WxPusher", "miao": "喵提醒",
}


def _mask(t: str, head: int = 6, tail: int = 4) -> str:
    t = str(t or "")
    if len(t) <= head + tail + 1:
        return "****" if t else ""
    return f"{t[:head]}…{t[-tail:]}"


_AUTO_METER_NAME_RE = re.compile(r"^meter_[0-9a-f]{8}$", re.IGNORECASE)
_GENERIC_METER_NAMES = {"电表房东", "电表用户"}


def _clean_name(value: Any) -> str:
    return " ".join(str(value or "").split())[:40]


def _is_auto_meter_name(value: str) -> bool:
    return bool(_AUTO_METER_NAME_RE.fullmatch(value or ""))


def display_user_name(user: dict[str, Any] | None = None,
                      tenant: dict[str, Any] | None = None) -> str:
    """统一后台展示名。

    邀请建档时 hub 的登录名会先生成 ``meter_xxxx``，它只是唯一索引，不是房东名称。
    已验证的企微昵称、开通备注和电表租户名优先；都没有时才回退到通用称呼。
    """
    user = user if isinstance(user, dict) else {}
    tenant = tenant if isinstance(tenant, dict) else {}
    wecom = user.get("wecom") if isinstance(user.get("wecom"), dict) else {}

    preferred = [
        wecom.get("nickname"),
        user.get("nickname"),
        user.get("customerName"),
        tenant.get("username"),
        tenant.get("name"),
    ]
    for raw in preferred:
        name = _clean_name(raw)
        if name and not _is_auto_meter_name(name) and name not in _GENERIC_METER_NAMES:
            return name

    account_name = _clean_name(user.get("username"))
    if account_name and not _is_auto_meter_name(account_name):
        return account_name

    for raw in (user.get("customerName"), tenant.get("username"), tenant.get("name")):
        name = _clean_name(raw)
        if name and not _is_auto_meter_name(name):
            return name
    return ""


def _delivery_ref(token: str, event_id: str) -> str:
    """投递记录操作引用：不把完整用户令牌直接放进前端，只放可回解的短引用。"""
    raw = f"{token}\0{event_id}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _parse_delivery_ref(ref: str) -> tuple[str, str]:
    try:
        padded = str(ref or "") + "=" * (-len(str(ref or "")) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        token, event_id = raw.split("\0", 1)
        return token, event_id
    except Exception:
        return "", ""


def _delivery_reason(status: str, ev: dict[str, Any], result: str) -> str:
    """投递失败原因：状态码翻成人话，并优先保留通道返回的真实错误。"""
    error = next((str(r.get("error") or "") for r in (ev.get("results") or [])
                  if isinstance(r, dict) and not r.get("ok")), "")
    if error:
        return error[:300]
    route = ev.get("route") if isinstance(ev.get("route"), dict) else {}
    reasons = {
        "user_disabled": "用户推送总开关已关闭",
        "not_in_recipients": "不在当前板块接收人",
        "module_subscription_disabled": "板块订阅已关闭",
        "event_subscription_disabled": "该事件订阅已关闭",
        "channel_disabled": "通道已关闭",
        "route_unavailable": "订阅路由没有可用通道",
        "no_device": "没有可用接收设备",
        "failed": "所有通道均未送达",
    }
    if result == "failed":
        return (reasons.get(status) or str(route.get("backupError") or "")
                or "所有通道均未送达")[:300]
    if result == "fallback":
        return str(route.get("backupError") or "主通道不可用，已自动切备选")[:300]
    if result == "pending":
        final = str(ev.get("robotFinal") or "")
        if final == "undelivered":
            return "机器人插件未领取或未回执"
        return "等待机器人插件领取/回执"
    if result == "skipped":
        return (reasons.get(status) or "已跳过")[:300]
    return ""


def _resend_rank(rs: dict[str, Any]) -> int:
    """补发状态在分组聚合时的最差优先级：失败 > 排队中 > 跳过 > 成功。"""
    return {"failed": 4, "pending": 3, "skipped": 2, "ok": 1}.get(
        str(rs.get("state") or ""), 0)


def _resend_summary(row: dict[str, Any],
                    by_id: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """把原事件上的补发记录与“补发产生的新事件”当前状态关联，派生原行闭环状态。

    state：ok=补发已送达（含备选）；failed=补发仍失败；pending=已受理/排队等手机回执；
    skipped=补发被订阅或开关跳过；无补发记录时返回 None。
    """
    rs = row.get("resends") if isinstance(row.get("resends"), list) else []
    if not rs:
        return None
    last = next((x for x in reversed(rs) if isinstance(x, dict)), {})
    new_id = str(last.get("newEventId") or "")
    new_row = by_id.get(new_id) if new_id else None
    reason = ""
    if new_row is not None:
        nr = str(new_row.get("result") or "")
        if nr in ("sent", "fallback"):
            state = "ok"
        elif nr == "failed":
            state = "failed"
            reason = str(new_row.get("reason") or new_row.get("error") or "")
        elif nr == "skipped":
            state = "skipped"
            reason = str(new_row.get("reason") or "")
        else:  # pending / 未知：机器人通道可能仍在等插件回执
            state = "pending"
            reason = str(new_row.get("reason") or "")
    elif last.get("robotOk"):
        # 新事件已被删除，或测试假 Hub 未真正建事件：机器人入队只代表受理。
        state = "pending"
    elif last.get("ok"):
        state = "ok"
    else:
        state = "failed"
        reason = str(last.get("reason") or last.get("message") or "")
    return {
        "count": len(rs),
        "lastAt": str(last.get("at") or ""),
        "state": state,
        "sent": int(last.get("sent") or 0),
        "total": int(last.get("total") or 0),
        "robot": bool(last.get("robotOk")),
        "reason": reason or str(last.get("reason") or ""),
        "newEventId": new_id,
    }


def _enabled(v: Any, default: bool = True) -> bool:
    return default if v is None else bool(v)


def _role(user: Any) -> str:
    value = str((user or {}).get("role") or "normal") if isinstance(user, dict) else "normal"
    return value if value in ROLE_KEYS else "normal"


class PushConsole:
    def __init__(self, hub: Any, meter: Any) -> None:
        self.hub = hub
        self.meter = meter

    def admin_tokens(self) -> list[str]:
        """后台测试推送的唯一接收人：推送中心 role=admin；老数据没有 hub 角色时
        再从 tenants.json 的 role=admin 补一次。绝不回退到普通用户。"""
        if self.hub is None:
            return []
        tokens = [str(t) for t in self.hub.admin_tokens()]
        if tokens:
            return tokens
        users = self.hub.store.doc().get("users", {}) if self.hub is not None else {}
        tenants = self._tenants()
        fallback: list[str] = []
        for token, tenant in tenants.items():
            if not isinstance(tenant, dict) or _role(tenant) != "admin":
                continue
            linked = str(tenant.get("notify_user_token") or "")
            candidate = linked if isinstance(users.get(linked), dict) else str(token)
            if isinstance(users.get(candidate), dict) and candidate not in fallback:
                fallback.append(candidate)
        return fallback

    def admin_recipients(self) -> list[dict[str, str]]:
        users = self.hub.store.doc().get("users", {}) if self.hub is not None else {}
        return [{"token": t, "username": str((users.get(t) or {}).get("username") or "")}
                for t in self.admin_tokens()]

    # ---- 板块清单 ----
    def _catalog(self, users: list[dict[str, Any]]) -> list[dict[str, str]]:
        known = {m["key"]: dict(m) for m in MODULES}
        def add(key: str) -> None:
            key = str(key or "").strip()[:32]
            if key and key not in known:
                known[key] = {"key": key, "name": key, "desc": "动态接入的业务板块"}
        for u in users:
            prefs = u.get("prefs") if isinstance(u.get("prefs"), dict) else {}
            mods = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
            for k in mods:
                add(k)
            for d in u.get("devices", []):
                if not isinstance(d, dict):
                    continue
                mods = d.get("modules") if isinstance(d.get("modules"), dict) else {}
                for k in mods:
                    add(k)
            for ev in u.get("events", []):
                if isinstance(ev, dict):
                    add(ev.get("module", ""))
        return list(known.values())

    def _tenant_map(self) -> dict[str, dict[str, Any]]:
        if self.meter is None:
            return {}
        try:
            tenants = self.meter.store.load_tenants()
        except Exception:
            return {}
        out: dict[str, dict[str, Any]] = {}
        for token, tenant in (tenants or {}).items():
            if not isinstance(tenant, dict):
                continue
            nt = str(tenant.get("notify_user_token") or "")
            if not nt:
                continue
            access = tenant.get("house_access", True) is not False
            if nt in out:
                # 同一推送用户可能有多台设备/租户：任一租户关闭即按关闭，和服务端准入校验保持一致。
                out[nt]["house_access"] = bool(out[nt].get("house_access")) and access
                out[nt]["tenantTokens"].append(token)
            else:
                out[nt] = {"tenantToken": token, "house_access": access,
                           "tenantTokens": [token], **tenant}
        return out

    def _tenants(self) -> dict[str, dict[str, Any]]:
        """原始租户表；用户管理要把没有绑定推送的纯 App 用户也列出来。"""
        if self.meter is None:
            return {}
        try:
            rows = self.meter.store.load_tenants()
        except Exception:
            return {}
        return rows if isinstance(rows, dict) else {}

    def _modules_for_user(self, user: dict[str, Any]) -> dict[str, bool]:
        prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
        mods = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
        return {m["key"]: mods.get(m["key"], True) is not False for m in MODULES}

    def overview(self) -> dict[str, Any]:
        hub = self.hub
        users = hub.store.doc().get("users", {}) if hub is not None else {}
        tenant_by_hub = self._tenant_map()
        tenants = self._tenants()
        catalog = self._catalog([u for u in users.values() if isinstance(u, dict)])
        module_counts = {m["key"]: 0 for m in catalog}
        items: list[dict[str, Any]] = []
        total_devices = 0
        hub_tokens: set[str] = set()
        for token, user in users.items():
            if not isinstance(user, dict) or user.get("deletedAt"):
                continue
            prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
            push_enabled = prefs.get("pushEnabled", True) is not False
            bark_enabled = prefs.get("enabled", True) is not False
            user_enabled = push_enabled
            user_modules = self._modules_for_user(user)
            tenant = tenant_by_hub.get(str(token), {})
            if not tenant and isinstance(tenants.get(str(token)), dict):
                # 有些老租户没有写 notify_user_token，但令牌本身就是用户令牌。
                tenant = tenants.get(str(token), {})
            house_access = tenant.get("house_access", True) is not False if tenant else False
            devices: list[dict[str, Any]] = []
            for d in user.get("devices", []):
                if not isinstance(d, dict):
                    continue
                device_enabled = d.get("enabled", True) is not False
                raw_modules = d.get("modules") if isinstance(d.get("modules"), dict) else {}
                effective = {}
                for m in catalog:
                    key = m["key"]
                    allowed = (user_enabled and device_enabled
                               and user_modules.get(key, True)
                               and (raw_modules.get(key, True) is not False)
                               and (house_access if key == "house" else True))
                    effective[key] = bool(allowed)
                    if allowed:
                        module_counts[key] = module_counts.get(key, 0) + 1
                devices.append({
                    "deviceId": str(d.get("device_id") or ""),
                    "name": str(d.get("name") or ""),
                    "platform": str(d.get("platform") or ""),
                    "enabled": device_enabled,
                    "modules": {m["key"]: raw_modules.get(m["key"], True) is not False for m in catalog},
                    "effectiveModules": effective,
                    "keyMasked": d.get("keyMasked") or "",
                    "lastOkAt": float(d.get("last_ok_at") or 0),
                    "lastError": str(d.get("last_error") or ""),
                })
            total_devices += len(devices)
            hub_tokens.add(str(token))
            # b62：三通道各自的接入摘要，后台按通道分区展示；不返回任何密钥。
            wx_raw = user.get("wechat") if isinstance(user.get("wechat"), dict) else {}
            wx_providers_raw = (wx_raw.get("providers")
                                if isinstance(wx_raw.get("providers"), dict) else {})
            wx_providers = [{
                "key": k, "name": WX_PROVIDER_NAMES.get(k, k),
                "enabled": bool((wx_providers_raw.get(k) or {}).get("enabled")),
                "configured": bool(
                    hub is not None
                    and hub._wechat_provider_configured(k, wx_providers_raw.get(k) or {})),
            } for k in WX_PROVIDER_KEYS]
            wx_configured = any(x["enabled"] and x["configured"] for x in wx_providers)
            bark_last_ok = max([float(d.get("last_ok_at") or 0) for d in user.get("devices", [])
                                if isinstance(d, dict)] or [0])
            bark_error = next((str(d.get("last_error") or "") for d in user.get("devices", [])
                               if isinstance(d, dict) and d.get("last_error")), "")
            latest: dict[str, dict[str, Any]] = {}
            for ev in (user.get("events") or []):
                if not isinstance(ev, dict):
                    continue
                mod = str(ev.get("module") or "")
                if not mod:
                    continue
                prev = latest.get(mod)
                if prev and float(prev.get("ts") or 0) >= float(ev.get("ts") or 0):
                    continue
                results = ev.get("results") if isinstance(ev.get("results"), list) else []
                at = str(ev.get("at") or "")
                sent = int(ev.get("sent") or 0)
                latest[mod] = {
                    "status": str(ev.get("status") or ""),
                    "title": str(ev.get("title") or ""),
                    "at": at,
                    "sent": sent,
                    "total": int(ev.get("total") or 0),
                    "route": ev.get("route") if isinstance(ev.get("route"), dict) else {},
                    "results": [{k: r.get(k) for k in ("channel", "ok", "error")}
                                for r in results if isinstance(r, dict)][:8],
                }
            wecom_cfg = (hub._wecom_user_cfg(user)
                         if hub is not None and hasattr(hub, "_wecom_user_cfg") else {})
            try:
                ch_status = hub.channels_status(str(token)) if hub is not None else {"ok": False}
            except Exception:
                ch_status = {"ok": False}
            items.append({
                "userToken": str(token),
                "tokenMasked": _mask(str(token)),
                "username": display_user_name(user, tenant),
                "accountName": str(user.get("username") or ""),
                "role": _role(user),
                "enabled": push_enabled,
                "pushEnabled": push_enabled,
                "barkEnabled": bark_enabled,
                "modules": user_modules,
                "houseAccess": bool(house_access),
                "hasTenant": bool(tenant),
                "notifyBound": True,
                # 老租户可能没写 notify_user_token，但令牌本身与推送用户相同；
                # 这时也要能用租户令牌和用户表对齐，避免再生成一条“未绑定”行。
                "tenantTokenMasked": _mask(str(tenant.get("tenantToken") or token)) if tenant else "",
                "wecom": wecom_cfg,
                "wechat": {
                    "enabled": bool(wx_raw.get("enabled")),
                    "configured": wx_configured,
                    "providers": wx_providers,
                    "lastOkAt": str(wx_raw.get("lastOkAt") or ""),
                    "lastError": str(wx_raw.get("lastError") or "")[:300],
                },
                "bark": {
                    "enabled": bark_enabled,
                    "configured": bool(devices),
                    "deviceCount": len(devices),
                    "lastOkAt": bark_last_ok,
                    "lastError": bark_error,
                },
                "channelStatus": ch_status,
                "lastDelivery": latest,
                "devices": devices,
                "devicesCount": len(devices),
                "updatedAt": str(user.get("updated_at") or ""),
            })
        # 没有绑定推送的纯 App 用户（tenants.json 里有令牌、notify.json 没档案）
        # 也必须出现在用户管理里，否则后台看不到人、更没法删。
        for token, row in tenants.items():
            token = str(token)
            tenant = row if isinstance(row, dict) else {}
            linked = str(tenant.get("notify_user_token") or "")
            if token in hub_tokens or (linked and linked in hub_tokens):
                continue
            items.append({
                "userToken": token,
                "tokenMasked": _mask(token),
                "username": display_user_name(None, tenant),
                "accountName": str(tenant.get("username") or tenant.get("name") or ""),
                "role": _role(tenant),
                "enabled": True,
                "pushEnabled": True,
                "barkEnabled": False,
                "modules": {m["key"]: True for m in catalog},
                "houseAccess": tenant.get("house_access", True) is not False,
                "hasTenant": True,
                # 只有 tenants.json、没有 notify.json 档案的纯 App 用户：
                # 不是 Bark/微信/企微的推送用户，不能显示成“推送权限开”，
                # 也不能在 Bark 通道里给一个“移除用户”按钮（没有东西可移除）。
                "notifyBound": False,
                "tenantTokenMasked": _mask(token),
                "wechat": {"enabled": False, "configured": False, "providers": [],
                           "lastOkAt": "", "lastError": ""},
                "bark": {"enabled": False, "configured": False, "deviceCount": 0,
                         "lastOkAt": 0, "lastError": ""},
                "channelStatus": {"ok": False},
                "devices": [],
                # 纯 App 租户没有推送接收设备；设备数只在“全部用户”行里由房源用户信息补显。
                "devicesCount": 0,
                "updatedAt": str(tenant.get("updated_at") or ""),
            })
        items.sort(key=lambda x: (not x["enabled"], x["username"]))
        robot_info: dict[str, Any] = {}
        try:
            robot_info = self.hub.robot_info() if self.hub is not None else {}
        except Exception:
            robot_info = {}
        channels: dict[str, dict[str, int]] = {}
        for key in ("bark", "wechat", "wecom"):
            rows = []
            for it in items:
                st = (it.get("channelStatus") or {}).get("channels") or []
                row = next((x for x in st if x.get("key") == key), None)
                if isinstance(row, dict):
                    rows.append(row)
            channels[key] = {
                "users": sum(1 for r in rows if r.get("configured")),
                "healthy": sum(1 for r in rows if r.get("state") == "green"),
                "unhealthy": sum(1 for r in rows if r.get("state") == "red"),
                "unconfigured": sum(1 for r in rows if r.get("state") == "gray"),
            }
        rq = (robot_info.get("queue") or {}) if isinstance(robot_info, dict) else {}
        robot_on = bool(robot_info.get("enabled")) if robot_info else False
        robot_online = bool(robot_info.get("online")) if robot_info else False
        robot_token = bool(rq.get("tokenConfigured"))
        robot_pending = int(rq.get("pending") or 0)
        robot_users = int((robot_info or {}).get("configuredUsers") or 0)
        channels["robot"] = {
            "users": robot_users if robot_on else 0,
            "healthy": robot_users if (robot_on and robot_online) else 0,
            "unhealthy": robot_users if (robot_on and not robot_online) else 0,
            "unconfigured": 0 if (robot_on and robot_users) else 1,
            "enabled": robot_on,
            "online": robot_online,
            "tokenConfigured": robot_token,
            "pending": robot_pending,
            "total": int(rq.get("total") or 0),
            "delivered": int(rq.get("delivered") or 0),
            "lastPullAt": str(rq.get("lastPullAt") or ""),
            "pullAgeSec": int(rq.get("pullAgeSec") or -1),
            "offlineAfterSec": int(rq.get("offlineAfterSec") or 60),
        }
        # 四通道通道级板块订阅：后台每个通道页各自勾选，服务端按通道过滤。
        try:
            admin_cfg = self.hub._admin_push() if self.hub is not None else {}
        except Exception:
            admin_cfg = {}
        channel_modules_raw = (admin_cfg.get("channelModules")
                               if isinstance(admin_cfg.get("channelModules"), dict) else {})
        channel_modules: dict[str, dict[str, bool]] = {}
        for ch in ("bark", "wechat", "wecom", "robot"):
            src = channel_modules_raw.get(ch) if isinstance(channel_modules_raw.get(ch), dict) else {}
            channel_modules[ch] = {
                m: (src.get(m, True) is not False) for m in PUSH_MODULE_KEYS
            }
        try:
            delivery = self.deliveries(limit=1)
        except Exception:
            delivery = {"bad": 0, "total": 0}
        return {
            "ok": True,
            "delivery": {"bad": int(delivery.get("bad") or 0),
                          "total": int(delivery.get("total") or 0)},
            "modules": catalog,
            "roles": ROLES,
            "channelModules": channel_modules,
            "summary": {
                "users": len(items),
                "devices": total_devices,
                "enabledUsers": sum(1 for x in items if x["enabled"]),
                "houseUsers": sum(1 for x in items if x["houseAccess"]),
                "wecomUsers": sum(1 for x in items
                                  if isinstance(x.get("wecom"), dict)
                                  and x["wecom"].get("enabled")
                                  and x["wecom"].get("userId")),
                "wechatUsers": sum(1 for x in items
                                   if isinstance(x.get("wechat"), dict)
                                   and x["wechat"].get("configured")),
                "barkUsers": sum(1 for x in items
                                 if isinstance(x.get("bark"), dict)
                                 and x["bark"].get("configured")),
                "moduleDevices": module_counts,
                "robotEnabled": robot_on,
                "robotOnline": robot_online,
                "robotPending": robot_pending,
                "robotTotal": int(rq.get("total") or 0),
                "robotLastPullAt": str(rq.get("lastPullAt") or ""),
            },
            "channels": channels,
            "users": items,
            "serverTime": time.strftime("%Y-%m-%d %H:%M:%S"),
        }

    # ---- 推送中心控制 ----
    def set_user(self, token: str, push_enabled: Any = None,
                 modules: dict | None = None, enabled: Any = None) -> dict[str, Any]:
        # enabled 仅为兼容旧调用；后台现在管理的是用户级推送权限 pushEnabled。
        if push_enabled is None and enabled is not None:
            push_enabled = enabled
        kwargs: dict[str, Any] = {}
        if push_enabled is not None:
            kwargs["push_enabled"] = bool(push_enabled)
        if isinstance(modules, dict):
            kwargs["modules"] = modules
        view, err = self.hub.set_prefs(str(token or ""), **kwargs)
        if err:
            return {"ok": False, "error": err}
        return {"ok": True, "user": view}

    def set_device(self, token: str, device_id: str, enabled: Any = None,
                   modules: dict | None = None, name: Any = None) -> dict[str, Any]:
        kwargs: dict[str, Any] = {}
        if enabled is not None:
            kwargs["enabled"] = bool(enabled)
        if isinstance(modules, dict):
            kwargs["modules"] = modules
        if name is not None:
            kwargs["name"] = name
        view, err = self.hub.set_device_prefs(str(token or ""), str(device_id or ""), **kwargs)
        if err:
            return {"ok": False, "error": err}
        return {"ok": True, "user": view}

    def remove_device(self, token: str, device_id: str) -> dict[str, Any]:
        view = self.hub.remove_device(str(token or ""), device_id=str(device_id or ""))
        if view is None:
            return {"ok": False, "error": "unauthorized"}
        return {"ok": True, "user": view}

    # ---- b45：经营 / 待办 板块的提醒清单 ----
    def reminder_board(self, module: str) -> dict[str, Any]:
        """按模块汇总各账号上报的到点提醒，供后台「经营」「待办事项」板块查看。"""
        module = str(module or "todo")[:32]
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        doc = self.hub.store.doc()
        now = time.time()
        items: list[dict[str, Any]] = []
        for token, user in (doc.get("users") or {}).items():
            if not isinstance(user, dict):
                continue
            all_rem = user.get("reminders")
            if not isinstance(all_rem, dict):
                continue
            seen_ids: set[str] = set()
            for src, lst in all_rem.items():
                if not isinstance(lst, list):
                    continue
                for r in lst:
                    if not isinstance(r, dict):
                        continue
                    if str(r.get("module") or "todo") != module:
                        continue
                    rid = str(r.get("id") or "")
                    if rid and rid in seen_ids:
                        continue
                    if rid:
                        seen_ids.add(rid)
                    try:
                        due = float(r.get("due_at") or 0)
                    except (TypeError, ValueError):
                        due = 0
                    sent_at = float(r.get("sent_at") or 0)
                    status = "sent" if sent_at else ("pending" if due > now else "due")
                    if r.get("status") == "failed_too_many_attempts":
                        status = "failed"
                    items.append({
                        "id": rid,
                        "userToken": str(token),
                        "username": str(user.get("username") or ""),
                        "title": str(r.get("title") or ""),
                        "body": str(r.get("body") or ""),
                        "dueAt": due,
                        "dueText": time.strftime("%Y-%m-%d %H:%M", time.localtime(due)) if due else "",
                        "sentAt": sent_at,
                        "status": status,
                        "source": str(src)[:80],
                    })
        items.sort(key=lambda x: (x["sentAt"] > 0, x["dueAt"] or 9e18))
        upcoming = [x for x in items if not x["sentAt"] and x["dueAt"] > now]
        return {
            "ok": True,
            "module": module,
            "summary": {
                "total": len(items),
                "upcoming": len(upcoming),
                "sent": sum(1 for x in items if x["sentAt"]),
                "due": sum(1 for x in items if x["status"] == "due"),
            },
            "items": items[:200],
        }

    # ---- 房源板块接入用户 ----
    def house_users(self) -> dict[str, Any]:
        if self.meter is None:
            return {"ok": False, "error": "meter_store_unavailable"}
        tenants = self.meter.store.load_tenants()
        items: list[dict[str, Any]] = []
        owners: dict[str, dict[str, Any]] = {}
        allowed = denied = bound = 0
        for token, tenant in (tenants or {}).items():
            if not isinstance(tenant, dict):
                continue
            access = tenant.get("house_access", True) is not False
            if access:
                allowed += 1
            else:
                denied += 1
            notify_token = str(tenant.get("notify_user_token") or "")
            hub_user = self.hub.store.get_user(notify_token) if notify_token else None
            if isinstance(hub_user, dict):
                bound += 1
            identity = notify_token or str(token)
            owner_key = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:16]
            owner_name = display_user_name(hub_user, tenant)
            item = {
                "tenantToken": _mask(str(token)),
                "device": str(tenant.get("device") or ""),
                "username": owner_name,
                "accountName": str((hub_user or {}).get("username") or ""),
                "ownerKey": owner_key,
                "notifyTokenMasked": _mask(notify_token),
                "notifyBound": isinstance(hub_user, dict),
                "houseAccess": bool(access),
                "devicesCount": len((hub_user or {}).get("devices") or []),
                "updatedAt": str(tenant.get("updated_at") or ""),
            }
            items.append(item)
            owner = owners.setdefault(owner_key, {
                "ownerKey": owner_key,
                "ownerName": owner_name,
                "houseAccess": bool(access),
                "devices": [],
                "tenantCount": 0,
            })
            owner["tenantCount"] += 1
            if access:
                owner["houseAccess"] = True
            if item["device"] and item["device"] not in owner["devices"]:
                owner["devices"].append(item["device"])
            if (not owner.get("ownerName") or owner["ownerName"] == "未命名用户") and owner_name:
                owner["ownerName"] = owner_name
        items.sort(key=lambda x: (not x["houseAccess"], x["device"]))
        owner_list = sorted(
            owners.values(),
            key=lambda x: (not x["houseAccess"], x["ownerName"] or x["ownerKey"]))
        return {
            "ok": True,
            "summary": {"total": len(items), "allowed": allowed,
                        "denied": denied, "notifyBound": bound},
            "users": items,
            "owners": owner_list,
        }

    def set_house_access(self, token: str, enabled: bool) -> dict[str, Any]:
        if self.meter is None:
            return {"ok": False, "error": "meter_store_unavailable"}
        full = self.meter.resolve_token(str(token or ""))
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        tenants = self.meter.store.load_tenants()
        tenant = tenants.get(full) if isinstance(tenants, dict) else None
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_not_found"}
        notify_token = str(tenant.get("notify_user_token") or "")
        # 按“用户”开关：同一 notify_user_token 下的多台设备/租户一起切换，避免只关一台造成半开半关。
        targets = [t for t, row in tenants.items()
                   if isinstance(row, dict)
                   and notify_token
                   and str(row.get("notify_user_token") or "") == notify_token]
        if not targets:
            targets = [full]
        changed = 0
        for t in targets:
            res = self.meter.store.upsert_config(t, {"house_access": bool(enabled)})
            if res is not None:
                changed += 1
        return {"ok": changed > 0, "tenant": _mask(full),
                "houseAccess": bool(enabled), "changed": changed,
                "error": None if changed else "update_failed"}

    # ---- b42：用户身份（仅用于定向推送分组，不做权限限制）----
    def set_user_role(self, token: str, role: str) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        role = str(role or "").strip()
        if role not in ROLE_KEYS:
            return {"ok": False, "error": "bad_role"}
        token = str(token or "")
        if not token:
            return {"ok": False, "error": "missing_token"}
        found = False
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        with self.hub.store.lock:
            doc = self.hub.store.doc()
            user = doc.get("users", {}).get(token)
            if isinstance(user, dict):
                user["role"] = role
                user["updated_at"] = now
                self.hub.store.save(doc)
                found = True
        # 纯 App 用户没有 notify 档案，身份写进 tenants.json 对应租户。
        tenants = self._tenants()
        changed = 0
        for t, row in tenants.items():
            if not isinstance(row, dict):
                continue
            if str(t) == token or str(row.get("notify_user_token") or "") == token:
                row["role"] = role
                row["updated_at"] = now
                changed += 1
        if changed and self.meter is not None:
            self.meter.store.save_tenants(tenants)
        if not found and not changed:
            return {"ok": False, "error": "unknown_user"}
        return {"ok": True, "userToken": _mask(token), "role": role}

    # ---- b54：用户管理（删除用户并断开全部服务器通道）----
    def _stop_invites_for_tokens(self, tokens: list[str], notify_token: str) -> int:
        """删除后台用户时停用其邀请码/值守授权；只改状态，不删投递审计。"""
        if self.meter is None:
            return 0
        path = Path(getattr(self.meter.store, "home", "")) / "meter_invites.json"
        if not path.exists():
            return 0
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            invites = doc.get("invites") if isinstance(doc, dict) else None
            if not isinstance(invites, dict):
                return 0
            token_set = {str(x) for x in tokens if x}
            changed = 0
            for rec in invites.values():
                if not isinstance(rec, dict):
                    continue
                linked = str(rec.get("tenantToken") or "") in token_set
                linked = linked or str(rec.get("notifyToken") or "") == notify_token
                linked = linked or str(rec.get("pendingNotifyToken") or "") == notify_token
                if linked and not rec.get("adminStopped"):
                    rec["adminStopped"] = True
                    rec["stoppedReason"] = "admin_user_deleted"
                    rec["stoppedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
                    changed += 1
            if changed:
                tmp = path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(path)
            return changed
        except Exception:
            return 0

    def delete_user(self, token: str) -> dict[str, Any]:
        """删除账号接入数据，但保留推送/投递历史。

        清理范围：登录令牌、用户名索引、Bark/微信/企微/机器人通道、电表租户和邀请值守授权。
        房源业务数据与媒体属于共享业务资产，不在账号删除级联中物理删除。
        """
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        token = str(token or "").strip()
        if not token:
            return {"ok": False, "error": "missing_token"}
        user = self.hub.store.get_user(token)
        tenants = self._tenants()
        removed_tokens = [str(t) for t, row in tenants.items()
                          if isinstance(row, dict)
                          and (str(t) == token
                               or str(row.get("notify_user_token") or "") == token)]
        if not isinstance(user, dict) and not removed_tokens:
            return {"ok": False, "error": "unknown_user"}
        username = display_user_name(user, next((tenants.get(t) for t in removed_tokens
                                                 if isinstance(tenants.get(t), dict)), None))
        if not username:
            username = str((user or {}).get("username") or "已删除用户")

        for clearer in ("clear_wecom_user", "clear_wechat", "remove_robot_user"):
            fn = getattr(self.hub, clearer, None)
            if callable(fn):
                try:
                    fn(token)
                except Exception:
                    pass

        revoked = self.hub.revoke_tokens(list(dict.fromkeys(removed_tokens + [token])),
                                          username=username)
        with self.hub.store.lock:
            doc = self.hub.store.doc()
            row = doc.get("users", {}).get(token)
            if isinstance(row, dict):
                # 保留 events 作为投递记录；移除设备、密钥类通道配置和登录索引。
                row["devices"] = []
                row["wecom"] = {"enabled": False}
                row["wechat"] = {"enabled": False}
                row["robot"] = {"enabled": False}
                row["pushEnabled"] = False
                row["deletedAt"] = time.strftime("%Y-%m-%d %H:%M:%S")
                row["deletedName"] = username
                doc["users"][token] = row
            index = doc.get("username_index")
            if isinstance(index, dict):
                for key, value in list(index.items()):
                    if str(value) == token:
                        index.pop(key, None)
            self.hub.store.save(doc)
        if removed_tokens and self.meter is not None:
            for t in removed_tokens:
                tenants.pop(t, None)
            self.meter.store.save_tenants(tenants)
        stopped_invites = self._stop_invites_for_tokens(removed_tokens, token)
        return {"ok": True, "username": username, "userToken": _mask(token),
                "removedTenants": len(removed_tokens), "revokedTokens": revoked,
                "stoppedInvites": stopped_invites, "deliveryRecordsKept": True}

    # ---- b42：定向推送 / 服务器备份完成通知 ----
    def backup_notify_settings(self) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.backup_notify_settings()

    def save_backup_notify(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.set_backup_notify_settings(payload)

    def send_backup_notice(self, item: dict[str, Any], test: bool = False) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.send_backup_notice(
            item, test=test,
            tokens_override=self.admin_tokens() if test else None)


    # ---- 企业微信通道（后台集中管理）----
    def wecom_info(self) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        doc = self.hub.store.doc()
        raw = self.hub._admin_push(doc).get("wecom") or {}
        relay = self.hub.wecom_relay_status()
        robot = self.hub.robot_info() if self.hub is not None else {}
        robot_queue = (robot.get("queue") or {}) if isinstance(robot, dict) else {}
        users: list[dict[str, Any]] = []
        for token, user in (doc.get("users") or {}).items():
            if not isinstance(user, dict) or user.get("deletedAt"):
                continue
            cfg = self.hub._wecom_user_cfg(user)
            # 企微列表只显示“已接入/手动停用但仍保留 UserID”的账户。
            # 从未接入或已点“移除”的空档案不应以“未填写”行长期留在列表里。
            if not cfg.get("userId") and not cfg.get("enabled"):
                continue
            users.append({
                "userToken": str(token),
                "tokenMasked": _mask(str(token)),
                "username": str(user.get("username") or ""),
                "role": _role(user),
                "pushEnabled": bool((user.get("prefs") or {}).get("pushEnabled", True) is not False),
                **cfg,
            })
        users.sort(key=lambda x: (not x.get("enabled"), x.get("username") or ""))
        return {
            "ok": True,
            "settings": {
                "enabled": bool(raw.get("enabled")),
                "relayUrl": str(raw.get("relayUrl") or ""),
                "followQrUrl": str(raw.get("followQrUrl") or ""),
                "followQrAvailable": bool(str(raw.get("followQrData") or "").strip()
                                          or str(raw.get("followQrUrl") or "").strip()),
                "followQrUpdatedAt": str(raw.get("followQrUpdatedAt") or ""),
                "offlineAlert": bool(raw.get("offlineAlert")),
                "alertTouser": str(raw.get("alertTouser") or raw.get("touser") or relay.get("touser") or ""),
                "robotOnline": bool(robot.get("online")) if isinstance(robot, dict) else False,
                "robotEnabled": bool(robot.get("enabled")) if isinstance(robot, dict) else False,
                "robotLastPullAt": str(robot_queue.get("lastPullAt") or ""),
                "robotOfflineAfterSec": int(robot_queue.get("offlineAfterSec") or 60),
                "globalModules": ((self.hub._admin_push(doc).get("channelModules") or {})
                                  .get("wecom") or {}),
            },
            "relay": relay,
            "users": users,
            "modules": [{"key": k, "name": v} for k, v in (
                ("meter", "电表告警"), ("house", "房源动态"),
                ("todo", "待办提醒"), ("business", "经营提醒"))],
        }

    def save_wecom(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        if not isinstance(payload, dict):
            return {"ok": False, "error": "bad_request"}
        global_in: dict[str, Any] = {}
        for key in ("enabled", "relayUrl", "followQrUrl", "offlineAlert", "alertTouser"):
            if key in payload:
                global_in[key] = payload[key]
        if "followQrData" in payload:
            qr_data = str(payload.get("followQrData") or "")
            if qr_data and not qr_data.startswith("data:image/"):
                return {"ok": False, "error": "bad_qr_image"}
            if len(qr_data) > 3_000_000:
                return {"ok": False, "error": "qr_image_too_large"}
            global_in["followQrData"] = qr_data
            global_in["followQrUpdatedAt"] = (time.strftime("%Y-%m-%d %H:%M:%S")
                                              if qr_data else "")
        if global_in:
            res = self.hub.set_admin_settings({"wecom": global_in})
            if not res.get("ok"):
                return {"ok": False, "error": "save_failed", "detail": res}
        relay_res: dict[str, Any] = {}
        relay_in = payload.get("relay")
        if isinstance(relay_in, dict) and any(str(v or "").strip() for v in relay_in.values()):
            relay_payload = {}
            for key in ("corpid", "agentid", "secret", "touser"):
                if key in relay_in:
                    relay_payload[key] = str(relay_in.get(key) or "").strip()
            relay_res = self.hub.wecom_relay_config(relay_payload)
            if not relay_res.get("ok"):
                return {"ok": False, "error": "relay_config_failed",
                        "message": relay_res.get("error") or relay_res.get("message") or "企微中继配置失败",
                        "relay": relay_res}
        return {"ok": True, "relay": relay_res or self.hub.wecom_relay_status(),
                "info": self.wecom_info()}

    def wecom_qr(self) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.wecom_qr()

    def wecom_test(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        # 后台企微测试也只发管理员；不再支持按 touser 直接指定任意成员。
        return self._admin_test(lambda token: self.hub.test_wecom(token))

    def test_robot_offline_alert(self) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.test_robot_offline_alert()

    def set_wecom_user(self, token: str, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.set_wecom(str(token or ""), payload)

    # ---- 机器人通道（全局单列）----
    def robot_info(self) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.robot_info()

    def save_robot(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.set_robot(payload or {})

    def test_robot(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        payload = payload or {}
        title = str(payload.get("title") or "")
        body = str(payload.get("body") or "")
        user_token = str(payload.get("userToken") or "")
        return self.hub.test_robot(title, body, user_token)

    def unbind_robot(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        user_token = str((payload or {}).get("userToken") or "").strip()
        if not user_token:
            return {"ok": False, "error": "missing_user_token"}
        return self.hub.unbind_robot_user(user_token)

    def remove_robot(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        user_token = str((payload or {}).get("userToken") or "").strip()
        if not user_token:
            return {"ok": False, "error": "missing_user_token"}
        return self.hub.remove_robot_user(user_token)

    # ---- b62：三通道测试 / 移除 ----
    def channels_status(self) -> dict[str, Any]:
        data = self.overview()
        return {"ok": data.get("ok", False), "channels": data.get("channels", {}),
                "summary": data.get("summary", {}), "users": data.get("users", []),
                "serverTime": data.get("serverTime", "")}

    def test_bark(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self._admin_test(lambda token: self.hub.send_test(token, channels=["bark"]))

    def test_wechat(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self._admin_test(lambda token: self.hub.test_wechat(token))

    def _admin_test(self, sender: Any) -> dict[str, Any]:
        """后台测试只投管理员；返回逐管理员结果，绝不因 payload 里的 userToken 改收件人。"""
        recipients = self.admin_recipients()
        if not recipients:
            return {"ok": False, "error": "no_admin",
                    "message": "推送中心还没有 role=admin 的用户，先把管理员账号角色设为管理员"}
        results = []
        ok_any = False
        for row in recipients:
            try:
                res = sender(row["token"])
            except Exception as exc:
                res = {"ok": False, "error": str(exc)[:200]}
            ok = bool(res.get("ok"))
            ok_any = ok_any or ok
            results.append({"token": _mask(row["token"]), "username": row["username"],
                            "ok": ok, "error": str(res.get("error") or ""),
                            "sent": int(res.get("sent") or 0),
                            "total": int(res.get("total") or 0),
                            "channel": str(res.get("channel") or ""),
                            "route": res.get("route") if isinstance(res.get("route"), dict) else {},
                            "reason": str(res.get("reason") or "")})
        return {"ok": ok_any, "sent": sum(1 for r in results if r["ok"]),
                "total": len(results), "recipients": [
                    {"username": r["username"], "tokenMasked": r["token"]} for r in results],
                "results": results}

    def test_template(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        key = str((payload or {}).get("key") or "").strip()
        module = str((payload or {}).get("module") or "").strip()
        event = str((payload or {}).get("event") or "").strip()
        if key and ":" in key:
            module, event = key.split(":", 1)
        if not module or not event:
            return {"ok": False, "error": "bad_template_key"}
        channel = str((payload or {}).get("channel") or "").strip().lower()
        if channel and channel not in ("bark", "wechat", "wecom", "robot"):
            return {"ok": False, "error": "bad_channel"}
        res = self._admin_test(
            lambda token: self.hub.test_template(token, module, event, channel))
        res["module"] = module
        res["event"] = event
        if not channel:
            channel = next((str(r.get("channel") or "") for r in (res.get("results") or [])
                            if isinstance(r, dict) and r.get("channel")), "")
        res["channel"] = channel
        if not res.get("ok") and not res.get("message"):
            bad = next((r for r in (res.get("results") or [])
                        if isinstance(r, dict) and not r.get("ok")), None)
            if bad:
                detail = str(bad.get("error") or bad.get("reason") or "").strip()
                res["message"] = detail or "管理员没有可用通道"
        return res

    def preview_template(self, payload: dict[str, Any]) -> dict[str, Any]:
        """按当前输入实时渲染模板样例，不发送、不落盘。"""
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        key = str((payload or {}).get("key") or "").strip()
        title = str((payload or {}).get("title") or "")
        body = str((payload or {}).get("body") or "")
        if ":" not in key:
            return {"ok": False, "error": "bad_template_key"}
        module, event = key.split(":", 1)
        return self.hub.preview_admin_template(module, event, title, body)

    def remove_bark_device(self, token: str, device_id: str) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        view = self.hub.remove_device(str(token or ""), device_id=str(device_id or ""))
        if view is None:
            return {"ok": False, "error": "unauthorized"}
        return {"ok": True, "user": view}

    def remove_bark_user(self, token: str) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        token = str(token or "")
        view = self.hub.clear_bark_devices(token)
        if view is None:
            # 纯 App 租户没有 notify 档案，本来就没有 Bark 设备可移除。
            # 后台历史页面会把它列进 Bark 通道，这里做成幂等成功，避免“点移除报错”；
            # 不删除租户、不影响房源接入。
            if token in self._tenants():
                return {"ok": True, "removed": 0,
                        "message": "该用户没有绑定 Bark 设备"}
            return {"ok": False, "error": "unauthorized"}
        return {"ok": True, "user": view}

    def remove_wechat_user(self, token: str) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.clear_wechat(str(token or ""))

    def remove_wecom_user(self, token: str) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.clear_wecom_user(str(token or ""))

    # ---- b41：全局事件文案 / Bark 自定义图标 / 指定设备通知 ----
    def settings(self) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.admin_catalog()

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        return self.hub.set_admin_settings(payload)

    def deliveries(self, limit: int = 100, undelivered: bool = False, days: int = 0,
                   result_filter: str = "", page: int = 1, page_size: int = 100,
                   module_filter: str = "") -> dict[str, Any]:
        """投递记录：跨用户展开事件，默认不限时间，并按聚合事件分页。"""
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        doc = self.hub.store.doc()
        users = doc.get("users") if isinstance(doc.get("users"), dict) else {}
        tenant_by_hub = self._tenant_map()
        try:
            days = int(days)
        except (TypeError, ValueError):
            days = 0
        # 0 表示保留全部时间；兼容旧接口的正数时间窗，最长限制到 10 年。
        cutoff = ""
        if days > 0:
            days = min(days, 3650)
            cutoff = time.strftime("%Y-%m-%d %H:%M:%S",
                                   time.localtime(time.time() - days * 86400))
        rows: list[dict[str, Any]] = []
        for token, user in users.items():
            if not isinstance(user, dict):
                continue
            for ev in (user.get("events") or []):
                if not isinstance(ev, dict):
                    continue
                route = ev.get("route") if isinstance(ev.get("route"), dict) else {}
                status = str(ev.get("status") or "")
                at = str(ev.get("at") or "")
                if cutoff and at and at < cutoff:
                    continue
                bad = status in ("failed", "fallback", "pending") or ev.get("robotFinal") in ("undelivered", "fallback")
                sent = int(ev.get("sent") or 0)
                robot_final = str(ev.get("robotFinal") or "")
                if status in ("user_disabled", "not_in_recipients", "module_subscription_disabled",
                              "event_subscription_disabled", "channel_disabled"):
                    result = "skipped"
                elif robot_final == "delivered" and status in ("", "pending", "claimed", "queued"):
                    # 兜底：插件已回执但事件还停在排队态的历史记录，按已送达展示。
                    result = "sent"
                elif robot_final == "undelivered" or status in ("failed",) and sent == 0:
                    result = "failed"
                elif status in ("pending", "claimed", "queued"):
                    result = "pending"
                elif robot_final == "fallback" or route.get("backupUsed"):
                    result = "fallback"
                elif status in ("sent", "bark", "wecom", "wechat", "robot") or sent > 0:
                    result = "sent"
                else:
                    result = "failed"
                rows.append({
                    "id": str(ev.get("id") or ""),
                    "ref": (_delivery_ref(str(token), str(ev.get("id") or ""))
                            if ev.get("id") else ""),
                    "result": result,
                    "username": display_user_name(user, tenant_by_hub.get(str(token))),
                    "accountName": str(user.get("username") or ""),
                    "tokenMasked": _mask(str(token)),
                    "module": str(ev.get("module") or ""),
                    "type": str(ev.get("type") or ""),
                    "title": str(ev.get("title") or ev.get("type") or ""),
                    "body": str(ev.get("body") or ""),
                    "status": status,
                    "at": str(ev.get("at") or ""),
                    "sent": int(ev.get("sent") or 0),
                    "total": int(ev.get("total") or 0),
                    "used": str(route.get("used") or ""),
                    "backupUsed": str(route.get("backupUsed") or ""),
                    "robotFinal": robot_final,
                    "reason": _delivery_reason(status, ev, result),
                    "error": next((str(r.get("error") or "") for r in (ev.get("results") or [])
                                   if isinstance(r, dict) and not r.get("ok")), ""),
                    "resends": [dict(x) for x in (ev.get("resends") or [])
                                if isinstance(x, dict)],
                })
        rows.sort(key=lambda x: x.get("at") or "", reverse=True)
        # 补发闭环：用全量事件索引把“补发产生的新事件”的最新状态关联回原事件行；
        # 必须在筛选/分页之前建索引，否则补发成功的新事件可能被“只看异常”过滤掉。
        by_id = {str(r.get("id") or ""): r for r in rows if r.get("id")}
        for r in rows:
            r["resend"] = _resend_summary(r, by_id)
        module_filter = str(module_filter or "").strip().lower()
        if module_filter:
            rows = [r for r in rows if str(r.get("module") or "").lower() == module_filter]
        all_total = len(rows)
        bad_total = sum(1 for r in rows if r["result"] in ("failed", "fallback", "pending", "skipped"))
        mode = str(result_filter or "").strip().lower()
        if undelivered:
            rows = [r for r in rows if r["result"] in ("failed", "fallback", "pending", "skipped")]
        elif mode == "delivered":
            rows = [r for r in rows if r["result"] in ("sent", "fallback")]
        elif mode == "skipped":
            rows = [r for r in rows if r["result"] == "skipped"]
        elif mode in ("failed", "pending", "fallback", "sent"):
            rows = [r for r in rows if r["result"] == mode]
        try:
            page_size = max(1, min(int(page_size or limit or 100), 200))
        except (TypeError, ValueError):
            page_size = 100
        try:
            page = max(1, int(page or 1))
        except (TypeError, ValueError):
            page = 1

        # 同一业务事件会按接收人各存一份。投递记录按“一个事件一行”聚合；
        # 非接收人/订阅关闭等未实际进入投递流程的 skipped 不显示为投递用户。
        rank = {"failed": 4, "pending": 3, "fallback": 2, "sent": 1}
        grouped: dict[str, dict[str, Any]] = {}
        for r in rows:
            if r.get("result") == "skipped":
                continue
            minute = str(r.get("at") or "")[:16]
            key = "|".join([
                minute, str(r.get("module") or ""), str(r.get("type") or ""),
                str(r.get("title") or ""), str(r.get("body") or ""),
            ])
            group = grouped.get(key)
            if group is None:
                group = {
                    "id": str(r.get("id") or ""),
                    "ref": str(r.get("ref") or ""),
                    "at": r.get("at") or "",
                    "module": r.get("module") or "",
                    "type": r.get("type") or "",
                    "title": r.get("title") or "",
                    "body": r.get("body") or r.get("title") or "",
                    "result": r.get("result") or "",
                    "reason": r.get("reason") or r.get("error") or "",
                    "used": r.get("used") or "",
                    "backupUsed": r.get("backupUsed") or "",
                    "robotFinal": r.get("robotFinal") or "",
                    "members": [],
                    "refs": [],
                    "resend": None,
                }
                grouped[key] = group
            name = str(r.get("username") or r.get("accountName")
                       or r.get("tokenMasked") or "未知用户")
            member = {
                "name": name,
                "result": r.get("result") or "failed",
                "reason": r.get("reason") or r.get("error") or "",
                "ref": r.get("ref") or "",
            }
            # 同一用户若有多通道事件，保留更差的一条和对应原因。
            existing = next((x for x in group["members"] if x["name"] == name), None)
            if existing is None or rank.get(member["result"], 0) > rank.get(existing["result"], 0):
                if existing is not None:
                    group["members"].remove(existing)
                group["members"].append(member)
            if r.get("ref") and r["ref"] not in group["refs"]:
                group["refs"].append(r["ref"])
            rs = r.get("resend")
            if rs:
                cur_rs = group.get("resend")
                if (cur_rs is None or _resend_rank(rs) > _resend_rank(cur_rs)
                        or (_resend_rank(rs) == _resend_rank(cur_rs)
                            and str(rs.get("lastAt") or "") >= str(cur_rs.get("lastAt") or ""))):
                    group["resend"] = rs
            if rank.get(r.get("result"), 0) > rank.get(group["result"], 0):
                group["result"] = r.get("result")
                group["reason"] = r.get("reason") or r.get("error") or group["reason"]
        all_groups = sorted(grouped.values(), key=lambda x: x.get("at") or "", reverse=True)
        group_total = len(all_groups)
        pages = max(1, (group_total + page_size - 1) // page_size) if group_total else 1
        page = min(page, pages)
        start = (page - 1) * page_size
        groups = all_groups[start:start + page_size]
        # rows 保留给旧调用/测试；后台页面使用按业务事件聚合后的 groups。
        row_start = (page - 1) * page_size
        page_rows = rows[row_start:row_start + page_size]

        return {"ok": True, "rows": page_rows, "groups": groups, "total": len(rows),
                "groupTotal": group_total, "page": page, "pageSize": page_size,
                "pages": pages, "allTotal": all_total, "bad": bad_total,
                "module": module_filter, "filter": mode}

    def _find_delivery(self, ref: str) -> tuple[str, dict[str, Any], dict[str, Any], int] | tuple[None, None, None, int]:
        token, event_id = _parse_delivery_ref(ref)
        if not token or not event_id:
            return None, None, None, -1
        doc = self.hub.store.doc()
        user = (doc.get("users") or {}).get(token) if isinstance(doc.get("users"), dict) else None
        if not isinstance(user, dict):
            return None, None, None, -1
        events = user.get("events") if isinstance(user.get("events"), list) else []
        for idx, ev in enumerate(events):
            if isinstance(ev, dict) and str(ev.get("id") or "") == event_id:
                return token, doc, ev, idx
        return token, doc, None, -1

    def delete_delivery(self, payload: dict[str, Any]) -> dict[str, Any]:
        """删除一条投递记录，只动事件本身，不影响订阅配置。"""
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        ref = str((payload or {}).get("ref") or "")
        token, doc, ev, idx = self._find_delivery(ref)
        if not token:
            return {"ok": False, "error": "bad_ref"}
        if ev is None:
            return {"ok": False, "error": "not_found"}
        lock = getattr(self.hub.store, "lock", None)
        if lock is not None:
            lock.acquire()
        try:
            doc = self.hub.store.doc()
            user = (doc.get("users") or {}).get(token) or {}
            events = user.get("events") if isinstance(user.get("events"), list) else []
            idx = next((i for i, x in enumerate(events)
                        if isinstance(x, dict) and str(x.get("id") or "") == str(ev.get("id") or "")), -1)
            if idx < 0:
                return {"ok": False, "error": "not_found"}
            deleted = events.pop(idx)
            self.hub.store.save(doc)
        finally:
            if lock is not None:
                lock.release()
        return {"ok": True, "deleted": 1,
                "eventId": str((deleted or {}).get("id") or ""),
                "title": str((deleted or {}).get("title") or "")}

    def _append_resend(self, token: str, event_id: str, entry: dict[str, Any]) -> None:
        """把一次补发动作回写到原事件 ev.resends，供后台展示闭环；只保留最近 20 条。"""
        if self.hub is None:
            return
        lock = getattr(self.hub.store, "lock", None)
        if lock is not None:
            lock.acquire()
        try:
            doc = self.hub.store.doc()
            user = (doc.get("users") or {}).get(token) if isinstance(doc.get("users"), dict) else None
            if not isinstance(user, dict):
                return
            for ev in (user.get("events") or []):
                if isinstance(ev, dict) and str(ev.get("id") or "") == str(event_id):
                    rs = ev.get("resends")
                    if not isinstance(rs, list):
                        rs = []
                        ev["resends"] = rs
                    rs.append(entry)
                    if len(rs) > 20:
                        del rs[:-20]
                    self.hub.store.save(doc)
                    return
        finally:
            if lock is not None:
                lock.release()

    def resend_delivery(self, payload: dict[str, Any], actor: str = "") -> dict[str, Any]:
        """按原事件内容补发一次；不启用去重，允许管理员主动重试。

        补发会产生一条新事件（异步机器人通道可能稍后才送达），同时在原事件上记录
        resends 关联，投递记录列表据此把“补发结果”挂回原来的异常行，避免旧记录永远
        显示异常、新记录又对不上。
        """
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        ref = str((payload or {}).get("ref") or "")
        token, _doc, ev, _idx = self._find_delivery(ref)
        if not token:
            return {"ok": False, "error": "bad_ref"}
        if ev is None:
            return {"ok": False, "error": "not_found"}
        requested = ev.get("requestedChannels")
        channels = [str(x) for x in requested] if isinstance(requested, list) and requested else None
        module = str(ev.get("module") or "system")
        event_type = str(ev.get("type") or "test")
        title = str(ev.get("title") or "公寓管家通知")
        body = str(ev.get("body") or "")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        event_id = str(ev.get("id") or "")
        now_str = time.strftime("%Y-%m-%d %H:%M:%S")
        actor_name = str(actor or "admin")[:40]
        res: dict[str, Any] | None = None
        exc_msg = ""
        try:
            res = self.hub.dispatch(token, module, event_type, title, body,
                                    data=data, channels=channels, dedup=False)
        except Exception as e:
            exc_msg = str(e)[:200]
        if res is None:
            entry = {"at": now_str, "by": actor_name, "newEventId": "",
                    "ok": False, "sent": 0, "total": 0, "robotOk": False,
                    "reason": "dispatch_failed: " + exc_msg}
            self._append_resend(token, event_id, entry)
            return {"ok": False, "error": "dispatch_failed", "message": exc_msg,
                    "sourceId": event_id, "resend": entry}
        out = dict(res or {})
        entry = {
            "at": now_str,
            "by": actor_name,
            "newEventId": str(out.get("event_id") or ""),
            "ok": bool(out.get("ok")),
            "sent": int(out.get("sent") or 0),
            "total": int(out.get("total") or 0),
            "robotOk": bool(out.get("robotOk")),
            "reason": str(out.get("message") or out.get("error") or "")[:160],
        }
        self._append_resend(token, event_id, entry)
        out["ok"] = bool(out.get("ok"))
        out["sourceId"] = event_id
        out["module"] = module
        out["event"] = event_type
        out["actor"] = actor_name
        out["resend"] = entry
        return out

    def test_subscription(self, payload: dict[str, Any]) -> dict[str, Any]:
        """板块连通性测试：只发给管理员，按真实订阅主备路由投递。

        测试不改变板块接收人，也不会发到普通业务用户。
        """
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        module = str((payload or {}).get("module") or "").strip()
        subs = self.hub._admin_push().get("subscriptions") or {}
        row = (subs.get("modules") or {}).get(module) or {}
        if not module or not row:
            return {"ok": False, "error": "bad_module"}
        primary = str(row.get("primary") or "").strip()
        backup = str(row.get("backup") or "").strip()
        stamp = time.strftime("%Y-%m-%d %H:%M:%S")
        # 不给 channels，走真实订阅主备路由；测试仍只发管理员，不发给业务用户。
        res = self._admin_test(lambda token: self.hub.dispatch(
            token, module, "subscription_test", "公寓管家 · 板块推送测试",
            f"板块：{module}\n主通道：{primary or '未设置'}\n备选：{backup or '未设置'}\n时间：{stamp}",
            dedup=False))
        res["module"] = module
        res["primary"] = primary
        res["backup"] = backup
        res["readiness"] = self.subscription_readiness(module)
        return res

    def subscription_readiness(self, module: str = "") -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        mod = str(module or "").strip()
        rows = self.hub.subscription_readiness(mod or None)
        return {"ok": True, "module": mod, "rows": rows}

    def send_custom(self, user_token: str, device_ids: Any,
                    title: str, body: str, channels: Any = None) -> dict[str, Any]:
        if self.hub is None:
            return {"ok": False, "error": "notify_hub_unavailable"}
        if not str(user_token or "").strip():
            return {"ok": False, "error": "user_required"}
        ids = [str(x) for x in device_ids] if isinstance(device_ids, list) else None
        picked = [str(x) for x in channels] if isinstance(channels, list) else None
        if picked is not None and not picked:
            return {"ok": False, "error": "channels_required"}
        res = self.hub.send_admin_custom(str(user_token), ids, title, body, picked)
        return {"ok": bool(res.get("ok")), **res}
