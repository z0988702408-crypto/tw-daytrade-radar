import json
import os
import time
from datetime import datetime, timedelta
import requests

HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"
}

def to_float(val):
    try:
        return float(str(val).replace(",", "").replace("+", "").replace("--", "0").strip())
    except Exception:
        return 0.0

def get_twse_daytrade_whitelist():
    """取得證交所每日現股當沖交易標的（白名單，排除禁沖）"""
    whitelist = set()
    url = "https://www.twse.com.tw/rwd/zh/dayTrading/TWTB4U?response=json"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        data = r.json()
        if data.get("stat") == "OK":
            for row in data.get("data", []):
                code = row[0].strip()
                # 排除暫停現股當沖標記（例如 'Y' 為暫停賣出等，依欄位狀態保留正常標的）
                note = row[2].strip() if len(row) > 2 else ""
                if code.isdigit() and len(code) == 4 and "暫停" not in note:
                    whitelist.add(code)
    except Exception as e:
        print("取得當沖白名單失敗:", e)
    return whitelist

def get_twse_daily_quotes():
    """取得上市每日收盤行情"""
    url = "https://openapi.twse.com.tw/v1/exchangeReport/STOCK_DAY_ALL"
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        return r.json()
    except Exception as e:
        print("取得收盤行情失敗:", e)
        return []

def get_twse_daytrade_ratio(date_str):
    """取得上市當沖成交量與比例 (TWTB4U)"""
    url = f"https://www.twse.com.tw/rwd/zh/dayTrading/TWTB4U?date={date_str}&response=json"
    ratios = {}
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        data = r.json()
        if data.get("stat") == "OK":
            for row in data.get("data", []):
                code = row[0].strip()
                # row[3]: 當沖成交股數, row[4]: 當沖買進金額, row[5]: 當沖賣出金額
                dt_vol = to_float(row[3]) if len(row) > 3 else 0
                ratios[code] = dt_vol
    except Exception as e:
        print("取得當沖量失敗:", e)
    return ratios

def get_stock_history_yahoo(code):
    """用 Yahoo Finance API 快速補齊近 1 個月日 K，計算 MA5 / MA20 與爆量長紅（穩定且不被證交所鎖 IP）"""
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.TW?range=2mo&interval=1d"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        res = r.json()["chart"]["result"][0]
        quotes = res["indicators"]["quote"][0]
        closes = [c for c in quotes["close"] if c is not None]
        opens = [o for o in quotes["open"] if o is not None]
        volumes = [v for v in quotes["volume"] if v is not None]

        if len(closes) < 20:
            return None

        last_c = closes[-1]
        last_o = opens[-1] if len(opens) == len(closes) else last_c
        prev_c = closes[-2]
        last_v = volumes[-1]
        avg_v5 = sum(volumes[-6:-1]) / 5 if len(volumes) >= 6 else last_v

        ma5 = sum(closes[-5:]) / 5
        ma20 = sum(closes[-20:]) / 20

        is_above_ma5 = last_c >= ma5
        is_above_ma20 = last_c >= ma20
        # 爆量長紅：今日量 > 5日均量 1.5 倍 且 實體紅K漲幅 > 3%
        is_volume_breakout = (last_v > avg_v5 * 1.5) and (last_c > last_o) and ((last_c - prev_c) / prev_c >= 0.03)

        return {
            "ma5": round(ma5, 2),
            "ma20": round(ma20, 2),
            "above_ma5": is_above_ma5,
            "above_ma20": is_above_ma20,
            "volume_breakout": is_volume_breakout,
            "vol_ratio_5d": round(last_v / avg_v5, 2) if avg_v5 > 0 else 0
        }
    except Exception:
        return None

def main():
    os.makedirs("docs", exist_ok=True)
    whitelist = get_twse_daytrade_whitelist()
    quotes = get_twse_daily_quotes()

    today_str = datetime.now().strftime("%Y%m%d")
    dt_vol_map = get_twse_daytrade_ratio(today_str)

    candidates = []
    for item in quotes:
        code = item.get("Code", "").strip()
        name = item.get("Name", "").strip()
        if not (code.isdigit() and len(code) == 4):
            continue
        # 1. 白名單過濾（若白名單成功抓到，排除不在名單內的禁沖/處置股）
        if whitelist and code not in whitelist:
            continue

        close_p = to_float(item.get("ClosingPrice"))
        high_p = to_float(item.get("HighestPrice"))
        low_p = to_float(item.get("LowestPrice"))
        change = to_float(item.get("Change"))
        trade_val = to_float(item.get("TradeValue")) / 100_000_000  # 轉成「億元」
        trade_vol = to_float(item.get("TradeVolume"))  # 股數

        if close_p <= 0 or trade_val < 5:  # 基本門檻：成交值至少 5 億
            continue

        prev_close = close_p - change
        amplitude = ((high_p - low_p) / prev_close * 100) if prev_close > 0 else 0
        pct_change = (change / prev_close * 100) if prev_close > 0 else 0

        if amplitude < 2.0:  # 振幅至少 > 2%，才夠蓋過 0.435% 交易成本
            continue

        dt_vol = dt_vol_map.get(code, 0)
        dt_ratio = round((dt_vol / trade_vol * 100), 1) if (trade_vol > 0 and dt_vol > 0) else None

        candidates.append({
            "code": code,
            "name": name,
            "close": round(close_p, 2),
            "pct_change": round(pct_change, 2),
            "amplitude": round(amplitude, 2),
            "trade_val": round(trade_val, 2),
            "dt_ratio": dt_ratio,
        })

    # 依成交值排序，取前 40 檔補充均線與爆量技術指標
    candidates.sort(key=lambda x: x["trade_val"], reverse=True)
    top_candidates = candidates[:40]

    for stock in top_candidates:
        tech = get_stock_history_yahoo(stock["code"])
        if tech:
            stock.update(tech)
        else:
            stock.update({
                "ma5": None, "ma20": None,
                "above_ma5": False, "above_ma20": False,
                "volume_breakout": False, "vol_ratio_5d": 0
            })
        time.sleep(0.15)

    output = {
        "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "cost_threshold": 0.435,
        "stocks": top_candidates
    }

    with open("docs/data.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"完成！共產出 {len(top_candidates)} 檔候選股。")

if __name__ == "__main__":
    main()
