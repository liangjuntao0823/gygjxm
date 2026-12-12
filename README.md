# 公寓管家 iOS 旧版 2.72

版本：`2.72 / b206`

这是旧版 iOS 工程，保留作历史参考。新功能以 `app-ios` 分支的 1.2 版本为准。

## 工程

- `AgentTool.xcodeproj`
- `AgentTool`
- `AgentToolShare`
- `AgentToolWidget`

## 生产配置

- 默认分享名片姓名是 `梁涛`，电话是 `13288251132`，可在设置里改。
- 收款码、微信码、支付宝码、电梯码使用原图。
- 不包含签名证书、描述文件、IPA、数据库和媒体文件。

## 云函数部署

旧版云端后台的腾讯云 SCF 部署工具放在 `cloud-function/gongyu-stats-deploy`，部署包放在 `cloud-function/AgentTool/云端部署包.zip`，路径与脚本预期一致。

## 构建

需要 macOS 15+、Xcode 15+、iOS 17 SDK。打开 `AgentTool.xcodeproj` 选择 `AgentTool` scheme。
