# 公寓管家 · Windows 上传工具

当前版本：`1.4.0`

## 构建

需要 Windows 10/11、.NET 8 SDK。

```powershell
powershell -ExecutionPolicy Bypass -File scripts/fetch-ffmpeg.ps1
dotnet build GongyuPcUploader.csproj
```

`ffmpeg.exe` 约 163MB，超过 GitHub 单文件限制，所以不进仓库；构建前用上面的脚本下载到 `Assets/ffmpeg.exe`。

## 发布

```powershell
dotnet publish GongyuPcUploader.csproj -c Release -r win-x64 --self-contained true
```

## 已脱敏

默认服务器地址已改为 `your-server.example.com`，首次打开在设置页填自己的服务器地址和接入码。

仓库不包含 `bin/`、`obj/`、`dist/`、安装包和真实令牌。
