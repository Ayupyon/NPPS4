# Windows PowerShell 5.1 compatible. Dot-source this library; it has no startup side effects.
$script:AlternateRepo = Split-Path -Parent $PSScriptRoot
$script:AlternateRuntime = Join-Path $script:AlternateRepo 'data\launcher\serveo'
$script:AlternateRunner = Join-Path $script:AlternateRepo 'tools\serveo_tunnel.py'
$script:AlternateAddress = Join-Path $script:AlternateRepo 'data\launcher\alternate-url.txt'

function Read-AlternateRecord([string]$Runtime, [string]$Runner) {
    $stateFile = Join-Path $Runtime 'state.json'
    if (-not (Test-Path -LiteralPath $stateFile -PathType Leaf)) { return $null }
    try { $entry = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json }
    catch { throw "Serveo 状态无法读取：$stateFile；为避免重复启动，请先检查该文件。" }
    if ($entry.schema_version -ne 1 -or $entry.provider -ne 'serveo' -or $entry.local_port -ne 51376 -or -not $entry.supervisor_pid) {
        throw 'Serveo 状态与51376测试服不匹配。'
    }
    $process = Get-CimInstance Win32_Process -Filter "ProcessId = $([int]$entry.supervisor_pid)"
    if (-not $process) { return $null }
    $expectedPath = [IO.Path]::GetFullPath($Runner)
    $pattern = '(?:^|\s)"?' + [regex]::Escape($expectedPath) + '"?(?:\s|$)'
    if ($process.Name -notmatch '^python(?:w)?\.exe$' -or $process.CommandLine -notmatch $pattern) { return $null }
    $started = ([DateTimeOffset]$entry.started_utc).UtcDateTime
    if ([Math]::Abs(($started - $process.CreationDate.ToUniversalTime()).TotalSeconds) -gt 5) { return $null }
    return [pscustomobject]@{Runtime=$Runtime; Runner=$Runner; State=$entry; Process=$process}
}

function Get-AlternateTunnel {
    # Deliberately do not adopt old localhost.run or the independent diagnostic service.
    Read-AlternateRecord $script:AlternateRuntime $script:AlternateRunner
}

function Test-AlternateReady($Record) {
    return $Record -and $Record.State.status -eq 'ready' -and
        $Record.State.public_url -match '^https://[a-z0-9-]+\.(?:serveousercontent\.com|serveo\.net)$'
}

function Confirm-AlternateUrl([string]$Url) {
    if ($Url -notmatch '^https://[a-z0-9-]+\.(?:serveousercontent\.com|serveo\.net)$') { return $false }
    $reply = Invoke-WebRequest -UseBasicParsing -Uri ($Url + '/server_info.json') -TimeoutSec 10 -Headers @{'Cache-Control'='no-cache';'Accept'='application/json'}
    if ([string]$reply.Headers['Content-Type'] -notmatch '^application/json') { return $false }
    $info = $reply.Content | ConvertFrom-Json
    if ($reply.StatusCode -ne 200 -or $info.mf_test_instance -ne 'github-51376' -or $info.domain -ne $Url) { return $false }
    foreach ($name in 'maintenance_uri', 'update_uri', 'login_news_uri', 'locked_user_uri') {
        if (-not ([string]$info.$name).StartsWith($Url + '/', [StringComparison]::Ordinal)) { return $false }
    }
    if (-not $info.api_uri -or @($info.api_uri.PSObject.Properties).Count -eq 0) { return $false }
    foreach ($property in $info.api_uri.PSObject.Properties) {
        if (-not ([string]$property.Value).StartsWith($Url + '/', [StringComparison]::Ordinal)) { return $false }
    }
    return $true
}

function Show-AlternateAddress($Record, [switch]$Copy) {
    if (-not (Test-AlternateReady $Record)) { throw '备用入口仍在启动或退出，暂时没有可用地址。' }
    $url = [string]$Record.State.public_url
    $url | Set-Content -LiteralPath $script:AlternateAddress -Encoding ASCII
    Write-Host ''
    Write-Host '备用公网入口（Serveo）：' -ForegroundColor Green
    Write-Host $url -ForegroundColor Cyan
    Write-Host '客户端配置地址：'
    Write-Host ($url + '/server_info.json') -ForegroundColor Cyan
    Write-Host '此入口待手机验收。浏览器首次访问可能需点击 Continue to Site。'
    Write-Host '无脚本运行时限；断线后停止，需手动重新开启。重新开启可能换址。'
    if ($Copy) {
        try { Set-Clipboard -Value ($url + '/server_info.json'); Write-Host '备用配置地址已复制到剪贴板。' }
        catch { Write-Host '可从上面手动复制地址。' }
    }
}

function Start-AlternateTunnel([switch]$NoClipboard) {
    $launchSince = [DateTime]::UtcNow
    $current = Get-AlternateTunnel
    if ($current) {
        Write-Host "复用正在运行的备用入口（PID $($current.Process.ProcessId)）。"
    } else {
        $python = Join-Path $script:AlternateRepo 'venv\Scripts\python.exe'
        foreach ($file in @($python, $script:AlternateRunner, (Join-Path $script:AlternateRepo 'tools\serveo_gateway.py'))) {
            if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "缺少文件：$file" }
        }
        $info = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:51376/server_info.json' -TimeoutSec 5
        if (($info.Content | ConvertFrom-Json).mf_test_instance -ne 'github-51376') { throw '请先启动51376测试服。' }
        if (@(Get-NetTCPConnection -State Listen | Where-Object LocalPort -eq 51496).Count) {
            throw '备用网关端口51496已被占用，但未找到匹配的管理记录；未启动重复进程。'
        }
        New-Item -ItemType Directory -Path $script:AlternateRuntime -Force | Out-Null
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
        Write-Host '正在启动 Serveo 免费备用入口……'
        Start-Process -FilePath $python -ArgumentList @('-u', ('"' + $script:AlternateRunner + '"')) -WorkingDirectory $script:AlternateRepo -WindowStyle Hidden -RedirectStandardOutput (Join-Path $script:AlternateRuntime "runner-$stamp.stdout.log") -RedirectStandardError (Join-Path $script:AlternateRuntime "runner-$stamp.stderr.log") | Out-Null
    }
    $deadline = (Get-Date).AddSeconds(45)
    do {
        $current = Get-AlternateTunnel
        if (Test-AlternateReady $current) { break }
        if ($current -and $current.State.status -in @('stopped','failed')) { throw 'Serveo 正在退出，请查看日志。' }
        $stateFile = Join-Path $script:AlternateRuntime 'state.json'
        if (-not $current -and (Test-Path -LiteralPath $stateFile)) {
            $last = Get-Content -LiteralPath $stateFile -Raw | ConvertFrom-Json
            if ($last.status -in @('stopped','failed') -and ([DateTimeOffset]$last.started_utc).UtcDateTime -ge $launchSince) {
                throw ('Serveo 未能启动：' + [string]$last.error + ' 日志：' + $script:AlternateRuntime)
            }
        }
        Start-Sleep -Seconds 1
    } while ((Get-Date) -lt $deadline)
    if (-not (Test-AlternateReady $current)) { throw "备用入口尚未就绪，请查看 $script:AlternateRuntime 中的日志；不要反复创建隧道。" }
    $verified = $false
    for ($attempt = 0; $attempt -lt 2; $attempt++) {
        try { $verified = Confirm-AlternateUrl $current.State.public_url } catch { $verified = $false }
        if ($verified) { break }
    }
    if (-not $verified) { throw '备用入口进程已运行，但公网配置验证未通过；保留进程，请稍后用备用启动脚本重试。' }
    Show-AlternateAddress $current -Copy:(-not $NoClipboard)
}

function Stop-AlternateTunnel([switch]$CheckOnly) {
    $current = Get-AlternateTunnel
    if (-not $current) {
        Write-Host '备用入口当前未运行。'
        if (-not $CheckOnly -and (Test-Path -LiteralPath $script:AlternateAddress)) { Remove-Item -LiteralPath $script:AlternateAddress }
        return
    }
    if ($CheckOnly) {
        Write-Host "检查通过：将关闭备用入口 PID $($current.Process.ProcessId)，不影响其他进程。"
        return
    }
    Set-Content -LiteralPath (Join-Path $current.Runtime 'stop.request') -Value 'stop this alternate entrance only' -Encoding ASCII
    $deadline = (Get-Date).AddSeconds(15)
    do {
        $remaining = Get-AlternateTunnel
        if (-not $remaining) { break }
        Start-Sleep -Milliseconds 250
    } while ((Get-Date) -lt $deadline)
    if ($remaining) { throw '备用入口仍在退出，未强制结束进程；请稍后查看状态。' }
    if (Test-Path -LiteralPath $script:AlternateAddress) { Remove-Item -LiteralPath $script:AlternateAddress }
    Write-Host 'Serveo 备用入口已关闭。'
}

function Invoke-AlternateCommand([ValidateSet('Start','Status','Stop')][string]$Action, [switch]$NoClipboard, [switch]$CheckOnly) {
    $guard = [Threading.Mutex]::new($false, 'Local\NPPS4-Alternate-Port-51376')
    $acquired = $false
    try {
        try { $acquired = $guard.WaitOne(0) } catch [Threading.AbandonedMutexException] { $acquired = $true }
        if (-not $acquired) { throw '另一个窗口正在管理备用入口，请等待它完成。' }
        switch ($Action) {
            'Start' { Start-AlternateTunnel -NoClipboard:$NoClipboard }
            'Stop' { Stop-AlternateTunnel -CheckOnly:$CheckOnly }
            'Status' {
                $current = Get-AlternateTunnel
                if (-not $current) {
                    if (Test-Path -LiteralPath $script:AlternateAddress) { Remove-Item -LiteralPath $script:AlternateAddress }
                    Write-Host 'Serveo 备用入口当前未运行；可双击 Start-Alternate-Tunnel.cmd 单独开启。'; return
                }
                if (-not (Confirm-AlternateUrl $current.State.public_url)) { throw '通道进程运行中，但当前公网配置检查未通过。' }
                Show-AlternateAddress $current
            }
        }
    } finally {
        if ($acquired) { $guard.ReleaseMutex() }
        $guard.Dispose()
    }
}
