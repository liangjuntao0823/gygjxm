#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""电表房东注册账号体系（固定管理地址 + 11 位手机号 + 密码登录）。

设计要点：
- 账号文件 meter_accounts.json 以 0600 保存，密码仅存 PBKDF2-HMAC-SHA256 哈希。
- 登录会话保存在进程内存（重启需重新登录），Cookie 由 meter_invite_h5 下发。
- 一个手机号账号通常对应一个电表租户；数据结构保留 tenantTokens/inviteIds 列表，
  允许管理员把同一房东的多个租户关联到同一账号。
- 本模块不依赖 meter_invite_h5 / meter_watch，便于独立测试与部署。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

PHONE_RE = re.compile(r"^1\d{10}$")
PASSWORD_MIN = 8
PASSWORD_MAX = 64
PBKDF2_ROUNDS = 100_000

SESSION_TTL_SEC = 12 * 3600
LOGIN_MAX_FAILURES = 8
LOGIN_LOCK_SEC = 15 * 60
IP_MAX_FAILURES = 40
FAIL_WINDOW_SEC = 15 * 60

STATUS_ACTIVE = "active"
STATUS_DISABLED = "disabled"


def now_ts() -> float:
    return time.time()


def iso_ts(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts if ts is not None else now_ts()))


def normalize_phone(raw: Any) -> str | None:
    """归一化手机号：去空格/横线，必须是 1 开头的 11 位数字。"""
    text = re.sub(r"[\s\-()]", "", str(raw or ""))
    if PHONE_RE.fullmatch(text):
        return text
    return None


def mask_phone(phone: str) -> str:
    phone = str(phone or "")
    if len(phone) == 11:
        return phone[:3] + "****" + phone[-4:]
    return phone or ""


def validate_password(password: str) -> str | None:
    text = str(password or "")
    if len(text) < PASSWORD_MIN:
        return f"密码至少 {PASSWORD_MIN} 位"
    if len(text) > PASSWORD_MAX:
        return f"密码最长 {PASSWORD_MAX} 位"
    if not re.search(r"[A-Za-z]", text) or not re.search(r"\d", text):
        return "密码需同时包含字母和数字"
    return None


def generate_temp_password(length: int = 12) -> str:
    """生成满足“字母+数字、长度>=8”的一次性随机密码，避免随机串偶发不满足策略。"""
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    while True:
        pwd = "".join(secrets.choice(alphabet) for _ in range(max(length, 10)))
        if any(c.isalpha() for c in pwd) and any(c.isdigit() for c in pwd):
            return pwd


def hash_password(password: str, salt: str | None = None) -> str:
    salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", str(password).encode("utf-8"),
                             salt.encode("utf-8"), PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${salt}${dk.hex()}"


def verify_password(password: str, stored: str) -> bool:
    try:
        algo, rounds, salt, digest = str(stored or "").split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        expected = hashlib.pbkdf2_hmac(
            "sha256", str(password).encode("utf-8"), salt.encode("utf-8"), int(rounds))
        return hmac.compare_digest(expected.hex(), digest)
    except Exception:
        return False


def _atomic_write_json(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".meter_accounts.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(doc, fh, ensure_ascii=False, indent=2)
        os.chmod(tmp_name, 0o600)
        os.replace(tmp_name, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


class AccountStore:
    def __init__(self, home: str | Path):
        self.home = Path(home)
        self.path = self.home / "meter_accounts.json"
        self._lock = threading.RLock()
        self._sessions: dict[str, dict[str, Any]] = {}
        self._failures: dict[str, dict[str, float]] = {}

    # ---------- 持久化 ----------
    def _doc(self) -> dict[str, Any]:
        try:
            raw = self.path.read_text(encoding="utf-8")
            doc = json.loads(raw)
            if isinstance(doc, dict) and isinstance(doc.get("accounts"), dict):
                doc.setdefault("phoneIndex", {})
                return doc
        except FileNotFoundError:
            pass
        except (json.JSONDecodeError, OSError):
            # 文件损坏时不覆盖原文件，按空库运行，避免误删。
            pass
        return {"version": 1, "accounts": {}, "phoneIndex": {}}

    def _save(self, doc: dict[str, Any]) -> None:
        _atomic_write_json(self.path, doc)

    # ---------- 视图 ----------
    @staticmethod
    def safe_view(rec: dict[str, Any], *, reveal_phone: bool = False) -> dict[str, Any]:
        phone = str(rec.get("phone") or "")
        return {
            "id": rec.get("id"),
            "phone": phone if reveal_phone else mask_phone(phone),
            "phoneMasked": mask_phone(phone),
            "status": rec.get("status") or STATUS_ACTIVE,
            "mustChangePassword": bool(rec.get("mustChangePassword")),
            "tenantTokens": list(rec.get("tenantTokens") or []),
            "inviteIds": list(rec.get("inviteIds") or []),
            "tenantCount": len(rec.get("tenantTokens") or []),
            "createdAt": rec.get("createdAt") or "",
            "createdBy": rec.get("createdBy") or "",
            "lastLoginAt": rec.get("lastLoginAt") or "",
            "loginCount": int(rec.get("loginCount") or 0),
            "lastIp": rec.get("lastIp") or "",
        }

    # ---------- 查询 ----------
    def get(self, account_id: str) -> dict[str, Any] | None:
        with self._lock:
            rec = self._doc().get("accounts", {}).get(str(account_id or ""))
            return dict(rec) if isinstance(rec, dict) else None

    def find_by_phone(self, phone: str) -> dict[str, Any] | None:
        normalized = normalize_phone(phone) or str(phone or "").strip()
        if not normalized:
            return None
        with self._lock:
            doc = self._doc()
            account_id = doc.get("phoneIndex", {}).get(normalized)
            rec = doc.get("accounts", {}).get(account_id) if account_id else None
            if isinstance(rec, dict):
                return dict(rec)
            # 兼容索引缺失（如手工编辑过文件）：全表兜底。
            for item in doc.get("accounts", {}).values():
                if isinstance(item, dict) and str(item.get("phone") or "") == normalized:
                    return dict(item)
        return None

    def list_accounts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = [dict(r) for r in self._doc().get("accounts", {}).values()
                    if isinstance(r, dict)]
        rows.sort(key=lambda r: r.get("createdEpoch") or 0, reverse=True)
        return rows

    def account_for_invite(self, invite_id: str) -> dict[str, Any] | None:
        invite_id = str(invite_id or "")
        if not invite_id:
            return None
        for rec in self.list_accounts():
            if invite_id in [str(x) for x in (rec.get("inviteIds") or [])]:
                return rec
        return None

    def account_for_tenant(self, tenant_token: str) -> dict[str, Any] | None:
        tenant_token = str(tenant_token or "")
        if not tenant_token:
            return None
        for rec in self.list_accounts():
            if tenant_token in [str(x) for x in (rec.get("tenantTokens") or [])]:
                return rec
        return None

    # ---------- 账号写入 ----------
    def create_account(self, phone: str, password: str, *, invite_id: str = "",
                      tenant_token: str = "", created_by: str = "self",
                      must_change: bool = False) -> tuple[dict[str, Any] | None, str | None]:
        normalized = normalize_phone(phone)
        if not normalized:
            return None, "invalid_phone"
        pw_error = validate_password(password)
        if pw_error:
            return None, "invalid_password:" + pw_error
        with self._lock:
            doc = self._doc()
            if normalized in doc.get("phoneIndex", {}):
                return None, "phone_exists"
            account_id = "acc_" + secrets.token_hex(12)
            ts = now_ts()
            rec = {
                "id": account_id,
                "phone": normalized,
                "passwordHash": hash_password(password),
                "status": STATUS_ACTIVE,
                "mustChangePassword": bool(must_change),
                "inviteIds": [str(invite_id)] if invite_id else [],
                "tenantTokens": [str(tenant_token)] if tenant_token else [],
                "createdAt": iso_ts(ts),
                "createdEpoch": ts,
                "updatedAt": iso_ts(ts),
                "createdBy": str(created_by or "self")[:60],
                "lastLoginAt": "",
                "lastLoginEpoch": 0,
                "loginCount": 0,
                "lastIp": "",
            }
            doc.setdefault("accounts", {})[account_id] = rec
            doc.setdefault("phoneIndex", {})[normalized] = account_id
            self._save(doc)
            return dict(rec), None

    def bind_invite_tenant(self, account_id: str, invite_id: str,
                           tenant_token: str) -> dict[str, Any] | None:
        with self._lock:
            doc = self._doc()
            rec = doc.get("accounts", {}).get(str(account_id or ""))
            if not isinstance(rec, dict):
                return None
            if invite_id and invite_id not in rec.setdefault("inviteIds", []):
                rec["inviteIds"].append(str(invite_id))
            if tenant_token and tenant_token not in rec.setdefault("tenantTokens", []):
                rec["tenantTokens"].append(str(tenant_token))
            rec["updatedAt"] = iso_ts()
            self._save(doc)
            return dict(rec)

    def change_password(self, account_id: str, old_password: str,
                       new_password: str, keep_sid: str = "") -> tuple[bool, str | None]:
        with self._lock:
            doc = self._doc()
            rec = doc.get("accounts", {}).get(str(account_id or ""))
            if not isinstance(rec, dict):
                return False, "account_not_found"
            if not verify_password(old_password, str(rec.get("passwordHash") or "")):
                return False, "bad_old_password"
            pw_error = validate_password(new_password)
            if pw_error:
                return False, "invalid_password:" + pw_error
            if verify_password(new_password, str(rec.get("passwordHash") or "")):
                return False, "same_password"
            rec["passwordHash"] = hash_password(new_password)
            rec["mustChangePassword"] = False
            rec["updatedAt"] = iso_ts()
            self._save(doc)
            # 改密后让其它会话失效；优先保留调用方指定的当前会话。
            keep = keep_sid or self._session_id_for_account(account_id)
            self.destroy_account_sessions(account_id, keep_sid=keep)
            return True, None

    def admin_reset_password(self, account_id: str,
                             new_password: str = "") -> tuple[dict[str, Any] | None, str | None, str | None]:
        """管理员重置密码；new_password 为空时生成一次性随机密码并仅回显一次。"""
        generated = ""
        password = str(new_password or "")
        if not password:
            generated = generate_temp_password()
            password = generated
        pw_error = validate_password(password)
        if pw_error:
            return None, None, "invalid_password:" + pw_error
        with self._lock:
            doc = self._doc()
            rec = doc.get("accounts", {}).get(str(account_id or ""))
            if not isinstance(rec, dict):
                return None, None, "account_not_found"
            rec["passwordHash"] = hash_password(password)
            rec["mustChangePassword"] = True
            rec["updatedAt"] = iso_ts()
            self._save(doc)
            self.destroy_account_sessions(account_id)
            return dict(rec), (generated or password), None

    def admin_set_phone(self, account_id: str, new_phone: str) -> tuple[dict[str, Any] | None, str | None]:
        normalized = normalize_phone(new_phone)
        if not normalized:
            return None, "invalid_phone"
        with self._lock:
            doc = self._doc()
            rec = doc.get("accounts", {}).get(str(account_id or ""))
            if not isinstance(rec, dict):
                return None, "account_not_found"
            owner = doc.get("phoneIndex", {}).get(normalized)
            if owner and owner != account_id:
                return None, "phone_exists"
            old_phone = str(rec.get("phone") or "")
            rec["phone"] = normalized
            rec["updatedAt"] = iso_ts()
            doc.setdefault("phoneIndex", {})[normalized] = account_id
            if old_phone and old_phone != normalized:
                doc.get("phoneIndex", {}).pop(old_phone, None)
            self._save(doc)
            return dict(rec), None

    def admin_set_status(self, account_id: str, status: str) -> tuple[dict[str, Any] | None, str | None]:
        if status not in (STATUS_ACTIVE, STATUS_DISABLED):
            return None, "invalid_status"
        with self._lock:
            doc = self._doc()
            rec = doc.get("accounts", {}).get(str(account_id or ""))
            if not isinstance(rec, dict):
                return None, "account_not_found"
            rec["status"] = status
            rec["updatedAt"] = iso_ts()
            self._save(doc)
            if status == STATUS_DISABLED:
                self.destroy_account_sessions(account_id)
            return dict(rec), None

    def admin_delete(self, account_id: str) -> bool:
        with self._lock:
            doc = self._doc()
            rec = doc.get("accounts", {}).pop(str(account_id or ""), None)
            if not isinstance(rec, dict):
                return False
            phone = str(rec.get("phone") or "")
            if phone and doc.get("phoneIndex", {}).get(phone) == account_id:
                doc["phoneIndex"].pop(phone, None)
            self._save(doc)
            self.destroy_account_sessions(account_id)
            return True

    # ---------- 登录失败锁定（内存） ----------
    def _failure_state(self, key: str, now: float) -> dict[str, float]:
        state = self._failures.get(key)
        if not isinstance(state, dict):
            state = {"fails": 0, "firstAt": now, "lockedUntil": 0.0}
            self._failures[key] = state
        if state.get("lockedUntil", 0) and float(state["lockedUntil"]) <= now:
            state.update({"fails": 0, "firstAt": now, "lockedUntil": 0.0})
        if now - float(state.get("firstAt") or now) > FAIL_WINDOW_SEC and not state.get("lockedUntil"):
            state.update({"fails": 0, "firstAt": now})
        return state

    def _is_locked(self, key: str, now: float) -> bool:
        state = self._failures.get(key)
        return bool(state and float(state.get("lockedUntil") or 0) > now)

    def _record_failure(self, key: str, limit: int, now: float) -> None:
        state = self._failure_state(key, now)
        state["fails"] = int(state.get("fails") or 0) + 1
        if state["fails"] >= limit:
            state["lockedUntil"] = now + LOGIN_LOCK_SEC

    def _clear_failures(self, *keys: str) -> None:
        for key in keys:
            self._failures.pop(key, None)

    # ---------- 会话 ----------
    def create_session(self, account_id: str, ip: str = "") -> str:
        sid = secrets.token_urlsafe(32)
        now = now_ts()
        with self._lock:
            self._sessions[sid] = {
                "accountId": account_id,
                "createdAt": now,
                "lastSeen": now,
                "ip": str(ip or "")[:64],
                "currentInviteId": "",
            }
        return sid

    def _session_id_for_account(self, account_id: str) -> str | None:
        for sid, sess in self._sessions.items():
            if sess.get("accountId") == account_id:
                return sid
        return None

    def get_session(self, sid: str) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        sid = str(sid or "")
        if not sid:
            return None, None
        now = now_ts()
        with self._lock:
            sess = self._sessions.get(sid)
            if not isinstance(sess, dict):
                return None, None
            if now - float(sess.get("createdAt") or 0) > SESSION_TTL_SEC:
                self._sessions.pop(sid, None)
                return None, None
            rec = self.get(str(sess.get("accountId") or ""))
            if not isinstance(rec, dict) or rec.get("status") != STATUS_ACTIVE:
                self._sessions.pop(sid, None)
                return None, None
            sess["lastSeen"] = now
            return rec, dict(sess)

    def update_session(self, sid: str, **changes: Any) -> None:
        with self._lock:
            sess = self._sessions.get(str(sid or ""))
            if isinstance(sess, dict):
                sess.update(changes)

    def destroy_session(self, sid: str) -> None:
        with self._lock:
            self._sessions.pop(str(sid or ""), None)

    def destroy_account_sessions(self, account_id: str, keep_sid: str | None = None) -> None:
        with self._lock:
            for sid in [s for s, v in self._sessions.items()
                        if v.get("accountId") == account_id and s != keep_sid]:
                self._sessions.pop(sid, None)

    # ---------- 登录 ----------
    def verify_login(self, phone: str, password: str, ip: str = ""
                     ) -> tuple[dict[str, Any] | None, str | None, str | None]:
        normalized = normalize_phone(phone)
        if not normalized:
            return None, "invalid_phone", None
        now = now_ts()
        phone_key = "phone:" + normalized
        ip_key = "ip:" + str(ip or "unknown")
        if self._is_locked(phone_key, now) or self._is_locked(ip_key, now):
            return None, "locked", None

        rec = self.find_by_phone(normalized)
        if not rec or not verify_password(password, str(rec.get("passwordHash") or "")):
            self._record_failure(phone_key, LOGIN_MAX_FAILURES, now)
            self._record_failure(ip_key, IP_MAX_FAILURES, now)
            return None, "invalid_credentials", None
        if rec.get("status") != STATUS_ACTIVE:
            return None, "disabled", None

        with self._lock:
            doc = self._doc()
            stored = doc.get("accounts", {}).get(rec["id"])
            if isinstance(stored, dict):
                stored["lastLoginAt"] = iso_ts(now)
                stored["lastLoginEpoch"] = now
                stored["loginCount"] = int(stored.get("loginCount") or 0) + 1
                stored["lastIp"] = str(ip or "")[:64]
                self._save(doc)
                rec = dict(stored)
        self._clear_failures(phone_key, ip_key)
        sid = self.create_session(rec["id"], ip)
        return rec, None, sid
