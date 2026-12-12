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

## 已脱敏

- 收款码、微信码、支付宝码、电梯码已替换为示例图，正式打包前请换回自己的图片。
- 默认服务器地址改为 `your-server.example.com`，在 App 设置里填自己的地址。
- 仓库不包含真实手机号、租客资料、数据库和媒体文件。

## 说明

这是公开仓库，但不是开源项目，未经授权不得复制、分发或商用。
