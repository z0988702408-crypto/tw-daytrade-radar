# AI 投資團隊（台股當沖多代理委員會 · 整合優化版 v3）

已將資料抓取、盤中掃描、多週期引擎、模擬交易、回測、盤後統整與多代理委員會全部對齊同一套契約（`docs/data/` 為單一真相來源、排除 `>= 1000` 元高價股、統一 `0.435%` 成本口徑）。

## 檔案清單
- `fetch_data.py`：盤前/盤後候選股抓取（固定 `TZ_TW`、濾除 `>= 1000` 元、輸出 `docs/data/data.json`）
- `intraday_scanner_2.py`：盤中雙向 BOS + Fib 0.70–0.79 掃描（輸出 `docs/data/intraday.json`，取代舊版 `intraday_scanner.py`）
- `mtf_v2_engine.py`：M/W/D 多週期趨勢與動態配額閘門（修正空方日誤殺多單）
- `multi_paper_bots.py`：三機器人模擬交易（修正缺報價假虧損與未實現成本口徑）
- `backtest_bots.py`：歷史 5m 回測與滾動驗證（切片前先濾除高價與低量股）
- `post_market_summary.py`：盤後統整（優先讀 `docs/data/paper_bots.json`，相容 `side`/`direction`）
- `schemas_2.py`：Pydantic Schema
- `prompts_2.py`：辯論官、CRO、盤後覆盤員 Prompt（對齊各 Bot 停損停利）
- `committee_engine_2.py`：委員會引擎（對齊 `CroDecision.position_scale` 與 `schemas_2.py`）
- `run_pipeline_2.py`：排程入口（支援 `premarket` / `intraday` / `postmarket` 分流，相容 `pct_change`）
- `requirements_2.txt`：Python 依賴
