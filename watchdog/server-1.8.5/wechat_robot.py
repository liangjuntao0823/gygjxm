# -*- coding: utf-8 -*-
"""微信机器人转发队列。

设计目标：
- 服务器每次业务推送（房源、电表、备份等）落一条到 robot_queue.json；
- 越狱 iPhone 上的微信插件用 /api/robot/pull 长轮询拉取，发送到指定群；
- 插件发送成功后再 /api/robot/ack，服务器标记 delivered，避免重复。

不新开端口，挂在现有 8082 上；数据文件权限 600。
"""

from __future__ import annotations

import hmac
import html
import json
import logging
import os
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

PREFIX = "/api/robot"
MAX_ITEMS = 500
log = logging.getLogger(__name__)


def _now() -> float:
    return time.time()


def _iso(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(ts or _now()))


def _atomic_write(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as fh:
        json.dump(obj, fh, ensure_ascii=False, separators=(",", ":"))
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


class RobotQueue:
    """线程安全的 JSON 队列；只保留最近 MAX_ITEMS 条。"""

    _fail_lock = threading.Lock()
    _fails: dict[str, list[float]] = {}

    def __init__(self, path: str | Path, token: str = "", max_items: int = MAX_ITEMS,
                 codes: list[str] | tuple[str, ...] | None = None,
                 code_provider: Any = None,
                 token_verifier: Any = None, token_issuer: Any = None):
        self.path = Path(path)
        self.token = str(token or "").strip()
        self.max_items = int(max_items)
        self.codes = [str(c).strip() for c in (codes or []) if str(c).strip()]
        # 只读码由 read_registry 动态提供；后台改码后无需重启机器人队列。
        self.code_provider = code_provider if callable(code_provider) else None
        # 机器人使用 read_registry 里的 robot 作用域令牌，不再用固定 token。
        self.token_verifier = token_verifier if callable(token_verifier) else None
        self.token_issuer = token_issuer if callable(token_issuer) else None
        self.lock = threading.RLock()
        self._last_pull_persist = 0.0
        self.bindings: RobotBindings | None = None
        # 管理员私聊指令处理器，由 meter_api 在启动时注入。
        self.command_handler: Any = None
        # 麻将播报群设置回调：插件在当前群点「设为麻将群」时写入后台配置。
        self.mahjong_setter: Any = None
        self.mahjong_tester: Any = None
        self.mahjong_getter: Any = None
        self.mahjong_query: Any = None
        # 电表充值捕获：由 meter_api 在启动时注入总库处理函数。
        self.recharge_reporter: Any = None
        self.recharge_heartbeat: Any = None
        self.doc = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            if self.path.exists():
                with self.path.open("r", encoding="utf-8") as fh:
                    obj = json.load(fh)
                if isinstance(obj, dict):
                    items = obj.get("items")
                    if not isinstance(items, list):
                        items = []
                    # 最近拉取时间是掉线检测的唯一依据，重启后不能丢。
                    return {
                        "seq": int(obj.get("seq") or 0),
                        "items": items[-self.max_items:],
                        "lastPullAt": str(obj.get("lastPullAt") or ""),
                        "lastPullIp": str(obj.get("lastPullIp") or ""),
                        "lastPullTs": float(obj.get("lastPullTs") or 0),
                    }
        except Exception:
            pass
        return {"seq": 0, "items": []}

    def _save(self) -> None:
        _atomic_write(self.path, self.doc)

    @staticmethod
    def _fingerprint(module: str, event_type: str, title: str, body: str,
                     target: str = "", target_type: str = "group") -> str:
        raw = f"{module}|{event_type}|{title}|{body}|{target_type}|{target}".encode(
            "utf-8", "ignore")
        import hashlib
        return hashlib.sha256(raw).hexdigest()[:24]

    def enqueue(self, module: str, event_type: str, title: str, body: str,
                data: dict[str, Any] | None = None, idem_key: str = "",
                target_group: str = "", user_token: str = "",
                target_user: str = "") -> int | None:
        """写一条待转发事件；同一 idem_key 未投递前不重复，60 秒内同文案去重。

        target_group 是群聊 @chatroom，target_user 是微信好友 wxid。
        两者都有时优先 wxid（私聊），不会把私聊内容误发到群里。
        target_group 为空且没有 wxid 时，由插件回落到它自己保存的默认群。
        """
        module = str(module or "generic")[:32]
        event_type = str(event_type or "alert")[:32]
        title = str(title or "")[:120]
        body = str(body or "")[:1000]
        target_group = str(target_group or "").strip()[:256]
        target_user = str(target_user or "").strip()[:128]
        if target_user:
            target_type, target = "user", target_user
        else:
            target_type, target = "group", target_group
        if target_type == "group" and target and not target.endswith("@chatroom"):
            return None
        if target_type == "user" and target.endswith("@chatroom"):
            return None
        if not title and not body:
            return None
        key = str(idem_key or "").strip()[:120]
        if key and target:
            key = f"{key}|{target_type}|{target}"[:120]
        text = title if not body else (title + "\n" + body if title else body)
        fp = self._fingerprint(module, event_type, title, body, target, target_type)
        with self.lock:
            items = self.doc["items"]
            if key:
                for it in items:
                    if it.get("key") == key and it.get("status") != "delivered":
                        # 同一事件按用户逐个 dispatch 时，群目标只需要一条；
                        # 返回已有 id，让后续用户的事件也能记录“已入队”。
                        return int(it["id"])
            # dispatch 会按用户逐个调用，同一文案在 60 秒内只入队一次。
            for it in items[-20:]:
                if it.get("fp") == fp and _now() - float(it.get("ts") or 0) < 60:
                    return int(it["id"])
            self.doc["seq"] = int(self.doc.get("seq") or 0) + 1
            ev = {
                "id": self.doc["seq"],
                "ts": _now(),
                "at": _iso(),
                "module": module,
                "type": event_type,
                "title": title,
                "body": body,
                "text": text,
                "key": key,
                "fp": fp,
                "targetType": target_type,
                "target": target,
                "targetGroup": target if target_type == "group" else "",
                "targetUser": target if target_type == "user" else "",
                "user": str(user_token or "")[:32],
                "status": "pending",
                "data": data if isinstance(data, dict) else {},
            }
            items.append(ev)
            if len(items) > self.max_items:
                del items[:-self.max_items]
            self._save()
            return int(ev["id"])

    def pull(self, since: int = 0, limit: int = 20, client_ip: str = "") -> list[dict[str, Any]]:
        limit = max(0, min(int(limit or 20), 50))
        with self.lock:
            now = time.time()
            self.doc["lastPullAt"] = _iso(now)
            self.doc["lastPullTs"] = now
            self.doc["lastPullIp"] = str(client_ip or "")
            # 插件 3 秒轮询一次，最近拉取时间只在内存更新，最多 60 秒落一次盘。
            if now - self._last_pull_persist >= 60:
                self._save()
                self._last_pull_persist = now
            out = []
            for it in self.doc["items"]:
                if int(it.get("id") or 0) <= int(since or 0):
                    continue
                if it.get("status") in ("delivered", "cancelled", "expired"):
                    continue
                # 标记“已领取”：服务端据此区分“插件没来拉”和“插件已拉但还没 ack”。
                # 已领取的不再自动切备选，避免同一条消息在微信里发两遍。
                it["status"] = "claimed"
                it["claimed_at"] = now
                it["claim_count"] = int(it.get("claim_count") or 0) + 1
                out.append(dict(it))
                if len(out) >= limit:
                    break
            if out:
                self._save()
            return out

    def item(self, item_id: int) -> dict[str, Any] | None:
        with self.lock:
            for it in self.doc["items"]:
                if int(it.get("id") or 0) == int(item_id or 0):
                    return dict(it)
        return None

    def cancel(self, item_id: int) -> bool:
        """撤销还没被插件领取的队列消息；标记为 cancelled，供事件侧切备选。"""
        with self.lock:
            for it in self.doc["items"]:
                if int(it.get("id") or 0) != int(item_id or 0):
                    continue
                if it.get("status") == "claimed":
                    return False
                if it.get("status") in ("delivered", "cancelled", "expired"):
                    return False
                it["status"] = "cancelled"
                it["cancelled_at"] = _now()
                self._save()
                return True
        return False

    def ack(self, ids: list[int]) -> int:
        want = {int(x) for x in ids if str(x).strip().isdigit()}
        if not want:
            return 0
        n = 0
        with self.lock:
            for it in self.doc["items"]:
                if int(it.get("id") or 0) in want and it.get("status") != "delivered":
                    it["status"] = "delivered"
                    it["delivered_at"] = _now()
                    n += 1
            if n:
                self._save()
        return n

    def code_ok(self, code: str) -> bool:
        code = str(code or "").strip()
        if not code:
            return False
        dynamic = ""
        if self.code_provider is not None:
            try:
                dynamic = str(self.code_provider() or "").strip()
            except Exception:
                dynamic = ""
        for expected in ([dynamic] if dynamic else []) + self.codes:
            if hmac.compare_digest(code, expected):
                return True
        return False

    def authorized(self, token: str) -> bool:
        token = str(token or "").strip()
        if not token:
            return False
        if self.token and hmac.compare_digest(token, self.token):
            return True
        if self.token_verifier is not None:
            try:
                return bool(self.token_verifier(token))
            except Exception:
                return False
        return False

    def stats(self) -> dict[str, Any]:
        with self.lock:
            items = self.doc["items"]
            pending = sum(1 for x in items if x.get("status") in ("pending", "claimed"))
            last_at = str(self.doc.get("lastPullAt") or "")
            last_ts = float(self.doc.get("lastPullTs") or 0)
            if not last_ts and last_at:
                try:
                    last_ts = time.mktime(time.strptime(last_at, "%Y-%m-%d %H:%M:%S"))
                except Exception:
                    last_ts = 0
            age = int(max(0, time.time() - last_ts)) if last_ts > 0 else -1
            return {"ok": True, "service": "wx-robot", "total": len(items),
                    "pending": pending, "delivered": len(items) - pending,
                    "tokenConfigured": bool(self.token or self.token_issuer or self.token_verifier),
                    "codesConfigured": len(self.codes) + (1 if self.code_provider else 0),
                    "lastPullAt": last_at,
                    "lastPullIp": str(self.doc.get("lastPullIp") or ""),
                    "lastPullTs": last_ts,
                    "pullAgeSec": age,
                    "neverPulled": age < 0,
                    "time": _iso()}


def _bearer(handler: Any) -> str:
    raw = ""
    try:
        raw = str(handler.headers.get("Authorization") or "")
    except Exception:
        pass
    if raw.lower().startswith("bearer "):
        return raw[7:].strip()
    try:
        return str(handler.headers.get("X-Robot-Token") or "").strip()
    except Exception:
        return ""


class RobotBindings:
    """微信好友 wxid 与公寓管家通知用户的绑定关系。

    绑定流程：
    1. 用户私聊机器人发送「绑定」；
    2. 插件把 wxid 交给 /api/robot/bind/request，服务端生成一条不展示的
       链接令牌，返回 /bind?t=xxx；
    3. 插件只回复链接，不再自动下发绑定码；
    4. 用户打开链接，填写管理员提供的 8 位机器人绑定码和公寓管家用户名，服务端同时校验链接令牌与全局绑定码；绑定链接 10 分钟有效。
    5. 确认后保存 wxid ↔ userToken，并入队一条私聊「绑定成功」。
    """

    TOKEN_TTL = 10 * 60

    def __init__(self, path: str | Path, user_lookup: Any = None,
                 code_provider: Any = None):
        self.path = Path(path)
        self.user_lookup = user_lookup if callable(user_lookup) else None
        self.code_provider = code_provider if callable(code_provider) else None
        self.lock = threading.RLock()
        self.doc = self._load()

    def _load(self) -> dict[str, Any]:
        try:
            if self.path.exists():
                with self.path.open("r", encoding="utf-8") as fh:
                    obj = json.load(fh)
                if isinstance(obj, dict):
                    codes = obj.get("codes") if isinstance(obj.get("codes"), dict) else {}
                    # 旧版本令牌有效期 30 天；现在统一按 10 分钟收口，避免已发出的长链接一直有效。
                    for rec in codes.values():
                        if not isinstance(rec, dict):
                            continue
                        try:
                            created = float(rec.get("createdAt") or 0)
                            expires = float(rec.get("expiresAt") or 0)
                            if created > 0 and expires > created + self.TOKEN_TTL:
                                rec["expiresAt"] = created + self.TOKEN_TTL
                        except Exception:
                            pass
                    return {
                        "version": 1,
                        "bindings": obj.get("bindings") if isinstance(obj.get("bindings"), dict) else {},
                        "codes": codes,
                    }
        except Exception:
            pass
        return {"version": 1, "bindings": {}, "codes": {}}

    def _save(self) -> None:
        _atomic_write(self.path, self.doc)

    def _purge_codes(self) -> None:
        now = _now()
        codes = self.doc.get("codes") or {}
        for key in list(codes.keys()):
            if float((codes.get(key) or {}).get("expiresAt") or 0) <= now:
                codes.pop(key, None)

    def binding_for_user(self, user_token: str) -> dict[str, Any] | None:
        token = str(user_token or "").strip()
        if not token:
            return None
        with self.lock:
            b = (self.doc.get("bindings") or {}).get(token)
            if not isinstance(b, dict):
                return None
            if not str(b.get("wxid") or "").strip():
                return None
            if b.get("enabled", True) is False:
                return None
            return dict(b)

    def binding_by_wxid(self, wxid: str) -> dict[str, Any] | None:
        wxid = str(wxid or "").strip()
        if not wxid:
            return None
        with self.lock:
            for token, b in (self.doc.get("bindings") or {}).items():
                if isinstance(b, dict) and str(b.get("wxid") or "") == wxid:
                    out = dict(b)
                    out["userToken"] = token
                    return out
        return None

    def list_bindings(self) -> list[dict[str, Any]]:
        with self.lock:
            out = []
            for token, b in (self.doc.get("bindings") or {}).items():
                if not isinstance(b, dict):
                    continue
                wxid = str(b.get("wxid") or "")
                out.append({
                    "userToken": str(token),
                    "username": str(b.get("username") or ""),
                    "wxid": wxid,
                    "wxidMasked": (wxid[:6] + "…" + wxid[-4:]) if len(wxid) > 12 else wxid,
                    "wxName": str(b.get("wxName") or ""),
                    "enabled": b.get("enabled", True) is not False,
                    "boundAt": str(b.get("boundAt") or ""),
                })
            return sorted(out, key=lambda x: x.get("boundAt") or "")

    def request_code(self, wxid: str, wx_name: str = "") -> dict[str, Any]:
        """为这个微信生成绑定链接令牌；不生成/返回任何绑定码。"""
        wxid = str(wxid or "").strip()
        if not wxid or wxid.endswith("@chatroom"):
            return {"ok": False, "error": "invalid_wxid", "message": "请用微信私聊机器人，不要发在群里"}
        existing = self.binding_by_wxid(wxid)
        if existing:
            return {"ok": True, "already": True, "username": existing.get("username") or "",
                    "userToken": existing.get("userToken") or ""}
        with self.lock:
            self._purge_codes()
            codes = self.doc.setdefault("codes", {})
            # 同一微信重复发「绑定」复用同一条仍有效的链接，避免旧链接提前失效。
            token = ""
            for key, rec in codes.items():
                if isinstance(rec, dict) and str(rec.get("wxid") or "") == wxid \
                        and float(rec.get("expiresAt") or 0) > _now():
                    token = key
                    break
            if not token:
                token = secrets.token_urlsafe(24)
                while token in codes:
                    token = secrets.token_urlsafe(24)
                now = _now()
                codes[token] = {"wxid": wxid, "wxName": str(wx_name or "")[:80],
                                "createdAt": now, "expiresAt": now + self.TOKEN_TTL}
                self._save()
        return {"ok": True, "already": False, "bindToken": token,
                "expiresIn": self.TOKEN_TTL}

    def confirm(self, code: str, username: str, token: str = "") -> dict[str, Any]:
        code = str(code or "").strip()
        username = str(username or "").strip()
        token = str(token or "").strip()
        if not code or not username:
            return {"ok": False, "error": "missing_fields",
                    "message": "机器人绑定码和用户名都要填"}
        with self.lock:
            self._purge_codes()
            rec = (self.doc.get("codes") or {}).get(token)
            if not isinstance(rec, dict):
                return {"ok": False, "error": "link_invalid",
                        "message": "绑定链接已失效，回微信重新发「绑定」"}
            wxid = str(rec.get("wxid") or "")
            wx_name = str(rec.get("wxName") or "")
        expected = ""
        if self.code_provider is not None:
            try:
                expected = str(self.code_provider() or "").strip()
            except Exception:
                expected = ""
        if not expected or not hmac.compare_digest(code, expected):
            return {"ok": False, "error": "robot_code_invalid",
                    "message": "机器人绑定码不对或已过期，请到服务器后台查看最新的 8 位码"}
        matches: list[dict[str, Any]] = []
        if self.user_lookup is not None:
            try:
                raw = self.user_lookup(username) or []
            except Exception:
                raw = []
            for item in raw:
                if isinstance(item, dict) and str(item.get("token") or "").strip():
                    matches.append(item)
                elif isinstance(item, str) and item.strip():
                    matches.append({"token": item.strip(), "username": username})
        if not matches:
            return {"ok": False, "error": "user_not_found",
                    "message": "没有找到这个用户名，请填公寓管家里显示的名字"}
        if len(matches) > 1:
            return {"ok": False, "error": "user_ambiguous",
                    "message": "存在同名用户，请让管理员在后台确认账号"}
        token = str(matches[0].get("token") or "").strip()
        real_name = str(matches[0].get("username") or username).strip()
        with self.lock:
            self._purge_codes()
            # 同一个微信只允许绑定一个用户；同一个用户也只保留最新微信。
            for old_token, b in list((self.doc.get("bindings") or {}).items()):
                if not isinstance(b, dict):
                    continue
                if old_token == token or str(b.get("wxid") or "") == wxid:
                    self.doc["bindings"].pop(old_token, None)
            self.doc.setdefault("bindings", {})[token] = {
                "wxid": wxid,
                "wxName": wx_name[:80],
                "username": real_name[:80],
                "enabled": True,
                "boundAt": _iso(),
            }
            for key in [k for k, v in (self.doc.get("codes") or {}).items()
                        if (v or {}).get("wxid") == wxid]:
                self.doc["codes"].pop(key, None)
            self._save()
        return {"ok": True, "username": real_name, "wxid": wxid,
                "userToken": token}

    def unbind_user(self, user_token: str) -> dict[str, Any]:
        token = str(user_token or "").strip()
        with self.lock:
            b = (self.doc.get("bindings") or {}).pop(token, None)
            if b:
                self._save()
        return {"ok": bool(b), "removed": bool(b)}

    def unbind_wxid(self, wxid: str) -> dict[str, Any]:
        wxid = str(wxid or "").strip()
        removed = 0
        with self.lock:
            for token, b in list((self.doc.get("bindings") or {}).items()):
                if isinstance(b, dict) and str(b.get("wxid") or "") == wxid:
                    self.doc["bindings"].pop(token, None)
                    removed += 1
            if removed:
                self._save()
        return {"ok": bool(removed), "removed": removed}


def _send_html(handler: Any, text: str, code: int = 200) -> bool:
    body = str(text or "").encode("utf-8")
    try:
        handler.send_response(code)
        handler.send_header("Content-Type", "text/html; charset=utf-8")
        handler.send_header("Content-Length", str(len(body)))
        handler.send_header("Cache-Control", "no-store")
        handler.end_headers()
        handler.wfile.write(body)
    except Exception:
        pass
    return True


def bind_page_html(token: str = "") -> str:
    token = html.escape(str(token or ""))
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>绑定微信通知</title>
<style>
body{{margin:0;background:#f2f2f7;font:16px/1.5 -apple-system,BlinkMacSystemFont,"PingFang SC",sans-serif;color:#1c1c1e}}
.wrap{{max-width:520px;margin:0 auto;padding:28px 18px}}
.card{{background:#fff;border-radius:18px;padding:22px;box-shadow:0 2px 12px rgba(0,0,0,.05)}}
h1{{font-size:21px;margin:0 0 8px}}
p{{color:#6e6e73;margin:8px 0}}
label{{display:block;margin:18px 0 6px;font-weight:600}}
input{{width:100%;box-sizing:border-box;border:1px solid #d1d1d6;border-radius:10px;padding:13px;font-size:17px}}
button{{width:100%;margin-top:18px;border:0;border-radius:12px;padding:14px;background:#007aff;color:#fff;font-size:17px;font-weight:600}}
#msg{{margin-top:14px;min-height:24px;color:#2c8a4b}}
#msg.err{{color:#c62828}}
</style></head><body><div class="wrap"><div class="card">
<h1>绑定微信通知</h1>
<p>填写机器人绑定码（8 位，联系管理员获取）和你在公寓管家里的用户名即可绑定。链接 10 分钟内有效，过期回微信重新发送「绑定」获取最新链接。绑定后，电表、经营、待办等通知会直接发到这个微信。</p>
<input id="token" type="hidden" value="{token}">
<label>机器人绑定码（8 位）</label><input id="code" maxlength="8" inputmode="numeric" placeholder="输入 8 位绑定码" autocomplete="off">
<label>公寓管家用户名</label><input id="username" placeholder="输入你的用户名" autocomplete="off">
<button id="ok">确认绑定</button><div id="msg"></div>
</div></div>
<script>
document.getElementById('ok').onclick=async function(){{
  const msg=document.getElementById('msg'); msg.className=''; msg.textContent='提交中…';
  try{{
    const r=await fetch('/api/robot/bind/confirm',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{token:document.getElementById('token').value.trim(),code:document.getElementById('code').value.trim(),username:document.getElementById('username').value.trim()}})}});
    const d=await r.json();
    if(d.ok){{msg.textContent='绑定成功：'+d.username+'。机器人会再发一条确认消息给你。';}}
    else{{msg.className='err'; msg.textContent=d.message||d.error||'绑定失败';}}
  }}catch(e){{msg.className='err'; msg.textContent='网络失败：'+e.message;}}
}};
</script></body></html>"""


def route_bind_page(handler: Any, queue: RobotQueue) -> bool:
    raw = str(getattr(handler, "path", "") or "")
    parsed = urllib.parse.urlparse(raw)
    clean = parsed.path.rstrip("/") or "/"
    if clean != "/bind":
        return False
    qs = urllib.parse.parse_qs(parsed.query)
    # 新链接用不展示的 t=令牌；旧 code= 链接在过渡期仍可打开。
    token = (qs.get("t") or qs.get("code") or [""])[0]
    return _send_html(handler, bind_page_html(token))



def route_request(handler: Any, method: str, path: str, queue: RobotQueue) -> bool:
    """返回 True 表示已处理；False 表示不是机器人路由。"""
    raw = str(getattr(handler, "path", "") or "")
    parsed = urllib.parse.urlparse(raw)
    clean = parsed.path.rstrip("/") or "/"
    if clean != PREFIX and not clean.startswith(PREFIX + "/"):
        return False

    def send(code: int, obj: dict[str, Any]) -> bool:
        try:
            handler._send(obj, code)
        except Exception:
            pass
        return True

    method = method.upper()
    sub = clean[len(PREFIX):].strip("/")

    if sub == "health" and method == "GET":
        return send(200, queue.stats())

    # 绑定确认页是公开的：链接令牌只用来识别哪个微信，绑定码必须填后台 8 位码。
    if sub == "bind/confirm" and method == "POST":
        if queue.bindings is None:
            return send(503, {"ok": False, "error": "bindings_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        res = queue.bindings.confirm(body.get("code"), body.get("username"),
                                     body.get("token") or "")
        if res.get("ok"):
            # 绑定成功通知也走队列，由插件以私聊形式发回给用户。
            try:
                queue.enqueue("system", "robot_bind_ok", "微信通知绑定成功",
                              f"已绑定公寓管家用户：{res.get('username')}。\n"
                              "之后电表、经营、待办、系统通知会直接发到这个微信；房源动态仍发到房源播报群。",
                              data={"source": "robot-bind", "username": res.get("username")},
                              idem_key=f"robot-bind-ok-{res.get('userToken')}",
                              target_user=str(res.get("wxid") or ""),
                              user_token=str(res.get("userToken") or ""))
            except Exception:
                pass
        return send(200 if res.get("ok") else 400, res)

    # 接入码换令牌：插件只填后台的只读接入码（默认 4 位 9823），不把固定令牌暴露在设置页。
    if sub == "token" and method == "POST":
        if not queue.token and not queue.token_issuer:
            return send(503, {"ok": False, "error": "robot_token_not_configured"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        code = str(body.get("code") or "").strip()
        ip = str(getattr(handler, "client_address", ("",))[0] or "")
        now = _now()
        with RobotQueue._fail_lock:
            fails = [t for t in RobotQueue._fails.get(ip, []) if now - t < 600]
            RobotQueue._fails[ip] = fails
            if len(fails) >= 10:
                return send(429, {"ok": False, "error": "too_many_attempts"})
            if not queue.code_ok(code):
                fails.append(now)
                RobotQueue._fails[ip] = fails
                return send(401, {"ok": False, "error": "invalid_enroll_code"})
        if queue.token_issuer is not None:
            try:
                token = str(queue.token_issuer("微信推送机器人") or "").strip()
            except Exception:
                token = ""
            if not token:
                return send(503, {"ok": False, "error": "robot_token_issue_failed"})
        else:
            token = queue.token
        return send(200, {"ok": True, "token": token, "scope": "robot"})

    if not queue.token and not queue.token_verifier and not queue.token_issuer:
        return send(503, {"ok": False, "error": "robot_token_not_configured"})
    got = _bearer(handler)
    if not queue.authorized(got):
        return send(401, {"ok": False, "error": "invalid_robot_token"})

    # 管理员私聊指令：插件把好友发来的文本原样转给服务端，服务端判定角色后回文案。
    if sub == "command" and method == "POST":
        if queue.command_handler is None:
            return send(503, {"ok": False, "error": "command_handler_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        try:
            res = queue.command_handler(str(body.get("wxid") or ""),
                                        str(body.get("wxName") or ""),
                                        str(body.get("text") or ""))
        except Exception as exc:
            log.exception("机器人指令处理失败")
            return send(500, {"ok": False, "error": "command_failed",
                              "message": str(exc)[:120]})
        return send(200, res if isinstance(res, dict) else {"ok": False})

    # 房源播报群：插件在房源群打开设置页，点「抓当前群」时读/写服务器。
    if sub == "house/group" and method == "GET":
        getter = getattr(queue, "house_group_getter", None)
        group = ""
        if getter is not None:
            try:
                group = str(getter() or "")
            except Exception:
                group = ""
        return send(200, {"ok": True, "groupId": group})
    if sub == "house/group" and method == "POST":
        setter = getattr(queue, "house_group_setter", None)
        if setter is None:
            return send(503, {"ok": False, "error": "house_group_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        group = str(body.get("groupId") or "").strip()
        if not group.endswith("@chatroom"):
            return send(400, {"ok": False, "error": "bad_group_id"})
        res = setter(group, "plugin")
        return send(200 if res.get("ok") else 400, res)

    # 麻将群：插件在麻将群打开设置页，点「设为麻将播报群」时调用。
    if sub == "mahjong/group" and method == "GET":
        getter = getattr(queue, "mahjong_getter", None)
        group = ""
        if getter is not None:
            try:
                group = str(getter() or "")
            except Exception:
                group = ""
        return send(200, {"ok": True, "groupId": group})
    if sub == "mahjong/group" and method == "POST":
        if queue.mahjong_setter is None:
            return send(503, {"ok": False, "error": "mahjong_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        group = str(body.get("groupId") or "").strip()
        if not group.endswith("@chatroom"):
            return send(400, {"ok": False, "error": "bad_group_id"})
        res = queue.mahjong_setter(group, "plugin")
        return send(200 if res.get("ok") else 400, res)
    # 群聊 @机器人 查询：插件只转发命中的文本，服务端只读账本生成回复。
    if sub == "mahjong/query" and method == "POST":
        query_handler = getattr(queue, "mahjong_query", None)
        if query_handler is None:
            return send(503, {"ok": False, "error": "mahjong_query_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        group = str(body.get("groupId") or "").strip()
        text = str(body.get("text") or "").strip()
        if not group.endswith("@chatroom") or not text:
            return send(400, {"ok": False, "error": "bad_query"})
        try:
            res = query_handler(text)
        except Exception as exc:
            log.exception("麻将群查询失败 text=%r", text[:40])
            return send(500, {"ok": False, "error": "query_failed",
                              "message": str(exc)[:120]})
        if isinstance(res, dict):
            log.info("麻将群查询 group=…%s text=%r cmd=%s reply_len=%d ok=%s",
                     group[-8:], text[:40], res.get("command") or "-",
                     len(str(res.get("reply") or "")), res.get("ok"))
        return send(200, res if isinstance(res, dict) else {"ok": False})
    if sub == "mahjong/test" and method == "POST":
        if queue.mahjong_tester is None:
            return send(503, {"ok": False, "error": "mahjong_unavailable"})
        res = queue.mahjong_tester()
        return send(200 if res.get("ok") else 400, res)

    # 米兰公馆公众号「充值成功通知」：机器人插件捕获后上报，写总库并按登记关系推送。
    if sub == "recharge/report" and method == "POST":
        if queue.recharge_reporter is None:
            return send(503, {"ok": False, "error": "recharge_library_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        try:
            res = queue.recharge_reporter(body)
        except Exception as exc:
            log.exception("充值上报失败")
            return send(500, {"ok": False, "error": "recharge_report_failed",
                              "message": str(exc)[:120]})
        return send(200 if res.get("ok") else 400, res)

    if sub == "recharge/heartbeat" and method == "POST":
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        res = {"ok": True, "at": _iso()}
        if queue.recharge_heartbeat is not None:
            try:
                extra = queue.recharge_heartbeat(body)
                if isinstance(extra, dict):
                    res.update(extra)
            except Exception:
                log.exception("充值心跳处理失败")
        return send(200, res)

    # 插件在私聊收到「绑定」后调用这里；只返回链接令牌和手机可打开的链接，不下发绑定码。
    if sub == "bind/request" and method == "POST":
        if queue.bindings is None:
            return send(503, {"ok": False, "error": "bindings_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        res = queue.bindings.request_code(body.get("wxid"), body.get("wxName") or "")
        if not res.get("ok"):
            return send(400, res)
        if not res.get("already"):
            host = str(handler.headers.get("X-Forwarded-Host")
                       or handler.headers.get("Host") or "").strip()
            if host and all(c.isalnum() or c in ".-:_" for c in host):
                res["url"] = f"http://{host}/bind?t={urllib.parse.quote(str(res.get('bindToken') or ''))}"
        return send(200, res)

    # 私聊收到「解绑」：按 wxid 解绑，不需要用户知道内部 token。
    if sub == "bind/unbind" and method == "POST":
        if queue.bindings is None:
            return send(503, {"ok": False, "error": "bindings_unavailable"})
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        wxid = str(body.get("wxid") or "").strip()
        token = str(body.get("userToken") or "").strip()
        if token:
            res = queue.bindings.unbind_user(token)
        elif wxid:
            res = queue.bindings.unbind_wxid(wxid)
        else:
            res = {"ok": False, "error": "missing_wxid"}
        return send(200 if res.get("ok") else 400, res)

    # 插件设置页/管理台查当前微信绑定的是谁。
    if sub == "bind/status" and method == "GET":
        if queue.bindings is None:
            return send(503, {"ok": False, "error": "bindings_unavailable"})
        q = urllib.parse.parse_qs(parsed.query)
        wxid = str((q.get("wxid") or [""])[0]).strip()
        b = queue.bindings.binding_by_wxid(wxid) if wxid else None
        if not b:
            return send(200, {"ok": True, "bound": False})
        return send(200, {"ok": True, "bound": True,
                          "username": b.get("username") or "",
                          "wxName": b.get("wxName") or "",
                          "boundAt": b.get("boundAt") or ""})

    if sub == "pull" and method == "GET":
        q = urllib.parse.parse_qs(parsed.query)
        try:
            since = int((q.get("since") or ["0"])[0])
        except Exception:
            since = 0
        try:
            limit = int((q.get("limit") or ["20"])[0])
        except Exception:
            limit = 20
        ip = str(getattr(handler, "client_address", ("",))[0] or "")
        return send(200, {"ok": True, "items": queue.pull(since, limit, ip), "now": _iso()})

    if sub == "ack" and method == "POST":
        body = handler._read_json()
        if not isinstance(body, dict):
            return send(400, {"ok": False, "error": "bad_json"})
        ids = body.get("ids")
        if not isinstance(ids, list):
            ids = []
        n = queue.ack(ids)
        return send(200, {"ok": True, "acked": n})

    # 手动投一条测试事件到队列；插件拉到后会转发到群，用于端到端验收。
    if sub == "test" and method == "POST":
        stamp = _iso()
        eid = queue.enqueue("robot", "test", "机器人通道测试",
                            f"这是一条来自公寓管家服务器的测试消息。\n时间：{stamp}",
                            data={"source": "robot-test", "at": stamp},
                            idem_key=f"robot-test-{time.time():.3f}")
        return send(200, {"ok": True, "id": eid, "queued": eid is not None})

    return send(404, {"ok": False, "error": "not_found"})
