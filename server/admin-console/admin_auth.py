#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
公寓管家 · 管理后台鉴权（admin-console）
=========================================
- 管理员账号存 admin.json（600，与租户/通知文件同目录），密码用 PBKDF2-HMAC-SHA256
  加盐哈希落盘，绝不存明文；会话 token 仅存内存，不落文件。
- 初始账号 admin / admin，首次登录后强制改密（mustChange=true）。
- 密码规则不设复杂度限制：新密码只需非空字符串（按需求口径）。
- 纯 Python 标准库，无第三方依赖。

会话：内存 dict，Cookie `admin_session`；默认有效期 12 小时，登录/改密后刷新。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any

SESSION_TTL_SEC = 12 * 3600
LOGIN_MAX_FAILURES = 8
LOGIN_LOCK_SEC = 15 * 60
LOGIN_IP_MAX_FAILURES = 40
PBKDF2_ROUNDS = 100_000
INITIAL_USERNAME = "admin"
INITIAL_PASSWORD = "admin"


def _atomic_write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _read_json(path: Path, default: Any) -> Any:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except Exception:
        return default


def _hash_password(password: str, salt: str) -> str:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                              salt.encode("utf-8"), PBKDF2_ROUNDS)
    return dk.hex()


class AdminAuth:
    def __init__(self, home: str | Path):
        self.home = Path(home)
        self.home.mkdir(parents=True, exist_ok=True)
        self.path = self.home / "admin.json"
        self._lock = threading.RLock()
        # 会话仅内存：token -> {"username": str, "expires": float}
        self._sessions: dict[str, dict[str, Any]] = {}
        # 登录失败计数也只放内存，重启即清空；key 为 IP+用户名 / IP。
        self._login_failures: dict[str, dict[str, float | int]] = {}
        self._ensure_default()

    # ---- 账号落盘 ----
    def _doc(self) -> dict[str, Any]:
        d = _read_json(self.path, None)
        if not isinstance(d, dict) or not isinstance(d.get("users"), dict):
            d = {"version": 1, "users": {}}
        return d

    def _save(self, d: dict[str, Any]) -> None:
        _atomic_write_json(self.path, d)

    def _ensure_default(self) -> None:
        with self._lock:
            d = self._doc()
            users = d["users"]
            if INITIAL_USERNAME not in users:
                salt = secrets.token_hex(16)
                users[INITIAL_USERNAME] = {
                    "salt": salt,
                    "hash": _hash_password(INITIAL_PASSWORD, salt),
                    "mustChange": True,
                    "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "lastLogin": "",
                    "loginCount": 0,
                }
                self._save(d)

    def _user(self, username: str) -> dict[str, Any] | None:
        d = self._doc()
        rec = d["users"].get(username)
        return rec if isinstance(rec, dict) else None

    # ---- 会话 ----
    def _login_key_state(self, key: str, now: float) -> dict[str, float | int]:
        state = self._login_failures.get(key)
        if not isinstance(state, dict):
            state = {"count": 0, "lockedUntil": 0.0, "firstAt": now}
            self._login_failures[key] = state
        window_start = float(state.get("firstAt") or now)
        if now - window_start > LOGIN_LOCK_SEC:
            state.update({"count": 0, "firstAt": now, "lockedUntil": 0.0})
        return state

    def _login_locked(self, keys: list[str], now: float) -> int:
        retry_after = 0
        for key in keys:
            state = self._login_key_state(key, now)
            locked_until = float(state.get("lockedUntil") or 0)
            if locked_until > now:
                retry_after = max(retry_after, int(locked_until - now) + 1)
        return retry_after

    def _record_login_failure(self, keys: list[str], limit: int, now: float) -> None:
        for key in keys:
            state = self._login_key_state(key, now)
            count = int(state.get("count") or 0) + 1
            state["count"] = count
            if count >= limit:
                state["lockedUntil"] = now + LOGIN_LOCK_SEC

    def _clear_login_failures(self, keys: list[str]) -> None:
        for key in keys:
            self._login_failures.pop(key, None)

    def login(self, username: str, password: str, client_ip: str = "") -> dict[str, Any]:
        username = str(username or "").strip()
        password = str(password or "")
        client_ip = str(client_ip or "unknown")[:64]
        pair_key = f"login:{client_ip}:{username.lower()}"
        ip_key = f"login-ip:{client_ip}"
        with self._lock:
            now = time.time()
            retry_after = self._login_locked([pair_key, ip_key], now)
            if retry_after:
                return {"ok": False, "error": "too_many_attempts",
                        "retryAfter": retry_after}
            rec = self._user(username)
            password_ok = False
            if rec is not None:
                expect = str(rec.get("hash") or "")
                actual = _hash_password(password, str(rec.get("salt") or ""))
                password_ok = hmac.compare_digest(expect, actual)
            if rec is None or not password_ok:
                # 用户名错误也按同一口径计数，避免通过响应差异枚举账号。
                self._record_login_failure([pair_key], LOGIN_MAX_FAILURES, now)
                self._record_login_failure([ip_key], LOGIN_IP_MAX_FAILURES, now)
                return {"ok": False, "error": "invalid_credentials"}
            self._clear_login_failures([pair_key, ip_key])
            token = secrets.token_urlsafe(32)
            self._sessions[token] = {"username": username, "expires": now + SESSION_TTL_SEC}
            rec["lastLogin"] = time.strftime("%Y-%m-%dT%H:%M:%S")
            rec["loginCount"] = int(rec.get("loginCount") or 0) + 1
            self._save(self._doc())
            return {"ok": True, "token": token,
                    "mustChange": bool(rec.get("mustChange")), "username": username}

    def verify(self, session_token: str | None) -> str | None:
        if not session_token:
            return None
        with self._lock:
            sess = self._sessions.get(session_token)
            if not sess:
                return None
            if sess["expires"] < time.time():
                self._sessions.pop(session_token, None)
                return None
            return sess["username"]

    def must_change(self, username: str) -> bool:
        rec = self._user(username)
        return bool(rec and rec.get("mustChange"))

    def change_password(self, session_token: str, new_password: str) -> dict[str, Any]:
        username = self.verify(session_token)
        if not username:
            return {"ok": False, "error": "unauthorized"}
        new_password = str(new_password or "").strip()
        if not new_password:
            return {"ok": False, "error": "password_required"}
        with self._lock:
            d = self._doc()
            rec = d["users"].get(username)
            if not isinstance(rec, dict):
                return {"ok": False, "error": "unauthorized"}
            salt = secrets.token_hex(16)
            rec["salt"] = salt
            rec["hash"] = _hash_password(new_password, salt)
            rec["mustChange"] = False
            self._save(d)
            # 改密后保留当前会话（也可选择失效重建；这里保留，避免反复登录）
            sess = self._sessions.get(session_token)
            if sess:
                sess["expires"] = time.time() + SESSION_TTL_SEC
            return {"ok": True, "username": username}

    def logout(self, session_token: str | None) -> None:
        if not session_token:
            return
        with self._lock:
            self._sessions.pop(session_token, None)

    def reset_default(self) -> None:
        """调试/兜底：把 admin 重置回初始口令并强制改密。生产不主动调用。"""
        with self._lock:
            d = self._doc()
            salt = secrets.token_hex(16)
            d["users"][INITIAL_USERNAME] = {
                "salt": salt,
                "hash": _hash_password(INITIAL_PASSWORD, salt),
                "mustChange": True,
                "createdAt": time.strftime("%Y-%m-%dT%H:%M:%S"),
                "lastLogin": "",
                "loginCount": 0,
            }
            self._save(d)
            self._sessions.clear()
