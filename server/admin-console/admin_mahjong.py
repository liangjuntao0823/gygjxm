#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""管理后台 · 麻将助手（admin_mahjong）

只读取麻将服务已经落盘的 matches.jsonl，通过微信机器人通道把每局/整场战绩发到指定群。
不新增推送通道，不启动/重启麻将服务。
"""

from __future__ import annotations

import time
from typing import Any


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts or time.time()))


class MahjongConsole:
    def __init__(self, watcher: Any) -> None:
        self.watcher = watcher

    def _queue_stats(self) -> dict[str, Any]:
        q = getattr(self.watcher, "queue", None)
        if q is None:
            return {"ok": False, "error": "robot_unavailable"}
        try:
            st = q.stats()
            return st if isinstance(st, dict) else {"ok": False}
        except Exception as exc:
            return {"ok": False, "error": str(exc)[:120]}

    def overview(self) -> dict[str, Any]:
        snap = self.watcher.snapshot() if self.watcher is not None else {"ok": False}
        q = self._queue_stats()
        raw_age = q.get("pullAgeSec")
        age = -1 if raw_age is None else int(raw_age)
        cfg = snap.get("settings") or {}
        group = str(cfg.get("groupId") or "")
        return {
            "ok": True,
            "settings": cfg,
            "templates": (self.watcher.template_view()
                          if self.watcher is not None and hasattr(self.watcher, "template_view") else {}),
            "watcher": snap.get("watcher") or {},
            "recent": snap.get("recent") or [],
            "robot": {
                "pending": q.get("pending", 0),
                "total": q.get("total", 0),
                "online": 0 <= age <= 180,
                "lastPullAt": q.get("lastPullAt", ""),
                "pullAgeSec": q.get("pullAgeSec", 0),
            },
            "groupConfigured": group.endswith("@chatroom"),
            "updatedAt": cfg.get("updatedAt") or "",
        }

    def save(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.watcher is None:
            return {"ok": False, "error": "watcher_unavailable"}
        group = str(body.get("groupId") or "").strip()
        if group and not group.endswith("@chatroom"):
            return {"ok": False, "error": "bad_group_id",
                    "message": "群 ID 必须以 @chatroom 结尾，请在麻将群打开插件点「抓当前群」"}
        patch: dict[str, Any] = {"groupId": group}
        for key in ("enabled", "roundEnabled", "matchEnabled"):
            if key in body:
                patch[key] = bool(body.get(key))
        templates = body.get("templates") if isinstance(body.get("templates"), dict) else {}
        for name, key in (("round", "roundTemplate"), ("match", "matchTemplate"),
                          ("test", "testTemplate")):
            item = templates.get(name)
            if isinstance(item, dict):
                patch[key] = {"title": str(item.get("title") or ""),
                              "body": str(item.get("body") or "")}
        if patch.get("enabled") is True and not group:
            return {"ok": False, "error": "group_required",
                    "message": "开启麻将播报前，先填麻将群 ID"}
        cfg = self.watcher.update_config(patch)
        return {"ok": True, "settings": cfg, "overview": self.overview()}

    def set_group(self, group_id: str, source: str = "plugin") -> dict[str, Any]:
        group = str(group_id or "").strip()
        if not group.endswith("@chatroom"):
            return {"ok": False, "error": "bad_group_id"}
        if self.watcher is None:
            return {"ok": False, "error": "watcher_unavailable"}
        cfg = self.watcher.update_config({"groupId": group})
        return {"ok": True, "groupId": group, "source": source, "settings": cfg}

    def test(self) -> dict[str, Any]:
        if self.watcher is None:
            return {"ok": False, "error": "watcher_unavailable"}
        cfg = self.watcher.config or {}
        group = str(cfg.get("groupId") or "").strip()
        if not group.endswith("@chatroom"):
            return {"ok": False, "error": "group_not_configured",
                    "message": "先在麻将群抓群 ID，再点测试"}
        q = getattr(self.watcher, "queue", None)
        if q is None:
            return {"ok": False, "error": "robot_unavailable"}
        stamp = _iso()
        title, body = self.watcher.test_text()
        body = body or f"时间 {stamp}"
        qid = q.enqueue("mahjong", "test", title, body,
                        target_group=group,
                        idem_key=f"mj-test-{time.time():.3f}",
                        data={"kind": "test", "at": stamp})
        return {"ok": bool(qid), "queueId": qid, "groupId": group,
                "message": "已写入机器人队列，等手机插件拉取" if qid else "入队失败"}
