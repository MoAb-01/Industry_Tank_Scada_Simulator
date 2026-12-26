# Stops all processes launched by scripts\run_stack.ps1
$RootDir = Split-Path -Parent $PSScriptRoot
$PidDir  = Join-Path $RootDir ".run_pids"

foreach ($name in @("hmi", "plant", "backend", "renode")) {
    $pidFile = Join-Path $PidDir "$name.pid"
    if (Test-Path $pidFile) {
        $procId = (Get-Content $pidFile -ErrorAction SilentlyContinue | Select-Object -First 1).Trim()
        if ($procId -match '^\d+$') {
            # Kill process tree so child node/vite/python workers stop cleanly
            cmd /c "taskkill /PID $procId /T /F >nul 2>&1"
            Write-Host "Stopped $name (PID $procId)."
        }
        Remove-Item $pidFile -Force -ErrorAction SilentlyContinue
    }
}
Write-Host "All SCADA stack processes stopped."
