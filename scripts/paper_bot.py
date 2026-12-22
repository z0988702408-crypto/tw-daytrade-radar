import json
import os
from datetime import datetime, timezone, timedelta

TZ_TW = timezone(timedelta(hours=8))

INITIAL_CAPITAL = 1_000_000      # 模擬初始資金：100 萬
RISK_PER_TRADE_PCT = 0.01        # 單筆最大虧損：總資金 1% (1 萬元)
MAX_OPEN_POSITIONS = 3           # 同時最多持有 3 檔
MAX_DAILY_LOSS_PCT = 0.02        # 單日最大虧損上限：2% (超過當日停止開新倉)
COST_ROUND_TRIP_PCT = 0.00435    # 來回交易成本：0.435%
FORCE_CLOSE_HHMM = 1315          # 13:15 後強制平倉不留倉

PORTFOLIO_PATH = "docs/paper_portfolio.json"
INTRADAY_PATH = "docs/intraday.json"


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def init_portfolio():
    return {
        "cash": INITIAL_CAPITAL,
        "initial_capital": INITIAL_CAPITAL,
        "positions": [],
        "closed_trades": [],
        "daily_stats": {},
        "updated_at": None,
    }


def calc_pnl(pos, exit_price, shares):
    """計算扣除 0.435% 來回成本後的淨損益"""
    entry = pos["entry_price"]
    if pos["direction"] == "long":
        gross = (exit_price - entry) * shares
    else:
        gross = (entry - exit_price) * shares
    cost = (entry * shares + exit_price * shares) * (COST_ROUND_TRIP_PCT / 2)
    return round(gross - cost, 2)


def main():
    os.makedirs("docs", exist_ok=True)
    now_tw = datetime.now(TZ_TW)
    today_str = now_tw.strftime("%Y-%m-%d")
    hhmm = now_tw.hour * 100 + now_tw.minute

    portfolio = load_json(PORTFOLIO_PATH, init_portfolio())
    intraday = load_json(INTRADAY_PATH, {"plans": [], "signal_window_open": False})
    plans = intraday.get("plans", [])
    plan_map = {p["code"]: p for p in plans}

    daily = portfolio["daily_stats"].setdefault(today_str, {"realized_pnl": 0.0, "trades": 0, "wins": 0})

    # 1. 檢查並管理持有中的倉位
    still_open = []
    for pos in portfolio["positions"]:
        plan = plan_map.get(pos["code"])
        price = plan["price"] if plan else pos["entry_price"]
        direction = pos["direction"]

        exit_reason = None
        if hhmm >= FORCE_CLOSE_HHMM:
            exit_reason = "尾盤強平"
        elif (direction == "long" and price <= pos["stop_loss"]) or (
            direction == "short" and price >= pos["stop_loss"]
        ):
            exit_reason = "觸及止損" if not pos.get("half_closed") else "移動停損保本"
        elif pos.get("target_2") and (
            (direction == "long" and price >= pos["target_2"])
            or (direction == "short" and price <= pos["target_2"])
        ):
            exit_reason = "達目標2(1.618)"
        elif (not pos.get("half_closed")) and pos.get("target_1") and (
            (direction == "long" and price >= pos["target_1"])
            or (direction == "short" and price <= pos["target_1"])
        ):
            half_shares = pos["shares"] // 2
            if half_shares > 0:
                pnl = calc_pnl(pos, price, half_shares)
                portfolio["cash"] = round(portfolio["cash"] + pnl, 2)
                daily["realized_pnl"] = round(daily["realized_pnl"] + pnl, 2)
                daily["trades"] += 1
                if pnl > 0:
                    daily["wins"] += 1
                portfolio["closed_trades"].insert(0, {
                    "date": today_str,
                    "time": now_tw.strftime("%H:%M"),
                    "code": pos["code"],
                    "name": pos["name"],
                    "direction": direction,
                    "strategy": pos["strategy"],
                    "entry_price": pos["entry_price"],
                    "exit_price": price,
                    "shares": half_shares,
                    "pnl": pnl,
                    "reason": "達目標1(出一半)",
                })
                pos["shares"] -= half_shares
                pos["half_closed"] = True
                pos["stop_loss"] = pos["entry_price"]
            still_open.append(pos)
            continue

        if exit_reason:
            pnl = calc_pnl(pos, price, pos["shares"])
            portfolio["cash"] = round(portfolio["cash"] + pnl, 2)
            daily["realized_pnl"] = round(daily["realized_pnl"] + pnl, 2)
            daily["trades"] += 1
            if pnl > 0:
                daily["wins"] += 1
            portfolio["closed_trades"].insert(0, {
                "date": today_str,
                "time": now_tw.strftime("%H:%M"),
                "code": pos["code"],
                "name": pos["name"],
                "direction": direction,
                "strategy": pos["strategy"],
                "entry_price": pos["entry_price"],
                "exit_price": price,
                "shares": pos["shares"],
                "pnl": pnl,
                "reason": exit_reason,
            })
        else:
            pos["current_price"] = price
            pos["unrealized_pnl"] = calc_pnl(pos, price, pos["shares"])
            still_open.append(pos)

    portfolio["positions"] = still_open

    # 2. 評估開新倉
    daily_loss_limit = -portfolio["initial_capital"] * MAX_DAILY_LOSS_PCT
    can_open = (
        intraday.get("signal_window_open")
        and (915 <= hhmm < 1300)
        and (daily["realized_pnl"] > daily_loss_limit)
    )
    open_codes = {p["code"] for p in portfolio["positions"]}

    if can_open:
        ready_signals = ("BOS_LONG_READY", "BOS_SHORT_READY", "LONG_READY", "SHORT_READY")
        for p in plans:
            if len(portfolio["positions"]) >= MAX_OPEN_POSITIONS:
                break
            if p["signal"] not in ready_signals or p["code"] in open_codes:
                continue
            if not p.get("meets_cost_gate"):
                continue
            entry = p.get("entry_price")
            stop = p.get("stop_loss")
            if not entry or not stop or entry == stop:
                continue

            direction = "long" if "LONG" in p["signal"] else "short"
            risk_per_share = abs(entry - stop)
            max_risk_money = portfolio["cash"] * RISK_PER_TRADE_PCT
            shares = int(max_risk_money // risk_per_share)
            if shares <= 0:
                continue
            max_shares_by_cash = int((portfolio["cash"] * 0.8) // entry)
            shares = min(shares, max_shares_by_cash)
            if shares <= 0:
                continue

            portfolio["positions"].append({
                "code": p["code"],
                "name": p["name"],
                "direction": direction,
                "strategy": p["signal_label"],
                "entry_price": entry,
                "current_price": p["price"],
                "stop_loss": stop,
                "target_1": p.get("target_1"),
                "target_2": p.get("target_2"),
                "shares": shares,
                "half_closed": False,
                "unrealized_pnl": 0.0,
                "opened_at": now_tw.strftime("%Y-%m-%d %H:%M"),
            })
            open_codes.add(p["code"])

    portfolio["closed_trades"] = portfolio["closed_trades"][:200]
    portfolio["updated_at"] = now_tw.strftime("%Y-%m-%d %H:%M:%S")

    closed = portfolio["closed_trades"]
    wins = sum(1 for t in closed if t["pnl"] > 0)
    total_pnl = round(portfolio["cash"] - portfolio["initial_capital"], 2)
    portfolio["summary"] = {
        "total_pnl": total_pnl,
        "return_pct": round((total_pnl / portfolio["initial_capital"]) * 100, 2),
        "total_trades": len(closed),
        "win_rate": round((wins / len(closed)) * 100, 1) if closed else 0.0,
        "today_pnl": daily["realized_pnl"],
    }

    with open(PORTFOLIO_PATH, "w", encoding="utf-8") as f:
        json.dump(portfolio, f, ensure_ascii=False, indent=2)

    print(f"模擬機器人執行完成｜持倉 {len(portfolio['positions'])} 檔｜累計損益 {total_pnl} 元")


if __name__ == "__main__":
    main()
