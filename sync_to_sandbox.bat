@echo off
chcp 65001 >nul
setlocal

cd /d "%~dp0"

where python >nul 2>nul
if %ERRORLEVEL%==0 (
    python "%~dp0sync_to_sandbox.py" %*
    goto :DONE
)

where py >nul 2>nul
if %ERRORLEVEL%==0 (
    py -3 "%~dp0sync_to_sandbox.py" %*
    goto :DONE
)

echo [錯誤] 找不到 Python 3，請先安裝 Python 3 或將 python 加入系統環境變數 PATH。
pause
exit /b 1

:DONE
set EXIT_CODE=%ERRORLEVEL%
echo.
if %EXIT_CODE%==0 (
    echo 按任意鍵關閉視窗...
) else (
    echo [警告] 執行結束，錯誤代碼：%EXIT_CODE%（請檢視上方訊息）
)
pause >nul
exit /b %EXIT_CODE%
