import json
import os
from datetime import datetime, timezone, timedelta

TZ_TW = timezone(timedelta(hours=8))

INITIAL_CAPITAL = 1_000_000      # 模擬初始資金：100 萬
RISK_PER_TRADE_PCT = 0.01        # 單筆最大虧損：總資金 1% (1 萬元)
MAX_OPEN_POSITIONS = 6           # 同時最多持有 6 檔，分散單一標的與軋空風險
MAX_DAILY_LOSS_PCT = 0.02        # 單日最大虧損上限：2% (超過當日停止開新倉)
COST_ROUND_TRIP_PCT = 0.00435    # 來回交易成本：0.435%
FORCE_CLOSE_HHMM = 1315          # 13:15 後強制平倉不留倉

ENTRY_START_HHMM = 930           # 09:30 後才開新倉，避開開盤洗盤
MAX_PRICE_LIMIT = 500.0          # 排除 500 元以上高價股，降低跳空滑價失真
HARD_STOP_PCT = 0.015            # 當沖硬停損上限：1.5%
TRUE_BREAKEVEN_PCT = 0.0055      # 含 0.435% 成本與小滑價的「真保本」距離 (0.55%)
TARGET_1_PCT = 0.018             # 日內目標 1：1.8%（先出一半並將停損移至真保本）
TARGET_2_PCT = 0.032             # 日內目標 2：3.2%（剩餘全平）
MAX_COUNTER_MOVE_PCT = 3.0       # 逆勢過濾：做空不追漲逾 +3%，做多不殺跌逾 -3%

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


def clamp_intraday_levels(direction: str, entry: float, raw_stop: float | None):
    """將停損收斂在 1.5% 硬上限內，並設定日內 1.8% / 3.2% 停利階梯"""
    if direction == "long":
        hard_stop = round(entry * (1 - HARD_STOP_PCT), 2)
        stop_loss = max(raw_stop, hard_stop) if raw_stop else hard_stop
        if stop_loss >= entry:
            stop_loss = hard_stop
        target_1 = round(entry * (1 + TARGET_1_PCT), 2)
        target_2 = round(entry * (1 + TARGET_2_PCT), 2)
    else:
        hard_stop = round(entry * (1 + HARD_STOP_PCT), 2)
        stop_loss = min(raw_stop, hard_stop) if raw_stop else hard_stop
        if stop_loss <= entry:
            stop_loss = hard_stop
        target_1 = round(entry * (1 - TARGET_1_PCT), 2)
        target_2 = round(entry * (1 - TARGET_2_PCT), 2)
    return stop_loss, target_1, target_2


def calc_true_breakeven_stop(direction: str, entry_price: float) -> float:
    """計算涵蓋 0.435% 交易成本與小滑價的移動停損價"""
    if direction == "long":
        return round(entry_price * (1 + TRUE_BREAKEVEN_PCT), 2)
    return round(entry_price * (1 - TRUE_BREAKEVEN_PCT), 2)


def is_counter_trend_blocked(direction: str, pct_change: float | None) -> bool:
    if pct_change is None:
        return False
    if direction == "short" and pct_change >= MAX_COUNTER_MOVE_PCT:
        return True
    if direction == "long" and pct_change <= -MAX_COUNTER_MOVE_PCT:
        return True
    return False


def main():
    os.makedirs("docs", exist_ok=True)
    now_tw = datetime.now(TZ_TW)
    today_str = now_tw.strftime("%Y-%m-%d")
    hhmm = now_tw.hour * 100 + now_tw.minute

    portfolio = load_json(PORTFOLIO_PATH, init_portfolio())
    intraday = load_json(INTRADAY_PATH, {"plans": [], "signal_window_open": False})
    plans = intraday.get("plans", [])
    plan_map = {p["code"]: p for p in plans}

    daily = portfolio["daily_stats"].setdefault(
        today_str, {"realized_pnl": 0.0, "trades": 0, "wins": 0}
    )
    traded_today = {
        t["code"] for t in portfolio["closed_trades"]
        if t.get("date") == today_str
    }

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
            exit_reason = "1.5%硬停損" if not pos.get("half_closed") else "移動停損保本"
        elif pos.get("target_2") and (
            (direction == "long" and price >= pos["target_2"])
            or (direction == "short" and price <= pos["target_2"])
        ):
            exit_reason = "達目標2(3.2%)"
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
                    "reason": "達目標1(1.8%出一半)",
                })
                pos["shares"] -= half_shares
                pos["half_closed"] = True
                pos["stop_loss"] = calc_true_breakeven_stop(direction, pos["entry_price"])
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

    # 2. 評估開新倉（09:30 後、排除高價股、當日同檔只打 1 次、逆勢過濾）
    daily_loss_limit = -portfolio["initial_capital"] * MAX_DAILY_LOSS_PCT
    can_open = (
        intraday.get("signal_window_open")
        and (ENTRY_START_HHMM <= hhmm < 1300)
        and (daily["realized_pnl"] > daily_loss_limit)
    )
    open_codes = {p["code"] for p in portfolio["positions"]}

    if can_open:
        ready_signals = ("BOS_LONG_READY", "BOS_SHORT_READY", "LONG_READY", "SHORT_READY")
        for p in plans:
            if len(portfolio["positions"]) >= MAX_OPEN_POSITIONS:
                break
            if p["signal"] not in ready_signals or p["code"] in open_codes or p["code"] in traded_today:
                continue
            if not p.get("meets_cost_gate"):
                continue

            direction = "long" if "LONG" in p["signal"] else "short"
            if is_counter_trend_blocked(direction, p.get("pct_change")):
                continue

            entry = p.get("entry_price")
            if not entry or entry <= 0 or entry > MAX_PRICE_LIMIT:
                continue

            stop_loss, target_1, target_2 = clamp_intraday_levels(direction, entry, p.get("stop_loss"))
            risk_per_share = abs(entry - stop_loss)
            if risk_per_share <= 0:
                continue

            max_risk_money = portfolio["cash"] * RISK_PER_TRADE_PCT
            shares = int(max_risk_money // risk_per_share)
            if shares <= 0:
                continue

            # 單檔部位上限控制在可用現金的 35%，確保多檔可同時分散配置
            max_shares_by_cash = int((portfolio["cash"] * 0.35) // entry)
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
                "stop_loss": stop_loss,
                "target_1": target_1,
                "target_2": target_2,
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
