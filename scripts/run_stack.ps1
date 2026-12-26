# Launches the 4-Tier Industrial Tank Control & SIL SCADA stack on native Windows.
# Usage:
#   powershell -ExecutionPolicy Bypass -File .\scripts\run_stack.ps1
# Optional environment overrides:
#   $env:RENODE_BIN   = "E:\Renode\renode_1.17.1-portable\renode.exe"
#   $env:BACKEND_PORT = "8010"

$ErrorActionPreference = "Stop"

$RootDir     = Split-Path -Parent $PSScriptRoot
$LogDir      = Join-Path $RootDir ".run_logs"
$PidDir      = Join-Path $RootDir ".run_pids"
$VenvPy      = Join-Path $RootDir ".venv\Scripts\python.exe"
$VenvUvi     = Join-Path $RootDir ".venv\Scripts\uvicorn.exe"
$RescPath    = (Join-Path $RootDir "renode\tank_sil.resc") -replace "\\", "/"
$BackendPort = if ($env:BACKEND_PORT) { [int]$env:BACKEND_PORT } else { 8010 }

New-Item -ItemType Directory -Force -Path $LogDir, $PidDir | Out-Null

function Test-TcpPort {
    param([string]$TargetHost = "127.0.0.1", [int]$Port, [int]$TimeoutMs = 400)
    try {
        $client = New-Object System.Net.Sockets.TcpClient
        $iar = $client.BeginConnect($TargetHost, $Port, $null, $null)
        $ok = $iar.AsyncWaitHandle.WaitOne($TimeoutMs, $false)
        if ($ok -and $client.Connected) {
            $client.EndConnect($iar)
            $client.Close()
            return $true
        }
        $client.Close()
        return $false
    } catch {
        return $false
    }
}

function Wait-Http {
    param(
        [string]$Url,
        [int]$MaxAttempts = 40,
        [System.Diagnostics.Process]$Process = $null,
        [string]$ErrorLogPath = ""
    )
    for ($i = 0; $i -lt $MaxAttempts; $i++) {
        if ($Process -and $Process.HasExited) {
            $errDetail = ""
            if ($ErrorLogPath -and (Test-Path $ErrorLogPath)) {
                $errDetail = "`n--- Last lines of $ErrorLogPath ---`n" + ((Get-Content $ErrorLogPath -Tail 20) -join "`n")
            }
            throw "Process (PID $($Process.Id)) exited early with code $($Process.ExitCode) while waiting for $Url.$errDetail"
        }
        try {
            $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 2
            if ($resp.StatusCode -ge 200 -and $resp.StatusCode -lt 300) {
                return $true
            }
        } catch {}
        Start-Sleep -Milliseconds 300
    }
    return $false
}

function Find-Renode {
    if ($env:RENODE_BIN -and (Test-Path $env:RENODE_BIN)) { return $env:RENODE_BIN }
    $cmd = Get-Command renode -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        "E:\Renode\renode_1.17.1-portable\renode.exe",
        "C:\Program Files\Renode\bin\Renode.exe",
        "C:\Program Files (x86)\Renode\bin\Renode.exe",
        "E:\Renode\bin\Renode.exe",
        "$env:LOCALAPPDATA\Programs\Renode\bin\Renode.exe"
    )
    foreach ($c in $candidates) {
        if (Test-Path $c) { return $c }
    }
    foreach ($pattern in @("E:\Renode\*\renode.exe", "E:\Renode\*\bin\Renode.exe", "C:\Renode\*\renode.exe")) {
        $match = Get-ChildItem -Path $pattern -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($match) { return $match.FullName }
    }
    throw "Renode executable not found. Install Renode for Windows or set `$env:RENODE_BIN to its full path."
}

if (-not (Test-Path $VenvPy)) {
    throw "Python venv not found at $VenvPy. Run:`n  python -m venv .venv`n  .\.venv\Scripts\pip install -r requirements.txt"
}

foreach ($check in @(
    @{ Name = "Renode USART2"; Port = 3456 },
    @{ Name = "SCADA Backend"; Port = $BackendPort },
    @{ Name = "Physics Plant"; Port = 8001 },
    @{ Name = "ISA-101 HMI";   Port = 5173 }
)) {
    if (Test-TcpPort -Port $check.Port) {
        throw "Port $($check.Port) ($($check.Name)) is already in use. Stop any existing stack with .\scripts\stop_stack.ps1 or set `$env:BACKEND_PORT to a free port."
    }
}

# 0. Check PostgreSQL (backend still boots with SQLite WAL spool if PG is offline/auth fails)
if (Test-TcpPort -Port 5432) {
    Write-Host "[Tier 0] PostgreSQL reachable on 127.0.0.1:5432."
} else {
    Write-Host "[Tier 0] WARNING: PostgreSQL not listening on 127.0.0.1:5432. Backend will buffer to local SQLite WAL spool until PG starts." -ForegroundColor Yellow
}

# 1. Start Renode STM32F407VG SIL (USART2 :3456, Monitor :1234)
$RenodeBin = Find-Renode
Write-Host "[Tier 1] Starting Renode ($RenodeBin)..."
$renodeProc = Start-Process -FilePath $RenodeBin `
    -ArgumentList @("--disable-gui", "--plain", "--port", "1234", "--hide-log", "`"$RescPath`"") `
    -WorkingDirectory $RootDir `
    -RedirectStandardOutput (Join-Path $LogDir "renode.log") `
    -RedirectStandardError  (Join-Path $LogDir "renode.err.log") `
    -PassThru -WindowStyle Hidden
$renodeProc.Id | Set-Content (Join-Path $PidDir "renode.pid")

$renodeReady = $false
for ($i = 0; $i -lt 60; $i++) {
    if ($renodeProc.HasExited) {
        throw "Renode exited early with code $($renodeProc.ExitCode). Check $(Join-Path $LogDir 'renode.err.log')."
    }
    if (Test-TcpPort -Port 3456) {
        Write-Host "[Tier 1] Renode USART2 ready on 127.0.0.1:3456 (Monitor :1234)."
        $renodeReady = $true
        break
    }
    Start-Sleep -Milliseconds 300
}
if (-not $renodeReady) {
    throw "Timed out waiting for Renode USART2 on 127.0.0.1:3456."
}

# 3. Start Tier 3 SCADA Backend & Historian (:$BackendPort)
Write-Host "[Tier 3] Starting FastAPI SCADA Backend on :$BackendPort..."
$env:PYTHONPATH = $RootDir
$backendErrLog = Join-Path $LogDir "backend.err.log"
$backendProc = Start-Process -FilePath $VenvUvi `
    -ArgumentList @("backend.app.main:app", "--host", "127.0.0.1", "--port", "$BackendPort", "--log-level", "info") `
    -WorkingDirectory $RootDir `
    -RedirectStandardOutput (Join-Path $LogDir "backend.log") `
    -RedirectStandardError  $backendErrLog `
    -PassThru -WindowStyle Hidden
$backendProc.Id | Set-Content (Join-Path $PidDir "backend.pid")

if (-not (Wait-Http "http://127.0.0.1:$BackendPort/api/historian/status" -Process $backendProc -ErrorLogPath $backendErrLog)) {
    throw "Timed out waiting for SCADA Backend on http://127.0.0.1:$BackendPort. Check $backendErrLog."
}
Write-Host "[Tier 3] SCADA Backend ready on http://127.0.0.1:$BackendPort."

# 2. Start Tier 2 Physics Plant & SIL Bridge (:8001)
Write-Host "[Tier 2] Starting 50 Hz Physics Plant & SIL Bridge on :8001..."
$plantErrLog = Join-Path $LogDir "plant.err.log"
$plantProc = Start-Process -FilePath $VenvPy `
    -ArgumentList @(
        "-m", "plant.server",
        "--host", "127.0.0.1", "--port", "8001",
        "--renode-host", "127.0.0.1", "--renode-port", "3456",
        "--backend-ws-url", "ws://127.0.0.1:$BackendPort/ws/ingest",
        "--backend-http-url", "http://127.0.0.1:$BackendPort/api/internal/ingest",
        "--initial-level", "45.0"
    ) `
    -WorkingDirectory $RootDir `
    -RedirectStandardOutput (Join-Path $LogDir "plant.log") `
    -RedirectStandardError  $plantErrLog `
    -PassThru -WindowStyle Hidden
$plantProc.Id | Set-Content (Join-Path $PidDir "plant.pid")

if (-not (Wait-Http "http://127.0.0.1:8001/health" -Process $plantProc -ErrorLogPath $plantErrLog)) {
    throw "Timed out waiting for Physics Plant on http://127.0.0.1:8001. Check $plantErrLog."
}
Write-Host "[Tier 2] Physics Plant & SIL Bridge ready on http://127.0.0.1:8001."

# 4. Start Tier 4 ISA-101 React HMI (:5173)
Write-Host "[Tier 4] Starting ISA-101 React HMI on :5173 (proxying to :$BackendPort)..."
$env:BACKEND_PORT = "$BackendPort"
$npmCmd = (Get-Command npm.cmd -ErrorAction Stop).Source
$hmiErrLog = Join-Path $LogDir "hmi.err.log"
$hmiProc = Start-Process -FilePath $npmCmd `
    -ArgumentList @("run", "dev", "--", "--host", "127.0.0.1", "--port", "5173") `
    -WorkingDirectory (Join-Path $RootDir "hmi") `
    -RedirectStandardOutput (Join-Path $LogDir "hmi.log") `
    -RedirectStandardError  $hmiErrLog `
    -PassThru -WindowStyle Hidden
$hmiProc.Id | Set-Content (Join-Path $PidDir "hmi.pid")

if (-not (Wait-Http "http://127.0.0.1:5173/" -Process $hmiProc -ErrorLogPath $hmiErrLog)) {
    throw "Timed out waiting for ISA-101 HMI on http://127.0.0.1:5173. Check $hmiErrLog."
}
Write-Host "[Tier 4] ISA-101 HMI ready on http://127.0.0.1:5173."

Write-Host ""
Write-Host "========================================================="
Write-Host " Industrial Tank Control & SIL SCADA Stack Running"
Write-Host "  - STM32F4 Renode UART : tcp://127.0.0.1:3456 (Mon :1234)"
Write-Host "  - Physics Plant API   : http://127.0.0.1:8001"
Write-Host "  - SCADA Backend API   : http://127.0.0.1:$BackendPort"
Write-Host "  - ISA-101 HMI         : http://127.0.0.1:5173"
Write-Host "  - Logs                : $LogDir"
Write-Host "  - Stop                : .\scripts\stop_stack.ps1"
Write-Host "========================================================="
