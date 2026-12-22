@echo off
setlocal
chcp 65001 >nul
cd /d "%~dp0"

rem ============================================================
rem  check_only.bat
rem  Nightly health check for the dashboard. Read-only:
rem  no data fetching, no page rebuild, no git, no lock.
rem
rem  It answers one question: is the local data up to date?
rem    - compares the local series' latest date with the
rem      latest complete trading day (Tencent calendar),
rem    - verifies today's refresh log exists after 19:00 on a
rem      trading day (catches "the 18:00 task never ran"),
rem    - sends a Windows toast notification when behind.
rem  Writes logs\check_YYYYMMDD.log and logs\status.json.
rem
rem  Exit code: 0 = healthy, 4 = data behind / no heartbeat,
rem             5 = cannot even judge, 2 = no usable python.
rem
rem  Scheduled daily 21:00 by task AShareDashboardHealthCheck.
rem  Keep this file PURE ASCII; use goto/labels, never put a
rem  parenthesised command inside an if-block.
rem ============================================================

set "LOGDIR=%~dp0logs"
if not exist "%LOGDIR%" mkdir "%LOGDIR%" >nul 2>&1
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

rem ---- log file name, locale-safe date from PowerShell
set "STAMP=undated"
for /f "usebackq delims=" %%i in (`powershell -NoProfile -Command "Get-Date -Format yyyyMMdd" 2^>nul`) do set "STAMP=%%i"
set "LOG=%LOGDIR%\check_%STAMP%.log"

rem ---- locate python ------------------------------------------------
set "PY="
set "PYMODE="

rem 0) project-owned interpreter under .pyenv (survives WorkBuddy upgrades)
if exist "%~dp0.pyenv\python.exe" (
  "%~dp0.pyenv\python.exe" -c "import sys" >nul 2>&1
  if not errorlevel 1 (
    set "PY=%~dp0.pyenv\python.exe"
    set "PYMODE=abs"
  )
)

rem 1) plain "python" from PATH (needs no third-party packages)
if not defined PY (
  python -c "import sys" >nul 2>&1
  if not errorlevel 1 (
    set "PY=python"
    set "PYMODE=plain"
  )
)

rem 2) WorkBuddy bundled interpreters, newest first
if not defined PY (
  for /f "delims=" %%D in ('dir /b /ad /o-n "%USERPROFILE%\.workbuddy\binaries\python\versions" 2^>nul') do (
    if not defined PY (
      if exist "%USERPROFILE%\.workbuddy\binaries\python\versions\%%D\python.exe" (
        set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\%%D\python.exe"
        set "PYMODE=abs"
      )
    )
  )
)

rem 3) py launcher
if not defined PY (
  py -3 -c "import sys" >nul 2>&1
  if not errorlevel 1 (
    set "PY=py -3"
    set "PYMODE=plain"
  )
)

if not defined PY (
  echo [%DATE% %TIME%] [ERROR] No usable Python found for health check.>> "%LOG%"
  endlocal & exit /b 2
)

echo [%DATE% %TIME%] health check started>> "%LOG%"
echo [INFO] python = %PY%  (mode=%PYMODE%)>> "%LOG%"
echo ============================================================>> "%LOG%"

rem ---- run the check -------------------------------------------------
rem  Note: project path contains a space, absolute interpreter paths
rem  must stay quoted. Branch per mode instead of nesting quotes.
if "%PYMODE%"=="abs" (
  "%PY%" scripts\health_check.py >> "%LOG%" 2>&1
) else (
  %PY% scripts\health_check.py >> "%LOG%" 2>&1
)
set "PYRC=%ERRORLEVEL%"

echo.>> "%LOG%"
if "%PYRC%"=="0" (
  echo [%DATE% %TIME%] [OK] health check passed.>> "%LOG%"
) else (
  echo [%DATE% %TIME%] [ERROR] health_check.py exited with code %PYRC%.>> "%LOG%"
)

rem ---- housekeeping: delete check logs older than 30 days
forfiles /p "%LOGDIR%" /m "check_*.log" /d -30 /c "cmd /c del @path" >nul 2>&1

endlocal & exit /b %PYRC%
