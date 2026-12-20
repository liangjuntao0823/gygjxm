# 微信锁屏黑匣子 0.1.0

独立 LaunchDaemon 诊断组件，只做证据采集，不改变微信运行状态。

## 记录内容

- `keepdiag_start`：守护任务启动。
- `keepdiag_screen_on/off`：屏幕电源状态变化。
- `keepdiag_wechat_up/down`：微信进程 PID 状态变化。
- `keepdiag_wechat_pid_change`：微信 PID 变化，可辅助判断重启。
- `keepdiag_server_ok/fail`：守护进程访问服务器健康检查的结果和耗时。
- `keepdiag_schedule_gap`：launchd 两次调度间隔异常偏大，提示系统级调度延迟。
- `keepdiag_heartbeat`：每 5 分钟一次的状态快照。

本地文件：

```text
/var/mobile/Library/Preferences/com.hb.wxrobot.keepdiag.jsonl
```

若设备上已有看门狗接入码或令牌缓存，会复用 `/api/robot/logs`，以 `source=watchdog`、`event=keepdiag_*` 上报；没有令牌时只保留本地日志，不写入任何接入码到安装包。

## 明确不做

- 不拉起微信；
- 不 kill、不 SIGCONT；
- 不模拟点击、不发微信消息；
- 不读取聊天内容；
- 不保存 token、接入码或消息正文。

## 卸载

```sh
launchctl bootout system/com.hb.wxrobot.keepdiag
rm -f /Library/LaunchDaemons/com.hb.wxrobot.keepdiag.plist
rm -f /usr/bin/hb-keepdiag
```

诊断 JSONL 和状态文件保留在 Preferences 目录，需要时可手动删除。
