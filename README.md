# gygjxm · 公寓管家全线源码

这个仓库集中维护“公寓管家”相关的 App、服务端、管理后台、微信机器人、看门狗、PC/Mac 工具和旧版客户端。不同产品或维护线放在不同分支，进入对应分支即可查看完整工程和分支内说明。

## 当前分支

| 分支 | 产品 / 用途 | 当前版本 / 状态 |
|---|---|---|
| `main` | 仓库说明与分支导航，不存放业务代码 | - |
| `app-ios` | 公寓管家 iOS App，含分享扩展和桌面小组件 | `2.0 / b98` |
| `server` | 服务端与管理后台：房源、账本、媒体、H5 分享与获客统计、电表总库、轮询、充值记录、Bark/微信公众号/企业微信/机器人通知、企微中继、麻将助手与战绩查询、迁移脚本 | 管理后台 `v2.6`；2026-12-27 主线 |
| `robot-plugin` | 越狱微信推送机器人插件：房源群播报、私聊通知、公众号充值捕获、群指令查询 | `control` 版本 `0.5.14` |
| `watchdog` | 微信机器人与看门狗/锁屏诊断配套主线，包含后台保活、网络诊断、锁屏黑匣子等能力 | 微信机器人插件 `0.5.19`；看门狗 `1.8.23` |
| `legacy-ios-2.72` | 旧版 iOS App，生产仍在使用；含旧云函数部署工具 | `2.72 / b206` |
| `mac-app` | 公寓管家 Mac 版 | `1.2.15 / b18` |
| `pc-uploader` | Windows 媒体上传工具，固定生产同版本 ffmpeg `N-128837` | `1.4.0` |

## 快速开始

```bash
git clone https://github.com/liangjuntao0823/gygjxm.git
cd gygjxm
git branch -a

git checkout app-ios       # iOS App
git checkout server        # 服务端 / 管理后台
git checkout watchdog      # 微信机器人与看门狗
git checkout pc-uploader   # Windows 上传工具
```

切换分支前请先提交或暂存本地改动。各分支的目录结构、端口、环境变量和部署方式，以对应分支内的 README 或发布流程文档为准。

## 构建与运行

- **iOS**：macOS + Xcode 15+，打开 `AgentTool.xcodeproj`，选择 `AgentTool` scheme 构建。
- **服务端 / 管理后台**：Python 3.11+；后台前端先执行 `python3 server/admin-console/build_admin.py` 构建单文件页面，再启动对应服务。
- **微信机器人插件**：Theos 编译环境，在插件工程目录执行 `make package`。
- **看门狗**：位于 `watchdog` 分支，按分支内 README 和打包脚本构建/安装。
- **Windows 上传工具**：.NET 8 SDK；先运行 `scripts/fetch-ffmpeg.ps1` 下载并校验生产同版本 `Assets/ffmpeg.exe`，再执行 `dotnet build`。
- **Mac 版**：macOS + Xcode 15+，按 `mac-app` 分支工程说明构建。

## 版本标签

现有历史标签：

- `ios-v1.2-b91`
- `legacy-ios-v2.72-b206`
- `mac-v1.2.15-b18`
- `pc-ffmpeg-N-128837`
- `pc-v1.4.0`
- `plugin-v0.5.2`
- `server-2026-12-12`

最新 iOS b98 与管理后台 v2.6 目前以分支 HEAD、构建产物和在线更新配置为准，尚未补打新的发布标签。

## 安全约定

这个仓库是公开仓库，但**不是开源项目**。未经授权，不授予复制、分发、商用或二次发布权利。

仓库不保存：

- 真实数据库、房源图片视频、备份文件和完整运行数据；
- `.env`、`service.json`、`tenants.json`、`admin.json`、令牌、证书、私钥；
- 身份证、租客资料等隐私数据。

按仓库所有者当前配置，`server` 分支仍保留部分生产连接信息、名片信息、默认接入码或只读码等部署原值；公开仓库可见。部署前应替换为实际环境配置，部署后必须立即修改默认密码和接入码，并轮换曾公开的密钥、令牌或证书。

涉及姓名、电话、台账、二维码、地址、口令等真实隐私数据写入仓库前，必须先取得仓库所有者确认。

## 版权

Copyright (c) 2026 liangjuntao0823. All rights reserved.
