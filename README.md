# AI 資源監看 · AI Resource Monitor

Windows 本機 AI 資源監看工具：即時顯示每張 GPU 的顯存／使用率／溫度／功耗，並找出正在佔用 GPU 的 AI 引擎（llama.cpp、Ollama、LM Studio、ComfyUI、KoboldCpp、vLLM、SD WebUI、AMD AI Chat），顯示其載入的模型、量化、ctx、slots 和運算狀態。顯存與使用率來自 Windows 效能計數器，已在 NVIDIA 與 AMD 顯示卡上測試；其他廠牌理論上可用，但未驗證。

![screenshot](docs/screenshot.png)

## 下載與使用

1. 到 [Releases](../../releases) 下載 `AI-Resource-Monitor.exe`。
2. 雙擊執行，會自動以 Edge／Chrome 的應用程式視窗開啟儀表板。關閉視窗後約 45 秒，後台自動結束。

不需要安裝 Python。NVIDIA 顯卡的溫度和功耗需要 `nvidia-smi`（隨 NVIDIA 驅動安裝）；沒有的話只缺這幾項，其他照常顯示。

> 注意：未簽署的 PyInstaller exe 可能被 Windows SmartScreen 或部分防毒軟件誤報。可自行從原始碼打包（見下）或直接執行 `python ai_monitor.py`。

### 命令列選項

| 選項 | 說明 |
|---|---|
| `--port N` | 本機埠，預設 8765 |
| `--no-window` | 不自動開視窗（用瀏覽器開 `http://127.0.0.1:8765/`） |
| `--keep` | 關閉視窗後後台繼續運行 |

服務只綁定 `127.0.0.1`，不會對外開放。

## 功能

- GPU：環形圖、VRAM／共享記憶體、溫度、功耗、時脈、風扇、開機以來峰值
- 15 分鐘走勢（堆疊面積圖按引擎著色），滑鼠移上去看細節；重開視窗歷史仍在
- AI 引擎卡片：模型、量化、ctx、slots、埠號、運算中／待命、啟動指令
- 休眠中的引擎、其他佔用 GPU 的程式、活動記錄
- 顯存／溫度警示、深色／淺色／自動主題、精簡模式、暫停、匯出 CSV
- 快捷鍵：空白鍵暫停、`T` 主題、`C` 精簡、`1` `2` `3` 時間範圍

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
