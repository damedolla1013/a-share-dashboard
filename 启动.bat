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
rem  What it does
rem    1) refresh daily data and rebuild the page (calls
rem       refresh_only.bat: python detection + stale-lock guard +
rem       fetch + rebuild + commit/push, all logged to .\logs\)
rem    2) show the last lines of today's log and a one-line status
rem    3) start the local static server (127.0.0.1:8899) and open
rem       the dashboard in the default browser
rem
rem  Why it exists: the scheduled task can silently fail (machine
rem  asleep, lock left behind, dependency wiped by an upgrade).
rem  One click here does the same pipeline by hand and prints the
rem  outcome, so a failed day is visible instead of silent.
rem
rem  IMPORTANT - keep this file PURE ASCII and never put a
rem  parenthesised command inside an if-block. cmd pre-parses
rem  blocks with the system code page; either mistake kills the
rem  script with exit 255 before the first log line (2026-12-09).
rem  All branching below uses goto / labels on purpose.
rem
rem  Optional: run with --no-pause to skip the final "press any key"
rem ============================================================

echo.
echo  ===============================================================
echo    A-share valuation dashboard / one-click launch
echo  ---------------------------------------------------------------
echo    Step 1/2 : refresh daily data and rebuild the page
echo  ===============================================================
echo.
echo    Updating, please wait ...
echo      already up to date : a few seconds
echo      days behind        : about 1-3 minutes
echo.

call "%~dp0refresh_only.bat"
set "RC=%ERRORLEVEL%"

if "%RC%"=="0" goto :refresh_ok
echo.
echo    [!] refresh exited with code %RC%
echo        likely: network blocked / data source blocked / push failed.
echo        the page will still open with the data already on disk.
goto :show_log

:refresh_ok
echo.
echo    [OK] daily refresh finished.

:show_log
echo.
echo    ---------- tail of the refresh log ---------------------------
call :tail_log
echo    ---------------------------------------------------------------
goto :serve


rem ------------------------------------------------------------
rem  Step 2: locate python, print status, start server, open page
rem ------------------------------------------------------------
:serve
echo.
echo  ===============================================================
echo    Step 2/2 : start local server and open the dashboard
echo  ===============================================================
echo.

set "PY="
python -c "import sys" >nul 2>&1
if errorlevel 1 goto :scan_py
set "PY=python"
goto :have_py

:scan_py
for /f "delims=" %%D in ('dir /b /ad /o-n "%USERPROFILE%\.workbuddy\binaries\python\versions" 2^>nul') do call :probe "%%D"
if not defined PY goto :no_py

:have_py
call :status
echo.
if "%PY%"=="python" goto :start_plain
start "dashboard-server" /min "%PY%" "%~dp0scripts\serve.py" --no-open
goto :after_start

:start_plain
start "dashboard-server" /min python "%~dp0scripts\serve.py" --no-open

:after_start
rem wait ~3s for the server thread to bind. ping is used instead of
rem timeout.exe: under a piped / non-interactive stdin, timeout aborts
rem with "Input redirection is not supported" and the wait is skipped.
ping -n 4 127.0.0.1 >nul
start "" "http://127.0.0.1:%PORT%/"
echo    opened : http://127.0.0.1:%PORT%/
goto :end

:no_py
echo    [!] no usable python found, cannot start the local server.
echo        opening the page directly (file:// mode).
set "PAGE="
for %%F in ("%~dp0*.html") do call :pick_page "%%~fF"
if not defined PAGE goto :end
start "" "%PAGE%"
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
powershell -NoProfile -Command "Get-Content -LiteralPath '%~dp0logs\%LOGNAME%' -Tail 14 -Encoding UTF8" 2>nul
goto :eof

:tail_none
echo    log : none found under logs\
goto :eof

:pick_log
if defined LOGNAME goto :eof
set "LOGNAME=%~1"
goto :eof

:pick_page
if defined PAGE goto :eof
set "PAGE=%~1"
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
if "%PY%"=="python" goto :status_plain
"%PY%" "%~dp0scripts\status_line.py"
goto :eof

:status_plain
python "%~dp0scripts\status_line.py"
goto :eof
