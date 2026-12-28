#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""root 防火墙同步助手。

由 gongyu-ip-ban.path/timer 以 root 调用：
1. 读取 /opt/meter-watch/ip_bans.json；
2. 幂等同步独立 GONGYU_IP_BAN 链；
3. 把防火墙状态写回 JSON，供后台展示。

不要把本文件交给 meter-watch 服务进程直接调用；服务有 NoNewPrivileges=true，
iptables 操作应由本 systemd oneshot 完成。
"""

from __future__ import annotations

import json
import sys
import traceback
from pathlib import Path

HOME = Path(sys.argv[1] if len(sys.argv) > 1 else "/opt/meter-watch")
sys.path.insert(0, str(HOME))

try:
    from ip_ban import IpBanStore, IptablesBackend  # type: ignore
except Exception:  # pragma: no cover - 部署错误需要由 systemd 日志可见
    traceback.print_exc()
    raise


def main() -> int:
    store = IpBanStore(HOME)
    result = store.reconcile_firewall(IptablesBackend())
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
