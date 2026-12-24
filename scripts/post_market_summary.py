import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timezone, timedelta

TZ_TW = timezone(timedelta(hours=8))
PORTFOLIO_PATH = "docs/data/paper_portfolio.json"
INTRADAY_PATH = "docs/data/intraday.json"
OUT_PATH = "docs/data/post_market.json"


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def main():
    os.makedirs("docs", exist_ok=True)
    now_tw = datetime.now(TZ_TW)
    today_str = now_tw.strftime("%Y-%m-%d")

    portfolio = load_json(PORTFOLIO_PATH, {})
    intraday = load_json(INTRADAY_PATH, {})

    closed_all = portfolio.get("closed_trades", [])
    today_trades = [t for t in closed_all if t.get("date") == today_str]
    open_positions = portfolio.get("positions", [])
    daily_stats = portfolio.get("daily_stats", {}).get(today_str, {})

    realized_pnl = round(sum(float(t.get("pnl", 0.0)) for t in today_trades), 2)
    unrealized_pnl = round(sum(float(p.get("unrealized_pnl", 0.0)) for p in open_positions), 2)

    wins = [t for t in today_trades if float(t.get("pnl", 0.0)) > 0]
    losses = [t for t in today_trades if float(t.get("pnl", 0.0)) < 0]
    win_rate = round((len(wins) / len(today_trades)) * 100, 1) if today_trades else 0.0

    avg_win = round(sum(float(t["pnl"]) for t in wins) / len(wins), 2) if wins else 0.0
    avg_loss = round(sum(float(t["pnl"]) for t in losses) / len(losses), 2) if losses else 0.0
    profit_factor = (
        round(sum(float(t["pnl"]) for t in wins) / abs(sum(float(t["pnl"]) for t in losses)), 2)
        if losses and sum(float(t["pnl"]) for t in losses) != 0
        else None
    )

    best_trade = max(today_trades, key=lambda x: float(x.get("pnl", 0.0)), default=None)
    worst_trade = min(today_trades, key=lambda x: float(x.get("pnl", 0.0)), default=None)

    reason_counts = dict(Counter(t.get("reason", "未知") for t in today_trades))

    dir_pnl = defaultdict(lambda: {"trades": 0, "pnl": 0.0})
    for t in today_trades:
        d = t.get("direction", "unknown")
        dir_pnl[d]["trades"] += 1
        dir_pnl[d]["pnl"] = round(dir_pnl[d]["pnl"] + float(t.get("pnl", 0.0)), 2)

    plans = intraday.get("plans", [])
    signal_counts = dict(Counter(p.get("signal", "WATCH") for p in plans))

    notes = []
    if not today_trades:
        notes.append("今日尚無已平倉紀錄（可能為休市、未觸發訊號或尚未執行）。")
    else:
        eod_count = reason_counts.get("尾盤強平", 0)
        if eod_count == len(today_trades):
            notes.append("今日全部交易皆為尾盤強平，需檢視停損／停利是否仍偏寬。")
        if worst_trade and float(worst_trade.get("pnl", 0.0)) < -3000:
            notes.append(f"最大單筆虧損來自 {worst_trade.get('name')} {worst_trade.get('code')}（{worst_trade.get('pnl')} 元），建議檢查逆勢過濾與硬停損。")
        if profit_factor is not None and profit_factor < 1.0:
            notes.append(f"當日盈虧比 {profit_factor} 低於 1.0，優先控制單筆回撤再放大倉位。")

    summary = {
        "date": today_str,
        "generated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "trade_count": len(today_trades),
        "win_count": len(wins),
        "loss_count": len(losses),
        "win_rate": win_rate,
        "realized_pnl": realized_pnl,
        "unrealized_pnl": unrealized_pnl,
        "daily_stats_pnl": daily_stats.get("realized_pnl", realized_pnl),
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "profit_factor": profit_factor,
        "best_trade": best_trade,
        "worst_trade": worst_trade,
        "exit_reasons": reason_counts,
        "by_direction": dict(dir_pnl),
        "open_positions_count": len(open_positions),
        "intraday_signal_counts": signal_counts,
        "notes": notes,
    }

    with open(OUT_PATH, "w", encoding="utf-8") as f:
        json.dump(summary, f, ensure_ascii=False, indent=2)

    print(f"盤後統整完成：{today_str}｜{len(today_trades)} 筆｜已實現 {realized_pnl} 元")


if __name__ == "__main__":
    main()
