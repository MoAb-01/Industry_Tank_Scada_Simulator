@echo off
setlocal EnableDelayedExpansion
set "ROOT=%~dp0"
if not defined BACKEND_PORT set "BACKEND_PORT=8010"

:: Locate Renode portable or installed executable
if not defined RENODE_BIN (
    if exist "E:\Renode\renode_1.17.1-portable\renode.exe" set "RENODE_BIN=E:\Renode\renode_1.17.1-portable\renode.exe"
)
if not defined RENODE_BIN (
    if exist "C:\Program Files\Renode\bin\Renode.exe" set "RENODE_BIN=C:\Program Files\Renode\bin\Renode.exe"
)
if not defined RENODE_BIN (
    for /d %%D in ("E:\Renode\*") do (
        if exist "%%D\renode.exe" set "RENODE_BIN=%%D\renode.exe"
    )
)
if not exist "%RENODE_BIN%" (
    echo [ERROR] Renode executable not found. Set RENODE_BIN and retry.
    pause
    exit /b 1
)
if not exist "%ROOT%.venv\Scripts\python.exe" (
    echo [ERROR] Python venv missing at "%ROOT%.venv\Scripts\python.exe".
    pause
    exit /b 1
)

:: Clear any previous SCADA stack processes so 1 click always restarts cleanly
call "%ROOT%stop_scada.bat" >nul 2>&1

set "PYTHONPATH=%ROOT%"
set "RESC=%ROOT:\=/%renode/tank_sil.resc"

echo Launching all 4 SCADA tiers in parallel...
start "SCADA_RENODE"  /MIN /D "%ROOT%"    "%RENODE_BIN%" --disable-gui --plain --port 1234 --hide-log "%RESC%"
start "SCADA_BACKEND" /MIN /D "%ROOT%"    "%ROOT%.venv\Scripts\uvicorn.exe" backend.app.main:app --host 127.0.0.1 --port %BACKEND_PORT% --log-level info
start "SCADA_PLANT"   /MIN /D "%ROOT%"    "%ROOT%.venv\Scripts\python.exe" -m plant.server --host 127.0.0.1 --port 8001 --renode-host 127.0.0.1 --renode-port 3456 --backend-ws-url ws://127.0.0.1:%BACKEND_PORT%/ws/ingest --backend-http-url http://127.0.0.1:%BACKEND_PORT%/api/internal/ingest --initial-level 45.0
start "SCADA_HMI"     /MIN /D "%ROOT%hmi" node.exe "%ROOT%hmi\node_modules\vite\bin\vite.js" --host 127.0.0.1 --port 5173

:: Wait until all 4 ports are listening (max ~20s)
set "READY=0"
for /L %%I in (1,1,20) do (
    if "!READY!"=="0" (
        set "UP=0"
        for %%P in (3456 %BACKEND_PORT% 8001 5173) do (
            netstat -ano -p TCP 2>nul | findstr /R ":%%P .*LISTENING" >nul && set /a UP+=1
        )
        if "!UP!"=="4" (
            set "READY=1"
        ) else (
            timeout /t 1 /nobreak >nul
        )
    )
)

echo.
if "%READY%"=="1" (
    echo =========================================================
    echo  TK-101 SIL SCADA Ready
    echo   - HMI     : http://127.0.0.1:5173
    echo   - Backend : http://127.0.0.1:%BACKEND_PORT%
    echo   - Plant   : http://127.0.0.1:8001
    echo   - Renode  : tcp://127.0.0.1:3456 (Mon :1234)
    echo   - Stop    : stop_scada.bat
    echo =========================================================
    if /i not "%~1"=="--no-browser" start "" "http://127.0.0.1:5173"
) else (
    echo [WARN] Some tiers are still starting. Check the minimized SCADA_* windows.
    echo(!CMDCMDLINE!| findstr /i /c:" /c " >nul && pause
)
exit /b 0
