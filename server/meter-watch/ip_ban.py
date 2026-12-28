#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""IP 封禁名单、自动规则、归属地查询和防火墙后端。

设计要点：
- ip_bans.json 是唯一业务状态文件，保存在 /opt/meter-watch，不提交 Git；
- 普通 Web 服务只读写 JSON；真正的 iptables 规则由 root 助手 / systemd 同步，
  以兼容 meter-watch.service 的 NoNewPrivileges=true；
- 内网、本机地址、白名单、当前已建立的 SSH 会话默认受保护，防止误封导致失联；
- 防火墙规则使用独立 GONGYU_IP_BAN 链，不触碰云镜已有的 YJ-FIREWALL-INPUT。
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

BAN_FILE_NAME = "ip_bans.json"
LOCK_FILE_NAME = ".ip_bans.lock"
SYNC_TRIGGER_FILE_NAME = "ip_ban.sync"
FIREWALL_CHAIN = "GONGYU_IP_BAN"
GEO_CACHE_SECONDS = 30 * 24 * 3600
EVENT_LIMIT = 200
BAN_LIST_LIMIT = 300

CN_TZ = timezone(timedelta(hours=8))

PROTECTED_NETWORKS = [
    "127.0.0.0/8",
    "::1/128",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
    "100.64.0.0/10",
    "fc00::/7",
    "fe80::/10",
]

DEFAULT_RULES = [
    {
        "id": "burst_10m",
        "name": "10 分钟爆破",
        "enabled": True,
        "windowSeconds": 600,
        "threshold": 10,
        "scope": "all",
        "users": [],
        "description": "10 分钟内同一来源出现至少 10 次独立失败连接/密码尝试。",
    },
    {
        "id": "burst_60m",
        "name": "60 分钟持续爆破",
        "enabled": True,
        "windowSeconds": 3600,
        "threshold": 15,
        "scope": "all",
        "users": [],
        "description": "60 分钟内同一来源出现至少 15 次独立失败连接/密码尝试。",
    },
    {
        "id": "root_ubuntu_60m",
        "name": "root/ubuntu 定向爆破",
        "enabled": True,
        "windowSeconds": 3600,
        "threshold": 5,
        "scope": "all",
        "users": ["root", "ubuntu"],
        "description": "60 分钟内针对 root 或 ubuntu 账号的独立失败尝试达到 5 次。",
    },
]

DEFAULT_CONFIG: dict[str, Any] = {
    "autoBlockEnabled": True,
    "defaultDurationMinutes": 7 * 24 * 60,
    "geoEnabled": True,
    "protectEstablishedSsh": True,
    "whitelist": [],
    "rules": DEFAULT_RULES,
}

DURATION_CHOICES = [
    {"value": 60, "label": "1 小时"},
    {"value": 24 * 60, "label": "24 小时"},
    {"value": 7 * 24 * 60, "label": "7 天"},
    {"value": 30 * 24 * 60, "label": "30 天"},
    {"value": 0, "label": "永久"},
]

_IP_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$|^[0-9a-fA-F:]+$")
_DURATION_RE = re.compile(r"^\s*(\d+)\s*(分钟|分|m|小时|时|h|天|日|d|周|星期|w)?\s*$", re.IGNORECASE)


def now_ts() -> float:
    return time.time()


def fmt_ts(ts: float | int | None) -> str:
    if ts is None:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=CN_TZ).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return ""


def normalize_ip(value: Any) -> str:
    text = str(value or "").strip().strip("[]")
    if not text or not _IP_RE.match(text):
        raise ValueError("invalid_ip")
    try:
        return str(ipaddress.ip_address(text))
    except ValueError as exc:
        raise ValueError("invalid_ip") from exc


def is_public_ip(value: Any) -> bool:
    try:
        addr = ipaddress.ip_address(normalize_ip(value))
    except ValueError:
        return False
    return not (
        addr.is_loopback
        or addr.is_private
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_unspecified
        or addr.is_reserved
    )


def is_ipv4(value: Any) -> bool:
    try:
        return ipaddress.ip_address(normalize_ip(value)).version == 4
    except ValueError:
        return False


def parse_duration_text(text: Any, default_minutes: int = 7 * 24 * 60) -> int:
    raw = str(text or "").strip().lower()
    if not raw:
        return int(default_minutes)
    if raw in ("永久", "永久封禁", "forever", "permanent", "0"):
        return 0
    match = _DURATION_RE.match(raw)
    if not match:
        raise ValueError("invalid_duration")
    number = int(match.group(1))
    unit = (match.group(2) or "分钟").lower()
    if unit in ("分钟", "分", "m"):
        minutes = number
    elif unit in ("小时", "时", "h"):
        minutes = number * 60
    elif unit in ("天", "日", "d"):
        minutes = number * 24 * 60
    elif unit in ("周", "星期", "w"):
        minutes = number * 7 * 24 * 60
    else:
        minutes = number
    if minutes < 1:
        raise ValueError("invalid_duration")
    return max(1, min(365 * 24 * 60, minutes))


def normalize_duration_minutes(value: Any, default_minutes: int = 7 * 24 * 60) -> int:
    if value is None or value == "":
        return int(default_minutes)
    if isinstance(value, str):
        text = value.strip()
        if text in ("0", "永久", "永久封禁", "forever", "permanent"):
            return 0
        try:
            return parse_duration_text(text, default_minutes)
        except ValueError:
            try:
                value = int(float(text))
            except ValueError as exc:
                raise ValueError("invalid_duration") from exc
    try:
        minutes = int(float(value))
    except (TypeError, ValueError) as exc:
        raise ValueError("invalid_duration") from exc
    if minutes == 0:
        return 0
    return max(1, min(365 * 24 * 60, minutes))


def duration_label(minutes: int | None) -> str:
    if minutes is None or int(minutes) == 0:
        return "永久"
    minutes = int(minutes)
    if minutes >= 14 * 24 * 60 and minutes % (7 * 24 * 60) == 0:
        return f"{minutes // (7 * 24 * 60)} 周"
    if minutes % (24 * 60) == 0:
        return f"{minutes // (24 * 60)} 天"
    if minutes % 60 == 0:
        return f"{minutes // 60} 小时"
    return f"{minutes} 分钟"


def _deep_merge_defaults(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        data = {}
    cfg = json.loads(json.dumps(DEFAULT_CONFIG, ensure_ascii=False))
    for key, value in data.items():
        if key == "rules":
            continue
        cfg[key] = value
    old_rules = {str(r.get("id")): r for r in data.get("rules") or [] if isinstance(r, dict)}
    rules: list[dict[str, Any]] = []
    for default_rule in DEFAULT_RULES:
        rule = json.loads(json.dumps(default_rule, ensure_ascii=False))
        old = old_rules.get(rule["id"])
        if old:
            for field in ("enabled", "windowSeconds", "threshold", "scope", "users"):
                if field in old:
                    rule[field] = old[field]
        rules.append(rule)
    cfg["rules"] = rules
    if not isinstance(cfg.get("whitelist"), list):
        cfg["whitelist"] = []
    cfg["whitelist"] = [str(x).strip() for x in cfg["whitelist"] if str(x).strip()]
    return cfg


def _default_geo_fetcher(ip: str) -> dict[str, Any]:
    url = (
        f"http://ip-api.com/json/{ip}?fields=status,message,country,regionName,city,isp,org,as,query"
        "&lang=zh-CN"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "GongyuSecurityWatch/1.0"})
    with urllib.request.urlopen(req, timeout=4) as resp:  # noqa: S310 - 固定官方归属地接口
        data = json.loads(resp.read().decode("utf-8", "replace"))
    if data.get("status") != "success":
        return {"ok": False, "location": "归属地查询失败", "error": data.get("message") or "unknown"}
    parts = [
        data.get("country") or "",
        data.get("regionName") or "",
        data.get("city") or "",
        data.get("isp") or data.get("org") or "",
    ]
    location = " · ".join([p for p in parts if p]) or "未知归属地"
    return {
        "ok": True,
        "location": location,
        "country": data.get("country") or "",
        "region": data.get("regionName") or "",
        "city": data.get("city") or "",
        "isp": data.get("isp") or data.get("org") or "",
        "as": data.get("as") or "",
        "query": data.get("query") or ip,
    }


def _read_ssh_peers_default() -> set[str]:
    peers: set[str] = set()
    try:
        proc = subprocess.run(
            ["ss", "-tnH", "state", "established", "( sport = :22 )"],
            capture_output=True,
            text=True,
            timeout=2,
        )
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                cols = line.split()
                if len(cols) < 5:
                    continue
                peer = cols[4]
                if peer.startswith("["):
                    ip = peer.rsplit("]", 1)[0].strip("[")
                else:
                    ip = peer.rsplit(":", 1)[0]
                if ip:
                    peers.add(ip)
    except Exception:
        pass
    if peers:
        return peers

    # 兜底：解析 /proc/net/tcp 与 tcp6，state=01 为 ESTABLISHED，本地端口 0016=22。
    for table, ipv6 in (("/proc/net/tcp", False), ("/proc/net/tcp6", True)):
        try:
            lines = Path(table).read_text(encoding="utf-8").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            cols = line.split()
            if len(cols) < 4 or cols[3] != "01":
                continue
            local = cols[1]
            remote = cols[2]
            local_port = int(local.rsplit(":", 1)[1], 16)
            if local_port != 22:
                continue
            raw_ip = remote.rsplit(":", 1)[0]
            try:
                if ipv6:
                    packed = bytes.fromhex(raw_ip)
                    ip = socket.inet_ntop(socket.AF_INET6, packed)
                else:
                    packed = bytes.fromhex(raw_ip)[::-1]
                    ip = socket.inet_ntop(socket.AF_INET, packed)
                peers.add(ip)
            except Exception:
                continue
    return peers


def _read_local_ips_default() -> set[str]:
    ips: set[str] = set()
    try:
        proc = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True, text=True, timeout=2)
        if proc.returncode == 0:
            for line in proc.stdout.splitlines():
                cols = line.split()
                if "inet" in cols:
                    idx = cols.index("inet")
                    cidr = cols[idx + 1] if idx + 1 < len(cols) else ""
                    if "/" in cidr:
                        ips.add(cidr.split("/", 1)[0])
    except Exception:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except Exception:
        pass
    return ips


class IptablesBackend:
    """独立 GONGYU_IP_BAN 链的幂等同步器。"""

    name = "iptables-nft"

    def __init__(self, runner: Callable[..., Any] | None = None, binary: str = "iptables"):
        self.runner = runner or subprocess.run
        self.binary = binary

    def _run(self, args: list[str]) -> str:
        proc = self.runner([self.binary, *args], capture_output=True, text=True, timeout=10)
        if getattr(proc, "returncode", 0) != 0:
            raise RuntimeError((getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()[:300])
        return getattr(proc, "stdout", "") or ""

    def _exists(self, args: list[str]) -> bool:
        try:
            self._run(args)
            return True
        except RuntimeError as exc:
            text = str(exc)
            if "Bad rule" in text or "No chain/target/match" in text or "Couldn't load target" in text:
                return False
            raise

    def ensure_chain(self) -> None:
        try:
            self._run(["-N", FIREWALL_CHAIN])
        except RuntimeError as exc:
            if "Chain already exists" not in str(exc):
                raise
        if not self._exists(["-C", "INPUT", "-j", FIREWALL_CHAIN]):
            self._run(["-I", "INPUT", "1", "-j", FIREWALL_CHAIN])

    def _rule_args(self, record: dict[str, Any], action: str = "-A", scope: str | None = None) -> list[str]:
        ip = normalize_ip(record.get("ip"))
        scope = scope or str(record.get("scope") or "all")
        comment = f"gongyu-ip-ban:{record.get('id')}"
        args = [action, FIREWALL_CHAIN, "-s", f"{ip}/32", "-m", "comment", "--comment", comment]
        if scope == "ssh":
            args.extend(["-p", "tcp", "--dport", "22"])
        args.extend(["-j", "DROP"])
        return args

    def _ensure_rule(self, record: dict[str, Any]) -> None:
        args = self._rule_args(record, "-C")
        if not self._exists(args):
            self._run(self._rule_args(record, "-A"))

    def _delete_rule(self, record: dict[str, Any], scope: str) -> bool:
        args = self._rule_args(record, "-D", scope=scope)
        try:
            self._run(args)
            return True
        except RuntimeError as exc:
            if "Bad rule" in str(exc):
                return False
            raise

    def _clean_orphans(self, active_ids: set[str]) -> int:
        removed = 0
        try:
            lines = self._run(["-S", FIREWALL_CHAIN]).splitlines()
        except RuntimeError:
            return 0
        for line in lines:
            if not line.startswith("-A " + FIREWALL_CHAIN):
                continue
            match = re.search(r"gongyu-ip-ban:([A-Za-z0-9_-]+)", line)
            if not match or match.group(1) in active_ids:
                continue
            tokens = line.split()
            if len(tokens) < 3:
                continue
            try:
                self._run(["-D", tokens[1], *tokens[2:]])
                removed += 1
            except RuntimeError:
                continue
        return removed

    def reconcile(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        self.ensure_chain()
        active = [r for r in records if r.get("status") == "active"]
        inactive = [r for r in records if r.get("status") in ("revoked", "expired")]
        items: list[dict[str, Any]] = []
        applied = 0
        removed = 0
        errors: list[str] = []

        for record in active:
            try:
                self._ensure_rule(record)
                items.append({"id": record.get("id"), "ip": record.get("ip"), "status": "applied",
                              "message": "防火墙规则已生效"})
                applied += 1
            except Exception as exc:  # noqa: BLE001 - 单条失败不能影响其他 IP
                message = str(exc)[:240]
                items.append({"id": record.get("id"), "ip": record.get("ip"), "status": "failed",
                              "message": message})
                errors.append(f"{record.get('ip')}: {message}")

        for record in inactive:
            deleted_any = False
            for scope in ("all", "ssh"):
                try:
                    if self._delete_rule(record, scope):
                        deleted_any = True
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{record.get('ip')} delete {scope}: {str(exc)[:160]}")
            items.append({"id": record.get("id"), "ip": record.get("ip"),
                          "status": "removed" if deleted_any else "missing",
                          "message": "防火墙规则已移除" if deleted_any else "未发现残留规则"})
            if deleted_any:
                removed += 1

        orphan_removed = self._clean_orphans({str(r.get("id")) for r in active})
        return {
            "ok": not errors,
            "backend": self.name,
            "applied": applied,
            "removed": removed + orphan_removed,
            "orphanRemoved": orphan_removed,
            "errors": errors,
            "items": items,
            "ranAt": fmt_ts(now_ts()),
        }


class IpBanStore:
    def __init__(
        self,
        home: str | Path,
        *,
        geo_fetcher: Callable[[str], dict[str, Any]] | None = None,
        ssh_peers_provider: Callable[[], set[str]] | None = None,
        local_ips_provider: Callable[[], set[str]] | None = None,
    ):
        self.home = Path(home)
        self.path = self.home / BAN_FILE_NAME
        self.lock_path = self.home / LOCK_FILE_NAME
        self._thread_lock = threading.RLock()
        self._geo_fetcher = geo_fetcher or _default_geo_fetcher
        self._ssh_peers_provider = ssh_peers_provider or _read_ssh_peers_default
        self._local_ips_provider = local_ips_provider or _read_local_ips_default
        self._peers_cache: tuple[float, set[str]] = (0.0, set())
        self._local_cache: tuple[float, set[str]] = (0.0, set())
        self._ensure_file()

    # ---------- 持久化 ----------
    def _ensure_file(self) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        if not self.path.exists():
            self._write_json_unlocked(self._default_doc())

    def request_firewall_sync(self) -> bool:
        """通知 root path 单元立即对账。

        只触碰独立触发文件；root 助手会改写 ip_bans.json，因此不能监听状态文件，
        否则助手写回状态会再次触发自己，形成循环。
        """
        try:
            self.home.mkdir(parents=True, exist_ok=True)
            trigger = self.home / SYNC_TRIGGER_FILE_NAME
            trigger.write_text(json.dumps({"at": now_ts(), "atText": fmt_ts(now_ts())},
                                         ensure_ascii=False), encoding="utf-8")
            os.chmod(trigger, 0o644)
            return True
        except Exception:
            return False

    def _default_doc(self) -> dict[str, Any]:
        return {
            "version": 1,
            "config": json.loads(json.dumps(DEFAULT_CONFIG, ensure_ascii=False)),
            "bans": {},
            "events": [],
            "geo": {},
            "firewall": {"backend": IptablesBackend.name, "lastRunAt": "", "ok": True,
                         "message": "尚未同步"},
            "lastBanAt": 0,
        }

    def _load_unlocked(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                data = {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            data = {}
        doc = self._default_doc()
        doc.update(data)
        doc["config"] = _deep_merge_defaults(data.get("config"))
        if not isinstance(doc.get("bans"), dict):
            doc["bans"] = {}
        if not isinstance(doc.get("events"), list):
            doc["events"] = []
        if not isinstance(doc.get("geo"), dict):
            doc["geo"] = {}
        if not isinstance(doc.get("firewall"), dict):
            doc["firewall"] = {"backend": IptablesBackend.name, "lastRunAt": "", "ok": True,
                               "message": "尚未同步"}
        return doc

    def _restore_home_ownership(self, path: Path) -> None:
        """root 助手替换状态文件后，把属主还给服务运行用户。

        生产环境 meter-watch 以 ubuntu 运行，root helper 以 root 运行。若 root
        原子替换后留下 root:root 600 文件，普通服务下一轮将无法读取状态。
        """
        if os.geteuid() != 0:
            return
        try:
            home_stat = self.home.stat()
            os.chown(path, home_stat.st_uid, home_stat.st_gid)
        except OSError:
            pass

    def _write_json_unlocked(self, doc: dict[str, Any]) -> None:
        self.home.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)
        os.chmod(self.path, 0o600)
        self._restore_home_ownership(self.path)

    @contextmanager
    def _locked(self) -> Iterator[dict[str, Any]]:
        with self._thread_lock:
            self.home.mkdir(parents=True, exist_ok=True)
            with open(self.lock_path, "a+", encoding="utf-8") as lock_file:
                self._restore_home_ownership(self.lock_path)
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                doc = self._load_unlocked()
                try:
                    yield doc
                except Exception:
                    # 校验失败时不要把半修改配置落盘。
                    raise
                else:
                    self._write_json_unlocked(doc)

    # ---------- 保护与归属地 ----------
    def _ssh_peers(self, force: bool = False) -> set[str]:
        now = now_ts()
        cached_at, peers = self._peers_cache
        if not force and now - cached_at < 10:
            return set(peers)
        try:
            peers = set(self._ssh_peers_provider() or set())
        except Exception:
            peers = set()
        self._peers_cache = (now, peers)
        return set(peers)

    def _local_ips(self, force: bool = False) -> set[str]:
        now = now_ts()
        cached_at, ips = self._local_cache
        if not force and now - cached_at < 60:
            return set(ips)
        try:
            ips = set(self._local_ips_provider() or set())
        except Exception:
            ips = set()
        self._local_cache = (now, ips)
        return set(ips)

    def is_protected(self, ip: Any, doc: dict[str, Any] | None = None, *, force: bool = False) -> tuple[bool, str]:
        try:
            addr = ipaddress.ip_address(normalize_ip(ip))
        except ValueError:
            return True, "invalid_ip"
        if addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified or addr.is_reserved:
            return True, "private_or_reserved"
        if addr.is_private:
            return True, "private_network"
        if normalize_ip(ip) in self._local_ips():
            return True, "local_server_ip"
        cfg = (doc or {}).get("config") or {}
        for raw in cfg.get("whitelist") or []:
            try:
                network = ipaddress.ip_network(str(raw), strict=False)
            except ValueError:
                continue
            if addr.version == network.version and addr in network:
                return True, "whitelist"
        if not force and cfg.get("protectEstablishedSsh", True) and normalize_ip(ip) in self._ssh_peers():
            return True, "established_ssh_session"
        return False, ""

    def _location_for_locked(self, doc: dict[str, Any], ip: str, *, force_refresh: bool = False) -> dict[str, Any]:
        clean_ip = normalize_ip(ip)
        if not is_public_ip(clean_ip):
            return {"ok": True, "ip": clean_ip, "location": "内网/保留地址"}
        cfg = doc.get("config") or {}
        if not cfg.get("geoEnabled", True):
            return {"ok": True, "ip": clean_ip, "location": "归属地查询已关闭"}
        cache = doc.setdefault("geo", {}).get(clean_ip)
        if not force_refresh and isinstance(cache, dict):
            updated_at = float(cache.get("updatedAt") or 0)
            if now_ts() - updated_at < GEO_CACHE_SECONDS:
                return cache
        try:
            fetched = self._geo_fetcher(clean_ip)
            if not isinstance(fetched, dict):
                fetched = {"ok": False, "location": "归属地查询失败"}
        except Exception as exc:  # noqa: BLE001 - 归属地失败不能阻断封禁
            fetched = {"ok": False, "location": "归属地查询失败", "error": str(exc)[:160]}
        result = {
            "ip": clean_ip,
            "ok": bool(fetched.get("ok")),
            "location": str(fetched.get("location") or "未知归属地"),
            "country": fetched.get("country", ""),
            "region": fetched.get("region", ""),
            "city": fetched.get("city", ""),
            "isp": fetched.get("isp", ""),
            "as": fetched.get("as", ""),
            "updatedAt": now_ts(),
            "updatedAtText": fmt_ts(now_ts()),
            "error": fetched.get("error", ""),
        }
        doc.setdefault("geo", {})[clean_ip] = result
        return result

    def location_for(self, ip: Any, *, force_refresh: bool = False) -> dict[str, Any]:
        try:
            clean_ip = normalize_ip(ip)
        except ValueError:
            return {"ok": False, "ip": str(ip or ""), "location": "IP 格式不正确"}
        with self._locked() as doc:
            return self._location_for_locked(doc, clean_ip, force_refresh=force_refresh)

    # ---------- 封禁状态 ----------
    def _active_record_for_ip_locked(self, doc: dict[str, Any], ip: str) -> dict[str, Any] | None:
        candidates = [
            r for r in doc.get("bans", {}).values()
            if isinstance(r, dict) and r.get("ip") == ip and r.get("status") == "active"
        ]
        if not candidates:
            return None
        return sorted(candidates, key=lambda r: float(r.get("createdAt") or 0), reverse=True)[0]

    def _expire_due_locked(self, doc: dict[str, Any], now: float | None = None) -> None:
        current = now_ts() if now is None else now
        for record in doc.get("bans", {}).values():
            if not isinstance(record, dict) or record.get("status") != "active":
                continue
            expires_at = record.get("expiresAt")
            if expires_at and float(expires_at) <= current:
                record["status"] = "expired"
                record["expiredAt"] = current
                record["expiredAtText"] = fmt_ts(current)
                record["firewallStatus"] = "pending_remove"
                record["firewallMessage"] = "已到期，等待防火墙助手移除"

    def _append_event_locked(self, doc: dict[str, Any], event: dict[str, Any]) -> None:
        events = doc.setdefault("events", [])
        events.insert(0, event)
        del events[EVENT_LIMIT:]

    def _create_ban_locked(
        self,
        doc: dict[str, Any],
        ip: str,
        *,
        source: str,
        actor: str,
        reason: str,
        duration_minutes: int | None = None,
        scope: str = "all",
        rule_id: str = "",
        hit_count: int = 0,
        force: bool = False,
        now: float | None = None,
    ) -> dict[str, Any]:
        current = now_ts() if now is None else now
        existing = self._active_record_for_ip_locked(doc, ip)
        if existing:
            if duration_minutes is not None:
                existing["durationMinutes"] = int(duration_minutes)
                existing["expiresAt"] = None if int(duration_minutes) == 0 else current + int(duration_minutes) * 60
                existing["expiresAtText"] = fmt_ts(existing["expiresAt"])
            existing["reason"] = reason or existing.get("reason", "")
            existing["source"] = source
            existing["actor"] = actor
            existing["hitCount"] = max(int(existing.get("hitCount") or 0), int(hit_count or 0))
            existing["updatedAt"] = current
            existing["updatedAtText"] = fmt_ts(current)
            return {**existing, "duplicate": True}

        protected, protect_reason = self.is_protected(ip, doc, force=force)
        if protected and not force:
            raise PermissionError(protect_reason)

        cfg = doc.get("config") or {}
        if duration_minutes is None:
            duration_minutes = int(cfg.get("defaultDurationMinutes") or 7 * 24 * 60)
        duration_minutes = normalize_duration_minutes(duration_minutes, 7 * 24 * 60)
        location = self._location_for_locked(doc, ip)
        ban_id = f"b{int(current)}{os.urandom(3).hex()}"
        expires_at = None if duration_minutes == 0 else current + duration_minutes * 60
        record = {
            "id": ban_id,
            "ip": ip,
            "location": location.get("location") or "未知归属地",
            "locationDetail": location,
            "status": "active",
            "source": source,
            "actor": actor or source,
            "reason": reason or ("手动封禁" if source == "admin" else "自动规则封禁"),
            "ruleId": rule_id,
            "hitCount": int(hit_count or 0),
            "scope": "ssh" if scope == "ssh" else "all",
            "durationMinutes": duration_minutes,
            "durationLabel": duration_label(duration_minutes),
            "createdAt": current,
            "createdAtText": fmt_ts(current),
            "expiresAt": expires_at,
            "expiresAtText": fmt_ts(expires_at) if expires_at else "永久",
            "firewallStatus": "pending",
            "firewallMessage": "已写入名单，等待 root 防火墙助手同步",
            "revokedAt": None,
            "revokedAtText": "",
            "revokedBy": "",
            "revokeReason": "",
        }
        doc.setdefault("bans", {})[ban_id] = record
        doc["lastBanAt"] = current
        self._append_event_locked(doc, {
            "at": current,
            "atText": fmt_ts(current),
            "action": "ban",
            "ip": ip,
            "location": record["location"],
            "source": source,
            "actor": actor,
            "reason": record["reason"],
            "ruleId": rule_id,
            "durationMinutes": duration_minutes,
            "durationLabel": record["durationLabel"],
            "banId": ban_id,
        })
        return record

    def ban(
        self,
        ip: Any,
        *,
        source: str = "admin",
        actor: str = "admin",
        reason: str = "",
        duration_minutes: int | str | None = None,
        scope: str = "all",
        rule_id: str = "",
        hit_count: int = 0,
        force: bool = False,
    ) -> dict[str, Any]:
        try:
            clean_ip = normalize_ip(ip)
        except ValueError:
            return {"ok": False, "error": "invalid_ip", "message": "IP 地址格式不正确，请输入例如 43.153.27.239。"}
        if not is_ipv4(clean_ip):
            return {"ok": False, "error": "ipv6_unsupported",
                    "message": "当前防火墙同步仅支持 IPv4 地址；IPv6 暂不阻断。"}
        if normalize_ip(clean_ip) in self._local_ips():
            return {"ok": False, "error": "local_server_ip", "message": "不能封禁服务器本机地址。"}
        try:
            duration = normalize_duration_minutes(duration_minutes)
        except ValueError:
            return {"ok": False, "error": "invalid_duration", "message": "封禁时长格式不正确。"}

        result: dict[str, Any]
        with self._locked() as doc:
            protected, protect_reason = self.is_protected(clean_ip, doc, force=force)
            if protected and not force:
                labels = {
                    "private_network": "内网/保留地址",
                    "local_server_ip": "服务器本机地址",
                    "whitelist": "白名单地址",
                    "established_ssh_session": "当前已建立的 SSH 会话",
                    "invalid_ip": "IP 格式不正确",
                }
                result = {"ok": False, "error": protect_reason,
                          "message": f"该地址受保护（{labels.get(protect_reason, protect_reason)}），未执行封禁。"}
            else:
                try:
                    record = self._create_ban_locked(
                        doc, clean_ip, source=source, actor=actor, reason=reason,
                        duration_minutes=duration, scope=scope, rule_id=rule_id,
                        hit_count=hit_count, force=force,
                    )
                except PermissionError as exc:
                    result = {"ok": False, "error": str(exc), "message": "该地址受保护，未执行封禁。"}
                else:
                    result = {
                        "ok": True,
                        "duplicate": bool(record.get("duplicate")),
                        "record": record,
                        "message": ("该 IP 已在封禁列表，已更新封禁信息。" if record.get("duplicate")
                                    else f"已加入封禁名单：{clean_ip}，防火墙助手将自动同步。"),
                    }
        if result.get("ok"):
            self.request_firewall_sync()
        return result

    def unban(self, ip: Any, *, actor: str = "admin", source: str = "admin", reason: str = "") -> dict[str, Any]:
        try:
            clean_ip = normalize_ip(ip)
        except ValueError:
            return {"ok": False, "error": "invalid_ip", "message": "IP 地址格式不正确。"}
        result: dict[str, Any]
        with self._locked() as doc:
            record = self._active_record_for_ip_locked(doc, clean_ip)
            if not record:
                result = {"ok": False, "error": "not_found", "message": "当前没有该 IP 的生效封禁记录。"}
            else:
                current = now_ts()
                record["status"] = "revoked"
                record["revokedAt"] = current
                record["revokedAtText"] = fmt_ts(current)
                record["revokedBy"] = actor or source
                record["revokeReason"] = reason or "后台/指令手动解封"
                record["firewallStatus"] = "pending_remove"
                record["firewallMessage"] = "等待防火墙助手移除规则"
                self._append_event_locked(doc, {
                    "at": current,
                    "atText": fmt_ts(current),
                    "action": "unban",
                    "ip": clean_ip,
                    "location": record.get("location", ""),
                    "source": source,
                    "actor": actor,
                    "reason": record["revokeReason"],
                    "banId": record.get("id"),
                })
                result = {"ok": True, "record": record,
                          "message": f"已解除封禁：{clean_ip}，防火墙规则将自动移除。"}
        if result.get("ok"):
            self.request_firewall_sync()
        return result

    # ---------- 配置 ----------
    def save_config(self, payload: dict[str, Any] | None = None, *, actor: str = "admin") -> dict[str, Any]:
        payload = payload if isinstance(payload, dict) else {}
        with self._locked() as doc:
            cfg = doc["config"]
            if "autoBlockEnabled" in payload:
                cfg["autoBlockEnabled"] = bool(payload.get("autoBlockEnabled"))
            if "geoEnabled" in payload:
                cfg["geoEnabled"] = bool(payload.get("geoEnabled"))
            if "protectEstablishedSsh" in payload:
                cfg["protectEstablishedSsh"] = bool(payload.get("protectEstablishedSsh"))
            if "defaultDurationMinutes" in payload:
                cfg["defaultDurationMinutes"] = normalize_duration_minutes(
                    payload.get("defaultDurationMinutes"), 7 * 24 * 60
                )
            if "whitelist" in payload:
                raw = payload.get("whitelist")
                if isinstance(raw, str):
                    raw = re.split(r"[\s,;，；]+", raw)
                if not isinstance(raw, list):
                    raise ValueError("invalid_whitelist")
                cleaned: list[str] = []
                for item in raw:
                    text = str(item or "").strip()
                    if not text:
                        continue
                    try:
                        network = ipaddress.ip_network(text, strict=False)
                    except ValueError as exc:
                        raise ValueError(f"invalid_whitelist:{text}") from exc
                    cleaned.append(str(network))
                cfg["whitelist"] = cleaned
            if "rules" in payload and isinstance(payload.get("rules"), list):
                incoming = {str(r.get("id")): r for r in payload["rules"] if isinstance(r, dict)}
                for rule in cfg.get("rules", []):
                    old = incoming.get(rule["id"])
                    if not old:
                        continue
                    if "enabled" in old:
                        rule["enabled"] = bool(old.get("enabled"))
                    if "threshold" in old:
                        threshold = int(old.get("threshold") or 0)
                        if not 1 <= threshold <= 10000:
                            raise ValueError("invalid_threshold")
                        rule["threshold"] = threshold
                    if "windowSeconds" in old:
                        window = int(old.get("windowSeconds") or 0)
                        if not 60 <= window <= 86400:
                            raise ValueError("invalid_window")
                        rule["windowSeconds"] = window
                    if "scope" in old and old.get("scope") in ("all", "ssh"):
                        rule["scope"] = old["scope"]
                    if "users" in old and isinstance(old.get("users"), list):
                        rule["users"] = [str(x).strip() for x in old["users"] if str(x).strip()]
            self._append_event_locked(doc, {
                "at": now_ts(),
                "atText": fmt_ts(now_ts()),
                "action": "config",
                "actor": actor,
                "source": "admin",
                "reason": "更新自动封禁规则/白名单/默认时长",
            })
            return {"ok": True, "config": json.loads(json.dumps(cfg, ensure_ascii=False))}

    # ---------- 自动评估 ----------
    def _attempts_from_state(self, state: dict[str, Any], ip: str, now: float) -> list[float]:
        windows = state.get("windows") if isinstance(state.get("windows"), dict) else {}
        values: list[float] = []
        for bucket in ("ssh_attempts", "ssh_fail"):
            item = (windows.get(bucket) or {}).get(ip)
            if isinstance(item, list):
                values.extend(float(x) for x in item if isinstance(x, (int, float)))
        cutoff = now - 3600
        return sorted(x for x in values if x >= cutoff)

    def _user_attempts_from_state(self, state: dict[str, Any], ip: str, now: float) -> dict[str, list[float]]:
        windows = state.get("windows") if isinstance(state.get("windows"), dict) else {}
        user_bucket = windows.get("ssh_user_attempts") or {}
        result: dict[str, list[float]] = {}
        prefix = ip + "|"
        cutoff = now - 3600
        for key, values in user_bucket.items():
            if not str(key).startswith(prefix) or not isinstance(values, list):
                continue
            user = str(key)[len(prefix):]
            result[user] = sorted(float(x) for x in values
                                  if isinstance(x, (int, float)) and x >= cutoff)
        return result

    def evaluate_ssh(self, state: dict[str, Any], now: float | None = None) -> list[dict[str, Any]]:
        current = now_ts() if now is None else now
        created: list[dict[str, Any]] = []
        if not isinstance(state, dict):
            return created
        with self._locked() as doc:
            cfg = doc.get("config") or {}
            if not cfg.get("autoBlockEnabled", True):
                return created
            self._expire_due_locked(doc, current)
            windows = state.get("windows") if isinstance(state.get("windows"), dict) else {}
            candidates: set[str] = set()
            for bucket in ("ssh_attempts", "ssh_fail"):
                item = windows.get(bucket) or {}
                if isinstance(item, dict):
                    candidates.update(str(x) for x in item.keys())
            user_bucket = windows.get("ssh_user_attempts") or {}
            if isinstance(user_bucket, dict):
                for key in user_bucket.keys():
                    if "|" in str(key):
                        candidates.add(str(key).split("|", 1)[0])

            for raw_ip in sorted(candidates):
                try:
                    ip = normalize_ip(raw_ip)
                except ValueError:
                    continue
                if not is_ipv4(ip):
                    continue
                if self._active_record_for_ip_locked(doc, ip):
                    continue
                protected, _reason = self.is_protected(ip, doc)
                if protected:
                    continue

                attempts = self._attempts_from_state(state, ip, current)
                user_attempts = self._user_attempts_from_state(state, ip, current)
                matched: dict[str, Any] | None = None
                for rule in cfg.get("rules") or []:
                    if not isinstance(rule, dict) or not rule.get("enabled", True):
                        continue
                    rule_id = str(rule.get("id") or "")
                    window = int(rule.get("windowSeconds") or 600)
                    threshold = int(rule.get("threshold") or 0)
                    if rule_id == "root_ubuntu_60m":
                        users = {str(x).lower() for x in rule.get("users") or ["root", "ubuntu"]}
                        count = sum(
                            len([x for x in values if x >= current - window])
                            for user, values in user_attempts.items()
                            if user.lower() in users
                        )
                    else:
                        count = len([x for x in attempts if x >= current - window])
                    if count >= threshold:
                        matched = {**rule, "count": count}
                        break
                if not matched:
                    continue
                try:
                    record = self._create_ban_locked(
                        doc,
                        ip,
                        source="auto",
                        actor="security-watch",
                        reason=str(matched.get("description") or matched.get("name") or "自动封禁"),
                        duration_minutes=cfg.get("defaultDurationMinutes"),
                        scope=str(matched.get("scope") or "all"),
                        rule_id=str(matched.get("id") or ""),
                        hit_count=int(matched.get("count") or 0),
                        now=current,
                    )
                    created.append(record)
                except PermissionError:
                    continue
        return created

    # ---------- 防火墙同步与总览 ----------
    def reconcile_firewall(self, backend: Any | None = None) -> dict[str, Any]:
        with self._locked() as doc:
            self._expire_due_locked(doc)
            if backend is None and os.geteuid() != 0:
                status = {
                    "backend": IptablesBackend.name,
                    "lastRunAt": fmt_ts(now_ts()),
                    "ok": True,
                    "queued": True,
                    "message": "名单已保存；当前服务非 root，等待 root 防火墙助手同步",
                }
                doc["firewall"] = status
                self.request_firewall_sync()
                return {"ok": True, "queued": True, "firewall": status}

            backend = backend or IptablesBackend()
            try:
                result = backend.reconcile(list(doc.get("bans", {}).values()))
            except Exception as exc:  # noqa: BLE001 - 防火墙异常要可见但不能让 Web 崩溃
                result = {
                    "ok": False,
                    "backend": getattr(backend, "name", "unknown"),
                    "applied": 0,
                    "removed": 0,
                    "errors": [str(exc)[:300]],
                    "items": [],
                    "ranAt": fmt_ts(now_ts()),
                }
            by_id = {str(item.get("id")): item for item in result.get("items") or [] if isinstance(item, dict)}
            for record in doc.get("bans", {}).values():
                item = by_id.get(str(record.get("id")))
                if not item:
                    continue
                status = str(item.get("status") or "")
                if status == "applied":
                    record["firewallStatus"] = "applied"
                    record["firewallMessage"] = item.get("message") or "防火墙规则已生效"
                elif status == "removed":
                    record["firewallStatus"] = "removed"
                    record["firewallMessage"] = item.get("message") or "防火墙规则已移除"
                elif status == "missing":
                    record["firewallStatus"] = "removed"
                    record["firewallMessage"] = item.get("message") or "未发现残留规则"
                elif status == "failed":
                    record["firewallStatus"] = "failed"
                    record["firewallMessage"] = item.get("message") or "防火墙同步失败"
            result["lastRunAt"] = result.get("ranAt") or fmt_ts(now_ts())
            result["message"] = "防火墙同步完成" if result.get("ok") else "防火墙同步存在失败项"
            doc["firewall"] = {
                "backend": result.get("backend"),
                "lastRunAt": result.get("lastRunAt"),
                "ok": bool(result.get("ok")),
                "applied": result.get("applied", 0),
                "removed": result.get("removed", 0),
                "errors": result.get("errors", []),
                "message": result.get("message"),
            }
            return result

    def overview(self) -> dict[str, Any]:
        with self._locked() as doc:
            self._expire_due_locked(doc)
            bans = sorted(
                doc.get("bans", {}).values(),
                key=lambda r: float(r.get("createdAt") or 0),
                reverse=True,
            )
            active = [r for r in bans if r.get("status") == "active"]
            pending = [r for r in active if r.get("firewallStatus") in ("pending", "pending_remove")]
            failed = [r for r in bans if r.get("firewallStatus") == "failed"]
            today_start = datetime.now(CN_TZ).replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
            auto_today = len([
                e for e in doc.get("events", [])
                if isinstance(e, dict) and e.get("action") == "ban"
                and e.get("source") == "auto" and float(e.get("at") or 0) >= today_start
            ])
            return {
                "ok": True,
                "serverTime": fmt_ts(now_ts()),
                "config": json.loads(json.dumps(doc.get("config") or {}, ensure_ascii=False)),
                "durationChoices": DURATION_CHOICES,
                "bans": bans[:BAN_LIST_LIMIT],
                "events": doc.get("events", [])[:30],
                "firewall": doc.get("firewall") or {},
                "protectedPeers": sorted(self._ssh_peers(force=True)),
                "localIps": sorted(self._local_ips(force=True)),
                "counts": {
                    "total": len(bans),
                    "active": len(active),
                    "pending": len(pending),
                    "failed": len(failed),
                    "autoToday": auto_today,
                    "revoked": len([r for r in bans if r.get("status") == "revoked"]),
                    "expired": len([r for r in bans if r.get("status") == "expired"]),
                },
            }

    # ---------- 指令文案 ----------
    @staticmethod
    def format_ban_result(result: dict[str, Any]) -> str:
        if not result.get("ok"):
            return "【IP 封禁】" + str(result.get("message") or result.get("error") or "封禁失败")
        record = result.get("record") or {}
        lines = [
            "【IP 封禁成功】",
            f"IP：{record.get('ip')}",
            f"归属地：{record.get('location') or '未知'}",
            f"原因：{record.get('reason') or '未填写'}",
            f"时长：{record.get('durationLabel') or '7 天'}",
            f"到期：{record.get('expiresAtText') or '永久'}",
            f"防火墙：{record.get('firewallMessage') or '等待同步'}",
        ]
        if result.get("duplicate"):
            lines.insert(1, "提示：该 IP 已在封禁列表，本次为更新。")
        return "\n".join(lines)

    @staticmethod
    def format_unban_result(result: dict[str, Any]) -> str:
        if not result.get("ok"):
            return "【解除封禁】" + str(result.get("message") or result.get("error") or "解封失败")
        record = result.get("record") or {}
        return f"【解除封禁成功】\nIP：{record.get('ip')}\n防火墙规则将自动移除。"

    def format_list(self, limit: int = 20) -> str:
        data = self.overview()
        active = [r for r in data.get("bans", []) if r.get("status") == "active"]
        if not active:
            return "【封禁列表】当前没有生效中的 IP。"
        lines = [f"【封禁列表】生效中 {len(active)} 个，最多显示 {min(limit, len(active))} 个："]
        for record in active[:limit]:
            lines.append(
                f"{record.get('ip')}｜{record.get('location') or '未知归属地'}｜"
                f"{record.get('durationLabel')}｜到期 {record.get('expiresAtText')}｜"
                f"{record.get('firewallMessage') or ''}"
            )
        if len(active) > limit:
            lines.append(f"其余 {len(active) - limit} 个请在管理后台查看。")
        return "\n".join(lines)
