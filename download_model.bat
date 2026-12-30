@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
  py -3 download_model.py %*
  goto :done
)

where python >nul 2>nul
if %errorlevel%==0 (
  python download_model.py %*
  goto :done
)

echo 未找到 Python 3。请先安装 Python 3.11 或更高版本：
echo https://www.python.org/downloads/windows/
echo 安装时请勾选 "Add Python to PATH"，然后重新双击本文件。

:done
echo.
pause
endlocal
