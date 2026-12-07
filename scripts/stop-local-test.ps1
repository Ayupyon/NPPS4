# Windows PowerShell 5.1 compatible. -CheckOnly never stops processes.
param([switch]$CheckOnly)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'start-local-test.ps1') -NoClipboard

function Send-ServerShutdown($Target, $Servers) {
    $fresh = Get-CimInstance Win32_Process -Filter "ProcessId = $($Target.ProcessId)"
    if (-not $fresh) { return }
    if (-not (Test-ServerProcess $fresh) -or (Get-CreationStamp $fresh) -ne (Get-CreationStamp $Target)) {
        throw '服务器进程身份已变化，未发送关闭信号。'
    }
    $python = Join-Path $script:Repo 'venv\Scripts\python.exe'
    $signal = @'
import ctypes, os, sys, time
kernel = ctypes.WinDLL('kernel32', use_last_error=True)
kernel.FreeConsole()
if not kernel.AttachConsole(int(sys.argv[1])):
    raise OSError(ctypes.get_last_error(), 'Cannot attach server console; use Ctrl+C in its original terminal')
try:
    allowed = {int(value) for value in sys.argv[2].split(',')} | {os.getpid()}
    members = (ctypes.c_ulong * 128)()
    count = kernel.GetConsoleProcessList(members, 128)
    if not count or count > 128 or any(members[i] not in allowed for i in range(count)):
        raise RuntimeError('Shared console detected; use Ctrl+C in the original server terminal')
    if not kernel.SetConsoleCtrlHandler(None, True):
        raise OSError(ctypes.get_last_error(), 'Cannot protect signal helper')
    if not kernel.GenerateConsoleCtrlEvent(0, 0):
        raise OSError(ctypes.get_last_error(), 'Cannot signal server')
    time.sleep(0.5)
finally:
    kernel.FreeConsole()
'@
    & $python -c $signal ([string]$Target.ProcessId) (($Servers | ForEach-Object { $_.ProcessId }) -join ',')
    if ($LASTEXITCODE -ne 0) {
        throw '未能正常通知服务器退出，未强制结束进程。请在原服务器窗口按 Ctrl+C。'
    }
}

function Invoke-StopLauncher {
    $guard = [Threading.Mutex]::new($false, 'Local\NPPS4-OneClick-Port-51376')
    $acquired = $false
    try {
        try { $acquired = $guard.WaitOne(0) } catch [Threading.AbandonedMutexException] { $acquired = $true }
        if (-not $acquired) { throw '另一个启动或关服窗口正在操作，请等待它完成。' }
        $listener = Get-ServerListener
        $servers = @(Get-ServerProcesses)
        $tunnels = @(Get-TunnelProcesses)
        $alternate = Get-AlternateTunnel
        $record = $null
        if (Test-Path -LiteralPath $script:StatePath) {
            $record = Get-Content -LiteralPath $script:StatePath -Raw | ConvertFrom-Json
        }
        if ($tunnels.Count -gt 1) { throw '发现多个测试服隧道，未关闭任何进程；请先确认运行状态。' }
        if ($tunnels.Count -eq 1 -and -not (Test-RecordedTunnel $tunnels[0] $record.tunnel)) {
            throw '当前隧道与启动记录不匹配，未关闭任何进程。请在原隧道窗口按 Ctrl+C。'
        }
        $target = $null
        if ($servers.Count) {
            $parents = @($servers | ForEach-Object { $_.ParentProcessId })
            $leaves = @($servers | Where-Object { $_.ProcessId -notin $parents })
            if ($leaves.Count -ne 1) { throw '发现多组服务器进程，未关闭任何进程；请先确认运行状态。' }
            $target = $leaves[0]
            if ($listener -and $listener.OwningProcess -ne $target.ProcessId) { throw '监听端口与服务器进程不一致，已停止操作。' }
        } elseif ($listener) { throw '服务器进程状态已变化，请重新运行关服脚本。' }
        if ($CheckOnly) {
            if ($target) { Write-Host "检查通过：将正常关闭服务器 PID $($target.ProcessId)。" }
            else { Write-Host '服务器当前未运行。' }
            if ($tunnels.Count) { Write-Host "检查通过：将关闭配套隧道 PID $($tunnels[0].ProcessId)。" }
            else { Write-Host '隧道当前未运行。' }
            Invoke-AlternateCommand -Action Stop -CheckOnly
            Write-Host '仅检查，没有停止进程。'
            return
        }
        if ($target) {
            Write-Host '正在通知服务器正常退出，等待当前请求处理完成……'
            Send-ServerShutdown $target $servers
            $deadline = (Get-Date).AddSeconds(60)
            do {
                $remaining = @(Get-ServerProcesses)
                $listener = Get-ServerListener
                if (-not $remaining.Count -and -not $listener) { break }
                Start-Sleep -Seconds 1
            } while ((Get-Date) -lt $deadline)
            if ($remaining.Count -or $listener) {
                throw '服务器仍在退出中，未强制结束，也未关闭隧道。请查看服务器日志，稍后再试。'
            }
            Write-Host '服务器已正常退出。'
        } else { Write-Host '服务器已关闭，无需重复操作。' }
        if ($tunnels.Count) {
            $fresh = Get-CimInstance Win32_Process -Filter "ProcessId = $($tunnels[0].ProcessId)"
            if ($fresh) {
                if (-not (Test-RecordedTunnel $fresh $record.tunnel)) { throw '隧道进程身份已变化，未关闭它。' }
                Stop-Process -Id $fresh.ProcessId -ErrorAction Stop
                Wait-Process -Id $fresh.ProcessId -Timeout 10 -ErrorAction SilentlyContinue
                $still = Get-CimInstance Win32_Process -Filter "ProcessId = $($fresh.ProcessId)"
                if ($still -and (Test-RecordedTunnel $still $record.tunnel)) { throw '隧道尚未退出，请查看日志。' }
            }
            Write-Host 'Cloudflare 隧道已关闭。'
        } else { Write-Host '隧道已关闭，无需重复操作。' }
        Invoke-AlternateCommand -Action Stop
        if (Test-Path -LiteralPath $script:Runtime) {
            Save-State ([pscustomobject]@{version=1;server_pid=$null;tunnel=$null;stopped_utc=[DateTime]::UtcNow.ToString('o')})
            foreach ($name in 'public-url.txt', 'lan-url.txt') {
                $urlFile = Join-Path $script:Runtime $name
                if (Test-Path -LiteralPath $urlFile) { Remove-Item -LiteralPath $urlFile }
            }
        }
        Write-Host ''
        Write-Host '关服完成。账号数据、配置和日志均保留。' -ForegroundColor Green
        Write-Host '下次双击「SIF测试服一键启动」即可开服，届时请使用新显示的同 Wi-Fi 或公网地址。'
    } finally {
        if ($acquired) { $guard.ReleaseMutex() }
        $guard.Dispose()
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    try { Invoke-StopLauncher }
    catch { Write-Host ("关服未完成：" + $_.Exception.Message) -ForegroundColor Red; exit 1 }
}
