@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title A-share dashboard - refresh and open
set "PORT=8899"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

rem ============================================================
rem  LAUNCHER  --  double click this file
rem
rem  Order matters. The page is opened FIRST, before the data
rem  refresh. Reason: the refresh can take minutes, or be cut off
rem  with Ctrl+C / by closing this window. The old order started
rem  the server only after it finished, so an interrupted run left
rem  you with no page at all ("product won't open", 2026-12-14).
rem
rem  Steps
rem    1) start local static server (127.0.0.1:8899) and open the
rem       dashboard that is already on disk
rem    2) refresh daily data and rebuild the page
rem       (refresh_only.bat: python detection + lock guard + fetch
rem       + rebuild + commit/push, all logged to .\logs\)
rem    3) print log tail + one-line status, then reopen the page so
rem       the tab in front carries the fresh build
rem
rem  Falls back to opening index.html directly (file mode) when the
rem  server does not answer, so the page is never silently lost.
rem  A lock left behind by an interrupted run is NOT cleaned here on
rem  purpose: this window cannot know if another run owns it. It is
rem  handled by scripts\lock_guard.py, which sees the dead owner pid
rem  and takes over on the next run.
rem
rem  IMPORTANT - keep this file PURE ASCII and never put a
rem  parenthesised command inside an if-block. cmd pre-parses
rem  blocks with the system code page; either mistake kills the
rem  script with exit 255 before the first log line (2026-12-09).
rem  All branching below uses goto / labels on purpose.
rem
rem  Optional: run with --no-pause to skip the final "press any key"
rem ============================================================

goto :serve


rem ------------------------------------------------------------
rem  Step 1: locate python, start server, open the page
rem ------------------------------------------------------------
:serve
echo.
echo  ===============================================================
echo    A-share valuation dashboard / one-click launch
echo  ---------------------------------------------------------------
echo    Step 1/3 : start local server and open the dashboard
echo  ===============================================================
echo.

rem 0) project-owned interpreter under .pyenv: lives inside the project
rem    folder, so a WorkBuddy upgrade can no longer wipe its packages.
set "PY="
if not exist "%~dp0.pyenv\python.exe" goto :try_plain
"%~dp0.pyenv\python.exe" -c "import sys" >nul 2>&1
if errorlevel 1 goto :try_plain
set "PY=%~dp0.pyenv\python.exe"
goto :have_py

:try_plain
python -c "import sys" >nul 2>&1
if errorlevel 1 goto :scan_py
set "PY=python"
goto :have_py

:scan_py
for /f "delims=" %%D in ('dir /b /ad /o-n "%USERPROFILE%\.workbuddy\binaries\python\versions" 2^>nul') do call :probe "%%D"
if not defined PY goto :no_py

:have_py
if "%PY%"=="python" goto :start_plain
start "dashboard-server" /min "%PY%" "%~dp0scripts\serve.py" --no-open
goto :wait

:start_plain
start "dashboard-server" /min python "%~dp0scripts\serve.py" --no-open

:wait
rem wait ~3s for the server thread to bind. ping is used instead of
rem timeout.exe: under a piped / non-interactive stdin, timeout aborts
rem with "Input redirection is not supported" and the wait is skipped.
ping -n 4 127.0.0.1 >nul
goto :check

:check
set "PROBE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%PROBE%" goto :trust_server
"%PROBE%" -NoProfile -Command "try { $null = Invoke-WebRequest -UseBasicParsing -Uri 'http://127.0.0.1:8899/' -TimeoutSec 4; exit 0 } catch { exit 1 }" >nul 2>&1
if errorlevel 1 goto :no_server

:trust_server
start "" "http://127.0.0.1:%PORT%/"
echo    opened : http://127.0.0.1:%PORT%/  (build currently on disk)
goto :refresh

:no_py
echo    [!] no usable python found, cannot start the local server.

:no_server
echo    [!] local server not reachable, opening the html file directly.
set "PAGE=%~dp0index.html"
if not exist "%PAGE%" goto :no_page
start "" "%PAGE%"
echo    opened : %PAGE%
goto :refresh

:no_page
echo    [!] no index.html in this folder - nothing to open.


rem ------------------------------------------------------------
rem  Step 2: refresh data
rem ------------------------------------------------------------
:refresh
echo.
echo  ===============================================================
echo    Step 2/3 : refresh daily data and rebuild the page
echo  ===============================================================
echo.
echo    Updating, please wait ...
echo      already up to date : a few seconds
echo      days behind        : about 1-3 minutes
echo.

call "%~dp0refresh_only.bat"
set "RC=%ERRORLEVEL%"

if "%RC%"=="0" goto :refresh_ok
if "%RC%"=="4" echo    [!] code 4 = refreshed, but data is STILL BEHIND; see WARN lines below.
echo.
echo    [!] refresh exited with code %RC%
echo        likely: interrupted / network blocked / push failed.
echo        the page already open shows the data on disk.
goto :show_log

:refresh_ok
echo.
echo    [OK] daily refresh finished.

:show_log
echo.
echo    ---------- tail of the refresh log ---------------------------
call :tail_log
echo    ---------------------------------------------------------------


rem ------------------------------------------------------------
rem  Step 3: status + reopen with the fresh build
rem ------------------------------------------------------------
echo.
echo  ===============================================================
echo    Step 3/3 : status
echo  ===============================================================
echo.
call :status

if not "%RC%"=="0" goto :end
if not defined PY goto :end
start "" "http://127.0.0.1:%PORT%/?t=%RANDOM%"
echo.
echo    reopened in a new tab : fresh build, data up to date.
goto :end


rem ------------------------------------------------------------
rem  end
rem ------------------------------------------------------------
:end
echo.
echo  ===============================================================
echo    online page : https://damedolla1013.github.io/a-share-dashboard/
echo    local  page : http://127.0.0.1:%PORT%/
echo    the local server runs in a minimised window; closing that
echo    window stops it (the online page keeps working).
echo  ===============================================================
if "%~1"=="--no-pause" goto :done
echo.
echo    Press any key to close this window.
pause >nul
:done
endlocal & exit /b 0


rem ------------------------------------------------------------
rem  subroutines
rem ------------------------------------------------------------
:tail_log
set "LOGNAME="
for /f "delims=" %%f in ('dir /b /o-d "%~dp0logs\refresh_*.log" 2^>nul') do call :pick_log "%%f"
if not defined LOGNAME goto :tail_none
echo    log : logs\%LOGNAME%
echo.
set "PROBE2=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%PROBE2%" goto :tail_none
"%PROBE2%" -NoProfile -Command "Get-Content -LiteralPath '%~dp0logs\%LOGNAME%' -Tail 14 -Encoding UTF8" 2>nul
goto :eof

:tail_none
echo    log : none found under logs\
goto :eof

:pick_log
if defined LOGNAME goto :eof
set "LOGNAME=%~1"
goto :eof

:probe
if defined PY goto :eof
set "CAND=%USERPROFILE%\.workbuddy\binaries\python\versions\%~1\python.exe"
if not exist "%CAND%" goto :eof
"%CAND%" -c "import sys" >nul 2>&1
if errorlevel 1 goto :eof
set "PY=%CAND%"
goto :eof

:status
if not defined PY goto :status_none
if "%PY%"=="python" goto :status_plain
"%PY%" "%~dp0scripts\status_line.py"
goto :eof

:status_plain
python "%~dp0scripts\status_line.py"
goto :eof

:status_none
echo    status : skipped, no python available.
goto :eof
