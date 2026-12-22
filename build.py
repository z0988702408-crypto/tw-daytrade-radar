import datetime
import json
import os
import urllib.request
import urllib.error

# ==========================================
# 1. 客製化篩選參數設定區（可依習慣微調）
# ==========================================
MIN_PRICE = 20.0          # 最低股價（元）
MAX_PRICE = 350.0         # 最高股價（元）
MIN_TRADE_VAL_E = 8.0     # 最低成交值（億元），兼顧流動性與上櫃中小型股
MIN_AMPLITUDE = 2.8       # 最低日內振幅（%），扣除約 0.435% 交易成本後仍有空間
TOP_N = 25                # 每日最終顯示檔數上限
INCLUDE_TPEX = True       # 是否納入上櫃股票（TPEx）
REQUIRE_ABOVE_MA5 = False # 是否強制要求「收盤 > 5日均線」（設為 False 則保留所有標的並在卡片標示站上/跌破）

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
}


def fetch_json(url: str):
    req = urllib.request.Request(url, headers=HEADERS)
    with urllib.request.urlopen(req, timeout=25) as resp:
        return json.loads(resp.read().decode("utf-8"))


def safe_float(val, default=0.0):
    if val is None:
        return default
    s = str(val).strip().replace(",", "")
    if s in ("", "-", "--", "---", "N/A", "null"):
        return default
    try:
        return float(s)
    except ValueError:
        return default


def is_regular_stock(code: str) -> bool:
    code = str(code).strip()
    return len(code) == 4 and code.isdigit() and not code.startswith("0")


def get_twse_data():
    """抓取上市每日行情、當沖白名單、處置股清單"""
    # 1. 上市全市場收盤行情
    quotes = fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL")

    # 2. 上市每日現股當沖標的（白名單）與暫停先賣後買清單
    daytrade_allow = set()
    suspend_short = set()
    try:
        twtb4u = fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/TWTB4U")
        for r in twtb4u:
            c = str(r.get("Code", r.get("證券代號", ""))).strip()
            if is_regular_stock(c):
                daytrade_allow.add(c)
                # 若有暫停先賣後買註記
                note = str(r.get("SuspensionFlag", r.get("暫停現股賣出後現款買進當沖註記", ""))).strip()
                if note and note not in ("", "N", "否"):
                    suspend_short.add(c)
    except Exception as e:
        print(f"[WARN] TWSE TWTB4U fetch failed: {e}")

    try:
        twtbau1 = fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/TWTBAU1")
        for r in twtbau1:
            c = str(r.get("Code", r.get("證券代號", ""))).strip()
            if is_regular_stock(c):
                suspend_short.add(c)
    except Exception:
        pass

    # 3. 上市處置股清單（黑名單）
    punished = set()
    try:
        punish_list = fetch_json("https://openapi.twse.com.tw/v1/announcement/punish")
        for r in punish_list:
            c = str(r.get("Code", r.get("證券代號", ""))).strip()
            if is_regular_stock(c):
                punished.add(c)
    except Exception as e:
        print(f"[WARN] TWSE punish fetch failed: {e}")

    # 4. 上市月均價（近似 20MA 參考）
    month_avg_map = {}
    try:
        avg_rows = fetch_json("https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_AVG_ALL")
        for r in avg_rows:
            c = str(r.get("Code", "")).strip()
            m_avg = safe_float(r.get("MonthlyAveragePrice", 0))
            if c and m_avg > 0:
                month_avg_map[c] = m_avg
    except Exception:
        pass

    stocks = []
    data_date = ""
    for r in quotes:
        code = str(r.get("Code", "")).strip()
        if not is_regular_stock(code):
            continue
        if code in punished:
            continue
        # 若白名單有成功抓到，嚴格過濾非現股當沖標的
        if daytrade_allow and code not in daytrade_allow:
            continue

        data_date = str(r.get("Date", data_date)).strip()
        open_p = safe_float(r.get("OpeningPrice"))
        high_p = safe_float(r.get("HighestPrice"))
        low_p = safe_float(r.get("LowestPrice"))
        close_p = safe_float(r.get("ClosingPrice"))
        change = safe_float(r.get("Change"))
        trade_val_e = safe_float(r.get("TradeValue")) / 1e8  # 轉成億元
        trade_vol_lots = safe_float(r.get("TradeVolume")) / 1000.0  # 轉成張數

        if close_p <= 0 or low_p <= 0:
            continue

        prev_close = close_p - change
        pct = (change / prev_close * 100.0) if prev_close > 0 else 0.0
        amp = (high_p - low_p) / prev_close * 100.0 if prev_close > 0 else (high_p - low_p) / low_p * 100.0

        stocks.append({
            "market": "上市",
            "date": data_date,
            "code": code,
            "name": str(r.get("Name", "")).strip(),
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": close_p,
            "pct": pct,
            "amp": amp,
            "val_e": trade_val_e,
            "vol_lots": trade_vol_lots,
            "ma20_ref": month_avg_map.get(code, 0.0),
            "only_buy_first": code in suspend_short,
        })
    return stocks


def get_tpex_data():
    """抓取上櫃每日行情、當沖白名單、處置股清單"""
    if not INCLUDE_TPEX:
        return []

    quotes = fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes")

    # 上櫃當沖白名單
    daytrade_allow = set()
    suspend_short = set()
    try:
        dt_rows = fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_securities")
        for r in dt_rows:
            c = str(r.get("SecuritiesCompanyCode", r.get("Code", ""))).strip()
            if is_regular_stock(c):
                daytrade_allow.add(c)
                remark = str(r.get("Remark", r.get("Note", ""))).strip()
                if "*" in remark or "＊" in remark or "暫停" in remark:
                    suspend_short.add(c)
    except Exception as e:
        print(f"[WARN] TPEx daytrade allow fetch failed: {e}")

    # 上櫃處置股黑名單
    punished = set()
    try:
        punish_rows = fetch_json("https://www.tpex.org.tw/openapi/v1/tpex_disposal_information")
        for r in punish_rows:
            c = str(r.get("SecuritiesCompanyCode", r.get("Code", ""))).strip()
            if is_regular_stock(c):
                punished.add(c)
    except Exception as e:
        print(f"[WARN] TPEx disposal fetch failed: {e}")

    stocks = []
    for r in quotes:
        code = str(r.get("SecuritiesCompanyCode", "")).strip()
        if not is_regular_stock(code):
            continue
        if code in punished:
            continue
        if daytrade_allow and code not in daytrade_allow:
            continue

        open_p = safe_float(r.get("Open"))
        high_p = safe_float(r.get("High"))
        low_p = safe_float(r.get("Low"))
        close_p = safe_float(r.get("Close"))
        change = safe_float(r.get("Change"))
        trade_val_e = safe_float(r.get("TransactionAmount")) / 1e8
        trade_vol_lots = safe_float(r.get("TradingShares")) / 1000.0

        if close_p <= 0 or low_p <= 0:
            continue

        prev_close = close_p - change
        pct = (change / prev_close * 100.0) if prev_close > 0 else 0.0
        amp = (high_p - low_p) / prev_close * 100.0 if prev_close > 0 else (high_p - low_p) / low_p * 100.0

        stocks.append({
            "market": "上櫃",
            "date": str(r.get("Date", "")).strip(),
            "code": code,
            "name": str(r.get("CompanyName", "")).strip(),
            "open": open_p,
            "high": high_p,
            "low": low_p,
            "close": close_p,
            "pct": pct,
            "amp": amp,
            "val_e": trade_val_e,
            "vol_lots": trade_vol_lots,
            "ma20_ref": 0.0,
            "only_buy_first": code in suspend_short,
        })
    return stocks


def update_history_and_calc_ma(today_stocks, history_path="data/history.json"):
    """累積每日收盤價與成交量，自動計算 5MA、20MA 與量比"""
    os.makedirs(os.path.dirname(history_path), exist_ok=True)
    if os.path.exists(history_path):
        try:
            with open(history_path, "r", encoding="utf-8") as f:
                history = json.load(f)
        except Exception:
            history = {}
    else:
        history = {}

    for s in today_stocks:
        code = s["code"]
        d = s["date"]
        if not d:
            continue
        records = history.get(code, [])
        # 避免同一天重複寫入
        records = [rec for rec in records if rec.get("d") != d]
        records.append({
            "d": d,
            "c": s["close"],
            "v": s["vol_lots"]
        })
        records.sort(key=lambda x: x["d"])
        records = records[-25:]  # 僅保留最近 25 個交易日
        history[code] = records

        closes = [x["c"] for x in records]
        vols = [x["v"] for x in records]

        ma5 = sum(closes[-5:]) / len(closes[-5:]) if closes else s["close"]
        # 若歷史不足 10 天且有官方月均價，則以官方月均價輔助顯示
        if len(closes) >= 10:
            ma20 = sum(closes[-20:]) / len(closes[-20:])
        elif s["ma20_ref"] > 0:
            ma20 = s["ma20_ref"]
        else:
            ma20 = sum(closes) / len(closes)

        prev_vols = vols[:-1][-5:]
        avg_prev_vol = sum(prev_vols) / len(prev_vols) if prev_vols else s["vol_lots"]
        vol_ratio = (s["vol_lots"] / avg_prev_vol) if avg_prev_vol > 0 else 1.0

        s["ma5"] = ma5
        s["ma20"] = ma20
        s["above_ma5"] = s["close"] >= ma5
        s["above_ma20"] = s["close"] >= ma20
        s["vol_ratio"] = vol_ratio
        s["hist_days"] = len(closes)

    with open(history_path, "w", encoding="utf-8") as f:
        json.dump(history, f, ensure_ascii=False)


def build_html(top_stocks, latest_date_str, tw_now_str):
    cards = []
    for idx, s in enumerate(top_stocks, 1):
        pct = s["pct"]
        if pct > 0:
            price_cls = "up"
            sign = "+"
        elif pct < 0:
            price_cls = "down"
            sign = ""
        else:
            price_cls = "flat"
            sign = ""

        # 技術面標籤（日K與均線站位）
        tags = []
        mkt_cls = "tag-twse" if s["market"] == "上市" else "tag-tpex"
        tags.append(f'<span class="tag {mkt_cls}">{s["market"]}</span>')

        if s["only_buy_first"]:
            tags.append('<span class="tag tag-warn">僅限先買後賣</span>')

        if s["above_ma5"] and s["above_ma20"]:
            tags.append('<span class="tag tag-bull">站上5MA & 月線</span>')
        elif s["above_ma5"]:
            tags.append('<span class="tag tag-bull">站上5MA</span>')
        elif not s["above_ma5"] and not s["above_ma20"]:
            tags.append('<span class="tag tag-bear">跌破5MA & 月線</span>')
        else:
            tags.append('<span class="tag tag-neutral">均線糾結</span>')

        # K棒型態與量能
        body_pct = ((s["close"] - s["open"]) / s["open"] * 100.0) if s["open"] > 0 else 0.0
        if body_pct >= 2.5 and s["vol_ratio"] >= 1.5:
            tags.append('<span class="tag tag-hot">爆量長紅</span>')
        elif s["vol_ratio"] >= 1.8:
            tags.append(f'<span class="tag tag-hot">量增 {s["vol_ratio"]:.1f}x</span>')
        elif body_pct <= -2.5:
            tags.append('<span class="tag tag-bear">長黑測撐</span>')

        tags_html = "".join(tags)
        yahoo_url = f"https://tw.stock.yahoo.com/quote/{s['code']}.TW" if s["market"] == "上市" else f"https://tw.stock.yahoo.com/quote/{s['code']}.TWO"

        card = f"""
        <div class="card" data-market="{s['market']}" data-trend="{'bull' if s['above_ma5'] else 'bear'}">
          <div class="card-top">
            <div class="title-wrap">
              <span class="rank">#{idx}</span>
              <a href="{yahoo_url}" target="_blank" rel="noopener" class="stock-link">
                <span class="code">{s['code']}</span>
                <span class="name">{s['name']}</span>
              </a>
            </div>
            <div class="price-box {price_cls}">
              <div class="close">{s['close']:.2f}</div>
              <div class="pct">{sign}{pct:.2f}%</div>
            </div>
          </div>
          <div class="tags">{tags_html}</div>
          <div class="metrics">
            <div class="m-item"><span>日振幅</span><b>{s['amp']:.2f}%</b></div>
            <div class="m-item"><span>成交值</span><b>{s['val_e']:.1f}億</b></div>
            <div class="m-item"><span>5MA / 月線</span><b>{s['ma5']:.1f} / {s['ma20']:.1f}</b></div>
            <div class="m-item"><span>昨高 / 昨低</span><b>{s['high']:.1f} / {s['low']:.1f}</b></div>
          </div>
        </div>
        """
        cards.append(card)

    cards_html = "
".join(cards) if cards else '<div class="empty">目前無符合條件標的，或非交易日資料尚未更新。</div>'

    return f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <meta name="apple-mobile-web-app-title" content="當沖雷達" />
  <title>台股盤前當沖雷達</title>
  <style>
    :root {{
      --bg: #0b0e14;
      --card: #151a23;
      --border: #242c3a;
      --text: #f1f5f9;
      --muted: #94a3b8;
      --up: #ff4d4f;
      --down: #22c55e;
      --accent: #38bdf8;
    }}
    * {{ box-sizing: border-box; -webkit-tap-highlight-color: transparent; }}
    body {{
      font-family: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", sans-serif;
      background: var(--bg);
      color: var(--text);
      margin: 0;
      padding: env(safe-area-inset-top, 16px) 14px 36px 14px;
    }}
    header {{
      position: sticky;
      top: 0;
      z-index: 10;
      background: rgba(11, 14, 20, 0.92);
      backdrop-filter: blur(10px);
      -webkit-backdrop-filter: blur(10px);
      padding: 12px 0 10px 0;
      border-bottom: 1px solid var(--border);
      margin-bottom: 12px;
    }}
    h1 {{ font-size: 19px; margin: 0 0 4px 0; letter-spacing: 0.3px; }}
    .sub {{ font-size: 12px; color: var(--muted); line-height: 1.4; }}
    .filters {{
      display: flex;
      gap: 8px;
      margin-top: 10px;
      overflow-x: auto;
    }}
    .btn {{
      background: var(--card);
      color: var(--muted);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 6px 13px;
      font-size: 12px;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
    }}
    .btn.active {{
      background: var(--accent);
      color: #06121e;
      border-color: var(--accent);
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 13px 14px;
      margin-bottom: 10px;
    }}
    .card-top {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      margin-bottom: 8px;
    }}
    .title-wrap {{ display: flex; align-items: baseline; gap: 7px; }}
    .rank {{ font-size: 12px; font-weight: 700; color: var(--muted); }}
    .stock-link {{ text-decoration: none; color: inherit; display: inline-flex; align-items: baseline; gap: 6px; }}
    .code {{ font-size: 17px; font-weight: 800; color: var(--accent); }}
    .name {{ font-size: 17px; font-weight: 700; color: var(--text); }}
    .price-box {{ text-align: right; }}
    .price-box .close {{ font-size: 17px; font-weight: 800; }}
    .price-box .pct {{ font-size: 12px; font-weight: 700; }}
    .up {{ color: var(--up); }}
    .down {{ color: var(--down); }}
    .flat {{ color: var(--muted); }}
    .tags {{ display: flex; flex-wrap: wrap; gap: 5px; margin-bottom: 10px; }}
    .tag {{
      font-size: 11px;
      font-weight: 600;
      padding: 2px 7px;
      border-radius: 6px;
    }}
    .tag-twse {{ background: rgba(56, 189, 248, 0.14); color: #7dd3fc; }}
    .tag-tpex {{ background: rgba(168, 85, 247, 0.16); color: #d8b4fe; }}
    .tag-bull {{ background: rgba(255, 77, 79, 0.15); color: #ff7875; }}
    .tag-bear {{ background: rgba(34, 197, 94, 0.15); color: #4ade80; }}
    .tag-neutral {{ background: rgba(148, 163, 184, 0.15); color: #cbd5e1; }}
    .tag-hot {{ background: rgba(250, 173, 20, 0.18); color: #ffd666; }}
    .tag-warn {{ background: rgba(250, 140, 22, 0.22); color: #ffa940; }}
    .metrics {{
      display: grid;
      grid-template-columns: repeat(2, 1fr);
      gap: 6px 12px;
      border-top: 1px solid rgba(255,255,255,0.06);
      padding-top: 8px;
      font-size: 12px;
    }}
    .m-item {{ display: flex; justify-content: space-between; color: var(--muted); }}
    .m-item b {{ color: var(--text); font-weight: 600; }}
    .empty {{ text-align: center; color: var(--muted); padding: 40px 10px; font-size: 14px; }}
    footer {{ text-align: center; font-size: 11px; color: var(--muted); margin-top: 18px; line-height: 1.5; }}
  </style>
</head>
<body>
  <header>
    <h1>台股盤前當沖雷達（上市＋上櫃）</h1>
    <div class="sub">資料基準日：{latest_date_str} ｜ 產出：{tw_now_str}<br/>已過濾處置股與非當沖標的 ｜ 點擊股名可開 Yahoo 走勢</div>
    <div class="filters">
      <button class="btn active" onclick="filterCards('all', this)">全部 ({len(top_stocks)})</button>
      <button class="btn" onclick="filterCards('bull', this)">站上5MA偏多</button>
      <button class="btn" onclick="filterCards('twse', this)">僅上市</button>
      <button class="btn" onclick="filterCards('tpex', this)">僅上櫃</button>
    </div>
  </header>

  <main id="list">
    {cards_html}
  </main>

  <footer>
    篩選條件：股價 {MIN_PRICE:.0f}~{MAX_PRICE:.0f}元、成交值 ≥ {MIN_TRADE_VAL_E:.0f}億、日振幅 ≥ {MIN_AMPLITUDE:.1f}%<br/>
    ※ 均線數值隨每日排程累積愈趨精準；盤前請留意早盤跳空與五檔流動性。
  </footer>

  <script>
    function filterCards(mode, btn) {{
      document.querySelectorAll('.btn').forEach(b => b.classList.remove('active'));
      btn.classList.add('active');
      document.querySelectorAll('.card').forEach(card => {{
        const m = card.getAttribute('data-market');
        const t = card.getAttribute('data-trend');
        let show = true;
        if (mode === 'bull') show = (t === 'bull');
        else if (mode === 'twse') show = (m === '上市');
        else if (mode === 'tpex') show = (m === '上櫃');
        card.style.display = show ? 'block' : 'none';
      }});
    }}
  </script>
</body>
</html>
"""


def main():
    all_stocks = []
    try:
        twse = get_twse_data()
        print(f"Fetched TWSE valid daytrade stocks: {len(twse)}")
        all_stocks.extend(twse)
    except Exception as e:
        print(f"[ERROR] TWSE fetch failed: {e}")

    try:
        tpex = get_tpex_data()
        print(f"Fetched TPEx valid daytrade stocks: {len(tpex)}")
        all_stocks.extend(tpex)
    except Exception as e:
        print(f"[ERROR] TPEx fetch failed: {e}")

    if not all_stocks:
        raise RuntimeError("無法取得任何上市或上櫃行情資料，中止更新。")

    # 更新本地歷史紀錄並計算 5MA / 20MA / 量比
    update_history_and_calc_ma(all_stocks)

    # 依條件篩選
    filtered = []
    for s in all_stocks:
        if not (MIN_PRICE <= s["close"] <= MAX_PRICE):
            continue
        if s["val_e"] < MIN_TRADE_VAL_E:
            continue
        if s["amp"] < MIN_AMPLITUDE:
            continue
        if REQUIRE_ABOVE_MA5 and not s["above_ma5"]:
            continue

        # 綜合動能評分：振幅 × 成交值平方根 × 量能加權
        vol_bonus = min(max(s.get("vol_ratio", 1.0), 0.8), 2.5)
        s["score"] = s["amp"] * (s["val_e"] ** 0.5) * (vol_bonus ** 0.3)
        filtered.append(s)

    filtered.sort(key=lambda x: x["score"], reverse=True)
    top_stocks = filtered[:TOP_N]

    latest_date = max((s["date"] for s in all_stocks if s["date"]), default="最新交易日")
    tw_now = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")

    html = build_html(top_stocks, latest_date, tw_now)
    with open("index.html", "w", encoding="utf-8") as f:
        f.write(html)
    print(f"Generated index.html with {len(top_stocks)} candidates.")


if __name__ == "__main__":
    main()
