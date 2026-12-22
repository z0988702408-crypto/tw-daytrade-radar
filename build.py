import datetime
import urllib.request
import json

# 抓取證交所每日收盤行情 OpenAPI
url = "https://twse.com.tw"
req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
with urllib.request.urlopen(req, timeout=20) as resp:
    data = json.loads(resp.read().decode("utf-8"))

candidates = []
for row in data:
    code = row.get("Code", "")
    # 只看4碼普通股，排除ETF/權證
    if len(code) != 4 or not code.isdigit() or code.startswith("0"):
        continue
    try:
        close_p = float(row["ClosingPrice"])
        high_p = float(row["HighestPrice"])
        low_p = float(row["LowestPrice"])
        trade_val = float(row["TradeValue"]) / 1e8  # 轉成「億元」
        change = float(row["Change"])
    except (ValueError, KeyError):
        continue

    if close_p <= 0 or low_p <= 0:
        continue

    amp = (high_p - low_p) / low_p * 100  # 振幅(%)
    pct = change / (close_p - change) * 100 if (close_p - change) != 0 else 0

    # 篩選條件：成交值 > 5億、振幅 >= 2.5%、股價 15~500 元
    if trade_val >= 5 and amp >= 2.5 and 15 <= close_p <= 500:
        candidates.append({
            "code": code,
            "name": row.get("Name", ""),
            "close": close_p,
            "pct": pct,
            "amp": amp,
            "val": trade_val
        })

# 依「振幅 × 成交值權重」排序取前 20 名
candidates.sort(key=lambda x: x["amp"] * (x["val"] ** 0.5), reverse=True)
top_list = candidates[:20]

tw_now = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")

cards_html = ""
for s in top_list:
    color = "#ff4d4f" if s["pct"] > 0 else ("#52c41a" if s["pct"] < 0 else "#d9d9d9")
    sign = "+" if s["pct"] > 0 else ""
    cards_html += f"""
    <div class="card">
      <div class="row-top">
        <div><span class="code">{s['code']}</span> <span class="name">{s['name']}</span></div>
        <div class="price" style="color:{color}">{s['close']:.2f} ({sign}{s['pct']:.2f}%)</div>
      </div>
      <div class="row-bot">
        <span>振幅 <b>{s['amp']:.2f}%</b></span>
        <span>成交值 <b>{s['val']:.1f} 億</b></span>
      </div>
    </div>
    """

html = f"""<!DOCTYPE html>
<html lang="zh-Hant">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0" />
  <meta name="apple-mobile-web-app-capable" content="yes" />
  <meta name="apple-mobile-web-app-status-bar-style" content="black-translucent" />
  <title>台股盤前當沖雷達</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; background: #0f1115; color: #f0f0f0; margin: 0; padding: 16px; }}
    header {{ margin-bottom: 14px; }}
    h1 {{ font-size: 20px; margin: 0 0 4px 0; }}
    .sub {{ font-size: 12px; color: #8c8c8c; }}
    .card {{ background: #1a1d24; border-radius: 12px; padding: 12px 14px; margin-bottom: 10px; border: 1px solid #2a2f3a; }}
    .row-top {{ display: flex; justify-content: space-between; align-items: center; margin-bottom: 6px; }}
    .code {{ font-weight: 700; color: #40a9ff; font-size: 16px; }}
    .name {{ font-weight: 600; font-size: 16px; }}
    .price {{ font-weight: 700; font-size: 15px; }}
    .row-bot {{ display: flex; justify-content: space-between; font-size: 13px; color: #bfbfbf; }}
    .row-bot b {{ color: #ffffff; }}
  </style>
</head>
<body>
  <header>
    <h1>台股盤前當沖觀察清單</h1>
    <div class="sub">更新時間：{tw_now} ｜ 條件：成交值≥5億、振幅≥2.5%</div>
  </header>
  {cards_html if cards_html else '<p>目前無符合條件標的或資料更新中。</p>'}
</body>
</html>
"""

with open("index.html", "w", encoding="utf-8") as f:
    f.write(html)
