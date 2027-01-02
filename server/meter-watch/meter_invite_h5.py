#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""邀请制电表 H5 开通与受限管理入口。

第一期边界：
- 业务使用者是房东/电表值守人；系统 tenant 只表示一个电表查询身份隔离账户，不是租客。
- 一个一次性邀请码对应一个电表公众号查询身份（openId/queryLink），其下可挂多块表。
- 邀请码 7 天未使用失效；开通后的服务期可选 1/3/6/12 个月或永久。
- 管理链接使用独立 HMAC 令牌，吊销管理链接只递增 manage_version，不改租户 token。
- 外部房东账户固定 role=single、house_access=false，通知偏好只开放 meter。
- 企微绑定优先使用一次性消息绑定码；手动 UserID 仅作为兜底。
- 移除电表只移除本地轮询清单，不调用第三方平台解绑接口。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

import meter_watch as mw
import meter_accounts as macc

INVITE_TTL_SEC = 7 * 24 * 3600
ACTIVATION_CLAIM_SEC = 10 * 60
MANAGE_TOKEN_TYP = "meter_mgr_v1"
OAUTH_TOKEN_TYP = "meter_wecom_oauth_v1"
OAUTH_STATE_SEC = 10 * 60
WECOM_CLAIM_TYP = "meter_wecom_claim_v1"
WECOM_CLAIM_SEC = 30 * 60
# 企微消息指令回链接时，内部回调拿到的 Host 可能是 127.0.0.1，需使用公网入口拼链接。
DEFAULT_PUBLIC_BASE_URL = "http://114.132.200.210"
# 域名备案、HTTPS 和企业微信授权域名未验收前，页面只开放手动填写 UserID。
WECOM_OAUTH_ENABLED = False
CODE_PREFIX = "MI"
BIND_CODE_PREFIX = "BD"
BIND_CODE_TTL_SEC = 10 * 60
MANUAL_RUN_MIN_INTERVAL_SEC = 10.0
_manual_run_lock = threading.Lock()
_manual_run_last: dict[str, float] = {}
BIND_CODE_MAX_ATTEMPTS = 5
MAX_EVENTS_PER_TENANT = 500
PUBLIC_RATE_WINDOW_SEC = 10 * 60
PUBLIC_RATE_LIMIT = 120
PUBLIC_ACTIVATE_RATE_LIMIT = 60
MANAGE_LINK_COMMANDS = {
    "我的电表", "电表管理", "管理电表", "电表链接", "管理链接", "管理地址",
    "我的管理链接", "电表管理链接", "电表管理地址", "电表入口",
}
ONBOARD_COMMANDS = {
    "开通", "开通电表", "电表开通", "开通值守", "开通电表值守", "电表值守开通",
    "我要开通电表", "申请开通电表", "绑定", "绑定微信", "微信绑定",
}
DIRECT_METER_COMMAND_RE = re.compile(r"^(?:直接查|查电表)\s*(?P<arg>.+)$")
WECOM_ACCESS_DENIED_REPLY = (
    "你还没有接入电表服务，暂时不能查询或管理电表。\n"
    "请先发送「开通」获取开通地址；已开通但更换过微信，请联系管理员重新绑定。"
)
METER_UID_RE = re.compile(r"(?<!\d)(\d{6})(?!\d)")

SERVICE_PERIODS: dict[str, dict[str, Any]] = {
    "1m": {"label": "1个月", "days": 30},
    "3m": {"label": "3个月", "days": 90},
    "6m": {"label": "6个月", "days": 180},
    "12m": {"label": "12个月", "days": 365},
    "permanent": {"label": "永久", "days": 0},
}

# 邀请开通/管理页允许外部房东修改的轮询设置白名单。
DEFAULT_SETTINGS = {
    "lowThreshold": 30.0,
    "pollMode": mw.POLL_MODE_INTERVAL,
    "pollIntervalSeconds": mw.DEFAULT_TENANT_POLL_SECONDS,
    "fixedPollTime": "08:00",
    "lowAlertEnabled": True,
}


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts if ts is not None else _now()))


class SlidingWindowLimiter:
    """单机内存滑动窗口限流；服务重启后计数清空，足以挡住突发尝试。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, list[float]] = {}

    def allow(self, key: str, limit: int, window_sec: float,
              now: float | None = None) -> bool:
        key = str(key or "")[:240]
        if not key or limit <= 0:
            return True
        current = float(now if now is not None else _now())
        with self._lock:
            arr = [ts for ts in self._buckets.get(key, []) if current - ts < window_sec]
            if len(arr) >= limit:
                self._buckets[key] = arr
                return False
            arr.append(current)
            self._buckets[key] = arr
            return True

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


public_limiter = SlidingWindowLimiter()


def _client_ip(handler: Any) -> str:
    client = getattr(handler, "client_address", None)
    if isinstance(client, (tuple, list)) and client:
        return str(client[0])[:64]
    return "unknown"


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64url_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _clean_query_link(value: str) -> str:
    text = str(value or "").strip()
    if len(text) > 2000:
        text = text[:2000]
    return text


def _mask_link(value: str) -> str:
    text = str(value or "")
    if not text:
        return ""
    if "openId=" in text:
        return re.sub(r"(openId=)([^&#]+)", lambda m: m.group(1) + mw.mask_secret(m.group(2), 4, 4), text)
    return mw.mask_secret(text, 12, 6)


_AUTO_METER_NAME_RE = re.compile(r"^meter_[0-9a-f]{8}$", re.IGNORECASE)
_GENERIC_METER_NAMES = {"电表房东", "电表用户"}


def _clean_display_name(value: Any) -> str:
    return " ".join(str(value or "").split())[:40]


def _is_auto_meter_name(value: str) -> bool:
    return bool(_AUTO_METER_NAME_RE.fullmatch(value or ""))


def resolve_meter_display_name(*groups: dict[str, Any] | None) -> str:
    """从企微昵称、开通备注、租户名中选一个可展示名称，跳过 meter_xxx 内部账号。"""
    preferred_keys = ("nickname", "customerName", "username", "name")
    for key in preferred_keys:
        for group in groups:
            if not isinstance(group, dict):
                continue
            name = _clean_display_name(group.get(key))
            if (name and not _is_auto_meter_name(name)
                    and name not in _GENERIC_METER_NAMES):
                return name
    for key in ("customerName", "username", "name"):
        for group in groups:
            if not isinstance(group, dict):
                continue
            name = _clean_display_name(group.get(key))
            if name and not _is_auto_meter_name(name):
                return name
    return ""


def internal_relay_token() -> str:
    """读取企微中继与电表 H5 之间的本机共享密钥；不写入日志或页面。"""
    env_token = str(os.environ.get("WECOM_SETUP_TOKEN") or "").strip()
    if env_token:
        return env_token
    try:
        import notify_hub as nh  # 同机部署时复用通知中心的 600 环境文件读取逻辑。
        return str(nh.wecom_setup_token() or "").strip()
    except Exception:
        return ""


def valid_internal_relay_token(supplied: str) -> bool:
    expected = internal_relay_token()
    supplied = str(supplied or "").strip()
    return bool(expected and supplied and hmac.compare_digest(expected, supplied))


class MeterEventLog:
    """每租户最多保留 500 条轻量轮询/操作事件，供 H5 排查。"""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self._lock = threading.RLock()

    def _doc(self) -> dict[str, Any]:
        doc = mw.read_json_file(self.path, {"tenants": {}})
        if not isinstance(doc, dict) or not isinstance(doc.get("tenants"), dict):
            return {"tenants": {}}
        return doc

    def add(self, token: str, event_type: str, ok: bool = True,
            meter_count: int = 0, message: str = "") -> None:
        token = str(token or "").strip()
        if not token:
            return
        with self._lock:
            doc = self._doc()
            rows = doc["tenants"].setdefault(token, [])
            if not isinstance(rows, list):
                rows = []
            rows.append({
                "ts": _iso(),
                "epoch": int(_now()),
                "type": str(event_type or "event")[:40],
                "ok": bool(ok),
                "meterCount": int(meter_count or 0),
                "message": str(message or "")[:500],
            })
            doc["tenants"][token] = rows[-MAX_EVENTS_PER_TENANT:]
            mw.atomic_write_json(self.path, doc)

    def list(self, token: str, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._doc().get("tenants", {}).get(str(token or ""), [])
            if not isinstance(rows, list):
                return []
            try:
                limit = max(1, min(int(limit or 100), MAX_EVENTS_PER_TENANT))
            except (TypeError, ValueError):
                limit = 100
            return [r for r in rows[-limit:] if isinstance(r, dict)][::-1]

    def delete_tenant(self, token: str) -> bool:
        token = str(token or "").strip()
        if not token:
            return False
        with self._lock:
            doc = self._doc()
            tenants = doc.get("tenants")
            if not isinstance(tenants, dict) or token not in tenants:
                return False
            del tenants[token]
            mw.atomic_write_json(self.path, doc)
            return True


class InviteStore:
    def __init__(self, home: str | Path, event_log: MeterEventLog | None = None):
        self.home = Path(home)
        self.path = self.home / "meter_invites.json"
        self.secret_path = self.home / "meter_invite_secret"
        self.events = event_log or MeterEventLog(self.home / "meter_events.json")
        self._lock = threading.RLock()
        self._secret = self._load_secret()

    def _load_secret(self) -> bytes:
        self.home.mkdir(parents=True, exist_ok=True)
        try:
            raw = self.secret_path.read_text(encoding="utf-8").strip()
            if raw:
                # atomic_write_json 会把字符串写成 JSON 引号形式；兼容旧版本
                # 直接写入的纯文本密钥，不能把外层引号当成密钥的一部分。
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, str) and parsed.strip():
                        raw = parsed.strip()
                except (json.JSONDecodeError, ValueError):
                    pass
                return raw.encode("utf-8")
        except FileNotFoundError:
            pass
        except OSError:
            pass
        raw = secrets.token_urlsafe(48)
        mw.atomic_write_json(self.secret_path, raw, mode=0o600)
        try:
            self.secret_path.chmod(0o600)
        except OSError:
            pass
        return raw.encode("utf-8")

    def _doc(self) -> dict[str, Any]:
        doc = mw.read_json_file(self.path, {"version": 1, "invites": {}})
        if not isinstance(doc, dict) or not isinstance(doc.get("invites"), dict):
            return {"version": 1, "invites": {}}
        if not isinstance(doc.get("consumedClaims"), dict):
            doc["consumedClaims"] = {}
        return doc

    def _save(self, doc: dict[str, Any]) -> None:
        mw.atomic_write_json(self.path, doc, mode=0o600)

    def _code_hash(self, code: str) -> str:
        return hmac.new(self._secret, str(code or "").strip().upper().encode("utf-8"),
                        hashlib.sha256).hexdigest()

    def _identity_hash(self, value: str) -> str:
        return hmac.new(self._secret, ("meter-identity:" + str(value or "").strip()).encode("utf-8"),
                        hashlib.sha256).hexdigest()

    @staticmethod
    def normalize_code(code: str) -> str:
        text = re.sub(r"[^A-Za-z0-9]", "", str(code or "").upper())
        if text.startswith(CODE_PREFIX):
            text = text[len(CODE_PREFIX):]
        # 展示格式 MI-XXXX-XXXX-XXXX；去掉分隔符后 12 位。
        if len(text) == 12:
            return f"{CODE_PREFIX}-{text[:4]}-{text[4:8]}-{text[8:]}"
        return str(code or "").strip().upper()

    def _sign(self, payload: dict[str, Any]) -> str:
        body = _b64url_encode(json.dumps(payload, ensure_ascii=False,
                                        separators=(",", ":")).encode("utf-8"))
        sig = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
        return body + "." + _b64url_encode(sig)

    def verify_manage_token(self, token: str) -> dict[str, Any] | None:
        try:
            body, sig = str(token or "").split(".", 1)
            expected = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
            if not hmac.compare_digest(_b64url_encode(expected), sig):
                return None
            payload = json.loads(_b64url_decode(body).decode("utf-8"))
            if payload.get("typ") != MANAGE_TOKEN_TYP or not payload.get("iid"):
                return None
            rec = self.get(str(payload["iid"]))
            if not rec or int(rec.get("manageVersion") or 0) != int(payload.get("ver") or 0):
                return None
            if rec.get("manageRevoked") is True:
                return None
            payload["rec"] = rec
            return payload
        except Exception:
            return None

    def manage_token_for(self, invite_id: str) -> str:
        rec = self.get(invite_id)
        if not rec:
            raise KeyError("invite_not_found")
        return self._sign({
            "typ": MANAGE_TOKEN_TYP,
            "iid": invite_id,
            "ver": int(rec.get("manageVersion") or 0),
            "iat": int(_now()),
        })

    def oauth_state_for(self, invite_id: str, purpose: str) -> str:
        rec = self.get(invite_id)
        if not rec:
            raise KeyError("invite_not_found")
        return self._sign({
            "typ": OAUTH_TOKEN_TYP,
            "iid": invite_id,
            "pur": str(purpose or ""),
            "ver": int(rec.get("manageVersion") or 0),
            "iat": int(_now()),
            "exp": int(_now()) + OAUTH_STATE_SEC,
            "nonce": secrets.token_hex(8),
        })

    def verify_oauth_state(self, token: str, purpose: str) -> dict[str, Any] | None:
        try:
            body, sig = str(token or "").split(".", 1)
            expected = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
            if not hmac.compare_digest(_b64url_encode(expected), sig):
                return None
            payload = json.loads(_b64url_decode(body).decode("utf-8"))
            if payload.get("typ") != OAUTH_TOKEN_TYP or payload.get("pur") != purpose:
                return None
            if int(payload.get("exp") or 0) < int(_now()) or not payload.get("iid"):
                return None
            rec = self.get(str(payload["iid"]))
            if not rec or int(rec.get("manageVersion") or 0) != int(payload.get("ver") or 0):
                return None
            if purpose == "manage":
                if rec.get("manageRevoked") is True or str(rec.get("status") or "") != "consumed":
                    return None
            elif purpose == "activate":
                if self.effective_status(rec) not in ("unused", "activating"):
                    return None
            else:
                return None
            payload["rec"] = rec
            return payload
        except Exception:
            return None

    def wecom_claim_for(self, user_id: str, user_name: str = "") -> str:
        """聊天“开通”指令生成的短期身份凭证。

        它不是邀请码，也不授予服务期；只在房东打开开通页并输入有效邀请码后，
        把消息回调里已经验证过的企微 UserID 挂到该邀请上，省掉 BD 指令。
        """
        user_id = str(user_id or "").strip()[:128]
        if not user_id:
            raise ValueError("missing_user_id")
        return self._sign({
            "typ": WECOM_CLAIM_TYP,
            "jti": secrets.token_hex(12),
            "uid": user_id,
            "name": str(user_name or "").strip()[:40],
            "exp": int(_now()) + WECOM_CLAIM_SEC,
        })

    @staticmethod
    def _claim_id(payload: dict[str, Any], body: str = "") -> str:
        jti = str((payload or {}).get("jti") or "").strip()
        if jti:
            return "jti:" + jti[:80]
        # 兼容升级前已经发出、仍在 30 分钟有效期内的旧 claim。
        digest = hashlib.sha256(str(body or "").encode("utf-8")).hexdigest()
        return "legacy:" + digest

    def _purge_consumed_claims_locked(self, doc: dict[str, Any], now: float) -> None:
        rows = doc.get("consumedClaims")
        if not isinstance(rows, dict):
            doc["consumedClaims"] = {}
            return
        expired = [key for key, exp in rows.items()
                   if not isinstance(exp, (int, float)) or float(exp) < now]
        for key in expired:
            rows.pop(key, None)

    def is_claim_consumed(self, claim_id: str) -> bool:
        claim_id = str(claim_id or "").strip()
        if not claim_id:
            return False
        with self._lock:
            doc = self._doc()
            self._purge_consumed_claims_locked(doc, _now())
            return claim_id in (doc.get("consumedClaims") or {})

    def consume_claim(self, claim_id: str, expires_at: float = 0) -> None:
        claim_id = str(claim_id or "").strip()
        if not claim_id:
            return
        with self._lock:
            doc = self._doc()
            now = _now()
            self._purge_consumed_claims_locked(doc, now)
            rows = doc.setdefault("consumedClaims", {})
            # 已过期 claim 不需要长期留痕；正常 claim 最多保留到原过期时间后 1 小时。
            rows[claim_id] = float(expires_at or (now + WECOM_CLAIM_SEC)) + 3600
            self._save(doc)

    def verify_wecom_claim(self, token: str) -> dict[str, Any] | None:
        try:
            body, sig = str(token or "").split(".", 1)
            expected = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
            if not hmac.compare_digest(_b64url_encode(expected), sig):
                return None
            payload = json.loads(_b64url_decode(body).decode("utf-8"))
            if payload.get("typ") != WECOM_CLAIM_TYP or not payload.get("uid"):
                return None
            if int(payload.get("exp") or 0) < int(_now()):
                return None
            claim_id = self._claim_id(payload, body)
            if self.is_claim_consumed(claim_id):
                return None
            payload["cid"] = claim_id
            return payload
        except Exception:
            return None

    def attach_pending_wecom(self, invite_id: str, user_id: str,
                             user_name: str = "", claim_id: str | None = None) -> dict[str, Any] | None:
        user_id = str(user_id or "").strip()[:128]
        if not user_id:
            return None
        user_name = str(user_name or "").strip()[:40]
        claim_value = None if claim_id is None else str(claim_id or "").strip()[:160]

        def change(r: dict[str, Any]) -> None:
            if self.effective_status(r) in ("unused", "activating"):
                r["pendingWecomUserId"] = user_id
                r["pendingWecomUserName"] = user_name
                r["pendingWecomAt"] = _iso()
                if claim_value is not None:
                    r["pendingWecomClaimId"] = claim_value
        return self._mutate(invite_id, change)

    @staticmethod
    def normalize_bind_code(value: str) -> str:
        digits = re.sub(r"\D", "", str(value or ""))
        return digits[-8:] if len(digits) >= 8 else ""

    @staticmethod
    def parse_bind_message(content: str) -> str:
        text = str(content or "").strip()
        if not text or len(text) > 200:
            return ""
        match = re.search(
            r"(?:BD|绑定码?|绑定指令)\s*[:：]?\s*(\d{8})(?!\d)",
            text,
            flags=re.IGNORECASE,
        )
        if match:
            return match.group(1)
        # 兼容房东只发送 8 位数字；纯数字消息长度必须恰好，避免误抓房号/户号。
        compact = re.sub(r"\s+", "", text)
        if re.fullmatch(r"\d{8}", compact):
            return compact
        return ""

    def _bind_code_hash(self, code: str) -> str:
        return hmac.new(
            self._secret,
            ("meter-wecom-bind:" + str(code or "").strip()).encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()

    @staticmethod
    def _ticket_active(ticket: dict[str, Any], now: float | None = None) -> bool:
        if str(ticket.get("status") or "") != "issued":
            return False
        return float(ticket.get("expiresEpoch") or 0) > (now if now is not None else _now())

    def issue_bind_ticket(self, invite_id: str, purpose: str,
                          manage_version: int | None = None) -> tuple[dict[str, Any], str]:
        purpose = "manage" if purpose == "manage" else "activate"
        rec = self.get(invite_id)
        if not rec:
            raise KeyError("invite_not_found")
        if purpose == "activate":
            if self.effective_status(rec) not in ("unused", "activating"):
                raise ValueError("invite_unavailable")
            version = 0
        else:
            if str(rec.get("status") or "") != "consumed" or rec.get("manageRevoked") is True:
                raise ValueError("manage_unavailable")
            version = int(manage_version if manage_version is not None
                          else rec.get("manageVersion") or 0)
            if version != int(rec.get("manageVersion") or 0):
                raise ValueError("manage_version_changed")

        code = f"{secrets.randbelow(10 ** 8):08d}"
        now = _now()
        ticket = {
            "id": "wbt_" + secrets.token_hex(10),
            "purpose": purpose,
            "codeHash": self._bind_code_hash(code),
            "status": "issued",
            "manageVersion": version,
            "createdAt": _iso(now),
            "createdEpoch": now,
            "expiresAt": _iso(now + BIND_CODE_TTL_SEC),
            "expiresEpoch": now + BIND_CODE_TTL_SEC,
            "attempts": 0,
            "msgId": "",
            "boundUserId": "",
            "usedAt": "",
        }

        def change(r: dict[str, Any]) -> None:
            rows = r.setdefault("wecomBindTickets", [])
            if not isinstance(rows, list):
                rows = []
            for old in rows:
                if isinstance(old, dict) and old.get("purpose") == purpose and self._ticket_active(old):
                    old["status"] = "superseded"
            rows.append(ticket)
            # 只保留最近 20 条票据，避免长期运行后邀请文件无限增长。
            r["wecomBindTickets"] = rows[-20:]

        updated = self._mutate(invite_id, change)
        if not updated:
            raise KeyError("invite_not_found")
        return ticket, code

    def latest_bind_ticket(self, rec: dict[str, Any], purpose: str) -> dict[str, Any] | None:
        purpose = "manage" if purpose == "manage" else "activate"
        version = int(rec.get("manageVersion") or 0) if purpose == "manage" else 0
        rows = rec.get("wecomBindTickets")
        if not isinstance(rows, list):
            return None
        candidates = [t for t in rows if isinstance(t, dict) and t.get("purpose") == purpose
                       and (purpose == "activate" or int(t.get("manageVersion") or 0) == version)]
        if not candidates:
            return None
        ticket = dict(candidates[-1])
        if ticket.get("status") == "issued" and not self._ticket_active(ticket):
            ticket["status"] = "expired"
        return ticket

    def consume_bind_code(self, code: str, user_id: str, msg_id: str = "",
                          now: float | None = None, user_name: str = "") -> tuple[dict[str, Any] | None,
                                                               dict[str, Any] | None, str, bool]:
        """原子消费绑定码。返回 rec、ticket、错误码、是否为企微重试幂等命中。"""
        code = self.normalize_bind_code(code)
        user_id = str(user_id or "").strip()[:128]
        user_name = str(user_name or "").strip()[:40]
        msg_id = str(msg_id or "").strip()[:128]
        if not code or not user_id:
            return None, None, "invalid_message", False
        digest = self._bind_code_hash(code)
        current = now if now is not None else _now()

        with self._lock:
            doc = self._doc()
            for invite_id, raw_rec in doc.get("invites", {}).items():
                if not isinstance(raw_rec, dict):
                    continue
                rows = raw_rec.get("wecomBindTickets")
                if not isinstance(rows, list):
                    continue
                for ticket in rows:
                    if not isinstance(ticket, dict) or not hmac.compare_digest(
                            str(ticket.get("codeHash") or ""), digest):
                        continue
                    if msg_id and str(ticket.get("msgId") or "") == msg_id and ticket.get("status") == "used":
                        return dict(raw_rec), dict(ticket), "", True

                    purpose = str(ticket.get("purpose") or "activate")
                    if ticket.get("status") == "used":
                        return dict(raw_rec), dict(ticket), "code_used", False
                    if ticket.get("status") != "issued":
                        return dict(raw_rec), dict(ticket), "code_unavailable", False
                    if float(ticket.get("expiresEpoch") or 0) <= current:
                        ticket["status"] = "expired"
                        self._save(doc)
                        return dict(raw_rec), dict(ticket), "code_expired", False

                    if purpose == "activate":
                        if self.effective_status(raw_rec) not in ("unused", "activating"):
                            ticket["status"] = "revoked"
                            self._save(doc)
                            return dict(raw_rec), dict(ticket), "invite_unavailable", False
                    else:
                        if (str(raw_rec.get("status") or "") != "consumed"
                                or raw_rec.get("manageRevoked") is True
                                or int(ticket.get("manageVersion") or 0)
                                != int(raw_rec.get("manageVersion") or 0)):
                            ticket["status"] = "revoked"
                            self._save(doc)
                            return dict(raw_rec), dict(ticket), "manage_unavailable", False

                    ticket["status"] = "used"
                    ticket["boundUserId"] = user_id
                    if user_name:
                        ticket["boundUserName"] = user_name
                    ticket["msgId"] = msg_id
                    ticket["usedAt"] = _iso(current)
                    ticket["usedEpoch"] = int(current)
                    raw_rec["wecomBindTickets"] = rows
                    doc["invites"][invite_id] = raw_rec
                    self._save(doc)
                    return dict(raw_rec), dict(ticket), "", False
        return None, None, "invalid_code", False

    def create_invite(self, customer_name: str, service_period: str,
                     settings: dict[str, Any] | None = None,
                     operator: str = "admin") -> tuple[dict[str, Any], str]:
        period = SERVICE_PERIODS.get(str(service_period or "1m")) or SERVICE_PERIODS["1m"]
        cfg = dict(DEFAULT_SETTINGS)
        if isinstance(settings, dict):
            try:
                cfg["lowThreshold"] = max(1.0, min(9999.0, float(
                    settings.get("lowThreshold", cfg["lowThreshold"]))))
            except (TypeError, ValueError):
                pass
            mode = str(settings.get("pollMode") or cfg["pollMode"])
            cfg["pollMode"] = mode if mode in (mw.POLL_MODE_INTERVAL, mw.POLL_MODE_FIXED) else mw.POLL_MODE_INTERVAL
            try:
                interval = int(float(settings.get("pollIntervalSeconds", cfg["pollIntervalSeconds"])))
            except (TypeError, ValueError):
                interval = mw.DEFAULT_TENANT_POLL_SECONDS
            cfg["pollIntervalSeconds"] = max(mw.MIN_TENANT_POLL_SECONDS,
                                             min(mw.MAX_TENANT_POLL_SECONDS, interval))
            fixed = mw.parse_fixed_time(settings.get("fixedPollTime"))
            cfg["fixedPollTime"] = mw.normalize_fixed_time(
                settings.get("fixedPollTime") if fixed else cfg["fixedPollTime"])
            if "lowAlertEnabled" in settings:
                cfg["lowAlertEnabled"] = bool(settings.get("lowAlertEnabled"))

        raw = secrets.token_hex(6).upper()
        code = f"{CODE_PREFIX}-{raw[:4]}-{raw[4:8]}-{raw[8:]}"
        invite_id = "inv_" + secrets.token_hex(12)
        ts = _now()
        rec = {
            "id": invite_id,
            "codeHash": self._code_hash(code),
            # 管理员明确要求可再次复制邀请链接；运行时文件以 0600 保存，不写入 Git。
            "codePlain": code,
            "codeHint": code[-4:],
            "customerName": str(customer_name or "").strip()[:40],
            "servicePeriod": period["label"],
            "serviceDays": int(period["days"]),
            "settings": cfg,
            "status": "unused",  # unused / activating / consumed / revoked / expired
            "createdAt": _iso(ts),
            "createdEpoch": ts,
            "expiresAt": _iso(ts + INVITE_TTL_SEC),
            "expiresEpoch": ts + INVITE_TTL_SEC,
            "consumedAt": "",
            "consumedEpoch": 0,
            "activationId": "",
            "activationExpiresEpoch": 0,
            "tenantToken": "",
            "notifyToken": "",
            "manageVersion": 1,
            "manageRevoked": False,
            "adminStopped": False,
            "serviceExpiresAt": 0,
            "renewedFrom": "",
            "renewals": [],
            "createdBy": str(operator or "admin")[:60],
        }
        with self._lock:
            doc = self._doc()
            doc["invites"][invite_id] = rec
            self._save(doc)
        return self.public_invite(rec), code

    def create_legacy_consumed(self, tenant_token: str, *, customer_name: str = "",
                               meter_count: int = 0, admin_stopped: bool = False,
                               service_expires_at: float = 0.0,
                               created_at_iso: str = "", created_epoch: float = 0.0,
                               operator: str = "admin-sync") -> dict[str, Any]:
        """为早期直接建档、没有邀请码的存量租户补一条 consumed 邀请锚点。

        注册制的账号/会话/后台开号都以邀请记录为租户锚点；这里只挂现有
        tenantToken，不重新建档、不改电表/轮询/推送。无邀请码、不能用于开通，
        幂等去重由 InviteService.sync_tenant_invites 按 tenantToken 负责。
        """
        ts = float(created_epoch or _now())
        invite_id = "inv_" + secrets.token_hex(12)
        rec = {
            "id": invite_id,
            "codeHash": "",
            "codePlain": "",
            "codeHint": "",
            "customerName": str(customer_name or "").strip()[:40],
            "servicePeriod": "存量租户",
            "serviceDays": 0,
            "settings": dict(DEFAULT_SETTINGS),
            "status": "consumed",
            "createdAt": str(created_at_iso or _iso(ts)),
            "createdEpoch": ts,
            "expiresAt": "",
            "expiresEpoch": 0,
            "consumedAt": _iso(ts),
            "consumedEpoch": int(ts),
            "activationId": "",
            "activationExpiresEpoch": 0,
            "tenantToken": str(tenant_token or ""),
            "notifyToken": "",
            "pendingTenantToken": "",
            "pendingNotifyToken": "",
            "manageVersion": 1,
            "manageRevoked": False,
            "adminStopped": bool(admin_stopped),
            "serviceExpiresAt": float(service_expires_at or 0),
            "renewedFrom": "",
            "renewals": [],
            "createdBy": str(operator or "admin-sync")[:60],
            "legacy": True,
            "legacyReason": "tenant_without_invite",
            "meterCount": int(meter_count or 0),
        }
        with self._lock:
            doc = self._doc()
            doc["invites"][invite_id] = rec
            self._save(doc)
        return dict(rec)

    def get(self, invite_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._doc().get("invites", {}).get(str(invite_id or ""))
            return dict(rec) if isinstance(rec, dict) else None

    def _mutate(self, invite_id: str, fn) -> dict[str, Any] | None:
        with self._lock:
            doc = self._doc()
            rec = doc["invites"].get(str(invite_id or ""))
            if not isinstance(rec, dict):
                return None
            fn(rec)
            doc["invites"][invite_id] = rec
            self._save(doc)
            return dict(rec)

    def find_by_code(self, code: str) -> dict[str, Any] | None:
        code = self.normalize_code(code)
        if not code:
            return None
        digest = self._code_hash(code)
        with self._lock:
            for rec in self._doc().get("invites", {}).values():
                if isinstance(rec, dict) and hmac.compare_digest(str(rec.get("codeHash") or ""), digest):
                    return dict(rec)
        return None

    def effective_status(self, rec: dict[str, Any]) -> str:
        status = str(rec.get("status") or "unused")
        if status in ("consumed", "revoked"):
            return status
        if status == "activating" and float(rec.get("activationExpiresEpoch") or 0) > _now():
            return "activating"
        if float(rec.get("expiresEpoch") or 0) <= _now():
            return "expired"
        return "unused" if status != "activating" else "expired"

    def begin_activation(self, code: str, activation_id: str) -> tuple[dict[str, Any] | None, str | None]:
        rec = self.find_by_code(code)
        if not rec:
            return None, "invalid_code"
        status = self.effective_status(rec)
        if status == "expired":
            return None, "code_expired"
        if status == "revoked":
            return None, "code_revoked"
        if status == "consumed":
            if str(rec.get("activationId") or "") == activation_id:
                return rec, None
            return None, "code_used"
        if status == "activating":
            if str(rec.get("activationId") or "") == activation_id:
                return rec, None
            return None, "activation_in_progress"

        def change(r: dict[str, Any]) -> None:
            r["status"] = "activating"
            r["activationId"] = activation_id
            r["activationExpiresEpoch"] = _now() + ACTIVATION_CLAIM_SEC

        updated = self._mutate(rec["id"], change)
        return updated, None

    def fail_activation(self, invite_id: str, activation_id: str) -> None:
        def change(r: dict[str, Any]) -> None:
            if (str(r.get("activationId") or "") == activation_id
                    and str(r.get("status") or "") == "activating"):
                # 保留 pendingTenantToken：房东重试时复用已建档租户，避免一次失败产生多个账户。
                r["status"] = "unused"
                r["activationId"] = ""
                r["activationExpiresEpoch"] = 0
        self._mutate(invite_id, change)

    def attach_activation_tenant(self, invite_id: str, activation_id: str,
                                 tenant_token: str, notify_token: str = "") -> None:
        def change(r: dict[str, Any]) -> None:
            if str(r.get("activationId") or "") == activation_id:
                r["pendingTenantToken"] = tenant_token
                if notify_token:
                    r["pendingNotifyToken"] = notify_token
        self._mutate(invite_id, change)

    def complete_activation(self, invite_id: str, activation_id: str,
                            tenant_token: str, notify_token: str,
                            service_expires_at: float,
                            open_id: str = "", meter_count: int = 0,
                            claim_id: str = "", claim_expires_at: float = 0) -> dict[str, Any] | None:
        claim_to_consume = str(claim_id or "").strip()

        def change(r: dict[str, Any]) -> None:
            nonlocal claim_to_consume
            if not claim_to_consume:
                claim_to_consume = str(r.get("pendingWecomClaimId") or "")
            r["status"] = "consumed"
            r["consumedAt"] = _iso()
            r["consumedEpoch"] = int(_now())
            r["tenantToken"] = tenant_token
            r["notifyToken"] = notify_token
            r["pendingTenantToken"] = ""
            r["pendingNotifyToken"] = ""
            r["pendingWecomUserId"] = ""
            r["pendingWecomUserName"] = ""
            r["pendingWecomAt"] = ""
            r["pendingWecomClaimId"] = ""
            r["serviceExpiresAt"] = float(service_expires_at or 0)
            r["activationExpiresEpoch"] = 0
            if open_id:
                r["openIdHash"] = self._identity_hash(open_id)
                r["openIdMasked"] = mw.mask_secret(str(open_id), 4, 4)
                r["meterCount"] = int(meter_count or 0)
        updated = self._mutate(invite_id, change)
        if updated and claim_to_consume:
            self.consume_claim(claim_to_consume, claim_expires_at)
        return updated

    def revoke_unused(self, invite_id: str) -> dict[str, Any] | None:
        def change(r: dict[str, Any]) -> None:
            if str(r.get("status") or "") in ("unused", "activating", "expired"):
                r["status"] = "revoked"
                r["revokedAt"] = _iso()
        return self._mutate(invite_id, change)

    def delete_invite(self, invite_id: str) -> bool:
        with self._lock:
            doc = self._doc()
            if invite_id not in doc.get("invites", {}):
                return False
            del doc["invites"][invite_id]
            self._save(doc)
            return True

    def regenerate_code(self, invite_id: str) -> tuple[dict[str, Any] | None, str | None]:
        rec = self.get(invite_id)
        if not rec:
            return None, None
        if str(rec.get("status") or "") == "consumed":
            return None, None
        raw = secrets.token_hex(6).upper()
        code = f"{CODE_PREFIX}-{raw[:4]}-{raw[4:8]}-{raw[8:]}"
        ts = _now()

        def change(r: dict[str, Any]) -> None:
            r["codeHash"] = self._code_hash(code)
            r["codePlain"] = code
            r["codeHint"] = code[-4:]
            r["status"] = "unused"
            r["createdAt"] = _iso(ts)
            r["createdEpoch"] = ts
            r["expiresAt"] = _iso(ts + INVITE_TTL_SEC)
            r["expiresEpoch"] = ts + INVITE_TTL_SEC
            r["activationId"] = ""
            r["activationExpiresEpoch"] = 0
            r["revokedAt"] = ""
            r["pendingWecomUserId"] = ""
            r["pendingWecomUserName"] = ""
            r["pendingWecomAt"] = ""
            r["pendingWecomClaimId"] = ""
            for ticket in r.get("wecomBindTickets") or []:
                if isinstance(ticket, dict) and ticket.get("purpose") == "activate" \
                        and ticket.get("status") == "issued":
                    ticket["status"] = "superseded"

        updated = self._mutate(invite_id, change)
        return updated, code

    def revoke_manage_link(self, invite_id: str) -> dict[str, Any] | None:
        def change(r: dict[str, Any]) -> None:
            r["manageVersion"] = int(r.get("manageVersion") or 1) + 1
            r["manageRevoked"] = True
            r["manageRevokedAt"] = _iso()
        return self._mutate(invite_id, change)

    def issue_manage_link(self, invite_id: str) -> str:
        """生成新管理链接：解除吊销并递增版本，使旧链接同时失效。"""
        rec = self.get(invite_id)
        if not rec:
            raise KeyError("invite_not_found")

        def change(r: dict[str, Any]) -> None:
            r["manageRevoked"] = False
            r["manageVersion"] = int(r.get("manageVersion") or 1) + 1
            r["manageIssuedAt"] = _iso()

        updated = self._mutate(invite_id, change)
        return self._sign({
            "typ": MANAGE_TOKEN_TYP,
            "iid": invite_id,
            "ver": int((updated or {}).get("manageVersion") or 1),
            "iat": int(_now()),
        })

    def restore_manage_link(self, invite_id: str) -> dict[str, Any] | None:
        def change(r: dict[str, Any]) -> None:
            r["manageRevoked"] = False
            r["manageVersion"] = int(r.get("manageVersion") or 1) + 1
        return self._mutate(invite_id, change)

    def set_admin_stopped(self, invite_id: str, stopped: bool) -> dict[str, Any] | None:
        def change(r: dict[str, Any]) -> None:
            r["adminStopped"] = bool(stopped)
        return self._mutate(invite_id, change)

    def redeem_renewal(self, old_invite_id: str, renewal_code: str,
                      tenant_open_id: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str | None]:
        old = self.get(old_invite_id)
        if not old or str(old.get("status") or "") != "consumed":
            return None, None, "invite_not_found"
        renewal = self.find_by_code(renewal_code)
        if not renewal:
            return None, None, "invalid_renewal_code"
        if renewal["id"] == old["id"]:
            return None, None, "same_invite"
        status = self.effective_status(renewal)
        if status != "unused":
            return None, None, {"expired": "renewal_expired", "revoked": "renewal_revoked",
                                "consumed": "renewal_used"}.get(status, "renewal_unavailable")
        # 新码必须仍属于同一电表查询身份；openId 由服务端从已绑定租户读取，不信前端回传。
        if not tenant_open_id:
            return None, None, "missing_open_id"

        activation_id = "renew_" + secrets.token_hex(10)
        claimed, err = self.begin_activation(renewal_code, activation_id)
        if err:
            return None, None, err
        days = int(claimed.get("serviceDays") or 0)
        current = float(old.get("serviceExpiresAt") or 0)
        base = max(_now(), current) if current > 0 else _now()
        new_expires = 0 if days == 0 else base + days * 86400

        def consume_new(r: dict[str, Any]) -> None:
            r["status"] = "consumed"
            r["consumedAt"] = _iso()
            r["consumedEpoch"] = int(_now())
            r["activationId"] = activation_id
            r["tenantToken"] = old.get("tenantToken", "")
            r["notifyToken"] = old.get("notifyToken", "")
            r["serviceExpiresAt"] = new_expires
            r["renewedFrom"] = old["id"]
            r["openIdHash"] = old.get("openIdHash", "")
            r["openIdMasked"] = old.get("openIdMasked", "")
            r["meterCount"] = old.get("meterCount", 0)

        updated_new = self._mutate(claimed["id"], consume_new)

        def update_old(r: dict[str, Any]) -> None:
            r["serviceExpiresAt"] = new_expires
            r["adminStopped"] = False
            r["renewals"].append({
                "inviteId": claimed["id"],
                "period": claimed.get("servicePeriod"),
                "at": _iso(),
                "expiresAt": _iso(new_expires) if new_expires else "永久",
            })
        updated_old = self._mutate(old_invite_id, update_old)
        return updated_old, updated_new, None

    def list_admin(self) -> list[dict[str, Any]]:
        return [self.public_invite(rec) for rec in self.list_raw_admin()]

    def list_raw_admin(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(rec) for rec in self._doc().get("invites", {}).values()
                    if isinstance(rec, dict)]
        rows.sort(key=lambda x: x.get("createdEpoch") or 0, reverse=True)
        return rows

    def public_invite(self, rec: dict[str, Any]) -> dict[str, Any]:
        expires = float(rec.get("serviceExpiresAt") or 0)
        return {
            "id": rec.get("id"),
            "codeHint": rec.get("codeHint"),
            "customerName": rec.get("customerName"),
            "servicePeriod": rec.get("servicePeriod"),
            "serviceDays": rec.get("serviceDays"),
            "status": self.effective_status(rec),
            "createdAt": rec.get("createdAt"),
            "inviteExpiresAt": rec.get("expiresAt"),
            "consumedAt": rec.get("consumedAt"),
            "serviceExpiresAt": _iso(expires) if expires else ("永久" if rec.get("status") == "consumed" else ""),
            "serviceExpiresEpoch": expires,
            "adminStopped": bool(rec.get("adminStopped")),
            "manageRevoked": bool(rec.get("manageRevoked")),
            "legacy": bool(rec.get("legacy")),
            "manageTokenAvailable": str(rec.get("status") or "") == "consumed",
            "tenantTokenMasked": mw.mask_secret(str(rec.get("tenantToken") or ""), 6, 4),
            "notifyTokenMasked": mw.mask_secret(str(rec.get("notifyToken") or ""), 6, 4),
            "openIdMasked": rec.get("openIdMasked", ""),
            "meterCount": int(rec.get("meterCount") or 0),
            "settings": rec.get("settings") if isinstance(rec.get("settings"), dict) else {},
            "renewedFrom": rec.get("renewedFrom", ""),
        }


def _normalize_wecom_command(text: str) -> str:
    text = re.sub(r"\s+", "", str(text or ""))
    return text.strip("，。.!！?？~～")


WECOM_COMMAND_DEFS: list[dict[str, Any]] = [
    {
        "id": "onboard", "title": "开通电表值守", "scene": "新房东接入",
        "description": "返回 30 分钟有效的微信身份识别开通链接；已开通账号发送该词时返回管理入口。",
        "mode": "exact", "defaultAliases": sorted(ONBOARD_COMMANDS),
        "argsHint": "开通",
    },
    {
        "id": "manage", "title": "获取电表管理链接", "scene": "已开通房东",
        "description": "重新获取当前企业微信对应的电表 H5 管理地址、电表清单和值守设置入口。",
        "mode": "exact", "defaultAliases": sorted(MANAGE_LINK_COMMANDS),
        "argsHint": "我的电表",
    },
    {
        "id": "query", "title": "直接查询电表", "scene": "已绑定房东",
        "description": "触发词后带 6 位电表户号，直接返回最新读数和状态，例如：查电表 012348。",
        "mode": "prefix", "defaultAliases": ["直接查", "查电表"],
        "argsHint": "查电表 012348",
    },
    {
        "id": "bind", "title": "BD 绑定码激活", "scene": "网页授权",
        "description": "识别开通页生成的 BD 绑定码并完成当前企业微信身份绑定；停用后不再处理 BD 指令。",
        "mode": "code", "defaultAliases": ["BD + 绑定码"],
        "argsHint": "BD12345678",
    },
    {
        "id": "ip_ban", "title": "封禁 IP（管理员）", "scene": "安全管理",
        "description": "仅后台管理员企业微信可用，例如：封 43.153.27.239；兼容“封IP 43.153.27.239”。",
        "mode": "prefix", "defaultAliases": ["封IP", "封"],
        "argsHint": "封 43.153.27.239",
    },
    {
        "id": "ip_unban", "title": "解封 IP（管理员）", "scene": "安全管理",
        "description": "仅后台管理员企业微信可用，例如：解封 43.153.27.239。",
        "mode": "prefix", "defaultAliases": ["解封IP", "解封"],
        "argsHint": "解封 43.153.27.239",
    },
    {
        "id": "ip_ban_list", "title": "封禁列表（管理员）", "scene": "安全管理",
        "description": "仅后台管理员企业微信可用，查看当前生效中的 IP 封禁。",
        "mode": "exact", "defaultAliases": ["封禁列表", "封禁IP列表", "黑名单"],
        "argsHint": "封禁列表",
    },
    {
        "id": "online_check", "title": "查在线握手记录（管理员）", "scene": "机器人运维",
        "description": "仅后台管理员企业微信可用，返回微信机器人最近 10 次握手时间（升序，精确到秒），末行为查询时间；非管理员发送不回复。",
        "mode": "exact", "defaultAliases": ["查在线", "在线", "握手记录"],
        "argsHint": "查在线",
    },
]


class WecomCommandStore:
    """企业微信入站指令配置；只保存触发词和启停，不改变实际业务动作。"""

    FILENAME = "wecom_commands.json"

    def __init__(self, home: str | Path):
        self.path = Path(home) / self.FILENAME
        self.lock = threading.RLock()

    def _doc(self) -> dict[str, Any]:
        try:
            if self.path.exists():
                data = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    return data
        except Exception:
            mw.log.exception("读取企业微信指令配置失败")
        return {"commands": {}, "updatedAt": 0}

    def _save(self, doc: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(self.path)

    @staticmethod
    def _clean_aliases(value: Any, mode: str) -> list[str]:
        if mode == "code":
            return []
        if isinstance(value, str):
            raw = re.split(r"[，,;；\n]", value)
        elif isinstance(value, list):
            raw = value
        else:
            raw = []
        out: list[str] = []
        for item in raw:
            text = _normalize_wecom_command(str(item))
            if not text or text in out or len(text) > 40:
                continue
            out.append(text)
        return out

    def overview(self) -> dict[str, Any]:
        with self.lock:
            doc = self._doc()
            saved = doc.get("commands") if isinstance(doc.get("commands"), dict) else {}
            commands = []
            for definition in WECOM_COMMAND_DEFS:
                cid = definition["id"]
                override = saved.get(cid) if isinstance(saved.get(cid), dict) else {}
                default_aliases = list(definition["defaultAliases"])
                aliases = self._clean_aliases(override.get("aliases"), definition["mode"])
                if not aliases:
                    aliases = default_aliases
                commands.append({
                    **definition,
                    "aliases": aliases,
                    "enabled": bool(override.get("enabled", True)),
                    "editable": definition["mode"] != "code",
                    "customized": aliases != default_aliases,
                })
            return {"ok": True, "commands": commands,
                    "updatedAt": doc.get("updatedAt") or 0}

    def save(self, body: dict[str, Any]) -> dict[str, Any]:
        incoming = (body or {}).get("commands")
        if not isinstance(incoming, dict):
            raise ValueError("commands 必须是对象")
        valid_ids = {x["id"] for x in WECOM_COMMAND_DEFS}
        with self.lock:
            doc = self._doc()
            saved = doc.get("commands") if isinstance(doc.get("commands"), dict) else {}
            for cid, value in incoming.items():
                if cid not in valid_ids or not isinstance(value, dict):
                    continue
                mode = next(x["mode"] for x in WECOM_COMMAND_DEFS if x["id"] == cid)
                enabled = bool(value.get("enabled", True))
                aliases = self._clean_aliases(value.get("aliases"), mode)
                if mode != "code" and enabled and not aliases:
                    raise ValueError("启用中的指令至少保留一个触发词")
                saved[cid] = {"enabled": enabled}
                if mode != "code":
                    saved[cid]["aliases"] = aliases
            doc["commands"] = saved
            doc["updatedAt"] = time.time()
            self._save(doc)
            return self.overview()

    def reset(self, command_id: str = "") -> dict[str, Any]:
        with self.lock:
            doc = self._doc()
            saved = doc.get("commands") if isinstance(doc.get("commands"), dict) else {}
            if command_id:
                saved.pop(command_id, None)
            else:
                saved = {}
            doc["commands"] = saved
            doc["updatedAt"] = time.time()
            self._save(doc)
            return self.overview()

    def _row(self, command_id: str) -> dict[str, Any]:
        for row in self.overview().get("commands", []):
            if row.get("id") == command_id:
                return row
        return {}

    def enabled(self, command_id: str) -> bool:
        return bool(self._row(command_id).get("enabled", True))

    def aliases(self, command_id: str) -> list[str]:
        row = self._row(command_id)
        return [str(x) for x in (row.get("aliases") or row.get("defaultAliases") or [])]

    def match_exact(self, content: str, command_id: str) -> bool:
        if not self.enabled(command_id):
            return False
        text = _normalize_wecom_command(content)
        return bool(text) and text in set(self.aliases(command_id))

    def match_prefix(self, content: str, command_id: str) -> str | None:
        if not self.enabled(command_id):
            return None
        text = _normalize_wecom_command(content)
        for prefix in self.aliases(command_id):
            if text == prefix or text.startswith(prefix):
                return prefix
        return None

    def match_prefix_arg(self, content: str, command_id: str) -> str | None:
        if not self.enabled(command_id):
            return None
        text = _normalize_wecom_command(content)
        for prefix in sorted(self.aliases(command_id), key=len, reverse=True):
            if text == prefix:
                return ""
            if text.startswith(prefix):
                return text[len(prefix):].strip()
        return None

    def query_regex(self) -> re.Pattern[str]:
        prefixes = sorted((re.escape(x) for x in self.aliases("query")), key=len, reverse=True)
        if not prefixes:
            return re.compile(r"a^")
        return re.compile(r"^(?:%s)\s*(?P<arg>.+)$" % "|".join(prefixes))


class InviteService:
    def __init__(self, store: mw.Store, hub: Any = None):
        self.store = store
        self.hub = hub
        self.invites = InviteStore(store.home)
        self.accounts = macc.AccountStore(store.home)
        self.wecom_commands = WecomCommandStore(store.home)
        self.events = self.invites.events
        self.ipban = None
        self._inbound_rate_lock = threading.Lock()
        self._inbound_failures: dict[str, list[float]] = {}
        self._meter_sessions: dict[str, str] = {}
        self._sync_lock = threading.RLock()

    def admin_rows(self) -> list[dict[str, Any]]:
        records = self.invites.list_raw_admin()
        rows = [self.invites.public_invite(rec) for rec in records]
        try:
            tenants = self.store.load_tenants()
            state_doc = self.store.load_state_doc()
            states = state_doc.get("tenants", {}) if isinstance(state_doc.get("tenants"), dict) else {}
        except Exception:
            tenants, states = {}, {}
        for rec, row in zip(records, rows):
            row["inviteCode"] = str(rec.get("codePlain") or "")
            token = str(rec.get("tenantToken") or "")
            tenant = tenants.get(token) if isinstance(tenants.get(token), dict) else {}
            state = states.get(token) if isinstance(states.get(token), dict) else {}
            meters = tenant.get("meters") if isinstance(tenant.get("meters"), list) else []
            row["meterCount"] = len(meters) or int(row.get("meterCount") or 0)
            row["lastOkAt"] = float(state.get("last_ok_at") or 0)
            row["lastRoundAt"] = float(state.get("last_round_at") or 0)
            row["lastError"] = str(state.get("last_error") or "")
            notify_view = self._wecom_public(str(tenant.get("notify_user_token") or "")) if tenant else {}
            row["notify"] = notify_view
            row["displayName"] = resolve_meter_display_name(
                notify_view, {"customerName": rec.get("customerName")}, tenant)
        return rows

    def sync_tenant_invites(self, operator: str = "admin-sync") -> dict[str, Any]:
        with self._sync_lock:
            return self._sync_tenant_invites_locked(operator)

    def _sync_tenant_invites_locked(self, operator: str) -> dict[str, Any]:
        """为没有任何开通邀请记录的存量租户补建 consumed 邀请锚点（幂等）。

        早期版本允许直接在 tenants.json 建档（无邀请码/邀请记录）。注册制上线后，
        后台开号、房东登录解析都需要邀请锚点；这里按 tenantToken 归一，只新增缺失
        的 legacy 记录，不修改租户、电表、轮询、推送与任何既有邀请。
        调用方必须持有 self._sync_lock，保证并发 GET 不会重复补锚点。
        """
        tenants = self.store.load_tenants()
        linked: set[str] = set()
        for rec in self.invites.list_raw_admin():
            tt = str(rec.get("tenantToken") or "")
            if tt and str(rec.get("status") or "") in ("consumed", "activating"):
                linked.add(tt)
        added: list[dict[str, Any]] = []
        skipped = 0
        for ttoken, tenant in tenants.items():
            if not isinstance(tenant, dict):
                continue
            ttoken = str(ttoken)
            if ttoken in linked:
                skipped += 1
                continue
            label = ""
            try:
                label = self._account_label({}, tenant)
            except Exception:
                label = ""
            if not label or label == "电表账号":
                label = str(tenant.get("username") or "") or "存量电表租户"
            created_iso = str(tenant.get("created_at") or "")
            created_epoch = 0.0
            if created_iso:
                try:
                    from datetime import datetime
                    dt = datetime.fromisoformat(created_iso)
                    if dt.tzinfo is not None:
                        created_epoch = dt.timestamp()
                    else:
                        created_epoch = time.mktime(dt.timetuple())
                except (ValueError, TypeError, OverflowError):
                    created_epoch = 0.0
            raw_meters = tenant.get("meters")
            meter_count = len(raw_meters) if isinstance(raw_meters, list) else 0
            try:
                service_expires = float(tenant.get("service_expires_at") or 0)
            except (TypeError, ValueError):
                service_expires = 0.0
            rec = self.invites.create_legacy_consumed(
                ttoken,
                customer_name=label,
                meter_count=meter_count,
                admin_stopped=bool(tenant.get("admin_stopped")),
                service_expires_at=service_expires,
                created_at_iso=created_iso,
                created_epoch=created_epoch,
                operator=operator,
            )
            linked.add(ttoken)
            added.append({
                "inviteId": rec["id"],
                "tenantTokenMasked": mw.mask_secret(ttoken, 6, 4),
                "label": label,
                "meterCount": rec.get("meterCount") or 0,
            })
        return {"ok": True, "added": len(added), "skipped": skipped, "addedRows": added}

    def platform_items(self, query_link: str) -> tuple[str, list[dict[str, str]]]:
        open_id = mw.parse_open_id(_clean_query_link(query_link))
        if not open_id:
            raise ValueError("链接里没有识别到 openId，请复制电表公众号完整查询链接")
        client = mw.MeterPlatformClient(
            base=str(self.store.svc.get("platform_base") or mw.DEFAULT_BASE),
            timeout=float(self.store.svc.get("request_timeout_seconds", 12)),
            request_interval=float(self.store.svc.get("request_interval_seconds", 1.5)),
        )
        wechat_id = client.index_open_id(open_id)
        items = client.fetch_binding_items(wechat_id)
        if not items:
            raise ValueError("该查询身份下没有拉取到电表，请确认公众号已绑定电表")
        for item in items:
            if isinstance(item, dict):
                item.update(mw.room_fields(str(item.get("uid") or ""), str(item.get("room") or "")))
        return open_id, items

    @staticmethod
    def _manual_room(uid: str, value: Any) -> str:
        """房东输入与自动识别结果相同时按“自动房号”存储，避免规则升级后被旧值固定。"""
        text = str(value or "").strip()[:100]
        if not text:
            return ""
        auto = mw.format_uid_room(str(uid or ""))
        return "" if auto and text == auto else text

    def activate(self, payload: dict[str, Any], host_base: str = "") -> dict[str, Any]:
        code = InviteStore.normalize_code(str(payload.get("code") or ""))
        activation_id = str(payload.get("activationId") or "").strip() or ("act_" + secrets.token_hex(12))
        rec, err = self.invites.begin_activation(code, activation_id)
        if err:
            return {"ok": False, "error": err}
        assert rec
        invite_id = rec["id"]
        pending_claim_id = str(rec.get("pendingWecomClaimId") or "")
        if pending_claim_id and self.invites.is_claim_consumed(pending_claim_id):
            self.invites.fail_activation(invite_id, activation_id)
            return {"ok": False, "error": "claim_used",
                    "message": "该微信开通链接已用于其他邀请，请重新发送「开通」获取新链接。"}
        try:
            query_link = _clean_query_link(payload.get("queryLink"))
            open_id, items = self.platform_items(query_link)
            by_uid = {x["uid"]: x for x in items}
            selected = payload.get("uids")
            if not isinstance(selected, list) or not selected:
                # 与方案一致：拉取后默认全选；前端也会显式传全量。
                uids = [x["uid"] for x in items]
            else:
                uids = []
                for raw in selected[:mw.MAX_METERS_PER_TENANT]:
                    uid = str(raw or "").strip()
                    if uid in by_uid and uid not in uids:
                        uids.append(uid)
            if not uids:
                raise ValueError("请至少选择一块电表")

            cfg = rec.get("settings") if isinstance(rec.get("settings"), dict) else DEFAULT_SETTINGS
            customer = str(rec.get("customerName") or "").strip() or "电表房东"
            token = str(rec.get("tenantToken") or rec.get("pendingTenantToken") or "")
            tenants = self.store.load_tenants()
            if not token or not isinstance(tenants.get(token), dict):
                token = self.store.enroll(str(self.store.svc.get("enroll_code") or ""),
                                          device=f"invite:{invite_id[-8:]}",
                                          username=customer)
                if not token:
                    raise RuntimeError("租户创建失败")
                tenants = self.store.load_tenants()
            tenant = tenants[token]
            tenant.update({
                "enabled": True,
                "house_access": False,
                "role": "single",
                "meterInviteOnly": True,
                "inviteId": invite_id,
                "service_period": rec.get("servicePeriod"),
                "service_expires_at": self._new_expiry(float(rec.get("serviceDays") or 0)),
                "admin_stopped": False,
            })
            self.store.save_tenants(tenants)
            self.invites.attach_activation_tenant(invite_id, activation_id, token)

            notify_token = str(rec.get("notifyToken") or rec.get("pendingNotifyToken") or "")
            wecom_user_id = str(payload.get("wecomUserId") or "").strip()[:128]
            if not wecom_user_id:
                wecom_user_id = str(rec.get("pendingWecomUserId") or "").strip()[:128]
            wecom_name = str(rec.get("pendingWecomUserName") or "").strip()[:40]
            previous_name = resolve_meter_display_name(tenant)
            display_name = wecom_name or previous_name or customer
            tenant["username"] = display_name
            if wecom_user_id:
                tenant["device"] = "网页"
            wecom_result: dict[str, Any] = {}
            if self.hub is not None:
                view, herr = self.hub.provision_meter_tenant_user(token, display_name)
                if herr:
                    raise RuntimeError(f"通知身份创建失败：{herr}")
                notify_token = str((view or {}).get("token") or notify_token)
                self.invites.attach_activation_tenant(invite_id, activation_id, token, notify_token)
                if wecom_user_id:
                    wc = self.hub.set_wecom(notify_token, {
                        "enabled": True,
                        "userId": wecom_user_id,
                        "nickname": wecom_name,
                        "modules": {"meter": True},
                    })
                    wecom_result["configured"] = bool(wc.get("userId")) and wc.get("enabled") is not False
                    try:
                        test_res = self.hub.test_wecom(notify_token)
                        wecom_result["test"] = {
                            "ok": bool(test_res.get("ok")),
                            "error": str(test_res.get("error") or test_res.get("message") or "")[:200],
                        }
                    except Exception as e:
                        wecom_result["test"] = {"ok": False, "error": str(e)[:200]}

            raw_rooms = payload.get("rooms") if isinstance(payload.get("rooms"), dict) else {}
            meters = [{
                "uid": uid,
                "room": self._manual_room(uid, raw_rooms.get(uid, "")),
                "pinned": False,
            } for uid in uids]
            self.store.upsert_config(token, {
                "enabled": True,
                "house_access": False,
                "username": display_name,
                "userToken": notify_token,
                "settings": {
                    "queryLink": query_link,
                    "openId": open_id,
                    **cfg,
                },
                "meters": meters,
            })
            # 开通页允许房东最后调整阈值/轮询方式；走统一白名单清洗，避免前端传越界值。
            self.update_settings(token, payload)
            self.invites.complete_activation(
                invite_id, activation_id, token, notify_token,
                float(tenant["service_expires_at"]),
                open_id=open_id, meter_count=len(uids),
                claim_id=pending_claim_id)
            self.events.add(token, "activated", True, len(uids), "邀请开通完成")
            manage_url = self.manage_url(invite_id, host_base)
            return {
                "ok": True,
                "activationId": activation_id,
                "manageUrl": manage_url,
                "manageToken": self.invites.manage_token_for(invite_id),
                "meterCount": len(uids),
                "wecom": wecom_result,
                "serviceExpiresAt": _iso(float(tenant["service_expires_at"]))
                if float(tenant["service_expires_at"]) > 0 else "永久",
            }
        except Exception as e:
            self.invites.fail_activation(invite_id, activation_id)
            return {"ok": False, "error": "activate_failed", "message": str(e)[:300],
                    "activationId": activation_id}

    @staticmethod
    def _new_expiry(days: int, base: float | None = None) -> float:
        if int(days or 0) == 0:
            return 0.0
        return max(_now(), float(base or _now())) + int(days) * 86400

    def manage_url(self, invite_id: str, host_base: str = "", rotate: bool = False) -> str:
        token = (self.invites.issue_manage_link(invite_id) if rotate
                 else self.invites.manage_token_for(invite_id))
        base = host_base.rstrip("/") if host_base else ""
        return f"{base}/m/manage?k={urllib.parse.quote(token)}"

    def require_manage(self, token: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None,
                                                 dict[str, Any] | None]:
        payload = self.invites.verify_manage_token(token)
        if not payload:
            return None, None, {"ok": False, "error": "invalid_manage_link"}
        rec = payload["rec"]
        if str(rec.get("status") or "") != "consumed":
            return rec, None, {"ok": False, "error": "invite_not_active"}
        tenant_token = str(rec.get("tenantToken") or "")
        tenant = self.store.load_tenants().get(tenant_token)
        if not isinstance(tenant, dict):
            return rec, None, {"ok": False, "error": "tenant_missing"}
        return rec, tenant, None

    # ---------------- 注册制：手机号账号 + 会话 ----------------
    def fixed_login_url(self, host_base: str = "") -> str:
        return self._manage_base_url(host_base).rstrip("/") + "/m/"

    def _invite_map(self) -> dict[str, dict[str, Any]]:
        return {str(r.get("id")): r for r in self.invites.list_raw_admin()}

    def account_me(self, account: dict[str, Any],
                    session: dict[str, Any] | None = None) -> dict[str, Any]:
        invites = self._invite_map()
        tenants = self.store.load_tenants()
        invite_ids = [str(x) for x in (account.get("inviteIds") or [])]
        for tt in account.get("tenantTokens") or []:
            for iid, rec in invites.items():
                if str(rec.get("tenantToken") or "") == str(tt) and iid not in invite_ids:
                    invite_ids.append(iid)
        items: list[dict[str, Any]] = []
        for inv_id in invite_ids:
            rec = invites.get(inv_id)
            if not rec:
                continue
            tt = str(rec.get("tenantToken") or "")
            tenant = tenants.get(tt) if tt else None
            label = (self._account_label(rec, tenant) if isinstance(tenant, dict)
                     else str(rec.get("customerName") or "待开通电表"))
            expires = float(rec.get("serviceExpiresAt") or 0)
            items.append({
                "inviteId": inv_id,
                "label": label,
                "status": self.invites.effective_status(rec),
                "meterCount": (len(tenant.get("meters") or []) if isinstance(tenant, dict)
                               else int(rec.get("meterCount") or 0)),
                "serviceExpiresAt": (_iso(expires) if expires
                                     else ("永久" if rec.get("status") == "consumed" else "")),
                "adminStopped": bool((tenant or {}).get("admin_stopped")
                                     or rec.get("adminStopped")),
                "enabled": bool(tenant.get("enabled")) if isinstance(tenant, dict) else False,
                "serviceExpired": (not mw.Engine.service_active(tenant))
                if isinstance(tenant, dict) else False,
            })
        current = str((session or {}).get("currentInviteId") or "")
        if not current or not any(x["inviteId"] == current for x in items):
            current = items[0]["inviteId"] if items else ""
        return {
            "id": account.get("id"),
            "phone": macc.mask_phone(str(account.get("phone") or "")),
            "phoneMasked": macc.mask_phone(str(account.get("phone") or "")),
            "status": account.get("status") or macc.STATUS_ACTIVE,
            "mustChangePassword": bool(account.get("mustChangePassword")),
            "currentInviteId": current,
            "tenants": items,
            "tenantCount": len(items),
        }

    def register_account(self, payload: dict[str, Any], ip: str = "") -> dict[str, Any]:
        code = self.invites.normalize_code(str(payload.get("code") or ""))
        rec = self.invites.find_by_code(code)
        if not rec:
            return {"ok": False, "error": "invalid_code", "message": "邀请码无效，请核对后重试"}
        status = self.invites.effective_status(rec)
        if status not in ("unused", "activating"):
            msg = {"expired": "邀请码已过期", "revoked": "邀请码已作废",
                   "consumed": "邀请码已使用，可直接登录",
                   "activating": "开通正在处理中"}.get(status, status)
            return {"ok": False, "error": status, "message": msg}
        phone = macc.normalize_phone(payload.get("phone"))
        if not phone:
            return {"ok": False, "error": "invalid_phone", "message": "请输入正确的 11 位手机号"}
        password = str(payload.get("password") or "")
        pw_error = macc.validate_password(password)
        if pw_error:
            return {"ok": False, "error": "invalid_password", "message": pw_error}
        invite_id = str(rec.get("id") or "")
        bound = self.accounts.account_for_invite(invite_id)
        existing = self.accounts.find_by_phone(phone)
        if bound and bound.get("phone") != phone:
            return {"ok": False, "error": "invite_bound",
                    "message": "该邀请码已绑定其他手机号，请直接登录或联系管理员"}
        if existing and not (bound and bound.get("id") == existing.get("id")):
            return {"ok": False, "error": "phone_exists",
                    "message": "该手机号已注册，请直接登录；忘记密码请联系管理员重置"}
        if existing:
            self.accounts.bind_invite_tenant(
                str(existing["id"]), invite_id, str(rec.get("tenantToken") or ""))
            account = self.accounts.get(str(existing["id"]))
        else:
            account, err = self.accounts.create_account(
                phone, password, invite_id=invite_id, created_by="self")
            if err or not account:
                return {"ok": False, "error": (err or "create_failed").split(":")[0],
                        "message": "注册失败，请稍后重试或联系管理员"}
        sid = self.accounts.create_session(str(account["id"]), ip)
        return {"ok": True, "sessionId": sid,
                "account": self.account_me(account),
                "inviteId": invite_id, "redirect": "/m/manage"}

    def login_account(self, payload: dict[str, Any], ip: str = "") -> dict[str, Any]:
        account, err, sid = self.accounts.verify_login(
            str(payload.get("phone") or ""), str(payload.get("password") or ""), ip)
        if err == "locked":
            return {"ok": False, "error": "locked",
                    "message": "失败次数过多，请 15 分钟后再试，或联系管理员重置密码"}
        if err == "disabled":
            return {"ok": False, "error": "disabled", "message": "账号已停用，请联系管理员"}
        if err == "invalid_phone":
            return {"ok": False, "error": "invalid_phone", "message": "请输入正确的 11 位手机号"}
        if err or not account or not sid:
            return {"ok": False, "error": "invalid_credentials", "message": "手机号或密码错误"}
        return {"ok": True, "sessionId": sid,
                "account": self.account_me(account), "redirect": "/m/manage"}

    def change_account_password(self, account: dict[str, Any],
                                old_password: str, new_password: str,
                                sid: str = "") -> dict[str, Any]:
        ok, err = self.accounts.change_password(
            str(account.get("id") or ""), old_password, new_password, keep_sid=sid)
        if ok:
            return {"ok": True, "message": "密码已修改"}
        messages = {
            "account_not_found": "账号不存在",
            "bad_old_password": "原密码不正确",
            "same_password": "新密码不能与原密码相同",
        }
        message = messages.get(err or "")
        if not message and err and err.startswith("invalid_password"):
            message = err.split(":", 1)[-1]
        return {"ok": False, "error": err or "failed",
                "message": message or "修改失败，请重试"}

    def resolve_account_tenant(self, account: dict[str, Any] | None,
                               invite_id: str = ""):
        """会话账号 -> (rec, tenant, ttoken, err)；err 为 dict 时表示拒绝。"""
        if not account or account.get("status") != macc.STATUS_ACTIVE:
            return None, None, "", {"ok": False, "error": "unauthorized",
                                    "message": "请先登录"}
        invites = self._invite_map()
        invite_ids = [str(x) for x in (account.get("inviteIds") or [])]
        ttokens = [str(x) for x in (account.get("tenantTokens") or [])]
        inv_id = str(invite_id or "").strip()
        if not inv_id:
            for iid in invite_ids:
                rec = invites.get(iid)
                if rec and rec.get("status") == "consumed" and rec.get("tenantToken"):
                    inv_id = iid
                    break
        if not inv_id:
            return None, None, "", {"ok": False, "error": "no_tenant",
                                    "message": "账号尚未开通电表服务"}
        rec = invites.get(inv_id)
        if not rec:
            return None, None, "", {"ok": False, "error": "invite_not_found",
                                    "message": "电表账号不存在"}
        ttoken = str(rec.get("tenantToken") or "")
        if inv_id not in invite_ids and ttoken not in ttokens:
            return None, None, "", {"ok": False, "error": "forbidden",
                                    "message": "无权访问该电表账号"}
        if str(rec.get("status") or "") != "consumed" or not ttoken:
            return None, None, "", {"ok": False, "error": "invite_not_active",
                                    "message": "该账号尚未完成开通绑定"}
        if ttoken not in ttokens:
            return None, None, "", {"ok": False, "error": "forbidden",
                                    "message": "账号与电表未关联，请联系管理员补绑"}
        tenant = self.store.load_tenants().get(ttoken)
        if not isinstance(tenant, dict):
            return None, None, "", {"ok": False, "error": "tenant_missing",
                                    "message": "电表数据不存在，请联系管理员"}
        return rec, tenant, ttoken, None

    def admin_account_rows(self) -> list[dict[str, Any]]:
        invites = self._invite_map()
        tenants = self.store.load_tenants()
        rows: list[dict[str, Any]] = []
        for account in self.accounts.list_accounts():
            view = self.accounts.safe_view(account, reveal_phone=True)
            details = []
            for inv_id in account.get("inviteIds") or []:
                rec = invites.get(str(inv_id))
                if not rec:
                    continue
                tt = str(rec.get("tenantToken") or "")
                tenant = tenants.get(tt) if tt else None
                label = (self._account_label(rec, tenant) if isinstance(tenant, dict)
                         else str(rec.get("customerName") or "待开通"))
                expires = float(rec.get("serviceExpiresAt") or 0)
                details.append({
                    "inviteId": str(inv_id),
                    "label": label,
                    "status": self.invites.effective_status(rec),
                    "meterCount": (len(tenant.get("meters") or []) if isinstance(tenant, dict)
                                   else int(rec.get("meterCount") or 0)),
                    "serviceExpiresAt": (_iso(expires) if expires
                                         else ("永久" if rec.get("status") == "consumed" else "")),
                    "adminStopped": bool((tenant or {}).get("admin_stopped")
                                         or rec.get("adminStopped")),
                    "inviteCode": str(rec.get("codePlain") or ""),
                })
            view["details"] = details
            view["boundInviteId"] = details[0]["inviteId"] if details else ""
            view["label"] = details[0]["label"] if details else ""
            rows.append(view)
        return rows

    def admin_create_account(self, invite_id: str, phone: str,
                             password: str = "", created_by: str = "admin"
                             ) -> tuple[dict[str, Any] | None, str | None]:
        rec = self.invites.get(str(invite_id or ""))
        if not rec:
            return None, "invite_not_found"
        if rec.get("status") != "consumed" or not rec.get("tenantToken"):
            return None, "not_consumed"
        if self.accounts.account_for_invite(str(invite_id)):
            return None, "already_bound"
        generated = ""
        if not str(password or "").strip():
            generated = macc.generate_temp_password()
            password = generated
        account, err = self.accounts.create_account(
            phone, password, invite_id=str(invite_id),
            tenant_token=str(rec.get("tenantToken") or ""),
            created_by=created_by, must_change=True)
        if not account:
            return None, err
        return {"account": self.accounts.safe_view(account, reveal_phone=True),
                "initialPassword": generated or ""}, None

    def revoke_all_manage_links(self) -> dict[str, Any]:
        """作废旧版免登录 k 链接：仅递增 manageVersion，使所有旧签名立即失效；
        不置 manageRevoked，避免影响内部 BD 绑定码与账号登录态。"""
        count = 0
        for rec in self.invites.list_raw_admin():
            if str(rec.get("status") or "") != "consumed":
                continue
            invite_id = str(rec.get("id") or "")

            def _bump(row: dict[str, Any]) -> None:
                row["manageVersion"] = int(row.get("manageVersion") or 1) + 1

            if self.invites._mutate(invite_id, _bump) is not None:
                count += 1
        return {"ok": True, "revokedCount": count}

    def public_manage_state(self, rec: dict[str, Any], tenant: dict[str, Any],
                           snapshot: dict[str, Any] | None = None) -> dict[str, Any]:
        settings = tenant.get("settings") if isinstance(tenant.get("settings"), dict) else {}
        expires = float(rec.get("serviceExpiresAt") or tenant.get("service_expires_at") or 0)
        manual_rooms = {str(m.get("uid")): str(m.get("room") or "")
                        for m in tenant.get("meters") or [] if isinstance(m, dict)}
        meters = (snapshot or {}).get("meters") or tenant.get("meters") or []
        if isinstance(meters, list):
            enriched = []
            for raw_meter in meters:
                if not isinstance(raw_meter, dict):
                    continue
                meter = dict(raw_meter)
                uid = str(meter.get("uid") or "")
                fields = mw.room_fields(uid, manual_rooms.get(uid, meter.get("roomManual") or ""))
                meter.update(fields)
                enriched.append(meter)
            meters = enriched
        wecom_view = self._wecom_public(str(tenant.get("notify_user_token") or ""))
        display_name = resolve_meter_display_name(
            wecom_view, {"customerName": rec.get("customerName")}, tenant)
        return {
            "ok": True,
            "customerName": display_name or rec.get("customerName"),
            "displayName": display_name,
            "servicePeriod": rec.get("servicePeriod"),
            "serviceExpiresAt": _iso(expires) if expires else "永久",
            "serviceExpired": not mw.Engine.service_active(tenant),
            "adminStopped": bool(tenant.get("admin_stopped") or rec.get("adminStopped")),
            "enabled": bool(tenant.get("enabled")),
            "openIdBound": bool(settings.get("openId") or settings.get("queryLink")),
            "queryLinkMasked": _mask_link(str(settings.get("queryLink") or "")),
            "settings": {
                "lowThreshold": float(settings.get("lowThreshold") or 30),
                "pollMode": settings.get("pollMode") or mw.POLL_MODE_INTERVAL,
                "pollIntervalSeconds": int(settings.get("pollIntervalSeconds") or mw.DEFAULT_TENANT_POLL_SECONDS),
                "fixedPollTime": settings.get("fixedPollTime") or "08:00",
                "lowAlertEnabled": settings.get("lowAlertEnabled", True) is not False,
            },
            "meters": meters,
            "lastError": (snapshot or {}).get("last_error", ""),
            "lastOkAt": (snapshot or {}).get("last_ok_at", 0),
            "lastRoundAt": (snapshot or {}).get("last_round_at", 0),
            "consecutiveFailures": (snapshot or {}).get("consecutive_failures", 0),
            "wecom": wecom_view,
        }

    def _wecom_public(self, notify_token: str) -> dict[str, Any]:
        if not self.hub or not notify_token:
            return {"configured": False, "globalEnabled": False}
        try:
            user = self.hub.store.get_user(notify_token)
            if not isinstance(user, dict):
                return {"configured": False, "globalEnabled": False}
            view = self.hub._wecom_public(user)
            wecom_cfg = user.get("wecom") if isinstance(user.get("wecom"), dict) else {}
            return {
                "configured": bool(view.get("channelConfigured")),
                "enabled": bool(view.get("enabled")),
                "userId": view.get("userId", ""),
                "nickname": str(wecom_cfg.get("nickname") or user.get("nickname") or ""),
                "customerName": str(user.get("customerName") or ""),
                "accountName": str(user.get("username") or ""),
                "globalEnabled": bool(view.get("globalEnabled")),
                "followQrAvailable": bool(view.get("followQrAvailable")),
                "lastError": view.get("lastError", ""),
                "lastOkAt": view.get("lastOkAt", ""),
            }
        except Exception:
            return {"configured": False, "globalEnabled": False}

    @staticmethod
    def parse_manage_link_command(content: str) -> bool:
        text = re.sub(r"\s+", "", str(content or ""))
        text = text.strip("，。.!！?？~～")
        return text in MANAGE_LINK_COMMANDS

    @staticmethod
    def parse_onboard_command(content: str) -> bool:
        text = re.sub(r"\s+", "", str(content or ""))
        text = text.strip("，。.!！?？~～")
        return text in ONBOARD_COMMANDS

    @staticmethod
    def _manage_base_url(host_base: str = "") -> str:
        base = str(host_base or "").strip().rstrip("/")
        if base:
            return base
        env_base = str(
            os.environ.get("METER_PUBLIC_BASE_URL")
            or os.environ.get("METER_H5_BASE_URL")
            or ""
        ).strip().rstrip("/")
        return env_base or DEFAULT_PUBLIC_BASE_URL

    def _account_label(self, rec: dict[str, Any], tenant: dict[str, Any]) -> str:
        names: list[str] = []
        meters = tenant.get("meters") if isinstance(tenant.get("meters"), list) else []
        for meter in meters:
            if not isinstance(meter, dict):
                continue
            name = mw.meter_label(
                str(meter.get("uid") or ""),
                str(meter.get("room") or meter.get("roomManual") or ""),
            )
            if name and name not in names:
                names.append(name)
            if len(names) >= 3:
                break
        if names:
            extra = len(meters) - len(names)
            suffix = f" 等{len(meters)}块表" if extra > 0 or len(meters) > len(names) else ""
            return "、".join(names) + suffix
        return str(rec.get("customerName") or "电表账号")

    def _wecom_user_matches(self, user: Any, user_id: str) -> bool:
        if not isinstance(user, dict):
            return False
        wc = user.get("wecom") if isinstance(user.get("wecom"), dict) else {}
        return str(wc.get("userId") or "").strip() == user_id

    def _iter_wecom_users(self, user_id: str):
        if not self.hub or not user_id:
            return
        try:
            users = self.hub.store.doc().get("users") or {}
        except Exception:
            return
        for token, user in users.items():
            if self._wecom_user_matches(user, user_id):
                yield str(token), user

    def has_app_wecom_user(self, user_id: str) -> bool:
        """App 登录用户（非邀请制单一房东账号）已绑定该企微身份。"""
        for _token, user in self._iter_wecom_users(user_id):
            if user.get("meterInviteOnly") is not True:
                return True
        return False

    def _wecom_tenant_candidates(self, user_id: str) -> list[tuple[str, dict[str, Any], dict[str, Any]]]:
        if not self.hub or not user_id:
            return []
        matched_tokens = {token for token, _user in self._iter_wecom_users(user_id)}
        if not matched_tokens:
            return []
        out = []
        for tenant_token, tenant in self.store.load_tenants().items():
            if not isinstance(tenant, dict):
                continue
            notify_token = str(tenant.get("notify_user_token") or "")
            if notify_token in matched_tokens:
                out.append((tenant_token, tenant,
                            self.hub.store.get_user(notify_token) or {}))
        return out

    def _wecom_admin_user(self, user_id: str) -> tuple[str, dict[str, Any] | None]:
        for token, user in self._iter_wecom_users(user_id):
            if isinstance(user, dict) and str(user.get("role") or "") == "admin":
                return token, user
        return "", None

    @staticmethod
    def _extract_ip_from_text(text: str) -> str:
        candidates = re.findall(
            r"(?:\d{1,3}(?:\.\d{1,3}){3}|[0-9a-fA-F]{0,4}(?::[0-9a-fA-F]{0,4}){2,})",
            str(text or ""),
        )
        for candidate in candidates:
            try:
                return str(ipaddress.ip_address(candidate))
            except ValueError:
                continue
        return ""

    def handle_wecom_ip_command(self, user_id: str, content: str) -> dict[str, Any] | None:
        list_hit = self.wecom_commands.match_exact(content, "ip_ban_list")
        unban_arg = self.wecom_commands.match_prefix_arg(content, "ip_unban")
        ban_arg = self.wecom_commands.match_prefix_arg(content, "ip_ban")
        if not list_hit and unban_arg is None and ban_arg is None:
            return None

        _token, admin_user = self._wecom_admin_user(user_id)
        if not admin_user:
            # 非管理员不回应管理指令，避免暴露指令存在性；继续走普通消息流程。
            return {"ok": True, "reply": "", "ignored": True, "admin": False}

        if self.ipban is None:
            return {"ok": True, "reply": "IP 封禁服务尚未启用，请先更新服务端并重启 meter-watch。",
                    "admin": True}

        actor = f"wecom:{user_id}"
        if list_hit:
            formatter = getattr(self.ipban, "format_list", None)
            reply = formatter() if callable(formatter) else "封禁列表暂不可用。"
            return {"ok": True, "reply": reply, "admin": True, "command": "ip_ban_list"}

        if unban_arg is not None:
            ip = self._extract_ip_from_text(unban_arg)
            if not ip:
                return {"ok": True, "admin": True,
                        "reply": "请发送「解封 IP」，例如：解封 43.153.27.239。"}
            result = self.ipban.unban(ip, actor=actor, source="wecom", reason="企业微信指令解封")
            formatter = getattr(self.ipban, "format_unban_result", None)
            reply = formatter(result) if callable(formatter) else str(result.get("message") or result)
            return {"ok": True, "reply": reply, "admin": True, "command": "ip_unban"}

        ip = self._extract_ip_from_text(ban_arg or "")
        if not ip:
            return {"ok": True, "admin": True,
                    "reply": "请发送「封 IP」，例如：封 43.153.27.239。\n兼容写法：封IP 43.153.27.239。"}
        result = self.ipban.ban(ip, actor=actor, source="wecom", reason="企业微信指令封禁")
        formatter = getattr(self.ipban, "format_ban_result", None)
        reply = formatter(result) if callable(formatter) else str(result.get("message") or result)
        return {"ok": True, "reply": reply, "admin": True, "command": "ip_ban"}

    def handle_wecom_online_check(self, user_id: str, content: str) -> dict[str, Any] | None:
        """管理员企微会话查询微信机器人最近握手时间；非管理员静默忽略。"""
        if not self.wecom_commands.match_exact(content, "online_check"):
            return None

        _token, admin_user = self._wecom_admin_user(user_id)
        if not admin_user:
            # 非管理员不回应运维指令，避免暴露指令存在性；继续走普通消息流程。
            return {"ok": True, "reply": "", "ignored": True, "admin": False}

        queue = getattr(getattr(self.hub, "robot_queue", None), "pull_diary", None)
        try:
            # 与个人微信机器人共用同一份文案/排序实现（notify-hub/wechat_robot.py）
            import wechat_robot as wrobot
            reply = wrobot.format_online_check(queue, 10)
        except Exception:
            # 跨目录加载异常时的本地兜底，保证管理员仍能拿到握手时间。
            rows: list[dict[str, Any]] = []
            if queue is not None and hasattr(queue, "recent"):
                try:
                    rows = queue.recent(10) or []
                except Exception:
                    rows = []
            times = [str(row.get("ts") or "").strip()
                     for row in rows if isinstance(row, dict)]
            times = [item for item in times if item]
            lines = ["【查在线】最近10次握手时间（升序）"]
            lines.extend(times if times else ["暂无握手记录。"])
            lines.append("查询时间：" + time.strftime("%Y-%m-%d %H:%M:%S"))
            reply = "\n".join(lines)
        return {"ok": True, "reply": reply, "admin": True, "command": "online_check"}

    def query_meter_for_wecom(self, user_id: str, content: str) -> dict[str, Any] | None:
        """企微会话内直接查询单表；返回 None 表示不是直查指令。"""
        text = str(content or "").strip()
        match = self.wecom_commands.query_regex().match(_normalize_wecom_command(text))
        if not match:
            return None
        arg = str(match.group("arg") or "").strip()
        uid_match = METER_UID_RE.search(arg)
        if not uid_match:
            return {"ok": True, "reply": "请发送 6 位电表户号，例如：直接查 012348。"}
        uid = uid_match.group(1)
        candidates = self._wecom_tenant_candidates(user_id)
        if not candidates:
            if self.has_app_wecom_user(user_id):
                return {"ok": True, "reply": "App 用户请在公寓管家 App 的电表页面查询；若需在微信里直查，请联系管理员开通电表值守身份。"}
            return {"ok": True, "matched": False, "accessRequired": True,
                    "reply": WECOM_ACCESS_DENIED_REPLY}

        errors: list[str] = []
        for tenant_token, tenant, _user in candidates[:8]:
            try:
                result = self._query_tenant_meter(tenant_token, tenant, uid)
            except Exception as exc:
                errors.append(str(exc)[:120])
                continue
            if result.get("ok"):
                return {"ok": True, "matched": True, "reply": self._format_direct_meter_reply(uid, tenant, result)}
            errors.append(str(result.get("message") or result.get("error") or "查询失败")[:120])
        detail = errors[-1] if errors else "当前绑定身份下没有可查询的电表链接"
        return {"ok": False, "matched": True,
                "reply": f"【直查电表 {uid}】\n{detail}\n请确认户号正确，且该表已绑定到你的电表查询链接。"}

    def _query_tenant_meter(self, tenant_token: str, tenant: dict[str, Any], uid: str) -> dict[str, Any]:
        settings = tenant.get("settings") if isinstance(tenant.get("settings"), dict) else {}
        open_id = str(settings.get("openId") or "").strip()
        query_link = str(settings.get("queryLink") or "")
        if not open_id and query_link:
            open_id = mw.parse_open_id(query_link)
        if not open_id:
            return {"ok": False, "error": "missing_query_link",
                    "message": "还没有电表查询链接，请先在 App 或房东管理页绑定。"}
        client = mw.MeterPlatformClient(
            base=str(self.store.svc.get("platform_base") or mw.DEFAULT_BASE),
            timeout=float(self.store.svc.get("request_timeout_seconds", 12)),
            request_interval=float(self.store.svc.get("request_interval_seconds", 1.5)),
        )
        try:
            wechat_id = self._meter_sessions.get(tenant_token)
            if not wechat_id:
                wechat_id = client.index_open_id(open_id)
                self._meter_sessions[tenant_token] = wechat_id
            reading = client.query_meter(wechat_id, uid)
        except (mw.PlatformError, mw.PlatformMeterError) as exc:
            self._meter_sessions.pop(tenant_token, None)
            try:
                wechat_id = client.index_open_id(open_id)
                self._meter_sessions[tenant_token] = wechat_id
                reading = client.query_meter(wechat_id, uid)
            except Exception as retry_exc:
                return {"ok": False, "error": "meter_query_failed", "message": str(retry_exc)}
        try:
            shengyu = float(str(reading.get("shengyu")).strip())
        except (TypeError, ValueError):
            return {"ok": False, "error": "meter_query_failed", "message": "平台没有返回有效剩余电量"}
        room = ""
        for meter in tenant.get("meters") or []:
            if isinstance(meter, dict) and str(meter.get("uid") or "") == uid:
                room = str(meter.get("room") or "")
                break
        if not room:
            room = mw.format_uid_room(uid)
        return {"ok": True, "uid": uid, "room": room, "reading": reading,
                "shengyu": shengyu,
                "threshold": float(settings.get("lowThreshold") or 30.0)}

    @staticmethod
    def _format_direct_meter_reply(uid: str, tenant: dict[str, Any], result: dict[str, Any]) -> str:
        reading = result.get("reading") if isinstance(result.get("reading"), dict) else {}
        room = str(result.get("room") or uid)
        shengyu = float(result.get("shengyu") or 0)
        threshold = float(result.get("threshold") or 30)
        warn = "，电量偏低，请及时充值" if 0 < shengyu <= threshold else ""
        return "\n".join([
            f"【电表查询 · {room}】",
            f"户号：{uid}",
            f"剩余：{shengyu:g} 度{warn}",
            f"累计：{reading.get('leiji') or '—'} 度",
            f"状态：{reading.get('zhuangtai') or '—'}",
            f"时间：{reading.get('shijian') or '—'}",
        ])

    def find_manage_accounts_by_wecom(self, user_id: str, host_base: str = "") -> dict[str, list[dict[str, str]]]:
        """按通知中台保存的企微 UserID 反查当前仍可进入的房东管理会话。"""
        user_id = str(user_id or "").strip()
        base = self.fixed_login_url(host_base)
        available: list[dict[str, str]] = []
        blocked: list[dict[str, str]] = []
        if not self.hub or not user_id:
            return {"available": available, "blocked": blocked}

        tenants = self.store.load_tenants()
        for rec in self.invites.list_raw_admin():
            if str(rec.get("status") or "") != "consumed":
                continue
            tenant_token = str(rec.get("tenantToken") or "")
            tenant = tenants.get(tenant_token)
            if not isinstance(tenant, dict):
                continue
            notify_token = str(tenant.get("notify_user_token") or "")
            if not notify_token:
                continue
            try:
                notify_user = self.hub.store.get_user(notify_token)
                wecom = notify_user.get("wecom") if isinstance(notify_user, dict) else None
                bound_user_id = str((wecom or {}).get("userId") or "").strip()
            except Exception:
                continue
            if not bound_user_id or bound_user_id != user_id:
                continue

            label = self._account_label(rec, tenant)
            invite_id = str(rec.get("id") or "")
            account = self.accounts.account_for_invite(invite_id)
            stopped = bool(tenant.get("admin_stopped") or rec.get("adminStopped")
                           or tenant.get("enabled") is False)
            item = {
                "inviteId": invite_id,
                "label": label,
                "url": base,
                "phoneMasked": macc.mask_phone(str(account.get("phone") or "")) if account else "",
                "hasAccount": "1" if account else "0",
            }
            if stopped or (account and account.get("status") != macc.STATUS_ACTIVE):
                blocked.append(item)
            else:
                available.append(item)
        return {"available": available, "blocked": blocked}

    def handle_manage_link_request(self, user_id: str, host_base: str = "") -> dict[str, Any]:
        if not self.hub:
            return {"ok": False, "error": "notify_unavailable",
                    "reply": "通知服务暂时不可用，请稍后再试，或联系管理员重新发送管理链接。"}

        accounts = self.find_manage_accounts_by_wecom(user_id, host_base)
        available = accounts.get("available") or []
        blocked = accounts.get("blocked") or []

        login_url = self.fixed_login_url(host_base)
        if not available:
            if blocked:
                labels = "、".join(str(x.get("label") or "电表账号") for x in blocked[:3])
                return {
                    "ok": False,
                    "error": "manage_revoked",
                    "matched": True,
                    "reply": f"{labels} 的电表值守已被管理员停用，请联系管理员恢复。",
                }
            if self.has_app_wecom_user(user_id):
                return {
                    "ok": True,
                    "matched": True,
                    "appOnly": True,
                    "reply": "你当前绑定的是 App 电表账号，没有网页管理入口；请打开公寓管家 App，在电表页面查看和管理。",
                }
            return {
                "ok": True,
                "matched": False,
                "accessRequired": True,
                "reply": WECOM_ACCESS_DENIED_REPLY,
            }

        if len(available) == 1:
            item = available[0]
            phone_line = (f"登录手机号：{item['phoneMasked']}\n" if item.get("phoneMasked")
                          else "登录账号尚未开通，请联系管理员设置手机号和初始密码。\n")
            reply = (
                f"【{item['label']}】电表管理地址：\n"
                f"{login_url}\n"
                f"{phone_line}"
                "用手机号 + 密码登录（固定地址，可收藏）。"
            )
        else:
            lines = [f"找到 {len(available)} 个电表账号，统一从固定地址登录，登录后可在页面顶部切换：",
                     login_url]
            for index, item in enumerate(available[:8], 1):
                phone = f"（{item['phoneMasked']}）" if item.get("phoneMasked") else "（账号待开通）"
                lines.append(f"{index}. {item['label']}{phone}")
            if len(available) > 8:
                lines.append(f"其余 {len(available) - 8} 个账号请联系管理员。")
            reply = "\n".join(lines)

        if blocked:
            labels = "、".join(str(x.get("label") or "电表账号") for x in blocked[:3])
            reply += f"\n另有 {labels} 已被管理员停用，需联系管理员恢复。"

        return {
            "ok": True,
            "matched": True,
            "accountCount": len(available),
            "blockedCount": len(blocked),
            "reply": reply[:1900],
        }

    def handle_onboard_request(self, user_id: str, user_name: str = "",
                              host_base: str = "") -> dict[str, Any]:
        """“开通”指令：已有账号走管理链接，新用户返回带身份凭证的开通页。"""
        existing = self.handle_manage_link_request(user_id, host_base)
        if not existing.get("ok") or existing.get("accountCount") or existing.get("appOnly"):
            return existing

        base = self._manage_base_url(host_base)
        claim = self.invites.wecom_claim_for(user_id, user_name)
        url = f"{base}/m/invite?claim={urllib.parse.quote(claim)}"
        display_name = user_name or "你"
        return {
            "ok": True,
            "matched": True,
            "onboard": True,
            "reply": (
                f"{display_name}，点下面链接开通电表值守：\n"
                f"{url}\n\n"
                "打开后输入邀请码并按页面提示完成开通，系统会自动识别当前微信，"
                "链接 30 分钟内有效，仅限本次开通使用。"
            ),
        }

    def bind_wecom_claim_to_invite(self, code: str, claim_token: str) -> dict[str, Any]:
        payload = self.invites.verify_wecom_claim(claim_token)
        if not payload:
            return {"ok": False, "error": "claim_invalid",
                    "message": "微信身份凭证已失效，请回到微信重新发送「开通」。"}
        normalized = InviteStore.normalize_code(code)
        rec = self.invites.find_by_code(normalized)
        if not rec or self.invites.effective_status(rec) not in ("unused", "activating"):
            return {"ok": False, "error": "code_unavailable",
                    "message": "邀请码当前不可用，请确认邀请码未使用、未过期或已作废。"}
        user_id = str(payload.get("uid") or "")
        user_name = str(payload.get("name") or "")
        updated = self.invites.attach_pending_wecom(
            rec["id"], user_id, user_name, claim_id=str(payload.get("cid") or ""))
        if not updated:
            return {"ok": False, "error": "bind_failed", "message": "开通状态已变化，请刷新后重试。"}
        return {"ok": True, "wecomBound": True,
                "customerName": updated.get("customerName") or rec.get("customerName") or ""}

    def update_settings(self, tenant_token: str, body: dict[str, Any]) -> dict[str, Any]:
        tenant = self.store.load_tenants().get(tenant_token)
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_missing"}
        cur_s = tenant.get("settings") if isinstance(tenant.get("settings"), dict) else {}
        settings = dict(cur_s)
        if "lowThreshold" in body:
            try:
                settings["lowThreshold"] = max(1.0, min(9999.0, float(body.get("lowThreshold"))))
            except (TypeError, ValueError):
                return {"ok": False, "error": "bad_threshold"}
        if "pollMode" in body:
            mode = str(body.get("pollMode") or "")
            if mode not in (mw.POLL_MODE_INTERVAL, mw.POLL_MODE_FIXED):
                return {"ok": False, "error": "bad_poll_mode"}
            settings["pollMode"] = mode
        if "pollIntervalSeconds" in body:
            try:
                iv = int(float(body.get("pollIntervalSeconds")))
            except (TypeError, ValueError):
                return {"ok": False, "error": "bad_interval"}
            settings["pollIntervalSeconds"] = max(mw.MIN_TENANT_POLL_SECONDS,
                                                  min(mw.MAX_TENANT_POLL_SECONDS, iv))
        if "fixedPollTime" in body:
            parsed = mw.parse_fixed_time(body.get("fixedPollTime"))
            if not parsed:
                return {"ok": False, "error": "bad_fixed_time"}
            settings["fixedPollTime"] = mw.normalize_fixed_time(body.get("fixedPollTime"))
        if "lowAlertEnabled" in body:
            settings["lowAlertEnabled"] = bool(body.get("lowAlertEnabled"))
        self.store.upsert_config(tenant_token, {"settings": settings})
        self.events.add(tenant_token, "settings_saved", True,
                        len(tenant.get("meters") or []), "房东保存轮询设置")
        return {"ok": True}

    def set_meters(self, tenant_token: str, uids: list[str],
                   rooms: dict[str, str] | None = None) -> dict[str, Any]:
        tenant = self.store.load_tenants().get(tenant_token)
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_missing"}
        old_rooms = {str(m.get("uid")): str(m.get("room") or "")
                     for m in tenant.get("meters") or [] if isinstance(m, dict)}
        rooms_provided = isinstance(rooms, dict)
        rooms = rooms if rooms_provided else {}
        cleaned = []
        seen = set()
        for raw in uids[:mw.MAX_METERS_PER_TENANT]:
            uid = str(raw or "").strip()
            if not uid or uid in seen:
                continue
            seen.add(uid)
            if rooms_provided and uid in rooms:
                room = self._manual_room(uid, rooms.get(uid))
            else:
                room = str(old_rooms.get(uid, "") or "")[:100]
            cleaned.append({"uid": uid, "room": room, "pinned": False})
        self.store.upsert_config(tenant_token, {"meters": cleaned})
        self.events.add(tenant_token, "meters_updated", True, len(cleaned), "房东更新轮询电表清单")
        return {"ok": True, "meterCount": len(cleaned)}

    def add_meters_from_platform(self, tenant_token: str, uids: list[str] | None = None) -> dict[str, Any]:
        tenant = self.store.load_tenants().get(tenant_token)
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_missing"}
        settings = tenant.get("settings") if isinstance(tenant.get("settings"), dict) else {}
        link = str(settings.get("queryLink") or "")
        open_id, items = self.platform_items(link)
        valid = {x["uid"] for x in items}
        existing = {str(m.get("uid")) for m in tenant.get("meters") or [] if isinstance(m, dict)}
        wanted = valid if uids is None else {str(x).strip() for x in uids if str(x).strip() in valid}
        merged = list(existing)
        added = []
        for uid in wanted:
            if uid not in existing:
                merged.append(uid)
                added.append(uid)
        # 不传 rooms：set_meters 会保留旧房号备注，新增电表按自动识别显示。
        self.set_meters(tenant_token, merged)
        return {"ok": True, "added": added, "meterCount": len(merged), "items": items}

    def _platform_context(self, tenant: dict[str, Any]) -> tuple[mw.MeterPlatformClient, str, str]:
        settings = tenant.get("settings") if isinstance(tenant.get("settings"), dict) else {}
        link = str(settings.get("queryLink") or "")
        open_id = str(settings.get("openId") or "")
        if not open_id and link:
            open_id = mw.parse_open_id(link)
        if not open_id:
            raise ValueError("缺少电表查询链接，请先重新粘贴公众号链接")
        client = mw.MeterPlatformClient(
            base=str(self.store.svc.get("platform_base") or mw.DEFAULT_BASE),
            timeout=float(self.store.svc.get("request_timeout_seconds", 12)),
            request_interval=float(self.store.svc.get("request_interval_seconds", 1.5)),
        )
        wechat_id = client.index_open_id(open_id)
        return client, wechat_id, open_id

    @staticmethod
    def _valid_platform_uid(uid: str) -> str:
        uid = str(uid or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9_-]{4,32}", uid):
            raise ValueError("电表户号格式不正确，请输入公众号里的完整户号")
        return uid

    def bind_platform_meter(self, tenant_token: str, uid: str, room: str = "") -> dict[str, Any]:
        tenant = self.store.load_tenants().get(tenant_token)
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_missing"}
        uid = self._valid_platform_uid(uid)
        client, wechat_id, _open_id = self._platform_context(tenant)
        platform_status = client.bind_meter(wechat_id, uid)

        existing = [str(m.get("uid") or "") for m in tenant.get("meters") or [] if isinstance(m, dict)]
        rooms = {str(m.get("uid")): str(m.get("room") or "")
                 for m in tenant.get("meters") or [] if isinstance(m, dict)}
        if uid not in existing:
            existing.append(uid)
        if room.strip():
            rooms[uid] = room
        result = self.set_meters(tenant_token, existing, rooms)
        if not result.get("ok"):
            return result
        self.events.add(tenant_token, "meter_bound", True, result.get("meterCount", 0),
                        f"公众号绑定并添加电表 {uid}：{platform_status}")
        result.update({"platform": platform_status, "uid": uid})
        return result

    def unbind_platform_meter(self, tenant_token: str, uid: str) -> dict[str, Any]:
        tenant = self.store.load_tenants().get(tenant_token)
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_missing"}
        uid = self._valid_platform_uid(uid)
        client, wechat_id, _open_id = self._platform_context(tenant)
        items = client.fetch_binding_items(wechat_id)
        bind_id = next((str(x.get("bindId") or "") for x in items
                        if str(x.get("uid") or "") == uid), "")
        if not bind_id:
            return {"ok": False, "error": "platform_bind_not_found",
                    "message": "公众号绑定清单里没有找到该表的绑定ID；可使用“仅停止轮询”移除本地清单。"}
        platform_status = client.unbind_meter(wechat_id, bind_id, uid)

        rooms = {str(m.get("uid")): str(m.get("room") or "")
                 for m in tenant.get("meters") or [] if isinstance(m, dict)}
        uids = [str(m.get("uid") or "") for m in tenant.get("meters") or []
                if isinstance(m, dict) and str(m.get("uid") or "") != uid]
        rooms.pop(uid, None)
        result = self.set_meters(tenant_token, uids, rooms)
        if not result.get("ok"):
            return result
        self.events.add(tenant_token, "meter_unbound", True, result.get("meterCount", 0),
                        f"公众号解绑并删除电表 {uid}：{platform_status}")
        result.update({"platform": platform_status, "uid": uid})
        return result

    def save_wecom(self, tenant: dict[str, Any], user_id: str, enabled: bool = True,
                   nickname: str = "") -> dict[str, Any]:
        if not self.hub:
            return {"ok": False, "error": "notify_unavailable"}
        notify_token = str(tenant.get("notify_user_token") or "")
        if not notify_token:
            return {"ok": False, "error": "notify_user_missing"}
        user_id = str(user_id or "").strip()[:128]
        if enabled and not user_id:
            return {"ok": False, "error": "wecom_user_id_required"}
        payload = {
            "enabled": bool(enabled),
            "userId": user_id,
            "modules": {"meter": True},
        }
        if nickname:
            payload["nickname"] = nickname
        res = self.hub.set_wecom(notify_token, payload)
        return {"ok": True, "wecom": self._wecom_public(notify_token), "raw": res}

    def set_invite_stopped(self, invite_id: str, stopped: bool) -> dict[str, Any] | None:
        """邀请停用状态与运行中租户轮询开关一起切换。"""
        rec = self.invites.set_admin_stopped(invite_id, stopped)
        if not rec:
            return None
        token = str(rec.get("tenantToken") or "")
        if token:
            tenants = self.store.load_tenants()
            tenant = tenants.get(token)
            if isinstance(tenant, dict):
                tenant["admin_stopped"] = bool(stopped)
                tenant["enabled"] = ((not stopped)
                                     and mw.Engine.service_active(tenant))
                self.store.save_tenants(tenants)
        return rec

    def delete_invite_cascade(self, invite_id: str) -> dict[str, Any]:
        """删除邀请并移除对应轮询租户、运行快照和电表本地事件。

        推送中心的投递历史属于审计记录，不在此删除；删除前也不再生成邀请备份。
        """
        invite = next((r for r in self.invites.list_raw_admin()
                       if str(r.get("id") or "") == invite_id), None)
        if not invite:
            return {"ok": False, "error": "invite_not_found"}
        token = str(invite.get("tenantToken") or "")
        notify_token = ""

        tenants = self.store.load_tenants()
        tenant = tenants.pop(token, None) if token else None
        if isinstance(tenant, dict):
            notify_token = str(tenant.get("notify_user_token") or "")
        state_doc = self.store.load_state_doc()
        tenant_state = None
        states = state_doc.get("tenants") if isinstance(state_doc.get("tenants"), dict) else None
        if token and isinstance(states, dict):
            tenant_state = states.pop(token, None)
        event_rows = self.events.list(token, limit=MAX_EVENTS_PER_TENANT) if token else []

        if token:
            self.store.save_tenants(tenants)
            if isinstance(states, dict):
                self.store.save_state_doc(state_doc)
            self.events.delete_tenant(token)

        channel_cleared = False
        if notify_token and self.hub is not None:
            for clearer in ("clear_wecom_user", "clear_wechat"):
                fn = getattr(self.hub, clearer, None)
                if callable(fn):
                    try:
                        fn(notify_token)
                        channel_cleared = True
                    except Exception:
                        pass
            try:
                user = self.hub.store.get_user(notify_token) or {}
                if isinstance(user, dict):
                    user["devices"] = []
                    user["deletedAt"] = _iso()
                    with self.hub.store.lock:
                        doc = self.hub.store.doc()
                        if notify_token in (doc.get("users") or {}):
                            doc["users"][notify_token].update({
                                "devices": [],
                                "wecom": {"enabled": False},
                                "wechat": {"enabled": False},
                                "robot": {"enabled": False},
                                "deletedAt": _iso(),
                            })
                            self.hub.store.save(doc)
                            channel_cleared = True
            except Exception:
                pass

        deleted = self.invites.delete_invite(invite_id)
        if not deleted:
            return {"ok": False, "error": "invite_delete_failed"}
        return {"ok": True, "removedTenant": bool(tenant),
                "removedState": tenant_state is not None,
                "removedEvents": len(event_rows),
                "channelsCleared": channel_cleared,
                "deliveryRecordsKept": True}

    @staticmethod
    def bind_command(code: str) -> str:
        return f"{BIND_CODE_PREFIX}{code}"

    def _ticket_public(self, rec: dict[str, Any], purpose: str) -> dict[str, Any]:
        ticket = self.invites.latest_bind_ticket(rec, purpose)
        if not ticket:
            return {"active": False, "status": "none"}
        status = str(ticket.get("status") or "none")
        expires_epoch = float(ticket.get("expiresEpoch") or 0)
        return {
            "active": status == "issued",
            "status": status,
            "purpose": purpose,
            "expiresAt": ticket.get("expiresAt") or "",
            "remainingSec": max(0, int(expires_epoch - _now())) if status == "issued" else 0,
            "boundMasked": mw.mask_secret(str(ticket.get("boundUserId") or ""), 2, 2)
            if ticket.get("boundUserId") else "",
        }

    def create_bind_code(self, code: str = "", manage_token: str = "") -> dict[str, Any]:
        if manage_token:
            rec, _tenant, err = self.require_manage(manage_token)
            if err or not rec:
                return {"ok": False, **(err or {"error": "invalid_manage_link"})}
            purpose = "manage"
            version = int(rec.get("manageVersion") or 0)
        else:
            normalized = InviteStore.normalize_code(code)
            rec = self.invites.find_by_code(normalized)
            if not rec or self.invites.effective_status(rec) not in ("unused", "activating"):
                return {"ok": False, "error": "code_unavailable"}
            purpose = "activate"
            version = None
        try:
            _ticket, raw = self.invites.issue_bind_ticket(str(rec["id"]), purpose, version)
        except (KeyError, ValueError) as e:
            return {"ok": False, "error": str(e)}
        return {
            "ok": True,
            "purpose": purpose,
            "bindCode": raw,
            "command": self.bind_command(raw),
            "ttlSec": BIND_CODE_TTL_SEC,
            "expiresAt": _iso(_now() + BIND_CODE_TTL_SEC),
            "state": self._ticket_public(self.invites.get(str(rec["id"])) or rec, purpose),
        }

    def bind_code_state(self, code: str = "", manage_token: str = "") -> dict[str, Any]:
        if manage_token:
            rec, tenant, err = self.require_manage(manage_token)
            if err or not rec or not tenant:
                return {"ok": False, **(err or {"error": "invalid_manage_link"})}
            purpose = "manage"
            result: dict[str, Any] = {
                "ok": True,
                "state": self._ticket_public(rec, purpose),
                "wecom": self._wecom_public(str(tenant.get("notify_user_token") or "")),
            }
            return result

        normalized = InviteStore.normalize_code(code)
        rec = self.invites.find_by_code(normalized)
        if not rec or self.invites.effective_status(rec) not in ("unused", "activating"):
            return {"ok": False, "error": "code_unavailable"}
        state = self._ticket_public(rec, "activate")
        if rec.get("pendingWecomUserId"):
            state["boundMasked"] = mw.mask_secret(str(rec.get("pendingWecomUserId")), 2, 2)
            if state.get("status") in ("issued", "none"):
                state["status"] = "used"
                state["active"] = False
        return {"ok": True, "state": state}

    def _inbound_rate_allowed(self, user_id: str) -> bool:
        """单进程轻量防刷：同一企微成员 10 分钟内最多 20 条绑定消息。"""
        cutoff = _now() - BIND_CODE_TTL_SEC
        with self._inbound_rate_lock:
            rows = [ts for ts in self._inbound_failures.get(user_id, []) if ts >= cutoff]
            if len(rows) >= 20:
                self._inbound_failures[user_id] = rows
                return False
            rows.append(_now())
            self._inbound_failures[user_id] = rows
            return True

    def handle_wecom_inbound(self, payload: dict[str, Any], host_base: str = "") -> dict[str, Any]:
        user_id = str((payload or {}).get("userId") or (payload or {}).get("fromUserName") or "").strip()
        msg_id = str((payload or {}).get("msgId") or "").strip()
        content = str((payload or {}).get("content") or "")
        user_name = str((payload or {}).get("userName")
                        or (payload or {}).get("nickname") or "").strip()[:40]
        if not user_id:
            return {"ok": False, "error": "missing_user_id", "reply": ""}
        if not self._inbound_rate_allowed(user_id):
            return {"ok": False, "error": "rate_limited",
                    "reply": "操作过于频繁，请 10 分钟后再试，或直接联系管理员。"}

        ip_command = self.handle_wecom_ip_command(user_id, content)
        if ip_command is not None:
            return ip_command

        online_command = self.handle_wecom_online_check(user_id, content)
        if online_command is not None:
            return online_command

        bind_enabled = self.wecom_commands.enabled("bind")
        code = InviteStore.parse_bind_message(content) if bind_enabled else None
        if not code:
            direct_query = None
            if self.wecom_commands.enabled("query"):
                direct_query = self.query_meter_for_wecom(user_id, content)
            if direct_query is not None:
                return direct_query
            if self.wecom_commands.match_exact(content, "manage"):
                return self.handle_manage_link_request(user_id, host_base)
            if self.wecom_commands.match_exact(content, "onboard"):
                return self.handle_onboard_request(user_id, user_name, host_base)
            if bind_enabled and re.search(r"BD|绑定", content, flags=re.IGNORECASE):
                return {"ok": True, "reply": "请发送「开通」获取开通地址；若页面已生成 BD 指令，请直接发送完整的 BD 开头内容。"}
            return {"ok": True, "reply": "", "ignored": True}

        rec, ticket, err, duplicate = self.invites.consume_bind_code(
            code, user_id, msg_id, user_name=user_name)
        if duplicate:
            return {"ok": True, "duplicate": True, "reply": ""}
        if err or not rec or not ticket:
            messages = {
                "code_expired": "绑定码已过期，请返回开通页面重新生成。",
                "code_used": "该绑定码已使用。若需更换微信，请返回页面重新生成绑定码。",
                "code_unavailable": "绑定码已失效，请返回页面重新生成。",
                "invite_unavailable": "当前开通链接已失效，请联系房东服务人员。",
                "manage_unavailable": "管理链接已失效，请重新打开管理页后再生成绑定码。",
            }
            return {"ok": False, "error": err or "invalid_code",
                    "reply": messages.get(err, "绑定码不正确，请核对页面上的 BD 指令后重新发送。")}

        invite_id = str(rec.get("id") or "")
        purpose = str(ticket.get("purpose") or "activate")
        if purpose == "activate":
            updated = self.invites.attach_pending_wecom(
                invite_id, user_id, user_name, claim_id="")
            if not updated:
                return {"ok": False, "error": "invite_unavailable",
                        "reply": "开通状态已变化，请返回开通页面刷新后重试。"}
            return {"ok": True, "purpose": purpose, "bound": True,
                    "reply": "绑定码确认成功，请返回开通页面继续完成开通。"}

        _fresh, tenant, manage_err = self.require_manage(
            self.invites.manage_token_for(invite_id))
        if manage_err or not tenant:
            return {"ok": False, "error": "manage_unavailable",
                    "reply": "管理链接已失效，请重新打开管理页后再试。"}
        tenant["__token"] = str(rec.get("tenantToken") or "")
        bound_name = user_name or str(ticket.get("boundUserName") or "")
        if bound_name:
            tenant["device"] = "网页"
            tenant["username"] = bound_name
            tenant_token = str(rec.get("tenantToken") or "")
            stored_tenants = self.store.load_tenants()
            if tenant_token in stored_tenants and isinstance(stored_tenants[tenant_token], dict):
                stored_tenants[tenant_token]["device"] = "网页"
                stored_tenants[tenant_token]["username"] = bound_name
                self.store.save_tenants(stored_tenants)
        save = self.save_wecom(tenant, user_id, True, nickname=bound_name)
        notify_token = str(tenant.get("notify_user_token") or "")
        if not save.get("ok"):
            self.events.add(str(tenant["__token"]), "wecom_bind_code", False, 0,
                            "绑定码已验证，但保存企微 UserID 失败：" + str(save.get("error") or "")[:180])
            return {"ok": False, "error": "save_failed",
                    "reply": "身份已验证，但系统保存失败，请稍后在管理页重试或使用手动 UserID。"}

        test_ok = False
        test_message = ""
        try:
            test_res = self.hub.test_wecom(notify_token) if self.hub else {"ok": False}
            test_ok = bool(test_res.get("ok"))
            test_message = str(test_res.get("error") or test_res.get("message") or "")[:200]
        except Exception as e:
            test_message = str(e)[:200]
        self.events.add(
            str(tenant["__token"]), "wecom_bind_code", test_ok, 0,
            "绑定码自动绑定并测试成功" if test_ok
            else f"绑定码已绑定，测试消息未确认成功：{test_message}",
        )
        if test_ok:
            reply = "绑定成功，电表告警以后会发到这个企业微信会话；测试消息已发送，请查收。"
        else:
            reply = "绑定成功，但测试消息暂时未发送成功，可稍后在管理页点“保存并测试”重试。"
        return {"ok": True, "purpose": "manage", "bound": True, "testOk": test_ok,
                "reply": reply}

    def oauth_start(self, host_base: str, purpose: str,
                    code: str = "", manage_token: str = "") -> dict[str, Any]:
        if not WECOM_OAUTH_ENABLED:
            return {"ok": False, "error": "oauth_disabled",
                    "message": "当前版本仅支持手动填写企业微信 UserID"}
        if not self.hub:
            return {"ok": False, "error": "notify_unavailable"}
        invite_id = ""
        if purpose == "activate":
            rec = self.invites.find_by_code(code)
            if not rec or self.invites.effective_status(rec) not in ("unused", "activating"):
                return {"ok": False, "error": "code_unavailable"}
            invite_id = str(rec["id"])
        elif purpose == "manage":
            rec, _tenant, err = self.require_manage(manage_token)
            if err or not rec:
                return {"ok": False, **(err or {"error": "invalid_manage_link"})}
            invite_id = str(rec["id"])
        else:
            return {"ok": False, "error": "bad_purpose"}

        state = self.invites.oauth_state_for(invite_id, purpose)
        redirect_uri = host_base.rstrip("/") + "/m/wecom/callback"
        res = self.hub.wecom_oauth_start(redirect_uri, state)
        if not res.get("ok") or not res.get("url"):
            return {"ok": False, "error": "oauth_start_failed",
                    "message": str(res.get("message") or res.get("error") or "企业微信授权入口生成失败")[:300]}
        return {"ok": True, "url": res["url"]}

    def oauth_callback(self, code: str, state: str) -> dict[str, Any]:
        if not WECOM_OAUTH_ENABLED:
            return {"ok": False, "error": "oauth_disabled",
                    "message": "一键获取未开放，请返回页面手动填写企业微信 UserID。"}
        if not self.hub:
            return {"ok": False, "message": "通知服务不可用"}
        purpose = self._oauth_purpose_unverified(state)
        if purpose not in ("activate", "manage"):
            return {"ok": False, "message": "授权状态无效，请返回原页面重新点击一键绑定"}
        payload = self.invites.verify_oauth_state(state, purpose)
        if not payload:
            return {"ok": False, "message": "授权状态已过期或链接已失效，请返回原页面重新点击一键绑定"}
        exchange = self.hub.wecom_oauth_user(str(code or ""))
        if not exchange.get("ok") or not exchange.get("userId"):
            return {"ok": False, "message": str(exchange.get("message") or exchange.get("error") or "未获取到企业微信身份")}
        user_id = str(exchange["userId"])
        rec = payload["rec"]
        invite_id = str(rec["id"])

        if purpose == "activate":
            self.invites.attach_pending_wecom(invite_id, user_id, claim_id="")
            return {"ok": True, "purpose": "activate",
                    "message": "企业微信身份已获取，请返回开通页继续确认开通。"}

        manage_token = self.invites.manage_token_for(invite_id)
        _rec, tenant, err = self.require_manage(manage_token)
        if err or not tenant:
            return {"ok": False, "message": "管理链接已失效，请重新打开管理页后再授权"}
        tenant["__token"] = str(rec.get("tenantToken") or "")
        save = self.save_wecom(tenant, user_id, True)
        if not save.get("ok"):
            return {"ok": False, "message": "身份已获取，但保存失败：" + str(save.get("error") or "")}
        notify_token = str(tenant.get("notify_user_token") or "")
        test_ok = False
        test_message = ""
        try:
            test_res = self.hub.test_wecom(notify_token)
            test_ok = bool(test_res.get("ok"))
            test_message = str(test_res.get("error") or test_res.get("message") or "")[:200]
        except Exception as e:
            test_message = str(e)[:200]
        self.events.add(str(rec.get("tenantToken") or ""), "wecom_oauth", test_ok, 0,
                        "企业微信一键绑定并测试成功" if test_ok else f"已绑定，测试消息未确认成功：{test_message}")
        return {"ok": True, "purpose": "manage", "testOk": test_ok,
                "message": "企业微信已绑定，测试消息已提交。" if test_ok else "企业微信身份已保存，但测试消息发送失败，可稍后在管理页重试。",
                "managePath": "/m/manage"}

    @staticmethod
    def _oauth_purpose_unverified(state: str) -> str:
        try:
            body = str(state or "").split(".", 1)[0]
            payload = json.loads(_b64url_decode(body).decode("utf-8"))
            return str(payload.get("pur") or "")
        except Exception:
            return ""

    def test_push(self, tenant: dict[str, Any]) -> dict[str, Any]:
        if not self.hub:
            return {"ok": False, "error": "notify_unavailable"}
        notify_token = str(tenant.get("notify_user_token") or "")
        if not notify_token:
            return {"ok": False, "error": "notify_user_missing"}
        res = self.hub.dispatch(
            notify_token, "meter", "test",
            "电表值守测试", "如果你收到这条消息，说明企业微信/备选通道推送正常。")
        wecom_ok = bool((res.get("wecom") or {}).get("ok"))
        ok = bool(res.get("ok")) or wecom_ok or bool((res.get("wechat") or {}).get("ok"))
        self.events.add(str(tenant.get("__token") or ""), "test_push", ok, 0,
                        "测试推送成功" if ok else str(res.get("reason") or "推送失败"))
        return {"ok": ok, "result": {k: v for k, v in res.items() if k not in ("events",)}}

    def renew(self, rec: dict[str, Any], code: str) -> dict[str, Any]:
        tenant = self.store.load_tenants().get(str(rec.get("tenantToken") or ""))
        if not isinstance(tenant, dict):
            return {"ok": False, "error": "tenant_missing"}
        settings = tenant.get("settings") if isinstance(tenant.get("settings"), dict) else {}
        old_open_id = str(settings.get("openId") or mw.parse_open_id(str(settings.get("queryLink") or "")))
        updated_old, _new, err = self.invites.redeem_renewal(rec["id"], code, old_open_id)
        if err:
            return {"ok": False, "error": err if isinstance(err, str) else "renewal_failed"}
        expires = float((updated_old or {}).get("serviceExpiresAt") or 0)
        tenants = self.store.load_tenants()
        token = str(rec.get("tenantToken") or "")
        if token in tenants:
            tenants[token]["service_expires_at"] = expires
            # 按已确认的现行业务规则：续费成功同时清除管理员停用并恢复启用。
            tenants[token]["admin_stopped"] = False
            tenants[token]["enabled"] = True
            self.store.save_tenants(tenants)
        try:
            state_doc = self.store.load_state_doc()
            tenant_state = state_doc.get("tenants", {}).get(token)
            if isinstance(tenant_state, dict):
                tenant_state.pop("service_reminders", None)
                if tenant_state.get("last_error") == "service_expired":
                    tenant_state["last_error"] = ""
                self.store.save_state_doc(state_doc)
        except Exception:
            # 状态标记清理失败不能回滚已经成功的续费；下一轮提醒幂等判断仍可兜底。
            pass
        self.events.add(token, "renewed", True, len(tenant.get("meters") or []), "使用新邀请码续期")
        return {"ok": True, "serviceExpiresAt": _iso(expires) if expires else "永久"}


# ---------------------------------------------------------------------------
# HTTP 路由与移动端页面（纯标准库，无构建步骤）
# ---------------------------------------------------------------------------

H5_CSS = """
:root{--bg:#f5f7fb;--card:#fff;--line:#e7eaf0;--text:#172033;--muted:#7a8499;--blue:#2563eb;--green:#16a34a;--red:#dc2626;--amber:#d97706}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 -apple-system,BlinkMacSystemFont,'Segoe UI','PingFang SC','Microsoft YaHei',sans-serif}
.wrap{max-width:720px;margin:0 auto;padding:18px 14px 42px}.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px;margin-bottom:14px;box-shadow:0 6px 22px rgba(20,40,80,.05)}
h1{font-size:21px;margin:4px 0 8px}h2{font-size:16px;margin:0 0 12px}.sub{color:var(--muted);font-size:13px;margin:0 0 14px}.field{margin-bottom:12px}label{display:block;font-weight:600;font-size:13px;margin-bottom:6px}
input,select,textarea{width:100%;border:1px solid var(--line);border-radius:10px;padding:11px 12px;font-size:15px;background:#fff;color:var(--text)}textarea{min-height:82px;resize:vertical}.row{display:flex;gap:9px;flex-wrap:wrap;align-items:center}.row>*{flex:1;min-width:120px}.btn{border:0;border-radius:11px;padding:11px 14px;font-weight:700;background:var(--blue);color:#fff;cursor:pointer}.btn.secondary{background:#eef2ff;color:#2846c7}.btn.ghost{background:#f1f4f8;color:#334155}.btn.danger{background:#fee2e2;color:var(--red)}.btn.sm{padding:7px 10px;font-size:12px;border-radius:8px;flex:none;min-width:auto}
.btn:disabled{opacity:.55;cursor:not-allowed}.tag{display:inline-flex;align-items:center;gap:5px;border-radius:999px;padding:3px 9px;font-size:12px;font-weight:700;background:#eef2f7;color:#526071}.tag.green{background:#dcfce7;color:var(--green)}.tag.red{background:#fee2e2;color:var(--red)}.tag.amber{background:#fef3c7;color:var(--amber)}.tag.gray{background:#eef2f7;color:#64748b}
.meter{border:1px solid var(--line);border-radius:12px;padding:11px;margin:9px 0}.meter b{font-size:15px}.meter .grid{display:grid;grid-template-columns:repeat(3,1fr);gap:8px;margin-top:8px}.num{font-weight:800;font-size:17px}.muted{color:var(--muted);font-size:12px}.events{max-height:260px;overflow:auto}.ev{padding:8px 0;border-bottom:1px solid var(--line);font-size:13px}.ev:last-child{border-bottom:0}.ok{color:var(--green)}.bad{color:var(--red)}.qr{max-width:220px;border:1px solid var(--line);border-radius:12px;padding:8px;background:#fff}.hide{display:none}.toast{position:fixed;left:50%;bottom:24px;transform:translateX(-50%);background:#111827;color:#fff;padding:10px 14px;border-radius:10px;font-size:13px;max-width:90vw;z-index:9}.copybox{background:#0f172a;color:#dbeafe;border-radius:10px;padding:10px;font-size:12px;word-break:break-all;user-select:text;-webkit-user-select:text;-webkit-touch-callout:default;cursor:text}.checkline{display:flex;gap:9px;align-items:flex-start;padding:9px;border:1px solid var(--line);border-radius:10px;margin:8px 0}.checkline input[type=checkbox]{width:auto;margin-top:4px}.checkline .room-input{margin-top:7px;min-width:0}.room-edit{min-width:150px;flex:2}.spark{width:100%;height:48px;margin-top:8px}.spark polyline{fill:none;stroke:#2563eb;stroke-width:2}.spark .area{fill:rgba(37,99,235,.10);stroke:none}.kpi{display:grid;grid-template-columns:repeat(2,1fr);gap:9px}.kpi .box{background:#f8fafc;border:1px solid var(--line);border-radius:12px;padding:11px}.kpi b{display:block;font-size:19px}.admin-table{width:100%;border-collapse:collapse;font-size:13px}.admin-table th,.admin-table td{border-bottom:1px solid var(--line);padding:9px;text-align:left;vertical-align:top}.admin-table th{background:#f8fafc}.tablewrap{overflow:auto}
.admin-page{background:#fff}.admin-page .wrap{max-width:1280px}
.table-card-head{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-bottom:10px;flex-wrap:wrap}.table-card-title{font-weight:800;font-size:15px}.table-card-title small{display:block;color:var(--muted);font-weight:400;font-size:12px;margin-top:2px}
.meter-table{min-width:900px;font-size:12px}.meter-table th,.meter-table td{white-space:nowrap}.meter-table .room-input{width:126px;padding:7px 8px;font-size:12px}.meter-table .room-sub{margin-top:4px;max-width:150px;overflow:hidden;text-overflow:ellipsis}.meter-actions{display:flex;gap:6px;flex-wrap:wrap}.meter-actions .btn{padding:6px 9px;font-size:12px}.meter-search{max-width:240px;height:34px;padding:7px 10px;font-size:13px}
html.embed-admin body{background:#fff}html.embed-admin .wrap{max-width:none;margin:0;padding:0}html.embed-admin .card{border:0;border-radius:0;box-shadow:none;margin-bottom:12px}html.embed-admin .embed-hide{display:none!important}
"""

COPY_JS = r"""<script>
function copyText(text){
  text=String(text==null?'':text);
  if(!text)return Promise.resolve(false);
  if(window.isSecureContext&&navigator.clipboard&&navigator.clipboard.writeText){
    return navigator.clipboard.writeText(text).then(function(){return true}).catch(function(){return legacyCopy(text)});
  }
  return Promise.resolve(legacyCopy(text));
}
function legacyCopy(text){
  var ta=document.createElement('textarea');
  ta.value=text;
  ta.setAttribute('readonly','');
  ta.style.position='fixed';ta.style.top='0';ta.style.left='0';
  ta.style.width='1px';ta.style.height='1px';ta.style.opacity='0';ta.style.fontSize='16px';
  document.body.appendChild(ta);
  var selection=document.getSelection();
  var saved=selection&&selection.rangeCount?selection.getRangeAt(0):null;
  var ok=false;
  try{
    ta.focus();ta.select();ta.setSelectionRange(0,text.length);
    ok=document.execCommand('copy');
  }catch(e){ok=false}
  document.body.removeChild(ta);
  if(saved&&selection){try{selection.removeAllRanges();selection.addRange(saved)}catch(e){}}
  return ok;
}
function copyValue(text,okMsg){
  return copyText(text).then(function(ok){
    if(typeof toast==='function')toast(ok?(okMsg||'已复制'):'复制失败，请长按文本手动复制');
    return ok;
  });
}
</script>"""

INVITE_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>电表值守开通</title><style>__CSS__</style></head><body><div class="wrap">
<div class="card"><h1>电表云端值守</h1><p class="sub">输入邀请码并按提示绑定电表查询链接。一个邀请码对应一个电表查询身份，其下可选择多块电表。</p>
<div class="field"><label>邀请码</label><input id="code" inputmode="text" placeholder="" autocomplete="off" autocapitalize="characters" spellcheck="false"></div>
<button class="btn" id="checkBtn" onclick="checkCode()">下一步</button><div id="codeMsg" class="sub"></div></div>
<div id="stepReg" class="hide">
<div class="card"><h2>设置登录账号（手机号 + 密码）</h2><p class="sub">以后统一用「手机号 + 密码」从固定地址登录管理，不再使用专属链接。手机号仅用于登录和找回，请如实填写。</p>
<div class="field"><label>手机号（11 位，即登录账号）</label><input id="regPhone" type="tel" inputmode="numeric" maxlength="11" autocomplete="username" placeholder="请输入 11 位手机号"></div>
<div class="field"><label>设置密码（至少 8 位，含字母和数字）</label><input id="regPwd" type="password" autocomplete="new-password" placeholder="至少 8 位，含字母和数字"></div>
<div class="field"><label>确认密码</label><input id="regPwd2" type="password" autocomplete="new-password" placeholder="再输入一次密码"></div>
<div id="regMsg" class="sub"></div>
<div class="row"><button class="btn" id="regBtn" onclick="registerAccount(this)">注册并继续开通</button><button class="btn ghost" onclick="location.href='/m/'">已有账号，去登录</button></div>
</div>
</div>
<div id="step2" class="hide">
<div class="card"><h2>开通第 1 步：粘贴电表查询链接</h2><p class="sub">在电表公众号里复制查询入口链接，粘贴到下面。服务器只用于查询电量和状态。</p>
<textarea id="link" placeholder="粘贴包含 openId 的完整链接"></textarea><div class="row"><button class="btn secondary" id="loadMetersBtn" onclick="loadMeters()">读取电表清单</button></div><div id="linkMsg" class="sub"></div><div id="meterPick"></div></div>
<div class="card"><h2>开通第 2 步：提醒设置</h2>
<div class="row"><div class="field"><label>低电量阈值（度）</label><input id="threshold" type="number" min="1" value="30"></div>
<div class="field"><label>轮询方式</label><select id="pollMode" onchange="pollModeChange()"><option value="interval">按间隔</option><option value="fixed">每天固定时间</option></select></div></div>
<div class="row"><div class="field" id="intervalBox"><label>间隔（秒，3600-43200）</label><input id="interval" type="number" min="3600" max="43200" step="3600" value="3600"></div>
<div class="field hide" id="fixedBox"><label>固定时间</label><input id="fixedTime" type="time" value="08:00"></div>
<div class="field"><label>低电量提醒</label><select id="lowAlertEnabled"><option value="1">开启</option><option value="0">关闭</option></select></div></div>
</div>
<div class="card"><h2>开通第 3 步：房东微信提醒</h2><p class="sub">从微信发送「开通」进入时会自动识别当前微信；若自动识别失败，可生成一次性 BD 绑定指令，不需要手动找 UserID。</p>
<div id="qrBox" class="hide"><img id="qr" class="qr" alt="企业微信微信插件二维码"></div>
<div id="claimOkBox" class="checkline hide"><span class="ok">当前微信身份已自动获取，可直接确认开通。</span></div>
<div class="field"><button class="btn secondary" type="button" onclick="createActivateBind()">生成 BD 绑定指令</button></div>
<div id="activateBindBox" class="hide">
  <div class="copybox" id="activateBindCmd"></div>
  <div class="row" style="margin:9px 0"><button class="btn ghost sm" type="button" onclick="copyActivateBind()">复制指令</button><button class="btn ghost sm" type="button" onclick="createActivateBind()">重新生成</button></div>
  <div id="activateBindStatus" class="sub">等待发送…</div>
</div>
<details style="margin-top:10px"><summary class="muted">无法自动绑定时，手动填写 UserID</summary>
  <div class="field" style="margin-top:10px"><input id="wecomUserId" placeholder="例如 ZhangSan"></div>
</details>
<button class="btn" id="activateBtn" onclick="activate()" style="margin-top:12px">确认开通</button><div id="actMsg" class="sub"></div></div>
</div>
<div id="done" class="card hide"><h2>开通成功</h2><p class="sub">以后请用手机号 + 密码登录下面的固定地址，查看电量、增减电表和修改设置；地址固定不变，忘记密码可联系管理员重置。</p><div id="wecomWarn" class="sub"></div><div class="copybox" id="manageUrl"></div><div class="row" style="margin-top:12px"><button class="btn" onclick="copyManage()">复制登录地址</button><a class="btn secondary" id="openManage">进入管理页</a></div></div>
</div><script>
let INV=null, ITEMS=[], ACT_ID='', CLAIM='', CLAIM_BOUND=false;
let ME=null;
const ME_READY=fetch('/api/meter-h5/auth/me',{credentials:'same-origin'}).then(function(r){return r.ok?r.json():null}).then(function(d){if(d&&d.ok)ME=d.account}).catch(function(){});
function toast(m){let d=document.createElement('div');d.className='toast';d.textContent=m;document.body.appendChild(d);setTimeout(()=>d.remove(),2600)}
async function api(url,data){const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data||{})});return r.json()}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function inviteError(d,fallback){const map={invalid_code:'邀请码无效，请核对后重新输入。',code_expired:'邀请码已过期，请联系管理员重新生成。',code_revoked:'邀请码已作废，请联系管理员重新生成。',code_used:'邀请码已使用，请直接用手机号登录。',code_unavailable:'邀请码当前不可用，可能已过期、已使用，或页面停留在旧邀请码；请重新打开最新邀请链接。',activation_in_progress:'正在读取电表清单，请勿重复点击；若长时间无响应，请刷新页面后重试。',activation_expired:'开通处理已超时，请重新读取电表清单。'};return (d&&d.message)||map[d&&d.error]||(d&&d.error)||fallback}
function pollModeChange(){const fixed=document.getElementById('pollMode').value==='fixed';document.getElementById('fixedBox').classList.toggle('hide',!fixed);document.getElementById('intervalBox').classList.toggle('hide',fixed)}
async function checkCode(){const code=document.getElementById('code').value.trim();const d=await api('/api/meter-h5/inspect',{code});if(!d.ok){INV=null;stopActivateBindPoll();document.getElementById('step2').classList.add('hide');document.getElementById('codeMsg').innerHTML='<span class="bad">'+inviteError(d,'邀请码无效')+'</span>';return}INV=d;INV.code=d.code||code;ACT_ID='';localStorage.removeItem('meter_act_id');document.getElementById('linkMsg').textContent='';document.getElementById('meterPick').innerHTML='';stopActivateBindPoll();document.getElementById('activateBindBox').classList.add('hide');document.getElementById('claimOkBox').classList.add('hide');CLAIM_BOUND=false;document.getElementById('wecomUserId').value='';document.getElementById('codeMsg').innerHTML='<span class="ok">有效：'+(d.customerName||'电表房东')+' · '+d.servicePeriod+(d.wecomBound?' · 企业微信身份已获取':'')+'</span>';document.getElementById('threshold').value=d.settings.lowThreshold||30;document.getElementById('interval').value=d.settings.pollIntervalSeconds||3600;document.getElementById('pollMode').value=d.settings.pollMode||'interval';document.getElementById('fixedTime').value=d.settings.fixedPollTime||'08:00';document.getElementById('lowAlertEnabled').value=d.settings.lowAlertEnabled===false?'0':'1';pollModeChange();goRegisterOrStep2()}
async function loadQr(){const d=await api('/api/meter-h5/wecom-qr',{code:INV.code});if(d.ok&&(d.data||d.url)){document.getElementById('qr').src=d.data||d.url;document.getElementById('qrBox').classList.remove('hide')}}
async function bindClaim(){
  if(!CLAIM||CLAIM_BOUND||!INV||!INV.code)return;
  const box=document.getElementById('activateBindBox'),status=document.getElementById('activateBindStatus');
  box.classList.remove('hide');status.innerHTML='正在识别微信身份…';
  const d=await api('/api/meter-h5/claim-bind',{code:INV.code,claim:CLAIM});
  if(d.ok){
    CLAIM_BOUND=true;INV.wecomBound=true;
    document.getElementById('claimOkBox').classList.remove('hide');
    status.innerHTML='<span class="ok">已通过微信开通指令自动识别，可直接确认开通。</span>';
    document.getElementById('codeMsg').innerHTML='<span class="ok">有效：'+esc(INV.customerName||'电表房东')+' · '+esc(INV.servicePeriod||'')+' · 企业微信身份已获取</span>';
  }else{
    status.innerHTML='<span class="bad">'+esc(d.message||'自动识别失败，可使用下方 BD 指令。')+'</span>';
  }
}
let ACT_BIND_TIMER=null;
function stopActivateBindPoll(){if(ACT_BIND_TIMER){clearInterval(ACT_BIND_TIMER);ACT_BIND_TIMER=null}}
function bindStatusText(st){
  if(!st)return '等待生成绑定指令';
  if(st.status==='used')return '<span class="ok">已识别微信身份，可以继续开通。</span>';
  if(st.status==='expired')return '<span class="bad">绑定码已过期，请重新生成。</span>';
  if(st.status==='superseded')return '<span class="bad">该指令已被新指令替代。</span>';
  if(st.status==='revoked')return '<span class="bad">当前开通状态已变化，请刷新页面。</span>';
  if(st.active)return '请在企业微信应用会话发送指令，页面会自动识别（剩余 '+Math.ceil((st.remainingSec||0)/60)+' 分钟）';
  return '等待发送…';
}
function renderActivateBind(d){
  const box=document.getElementById('activateBindBox'),status=document.getElementById('activateBindStatus');
  box.classList.remove('hide');
  if(d.command)document.getElementById('activateBindCmd').textContent=d.command;
  if(d.state)status.innerHTML=bindStatusText(d.state);
  if(d.state&&['used','expired','superseded','revoked'].includes(d.state.status))stopActivateBindPoll();
}
async function createActivateBind(){
  if(!INV||!INV.code){toast('请先确认邀请码');return}
  stopActivateBindPoll();
  const status=document.getElementById('activateBindStatus');
  document.getElementById('activateBindBox').classList.remove('hide');
  status.textContent='正在生成…';
  const d=await api('/api/meter-h5/bind-code/create',{code:INV.code});
  if(!d.ok){status.innerHTML='<span class="bad">'+esc(d.message||d.error||'生成失败')+'</span>';return}
  renderActivateBind(d);
  ACT_BIND_TIMER=setInterval(pollActivateBind,2500);
}
async function pollActivateBind(){
  if(!INV||!INV.code)return stopActivateBindPoll();
  const d=await api('/api/meter-h5/bind-code/state',{code:INV.code});
  if(d.ok)renderActivateBind(d);
}
function copyActivateBind(){return copyValue(document.getElementById('activateBindCmd').textContent,'已复制，请发到企业微信会话')}
function showStep2(){document.getElementById('step2').classList.remove('hide');loadQr();if(CLAIM)bindClaim()}
async function goRegisterOrStep2(){
  await ME_READY;
  if(ME&&ME.phone){showStep2();return}
  document.getElementById('stepReg').classList.remove('hide');
  document.getElementById('step2').classList.add('hide');
  var rp=document.getElementById('regPhone');if(rp)rp.focus();
}
async function registerAccount(btn){
  const phone=document.getElementById('regPhone').value.trim();
  const pwd=document.getElementById('regPwd').value;
  const pwd2=document.getElementById('regPwd2').value;
  const msg=document.getElementById('regMsg');msg.textContent='';
  if(!/^1[0-9]{10}$/.test(phone)){msg.innerHTML='<span class="bad">请输入正确的 11 位手机号</span>';return}
  if(pwd.length<8||!/[A-Za-z]/.test(pwd)||!/[0-9]/.test(pwd)){msg.innerHTML='<span class="bad">密码至少 8 位，且需同时包含字母和数字</span>';return}
  if(pwd!==pwd2){msg.innerHTML='<span class="bad">两次输入的密码不一致</span>';return}
  if(btn)btn.disabled=true;
  try{
    const d=await api('/api/meter-h5/auth/register',{code:INV.code,phone,password:pwd});
    if(!d.ok){
      if(d.error==='phone_exists'){msg.innerHTML='<span class="bad">该手机号已注册，请直接 <a href="/m/">登录</a>；若忘记密码请联系管理员重置。</span>'}
      else if(d.error==='invite_bound'){msg.innerHTML='<span class="bad">该邀请码已绑定其他手机号，如需更换请联系管理员。</span>'}
      else{msg.innerHTML='<span class="bad">'+(d.message||d.error||'注册失败')+'</span>'}
      return;
    }
    ME=d.account||{phone:phone};
    document.getElementById('stepReg').classList.add('hide');
    showStep2();
  }finally{if(btn)btn.disabled=false}
}
async function loadMeters(){
  const btn=document.getElementById('loadMetersBtn');
  const link=document.getElementById('link').value.trim();
  if(!INV||!INV.code){document.getElementById('linkMsg').innerHTML='<span class="bad">邀请状态已失效，请重新输入并校验邀请码。</span>';return}
  if(btn)btn.disabled=true;
  document.getElementById('linkMsg').textContent='正在向电表平台验证并拉取清单…';
  try{
    const d=await api('/api/meter-h5/bindings',{code:INV.code,queryLink:link,activationId:ACT_ID});
    if(!d.ok){document.getElementById('linkMsg').innerHTML='<span class="bad">'+inviteError(d,'读取失败')+'</span>';return}
    ACT_ID=d.activationId||ACT_ID;ITEMS=d.items||[];
    document.getElementById('linkMsg').innerHTML='<span class="ok">读取到 '+ITEMS.length+' 块电表，默认全选</span>';
    document.getElementById('meterPick').innerHTML=ITEMS.map(x=>'<div class="checkline"><input type="checkbox" value="'+esc(x.uid)+'" checked><span style="flex:1;min-width:0"><div class="muted">户号 '+esc(x.uid)+'</div><input class="room-input" data-room-uid="'+esc(x.uid)+'" placeholder="房号/备注，如 101房" value="'+esc(x.roomDisplay||'')+'"></span></div>').join('');
  }catch(e){
    document.getElementById('linkMsg').innerHTML='<span class="bad">网络异常，清单读取中断，请重试。</span>';
  }finally{if(btn)btn.disabled=false}
}
async function activate(){const uids=[...document.querySelectorAll('#meterPick input[type=checkbox]:checked')].map(x=>x.value);if(!ITEMS.length){toast('请先读取电表清单');return}const rooms={};document.querySelectorAll('[data-room-uid]').forEach(i=>{if(uids.includes(i.dataset.roomUid))rooms[i.dataset.roomUid]=i.value});const body={code:INV.code,activationId:ACT_ID,queryLink:document.getElementById('link').value.trim(),uids,rooms,wecomUserId:document.getElementById('wecomUserId').value.trim(),lowThreshold:document.getElementById('threshold').value,pollMode:document.getElementById('pollMode').value,pollIntervalSeconds:document.getElementById('interval').value,fixedPollTime:document.getElementById('fixedTime').value,lowAlertEnabled:document.getElementById('lowAlertEnabled').value==='1'};document.getElementById('activateBtn').disabled=true;const d=await api('/api/meter-h5/activate',body);document.getElementById('activateBtn').disabled=false;if(!d.ok){document.getElementById('actMsg').innerHTML='<span class="bad">'+inviteError(d,'开通失败')+'</span>';if(d.activationId){ACT_ID=d.activationId}return}ACT_ID='';stopActivateBindPoll();document.getElementById('step2').classList.add('hide');document.getElementById('done').classList.remove('hide');var __fixedUrl=location.origin+'/m/manage';document.getElementById('manageUrl').textContent=__fixedUrl;document.getElementById('openManage').href=__fixedUrl;setTimeout(function(){location.href=__fixedUrl},1200);const wt=d.wecom&&d.wecom.test;document.getElementById('wecomWarn').innerHTML=(d.wecom&&d.wecom.configured&&wt&&wt.ok===false)?'<span class="bad">企业微信已保存，但测试消息未送达：'+esc(wt.error||'请进入管理页检查 UserID/应用可见范围')+'。管理链接仍可正常使用。</span>':'';toast('开通成功，共 '+d.meterCount+' 块表')}
function copyManage(){return copyValue(document.getElementById('manageUrl').textContent,'管理链接已复制')}
(function(){try{localStorage.removeItem('meter_invite_code');localStorage.removeItem('meter_act_id')}catch(e){}const u=new URL(location.href);CLAIM=u.searchParams.get('claim')||'';const c=u.searchParams.get('c')||'';if(c){document.getElementById('code').value=c;checkCode()}})();
</script></body></html>
"""

MANAGE_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>电表管理</title><style>__CSS__</style></head><body><div class="wrap">
<div class="card" id="accountBar" style="display:none;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;padding:12px 16px">
<div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap"><b id="accPhone">—</b><select id="tenantSwitch" onchange="switchTenant(this.value)" style="display:none;max-width:220px"></select></div>
<div class="row" style="gap:8px;flex-wrap:wrap"><button class="btn ghost sm" onclick="changePwd()">修改密码</button><button class="btn ghost sm" onclick="logout()">退出登录</button></div>
</div>
<div class="card"><h1>我的电表</h1><p class="sub" id="headSub">加载中…</p><div id="statusTags" class="row"></div></div>
<div class="card"><div class="table-card-head"><div class="table-card-title">电表状态<small>剩余电量、累计电量和最近抄表时间</small></div><div class="row" style="gap:6px;margin:0"><input id="meterSearch" class="meter-search" placeholder="搜索房号 / UID" oninput="filterMeters(this.value)"><span id="meterCount" class="tag gray">共 0 块</span></div></div><div class="tablewrap"><table class="admin-table meter-table"><thead><tr><th>房号（可修改）</th><th>UID</th><th>剩余</th><th>累计</th><th>状态</th><th>最后抄表时间</th><th>判定</th><th>操作</th></tr></thead><tbody id="meters"><tr><td colspan="8" class="muted">加载中…</td></tr></tbody></table></div><div class="row" style="margin-top:10px"><button id="runNowBtn" class="btn secondary sm" onclick="runNow(this)">立即刷新</button><button class="btn ghost sm" onclick="loadState()">重新加载</button></div></div>
<div class="card"><h2>增加 / 删除电表</h2><p class="sub">可从公众号已绑定清单导入，也可输入电表户号直接调用公众号绑定接口。“删除并解绑”会同步调用公众号解绑接口；“仅停止轮询”不会影响公众号绑定。</p><div class="row"><input id="manualUid" placeholder="输入电表户号，如 012342" inputmode="numeric"><input id="manualRoom" placeholder="房号备注（可选）"><button class="btn" onclick="bindManual()">绑定并添加</button><button class="btn secondary" onclick="discover()">拉取已绑定清单</button></div><div id="discoverBox"></div></div>
<div class="card"><h2>提醒设置</h2><div class="row"><div class="field"><label>低电量阈值</label><input id="threshold" type="number"></div><div class="field"><label>轮询方式</label><select id="pollMode" onchange="modeChange()"><option value="interval">按间隔</option><option value="fixed">固定时间</option></select></div></div>
<div class="row"><div class="field" id="ivBox"><label>间隔秒数</label><input id="interval" type="number" min="3600" max="43200" step="3600"></div><div class="field hide" id="ftBox"><label>固定时间</label><input id="fixedTime" type="time"></div><div class="field"><label>低电量提醒</label><select id="lowAlertEnabled"><option value="1">开启</option><option value="0">关闭</option></select></div></div><button class="btn" onclick="saveSettings(this)">保存设置</button></div>
<div class="card"><h2>房东微信通知</h2><div id="wcState" class="sub"></div><div id="qrBox" class="hide"><img id="qr" class="qr" alt="企业微信微信插件二维码"></div>
<div class="field"><button class="btn secondary" type="button" onclick="createManageBind()">生成绑定指令</button></div>
<div id="manageBindBox" class="hide">
  <div class="copybox" id="manageBindCmd"></div>
  <div class="row" style="margin:9px 0"><button class="btn ghost sm" type="button" onclick="copyManageBind()">复制指令</button><button class="btn ghost sm" type="button" onclick="createManageBind()">重新生成</button></div>
  <div id="manageBindStatus" class="sub">等待发送…</div>
</div>
<details style="margin-top:10px"><summary class="muted">无法自动绑定时，手动填写 UserID</summary>
  <div class="field" style="margin-top:10px"><input id="wcUser" placeholder="例如 ZhangSan"></div>
  <div class="row"><button class="btn secondary" onclick="saveWc()">保存并测试</button><button class="btn ghost" onclick="testPush()">发测试消息</button><button class="btn danger sm" onclick="unbindWc()">解绑</button></div>
</details>
<div class="row" style="margin-top:10px"><button class="btn ghost sm" onclick="testPush()">只发测试消息</button><button class="btn danger sm" onclick="unbindWc()">关闭通知</button></div>
</div>
<div class="card"><h2>服务续期</h2><p class="sub">服务到期后自动停止轮询，历史数据保留。拿到新邀请码后可直接续期。</p><div class="row"><input id="renewCode" placeholder="输入新的邀请码"><button class="btn" onclick="renew()">续期</button></div></div>
<div class="card"><h2>最近事件</h2><div id="events" class="events"></div></div>
</div><script>
let ME=null,CUR_INV='';let S=null;
function toast(m){let d=document.createElement('div');d.className='toast';d.textContent=m;document.body.appendChild(d);setTimeout(()=>d.remove(),2600)}
async function api(path,data){
  const opt={method:data?'POST':'GET',headers:{'Content-Type':'application/json'},credentials:'same-origin'};
  let url=path;
  if(data){opt.body=JSON.stringify(Object.assign({inviteId:CUR_INV||undefined},data));}
  else{const sep=path.includes('?')?'&':'?';if(CUR_INV)url=path+sep+'inviteId='+encodeURIComponent(CUR_INV);}
  const r=await fetch(url,opt);
  if(r.status===401){try{window.top.location.href='/m/'}catch(e){location.href='/m/'}throw new Error('login_required');}
  return r.json();
}
function ts(t){if(!t)return'—';if(t>1e12)t/=1000;return new Date(t*1000).toLocaleString('zh-CN',{hour12:false})}
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function spark(history){const ps=(history||[]).slice(-30).map(p=>Number(p&&p.s)).filter(v=>Number.isFinite(v));if(ps.length<2)return'';const w=260,h=46,min=Math.min(...ps),max=Math.max(...ps),span=(max-min)||1;const xy=ps.map((v,i)=>[(i/(ps.length-1)*w).toFixed(1),(h-5-(v-min)/span*(h-10)).toFixed(1)]);const line=xy.map(p=>p[0]+','+p[1]).join(' ');const area='0,'+h+' '+line+' '+w+','+h;return '<svg class="spark" viewBox="0 0 '+w+' '+h+'" preserveAspectRatio="none"><polygon class="area" points="'+area+'"></polygon><polyline points="'+line+'"></polyline></svg>'}
function eventLabel(t){return {activated:'开通完成',settings_saved:'设置已保存',meters_updated:'电表清单已更新',meter_bound:'公众号绑定电表',meter_unbound:'公众号解绑电表',test_push:'测试推送',wecom_oauth:'企业微信绑定',wecom_bind_code:'绑定码绑定',renewed:'服务续期',manual_refresh:'手动刷新',service_expired:'服务到期',poll_ok:'抄表成功',poll_fail:'抄表失败',alert_low:'低电量告警',alert_off:'拉闸告警',alert_recover:'恢复通知'}[t]||'电表事件'}
function modeChange(){const f=document.getElementById('pollMode').value==='fixed';ftBox.classList.toggle('hide',!f);ivBox.classList.toggle('hide',f)}
function meterNum(v){const n=Number(v);return Number.isFinite(n)&&n>0?n.toFixed(2):'—'}
function applyMeterFilter(){const input=document.getElementById('meterSearch');const q=(input&&input.value||'').trim().toLowerCase();const rows=[...document.querySelectorAll('#meters .meter-row')];let shown=0;rows.forEach(r=>{const hit=!q||String(r.dataset.q||'').includes(q);r.style.display=hit?'':'none';if(hit)shown++});const cnt=document.getElementById('meterCount');if(cnt)cnt.textContent=q?('显示 '+shown+' / '+rows.length+' 块'):('共 '+rows.length+' 块')}
function filterMeters(){applyMeterFilter()}
async function loadState(){const d=await api('/api/meter-h5/manage/state');if(!d.ok){headSub.textContent=d.message||d.error||'链接无效';return}S=d;headSub.textContent=(d.customerName||'电表房东')+' · 服务期至 '+(d.serviceExpiresAt||'—');let tags=[];tags.push(d.enabled&&!d.serviceExpired&&!d.adminStopped?'<span class="tag green">值守中</span>':'<span class="tag amber">已停止</span>');if(d.serviceExpired)tags.push('<span class="tag red">服务已到期</span>');if(d.adminStopped)tags.push('<span class="tag gray">管理员停用</span>');tags.push(d.wecom.configured?'<span class="tag green">企微已通</span>':'<span class="tag amber">企微未配置</span>');statusTags.innerHTML=tags.join('');
const meterRows=d.meters||[];meterCount.textContent='共 '+meterRows.length+' 块';meters.innerHTML=meterRows.map(m=>{const uid=esc(m.uid);const remain=Number(m.shengyu);const has=Number.isFinite(remain)&&remain>0;const low=has&&remain<=Number(d.settings.lowThreshold);const judge=!has?['gray','暂无读数']:(low?['red','低电量']:['green','正常']);const source=m.roomSource==='manual'?'手动备注':(m.roomAuto?'自动识别':'未识别');const roomSub=m.roomAuto?source+'：'+m.roomAuto:source;return `<tr class="meter-row" data-q="${esc(((m.roomManual||'')+' '+(m.roomAuto||'')+' '+m.room+' '+m.uid).toLowerCase())}"><td><input class="room-input" data-room-input="${uid}" value="${esc(m.roomManual||'')}" placeholder="${esc(m.roomAuto||'自动识别')}"><div class="muted room-sub">${esc(roomSub)}</div></td><td>${uid}</td><td><b>${has?remain.toFixed(2)+' 度':'—'}</b></td><td>${meterNum(m.leiji)}</td><td>${esc(m.zhuangtai||'—')}</td><td class="muted">${esc(m.shijian||ts(m.last_ok_ts))}</td><td><span class="tag ${judge[0]}">${judge[1]}</span></td><td><div class="meter-actions"><button class="btn secondary sm" data-uid="${uid}" onclick="saveRoom(this)">保存房号</button><button class="btn danger sm" data-uid="${uid}" onclick="unbindMeter(this.dataset.uid)">删除并解绑</button><button class="btn ghost sm" data-uid="${uid}" onclick="removeMeter(this.dataset.uid)">仅停止轮询</button></div></td></tr>`}).join('')||'<tr><td colspan="8" class="muted">暂无电表</td></tr>';applyMeterFilter();
threshold.value=d.settings.lowThreshold;pollMode.value=d.settings.pollMode;interval.value=d.settings.pollIntervalSeconds;fixedTime.value=d.settings.fixedPollTime;lowAlertEnabled.value=d.settings.lowAlertEnabled===false?'0':'1';modeChange();wcUser.value=d.wecom.userId||'';wcState.innerHTML=d.wecom.configured?'<span class="ok">已配置，最近成功：'+(d.wecom.lastOkAt||d.wecom.lastError||'已保存')+'</span>':'<span class="bad">'+(d.wecom.globalEnabled?'尚未填写 UserID':'服务器未开启企业微信通道')+'</span>';if(d.wecom.followQrAvailable){qrBox.classList.remove('hide');api('/api/meter-h5/manage/qr',{}).then(q=>{if(q.ok)qr.src=q.data||q.url})}loadEvents()}
async function loadEvents(){const d=await api('/api/meter-h5/manage/events',{});events.innerHTML=(d.events||[]).map(e=>'<div class="ev"><b class="'+(e.ok?'ok':'bad')+'">'+esc(eventLabel(e.type))+'</b> <span class="muted">'+esc(e.ts||'')+'</span><div>'+esc(e.message||'')+'</div></div>').join('')||'<div class="muted">暂无事件</div>'}
async function runNow(btn){const oldText=btn?btn.textContent:'';if(btn){btn.disabled=true;btn.textContent='刷新中…'}let restoreAt=0;try{const d=await api('/api/meter-h5/manage/run',{});if(!d.ok){toast(d.message||d.error||'操作失败');restoreAt=0}else{toast('已通知服务器立即查询，约 3-10 秒后更新');setTimeout(loadState,4000);setTimeout(loadState,10000);restoreAt=10000}}catch(e){toast('网络异常，请重试')}finally{setTimeout(()=>{if(btn){btn.disabled=false;btn.textContent=oldText}},restoreAt)}}
async function saveSettings(btn){if(btn)btn.disabled=true;try{const d=await api('/api/meter-h5/manage/settings',{lowThreshold:threshold.value,pollMode:pollMode.value,pollIntervalSeconds:interval.value,fixedPollTime:fixedTime.value,lowAlertEnabled:lowAlertEnabled.value==='1'});toast(d.ok?'已保存':(d.message||'保存失败'));if(d.ok)loadState()}catch(e){toast('网络异常，请重试')}finally{if(btn)btn.disabled=false}}
async function discover(){discoverBox.innerHTML='<div class="muted">读取中…</div>';const d=await api('/api/meter-h5/manage/discover',{});if(!d.ok){discoverBox.innerHTML='<span class="bad">'+(d.message||d.error)+'</span>';return}const exist=new Set((S.meters||[]).map(m=>m.uid));discoverBox.innerHTML=(d.items||[]).filter(x=>!exist.has(x.uid)).map(x=>'<div class="checkline"><input type="checkbox" value="'+esc(x.uid)+'" checked><span><b>'+esc(x.roomDisplay||x.roomAuto||x.uid)+'</b><div class="muted">'+esc(x.uid)+'</div></span></div>').join('')+'<button class="btn sm" onclick="addSelected()">添加选中电表</button>'}
async function addSelected(){const uids=[...discoverBox.querySelectorAll('input:checked')].map(x=>x.value);const d=await api('/api/meter-h5/manage/add',{uids});toast(d.ok?'已添加 '+d.added.length+' 块':(d.message||'添加失败'));if(d.ok){discoverBox.innerHTML='';loadState()}}
function currentRooms(){const rooms={};document.querySelectorAll('[data-room-input]').forEach(i=>{rooms[i.dataset.roomInput]=i.value});return rooms}
async function saveRoom(btn){const uid=btn&&btn.dataset&&btn.dataset.uid;if(!uid)return;const uids=(S.meters||[]).map(m=>m.uid);const d=await api('/api/meter-h5/manage/set-meters',{uids,rooms:currentRooms()});toast(d.ok?'备注已保存':(d.message||'保存失败'));if(d.ok)loadState()}
async function bindManual(){const uid=manualUid.value.trim(),room=manualRoom.value.trim();if(!uid){toast('请输入电表户号');return}if(!confirm('将调用公众号绑定接口添加电表 '+uid+'，确定继续？'))return;const d=await api('/api/meter-h5/manage/bind-meter',{uid,room});toast(d.ok?'绑定成功，已加入值守':(d.message||d.error||'绑定失败'));if(d.ok){manualUid.value='';manualRoom.value='';loadState()}}
async function unbindMeter(uid){if(!confirm('将先调用公众号解绑接口，成功后再删除本地值守电表 '+uid+'。确定删除？'))return;const d=await api('/api/meter-h5/manage/unbind-meter',{uid});toast(d.ok?'已解绑并删除':(d.message||d.error||'删除失败'));if(d.ok)loadState()}
async function removeMeter(uid){if(!confirm('只停止这块表的云端轮询，不会在电表平台解绑。确定移除？'))return;const uids=(S.meters||[]).map(m=>m.uid).filter(x=>x!==uid);const rooms=currentRooms();delete rooms[uid];const d=await api('/api/meter-h5/manage/set-meters',{uids,rooms});toast(d.ok?'已停止轮询':(d.message||'失败'));loadState()}
let MANAGE_BIND_TIMER=null;
function stopManageBindPoll(){if(MANAGE_BIND_TIMER){clearInterval(MANAGE_BIND_TIMER);MANAGE_BIND_TIMER=null}}
function manageBindText(st){
  if(!st)return '等待生成绑定指令';
  if(st.status==='used')return '<span class="ok">绑定成功，测试消息正在发送，请查看企业微信会话。</span>';
  if(st.status==='expired')return '<span class="bad">绑定码已过期，请重新生成。</span>';
  if(st.status==='superseded')return '<span class="bad">该指令已被新指令替代。</span>';
  if(st.status==='revoked')return '<span class="bad">管理链接已变化，请重新打开管理页。</span>';
  if(st.active)return '请在企业微信应用会话发送指令，页面会自动识别（剩余 '+Math.ceil((st.remainingSec||0)/60)+' 分钟）';
  return '等待发送…';
}
function renderManageBind(d){
  document.getElementById('manageBindBox').classList.remove('hide');
  if(d.command)document.getElementById('manageBindCmd').textContent=d.command;
  if(d.state)document.getElementById('manageBindStatus').innerHTML=manageBindText(d.state);
  if(d.state&&['used','expired','superseded','revoked'].includes(d.state.status)){
    stopManageBindPoll();
    if(d.state.status==='used')setTimeout(loadState,1200);
  }
}
async function createManageBind(){
  stopManageBindPoll();
  document.getElementById('manageBindBox').classList.remove('hide');
  document.getElementById('manageBindStatus').textContent='正在生成…';
  const d=await api('/api/meter-h5/bind-code/create',{});
  if(!d.ok){document.getElementById('manageBindStatus').innerHTML='<span class="bad">'+esc(d.message||d.error||'生成失败')+'</span>';return}
  renderManageBind(d);
  MANAGE_BIND_TIMER=setInterval(pollManageBind,2500);
}
async function pollManageBind(){const d=await api('/api/meter-h5/bind-code/state',{});if(d.ok)renderManageBind(d)}
function copyManageBind(){return copyValue(document.getElementById('manageBindCmd').textContent,'已复制，请发到企业微信会话')}
async function saveWc(){const d=await api('/api/meter-h5/manage/wecom',{userId:wcUser.value,enabled:true});if(!d.ok){toast(d.message||d.error||'保存失败');return}const t=d.test;toast(t&&t.ok===false?('已保存，但测试未送达：'+(t.error||'')):'已保存并发起测试');loadState()}
async function testPush(){const d=await api('/api/meter-h5/manage/test',{});toast(d.ok?'测试消息已提交':(d.message||d.error||'发送失败'))}
async function unbindWc(){if(!confirm('关闭企业微信通知并清空 UserID？'))return;await api('/api/meter-h5/manage/wecom',{enabled:false,userId:''});loadState()}
async function renew(){const code=renewCode.value.trim();if(!code)return;const d=await api('/api/meter-h5/manage/renew',{code});toast(d.ok?('续期成功：'+d.serviceExpiresAt):(d.message||d.error||'续期失败'));if(d.ok){renewCode.value='';loadState()}}
function renderAccountBar(){
  var p=document.getElementById('accPhone');if(p)p.textContent=ME.phone||'';
  var sel=document.getElementById('tenantSwitch');
  if(sel){var ts=ME.tenants||[];sel.innerHTML=ts.map(function(t){return '<option value="'+esc(t.inviteId)+'"'+(t.inviteId===CUR_INV?' selected':'')+'>'+esc(t.label||'电表')+'</option>'}).join('');sel.style.display=ts.length>1?'':'none';}
  var bar=document.getElementById('accountBar');if(bar)bar.style.display='flex';
}
function switchTenant(v){CUR_INV=v;if(ME)ME.currentInviteId=v;loadState();}
async function logout(){try{await api('/api/meter-h5/auth/logout',{})}catch(e){}location.href='/m/';}
async function changePwd(){
  var o=prompt('请输入原密码：');if(o==null)return;
  var n=prompt('请输入新密码（至少 8 位，含字母和数字）：');if(n==null)return;
  var n2=prompt('请再次输入新密码：');if(n2==null)return;
  if(n!==n2){toast('两次输入的新密码不一致');return}
  var d=await api('/api/meter-h5/auth/change-password',{oldPassword:o,newPassword:n});
  toast(d.ok?'密码已修改，其他设备已退出':(d.message||d.error||'修改失败'));
}
async function bootstrap(){
  try{
    var r=await fetch('/api/meter-h5/auth/me',{credentials:'same-origin'});
    if(r.status===401){location.href='/m/';return}
    var d=await r.json();
    if(!d.ok){location.href='/m/';return}
    ME=d.account;CUR_INV=ME.currentInviteId||'';
    renderAccountBar();
  }catch(e){location.href='/m/';return}
  await loadState();
  setInterval(loadState,60000);
}
bootstrap();
</script></body></html>
"""

ADMIN_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>电表邀请码</title><style>__CSS__</style><script>if(new URLSearchParams(location.search).get('embed')==='1')document.documentElement.classList.add('embed-admin');</script></head><body class="admin-page"><div class="wrap">
<div class="card"><h1 class="embed-hide">电表邀请制开通</h1><p class="sub embed-hide">邀请码 7 天内未使用自动失效；一个码对应一个电表查询身份。创建后只展示一次明文。</p>
<div class="row"><div class="field"><label>房东备注</label><input id="name" placeholder="例如：张三"></div><div class="field"><label>服务期限</label><select id="period"><option value="1m">1个月</option><option value="3m">3个月</option><option value="6m">6个月</option><option value="12m">12个月</option><option value="permanent">永久</option></select></div></div>
<p class="sub">电量阈值、轮询时间和低电量提醒由房东在开通页或开通后的管理页自行设置；后台只负责邀请码、服务期限和值守状态。通知通道为企业微信，房东可在开通页自动识别，也可开通后在管理页补填和测试。</p>
<button class="btn" onclick="createInvite(this)">生成邀请码</button><div id="created" class="hide" style="margin-top:12px"><div class="copybox" id="code"></div><div class="copybox" id="link" style="margin-top:8px"></div><button class="btn ghost sm" style="margin-top:8px" onclick="copyCreated()">复制邀请链接</button></div></div>
<div class="card" id="accountCard">
<h2>房东登录账号（手机号 + 密码）</h2>
<p class="sub">房东统一从固定地址 <b id="loginUrlText">/m/</b> 用手机号密码登录；可在此补开账号、重置密码、改手机号、停用或删除登录凭证。删除账号只删登录凭证，不影响电表、邀请码、服务期和推送数据。</p>
<div class="row" style="margin-bottom:10px;flex-wrap:wrap;gap:8px;align-items:flex-end">
<div class="field" style="margin:0;min-width:240px"><label>选择已开通租户开号</label><select id="acctInvite"></select></div>
<div class="field" style="margin:0"><label>手机号</label><input id="acctPhone" maxlength="11" placeholder="11 位手机号"></div>
<div class="field" style="margin:0"><label>初始密码（留空随机生成）</label><input id="acctPwd" placeholder="留空则随机，仅显示一次"></div>
<button class="btn" onclick="createAccount(this)">开通账号</button>
<button class="btn ghost sm" onclick="loadAccounts()">刷新</button>
<button class="btn danger sm" onclick="revokeAllLinks()">批量作废旧管理链接</button>
</div>
<div id="acctMsg" class="sub"></div>
<div class="tablewrap"><table class="admin-table"><thead><tr><th>手机号</th><th>状态</th><th>绑定电表 / 到期</th><th>最后登录</th><th>操作</th></tr></thead><tbody id="accountRows"></tbody></table></div>
</div>
<div class="card"><h2>邀请记录</h2><div class="tablewrap"><table class="admin-table"><thead><tr><th>房东/查询身份</th><th>期限/到期</th><th>状态</th><th>电表/最近轮询</th><th>通知</th><th>租户</th><th>操作</th></tr></thead><tbody id="rows"></tbody></table></div></div>
</div><script>
function toast(m){let d=document.createElement('div');d.className='toast';d.textContent=m;document.body.appendChild(d);setTimeout(()=>d.remove(),2600)}
async function api(url,body){const r=await fetch(url,body?{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}:{});if(r.status===401){try{if(window.top&&window.top!==window.self){window.top.location.href='/admin/'}else{location.href='/admin/'}}catch(e){location.href='/admin/'}throw new Error('login')}return r.json()}
function esc(s){return String(s==null?'':s).replace(/[&<>\"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','\"':'&quot;',\"'\":'&#39;'}[c]))}
function adminTime(t){if(!t)return'—';return new Date(t*1000).toLocaleString('zh-CN',{hour12:false})}
async function load(){const d=await api('/admin/api/meter-invites');rows.innerHTML=(d.invites||[]).map(x=>{const tag={consumed:'green',unused:'',expired:'gray',revoked:'red',activating:'amber'}[x.status]||'';const statusText={unused:'待使用',activating:'开通中',consumed:'已开通',revoked:'已作废',expired:'已过期'}[x.status]||x.status;let acts='';if(x.inviteCode&&x.status!=='consumed'){const inviteUrl=location.origin+'/m/invite?c='+encodeURIComponent(x.inviteCode);acts+='<button class="btn secondary sm" data-url="'+esc(inviteUrl)+'" data-msg="邀请链接已复制" onclick="copyValue(this.dataset.url,this.dataset.msg)">复制邀请链接</button>'}if(x.status!=='consumed')acts+='<button class="btn ghost sm" data-id="'+esc(x.id)+'" onclick="regenerateCode(this.dataset.id)">换发新码</button>';if(x.status==='unused'||x.status==='expired')acts+='<button class="btn danger sm" data-id="'+esc(x.id)+'" data-act="revoke-code" onclick="rowAct(this)">作废码</button>';if(x.status==='consumed'){acts+='<button class="btn secondary sm" data-id="'+esc(x.id)+'" onclick="openAccountForInvite(this.dataset.id)">登录账号</button>';acts+=x.adminStopped?'<button class="btn sm" data-id="'+esc(x.id)+'" data-stop="0" onclick="stop(this)">启用</button>':'<button class="btn danger sm" data-id="'+esc(x.id)+'" data-stop="1" onclick="stop(this)">停用</button>';}acts+='<button class="btn danger sm" data-id="'+esc(x.id)+'" onclick="deleteInvite(this.dataset.id)">删除记录</button>';const notify=x.notify||{};const notifyText=x.status==='consumed'?(notify.configured?(notify.enabled===false?'已停用':'企微已配置'):'未配置'):'—';return `<tr><td><b>${esc(x.displayName||x.customerName||'—')}</b><div class="copybox" style="margin:5px 0;max-width:270px">${x.inviteCode?esc(x.inviteCode):(x.legacy?'存量租户（早期直接开通，无邀请码）':'旧码仅存尾号 '+esc(x.codeHint||'')+'，无法反推')}</div><div class="muted">${esc(x.openIdMasked||'未绑定查询身份')}</div></td><td>${esc(x.servicePeriod)}<div class="muted">${esc(x.serviceExpiresAt||x.inviteExpiresAt||'')}</div></td><td><span class="tag ${tag}">${esc(statusText)}</span>${x.adminStopped?'<div class="tag gray" style="margin-top:4px">管理员停用</div>':''}${x.manageRevoked?'<div class="tag red" style="margin-top:4px">链接已吊销</div>':''}</td><td>${esc(x.meterCount||0)} 块<div class="muted">${esc(adminTime(x.lastOkAt))}</div>${x.lastError?'<div class="bad">'+esc(x.lastError)+'</div>':''}</td><td class="muted">${notifyText}</td><td class="muted">${esc(x.tenantTokenMasked||'—')}</td><td><div class="row">${acts}</div></td></tr>`}).join('')||'<tr><td colspan="7" class="muted">暂无邀请</td></tr>'}
async function rowAct(btn){return act(btn.dataset.act,btn.dataset.id)}
async function stop(btn){const v=btn.dataset.stop==='1';const d=await api('/admin/api/meter-invites/set-enabled',{id:btn.dataset.id,stopped:v});toast(d.ok?'已更新':(d.error||'失败'));load()}
async function createInvite(btn){if(btn)btn.disabled=true;try{const d=await api('/admin/api/meter-invites/create',{customerName:name.value,servicePeriod:period.value});if(!d.ok){toast(d.message||d.error||'创建失败');return}created.classList.remove('hide');document.getElementById('code').textContent='邀请码：'+d.code;document.getElementById('link').textContent=d.inviteUrl;toast('已创建，请立即复制');load()}catch(e){toast('网络异常，请重试')}finally{if(btn)btn.disabled=false}}
function copyCreated(){return copyValue(document.getElementById('link').textContent,'邀请链接已复制')}
async function act(a,id){if(!confirm('确认执行？'))return;const d=await api('/admin/api/meter-invites/'+a,{id});toast(d.ok?'已完成':(d.error||'失败'));load()}
async function copyManageLink(btn){const d=await api('/admin/api/meter-invites/manage-link',{id:btn.dataset.id,rotate:btn.dataset.revoked==='1'});if(!d.ok){toast(d.error||'获取失败');return}copyValue(d.manageUrl,d.rotated?'已生成并复制新管理链接':'管理链接已复制')}
async function regenerateCode(id){if(!confirm('换发后旧邀请码立即失效，确定生成新邀请链接？'))return;const d=await api('/admin/api/meter-invites/regenerate-code',{id});if(!d.ok){toast(d.error||'换发失败');return}copyValue(d.inviteUrl,'新邀请链接已复制');load()}
async function deleteInvite(id){if(!confirm('将直接删除邀请码及关联轮询账户、运行状态和通道绑定；推送/投递记录会保留。确定继续？'))return;const d=await api('/admin/api/meter-invites/delete',{id});toast(d.ok?`已删除，并移除 ${d.removedTenant?1:0} 个轮询账户；投递记录已保留`:(d.error||'删除失败'));load()}
async function loadAccounts(preselectId){
  const d=await api('/admin/api/meter-invites/accounts');
  const rows=d.accounts||[];
  const inv=await api('/admin/api/meter-invites');
  const used={};rows.forEach(a=>(a.details||[]).forEach(x=>{used[x.inviteId]=1}));
  const sel=document.getElementById('acctInvite');
  if(sel){const opts=(inv.invites||[]).filter(x=>x.status==='consumed'&&!used[x.id]);
    sel.innerHTML=opts.map(x=>'<option value="'+esc(x.id)+'">'+esc(x.displayName||x.customerName||x.id)+(x.inviteCode?(' / '+esc(x.inviteCode)):'')+'</option>').join('')||'<option value="">没有待开号的已开通租户</option>';
    if(preselectId&&[].slice.call(sel.options).some(function(o){return o.value===preselectId}))sel.value=preselectId;}
  const tb=document.getElementById('accountRows');
  if(tb)tb.innerHTML=rows.map(a=>{
    const det=(a.details&&a.details[0])||{};
    const statusTag=a.status==='disabled'?'<span class="tag red">已停用</span>':'<span class="tag green">正常</span>';
    const must=a.mustChangePassword?'<div class="tag amber" style="margin-top:4px">首次登录需改密</div>':'';
    const ops=[];
    ops.push('<button class="btn secondary sm" data-act="reset-pwd" data-id="'+esc(a.id)+'" onclick="acctAction(this)">重置密码</button>');
    ops.push('<button class="btn ghost sm" data-act="set-phone" data-id="'+esc(a.id)+'" onclick="acctAction(this)">改手机号</button>');
    if(a.status==='disabled')ops.push('<button class="btn sm" data-act="enable" data-id="'+esc(a.id)+'" onclick="acctAction(this)">启用</button>');
    else ops.push('<button class="btn danger sm" data-act="disable" data-id="'+esc(a.id)+'" onclick="acctAction(this)">停用</button>');
    ops.push('<button class="btn danger sm" data-act="delete" data-id="'+esc(a.id)+'" onclick="acctAction(this)">删除账号</button>');
    return '<tr><td><b>'+esc(a.phone)+'</b>'+must+'<div class="muted">登录 '+(a.loginCount||0)+' 次</div></td><td>'+statusTag+'</td><td>'+esc(a.label||'—')+'<div class="muted">'+esc(det.serviceExpiresAt||'')+'</div></td><td class="muted">'+esc(a.lastLoginAt||'从未登录')+'</td><td><div class="row">'+ops.join('')+'</div></td></tr>';
  }).join('')||'<tr><td colspan="5" class="muted">还没有房东账号，先在上方为已开通租户开号。</td></tr>';
  const lu=document.getElementById('loginUrlText');if(lu)lu.textContent=location.origin+'/m/';
}
function openAccountForInvite(id){const c=document.getElementById('accountCard');if(c)c.scrollIntoView({behavior:'smooth'});loadAccounts(id)}
async function createAccount(btn){
  const inviteId=document.getElementById('acctInvite').value;
  const phone=document.getElementById('acctPhone').value.trim();
  const password=document.getElementById('acctPwd').value;
  if(!inviteId){toast('请选择已开通租户；若没有，请先在邀请记录开通');return}
  if(!/^1[0-9]{10}$/.test(phone)){toast('请输入正确的 11 位手机号');return}
  const d=await api('/admin/api/meter-invites/account-create',{inviteId,phone,password});
  if(!d.ok){toast(d.error==='already_bound'?'该租户已绑定账号，请直接重置密码或改手机号':(d.error||'开通失败'));return}
  if(d.initialPassword){copyValue(d.initialPassword,'初始密码已复制，请发给房东');alert('初始密码（仅显示一次，请复制保存）：'+d.initialPassword)}else{toast('账号已开通')}
  document.getElementById('acctPwd').value='';loadAccounts();
}
async function resetPwd(id){
  const p=prompt('留空则随机生成新密码（仅显示一次）；也可直接输入指定密码：');if(p===null)return;
  const d=await api('/admin/api/meter-invites/account-reset-password',{accountId:id,password:p});
  if(!d.ok){toast(d.error||'重置失败');return}
  if(d.temporaryPassword){copyValue(d.temporaryPassword,'新密码已复制，请发给房东');alert('新密码（仅显示一次）：'+d.temporaryPassword)}else{toast('密码已重置')}
  loadAccounts();
}
async function setPhone(id){
  const p=prompt('请输入新的 11 位手机号：');if(p===null)return;
  const phone=p.trim();if(!/^1[0-9]{10}$/.test(phone)){toast('手机号格式不正确');return}
  const d=await api('/admin/api/meter-invites/account-set-phone',{accountId:id,phone});
  if(!d.ok){toast(d.error==='phone_exists'?'该手机号已被其他账号占用':(d.error||'修改失败'));return}
  toast('手机号已修改');loadAccounts();
}
async function toggleAccount(id,status){
  if(!confirm(status==='disabled'?'确定停用该账号？停用后其登录会话立即失效。':'确定启用该账号？'))return;
  const d=await api('/admin/api/meter-invites/account-set-status',{accountId:id,status});
  toast(d.ok?'已更新':(d.error||'失败'));loadAccounts();
}
async function deleteAccount(id){
  if(!confirm('仅删除该登录账号（手机号+密码），不会删除电表、邀请码和业务数据。确定删除？'))return;
  const d=await api('/admin/api/meter-invites/account-delete',{accountId:id});
  toast(d.ok?'账号已删除':(d.error||'失败'));loadAccounts();
}
async function revokeAllLinks(){
  if(!confirm('将作废所有已发出的旧版免登录管理链接（?k=），房东需改用手机号登录。确定？'))return;
  const d=await api('/admin/api/meter-invites/revoke-all-links',{});
  toast(d.ok?('已作废 '+d.revokedCount+' 个旧链接'):(d.error||'失败'));load();
}
async function acctAction(btn){
  const id=btn.dataset.id,act=btn.dataset.act;
  if(act==='reset-pwd')return resetPwd(id);
  if(act==='set-phone')return setPhone(id);
  if(act==='enable')return toggleAccount(id,'active');
  if(act==='disable')return toggleAccount(id,'disabled');
  if(act==='delete')return deleteAccount(id);
}
loadAccounts();
load();
</script></body></html>
"""

MY_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>我的电表</title><style>__CSS__</style></head><body><div class="wrap">
<div class="card"><h1>我的电表</h1><p class="sub">已绑定微信的房东，不用记管理链接。</p>
<div class="copybox" id="cmd">我的电表</div>
<div class="row" style="margin-top:12px"><button class="btn" onclick="copyValue('我的电表','指令已复制，请回到电表推送会话发送')">复制指令</button></div>
</div>
<div class="card"><h2>使用方法</h2><p class="sub">1. 回到收到电表预警、充值通知的微信会话；<br>2. 发送“我的电表”；<br>3. 系统识别发送身份后，会自动回复对应电表管理链接。</p><p class="sub">如果回复“未查到绑定账号”，请在开通页重新生成 BD 绑定指令并发送，或联系管理员处理。</p></div>
</div></body></html>
"""


LOGIN_HTML = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>电表云端值守 · 登录</title><style>__CSS__</style></head><body><div class="wrap">
<div class="card" style="max-width:460px;margin:24px auto">
<h1>电表云端值守</h1>
<p class="sub">统一管理地址：用开通时注册的手机号 + 密码登录。</p>
<div class="field"><label>手机号</label><input id="phone" type="tel" inputmode="numeric" maxlength="11" autocomplete="username" placeholder="请输入 11 位手机号"></div>
<div class="field"><label>密码</label><input id="password" type="password" autocomplete="current-password" placeholder="请输入密码"></div>
<div id="msg" class="sub"></div>
<button class="btn" id="loginBtn" style="width:100%" onclick="doLogin(this)">登录</button>
<div class="row" style="margin-top:14px;justify-content:space-between;flex-wrap:wrap;gap:8px">
<span class="sub">新房东请用邀请码开通</span>
<button class="btn ghost sm" onclick="location.href='/m/invite'">输入邀请码开通</button>
</div>
</div>
</div>
<script>
function toast(m){var d=document.createElement('div');d.className='toast';d.textContent=m;document.body.appendChild(d);setTimeout(function(){d.remove()},2600)}
async function doLogin(btn){
  var phone=document.getElementById('phone').value.trim();
  var password=document.getElementById('password').value;
  var msg=document.getElementById('msg');msg.textContent='';
  if(!/^1[0-9]{10}$/.test(phone)){msg.innerHTML='<span class="bad">请输入正确的 11 位手机号</span>';return}
  if(!password){msg.innerHTML='<span class="bad">请输入密码</span>';return}
  if(btn)btn.disabled=true;
  try{
    var r=await fetch('/api/meter-h5/auth/login',{method:'POST',headers:{'Content-Type':'application/json'},credentials:'same-origin',body:JSON.stringify({phone:phone,password:password})});
    var d=await r.json();
    if(!d.ok){msg.innerHTML='<span class="bad">'+(d.message||d.error||'登录失败')+'</span>';return}
    location.href=(d.redirect||'/m/manage');
  }catch(e){msg.innerHTML='<span class="bad">网络异常，请重试</span>'}finally{if(btn)btn.disabled=false}
}
document.getElementById('password').addEventListener('keydown',function(e){if(e.key==='Enter')doLogin(document.getElementById('loginBtn'))});
document.getElementById('phone').addEventListener('keydown',function(e){if(e.key==='Enter')doLogin(document.getElementById('loginBtn'))});
fetch('/api/meter-h5/auth/me',{credentials:'same-origin'}).then(function(r){if(r.ok)return r.json()}).then(function(d){if(d&&d.ok)location.href='/m/manage'}).catch(function(){});
</script></body></html>
"""


def _html(handler: Any, html: str, status: int = 200) -> bool:
    rendered = html.replace("__CSS__", H5_CSS)
    if "</body>" in rendered:
        rendered = rendered.replace("</body>", COPY_JS + "</body>")
    else:
        rendered += COPY_JS
    body = rendered.encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "text/html; charset=utf-8")
    handler.send_header("Content-Length", str(len(body)))
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("Content-Security-Policy", "frame-ancestors 'self'")
    handler.send_header("X-Frame-Options", "SAMEORIGIN")
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionResetError):
        pass
    return True


SESSION_COOKIE = "meter_session"


def _json(handler: Any, obj: dict[str, Any], status: int = 200,
          extra_headers: dict[str, str] | None = None) -> bool:
    handler._send(obj, status, extra_headers=extra_headers)
    return True


def _cookie(handler: Any, name: str) -> str:
    raw = handler.headers.get("Cookie", "") if hasattr(handler, "headers") else ""
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            if k == name:
                return urllib.parse.unquote(v)
    return ""


def _session_cookie(sid: str, max_age: int = macc.SESSION_TTL_SEC) -> str:
    return (f"{SESSION_COOKIE}={sid}; Path=/; HttpOnly; SameSite=Lax; "
            f"Max-Age={int(max_age)}")


def _clear_session_cookie() -> str:
    return f"{SESSION_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0"


def _session_account(handler: Any, svc: "InviteService"
                     ) -> tuple[dict[str, Any] | None, dict[str, Any] | None, str]:
    sid = _cookie(handler, SESSION_COOKIE)
    account, session = svc.accounts.get_session(sid)
    if not account:
        return None, None, ""
    return account, session, sid


def _admin_user(handler: Any) -> str | None:
    admin = getattr(getattr(handler, "ctx", None), "admin", None)
    auth = getattr(admin, "auth", None)
    if auth is None:
        return None
    try:
        return auth.verify(_cookie(handler, "admin_session"))
    except Exception:
        return None


def _base_url(handler: Any) -> str:
    env = str(__import__("os").environ.get("METER_H5_BASE_URL") or "").strip().rstrip("/")
    if env:
        return env
    host = handler.headers.get("Host") or "127.0.0.1:8082"
    proto = handler.headers.get("X-Forwarded-Proto") or "http"
    return f"{proto}://{host}"


def _service(handler: Any) -> InviteService | None:
    ctx = getattr(handler, "ctx", None)
    svc = getattr(ctx, "invite_service", None)
    if not isinstance(svc, InviteService):
        store = getattr(ctx, "store", None)
        hub = getattr(ctx, "hub", None)
        if store is None:
            return None
        svc = InviteService(store, hub)
        try:
            ctx.invite_service = svc
            engine = getattr(ctx, "engine", None)
            if engine is not None:
                engine.event_sink = svc.events.add
        except Exception:
            pass
    ipban = getattr(getattr(ctx, "admin", None), "ipban", None)
    if ipban is not None:
        svc.ipban = ipban
    return svc


def _wake(handler: Any, token: str, new_uids: set[str] | None = None,
          force: bool = False) -> None:
    ctx = handler.ctx
    if new_uids:
        try:
            handler._refresh_new_meters(token, set(new_uids))
        except Exception:
            pass
    if force:
        kick_tokens = getattr(ctx, "kick_tokens", None)
        kick_lock = getattr(ctx, "kick_lock", None)
        if isinstance(kick_tokens, set):
            if kick_lock is not None:
                with kick_lock:
                    kick_tokens.add(token)
            else:
                kick_tokens.add(token)
    wake = getattr(ctx, "wake", None)
    if wake is not None:
        wake.set()


def route_request(handler: Any, method: str, path: str) -> bool:
    """处理邀请 H5 与邀请后台 API；不匹配返回 False。"""
    method = str(method or "GET").upper()

    if method == "GET" and path in ("/m", "/m/", "/m/login", "/m/login/"):
        return _html(handler, LOGIN_HTML)
    if method == "GET" and path in ("/m/invite", "/m/invite/"):
        return _html(handler, INVITE_HTML)
    if method == "GET" and path in ("/m/my", "/m/my/"):
        return _html(handler, MY_HTML)
    if method == "GET" and path in ("/m/manage", "/m/manage/"):
        return _html(handler, MANAGE_HTML)
    if method == "GET" and path in ("/m/admin", "/m/admin/"):
        if not _admin_user(handler):
            query = urllib.parse.urlparse(getattr(handler, "path", "")).query
            embedded = urllib.parse.parse_qs(query).get("embed", [""])[0] == "1"
            if embedded:
                login_html = """<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>登录已过期</title></head>
<body style="font-family:sans-serif;padding:24px;color:#172033">
<h3>管理后台登录已过期</h3><p>正在返回完整后台登录页…</p>
<script>try{if(window.top&&window.top!==window.self){window.top.location.href='/admin/'}else{location.href='/admin/'}}catch(e){location.href='/admin/'}</script>
<noscript><a href="/admin/" target="_top">前往登录</a></noscript></body></html>"""
            else:
                login_html = "<h3>请先登录管理后台</h3><a href='/admin/'>前往登录</a>"
            return _html(handler, login_html, 401)
        return _html(handler, ADMIN_HTML)
    if method == "GET" and path in ("/m/wecom/callback", "/m/wecom/callback/"):
        svc = _service(handler)
        if svc is None:
            return _html(handler, "<h3>服务暂不可用</h3>", 503)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        result = svc.oauth_callback((query.get("code") or [""])[0],
                                    (query.get("state") or [""])[0])
        if result.get("ok") and result.get("managePath"):
            handler.send_response(302)
            handler.send_header("Location", str(result["managePath"]))
            handler.end_headers()
            return True
        color = "#16a34a" if result.get("ok") else "#dc2626"
        back = ("<p><a href='javascript:history.back()'>返回上一页</a></p>"
                if result.get("purpose") == "activate" or not result.get("ok") else "")
        page = f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>企业微信绑定</title>
<style>body{{font-family:-apple-system,BlinkMacSystemFont,'PingFang SC',sans-serif;background:#f5f7fb;padding:32px 18px}}
.card{{max-width:560px;margin:auto;background:#fff;border-radius:16px;padding:24px;box-shadow:0 8px 28px rgba(20,40,80,.08)}}
h2{{color:{color};margin-top:0}}a{{color:#2563eb;font-weight:700}}</style></head>
<body><div class="card"><h2>{'绑定成功' if result.get('ok') else '绑定未完成'}</h2>
<p>{str(result.get('message') or '')}</p>{back}</div></body></html>"""
        return _html(handler, page, 200 if result.get("ok") else 400)

    if path.startswith("/admin/api/meter-invites"):
        if not _admin_user(handler):
            return _json(handler, {"ok": False, "error": "unauthorized"}, 401)
        svc = _service(handler)
        if svc is None:
            return _json(handler, {"ok": False, "error": "unavailable"}, 503)
        return _admin_api(handler, method, path, svc)

    if not path.startswith("/api/meter-h5/"):
        return False
    svc = _service(handler)
    if svc is None:
        return _json(handler, {"ok": False, "error": "unavailable"}, 503)

    if method == "GET" and path == "/api/meter-h5/auth/me":
        account, session, _sid = _session_account(handler, svc)
        if not account:
            return _json(handler, {"ok": False, "error": "unauthorized"}, 401)
        return _json(handler, {"ok": True, "account": svc.account_me(account, session)})

    if method == "GET" and path == "/api/meter-h5/manage/state":
        account, session, sid = _session_account(handler, svc)
        if not account:
            return _json(handler, {"ok": False, "error": "unauthorized",
                                    "message": "登录已过期，请重新登录"}, 401)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(handler.path).query)
        invite_id = (query.get("inviteId", [""])[0]
                     or str((session or {}).get("currentInviteId") or ""))
        rec, tenant, ttoken, err = svc.resolve_account_tenant(account, invite_id)
        if err:
            status = 403 if err.get("error") in ("forbidden", "invite_not_active",
                                                 "invite_not_found") else 400
            return _json(handler, err, status)
        assert rec and tenant
        svc.accounts.update_session(sid, currentInviteId=str(rec.get("id")))
        snapshot = {}
        try:
            snapshot = handler._snapshot(ttoken, tenant)
        except Exception:
            snapshot = {}
        return _json(handler, svc.public_manage_state(rec, tenant, snapshot))

    if method != "POST":
        return _json(handler, {"ok": False, "error": "method_not_allowed"}, 405)
    body = handler._read_json()
    if body is None:
        return _json(handler, {"ok": False, "error": "bad_json"}, 400)

    if path == "/api/meter-h5/internal/wecom/inbound":
        token = handler.headers.get("X-Setup-Token", "") if hasattr(handler, "headers") else ""
        if not valid_internal_relay_token(token):
            return _json(handler, {"ok": False, "error": "unauthorized"}, 401)
        # 中继在本机转发时 Host 可能是回环地址；消息内链接使用服务端公网基准配置。
        result = svc.handle_wecom_inbound(body if isinstance(body, dict) else {})
        return _json(handler, result, 200 if result.get("ok") else 400)

    public_rate_paths = {
        "/api/meter-h5/inspect",
        "/api/meter-h5/claim-bind",
        "/api/meter-h5/bindings",
        "/api/meter-h5/activate",
        "/api/meter-h5/bind-code/create",
        "/api/meter-h5/bind-code/state",
        "/api/meter-h5/auth/register",
        "/api/meter-h5/auth/login",
    }
    if path in public_rate_paths:
        rate_limit = (PUBLIC_ACTIVATE_RATE_LIMIT if path.endswith("/activate")
                      else PUBLIC_RATE_LIMIT)
        if not public_limiter.allow(
                f"{path}:{_client_ip(handler)}", rate_limit, PUBLIC_RATE_WINDOW_SEC):
            return _json(handler, {
                "ok": False,
                "error": "rate_limited",
                "message": "操作过于频繁，请稍后再试。",
            }, 429)

    try:
        if path == "/api/meter-h5/auth/register":
            result = svc.register_account(body, _client_ip(handler))
            if result.get("ok") and result.get("sessionId"):
                sid = str(result.pop("sessionId"))
                return _json(handler, result, 200,
                             extra_headers={"Set-Cookie": _session_cookie(sid)})
            return _json(handler, result, 400)
        if path == "/api/meter-h5/auth/login":
            result = svc.login_account(body, _client_ip(handler))
            if result.get("ok") and result.get("sessionId"):
                sid = str(result.pop("sessionId"))
                return _json(handler, result, 200,
                             extra_headers={"Set-Cookie": _session_cookie(sid)})
            status = 429 if result.get("error") == "locked" else 401
            return _json(handler, result, status)
        if path == "/api/meter-h5/auth/logout":
            svc.accounts.destroy_session(_cookie(handler, SESSION_COOKIE))
            return _json(handler, {"ok": True}, 200,
                         extra_headers={"Set-Cookie": _clear_session_cookie()})
        if path == "/api/meter-h5/auth/change-password":
            account, _session, _sid = _session_account(handler, svc)
            if not account:
                return _json(handler, {"ok": False, "error": "unauthorized"}, 401)
            result = svc.change_account_password(
                account,
                str(body.get("oldPassword") or body.get("old_password") or ""),
                str(body.get("newPassword") or body.get("new_password") or ""),
                _sid)
            return _json(handler, result, 200 if result.get("ok") else 400)
        if path == "/api/meter-h5/inspect":
            code = svc.invites.normalize_code(str(body.get("code") or ""))
            rec = svc.invites.find_by_code(code)
            if not rec:
                return _json(handler, {"ok": False, "error": "invalid_code"}, 403)
            status = svc.invites.effective_status(rec)
            if status != "unused":
                return _json(handler, {"ok": False, "error": status,
                                        "message": {"expired": "邀请码已过期", "revoked": "邀请码已作废",
                                                    "consumed": "邀请码已使用", "activating": "开通正在处理中"}.get(status, status)}, 403)
            return _json(handler, {"ok": True, "code": code,
                                   "customerName": rec.get("customerName"),
                                   "servicePeriod": rec.get("servicePeriod"),
                                   "wecomBound": bool(rec.get("pendingWecomUserId")),
                                   "settings": rec.get("settings")})
        if path == "/api/meter-h5/claim-bind":
            result = svc.bind_wecom_claim_to_invite(
                str(body.get("code") or ""), str(body.get("claim") or ""))
            return _json(handler, result, 200 if result.get("ok") else 400)
        if path == "/api/meter-h5/wecom-qr":
            if not svc.invites.find_by_code(str(body.get("code") or "")):
                return _json(handler, {"ok": False, "error": "invalid_code"}, 403)
            qr = svc.hub.wecom_qr() if svc.hub else {"ok": False}
            return _json(handler, qr)
        if path == "/api/meter-h5/bindings":
            code = str(body.get("code") or "")
            rec = svc.invites.find_by_code(code)
            if not rec or svc.invites.effective_status(rec) not in ("unused", "activating"):
                return _json(handler, {"ok": False, "error": "code_unavailable"}, 403)
            activation_id = str(body.get("activationId") or "").strip() or ("act_" + secrets.token_hex(12))
            claimed, err = svc.invites.begin_activation(code, activation_id)
            if err == "activation_in_progress":
                # 同一邀请已有进行中的激活（同账号重试/换设备）：复用原 activationId。
                old_id = str(rec.get("activationId") or "")
                if old_id:
                    activation_id = old_id
                    claimed, err = rec, None
            if err:
                return _json(handler, {"ok": False, "error": err}, 403)
            try:
                _open_id, items = svc.platform_items(str(body.get("queryLink") or ""))
                return _json(handler, {"ok": True, "activationId": activation_id, "items": items})
            except Exception as e:
                svc.invites.fail_activation(claimed["id"], activation_id)
                return _json(handler, {"ok": False, "message": str(e)[:300]}, 400)
        if path == "/api/meter-h5/activate":
            account, sess, sid = _session_account(handler, svc)
            if not account:
                return _json(handler, {"ok": False, "error": "login_required",
                                        "message": "请先注册并登录"}, 401)
            result = svc.activate(body, _base_url(handler))
            if result.get("ok"):
                code = svc.invites.normalize_code(str(body.get("code") or ""))
                rec = svc.invites.find_by_code(code) if code else None
                if rec:
                    svc.accounts.bind_invite_tenant(
                        str(account["id"]), str(rec.get("id")),
                        str(rec.get("tenantToken") or ""))
                    account = svc.accounts.get(str(account["id"])) or account
                    svc.accounts.update_session(sid, currentInviteId=str(rec.get("id")))
                    if isinstance(sess, dict):
                        sess["currentInviteId"] = str(rec.get("id"))
                    result["account"] = svc.account_me(account, sess)
                result.pop("manageUrl", None)
                result.pop("manageToken", None)
                result["redirect"] = "/m/manage"
                return _json(handler, result, 200,
                             extra_headers={"Set-Cookie": _session_cookie(sid)})
            return _json(handler, result, 400)
        if path == "/api/meter-h5/wecom/oauth-start":
            code = str(body.get("code") or "")
            # 注册制后外部 k 一律不再作为凭证：带邀请码走开通前绑定；否则必须登录会话，
            # 由会话选定租户后在服务端内部签发管理凭证。
            account, sess, _sid = _session_account(handler, svc)
            manage_token = ""
            if not code:
                if not account:
                    return _json(handler, {"ok": False, "error": "unauthorized"}, 401)
                rec, _tenant, _tt, err = svc.resolve_account_tenant(
                    account, str(body.get("inviteId") or (sess or {}).get("currentInviteId") or ""))
                if err:
                    return _json(handler, err, 403)
                manage_token = svc.invites.manage_token_for(str(rec["id"]))
            purpose = "manage" if manage_token else "activate"
            result = svc.oauth_start(
                _base_url(handler), purpose,
                code=code, manage_token=manage_token)
            return _json(handler, result, 200 if result.get("ok") else 400)
        if path == "/api/meter-h5/bind-code/create":
            code = str(body.get("code") or "")
            account, sess, _sid = _session_account(handler, svc)
            manage_token = ""
            if not code:
                if not account:
                    return _json(handler, {"ok": False, "error": "unauthorized",
                                            "message": "请先登录"}, 401)
                rec, _t, _tt, err = svc.resolve_account_tenant(
                    account, str(body.get("inviteId") or (sess or {}).get("currentInviteId") or ""))
                if err:
                    return _json(handler, err, 403)
                manage_token = svc.invites.manage_token_for(str(rec["id"]))
            result = svc.create_bind_code(code=code, manage_token=manage_token)
            return _json(handler, result, 200 if result.get("ok") else 400)
        if path == "/api/meter-h5/bind-code/state":
            code = str(body.get("code") or "")
            account, sess, _sid = _session_account(handler, svc)
            manage_token = ""
            if not code:
                if not account:
                    return _json(handler, {"ok": False, "error": "unauthorized",
                                            "message": "请先登录"}, 401)
                rec, _t, _tt, err = svc.resolve_account_tenant(
                    account, str(body.get("inviteId") or (sess or {}).get("currentInviteId") or ""))
                if err:
                    return _json(handler, err, 403)
                manage_token = svc.invites.manage_token_for(str(rec["id"]))
            result = svc.bind_code_state(code=code, manage_token=manage_token)
            return _json(handler, result, 200 if result.get("ok") else 400)

        # 以下全部需要登录会话（旧版 ?k= 免登录链接已废弃，不再作为凭证；
        # 即使请求里带 k 也一律忽略，统一按账号会话 + 租户归属鉴权）。
        account, sess, sid = _session_account(handler, svc)
        if not account:
            return _json(handler, {"ok": False, "error": "unauthorized",
                                    "message": "登录已过期，请重新登录"}, 401)
        rec, tenant, ttoken, err = svc.resolve_account_tenant(
            account, str(body.get("inviteId") or (sess or {}).get("currentInviteId") or ""))
        if err:
            status = 403 if err.get("error") in ("forbidden", "invite_not_active",
                                                 "invite_not_found") else 400
            return _json(handler, err, status)
        assert rec and tenant
        svc.accounts.update_session(sid, currentInviteId=str(rec.get("id")))
        tenant["__token"] = ttoken

        if path == "/api/meter-h5/manage/events":
            return _json(handler, {"ok": True, "events": svc.events.list(ttoken, 100)})
        if path == "/api/meter-h5/manage/qr":
            return _json(handler, svc.hub.wecom_qr() if svc.hub else {"ok": False})
        if path == "/api/meter-h5/manage/settings":
            if not tenant.get("enabled"):
                pass
            res = svc.update_settings(ttoken, body)
            if res.get("ok"):
                _wake(handler, ttoken)
            return _json(handler, res, 200 if res.get("ok") else 400)
        if path == "/api/meter-h5/manage/discover":
            try:
                _open_id, items = svc.platform_items(
                    str((tenant.get("settings") or {}).get("queryLink") or ""))
                return _json(handler, {"ok": True, "items": items})
            except Exception as e:
                return _json(handler, {"ok": False, "message": str(e)[:300]}, 400)
        if path == "/api/meter-h5/manage/add":
            old = {str(m.get("uid")) for m in tenant.get("meters") or [] if isinstance(m, dict)}
            res = svc.add_meters_from_platform(ttoken, body.get("uids"))
            if res.get("ok"):
                new_uids = set(res.get("added") or []) - old
                _wake(handler, ttoken, new_uids)
            return _json(handler, res, 200 if res.get("ok") else 400)
        if path == "/api/meter-h5/manage/bind-meter":
            try:
                res = svc.bind_platform_meter(ttoken, str(body.get("uid") or ""),
                                              str(body.get("room") or ""))
            except Exception as e:
                res = {"ok": False, "message": str(e)[:300]}
            if res.get("ok"):
                _wake(handler, ttoken, {str(res.get("uid") or "")})
            return _json(handler, res, 200 if res.get("ok") else 400)
        if path == "/api/meter-h5/manage/unbind-meter":
            try:
                res = svc.unbind_platform_meter(ttoken, str(body.get("uid") or ""))
            except Exception as e:
                res = {"ok": False, "message": str(e)[:300]}
            return _json(handler, res, 200 if res.get("ok") else 400)
        if path == "/api/meter-h5/manage/set-meters":
            res = svc.set_meters(
                ttoken,
                body.get("uids") if isinstance(body.get("uids"), list) else [],
                body.get("rooms") if isinstance(body.get("rooms"), dict) else None)
            if res.get("ok"):
                _wake(handler, ttoken)
            return _json(handler, res, 200 if res.get("ok") else 400)
        if path == "/api/meter-h5/manage/run":
            if not tenant.get("enabled") or not mw.Engine.service_active(tenant):
                return _json(handler, {"ok": False, "error": "service_stopped",
                                        "message": "值守已停止或服务已到期"}, 409)
            now = time.time()
            with _manual_run_lock:
                if now - float(_manual_run_last.get(ttoken, 0)) < MANUAL_RUN_MIN_INTERVAL_SEC:
                    return _json(handler, {"ok": False, "error": "too_frequent"}, 429)
                _manual_run_last[ttoken] = now
            _wake(handler, ttoken, force=True)
            svc.events.add(ttoken, "manual_refresh", True, len(tenant.get("meters") or []), "房东手动刷新")
            return _json(handler, {"ok": True, "queued": True, "scoped": True})
        if path == "/api/meter-h5/manage/wecom":
            res = svc.save_wecom(tenant, str(body.get("userId") or ""),
                                 bool(body.get("enabled", True)))
            if res.get("ok") and body.get("test", True) is not False and body.get("enabled", True):
                try:
                    res["test"] = svc.test_push(tenant)
                except Exception as e:
                    res["test"] = {"ok": False, "error": str(e)[:200]}
            return _json(handler, res, 200 if res.get("ok") else 400)
        if path == "/api/meter-h5/manage/test":
            res = svc.test_push(tenant)
            return _json(handler, res, 200 if res.get("ok") else 400)
        if path == "/api/meter-h5/manage/renew":
            res = svc.renew(rec, str(body.get("code") or ""))
            if res.get("ok"):
                _wake(handler, ttoken)
            return _json(handler, res, 200 if res.get("ok") else 400)
        return _json(handler, {"ok": False, "error": "not_found"}, 404)
    except Exception as e:
        mw.log.exception("meter invite h5 error")
        return _json(handler, {"ok": False, "error": "server_error", "message": str(e)[:200]}, 500)


def _admin_api(handler: Any, method: str, path: str, svc: InviteService) -> bool:
    base = "/admin/api/meter-invites"
    if method == "GET" and path == base:
        # 打开邀请/电表列表时幂等补齐早期直建租户的邀请锚点，保证账号管理可开号。
        try:
            svc.sync_tenant_invites(operator="admin-open")
        except Exception:
            mw.log.exception("sync tenant invites failed")
        return _json(handler, {"ok": True, "invites": svc.admin_rows(),
                               "periods": SERVICE_PERIODS})
    if method == "GET" and path == base + "/accounts":
        return _json(handler, {"ok": True, "accounts": svc.admin_account_rows()})
    if method == "GET" and path == base + "/wecom-commands":
        return _json(handler, svc.wecom_commands.overview())
    if method != "POST":
        return _json(handler, {"ok": False, "error": "method_not_allowed"}, 405)
    body = handler._read_json() or {}

    if path == base + "/sync-tenant-invites":
        return _json(handler, svc.sync_tenant_invites(operator="admin"))

    if path == base + "/wecom-commands/save":
        try:
            return _json(handler, svc.wecom_commands.save(body))
        except ValueError as e:
            return _json(handler, {"ok": False, "error": "invalid_commands",
                                   "message": str(e)}, 400)
    if path == base + "/wecom-commands/reset":
        return _json(handler, svc.wecom_commands.reset(str(body.get("id") or "")))

    if path == base + "/create":
        rec, code = svc.invites.create_invite(
            str(body.get("customerName") or ""), str(body.get("servicePeriod") or "1m"),
            body.get("settings") if isinstance(body.get("settings"), dict) else None,
            operator=_admin_user(handler) or "admin")
        link = f"{_base_url(handler)}/m/invite?c={urllib.parse.quote(code)}"
        return _json(handler, {"ok": True, "invite": rec, "code": code, "inviteUrl": link})

    if path == base + "/account-create":
        result, err = svc.admin_create_account(
            str(body.get("inviteId") or body.get("id") or ""),
            str(body.get("phone") or ""),
            str(body.get("password") or ""),
            created_by=_admin_user(handler) or "admin")
        if err:
            status = 409 if err in ("already_bound", "phone_exists") else 400
            return _json(handler, {"ok": False, "error": err}, status)
        return _json(handler, {"ok": True, **(result or {})})
    if path == base + "/account-reset-password":
        provided = str(body.get("password") or "")
        account, password, err = svc.accounts.admin_reset_password(
            str(body.get("accountId") or ""), provided)
        if err:
            return _json(handler, {"ok": False, "error": err}, 400)
        return _json(handler, {
            "ok": True,
            "temporaryPassword": "" if provided else (password or ""),
            "account": svc.accounts.safe_view(account, reveal_phone=True)})
    if path == base + "/account-set-phone":
        account, err = svc.accounts.admin_set_phone(
            str(body.get("accountId") or ""), str(body.get("phone") or ""))
        if err:
            return _json(handler, {"ok": False, "error": err},
                         409 if err == "phone_exists" else 400)
        return _json(handler, {"ok": True,
                                "account": svc.accounts.safe_view(account, reveal_phone=True)})
    if path == base + "/account-set-status":
        account, err = svc.accounts.admin_set_status(
            str(body.get("accountId") or ""), str(body.get("status") or ""))
        if err:
            return _json(handler, {"ok": False, "error": err}, 400)
        return _json(handler, {"ok": True,
                                "account": svc.accounts.safe_view(account, reveal_phone=True)})
    if path == base + "/account-delete":
        ok = svc.accounts.admin_delete(str(body.get("accountId") or ""))
        return _json(handler, {"ok": ok})
    if path == base + "/revoke-all-links":
        return _json(handler, svc.revoke_all_manage_links())

    invite_id = str(body.get("id") or "")
    if path == base + "/revoke-code":
        rec = svc.invites.revoke_unused(invite_id)
        return _json(handler, {"ok": bool(rec)})
    if path == base + "/delete":
        result = svc.delete_invite_cascade(invite_id)
        if result.get("ok"):
            return _json(handler, result)
        status = 404 if result.get("error") == "invite_not_found" else 409
        return _json(handler, result, status)
    if path == base + "/regenerate-code":
        rec, code = svc.invites.regenerate_code(invite_id)
        if not rec or not code:
            return _json(handler, {"ok": False, "error": "not_available"}, 400)
        return _json(handler, {"ok": True, "code": code,
                               "inviteUrl": f"{_base_url(handler)}/m/invite?c={urllib.parse.quote(code)}"})
    if path == base + "/revoke-link":
        rec = svc.invites.revoke_manage_link(invite_id)
        return _json(handler, {"ok": bool(rec)})
    if path == base + "/restore-link":
        rec = svc.invites.restore_manage_link(invite_id)
        return _json(handler, {"ok": bool(rec)})
    if path == base + "/manage-link":
        # 注册制后不再签发免登录 k 链接，统一返回固定登录地址（保留端点兼容旧后台缓存）。
        rec = svc.invites.get(invite_id)
        if not rec or rec.get("status") != "consumed":
            return _json(handler, {"ok": False, "error": "not_consumed"}, 400)
        login_url = _base_url(handler) + "/m/"
        return _json(handler, {"ok": True, "deprecated": True,
                               "loginUrl": login_url, "manageUrl": login_url})
    if path == base + "/set-enabled":
        stopped = bool(body.get("stopped"))
        rec = svc.set_invite_stopped(invite_id, stopped)
        if not rec:
            return _json(handler, {"ok": False}, 404)
        return _json(handler, {"ok": True})
    return _json(handler, {"ok": False, "error": "not_found"}, 404)
