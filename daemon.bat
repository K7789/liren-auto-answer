@echo off
setlocal EnableExtensions
chcp 65001 >nul 2>&1
title 立人微教 · 常驻调度器
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

call :find_python
if errorlevel 1 exit /b 1
"%PY%" run.py daemon %*
echo.
echo   调度器已退出。
pause
:find_python
set "PY="
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python312\python.exe"
if defined PY goto :check_ver
set "TMPF=%TEMP%\_lr_py_%RANDOM%.txt"
py -3 -c "import sys;print(sys.executable)" >"%TMPF%" 2>nul
if exist "%TMPF%" for /f "usebackq delims=" %%V in ("%TMPF%") do if not defined PY set "PY=%%V"
del "%TMPF%" >nul 2>&1
if defined PY goto :check_ver
set "TMPF=%TEMP%\_lr_py2_%RANDOM%.txt"
python -c "import sys;print(sys.executable)" >"%TMPF%" 2>nul
if exist "%TMPF%" for /f "usebackq delims=" %%V in ("%TMPF%") do if not defined PY set "PY=%%V"
del "%TMPF%" >nul 2>&1
if defined PY goto :check_ver
echo.
echo   [X] 没有找到 Python，请安装 3.10+ 并勾选 Add Python to PATH
echo.
pause
exit /b 1

:check_ver
set "PYVER=0"
set "TMPF=%TEMP%\_lr_ver_%RANDOM%.txt"
"%PY%" -c "import sys;print(sys.version_info[0]*100+sys.version_info[1])" >"%TMPF%" 2>nul
if exist "%TMPF%" for /f "usebackq delims=" %%V in ("%TMPF%") do set "PYVER=%%V"
del "%TMPF%" >nul 2>&1
if "%PYVER%"=="" set "PYVER=0"
if %PYVER% LSS 310 (
  echo.
  echo   [X] Python 版本过低，需要 3.10+，当前: %PY%
  echo.
  pause
  exit /b 1
)
exit /b 0