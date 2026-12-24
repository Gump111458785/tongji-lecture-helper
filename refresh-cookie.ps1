$ErrorActionPreference = 'Stop'
try { chcp 65001 | Out-Null } catch { }
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
$env:PYTHONIOENCODING = 'utf-8'
$env:PYTHONUTF8 = '1'
# Refresh cookie.txt from WeChat's local Chromium cookie store.
# The cookie DB is locked by WeChatAppEx's NetworkService child process. Killing
# the whole WeChatAppEx tree crashes the open lecture page; stop only the
# network-service child so it restarts in the background and the page survives.
# 微信偶尔会在复制瞬间写库，导致某个 profile 复制失败；整轮重试 3 次。

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
$py = Join-Path $here '.venv\Scripts\python.exe'
$extractor = Join-Path $here 'tools\extract_cookie.py'
$profilesRoot = Join-Path $env:APPDATA 'Tencent\xwechat\radium\web\profiles'
$localState = Join-Path $env:APPDATA 'Tencent\xwechat\radium\web\Local State'

if (-not (Test-Path $py)) { Write-Host '[x] .venv missing, run setup.cmd first'; exit 1 }
if (-not (Test-Path $profilesRoot)) { Write-Host "[x] WeChat profile not found: $profilesRoot"; exit 1 }
if (-not (Test-Path $localState)) { Write-Host "[x] WeChat Local State not found: $localState"; exit 1 }

$tmpRoot = Join-Path $here '.cookie_tmp'
if (-not (Test-Path $tmpRoot)) {
    New-Item -ItemType Directory -Force -Path $tmpRoot | Out-Null
}
# 计划任务以 Limited 令牌运行，写系统 TEMP 可能被拒；放项目内，和 cookie.txt 同等可写
$tmp = Join-Path $tmpRoot ('tj_cookie_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Force -Path $tmp | Out-Null

try {
    $targets = @()
    foreach ($prof in Get-ChildItem $profilesRoot -Directory -ErrorAction SilentlyContinue) {
        $src = Join-Path $prof.FullName 'Network\Cookies'
        if (Test-Path $src) { $targets += , @($prof.Name, $src) }
    }

    $copied = 0
    $locked = 0
    function Copy-One($src, $dst) {
        try {
            $fs = [IO.File]::Open($src, 'Open', 'Read', ([IO.FileShare]::ReadWrite -bor [IO.FileShare]::Delete))
            $o = [IO.File]::Create($dst)
            $fs.CopyTo($o)
            $o.Close(); $fs.Close()
            return $true
        } catch {
            return $false
        }
    }
    function Stop-NetworkService {
        # Only the NetworkService utility, never the main browser/page process.
        Get-CimInstance Win32_Process -Filter "Name='WeChatAppEx.exe'" -ErrorAction SilentlyContinue |
            Where-Object { $_.CommandLine -like '*network.mojom.NetworkService*' } |
            ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
    }
    for ($round = 1; $round -le 3; $round++) {
        $copied = 0
        foreach ($t in $targets) {
            $name = $t[0]
            $src = $t[1]
            $dst = Join-Path $tmp ('cookies_' + $name)
            $done = $false
            for ($try = 0; $try -lt 6 -and -not $done; $try++) {
                if (Copy-One $src $dst) { $done = $true; break }
                if ($try -eq 0) { $locked++ }
                Stop-NetworkService
                # Chromium respawns the helper quickly; copy in the short unlocked window
                for ($i = 0; $i -lt 30 -and -not $done; $i++) {
                    if (Copy-One $src $dst) { $done = $true }
                    else { Start-Sleep -Milliseconds 5 }
                }
            }
            if ($done) { $copied++ }
        }
        if ($copied -eq $targets.Count) { break }
        Write-Host "[!] round $round copied $copied / $($targets.Count), retrying ..."
        Start-Sleep -Seconds 2
    }
    Write-Host "[*] copied $copied cookie databases (locked resolved $locked times)"

    if ($copied -eq 0) {
        Write-Host '[x] 一个库都没复制成功：微信可能正在写库，稍后重试，或先完全退出微信'
        exit 1
    }

    & $py $extractor $tmp $localState (Join-Path $here 'cookie.txt')
    $rc = $LASTEXITCODE
    if ($rc -ne 0) { exit $rc }
    Write-Host ''
    Write-Host '[*] verifying with doctor ...'
    $verify = (& (Join-Path $here 'tjh.cmd') doctor 2>&1 | Out-String)
    $vrc = $LASTEXITCODE
    Write-Host $verify
    if ($vrc -eq 0) { exit 0 }
    # 本机可能开着隧道/代理，连不上站点；这不影响 cookie 提取和推送，
    # 认证是否真的有效由服务器端自己判断，所以这里只警告不中断。
    if ($verify -match '网络错误|SSLError|timed out|Connection|EOF') {
        Write-Host '[!] 本机连不上站点（可能在隧道里），cookie 已提取，继续推送'
        exit 0
    }
    exit $vrc
}
finally {
    Remove-Item -Recurse -Force $tmp -ErrorAction SilentlyContinue
}
