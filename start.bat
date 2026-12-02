@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul

set "ROOT_DIR=%~dp0"
set "WALKSIM_SELF=%~f0"
set "WALKSIM_ROOT=%ROOT_DIR%"
set "WALKSIM_ARGS=%*"

pushd "%ROOT_DIR%" >nul 2>&1
if errorlevel 1 (
    echo [錯誤] 無法切換至專案目錄："%ROOT_DIR%"
    if not defined WALKSIM_NO_PAUSE pause
    exit /b 1
)

echo ============================================================
echo   WalkSim-iOS 純 USB 啟動器（start.bat）
echo ============================================================

net session >nul 2>&1
if errorlevel 1 (
    echo [權限] 偵測到目前為一般使用者權限。
    echo [資訊] iOS 17 以上純 USB 連線需要系統管理員權限以建立底層裝置通道。
    echo        正在自動請求 Windows 使用者帳戶控制（UAC）提權視窗...
    echo        請在彈出的確認視窗中點選「是」。
    echo.
    powershell -NoProfile -ExecutionPolicy Bypass -Command "$p = @{ FilePath = $env:WALKSIM_SELF; WorkingDirectory = $env:WALKSIM_ROOT; Verb = 'RunAs' }; if ($env:WALKSIM_ARGS) { $p.ArgumentList = $env:WALKSIM_ARGS }; Start-Process @p"
    if errorlevel 1 (
        echo.
        echo [錯誤] 無法取得系統管理員權限（您可能取消了 UAC 確認視窗）。
        echo        請重新雙擊 start.bat 並點選「是」，
        echo        或對 start.bat 按右鍵選擇「以系統管理員身分執行」。
        echo.
        popd >nul 2>&1
        if not defined WALKSIM_NO_PAUSE pause
        exit /b 1
    )
    popd >nul 2>&1
    exit /b 0
)

echo [權限] 已確認為系統管理員權限（純 USB 專精模式就緒）。
echo.

set "VENV_PY=%ROOT_DIR%.venv\Scripts\python.exe"
set "MAIN_PY=%ROOT_DIR%backend\main.py"

if not exist "%VENV_PY%" (
    echo [錯誤] 找不到虛擬環境："%VENV_PY%"
    echo 請先雙擊 setup.bat 完成 Python 環境與依賴安裝後，再啟動 start.bat。
    echo.
    popd >nul 2>&1
    if not defined WALKSIM_NO_PAUSE pause
    exit /b 1
)

if not exist "%MAIN_PY%" (
    echo [錯誤] 找不到後端進入點："%MAIN_PY%"
    echo.
    popd >nul 2>&1
    if not defined WALKSIM_NO_PAUSE pause
    exit /b 1
)

echo [資訊] 正在啟動 WalkSim-iOS 後端伺服器（按 Ctrl+C 可停止）...
echo [提醒] 結束前建議先移動回真實定位附近，再點擊網頁右上方「還原真實定位（Clear）」；
echo        直接關閉本視窗或按 Ctrl+C 時，系統會自動還原裝置定位並中斷連線。
echo.
"%VENV_PY%" "%MAIN_PY%" %*
set "EXIT_CODE=!errorlevel!"

echo.
if not "!EXIT_CODE!"=="0" (
    echo [錯誤] WalkSim-iOS 後端異常結束（退出碼：!EXIT_CODE!）。
    echo 請檢視上方錯誤訊息或本機日誌檔（%%USERPROFILE%%\.walksim-ios\logs\backend.log）。
) else (
    echo [資訊] WalkSim-iOS 後端已結束。
)
echo.

popd >nul 2>&1
if not defined WALKSIM_NO_PAUSE pause
exit /b !EXIT_CODE!
