import argparse
import json
import os
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta
import requests

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

from multi_paper_bots import (
    BOT_CONFIGS,
    COST_ROUND_TRIP_PCT,
    INITIAL_CAPITAL,
    calc_pnl,
)

TZ_TW = timezone(timedelta(hours=8))
HEADERS = {"User-Agent": "Mozilla/5.0"}
DATA_PATH = "docs/data/data.json"
OUT_PATH = "docs/data/backtest_report.json"


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def fetch_intraday_5m(code: str):
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{code}.TW?range=1mo&interval=5m"
    try:
        r = requests.get(url, headers=HEADERS, timeout=12)
        res = r.json()["chart"]["result"][0]
        ts = res.get("timestamp", [])
        q = res["indicators"]["quote"][0]
        by_day = defaultdict(list)
        for t, o, h, l, c in zip(ts, q["open"], q["high"], q["low"], q["close"]):
            if None in (t, o, h, l, c):
                continue
            dt = datetime.fromtimestamp(t, TZ_TW)
            hhmm = dt.hour * 100 + dt.minute
            if 900 <= hhmm <= 1330:
                by_day[dt.strftime("%Y-%m-%d")].append((hhmm, float(o), float(h), float(l), float(c)))
        return dict(by_day)
    except Exception:
        return {}


def match_signal_direction(signals, pct_from_open, counter_pct, c, or_high, or_low):
    allow_long = any(s in signals for s in ("BOS_LONG_READY", "LONG_READY"))
    allow_short = any(s in signals for s in ("BOS_SHORT_READY", "SHORT_READY"))
    bos_only = bool(signals) and all(s.startswith("BOS_") for s in signals)
    threshold = 0.9 if bos_only else 0.7

    if allow_long and c > or_high and threshold <= pct_from_open < counter_pct:
        return "long", "matched_long"
    if allow_short and c < or_low and -counter_pct < pct_from_open <= -threshold:
        return "short", "matched_short"

    if pct_from_open >= counter_pct or pct_from_open <= -counter_pct:
        return None, "counter_trend_blocked"
    return None, "below_threshold"


def simulate_bot_on_bars(cfg, stock_bars_by_day):
    cash = INITIAL_CAPITAL
    peak = INITIAL_CAPITAL
    max_dd_pct = 0.0
    trades = []
    skip_reasons = Counter()

    all_days = sorted({d for _, _, day_map in stock_bars_by_day.values() for d in day_map.keys()})
    for day in all_days:
        day_trades = 0
        traded_codes = set()

        for code, name, day_map in stock_bars_by_day.values():
            if day_trades >= cfg["max_trades_day"]:
                skip_reasons["daily_trade_cap"] += 1
                break
            if code in traded_codes:
                continue
            bars = day_map.get(day, [])
            if len(bars) < 12:
                continue

            open_price = bars[0][1]
            opening_bars = [b for b in bars if b[0] <= 930]
            if not opening_bars:
                continue
            or_high = max(b[2] for b in opening_bars)
            or_low = min(b[3] for b in opening_bars)

            entry = None
            direction = None
            shares = 0
            stop_loss = 0.0
            target_1 = 0.0
            target_2 = 0.0
            half_closed = False

            for hhmm, o, h, l, c in bars:
                if hhmm < cfg["start_hhmm"]:
                    continue

                pct_from_open = ((c - open_price) / open_price * 100) if open_price > 0 else 0.0

                if entry is None and hhmm < 1300:
                    if o > cfg["max_price"]:
                        skip_reasons["price_cap"] += 1
                        break

                    direction, reason = match_signal_direction(
                        cfg["signals"], pct_from_open, cfg["counter_pct"], c, or_high, or_low
                    )
                    if direction is None:
                        skip_reasons[reason] += 1
                        continue

                    entry = c
                    stop_loss = entry * (1 - cfg["hard_stop"]) if direction == "long" else entry * (1 + cfg["hard_stop"])
                    risk_per_share = abs(entry - stop_loss)
                    if risk_per_share <= 0:
                        direction = None
                        continue
                    shares = int((cash * cfg["risk_pct"]) // risk_per_share)
                    shares = min(shares, int((cash * 0.30) // entry))
                    if shares <= 0:
                        direction = None
                        continue
                    target_1 = entry * (1 + cfg["t1"]) if direction == "long" else entry * (1 - cfg["t1"])
                    target_2 = entry * (1 + cfg["t2"]) if direction == "long" else entry * (1 - cfg["t2"])
                    traded_codes.add(code)

                elif entry is not None:
                    exit_price = None
                    if hhmm >= 1315:
                        exit_price = c
                    elif direction == "long" and l <= stop_loss:
                        exit_price = stop_loss
                    elif direction == "short" and h >= stop_loss:
                        exit_price = stop_loss
                    elif direction == "long" and h >= target_2:
                        exit_price = target_2
                    elif direction == "short" and l <= target_2:
                        exit_price = target_2
                    elif cfg["partial_exit"] and (not half_closed) and (
                        (direction == "long" and h >= target_1) or (direction == "short" and l <= target_1)
                    ):
                        half = shares // 2
                        if half > 0:
                            pnl_half = calc_pnl(direction, entry, target_1, half)
                            cash += pnl_half
                            trades.append(pnl_half)
                            shares -= half
                            half_closed = True
                            buf = cfg["breakeven_buf"]
                            stop_loss = entry * (1 + buf) if direction == "long" else entry * (1 - buf)
                        continue
                    elif (not cfg["partial_exit"]) and (
                        (direction == "long" and h >= target_1) or (direction == "short" and l <= target_1)
                    ):
                        exit_price = target_1

                    if exit_price is not None:
                        pnl = calc_pnl(direction, entry, exit_price, shares)
                        cash += pnl
                        trades.append(pnl)
                        day_trades += 1
                        entry = None
                        direction = None

                if cash > peak:
                    peak = cash
                dd = (peak - cash) / peak * 100 if peak > 0 else 0.0
                if dd > max_dd_pct:
                    max_dd_pct = dd

    wins = [x for x in trades if x > 0]
    losses = [x for x in trades if x < 0]
    total_pnl = round(cash - INITIAL_CAPITAL, 2)
    pf = round(sum(wins) / abs(sum(losses)), 2) if losses else None

    return {
        "label": cfg["label"],
        "days_tested": len(all_days),
        "total_trades": len(trades),
        "win_rate": round(len(wins) / len(trades) * 100, 1) if trades else 0.0,
        "total_pnl": total_pnl,
        "return_pct": round(total_pnl / INITIAL_CAPITAL * 100, 2),
        "profit_factor": pf,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "skip_reasons": dict(skip_reasons),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--symbols-limit", type=int, default=40, help="回測候選股上限（<= 500 元）")
    parser.add_argument("--offset", type=int, default=0, help="跳過前 N 檔做樣本外測試")
    args = parser.parse_args()

    os.makedirs("docs", exist_ok=True)
    data = load_json(DATA_PATH, {"stocks": []})
    pool = [s for s in data.get("stocks", []) if s.get("close", 9999) <= 500]
    stocks = pool[args.offset : args.offset + args.symbols_limit]

    stock_bars_by_day = {}
    for s in stocks:
        code = s["code"]
        day_map = fetch_intraday_5m(code)
        if day_map:
            stock_bars_by_day[code] = (code, s.get("name", code), day_map)
        time.sleep(0.15)

    results = {}
    for bot_id, cfg in BOT_CONFIGS.items():
        results[bot_id] = simulate_bot_on_bars(cfg, stock_bars_by_day)

    ranked = sorted(
        [{"bot_id": k, **v} for k, v in results.items()],
        key=lambda x: (x["total_pnl"], x["profit_factor"] or 0),
        reverse=True,
    )

    report = {
        "generated_at": datetime.now(TZ_TW).strftime("%Y-%m-%d %H:%M:%S"),
        "cost_round_trip_pct": COST_ROUND_TRIP_PCT * 100,
        "symbols_count": len(stock_bars_by_day),
        "offset": args.offset,
        "leaderboard": ranked,
    }
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(report, f, ensure_ascii=False, indent=2)

    print(f"回測完成（{len(stock_bars_by_day)} 檔，offset={args.offset}）：", [(r["bot_id"], r["total_pnl"], r["win_rate"], r["total_trades"]) for r in ranked])


if __name__ == "__main__":
    main()
