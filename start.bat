@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul 2>&1
title 立人微教 · 自动答题工作台
cd /d "%~dp0"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"

rem ============================================================
rem  可用环境变量指定解释器，优先级最高：
rem    set SKYLARK_PYTHON=D:\Python311\python.exe
rem  或直接改下面这行
rem ============================================================
if not defined SKYLARK_PYTHON set "SKYLARK_PYTHON="

call :find_python
if errorlevel 1 exit /b 1

echo   解释器: %PY%
call :check_deps

"%PY%" run.py serve %*
set "RC=%ERRORLEVEL%"
if "%RC%"=="0" goto :eof
echo.
echo   启动失败（退出码 %RC%），上面有原因。
pause
exit /b %RC%


:find_python
rem ---------- 1) 环境变量显式指定 ----------
if defined SKYLARK_PYTHON (
  if exist "!SKYLARK_PYTHON!" (
    set "PY=!SKYLARK_PYTHON!"
    goto :check_ver
  )
  echo   [!!] SKYLARK_PYTHON 指向的文件不存在: !SKYLARK_PYTHON!
  echo        回退到自动查找...
)

rem ---------- 2) 项目目录里的便携版 ----------
if exist "%~dp0python\python.exe" (
  set "PY=%~dp0python\python.exe"
  goto :check_ver
)

rem ---------- 3) 常见安装位置（3.13 到 3.10 都认） ----------
for %%V in (313 312 311 310) do (
  if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe" set "PY=%LOCALAPPDATA%\Programs\Python\Python%%V\python.exe"
)
for %%V in (313 312 311 310) do (
  if not defined PY if exist "%ProgramFiles%\Python%%V\python.exe" set "PY=%ProgramFiles%\Python%%V\python.exe"
)
if defined PY goto :check_ver

rem ---------- 4) py 启动器 / PATH ----------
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
echo   [X] 没有找到 Python
echo.
echo   任选一种解决：
echo     1) 安装 Python 3.10+：https://www.python.org/downloads/
echo        （安装时勾选 Add Python to PATH）
echo     2) 已有 Python 但不在常见位置，指定给它：
echo        set SKYLARK_PYTHON=D:\你的路径\python.exe
echo        然后重新双击本文件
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
  echo   [X] Python 版本过低，需要 3.10+
  echo       当前: %PY%
  echo.
  pause
  exit /b 1
)
exit /b 0

:check_deps
rem 把缺的依赖名打出来，而不是笼统说"安装依赖"
set "MISS="
for %%M in (playwright fastapi uvicorn) do (
  "%PY%" -c "import %%M" >nul 2>&1
  if errorlevel 1 set "MISS=!MISS! %%M"
)
if defined MISS (
  echo   缺少依赖:!MISS!
  echo   正在安装（首次约 1-3 分钟）...
) else (
  echo   依赖: 已就绪
)
exit /b 0