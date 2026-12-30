# 自动注入 {YY}.{MMDD}.{HHMM} 编译版本号并构建纯后端 CLI 可执行文件
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot

$ver = (Get-Date).ToString('yy.MMdd.HHmm')
New-Item -ItemType Directory -Force -Path dist | Out-Null
Write-Host "Building XYQ-Studio CLI $ver ..."
go build -buildvcs=false -trimpath -ldflags "-s -w -X xyqstudio/internal/buildinfo.Version=$ver" -o dist\XYQ-Studio.exe .\cmd\xyq-studio
if ($LASTEXITCODE -ne 0) {
    Write-Error "go build failed with exit code $LASTEXITCODE"
    exit $LASTEXITCODE
}
Write-Host "Built dist\XYQ-Studio.exe (version $ver, $((Get-Item dist\XYQ-Studio.exe).Length) bytes)"
