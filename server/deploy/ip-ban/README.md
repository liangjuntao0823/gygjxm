# IP 封禁防火墙助手

普通 `meter-watch.service` 有 `NoNewPrivileges=true`，不能直接执行 `iptables`。因此业务服务只读写 `/opt/meter-watch/ip_bans.json`，由独立 root systemd 单元同步防火墙。

## 文件

- `ip_ban_helper.py`：root 执行的同步入口。
- `gongyu-ip-ban.service`：oneshot 同步服务。
- `gongyu-ip-ban.path`：监听 `/opt/meter-watch/ip_ban.sync` 触发文件。
- `gongyu-ip-ban.timer`：每分钟兜底对账，开机 2 分钟后首次运行。
- `install_ip_ban_systemd.sh`：幂等安装脚本，会先备份 `iptables-save` 和 `nft list ruleset`。

## 安装

```bash
sudo bash install_ip_ban_systemd.sh
```

安装后检查：

```bash
systemctl status gongyu-ip-ban.path gongyu-ip-ban.timer gongyu-ip-ban.service
iptables -S GONGYU_IP_BAN
ss -tnH state established '( sport = :22 )'
```

## 安全边界

- 只操作独立链 `GONGYU_IP_BAN`，不清空、不重建腾讯云/云镜的 `YJ-FIREWALL-INPUT`。
- 默认保护回环、内网、CGNAT、链路本地、服务器本机地址、白名单和当前已建立的 SSH 会话。
- 手动封禁支持 1 小时、24 小时、7 天、30 天和永久；自动规则默认封 7 天。
- 触发文件只负责唤醒 root 助手；助手只写 `ip_bans.json`，不写触发文件，避免 path 单元自触发循环。

## 回滚

```bash
sudo systemctl disable --now gongyu-ip-ban.path gongyu-ip-ban.timer
sudo iptables -D INPUT -j GONGYU_IP_BAN 2>/dev/null || true
sudo iptables -F GONGYU_IP_BAN 2>/dev/null || true
sudo iptables -X GONGYU_IP_BAN 2>/dev/null || true
```

如需恢复旧防火墙，使用安装脚本输出目录 `/var/backups/gongyu-ip-ban/` 下的 `iptables-*.rules` 备份核对后恢复。
