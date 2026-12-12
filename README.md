# 公寓管家 iOS

当前版本：`1.2 / b91`

## 工程

- `AgentTool.xcodeproj`
- `AgentTool` 主 App
- `AgentToolShare` 分享扩展
- `AgentToolWidget` 桌面小组件

## 构建

需要 macOS 15+、Xcode 15+、iOS 17 SDK。

```bash
open AgentTool.xcodeproj
```

选择 `AgentTool` scheme 打包。仓库不包含签名证书、描述文件、IPA 和构建缓存。

## 生产配置

- 收款码、微信码、支付宝码、电梯码使用原图，正式打包前确认是对应账号的码。
- 默认服务器地址为 `http://114.132.200.210:8082`，在 App 设置里可改。
- 仓库不包含租客资料、数据库和媒体文件。

## 说明

这是公开仓库，但不是开源项目，未经授权不得复制、分发或商用。
