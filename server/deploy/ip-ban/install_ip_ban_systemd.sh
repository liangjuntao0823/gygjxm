#!/usr/bin/env bash
# 安装 IP 封禁 root 防火墙同步助手。
# 幂等：可重复执行；不会清空 iptables，也不会修改 YJ-FIREWALL-INPUT。
set -euo pipefail

if [[ "$(id -u)" -ne 0 ]]; then
  echo "请使用 root 或 sudo 执行：sudo bash install_ip_ban_systemd.sh" >&2
  exit 1
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
INSTALL_LIB="/usr/local/lib/gongyu"
SYSTEMD_DIR="/etc/systemd/system"
METER_HOME="${METER_WATCH_HOME:-/opt/meter-watch}"
BACKUP_DIR="/var/backups/gongyu-ip-ban"
TS="$(date +%Y%m%d-%H%M%S)"

mkdir -p "$INSTALL_LIB" "$SYSTEMD_DIR" "$METER_HOME" "$BACKUP_DIR"

# 1. 备份当前防火墙规则。只备份，不 flush。
if command -v iptables-save >/dev/null 2>&1; then
  iptables-save > "$BACKUP_DIR/iptables-$TS.rules" 2>/dev/null || true
fi
if command -v nft >/dev/null 2>&1; then
  nft list ruleset > "$BACKUP_DIR/nft-$TS.rules" 2>/dev/null || true
fi
echo "防火墙规则已备份到：$BACKUP_DIR"

# 2. 安装 Python 状态/防火墙模块。优先使用脚本旁的仓库文件，其次使用线上目录。
SRC_IP_BAN="${IP_BAN_PY:-}"
if [[ -z "$SRC_IP_BAN" || ! -f "$SRC_IP_BAN" ]]; then
  if [[ -f "$SCRIPT_DIR/../../meter-watch/ip_ban.py" ]]; then
    SRC_IP_BAN="$SCRIPT_DIR/../../meter-watch/ip_ban.py"
  elif [[ -f "$METER_HOME/ip_ban.py" ]]; then
    SRC_IP_BAN="$METER_HOME/ip_ban.py"
  fi
fi
if [[ -z "$SRC_IP_BAN" || ! -f "$SRC_IP_BAN" ]]; then
  echo "找不到 ip_ban.py；请先部署 meter-watch/ip_ban.py 到 $METER_HOME" >&2
  exit 1
fi

if [[ -f "$METER_HOME/ip_ban.py" && ! -f "$BACKUP_DIR/ip_ban.py.$TS" ]]; then
  cp -a "$METER_HOME/ip_ban.py" "$BACKUP_DIR/ip_ban.py.$TS"
fi
if [[ "$(readlink -f "$SRC_IP_BAN")" != "$(readlink -f "$METER_HOME/ip_ban.py")" ]]; then
  install -m 0644 "$SRC_IP_BAN" "$METER_HOME/ip_ban.py"
fi
install -m 0755 "$SCRIPT_DIR/ip_ban_helper.py" "$INSTALL_LIB/ip_ban_helper.py"

# 3. 安装 systemd path/timer/service。
install -m 0644 "$SCRIPT_DIR/gongyu-ip-ban.service" "$SYSTEMD_DIR/gongyu-ip-ban.service"
install -m 0644 "$SCRIPT_DIR/gongyu-ip-ban.path" "$SYSTEMD_DIR/gongyu-ip-ban.path"
install -m 0644 "$SCRIPT_DIR/gongyu-ip-ban.timer" "$SYSTEMD_DIR/gongyu-ip-ban.timer"

touch "$METER_HOME/ip_ban.sync"
chown ubuntu:ubuntu "$METER_HOME/ip_ban.sync" 2>/dev/null || true
chmod 0644 "$METER_HOME/ip_ban.sync"

systemctl daemon-reload
systemctl enable gongyu-ip-ban.path gongyu-ip-ban.timer
systemctl restart gongyu-ip-ban.path gongyu-ip-ban.timer
systemctl start gongyu-ip-ban.service || true

echo "安装完成。"
echo "查看状态：systemctl status gongyu-ip-ban.service gongyu-ip-ban.path gongyu-ip-ban.timer"
echo "查看规则：iptables -S GONGYU_IP_BAN"
echo "当前 SSH 会话（务必保留）："
ss -tnH state established '( sport = :22 )' || true
