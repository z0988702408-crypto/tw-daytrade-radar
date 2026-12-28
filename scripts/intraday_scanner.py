import json
import os
import time
from datetime import datetime, timedelta, timezone
import requests

TZ_TW = timezone(timedelta(hours=8))
HEADERS = {
    "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15",
    "Referer": "https://mis.twse.com.tw/stock/fib.jsp",
}

COST_THRESHOLD_PCT = 0.435
MIN_TRADE_VALUE_E = 5.0  # 億元
MIN_NET_REWARD_MULTIPLIER = 1.2  # 預期報酬至少要大於成本 1.2 倍 (約 0.522%)
MAX_STOCK_PRICE = 1000.0  # 過濾股價 >= 1000 元標的

DATA_CANDIDATES = (
    "docs/data/data.json",
    "docs/data.json",
)
OUT_PATH = os.path.join("docs", "data", "intraday.json")


def to_float(val):
    if val is None or val in ("", "-", "--"):
        return None
    try:
        f = float(str(val).replace(",", "").strip())
        return f if f == f else None
    except Exception:
        return None


def is_tw_signal_window(now_tw: datetime) -> bool:
    """只看 09:15 - 13:30 的有效訊號視窗（避開 09:00-09:15 假突破雜訊）"""
    if now_tw.weekday() >= 5:
        return False
    hm = now_tw.hour * 100 + now_tw.minute
    return 915 <= hm <= 1330


def load_base_stocks() -> tuple[list, str | None, dict]:
    """讀取主資料檔並過濾高價股（>= 1000 元）"""
    stats = {
        "raw_count": 0,
        "skipped_no_code": 0,
        "skipped_high_price": 0,
        "kept_count": 0,
    }
    for path in DATA_CANDIDATES:
        if not os.path.exists(path):
            continue
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            raw_stocks = data.get("stocks") if isinstance(data, dict) else []
            if not isinstance(raw_stocks, list):
                continue

            stats["raw_count"] = len(raw_stocks)
            filtered = []
            for s in raw_stocks:
                if not isinstance(s, dict):
                    continue
                code = str(s.get("code") or s.get("symbol") or "").strip()
                if not code:
                    stats["skipped_no_code"] += 1
                    continue
                px = (
                    to_float(s.get("close"))
                    or to_float(s.get("price"))
                    or to_float(s.get("last_price"))
                    or to_float(s.get("prev_close"))
                    or 0.0
                )
                if px >= MAX_STOCK_PRICE:
                    stats["skipped_high_price"] += 1
                    continue
                item = dict(s)
                item["code"] = code
                item["name"] = str(s.get("name") or code)
                filtered.append(item)

            stats["kept_count"] = len(filtered)
            return filtered, path, stats
        except Exception as e:
            print(f"讀取 {path} 失敗:", e)

    return [], None, stats


def fetch_mis_quotes(codes: list) -> dict:
    """分批抓取 TWSE/TPEx MIS 即時報價"""
    quotes = {}
    batch_size = 20
    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        session.get("https://mis.twse.com.tw/stock/index.jsp", timeout=10)
    except Exception:
        pass

    for i in range(0, len(codes), batch_size):
        chunk = codes[i : i + batch_size]
        ex_ch = "|".join(
            f"{'otc' if str(c).startswith(('6', '8')) and len(str(c)) == 4 else 'tse'}_{c}.tw"
            for c in chunk
        )
        url = f"https://mis.twse.com.tw/stock/api/getStockInfo.jsp?ex_ch={ex_ch}&json=1&delay=0"
        try:
            r = session.get(url, timeout=12)
            payload = r.json()
            for item in payload.get("msgArray", []):
                code = (item.get("c") or "").strip()
                if not code:
                    continue
                z = to_float(item.get("z"))
                y = to_float(item.get("y"))
                h = to_float(item.get("h"))
                l = to_float(item.get("l"))
                v = to_float(item.get("v"))
                best_bid = to_float((item.get("b") or "").split("_")[0])
                best_ask = to_float((item.get("a") or "").split("_")[0])
                price = z if (z is not None and z > 0) else None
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


def fetch_5m_bos_fib(code: str) -> dict | None:
    """用近 5 日 5 分鐘 K 線計算雙向 BOS（多/空）與 Fib 0.70-0.79 交易區"""
    for suffix in (".TW", ".TWO"):
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}{suffix}?range=5d&interval=5m"
        try:
            r = requests.get(url, headers=HEADERS, timeout=10)
            result = (r.json().get("chart") or {}).get("result") or []
            if not result:
                continue
            res = result[0]
            q = res["indicators"]["quote"][0]
            bars = [
                (h, l, c)
                for h, l, c in zip(q["high"], q["low"], q["close"])
                if None not in (h, l, c)
            ]
            if len(bars) < 30:
                continue

            highs = [b[0] for b in bars]
            lows = [b[1] for b in bars]
            closes = [b[2] for b in bars]
            last_close = closes[-1]

            prev_swing_high = max(highs[:-12])
            prev_swing_low = min(lows[:-12])
            recent_high = max(highs[-12:])
            recent_low = min(lows[-12:])

            bull_bos = recent_high > prev_swing_high and any(c > prev_swing_high for c in closes[-12:])
            bear_bos = recent_low < prev_swing_low and any(c < prev_swing_low for c in closes[-12:])

            swing_high = max(highs[-24:])
            swing_low = min(lows[-24:])
            diff = swing_high - swing_low
            if diff <= 0:
                continue

            bull_070 = swing_high - diff * 0.70
            bull_079 = swing_high - diff * 0.79
            in_bull_bos_zone = bull_bos and (bull_079 <= last_close <= bull_070)
            bull_bos_invalidated = bull_bos and (last_close < swing_low)

            bear_070 = swing_low + diff * 0.70
            bear_079 = swing_low + diff * 0.79
            in_bear_bos_zone = bear_bos and (bear_070 <= last_close <= bear_079)
            bear_bos_invalidated = bear_bos and (last_close > swing_high)

            return {
                "bull_bos": bull_bos,
                "bear_bos": bear_bos,
                "bos_prev_high": round(prev_swing_high, 2),
                "bos_prev_low": round(prev_swing_low, 2),
                "bos_swing_high": round(swing_high, 2),
                "bos_swing_low": round(swing_low, 2),
                "bull_070": round(bull_070, 2),
                "bull_079": round(bull_079, 2),
                "bear_070": round(bear_070, 2),
                "bear_079": round(bear_079, 2),
                "in_bull_bos_zone": in_bull_bos_zone,
                "in_bear_bos_zone": in_bear_bos_zone,
                "bull_bos_invalidated": bull_bos_invalidated,
                "bear_bos_invalidated": bear_bos_invalidated,
            }
        except Exception:
            continue
    return None


def calc_reward_pct(entry: float | None, target: float | None, direction: str) -> float | None:
    if not entry or not target or entry <= 0:
        return None
    if direction == "long":
        return round(((target - entry) / entry) * 100, 2)
    return round(((entry - target) / entry) * 100, 2)


def evaluate_entry_plan(stock: dict, live: dict | None, bos_fib: dict | None, signal_window_open: bool):
    bias = stock.get("fib_bias", "neutral")
    fib_618 = to_float(stock.get("fib_618"))
    fib_500 = to_float(stock.get("fib_500"))
    fib_786 = to_float(stock.get("fib_786"))
    ext_1272 = to_float(stock.get("ext_1272"))
    ext_1618 = to_float(stock.get("ext_1618"))
    swing_high = to_float(stock.get("fib_swing_high"))
    swing_low = to_float(stock.get("fib_swing_low"))
    ma5 = to_float(stock.get("ma5"))
    trade_val = to_float(stock.get("trade_val")) or 0.0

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
    expected_reward_pct = None
    meets_cost_gate = False
    reason = "等待 09:15 後結構突破與 0.70–0.79 回測確認"

    if price >= MAX_STOCK_PRICE:
        return {
            "code": stock["code"], "name": stock["name"], "fib_bias": bias,
            "price": round(price, 2), "pct_change": pct_change, "amplitude": amplitude,
            "trade_val": trade_val, "dist_618_pct": dist_618_pct,
            "signal": "WATCH", "signal_label": "高價股排除",
            "entry_price": round(entry_price, 2) if entry_price else None,
            "stop_loss": round(stop_loss, 2) if stop_loss else None,
            "target_1": round(target_1, 2) if target_1 else None,
            "target_2": round(target_2, 2) if target_2 else None,
            "expected_reward_pct": None, "meets_cost_gate": False,
            "bos_fib": bos_fib,
            "reason": f"股價 {price} >= {MAX_STOCK_PRICE} 元，排除整張資金門檻過高標的",
        }

    if trade_val < MIN_TRADE_VALUE_E:
        return {
            "code": stock["code"], "name": stock["name"], "fib_bias": bias,
            "price": round(price, 2), "pct_change": pct_change, "amplitude": amplitude,
            "trade_val": trade_val, "dist_618_pct": dist_618_pct,
            "signal": "WATCH", "signal_label": "成交值不足 5 億",
            "entry_price": round(entry_price, 2) if entry_price else None,
            "stop_loss": round(stop_loss, 2) if stop_loss else None,
            "target_1": round(target_1, 2) if target_1 else None,
            "target_2": round(target_2, 2) if target_2 else None,
            "expected_reward_pct": None, "meets_cost_gate": False,
            "bos_fib": bos_fib,
            "reason": f"成交值 {trade_val} 億低於門檻 {MIN_TRADE_VALUE_E} 億，跳過避免滑價",
        }

    if signal_window_open and bos_fib:
        if bos_fib.get("bull_bos_invalidated") and not bos_fib.get("in_bear_bos_zone"):
            signal = "INVALIDATED"
            signal_label = "⚠️ 破多頭 BOS 低點"
            entry_price = round(price, 2)
            stop_loss = bos_fib["bos_swing_low"]
            target_1 = bos_fib["bos_swing_high"]
            reason = "5m 收盤跌破多頭波段低點，BOS 做多結構作廢"
        elif bos_fib.get("bear_bos_invalidated") and not bos_fib.get("in_bull_bos_zone"):
            signal = "INVALIDATED"
            signal_label = "⚠️ 破空頭 BOS 高點"
            entry_price = round(price, 2)
            stop_loss = bos_fib["bos_swing_high"]
            target_1 = bos_fib["bos_swing_low"]
            reason = "5m 收盤站上空頭波段高點，BOS 做空結構作廢"
        elif bos_fib.get("in_bull_bos_zone"):
            entry_price = round(price, 2)
            stop_loss = bos_fib["bos_swing_low"]
            target_1 = bos_fib["bos_swing_high"]
            target_2 = ext_1272 or bos_fib["bos_swing_high"]
            expected_reward_pct = calc_reward_pct(entry_price, target_1, "long")
            meets_cost_gate = (expected_reward_pct is not None) and (expected_reward_pct >= COST_THRESHOLD_PCT * MIN_NET_REWARD_MULTIPLIER)
            if meets_cost_gate:
                signal = "BOS_LONG_READY"
                signal_label = "⚡ BOS 多 0.70-0.79"
                reason = f"09:15 後突破前高 {bos_fib['bos_prev_high']} 並回測 {bos_fib['bull_079']}–{bos_fib['bull_070']}，空間 {expected_reward_pct}% 夠覆蓋 0.435% 成本"
            else:
                signal = "WATCH"
                signal_label = "空間不足成本"
                reason = f"進入多頭 BOS 區但目標空間僅 {expected_reward_pct}%，不足以安全覆蓋 0.435% 成本"
        elif bos_fib.get("in_bear_bos_zone"):
            entry_price = round(price, 2)
            stop_loss = bos_fib["bos_swing_high"]
            target_1 = bos_fib["bos_swing_low"]
            target_2 = ext_1272 or bos_fib["bos_swing_low"]
            expected_reward_pct = calc_reward_pct(entry_price, target_1, "short")
            meets_cost_gate = (expected_reward_pct is not None) and (expected_reward_pct >= COST_THRESHOLD_PCT * MIN_NET_REWARD_MULTIPLIER)
            if meets_cost_gate:
                signal = "BOS_SHORT_READY"
                signal_label = "⚡ BOS 空 0.70-0.79"
                reason = f"09:15 後跌破前低 {bos_fib['bos_prev_low']} 並反彈至 {bos_fib['bear_070']}–{bos_fib['bear_079']}，空間 {expected_reward_pct}% 夠覆蓋 0.435% 成本"
            else:
                signal = "WATCH"
                signal_label = "空間不足成本"
                reason = f"進入空頭 BOS 區但目標空間僅 {expected_reward_pct}%，不足以安全覆蓋 0.435% 成本"

    if signal == "WATCH" and fib_618 and fib_786 and signal_window_open:
        if bias == "bull":
            stop_loss = fib_786 if not swing_low else min(fib_786, swing_low)
            if price < fib_786:
                signal = "INVALIDATED"
                signal_label = "⚠️ 破 0.786 失效"
                reason = "跌破日線 0.786 防線，多頭結構轉弱"
            else:
                near_zone = (fib_618 * 0.97) <= price <= (fib_500 or fib_618 * 1.03) * 1.02
                above_ma = (ma5 is None or price >= ma5 * 0.995)
                if near_zone and above_ma:
                    entry_price = round(price, 2)
                    expected_reward_pct = calc_reward_pct(entry_price, target_1, "long")
                    meets_cost_gate = (expected_reward_pct is not None) and (expected_reward_pct >= COST_THRESHOLD_PCT * MIN_NET_REWARD_MULTIPLIER)
                    if meets_cost_gate:
                        signal = "LONG_READY"
                        signal_label = "📈 回檔多 0.618"
                        reason = f"靠近 0.618 且未破防線，目標空間 {expected_reward_pct}% 大於 0.435% 成本"
        elif bias == "bear":
            stop_loss = fib_786 if not swing_high else max(fib_786, swing_high)
            if price > fib_786:
                signal = "INVALIDATED"
                signal_label = "⚠️ 穿 0.786 失效"
                reason = "反彈站上日線 0.786，空頭結構失效"
            else:
                low_bound = (fib_500 or fib_618 * 0.97) * 0.98
                near_zone = low_bound <= price <= (fib_618 * 1.03)
                below_ma = (ma5 is None or price <= ma5 * 1.005)
                if near_zone and below_ma:
                    entry_price = round(price, 2)
                    expected_reward_pct = calc_reward_pct(entry_price, target_1, "short")
                    meets_cost_gate = (expected_reward_pct is not None) and (expected_reward_pct >= COST_THRESHOLD_PCT * MIN_NET_REWARD_MULTIPLIER)
                    if meets_cost_gate:
                        signal = "SHORT_READY"
                        signal_label = "📉 反彈空 0.618"
                        reason = f"反彈進入 0.5–0.618 受壓，目標空間 {expected_reward_pct}% 大於 0.435% 成本"

    if not signal_window_open:
        reason = "尚未進入 09:15–13:30 有效訊號視窗（濾掉開盤 15 分鐘雜訊）"

    return {
        "code": stock["code"],
        "name": stock["name"],
        "fib_bias": bias,
        "price": round(price, 2),
        "pct_change": pct_change,
        "amplitude": amplitude,
        "trade_val": trade_val,
        "dist_618_pct": dist_618_pct,
        "fib_618": fib_618,
        "fib_786": fib_786,
        "signal": signal,
        "signal_label": signal_label,
        "entry_price": round(entry_price, 2) if entry_price is not None else None,
        "stop_loss": round(stop_loss, 2) if stop_loss is not None else None,
        "target_1": round(target_1, 2) if target_1 is not None else None,
        "target_2": round(target_2, 2) if target_2 is not None else None,
        "expected_reward_pct": expected_reward_pct,
        "meets_cost_gate": meets_cost_gate,
        "bos_fib": bos_fib,
        "reason": reason,
    }


def main():
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    now_tw = datetime.now(TZ_TW)
    signal_window_open = is_tw_signal_window(now_tw)

    base_stocks, source_path, filter_stats = load_base_stocks()
    codes = [s["code"] for s in base_stocks if s.get("code")]

    live_quotes = fetch_mis_quotes(codes) if (codes and signal_window_open) else {}

    plans = []
    for s in base_stocks:
        bos_fib = fetch_5m_bos_fib(s["code"]) if signal_window_open else None
        plan = evaluate_entry_plan(s, live_quotes.get(s["code"]), bos_fib, signal_window_open)
        plans.append(plan)
        if signal_window_open:
            time.sleep(0.2)

    priority = {
        "BOS_LONG_READY": 0,
        "BOS_SHORT_READY": 1,
        "LONG_READY": 2,
        "SHORT_READY": 3,
        "WATCH": 4,
        "INVALIDATED": 5,
    }
    plans.sort(
        key=lambda x: (
            priority.get(x["signal"], 9),
            -(x["expected_reward_pct"] or -999),
            abs(x["dist_618_pct"]) if x["dist_618_pct"] is not None else 9999,
        )
    )

    ready_signals = ("BOS_LONG_READY", "BOS_SHORT_READY", "LONG_READY", "SHORT_READY")
    output = {
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "source_path": source_path,
        "max_stock_price": MAX_STOCK_PRICE,
        "filter_stats": filter_stats,
        "interval_minutes": 10,
        "signal_window_open": signal_window_open,
        "cost_threshold": COST_THRESHOLD_PCT,
        "min_trade_val": MIN_TRADE_VALUE_E,
        "ready_count": sum(1 for p in plans if p["signal"] in ready_signals),
        "plans": plans,
    }

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(output, f, ensure_ascii=False, indent=2)

    print(
        f"完成 15m 掃描：{len(plans)} 檔（濾除 >=1000 元 {filter_stats['skipped_high_price']} 檔），"
        f"符合進場 {output['ready_count']} 檔 · source={source_path} -> {OUT_PATH}"
    )


if __name__ == "__main__":
    main()
