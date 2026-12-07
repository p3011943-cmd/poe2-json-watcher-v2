# PoE 2 1.0 雲端 JSON 監控 ＋ 本地隔離同步套件

這是一套獨立、輕量、零外部依賴的雲端監控與沙盒導入系統，**完全不修改正式版 Path of Building 主程式與 `Documents` 存檔**。

## 專案結構
- `.github/workflows/watch_poe2_json.yml`：GitHub Actions 雲端排程（每 10 分鐘自動執行，支援手動一鍵測試通知）
- `scripts/watch_poe2_json.py`：監控 GGG 官方 `grindinggear`（`poe2-skilltree-export` 及任何新 PoE 2 倉庫）與 `PathOfBuildingCommunity/PathOfBuilding-PoE2` 測試／開發／1.0 分支
- `released_json/`：雲端偵測到 1.0 新 JSON 後自動下載並 Commit 到這裡
- `state/last_seen.json`：去重紀錄檔，確保不會每 10 分鐘重複洗版 Discord
- `sync_to_sandbox.bat` / `sync_to_sandbox.py`：本地一鍵隔離同步工具，拉取最新檔案並導入 `C:\PoE_Strategy_Suite\sandbox_pob2_1_0\`

## 本地一鍵隔離同步
收到 Discord 通知後，雙擊 `sync_to_sandbox.bat` 即可：
1. 自動執行 `git pull --ff-only` 取得最新 `released_json/`
2. 安全複製到 `C:\PoE_Strategy_Suite\sandbox_pob2_1_0\incoming_json\`
3. 自動將最新 1.0 天賦樹就位至 `C:\PoE_Strategy_Suite\sandbox_pob2_1_0\TreeData\1_0\data.json`
4. 內建硬性路徑防呆鎖，絕對禁止寫入正式版 PoB 目錄與 `Documents` 存檔
