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
rem    - Acquires a lock via scripts\lock_guard.py (stale locks auto-drop
rem      after 3 hours, so a crashed run cannot block later days).
rem    - Runs scripts\refresh_job.py, which:
rem        * checks the REMOTE series first (read via GitHub API, because
rem          the git link to github.com is unreliable from this machine);
rem          if the cloud job already has newer data it aligns and exits,
rem        * fetches only when the local series is behind the latest
rem          trading day (a normal day is ~1s),
rem        * retries with cooldown when eastmoney blocks the IP,
rem        * commits ONLY the data/ folder and pushes it to GitHub.
rem          The PAGE is built by the cloud job - it is the only builder,
rem          so this machine never overwrites the online page with an
rem          older build.
rem    - Writes a timestamped log under .\logs\ and keeps 30 days.
rem  Exit code: 0 = success, 2 = no python, 3 = push failed,
rem            4 = refreshed but data STILL behind the latest
rem                complete trading day (see [WARN] lines in log),
rem            other = script failed.
rem
rem  IMPORTANT: keep this file pure ASCII and never put a for /f command
rem  that contains parentheses inside an if-block. cmd parses .bat with the
rem  system code page and pre-parses blocks, so either mistake kills the
rem  script with exit 255 BEFORE any log line is written.
rem ============================================================

set "LOGDIR=%~dp0logs"
if not exist "%LOGDIR%" mkdir "%LOGDIR%" >nul 2>&1
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
set "LOCK=%LOGDIR%\.running"

rem ---- log file name, using a locale-safe date from PowerShell
set "STAMP=undated"
for /f "usebackq delims=" %%i in (`powershell -NoProfile -Command "Get-Date -Format yyyyMMdd" 2^>nul`) do set "STAMP=%%i"
set "LOG=%LOGDIR%\refresh_%STAMP%.log"

rem ---- locate python -------------------------------------------------
set "PY="
set "PYMODE="

rem 0) project-owned interpreter under .pyenv -- lives inside the project
rem    folder, so a WorkBuddy upgrade (which replaces its bundled Python
rem    and wipes installed packages) can no longer break the nightly run.
rem    The assert makes sure the packages come from .pyenv itself, not
rem    from some other Python found through the Windows registry.
if exist "%~dp0.pyenv\python.exe" (
  "%~dp0.pyenv\python.exe" -c "import sys, os, requests, akshare, pandas, tzdata; assert '.pyenv' in os.path.realpath(sys.prefix).lower()" >nul 2>&1
  if not errorlevel 1 (
    set "PY=%~dp0.pyenv\python.exe"
    set "PYMODE=abs"
  )
)

rem 1) "python" from PATH, but only if it truly imports requests
rem    (the Microsoft Store stub in WindowsApps returns no output)
if not defined PY (
  python -c "import requests" >nul 2>&1
  if not errorlevel 1 (
    set "PY=python"
    set "PYMODE=plain"
  )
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
  endlocal & exit /b 2
)

echo [INFO] python = %PY%  (mode=%PYMODE%)>> "%LOG%"

rem ---- lock (stale detection lives in Python, see scripts\lock_guard.py)
if "%PYMODE%"=="abs" (
  "%PY%" scripts\lock_guard.py >> "%LOG%" 2>&1
) else (
  %PY% scripts\lock_guard.py >> "%LOG%" 2>&1
)
if errorlevel 1 (
  echo [%DATE% %TIME%] SKIP: another refresh is already running.>> "%LOG%"
  endlocal & exit /b 0
)

echo.>> "%LOG%"
echo ============================================================>> "%LOG%"
echo [%DATE% %TIME%] refresh started>> "%LOG%"
echo ============================================================>> "%LOG%"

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

rem owner.txt keeps the lock dir non-empty, so rmdir alone would fail
rem and leave a ghost dir behind after every normal run.
del /q "%LOCK%\owner.txt" >nul 2>&1
rmdir "%LOCK%" 2>nul
endlocal & exit /b %PYRC%
