# AI 投資團隊（台股當沖多代理委員會）

將現有 **Bot A / Bot B / Bot C** 策略提案升級為「資料 → 提案 → 多空辯論 → 風控長否決 → 盤後覆盤」的多代理管線，並保留確定性風控護欄（**0.435% 交易成本基準、1.5% 硬停損、1.8% 分批停利、流動性硬性否決**）。

## 目錄結構
- `schemas.py`：Pydantic 多代理交接 Schema 與防呆驗證
- `prompts.py`：多空辯論官、風控長（CRO）、盤後覆盤員 System Prompt
- `committee_engine.py`：核心引擎（含確定性護欄與離線安全退避模式）
- `run_pipeline.py`：排程入口（支援 `premarket` / `intraday` / `postmarket`）
- `docs/index.html`：iPhone 友善的 GitHub Pages 儀表板
- `.github/workflows/`：盤前、盤後、盤中外部 Cron 觸發工作流

## 上傳 GitHub 與快速啟用步驟
1. **解壓縮並上傳**整個資料夾內容到你的 GitHub Repository 根目錄。
2. **設定 Repository Secrets**（`Settings → Secrets and variables → Actions`）：
   - `LLM_API_KEY`（若未設定，系統會自動用安全離線模式運行，不會中斷排程）
   - `LLM_BASE_URL`（預設 `https://api.openai.com/v1`，可換成 Gemini OpenAI 相容端點或 OpenRouter）
   - `LLM_MODEL`（例如 `gpt-4o-mini`）
3. **開啟 GitHub Pages**：`Settings → Pages → Branch: main / docs`。
4. **對接現有 Bot A/B/C**：將你原本的輸出整理成 `BotProposal` JSON 陣列，執行：
   ```bash
   python run_pipeline.py --mode intraday --input your_proposals.json
   ```
5. **外部 Cron 觸發盤中工作流**：透過 GitHub API `POST /repos/{owner}/{repo}/actions/workflows/intraday_dispatch.yml/dispatches` 在 09:15–10:30 觸發。
