import json
import os
import time
from datetime import datetime, timezone, timedelta
import requests

TZ_TW = timezone(timedelta(hours=8))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
    "Referer": "https://mis.twse.com.tw/stock/fib.jsp",
}


def to_float(val):
    if val is None or val in ("", "-", "--"):
        return None
    try:
        return float(str(val).replace(",", "").strip())
    except Exception:
        return None


def is_tw_market_hours(now_tw: datetime) -> bool:
    if now_tw.weekday() >= 5:
        return False
    hm = now_tw.hour * 100 + now_tw.minute
    return 855 <= hm <= 1335


def load_base_stocks() -> list:
    path = "docs/data.json"
    if not os.path.exists(path):
        return []
    with open(path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return data.get("stocks", [])


def fetch_mis_quotes(codes: list) -> dict:
    """分批抓取 TWSE MIS 即時報價"""
    quotes = {}
    batch_size = 20
    session = requests.Session()
    session.headers.update(HEADERS)

    # 先打一次首頁取得 cookie
    try:
        session.get("https://mis.twse.com.tw/stock/index.jsp", timeout=10)
    except Exception:
        pass

    for i in range(0, len(codes), batch_size):
        chunk = codes[i : i + batch_size]
        ex_ch = "|".join(f"tse_{c}.tw" for c in chunk)
        url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={ex_ch}&json=1&delay=0"
        try:
            r = session.get(url, timeout=12)
            payload = r.json()
            for item in payload.get("msgArray", []):
                code = (item.get("c") or "").strip()
                if not code:
                    continue
                z = to_float(item.get("z"))  # 最新成交價
                y = to_float(item.get("y"))  # 昨收
                h = to_float(item.get("h"))  # 今日最高
                l = to_float(item.get("l"))  # 今日最低
                v = to_float(item.get("v"))  # 累計成交張數
                # 盤中試撮或未成交時 z 可能是 '-'，改用最佳買賣中價或昨收備援
                best_bid = to_float((item.get("b") or "").split("_")[0])
                best_ask = to_float((item.get("a") or "").split("_")[0])
                price = z
                if price is None and best_bid and best_ask:
                    price = (best_bid + best_ask) / 2
                if price is None:
                    price = y

                quotes[code] = {
                    "price": price,
                    "prev_close": y,
                    "high": h,
                    "low": l,
                    "volume_lots": v,
                }
        except Exception as e:
            print(f"MIS 批次 {i} 抓取失敗:", e)
        time.sleep(0.35)

    return quotes


def evaluate_entry_plan(stock: dict, live: dict | None):
    bias = stock.get("fib_bias", "neutral")
    fib_618 = to_float(stock.get("fib_618"))
    fib_500 = to_float(stock.get("fib_500"))
    fib_786 = to_float(stock.get("fib_786"))
    ext_1272 = to_float(stock.get("ext_1272"))
    ext_1618 = to_float(stock.get("ext_1618"))
    swing_high = to_float(stock.get("fib_swing_high"))
    swing_low = to_float(stock.get("fib_swing_low"))
    ma5 = to_float(stock.get("ma5"))
    ma20 = to_float(stock.get("ma20"))

    base_close = to_float(stock.get("close")) or 0.0
    prev_close = (live or {}).get("prev_close") or base_close
    price = (live or {}).get("price") or base_close
    high = (live or {}).get("high") or price
    low = (live or {}).get("low") or price

    pct_change = round(((price - prev_close) / prev_close) * 100, 2) if prev_close else 0.0
    amplitude = round(((high - low) / prev_close) * 100, 2) if prev_close else to_float(stock.get("amplitude")) or 0.0

    dist_618_pct = None
    if fib_618 and fib_618 > 0:
        dist_618_pct = round(((price - fib_618) / fib_618) * 100, 2)

    signal = "WATCH"
    signal_label = "觀察中"
    entry_price = fib_618
    stop_loss = fib_786
    target_1 = ext_1272
    target_2 = ext_1618
    reason = "等待靠近 0.618 黃金區間與 K 棒確認"

    if fib_618 and fib_786:
        if bias == "bull":
            stop_loss = fib_786 if not swing_low else min(fib_786, swing_low)
            if price < fib_786:
                signal = "INVALIDATED"
                signal_label = "⚠️ 破 0.786 失效"
                reason = "跌破 0.786 防線，多頭結構轉弱，不接刀"
            else:
                near_zone = (fib_618 * 0.97) <= price <= (fib_500 or fib_618 * 1.03) * 1.02
                above_ma = (ma5 is None or price >= ma5 * 0.995)
                if near_zone and above_ma:
                    signal = "LONG_READY"
                    signal_label = "📈 符合回檔多"
                    entry_price = round(price, 2)
                    reason = "落在 0.618 觀察帶且未破防線，可等分時止跌試單"
                else:
                    entry_price = round(fib_618, 2)
                    reason = f"等回檔靠近 0.618 ({fib_618}) 再確認止跌"
        elif bias == "bear":
            stop_loss = fib_786 if not swing_high else max(fib_786, swing_high)
            if price > fib_786:
                signal = "INVALIDATED"
                signal_label = "⚠️ 穿 0.786 失效"
                reason = "反彈站上 0.786，空頭結構失效，避免逆勢空"
            else:
                low_bound = (fib_500 or fib_618 * 0.97) * 0.98
                near_zone = low_bound <= price <= (fib_618 * 1.03)
                below_ma = (ma5 is None or price <= ma5 * 1.005)
                if near_zone and below_ma:
                    signal = "SHORT_READY"
                    signal_label = "📉 符合反彈空"
                    entry_price = round(price, 2)
                    reason = "反彈進入 0.5–0.618 黃金區間且受壓，可等轉弱 K 棒試空"
                else:
                    entry_price = round(fib_618, 2)
                    reason = f"等反彈靠近 0.618 ({fib_618}) 再確認轉弱"

    return {
        "code": stock["code"],
        "name": stock["name"],
        "fib_bias": bias,
        "price": round(price, 2),
        "pct_change": pct_change,
        "amplitude": amplitude,
        "trade_val": stock.get("trade_val"),
        "dist_618_pct": dist_618_pct,
        "fib_618": fib_618,
        "fib_786": fib_786,
        "signal": signal,
        "signal_label": signal_label,
        "entry_price": round(entry_price, 2) if entry_price is not None else None,
        "stop_loss": round(stop_loss, 2) if stop_loss is not None else None,
        "target_1": round(target_1, 2) if target_1 is not None else None,
        "target_2": round(target_2, 2) if target_2 is not None else None,
        "reason": reason,
    }


def main():
    os.makedirs("docs", exist_ok=True)
    now_tw = datetime.now(TZ_TW)
    market_open = is_tw_market_hours(now_tw)

    base_stocks = load_base_stocks()
    codes = [s["code"] for s in base_stocks if s.get("code")]

    live_quotes = fetch_mis_quotes(codes) if (codes and market_open) else {}

    plans = []
    for s in base_stocks:
        plan = evaluate_entry_plan(s, live_quotes.get(s["code"]))
        plans.append(plan)

    priority = {"LONG_READY": 0, "SHORT_READY": 1, "WATCH": 2, "INVALIDATED": 3}
    plans.sort(
        key=lambda x: (
            priority.get(x["signal"], 9),
            abs(x["dist_618_pct"]) if x["dist_618_pct"] is not None else 9999,
        )
    )

    output = {
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "interval_minutes": 15,
        "market_open": market_open,
        "ready_count": sum(1 for p in plans if p["signal"] in ("LONG_READY", "SHORT_READY")),
        "plans": plans,
    }

    with open("docs/intraday.json", "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(f"完成 15m 掃描：{len(plans)} 檔，符合進場 {output['ready_count']} 檔。")


if __name__ == "__main__":
    main()
