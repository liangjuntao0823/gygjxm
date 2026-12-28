#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ip_ban  # noqa: E402
import security_watch  # noqa: E402


@pytest.fixture()
def store(tmp_path):
    return ip_ban.IpBanStore(
        tmp_path,
        geo_fetcher=lambda ip: {
            "ok": True,
            "location": "测试地 · 测试运营商",
            "country": "测试国",
            "region": "测试省",
            "city": "测试市",
            "isp": "测试运营商",
        },
        ssh_peers_provider=set,
        local_ips_provider=set,
    )


def test_manual_ban_unban_and_protection(store, tmp_path):
    result = store.ban("43.153.27.239", actor="涛", reason="爆破测试")
    assert result["ok"] is True
    record = result["record"]
    assert record["status"] == "active"
    assert record["location"] == "测试地 · 测试运营商"
    assert record["durationLabel"] == "7 天"

    overview = store.overview()
    assert overview["counts"]["active"] == 1
    assert overview["bans"][0]["ip"] == "43.153.27.239"
    assert (tmp_path / "ip_ban.sync").exists()

    unban = store.unban("43.153.27.239", actor="涛")
    assert unban["ok"] is True
    assert store.overview()["counts"]["active"] == 0
    assert store.overview()["bans"][0]["status"] == "revoked"

    private = store.ban("192.168.1.10")
    assert private["ok"] is False
    assert private["error"] == "private_network"


def test_ipv6_is_rejected_until_ip6tables_backend_exists(store):
    result = store.ban("2001:db8::1", actor="涛")
    assert result["ok"] is False
    assert result["error"] == "ipv6_unsupported"
    assert store.overview()["counts"]["total"] == 0


def test_root_write_restores_state_file_owner(store, monkeypatch):
    chowns = []
    monkeypatch.setattr(ip_ban.os, "geteuid", lambda: 0)
    monkeypatch.setattr(ip_ban.os, "chown",
                        lambda path, uid, gid: chowns.append((Path(path), uid, gid)))
    store.ban("43.153.27.239", actor="涛")
    assert any(path == store.path for path, _uid, _gid in chowns)


def test_current_ssh_session_is_protected(store):
    store._ssh_peers_provider = lambda: {"43.153.27.240"}
    result = store.ban("43.153.27.240", actor="涛")
    assert result["ok"] is False
    assert result["error"] == "established_ssh_session"


def test_whitelist_can_protect_public_ip(store):
    saved = store.save_config({"whitelist": ["8.8.4.4", "8.8.4.0/24"]})
    assert saved["ok"] is True
    result = store.ban("8.8.4.4", actor="涛")
    assert result["ok"] is False
    assert result["error"] == "whitelist"


def test_auto_rule_dedupes_invalid_user_and_failed_password_same_connection(store):
    state = security_watch.default_state()
    base = time.time()
    lines = []
    for i in range(10):
        port = 30000 + i
        lines.append(
            f"Dec 28 04:45:18 host sshd[{1000 + i}]: Invalid user root from 43.153.27.239 port {port}"
        )
        lines.append(
            f"Dec 28 04:45:18 host sshd[{1000 + i}]: Failed password for invalid user root "
            f"from 43.153.27.239 port {port} ssh2"
        )

    events = security_watch.process_auth_lines(lines, state, base)
    assert any(e["event"] == "ssh_bruteforce" for e in events)
    assert state["windows"]["ssh_attempts"]["43.153.27.239"]
    assert len(state["windows"]["ssh_attempts"]["43.153.27.239"]) == 10

    created = store.evaluate_ssh(state, base)
    assert len(created) == 1
    assert created[0]["ip"] == "43.153.27.239"
    assert created[0]["source"] == "auto"
    assert created[0]["ruleId"] == "burst_10m"
    assert created[0]["hitCount"] == 10


def test_root_user_rule_counts_only_within_window(store):
    store.save_config({"rules": [
        {"id": "burst_10m", "enabled": False},
        {"id": "burst_60m", "enabled": False},
        {"id": "root_ubuntu_60m", "enabled": True},
    ]})
    state = security_watch.default_state()
    state["windows"].setdefault("ssh_user_attempts", {})
    base = time.time()
    ip = "43.159.51.254"
    state["windows"]["ssh_user_attempts"][f"{ip}|root"] = [
        base - 3500 + i * 10 for i in range(5)
    ]

    created = store.evaluate_ssh(state, base)
    assert len(created) == 1
    assert created[0]["ruleId"] == "root_ubuntu_60m"
    assert created[0]["hitCount"] == 5


def test_auto_rule_skips_protected_ssh_peer(store):
    store._ssh_peers_provider = lambda: {"43.153.27.239"}
    state = security_watch.default_state()
    base = time.time()
    for i in range(12):
        security_watch.process_auth_lines([
            f"Dec 28 04:45:18 host sshd[{i}]: Failed password for root from "
            f"43.153.27.239 port {40000 + i} ssh2"
        ], state, base)
    assert store.evaluate_ssh(state, base) == []


def test_iptables_backend_uses_independent_chain_and_idempotent_rules():
    calls = []

    class FakeProc:
        def __init__(self, code=0, stdout="", stderr=""):
            self.returncode = code
            self.stdout = stdout
            self.stderr = stderr

    def runner(args, **kwargs):
        calls.append(args)
        if args[1:3] == ["-C", "INPUT"]:
            return FakeProc(0)
        if args[1:3] == ["-N", ip_ban.FIREWALL_CHAIN]:
            return FakeProc(0)
        if args[1] == "-C" and ip_ban.FIREWALL_CHAIN in args:
            return FakeProc(1, stderr="Bad rule (does a matching rule exist in that chain?).")
        if args[1] == "-S":
            return FakeProc(0, stdout="-P GONGYU_IP_BAN ACCEPT\n")
        return FakeProc(0)

    backend = ip_ban.IptablesBackend(runner=runner)
    result = backend.reconcile([
        {"id": "b1", "ip": "43.153.27.239", "scope": "all", "status": "active"},
        {"id": "b2", "ip": "43.159.51.254", "scope": "all", "status": "revoked"},
    ])
    assert result["ok"] is True
    assert result["applied"] == 1
    assert result["removed"] == 1
    assert any(args[1:4] == ["-A", ip_ban.FIREWALL_CHAIN, "-s"] for args in calls)
    assert any(args[1] == "-D" and "43.159.51.254/32" in args for args in calls)
    assert not any("YJ-FIREWALL-INPUT" in " ".join(args) for args in calls)


def test_security_run_once_adds_location_and_auto_ban_event(tmp_path):
    store = ip_ban.IpBanStore(
        tmp_path,
        geo_fetcher=lambda ip: {"ok": True, "location": "新加坡 · 腾讯云", "isp": "Tencent"},
        ssh_peers_provider=set,
        local_ips_provider=set,
    )
    log_path = tmp_path / "auth.log"
    lines = []
    base = time.time()
    for i in range(10):
        lines.append(
            f"Dec 28 07:42:12 host sshd[{1000 + i}]: Failed password for root from "
            f"43.159.51.254 port {50000 + i} ssh2"
        )
    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    events = security_watch.run_once(
        tmp_path,
        hub=None,
        now=base,
        sources={"auth": log_path, "nginx": tmp_path / "missing-nginx.log"},
        ipban=store,
    )
    ban_events = [e for e in events if e["event"] == "ssh_auto_banned"]
    assert len(ban_events) == 1
    assert ban_events[0]["location"] == "新加坡 · 腾讯云"
    assert ban_events[0]["banStatus"]
    assert (tmp_path / "ip_bans.json").exists()
