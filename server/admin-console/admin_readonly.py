#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理后台 · 只读接入（admin_readonly）

管理微信插件 / 第三方工具的只读接入：
- 查看 / 修改固定数字接入码（插件填码换令牌）
- 查看已下发令牌：设备、创建时间、最近使用、启停状态
- 下发新令牌、停用、删除记录
令牌与 App 租户令牌隔离，只能读房源展示字段，不能写删。
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

try:
    import read_registry as rr
except ImportError:  # 本地源码树兜底
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "house-keeper"))
    import read_registry as rr


class ReadOnlyConsole:
    def __init__(self, store: Any) -> None:
        self.store = store

    @property
    def root(self) -> Path:
        return Path(self.store.path.parent)

    def overview(self) -> dict[str, Any]:
        return {
            "ok": True,
            "code": rr.get_code(self.root),
            "defaultCode": rr.DEFAULT_CODE,
            "tokens": rr.list_tokens(self.root),
            "stats": rr.stats(self.root),
        }

    def set_code(self, code: str) -> dict[str, Any]:
        try:
            value = rr.set_code(self.root, code)
        except ValueError as exc:
            return {"ok": False, "error": "invalid_code", "detail": str(exc)}
        return {"ok": True, "code": value}

    def issue(self, device: str) -> dict[str, Any]:
        try:
            record = rr.issue_token(self.root, device)
        except ValueError as exc:
            return {"ok": False, "error": "limit", "detail": str(exc)}
        return {"ok": True, "item": record}

    def reset(self) -> dict[str, Any]:
        result = rr.reset_tokens(self.root)
        return {"ok": True, **result}

    def revoke(self, token_id: str) -> dict[str, Any]:
        if not token_id:
            return {"ok": False, "error": "missing_id"}
        if not rr.revoke_token(self.root, token_id):
            return {"ok": False, "error": "not_found"}
        return {"ok": True}

    def delete(self, token_id: str) -> dict[str, Any]:
        if not token_id:
            return {"ok": False, "error": "missing_id"}
        try:
            ok = rr.delete_token(self.root, token_id)
        except ValueError as exc:
            return {"ok": False, "error": "active", "detail": str(exc)}
        return {"ok": True} if ok else {"ok": False, "error": "not_found"}
