from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT_DIR = SCRIPT_DIR.parent
for p in (str(ROOT_DIR), str(SCRIPT_DIR)):
    if p not in sys.path:
        sys.path.insert(0, p)

from mtf_v2_engine import (  # type: ignore
    compute_mtf_regime_allocation,
    evaluate_v2_committee_gate,
    fetch_mtf_context,
    get_mtf_snapshot_before_day,
    score_opening_candidate,
)

TZ_TW = timezone(timedelta(hours=8))
DATA_PATH = Path("docs/data/data.json")
PAPER_OUT_PATH = Path("docs/data/paper_bots.json")

INITIAL_CAPITAL = 1_000_000.0
COST_ROUND_TRIP_PCT = 0.435

BOT_CONFIGS: Dict[str, Dict[str, Any]] = {
    "bot_a": {"label": "Bot-A 順勢結構", "daily_trade_cap": 2, "min_trade_val": 8.0, "min_idx": 8, "size_ratio": 0.20, "max_price": 999999.0, "counter_trend_pct": 2.5},
    "bot_b": {"label": "Bot-B 斐波那契黃金區", "daily_trade_cap": 2, "min_trade_val": 5.0, "min_idx": 4, "size_ratio": 0.20, "max_price": 999999.0, "counter_trend_pct": 2.5},
    "bot_c": {"label": "Bot-C 防軋空保守組", "daily_trade_cap": 1, "min_trade_val": 8.0, "min_idx": 6, "size_ratio": 0.15, "max_price": 999999.0, "counter_trend_pct": 2.5},
}


def calc_pnl(side: str, entry_px: float, exit_px: float, qty: int, cost_pct: float = COST_ROUND_TRIP_PCT) -> float:
    notional = entry_px * qty
    gross = (exit_px - entry_px) * qty if side == "long" else (entry_px - exit_px) * qty
    fee = notional * (cost_pct / 100.0)
    return round(gross - fee, 2)


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def build_v2_live_candidates(stocks: List[Dict[str, Any]]) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    today_str = datetime.now(TZ_TW).strftime("%Y-%m-%d")
    scored: List[Dict[str, Any]] = []

    for s in stocks:
        code = str(s.get("code") or "").strip()
        if not code:
            continue
        trade_val = float(s.get("trade_val") or 0.0)
        if trade_val < 5.0:
            continue

        mtf_ctx = fetch_mtf_context(code, use_cache=True)
        mtf = get_mtf_snapshot_before_day(mtf_ctx, today_str)
        vol_ratio = float(s.get("vol_ratio") or s.get("open_vol_ratio") or 1.0)
        chg_pct = float(s.get("chg_pct") or s.get("change_pct") or 0.0)
        or_range_pct = max(abs(chg_pct), float(s.get("or_range_pct") or 0.8))
        open_vol_breakout = vol_ratio >= 1.4 and or_range_pct >= 0.8

        d_trend = mtf["d_trend"] if mtf["d_trend"] != "neutral" else ("bull" if chg_pct > 0 else ("bear" if chg_pct < 0 else "neutral"))
        score = score_opening_candidate(
            est_trade_val_m=trade_val,
            open_vol_ratio=vol_ratio,
            or_range_pct=or_range_pct,
            open_vol_breakout=open_vol_breakout,
            m_trend=mtf["m_trend"],
            w_trend=mtf["w_trend"],
            t1_trend=d_trend,
            prev_bar_bear_reject=mtf["prev_bar_bear_reject"],
        )
        scored.append({
            "code": code,
            "name": str(s.get("name") or code),
            "trade_val": trade_val,
            "chg_pct": chg_pct,
            "open_vol_ratio": vol_ratio,
            "open_volume_breakout": open_vol_breakout,
            "t1_trend": d_trend,
            "w_trend": mtf["w_trend"],
            "m_trend": mtf["m_trend"],
            "prev_bar_bear_reject": mtf["prev_bar_bear_reject"],
            "v2_score": score,
        })

    scored.sort(key=lambda x: x["v2_score"], reverse=True)
    top_pool = scored[:20]
    regime = compute_mtf_regime_allocation(top_pool)
    return top_pool, regime


def run_paper_bots_v2() -> Dict[str, Any]:
    payload = load_json(DATA_PATH, {})
    stocks = payload.get("stocks") if isinstance(payload, dict) else []
    if not isinstance(stocks, list):
        stocks = []

    pool, regime = build_v2_live_candidates(stocks)
    prev = load_json(PAPER_OUT_PATH, {})
    prev_map = {str(b.get("bot_id")): b for b in (prev.get("bots") or []) if isinstance(b, dict)}

    bots_out: List[Dict[str, Any]] = []
    for bot_id, cfg in BOT_CONFIGS.items():
        old = prev_map.get(bot_id, {})
        approved: List[Dict[str, Any]] = []
        for item in pool:
            side = "short" if item["t1_trend"] == "bear" else "long"
            style = "bos" if bot_id == "bot_a" else ("fib" if bot_id == "bot_b" else "guard")
            ok, mult, reason = evaluate_v2_committee_gate(
                bot_id=bot_id,
                side=side,
                style=style,
                pct_from_open=item["chg_pct"],
                bos_ok=item["open_volume_breakout"],
                trade_val=item["trade_val"],
                stock=item,
                day_regime=regime,
            )
            if ok and mult > 0:
                approved.append({"code": item["code"], "side": side, "mult": mult, "reason": reason})

        bots_out.append({
            "bot_id": bot_id,
            "label": cfg["label"],
            "cash": float(old.get("cash") if old.get("cash") is not None else INITIAL_CAPITAL),
            "total_pnl": float(old.get("total_pnl") or 0.0),
            "win_rate": float(old.get("win_rate") or 0.0),
            "profit_factor": old.get("profit_factor"),
            "open_positions": int(old.get("open_positions") or 0),
            "closed_trades": int(old.get("closed_trades") or 0),
            "v2_approved_count": len(approved),
            "v2_watchlist": approved[:5],
        })

    out = {
        "updated_at": datetime.now(TZ_TW).strftime("%Y-%m-%d %H:%M:%S"),
        "strategy_version": "mtf_d_w_m_volume_dynamic_quota_v2",
        "mtf_regime": regime,
        "bots": bots_out,
    }
    save_json(PAPER_OUT_PATH, out)
    return out


if __name__ == "__main__":
    res = run_paper_bots_v2()
    print(f"紙上交易 v2 同步完成 · regime={res['mtf_regime']['regime']}")
