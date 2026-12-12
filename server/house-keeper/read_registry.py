#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""只读接入码 / 只读令牌登记册（read_registry）。

文件与职责（都放在数据目录 /opt/meter-watch 下）：
- public_read_code.txt   固定数字接入码，一行；插件拿它换令牌。默认 9823。
- public_read_tokens.json 令牌登记册：id / token / 设备 / 创建时间 / 最近使用 / 是否启用。
- public_read_token.txt  旧版纯文本令牌（一行一个），首次读取时自动并进 JSON，之后只作兼容。

并发：所有读写都在进程内锁里完成；写文件用「临时文件 + os.replace」，
避免后台改码时插件正好在读，读到半截文件。
"""
from __future__ import annotations

import json
import os
import secrets
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

CODE_FILE = "public_read_code.txt"
REGISTRY_FILE = "public_read_tokens.json"
LEGACY_FILE = "public_read_token.txt"
DEFAULT_CODE = "9823"
MAX_ACTIVE_TOKENS = 100
MAX_RECORDS = 300
TOUCH_INTERVAL_SEC = 300

_LOCK = threading.RLock()
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _registry_path(root: Path) -> Path:
    return Path(root) / REGISTRY_FILE


def _read_json(root: Path, force: bool = False) -> dict[str, Any]:
    path = _registry_path(root)
    key = str(path)
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    with _LOCK:
        hit = _CACHE.get(key)
        if not force and hit and hit[0] == mtime:
            return hit[1]
        doc: dict[str, Any] = {"version": 1, "updatedAt": "", "tokens": []}
        if mtime:
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(raw, dict) and isinstance(raw.get("tokens"), list):
                    doc = raw
            except (OSError, ValueError):
                doc = {"version": 1, "updatedAt": "", "tokens": []}
        doc = _migrate_legacy(root, doc, mtime)
        _CACHE[key] = (path.stat().st_mtime if path.exists() else 0.0, doc)
        return doc


def _migrate_legacy(root: Path, doc: dict[str, Any], reg_mtime: float) -> dict[str, Any]:
    """把旧版 public_read_token.txt 里的令牌并进登记册，只做一次。"""
    legacy = Path(root) / LEGACY_FILE
    try:
        lines = [ln.strip() for ln in legacy.read_text(encoding="utf-8").splitlines()
                 if ln.strip() and not ln.strip().startswith("#")]
    except OSError:
        lines = []
    known = {str(t.get("token") or "") for t in doc.get("tokens", [])}
    missing = [ln for ln in lines if ln not in known]
    if not missing:
        return doc
    try:
        created = datetime.fromtimestamp(legacy.stat().st_mtime).astimezone().isoformat(timespec="seconds")
    except OSError:
        created = _now()
    for token in missing:
        doc.setdefault("tokens", []).append({
            "id": "rk_" + token[:10],
            "token": token,
            "device": "历史令牌（旧版文本）",
            "createdAt": created,
            "lastUsedAt": "",
            "enabled": True,
            "scopes": ["read"],
            "revokedAt": "",
        })
    doc["updatedAt"] = _now()
    _write_json(root, doc)
    return doc


def _write_json(root: Path, doc: dict[str, Any]) -> None:
    path = _registry_path(root)
    doc["updatedAt"] = _now()
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    with _LOCK:
        try:
            _CACHE[str(path)] = (path.stat().st_mtime, doc)
        except OSError:
            _CACHE.pop(str(path), None)


def get_code(root: Path) -> str:
    try:
        first = next((ln.strip() for ln in
                      (Path(root) / CODE_FILE).read_text(encoding="utf-8").splitlines()
                      if ln.strip()), "")
        if first:
            return first
    except OSError:
        pass
    return DEFAULT_CODE


def set_code(root: Path, code: str) -> str:
    code = str(code or "").strip()
    # 外部只读码固定 4 位，和 App 的 8 位设备授权码彻底区分。
    if not (code.isdigit() and len(code) == 4):
        raise ValueError("外部只读码只能是 4 位数字")
    path = Path(root) / CODE_FILE
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(code + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return code


def verify_code(root: Path, code: str) -> bool:
    import hmac
    return bool(code) and hmac.compare_digest(str(code), get_code(root))


def _active(record: dict[str, Any]) -> bool:
    return bool(record.get("enabled")) and not record.get("revokedAt")


def list_tokens(root: Path) -> list[dict[str, Any]]:
    doc = _read_json(root)
    items = [dict(t) for t in doc.get("tokens", [])]
    items.sort(key=lambda t: str(t.get("createdAt") or ""), reverse=True)
    for t in items:
        t["active"] = _active(t)
        if not isinstance(t.get("scopes"), list) or not t.get("scopes"):
            t["scopes"] = ["read"]
    return items


def stats(root: Path) -> dict[str, int]:
    items = list_tokens(root)
    return {
        "total": len(items),
        "active": sum(1 for t in items if t["active"]),
        "revoked": sum(1 for t in items if not t["active"]),
        "used": sum(1 for t in items if t.get("lastUsedAt")),
    }


def issue_token(root: Path, device: str = "", scopes: tuple[str, ...] | list[str] | None = None,
                reuse_existing: bool = False) -> dict[str, Any]:
    wanted = [str(x).strip() for x in (scopes or ("read",)) if str(x).strip()]
    wanted = [x for x in wanted if x in ("read", "robot")]
    if not wanted:
        wanted = ["read"]
    with _LOCK:
        doc = _read_json(root, force=True)
        tokens = doc.setdefault("tokens", [])
        # 同一设备重复换码时复用同一只令牌，避免机器人每次重装/重开都堆一条。
        # 后台手动下发仍传 reuse_existing=False，保留“每个用途单独一条”的能力。
        if reuse_existing:
            same_device = str(device or "").strip()[:60] or "未命名设备"
            for t in reversed(tokens):
                if not _active(t):
                    continue
                if str(t.get("device") or "") != same_device:
                    continue
                have = t.get("scopes") if isinstance(t.get("scopes"), list) else ["read"]
                if set(wanted) <= set(have):
                    return dict(t)
        if sum(1 for t in tokens if _active(t)) >= MAX_ACTIVE_TOKENS:
            raise ValueError(f"启用中的令牌已达上限 {MAX_ACTIVE_TOKENS} 个，请先停用不用的")
        token = secrets.token_hex(24)
        record = {
            "id": "rk_" + token[:10],
            "token": token,
            "device": (device or "").strip()[:60] or "未命名设备",
            "scopes": wanted,
            "createdAt": _now(),
            "lastUsedAt": "",
            "enabled": True,
            "revokedAt": "",
        }
        tokens.append(record)
        if len(tokens) > MAX_RECORDS:
            drop = [i for i, t in enumerate(tokens) if not _active(t)]
            for i in reversed(drop[:len(tokens) - MAX_RECORDS]):
                tokens.pop(i)
        _write_json(root, doc)
        return dict(record)


def verify_token(root: Path, token: str, scope: str = "") -> bool:
    if not token:
        return False
    import hmac
    for t in list_tokens(root):
        if not _active(t):
            continue
        if not hmac.compare_digest(str(t.get("token") or ""), str(token)):
            continue
        if scope:
            scopes = t.get("scopes") if isinstance(t.get("scopes"), list) else ["read"]
            if scope not in scopes:
                return False
        return True
    return False


def touch_token(root: Path, token: str) -> None:
    """记录最近使用时间；同一令牌 5 分钟内最多落一次盘。"""
    from datetime import datetime as _dt
    with _LOCK:
        doc = _read_json(root, force=True)
        changed = False
        for t in doc.get("tokens", []):
            if str(t.get("token") or "") != str(token):
                continue
            last = str(t.get("lastUsedAt") or "")
            if last:
                try:
                    if (_dt.now().astimezone() - _dt.fromisoformat(last)).total_seconds() < TOUCH_INTERVAL_SEC:
                        return
                except ValueError:
                    pass
            t["lastUsedAt"] = _now()
            changed = True
            break
        if changed:
            _write_json(root, doc)


def revoke_token(root: Path, token_id: str) -> bool:
    with _LOCK:
        doc = _read_json(root, force=True)
        for t in doc.get("tokens", []):
            if str(t.get("id") or "") != str(token_id):
                continue
            if not _active(t):
                return True
            t["enabled"] = False
            t["revokedAt"] = _now()
            _write_json(root, doc)
            return True
    return False


def delete_token(root: Path, token_id: str) -> bool:
    with _LOCK:
        doc = _read_json(root, force=True)
        tokens = doc.get("tokens", [])
        for i, t in enumerate(tokens):
            if str(t.get("id") or "") != str(token_id):
                continue
            if _active(t):
                raise ValueError("启用中的令牌不能直接删除，请先停用")
            token = str(t.get("token") or "")
            tokens.pop(i)
            _write_json(root, doc)
            _drop_legacy_line(root, token)
            return True
    return False


def reset_tokens(root: Path) -> dict[str, int]:
    """清空全部已下发令牌，并清掉旧版纯文本令牌，避免迁移时又被读回来。"""
    with _LOCK:
        doc = _read_json(root, force=True)
        old = doc.get("tokens") if isinstance(doc.get("tokens"), list) else []
        count = len(old)
        doc["tokens"] = []
        _write_json(root, doc)
        try:
            (Path(root) / LEGACY_FILE).write_text("", encoding="utf-8")
        except OSError:
            pass
        return {"removed": count}

def _drop_legacy_line(root: Path, token: str) -> None:
    """删除记录时同步清掉旧版文本里的同一行，避免下次读取又被并回来。"""
    if not token:
        return
    path = Path(root) / LEGACY_FILE
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return
    kept = [ln for ln in lines if ln.strip() != token]
    if len(kept) == len(lines):
        return
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text("\n".join(kept) + ("\n" if kept else ""), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
