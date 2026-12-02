# Changelog

本專案變更紀錄遵循 [Keep a Changelog](https://keepachangelog.com/zh-TW/1.1.0/) 規範與語意化版本（Semantic Versioning）。

## [1.0.0] - 2026-12-02

### Added
- **純 USB 專精版後端（FastAPI + pymobiledevice3）**：
  - 支援 iOS 16+ 透過實體 USB 傳輸線建立持久化模擬定位通道（iOS 17+ 採 `CoreDeviceTunnelProxy` + RSD + DVT；iOS 16 採 Legacy Lockdown）。
  - `WalkEngine` 物理與安全引擎：強制 `18.0 km/h` 速度硬上限（預設 `18.0 km/h`）、1.0–1.5 秒平滑加減速、±0.5 km/h 低頻巡航速度浮動、零橫向漂移。
  - 防瞬移護欄：鎖定起點後全面禁瞬移、Haversine 單步位移守衛（`1.15x` 時間容錯）、`state.json` 每秒原子化狀態持久化。
  - 受控多點路徑規劃（Waypoint Route）：一律從目前位置平滑步行銜接至第 1 點（超過 `500m` 二次確認）、中間節點 `< 2.5m` 平滑轉向、終點 `< 1.5m` 平滑煞停；僅支援單次走完即停或原路折返（嚴禁無限循環）。
  - 斷線保護與收工防呆：拔除 USB 立即停止步行並嚴禁背景自動重連；關閉瀏覽器分頁僅原地暫停不中斷裝置連線；距起點超過 `150m` 時還原真實定位強制跳出二次確認。
  - 本機安全防護：HTTP CORS 與 WebSocket Origin 嚴格限定 `127.0.0.1` / `localhost`。
- **純靜態單頁前端（HTML / CSS / JavaScript + Leaflet + OpenStreetMap）**：
  - 瀏覽器定位偵測強制檢查誤差 `<= 200m`，超標或失敗時引導改用 `state.json` 上次紀錄或手動輸入。
  - 支援鍵盤 8 方向即時操控（`W/A/S/D` 或方向鍵，支援 `window.blur` 與切換分頁防卡鍵）、地圖單點步行、多點路徑編輯與 `localStorage` 路線管理／JSON 備份匯出入。
  - 常駐右上角「還原真實定位（Clear）」按鈕與斷線安全提醒視窗。
- **Windows 一鍵腳本與開源合規**：
  - `setup.bat`：檢查 Python 3.10+、建立 `.venv`、安裝依賴並自動檢測 Apple USB 驅動（`Apple Mobile Device Service`）。
  - `reveal-dev-mode.bat`：免系統管理員權限一鍵喚醒 iPhone「開發者模式」開關。
  - `start.bat`：自動請求 UAC 系統管理員權限、自動遞增可用埠號並開啟系統預設瀏覽器。
  - 完整 `LICENSE`（GPL-3.0）、`NOTICE.md`（保留上游 LocWarp MIT 授權聲明與衍生修改摘要）與 `README.md`。
