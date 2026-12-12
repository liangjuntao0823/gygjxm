# gygjxm · 公寓管家全线源码

这个仓库把“公寓管家”相关的产品源码集中在一起。每个产品一个分支，进对应分支就能看到完整工程。

## 分支

| 分支 | 产品 | 当前版本 |
|---|---|---|
| `main` | 仓库说明，不放业务代码 | - |
| `app-ios` | 公寓管家 iOS App | 1.2 / b91 |
| `pc-uploader` | Windows 上传工具 | 1.4.0 |
| `robot-plugin` | 越狱微信推送机器人插件 | 0.5.2 |
| `server` | 服务器后台、房源/电表/通知服务、企微中继、迁移脚本 | 2026-12-12 |
| `legacy-ios-2.72` | 旧版 iOS App（生产仍在用；含旧云函数部署工具） | 2.72 / b206 |
| `mac-app` | 公寓管家 Mac 版 | 1.2.15 / b18 |
| `mahjong-game` | 监利红中麻将游戏（机器人附加业务，独立于公寓管家） | 1.5.19 |

版本标签：

- `ios-v1.2-b91`
- `pc-v1.4.0`
- `plugin-v0.5.2`
- `server-2026-12-12`
- `legacy-ios-v2.72-b206`
- `mac-v1.2.15-b18`
- `mahjong-v1.5.19`

## 怎么用

```bash
git clone https://github.com/liangjuntao0823/gygjxm.git
cd gygjxm
git branch -a
git checkout app-ios       # 切到 iOS
git checkout server        # 切到服务端
```

每个分支根目录就是该产品的工程目录，不混放其他产品代码。

## 构建

- iOS：macOS + Xcode 15+，打开 `AgentTool.xcodeproj`。
- Windows 上传工具：.NET 8 SDK。先运行 `scripts/fetch-ffmpeg.ps1` 下载生产同版本 `Assets/ffmpeg.exe`（固定 N-128837，带 SHA256 校验），再 `dotnet build`。
- 机器人插件：Theos 编译环境，`make package`。
- 服务端：Python 3.11+；后台前端先 `python3 admin-console/build_admin.py`，再启动服务。
- Mac 版：macOS + Xcode 15+。
- 麻将游戏：Node.js 18+，`node server.js`。

## 安全约定

这个仓库是公开仓库，但**不是开源项目**。没有授权，不授予复制、分发、商用权利。

仓库里不保存：

- 真实数据库、房源图片视频、备份文件
- `.env`、`service.json`、`tenants.json`、`admin.json`、令牌、证书
- 身份证、租客资料

按仓库所有者要求，生产服务器地址、分享域名、名片姓名和手机号、收款码/微信码/支付宝码/电梯码保留了真实值。这个仓库是公开的，任何能看到仓库的人都能看到这些内容。

管理初始密码和只读接入码按生产原值保留在 `server` 分支；公开仓库可见，部署后必须立刻改掉。

## 版权

Copyright (c) 2026 liangjuntao0823. All rights reserved.
