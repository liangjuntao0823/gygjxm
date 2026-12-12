#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""空房检测独立 worker。

后台（meter-watch）只负责读写任务状态；真正逐台抄表在本进程执行。
这样更新后台页面/admin 代码并重启 meter-watch 时，进行中的空房检测任务
不会被打断；只有整台服务器重启才会重启本服务（任务仍会从 empty_house.db 续跑）。
"""

from __future__ import annotations

import logging
import os
import signal
import sys
import time
from pathlib import Path

HOME = Path(os.environ.get("METER_WATCH_HOME", str(Path(__file__).resolve().parent)))
sys.path.insert(0, str(HOME))
sys.path.insert(0, str(HOME.parent / "notify-hub"))


def main() -> int:
    import meter_watch as mw
    import meter_library as mlib
    import empty_house as ehouse
    import notify_hub as nh

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [empty-house-worker] %(message)s",
    )
    log = logging.getLogger("empty-house-worker")
    store = mw.Store(HOME)
    hub = nh.HubRuntime(str(HOME / "notify.json"), config=store.svc)
    library = mlib.MeterLibrary(HOME / "meter_library.db", store, hub)
    scanner = ehouse.EmptyHouseScanner(HOME, store, library, run_worker=True)

    def notify_admins(title: str, body: str, event: str = "empty_report") -> None:
        try:
            tokens = hub.admin_tokens()
        except Exception:
            tokens = []
        for token in tokens:
            try:
                hub.send_admin_custom(token, None, title, body)
            except Exception:
                log.exception("空房检测通知管理员失败 token=%s", token[:4])

    scanner.notify_admins = notify_admins
    stop = False

    def _stop(_signum=None, _frame=None):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    scanner.start_worker()
    log.info("worker started home=%s", HOME)
    while not stop:
        time.sleep(2)
    scanner.close()
    log.info("worker stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
