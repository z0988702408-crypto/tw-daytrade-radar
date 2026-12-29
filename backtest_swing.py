from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple
import requests

from swing_bots import SWING_BOTS, Position, SwingBotConfig, should_enter_swing, should_exit_swing

TZ_TW = timezone(timedelta(hours=8))
HEADERS = {"User-Agent": "Mozilla/5.0"}
DATA_PATH = Path("docs/data/data.json")
POSITIONS_OUT_PATH = Path("docs/data/bots_positions.json")
POSITIONS_5Y_OUT_PATH = Path("docs/data/bots_positions_5y.json")


def to_yf_symbol(code: str) -> str:
    code = code.strip()
    if code.endswith(".TW") or code.endswith(".TWO"):
        return code
    return f"{code}.TW"


def fetch_closes(code: str, interval: str = "1d", range_str: str = "3y") -> List[tuple[str, float]]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{to_yf_symbol(code)}?interval={interval}&range={range_str}"
    try:
        res = requests.get(url, headers=HEADERS, timeout=15).json()["chart"]["result"][0]
        ts = res.get("timestamp") or []
        closes = res["indicators"]["quote"][0].get("close") or []
        rows = []
        for t, c in zip(ts, closes):
            if t is not None and c is not None:
                rows.append((datetime.fromtimestamp(t, TZ_TW).strftime("%Y-%m-%d"), float(c)))
        return rows
    except Exception:
        return []


def simulate_bot(
    bot: SwingBotConfig,
    series_by_code: Dict[str, List[tuple[str, float]]],
    name_by_code: Dict[str, str] | None = None,
    initial_capital: float = 1_000_000.0,
    allow_odd_lot: bool = True,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    names = name_by_code or {}
    cash = float(initial_capital)
    positions: Dict[str, Position] = {}
    closed_pnls: List[float] = []
    equity_curve: List[float] = []

    all_days = sorted({d for rows in series_by_code.values() for d, _ in rows})
    day_maps = {code: dict(rows) for code, rows in series_by_code.items()}
    close_lists = {code: [c for _, c in rows] for code, rows in series_by_code.items()}
    day_idx_maps = {code: {d: i for i, (d, _) in enumerate(rows)} for code, rows in series_by_code.items()}
    lot_unit = 1 if allow_odd_lot else 1000

    for day in all_days:
        # 出場與更新最高價
        for code in list(positions.keys()):
            px = day_maps.get(code, {}).get(day)
            if px is None:
                continue
            pos = positions[code]
            pos.highest_px = max(pos.highest_px, px)
            idx = day_idx_maps[code][day]
            if should_exit_swing(bot, pos, px, close_lists[code], idx):
                pnl = (px - pos.avg_cost) * pos.shares * (1.0 - 0.00435)
                cash += px * pos.shares * (1.0 - 0.00285)
                closed_pnls.append(pnl)
                del positions[code]

        # 進場（依整股/零股計算股數，保留現金）
        total_eq = cash + sum(
            p.market_value(day_maps.get(c, {}).get(day, p.avg_cost)) for c, p in positions.items()
        )
        for code, closes in close_lists.items():
            if code in positions or day not in day_idx_maps[code]:
                continue
            idx = day_idx_maps[code][day]
            px = closes[idx]
            if px <= 0:
                continue
            if should_enter_swing(bot, closes, idx):
                alloc = min(cash * 0.35, total_eq * (bot.target_weight_pct / 100.0))
                lots = int(alloc // (px * lot_unit))
                shares = lots * lot_unit
                if shares >= lot_unit:
                    cost = shares * px * 1.001425
                    if cost <= cash:
                        cash -= cost
                        pos_name = names.get(code) or code
                        positions[code] = Position(code, pos_name, shares, px, px, day)

        mark_eq = cash + sum(
            p.market_value(day_maps.get(c, {}).get(day, p.avg_cost)) for c, p in positions.items()
        )
        equity_curve.append(mark_eq)

    peak = float(initial_capital)
    max_dd = 0.0
    for eq in equity_curve:
        peak = max(peak, eq)
        if peak > 0:
            max_dd = max(max_dd, (peak - eq) / peak * 100.0)

    final_eq = equity_curve[-1] if equity_curve else cash
    total_pnl = round(final_eq - float(initial_capital), 2)
    wins = sum(1 for x in closed_pnls if x > 0)
    gw = sum(x for x in closed_pnls if x > 0)
    gl = abs(sum(x for x in closed_pnls if x < 0))

    last_day = all_days[-1] if all_days else ""
    open_details: List[Dict[str, Any]] = []
    for code, pos in positions.items():
        cur_px = float(day_maps.get(code, {}).get(last_day, pos.avg_cost))
        open_details.append(
            {
                "bot_id": bot.bot_id,
                "bot_label": bot.label,
                "code": pos.code,
                "name": pos.name,
                "shares": int(pos.shares),
                "avg_cost": round(float(pos.avg_cost), 2),
                "current_price": round(cur_px, 2),
                "highest_px": round(float(pos.highest_px), 2),
                "unrealized_pnl": round(float(pos.unrealized_pnl(cur_px)), 2),
                "entry_day": pos.entry_day,
            }
        )

    summary = {
        "bot_id": bot.bot_id,
        "label": bot.label,
        "style": bot.style,
        "initial_capital": float(initial_capital),
        "allow_odd_lot": allow_odd_lot,
        "days_tested": len(all_days),
        "closed_trades": len(closed_pnls),
        "open_positions": len(positions),
        "win_rate": round(wins / len(closed_pnls) * 100.0, 1) if closed_pnls else 0.0,
        "profit_factor": round(gw / gl, 2) if gl > 0 else None,
        "total_pnl": total_pnl,
        "return_pct": round(total_pnl / float(initial_capital) * 100.0, 2) if initial_capital > 0 else 0.0,
        "max_drawdown_pct": round(max_dd, 2),
    }
    return summary, open_details


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--interval", choices=["1d", "1wk"], default="1d")
    parser.add_argument("--range", dest="range_str", choices=["2y", "3y", "5y"], default="3y")
    parser.add_argument("--limit-symbols", type=int, default=40)
    parser.add_argument("--initial-capital", type=float, default=1_000_000.0, help="自訂起始資金（新台幣）")
    parser.add_argument("--allow-odd-lot", choices=["true", "false"], default="true", help="是否允許零股（1股起跳）")
    parser.add_argument("--out-path", type=str, default="docs/data/backtest_swing_3y.json")
    parser.add_argument("--positions-out", type=str, default=str(POSITIONS_OUT_PATH))
    parser.add_argument("--positions-5y-out", type=str, default=str(POSITIONS_5Y_OUT_PATH))
    parser.add_argument("--no-export-positions", action="store_true", help="略過自動匯出持倉快照")
    args = parser.parse_args()

    allow_odd_lot = args.allow_odd_lot == "true"

    payload = json.loads(DATA_PATH.read_text(encoding="utf-8")) if DATA_PATH.exists() else {}
    stocks = payload.get("stocks") if isinstance(payload, dict) else []
    name_by_code = {
        str(s.get("code")).strip(): str(s.get("name") or s.get("code")).strip()
        for s in stocks
        if isinstance(s, dict) and s.get("code")
    }
    codes = list(name_by_code.keys())[: args.limit_symbols]
    if "0050" not in codes:
        codes.insert(0, "0050")
        name_by_code.setdefault("0050", "元大台灣50")

    series_by_code = {c: fetch_closes(c, interval=args.interval, range_str=args.range_str) for c in codes}
    series_by_code = {k: v for k, v in series_by_code.items() if len(v) >= 65}

    leaderboard: List[Dict[str, Any]] = []
    all_positions: List[Dict[str, Any]] = []
    for bot in SWING_BOTS.values():
        summary, open_details = simulate_bot(
            bot,
            series_by_code,
            name_by_code=name_by_code,
            initial_capital=args.initial_capital,
            allow_odd_lot=allow_odd_lot,
        )
        leaderboard.append(summary)
        all_positions.extend(open_details)

    now_str = datetime.now(TZ_TW).strftime("%Y-%m-%d %H:%M:%S")
    report = {
        "generated_at": now_str,
        "mode": f"swing_{args.interval}_{args.range_str}",
        "initial_capital": args.initial_capital,
        "allow_odd_lot": allow_odd_lot,
        "symbols_count": len(series_by_code),
        "leaderboard": leaderboard,
    }
    out = Path(args.out_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    if not args.no_export_positions:
        pos_payload = {
            "updated_at": now_str,
            "horizon": f"{args.interval}_{args.range_str}",
            "source_mode": report["mode"],
            "initial_capital": args.initial_capital,
            "allow_odd_lot": allow_odd_lot,
            "positions": all_positions,
        }
        if args.interval == "1d" and args.range_str == "3y":
            pos_out = Path(args.positions_out)
            pos_out.parent.mkdir(parents=True, exist_ok=True)
            pos_out.write_text(json.dumps(pos_payload, ensure_ascii=False, indent=2), encoding="utf-8")
        elif args.interval == "1wk" and args.range_str == "5y":
            pos_5y_out = Path(args.positions_5y_out)
            pos_5y_out.parent.mkdir(parents=True, exist_ok=True)
            pos_5y_out.write_text(json.dumps(pos_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    print(
        f"中長期回測完成 ({report['mode']} | {args.initial_capital:.0f} | odd={allow_odd_lot} | positions={len(all_positions)}): "
        f"{leaderboard}"
    )


if __name__ == "__main__":
    main()
