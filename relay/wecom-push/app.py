#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""自建企业微信推送中继（最简版）。

只做三件事：
1. 保存企业微信自建应用的 corpid / agentid / secret / touser；
2. 用企业微信官方接口换取 access_token 并发送应用消息；
3. 保留受 token 保护的 API；独立配置页默认关闭，配置统一收进公寓管家后台。

不依赖第三方库，不经过 Server酱，不需要公网数据库。
"""

from __future__ import annotations

import json
import base64
import hashlib
import os
import queue
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

STATE_PATH = Path(os.environ.get("WECOM_STATE", "/opt/wecom-push/state.json"))
SETUP_TOKEN = os.environ.get("WECOM_SETUP_TOKEN", "").strip()
# 配置页已经收进公寓管家后台；默认关闭独立页面，避免公网知道地址的人打开。
# 本地排障需要时显式设置 WECOM_SETUP_PAGE=1。API 仍只接受 X-Setup-Token。
SETUP_PAGE_ENABLED = os.environ.get("WECOM_SETUP_PAGE", "0").strip().lower() not in (
    "", "0", "false", "no", "off")

CALLBACK_TOKEN = os.environ.get("WECOM_CALLBACK_TOKEN", "").strip()
CALLBACK_AES_KEY = os.environ.get("WECOM_CALLBACK_AES_KEY", "").strip()
HOST = os.environ.get("WECOM_HOST", "127.0.0.1")
PORT = int(os.environ.get("WECOM_PORT", "8090"))
PUBLIC_URL = os.environ.get("WECOM_PUBLIC_URL", "http://114.132.200.210/wecom/")
METER_INBOUND_URL = os.environ.get(
    "METER_INBOUND_URL",
    "http://127.0.0.1:8082/api/meter-h5/internal/wecom/inbound",
).strip()
QYAPI = "https://qyapi.weixin.qq.com/cgi-bin"
METER_INBOUND_TIMEOUT_SEC = float(os.environ.get("METER_INBOUND_TIMEOUT_SEC", "60"))
METER_WAIT_HINT_SEC = float(os.environ.get("METER_WAIT_HINT_SEC", "1.5"))

_state_lock = threading.Lock()
_token_lock = threading.Lock()
_token_cache: dict[str, Any] = {"value": "", "expires_at": 0.0, "key": ""}
_rate_lock = threading.Lock()
_rate_bucket: dict[str, list[float]] = {}
_name_lock = threading.Lock()
_name_cache: dict[str, tuple[float, str]] = {}
NAME_CACHE_SEC = 6 * 3600


def load_state() -> dict[str, Any]:
    with _state_lock:
        try:
            obj = json.loads(STATE_PATH.read_text("utf-8"))
            return obj if isinstance(obj, dict) else {}
        except FileNotFoundError:
            return {}
        except Exception:
            return {}


def save_state(state: dict[str, Any]) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), "utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_PATH)
    os.chmod(STATE_PATH, 0o600)


def masked(value: str, keep: int = 4) -> str:
    value = str(value or "")
    if len(value) <= keep * 2:
        return "*" * len(value)
    return value[:keep] + "*" * max(4, len(value) - keep * 2) + value[-keep:]


def public_status() -> dict[str, Any]:
    state = load_state()
    return {
        "ok": True,
        "configured": bool(state.get("corpid") and state.get("secret") and state.get("agentid")),
        "corpid": masked(str(state.get("corpid") or "")),
        "corpid_set": bool(state.get("corpid")),
        "agentid": state.get("agentid") or "",
        "touser": state.get("touser") or "",
        "secret_set": bool(state.get("secret")),
        "updated_at": state.get("updated_at") or "",
        "public_url": PUBLIC_URL,
    }


def _check_setup_token(token: str) -> bool:
    if not SETUP_TOKEN:
        return False
    return secrets.compare_digest(str(token or ""), SETUP_TOKEN)


def _signature(*parts: str) -> str:
    return hashlib.sha1("".join(sorted(parts)).encode("utf-8")).hexdigest()


def _verify_callback_signature(signature: str, timestamp: str, nonce: str, encrypted: str) -> bool:
    if not CALLBACK_TOKEN:
        return True
    return secrets.compare_digest(_signature(CALLBACK_TOKEN, timestamp, nonce, encrypted), signature)


def _aes_decrypt(encrypted: str) -> str:
    """企业微信回调 AES-256-CBC，PKCS#7 32 字节块。"""
    if not CALLBACK_AES_KEY:
        raise ValueError("callback AES key 未配置")
    key = base64.urlsafe_b64decode(CALLBACK_AES_KEY + "=")
    if len(key) != 32:
        raise ValueError("EncodingAESKey 长度不对")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    raw = base64.b64decode(encrypted)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
    plain = decryptor.update(raw) + decryptor.finalize()
    pad = plain[-1]
    if pad < 1 or pad > 32 or plain[-pad:] != bytes([pad]) * pad:
        raise ValueError("回调密文 padding 不正确")
    payload = plain[:-pad]
    if len(payload) < 20:
        raise ValueError("回调密文长度不对")
    msg_len = int.from_bytes(payload[16:20], "big")
    msg = payload[20:20 + msg_len]
    return msg.decode("utf-8")


def _callback_echostr(query: dict[str, list[str]]) -> str:
    echostr = (query.get("echostr") or [""])[0]
    signature = (query.get("msg_signature") or [""])[0]
    timestamp = (query.get("timestamp") or [""])[0]
    nonce = (query.get("nonce") or [""])[0]
    if not echostr:
        raise ValueError("缺少 echostr")
    if not _verify_callback_signature(signature, timestamp, nonce, echostr):
        raise PermissionError("签名不正确")
    # 明文模式直接回显；安全模式 echostr 是密文，解密后回显。
    if CALLBACK_AES_KEY and len(echostr) > 64:
        return _aes_decrypt(echostr)
    return echostr


def _xml_text(node: ET.Element | None, tag: str) -> str:
    if node is None:
        return ""
    child = node.find(tag)
    return (child.text or "").strip() if child is not None else ""


def decrypt_callback_message(query: dict[str, list[str]], raw_body: bytes) -> dict[str, str]:
    """验证 POST 回调签名、解密 XML，并抽取文本消息字段。"""
    try:
        root = ET.fromstring(raw_body or b"<xml/>")
    except ET.ParseError as exc:
        raise ValueError("回调 XML 格式不正确") from exc
    encrypted = _xml_text(root, "Encrypt")
    signature = (query.get("msg_signature") or [""])[0]
    timestamp = (query.get("timestamp") or [""])[0]
    nonce = (query.get("nonce") or [""])[0]
    if not encrypted:
        raise ValueError("回调缺少 Encrypt")
    if not _verify_callback_signature(signature, timestamp, nonce, encrypted):
        raise PermissionError("签名不正确")

    plain_xml = _aes_decrypt(encrypted) if CALLBACK_AES_KEY else ""
    if not plain_xml:
        raise ValueError("回调 AES key 未配置")
    try:
        msg_root = ET.fromstring(plain_xml)
    except ET.ParseError as exc:
        raise ValueError("解密后的回调 XML 格式不正确") from exc
    return {
        "userId": _xml_text(msg_root, "FromUserName"),
        "toUser": _xml_text(msg_root, "ToUserName"),
        "msgType": _xml_text(msg_root, "MsgType"),
        "content": _xml_text(msg_root, "Content"),
        "msgId": _xml_text(msg_root, "MsgId"),
        "agentId": _xml_text(msg_root, "AgentID"),
        "event": _xml_text(msg_root, "Event"),
    }


def forward_meter_inbound(message: dict[str, str]) -> dict[str, Any]:
    """把企微文本消息转发给本机 meter-watch；绑定状态由电表服务裁决。"""
    if not METER_INBOUND_URL:
        return {"ok": False, "error": "meter inbound url missing"}
    payload = {
        "userId": message.get("userId", ""),
        "userName": message.get("userName", ""),
        "content": message.get("content", ""),
        "msgId": message.get("msgId", ""),
        "agentId": message.get("agentId", ""),
        "msgType": message.get("msgType", ""),
    }
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        METER_INBOUND_URL,
        data=data,
        method="POST",
        headers={
            "Content-Type": "application/json; charset=utf-8",
            "X-Setup-Token": SETUP_TOKEN,
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=METER_INBOUND_TIMEOUT_SEC) as resp:
            obj = json.loads(resp.read(64 * 1024).decode("utf-8", "replace"))
            return obj if isinstance(obj, dict) else {"ok": False}
    except urllib.error.HTTPError as exc:
        body = exc.read(8192).decode("utf-8", "replace")
        try:
            obj = json.loads(body)
            if isinstance(obj, dict):
                return obj
        except (json.JSONDecodeError, ValueError):
            pass
        return {"ok": False, "error": f"meter HTTP {exc.code}", "reply": "绑定服务暂时不可用，请稍后重试。"}
    except Exception as exc:
        print("forward meter inbound failed: %s" % exc, flush=True)
        return {"ok": False, "error": "meter_unavailable", "reply": "绑定服务暂时不可用，请稍后重试。"}


def _meter_wait_hint(content: str) -> str:
    text = str(content or "")
    if re.search(r"\d{6}|直接查|查电表|查询|电量", text):
        return "正在查询，请稍等…"
    return "正在处理，请稍等…"


def _send_meter_result(result: dict[str, Any], user_id: str) -> None:
    if not isinstance(result, dict) or result.get("duplicate"):
        return
    reply = str(result.get("reply") or "").strip()
    if not reply:
        return
    if str(result.get("msgtype") or "") == "markdown":
        sent = send_markdown(reply, user_id)
        if not sent.get("ok"):
            send_text("", reply, user_id)
    else:
        sent = send_text("", reply, user_id)
    if not sent.get("ok"):
        print("wecom meter reply failed: %s" % sent.get("error"), flush=True)


def process_meter_message_async(message: dict[str, str],
                                wait_hint_sec: float = METER_WAIT_HINT_SEC) -> None:
    """企微回调先 ACK；慢查询超过提示阈值时先反馈，最终结果由后台线程主动发送。"""
    user_id = str(message.get("userId") or "")
    if not user_id:
        return
    result_q: "queue.Queue[dict[str, Any]]" = queue.Queue(maxsize=1)

    def worker() -> None:
        try:
            result = forward_meter_inbound(message)
        except Exception as exc:  # 兜底：线程异常不能静默丢失用户反馈。
            print("meter async worker failed: %s" % exc, flush=True)
            result = {"ok": False, "reply": "查询服务暂时异常，请稍后再试。"}
        result_q.put(result if isinstance(result, dict) else {"ok": False})

    threading.Thread(target=worker, name="wecom-meter-inbound", daemon=True).start()
    try:
        result = result_q.get(timeout=max(0.1, wait_hint_sec))
    except queue.Empty:
        try:
            send_text("", _meter_wait_hint(message.get("content", "")), user_id)
        except Exception as exc:
            print("meter wait hint failed: %s" % exc, flush=True)
        result = result_q.get()
    _send_meter_result(result, user_id)


def _rate_ok(ip: str, limit: int = 30, window: float = 60.0) -> bool:
    now = time.time()
    with _rate_lock:
        arr = [t for t in _rate_bucket.get(ip, []) if now - t < window]
        if len(arr) >= limit:
            _rate_bucket[ip] = arr
            return False
        arr.append(now)
        _rate_bucket[ip] = arr
        return True


def _http_json(url: str, method: str = "GET", payload: dict[str, Any] | None = None,
               timeout: float = 15.0) -> dict[str, Any]:
    data = None
    headers = {"Accept": "application/json"}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read(1024 * 1024)
            obj = json.loads(raw.decode("utf-8", "replace"))
            return obj if isinstance(obj, dict) else {"errcode": -1, "errmsg": "bad response"}
    except urllib.error.HTTPError as exc:
        body = exc.read(8192).decode("utf-8", "replace")
        try:
            obj = json.loads(body)
            if isinstance(obj, dict):
                obj.setdefault("httpStatus", exc.code)
                return obj
        except (json.JSONDecodeError, ValueError):
            pass
        return {"errcode": exc.code, "errmsg": f"HTTP {exc.code}: {body[:300]}"}
    except Exception as exc:
        return {"errcode": -1, "errmsg": f"请求企业微信失败：{exc}"}


def _friendly_error(errcode: Any, errmsg: Any) -> str:
    code = str(errcode)
    msg = str(errmsg or "")
    mapping = {
        "40013": "企业ID（corpid）不正确",
        "40001": "应用Secret不正确，或Secret已被重置",
        "40014": "access_token无效，请重试",
        "42001": "access_token已过期，请重试",
        "60011": "应用没有权限，请检查应用可见范围",
        "60020": "服务器IP不在应用的可信IP列表。请到企业微信后台 → 应用 → 企业可信IP，加入服务器当前出口 IP",
        "81013": "接收成员UserID不正确，或该成员不在应用可见范围内",
        "45009": "企业微信接口调用超过频率限制，请稍后再试",
        "301002": "应用不存在或AgentId不正确",
    }
    return mapping.get(code, f"企业微信返回错误 {code}：{msg}")


def get_access_token(force: bool = False) -> tuple[str, str | None]:
    state = load_state()
    corpid = str(state.get("corpid") or "").strip()
    secret = str(state.get("secret") or "").strip()
    if not corpid or not secret:
        return "", "还没有保存企业微信 corpid / secret"
    cache_key = corpid + ":" + secret[-8:]
    now = time.time()
    with _token_lock:
        if (not force and _token_cache.get("key") == cache_key
                and float(_token_cache.get("expires_at") or 0) > now + 60):
            return str(_token_cache.get("value") or ""), None
    qs = urllib.parse.urlencode({"corpid": corpid, "corpsecret": secret})
    obj = _http_json(f"{QYAPI}/gettoken?{qs}")
    if int(obj.get("errcode") or 0) != 0:
        return "", _friendly_error(obj.get("errcode"), obj.get("errmsg"))
    token = str(obj.get("access_token") or "")
    if not token:
        return "", "企业微信没有返回 access_token"
    expires_in = int(obj.get("expires_in") or 7200)
    with _token_lock:
        _token_cache.update({"value": token, "expires_at": now + max(300, expires_in - 120),
                             "key": cache_key})
    return token, None


def get_user_name(user_id: str) -> str:
    """读取企业成员通讯录昵称；外部微信用户或无通讯录权限时静默返回空串。"""
    user_id = str(user_id or "").strip()[:128]
    if not user_id:
        return ""
    now = time.time()
    with _name_lock:
        cached = _name_cache.get(user_id)
        if cached:
            ttl = NAME_CACHE_SEC if cached[1] else 60
            if now - cached[0] < ttl:
                return cached[1]

    def request(force_token: bool = False) -> str:
        token, err = get_access_token(force=force_token)
        if err or not token:
            return ""
        qs = urllib.parse.urlencode({"access_token": token, "userid": user_id})
        obj = _http_json(f"{QYAPI}/user/get?{qs}", timeout=6)
        code = int(obj.get("errcode") or 0)
        if code in (40014, 42001) and not force_token:
            return request(True)
        if code != 0:
            # 60011/40029 等常见于微信插件外部身份；不能阻断 BD 绑定主流程。
            print("wecom user/get skipped: %s %s" % (code, obj.get("errmsg") or ""), flush=True)
            return ""
        return str(obj.get("name") or obj.get("english_name") or "").strip()[:40]

    name = request()
    with _name_lock:
        _name_cache[user_id] = (now, name)
    return name


def truncate_utf8(text: str, max_bytes: int) -> str:
    """企业微信 text.content 上限 2048 字节；按字节截断且不切坏中文。"""
    raw = str(text or "").encode("utf-8")
    if len(raw) <= max_bytes:
        return str(text or "")
    return raw[:max_bytes].decode("utf-8", "ignore")


def send_text(title: str, body: str, touser: str | None = None) -> dict[str, Any]:
    text = f"{title}\n{body}".strip() if title else body.strip()
    return send_message("text", {"content": truncate_utf8(text, 2000)}, touser=touser)


def send_markdown(content: str, touser: str | None = None) -> dict[str, Any]:
    return send_message("markdown", {"content": truncate_utf8(content, 2000)}, touser=touser)


def send_message(msgtype: str, content_obj: dict[str, Any],
                 touser: str | None = None) -> dict[str, Any]:
    state = load_state()
    agentid = state.get("agentid")
    target = (touser or state.get("touser") or "").strip()
    if not agentid:
        return {"ok": False, "error": "还没有保存 AgentId"}
    if not target:
        return {"ok": False, "error": "还没有填写接收成员 UserID"}
    token, err = get_access_token()
    if err:
        return {"ok": False, "error": err}
    payload = {
        "touser": target,
        "msgtype": msgtype,
        "agentid": int(agentid),
        msgtype: content_obj,
        "safe": 0,
    }
    obj = _http_json(f"{QYAPI}/message/send?access_token={urllib.parse.quote(token)}",
                     method="POST", payload=payload)
    code = int(obj.get("errcode") or 0)
    if code != 0:
        return {"ok": False, "errcode": code, "errmsg": obj.get("errmsg"),
                "error": _friendly_error(code, obj.get("errmsg"))}
    return {"ok": True, "errcode": 0, "errmsg": obj.get("errmsg") or "ok",
            "msgid": obj.get("msgid") or "", "touser": target}


PAGE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>企微推送 · 自建测试</title>
<style>
:root{--bg:#f4f6f8;--card:#fff;--text:#17212b;--muted:#6b7785;--line:#e5e9ee;--accent:#2f6feb;--ok:#12805c;--warn:#b45309;--bad:#b42318}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--text);font:15px/1.55 -apple-system,BlinkMacSystemFont,"SF Pro Text","PingFang SC",sans-serif}
.wrap{max-width:640px;margin:0 auto;padding:18px 14px 40px}
.hero{padding:8px 4px 16px}
.hero h1{font-size:23px;line-height:1.25;margin:0 0 6px}
.hero p{margin:0;color:var(--muted);font-size:14px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:16px;margin:12px 0;box-shadow:0 2px 10px rgba(20,30,40,.03)}
.card h2{font-size:16px;margin:0 0 12px}
.status{display:flex;align-items:center;gap:8px;font-size:14px;color:var(--muted);margin-bottom:10px}
.dot{width:9px;height:9px;border-radius:50%;background:#b8c0c8;flex:none}
.dot.on{background:var(--ok)}.dot.off{background:var(--warn)}
label{display:block;font-size:13px;color:var(--muted);margin:12px 0 5px}
input,textarea{width:100%;border:1px solid var(--line);background:#fbfcfd;border-radius:11px;padding:12px 13px;font:inherit;color:var(--text);outline:none}
input:focus,textarea:focus{border-color:var(--accent);background:#fff}
textarea{min-height:96px;resize:vertical}
button{width:100%;border:0;border-radius:12px;padding:13px 16px;background:var(--accent);color:#fff;font:inherit;font-weight:600;margin-top:14px}
button.secondary{background:#eef3ff;color:#2456b3}
button:disabled{opacity:.55}
.msg{white-space:pre-wrap;word-break:break-word;border-radius:11px;padding:11px 12px;margin-top:12px;font-size:13px;display:none}
.msg.ok{display:block;background:#ecfdf5;color:#065f46;border:1px solid #b7ead7}
.msg.bad{display:block;background:#fef3f2;color:#8d1d14;border:1px solid #ffd5d0}
.msg.info{display:block;background:#eff6ff;color:#1e3a8a;border:1px solid #d4e4ff}
.hint{font-size:12px;color:var(--muted);margin:8px 0 0}
.mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;background:#f3f5f7;border-radius:8px;padding:2px 6px}
details{border-top:1px solid var(--line);margin-top:14px;padding-top:12px}
summary{cursor:pointer;font-weight:600;font-size:14px}
ol{padding-left:20px;margin:10px 0 0;color:#3d4a57;font-size:13px}
li{margin:7px 0}
.foot{text-align:center;color:#9aa5b1;font-size:12px;margin-top:20px}
</style>
</head>
<body>
<div class="wrap">
  <div class="hero">
    <h1>企微推送 · 自建测试</h1>
    <p>消息从你这台服务器发出，经企业微信应用进入微信「企业微信」联系人，不走 Server酱。</p>
  </div>

  <div class="card">
    <div class="status"><span id="dot" class="dot"></span><span id="statusText">正在读取配置…</span></div>
    <div id="statusMsg" class="msg"></div>
  </div>

  <div class="card">
    <h2>1. 填写企业微信自建应用</h2>
    <label for="corpid">企业ID（corpid，ww 开头）</label>
    <input id="corpid" autocomplete="off" placeholder="wwxxxxxxxxxxxxxxxx">
    <label for="agentid">应用 AgentId（纯数字）</label>
    <input id="agentid" inputmode="numeric" autocomplete="off" placeholder="1000002">
    <label for="secret">应用 Secret</label>
    <input id="secret" type="password" autocomplete="new-password" placeholder="已保存就留空，不修改">
    <label for="touser">接收成员 UserID</label>
    <input id="touser" autocomplete="off" placeholder="企业微信通讯录里的 UserID，不是你微信昵称">
    <button id="saveBtn">保存并验证</button>
    <div id="configMsg" class="msg"></div>
    <p class="hint">Secret 只保存在服务器 <span class="mono">/opt/wecom-push/state.json</span>，页面不会再显示原文。</p>
  </div>

  <div class="card">
    <h2>2. 发一条测试消息</h2>
    <label for="title">标题</label>
    <input id="title" value="公寓管家推送测试">
    <label for="body">内容</label>
    <textarea id="body">如果你在微信里看到这条消息，说明自建企微链路已经打通。</textarea>
    <button id="testBtn">发送测试消息</button>
    <div id="testMsg" class="msg"></div>
  </div>

  <div class="card">
    <details open>
      <summary>第一次配置，按这 6 步做</summary>
      <ol>
        <li>企业微信管理后台 →「我的企业」→ 复制<b>企业ID</b>。</li>
        <li>「应用管理」→ 自建 → 创建应用，名字随便，比如「公寓管家推送」。</li>
        <li>进应用详情，复制 <b>AgentId</b> 和 <b>Secret</b>。</li>
        <li>应用「可见范围」把自己加进去；「企业可信IP」加入服务器当前出口 IP。</li>
        <li>「我的企业」→「微信插件」→ 获取邀请关注二维码，用微信扫码关注。</li>
        <li>「通讯录」里点开自己，复制 <b>UserID</b>（不是姓名、不是手机号），填到上面。</li>
      </ol>
      <p class="hint">扫了微信插件二维码后，微信通讯录会出现「企业微信」联系人；应用消息会进这个联系人，不需要安装企业微信 App。</p>
    </details>
  </div>

  <div class="foot">自建中继 · 只为你这台服务器和这个企业服务</div>
</div>
<script>
const HASH_TOKEN = (location.hash || "").replace(/^#/, "").trim();
const QUERY_TOKEN = new URLSearchParams(location.search).get("k") || "";
const TOKEN = (QUERY_TOKEN || HASH_TOKEN || sessionStorage.getItem("wecom_setup_token") || "").trim();
if (TOKEN) sessionStorage.setItem("wecom_setup_token", TOKEN);
if (QUERY_TOKEN) history.replaceState(null, "", location.pathname + (location.hash || ""));
const $ = (id) => document.getElementById(id);
function show(el, text, kind) {
  el.className = "msg " + (kind || "info");
  el.textContent = text;
}
async function api(path, body) {
  const r = await fetch(path, {
    method: "POST",
    headers: {"Content-Type": "application/json", "X-Setup-Token": TOKEN},
    body: JSON.stringify(Object.assign({token: TOKEN}, body || {}))
  });
  let obj = {};
  try { obj = await r.json(); } catch (e) {}
  if (!r.ok && !obj.error) obj.error = "HTTP " + r.status;
  return obj;
}
async function refresh() {
  if (!TOKEN) {
    $("statusText").textContent = "缺少访问密钥，请用完整链接打开";
    $("dot").className = "dot off";
    return;
  }
  try {
    const r = await fetch("/wecom/api/status", {headers: {"X-Setup-Token": TOKEN}});
    const s = await r.json();
    if (!r.ok) throw new Error(s.error || ("HTTP " + r.status));
    $("corpid").value = "";
    $("corpid").placeholder = s.corpid_set ? ("已保存：" + s.corpid) : "wwxxxxxxxxxxxxxxxx";
    $("agentid").value = s.agentid || "";
    $("touser").value = s.touser || "";
    if (s.configured) {
      $("statusText").textContent = "已配置 · AgentId " + s.agentid + " · 接收 " + s.touser;
      $("dot").className = "dot on";
    } else {
      $("statusText").textContent = "还没有配置完整，填下面的企业微信参数";
      $("dot").className = "dot off";
    }
  } catch (e) {
    $("statusText").textContent = "读取失败：" + e.message;
    $("dot").className = "dot off";
  }
}
$("saveBtn").onclick = async () => {
  const btn = $("saveBtn"); btn.disabled = true;
  show($("configMsg"), "正在保存并验证…", "info");
  const obj = await api("/wecom/api/config", {
    corpid: $("corpid").value.trim(),
    agentid: $("agentid").value.trim(),
    secret: $("secret").value,
    touser: $("touser").value.trim()
  });
  btn.disabled = false;
  if (obj.ok) {
    $("secret").value = "";
    show($("configMsg"), obj.message || "保存成功，可以发测试消息了", "ok");
    refresh();
  } else {
    show($("configMsg"), obj.error || "保存失败", "bad");
  }
};
$("testBtn").onclick = async () => {
  const btn = $("testBtn"); btn.disabled = true;
  show($("testMsg"), "正在发送…", "info");
  const obj = await api("/wecom/api/test", {
    title: $("title").value.trim(),
    body: $("body").value.trim()
  });
  btn.disabled = false;
  if (obj.ok) show($("testMsg"), "已交给企业微信，msgid：" + (obj.msgid || "ok") + "\n请到微信「企业微信」联系人查看。", "ok");
  else show($("testMsg"), obj.error || "发送失败", "bad");
};
refresh();
</script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    server_version = "wecom-push/1.0"

    def log_message(self, fmt: str, *args: Any) -> None:
        # 绝不记录 token / secret；只记录方法、路径、状态。
        print("%s - %s" % (self.address_string(), fmt % args), flush=True)

    def _send(self, status: int, body: bytes, content_type: str = "application/json; charset=utf-8",
              extra: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, obj: dict[str, Any]) -> None:
        self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _raw_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return b""
            return self.rfile.read(min(length, 256 * 1024))
        except Exception:
            return b""

    def _body(self, raw: bytes | None = None) -> dict[str, Any]:
        try:
            if raw is None:
                raw = self._raw_body()
            if not raw:
                return {}
            obj = json.loads(raw.decode("utf-8", "replace"))
            return obj if isinstance(obj, dict) else {}
        except Exception:
            return {}

    def _authorized(self, body: dict[str, Any] | None = None) -> bool:
        header = self.headers.get("X-Setup-Token", "")
        if _check_setup_token(header):
            return True
        if body is not None and _check_setup_token(str(body.get("token") or "")):
            return True
        return False

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            if not SETUP_PAGE_ENABLED:
                self._send(404, b"Not Found", "text/plain; charset=utf-8")
                return
            self._send(200, PAGE.encode("utf-8"), "text/html; charset=utf-8")
            return
        if path in ("/callback", "/wecom/callback"):
            try:
                query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
                text = _callback_echostr(query)
                self._send(200, text.encode("utf-8"), "text/plain; charset=utf-8")
            except PermissionError as exc:
                self._send(403, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
            except Exception as exc:
                self._send(400, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
            return
        if path == "/api/status":
            if not self._authorized():
                self._json(401, {"ok": False, "error": "访问密钥不正确"})
                return
            self._json(200, public_status())
            return
        if path == "/health":
            self._json(200, {"ok": True, "service": "wecom-push", "configured": public_status()["configured"]})
            return
        self._json(404, {"ok": False, "error": "not found"})

    def do_POST(self) -> None:
        ip = self.client_address[0]
        if not _rate_ok(ip):
            self._json(429, {"ok": False, "error": "请求太频繁，请稍后再试"})
            return
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        raw_body = self._raw_body()
        if path in ("/callback", "/wecom/callback"):
            query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
            try:
                message = decrypt_callback_message(query, raw_body)
            except PermissionError as exc:
                self._send(403, str(exc).encode("utf-8"), "text/plain; charset=utf-8")
                return
            except Exception as exc:
                print("wecom callback decrypt failed: %s" % exc, flush=True)
                self._send(400, b"bad callback", "text/plain; charset=utf-8")
                return

            # 先快速回 success，避免企微因等待业务处理超时反复重试。
            self._send(200, b"success", "text/plain; charset=utf-8")
            try:
                self.wfile.flush()
            except Exception:
                pass
            if message.get("msgType") == "text" and message.get("userId"):
                try:
                    message["userName"] = get_user_name(message["userId"])
                except Exception:
                    message["userName"] = ""
                # 不能阻塞企微回调；慢查询先给等待提示，完成后再主动推送最终结果。
                threading.Thread(
                    target=process_meter_message_async,
                    args=(message,),
                    name="wecom-callback-meter",
                    daemon=True,
                ).start()
            return

        body = self._body(raw_body)
        if not self._authorized(body):
            self._json(401, {"ok": False, "error": "访问密钥不正确"})
            return

        if path == "/api/config":
            corpid = str(body.get("corpid") or "").strip()
            agentid_raw = str(body.get("agentid") or "").strip()
            secret = str(body.get("secret") or "").strip()
            touser = str(body.get("touser") or "").strip()
            if not re.fullmatch(r"\d{1,12}", agentid_raw):
                self._json(400, {"ok": False, "error": "AgentId 必须是数字"})
                return
            if touser and (re.search(r"\s", touser) or len(touser) > 128):
                self._json(400, {"ok": False, "error": "接收成员 UserID 不能包含空格，且最长 128 个字符"})
                return
            state = load_state()
            if not corpid:
                corpid = str(state.get("corpid") or "").strip()
            if not corpid:
                self._json(400, {"ok": False, "error": "企业ID不能为空"})
                return
            state.update({"corpid": corpid, "agentid": int(agentid_raw),
                          "updated_at": time.strftime("%Y-%m-%d %H:%M:%S")})
            if touser:
                state["touser"] = touser
            if secret:
                state["secret"] = secret
            if not state.get("secret"):
                self._json(400, {"ok": False, "error": "第一次配置必须填写应用 Secret"})
                return
            save_state(state)
            with _token_lock:
                _token_cache.update({"value": "", "expires_at": 0, "key": ""})
            token, err = get_access_token(force=True)
            if err:
                self._json(400, {"ok": False, "error": "参数已保存，但验证失败：" + err})
                return
            self._json(200, {"ok": True, "message": "参数已保存，企业微信 access_token 验证通过"})
            return

        if path == "/api/test":
            title = str(body.get("title") or "公寓管家推送测试").strip()[:120]
            text = str(body.get("body") or "自建企微推送测试").strip()[:1800]
            target = str(body.get("touser") or "").strip() or None
            result = send_text(title, text, target)
            self._json(200 if result.get("ok") else 400, result)
            return

        if path == "/api/oauth/start":
            redirect_uri = str(body.get("redirectUri") or "").strip()[:1000]
            oauth_state = str(body.get("state") or "").strip()[:1000]
            parsed_redirect = urllib.parse.urlparse(redirect_uri)
            if (parsed_redirect.scheme not in ("http", "https")
                    or not parsed_redirect.netloc or not oauth_state):
                self._json(400, {"ok": False, "error": "redirect_uri_or_state_invalid"})
                return
            wx_state = load_state()
            corpid = str(wx_state.get("corpid") or "").strip()
            if not corpid:
                self._json(400, {"ok": False, "error": "企业微信尚未配置企业ID"})
                return
            query = urllib.parse.urlencode({
                "appid": corpid,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "snsapi_base",
                "state": oauth_state,
            })
            url = ("https://open.weixin.qq.com/connect/oauth2/authorize?"
                   + query + "#wechat_redirect")
            self._json(200, {"ok": True, "url": url})
            return

        if path == "/api/oauth/userid":
            code = str(body.get("code") or "").strip()[:512]
            if not code:
                self._json(400, {"ok": False, "error": "missing_code"})
                return
            access_token, err = get_access_token()
            if err:
                self._json(400, {"ok": False, "error": err})
                return
            query = urllib.parse.urlencode({"access_token": access_token, "code": code})
            result = _http_json(f"{QYAPI}/auth/getuserinfo?{query}")
            errcode = int(result.get("errcode") or 0)
            if errcode != 0:
                self._json(400, {
                    "ok": False,
                    "error": "wecom_oauth_failed",
                    "message": _friendly_error(errcode, result.get("errmsg")),
                })
                return
            user_id = str(result.get("userid") or result.get("UserId") or "").strip()
            if user_id:
                self._json(200, {"ok": True, "userId": user_id[:128]})
                return
            if result.get("openid") or result.get("OpenId") or result.get("external_userid"):
                self._json(403, {
                    "ok": False,
                    "error": "external_not_member",
                    "message": "该微信用户不在企业微信应用可见范围内，无法获取成员 UserID",
                })
                return
            self._json(400, {"ok": False, "error": "userid_missing",
                             "message": "企业微信未返回成员 UserID"})
            return

        if path == "/push":
            title = str(body.get("title") or "推送").strip()[:120]
            text = str(body.get("body") or "").strip()[:1800]
            result = send_text(title, text, str(body.get("touser") or "").strip() or None)
            self._json(200 if result.get("ok") else 400, result)
            return

        self._json(404, {"ok": False, "error": "not found"})


def main() -> int:
    if not SETUP_TOKEN:
        print("FATAL: WECOM_SETUP_TOKEN 未设置；拒绝启动，避免配置页裸奔", flush=True)
        return 2
    if not STATE_PATH.parent.exists():
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"wecom-push listening on http://{HOST}:{PORT} state={STATE_PATH}", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
