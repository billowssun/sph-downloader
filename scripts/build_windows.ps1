# 在 Windows 上打出可双击的窗口程序。需要已安装 .NET 8 SDK。
$ErrorActionPreference = "Stop"
$Root = Resolve-Path (Join-Path $PSScriptRoot "..")
$Stage = Join-Path $Root "dist\视频号下载-Windows"
$Zip = Join-Path $Root "dist\sph-downloader-Windows.zip"

if (Test-Path $Stage) { Remove-Item -Recurse -Force $Stage }
New-Item -ItemType Directory -Force -Path $Stage | Out-Null

dotnet publish (Join-Path $Root "windows\SphDl.csproj") `
  -c Release -r win-x64 --self-contained true `
  -o $Stage
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Copy-Item (Join-Path $Root "sph.py") (Join-Path $Stage "sph.py")
$Code = Join-Path $Stage "sphdl"
New-Item -ItemType Directory -Force -Path $Code | Out-Null
Copy-Item (Join-Path $Root "sphdl\*") $Code -Recurse -Force
Get-ChildItem $Code -Recurse -Directory -Filter __pycache__ | Remove-Item -Recurse -Force

if (Test-Path $Zip) { Remove-Item -Force $Zip }
Compress-Archive -Path $Stage -DestinationPath $Zip
Write-Output "已生成：$Zip"
