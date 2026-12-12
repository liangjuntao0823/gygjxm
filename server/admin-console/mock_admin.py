#!/usr/bin/env python3
"""本地管理后台 UI 自测用的 mock 服务器，不接触生产数据。"""
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs, unquote
import json, time, os, datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
INDEX = os.path.join(ROOT, "admin_static", "index.html")

MODULES = [
    {"key": "meter", "name": "电表预警", "desc": "低电量、拉闸、恢复"},
    {"key": "house", "name": "房源动态", "desc": "新增、编辑、删除房源"},
    {"key": "todo", "name": "待办提醒", "desc": "待办到点提醒"},
    {"key": "business", "name": "经营提醒", "desc": "收租、租期、包租"},
]
ROLES = [{"key": "admin", "name": "管理员"}, {"key": "normal", "name": "普通用户"}, {"key": "single", "name": "单一用户"}]

def houses_page(page=1, limit=20, q="", tower="", status=""):
    names = [
        ("1-1421上", 1, "1421上", "康", "单间上层", 900, "available", "涛"),
        ("1-2334上", 1, "2334上", "康", "单间上层", 1100, "available", "涛"),
        ("1-2325下", 1, "2325下", "康", "单间下层", 1000, "available", "涛"),
        ("2-1418下", 2, "1418下", "业主", "单间下层", 900, "rented", "康"),
        ("1-2112", 1, "2112", "康", "单间", 950, "available", "涛"),
        ("1-1359", 1, "1359", "康", "单间", 850, "rented", "涛"),
        ("1-2059", 1, "2059", "康师傅", "一房一厅", 1500, "available", "涛"),
        ("2-613平层", 2, "613平层", "业主", "平层", 1200, "available", "康"),
        ("1-1802", 1, "1802", "康", "单间", 980, "available", "涛"),
        ("1-1803", 1, "1803", "康", "单间", 980, "rented", "涛"),
        ("1-1804", 1, "1804", "康", "单间", 980, "available", "涛"),
        ("1-1805", 1, "1805", "康", "单间", 980, "available", "涛"),
        ("1-1806", 1, "1806", "康", "单间", 980, "rented", "涛"),
        ("1-1807", 1, "1807", "康", "单间", 980, "available", "涛"),
        ("1-1808", 1, "1808", "康", "单间", 980, "available", "涛"),
        ("1-1809", 1, "1809", "康", "单间", 980, "rented", "涛"),
        ("1-1810", 1, "1810", "康", "单间", 980, "available", "涛"),
        ("1-1811", 1, "1811", "康", "单间", 980, "available", "涛"),
        ("1-1812", 1, "1812", "康", "单间", 980, "rented", "涛"),
        ("1-1813", 1, "1813", "康", "单间", 980, "available", "涛"),
        ("1-1814", 1, "1814", "康", "单间", 980, "rented", "涛"),
        ("1-1815", 1, "1815", "康", "单间", 980, "available", "涛"),
        ("1-1816", 1, "1816", "康", "单间", 980, "available", "涛"),
        ("1-1817", 1, "1817", "康", "单间", 980, "rented", "涛"),
        ("1-1818", 1, "1818", "康", "单间", 980, "available", "涛"),
    ]
    rows = []
    for i, (rk, tw, no, landlord, layout, price, st, by) in enumerate(names):
        rows.append({
            "roomKey": rk, "tower": tw, "roomNo": no, "landlord": landlord,
            "layout": layout, "price": price, "status": st,
            "password": "8888" if i % 3 == 0 else "", "remark": "全屋定制" if i in (0, 3) else "",
            "revision": 1024 + i, "updatedBy": by,
            "updatedAt": f"2026-12-0{(i%3)+1}T{8+i%9:02d}:12:00",
            "media": ([{"fileName": f"{rk}-1.jpg", "kind": "image"}] if i % 4 != 3 else []),
            "ledger": ([{"at": "2026-12-01T09:12", "operator": by, "action": "更新房源", "detail": "修改租金"}] if i == 0 else []),
        })
    if q:
        ql = q.lower()
        rows = [r for r in rows if ql in (r["roomKey"] + r["landlord"] + r["layout"] + r["remark"]).lower()]
    if tower:
        rows = [r for r in rows if str(r["tower"]) == str(tower)]
    if status:
        rows = [r for r in rows if r["status"] == status]
    total = len(rows) if (q or tower or status) else 241
    if not (q or tower or status):
        # 全量数据用前 25 条演示，总数仍按生产口径 241
        pass
    start = (page - 1) * limit
    page_rows = rows[start:start + limit]
    return {
        "ok": True, "count": total, "total": total, "returned": len(page_rows),
        "page": page, "pageSize": limit,
        "totalPages": max(1, (total + limit - 1) // limit),
        "stats": {"total": 241, "tower1": 188, "tower2": 53, "pendingOutbox": 0, "available": 12, "rented": 229},
        "houses": page_rows,
    }

def make_meters(tenant="涛", count=41, prefix="1"):
    return [{"uid": f"{prefix}{i:04d}", "roomAuto": f"{prefix}-{1400+i}", "roomManual": "", "roomSource": "auto",
             "shengyu": 12 if i % 17 == 0 else 180 + i, "leiji": 2200 + i, "zhuangtai": "正常",
             "lastReadAt": "2026-12-03 10:20", "low": i % 17 == 0} for i in range(1, count + 1)]

USERS = [
    {"userToken": "nt_cf01ca6f6c8f4a4f9f2d", "tokenMasked": "nt_cf01ca6…", "username": "涛",
     "role": "admin", "enabled": True, "pushEnabled": True, "modules": {m["key"]: True for m in MODULES}, "houseAccess": True,
     "hasTenant": True, "devices": [{"deviceId": "dev-tao-1", "name": "涛的 iPhone", "platform": "iOS",
                                     "enabled": True, "modules": {m["key"]: True for m in MODULES},
                                     "keyMasked": "bark_tao_…", "lastOkAt": 0, "lastError": ""}],
     "devicesCount": 1, "bark": {"enabled": True, "configured": True, "deviceCount": 1, "lastOkAt": 0, "lastError": ""},
     "wechat": {"enabled": False, "configured": False, "providers": [], "lastOkAt": "", "lastError": ""},
     "wecom": {"userId": "tao", "enabled": True, "modules": {"house": True, "meter": True}},
     "channelStatus": {"ok": True, "summary": "企业微信",
                       "channels": [{"key": "bark", "state": "gray", "configured": True},
                                    {"key": "wechat", "state": "gray", "configured": False},
                                    {"key": "wecom", "state": "green", "configured": True}]},
     "updatedAt": "2026-12-03T10:12:00"},
    {"userToken": "nt_abfffe9d8e7c4b1a", "tokenMasked": "nt_abfffe9…", "username": "康",
     "role": "normal", "enabled": True, "pushEnabled": True, "modules": {m["key"]: True for m in MODULES}, "houseAccess": True,
     "hasTenant": True, "devices": [{"deviceId": "dev-kang-1", "name": "康的 iPhone", "platform": "iOS",
                                     "enabled": True, "modules": {m["key"]: True for m in MODULES},
                                     "keyMasked": "bark_kang_…", "lastOkAt": 0, "lastError": ""}],
     "devicesCount": 1, "bark": {"enabled": True, "configured": True, "deviceCount": 1, "lastOkAt": 0, "lastError": ""},
     "wechat": {"enabled": False, "configured": False, "providers": [], "lastOkAt": "", "lastError": ""},
     "wecom": {"userId": "kang", "enabled": True, "modules": {"house": True, "meter": True}},
     "channelStatus": {"ok": True, "summary": "企业微信",
                       "channels": [{"key": "bark", "state": "gray", "configured": True},
                                    {"key": "wechat", "state": "gray", "configured": False},
                                    {"key": "wecom", "state": "green", "configured": True}]},
     "updatedAt": "2026-12-03T09:37:00"},
]

PUSH_OVERVIEW = {
    "ok": True, "roles": ROLES, "modules": MODULES, "users": USERS,
    "summary": {"users": 2, "devices": 2, "barkUsers": 2, "wechatUsers": 0, "wecomUsers": 2,
                "moduleDevices": {"meter": 2, "house": 2, "todo": 2, "business": 2}},
    "channels": {
        "bark": {"users": 2, "healthy": 0, "unhealthy": 0, "unconfigured": 2},
        "wechat": {"users": 0, "healthy": 0, "unhealthy": 0, "unconfigured": 2},
        "wecom": {"users": 2, "healthy": 2, "unhealthy": 0, "unconfigured": 0},
    },
}

def template_modules():
    return [
        {"module": "system", "events": [
            {"key": "channel_test", "name": "通道测试", "placeholders": ["{title}", "{body}"],
             "channels": {"bark": {"title": "通道测试", "body": "这是一条测试消息"}, "wechat": {"title": "", "body": ""}, "wecom": {"title": "", "body": ""}}},
            {"key": "admin_notice", "name": "管理员通知", "placeholders": ["{title}", "{body}"],
             "channels": {"bark": {"title": "", "body": ""}, "wechat": {"title": "", "body": ""}, "wecom": {"title": "", "body": ""}}},
        ]},
        {"module": "meter", "events": [
            {"key": "low", "name": "低电量预警", "placeholders": ["{room}", "{remain}", "{title}", "{body}"],
             "channels": {"bark": {"title": "电表低电量", "body": "{room} 剩余 {remain} 度"}, "wechat": {"title": "", "body": ""}, "wecom": {"title": "", "body": ""}}},
            {"key": "offline", "name": "监控异常", "placeholders": ["{device}", "{title}", "{body}"],
             "channels": {"bark": {"title": "", "body": ""}, "wechat": {"title": "", "body": ""}, "wecom": {"title": "", "body": ""}}},
        ]},
        {"module": "house", "events": [
            {"key": "created", "name": "新增房源", "placeholders": ["{room}", "{landlord}", "{title}", "{body}"],
             "channels": {"bark": {"title": "新增房源", "body": "{room} · {landlord}"}, "wechat": {"title": "", "body": ""}, "wecom": {"title": "", "body": ""}}},
            {"key": "updated", "name": "编辑房源", "placeholders": ["{room}", "{field}", "{title}", "{body}"],
             "channels": {"bark": {"title": "", "body": ""}, "wechat": {"title": "", "body": ""}, "wecom": {"title": "", "body": ""}}},
            {"key": "deleted", "name": "删除房源", "placeholders": ["{room}", "{title}", "{body}"],
             "channels": {"bark": {"title": "", "body": ""}, "wechat": {"title": "", "body": ""}, "wecom": {"title": "", "body": ""}}},
        ]},
        {"module": "business", "events": [
            {"key": "rent_due", "name": "收租到点", "placeholders": ["{room}", "{amount}", "{title}", "{body}"],
             "channels": {"bark": {"title": "收租提醒", "body": "{room} 应收 {amount}"}, "wechat": {"title": "", "body": ""}, "wecom": {"title": "", "body": ""}}},
        ]},
        {"module": "todo", "events": [
            {"key": "todo_due", "name": "待办到点", "placeholders": ["{title}", "{body}"],
             "channels": {"bark": {"title": "待办提醒", "body": "{body}"}, "wechat": {"title": "", "body": ""}, "wecom": {"title": "", "body": ""}}},
        ]},
    ]

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, code=200, headers=None):
        data = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _raw(self, data, ctype="text/plain; charset=utf-8", code=200):
        if isinstance(data, str):
            data = data.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        try:
            return json.loads(self.rfile.read(n) or b"{}")
        except Exception:
            return {}

    def _authed(self):
        return "mock_auth=1" in (self.headers.get("Cookie") or "")

    def do_GET(self):
        u = urlparse(self.path)
        p = u.path
        qs = parse_qs(u.query)
        if p in ("/", "/admin", "/admin/"):
            return self._raw(open(INDEX, "rb").read(), "text/html; charset=utf-8")
        if p == "/admin/api/meta":
            if not self._authed():
                return self._json({"authenticated": False, "mustChange": False})
            return self._json({"authenticated": True, "mustChange": False, "username": "涛"})
        if p == "/admin/api/house/houses":
            page = int((qs.get("page") or ["1"])[0])
            limit = int((qs.get("limit") or ["20"])[0])
            return self._json(houses_page(page, limit, (qs.get("q") or [""])[0], (qs.get("tower") or [""])[0], (qs.get("status") or [""])[0]))
        if p.startswith("/admin/api/house/houses/"):
            key = unquote(p.split("/admin/api/house/houses/", 1)[1])
            d = houses_page(1, 50)
            row = next((h for h in d["houses"] if h["roomKey"] == key), d["houses"][0])
            row = dict(row)
            row["ledger"] = [{"at": "2026-12-01T09:12", "operator": "涛", "action": "更新房源", "detail": "修改租金"}]
            return self._json({"ok": True, "house": row})
        if p.startswith("/admin/api/house/media/"):
            svg = """<svg xmlns="http://www.w3.org/2000/svg" width="640" height="420"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#DBEAFE"/><stop offset="1" stop-color="#F1F5F9"/></linearGradient></defs><rect width="640" height="420" fill="url(#g)"/><rect x="70" y="80" width="500" height="280" rx="12" fill="#fff" stroke="#CBD5E1"/><rect x="100" y="110" width="300" height="18" rx="6" fill="#93C5FD"/><rect x="100" y="150" width="440" height="10" rx="5" fill="#E2E8F0"/><rect x="100" y="175" width="380" height="10" rx="5" fill="#E2E8F0"/><rect x="100" y="230" width="200" height="90" rx="8" fill="#EFF6FF"/><text x="320" y="390" font-family="sans-serif" font-size="20" fill="#64748B" text-anchor="middle">房源实拍示意图</text></svg>"""
            return self._raw(svg, "image/svg+xml")
        if p == "/admin/api/house/users":
            return self._json({"ok": True, "summary": {"total": 2, "allowed": 2, "denied": 0, "notifyBound": 2},
                               "users": [
                                   {"tenantToken": "tn_tao_…", "device": "涛的 iPhone", "username": "涛", "notifyTokenMasked": "nt_cf01ca6…", "notifyBound": True, "houseAccess": True, "devicesCount": 1, "updatedAt": "2026-12-03T10:12:00"},
                                   {"tenantToken": "tn_kang_…", "device": "康的 iPhone", "username": "康", "notifyTokenMasked": "nt_abfffe9…", "notifyBound": True, "houseAccess": True, "devicesCount": 1, "updatedAt": "2026-12-03T09:37:00"},
                               ]})
        if p == "/admin/api/meter/tenants":
            return self._json({"ok": True, "summary": {"tenants": 2, "active": 2, "paused": 0, "meters": 83, "pushOk": 2, "pushBad": 0},
                               "tenants": [
                                   {"token": "tn_tao_…", "device": "涛的 iPhone", "enabled": True,
                                    "hub": {"bound": True, "username": "涛", "notifyToken": "nt_cf01ca6…", "pushOk": True, "devices": [{"lastError": ""}]},
                                    "settings": {"pollMode": "fixed", "fixedPollTime": "08:00", "pollIntervalSeconds": 3600, "lowThreshold": 20, "lowAlertEnabled": True},
                                    "meters": make_meters("涛", 41, "1"), "state": {"lastError": ""}},
                                   {"token": "tn_kang_…", "device": "康的 iPhone", "enabled": True,
                                    "hub": {"bound": True, "username": "康", "notifyToken": "nt_abfffe9…", "pushOk": True, "devices": [{"lastError": ""}]},
                                    "settings": {"pollMode": "interval", "fixedPollTime": "08:00", "pollIntervalSeconds": 3600, "lowThreshold": 15, "lowAlertEnabled": True},
                                    "meters": make_meters("康", 42, "2"), "state": {"lastError": ""}},
                               ]})
        if p == "/admin/api/meter/code":
            return self._json({"ok": True, "enrollCode": "MG-8F2K-7Q9P", "remainingSec": 82800})
        if p == "/admin/api/push/overview":
            return self._json(PUSH_OVERVIEW)
        if p == "/admin/api/push/wecom":
            return self._json({"ok": True, "settings": {"enabled": True, "relayUrl": "http://127.0.0.1:8090", "followQrAvailable": True},
                               "relay": {"ok": True, "configured": True, "corpid_set": True, "corpid": "ww12****", "agentid": "1000002", "touser": "tao", "public_url": "https://gongyu.example.com"},
                               "users": [
                                   {"userToken": "nt_cf01ca6f6c8f4a4f9f2d", "tokenMasked": "nt_cf01ca6…", "username": "涛", "userId": "tao", "enabled": True, "pushEnabled": True, "modules": {"house": True, "meter": True}, "lastOkAt": "2026-12-03 10:12", "lastError": ""},
                                   {"userToken": "nt_abfffe9d8e7c4b1a", "tokenMasked": "nt_abfffe9…", "username": "康", "userId": "kang", "enabled": True, "pushEnabled": True, "modules": {"house": True, "meter": True}, "lastOkAt": "2026-12-03 09:37", "lastError": ""},
                               ]})
        if p == "/admin/api/push/wecom/qr":
            return self._json({"ok": True, "data": "", "updatedAt": ""})
        if p == "/admin/api/push/settings":
            return self._json({"ok": True, "settings": {"icon": ""}, "modules": template_modules()})
        if p == "/admin/api/push/reminders":
            mod = (qs.get("module") or ["business"])[0]
            if mod == "todo":
                return self._json({"ok": True, "module": "todo", "summary": {"total": 3, "upcoming": 1, "sent": 0, "due": 2},
                                   "items": [
                                       {"username": "涛", "title": "查房", "body": "1-1421上 查房", "dueText": "今天 14:00", "status": "due"},
                                       {"username": "康", "title": "收钥匙", "body": "2-1418下 收钥匙", "dueText": "今天 16:00", "status": "due"},
                                       {"username": "涛", "title": "拍照", "body": "1-2334上 拍照", "dueText": "明天 10:00", "status": "pending"},
                                   ]})
            return self._json({"ok": True, "module": "business", "summary": {"total": 6, "upcoming": 2, "sent": 3, "due": 1},
                               "items": [
                                   {"username": "涛", "title": "收租", "body": "1-1421上 本月租金 900", "dueText": "今天 12:00", "status": "due"},
                                   {"username": "康", "title": "租期到期", "body": "2-1418下 租期本月到期", "dueText": "12-08", "status": "pending"},
                                   {"username": "涛", "title": "包租付租", "body": "1-2334上 包租付租", "dueText": "12-10", "status": "pending"},
                               ]})
        if p == "/admin/api/push/backup-notify":
            return self._json({"ok": True, "settings": {"enabled": True, "title": "服务器数据备份完成", "body": "备份文件：{file}", "userTokens": ["nt_cf01ca6f6c8f4a4f9f2d"]}})
        if p == "/admin/api/sys/overview":
            return self._json({"overview": {"cpuPercent": 18.4, "cpuCores": 4, "memPercent": 46.2, "memUsed": 1932735283, "memTotal": 4294967296, "diskPercent": 38.7, "diskUsed": 41500000000, "diskTotal": 107374182400, "netRxBps": 24576, "netTxBps": 8192, "loadAvg": [0.42, 0.38, 0.31]}})
        if p == "/admin/api/sys/services":
            return self._json({"services": [
                {"unit": "meter-watch", "display": "meter-watch", "desc": "公寓管家主服务", "active": "active", "subState": "running", "pid": 12345, "memoryKb": 183000, "canControl": True},
                {"unit": "notify-hub", "display": "notify-hub", "desc": "推送中继", "active": "active", "subState": "running", "pid": 12346, "memoryKb": 52000, "canControl": True},
            ]})
        if p == "/admin/api/sys/audit":
            now = "2026-12-03T10:20:00"
            return self._json({"audit": [
                {"ts": now, "actor": "涛", "action": "restart", "target": "meter-watch", "detail": "后台手动重启"},
                {"ts": "2026-12-03T10:12:00", "actor": "涛", "action": "update", "target": "1-1421上", "detail": "修改租金 900"},
                {"ts": "2026-12-03T09:37:00", "actor": "康", "action": "update", "target": "2-1418下", "detail": "修改房态 已租"},
                {"ts": "2026-12-03T08:02:00", "actor": "system", "action": "backup", "target": "house_v2.db", "detail": "自动备份完成"},
                {"ts": "2026-12-02T22:12:20", "actor": "涛", "action": "delete", "target": "2-613平层", "detail": "永久删除房源"},
            ]})
        if p == "/admin/api/backup/list":
            return self._json({"ok": True, "liveSize": 84500000, "liveStats": {"totalRows": 12840, "tables": {"houses": 241}},
                               "items": [
                                   {"name": "house_v2.db.pre-release-20261202-223040", "date": "2026-12-02 22:30:40", "size": 84200000, "stats": {"totalRows": 12820, "tables": {"houses": 241, "ledger_events": 3200, "media_refs": 880, "house_audit_log": 410}}},
                                   {"name": "house_v2.db.pre-pushstatus-20261202-223627", "date": "2026-12-02 22:36:27", "size": 84300000, "stats": {"totalRows": 12830, "tables": {"houses": 241, "ledger_events": 3210, "media_refs": 881, "house_audit_log": 412}}},
                                   {"name": "manual-before-restore-20261201-030000", "date": "2026-12-01 03:00:00", "size": 83800000, "stats": {"totalRows": 12700, "tables": {"houses": 240, "ledger_events": 3150, "media_refs": 870, "house_audit_log": 400}}},
                               ]})
        if p == "/admin/api/config":
            return self._json({"ok": True, "config": {
                "version": 7, "updatedAt": "2026-12-03T09:00:00", "updatedBy": "涛",
                "announcement": {"enabled": True, "text": "本周六上午 9 点至 11 点服务器维护，期间 App 可能短暂断连。", "link": ""},
                "minimumVersion": "1.0.0",
                "features": {"newHouseList": True, "aiAssistant": True},
                "params": {"lowThreshold": 20, "pollIntervalSeconds": 3600},
                "tips": {"sync": "同步完成"}, "helpTexts": {"backup": "备份说明"},
                "update": {"latestVersion": "1.0.0", "latestBuild": 74, "releasedAt": "2026-12-02T22:30:40+08:00", "sizeBytes": 10921662,
                           "objectKey": "releases/公寓管家1.0-b74.ipa", "downloadURL": "http://your-server.example.com:8082/api/public/release/公寓管家1.0-b74.ipa",
                           "sha256": "189ad885d203671578ab9bf89cfe7709dbea27cbe656a55c69176c600e7a1c7a", "notes": ["修复推送状态误报"]},
                "changelog": [{"version": "v1.0.0-b74", "date": "2026-12-02", "changes": ["修复推送状态误报"]}],
            }})
        if p == "/admin/api/share-stats":
            days = int((qs.get("days") or ["30"])[0])
            return self._json({"ok": True, "visits": 186, "visitors": 74, "shares": 23,
                               "daily": [{"date": f"2026-11-{i:02d}", "visits": (i * 7) % 30} for i in range(4, 31)][-days:],
                               "modes": [{"mode": "single", "visits": 96}, {"mode": "collection", "visits": 62}, {"mode": "list", "visits": 28}],
                               "refs": [{"ref": "微信", "visits": 120}, {"ref": "朋友圈", "visits": 46}, {"ref": "直接访问", "visits": 20}]})
        if p == "/admin/api/share-records":
            return self._json({"ok": True, "records": [
                {"ts": "2026-12-03T09:12:00", "kind": "single", "mode": "full", "roomKey": "1-1421上", "summary": "单房分享", "operator": "涛", "expiresAt": 1765000000, "revoked": False},
                {"ts": "2026-12-02T18:30:00", "kind": "collection", "mode": "masked", "roomKeys": ["1-2334上", "1-2325下"], "summary": "两套合集", "operator": "康", "expiresAt": 1765000000, "revoked": False},
                {"ts": "2026-11-28T11:00:00", "kind": "list", "mode": "masked", "roomKeys": [], "summary": "选房页", "operator": "涛", "expiresAt": 0, "revoked": True},
            ]})
        if p == "/admin/api/house/export":
            fmt = (qs.get("format") or ["csv"])[0]
            if fmt == "json":
                return self._json({"ok": True, "houses": houses_page(1, 25)["houses"]})
            csv = "房号,房东,户型,租金,状态\n1-1421上,康,单间上层,900,待租\n"
            return self._raw(csv, "text/csv; charset=utf-8")
        if p == "/admin/api/meter/export":
            return self._json({"ok": True, "tenants": []})
        if p.startswith("/admin/api/backup/download/"):
            return self._raw("mock backup", "application/octet-stream")
        return self._json({"ok": False, "error": "not_mocked", "path": p}, 404)

    def do_POST(self):
        u = urlparse(self.path)
        p = u.path
        body = self._body()
        if p == "/admin/api/login":
            return self._json({"ok": True, "authenticated": True, "mustChange": False, "username": "涛"}, headers={"Set-Cookie": "mock_auth=1; Path=/; SameSite=Lax"})
        if p == "/admin/api/logout":
            return self._json({"ok": True}, headers={"Set-Cookie": "mock_auth=; Path=/; Max-Age=0"})
        if p == "/admin/api/password":
            return self._json({"ok": True, "username": "涛"})
        if p == "/admin/api/push/send":
            return self._json({"ok": True, "sent": 1, "total": 1, "wechatOk": False, "wecom": {"ok": True}})
        if p == "/admin/api/push/bark/test":
            return self._json({"ok": True, "sent": 1, "total": 1, "recipients": [{"username": "涛"}]})
        if p == "/admin/api/push/wechat/test":
            return self._json({"ok": True, "recipients": [{"username": "涛"}]})
        if p == "/admin/api/push/wecom/test":
            return self._json({"ok": True, "recipients": [{"username": "涛"}]})
        if p == "/admin/api/backup/create":
            return self._json({"ok": True, "item": {"name": "manual-20261203-102500"}})
        if p.startswith("/admin/api/backup/restore/"):
            return self._json({"ok": True, "safety": "manual-before-restore-20261203"})
        if p.startswith("/admin/api/backup/delete/"):
            return self._json({"ok": True})
        if p == "/admin/api/push/backup-notify/test":
            return self._json({"ok": True, "sent": 1, "total": 1})
        if p.startswith("/admin/api/house/users/"):
            return self._json({"ok": True, "changed": 1})
        if p.startswith("/admin/api/house/houses/") and p.endswith("/delete"):
            return self._json({"ok": True})
        if p.startswith("/admin/api/meter/tenants/"):
            return self._json({"ok": True, "room": "1-1421上"})
        if p == "/admin/api/meter/code/rotate":
            return self._json({"ok": True})
        if p == "/admin/api/sys/control":
            return self._json({"ok": True})
        if p.startswith("/admin/api/push/template/test"):
            return self._json({"ok": True, "recipients": [{"username": "涛"}], "templateApplied": True, "templateKey": body.get("key", "")})
        if p == "/admin/api/push/settings":
            return self._json({"ok": True})
        if p == "/admin/api/push/wecom":
            return self._json({"ok": True})
        if p == "/admin/api/push/backup-notify":
            return self._json({"ok": True})
        if p.startswith("/admin/api/users/"):
            return self._json({"ok": True, "removedTenants": 1})
        if p.startswith("/admin/api/push/users/"):
            return self._json({"ok": True})
        if p.startswith("/admin/api/push/bark/") or p.startswith("/admin/api/push/wechat/"):
            return self._json({"ok": True})
        return self._json({"ok": True})

    def do_DELETE(self):
        u = urlparse(self.path)
        if u.path.startswith("/admin/api/users/"):
            return self._json({"ok": True, "removedTenants": 1})
        return self._json({"ok": True})

    def do_PUT(self):
        u = urlparse(self.path)
        if u.path == "/admin/api/config":
            return self._json({"ok": True, "config": self._body()})
        if u.path.startswith("/admin/api/house/houses/"):
            return self._json({"ok": True})
        return self._json({"ok": True})

if __name__ == "__main__":
    port = int(os.environ.get("MOCK_PORT", "8099"))
    print(f"mock admin on http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()
