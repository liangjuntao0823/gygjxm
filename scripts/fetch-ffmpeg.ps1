<#
下载 Windows 版 ffmpeg 到 Assets/ffmpeg.exe。
仓库不收录 163MB 的二进制文件，构建前先运行本脚本。
用法：powershell -ExecutionPolicy Bypass -File scripts/fetch-ffmpeg.ps1
#>
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$dest = Join-Path $root 'Assets\ffmpeg.exe'
if (Test-Path $dest) {
    Write-Host "ffmpeg already exists: $dest"
    exit 0
}
$cache = Join-Path $env:TEMP 'ffmpeg-release-essentials.zip'
$url = 'https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip'
Write-Host "Downloading $url"
Invoke-WebRequest -Uri $url -OutFile $cache -UseBasicParsing
$tmp = Join-Path $env:TEMP ('ffmpeg-extract-' + [guid]::NewGuid().ToString('N'))
Expand-Archive -Path $cache -DestinationPath $tmp -Force
$exe = Get-ChildItem -Path $tmp -Recurse -Filter 'ffmpeg.exe' | Select-Object -First 1
if (-not $exe) { throw 'ffmpeg.exe not found in downloaded archive' }
Copy-Item $exe.FullName $dest -Force
Remove-Item $tmp -Recurse -Force
Write-Host "Saved: $dest"
