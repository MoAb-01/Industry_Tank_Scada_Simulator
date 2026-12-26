@echo off
setlocal
echo Stopping TK-101 SCADA stack...

for %%T in (SCADA_HMI SCADA_PLANT SCADA_BACKEND SCADA_RENODE) do (
    taskkill /FI "WINDOWTITLE eq %%T*" /T /F >nul 2>&1
)

for %%P in (5173 8001 8010 3456 1234) do (
    for /f "tokens=5" %%A in ('netstat -ano -p TCP 2^>nul ^| findstr /R ":%%P .*LISTENING"') do (
        if not "%%A"=="0" taskkill /PID %%A /T /F >nul 2>&1
    )
)

if exist "%~dp0.run_pids\*.pid" del /q "%~dp0.run_pids\*.pid" >nul 2>&1
echo All SCADA servers stopped.
exit /b 0
