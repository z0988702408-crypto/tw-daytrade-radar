# 程式碼檢查與優化紀錄（optimized_trading_bots_v2）

## 1. 統一資料路徑（單一真相來源 `docs/data/`）
- `fetch_data.py`：輸出改為 `docs/data/data.json`。
- `intraday_scanner_2.py`：輸出改為 `docs/data/intraday.json`（保留讀取 `docs/data/data.json` 與 `docs/data.json` 相容）。
- `post_market_summary.py`：優先讀取 `docs/data/paper_bots.json` 與 `docs/data/intraday.json`（保留退回舊版 `paper_portfolio.json`）。

## 2. 修正關鍵邏輯 Bug
- **`multi_paper_bots.py`**：
  - 缺即時報價時不再退回 `entry_px` 硬扣 `0.435%` 造成 `eod_flat` 假虧損，改標記 `quote_missing: True` 並列入 `missing_quote_codes`。
  - 未實現損益（`unrealized_pnl`）與已實現損益統一扣除 `COST_ROUND_TRIP_PCT`（`0.435%`）。
- **`mtf_v2_engine.py`**：
  - 修正 `bear` 日 `style != "bos"` 誤殺所有 `event_orb` / `guard` 多單的條件，改為僅擋空方日的純 `fib` 逆勢多單，並允許 `open_vol_ok` 或 `bos_ok` 條件通過。
- **`post_market_summary.py`**：
  - 方向統計欄位同時相容 `"side"` 與 `"direction"`，避免 `by_direction` 全部落入 `unknown`。
  - 尾盤強平統計同時計算 `"eod_flat"` 與 `"尾盤強平"`。

## 3. 時區與樣本過濾優化
- **`fetch_data.py`**：固定 `TZ_TW`（UTC+8），並於產生候選池時先排除 `>= 1000` 元高價股。
- **`backtest_bots.py`**：切片 `[:limit_symbols]` 前先排除高價股與低成交值標的，避免浪費有效回測樣本數。
