import argparse
import copy
import json
import os
from datetime import datetime, timezone, timedelta

TZ_TW = timezone(timedelta(hours=8))

INITIAL_CAPITAL = 1_000_000
COST_ROUND_TRIP_PCT = 0.00435
FORCE_CLOSE_HHMM = 1315
MAX_DAILY_LOSS_PCT = 0.02

BOT_CONFIGS = {
    "bot_a_bos": {
        "label": "Bot-A 順勢結構",
        "risk_pct": 0.01,
        "max_open": 4,
        "max_trades_day": 3,
        "start_hhmm": 930,
        "max_price": 500.0,
        "hard_stop": 0.015,
        "t1": 0.018,
        "t2": 0.032,
        "breakeven_buf": 0.0055,
        "partial_exit": True,
        "counter_pct": 3.0,
        "signals": ("BOS_LONG_READY", "BOS_SHORT_READY", "LONG_READY", "SHORT_READY"),
    },
    "bot_b_fib": {
        "label": "Bot-B 斐波那契黃金區",
        "risk_pct": 0.008,
        "max_open": 4,
        "max_trades_day": 3,
        "start_hhmm": 935,
        "max_price": 500.0,
        "hard_stop": 0.015,
        "t1": 0.015,
        "t2": 0.028,
        "breakeven_buf": 0.0055,
        "partial_exit": True,
        "counter_pct": 2.5,
        "signals": ("BOS_LONG_READY", "BOS_SHORT_READY", "LONG_READY", "SHORT_READY"),
    },
    "bot_c_scalp": {
        "label": "Bot-C 高勝率快打",
        "risk_pct": 0.0075,
        "max_open": 3,
        "max_trades_day": 2,
        "start_hhmm": 940,
        "max_price": 300.0,
        "hard_stop": 0.012,
        "t1": 0.0135,
        "t2": 0.025,
        "breakeven_buf": 0.006,
        "partial_exit": False,
        "counter_pct": 2.0,
        "signals": ("BOS_LONG_READY", "LONG_READY"),
    },
    "bot_d_guard": {
        "label": "Bot-D 防軋空保守組",
        "risk_pct": 0.005,
        "max_open": 3,
        "max_trades_day": 2,
        "start_hhmm": 945,
        "max_price": 500.0,
        "hard_stop": 0.015,
        "t1": 0.020,
        "t2": 0.035,
        "breakeven_buf": 0.0065,
        "partial_exit": True,
        "counter_pct": 2.0,
        "signals": ("BOS_LONG_READY", "BOS_SHORT_READY"),
    },
}

MULTI_PATH = "docs/paper_bots.json"
LEGACY_PATH = "docs/paper_portfolio.json"
INTRADAY_PATH = "docs/intraday.json"


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def init_bot_state(cfg):
    return {
        "label": cfg["label"],
        "cash": INITIAL_CAPITAL,
        "initial_capital": INITIAL_CAPITAL,
        "positions": [],
        "closed_trades": [],
        "daily_stats": {},
        "updated_at": None,
        "summary": {
            "total_pnl": 0.0,
            "return_pct": 0.0,
            "total_trades": 0,
            "win_rate": 0.0,
            "profit_factor": None,
            "today_pnl": 0.0,
            "max_drawdown_pct": 0.0,
        },
    }


def calc_pnl(direction, entry, exit_price, shares):
    gross = (exit_price - entry) * shares if direction == "long" else (entry - exit_price) * shares
    cost = (entry * shares + exit_price * shares) * (COST_ROUND_TRIP_PCT / 2)
    return round(gross - cost, 2)


def calc_max_drawdown_pct(closed_trades):
    equity = INITIAL_CAPITAL
    peak = INITIAL_CAPITAL
    max_dd = 0.0
    for t in reversed(closed_trades):
        equity += float(t.get("pnl", 0.0))
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak * 100 if peak > 0 else 0.0
        if dd > max_dd:
            max_dd = dd
    return round(max_dd, 2)


def is_counter_blocked(direction, pct_change, limit_pct):
    if pct_change is None:
        return False
    if direction == "short" and pct_change >= limit_pct:
        return True
    if direction == "long" and pct_change <= -limit_pct:
        return True
    return False


def run_one_bot(state, cfg, plans, now_tw, hhmm):
    today_str = now_tw.strftime("%Y-%m-%d")
    plan_map = {p["code"]: p for p in plans}
    daily = state["daily_stats"].setdefault(today_str, {"realized_pnl": 0.0, "trades": 0, "wins": 0})
    traded_today = {t["code"] for t in state["closed_trades"] if t.get("date") == today_str}

    still_open = []
    for pos in state["positions"]:
        plan = plan_map.get(pos["code"])
        price = plan["price"] if plan else pos["entry_price"]
        direction = pos["direction"]
        entry = pos["entry_price"]

        reason = None
        if hhmm >= FORCE_CLOSE_HHMM:
            reason = "尾盤強平"
        elif (direction == "long" and price <= pos["stop_loss"]) or (direction == "short" and price >= pos["stop_loss"]):
            reason = "硬停損" if not pos.get("half_closed") else "真保本出場"
        elif pos.get("target_2") and ((direction == "long" and price >= pos["target_2"]) or (direction == "short" and price <= pos["target_2"])):
            reason = "達目標2"
        elif cfg["partial_exit"] and (not pos.get("half_closed")) and pos.get("target_1") and (
            (direction == "long" and price >= pos["target_1"]) or (direction == "short" and price <= pos["target_1"])
        ):
            half = pos["shares"] // 2
            if half > 0:
                pnl = calc_pnl(direction, entry, price, half)
                state["cash"] = round(state["cash"] + pnl, 2)
                daily["realized_pnl"] = round(daily["realized_pnl"] + pnl, 2)
                daily["trades"] += 1
                if pnl > 0:
                    daily["wins"] += 1
                state["closed_trades"].insert(0, {
                    "date": today_str, "time": now_tw.strftime("%H:%M"),
                    "code": pos["code"], "name": pos["name"], "direction": direction,
                    "entry_price": entry, "exit_price": price, "shares": half,
                    "pnl": pnl, "reason": "達目標1(出一半)",
                })
                pos["shares"] -= half
                pos["half_closed"] = True
                buf = cfg["breakeven_buf"]
                pos["stop_loss"] = round(entry * (1 + buf), 2) if direction == "long" else round(entry * (1 - buf), 2)
            still_open.append(pos)
            continue
        elif (not cfg["partial_exit"]) and pos.get("target_1") and (
            (direction == "long" and price >= pos["target_1"]) or (direction == "short" and price <= pos["target_1"])
        ):
            reason = "達目標1(全平)"

        if reason:
            pnl = calc_pnl(direction, entry, price, pos["shares"])
            state["cash"] = round(state["cash"] + pnl, 2)
            daily["realized_pnl"] = round(daily["realized_pnl"] + pnl, 2)
            daily["trades"] += 1
            if pnl > 0:
                daily["wins"] += 1
            state["closed_trades"].insert(0, {
                "date": today_str, "time": now_tw.strftime("%H:%M"),
                "code": pos["code"], "name": pos["name"], "direction": direction,
                "entry_price": entry, "exit_price": price, "shares": pos["shares"],
                "pnl": pnl, "reason": reason,
            })
        else:
            pos["current_price"] = price
            pos["unrealized_pnl"] = calc_pnl(direction, entry, price, pos["shares"])
            still_open.append(pos)

    state["positions"] = still_open

    daily_loss_limit = -INITIAL_CAPITAL * MAX_DAILY_LOSS_PCT
    open_codes = {p["code"] for p in state["positions"]}
    can_open = (
        (cfg["start_hhmm"] <= hhmm < 1300)
        and (daily["realized_pnl"] > daily_loss_limit)
        and (daily["trades"] < cfg["max_trades_day"])
    )

    if can_open:
        for p in plans:
            if len(state["positions"]) >= cfg["max_open"]:
                break
            if p.get("signal") not in cfg["signals"] or not p.get("meets_cost_gate"):
                continue
            if p["code"] in open_codes or p["code"] in traded_today:
                continue

            direction = "long" if "LONG" in p["signal"] else "short"
            if is_counter_blocked(direction, p.get("pct_change"), cfg["counter_pct"]):
                continue

            entry = p.get("entry_price")
            if not entry or entry <= 0 or entry > cfg["max_price"]:
                continue

            stop_loss = round(entry * (1 - cfg["hard_stop"]), 2) if direction == "long" else round(entry * (1 + cfg["hard_stop"]), 2)
            risk_per_share = abs(entry - stop_loss)
            if risk_per_share <= 0:
                continue

            shares = int((state["cash"] * cfg["risk_pct"]) // risk_per_share)
            shares = min(shares, int((state["cash"] * 0.30) // entry))
            if shares <= 0:
                continue

            target_1 = round(entry * (1 + cfg["t1"]), 2) if direction == "long" else round(entry * (1 - cfg["t1"]), 2)
            target_2 = round(entry * (1 + cfg["t2"]), 2) if direction == "long" else round(entry * (1 - cfg["t2"]), 2)

            state["positions"].append({
                "code": p["code"], "name": p["name"], "direction": direction,
                "entry_price": entry, "current_price": p.get("price", entry),
                "stop_loss": stop_loss, "target_1": target_1, "target_2": target_2,
                "shares": shares, "half_closed": False, "unrealized_pnl": 0.0,
                "opened_at": now_tw.strftime("%Y-%m-%d %H:%M"),
            })
            open_codes.add(p["code"])

    closed = state["closed_trades"][:200]
    state["closed_trades"] = closed
    state["updated_at"] = now_tw.strftime("%Y-%m-%d %H:%M:%S")

    wins = [t for t in closed if t["pnl"] > 0]
    losses = [t for t in closed if t["pnl"] < 0]
    total_pnl = round(state["cash"] - INITIAL_CAPITAL, 2)
    pf = round(sum(t["pnl"] for t in wins) / abs(sum(t["pnl"] for t in losses)), 2) if losses else None

    state["summary"] = {
        "total_pnl": total_pnl,
        "return_pct": round((total_pnl / INITIAL_CAPITAL) * 100, 2),
        "total_trades": len(closed),
        "win_rate": round((len(wins) / len(closed)) * 100, 1) if closed else 0.0,
        "profit_factor": pf,
        "today_pnl": daily["realized_pnl"],
        "max_drawdown_pct": calc_max_drawdown_pct(closed),
    }
    return state


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="清空所有機器人紀錄後重新初始化")
    args = parser.parse_args()

    os.makedirs("docs", exist_ok=True)
    now_tw = datetime.now(TZ_TW)
    hhmm = now_tw.hour * 100 + now_tw.minute

    intraday = load_json(INTRADAY_PATH, {"plans": [], "signal_window_open": False})
    plans = intraday.get("plans", []) if intraday.get("signal_window_open") else []

    existing = {} if args.reset else load_json(MULTI_PATH, {"bots": {}})
    bots_data = existing.get("bots", {})

    for bot_id, cfg in BOT_CONFIGS.items():
        state = init_bot_state(cfg) if args.reset else (bots_data.get(bot_id) or init_bot_state(cfg))
        state["label"] = cfg["label"]
        bots_data[bot_id] = run_one_bot(state, cfg, plans, now_tw, hhmm)

    payload = {"updated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"), "bots": bots_data}
    with open(MULTI_PATH, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)

    legacy_src = copy.deepcopy(bots_data["bot_a_bos"])
    with open(LEGACY_PATH, "w", encoding="utf-8") as f:
        json.dump(legacy_src, f, ensure_ascii=False, indent=2)

    print("多機器人模擬完成：", {k: v["summary"]["total_pnl"] for k, v in bots_data.items()})


if __name__ == "__main__":
    main()
