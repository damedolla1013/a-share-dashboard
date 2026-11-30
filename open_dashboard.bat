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
echo  Step 2/2: opening dashboard ...
start "" "%~dp0择时-评估体系(权益).html"
exit /b
