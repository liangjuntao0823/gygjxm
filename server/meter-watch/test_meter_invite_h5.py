#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import io
import sys
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "notify-hub"))

import ip_ban  # noqa: E402
import meter_invite_h5 as mih  # noqa: E402
import meter_watch as mw  # noqa: E402
import notify_hub as nh  # noqa: E402


@pytest.fixture()
def env(tmp_path):
    mih.public_limiter.reset()
    store = mw.Store(tmp_path)
    hub = nh.HubRuntime(tmp_path / "notify.json")

    def tenant_notify_token(token):
        return str(store.load_tenants().get(token, {}).get("notify_user_token") or "")

    def link_tenant(token, notify_token):
        tenants = store.load_tenants()
        if token in tenants:
            tenants[token]["notify_user_token"] = notify_token
            store.save_tenants(tenants)

    hub.tenant_notify_token = tenant_notify_token
    hub.tenant_linker = link_tenant
    svc = mih.InviteService(store, hub)

    def fake_items(self, query_link):
        if "openId=bad" in query_link:
            raise ValueError("bad link")
        return "openid-test", [
            {"uid": "010401", "bindId": "b1"},
            {"uid": "010402", "bindId": "b2"},
        ]

    svc.platform_items = fake_items.__get__(svc, mih.InviteService)
    return store, hub, svc


def test_invite_code_is_hashed_one_time_and_expires(env):
    _, _, svc = env
    public_rec, code = svc.invites.create_invite("张三", "1m")
    rec = svc.invites.get(public_rec["id"])
    assert code.startswith("MI-")
    assert rec["codeHash"] != code
    assert svc.invites.find_by_code(code)["id"] == rec["id"]

    same, err = svc.invites.begin_activation(code, "act-1")
    assert err is None and same["status"] == "activating"
    # 同一激活请求可重试；不同请求不能并发占用。
    assert svc.invites.begin_activation(code, "act-1")[1] is None
    assert svc.invites.begin_activation(code, "act-2")[1] == "activation_in_progress"

    svc.invites.fail_activation(rec["id"], "act-1")
    expired = svc.invites.get(rec["id"])
    expired["expiresEpoch"] = 1
    svc.invites._save(svc.invites._doc() | {"invites": {rec["id"]: expired}})
    assert svc.invites.effective_status(svc.invites.get(rec["id"])) == "expired"


def test_built_admin_console_embeds_invite_page():
    index = Path(__file__).resolve().parents[1] / "admin-console" / "admin_static" / "index.html"
    text = index.read_text(encoding="utf-8")
    assert 'data-users-tab="invites"' in text
    assert 'id="meter-invite-mount"' in text
    assert "/m/admin?embed=1" in text


class _HtmlHandler:
    def __init__(self):
        self.wfile = io.BytesIO()
        self.path = "/"

    def send_response(self, status):
        self.status = status

    def send_header(self, *args):
        pass

    def end_headers(self):
        pass


def test_copy_buttons_have_insecure_context_fallback_and_no_element_name_collision():
    for template in (mih.INVITE_HTML, mih.MANAGE_HTML, mih.ADMIN_HTML, mih.MY_HTML):
        handler = _HtmlHandler()
        assert mih._html(handler, template) is True
        body = handler.wfile.getvalue().decode("utf-8")
        assert "function legacyCopy" in body
        assert "document.execCommand('copy')" in body
        assert body.count("navigator.clipboard.writeText(text)") == 1

    admin = _HtmlHandler()
    mih._html(admin, mih.ADMIN_HTML)
    admin_body = admin.wfile.getvalue().decode("utf-8")
    assert "document.getElementById('link').textContent=d.inviteUrl" in admin_body
    assert "document.getElementById('link').textContent" in admin_body


def test_embedded_admin_login_expiry_breaks_out_of_iframe():
    handler = _HtmlHandler()
    handler.path = "/m/admin?embed=1"
    assert mih.route_request(handler, "GET", "/m/admin") is True
    assert handler.status == 401
    body = handler.wfile.getvalue().decode("utf-8")
    assert "window.top.location.href='/admin/'" in body


def test_my_meter_instruction_route():
    handler = _HtmlHandler()
    assert mih.route_request(handler, "GET", "/m/my") is True
    body = handler.wfile.getvalue().decode("utf-8")
    assert handler.status == 200
    assert "发送“我的电表”" in body
    assert "/m/manage?k=" not in body


def test_invite_secret_reload_keeps_code_lookup(tmp_path):
    first = mih.InviteStore(tmp_path)
    _, code = first.create_invite("重启后查询", "1m")

    reopened = mih.InviteStore(tmp_path)
    assert reopened.find_by_code(code) is not None


class _JsonHandler:
    def __init__(self, path, body, svc, cookie="", method="POST", admin_cookie=""):
        self.path = path
        self.command = method
        self.headers = {"Host": "127.0.0.1:8082"}
        if cookie:
            self.headers["Cookie"] = cookie
        if admin_cookie:
            self.headers["Cookie"] = (self.headers.get("Cookie", "") + "; admin_session=" + admin_cookie).strip("; ")
        self.ctx = SimpleNamespace(invite_service=svc)
        self._body = body
        self.status = None
        self.payload = None
        self.extra_headers = None
        self.set_cookie = None

    def _read_json(self):
        return self._body

    def _send(self, payload, status=200, extra_headers=None):
        self.status = status
        self.payload = payload
        self.extra_headers = extra_headers
        if extra_headers and extra_headers.get("Set-Cookie"):
            self.set_cookie = extra_headers["Set-Cookie"]


def _cookie_from_set_cookie(set_cookie: str) -> str:
    return str(set_cookie or "").split(";", 1)[0]


def _account_cookie(svc, invite_id, *, phone="13800000001", password="Pass1234",
                    status="active", must_change=False):
    """直接造一个已绑定该邀请/租户的账号并登录，返回 (Cookie 头, account)。"""
    rec = svc.invites.get(invite_id)
    account, err = svc.accounts.create_account(
        phone, password, invite_id=invite_id,
        tenant_token=str(rec.get("tenantToken") or ""),
        created_by="test", must_change=must_change)
    assert account, err
    if status != "active":
        svc.accounts.admin_set_status(account["id"], status)
    sid = svc.accounts.create_session(account["id"], "127.0.0.1")
    return "meter_session=" + sid, account


def test_inspect_returns_normalized_code_for_following_h5_requests(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("前端续码", "1m")

    inspect_handler = _JsonHandler("/api/meter-h5/inspect", {"code": code}, svc)
    assert mih.route_request(inspect_handler, "POST", "/api/meter-h5/inspect") is True
    assert inspect_handler.status == 200
    assert inspect_handler.payload["ok"] is True
    normalized = inspect_handler.payload["code"]

    bindings_handler = _JsonHandler("/api/meter-h5/bindings", {
        "code": normalized,
        "queryLink": "http://example.test/?openId=openid-test",
    }, svc)
    assert mih.route_request(bindings_handler, "POST", "/api/meter-h5/bindings") is True
    assert bindings_handler.status == 200
    assert bindings_handler.payload["ok"] is True
    assert len(bindings_handler.payload["items"]) == 2


def test_activation_creates_single_meter_only_tenant(env):
    store, hub, svc = env
    _, code = svc.invites.create_invite("张三", "3m", {"lowThreshold": 22})
    result = svc.activate({
        "code": code,
        "queryLink": "http://example.test/?openId=openid-test",
        "uids": ["010401", "010402"],
        "pollMode": "interval",
        "pollIntervalSeconds": 7200,
        "lowAlertEnabled": False,
    }, "http://127.0.0.1:8082")
    assert result["ok"] is True, result
    assert result["meterCount"] == 2
    assert result["manageToken"]

    tenants = store.load_tenants()
    assert len(tenants) == 1
    token, tenant = next(iter(tenants.items()))
    assert tenant["house_access"] is False
    assert tenant["role"] == "single"
    assert tenant["meterInviteOnly"] is True
    assert tenant["enabled"] is True
    assert tenant["service_expires_at"] > 0
    assert {m["uid"] for m in tenant["meters"]} == {"010401", "010402"}
    assert tenant["settings"]["lowThreshold"] == 22
    assert tenant["settings"]["pollIntervalSeconds"] == 7200
    assert tenant["settings"]["lowAlertEnabled"] is False

    user = hub.store.get_user(tenant["notify_user_token"])
    assert user["role"] == "single"
    assert user["prefs"]["modules"]["meter"] is True
    assert user["prefs"]["modules"]["house"] is False
    assert user["prefs"]["modules"]["todo"] is False
    assert user["wecom"]["modules"]["meter"] is True
    assert user["wecom"]["modules"]["house"] is False

    rec = svc.invites.find_by_code(code)
    assert rec["status"] == "consumed"
    assert rec["tenantToken"] == token

    payload = svc.invites.verify_manage_token(result["manageToken"])
    assert payload["iid"] == rec["id"]
    assert svc.require_manage(result["manageToken"])[2] is None


def test_wecom_oauth_entry_is_manual_only_by_default(env):
    _, _, svc = env
    assert mih.WECOM_OAUTH_ENABLED is False
    assert "一键获取" not in mih.INVITE_HTML.split("<script>", 1)[0]
    assert "一键获取" not in mih.MANAGE_HTML.split("<script>", 1)[0]
    started = svc.oauth_start("http://example.test", "activate", code="MI-TEST")
    assert started["ok"] is False
    assert started["error"] == "oauth_disabled"


def test_wecom_oauth_state_binds_before_and_after_activation(env, monkeypatch):
    monkeypatch.setattr(mih, "WECOM_OAUTH_ENABLED", True)
    store, hub, svc = env
    _, code = svc.invites.create_invite("OAuth客户", "1m")
    pre_rec = svc.invites.find_by_code(code)

    hub.wecom_oauth_user = lambda oauth_code: {"ok": True, "userId": "ZhangSan"}
    activate_state = svc.invites.oauth_state_for(pre_rec["id"], "activate")
    bound = svc.oauth_callback("oauth-code", activate_state)
    assert bound["ok"] is True
    assert svc.invites.get(pre_rec["id"])["pendingWecomUserId"] == "ZhangSan"

    activated = svc.activate({
        "code": code,
        "queryLink": "http://example.test/?openId=openid-test",
        "uids": ["010401"],
    })
    assert activated["ok"] is True, activated
    activated_rec = svc.invites.find_by_code(code)
    tenant = store.load_tenants()[activated_rec["tenantToken"]]
    user = hub.store.get_user(tenant["notify_user_token"])
    assert user["wecom"]["userId"] == "ZhangSan"
    assert svc.invites.get(pre_rec["id"])["pendingWecomUserId"] == ""

    hub.test_wecom = lambda notify_token: {"ok": True}
    manage_state = svc.invites.oauth_state_for(pre_rec["id"], "manage")
    rebound = svc.oauth_callback("new-code", manage_state)
    assert rebound["ok"] is True
    assert rebound["managePath"] == "/m/manage"
    assert "?k=" not in rebound["managePath"]

    bad_state = activate_state
    assert svc.oauth_callback("x", bad_state)["ok"] is False


def test_failed_activation_retry_reuses_pending_tenant(env):
    store, hub, svc = env
    _, code = svc.invites.create_invite("重试客户", "1m")
    original = hub.provision_meter_tenant_user
    calls = {"n": 0}

    def flaky(tenant_token, customer_name=""):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("notify temporary failure")
        return original(tenant_token, customer_name)

    hub.provision_meter_tenant_user = flaky
    first = svc.activate({"code": code, "queryLink": "http://x/?openId=openid-test"})
    assert first["ok"] is False
    assert len(store.load_tenants()) == 1

    second = svc.activate({"code": code, "queryLink": "http://x/?openId=openid-test"})
    assert second["ok"] is True, second
    assert len(store.load_tenants()) == 1
    rec = svc.invites.find_by_code(code)
    assert rec["status"] == "consumed"
    assert rec["pendingTenantToken"] == ""


def test_manage_settings_whitelist_and_local_remove(env):
    store, _, svc = env
    _, code = svc.invites.create_invite("李四", "1m")
    activated = svc.activate({"code": code, "queryLink": "http://x/?openId=openid-test"})
    token = activated["manageToken"]
    rec, tenant, err = svc.require_manage(token)
    assert err is None

    bad = svc.update_settings(rec["tenantToken"], {"lowThreshold": "abc"})
    assert bad["ok"] is False
    ok = svc.update_settings(rec["tenantToken"], {
        "lowThreshold": 18.5, "pollMode": "fixed", "fixedPollTime": "09:30",
        "pollIntervalSeconds": 1, "lowAlertEnabled": False,  # 超下限应夹回 3600
    })
    assert ok["ok"] is True
    updated = store.load_tenants()[rec["tenantToken"]]
    assert updated["settings"]["lowThreshold"] == 18.5
    assert updated["settings"]["pollMode"] == "fixed"
    assert updated["settings"]["fixedPollTime"] == "09:30"
    assert updated["settings"]["pollIntervalSeconds"] == 3600
    assert updated["settings"]["lowAlertEnabled"] is False

    removed = svc.set_meters(rec["tenantToken"], ["010402"])
    assert removed["meterCount"] == 1
    assert [m["uid"] for m in store.load_tenants()[rec["tenantToken"]]["meters"]] == ["010402"]


def test_manage_run_force_wakes_only_that_tenant(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("手动刷新", "1m")
    activated = svc.activate({
        "code": code,
        "queryLink": "http://x/?openId=openid-test",
        "uids": ["010401"],
    })
    assert activated["ok"] is True, activated
    rec, _, err = svc.require_manage(activated["manageToken"])
    assert err is None
    token = rec["tenantToken"]

    kick_tokens: set[str] = set()
    kick_lock = threading.Lock()
    wake = threading.Event()
    cookie, _acct = _account_cookie(svc, rec["id"])
    handler = _JsonHandler("/api/meter-h5/manage/run", {
        "inviteId": rec["id"],
    }, svc, cookie=cookie)
    handler.ctx.kick_tokens = kick_tokens
    handler.ctx.kick_lock = kick_lock
    handler.ctx.wake = wake

    assert mih.route_request(handler, "POST", "/api/meter-h5/manage/run") is True
    assert handler.status == 200
    assert handler.payload == {"ok": True, "queued": True, "scoped": True}
    assert token in kick_tokens
    assert wake.is_set()

    # 旧版 ?k= 免登录凭证在 HTTP 入口一律失效：即使携带正确 k 也必须先登录。
    anon = _JsonHandler("/api/meter-h5/manage/run", {
        "k": activated["manageToken"], "inviteId": rec["id"],
    }, svc)
    assert mih.route_request(anon, "POST", "/api/meter-h5/manage/run") is True
    assert anon.status == 401


def test_room_remarks_are_saved_and_preserved_when_adding_meters(env):
    store, _, svc = env
    _, code = svc.invites.create_invite("房号客户", "1m")
    activated = svc.activate({
        "code": code,
        "queryLink": "http://x/?openId=openid-test",
        "uids": ["010401", "010402"],
        "rooms": {"010401": "101房", "010402": "102房"},
    })
    assert activated["ok"] is True, activated
    token = activated["manageToken"]
    rec, _, err = svc.require_manage(token)
    assert err is None
    ttoken = rec["tenantToken"]

    meters = store.load_tenants()[ttoken]["meters"]
    assert {m["uid"]: m["room"] for m in meters} == {
        "010401": "101房", "010402": "102房",
    }

    # 平台后来多了一块表；拉取新增时不能用空备注覆盖已有房号。
    def more_items(query_link):
        return "openid-test", [
            {"uid": "010401", "bindId": "b1"},
            {"uid": "010402", "bindId": "b2"},
            {"uid": "010403", "bindId": "b3"},
        ]

    svc.platform_items = more_items
    added = svc.add_meters_from_platform(ttoken)
    assert added["ok"] is True
    assert added["added"] == ["010403"]
    rooms = {m["uid"]: m["room"] for m in store.load_tenants()[ttoken]["meters"]}
    assert rooms["010401"] == "101房"
    assert rooms["010402"] == "102房"
    assert rooms["010403"] == ""

    state = svc.public_manage_state(rec, store.load_tenants()[ttoken], {"meters": []})
    by_uid = {m["uid"]: m for m in state["meters"]}
    assert by_uid["010401"]["room"] == "101房"
    assert by_uid["010401"]["roomSource"] == "manual"


def test_admin_rows_include_masked_identity_and_poll_state(env):
    store, _, svc = env
    _, code = svc.invites.create_invite("后台客户", "1m")
    activated = svc.activate({
        "code": code,
        "queryLink": "http://x/?openId=openid-secret-123456",
        "uids": ["010401"],
        "rooms": {"010401": "201房"},
    })
    assert activated["ok"] is True, activated
    ttoken = svc.invites.find_by_code(code)["tenantToken"]
    state_doc = store.load_state_doc()
    state_doc["tenants"][ttoken] = {"last_ok_at": 1_700_000_000, "last_error": ""}
    store.save_state_doc(state_doc)

    row = svc.admin_rows()[0]
    assert row["meterCount"] == 1
    assert row["openIdMasked"]
    assert "openid-secret-123456" not in str(row)
    assert row["lastOkAt"] == 1_700_000_000
    assert "notify" in row


def test_renewal_extends_service_and_revoked_manage_token_stops(env):
    store, _, svc = env
    _, code1 = svc.invites.create_invite("王五", "1m")
    first = svc.activate({"code": code1, "queryLink": "http://x/?openId=openid-test"})
    rec1 = svc.invites.get(svc.invites.find_by_code(code1)["id"])
    old_expires = float(rec1["serviceExpiresAt"])

    ttoken = rec1["tenantToken"]
    state_doc = store.load_state_doc()
    state_doc["tenants"][ttoken] = {
        "last_error": "service_expired",
        "service_reminders": {"d3": "sent", "d1": "sent", "expired": "sent"},
    }
    store.save_state_doc(state_doc)

    _, code2 = svc.invites.create_invite("王五续期", "3m")
    renewed = svc.renew(rec1, code2)
    assert renewed["ok"] is True, renewed

    renewed_state = store.load_state_doc()["tenants"][ttoken]
    assert renewed_state.get("service_reminders") in ({}, None)
    assert renewed_state.get("last_error") == ""
    renewed_tenant = store.load_tenants()[ttoken]
    assert renewed_tenant["enabled"] is True
    assert renewed_tenant["admin_stopped"] is False
    rec2 = svc.invites.find_by_code(code2)
    assert rec2["status"] == "consumed"
    assert rec2["renewedFrom"] == rec1["id"]
    assert svc.invites.get(rec1["id"])["serviceExpiresAt"] > old_expires + 80 * 86400

    # 吊销管理链接后旧 token 立即失效；重新生成的版本号不同。
    svc.invites.revoke_manage_link(rec1["id"])
    assert svc.require_manage(first["manageToken"])[2] is not None
    new_token = svc.invites.issue_manage_link(rec1["id"])
    assert svc.require_manage(new_token)[2] is None


def test_alert_delivery_is_mirrored_to_invite_event_log(tmp_path):
    store = mw.Store(tmp_path)

    class FakeAlertHub:
        def render_meter(self, *args, **kwargs):
            raise RuntimeError("use default text")

        def dispatch(self, *args, **kwargs):
            return {"total": 1, "sent": 1, "results": [{"channel": "wecom", "ok": True}]}

    engine = mw.Engine(store)
    engine.hub = FakeAlertHub()
    events = []
    engine.event_sink = lambda *args: events.append(args)

    tenant = {"notify_user_token": "nt", "settings": {"lowAlertEnabled": True}}
    meter = {"shengyu": 5, "zhuangtai": "合闸"}
    engine.evaluate_meter({}, tenant, "010401", meter, 30, 1_000_000,
                          tenant_token="tenant-1")

    alert_events = [e for e in events if e[1] == "alert_low"]
    assert len(alert_events) == 1
    assert alert_events[0][0] == "tenant-1"
    assert alert_events[0][2] is True
    assert "低电量" in alert_events[0][4]


def test_activate_bind_code_is_one_time_and_msgid_idempotent(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("房东绑定", "1m")
    rec = svc.invites.find_by_code(code)
    _ticket, raw = svc.invites.issue_bind_ticket(rec["id"], "activate")

    assert mih.InviteStore.parse_bind_message("BD" + raw) == raw
    assert mih.InviteStore.parse_bind_message("绑定码：" + raw) == raw
    assert mih.InviteStore.parse_bind_message("101房余额不足") == ""

    consumed, ticket, err, duplicate = svc.invites.consume_bind_code(raw, "WangWu", "msg-1")
    assert err == "" and duplicate is False
    assert ticket["boundUserId"] == "WangWu"
    assert svc.invites.get(rec["id"]).get("pendingWecomUserId", "") == ""

    # 第一次消费后由业务层写入 pending；直接验证 attach 幂等路径。
    assert svc.invites.attach_pending_wecom(rec["id"], "WangWu") is not None
    again, _t, err2, dup2 = svc.invites.consume_bind_code(raw, "WangWu", "msg-1")
    assert err2 == "" and dup2 is True
    assert again["id"] == rec["id"]

    _other, _t2, err3, _dup3 = svc.invites.consume_bind_code(raw, "Other", "msg-2")
    assert err3 == "code_used"


def test_manage_bind_inbound_saves_user_and_revoked_version_fails(env, monkeypatch):
    store, hub, svc = env
    _, code = svc.invites.create_invite("房东管理绑定", "1m")
    activated = svc.activate({
        "code": code,
        "queryLink": "http://x/?openId=openid-test",
        "uids": ["010401"],
    })
    assert activated["ok"] is True
    rec = svc.invites.find_by_code(code)
    _ticket, raw = svc.invites.issue_bind_ticket(rec["id"], "manage", rec["manageVersion"])

    tested = {"n": 0}

    def fake_test(notify_token):
        tested["n"] += 1
        return {"ok": True}

    monkeypatch.setattr(hub, "test_wecom", fake_test)
    result = svc.handle_wecom_inbound({
        "userId": "LandlordWx",
        "content": "BD" + raw,
        "msgId": "wx-msg-1",
    })
    assert result["ok"] is True, result
    assert result["testOk"] is True
    assert tested["n"] == 1

    tenant = store.load_tenants()[rec["tenantToken"]]
    user = hub.store.get_user(tenant["notify_user_token"])
    assert user["wecom"]["userId"] == "LandlordWx"
    assert user["wecom"]["modules"]["meter"] is True

    # 企微重试同一 MsgId 不重复发测试。
    retry = svc.handle_wecom_inbound({
        "userId": "LandlordWx",
        "content": "BD" + raw,
        "msgId": "wx-msg-1",
    })
    assert retry["duplicate"] is True
    assert tested["n"] == 1

    # 管理链接吊销后，已签发但未使用的绑定码也不能继续绑定。
    current = svc.invites.get(rec["id"])
    _ticket2, raw2 = svc.invites.issue_bind_ticket(current["id"], "manage", current["manageVersion"])
    svc.invites.revoke_manage_link(current["id"])
    revoked = svc.handle_wecom_inbound({
        "userId": "OtherWx", "content": "BD" + raw2, "msgId": "wx-msg-2"})
    assert revoked["ok"] is False
    assert revoked["error"] == "manage_unavailable"


def _activate_meter_invite(svc, customer="房东", uid="010401"):
    _, code = svc.invites.create_invite(customer, "1m")
    result = svc.activate({
        "code": code,
        "queryLink": "http://x/?openId=openid-test",
        "uids": [uid],
    }, "http://activate.example")
    assert result["ok"] is True, result
    rec = svc.invites.find_by_code(code)
    return rec, result


def _bind_notify_user(store, hub, rec, user_id):
    tenant = store.load_tenants()[rec["tenantToken"]]
    notify_token = tenant["notify_user_token"]
    saved = hub.set_wecom(notify_token, {
        "enabled": True,
        "userId": user_id,
        "modules": {"meter": True},
    })
    assert saved["userId"] == user_id
    return notify_token


def test_manage_link_command_returns_signed_url_for_bound_wecom(env):
    store, hub, svc = env
    rec, _activated = _activate_meter_invite(svc, "1座401房东")
    _bind_notify_user(store, hub, rec, "LandlordCmd")

    result = svc.handle_wecom_inbound({
        "userId": "LandlordCmd",
        "content": "我的电表",
        "msgId": "cmd-1",
    }, "http://meter.example")

    assert result["ok"] is True, result
    assert result["matched"] is True
    assert result["accountCount"] == 1
    assert "http://meter.example/m/" in result["reply"]
    assert "/m/manage?k=" not in result["reply"]
    assert "尚未开通" in result["reply"]


def test_manage_link_command_without_binding_guides_onboarding(env):
    _, _, svc = env
    result = svc.handle_wecom_inbound({
        "userId": "StrangerWx",
        "userName": "陌生房东",
        "content": "管理链接",
        "msgId": "cmd-unknown",
    }, "http://meter.example")
    assert result["ok"] is True
    assert result["matched"] is False
    assert result["accessRequired"] is True
    assert "发送「开通」" in result["reply"]
    assert "/m/invite?claim=" not in result["reply"]


def test_onboard_command_returns_30_minute_plain_claim_link(env):
    _, _, svc = env
    result = svc.handle_wecom_inbound({
        "userId": "NewLandlordWx",
        "userName": "AA米兰公馆房屋租赁梁涛",
        "content": "开通",
        "msgId": "onboard-1",
    }, "http://meter.example")

    assert result["ok"] is True, result
    assert result["onboard"] is True
    assert "msgtype" not in result
    assert result["reply"].startswith("AA米兰公馆房屋租赁梁涛，点下面链接开通电表值守：\n")
    assert "http://meter.example/m/invite?claim=" in result["reply"]
    assert "链接 30 分钟内有效，仅限本次开通使用。" in result["reply"]
    claim = result["reply"].split("claim=", 1)[1].splitlines()[0]
    payload = svc.invites.verify_wecom_claim(claim)
    assert payload and payload["uid"] == "NewLandlordWx"
    assert mih.WECOM_CLAIM_SEC == 1800


def test_wecom_command_switch_disables_direct_query(env):
    _, _, svc = env
    saved = svc.wecom_commands.save({
        "commands": {"query": {"enabled": False, "aliases": ["直接查", "查电表"]}}
    })
    assert any(x["id"] == "query" and x["enabled"] is False for x in saved["commands"])
    result = svc.handle_wecom_inbound({
        "userId": "QuerySwitchWx",
        "content": "直接查 0123456",
        "msgId": "query-off-1",
    })
    assert result["ignored"] is True


def test_claim_can_attach_to_unused_invite(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("待开通房东", "1m")
    claim = svc.invites.wecom_claim_for("ClaimWx", "待开通房东")

    result = svc.bind_wecom_claim_to_invite(code, claim)

    assert result["ok"] is True, result
    rec = svc.invites.find_by_code(code)
    assert rec["pendingWecomUserId"] == "ClaimWx"
    assert rec["pendingWecomUserName"] == "待开通房东"


def test_public_sliding_window_limiter_blocks_burst_and_recovers():
    limiter = mih.SlidingWindowLimiter()
    assert all(limiter.allow("ip", 2, 60, now=100) for _ in range(2))
    assert limiter.allow("ip", 2, 60, now=101) is False
    assert limiter.allow("ip", 2, 60, now=161) is True


def test_invalid_claim_cannot_attach(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("待开通房东", "1m")

    result = svc.bind_wecom_claim_to_invite(code, "bad.claim")

    assert result["ok"] is False
    assert result["error"] == "claim_invalid"


def test_claim_bind_route_attaches_identity(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("路由身份房东", "1m")
    claim = svc.invites.wecom_claim_for("RouteClaimWx", "路由身份房东")
    handler = _JsonHandler("/api/meter-h5/claim-bind", {"code": code, "claim": claim}, svc)

    assert mih.route_request(handler, "POST", "/api/meter-h5/claim-bind") is True
    assert handler.status == 200
    assert handler.payload["ok"] is True
    assert svc.invites.find_by_code(code)["pendingWecomUserId"] == "RouteClaimWx"


def test_claim_is_consumed_only_after_successful_activation(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("一次性身份房东", "1m")
    claim = svc.invites.wecom_claim_for("OneTimeWx", "一次性身份房东")
    assert svc.bind_wecom_claim_to_invite(code, claim)["ok"] is True

    result = svc.activate({
        "code": code,
        "queryLink": "http://example.test/?openId=openid-test",
        "uids": ["010401"],
    }, "http://activate.example")
    assert result["ok"] is True, result

    # 已完成开通的 claim 不能再绑定第二个邀请码。
    assert svc.invites.verify_wecom_claim(claim) is None
    _, code2 = svc.invites.create_invite("第二个房东", "1m")
    second = svc.bind_wecom_claim_to_invite(code2, claim)
    assert second["ok"] is False
    assert second["error"] == "claim_invalid"


def test_failed_activation_does_not_consume_claim(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("失败重试房东", "1m")
    claim = svc.invites.wecom_claim_for("RetryWx", "失败重试房东")
    assert svc.bind_wecom_claim_to_invite(code, claim)["ok"] is True

    rec = svc.invites.find_by_code(code)
    started, err = svc.invites.begin_activation(code, "act-retry")
    assert err is None and started["id"] == rec["id"]
    svc.invites.fail_activation(rec["id"], "act-retry")

    payload = svc.invites.verify_wecom_claim(claim)
    assert payload is not None and payload["uid"] == "RetryWx"
    rec = svc.invites.find_by_code(code)
    assert rec["status"] == "unused"
    assert rec.get("pendingWecomClaimId")


def test_manage_link_command_lists_multiple_accounts(env):
    store, hub, svc = env
    rec1, _ = _activate_meter_invite(svc, "房东甲", "010401")
    rec2, _ = _activate_meter_invite(svc, "房东乙", "010402")
    _bind_notify_user(store, hub, rec1, "SameWx")
    _bind_notify_user(store, hub, rec2, "SameWx")

    result = svc.handle_wecom_inbound({
        "userId": "SameWx",
        "content": "电表管理",
        "msgId": "cmd-multi",
    }, "http://meter.example")

    assert result["ok"] is True, result
    assert result["accountCount"] == 2
    assert result["reply"].count("http://meter.example/m/") == 1
    assert "/m/manage?k=" not in result["reply"]
    assert result["reply"].count("账号待开通") == 2
    assert "1座401" in result["reply"]
    assert "1座402" in result["reply"]


def test_stopped_tenant_blocks_manage_command(env):
    store, hub, svc = env
    rec, _ = _activate_meter_invite(svc, "停用房东")
    _bind_notify_user(store, hub, rec, "StoppedWx")
    assert svc.set_invite_stopped(rec["id"], True)

    result = svc.handle_wecom_inbound({
        "userId": "StoppedWx",
        "content": "我的电表",
        "msgId": "cmd-stopped",
    }, "http://meter.example")

    assert result["ok"] is False
    assert result["error"] == "manage_revoked"
    assert result["matched"] is True
    assert "/m/manage?k=" not in result["reply"]
    assert "停用" in result["reply"]
    assert "联系管理员" in result["reply"]


def test_revoke_all_manage_links_invalidates_old_k_but_bot_keeps_fixed_url(env):
    store, hub, svc = env
    rec, activated = _activate_meter_invite(svc, "批量作废房东")
    _bind_notify_user(store, hub, rec, "RevokeAllWx")

    # 改造前签发的内部 k 令牌在批量作废后立即失效（manageVersion 递增）。
    old_token = activated["manageToken"]
    assert svc.invites.verify_manage_token(old_token) is not None
    summary = svc.revoke_all_manage_links()
    assert summary["ok"] is True and summary["revokedCount"] >= 1
    assert svc.invites.verify_manage_token(old_token) is None
    assert svc.require_manage(old_token)[2] is not None

    # 机器人不再下发 k，统一回复固定登录地址，因此批量作废不影响机器人引导。
    result = svc.handle_wecom_inbound({
        "userId": "RevokeAllWx",
        "content": "我的电表",
        "msgId": "cmd-revoke-all",
    }, "http://meter.example")
    assert result["ok"] is True, result
    assert result["accountCount"] == 1
    assert "http://meter.example/m/" in result["reply"]
    assert "/m/manage?k=" not in result["reply"]


def test_internal_inbound_route_dispatches_manage_command(env, monkeypatch):
    store, hub, svc = env
    rec, _ = _activate_meter_invite(svc, "路由测试房东")
    _bind_notify_user(store, hub, rec, "RouteWx")
    monkeypatch.setenv("WECOM_SETUP_TOKEN", "relay-token")

    handler = _JsonHandler("/api/meter-h5/internal/wecom/inbound", {
        "userId": "RouteWx",
        "content": "我的电表",
        "msgId": "route-cmd-1",
    }, svc)
    handler.headers["X-Setup-Token"] = "relay-token"

    assert mih.route_request(handler, "POST", "/api/meter-h5/internal/wecom/inbound") is True
    assert handler.status == 200
    assert handler.payload["ok"] is True
    assert "/m/" in handler.payload["reply"]
    assert "/m/manage?k=" not in handler.payload["reply"]


def test_manage_command_parser_keeps_bd_priority():
    assert mih.InviteStore.parse_bind_message("BD12345678") == "12345678"
    assert mih.InviteService.parse_manage_link_command(" 我的电表。") is True
    assert mih.InviteService.parse_manage_link_command("电表余额不足") is False


def test_internal_relay_token_compare(monkeypatch):
    monkeypatch.setenv("WECOM_SETUP_TOKEN", "secret-token")
    assert mih.valid_internal_relay_token("secret-token") is True
    assert mih.valid_internal_relay_token("bad") is False
    assert mih.valid_internal_relay_token("") is False


def test_service_expiry_stops_engine_but_keeps_data(tmp_path):
    now = 1_000_000.0
    assert mw.Engine.service_active({"service_expires_at": 0}, now) is True
    assert mw.Engine.service_active({"service_expires_at": now + 1}, now) is True
    assert mw.Engine.service_active({"service_expires_at": now - 1}, now) is False

    engine = mw.Engine(mw.Store(tmp_path))
    events = []
    engine.event_sink = lambda *args: events.append(args)
    tenant = {"enabled": True, "service_expires_at": now - 1, "meters": []}
    state = {}
    engine.run_tenant("expired-token", {}, tenant, state, False)
    engine.run_tenant("expired-token", {}, tenant, state, False)
    assert state["last_error"] == "service_expired"
    assert [e[1] for e in events if e[1] == "service_expired"] == ["service_expired"]


def test_service_period_reminders_are_deduplicated(tmp_path):
    engine = mw.Engine(mw.Store(tmp_path))

    class FakeHub:
        def __init__(self):
            self.calls = []

        def dispatch(self, user_token, module, event_type, title, body, **kwargs):
            self.calls.append((user_token, event_type, title, body, kwargs))
            return {"ok": True, "total": 1, "sent": 1}

    hub = FakeHub()
    engine.hub = hub
    tenant = {
        "enabled": True,
        "notify_user_token": "notify-token",
        "service_expires_at": mw.time.time() + 2 * 86400,
        "meters": [],
    }
    state = {}

    engine.run_tenant("reminder-token", {}, tenant, state, False)
    engine.run_tenant("reminder-token", {}, tenant, state, False)

    assert len(hub.calls) == 1
    assert hub.calls[0][1] == "service_expiring"
    assert state["service_reminders"]["d3"]

    tenant["service_expires_at"] = mw.time.time() - 60
    engine.run_tenant("reminder-token", {}, tenant, state, False)
    engine.run_tenant("reminder-token", {}, tenant, state, False)
    expired = [c for c in hub.calls if c[1] == "service_expired"]
    assert len(expired) == 1
    assert state["last_error"] == "service_expired"


def test_admin_rows_keep_recoverable_code_and_delete_regenerate(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("可复制邀请", "1m")
    invite_id = svc.invites.find_by_code(code)["id"]

    row = next(x for x in svc.admin_rows() if x["id"] == invite_id)
    assert row["inviteCode"] == code

    svc.invites.issue_bind_ticket(invite_id, "activate")
    updated, new_code = svc.invites.regenerate_code(invite_id)
    assert updated["status"] == "unused"
    assert svc.invites.latest_bind_ticket(updated, "activate")["status"] == "superseded"
    assert new_code and new_code != code
    assert svc.invites.find_by_code(code) is None
    assert svc.invites.find_by_code(new_code)["id"] == invite_id

    assert svc.invites.delete_invite(invite_id) is True
    assert svc.invites.get(invite_id) is None
    assert svc.invites.delete_invite(invite_id) is False


class _FakeMeterPlatform:
    def __init__(self, *args, **kwargs):
        self.bound = {"010401": "bind-010401"}
        self.unbound = []

    def index_open_id(self, open_id):
        assert open_id == "openid-test"
        return "wechat-1"

    def bind_meter(self, wechat_id, uid):
        assert wechat_id == "wechat-1"
        if uid in self.bound:
            return "already"
        self.bound[uid] = f"bind-{uid}"
        return "created"

    def fetch_binding_items(self, wechat_id):
        return [{"uid": uid, "bindId": bind_id} for uid, bind_id in self.bound.items()]

    def unbind_meter(self, wechat_id, bind_id, uid=""):
        assert bind_id == f"bind-{uid}"
        self.unbound.append(uid)
        self.bound.pop(uid, None)
        return "deleted"


def test_manage_real_platform_bind_and_unbind(env, monkeypatch):
    store, _, svc = env
    _, code = svc.invites.create_invite("增删电表", "1m")
    activated = svc.activate({
        "code": code,
        "queryLink": "http://example.test/?openId=openid-test",
        "uids": ["010401"],
    })
    assert activated["ok"] is True
    token = svc.invites.find_by_code(code)["tenantToken"]
    fake = _FakeMeterPlatform()
    monkeypatch.setattr(mih.mw, "MeterPlatformClient", lambda *a, **k: fake)

    added = svc.bind_platform_meter(token, "010403", "2342房")
    assert added["ok"] is True, added
    assert added["platform"] == "created"
    tenant = store.load_tenants()[token]
    assert {m["uid"]: m.get("room") for m in tenant["meters"]}["010403"] == "2342房"

    removed = svc.unbind_platform_meter(token, "010403")
    assert removed["ok"] is True, removed
    assert removed["platform"] == "deleted"
    assert fake.unbound == ["010403"]
    assert "010403" not in {m["uid"] for m in store.load_tenants()[token]["meters"]}


def test_admin_html_has_chinese_status_delete_and_copy_actions():
    handler = _HtmlHandler()
    assert mih._html(handler, mih.ADMIN_HTML) is True
    body = handler.wfile.getvalue().decode("utf-8")
    assert "待使用" in body and "已开通" in body and "已过期" in body
    assert "/delete" in body and "deleteInvite" in body
    assert "复制邀请链接" in body and "regenerateCode" in body
    assert "dThreshold" not in body and "dPollMode" not in body
    assert "dInterval" not in body and "dLowAlert" not in body
    # Python 普通三引号里的 \n 会变成真实换行并截断 JS 单引号字符串，曾导致整页按钮失效。
    assert "推送/投递记录会保留" in body
    assert "删除前服务端会自动备份" not in body


def test_manage_html_has_real_bind_unbind_actions():
    handler = _HtmlHandler()
    assert mih._html(handler, mih.MANAGE_HTML) is True
    body = handler.wfile.getvalue().decode("utf-8")
    assert "/manage/bind-meter" in body
    assert "/manage/unbind-meter" in body
    assert "删除并解绑" in body
    assert "仅停止轮询" in body
    assert "lowAlertEnabled" in body
    assert "meter-table" in body
    assert "搜索房号 / UID" in body
    assert "最后抄表时间" in body
    assert "filterMeters" in body
    assert "api('/api/meter-h5/manage/events',{})" in body
    assert "api('/api/meter-h5/manage/qr',{})" in body


def test_invite_html_lets_landlord_configure_low_alert():
    handler = _HtmlHandler()
    assert mih._html(handler, mih.INVITE_HTML) is True
    body = handler.wfile.getvalue().decode("utf-8")
    assert "lowAlertEnabled" in body
    assert "低电量提醒" in body


def test_manage_bd_message_saves_wecom_nickname_and_web_device(env, monkeypatch):
    store, hub, svc = env
    rec, _ = _activate_meter_invite(svc, "昵称房东")
    _ticket, raw = svc.invites.issue_bind_ticket(rec["id"], "manage", rec["manageVersion"])
    monkeypatch.setattr(hub, "test_wecom", lambda token: {"ok": True})

    result = svc.handle_wecom_inbound({
        "userId": "NickWx",
        "userName": "梁房东",
        "content": "BD" + raw,
        "msgId": "nick-msg-1",
    })

    assert result["ok"] is True, result
    token = rec["tenantToken"]
    tenant = store.load_tenants()[token]
    user = hub.store.get_user(tenant["notify_user_token"])
    assert user["wecom"]["nickname"] == "梁房东"
    assert tenant["device"] == "网页"
    assert tenant["username"] == "梁房东"


def test_admin_rows_and_manage_state_resolve_historical_wecom_name(env):
    store, hub, svc = env
    rec, _ = _activate_meter_invite(svc, "")
    notify_token = _bind_notify_user(store, hub, rec, "HistoryWx")
    hub.set_wecom(notify_token, {
        "enabled": True,
        "userId": "HistoryWx",
        "nickname": "AA米兰公馆房屋租赁梁涛",
        "modules": {"meter": True},
    })

    row = next(x for x in svc.admin_rows() if x["id"] == rec["id"])
    assert row["customerName"] == ""
    assert row["displayName"] == "AA米兰公馆房屋租赁梁涛"

    tenant = store.load_tenants()[rec["tenantToken"]]
    state = svc.public_manage_state(rec, tenant)
    assert state["displayName"] == "AA米兰公馆房屋租赁梁涛"
    assert state["customerName"] == "AA米兰公馆房屋租赁梁涛"


def test_activation_does_not_overwrite_auto_wecom_name_with_empty_remark(env):
    store, _, svc = env
    _, code = svc.invites.create_invite("", "1m")
    claim = svc.invites.wecom_claim_for("ClaimWx", "AA米兰公馆梁涛")
    bound = svc.bind_wecom_claim_to_invite(code, claim)
    assert bound["ok"] is True

    result = svc.activate({
        "code": code,
        "queryLink": "http://x/?openId=openid-test",
        "uids": ["010401"],
    }, "http://activate.example")

    assert result["ok"] is True, result
    rec = svc.invites.find_by_code(code)
    tenant = store.load_tenants()[rec["tenantToken"]]
    assert tenant["username"] == "AA米兰公馆梁涛"


def test_stop_invite_stops_tenant_polling(env):
    store, _, svc = env
    rec, _ = _activate_meter_invite(svc, "停用房东")
    token = rec["tenantToken"]
    assert store.load_tenants()[token]["enabled"] is True

    updated = svc.set_invite_stopped(rec["id"], True)
    assert updated["adminStopped"] is True
    tenant = store.load_tenants()[token]
    assert tenant["admin_stopped"] is True
    assert tenant["enabled"] is False

    svc.set_invite_stopped(rec["id"], False)
    tenant = store.load_tenants()[token]
    assert tenant["admin_stopped"] is False
    assert tenant["enabled"] is True


def test_delete_invite_cascade_removes_tenant_state_and_events(env):
    store, _, svc = env
    rec, _ = _activate_meter_invite(svc, "删除房东")
    token = rec["tenantToken"]
    svc.events.add(token, "poll_ok", True, 1, "测试事件")
    state_doc = store.load_state_doc()
    state_doc.setdefault("tenants", {})[token] = {"last_ok_at": 123}
    store.save_state_doc(state_doc)

    result = svc.delete_invite_cascade(rec["id"])

    assert result["ok"] is True, result
    assert result["removedTenant"] is True
    assert result["removedState"] is True
    assert result["removedEvents"] >= 1
    assert token not in store.load_tenants()
    assert token not in store.load_state_doc().get("tenants", {})
    assert svc.events.list(token) == []
    assert svc.invites.get(rec["id"]) is None
    assert result["deliveryRecordsKept"] is True
    assert "backup" not in result
    assert not (store.home / "delete-backups").exists()


def test_app_wecom_user_gets_app_only_reply_without_manage_link(env):
    _, hub, svc = env
    view, err = hub.provision_meter_tenant_user("app-tenant-token", "App用户")
    assert err is None and view
    with hub.store.lock:
        doc = hub.store.doc()
        doc["users"][view["token"]]["meterInviteOnly"] = False
        hub.store.save(doc)
    hub.set_wecom(view["token"], {
        "enabled": True,
        "userId": "AppWx",
        "modules": {"meter": True},
    })

    result = svc.handle_wecom_inbound({
        "userId": "AppWx",
        "content": "我的电表",
        "msgId": "app-cmd-1",
    })

    assert result["ok"] is True
    assert result.get("appOnly") is True
    assert "App" in result["reply"]
    assert "/m/manage?k=" not in result["reply"]


def test_wecom_direct_meter_query_uses_bound_tenant(env, monkeypatch):
    store, hub, svc = env
    rec, _ = _activate_meter_invite(svc, "直查房东", "010401")
    _bind_notify_user(store, hub, rec, "QueryWx")

    def fake_query(token, tenant, uid):
        assert uid == "010401"
        return {
            "ok": True,
            "uid": uid,
            "room": "1-401",
            "shengyu": 22.8,
            "threshold": 30,
            "reading": {"leiji": "100.2", "zhuangtai": "合闸", "shijian": "12-22 11:00"},
        }

    monkeypatch.setattr(svc, "_query_tenant_meter", fake_query)
    result = svc.handle_wecom_inbound({
        "userId": "QueryWx",
        "content": "直接查 010401",
        "msgId": "query-1",
    })

    assert result["ok"] is True, result
    assert "22.8 度" in result["reply"]
    assert "1-401" in result["reply"]


def test_wecom_direct_meter_query_requires_six_digit_uid(env):
    _, _, svc = env
    result = svc.query_meter_for_wecom("nobody", "直接查电表")
    assert result is not None
    assert "6 位电表户号" in result["reply"]


def test_unbound_wecom_meter_commands_use_same_access_reply(env):
    _, _, svc = env
    direct = svc.handle_wecom_inbound({
        "userId": "RemovedWx", "content": "直接查 011122", "msgId": "deny-1"})
    mine = svc.handle_wecom_inbound({
        "userId": "RemovedWx", "content": "我的电表", "msgId": "deny-2"})

    expected = mih.WECOM_ACCESS_DENIED_REPLY
    assert direct["reply"] == expected
    assert mine["reply"] == expected
    assert direct.get("accessRequired") is True
    assert mine.get("accessRequired") is True


def test_wecom_admin_ip_ban_command(env, tmp_path):
    _, hub, svc = env
    hub.store.save({"users": {
        "admin-token": {"role": "admin", "wecom": {"userId": "WcAdmin"}},
    }})
    svc.ipban = ip_ban.IpBanStore(
        tmp_path,
        geo_fetcher=lambda ip: {"ok": True, "location": "测试归属地"},
        ssh_peers_provider=set,
        local_ips_provider=set,
    )

    result = svc.handle_wecom_inbound({
        "userId": "WcAdmin",
        "content": "封IP 43.153.27.88",
        "msgId": "ban-1",
    })
    assert result["ok"] is True
    assert "IP 封禁成功" in result["reply"]
    assert svc.ipban.overview()["counts"]["active"] == 1

    listed = svc.handle_wecom_inbound({
        "userId": "WcAdmin",
        "content": "封禁列表",
        "msgId": "list-1",
    })
    assert "43.153.27.88" in listed["reply"]

    unbanned = svc.handle_wecom_inbound({
        "userId": "WcAdmin",
        "content": "解封 43.153.27.88",
        "msgId": "unban-1",
    })
    assert "解除封禁成功" in unbanned["reply"]


def test_wecom_non_admin_ip_ban_command_is_ignored(env, tmp_path):
    _, hub, svc = env
    hub.store.save({"users": {
        "user-token": {"role": "user", "wecom": {"userId": "WcUser"}},
    }})
    svc.ipban = ip_ban.IpBanStore(
        tmp_path,
        geo_fetcher=lambda ip: {"ok": True, "location": "测试归属地"},
        ssh_peers_provider=set,
        local_ips_provider=set,
    )

    result = svc.handle_wecom_inbound({
        "userId": "WcUser",
        "content": "封 43.153.27.88",
        "msgId": "ban-user-1",
    })
    assert result.get("ignored") is True
    assert svc.ipban.overview()["counts"]["active"] == 0


class _FakePullDiary:
    def __init__(self, rows):
        self._rows = list(rows)
        self.calls = 0

    def recent(self, limit=10):
        self.calls += 1
        return list(self._rows[-int(limit):])


def _bind_wecom_admin(hub, user_id="WcAdmin", role="admin"):
    hub.store.save({"users": {
        "admin-token": {"role": role, "wecom": {"userId": user_id}},
    }})


def test_wecom_admin_online_check_returns_last_ten_ascending(env):
    _, hub, svc = env
    _bind_wecom_admin(hub)
    rows = [{"ts": f"2026-12-31 15:46:{sec:02d}"} for sec in range(12)]
    diary = _FakePullDiary(rows)
    hub.robot_queue = SimpleNamespace(pull_diary=diary)

    result = svc.handle_wecom_inbound({
        "userId": "WcAdmin",
        "content": "查在线",
        "msgId": "oc-1",
    })
    assert result["ok"] is True
    assert result["command"] == "online_check"
    lines = result["reply"].splitlines()
    assert lines[0] == "【查在线】最近10次握手时间（升序）"
    assert lines[1:11] == [f"2026-12-31 15:46:{sec:02d}" for sec in range(2, 12)]
    assert lines[-1].startswith("查询时间：")
    assert diary.calls == 1
    # 回复不得携带 IP / wxid / 群 ID 等隐私字段
    assert "ip" not in result["reply"].lower()

    alias = svc.handle_wecom_inbound({
        "userId": "WcAdmin",
        "content": "握手记录",
        "msgId": "oc-2",
    })
    assert alias["ok"] is True
    assert alias["command"] == "online_check"
    assert "2026-12-31 15:46:02" in alias["reply"]


def test_wecom_admin_online_check_empty_diary(env):
    _, hub, svc = env
    _bind_wecom_admin(hub)
    # 未挂载 robot_queue / pull_diary（如服务刚重启且尚无握手）也要友好回复
    result = svc.handle_wecom_inbound({
        "userId": "WcAdmin",
        "content": "在线",
        "msgId": "oc-empty",
    })
    assert result["ok"] is True
    assert result["command"] == "online_check"
    assert "暂无握手记录" in result["reply"]
    assert result["reply"].splitlines()[-1].startswith("查询时间：")


def test_wecom_non_admin_online_check_is_ignored_without_reading_diary(env):
    _, hub, svc = env
    _bind_wecom_admin(hub, user_id="WcUser", role="user")

    class _BoomDiary:
        def recent(self, limit=10):
            raise AssertionError("非管理员不得读取握手流水")

    hub.robot_queue = SimpleNamespace(pull_diary=_BoomDiary())
    result = svc.handle_wecom_inbound({
        "userId": "WcUser",
        "content": "查在线",
        "msgId": "oc-u",
    })
    assert result.get("ignored") is True
    assert result.get("reply") == ""


def test_wecom_online_check_can_be_disabled_in_command_store(env):
    _, hub, svc = env
    _bind_wecom_admin(hub)
    svc.wecom_commands.save({"commands": {
        "online_check": {"enabled": False,
                         "aliases": ["查在线", "在线", "握手记录"]},
    }})
    result = svc.handle_wecom_inbound({
        "userId": "WcAdmin",
        "content": "查在线",
        "msgId": "oc-off",
    })
    assert result.get("ignored") is True
    assert "【查在线】" not in result.get("reply", "")
    # 后台指令配置里仍能看到该指令定义，只是默认停用态可由配置关闭
    row = next(c for c in svc.wecom_commands.overview()["commands"]
               if c["id"] == "online_check")
    assert row["enabled"] is False
    assert row["defaultAliases"] == ["查在线", "在线", "握手记录"]


# ---------------- 注册制账号体系（固定 /m/ 地址 + 手机号登录，v1.4） ----------------

def _post_json(svc, path, body, *, cookie="", admin_cookie=""):
    h = _JsonHandler(path, body, svc, cookie=cookie, method="POST",
                     admin_cookie=admin_cookie)
    assert mih.route_request(h, "POST", path) is True
    return h


def _get_json(svc, path, *, cookie="", admin_cookie="", raw_path=None):
    h = _JsonHandler(raw_path or path, None, svc, cookie=cookie, method="GET",
                     admin_cookie=admin_cookie)
    assert mih.route_request(h, "GET", path) is True
    return h


class _FakeAdminAuth:
    def verify(self, cookie):
        return "admin" if cookie == "admin-session" else None


def _admin_call(svc, method, path, body=None):
    h = _JsonHandler(path, body, svc, method=method, admin_cookie="admin-session")
    h.ctx.admin = SimpleNamespace(auth=_FakeAdminAuth())
    assert mih.route_request(h, method, path) is True
    return h


def test_register_then_activate_then_manage_state(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("自助开通房东", "1m")

    reg = _post_json(svc, "/api/meter-h5/auth/register",
                     {"code": code, "phone": "13800000001", "password": "Pass1234"})
    assert reg.status == 200, reg.payload
    assert reg.payload["ok"] is True
    assert reg.payload["account"]["phoneMasked"] == "138****0001"
    assert "13800000001" not in str(reg.payload)
    cookie = _cookie_from_set_cookie(reg.set_cookie)
    assert cookie.startswith("meter_session=")

    me = _get_json(svc, "/api/meter-h5/auth/me", cookie=cookie)
    assert me.status == 200
    assert me.payload["account"]["phoneMasked"] == "138****0001"

    act = _post_json(svc, "/api/meter-h5/activate", {
        "code": code,
        "queryLink": "http://x/?openId=openid-test",
        "uids": ["010401"],
    }, cookie=cookie)
    assert act.status == 200, act.payload
    assert act.payload["ok"] is True
    assert "manageUrl" not in act.payload
    assert "manageToken" not in act.payload
    assert act.payload["redirect"] == "/m/manage"

    rec = svc.invites.find_by_code(code)
    state = _get_json(
        svc, "/api/meter-h5/manage/state", cookie=cookie,
        raw_path="/api/meter-h5/manage/state?inviteId=" + rec["id"])
    assert state.status == 200, state.payload

    anon = _get_json(
        svc, "/api/meter-h5/manage/state",
        raw_path="/api/meter-h5/manage/state?inviteId=" + rec["id"])
    assert anon.status == 401


def test_login_success_and_bad_password(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("登录房东", "1m")
    _post_json(svc, "/api/meter-h5/auth/register",
               {"code": code, "phone": "13800000002", "password": "Pass1234"})

    bad = _post_json(svc, "/api/meter-h5/auth/login",
                     {"phone": "13800000002", "password": "wrong-pass"})
    assert bad.status == 401
    assert bad.payload["error"] == "invalid_credentials"
    assert not bad.set_cookie

    ok = _post_json(svc, "/api/meter-h5/auth/login",
                    {"phone": "13800000002", "password": "Pass1234"})
    assert ok.status == 200 and ok.set_cookie


def test_register_validation_and_duplicate_phone(env):
    _, _, svc = env
    _, code = svc.invites.create_invite("校验甲", "1m")

    bad_phone = _post_json(svc, "/api/meter-h5/auth/register",
                           {"code": code, "phone": "123", "password": "Pass1234"})
    assert bad_phone.status == 400 and bad_phone.payload["error"] == "invalid_phone"

    weak = _post_json(svc, "/api/meter-h5/auth/register",
                      {"code": code, "phone": "13800000021", "password": "123"})
    assert weak.status == 400 and weak.payload["error"] == "invalid_password"

    ok = _post_json(svc, "/api/meter-h5/auth/register",
                    {"code": code, "phone": "13800000021", "password": "Pass1234"})
    assert ok.status == 200

    _, code2 = svc.invites.create_invite("校验乙", "1m")
    dup = _post_json(svc, "/api/meter-h5/auth/register",
                     {"code": code2, "phone": "13800000021", "password": "Pass1234"})
    assert dup.status == 400 and dup.payload["error"] == "phone_exists"

    # 已开通（consumed）邀请码不能再自助注册，老租户由管理员在后台补号。
    _, code3 = svc.invites.create_invite("校验丙", "1m")
    svc.activate({"code": code3, "queryLink": "http://x/?openId=openid-test",
                   "uids": ["010401"]})
    used = _post_json(svc, "/api/meter-h5/auth/register",
                      {"code": code3, "phone": "13800000031", "password": "Pass1234"})
    assert used.status == 400 and used.payload["error"] == "consumed"


def test_manage_state_blocks_cross_tenant_invite(env):
    _, _, svc = env
    rec1, _ = _activate_meter_invite(svc, "房东甲", "010401")
    rec2, _ = _activate_meter_invite(svc, "房东乙", "010402")
    cookie, _ = _account_cookie(svc, rec1["id"], phone="13800000041")

    cross = _get_json(
        svc, "/api/meter-h5/manage/state", cookie=cookie,
        raw_path="/api/meter-h5/manage/state?inviteId=" + rec2["id"])
    assert cross.status == 403 and cross.payload["error"] == "forbidden"

    own = _get_json(
        svc, "/api/meter-h5/manage/state", cookie=cookie,
        raw_path="/api/meter-h5/manage/state?inviteId=" + rec1["id"])
    assert own.status == 200


def test_logout_destroys_session(env):
    _, _, svc = env
    rec, _ = _activate_meter_invite(svc, "登出房东")
    cookie, _ = _account_cookie(svc, rec["id"], phone="13800000051")

    out = _post_json(svc, "/api/meter-h5/auth/logout", {}, cookie=cookie)
    assert out.status == 200 and "Max-Age=0" in (out.set_cookie or "")

    me = _get_json(svc, "/api/meter-h5/auth/me", cookie=cookie)
    assert me.status == 401


def test_disabled_account_session_rejected(env):
    _, _, svc = env
    rec, acct = _activate_meter_invite(svc, "停用账号房东")
    cookie, account = _account_cookie(svc, rec["id"], phone="13800000061")
    svc.accounts.admin_set_status(account["id"], "disabled")
    me = _get_json(svc, "/api/meter-h5/auth/me", cookie=cookie)
    assert me.status == 401


def test_change_password_keeps_current_session_and_kicks_others(env):
    _, _, svc = env
    rec, acct = _activate_meter_invite(svc, "改密房东")
    cookie, account = _account_cookie(svc, rec["id"], phone="13800000071")
    sid_a = cookie.split("=", 1)[1]
    sid_b = svc.accounts.create_session(account["id"], "127.0.0.1")

    changed = _post_json(svc, "/api/meter-h5/auth/change-password",
                         {"oldPassword": "Pass1234", "newPassword": "NewPass5678"},
                         cookie=cookie)
    assert changed.status == 200, changed.payload

    me_a = _get_json(svc, "/api/meter-h5/auth/me", cookie="meter_session=" + sid_a)
    assert me_a.status == 200
    me_b = _get_json(svc, "/api/meter-h5/auth/me", cookie="meter_session=" + sid_b)
    assert me_b.status == 401


def test_account_login_lockout_after_failures(env):
    _, _, svc = env
    svc.accounts.create_account("13800000081", "Pass1234")
    for _ in range(8):
        _a, err, _sid = svc.accounts.verify_login("13800000081", "wrong-pass", "1.2.3.4")
        assert err == "invalid_credentials"
    _a, err, sid = svc.accounts.verify_login("13800000081", "Pass1234", "1.2.3.4")
    assert err == "locked" and sid is None


def test_admin_account_crud_and_revoke_all(env):
    _, _, svc = env
    rec, _ = _activate_meter_invite(svc, "后台开号房东")

    noauth = _get_json(svc, "/admin/api/meter-invites/accounts")
    assert noauth.status == 401

    lst = _admin_call(svc, "GET", "/admin/api/meter-invites/accounts")
    assert lst.status == 200 and lst.payload["accounts"] == []

    created = _admin_call(svc, "POST", "/admin/api/meter-invites/account-create",
                           {"inviteId": rec["id"], "phone": "13700000001"})
    assert created.status == 200, created.payload
    account = created.payload["account"]
    assert account["phone"] == "13700000001"
    temp_pw = created.payload["initialPassword"]
    assert temp_pw and mih.macc.validate_password(temp_pw) is None

    dup = _admin_call(svc, "POST", "/admin/api/meter-invites/account-create",
                      {"inviteId": rec["id"], "phone": "13700000009"})
    assert dup.status == 409 and dup.payload["error"] == "already_bound"

    lst2 = _admin_call(svc, "GET", "/admin/api/meter-invites/accounts")
    assert len(lst2.payload["accounts"]) == 1
    assert lst2.payload["accounts"][0]["details"][0]["inviteId"] == rec["id"]

    phone = _admin_call(svc, "POST", "/admin/api/meter-invites/account-set-phone",
                        {"accountId": account["id"], "phone": "13700000002"})
    assert phone.status == 200 and phone.payload["account"]["phone"] == "13700000002"

    disabled = _admin_call(svc, "POST", "/admin/api/meter-invites/account-set-status",
                           {"accountId": account["id"], "status": "disabled"})
    assert disabled.status == 200 and disabled.payload["account"]["status"] == "disabled"

    reset = _admin_call(svc, "POST", "/admin/api/meter-invites/account-reset-password",
                        {"accountId": account["id"]})
    assert reset.status == 200 and reset.payload["temporaryPassword"]
    assert mih.macc.validate_password(reset.payload["temporaryPassword"]) is None

    revoked = _admin_call(svc, "POST", "/admin/api/meter-invites/revoke-all-links", {})
    assert revoked.status == 200 and revoked.payload["revokedCount"] >= 1

    deleted = _admin_call(svc, "POST", "/admin/api/meter-invites/account-delete",
                          {"accountId": account["id"]})
    assert deleted.status == 200 and deleted.payload["ok"] is True
    lst3 = _admin_call(svc, "GET", "/admin/api/meter-invites/accounts")
    assert lst3.payload["accounts"] == []


def test_legacy_tenant_without_invite_syncs_and_can_open_account(env):
    store, _, svc = env
    # 早期直接写入 tenants.json 的租户：没有 invite 记录、没有 inviteId。
    ttoken = "l" * 48
    store.save_tenants({ttoken: {
        "enabled": True,
        "username": "meter_legacy01",
        "created_at": "2026-11-30T02:29:10+08:00",
        "meters": [{"uid": "010401", "room": "1006"},
                   {"uid": "010402", "room": "1008"}],
        "settings": {},
    }})
    assert svc.admin_rows() == []

    sync = svc.sync_tenant_invites(operator="test")
    assert sync["ok"] is True and sync["added"] == 1 and sync["skipped"] == 0
    assert sync["addedRows"][0]["meterCount"] == 2
    inv = svc.invites.list_raw_admin()[0]
    assert inv["status"] == "consumed"
    assert inv["tenantToken"] == ttoken
    assert inv.get("legacy") is True
    assert inv["manageVersion"] == 1 and inv["manageRevoked"] is False
    assert inv["customerName"]

    # 幂等：第二次不重复补建，计入 skipped。
    again = svc.sync_tenant_invites()
    assert again["added"] == 0 and again["skipped"] == 1
    assert len(svc.invites.list_raw_admin()) == 1

    rows = svc.admin_rows()
    assert len(rows) == 1 and rows[0]["id"] == inv["id"]
    assert rows[0]["legacy"] is True and rows[0]["meterCount"] == 2

    # 管理员为存量租户开号（留空密码走随机，仅回显一次）。
    created, err = svc.admin_create_account(inv["id"], "13800000077", "")
    assert err is None and created["initialPassword"]
    assert mih.macc.validate_password(created["initialPassword"]) is None

    account = svc.accounts.find_by_phone("13800000077")
    rec, tenant, got_tt, terr = svc.resolve_account_tenant(account, inv["id"])
    assert terr is None and got_tt == ttoken and rec["id"] == inv["id"]
    me = svc.account_me(account)
    assert me["tenantCount"] == 1 and me["tenants"][0]["inviteId"] == inv["id"]
    state = svc.public_manage_state(rec, tenant, {})
    assert state["ok"] is True and len(state["meters"]) == 2

    # HTTP：未登录不能触发同步；管理员 POST 显式同步幂等。
    noauth = _post_json(svc, "/admin/api/meter-invites/sync-tenant-invites", {})
    assert noauth.status == 401
    http_sync = _admin_call(svc, "POST", "/admin/api/meter-invites/sync-tenant-invites", {})
    assert http_sync.status == 200 and http_sync.payload["added"] == 0

    # HTTP：管理员 GET 邀请列表会自动补建新加的裸租户。
    ttoken2 = "m" * 48
    tenants = store.load_tenants()
    tenants[ttoken2] = {"enabled": True, "username": "meter_legacy02",
                        "meters": [{"uid": "010403", "room": "2001"}], "settings": {}}
    store.save_tenants(tenants)
    lst = _admin_call(svc, "GET", "/admin/api/meter-invites")
    assert lst.status == 200 and len(lst.payload["invites"]) == 2
    assert {x["legacy"] for x in lst.payload["invites"]} == {True}

    # 房东账号会话拉 manage/state 成功（会话内记住当前 inviteId）。
    sid = svc.accounts.create_session(account["id"], "127.0.0.1")
    svc.accounts.update_session(sid, currentInviteId=inv["id"])
    cookie = "meter_session=" + sid
    st = _get_json(svc, "/api/meter-h5/manage/state", cookie=cookie)
    assert st.status == 200, st.payload
    assert st.payload["ok"] is True


def test_sync_skips_tenant_with_existing_invite(env):
    _, _, svc = env
    rec, _ = _activate_meter_invite(svc, "正常开通房东")
    res = svc.sync_tenant_invites()
    assert res["added"] == 0 and res["skipped"] == 1
    assert len(svc.invites.list_raw_admin()) == 1
    assert svc.invites.get(rec["id"]).get("legacy") is None


def test_account_templates_and_fixed_login_entry():
    assert "/api/meter-h5/auth/login" in mih.LOGIN_HTML
    assert 'id="phone"' in mih.LOGIN_HTML and 'id="password"' in mih.LOGIN_HTML
    assert "/api/meter-h5/auth/register" in mih.INVITE_HTML
    assert 'id="stepReg"' in mih.INVITE_HTML and "registerAccount" in mih.INVITE_HTML
    assert "searchParams.get('k')" not in mih.MANAGE_HTML
    assert "/api/meter-h5/auth/me" in mih.MANAGE_HTML
    assert 'id="tenantSwitch"' in mih.MANAGE_HTML
    assert "loadAccounts" in mih.ADMIN_HTML
    assert "/admin/api/meter-invites/account-create" in mih.ADMIN_HTML
    assert "/admin/api/meter-invites/revoke-all-links" in mih.ADMIN_HTML

    h = _HtmlHandler()
    h.path = "/m/"
    assert mih.route_request(h, "GET", "/m/") is True
    assert h.status == 200 and b"auth/login" in h.wfile.getvalue()

    m = _HtmlHandler()
    m.path = "/m/manage"
    assert mih.route_request(m, "GET", "/m/manage") is True
    assert m.status == 200 and b"searchParams.get('k')" not in m.wfile.getvalue()


def test_bind_code_http_ignores_k_and_requires_session_for_manage(env):
    _, _, svc = env
    rec, activated = _activate_meter_invite(svc, "绑定房东")
    cookie, _ = _account_cookie(svc, rec["id"], phone="13800000091")
    valid_k = activated["manageToken"]

    # 旧 k 无会话：管理页绑定/授权接口一律 401，外部 k 被彻底忽略。
    anon_create = _post_json(svc, "/api/meter-h5/bind-code/create", {"k": valid_k})
    assert anon_create.status == 401
    anon_state = _post_json(svc, "/api/meter-h5/bind-code/state", {"k": valid_k})
    assert anon_state.status == 401
    anon_oauth = _post_json(svc, "/api/meter-h5/wecom/oauth-start", {"k": valid_k})
    assert anon_oauth.status == 401

    # 登录会话：管理页绑定正常签发 manage 用途绑定码。
    ok = _post_json(svc, "/api/meter-h5/bind-code/create", {}, cookie=cookie)
    assert ok.status == 200, ok.payload
    assert ok.payload["ok"] is True and ok.payload["purpose"] == "manage"

    # 开通前邀请码 code 匿名仍可走 activate 绑定（邀请码本身是凭证，不是被废弃的 k）。
    _, code = svc.invites.create_invite("开通前绑定", "1m")
    pre = _post_json(svc, "/api/meter-h5/bind-code/create", {"code": code})
    assert pre.status == 200, pre.payload
    assert pre.payload["purpose"] == "activate"
