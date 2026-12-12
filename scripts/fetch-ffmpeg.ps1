<#
下载 Windows 版 ffmpeg 到 Assets/ffmpeg.exe。
仓库不收录 163MB 的二进制文件，构建前先运行本脚本。
固定使用生产同版本 N-128837-g986bab2b47-20261112，并校验 SHA256。
用法：powershell -ExecutionPolicy Bypass -File scripts/fetch-ffmpeg.ps1
#>
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $PSScriptRoot
$dest = Join-Path $root 'Assets\ffmpeg.exe'
$url = 'https://github.com/liangjuntao0823/gygjxm/releases/download/pc-ffmpeg-N-128837/ffmpeg.exe'
$sha = '6f13c08368004a644a0ce8736b9fcf6ce079703c5ea9926f4640f4aa7b4cd845'
if (Test-Path $dest) {
    $actual = (Get-FileHash $dest -Algorithm SHA256).Hash.ToLower()
    if ($actual -eq $sha) {
        Write-Host "ffmpeg already exists and matches: $dest"
        exit 0
    }
    Remove-Item $dest -Force
}
Write-Host "Downloading $url"
Invoke-WebRequest -Uri $url -OutFile $dest -UseBasicParsing
$actual = (Get-FileHash $dest -Algorithm SHA256).Hash.ToLower()
if ($actual -ne $sha) {
    Remove-Item $dest -Force -ErrorAction SilentlyContinue
    throw "ffmpeg SHA256 mismatch: $actual"
}
Write-Host "Saved and verified: $dest"
