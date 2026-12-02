@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo.
echo  ================================================
echo    A-Share Valuation Dashboard
echo    Step 1/2: check data freshness
echo  ================================================
echo.
python scripts\build_dashboard.py --auto
if errorlevel 1 (
  echo.
  echo  [!] Refresh failed. Opening the cached page instead.
  timeout /t 3 >nul
)
echo.
echo  Step 2/2: starting local server + opening dashboard ...
echo  (http://127.0.0.1:8899 - required by the "write positions.csv" feature)
start "dashboard-server" /min "%ComSpec%" /c python "%~dp0scripts\serve.py" --no-open
timeout /t 2 >nul
start "" "http://127.0.0.1:8899/"
exit /b
