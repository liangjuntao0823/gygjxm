# 公寓管家 Mac 版

版本：`1.2.15 / b18`

## 工程

- `GongyuGuanjiaMac.xcodeproj`
- `GongyuGuanjiaMac`

## 构建

需要 macOS 14+、Xcode 15+。

```bash
open GongyuGuanjiaMac.xcodeproj
```

选择 `GongyuGuanjiaMac` scheme 打包。仓库不包含签名证书、导出包和运行数据。

## 已脱敏

- 默认分享域名改为 `share.fangyuan88.site`，首次使用在侧栏设置里改成自己的域名。
- 默认名片姓名改为 `梁涛`，电话改为 `13288251132`。
- 不包含数据库、媒体文件、备份和真实令牌。

## 说明

Mac 版按 iOS 版功能重写，代码独立维护；新功能以 iOS `app-ios` 分支为准。
