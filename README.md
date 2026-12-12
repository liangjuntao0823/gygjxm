# 公寓管家 · Windows 上传工具

当前版本：`1.4.0`

## 构建

需要 Windows 10/11、.NET 8 SDK。

```powershell
powershell -ExecutionPolicy Bypass -File scripts/fetch-ffmpeg.ps1
dotnet build GongyuPcUploader.csproj
```

`ffmpeg.exe` 约 163MB，超过 GitHub 单文件限制，所以不进仓库；构建前用上面的脚本下载到 `Assets/ffmpeg.exe`；脚本固定下载生产同版本 `N-128837-g986bab2b47-20261112`，并校验 SHA256。

## 发布

```powershell
dotnet publish GongyuPcUploader.csproj -c Release -r win-x64 --self-contained true
```

## 生产配置

默认服务器地址为 `http://114.132.200.210:8082`，默认房源负责人是 `涛`，首次打开可在设置页修改。

仓库不包含 `bin/`、`obj/`、`dist/`、安装包和真实令牌。
