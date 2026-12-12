# 公寓管家 · 服务端后台

源码快照：2026-12-12

## 目录

- `server/house-keeper`：房源、账本、媒体、H5 分享、公开接口
- `server/notify-hub`：Bark、微信、企微、机器人四通道与投递记录
- `server/admin-console`：管理后台页面与接口
- `server/meter-watch`：电表值守、轮询、空房检测
- `server/migration`：服务器迁移脚本
- `relay/wecom-push`：企业微信推送中继

## 运行

各子服务都是纯 Python 标准库，按目录里的 README 配置 systemd 或直接运行：

```bash
python3 server/house-keeper/house_api.py
python3 server/notify-hub/notify_api.py
python3 server/admin-console/admin_api.py
python3 server/meter-watch/meter_api.py
python3 relay/wecom-push/app.py
```

端口、数据目录、公众号链接、Bark Key、企微 Secret 等都在各服务的环境变量或后台设置里配置，仓库不保存运行数据。

## 首次登录

管理后台初始账号：

- 用户名：`admin`
- 密码：`change-this-password`

首次登录会强制改密。部署后请立刻改掉，不要继续用仓库默认值。

公开只读码默认 `0000`，也请在后台「只读接入」里改掉；机器人插件要用同一个码。

## 生产配置

- 服务器地址保留生产值 `114.132.200.210:8082` 和旧机 `114.132.93.85`
- 测试里的名片姓名、手机号保留真实值
- 后台默认密码仍是 `admin / change-this-password`，只读码仍是 `0000`，部署后必须改
- 不包含 `admin.json`、租户令牌、公众号绑定、电表数据、充值记录、媒体文件和数据库

## 测试

```bash
python3 -m pytest server -q
```

大部分用例通过；`house-keeper/test_house.py` 里两条广播用例与当前订阅路由行为不一致，属于原有测试未同步，不影响服务启动。
