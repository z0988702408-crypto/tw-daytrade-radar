import json
import os
import time
from datetime import datetime, timedelta, timezone
import requests

TZ_TW = timezone(timedelta(hours=8))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15"
}

COST_THRESHOLD_PCT = 0.435
MIN_TRADE_VALUE_E = 5.0   # 億元
MIN_AMPLITUDE_PCT = 2.0   # %
MAX_STOCK_PRICE = 1000.0  # 排除 >= 1000 元高價股
MAX_CANDIDATES = 80       # 擴大盤前候選池，讓機器人有更多當沖標的可挑
OUT_PATH = os.path.join("docs", "data", "data.json")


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
    """取得上市當沖成交量"""
    url = f"https://www.twse.com.tw/rwd/zh/dayTrading/TWTB4U?date={date_str}&response=json"
    ratios = {}
    try:
        r = requests.get(url, headers=HEADERS, timeout=15)
        data = r.json()
        if data.get("stat") == "OK":
            for row in data.get("data", []):
                code = row[0].strip()
                dt_vol = to_float(row[3]) if len(row) > 3 else 0
                ratios[code] = dt_vol
    except Exception as e:
        print("取得當沖量失敗:", e)
    return ratios


def calc_fibonacci_levels(highs, lows, closes, ma20):
    """以近 20 日波段高低點計算斐波那契回檔、黃金區間與延伸停利目標"""
    win_h = highs[-20:]
    win_l = lows[-20:]
    swing_high = max(win_h)
    swing_low = min(win_l)
    diff = swing_high - swing_low
    last_c = closes[-1]

    if diff <= 0:
        return {
            "fib_bias": "neutral",
            "fib_swing_high": None, "fib_swing_low": None,
            "fib_382": None, "fib_500": None, "fib_618": None, "fib_786": None,
            "ext_1272": None, "ext_1618": None,
            "in_golden_zone": False, "fib_invalidated": False
        }

    is_bull = last_c >= ma20

    if is_bull:
        fib_382 = swing_high - diff * 0.382
        fib_500 = swing_high - diff * 0.5
        fib_618 = swing_high - diff * 0.618
        fib_786 = swing_high - diff * 0.786
        in_golden_zone = fib_618 <= last_c <= fib_500
        fib_invalidated = last_c < fib_786
        ext_1272 = swing_low + diff * 1.272
        ext_1618 = swing_low + diff * 1.618
        bias = "bull"
    else:
        fib_382 = swing_low + diff * 0.382
        fib_500 = swing_low + diff * 0.5
        fib_618 = swing_low + diff * 0.618
        fib_786 = swing_low + diff * 0.786
        in_golden_zone = fib_500 <= last_c <= fib_618
        fib_invalidated = last_c > fib_786
        ext_1272 = swing_high - diff * 1.272
        ext_1618 = swing_high - diff * 1.618
        bias = "bear"

    return {
        "fib_bias": bias,
        "fib_swing_high": round(swing_high, 2),
        "fib_swing_low": round(swing_low, 2),
        "fib_382": round(fib_382, 2),
        "fib_500": round(fib_500, 2),
        "fib_618": round(fib_618, 2),
        "fib_786": round(fib_786, 2),
        "ext_1272": round(ext_1272, 2),
        "ext_1618": round(ext_1618, 2),
        "in_golden_zone": in_golden_zone,
        "fib_invalidated": fib_invalidated
    }


def get_stock_history_yahoo(code):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.TW?range=2mo&interval=1d"
    try:
        r = requests.get(url, headers=HEADERS, timeout=10)
        res = r.json()["chart"]["result"][0]
        quotes = res["indicators"]["quote"][0]

        rows = [
            (o, h, l, c, v)
            for o, h, l, c, v in zip(
                quotes["open"], quotes["high"], quotes["low"], quotes["close"], quotes["volume"]
            )
            if None not in (o, h, l, c, v)
        ]
        if len(rows) < 20:
            return None

        highs = [x[1] for x in rows]
        lows = [x[2] for x in rows]
        closes = [x[3] for x in rows]
        volumes = [x[4] for x in rows]

        last_o, last_h, last_l, last_c, last_v = rows[-1]
        prev_c = closes[-2]
        avg_v5 = sum(volumes[-6:-1]) / 5 if len(volumes) >= 6 else last_v

        ma5 = sum(closes[-5:]) / 5
        ma20 = sum(closes[-20:]) / 20

        is_above_ma5 = last_c >= ma5
        is_above_ma20 = last_c >= ma20
        is_volume_breakout = (
            (last_v > avg_v5 * 1.5)
            and (last_c > last_o)
            and ((last_c - prev_c) / prev_c >= 0.03)
        )

        fib = calc_fibonacci_levels(highs, lows, closes, ma20)

        return {
            "ma5": round(ma5, 2),
            "ma20": round(ma20, 2),
            "above_ma5": is_above_ma5,
            "above_ma20": is_above_ma20,
            "volume_breakout": is_volume_breakout,
            "vol_ratio_5d": round(last_v / avg_v5, 2) if avg_v5 > 0 else 0,
            **fib
        }
    except Exception:
        return None


def calc_daytrade_score(stock):
    """綜合流動性、日內振幅、當沖比重與量能評估當沖適配度"""
    val_score = min(stock.get("trade_val", 0.0) / 20.0, 2.5) * 20
    amp = stock.get("amplitude", 0.0)
    amp_score = 35.0 if 3.0 <= amp <= 9.5 else (20.0 if amp >= 2.0 else 0.0)
    dt_ratio = stock.get("dt_ratio") or 0.0
    dt_score = min(dt_ratio / 60.0, 1.0) * 20
    vol_ratio = stock.get("vol_ratio_5d") or 0.0
    vol_score = min(vol_ratio / 2.0, 1.25) * 15
    fib_bonus = 10.0 if stock.get("in_golden_zone") else (5.0 if not stock.get("fib_invalidated") else 0.0)
    return round(val_score + amp_score + dt_score + vol_score + fib_bonus, 2)


def main():
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    now_tw = datetime.now(TZ_TW)
    whitelist = get_twse_daytrade_whitelist()
    quotes = get_twse_daily_quotes()

    today_str = now_tw.strftime("%Y%m%d")
    dt_vol_map = get_twse_daytrade_ratio(today_str)

    candidates = []
    skipped_high_price = 0
    for item in quotes:
        code = item.get("Code", "").strip()
        name = item.get("Name", "").strip()
        if not (code.isdigit() and len(code) == 4):
            continue
        if whitelist and code not in whitelist:
            continue

        close_p = to_float(item.get("ClosingPrice"))
        high_p = to_float(item.get("HighestPrice"))
        low_p = to_float(item.get("LowestPrice"))
        change = to_float(item.get("Change"))
        trade_val = to_float(item.get("TradeValue")) / 100_000_000
        trade_vol = to_float(item.get("TradeVolume"))

        if close_p <= 0 or trade_val < MIN_TRADE_VALUE_E:
            continue
        if close_p >= MAX_STOCK_PRICE:
            skipped_high_price += 1
            continue

        prev_close = close_p - change
        amplitude = ((high_p - low_p) / prev_close * 100) if prev_close > 0 else 0
        pct_change = (change / prev_close * 100) if prev_close > 0 else 0

        if amplitude < MIN_AMPLITUDE_PCT:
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

    candidates.sort(
        key=lambda x: (x["trade_val"] * 0.6 + x["amplitude"] * 12.0),
        reverse=True
    )
    top_candidates = candidates[:MAX_CANDIDATES]

    for stock in top_candidates:
        tech = get_stock_history_yahoo(stock["code"])
        if tech:
            stock.update(tech)
        else:
            stock.update({
                "ma5": None, "ma20": None,
                "above_ma5": False, "above_ma20": False,
                "volume_breakout": False, "vol_ratio_5d": 0,
                "fib_bias": "neutral", "in_golden_zone": False, "fib_invalidated": False
            })
        stock["daytrade_score"] = calc_daytrade_score(stock)
        time.sleep(0.12)

    top_candidates.sort(key=lambda x: x["daytrade_score"], reverse=True)

    output = {
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M"),
        "cost_threshold": COST_THRESHOLD_PCT,
        "min_trade_val": MIN_TRADE_VALUE_E,
        "max_stock_price": MAX_STOCK_PRICE,
        "skipped_high_price": skipped_high_price,
        "max_candidates": MAX_CANDIDATES,
        "stocks": top_candidates
    }

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"完成！共產出 {len(top_candidates)} 檔當沖候選股（排除 >= {MAX_STOCK_PRICE} 元 {skipped_high_price} 檔）-> {OUT_PATH}")


if __name__ == "__main__":
    main()
