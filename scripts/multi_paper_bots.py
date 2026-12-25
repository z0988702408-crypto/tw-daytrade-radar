from __future__ import annotations

import argparse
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
    "bot_a": {
        "label": "Bot-A 事件共振(ORB/假突破)",
        "style": "event_orb",
        "stop_pct": 1.5,
        "tp_pct": 3.2,
        "trail_trigger_pct": 1.8,
        "trail_lock_pct": 0.5,
        "daily_trade_cap": 2,
        "min_trade_val": 8.0,
        "min_idx": 3,
        "size_ratio": 0.20,
        "max_price": 999999.0,
        "counter_trend_pct": 2.5,
    },
    "bot_b": {
        "label": "Bot-B 斐波那契事件回測",
        "style": "fib",
        "stop_pct": 1.6,
        "tp_pct": 3.6,
        "trail_trigger_pct": 1.8,
        "trail_lock_pct": 0.4,
        "daily_trade_cap": 2,
        "min_trade_val": 5.0,
        "min_idx": 4,
        "size_ratio": 0.20,
        "max_price": 999999.0,
        "counter_trend_pct": 2.5,
    },
    "bot_c": {
        "label": "Bot-C 防軋空事件保守組",
        "style": "guard",
        "stop_pct": 1.5,
        "tp_pct": 2.8,
        "trail_trigger_pct": 1.5,
        "trail_lock_pct": 0.3,
        "daily_trade_cap": 1,
        "min_trade_val": 8.0,
        "min_idx": 6,
        "size_ratio": 0.15,
        "max_price": 999999.0,
        "counter_trend_pct": 2.5,
    },
}


def calc_pnl(
    side: str,
    entry_px: float,
    exit_px: float,
    qty: int,
    cost_pct: float = COST_ROUND_TRIP_PCT,
) -> float:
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


def _extract_float(stock: Dict[str, Any], keys: Tuple[str, ...], default: float = 0.0) -> float:
    for k in keys:
        v = stock.get(k)
        if v is not None and v != "":
            try:
                f = float(v)
                if f == f:
                    return f
            except Exception:
                continue
    return default


def _extract_price(stock: Dict[str, Any]) -> float:
    for k in (
        "price",
        "close",
        "last_price",
        "open_px",
        "open",
        "prev_close",
        "ref_price",
        "close_price",
    ):
        v = stock.get(k)
        if v is not None and v != "":
            try:
                f = float(v)
                if f > 0:
                    return f
            except Exception:
                continue
    return 0.0


def _extract_event_fields(stock: Dict[str, Any], vol_ratio: float, chg_pct: float) -> Dict[str, Any]:
    tag = str(stock.get("event_tag") or stock.get("catalyst") or "").lower()
    tone = str(stock.get("call_tone") or stock.get("earnings_tone") or "").lower()
    rev_yoy = _extract_float(stock, ("rev_yoy",), 0.0)
    surprise = _extract_float(stock, ("earnings_surprise_pct",), 0.0)
    has_event = bool(
        stock.get("has_event")
        or tag in {"earnings", "call", "conference", "revenue", "guidance"}
        or abs(surprise) >= 5.0
        or abs(rev_yoy) >= 20.0
        or (vol_ratio >= 1.6 and abs(chg_pct) >= 1.2)
    )
    bias = "neutral"
    if any(k in tone for k in ("bull", "beat", "up", "樂觀", "上修")) or surprise >= 5.0 or rev_yoy >= 25.0:
        bias = "bull"
    elif any(k in tone for k in ("bear", "miss", "down", "保守", "下修")) or surprise <= -5.0 or rev_yoy <= -15.0:
        bias = "bear"
    return {
        "has_event": has_event,
        "event_bias": bias,
        "event_tag": stock.get("event_tag"),
        "call_tone": stock.get("call_tone"),
        "rev_yoy": rev_yoy,
        "earnings_surprise_pct": surprise,
    }


def build_v2_live_candidates(
    stocks: List[Dict[str, Any]],
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], Dict[str, Any]]:
    today_str = datetime.now(TZ_TW).strftime("%Y-%m-%d")
    scored: List[Dict[str, Any]] = []
    fallback_candidates: List[Dict[str, Any]] = []

    skipped_no_code = 0
    skipped_low_trade_val = 0
    skipped_no_price = 0

    for s in stocks:
        code = str(s.get("code") or s.get("symbol") or "").strip()
        if not code:
            skipped_no_code += 1
            continue

        trade_val = _extract_float(s, ("trade_val", "turnover_m", "amount_m", "est_trade_val"), 0.0)
        px = _extract_price(s)
        vol_ratio = _extract_float(s, ("vol_ratio", "open_vol_ratio", "volume_ratio"), 1.0)
        chg_pct = _extract_float(s, ("chg_pct", "change_pct", "pct_change"), 0.0)
        or_range_pct = max(abs(chg_pct), _extract_float(s, ("or_range_pct",), 0.8))
        open_vol_breakout = vol_ratio >= 1.4 and or_range_pct >= 0.8

        mtf_ctx = fetch_mtf_context(code, use_cache=True)
        mtf = get_mtf_snapshot_before_day(mtf_ctx, today_str)
        d_trend = (
            mtf["d_trend"]
            if mtf["d_trend"] != "neutral"
            else ("bull" if chg_pct > 0 else ("bear" if chg_pct < 0 else "neutral"))
        )
        ev = _extract_event_fields(s, vol_ratio, chg_pct)

        score = score_opening_candidate(
            est_trade_val_m=trade_val,
            open_vol_ratio=vol_ratio,
            or_range_pct=or_range_pct,
            open_vol_breakout=open_vol_breakout,
            m_trend=mtf["m_trend"],
            w_trend=mtf["w_trend"],
            t1_trend=d_trend,
            prev_bar_bear_reject=mtf["prev_bar_bear_reject"],
        ) + (10.0 if ev["has_event"] else 0.0)

        item = {
            "code": code,
            "name": str(s.get("name") or code),
            "price": px,
            "trade_val": trade_val,
            "chg_pct": chg_pct,
            "or_range_pct": or_range_pct,
            "open_vol_ratio": vol_ratio,
            "open_volume_breakout": open_vol_breakout,
            "t1_trend": d_trend,
            "w_trend": mtf["w_trend"],
            "m_trend": mtf["m_trend"],
            "prev_bar_bear_reject": mtf["prev_bar_bear_reject"],
            "v2_score": score,
            **ev,
        }

        if len(fallback_candidates) < 20:
            fallback_candidates.append(item)

        if trade_val < 5.0:
            skipped_low_trade_val += 1
            continue
        if px <= 0:
            skipped_no_price += 1
            continue

        scored.append(item)

    scored.sort(key=lambda x: x["v2_score"], reverse=True)
    top_pool = scored[:20]
    regime_source = top_pool if top_pool else fallback_candidates
    regime = compute_mtf_regime_allocation(regime_source)

    diagnostics = {
        "raw_stocks_count": len(stocks),
        "qualified_pool_count": len(top_pool),
        "used_fallback_for_regime": len(top_pool) == 0 and len(fallback_candidates) > 0,
        "skipped_no_code": skipped_no_code,
        "skipped_low_trade_val": skipped_low_trade_val,
        "skipped_no_price": skipped_no_price,
    }
    return top_pool, regime, diagnostics


def _compute_metrics(trades: List[Dict[str, Any]]) -> Tuple[float, float, Any]:
    if not trades:
        return 0.0, 0.0, None
    wins = sum(1 for t in trades if float(t.get("pnl") or 0.0) > 0)
    gross_win = sum(float(t.get("pnl") or 0.0) for t in trades if float(t.get("pnl") or 0.0) > 0)
    gross_loss = abs(
        sum(float(t.get("pnl") or 0.0) for t in trades if float(t.get("pnl") or 0.0) < 0)
    )
    total_pnl = round(sum(float(t.get("pnl") or 0.0) for t in trades), 2)
    win_rate = round(wins / len(trades) * 100.0, 1)
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else None
    return total_pnl, win_rate, pf


def run_paper_bots_v2(force_eod_close: bool = False, reset: bool = False) -> Dict[str, Any]:
    now_tw = datetime.now(TZ_TW)
    today_str = now_tw.strftime("%Y-%m-%d")
    hhmm = now_tw.hour * 100 + now_tw.minute
    should_close_all = force_eod_close or hhmm >= 1325

    payload = load_json(DATA_PATH, {})
    stocks = payload.get("stocks") if isinstance(payload, dict) else []
    if not isinstance(stocks, list):
        stocks = []

    price_map: Dict[str, float] = {}
    for s in stocks:
        code = str(s.get("code") or s.get("symbol") or "").strip()
        px = _extract_price(s)
        if code and px > 0:
            price_map[code] = px

    pool, regime, diagnostics = build_v2_live_candidates(stocks)
    prev = {} if reset else load_json(PAPER_OUT_PATH, {})
    prev_map = {str(b.get("bot_id")): b for b in (prev.get("bots") or []) if isinstance(b, dict)}

    bots_out: List[Dict[str, Any]] = []
    for bot_id, cfg in BOT_CONFIGS.items():
        old = prev_map.get(bot_id, {})
        cash = float(old.get("cash") if old.get("cash") is not None else INITIAL_CAPITAL)
        positions: List[Dict[str, Any]] = list(old.get("positions") or [])
        trades: List[Dict[str, Any]] = list(old.get("trades") or [])

        still_open: List[Dict[str, Any]] = []
        for pos in positions:
            code = str(pos.get("code") or "")
            side = str(pos.get("side") or "long")
            entry_px = float(pos.get("entry_px") or 0.0)
            qty = int(pos.get("qty") or 0)
            cur_px = price_map.get(code, entry_px)
            stop_pct = float(cfg["stop_pct"])
            tp_pct = float(cfg["tp_pct"])
            trail_trigger_pct = float(cfg.get("trail_trigger_pct") or 0.0)
            trail_lock_pct = float(cfg.get("trail_lock_pct") or 0.0)

            move_pct = (
                ((cur_px - entry_px) / entry_px * 100.0)
                if side == "long"
                else ((entry_px - cur_px) / entry_px * 100.0)
            )
            trail_active = bool(pos.get("trail_active"))
            if trail_trigger_pct > 0 and move_pct >= trail_trigger_pct:
                trail_active = True

            exit_reason = None
            if move_pct <= -stop_pct:
                exit_reason = "stop_loss"
            elif trail_active and move_pct <= trail_lock_pct:
                exit_reason = "trail_lock_profit"
            elif move_pct >= tp_pct:
                exit_reason = "take_profit"
            elif should_close_all and str(pos.get("opened_date") or "") == today_str:
                exit_reason = "eod_flat"

            if exit_reason and qty > 0 and entry_px > 0:
                pnl = calc_pnl(side, entry_px, cur_px, qty)
                cash = round(cash + pnl, 2)
                trades.append(
                    {
                        "date": today_str,
                        "time": now_tw.strftime("%H:%M:%S"),
                        "code": code,
                        "name": pos.get("name") or code,
                        "side": side,
                        "qty": qty,
                        "entry_px": entry_px,
                        "exit_px": cur_px,
                        "pnl": pnl,
                        "reason": exit_reason,
                    }
                )
            else:
                pos["last_px"] = cur_px
                pos["trail_active"] = trail_active
                pos["unrealized_pnl"] = (
                    calc_pnl(side, entry_px, cur_px, qty, cost_pct=0.0) if qty > 0 else 0.0
                )
                still_open.append(pos)

        positions = still_open

        day_trades_count = sum(1 for t in trades if str(t.get("date") or "") == today_str) + sum(
            1 for p in positions if str(p.get("opened_date") or "") == today_str
        )
        open_keys = {(str(p.get("code")), str(p.get("side"))) for p in positions}
        reserved_notional = sum(
            float(p.get("entry_px") or 0.0) * int(p.get("qty") or 0) for p in positions
        )
        max_day_notional = cash * 0.60

        approved: List[Dict[str, Any]] = []
        style = str(cfg["style"])
        daily_cap = int(cfg["daily_trade_cap"])
        size_ratio = float(cfg["size_ratio"])
        min_trade_val = float(cfg["min_trade_val"])

        for item in pool:
            if item["trade_val"] < min_trade_val:
                continue

            ev_bias = str(item.get("event_bias") or "neutral")
            has_event = bool(item.get("has_event"))
            vol_ratio = float(item.get("open_vol_ratio") or 1.0)

            if style == "event_orb":
                if item["or_range_pct"] > 4.0 or vol_ratio < 1.4:
                    continue
                if item["t1_trend"] == "bull" and item["chg_pct"] >= 0.4:
                    side = "long"
                elif item["t1_trend"] == "bear" and item["chg_pct"] <= -0.4:
                    side = "short"
                elif item["prev_bar_bear_reject"] and item["chg_pct"] >= 0.3:
                    side = "short"
                else:
                    continue
            elif style == "fib":
                if not has_event and vol_ratio < 1.35:
                    continue
                if item["t1_trend"] == "bear" and ev_bias != "bull":
                    side = "short"
                elif item["t1_trend"] == "bull" and ev_bias != "bear":
                    side = "long"
                else:
                    continue
            else:
                if vol_ratio < 1.2:
                    continue
                if item["t1_trend"] == "bear" and ev_bias != "bull":
                    side = "short"
                elif item["t1_trend"] == "bull" and ev_bias != "bear" and (has_event or vol_ratio >= 1.5):
                    side = "long"
                else:
                    continue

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
            if not (ok and mult > 0):
                continue

            if ev_bias != "neutral" and ev_bias != ("bull" if side == "long" else "bear"):
                mult = round(float(mult) * 0.5, 2)
                reason = f"{reason}+event_bias_reduce"
            elif has_event:
                mult = min(round(float(mult) * 1.15, 2), 1.0)
                reason = f"{reason}+event_boost"

            entry_rec = {"code": item["code"], "side": side, "mult": mult, "reason": reason}
            approved.append(entry_rec)

            if should_close_all:
                continue
            if style == "event_orb" and hhmm > 1015:
                continue
            if day_trades_count >= daily_cap:
                continue
            if (item["code"], side) in open_keys:
                continue

            entry_px = float(item["price"])
            avail_cash = max(0.0, min(cash, max_day_notional - reserved_notional))
            qty = int((avail_cash * size_ratio * float(mult)) // max(entry_px, 1.0))
            if qty < 1:
                continue

            positions.append(
                {
                    "code": item["code"],
                    "name": item["name"],
                    "side": side,
                    "qty": qty,
                    "entry_px": entry_px,
                    "last_px": entry_px,
                    "trail_active": False,
                    "unrealized_pnl": 0.0,
                    "opened_date": today_str,
                    "opened_at": now_tw.strftime("%H:%M:%S"),
                    "mult": mult,
                    "reason": reason,
                }
            )
            open_keys.add((item["code"], side))
            reserved_notional += entry_px * qty
            day_trades_count += 1

        realized_pnl, win_rate, pf = _compute_metrics(trades)
        unrealized_pnl = round(
            sum(float(p.get("unrealized_pnl") or 0.0) for p in positions), 2
        )
        total_pnl = round(realized_pnl + unrealized_pnl, 2)

        bots_out.append(
            {
                "bot_id": bot_id,
                "label": cfg["label"],
                "cash": cash,
                "realized_pnl": realized_pnl,
                "unrealized_pnl": unrealized_pnl,
                "total_pnl": total_pnl,
                "win_rate": win_rate,
                "profit_factor": pf,
                "open_positions": len(positions),
                "closed_trades": len(trades),
                "positions": positions,
                "trades": trades[-50:],
                "v2_approved_count": len(approved),
                "v2_watchlist": approved[:5],
            }
        )

    out = {
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "strategy_version": "mtf_d_w_m_volume_dynamic_quota_v2_event_abc",
        "execution_mode": "live_paper_entry",
        "candidate_pool_size": len(pool),
        "diagnostics": diagnostics,
        "mtf_regime": regime,
        "bots": bots_out,
    }
    save_json(PAPER_OUT_PATH, out)
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description="盤中模擬機器人 v2 實際進場（A/B/C 事件版）")
    parser.add_argument("--force-eod-close", action="store_true")
    parser.add_argument("--reset", action="store_true")
    args = parser.parse_args()
    res = run_paper_bots_v2(force_eod_close=args.force_eod_close, reset=args.reset)
    summary = [
        (b["bot_id"], b["open_positions"], b["closed_trades"], b["total_pnl"])
        for b in res["bots"]
    ]
    print(
        f"紙上交易 v2 (A/B/C 事件版) 完成 · pool={res['candidate_pool_size']} · "
        f"regime={res['mtf_regime']['regime']} -> {summary}"
    )


if __name__ == "__main__":
    main()
