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

set "PMD3_EXE=%ROOT_DIR%.venv\Scripts\pymobiledevice3.exe"

echo ============================================================
echo   WalkSim-iOS 喚醒 iPhone 開發者模式（reveal-dev-mode.bat）
echo ============================================================
echo.

if not exist "%PMD3_EXE%" (
    echo [錯誤] 找不到 pymobiledevice3 執行檔："%PMD3_EXE%"
    echo 請先雙擊專案根目錄的 setup.bat 建立 Python 虛擬環境並安裝依賴後，
    echo 再重新執行 reveal-dev-mode.bat。
    echo.
    popd >nul 2>&1
    if not defined WALKSIM_NO_PAUSE pause
    exit /b 1
)

echo [說明] iOS 16 以上系統預設隱藏「開發者模式」開關。
echo        本腳本不需系統管理員權限，將透過 USB 喚醒該設定選項。
echo.
echo 開始前請確認已完成以下 3 件事：
echo   1. 使用 USB 傳輸線將 iPhone 連接至電腦
echo   2. 解鎖 iPhone 螢幕（保持螢幕亮起）
echo   3. 若 iPhone 跳出提示，請點選「信任這部電腦」並輸入裝置密碼
echo.
echo 準備完成後，請按任意鍵開始執行喚醒...
if not defined WALKSIM_NO_PAUSE pause >nul
echo.

echo [執行] 正在透過 USB 喚醒 iPhone「開發者模式」選項...
echo.
"%PMD3_EXE%" amfi reveal-developer-mode
set "EXIT_CODE=!errorlevel!"

echo.
if "!EXIT_CODE!"=="0" (
    echo ============================================================
    echo   [成功] 已成功發送喚醒指令！請依序在 iPhone 上操作：
    echo ============================================================
    echo   1. 若「設定」App 已開啟，請先從多工畫面完全滑掉關閉並重開「設定」
    echo   2. 進入「隱私權與安全性」
    echo   3. 滑到最下方找到「開發者模式」並將開關開啟
    echo   4. 依畫面提示重新啟動 iPhone
    echo   5. 重開機並解鎖後，於彈出視窗點選「開啟」並輸入解鎖密碼
    echo.
    echo   完成後即可回到電腦雙擊 start.bat 啟動 WalkSim-iOS。
) else (
    echo ============================================================
    echo   [失敗] 無法喚醒開發者模式（退出碼：!EXIT_CODE!）
    echo ============================================================
    echo   常見排錯建議：
    echo   1. 確認 iPhone 螢幕已解鎖，且已點選「信任這部電腦」
    echo   2. 嘗試更換支援資料傳輸的 USB 線，或改插電腦主機板後方 USB 埠
    echo   3. 確認電腦已安裝 Apple 裝置驅動（iTunes 桌面版或 Microsoft Store 版
    echo      「Apple 裝置」），且 Apple Mobile Device Service 正在執行
    echo   4. 若手機先前已開啟「開發者模式」，可略過此步驟直接執行 start.bat
)
echo.

popd >nul 2>&1
if not defined WALKSIM_NO_PAUSE pause
exit /b !EXIT_CODE!
