@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul

set "ROOT_DIR=%~dp0"
pushd "%ROOT_DIR%" >nul 2>&1
if errorlevel 1 (
    echo [錯誤] 無法切換至專案目錄："%ROOT_DIR%"
    if not defined WALKSIM_NO_PAUSE pause
    exit /b 1
)

echo ============================================================
echo   WalkSim-iOS 環境初始化（setup.bat）
echo ============================================================
echo.

set "PY_CMD="
set "FOUND_OLD_VER="

where py >nul 2>&1
if not errorlevel 1 (
    py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 2)" >nul 2>&1
    if not errorlevel 1 (
        set "PY_CMD=py -3"
    ) else (
        for /f "delims=" %%V in ('py -3 -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')" 2^>nul') do set "FOUND_OLD_VER=%%V"
    )
)

if not defined PY_CMD (
    where python >nul 2>&1
    if not errorlevel 1 (
        python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 2)" >nul 2>&1
        if not errorlevel 1 (
            set "PY_CMD=python"
        ) else (
            if not defined FOUND_OLD_VER (
                for /f "delims=" %%V in ('python -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')" 2^>nul') do set "FOUND_OLD_VER=%%V"
            )
        )
    )
)

if not defined PY_CMD (
    if defined FOUND_OLD_VER (
        echo [錯誤] 偵測到本機 Python 版本為 !FOUND_OLD_VER!，低於最低需求（Python 3.10 以上）。
    ) else (
        echo [錯誤] 未偵測到本機 Python 3.10 以上版本。
    )
    echo.
    echo 請先至 Python 官方網站下載並安裝 Python 3.10 以上版本（建議勾選 "Add python.exe to PATH"）：
    echo   https://www.python.org/downloads/
    echo.
    echo 安裝完成後，請重新執行本腳本 setup.bat。
    echo.
    popd >nul 2>&1
    if not defined WALKSIM_NO_PAUSE pause
    exit /b 1
)

for /f "delims=" %%V in ('%PY_CMD% -c "import sys; print(f'{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}')" 2^>nul') do set "PY_VER=%%V"
echo [資訊] 使用 Python !PY_VER!（指令：%PY_CMD%）

set "VENV_DIR=%ROOT_DIR%.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"
set "REQ_FILE=%ROOT_DIR%backend\requirements.txt"

if not exist "%REQ_FILE%" (
    echo [錯誤] 找不到依賴清單："%REQ_FILE%"
    popd >nul 2>&1
    if not defined WALKSIM_NO_PAUSE pause
    exit /b 1
)

if exist "%VENV_PY%" (
    echo [資訊] 偵測到既有虛擬環境 .venv，將直接更新依賴（不破壞現有環境）...
) else (
    if exist "%VENV_DIR%" (
        echo [警告] 偵測到 .venv 目錄但缺少 Scripts\python.exe，正在重新初始化虛擬環境...
    ) else (
        echo [資訊] 正在建立虛擬環境 .venv ...
    )
    %PY_CMD% -m venv "%VENV_DIR%"
    if errorlevel 1 (
        echo [錯誤] 建立虛擬環境 .venv 失敗。請確認 Python 已包含 venv 模組且具備目錄寫入權限。
        popd >nul 2>&1
        if not defined WALKSIM_NO_PAUSE pause
        exit /b 1
    )
)

if not exist "%VENV_PY%" (
    echo [錯誤] 找不到虛擬環境執行檔："%VENV_PY%"
    popd >nul 2>&1
    if not defined WALKSIM_NO_PAUSE pause
    exit /b 1
)

echo.
echo [資訊] 正在安裝後端依賴（backend\requirements.txt）...
"%VENV_PY%" -m pip install -r "%REQ_FILE%"
if errorlevel 1 (
    set "PIP_ERR=!errorlevel!"
    echo.
    echo [錯誤] pip 安裝依賴失敗（退出碼：!PIP_ERR!）。
    echo 請檢查網路連線、防火牆或代理設定後，重新執行 setup.bat。
    popd >nul 2>&1
    if not defined WALKSIM_NO_PAUSE pause
    exit /b !PIP_ERR!
)

echo.
echo [資訊] 正在檢查 Apple 裝置驅動程式（Apple Mobile Device Service）...
set "APPLE_DRV_STATUS=1"
if exist "%ROOT_DIR%backend\services\apple_driver.py" (
    "%VENV_PY%" "%ROOT_DIR%backend\services\apple_driver.py" >nul 2>&1
    set "APPLE_DRV_STATUS=!errorlevel!"
)

if "!APPLE_DRV_STATUS!"=="0" (
    echo [資訊] 已偵測到 Apple Mobile Device Service 正在執行（Apple USB 驅動已就緒）。
) else if "!APPLE_DRV_STATUS!"=="2" (
    echo.
    echo ============================================================
    echo   [警告] 已安裝 Apple 驅動，但 Apple Mobile Device Service 未啟動！
    echo ============================================================
    echo   請先開啟一次「Apple 裝置（Apple Devices）」或「iTunes」，
    echo   或於 Windows「服務」啟動 Apple Mobile Device Service（必要時重開機），
    echo   否則後續將無法透過 USB 偵測或連線 iPhone。
) else (
    echo.
    echo ============================================================
    echo   [警告] 未偵測到 Apple 裝置驅動程式（Apple Mobile Device Service）！
    echo ============================================================
    echo   Windows 必須安裝 Apple USB 驅動才能透過 USB 偵測並連線 iPhone。
    echo   請擇一安裝（二選一即可，安裝後不需常駐開啟）：
    echo     - Microsoft Store 搜尋安裝「Apple 裝置（Apple Devices）」（推薦，較輕量）
    echo     - 或安裝 Apple 官方「iTunes」（桌面版或 Microsoft Store 版）
    echo   安裝完成後請先開啟一次該軟體（或重新開機）以啟動背景驅動服務。
)

echo.
echo ============================================================
echo   [完成] WalkSim-iOS Python 環境初始化完成！
if not "!APPLE_DRV_STATUS!"=="0" (
    echo   0. 請先確認已安裝並啟動 Apple 裝置驅動（Apple 裝置 或 iTunes）
)
echo   1. 首次使用請接上 USB 並雙擊 reveal-dev-mode.bat 喚醒開發者模式
echo   2. 雙擊 start.bat（於 UAC 視窗點選「是」）以系統管理員啟動
echo ============================================================
echo.

popd >nul 2>&1
if not defined WALKSIM_NO_PAUSE pause
exit /b 0
