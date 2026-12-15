看门狗（watchdog）源码分支，按版本目录 build-1.8.x-root 保存。

- build-1.8.10-root：当前生产版，主脚本 usr/bin/hbwxrobot-watchdog（BUILD=1.8.10）。
  1.8.10 改动：动作日志静默上传服务端（POST /api/robot/token 换令牌 → POST /api/robot/logs），
  只写服务端日志用于排查，不推送、不阻塞主检测；conf 支持 SERVER_BASE / WATCHDOG_CODE。
- build-1.8.9-root：上一版，仅本地记录，无上报。
- build-1.8.8-root：历史版。
