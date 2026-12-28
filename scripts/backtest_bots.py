from __future__ import annotations

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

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
    to_yf_symbol,
    trend_from_closes,
)
from multi_paper_bots import (  # type: ignore
    BOT_CONFIGS,
    COST_ROUND_TRIP_PCT,
    INITIAL_CAPITAL,
    calc_pnl,
)

try:
    from multi_paper_bots import LOT_SIZE, MAX_STOCK_PRICE  # type: ignore
except Exception:
    LOT_SIZE = 1000
    MAX_STOCK_PRICE = 1000.0

try:
    from committee_engine_2 import CommitteeEngine  # type: ignore
    from schemas_2 import BotProposal  # type: ignore
except Exception:
    CommitteeEngine = None  # type: ignore
    BotProposal = None  # type: ignore

TZ_TW = timezone(timedelta(hours=8))
HEADERS = {"User-Agent": "Mozilla/5.0"}
DATA_PATH = Path("docs/data/data.json")
OUT_PATH = Path("docs/data/backtest_report.json")
CACHE_DIR = Path("data/cache/bars_5m")

BarTuple = Tuple[str, float, float, float, float, float]


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def tick_size_for_price(price: float) -> float:
    if price < 10.0:
        return 0.01
    if price < 50.0:
        return 0.05
    if price < 100.0:
        return 0.1
    if price < 500.0:
        return 0.5
    if price < 1000.0:
        return 1.0
    return 5.0


def fetch_intraday_5m(
    code: str,
    use_cache: bool = True,
    cache_ttl_hours: int = 12,
    range_str: str = "60d",
    interval_str: str = "5m",
) -> Dict[str, List[BarTuple]]:
    cache_dir = CACHE_DIR if interval_str == "5m" else Path(f"data/cache/bars_{interval_str}")
    cache_file = cache_dir / f"{code}.json"
    cached_days: Dict[str, List[BarTuple]] = {}
    cache_fresh = False

    if use_cache and cache_file.exists():
        try:
            raw_cache = json.loads(cache_file.read_text(encoding="utf-8"))
            cached_at = float(raw_cache.get("cached_at_ts") or 0.0)
            age_hours = (datetime.now(TZ_TW).timestamp() - cached_at) / 3600.0
            cache_fresh = age_hours <= cache_ttl_hours
            for day, rows in (raw_cache.get("days") or {}).items():
                cached_days[str(day)] = [
                    (str(r[0]), float(r[1]), float(r[2]), float(r[3]), float(r[4]), float(r[5]))
                    for r in rows
                    if len(r) >= 6
                ]
        except Exception:
            cached_days = {}
            cache_fresh = False

    if cache_fresh and cached_days:
        return cached_days

    sym = to_yf_symbol(code)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval={interval_str}&range={range_str}"
    fetched_days: Dict[str, List[BarTuple]] = defaultdict(list)
    try:
        r = requests.get(url, headers=HEADERS, timeout=12)
        res = r.json()["chart"]["result"][0]
        ts = res.get("timestamp", [])
        q = res["indicators"]["quote"][0]
        for t, o, h, l, c, v in zip(
            ts,
            q.get("open", []),
            q.get("high", []),
            q.get("low", []),
            q.get("close", []),
            q.get("volume", []),
        ):
            if None in (t, o, h, l, c):
                continue
            dt = datetime.fromtimestamp(t, TZ_TW)
            hhmm = dt.hour * 100 + dt.minute
            if 900 <= hhmm <= 1330:
                day = dt.strftime("%Y-%m-%d")
                vol_f = float(v) if v is not None else 0.0
                fetched_days[day].append(
                    (dt.strftime("%H:%M"), float(o), float(h), float(l), float(c), vol_f)
                )
    except Exception:
        fetched_days = defaultdict(list)

    merged: Dict[str, List[BarTuple]] = dict(cached_days)
    for day, rows in fetched_days.items():
        if rows:
            merged[day] = rows

    if merged and use_cache:
        try:
            cache_dir.mkdir(parents=True, exist_ok=True)
            save_json(
                cache_file,
                {
                    "code": code,
                    "cached_at_ts": datetime.now(TZ_TW).timestamp(),
                    "days": {k: [list(x) for x in v] for k, v in sorted(merged.items())},
                },
            )
        except Exception:
            pass

    return merged


def get_bot_profile(
    bot_id: str,
    cfg: Dict[str, Any],
    stop_slippage_override: Optional[int] = None,
) -> Dict[str, Any]:
    bid = bot_id.lower()
    if "bot_a" in bid or "event_orb" in bid:
        base = {
            "style": "event_orb",
            "stop_pct": 1.5,
            "tp_pct": 3.2,
            "entry_slippage_ticks": 0,
            "stop_slippage_ticks": 1,
            "trail_trigger_pct": 1.8,
            "trail_lock_pct": 0.5,
            "daily_cap": int(cfg.get("daily_trade_cap") or 2),
            "min_trade_val": float(cfg.get("min_trade_val") or 8.0),
            "min_idx": int(cfg.get("min_idx") or 3),
            "size_ratio": float(cfg.get("size_ratio") or 0.20),
        }
    elif "bot_b" in bid or "fib" in bid:
        base = {
            "style": "fib",
            "stop_pct": 1.8,
            "tp_pct": 3.8,
            "entry_slippage_ticks": 0,
            "stop_slippage_ticks": 1,
            "trail_trigger_pct": 0.0,
            "trail_lock_pct": 0.0,
            "daily_cap": int(cfg.get("daily_trade_cap") or 2),
            "min_trade_val": float(cfg.get("min_trade_val") or 5.0),
            "min_idx": int(cfg.get("min_idx") or 4),
            "size_ratio": float(cfg.get("size_ratio") or 0.20),
        }
    else:
        base = {
            "style": "guard",
            "stop_pct": 1.8,
            "tp_pct": 3.0,
            "entry_slippage_ticks": 0,
            "stop_slippage_ticks": 1,
            "trail_trigger_pct": 0.0,
            "trail_lock_pct": 0.0,
            "daily_cap": min(int(cfg.get("daily_trade_cap") or 2), 1),
            "min_trade_val": float(cfg.get("min_trade_val") or 8.0),
            "min_idx": int(cfg.get("min_idx") or 6),
            "size_ratio": float(cfg.get("size_ratio") or 0.15),
        }
    if stop_slippage_override is not None:
        base["stop_slippage_ticks"] = int(stop_slippage_override)
    return base


class TradeCommitteeGate:
    def __init__(self, mode: str = "rule", max_evals: int = 80) -> None:
        self.mode = mode
        self.max_evals = max_evals
        self.eval_count = 0
        self.gate_checks = 0
        self.opening_checks = 0
        self.cache: Dict[str, Tuple[str, float, str]] = {}
        self.stats = Counter()
        self.engine = (
            CommitteeEngine()
            if (CommitteeEngine is not None and mode in ("llm", "hybrid"))
            else None
        )

    def _cache_key(
        self,
        code: str,
        bot_id: str,
        side: str,
        pct_from_open: float,
        bos_ok: bool,
        m_trend: str,
        w_trend: str,
        regime: str,
        stage: str = "trade",
    ) -> str:
        bucket = round(pct_from_open * 2) / 2.0
        raw = f"{stage}|{code}|{bot_id}|{side}|{bucket}|{bos_ok}|{m_trend}|{w_trend}|{regime}|{self.mode}"
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    def decide(
        self,
        run_id: str,
        bot_id: str,
        style: str,
        stock: Dict[str, Any],
        day_regime: Dict[str, Any],
        side: str,
        entry_price: float,
        pct_from_open: float,
        bos_ok: bool,
        stage: str = "trade",
    ) -> Tuple[str, float, str]:
        self.gate_checks += 1
        if stage == "opening":
            self.opening_checks += 1
        code = str(stock.get("code") or "")
        trade_val = float(stock.get("trade_val") or 0.0)
        m_trend = str(stock.get("m_trend") or "neutral")
        w_trend = str(stock.get("w_trend") or "neutral")
        regime = str(day_regime.get("regime") or "neutral")
        key = self._cache_key(
            code, bot_id, side, pct_from_open, bos_ok, m_trend, w_trend, regime, stage=stage
        )

        if key in self.cache:
            self.stats["cache_hits"] += 1
            res = self.cache[key]
            self.stats[f"verdict_{res[0]}"] += 1
            return res

        allowed, mult, reason = evaluate_v2_committee_gate(
            bot_id=bot_id,
            side=side,
            style=style,
            pct_from_open=pct_from_open,
            bos_ok=bos_ok,
            trade_val=trade_val,
            stock=stock,
            day_regime=day_regime,
        )
        if not allowed or mult <= 0:
            res = ("VETO", 0.0, reason)
        elif mult < 0.99:
            res = ("REDUCE", mult, reason)
        else:
            res = ("APPROVE", 1.0, reason)

        self.cache[key] = res
        self.stats[f"verdict_{res[0]}"] += 1
        return res

    def review_opening_pool(
        self,
        run_id: str,
        day: str,
        candidates: List[Dict[str, Any]],
        day_regime: Dict[str, Any],
    ) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, int]]:
        approved_pool: Dict[str, Dict[str, Any]] = {}
        audit = Counter()

        for cand in candidates:
            code = str(cand.get("code") or "")
            gap_pct = float(cand.get("open_gap_pct") or 0.0)
            open_px = float(cand.get("open_px") or 0.0)
            bias = str(cand.get("t1_trend") or cand.get("open_bias") or "neutral").lower()
            side = "short" if bias == "bear" else "long"
            bos_ok = bool(cand.get("open_volume_breakout")) or abs(gap_pct) >= 0.6

            verdict, mult, reason = self.decide(
                run_id=f"{run_id}_{day}_open",
                bot_id="OpeningCommittee",
                style="event_orb",
                stock=cand,
                day_regime=day_regime,
                side=side,
                entry_price=open_px,
                pct_from_open=gap_pct,
                bos_ok=bos_ok,
                stage="opening",
            )
            audit[f"open_{verdict.lower()}"] += 1
            if verdict == "VETO" or mult <= 0:
                continue

            enriched = dict(cand)
            enriched["opening_verdict"] = verdict
            enriched["opening_mult"] = min(float(mult), 1.0)
            enriched["opening_reason"] = reason
            approved_pool[code] = enriched

        return approved_pool, dict(audit)


def build_daily_opening_pools(
    all_days: List[str],
    stocks_by_code: Dict[str, Dict[str, Any]],
    bars_by_code: Dict[str, Dict[str, List[BarTuple]]],
    mtf_by_code: Dict[str, Dict[str, Any]],
    gate: TradeCommitteeGate,
    run_id: str,
    pool_limit: int = 20,
    max_gap_abs_pct: float = 8.5,
) -> Tuple[Dict[str, Dict[str, Dict[str, Any]]], Dict[str, Dict[str, Any]], Dict[str, Any]]:
    close_hist_by_code: Dict[str, List[float]] = defaultdict(list)
    prev_day_vol_by_code: Dict[str, float] = {}
    pools_by_day: Dict[str, Dict[str, Dict[str, Any]]] = {}
    regime_by_day: Dict[str, Dict[str, Any]] = {}
    day_summaries: List[Dict[str, Any]] = []

    for day in all_days:
        scored: List[Dict[str, Any]] = []

        for code, day_map in bars_by_code.items():
            bars = day_map.get(day) or []
            if len(bars) < 2:
                continue
            base = stocks_by_code.get(code, {"code": code})
            open_px = float(bars[0][1])
            if open_px <= 0:
                continue
            if open_px >= MAX_STOCK_PRICE:
                close_hist_by_code[code].append(float(bars[-1][4]))
                prev_day_vol_by_code[code] = sum(b[5] for b in bars)
                continue

            mtf = get_mtf_snapshot_before_day(mtf_by_code.get(code) or {}, day)
            hist = close_hist_by_code[code]
            prev_close = hist[-1] if hist else None
            t1_ma5 = mtf["d_ma5"] if mtf["d_ma5"] is not None else (
                sum(hist[-5:]) / len(hist[-5:]) if hist else open_px
            )
            t1_ma20 = mtf["d_ma20"] if mtf["d_ma20"] is not None else (
                sum(hist[-20:]) / len(hist[-20:]) if hist else open_px
            )
            t1_trend = mtf["d_trend"] if mtf["d_trend"] != "neutral" else trend_from_closes(hist, 5, 20)
            m_trend = mtf["m_trend"]
            w_trend = mtf["w_trend"]

            prev_day_vol = prev_day_vol_by_code.get(code, 0.0)
            day_vol_so_far = sum(b[5] for b in bars)
            open_3_vol = sum(b[5] for b in bars[:3])

            est_trade_val_m = (
                (prev_day_vol * (prev_close or open_px)) / 1e6
                if prev_day_vol > 0
                else float(base.get("trade_val") or 0.0)
            )
            if est_trade_val_m < 5.0:
                close_hist_by_code[code].append(float(bars[-1][4]))
                prev_day_vol_by_code[code] = day_vol_so_far
                continue

            gap_pct = ((open_px - prev_close) / prev_close * 100.0) if prev_close else 0.0
            if prev_close and abs(gap_pct) > max_gap_abs_pct:
                close_hist_by_code[code].append(float(bars[-1][4]))
                prev_day_vol_by_code[code] = day_vol_so_far
                continue

            or_n = min(3, len(bars))
            or_high = max(b[2] for b in bars[:or_n])
            or_low = min(b[3] for b in bars[:or_n])
            or_close = float(bars[or_n - 1][4])
            or_range_pct = ((or_high - or_low) / open_px * 100.0) if open_px > 0 else 0.0
            or_move_pct = ((or_close - open_px) / open_px * 100.0) if open_px > 0 else 0.0

            avg_nbar_vol = (prev_day_vol / max(len(bars), 1)) * float(or_n) if prev_day_vol > 0 else 0.0
            open_vol_ratio = (sum(b[5] for b in bars[:or_n]) / avg_nbar_vol) if avg_nbar_vol > 0 else 1.0
            open_vol_breakout = open_vol_ratio >= 1.4 and or_range_pct >= 0.8

            if t1_trend == "bull" or (t1_trend == "neutral" and or_move_pct >= 0.4):
                open_bias = "bull"
            elif t1_trend == "bear" or (t1_trend == "neutral" and or_move_pct <= -0.4):
                open_bias = "bear"
            else:
                open_bias = "neutral"

            opening_score = score_opening_candidate(
                est_trade_val_m=est_trade_val_m,
                open_vol_ratio=open_vol_ratio,
                or_range_pct=or_range_pct,
                open_vol_breakout=open_vol_breakout,
                m_trend=m_trend,
                w_trend=w_trend,
                t1_trend=t1_trend,
                prev_bar_bear_reject=mtf["prev_bar_bear_reject"],
            )

            cand = {
                "code": code,
                "name": str(base.get("name") or code),
                "trade_val": round(est_trade_val_m, 2),
                "open_px": open_px,
                "prev_close": prev_close,
                "t1_ma5": round(t1_ma5, 2),
                "t1_ma20": round(t1_ma20, 2),
                "t1_trend": t1_trend,
                "w_trend": w_trend,
                "m_trend": m_trend,
                "prev_vol_ratio": mtf["prev_vol_ratio"],
                "prev_bar_bear_reject": mtf["prev_bar_bear_reject"],
                "open_gap_pct": round(gap_pct, 2),
                "or_high": or_high,
                "or_low": or_low,
                "or_range_pct": round(or_range_pct, 2),
                "open_vol_ratio": round(open_vol_ratio, 2),
                "open_volume_breakout": open_vol_breakout,
                "open_bias": open_bias,
                "opening_score": opening_score,
            }
            scored.append(cand)
            close_hist_by_code[code].append(float(bars[-1][4]))
            prev_day_vol_by_code[code] = day_vol_so_far

        scored.sort(key=lambda x: float(x.get("opening_score") or 0.0), reverse=True)
        selected_for_review = scored[:pool_limit]
        regime_info = compute_mtf_regime_allocation(selected_for_review)
        regime_by_day[day] = regime_info

        approved_pool, open_audit = gate.review_opening_pool(run_id, day, selected_for_review, regime_info)
        pools_by_day[day] = approved_pool
        day_summaries.append(
            {
                "day": day,
                "regime": regime_info["regime"],
                "long_quota": regime_info["long_quota"],
                "short_quota": regime_info["short_quota"],
                "scored_count": len(scored),
                "reviewed_count": len(selected_for_review),
                "approved_count": len(approved_pool),
                "audit": open_audit,
            }
        )

    return pools_by_day, regime_by_day, {"pool_limit": pool_limit, "max_gap_abs_pct": max_gap_abs_pct, "days": day_summaries}


def match_bot_signal(
    style: str,
    stock: Dict[str, Any],
    pct_from_open: float,
    counter_pct: float,
    c: float,
    or_high: float,
    or_low: float,
    short_counter_cap: float = 1.8,
    regime: str = "neutral",
) -> Tuple[Optional[str], str]:
    if abs(pct_from_open) >= counter_pct:
        return None, "counter_trend_blocked"

    t1_trend = str(stock.get("t1_trend") or "neutral").lower()
    w_trend = str(stock.get("w_trend") or "neutral").lower()
    m_trend = str(stock.get("m_trend") or "neutral").lower()
    bias = str(stock.get("open_bias") or "neutral").lower()
    range_pct = float(stock.get("or_range_pct") or 0.0)
    open_vol_ratio = float(stock.get("open_vol_ratio") or 1.0)
    prev_reject = bool(stock.get("prev_bar_bear_reject"))

    def _short_allowed(min_drop_pct: float, require_reject: bool = False) -> Tuple[bool, str]:
        if pct_from_open <= -short_counter_cap:
            return False, "short_squeeze_guard"
        if w_trend == "bull" or m_trend == "bull":
            return False, "short_htf_bull_blocked"
        if t1_trend == "bull":
            return False, "short_t1_bull_blocked"
        if require_reject and not prev_reject:
            return False, "short_missing_reject"
        if pct_from_open > min_drop_pct:
            return False, "short_weak_momentum"
        return True, "ok"

    if style == "event_orb":
        if range_pct > 3.6:
            return None, "or_range_too_wide"
        if open_vol_ratio < 1.4:
            return None, "low_open_vol"

        if t1_trend == "bull" and w_trend != "bear" and c > or_high and pct_from_open >= 0.4:
            return "long", "event_orb_long"
        if t1_trend == "bear" and c < or_low:
            ok, reason = _short_allowed(-0.6, require_reject=False)
            if ok:
                return "short", "event_orb_short"
            return None, reason
        if prev_reject and c < or_high and pct_from_open >= 0.3:
            ok, reason = _short_allowed(0.3, require_reject=True)
            if ok and regime != "bull":
                return "short", "failed_breakout_short"
            return None, reason
        return None, "event_orb_wait"

    if style == "fib":
        if range_pct > 4.0:
            return None, "open_range_too_wide"
        if bias == "bull" and t1_trend != "bear" and w_trend != "bear" and 0.3 <= pct_from_open <= 1.3 and c >= or_low:
            return "long", "fib_long"
        if bias == "bear" and t1_trend != "bull" and -1.3 <= pct_from_open <= -0.5 and c <= or_high:
            ok, reason = _short_allowed(-0.5, require_reject=True)
            if ok:
                return "short", "fib_short"
            return None, reason
        return None, "fib_bias_mismatch"

    if c > or_high and pct_from_open >= 0.8 and t1_trend == "bull" and w_trend != "bear":
        return "long", "guard_long"
    if c < or_low and pct_from_open <= -0.8 and t1_trend == "bear" and open_vol_ratio >= 1.2:
        ok, reason = _short_allowed(-0.8, require_reject=True)
        if ok:
            return "short", "guard_short"
        return None, reason
    return None, "guard_wait"


def apply_tick_slippage(price: float, side: str, is_exit_stop: bool, ticks: int) -> float:
    if ticks <= 0:
        return price
    slip = tick_size_for_price(price) * ticks
    if side == "long":
        return max(0.01, price - slip) if is_exit_stop else price + slip
    return price + slip if is_exit_stop else max(0.01, price - slip)


def resolve_exit_price(
    side: str,
    entry_px: float,
    future_bars: List[BarTuple],
    stop_pct: float,
    tp_pct: float,
    stop_slippage_ticks: int = 1,
    trail_trigger_pct: float = 0.0,
    trail_lock_pct: float = 0.0,
) -> float:
    if side == "long":
        sl_px = entry_px * (1.0 - stop_pct / 100.0)
        tp_px = entry_px * (1.0 + tp_pct / 100.0)
        trail_active = False
        trigger_px = entry_px * (1.0 + trail_trigger_pct / 100.0) if trail_trigger_pct > 0 else 0.0
        lock_px = entry_px * (1.0 + trail_lock_pct / 100.0) if trail_trigger_pct > 0 else 0.0

        for _, _, h, l, _, _ in future_bars:
            if trail_trigger_pct > 0 and not trail_active and h >= trigger_px:
                trail_active = True
                sl_px = max(sl_px, lock_px)
            if l <= sl_px:
                return apply_tick_slippage(sl_px, "long", is_exit_stop=True, ticks=stop_slippage_ticks)
            if h >= tp_px:
                return tp_px
    else:
        sl_px = entry_px * (1.0 + stop_pct / 100.0)
        tp_px = entry_px * (1.0 - tp_pct / 100.0)
        trail_active = False
        trigger_px = entry_px * (1.0 - trail_trigger_pct / 100.0) if trail_trigger_pct > 0 else 0.0
        lock_px = entry_px * (1.0 - trail_lock_pct / 100.0) if trail_trigger_pct > 0 else 0.0

        for _, _, h, l, _, _ in future_bars:
            if trail_trigger_pct > 0 and not trail_active and l <= trigger_px:
                trail_active = True
                sl_px = min(sl_px, lock_px)
            if h >= sl_px:
                return apply_tick_slippage(sl_px, "short", is_exit_stop=True, ticks=stop_slippage_ticks)
            if l <= tp_px:
                return tp_px
    return future_bars[-1][4] if future_bars else entry_px


def _calc_trade_pnl(side: str, entry_px: float, exit_px: float, qty: int) -> float:
    try:
        return float(calc_pnl(side, entry_px, exit_px, qty))
    except TypeError:
        return float(calc_pnl(side, entry_px, exit_px, qty, COST_ROUND_TRIP_PCT))


def simulate_bot_on_bars(
    bot_id: str,
    cfg: Dict[str, Any],
    pools_by_day: Dict[str, Dict[str, Dict[str, Any]]],
    regime_by_day: Dict[str, Dict[str, Any]],
    bars_by_code: Dict[str, Dict[str, List[BarTuple]]],
    gate: TradeCommitteeGate,
    run_id: str,
    days_subset: Optional[List[str]] = None,
    stop_slippage_override: Optional[int] = None,
) -> Dict[str, Any]:
    profile = get_bot_profile(bot_id, cfg, stop_slippage_override=stop_slippage_override)
    cash = float(INITIAL_CAPITAL)
    peak = cash
    max_dd_pct = 0.0
    trades: List[Dict[str, Any]] = []
    skip_reasons: Counter[str] = Counter()

    counter_pct = float(cfg.get("counter_trend_pct") or 2.5)
    stop_pct = float(profile["stop_pct"])
    tp_pct = float(profile["tp_pct"])
    trail_trigger_pct = float(profile.get("trail_trigger_pct") or 0.0)
    trail_lock_pct = float(profile.get("trail_lock_pct") or 0.0)
    entry_slippage_ticks = int(profile["entry_slippage_ticks"])
    stop_slippage_ticks = int(profile["stop_slippage_ticks"])
    daily_cap = int(profile["daily_cap"])
    price_cap = min(float(cfg.get("max_price") or MAX_STOCK_PRICE), MAX_STOCK_PRICE)
    min_trade_val = float(profile["min_trade_val"])
    is_60m = str(cfg.get("interval") or "5m") == "60m"
    min_idx = 1 if is_60m else int(profile["min_idx"])
    size_ratio = float(profile["size_ratio"])
    style = str(profile["style"])

    all_days = sorted(days_subset if days_subset is not None else pools_by_day.keys())
    for day in all_days:
        day_pool = pools_by_day.get(day) or {}
        if not day_pool:
            skip_reasons["empty_opening_pool"] += 1
            continue

        day_regime = regime_by_day.get(day) or {
            "regime": "neutral",
            "long_quota": 0.4,
            "short_quota": 0.6,
            "long_mult": 0.5,
            "short_mult": 0.85,
        }
        day_trades = 0
        reserved_notional = 0.0
        max_day_notional = cash * 0.60

        for code, stock in day_pool.items():
            bars = (bars_by_code.get(code) or {}).get(day) or []
            if len(bars) < min_idx + 2:
                continue
            if float(stock.get("trade_val") or 0.0) < min_trade_val:
                skip_reasons["low_trade_val"] += 1
                continue
            open_px = float(stock.get("open_px") or bars[0][1])
            if open_px <= 0 or open_px >= price_cap:
                skip_reasons["price_cap"] += 1
                continue
            or_high = float(stock.get("or_high") or max(b[2] for b in bars[:3]))
            or_low = float(stock.get("or_low") or min(b[3] for b in bars[:3]))
            opening_mult = min(float(stock.get("opening_mult") or 1.0), 1.0)

            entered = False
            for idx in range(min_idx, len(bars) - 1):
                if day_trades >= daily_cap:
                    skip_reasons["daily_trade_cap"] += 1
                    break
                hhmm, _, _, _, c, _ = bars[idx]
                if not is_60m:
                    if hhmm < "09:15" or hhmm > "12:45":
                        continue
                    if style == "event_orb" and hhmm > "10:15":
                        continue
                pct_from_open = (c - open_px) / open_px * 100.0
                bos_ok = idx >= 6
                short_cap = float(cfg.get("short_counter_cap") or 1.8)
                side, reason = match_bot_signal(
                    style,
                    stock,
                    pct_from_open,
                    counter_pct,
                    c,
                    or_high,
                    or_low,
                    short_counter_cap=short_cap,
                    regime=str(day_regime.get("regime") or "neutral"),
                )
                if not side:
                    skip_reasons[reason] += 1
                    continue
                if bool(cfg.get("long_only")) and side == "short":
                    skip_reasons["long_only_short_blocked"] += 1
                    continue

                verdict, size_mult, gate_reason = gate.decide(
                    run_id, bot_id, style, stock, day_regime, side, c, pct_from_open, bos_ok, stage="trade"
                )
                if verdict == "VETO" or size_mult <= 0:
                    skip_reasons[gate_reason] += 1
                    continue

                effective_mult = min(float(size_mult) * opening_mult, 1.0)
                avail_cash = max(0.0, min(cash, max_day_notional - reserved_notional))
                entry_exec_px = apply_tick_slippage(c, side, is_exit_stop=False, ticks=entry_slippage_ticks)
                lot_cost = max(entry_exec_px, 1.0) * LOT_SIZE
                lots = int((avail_cash * size_ratio * effective_mult) // lot_cost)
                qty = lots * LOT_SIZE
                if lots < 1:
                    skip_reasons["insufficient_budget"] += 1
                    continue

                reserved_notional += entry_exec_px * qty
                exit_px = resolve_exit_price(
                    side,
                    entry_exec_px,
                    bars[idx + 1 :],
                    stop_pct,
                    tp_pct,
                    stop_slippage_ticks=stop_slippage_ticks,
                    trail_trigger_pct=trail_trigger_pct,
                    trail_lock_pct=trail_lock_pct,
                )
                pnl = _calc_trade_pnl(side, entry_exec_px, exit_px, qty)
                cash += pnl
                day_trades += 1
                entered = True
                peak = max(peak, cash)
                dd = (peak - cash) / peak * 100.0 if peak > 0 else 0.0
                max_dd_pct = max(max_dd_pct, dd)
                trades.append({"day": day, "code": code, "side": side, "lots": lots, "qty": qty, "pnl": pnl})
                break
            if entered and day_trades >= daily_cap:
                break

    def _side_stats(side_name: str) -> Dict[str, Any]:
        sub = [t for t in trades if t["side"] == side_name]
        if not sub:
            return {"trades": 0, "win_rate": 0.0, "pnl": 0.0, "pf": None}
        w = sum(1 for t in sub if t["pnl"] > 0)
        gw = sum(t["pnl"] for t in sub if t["pnl"] > 0)
        gl = abs(sum(t["pnl"] for t in sub if t["pnl"] < 0))
        return {
            "trades": len(sub),
            "win_rate": round(w / len(sub) * 100.0, 1),
            "pnl": round(sum(t["pnl"] for t in sub), 2),
            "pf": round(gw / gl, 2) if gl > 0 else None,
        }

    wins = sum(1 for t in trades if t["pnl"] > 0)
    gross_win = sum(t["pnl"] for t in trades if t["pnl"] > 0)
    gross_loss = abs(sum(t["pnl"] for t in trades if t["pnl"] < 0))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else None
    total_pnl = round(cash - INITIAL_CAPITAL, 2)

    return {
        "bot_id": bot_id,
        "label": cfg.get("label") or bot_id,
        "style": style,
        "lot_size": LOT_SIZE,
        "max_price": price_cap,
        "stop_pct": stop_pct,
        "tp_pct": tp_pct,
        "trail_trigger_pct": trail_trigger_pct,
        "trail_lock_pct": trail_lock_pct,
        "stop_slippage_ticks": stop_slippage_ticks,
        "max_position_mult": 1.0,
        "days_tested": len(all_days),
        "total_trades": len(trades),
        "win_rate": round(wins / len(trades) * 100.0, 1) if trades else 0.0,
        "total_pnl": total_pnl,
        "return_pct": round(total_pnl / INITIAL_CAPITAL * 100.0, 2),
        "profit_factor": pf,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "side_breakdown": {"long": _side_stats("long"), "short": _side_stats("short")},
        "skip_reasons": dict(skip_reasons),
    }


def build_rolling_windows(all_days: List[str], window_days: int = 10, step_days: int = 5) -> List[Dict[str, Any]]:
    if not all_days:
        return []
    if len(all_days) <= window_days:
        return [{"name": f"w0_{all_days[0]}_{all_days[-1]}", "days": all_days}]
    windows: List[Dict[str, Any]] = []
    idx = 0
    w_id = 0
    while idx < len(all_days):
        chunk = all_days[idx : idx + window_days]
        if len(chunk) < max(3, window_days // 2):
            break
        windows.append({"name": f"w{w_id}_{chunk[0]}_{chunk[-1]}", "days": chunk})
        if idx + window_days >= len(all_days):
            break
        idx += max(1, step_days)
        w_id += 1
    return windows


def run_slice_evaluation(
    slice_name: str,
    stocks_slice: List[Dict[str, Any]],
    bars_by_code: Dict[str, Dict[str, List[BarTuple]]],
    mtf_by_code: Dict[str, Dict[str, Any]],
    committee_mode: str,
    pool_limit: int,
    max_evals: int,
    run_id: str,
    window_days: int,
    step_days: int,
) -> Dict[str, Any]:
    stocks_by_code = {str(s.get("code")): s for s in stocks_slice if s.get("code")}
    sub_bars = {c: bars_by_code[c] for c in stocks_by_code if c in bars_by_code}
    all_days = sorted({d for m in sub_bars.values() for d in m.keys()})

    gate = TradeCommitteeGate(mode=committee_mode, max_evals=max_evals)
    pools_by_day, regime_by_day, pool_meta = build_daily_opening_pools(
        all_days=all_days,
        stocks_by_code=stocks_by_code,
        bars_by_code=sub_bars,
        mtf_by_code=mtf_by_code,
        gate=gate,
        run_id=f"{run_id}_{slice_name}",
        pool_limit=pool_limit,
    )
    leaderboard = [
        simulate_bot_on_bars(bot_id, cfg, pools_by_day, regime_by_day, sub_bars, gate, run_id)
        for bot_id, cfg in BOT_CONFIGS.items()
    ]
    windows = build_rolling_windows(all_days, window_days=window_days, step_days=step_days)
    rolling_results = [
        {
            "window": w["name"],
            "days_count": len(w["days"]),
            "bots": [
                {
                    "bot_id": r["bot_id"],
                    "trades": r["total_trades"],
                    "win_rate": r["win_rate"],
                    "pf": r["profit_factor"],
                    "max_drawdown_pct": r["max_drawdown_pct"],
                    "total_pnl": r["total_pnl"],
                }
                for r in (
                    simulate_bot_on_bars(bot_id, cfg, pools_by_day, regime_by_day, sub_bars, gate, run_id, days_subset=w["days"])
                    for bot_id, cfg in BOT_CONFIGS.items()
                )
            ],
        }
        for w in windows
    ]
    regime_counts = Counter(v.get("regime", "neutral") for v in regime_by_day.values())
    return {
        "slice": slice_name,
        "symbols_count": len(stocks_by_code),
        "days_count": len(all_days),
        "leaderboard": leaderboard,
        "rolling_windows": rolling_results,
        "mtf_regime_counts": dict(regime_counts),
        "opening_pool_days": pool_meta["days"],
        "committee_stats": dict(gate.stats),
        "_pools_by_day": pools_by_day,
        "_regime_by_day": regime_by_day,
        "_sub_bars": sub_bars,
        "_all_days": all_days,
    }


def _eligible_stock(s: Dict[str, Any]) -> bool:
    if not s.get("code"):
        return False
    px = float(s.get("close") or s.get("price") or s.get("last_price") or 0.0)
    if px >= MAX_STOCK_PRICE:
        return False
    trade_val = float(s.get("trade_val") or 0.0)
    if trade_val > 0 and trade_val < 5.0:
        return False
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description="M/W/D 多週期價量篩選與動態多空配額回測 v2（整張 1,000 股 · <1000元）")
    parser.add_argument("--committee-mode", choices=["rule", "hybrid", "llm"], default="hybrid")
    parser.add_argument("--limit-symbols", type=int, default=80)
    parser.add_argument("--pool-limit", type=int, default=30)
    parser.add_argument("--counter-trend-pct", type=float, default=None, help="覆寫各 Bot 的 counter_trend_pct（預設沿用 BOT_CONFIGS 的 2.5）")
    parser.add_argument("--short-counter-cap", type=float, default=1.8, help="做空跌幅/逆勢上限（預設 1.8%，避免追空反彈）")
    parser.add_argument("--long-only-bots", type=str, default="bot_a,bot_b", help="指定僅做多的 Bot ID（逗號分隔，例如 bot_a,bot_b；留空則全部多空皆可）")
    parser.add_argument("--interval", choices=["5m", "15m", "60m"], default="5m", help="K 線週期（預設 5m；60m 可搭配 1y/2y 看多空循環）")
    parser.add_argument("--range-5m", choices=["1mo", "60d", "6mo", "1y", "2y"], default="60d", help="Yahoo K 線抓取區間（5m 上限 60d，60m 可用 1y/2y）")
    parser.add_argument("--max-evals", type=int, default=60)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--window-days", type=int, default=10)
    parser.add_argument("--step-days", type=int, default=5)
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--out-path", type=str, default=str(OUT_PATH), help="輸出報表 JSON 路徑（預設 docs/data/backtest_report.json）")
    parser.add_argument("--skip-matrix", action="store_true")
    args = parser.parse_args()

    payload = load_json(DATA_PATH, {})
    stocks = payload.get("stocks") if isinstance(payload, dict) else []
    if not isinstance(stocks, list):
        stocks = []

    # 修正：切片前先排除高價股與低流動性標的，避免浪費有效樣本數
    long_only_set = {x.strip().lower() for x in (args.long_only_bots or "").split(",") if x.strip()}
    for _bid, _cfg in BOT_CONFIGS.items():
        if args.counter_trend_pct is not None:
            _cfg["counter_trend_pct"] = float(args.counter_trend_pct)
        _cfg["short_counter_cap"] = float(args.short_counter_cap)
        _cfg["long_only"] = (_bid.lower() in long_only_set)
        _cfg["interval"] = args.interval

    eligible = [s for s in stocks if _eligible_stock(s)]
    selected = eligible[args.offset : args.offset + args.limit_symbols]
    codes = [str(s.get("code")) for s in selected if s.get("code")]
    use_cache = not args.no_cache
    bars_by_code = {code: fetch_intraday_5m(code, use_cache=use_cache, range_str=args.range_5m, interval_str=args.interval) for code in codes}
    mtf_by_code = {code: fetch_mtf_context(code, use_cache=use_cache) for code in codes}

    now_tw = datetime.now(TZ_TW)
    run_id = f"bt_{now_tw.strftime('%Y%m%d_%H%M')}"
    mid = max(1, len(selected) // 2)
    slices_spec = [("full", selected)]
    if len(selected) >= 6:
        slices_spec.append(("first_half", selected[:mid]))
        slices_spec.append(("second_half", selected[mid:]))

    slice_outputs = {
        name: run_slice_evaluation(
            name, s_list, bars_by_code, mtf_by_code, args.committee_mode,
            args.pool_limit, args.max_evals, run_id, args.window_days, args.step_days
        )
        for name, s_list in slices_spec
    }
    primary = slice_outputs["full"]

    friction_matrix: List[Dict[str, Any]] = []
    if not args.skip_matrix:
        gate_dummy = TradeCommitteeGate(mode="rule", max_evals=0)
        for ticks in (0, 1, 2):
            rows = [
                simulate_bot_on_bars(
                    bot_id, cfg, primary["_pools_by_day"], primary["_regime_by_day"],
                    primary["_sub_bars"], gate_dummy, run_id,
                    days_subset=primary["_all_days"], stop_slippage_override=ticks
                )
                for bot_id, cfg in BOT_CONFIGS.items()
            ]
            friction_matrix.append({
                "stop_slippage_ticks": ticks,
                "bots": [
                    {
                        "bot_id": r["bot_id"],
                        "trades": r["total_trades"],
                        "win_rate": r["win_rate"],
                        "pf": r["profit_factor"],
                        "max_drawdown_pct": r["max_drawdown_pct"],
                        "total_pnl": r["total_pnl"],
                    }
                    for r in rows
                ],
            })

    clean_slices = {k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")} for k, v in slice_outputs.items()}
    report = {
        "generated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "cost_round_trip_pct": float(COST_ROUND_TRIP_PCT),
        "lot_size": LOT_SIZE,
        "max_stock_price": MAX_STOCK_PRICE,
        "symbols_count": len(codes),
        "eligible_before_slice": len(eligible),
        "offset": args.offset,
        "pool_mode": f"mtf_d_w_m_volume_dynamic_quota_v2_{args.interval}_{args.range_5m}_lot_1000_sub_1000",
        "committee_gated": True,
        "committee_mode": args.committee_mode,
        "mtf_regime": {
            "counts": primary["mtf_regime_counts"],
            "latest_day": primary["opening_pool_days"][-1] if primary["opening_pool_days"] else None,
        },
        "leaderboard": primary["leaderboard"],
        "cross_validation": {
            "window_days": args.window_days,
            "step_days": args.step_days,
            "cache_enabled": use_cache,
            "slices": clean_slices,
            "rolling_windows": primary["rolling_windows"],
            "friction_matrix": friction_matrix,
        },
    }
    save_json(Path(args.out_path), report)
    print(f"回測完成 (v2 Bot-A 事件共振 · 整張 1000 股 · <1000元 · {len(codes)} 檔)：{[(r['bot_id'], r['total_trades'], r['win_rate'], r['total_pnl']) for r in primary['leaderboard']]}")


if __name__ == "__main__":
    main()
