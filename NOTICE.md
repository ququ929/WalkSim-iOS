# 第三方授權與衍生聲明（NOTICE）

本專案 **WalkSim-iOS** 以 **GNU General Public License v3.0（GPL-3.0）** 授權釋出（完整條文見根目錄 [LICENSE](LICENSE)）。

---

## 一、上游專案授權與版權保留（LocWarp — MIT License）

本專案係以開源專案 **[LocWarp](https://github.com/keezxc1223/locwarp)**（MIT License）為程式碼基底進行精簡改裝與重構（Strip-down Refactor），保留其 `pymobiledevice3` 裝置連線管理與開發者映像檔（DDI）檢測等核心通訊基礎，並精簡為純 USB 連線架構。

茲依 MIT 授權條款完整保留原作者之著作權聲明與授權全文如下：

```text
MIT License

Copyright (c) 2026 keezxc1223

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 二、WalkSim-iOS 之刪減與修改摘要

相較於原始 `LocWarp` 專案，本衍生專案進行了以下結構性刪減與安全重構：

1. **精簡為純 USB 架構並移除桌面封裝與高風險功能**：
   - 完全移除 Electron 桌面外殼、React / Vite / TypeScript 建置鏈、PyInstaller 打包設定、瀏覽器擴充功能、Wi-Fi 連線／Wi-Fi Tunnel 模組與所有舊版啟動器。
   - 徹底刪除任意座標瞬移、無限循環路線、GPX 匯入／匯出、地址搜尋（Geocoding）、座標書籤、歷史紀錄、冷卻計時器、多裝置同步、手機遠端網頁操控與所有專用自動模式。
   - 徹底移除啟動自動連線與任何背景自動重連看門狗機制。
2. **新增步行物理、防瞬移安全護欄與受控多點路徑**：
   - 實作 `WalkEngine` 物理引擎：強制 `18.0 km/h` 速度硬上限（預設 `18.0 km/h`）、1.0–1.5 秒平滑加減速、±0.5 km/h 低頻巡航速度浮動、零橫向漂移直線移動。
   - 加入 Haversine 單步位移守衛（`1.15x` 時間排程容錯），每次寫入裝置前強制檢核，異常跳點一律拒絕寫入並停機。
   - 實作起點鎖定機制與瀏覽器定位 `<= 200m` 誤差防呆門檻；鎖定後全面停用起點輸入並無任何瞬移 API。
   - 重構受控多點路徑規劃（Waypoint Route）：載入或啟動時一律從目前鎖定位置平滑步行銜接至路徑第 1 點（超過 `500m` 需二次確認），僅支援單次走完即停或原路折返（嚴禁無限循環），常用路線僅儲存於瀏覽器 `localStorage`（不於專案目錄落盤真實座標）。
   - 實作「拔除 USB 即停、嚴禁背景自動重連」、關閉分頁原地暫停防誤關，以及距初始起點 `> 150m` 時之「還原真實定位」二次防呆確認。
   - 新增純靜態單頁前端（原生 HTML / CSS / JavaScript + Leaflet + OpenStreetMap）與 Windows 一鍵批次檔（`setup.bat`、`reveal-dev-mode.bat`、`start.bat` 自動 UAC 提權與 Apple USB 驅動檢測）。

---

## 三、主要相依開源元件

- **[pymobiledevice3](https://github.com/doronz88/pymobiledevice3)**（GPL-3.0）：iOS 裝置純 USB 底層通道、DVT / RemoteServices、開發者模式喚醒與模擬定位協定支援。
- **FastAPI / Starlette / Uvicorn / Pydantic**：本機 REST API 與 WebSocket 服務。
- **[Leaflet](https://leafletjs.com/)**（BSD-2-Clause）與 **[OpenStreetMap](https://www.openstreetmap.org/)**（ODbL）：互動式地圖顯示與圖磚資料。
