@echo off
setlocal enabledelayedexpansion
chcp 65001 >nul
cd /d "%~dp0"

rem ============================================================
rem  refresh_only.bat
rem  Refresh the dashboard data WITHOUT opening the browser.
rem  Intended to be called by Windows Task Scheduler.
rem
rem  Behaviour:
rem    - Locates a working Python (with requests) automatically.
rem    - Runs scripts\refresh_job.py, which:
rem        * fetches only when the local series is behind the latest
rem          trading day (a normal day is ~1s),
rem        * retries with cooldown when eastmoney blocks the IP,
rem        * rebuilds the page and records a decision entry,
rem        * commits and pushes to GitHub so Pages redeploys.
rem    - Writes a timestamped log under .\logs\ and keeps 30 days.
rem    - Uses a lock directory so two runs cannot overlap.
rem  Exit code: 0 = success, 2 = no python, 3 = push failed,
rem            other = script failed.
rem ============================================================

set "LOGDIR=%~dp0logs"
if not exist "%LOGDIR%" mkdir "%LOGDIR%" >nul 2>&1
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

rem ---- log file name, using a locale-safe date from PowerShell
set "STAMP=undated"
for /f "usebackq delims=" %%i in (`powershell -NoProfile -Command "Get-Date -Format yyyyMMdd" 2^>nul`) do set "STAMP=%%i"
set "LOG=%LOGDIR%\refresh_%STAMP%.log"

rem ---- lock: refuse to start if a previous run is still alive.
rem      A run killed mid-way (power off / forced close) leaves the lock behind,
rem      which silently skips every later run. Treat locks older than 3 hours
rem      as stale and remove them before retrying.
set "LOCK=%LOGDIR%\.running"
if exist "%LOCK%\" (
  set "LOCKSTATE=FRESH"
  for /f "usebackq delims=" %%i in (`powershell -NoProfile -Command "$p='%LOCK%'; $t=(Get-Item $p).CreationTime; if(((Get-Date)-$t).TotalHours -gt 3){'STALE'}else{'FRESH'}" 2^>nul`) do set "LOCKSTATE=%%i"
  if "!LOCKSTATE!"=="STALE" (
    echo [%DATE% %TIME%] STALE lock removed (older than 3h).>> "%LOG%"
    rmdir /s /q "%LOCK%" 2>nul
  )
)
mkdir "%LOCK%" 2>nul
if errorlevel 1 (
  echo [%DATE% %TIME%] SKIP: another refresh is already running.>> "%LOG%"
  exit /b 0
)

echo.>> "%LOG%"
echo ============================================================>> "%LOG%"
echo [%DATE% %TIME%] refresh started>> "%LOG%"
echo ============================================================>> "%LOG%"

rem ---- locate python -------------------------------------------------
set "PY="
set "PYMODE="

rem 1) "python" from PATH, but only if it truly imports requests
rem    (the Microsoft Store stub in WindowsApps returns no output)
python -c "import requests" >nul 2>&1
if not errorlevel 1 (
  set "PY=python"
  set "PYMODE=plain"
)

rem 2) scan the WorkBuddy bundled interpreters, newest version first
if not defined PY (
  for /f "delims=" %%D in ('dir /b /ad /o-n "%USERPROFILE%\.workbuddy\binaries\python\versions" 2^>nul') do (
    if not defined PY (
      if exist "%USERPROFILE%\.workbuddy\binaries\python\versions\%%D\python.exe" (
        "%USERPROFILE%\.workbuddy\binaries\python\versions\%%D\python.exe" -c "import requests" >nul 2>&1
        if not errorlevel 1 (
          set "PY=%USERPROFILE%\.workbuddy\binaries\python\versions\%%D\python.exe"
          set "PYMODE=abs"
        )
      )
    )
  )
)

rem 3) py launcher
if not defined PY (
  py -3 -c "import requests" >nul 2>&1
  if not errorlevel 1 (
    set "PY=py -3"
    set "PYMODE=plain"
  )
)

if not defined PY (
  echo [ERROR] No usable Python found.>> "%LOG%"
  echo [ERROR] Checked: PATH python, %%USERPROFILE%%\.workbuddy\binaries\python\versions, py -3>> "%LOG%"
  rmdir "%LOCK%" 2>nul
  endlocal & exit /b 2
)

echo [INFO] python = %PY%  (mode=%PYMODE%)>> "%LOG%"

rem ---- run the refresh -----------------------------------------------
rem  Note: the project path contains a space ("workbuddy save"), so an
rem  absolute interpreter path must stay quoted. Branch per mode instead
rem  of nesting quotes inside "%ComSpec% /c".
if "%PYMODE%"=="abs" (
  "%PY%" scripts\refresh_job.py >> "%LOG%" 2>&1
) else (
  %PY% scripts\refresh_job.py >> "%LOG%" 2>&1
)
set "PYRC=%ERRORLEVEL%"

if "%PYRC%"=="0" (
  echo [OK] refresh finished successfully.>> "%LOG%"
) else (
  echo.>> "%LOG%"
  echo [ERROR] refresh_job.py exited with code %PYRC%.>> "%LOG%"
)

rem ---- housekeeping: delete logs older than 30 days -------------------
forfiles /p "%LOGDIR%" /m "refresh_*.log" /d -30 /c "cmd /c del @path" >nul 2>&1

rmdir "%LOCK%" 2>nul
endlocal & exit /b %PYRC%
