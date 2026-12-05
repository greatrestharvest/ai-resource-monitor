# AI 資源監看 · AI Resource Monitor

Windows 本機 AI 資源監看與控制工具（v3.0）：即時顯示每張 GPU 的顯存／使用率／溫度／功耗，並找出正在佔用 GPU 的 AI 引擎（llama.cpp、Ollama、LM Studio、ComfyUI、KoboldCpp、vLLM、SD WebUI、AMD AI Chat），顯示其載入的模型、量化、ctx、slots 和運算狀態。顯存與使用率來自 Windows 效能計數器，已在 NVIDIA 與 AMD 顯示卡上測試；其他廠牌理論上可用，但未驗證。

![screenshot](docs/screenshot.png)

## 下載與使用

1. 到 [Releases](../../releases) 下載 `AI-Resource-Monitor.exe`。
2. 雙擊執行，會自動以 Edge／Chrome 的獨立應用程式視窗（無分頁、無網址列）開啟儀表板。關閉視窗後約 45 秒，後台自動結束；若要讓 AI 助手隨時讀取狀態，改用 `--keep --no-window` 常駐（見下）。

不需要安裝 Python。NVIDIA 顯卡的溫度和功耗需要 `nvidia-smi`（隨 NVIDIA 驅動安裝）；沒有的話只缺這幾項，其他照常顯示。

> 注意：未簽署的 PyInstaller exe 可能被 Windows SmartScreen 或部分防毒軟件誤報。可自行從原始碼打包（見下）或直接執行 `python ai_monitor.py`。

### 命令列選項

| 選項 | 說明 |
|---|---|
| `--port N` | 本機埠，預設 8765 |
| `--no-window` | 不自動開視窗（用瀏覽器開 `http://127.0.0.1:8765/`） |
| `--keep` | 關閉視窗後後台繼續運行 |

開機常駐（供 AI 助手使用）：把 `AI-Resource-Monitor.exe --keep --no-window` 的捷徑放進 `shell:startup`。

服務只綁定 `127.0.0.1`，不會對外開放。

## 功能

- GPU：環形圖、VRAM／共享記憶體、溫度、功耗、時脈、風扇、開機以來峰值
- 15 分鐘走勢（堆疊面積圖按引擎著色），滑鼠移上去看細節；重開視窗歷史仍在
- AI 引擎卡片：模型、量化、ctx、slots、埠號、運算中／待命、啟動指令
- 休眠中的引擎、其他佔用 GPU 的程式、活動記錄
- 顯存／溫度警示、深色／淺色／自動主題、精簡模式、暫停、匯出 CSV
- 快捷鍵：空白鍵暫停、`T` 主題、`C` 精簡、`X` 控制面板、`1` `2` `3` 時間範圍

## 控制系統（人與 AI 共用）

同一個後台同時提供畫面和 REST API，AI 助手（或你的腳本）可讀取即時狀態並調度資源。畫面右下角 ⚙ 或按 `X` 開控制面板：列出所有佔用 VRAM 的引擎（包括待命中的），每個有「終止進程」掣（第一下變「確定終止？」，4 秒內再按才執行），另有審計日誌分頁。

| 端點 | 說明 |
|---|---|
| `GET /api/stats` | 即時快照（每秒更新）：GPU、引擎、模型、VRAM、CPU、記憶體 |
| `GET /api/history` | 最近 15 分鐘歷史 |
| `GET /api/control/actions` | 可用動作清單 |
| `GET /api/control/engines` | 全部引擎（含待命）與 GPU |
| `GET /api/control/audit` | 最近 50 筆操作記錄 |
| `POST /api/control/execute` | 執行動作，body 為 JSON：`{"action": "...", ...}` |

動作：`list_engines`、`get_stats`、`kill`（`pid`）、`kill_all`（`confirm: true`）、`comfyui_queue`、`comfyui_clear`。

```bash
curl -s -X POST http://127.0.0.1:8765/api/control/execute \
     -H "Content-Type: application/json" -d '{"action":"list_engines"}'
```

安全設計：

- `kill` 只接受已偵測為 AI 引擎的 PID（連同其子進程），不能終止任意程式。
- 所有 POST 必須是 `application/json`，並檢查 `Host`／`Origin`，擋掉其他網頁對本機服務的跨站請求與 DNS rebinding。
- 每個動作（包括失敗）都寫入審計日誌，並附加到 `%LOCALAPPDATA%\AI-Resource-Monitor\audit.jsonl`。API 不提供清除日誌。
- 沒有登入驗證：任何能在本機執行程式的使用者都能呼叫 API。

已知限制：`comfyui_queue`／`comfyui_clear` 只用模擬的 ComfyUI 伺服器測過，未對真正的 ComfyUI 測試。

## 從原始碼執行／打包

```bat
pip install -r requirements.txt
python ai_monitor.py            REM 直接執行
build.bat                       REM 打包成 dist\AI-Resource-Monitor.exe
```

需要 Windows 10/11 與 Python 3.10+。

## 已知限制

- 只支援 Windows（使用 PDH 計數器）。
- tok/s 僅在 llama.cpp 以 `--metrics` 啟動時顯示。
- 引擎辨識靠程序名稱和本機 API 探測；未列出的引擎會歸入「其他程式」。

## License

MIT
