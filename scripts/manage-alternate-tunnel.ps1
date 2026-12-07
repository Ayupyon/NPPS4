param([ValidateSet('Start','Status','Stop')][string]$Action = 'Status', [switch]$NoClipboard, [switch]$CheckOnly)
$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'alternate-tunnel.ps1')
try { Invoke-AlternateCommand -Action $Action -NoClipboard:$NoClipboard -CheckOnly:$CheckOnly }
catch { Write-Host ("备用入口操作未完成：" + $_.Exception.Message) -ForegroundColor Red; exit 1 }
