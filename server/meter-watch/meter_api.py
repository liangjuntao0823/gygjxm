#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 电表云端值守 HTTP 同步层（meter_api）
=================================================
只做 App ↔ 值守引擎之间的小 JSON API，不做网页后台：

    GET  /api/meter/health    存活探针（无鉴权，不返回明细）
    POST /api/meter/enroll    {code, device} 用部署侧接入码换长期 bearer token
    GET  /api/meter/config    读取当前租户已同步配置（不回传完整 Bark key）
    PUT  /api/meter/config    全量同步开关/设置/电表清单（Bearer），写入后唤醒值守线程
    GET  /api/meter/state     读取最近一轮云端值守快照（App 进电表页时拉取）
    GET  /api/meter/recharges?uid=... 读取该租户名下电表的后台总库充值记录
    POST /api/meter/test-push 向该租户 Bark 设备发一条测试推送（Bearer）
    POST /api/meter/run-now 手动触发该租户立即轮询一轮（Bearer，10 秒节流，唤醒 worker 异步执行）

鉴权：除 health/enroll 外均需 `Authorization: Bearer <tenant token>`；
token 由 enroll 生成并作为 tenants.json 的键持久化（文件 600，部署时注意备份权限）。
初版为 HTTP 明文（第三方电表平台本身也是 HTTP），公网部署必须配合安全组强随机 token，
HTTPS 反代/证书作为随后的加固项，不在本文件内硬编码证书。

直接运行（systemd ExecStart）：
    python3 /opt/meter-watch/meter_api.py --config-dir /opt/meter-watch
"""

from __future__ import annotations

import argparse
import gzip
import json
import logging
import os
import sys
import threading
import time
import types
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import meter_watch as mw

try:  # 机器人绑定码：8 位、24 小时惰性轮换，存 service.json
    import robot_bind_code as rbind
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import robot_bind_code as rbind

try:  # 电表总库与充值记录
    import meter_library as mlib
except ImportError:  # 源码树兜底
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import meter_library as mlib

try:  # 邀请制外部客户 H5
    import meter_invite_h5 as mih
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import meter_invite_h5 as mih

try:  # 空房检测独立任务
    import empty_house as ehouse
except ImportError:  # 源码树兜底
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import empty_house as ehouse

try:  # 生产部署：notify_hub.py 与本文件同目录（/opt/meter-watch）直接导入
    import notify_hub as nh
except ImportError:  # 本地源码树兜底：server/notify-hub 与 server/meter-watch 平级
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "notify-hub"))
    import notify_hub as nh

try:  # 微信机器人转发队列；未部署时不影响主服务
    import wechat_robot as wrobot
except ImportError:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "notify-hub"))
        import wechat_robot as wrobot
    except ImportError:
        wrobot = None

try:  # 机器人管理员指令
    import robot_admin as radmin
except ImportError:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "notify-hub"))
        import robot_admin as radmin
    except ImportError:
        radmin = None

try:  # 机器人掉线阈值的权威口径
    from robot_telemetry import (
        OFFLINE_AFTER_SEC_DEFAULT as ROBOT_OFFLINE_DEFAULT_SEC,
        normalize_offline_after_sec,
    )
except ImportError:
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "notify-hub"))
        from robot_telemetry import (
            OFFLINE_AFTER_SEC_DEFAULT as ROBOT_OFFLINE_DEFAULT_SEC,
            normalize_offline_after_sec,
        )
    except ImportError:
        ROBOT_OFFLINE_DEFAULT_SEC = 60

        def normalize_offline_after_sec(value, default: int = 60) -> int:
            try:
                n = int(value)
            except (TypeError, ValueError):
                return default
            return max(60, min(3600, n)) if n > 0 else default

try:  # 房源板块（house-keeper）：生产同目录导入，本地源码树兜底
    import house_api as ha
    import house_store as hs
    import read_registry as rreg
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "house-keeper"))
    import house_api as ha
    import house_store as hs
    import read_registry as rreg

try:  # 管理后台（admin-console）：生产同目录导入，本地源码树兜底
    import admin_web as aw
    import admin_auth as aauth
    import admin_sys as asym
    import admin_meter as amet
    import admin_house as ahou
    import admin_push as apush
    import admin_readonly as aread
    import admin_mahjong as amah
    import admin_robot_commands as arobotcmd
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "admin-console"))
    import admin_web as aw
    import admin_auth as aauth
    import admin_sys as asym
    import admin_meter as amet
    import admin_house as ahou
    import admin_push as apush
    import admin_readonly as aread
    import admin_mahjong as amah
    import admin_robot_commands as arobotcmd

try:  # 麻将战绩只读观察器（同目录）
    import mahjong_watch as mjwatch
except ImportError:
    mjwatch = None

try:  # 麻将群/私聊查询（同目录）
    import mahjong_query as mjquery
except ImportError:
    mjquery = None

try:  # IP 封禁名单与防火墙同步状态（同目录）
    import ip_ban as ipban_mod
except ImportError:
    ipban_mod = None

log = logging.getLogger("meter-watch.api")

BODY_LIMIT = 4 * 1024 * 1024  # b59：待办/经营提醒一次可上报数千条，64KB 会把 500 条就顶成 400 bad_json
ENROLL_WINDOW_SEC = 600
ENROLL_MAX_FAILS = 10


class CloudHandler(BaseHTTPRequestHandler):
    server_version = "meter-watch/1.0"
    protocol_version = "HTTP/1.1"

    # 接入码试错节流（所有请求线程共享）
    _enroll_lock = threading.Lock()
    _enroll_fails: dict[str, list[float]] = {}

    # run-now 手动立即轮询：同一租户两次触发最小间隔，防止连点导致集中请求电表平台被限流
    _run_now_lock = threading.Lock()
    _run_now_last: dict[str, float] = {}
    RUN_NOW_MIN_INTERVAL_SEC = 10.0

    # ---- 基础 ----
    def log_message(self, fmt: str, *args) -> None:
        # 成功请求保持 DEBUG 不刷屏；4xx/5xx 与错误行提升到 INFO，便于真机问题在 journal 定位。
        # 仅记录请求行/状态码/字节数，Authorization 令牌头与请求体不落日志。
        # 注意：BaseHTTPRequestHandler.log_request 传入的状态码是 str，log_error 第二参是错误文案，需统一解析。
        try:
            code_arg = args[1] if len(args) >= 2 else None
            code_num = int(code_arg) if str(code_arg).isdigit() else None
            noisy = code_num is None or code_num >= 400
            line = "http %s - %s" % (self.address_string(), fmt % args)
            if noisy:
                mw.log.info(line)
            else:
                mw.log.debug(line)
        except Exception:
            mw.log.debug("http log render failed: %r", args)

    @property
    def ctx(self):
        return self.server.ctx  # type: ignore[attr-defined]

    def _client_ip(self) -> str:
        return self.client_address[0] if self.client_address else "?"

    def _send(self, obj: dict, code: int = 200, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        # 房源列表等大响应按客户端能力 gzip；小响应不压缩，避免无谓开销。
        accept = (self.headers.get("Accept-Encoding") or "").lower()
        encoded = False
        if len(body) >= 1024 and "gzip" in accept:
            body = gzip.compress(body, 5)
            encoded = True
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        if encoded:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _read_json(self) -> dict | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        if length > BODY_LIMIT:
            return None
        try:
            raw = self.rfile.read(length)
            obj = json.loads(raw.decode("utf-8", "replace"))
        except Exception:
            return None
        return obj if isinstance(obj, dict) else None

    def _require_auth(self) -> tuple[str, dict] | None:
        auth = self.headers.get("Authorization") or ""
        raw = auth[7:].strip() if auth.startswith("Bearer ") else ""
        # b54：被管理员删除的用户令牌先命中 revoked 墓碑，回明确的 user_revoked；
        # 不能只回 401，否则 App 分不清“没绑定”和“被管理员断开”，也就弹不出指定提示。
        hub = getattr(self.ctx, "hub", None)
        if raw and hub is not None and hub.is_token_revoked(raw):
            self._send({"ok": False, "error": "user_revoked",
                        "message": "服务器已断开与你的连接，请与管理员联系"}, 403)
            return None
        token, tenant = self.ctx.store.tenant_for_token(self.headers.get("Authorization"))
        if not token or tenant is None:
            self._send({"ok": False, "error": "unauthorized"}, 401,
                       {"WWW-Authenticate": "Bearer"})
            return None
        return token, tenant

    @staticmethod
    def _enroll_rate_limited(ip: str) -> bool:
        now = time.time()
        with CloudHandler._enroll_lock:
            arr = [t for t in CloudHandler._enroll_fails.get(ip, []) if now - t < ENROLL_WINDOW_SEC]
            CloudHandler._enroll_fails[ip] = arr
            return len(arr) >= ENROLL_MAX_FAILS

    @staticmethod
    def _enroll_add_fail(ip: str) -> None:
        with CloudHandler._enroll_lock:
            CloudHandler._enroll_fails.setdefault(ip, []).append(time.time())

    @staticmethod
    def _enroll_clear(ip: str) -> None:
        with CloudHandler._enroll_lock:
            CloudHandler._enroll_fails.pop(ip, None)

    def _admin_route(self, method: str, path: str) -> bool:
        admin = getattr(self.ctx, "admin", None)
        if admin is None:
            return False
        return aw.route_request(self, method, path, admin)

    def _request_path(self) -> str:
        path = self.path.split("?", 1)[0].rstrip("/") or "/"
        # b57 兼容：老客户端把服务器地址末尾的反引号带进了 URL，
        # 实际请求会变成 /api/public/app-update%60。服务端容忍这一种尾字符，
        # 让仍停留在 b54 的设备也能刷新到新版本并完成更新检查。
        if path.endswith("%60"):
            path = path[:-3].rstrip("/") or "/"
        elif path.endswith("`"):
            path = path[:-1].rstrip("/") or "/"
        return path

    # ---- GET ----
    def do_GET(self) -> None:  # noqa: N802
        try:
            self._route_get()
        except Exception:
            log.exception("GET 处理异常 path=%s", self.path)
            self._send({"ok": False, "error": "server_error"}, 500)

    def _route_get(self) -> None:
        path = self._request_path()
        if mih.route_request(self, "GET", path):
            return
        if self._admin_route("GET", path):
            return
        if path == nh.PREFIX or path.startswith(nh.PREFIX + "/"):
            nh.route_request(self, "GET", path, self.ctx.hub)
            return
        robot = getattr(self.ctx, "robot", None)
        if wrobot is not None and robot is not None and wrobot.route_bind_page(self, robot):
            return
        if wrobot is not None and robot is not None and wrobot.route_request(self, "GET", path, robot):
            return
        if (path == ha.PREFIX or path.startswith(ha.PREFIX + "/")
                or path == ha.PUBLIC_PREFIX or path.startswith(ha.PUBLIC_PREFIX + "/")
                or path == "/s" or path.startswith("/s/")):
            ha.route_request(self, "GET", path, self.ctx.house_store, self.ctx.hub)
            return
        if path == "/api/meter/health":
            tenants = self.ctx.store.load_tenants()
            enabled = sum(1 for t in tenants.values() if isinstance(t, dict) and t.get("enabled"))
            server_version = getattr(asym, "SERVER_VERSION", "")
            self._send({"ok": True, "service": "meter-watch", "time": mw.iso_now(),
                        "tenants": len(tenants), "enabled": enabled,
                        "serverVersion": server_version})
            return
        if path == "/api/meter/config":
            auth = self._require_auth()
            if not auth:
                return
            _, tenant = auth
            keys = list(tenant.get("bark_keys") or [])
            masked = [mw.mask_secret(k) for k in keys]
            self._send({
                "ok": True,
                "enabled": bool(tenant.get("enabled")),
                "device": tenant.get("device", ""),
                "updated_at": tenant.get("updated_at", ""),
                "settings": tenant.get("settings", {}),
                "meters": tenant.get("meters", []),
                "notifyUserBound": bool(tenant.get("notify_user_token")),
                "username": str(tenant.get("username") or tenant.get("name") or ""),
                "role": str(tenant.get("role") or "normal"),
                "barkKeysCount": len(keys),
                "barkKeysMasked": masked,
                # 兼容下划线命名
                "bark_keys_count": len(keys),
                "bark_keys_masked": masked,
            })
            return
        if path == "/api/meter/recharges":
            self._handle_recharges()
            return
        if path == "/api/meter/state":
            auth = self._require_auth()
            if not auth:
                return
            token, tenant = auth
            self._send({"ok": True, **self._snapshot(token, tenant)})
            return
        self._send({"ok": False, "error": "not_found"}, 404)

    def _handle_recharges(self) -> None:
        """App 充值记录只允许读取当前租户授权户号，数据来自后台电表总库。"""
        auth = self._require_auth()
        if not auth:
            return
        _, tenant = auth
        query = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        uid = "".join(ch for ch in str((query.get("uid") or [""])[0] or "") if ch.isdigit())[:6]
        if len(uid) != 6:
            self._send({"ok": False, "error": "bad_uid"}, 400)
            return
        allowed = self._recharge_allowed_uids(tenant)
        if uid not in allowed:
            log.warning("拒绝跨租户读取充值记录 uid=%s", uid)
            self._send({"ok": False, "error": "meter_not_authorized"}, 403)
            return
        library = getattr(self.ctx, "meter_library", None)
        if library is None:
            self._send({"ok": False, "error": "library_unavailable"}, 503)
            return
        try:
            res = library.meter_recharges(uid, limit=200, require_master=False)
        except Exception:
            log.exception("读取总库充值记录异常 uid=%s", uid)
            self._send({"ok": False, "error": "library_error"}, 500)
            return
        if not isinstance(res, dict) or not res.get("ok"):
            error = str((res or {}).get("error") or "recharge_read_failed")
            code = 400 if error == "bad_uid" else 404
            self._send({"ok": False, "error": error}, code)
            return
        # 只下发 App 展示/导出需要的字段，不把推送明细和内部 raw 原文带给客户端。
        rows = [{
            "id": int(item.get("id") or 0),
            "orderNo": str(item.get("orderNo") or ""),
            "amount": float(item.get("amount") or 0.0),
            "paidAt": str(item.get("paidAt") or ""),
            "capturedAt": str(item.get("capturedAt") or ""),
            "source": str(item.get("source") or ""),
            "sourceName": str(item.get("sourceName") or ""),
        } for item in (res.get("rows") or []) if isinstance(item, dict)]
        self._send({
            "ok": True,
            "uid": uid,
            "room": str(res.get("room") or ""),
            "count": int(res.get("count") or len(rows)),
            "amount": float(res.get("amount") or 0.0),
            "firstAt": str(res.get("firstAt") or ""),
            "lastAt": str(res.get("lastAt") or ""),
            "rows": rows,
        })

    def _snapshot(self, token: str, tenant: dict) -> dict:
        doc = self.ctx.store.load_state_doc().get("tenants", {}).get(token, {}) or {}
        mstates = doc.get("meters", {}) if isinstance(doc.get("meters"), dict) else {}
        room_map = {str(m.get("uid")): str(m.get("room") or "")
                    for m in tenant.get("meters") or [] if isinstance(m, dict) and m.get("uid")}
        ordered: list[str] = []
        seen: set[str] = set()
        for m in tenant.get("meters") or []:
            uid = str((m or {}).get("uid") or "")
            if uid and uid not in seen:
                seen.add(uid)
                ordered.append(uid)
        for uid in mstates.keys():
            if uid not in seen:
                seen.add(uid)
                ordered.append(uid)
        meters = []
        for uid in ordered:
            ms = mstates.get(uid, {}) if isinstance(mstates.get(uid), dict) else {}
            history = ms.get("history") if isinstance(ms.get("history"), list) else []
            points: list[dict[str, float]] = []
            for p in history[-200:]:
                if not isinstance(p, dict):
                    continue
                try:
                    points.append({"t": round(float(p.get("t") or 0.0), 3),
                                   "s": round(float(p.get("s") or 0.0), 3),
                                   "l": round(float(p.get("l") or 0.0), 3)})
                except (TypeError, ValueError):
                    continue
            meters.append({
                "uid": uid,
                "room": room_map.get(uid) or str(ms.get("room") or ""),
                "shengyu": float(ms.get("shengyu") or 0.0),
                "leiji": float(ms.get("leiji") or 0.0),
                "zhuangtai": str(ms.get("zhuangtai") or ""),
                "shijian": str(ms.get("shijian") or ""),
                "last_ok_ts": float(ms.get("last_ok_ts") or 0.0),
                # App/后台共用服务器刷新记录（t=时间戳秒，s=剩余，l=累计），最多 200 条。
                "history": points,
            })
        return {
            "server_time": mw.now_ts(),
            "enabled": bool(tenant.get("enabled")),
            "last_round_at": float(doc.get("last_round_at") or 0.0),
            "last_ok_at": float(doc.get("last_ok_at") or 0.0),
            "consecutive_failures": int(doc.get("consecutive_failures") or 0),
            "last_error": str(doc.get("last_error") or ""),
            "meters": meters,
        }

    # ---- POST ----
    def do_POST(self) -> None:  # noqa: N802
        try:
            self._route_post()
        except Exception:
            log.exception("POST 处理异常 path=%s", self.path)
            self._send({"ok": False, "error": "server_error"}, 500)

    def _route_post(self) -> None:
        path = self._request_path()
        if mih.route_request(self, "POST", path):
            return
        if self._admin_route("POST", path):
            return
        if path == nh.PREFIX or path.startswith(nh.PREFIX + "/"):
            nh.route_request(self, "POST", path, self.ctx.hub)
            return
        robot = getattr(self.ctx, "robot", None)
        # 1.8.5 看门狗拉起/唤醒事件：在机器人转发前单独处理（需要 hub 推送）。
        if path == "/api/robot/watchdog/event":
            self._handle_watchdog_event(robot)
            return
        if wrobot is not None and robot is not None and wrobot.route_request(self, "POST", path, robot):
            return
        if (path == ha.PREFIX or path.startswith(ha.PREFIX + "/")
                or path == ha.PUBLIC_PREFIX or path.startswith(ha.PUBLIC_PREFIX + "/")):
            ha.route_request(self, "POST", path, self.ctx.house_store, self.ctx.hub)
            return
        if path == "/api/meter/enroll":
            ip = self._client_ip()
            if self._enroll_rate_limited(ip):
                self._send({"ok": False, "error": "too_many_attempts"}, 429)
                return
            body = self._read_json()
            if body is None:
                self._send({"ok": False, "error": "bad_json"}, 400)
                return
            code = str(body.get("code") or "")
            device = str(body.get("device") or "")
            user_token = str(body.get("userToken") or body.get("user_token") or "")
            username = str(body.get("username") or body.get("name") or "")
            token = self.ctx.store.enroll(code, device, user_token=user_token,
                                          username=username)
            if not token:
                self._enroll_add_fail(ip)
                self._send({"ok": False, "error": "invalid_code"}, 403)
                return
            self._enroll_clear(ip)
            self._send({"ok": True, "token": token, "token_type": "Bearer"})
            return
        if path == "/api/meter/run-now":
            auth = self._require_auth()
            if not auth:
                return
            token, tenant = auth
            # 未开启云端轮询的租户不允许触发（App 按钮也只在开启后展示，服务端兜底）
            if not tenant.get("enabled"):
                self._send({"ok": False, "error": "poll_disabled",
                            "hint": "请先在电表设置开启云端轮询并完成同步"}, 409)
                return
            if not mw.Engine.service_active(tenant):
                self._send({"ok": False, "error": "service_expired",
                            "hint": "服务期限已到，续期后恢复轮询"}, 409)
                return
            now = time.time()
            with CloudHandler._run_now_lock:
                last = CloudHandler._run_now_last.get(token, 0.0)
                if now - last < CloudHandler.RUN_NOW_MIN_INTERVAL_SEC:
                    retry_after = int(CloudHandler.RUN_NOW_MIN_INTERVAL_SEC - (now - last)) + 1
                    self._send({"ok": False, "error": "too_frequent",
                                "retry_after": retry_after}, 429)
                    return
                CloudHandler._run_now_last[token] = now
            # 定向唤醒：只把该租户放入 kick 集合，worker 唤醒分支取出后 run_all(only_token=)
            kick = getattr(self.ctx, "kick_tokens", None)
            kick_lock = getattr(self.ctx, "kick_lock", None)
            scoped = isinstance(kick, set)
            if scoped:
                if kick_lock is not None:
                    with kick_lock:
                        kick.add(token)
                else:
                    kick.add(token)
            wake = getattr(self.ctx, "wake", None)
            if wake is None:
                self._send({"ok": False, "error": "scheduler_unavailable"}, 503)
                return
            wake.set()  # worker wake 分支有 3s 合并防抖，并在后台线程执行，HTTP 立即返回避免 App 超时
            log.info("租户 %s 手动触发立即轮询 meters=%s scoped=%s",
                     mw.mask_secret(token, 6, 4), len(tenant.get("meters") or []), scoped)
            self._send({"ok": True, "queued": True, "scoped": scoped,
                        "note": "服务器约 3 秒后立即查询一轮，完成后更新云端快照，达到阈值或拉闸会推送"})
            return
        if path == "/api/meter/test-push":
            auth = self._require_auth()
            if not auth:
                return
            _, tenant = auth
            user_token = str(tenant.get("notify_user_token") or "")
            if not user_token:
                self._send({"ok": False, "sent": 0, "total": 0,
                            "error": "notify_user_unbound",
                            "note": "请先在 App 的推送通道里登记并绑定 Bark 设备"}, 409)
                return
            if getattr(self.ctx, "hub", None) is None:
                self._send({"ok": False, "sent": 0, "total": 0,
                            "error": "notify_hub_unavailable"}, 503)
                return
            try:
                res = self.ctx.hub.dispatch(
                    user_token, "meter", "test",
                    "公寓管家云端值守测试", "收到此条说明统一推送通道（电表告警）链路正常。")
                total = int(res.get("total") or 0)
                # b65：Bark/企微/微信任一主通道成功即算测试成功；不能只看 Bark 设备数。
                wecom_ok = bool((res.get("wecom") or {}).get("ok"))
                wechat_ok = bool((res.get("wechat") or {}).get("ok"))
                if res.get("ok") or wecom_ok or wechat_ok:
                    via = "bark" if int(res.get("sent") or 0) > 0 else (
                        "wecom" if wecom_ok else "wechat")
                    self._send({"ok": True,
                                "sent": int(res.get("sent") or 0),
                                "total": total,
                                "via": via,
                                "wecom": res.get("wecom") or {},
                                "wechat": res.get("wechat") or {}})
                    return
                if total > 0:
                    self._send({"ok": False, "sent": int(res.get("sent") or 0),
                                "total": total,
                                "error": "delivery_failed",
                                "reason": res.get("reason")})
                    return
                self._send({"ok": False, "sent": 0, "total": 0,
                            "error": "notify_disabled" if res.get("reason") in
                            ("user_disabled", "module_disabled") else "no_device",
                            "reason": res.get("reason")}, 409)
            except Exception:
                log.exception("test-push 通知中心异常")
                self._send({"ok": False, "sent": 0, "total": 0,
                            "error": "notify_hub_error"}, 502)
            return
        self._send({"ok": False, "error": "not_found"}, 404)

    # ---- PUT ----
    def do_PUT(self) -> None:  # noqa: N802
        try:
            self._route_put()
        except Exception:
            log.exception("PUT 处理异常 path=%s", self.path)
            self._send({"ok": False, "error": "server_error"}, 500)

    def _route_put(self) -> None:
        path = self._request_path()
        if self._admin_route("PUT", path):
            return
        if (path == ha.PREFIX or path.startswith(ha.PREFIX + "/")
                or path == ha.PUBLIC_PREFIX or path.startswith(ha.PUBLIC_PREFIX + "/")):
            ha.route_request(self, "PUT", path, self.ctx.house_store, self.ctx.hub)
            return
        if path != "/api/meter/config":
            self._send({"ok": False, "error": "not_found"}, 404)
            return
        auth = self._require_auth()
        if not auth:
            return
        token, _ = auth
        body = self._read_json()
        if body is None:
            self._send({"ok": False, "error": "bad_json_or_too_large"}, 400)
            return
        old_tenant = (self.ctx.store.load_tenants() or {}).get(token) or {}
        old_uids = self._meter_uids(old_tenant)
        tenant = self.ctx.store.upsert_config(token, body)
        if tenant is None:
            self._send({"ok": False, "error": "unauthorized"}, 401)
            return
        new_uids = self._meter_uids(tenant) - old_uids
        wake = getattr(self.ctx, "wake", None)
        if wake is not None and tenant.get("enabled"):
            # 只唤醒调度器重新判断“是否到期”，不在这里强制跑一轮。
            # 否则用户半夜保存一次设置就会立刻触发一次电表查询和推送，
            # 固定 11:00 的租户也会在保存时被提前跑掉。
            wake.set()
        if new_uids and tenant.get("enabled"):
            # 新增电表单独定向查一次：失败会走 run_tenant 内的重试；
            # 低电量首次进入状态时由 evaluate_meter 的边沿逻辑立即推送。
            self._refresh_new_meters(token, new_uids)
        self._send({"ok": True, "enabled": bool(tenant.get("enabled")),
                    "meters": len(tenant.get("meters") or []),
                    "refreshedNew": len(new_uids),
                    "updated_at": tenant.get("updated_at", "")})

    @staticmethod
    def _uids_from_field(value: Any) -> set[str]:
        uids: set[str] = set()
        if isinstance(value, dict):
            # 兼容历史/状态文档中 {uid: meter_state} 的字典形态。
            for key, item in value.items():
                uid = str(key or "").strip()
                if uid:
                    uids.add(uid)
                if isinstance(item, dict) and str(item.get("uid") or "").strip():
                    uids.add(str(item["uid"]).strip())
            return uids
        if isinstance(value, list):
            for item in value:
                if isinstance(item, str):
                    uid = item.strip()
                elif isinstance(item, dict):
                    uid = str(item.get("uid") or "").strip()
                else:
                    uid = ""
                if uid:
                    uids.add(uid)
        return uids

    @classmethod
    def _meter_uids(cls, tenant: dict | None) -> set[str]:
        # 这里只表示参与云端轮询/新增定向查询的电表清单。
        return cls._uids_from_field((tenant or {}).get("meters"))

    @classmethod
    def _recharge_allowed_uids(cls, tenant: dict | None) -> set[str]:
        # 充值导出可能包含“公众号已绑定但未加入轮询清单”的户号；
        # recharge_uids 只用于总库读取授权，不能触发轮询或新增电表查询。
        uids = cls._meter_uids(tenant)
        uids |= cls._uids_from_field((tenant or {}).get("recharge_uids"))
        return uids

    def _refresh_new_meters(self, token: str, uids: set[str]) -> None:
        engine = getattr(self.ctx, "engine", None)
        if engine is None or not uids:
            return

        def run() -> None:
            try:
                engine.run_all(only_token=token, only_uids=set(uids))
            except Exception:
                logging.getLogger("meter-watch").exception(
                    "新增电表即时刷新失败 token=%s", str(token)[:10])

        threading.Thread(target=run, name="meter-new-refresh", daemon=True).start()

    # ---- 越狱看门狗：拉起/唤醒事件上报（1.8.5）----
    WD_FAIL_PUSH_GAP = 600.0   # 同一目标持续失败：10 分钟合并一条推送，本地/落库仍全量
    WD_OK_PUSH_GAP = 120.0     # 同一恢复动作：2 分钟去重，避免多命名空间/多分支重复刷

    def _handle_watchdog_event(self, robot) -> None:
        if robot is None:
            self._send({"ok": False, "error": "robot_unavailable"}, 503)
            return
        auth = self.headers.get("Authorization") or ""
        token = (auth[7:].strip() if auth.startswith("Bearer ")
                 else str(self.headers.get("X-Robot-Token") or "").strip())
        try:
            authed = bool(token) and bool(robot.authorized(token))
        except Exception:
            authed = False
        if not authed:
            self._send({"ok": False, "error": "unauthorized"}, 401,
                       {"WWW-Authenticate": "Bearer"})
            return

        body = self._read_json()
        if body is None:
            self._send({"ok": False, "error": "bad_json"}, 400)
            return

        def clean(key: str, limit: int = 200) -> str:
            return str(body.get(key) or "").strip()[:limit]

        action = clean("action", 40) or "unknown"
        result = clean("result", 20).lower() or "unknown"
        if result not in ("ok", "fail", "info"):
            result = "info"
        bundle = clean("bundle", 120) or "unknown"
        reason = clean("reason", 300)
        build = clean("build", 40)
        device = clean("device", 120)
        try:
            age = int(float(body.get("age")))
        except Exception:
            age = -1
        try:
            pid = int(float(body.get("pid")))
        except Exception:
            pid = 0
        dry = bool(body.get("dry_run"))

        now = time.time()
        try:
            client_ip = self._client_ip()
        except Exception:
            client_ip = ""
        evt = {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "epoch": int(now),
            "bundle": bundle,
            "action": action,
            "result": result,
            "reason": reason,
            "age": age,
            "pid": pid,
            "build": build,
            "device": device,
            "ip": client_ip,
        }

        # 每次动作都全量落库（jsonl），与是否推送/是否被节流无关。
        try:
            events_path = Path(self.ctx.store.home) / "watchdog_events.jsonl"
            with open(events_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(evt, ensure_ascii=False) + "\n")
            try:
                os.chmod(events_path, 0o600)
            except Exception:
                pass
        except Exception:
            log.exception("看门狗事件落库失败")

        # 推送节流状态（进程内即可；重启后最多重新发一条，可接受）。
        lock = getattr(CloudHandler, "_wd_push_lock", None)
        if lock is None:
            lock = threading.Lock()
            CloudHandler._wd_push_lock = lock
            CloudHandler._wd_last_push = {}
        push = False
        if not dry:
            gap = self.WD_FAIL_PUSH_GAP if result == "fail" else self.WD_OK_PUSH_GAP
            key = f"{bundle}|{action}|{result}"
            with lock:
                last = float(CloudHandler._wd_last_push.get(key, 0.0))
                if now - last >= gap:
                    CloudHandler._wd_last_push[key] = now
                    push = True

        pushed = False
        route = ""
        if push:
            hub = getattr(self.ctx, "hub", None)
            if hub is None:
                self._send({"ok": True, "stored": True, "pushed": False,
                            "reason": "hub_unavailable"})
                return
            action_cn = {
                "sigcont": "唤醒挂起的微信",
                "launch": "拉起微信",
                "launch_multi": "拉起微信（多实例）",
                "restart": "重启微信",
            }.get(action, action)
            reason_cn = {
                "launcher_failed": "系统打开接口和内置拉起器都没能拉起微信（可能未安装或签名异常）",
                "sigcont_no_recover": "唤醒后心跳仍未恢复",
                "kill_launch_failed": "结束无响应进程后重新拉起失败",
                "multi_launch_ok": "多开且进程不精确，仅拉起、未强杀",
            }.get(reason, reason)
            if result == "fail":
                title = "⚠️ 看门狗拉起微信失败"
                lines = [f"目标：{bundle}", f"动作：{action_cn}",
                         f"原因：{reason_cn or '未知'}"]
                if age >= 0:
                    lines.append(f"心跳中断：约 {age} 秒")
                if pid:
                    lines.append(f"原 PID：{pid}")
                event_type = "watchdog_fail"
            else:
                title = "✅ 看门狗已恢复微信运行"
                lines = [f"目标：{bundle}", f"动作：{action_cn}"]
                # 成功时 reason 多为内部代码，不直接堆给管理员；仅多开等特殊语义补充。
                if action == "launch_multi" and reason_cn:
                    lines.append(str(reason_cn))
                if age >= 0:
                    lines.append(f"心跳中断：约 {age} 秒")
                if pid:
                    lines.append(f"PID：{pid}")
                event_type = "watchdog_recover"
            if build:
                lines.append(f"看门狗版本：{build}")
            lines.append(f"时间：{evt['ts']}")
            try:
                res = hub.system_notice(
                    title, "\n".join(lines), event=event_type,
                    data={"kind": "watchdog", **evt})
                pushed = bool(res.get("ok"))
                route = str(res.get("route") or res.get("target") or "")
                if pushed:
                    log.warning("看门狗事件通知已发 action=%s result=%s route=%s",
                                action, result, route)
                else:
                    log.warning("看门狗事件通知发送失败：%s",
                                res.get("error") or res)
            except Exception:
                log.exception("看门狗事件通知异常")

        self._send({"ok": True, "stored": True, "pushed": pushed,
                    "pushSkipped": bool(not push and not dry), "route": route})

    # ---- 非常用方法：统一 JSON，避免 BaseHTTPRequestHandler 对未实现方法回裸 HTML 501（客户端解不出错误码，只会显示“服务器错误 HTTP 501”）----
    def do_DELETE(self) -> None:  # noqa: N802
        self._route_nonstandard("DELETE")

    def do_PATCH(self) -> None:  # noqa: N802
        self._route_nonstandard("PATCH")

    def do_OPTIONS(self) -> None:  # noqa: N802
        # 原生 App 不发 CORS 预检；这里兜底返回 Allow，避免默认 501
        self.send_response(204)
        self.send_header("Allow", "GET, POST, PUT, DELETE, PATCH, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _route_nonstandard(self, method: str) -> None:
        try:
            path = self._request_path()
            if self._admin_route(method, path):
                return
            if path == nh.PREFIX or path.startswith(nh.PREFIX + "/"):
                hub = getattr(self.ctx, "hub", None)
                if hub is None:
                    self._send({"ok": False, "error": "hub_unavailable"}, 503)
                    return
                # hub 对不支持的方法/子路径会回 JSON 401/405/404，保证客户端可解码
                nh.route_request(self, method, path, hub)
                return
            if path == ha.PREFIX or path.startswith(ha.PREFIX + "/"):
                ha.route_request(self, method, path, self.ctx.house_store, self.ctx.hub)
                return
            self._send({"ok": False, "error": "method_not_allowed"}, 405,
                       extra_headers={"Allow": "GET, POST, PUT, DELETE, OPTIONS"})
        except Exception:
            log.exception("%s 处理异常 path=%s", method, self.path)
            self._send({"ok": False, "error": "server_error"}, 500)


# ---------------------------------------------------------------------------
# 常驻入口：HTTP 线程 + 值守主线程
# ---------------------------------------------------------------------------

def _robot_fmt_age(sec: Any) -> str:
    """把秒数转成“x 分钟 / x 小时 x 分”的人话；0 或异常返回空串。"""
    try:
        sec = int(float(sec or 0))
    except (TypeError, ValueError):
        return ""
    if sec <= 0:
        return ""
    if sec < 3600:
        return f"{max(1, sec // 60)} 分钟"
    return f"{sec // 3600} 小时 {(sec % 3600) // 60} 分"


def _robot_fmt_duration(sec: Any) -> str:
    """掉线/恢复通知使用秒级口径，避免 60 秒被四舍五入成 0 分钟。"""
    try:
        sec = max(0, int(float(sec or 0)))
    except (TypeError, ValueError):
        return "0 秒"
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        minutes, rem = divmod(sec, 60)
        return f"{minutes} 分 {rem} 秒" if rem else f"{minutes} 分钟"
    hours, rem = divmod(sec, 3600)
    minutes, rem = divmod(rem, 60)
    return f"{hours} 小时 {minutes} 分 {rem} 秒"


def _robot_backlog_lines(q: dict) -> list[str]:
    """掉线/恢复通知里的队列积压明细；没有积压时返回空列表，避免刷屏。"""
    if not isinstance(q, dict):
        return []
    lines: list[str] = []
    pending_only = int(q.get("pendingOnly") if q.get("pendingOnly") is not None
                       else q.get("pending") or 0)
    claimed = int(q.get("claimed") or 0)
    if pending_only or claimed:
        lines.append(f"待发消息：{pending_only + claimed} 条"
                     f"（等待手机领取 {pending_only}、已领取待确认 {claimed}）")
    wait_old = _robot_fmt_age(q.get("oldestPendingAgeSec"))
    if wait_old:
        lines.append(f"最老一条等待领取：{wait_old}")
    claim_old = _robot_fmt_age(q.get("oldestClaimedAgeSec"))
    if claim_old:
        lines.append(f"领取后最久未确认：{claim_old}")
    dead = int(q.get("deadLettered") or 0)
    overflow = int(q.get("overflowDropped") or 0)
    if dead or overflow:
        lines.append(f"死信/溢出留底：{dead} 条"
                     + (f"、硬顶溢出 {overflow} 条" if overflow else ""))
    return lines


def _robot_offline_watch(hub: Any, robot: Any, interval: int = 3,
                         max_cycles: int = 0) -> None:
    """机器人掉线看门狗：走系统通知订阅主/备，不再依赖旧 alertTouser 开关。

    判定：插件每 3 秒拉一次队列；距离上一次握手超过 offlineAfterSec（默认 60 秒，
    允许 60–3600 秒）即判定掉线。看门狗每 3 秒采样一次，达到阈值后的下一轮立即通知。
    掉线和恢复都按“系统通知 → 机器人掉线/恢复”的接收人发送；持续掉线最多
    每 30 分钟提醒一次，旧 wecom.offlineAlert/alertTouser 只作为兼容兜底。
    """
    state = {"offline": False, "last_alert": 0.0, "boot": time.time(),
             "last_no_target_log": 0.0, "offline_since": 0.0,
             # 告警发送失败时只按短间隔重试，不再和成功一样死等 30 分钟。
             "last_alert_failed": False,
             "last_recovery_alert": 0.0, "recovery_failed": False,
             "recovered_at": 0.0}
    cycles = 0
    while True:
        cycles += 1
        time.sleep(max(1, int(interval)))
        if max_cycles and cycles > max_cycles:
            break
        try:
            # 两个时间都从后台云端配置读（改完 20 秒内生效，不用重启）：
            #   unclaimedFallbackSec：入队多久没人领就撤销并转备选；
            #   offlineAfterSec：多久没拉算掉线（发通知用）。
            cfg: dict[str, Any] = {}
            try:
                if robot is not None and getattr(robot, "config_store", None) is not None:
                    cfg = robot.config_store.data() or {}
            except Exception:
                cfg = {}
            try:
                ttl = int(cfg.get("unclaimedFallbackSec") or 20)
            except Exception:
                ttl = 20
            ttl = max(20, min(ttl, 3600))
            offline_sec = normalize_offline_after_sec(
                cfg.get("offlineAfterSec"), ROBOT_OFFLINE_DEFAULT_SEC)
            # 阈值启动或被后台修改后在日志留一条实际生效值，避免再出现
            # “通知文案写 3 分钟、判定却按 15 分钟”的双口径问题。
            if state.get("logged_threshold") != offline_sec:
                log.warning("机器人掉线判定阈值已生效：%s 秒（云端 offlineAfterSec）",
                            offline_sec)
                state["logged_threshold"] = offline_sec
            if state.get("logged_ttl") != ttl:
                log.warning("机器人消息转备选时限已生效：%s 秒（云端 unclaimedFallbackSec）",
                            ttl)
                state["logged_ttl"] = ttl
            try:
                hub.fallback_unclaimed_robot_events(ttl=ttl)
            except Exception:
                log.exception("机器人队列超时兜底异常")
            if robot is None:
                continue
            info = hub.robot_info()
            if info.get("enabled") is False:
                state["offline"] = False
                continue
            q = info.get("queue") or {}
            if not q.get("tokenConfigured"):
                state["offline"] = False
                continue
            age = int(q.get("pullAgeSec", -1))
            # 阈值直接用后台云端配置（上面每轮已读），和后台展示的“在线”口径保持一致。
            threshold = offline_sec
            online = bool(info.get("online"))
            # 服务刚启动、队列里还没有任何拉取记录时给 3 分钟宽限，
            # 避免升级重启后马上误报“从未拉取”。
            if age < 0 and time.time() - state["boot"] < 180:
                continue
            if online:
                # 掉线恢复也要通知一次；只在真的发过掉线告警后触发，避免启动时误报。
                if state["offline"]:
                    now = time.time()
                    # 恢复通知发送失败时按 2 分钟重试，成功后才清掉线状态。
                    if state.get("recovery_failed") and \
                            now - float(state.get("last_recovery_alert") or 0) < 120:
                        continue
                    if not state.get("recovered_at"):
                        state["recovered_at"] = now
                    recovered_at = float(state.get("recovered_at") or now)
                    downtime = max(0, int(recovered_at - float(state.get("offline_since") or recovered_at)))
                    down_text = _robot_fmt_duration(downtime)
                    last_at = str(q.get("lastPullAt") or "")
                    stamp = time.strftime("%Y-%m-%d %H:%M:%S")
                    backlog = _robot_backlog_lines(q)
                    body_lines = [
                        "机器人已恢复在线，队列已重新开始拉取。",
                        f"掉线持续：{down_text}",
                        f"最近拉取：{last_at or '刚刚'}",
                    ]
                    body_lines.extend(backlog)
                    body_lines.append(f"时间：{stamp}")
                    res = hub.wecom_admin_alert(
                        "公寓管家 · 微信机器人已恢复",
                        "\n".join(body_lines),
                        event="robot_online")
                    state["last_recovery_alert"] = now
                    if res.get("ok"):
                        log.warning("机器人恢复通知已发：route=%s downtime=%ss",
                                    res.get("route") or res.get("target") or "", downtime)
                        state["offline"] = False
                        state["offline_since"] = 0.0
                        state["recovery_failed"] = False
                        state["recovered_at"] = 0.0
                    else:
                        # 保留 offline，下轮在线时按短间隔重试恢复通知。
                        state["recovery_failed"] = True
                        log.warning("机器人恢复通知发送失败，120 秒后重试：%s",
                                    res.get("error") or res)
                continue
            now = time.time()
            # 阈值已按“距离上一次握手”计算，且默认 60 秒；达到后下一轮采样立即通知。
            if state["offline"]:
                # 上一条掉线告警发送失败：2 分钟短重试；已成功则维持 30 分钟提醒。
                gap = 120 if state.get("last_alert_failed") else 1800
                if now - state["last_alert"] < gap:
                    continue
            last_at = str(q.get("lastPullAt") or "")
            if age < 0:
                age_text = f"从未拉取（阈值 {threshold} 秒）"
            else:
                age_text = (f"已 {_robot_fmt_duration(age)}没有拉取"
                            f"（阈值 {threshold} 秒）")
            stamp = time.strftime("%Y-%m-%d %H:%M:%S")
            body_lines = [f"机器人{age_text}。",
                          f"最近拉取：{last_at or '从未拉取'}"]
            body_lines.extend(_robot_backlog_lines(q))
            body_lines.append(f"时间：{stamp}")
            res = hub.wecom_admin_alert(
                "公寓管家 · 微信机器人掉线",
                "\n".join(body_lines))
            # 即使这次没有可达接收人，也要记住已掉线，恢复后才能补发恢复通知。
            if not state["offline"]:
                state["offline"] = True
                state["offline_since"] = now
                state["recovered_at"] = 0.0
            state["last_alert"] = now
            state["last_alert_failed"] = not bool(res.get("ok"))
            if res.get("ok"):
                log.warning("机器人掉线通知已发：route=%s age=%s",
                            res.get("route") or res.get("target") or "", age)
            else:
                log.warning("机器人掉线通知发送失败，120 秒后重试：%s",
                            res.get("error") or res)
        except Exception:
            log.exception("机器人掉线看门狗异常")


def serve(store: mw.Store, engine: mw.Engine) -> int:
    svc = store.svc
    host = str(svc.get("listen_host") or "0.0.0.0")
    port = int(svc.get("listen_port") or 8082)

    # 统一推送中心：同进程挂载 /api/notify/*，notify.json 与租户文件同目录（600）；
    # config 直接复用 meter service.json 的 enroll_code / bark_base，测试期不新增端口与配置文件
    hub = nh.HubRuntime(str(store.home / "notify.json"), config=svc)
    engine.hub = hub

    # 微信机器人队列：插件拉取 /api/robot/pull，Bark/企微主链路不变。
    # token 只从 service.json 的 robot_token 或环境变量读取，不写死进代码。
    robot = None
    if wrobot is not None:
        # 机器人不再使用固定 robot_token；短码换一只 read_registry 里的 robot 作用域令牌。
        # 固定 token 只作为旧版兼容入口，生产 service.json 已清空。
        robot_token = str(os.environ.get("ROBOT_TOKEN") or "").strip()
        try:
            code_provider = (lambda: rreg.get_code(store.home))
        except Exception:
            code_provider = None

        def _robot_verify(token: str) -> bool:
            try:
                ok = rreg.verify_token(store.home, token, "robot")
                # 每次拉取都记录最近使用，后台才能分清哪只令牌真的在用。
                if ok:
                    rreg.touch_token(store.home, token)
                return ok
            except Exception:
                return False

        def _robot_issue(device: str) -> str:
            # 同一台机器人重复换码复用原令牌，不再每次生成一条新记录。
            record = rreg.issue_token(store.home, device or "微信推送机器人",
                                      ("robot",), reuse_existing=True)
            return str(record.get("token") or "")

        robot_codes = [] if code_provider is not None else [
            str(svc.get("robot_enroll_code") or "9823").strip()]
        # 微信好友 -> 通知用户绑定关系；链接令牌只识别微信，绑定码用后台 8 位码。
        def _robot_bind_code() -> str:
            state = rbind.code_state(store.svc, save=store.save_service)
            return str(state.get("robotBindCode") or "")

        def _bind_user_lookup(username: str) -> list[dict[str, str]]:
            want = str(username or "").strip().lower()
            if not want:
                return []
            d = hub.store.doc()
            users = d.get("users") if isinstance(d.get("users"), dict) else {}
            out: list[dict[str, str]] = []
            for token, user in users.items():
                if not isinstance(user, dict):
                    continue
                name = str(user.get("username") or user.get("name") or "").strip()
                if name.lower() == want:
                    out.append({"token": str(token), "username": name})
            return out

        bindings = wrobot.RobotBindings(str(store.home / "robot_bindings.json"),
                                        user_lookup=_bind_user_lookup,
                                        code_provider=_robot_bind_code)
        robot = wrobot.RobotQueue(str(store.home / "robot_queue.json"), token=robot_token,
                                  codes=robot_codes, code_provider=code_provider,
                                  token_verifier=_robot_verify, token_issuer=_robot_issue)
        robot.bindings = bindings
        hub.robot_queue = robot
        try:
            hub.robot_cloud_cfg = getattr(robot, "config_store", None)
        except Exception:
            pass
        # 测试消息必须带明确群目标，群 id 直接取推送中心配置的房源播报群。
        robot.group_provider = (lambda: hub._robot_house_group())
        threading.Thread(target=_robot_offline_watch, args=(hub, robot),
                         daemon=True, name="robot-offline-watch").start()

    # 麻将战绩：只读 matches.jsonl，新局/整场结束写入同一个机器人队列。
    # 默认读本机 /opt/jianli-majiang/ledger；可用 MAHJONG_LEDGER_DIR 覆盖，不写麻将目录。
    mahjong = None
    if robot is not None and mjwatch is not None:
        ledger_dir = os.environ.get("MAHJONG_LEDGER_DIR", "/opt/jianli-majiang/ledger")
        mahjong = mjwatch.MahjongWatcher(
            ledger_dir, robot,
            store.home / "mahjong.json", store.home / "mahjong_state.json",
            poll_sec=float(os.environ.get("MAHJONG_POLL_SEC", "2") or 2))
        mahjong.start()
    engine.robot = robot

    # b55：Bark 首绑自动使用 App 已绑定服务器的租户持久令牌。
    # 令牌本身就是账号级凭据；服务端只把它当作“这个租户已在本服务器接入”的证明，
    # 不把租户令牌存进通知档案，也不在日志里明文打印。
    _tenant_link_lock = threading.Lock()

    def _tenant_token_ok(raw: str) -> bool:
        token = str(raw or "").strip()
        if not token:
            return False
        tenant = store.load_tenants().get(token)
        return isinstance(tenant, dict)

    def _tenant_notify_token(raw: str) -> str | None:
        token = str(raw or "").strip()
        if not token:
            return None
        tenant = store.load_tenants().get(token)
        if not isinstance(tenant, dict):
            return None
        mapped = str(tenant.get("notify_user_token") or "").strip()
        return mapped or None

    def _link_tenant_notify(tenant_token: str, notify_token: str) -> None:
        if not tenant_token or not notify_token:
            return
        with _tenant_link_lock:
            tenants = store.load_tenants()
            tenant = tenants.get(tenant_token)
            if not isinstance(tenant, dict):
                return
            tenant["notify_user_token"] = str(notify_token).strip()[:128]
            tenant["updated_at"] = mw.iso_now()
            store.save_tenants(tenants)
            mw.log.info("通知用户已回写租户 tenant=%s notify=%s",
                        mw.mask_secret(tenant_token, 6, 4),
                        mw.mask_secret(notify_token, 6, 4))

    hub.tenant_token_checker = _tenant_token_ok
    hub.tenant_notify_token = _tenant_notify_token
    hub.tenant_linker = _link_tenant_notify

    # 房源板块：SQLite 权威库。全新架构用独立空库 house_v2.db + media_v2/，
    # 不承接旧 house.db 存量（历史数据由用户后续自行导入迁移）；可用 HOUSE_DB 覆盖。
    house_db = str(store.home / os.environ.get("HOUSE_DB", "house_v2.db"))
    house_media = str(store.home / os.environ.get("HOUSE_MEDIA_DIR", "media_v2"))
    house_backup = str(store.home / os.environ.get("HOUSE_BACKUP_DIR", "backups_v2"))
    house_store = hs.HouseStore(house_db, media_root=house_media,
                                backup_root=house_backup)

    # 管理后台：鉴权会话 + 服务器看板 + 电表值守 + 房源管理，复用现有 store/hub/house_store
    admin_auth = aauth.AdminAuth(store.home)
    admin_sys = asym.SystemBoard(store.home / asym.AUDIT_FILE,
                                     store.home / asym.TRAFFIC_FILE)
    admin_sys.record("system", "start", "meter-watch", "后台服务启动")
    # 电表总库：1782 块表 + 机器人上报的充值记录 + 按登记关系定向推送。
    # 推送复用 notify-hub 的现有通道规则（channels=None），不新增通道。
    meter_library = mlib.MeterLibrary(store.home / "meter_library.db", store, hub)
    # 空房检测 worker 独立为 empty-house-worker.service：后台更新/重启 meter-watch
    # 不会中断进行中的任务；只有整台服务器重启才会重启 worker。
    empty_scanner = ehouse.EmptyHouseScanner(store.home, store, meter_library, run_worker=False)
    admin_meter = amet.MeterConsole(store, hub, library=meter_library, empty=empty_scanner)
    if robot is not None:
        robot.recharge_reporter = meter_library.report
        robot.recharge_heartbeat = lambda body: meter_library.heartbeat(body)
        # 机器人云端配置 + 插件/看门狗日志归集（纯落盘，不参与消息收发裁决）。
        try:
            import robot_telemetry as rtel
            robot.config_store = rtel.RobotConfigStore(
                store.home / "robot_cloud_config.json")
            # config_store 在 serve 前半段才创建，需回填给 hub 的启动期快照，
            # 否则 hub.robot_cloud_cfg 会一直停留在 None（阈值只能走兜底）。
            try:
                hub.robot_cloud_cfg = robot.config_store
            except Exception:
                pass
            try:
                _retain_days = int(
                    robot.config_store.data().get("log", {}).get("retainDays") or 14)
            except Exception:
                _retain_days = 14
            robot.log_store = rtel.RobotLogStore(
                store.home / "robot_logs", retain_days=_retain_days)
        except Exception:
            mw.log.exception("机器人配置/日志存储初始化失败（不影响收发）")
    admin_house = ahou.HouseConsole(house_store, hub)
    admin_push = apush.PushConsole(hub, admin_meter)

    def _notify_empty_report(title: str, body: str, event: str = "empty_report") -> None:
        try:
            tokens = hub.admin_tokens()
        except Exception:
            tokens = []
        for token in tokens:
            try:
                hub.send_admin_custom(token, None, title, body)
            except Exception:
                mw.log.exception("空房检测通知管理员失败 token=%s", mw.mask_secret(token, 4, 3))
    empty_scanner.notify_admins = _notify_empty_report
    import admin_files as afiles
    admin_files = afiles.FileConsole(store.home)
    import admin_backup as abackup
    admin_backup = abackup.BackupConsole(house_store)
    admin_readonly = aread.ReadOnlyConsole(house_store)
    admin_mahjong = amah.MahjongConsole(mahjong)
    admin_robot_commands = arobotcmd.RobotCommandConsole(store.home)
    ipban = None
    if ipban_mod is not None:
        try:
            ipban = ipban_mod.IpBanStore(store.home)
        except Exception:
            mw.log.exception("IP 封禁状态库初始化失败")
            ipban = None
    if robot is not None:
        robot.mahjong_setter = admin_mahjong.set_group
        robot.mahjong_tester = admin_mahjong.test
        robot.mahjong_getter = lambda: str((mahjong.config or {}).get("groupId") or "") if mahjong else ""
        robot.house_group_getter = lambda: hub._robot_house_group()
        robot.house_group_detail_getter = lambda: hub._robot_house_group_detail()

        def _set_house_group(group: str, source: str = "plugin", name: str = "") -> dict:
            # 群名随插件抓群一起落库；统一入口负责 ID 校验、换群清旧名和更新时间。
            return hub.set_robot_house_group(group, name=name, source=source)

        robot.house_group_setter = _set_house_group
        if mjquery is not None:
            ledger_dir = os.environ.get("MAHJONG_LEDGER_DIR", "/opt/jianli-majiang/ledger")
            mq = mjquery.MahjongQuery(ledger_dir, mahjong, command_home=store.home)
            robot.mahjong_query = mq.answer
            mj_admin_query = mq
        else:
            mj_admin_query = None
    admin_ctx = types.SimpleNamespace(auth=admin_auth, sys=admin_sys,
                                       meter=admin_meter, house=admin_house,
                                       push=admin_push, backup=admin_backup,
                                       files=admin_files,
                                       readonly=admin_readonly, mahjong=admin_mahjong,
                                       robot_commands=admin_robot_commands, hub=hub,
                                       empty=empty_scanner, robot=robot, ipban=ipban)
    if robot is not None and radmin is not None:
        robot.command_handler = radmin.RobotAdmin(
            hub, house_admin=admin_house, meter_admin=admin_meter,
            mahjong=mj_admin_query, ipban=ipban,
            audit_writer=lambda actor, action, target, detail, context=None:
                admin_sys.record(actor, action, target, detail, context=context),
        ).handle

    # 房源板块准入优先于推送中心：house_access=False 的用户不接收 house 通知。
    # 同一 notify_user_token 可能有多台设备/租户，任一租户关闭即按关闭处理。
    def _notify_module_access(user_token: str, module: str) -> bool:
        if module != "house":
            return True
        matched = False
        for tenant in store.load_tenants().values():
            if not isinstance(tenant, dict):
                continue
            if str(tenant.get("notify_user_token") or "") != str(user_token or ""):
                continue
            matched = True
            if tenant.get("house_access", True) is False:
                return False
        return matched

    hub.access_checker = _notify_module_access

    httpd = ThreadingHTTPServer((host, port), CloudHandler)
    httpd.daemon_threads = True
    wake = threading.Event()
    stop = threading.Event()
    httpd.ctx = types.SimpleNamespace(store=store, engine=engine, wake=wake, hub=hub,
                                      house_store=house_store, admin=admin_ctx, robot=robot,
                                      meter_library=meter_library,
                                      kick_lock=threading.Lock(), kick_tokens=set())

    server_thread = threading.Thread(target=httpd.serve_forever,
                                     kwargs={"poll_interval": 0.5}, daemon=True)
    server_thread.start()
    mw.log.info("meter-watch 同步 API 监听 http://%s:%s（探针 /api/meter/health）", host, port)
    mw.log.info("统一推送中心已挂载：/api/notify/health（数据 %s）", store.home / "notify.json")
    mw.log.info("首次接入码 enroll_code=%s（明文存于 %s，勿提交公开仓库）",
                mw.mask_secret(str(svc.get("enroll_code") or ""), 4, 4), store.service_path)

    import signal

    def _handle_stop(signum, _frame) -> None:
        mw.log.info("收到信号 %s，准备停止 meter-watch…", signum)
        stop.set()
        wake.set()

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    # 常驻 worker 以固定细粒度 tick 唤醒：定时分支只跑“按各自间隔到期”的租户（间隔由 App 下发并随
    # tenants.json 每轮热加载，改间隔无需重启服务）；App 保存配置只唤醒“到期检查”，不再强制跑一轮；
    # 只有 App 的“立即轮询”会通过 kick_tokens 定向强制跑。
    tick_seconds = max(15, min(300, int(svc.get("scheduler_tick_seconds") or 30)))
    try:
        # 启动也只跑到期的租户：固定 11:00 的租户在凌晨重启时不能补跑。
        engine.run_all(startup=True, only_due=True)
    except Exception:
        mw.log.exception("启动首轮值守异常（不影响同步 API）")
    try:
        hub.run_due_reminders()
        ha.ops_tick(house_store, hub)
    except Exception:
        mw.log.exception("启动首轮待办提醒/运维任务异常")

    while not stop.is_set():
        awakened = wake.wait(timeout=tick_seconds)
        if stop.is_set():
            break
        if awakened:
            wake.clear()
            time.sleep(3)   # 合并 App 连续保存（设置+清单可能分多次 PUT）与 run-now 连点
            try:
                # run-now 定向触发：窗口内收集到的租户逐个只跑自己；普通配置保存唤醒（集合为空）仍全量一轮
                kick_tokens: set[str] = set()
                kick_lock = getattr(httpd.ctx, "kick_lock", None)
                kick_set = getattr(httpd.ctx, "kick_tokens", None)
                if isinstance(kick_set, set):
                    if kick_lock is not None:
                        with kick_lock:
                            kick_tokens |= kick_set
                            kick_set.clear()
                    else:
                        kick_tokens |= kick_set
                        kick_set.clear()
                if kick_tokens:
                    for kick_token in kick_tokens:
                        engine.run_all(startup=False, only_token=kick_token)
                else:
                    # 普通配置保存/同步只触发“到期检查”，不再强制全量跑。
                    engine.run_all(startup=False, only_due=True)
            except Exception:
                mw.log.exception("唤醒值守轮询异常，下一轮重试")
            try:
                hub.run_due_reminders()
            except Exception:
                mw.log.exception("唤醒轮待办提醒扫描异常")
        else:
            try:
                engine.run_all(startup=False, only_due=True)
                ha.deliver_pending(house_store, hub)  # 兜底：异步投递失败的 outbox 下轮补发
                ha.ops_tick(house_store, hub)        # 磁盘余量 / 每日服务器库备份 / 失败告警
                hub.run_due_reminders()
            except Exception:
                mw.log.exception("值守调度异常，下一 tick 重试")

    try:
        empty_scanner.close()
        httpd.shutdown()
        httpd.server_close()
    except Exception:
        pass
    mw.log.info("meter-watch 已停止")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="公寓管家电表云端值守 API 服务")
    default_home = __import__("os").environ.get(
        "METER_WATCH_HOME", str(__import__("pathlib").Path(__file__).resolve().parent))
    parser.add_argument("--config-dir", default=default_home)
    parser.add_argument("--dry-run", action="store_true", help="Bark 只记录不实际发送")
    args = parser.parse_args(argv)

    store = mw.Store(args.config_dir)
    engine = mw.Engine(store, dry_run=args.dry_run)
    return serve(store, engine)


if __name__ == "__main__":
    raise SystemExit(main())
