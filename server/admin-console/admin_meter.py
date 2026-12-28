#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 管理后台 —— 电表值守可视化与控制（admin_meter）
==========================================================
数据源复用现有运行时，不另建库：
- meter-watch Store：tenants.json（账户/开关/设置/电表清单/推送绑定）、state.json（最近一轮读数）、
  service.json（接入码 enroll_code）。
- notify-hub HubRuntime：把租户绑定的 notify_user_token 映射到 App 用户名、设备、模块开关与最近投递状态。

提供：
- 汇总（账户数、值守中/暂停、电表数、推送正常/异常）。
- 逐账户明细：App 用户、设备、阈值、轮询间隔、低电量开关、电表详情、推送状态、最近一轮结果。
- 账户控制：启停值守、改阈值/轮询/低电量开关；改动可由上层按推送范围选择 Bark 通知。
- 接入码展示与轮换；惰性检查满 24 小时自动换新。
- 最新快照导出（JSON 字节 + 文件名）。
"""

from __future__ import annotations

import secrets
import sys
import time
from pathlib import Path
from typing import Any

try:
    from meter_room import room_fields
    import robot_bind_code
except ImportError:  # 源码树/单测兜底
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "meter-watch"))
    from meter_room import room_fields
    import robot_bind_code

CODE_ROTATE_SEC = 24 * 3600


def _new_enroll_code() -> str:
    """8 位随机数字接入码（允许前导 0，固定 8 位）。"""
    return f"{secrets.randbelow(10 ** 8):08d}"


def _mask_token(t: str) -> str:
    t = str(t or "")
    if len(t) <= 10:
        return "****" if t else ""
    return f"{t[:6]}…{t[-4:]}"


class MeterConsole:
    def __init__(self, store: Any, hub: Any, library: Any = None,
                 empty: Any = None) -> None:
        self.store = store
        self.hub = hub
        self.library = library
        self.empty = empty
        # 单表查询时复用平台会话，避免每次“查电表/新增电表”都重建 openId 会话。
        self._meter_sessions: dict[str, str] = {}

    # ---- 接入码 ----
    def code_info(self) -> dict[str, Any]:
        svc = self.store.svc
        rotated = float(svc.get("enroll_code_rotated_at") or 0.0)
        self._maybe_rotate(force=False)
        svc = self.store.svc
        rotated = float(svc.get("enroll_code_rotated_at") or 0.0)
        remaining = max(0, int(CODE_ROTATE_SEC - (time.time() - rotated))) if rotated else CODE_ROTATE_SEC
        robot = robot_bind_code.code_state(svc, save=self.store.save_service)
        return {
            "enrollCode": str(svc.get("enroll_code") or ""),
            "rotatedAt": rotated,
            "remainingSec": remaining,
            "rotateIntervalSec": CODE_ROTATE_SEC,
            **robot,
        }

    def rotate_code(self) -> dict[str, Any]:
        self._maybe_rotate(force=True)
        svc = self.store.svc
        return {"ok": True, "enrollCode": str(svc.get("enroll_code") or ""),
                "rotatedAt": float(svc.get("enroll_code_rotated_at") or 0.0)}

    def rotate_robot_code(self) -> dict[str, Any]:
        svc = self.store.svc
        robot = robot_bind_code.code_state(svc, save=self.store.save_service, force=True)
        return {"ok": True, **robot}

    def _maybe_rotate(self, force: bool) -> None:
        svc = self.store.svc
        last = float(svc.get("enroll_code_rotated_at") or 0.0)
        now = time.time()
        if force:
            svc["enroll_code"] = _new_enroll_code()
            svc["enroll_code_rotated_at"] = now
            self.store.save_service(svc)
            return
        if last == 0.0:
            # 首次载入：已有接入码则仅补记轮换时间，不随意换码；无码才生成
            if not svc.get("enroll_code"):
                svc["enroll_code"] = _new_enroll_code()
            svc["enroll_code_rotated_at"] = now
            self.store.save_service(svc)
            return
        if now - last >= CODE_ROTATE_SEC:
            svc["enroll_code"] = _new_enroll_code()
            svc["enroll_code_rotated_at"] = now
            self.store.save_service(svc)

    # ---- 账户视图 ----
    def _hub_user_view(self, notify_token: str) -> dict[str, Any]:
        if self.hub is None or not notify_token:
            return {"bound": False}
        user = self.hub.store.get_user(notify_token)
        if not isinstance(user, dict):
            return {"bound": False, "notifyToken": _mask_token(notify_token)}
        prefs = user.get("prefs") if isinstance(user.get("prefs"), dict) else {}
        modules = prefs.get("modules") if isinstance(prefs.get("modules"), dict) else {}
        wecom_cfg = user.get("wecom") if isinstance(user.get("wecom"), dict) else {}
        nickname = str(wecom_cfg.get("nickname") or user.get("nickname") or "").strip()
        customer_name = str(user.get("customerName") or "").strip()
        display_name = nickname or customer_name or str(user.get("username") or "")
        devices = user.get("devices") or []
        recent = list(user.get("events", []) or [])[-3:]
        push_enabled = prefs.get("enabled", True) is not False
        meter_enabled = modules.get("meter", True) is not False
        # b75：推送是否正常不能只看 Bark 总开关。Bark 关闭但企业微信/公众号
        # 仍可用时，电表照样能送达；按聚合通道的实际可用状态判定。
        channel_view: dict[str, Any] = {}
        try:
            channel_view = self.hub.channels_status(notify_token)
        except Exception:
            channel_view = {}
        active_channels = [str(x) for x in (channel_view.get("active") or []) if x]
        if channel_view.get("ok"):
            push_ok = meter_enabled and bool(active_channels)
        else:
            push_ok = push_enabled and meter_enabled and len(devices) > 0
        device_views = [{
            "name": d.get("name", ""), "platform": d.get("platform", ""),
            "keyMasked": d.get("keyMasked") if "keyMasked" in d else "",
            "lastOkAt": d.get("last_ok_at", 0), "lastError": d.get("last_error", ""),
        } for d in devices if isinstance(d, dict)]
        wecom_user_id = str(wecom_cfg.get("userId") or "").strip()
        if wecom_user_id and not device_views:
            device_views.append({
                "name": "网页", "platform": "web", "keyMasked": "",
                "lastOkAt": str(wecom_cfg.get("lastOkAt") or ""),
                "lastError": str(wecom_cfg.get("lastError") or ""),
            })
        return {
            "bound": True,
            "username": display_name,
            "accountName": user.get("username", ""),
            "nickname": nickname,
            "customerName": customer_name,
            "wecomUserId": wecom_user_id,
            "notifyToken": _mask_token(notify_token),
            "pushEnabled": bool(push_enabled),
            "meterModuleEnabled": bool(meter_enabled),
            "devicesCount": len(devices),
            "activeChannels": active_channels,
            "channels": channel_view.get("channels") or [],
            "devices": device_views,
            "recentEvents": [{
                "at": e.get("at", ""), "title": e.get("title", ""),
                "status": e.get("status", ""), "sent": e.get("sent", 0),
                "total": e.get("total", 0),
            } for e in recent if isinstance(e, dict)],
            "pushOk": bool(push_ok),
        }

    def _meter_rows(self, tenant: dict[str, Any], state_doc: dict[str, Any]) -> list[dict[str, Any]]:
        meters = tenant.get("meters") or []
        mstates = state_doc.get("meters", {}) if isinstance(state_doc.get("meters"), dict) else {}
        rows: list[dict[str, Any]] = []
        for m in meters:
            if not isinstance(m, dict):
                continue
            uid = str(m.get("uid") or "")
            ms = mstates.get(uid, {}) if isinstance(mstates.get(uid), dict) else {}
            shengyu = float(ms.get("shengyu") or 0.0)
            threshold = float((tenant.get("settings") or {}).get("lowThreshold") or 30.0)
            rooms = room_fields(uid, m.get("room") or "")
            last_ok = float(ms.get("last_ok_ts") or 0.0)
            last_read = str(ms.get("shijian") or "")
            if not last_read and last_ok > 0:
                last_read = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(last_ok))
            rows.append({
                "uid": uid,
                "room": rooms["room"],
                "roomManual": rooms["roomManual"],
                "roomAuto": rooms["roomAuto"],
                "roomSource": rooms["roomSource"],
                "shengyu": shengyu, "leiji": float(ms.get("leiji") or 0.0),
                "zhuangtai": str(ms.get("zhuangtai") or ""),
                "time": str(ms.get("shijian") or ""),
                "lastReadAt": last_read,
                "lastReadTs": last_ok,
                "lastOkTs": last_ok,
                "low": shengyu <= threshold,
            })
        return rows

    def tenants(self) -> dict[str, Any]:
        tenants = self.store.load_tenants()
        state_doc_all = self.store.load_state_doc().get("tenants", {})
        items: list[dict[str, Any]] = []
        active = paused = meter_total = push_ok = push_bad = 0
        for token, tenant in tenants.items():
            if not isinstance(tenant, dict):
                continue
            enabled = bool(tenant.get("enabled"))
            settings = tenant.get("settings") if isinstance(tenant.get("settings"), dict) else {}
            state_doc = state_doc_all.get(token, {}) if isinstance(state_doc_all, dict) else {}
            rows = self._meter_rows(tenant, state_doc)
            hub_view = self._hub_user_view(str(tenant.get("notify_user_token") or ""))
            if enabled:
                active += 1
            else:
                paused += 1
            meter_total += len(rows)
            if hub_view.get("bound") and hub_view.get("pushOk"):
                push_ok += 1
            elif hub_view.get("bound"):
                push_bad += 1
            device_name = str(tenant.get("device") or "")
            if (tenant.get("meterInviteOnly") is True
                    and str((hub_view or {}).get("wecomUserId") or "").strip()):
                device_name = "网页"
            items.append({
                "token": _mask_token(token),
                "device": device_name,
                "enabled": enabled,
                "settings": {
                    "openId": str(settings.get("openId") or ""),
                    "lowThreshold": float(settings.get("lowThreshold") or 30.0),
                    "lowAlertEnabled": bool(settings.get("lowAlertEnabled", True)),
                    "pollIntervalSeconds": int(settings.get("pollIntervalSeconds") or 3600),
                    "pollMode": str(settings.get("pollMode") or "interval"),
                    "fixedPollTime": str(settings.get("fixedPollTime") or "08:00"),
                    "provider": str(settings.get("provider") or "direct"),
                },
                "meters": rows,
                "barkKeysCount": len(tenant.get("bark_keys") or []),
                "hub": hub_view,
                "state": {
                    "lastRoundAt": float(state_doc.get("last_round_at") or 0.0),
                    "lastOkAt": float(state_doc.get("last_ok_at") or 0.0),
                    "consecutiveFailures": int(state_doc.get("consecutive_failures") or 0),
                    "lastError": str(state_doc.get("last_error") or ""),
                },
                "updatedAt": str(tenant.get("updated_at") or ""),
                "createdAt": str(tenant.get("created_at") or ""),
            })
        items.sort(key=lambda x: (not x["enabled"], x["device"]))
        return {
            "ok": True,
            "summary": {
                "tenants": len(items), "active": active, "paused": paused,
                "meters": meter_total, "pushOk": push_ok, "pushBad": push_bad,
            },
            "tenants": items,
        }

    # ---- 单表直查 / 新增电表 ----
    def _query_platform_meter(self, token: str, uid: str) -> dict[str, Any]:
        """按租户的 openId 直接查一块表；不改电表清单，供机器人“直查/新增前校验”用。"""
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found", "message": "当前账号还没有电表账户"}
        uid = str(uid or "").strip()[:64]
        if not uid:
            return {"ok": False, "error": "uid_required", "message": "缺少电表户号"}
        tenant = self.store.load_tenants().get(full)
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_not_found", "message": "当前账号还没有电表账户"}
        import meter_watch as mw
        settings = tenant.get("settings") if isinstance(tenant.get("settings"), dict) else {}
        open_id = str(settings.get("openId") or "").strip()
        if not open_id and settings.get("queryLink"):
            open_id = mw.parse_open_id(str(settings.get("queryLink") or ""))
        if not open_id:
            return {"ok": False, "error": "missing_query_link",
                    "message": "还没有设置查询链接，请先在 App 电表页粘贴微信查询链接"}

        svc = self.store.svc if isinstance(self.store.svc, dict) else {}
        client = mw.MeterPlatformClient(
            base=str(svc.get("platform_base") or mw.DEFAULT_BASE),
            timeout=float(svc.get("request_timeout_seconds", 12)),
            request_interval=float(svc.get("request_interval_seconds", 1.5)),
        )
        try:
            wid = self._meter_sessions.get(full)
            if not wid:
                wid = client.index_open_id(open_id)
                self._meter_sessions[full] = wid
            reading = client.query_meter(wid, uid)
        except mw.PlatformMeterError as exc:
            return {"ok": False, "error": "meter_query_failed", "uid": uid,
                    "message": str(exc)}
        except mw.PlatformError as exc:
            # 会话过期/网络抖动：清缓存重建一次；表自身离线错误已在上面单独返回。
            self._meter_sessions.pop(full, None)
            try:
                wid = client.index_open_id(open_id)
                self._meter_sessions[full] = wid
                reading = client.query_meter(wid, uid)
            except mw.PlatformError as retry_exc:
                return {"ok": False, "error": "meter_query_failed", "uid": uid,
                        "message": str(retry_exc)}
        except Exception as exc:  # 第三方平台参数/返回结构异常，不让机器人指令整体 500
            return {"ok": False, "error": "meter_query_failed", "uid": uid,
                    "message": str(exc)}
        try:
            shengyu = float(str(reading.get("shengyu")).strip())
        except (TypeError, ValueError):
            return {"ok": False, "error": "meter_query_failed", "uid": uid,
                    "message": "平台没有返回有效剩余电量"}
        threshold = float(settings.get("lowThreshold") or 30.0)
        rooms = room_fields(uid, "")
        return {
            "ok": True, "uid": uid,
            "room": rooms["room"], "roomDisplay": rooms["roomDisplay"],
            "roomAuto": rooms["roomAuto"], "roomSource": rooms["roomSource"],
            "reading": reading,
            "shengyu": shengyu,
            "low": shengyu <= threshold,
            "threshold": threshold,
        }

    def query_meter_once(self, token: str, uid: str) -> dict[str, Any]:
        """只查一块表，不保存到电表清单。"""
        return self._query_platform_meter(token, uid)

    def add_meter(self, token: str, uid: str, room: str = "") -> dict[str, Any]:
        """先向平台直查校验户号，再把电表加入该账号的清单。

        不调用平台“新增绑定”接口：平台侧的电表绑定关系由查询链接/App 完成，
        这里负责把已经能查到的表保存进 App 清单，让后续轮询也覆盖它。
        """
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found", "message": "当前账号还没有电表账户"}
        uid = str(uid or "").strip()[:64]
        if not uid:
            return {"ok": False, "error": "uid_required", "message": "缺少电表户号"}
        tenant = self.store.load_tenants().get(full)
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_not_found", "message": "当前账号还没有电表账户"}
        meters = tenant.get("meters") if isinstance(tenant.get("meters"), list) else []
        for m in meters:
            if isinstance(m, dict) and str(m.get("uid") or "").strip() == uid:
                rooms = room_fields(uid, str(m.get("room") or ""))
                return {"ok": True, "added": False, "duplicate": True, "uid": uid,
                        "room": rooms["room"], "roomDisplay": rooms["roomDisplay"]}

        reading = self._query_platform_meter(full, uid)
        if not reading.get("ok"):
            return reading
        rooms = room_fields(uid, room)
        cleaned = [dict(m) for m in meters if isinstance(m, dict)]
        cleaned.append({"uid": uid, "room": rooms["roomManual"] or rooms["room"], "pinned": False})
        res = self.store.upsert_config(full, {"meters": cleaned})
        if res is None:
            return {"ok": False, "error": "update_failed", "message": "保存电表清单失败"}
        # 同步 state.json，让机器人和 App 的「我的电表」立刻看到这次读数，不必等下一轮轮询。
        doc = self.store.load_state_doc()
        tstate = (doc.get("tenants") or {}).setdefault(full, {})
        mstates = tstate.setdefault("meters", {})
        current = mstates.get(uid) if isinstance(mstates.get(uid), dict) else {}
        raw_reading = reading.get("reading") or {}
        try:
            leiji = float(str(raw_reading.get("leiji")).strip())
        except (TypeError, ValueError):
            leiji = float(current.get("leiji") or 0.0)
        current.update({
            "room": rooms["roomManual"] or reading.get("room") or "",
            "shengyu": reading.get("shengyu"),
            "leiji": leiji,
            "zhuangtai": str(raw_reading.get("zhuangtai") or ""),
            "shijian": str(raw_reading.get("shijian") or time.strftime("%m-%d %H:%M")),
            "last_ok_ts": time.time(),
        })
        mstates[uid] = current
        tstate["meters"] = mstates
        self.store.save_state_doc(doc)
        room_show = rooms["roomManual"] or reading.get("room") or rooms["room"]
        return {"ok": True, "added": True, "duplicate": False, "uid": uid,
                "room": room_show,
                "roomDisplay": room_show,
                "reading": raw_reading, "shengyu": reading.get("shengyu"),
                "low": reading.get("low"), "threshold": reading.get("threshold")}

    # ---- 控制 ----
    def set_enabled(self, token: str, enabled: bool) -> dict[str, Any]:
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        res = self.store.upsert_config(full, {"enabled": bool(enabled)})
        return {"ok": res is not None, "enabled": bool((res or {}).get("enabled"))}

    def update_settings(self, token: str, settings: dict[str, Any]) -> dict[str, Any]:
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        res = self.store.upsert_config(full, {"settings": settings})
        if res is None:
            return {"ok": False, "error": "update_failed"}
        return {"ok": True, "settings": res.get("settings")}

    def set_meter_room(self, token: str, uid: str, room: str) -> dict[str, Any]:
        """后台手动修改某块表的房号备注；空字符串表示恢复自动识别。"""
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        uid = str(uid or "").strip()
        room = str(room or "").strip()[:100]
        tenant = self.store.load_tenants().get(full)
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_not_found"}
        meters = tenant.get("meters") if isinstance(tenant.get("meters"), list) else []
        found = False
        cleaned: list[dict[str, Any]] = []
        for m in meters:
            if not isinstance(m, dict):
                continue
            item = dict(m)
            if str(item.get("uid") or "").strip() == uid:
                # 户号误填进房号时按清空处理，展示层会回退到自动识别。
                item["room"] = "" if (room.isdigit() and room == uid) else room
                found = True
            cleaned.append(item)
        if not found:
            return {"ok": False, "error": "meter_not_found"}
        res = self.store.upsert_config(full, {"meters": cleaned})
        if res is None:
            return {"ok": False, "error": "update_failed"}
        rooms = room_fields(uid, room if not (room.isdigit() and room == uid) else "")
        # 同步 state.json，后台弹窗和 App 快照立即可见，不必等下一轮轮询。
        doc = self.store.load_state_doc()
        tstate = (doc.get("tenants") or {}).get(full)
        if isinstance(tstate, dict):
            ms = (tstate.get("meters") or {}).get(uid)
            if isinstance(ms, dict):
                ms["room"] = rooms["room"]
                self.store.save_state_doc(doc)
        return {"ok": True, "uid": uid, **rooms}

    def meter_history(self, token: str, uid: str) -> dict[str, Any]:
        """单块表的服务器刷新记录：t=Unix 秒、s=剩余、l=累计，最多 200 条。

        单独接口按需读，避免 /api/meter/tenants 列表把几十块表 × 200 条历史
        一次性塞进后台首屏；App 的 /api/meter/state 仍整包带 history。
        """
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        uid = str(uid or "").strip()
        tenant = self.store.load_tenants().get(full) or {}
        doc = self.store.load_state_doc()
        tstate = (doc.get("tenants") or {}).get(full) or {}
        ms = ((tstate.get("meters") or {}).get(uid)
              if isinstance(tstate.get("meters"), dict) else None)
        if not isinstance(ms, dict):
            return {"ok": True, "uid": uid, "room": "", "history": []}
        history: list[dict[str, float]] = []
        for p in (ms.get("history") if isinstance(ms.get("history"), list) else [])[-200:]:
            if not isinstance(p, dict):
                continue
            try:
                history.append({"t": round(float(p.get("t") or 0.0), 3),
                                "s": round(float(p.get("s") or 0.0), 3),
                                "l": round(float(p.get("l") or 0.0), 3)})
            except (TypeError, ValueError):
                continue
        room = ""
        for m in tenant.get("meters") or []:
            if isinstance(m, dict) and str(m.get("uid") or "").strip() == uid:
                room = str(room_fields(uid, m.get("room") or "")["room"] or "")
                break
        return {"ok": True, "uid": uid, "room": room or str(ms.get("room") or ""),
                "history": history, "count": len(history)}

    def delete_tenant(self, token: str) -> dict[str, Any]:
        """从电表值守移除账户：删 tenants.json 里的租户与 state.json 里的对应运行态。

        只动电表值守本身，不删通知中心登录账户、不删房源、不删历史抄表数据库；
        移除后 App 的那台设备需要重新接入才能恢复云端值守。用于清理 PC/Windows
        这类没有电表、却占用值守账户列表的僵尸租户。
        """
        full = self.resolve_token(token)
        if full is None:
            return {"ok": False, "error": "tenant_not_found"}
        tenants = self.store.load_tenants()
        tenant = tenants.pop(full, None)
        if tenant is None:
            return {"ok": False, "error": "tenant_not_found"}
        self.store.save_tenants(tenants)

        doc = self.store.load_state_doc()
        states = doc.get("tenants")
        if isinstance(states, dict):
            states.pop(full, None)
            self.store.save_state_doc(doc)
        return {"ok": True, "removed": True,
                "device": str((tenant or {}).get("device") or ""),
                "username": str((tenant or {}).get("username") or "")}

    def _find_tenant(self, token: str) -> dict[str, Any] | None:
        full = self.resolve_token(token)
        if full is None:
            return None
        return self.store.load_tenants().get(full)

    def resolve_token(self, mask_or_full: str) -> str | None:
        """后台传入的可能是脱敏串（列表接口回传值），也可能是完整 token；两种都能定位。"""
        for existing_token, existing in self.store.load_tenants().items():
            if existing_token == mask_or_full or _mask_token(existing_token) == mask_or_full:
                return existing_token
            # 机器人绑定用的是 notify-hub 的用户令牌（nt_...），不是电表租户令牌；
            # 这里按 notify_user_token 再对一次，避免机器人新增/直查时报“没有电表账户”。
            if isinstance(existing, dict) and str(existing.get("notify_user_token") or "") == str(mask_or_full):
                return existing_token
        return None

    # ---- 电表总库 / 充值记录 ----
    def _require_library(self) -> dict[str, Any] | None:
        if self.library is None:
            return {"ok": False, "error": "meter_library_unavailable"}
        return None

    def library_summary(self) -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        summary = self.library.master_summary()
        stats = self.library.stats()
        heartbeat = self.library.heartbeat_state()
        config = self.library.master_config()
        return {"ok": True, **summary, "stats": stats, "robot": heartbeat,
                "masterConfig": config, "now": time.time()}

    def _runtime_by_uid(self) -> dict[str, dict[str, Any]]:
        """总库行需要的运行态：状态、最后一次成功抄表时间。

        同一户号若被多人登记，取最后成功时间最新的一条；没有登记记录时
        显示“未监控”，而不是伪造“正常”。
        """
        out: dict[str, dict[str, Any]] = {}
        tenants = self.store.load_tenants()
        state_doc = self.store.load_state_doc()
        tstates = state_doc.get("tenants") if isinstance(state_doc.get("tenants"), dict) else {}
        for token, tenant in tenants.items():
            if not isinstance(tenant, dict):
                continue
            tstate = tstates.get(token) if isinstance(tstates.get(token), dict) else {}
            mstates = tstate.get("meters") if isinstance(tstate.get("meters"), dict) else {}
            for m in tenant.get("meters") or []:
                if not isinstance(m, dict):
                    continue
                uid = str(m.get("uid") or "").strip()
                if not uid:
                    continue
                ms = mstates.get(uid) if isinstance(mstates.get(uid), dict) else {}
                ts = float(ms.get("last_ok_ts") or 0.0)
                status = str(ms.get("zhuangtai") or "").strip()
                read_at = str(ms.get("shijian") or "").strip()
                if not read_at and ts > 0:
                    read_at = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts))
                cur = out.get(uid)
                if cur is None or ts >= float(cur.get("lastReadTs") or 0.0):
                    out[uid] = {"status": status, "lastReadAt": read_at,
                                "lastReadTs": ts, "source": "值守轮询"}
        if self.empty is not None:
            try:
                snap = self.empty.snapshot_map()
            except Exception:
                snap = {}
            for uid, row in (snap or {}).items():
                if not isinstance(row, dict):
                    continue
                ts = float(row.get("ts") or 0.0)
                cur = out.get(uid)
                if cur is None or ts >= float(cur.get("lastReadTs") or 0.0):
                    out[uid] = {
                        "status": str(row.get("status") or ""),
                        "lastReadAt": str(row.get("lastReadAt") or ""),
                        "lastReadTs": ts,
                        "source": "空房检测",
                    }
        return out

    def library_master(self, q: str = "", tower: str = "", floor: str = "",
                       limit: int = 80, offset: int = 0, page: int = 0,
                       bind_filter: str = "") -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        res = self.library.search_master(q=q, tower=tower, floor=floor,
                                         limit=limit, offset=offset, page=page,
                                         bind_filter=bind_filter)
        if not res.get("ok"):
            return res
        runtime = self._runtime_by_uid()
        checks: dict[str, dict[str, Any]] = {}
        if self.empty is not None:
            try:
                checks = self.empty.last_results_map()
            except Exception:
                checks = {}
        for row in res.get("rows") or []:
            uid = str(row.get("uid") or "")
            rt = runtime.get(uid) or {}
            ck = checks.get(uid) or {}
            row["status"] = str(rt.get("status") or "未监控")
            row["lastReadAt"] = str(rt.get("lastReadAt") or "—")
            row["lastReadTs"] = float(rt.get("lastReadTs") or 0.0)
            row["lastCheckResult"] = str(ck.get("result") or "—")
            row["lastCheckAt"] = str(ck.get("checkedAtText") or "—")
            row["lastCheckTs"] = float(ck.get("checkedAt") or 0.0)
        return res

    def library_meter_history(self, uid: str) -> dict[str, Any]:
        """总库单表刷新记录：合并所有登记账户的服务器历史与空房检测读数。"""
        err = self._require_library()
        if err:
            return err
        uid = "".join(ch for ch in str(uid or "") if ch.isdigit())[:6]
        if len(uid) != 6:
            return {"ok": False, "error": "bad_uid"}
        master = self.library.search_master(q=uid, limit=1)
        row = (master.get("rows") or [{}])[0] if master.get("ok") else {}
        tenants = self.store.load_tenants()
        state_doc = self.store.load_state_doc()
        tstates = state_doc.get("tenants") if isinstance(state_doc.get("tenants"), dict) else {}
        points: dict[tuple[float, float, float], dict[str, Any]] = {}
        sources: list[str] = []
        for token, tenant in tenants.items():
            if not isinstance(tenant, dict):
                continue
            if not any(isinstance(m, dict) and str(m.get("uid") or "") == uid
                       for m in (tenant.get("meters") or [])):
                continue
            tstate = tstates.get(token) if isinstance(tstates.get(token), dict) else {}
            ms = (tstate.get("meters") or {}).get(uid)
            if not isinstance(ms, dict):
                continue
            for p in (ms.get("history") or [])[-200:]:
                if not isinstance(p, dict):
                    continue
                try:
                    t = round(float(p.get("t") or 0.0), 3)
                    s = round(float(p.get("s") or 0.0), 3)
                    l = round(float(p.get("l") or 0.0), 3)
                except (TypeError, ValueError):
                    continue
                if t <= 0:
                    continue
                points[(t, s, l)] = {"t": t, "s": s, "l": l}
            label = str(tenant.get("username") or tenant.get("device") or "值守账户")
            if label not in sources:
                sources.append(label)
        if self.empty is not None:
            try:
                for p in self.empty.history_for(uid):
                    t = round(float(p.get("t") or 0.0), 3)
                    s = round(float(p.get("s") or 0.0), 3)
                    l = round(float(p.get("l") or 0.0), 3)
                    if t > 0:
                        points[(t, s, l)] = {"t": t, "s": s, "l": l}
                if "空房检测" not in sources:
                    sources.append("空房检测")
            except Exception:
                pass
        history = sorted(points.values(), key=lambda p: p["t"])[-200:]
        return {"ok": True, "uid": uid,
                "room": str(row.get("room") or ""),
                "history": history, "count": len(history),
                "sources": sources}

    def recharges(self, q: str = "", status: str = "", limit: int = 60,
                  offset: int = 0, date: str = "") -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.list_recharges(q=q, status=status,
                                            limit=limit, offset=offset, date=date)

    def recharge_stats(self, days: int = 365, start_date: str = "",
                       end_date: str = "", year: str = "") -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.recharge_stats(days=days, start_date=start_date,
                                           end_date=end_date, year=year)

    def add_library_masters(self, uids: list[str]) -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.add_master(uids)

    def delete_library_masters(self, uids: list[str]) -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.delete_master(uids)

    def library_config(self) -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.master_config()

    def set_library_config(self, payload: dict[str, Any]) -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.set_master_config(payload)

    def sync_library_bindings(self) -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.sync_master_bindings()

    def delete_recharge(self, recharge_id: int) -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.delete_recharge(recharge_id)

    def meter_recharges(self, uid: str, limit: int = 200) -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.meter_recharges(uid, limit=limit)

    def manual_recharge(self, body: dict[str, Any]) -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.manual_recharge(body)

    def recharge_pushes(self, recharge_id: int) -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.recharge_pushes(recharge_id)

    def repush_recharge(self, recharge_id: int, user_token: str = "") -> dict[str, Any]:
        err = self._require_library()
        if err:
            return err
        return self.library.repush(recharge_id, user_token=user_token)

    def simulate_recharge(self, body: dict[str, Any]) -> dict[str, Any]:
        """后台免费预演：不要求真的充值，直接按一条模拟报文入库并推送。

        默认 is_test=True 时只入库不推送；传 push=true 才真推，便于验收通道。
        """
        err = self._require_library()
        if err:
            return err
        payload = dict(body or {})
        payload["source"] = "admin-sim"
        payload["test"] = not bool(payload.pop("push", False))
        return self.library.report(payload, source="admin-sim")

    # ---- 快照导出 ----
    def snapshot_export(self) -> tuple[bytes, str]:
        import json
        doc = self.tenants()
        # 导出时附带原始完整 token 不在其中（视图已脱敏）；文件名带时间戳
        stamp = time.strftime("%Y%m%d-%H%M%S")
        filename = f"meter-snapshot-{stamp}.json"
        return json.dumps(doc, ensure_ascii=False, indent=2).encode("utf-8"), filename
