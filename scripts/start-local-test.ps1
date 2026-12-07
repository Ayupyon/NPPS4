# Windows PowerShell 5.1 compatible. Runtime state lives in ignored data/launcher.
param([switch]$NoClipboard)

$ErrorActionPreference = 'Stop'
. (Join-Path $PSScriptRoot 'alternate-tunnel.ps1')
$script:Repo = Split-Path -Parent $PSScriptRoot
$script:Port = 51376
$script:Origin = 'http://127.0.0.1:51376'
$script:Runtime = Join-Path $script:Repo 'data\launcher'
$script:StatePath = Join-Path $script:Runtime 'state.json'

function Get-ServerProcesses {
    @(Get-CimInstance Win32_Process -Filter "Name = 'python.exe'" | Where-Object { Test-ServerProcess $_ })
}

function Test-ServerProcess($Process) {
    if (-not $Process -or -not $Process.CommandLine) { return $false }
    $python = [regex]::Escape((Join-Path $script:Repo 'venv\Scripts\python.exe'))
    return $Process.CommandLine -match ('^"?' + $python + '"?\s+-m\s+npps4\s+run(?:\s|$)') -and
        $Process.CommandLine -match '(?:^|\s)--port(?:=|\s+)51376(?:\s|$)'
}

function Get-ServerListener {
    # Enumerating listeners avoids treating an access/inspection error as an unused port.
    $listeners = @(Get-NetTCPConnection -State Listen | Where-Object { $_.LocalPort -eq $script:Port })
    foreach ($item in $listeners) {
        $process = Get-CimInstance Win32_Process -Filter "ProcessId = $($item.OwningProcess)"
        if (-not (Test-ServerProcess $process)) {
            throw "端口 $script:Port 被其他程序占用（PID $($item.OwningProcess)），未启动第二个服务器，也未关闭该程序。"
        }
    }
    if ($listeners.Count) { return $listeners[0] }
    return $null
}

function Get-TunnelProcesses {
    @(Get-CimInstance Win32_Process -Filter "Name = 'cloudflared.exe'" | Where-Object {
        $_.CommandLine -match '(?:^|\s)tunnel(?:\s|$)' -and
        $_.CommandLine -match '(?:^|\s)--url(?:=|\s+)"?http://(?:127\.0\.0\.1|localhost):51376/?"?(?:\s|$)'
    })
}

function Get-CreationStamp($Process) {
    return $Process.CreationDate.ToUniversalTime().ToString('o')
}

function Test-RecordedTunnel($Process, $Record) {
    if ($null -eq $Record -or $Record.pid -ne $Process.ProcessId) { return $false }
    try {
        # PowerShell 7 may deserialize JSON timestamps as DateTime; 5.1 keeps strings.
        $recorded = ([DateTimeOffset]$Record.created_utc).UtcDateTime.Ticks
        return $recorded -eq $Process.CreationDate.ToUniversalTime().Ticks
    } catch { return $false }
}

function Save-State($State) {
    $temp = $script:StatePath + '.tmp'
    $State | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $temp -Encoding UTF8
    Move-Item -LiteralPath $temp -Destination $script:StatePath -Force
}

function Find-Cloudflared {
    $candidates = @(
        $env:NPPS4_CLOUDFLARED,
        (Join-Path $script:Repo 'cloudflared.exe'),
        (Join-Path $script:Repo 'data\tools\cloudflared.exe')
    )
    $command = Get-Command cloudflared.exe -ErrorAction SilentlyContinue
    if ($command) { $candidates += $command.Source }
    foreach ($candidate in $candidates) {
        if ($candidate -and (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    throw '未找到 cloudflared.exe。请放在仓库根目录或 data\tools 下，或设置 NPPS4_CLOUDFLARED 为程序完整路径。'
}

function Find-TunnelUrl($Record, $Process) {
    if ($Record.url -match '^https://[a-z0-9-]+\.trycloudflare\.com$' -and
        $Record.url -ne 'https://api.trycloudflare.com') { return $Record.url }
    $logs = @($Record.stdout_log, $Record.stderr_log)
    if ($Process.CommandLine -match '--logfile(?:=|\s+)(?:"([^"]+)"|(\S+))') {
        if ($Matches[1]) { $logs += $Matches[1] } else { $logs += $Matches[2] }
    }
    foreach ($log in $logs) {
        if ($log -and (Test-Path -LiteralPath $log -PathType Leaf)) {
            $content = Get-Content -LiteralPath $log -Tail 200 | Out-String
            $urls = @([regex]::Matches($content, 'https://[a-z0-9-]+\.trycloudflare\.com') |
                ForEach-Object { $_.Value } | Where-Object { $_ -ne 'https://api.trycloudflare.com' })
            if ($urls.Count) { return $urls[-1] }
        }
    }
    return $null
}

function Wait-LocalServer {
    $deadline = (Get-Date).AddSeconds(120)
    do {
        $listener = Get-ServerListener
        if ($listener) {
            try {
                $response = Invoke-WebRequest -UseBasicParsing -Uri "$script:Origin/" -TimeoutSec 5
                if ($response.StatusCode -eq 200) { return $response }
            } catch { }
        }
        if (-not @(Get-ServerProcesses).Count) { throw "服务器已退出，请查看 $script:Runtime 中最新的 server 日志。" }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    throw "服务器尚未就绪。没有重复启动，请查看 $script:Runtime 中的 server 日志后再次双击。"
}

function Confirm-PublicUrl([string]$Url, [string]$LocalContent) {
    for ($attempt = 0; $attempt -lt 12; $attempt++) {
        try {
            $response = Invoke-WebRequest -UseBasicParsing -Uri ($Url + '/?launcher=' + [guid]::NewGuid().ToString('N')) -TimeoutSec 5 -Headers @{'Cache-Control'='no-cache'}
            if ($response.StatusCode -eq 200 -and $response.Content -eq $LocalContent) { return $true }
        } catch { }
        Start-Sleep -Seconds 1
    }
    return $false
}

function Get-LanUrls([string]$LocalContent) {
    $cards = @(Get-NetAdapter -Physical | Where-Object Status -eq 'Up' |
        Sort-Object @{Expression={ if ($_.MediaType -match '802\.11') { 0 } else { 1 } }}, ifIndex)
    foreach ($card in $cards) {
        $addresses = Get-NetIPAddress -AddressFamily IPv4 -InterfaceIndex $card.ifIndex -ErrorAction SilentlyContinue |
            Where-Object { $_.AddressState -eq 'Preferred' -and -not $_.SkipAsSource -and
                $_.IPAddress -notmatch '^(127\.|169\.254\.|0\.)' }
        foreach ($address in $addresses) {
            $url = 'http://{0}:{1}' -f $address.IPAddress, $script:Port
            $response = $null
            $reader = $null
            try {
                $request = [Net.HttpWebRequest]::Create($url + '/')
                $request.Proxy = $null
                $request.Timeout = 3000
                $request.ReadWriteTimeout = 3000
                $response = $request.GetResponse()
                $reader = [IO.StreamReader]::new($response.GetResponseStream())
                if ($response.StatusCode -eq 200 -and $reader.ReadToEnd() -ceq $LocalContent) { $url }
            } catch {
                Write-Verbose ("无法通过 {0} 访问游戏服务：{1}" -f $url, $_.Exception.Message)
            } finally {
                if ($reader) { $reader.Dispose() }
                if ($response) { $response.Dispose() }
            }
        }
    }
}

function Get-TunnelExitMessage($LogPath) {
    if ($LogPath -and (Test-Path -LiteralPath $LogPath -PathType Leaf)) {
        if ((Get-Content -LiteralPath $LogPath -Tail 12) -match 'status 429\b') {
            return "Cloudflare 暂时限制申请新地址（HTTP 429）。日志：$LogPath"
        }
        return "隧道进程已退出。日志：$LogPath"
    }
    return '隧道进程已退出，请查看隧道日志。'
}

function Start-PublicAccess($state, $local) {
    $tunnels = @(Get-TunnelProcesses)
    if ($tunnels.Count -gt 1) { throw '已发现多个指向本机测试服的隧道，请先检查它们；本次不会再创建隧道。' }
    if ($tunnels.Count) {
        $tunnel = $tunnels[0]
        Write-Host "复用正在运行的 Cloudflare 隧道（PID $($tunnel.ProcessId)）。"
        if (-not (Test-RecordedTunnel $tunnel $state.tunnel)) {
            # Never associate a stale URL with a recycled process identifier.
            $state.tunnel = [pscustomobject]@{pid=$tunnel.ProcessId; created_utc=(Get-CreationStamp $tunnel); url=$null; stdout_log=$null; stderr_log=$null}
        }
    } else {
        # Recheck after server startup, which can take a while.
        if (@(Get-TunnelProcesses).Count) { throw '等待服务器期间已有隧道启动，请再次双击以复用它。' }
        $state.tunnel = $null
        Save-State $state
        $cloudflared = Find-Cloudflared
        Write-Host '正在启动 Cloudflare 临时隧道……'
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
        $stdout = Join-Path $script:Runtime "tunnel-$stamp.stdout.log"
        $stderr = Join-Path $script:Runtime "tunnel-$stamp.stderr.log"
        $started = Start-Process -FilePath $cloudflared -ArgumentList @('tunnel','--url',$script:Origin) -WorkingDirectory $script:Repo -WindowStyle Hidden -RedirectStandardOutput $stdout -RedirectStandardError $stderr -PassThru
        $tunnel = Get-CimInstance Win32_Process -Filter "ProcessId = $($started.Id)"
        if (-not $tunnel) { throw (Get-TunnelExitMessage $stderr) }
        $state.tunnel = [pscustomobject]@{pid=$tunnel.ProcessId; created_utc=(Get-CreationStamp $tunnel); url=$null; stdout_log=$stdout; stderr_log=$stderr}
    }
    Save-State $state
    $deadline = (Get-Date).AddSeconds(60)
    do {
        $url = Find-TunnelUrl $state.tunnel $tunnel
        if ($url) { break }
        if (-not (Get-CimInstance Win32_Process -Filter "ProcessId = $($tunnel.ProcessId)")) { throw (Get-TunnelExitMessage $state.tunnel.stderr_log) }
        if (-not $state.tunnel.stderr_log -and $tunnel.CommandLine -notmatch '--logfile(?:=|\s+)') {
            throw '检测到手动启动的隧道，但没有可读取的 URL 记录。请从原隧道窗口查看地址；本次没有创建重复隧道。'
        }
        Start-Sleep -Seconds 2
    } while ((Get-Date) -lt $deadline)
    if (-not $url) { throw "尚未获取公网 URL，请查看 $script:Runtime 中的 tunnel 日志；进程仍在时再次双击会复用。" }
    $state.tunnel.url = $url
    Save-State $state
    Write-Host '正在验证公网连接……'
    if (-not (Confirm-PublicUrl $url $local.Content)) {
        throw "本机正常，但公网暂未验证通过：$url。未重启已有进程，请检查隧道日志或稍后重试。"
    }
    $url | Set-Content -LiteralPath (Join-Path $script:Runtime 'public-url.txt') -Encoding ASCII
    Write-Host ''
    Write-Host 'Cloudflare 临时公网地址（重建隧道可能换址）：' -ForegroundColor Green
    Write-Host $url -ForegroundColor Cyan
    if (-not $NoClipboard) {
        try { Set-Clipboard -Value $url; Write-Host '地址已复制到剪贴板。' } catch { Write-Host '可从上面手动复制地址。' }
    }
}

function Show-ServerEntranceSummary($State, [bool]$PublicReady, [bool]$AlternateReady) {
    Write-Host ''
    Write-Host '========== 测试服公网连接地址 ==========' -ForegroundColor Green
    Write-Host '[主通道] Cloudflare' -ForegroundColor Green
    if ($PublicReady -and $State.tunnel.url -match '^https://[a-z0-9-]+\.trycloudflare\.com$') {
        Write-Host ([string]$State.tunnel.url) -ForegroundColor Cyan
        Write-Host ('客户端配置：' + $State.tunnel.url + '/server_info.json') -ForegroundColor Cyan
    } else {
        Write-Host '本次连接检查未通过，请查看上方提示。' -ForegroundColor Yellow
    }
    Write-Host ''
    Write-Host '[备用通道] Serveo' -ForegroundColor Green
    try {
        $current = Get-AlternateTunnel
        if (Test-AlternateReady $current) {
            $url = [string]$current.State.public_url
            Write-Host $url -ForegroundColor Cyan
            Write-Host ('客户端配置：' + $url + '/server_info.json') -ForegroundColor Cyan
            if (-not $AlternateReady) {
                Write-Host '通道已取得地址，但本次连接检查未通过，请稍后重试。' -ForegroundColor Yellow
            }
        } else {
            Write-Host '备用通道尚未就绪，请查看上方提示。' -ForegroundColor Yellow
        }
    } catch {
        Write-Host ('无法读取备用地址：' + $_.Exception.Message) -ForegroundColor Yellow
    }
    Write-Host ''
    Write-Host '两个通道共用账号和进度；客户端需手动选择入口。'
    Write-Host 'Serveo 待手机验收；脚本无运行时限，不自动重连。查看地址：Show-Alternate-Tunnel.cmd'
    Write-Host '单独开启备用：Start-Alternate-Tunnel.cmd；单独关闭备用：Stop-Alternate-Tunnel.cmd'
    Write-Host '========================================'
}

function Start-ServerEntrances($State, $Local, [bool]$LanReady) {
    $publicReady = $false
    $alternateReady = $false
    try {
        Start-PublicAccess $State $Local
        $publicReady = $true
    } catch {
        Remove-Item -LiteralPath (Join-Path $script:Runtime 'public-url.txt') -Force -ErrorAction SilentlyContinue
        Write-Warning ("Cloudflare 入口未就绪：" + $_.Exception.Message)
    }
    try {
        Invoke-AlternateCommand -Action Start -NoClipboard:($NoClipboard -or $publicReady)
        $alternateReady = $true
    } catch {
        Write-Warning ("Serveo 备用入口未就绪：" + $_.Exception.Message)
    }
    Show-ServerEntranceSummary $State $publicReady $alternateReady
    if (-not $publicReady -and -not $alternateReady -and -not $LanReady) {
        throw '服务器已启动，但公网、备用及局域网入口均未验证通过；请检查上述提示。再次双击会复用已有进程。'
    }
    if (-not $publicReady -and $alternateReady) {
        Write-Host 'Cloudflare 暂不可用，可先使用上面的备用配置地址。' -ForegroundColor Green
    }
}

function Invoke-Launcher {
    $mutex = [Threading.Mutex]::new($false, 'Local\NPPS4-OneClick-Port-51376')
    $locked = $false
    try {
        try { $locked = $mutex.WaitOne(0) } catch [Threading.AbandonedMutexException] { $locked = $true }
        if (-not $locked) { throw '另一个启动窗口正在检查或启动服务，请等待那个窗口完成。' }
        $python = Join-Path $script:Repo 'venv\Scripts\python.exe'
        $config = Join-Path $script:Repo 'config.toml'
        foreach ($file in @($python, $config)) {
            if (-not (Test-Path -LiteralPath $file -PathType Leaf)) { throw "缺少文件：$file" }
        }
        New-Item -ItemType Directory -Path $script:Runtime -Force | Out-Null
        $state = [pscustomobject]@{version=1; server_pid=$null; tunnel=$null}
        if (Test-Path -LiteralPath $script:StatePath) {
            try { $state = Get-Content -LiteralPath $script:StatePath -Raw | ConvertFrom-Json }
            catch { throw "启动记录无法读取：$script:StatePath。为避免重复启动，本次停止。" }
            if ($state.version -ne 1) { throw '不支持的启动记录版本，未启动任何进程。' }
        }
        $listener = Get-ServerListener
        if ($listener) {
            Write-Host "复用正在运行的服务器（PID $($listener.OwningProcess)）。"
        } elseif (@(Get-ServerProcesses).Count) {
            Write-Host '检测到服务器正在启动，等待就绪，不重复启动。'
        } else {
            Write-Host '正在启动服务器，沿用仓库中的 config.toml……'
            $stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
            $oldConfig = $env:NPPS4_CONFIG
            $previousMedleyDirectory = $env:NPPS4_MF_PACKAGE_DIRECTORY
            $oldEncoding = $env:PYTHONUTF8
            $oldBuffering = $env:PYTHONUNBUFFERED
            try {
                $env:NPPS4_CONFIG = $config
                $env:NPPS4_MF_PACKAGE_DIRECTORY = Join-Path $script:Repo 'resources/events/medley_51376'
                $env:PYTHONUTF8 = '1'
                $env:PYTHONUNBUFFERED = '1'
                $started = Start-Process -FilePath $python -ArgumentList @('-m','npps4','run','--host','0.0.0.0','--port','51376') -WorkingDirectory $script:Repo -WindowStyle Hidden -RedirectStandardOutput (Join-Path $script:Runtime "server-$stamp.stdout.log") -RedirectStandardError (Join-Path $script:Runtime "server-$stamp.stderr.log") -PassThru
                $state.server_pid = $started.Id
                Save-State $state
            } finally {
                $env:NPPS4_CONFIG = $oldConfig
                $env:NPPS4_MF_PACKAGE_DIRECTORY = $previousMedleyDirectory
                $env:PYTHONUTF8 = $oldEncoding
                $env:PYTHONUNBUFFERED = $oldBuffering
            }
        }
        $local = Wait-LocalServer
        try {
            & $python (Join-Path $script:Repo 'tools\online_monitor.py') --start-collector
            if ($LASTEXITCODE -ne 0) { throw '在线人数采集器启动失败，请查看 data\online-monitor\collector.log。' }
            Write-Host '在线人数后台采集已启用；双击 Online-Monitor.cmd 可查看人数和峰值。'
        } catch {
            Write-Warning $_.Exception.Message
        }
        $state.server_pid = (Get-ServerListener).OwningProcess
        Save-State $state
        $lanReady = $false
        $lanFile = Join-Path $script:Runtime 'lan-url.txt'
        try {
            if ((Get-ServerListener).LocalAddress -eq '127.0.0.1') {
                throw '当前进程只监听本机。请手动关服后再开服一次，启用局域网监听。'
            }
            $urls = @(Get-LanUrls $local.Content)
            if (-not $urls.Count) { throw '未检测到可连接本服务的局域网 IPv4 地址。' }
            $urls | Set-Content -LiteralPath $lanFile -Encoding ASCII
            $lanReady = $true
            Write-Host '同 Wi-Fi 地址（手机与开服电脑连接同一路由器）：' -ForegroundColor Green
            foreach ($url in $urls) { Write-Host $url -ForegroundColor Cyan }
        } catch {
            Write-Warning ("局域网入口未就绪：" + $_.Exception.Message)
            Remove-Item -LiteralPath $lanFile -Force -ErrorAction SilentlyContinue
        }
        Start-ServerEntrances $state $local $lanReady
        Write-Host "日志和地址文件：$script:Runtime"
        Write-Host '关闭本启动窗口不会关闭后台服务器或隧道。再次双击会复用它们。'
    } finally {
        if ($locked) { $mutex.ReleaseMutex() }
        $mutex.Dispose()
    }
}

if ($MyInvocation.InvocationName -ne '.') {
    try { Invoke-Launcher }
    catch { Write-Host ("启动未完成：" + $_.Exception.Message) -ForegroundColor Red; exit 1 }
}
