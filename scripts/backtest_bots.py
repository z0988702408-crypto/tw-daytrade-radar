from __future__ import annotations

import argparse
import hashlib
import json
import os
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

from multi_paper_bots import (  # type: ignore
    BOT_CONFIGS,
    COST_ROUND_TRIP_PCT,
    INITIAL_CAPITAL,
    calc_pnl,
)

try:
    from committee_engine import CommitteeEngine  # type: ignore
    from schemas import BotProposal  # type: ignore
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


def to_yf_symbol(code: str) -> str:
    code = code.strip()
    if code.endswith(".TW") or code.endswith(".TWO"):
        return code
    return f"{code}.TW"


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
) -> Dict[str, List[BarTuple]]:
    """回傳 {day: [(hhmm, open, high, low, close, volume), ...]}，支援本地快取合併。"""
    cache_file = CACHE_DIR / f"{code}.json"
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
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=5m&range=1mo"
    fetched_days: Dict[str, List[BarTuple]] = defaultdict(list)
    try:
        r = requests.get(url, headers=HEADERS, timeout=12)
        res = r.json()["chart"]["result"][0]
        ts = res.get("timestamp", [])
        q = res["indicators"]["quote"][0]
        opens = q.get("open", [])
        highs = q.get("high", [])
        lows = q.get("low", [])
        closes = q.get("close", [])
        vols = q.get("volume", [])
        for t, o, h, l, c, v in zip(ts, opens, highs, lows, closes, vols):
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
    if "bot_a" in bid or "bos" in bid:
        base = {
            "style": "bos",
            "stop_pct": 2.0,
            "tp_pct": 3.6,
            "entry_slippage_ticks": 0,
            "stop_slippage_ticks": 1,
            "trail_trigger_pct": 0.0,
            "trail_lock_pct": 0.0,
            "daily_cap": min(int(cfg.get("daily_trade_cap") or 2), 2),
            "min_trade_val": float(cfg.get("min_trade_val") or 8.0),
            "min_idx": int(cfg.get("min_idx") or 8),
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
        self.llm_configured = bool(
            os.getenv("LLM_API_KEY", "").strip()
            and os.getenv("LLM_BASE_URL", "").strip()
            and os.getenv("LLM_MODEL", "").strip()
        )

    def _cache_key(
        self,
        code: str,
        bot_id: str,
        side: str,
        pct_from_open: float,
        bos_ok: bool,
        stage: str = "trade",
    ) -> str:
        bucket = round(pct_from_open * 2) / 2.0
        raw = f"{stage}|{code}|{bot_id}|{side}|{bucket}|{bos_ok}|{self.mode}"
        return hashlib.md5(raw.encode("utf-8")).hexdigest()

    def _rule_verdict(
        self, bot_id: str, side: str, pct_from_open: float, bos_ok: bool, trade_val: float
    ) -> Tuple[str, float, str]:
        if trade_val < 5.0:
            return "VETO", 0.0, "流動性不足"
        if "bot_c" in bot_id.lower() and side == "short" and pct_from_open > -0.8:
            return "VETO", 0.0, "保守組防軋空攔截"
        if side == "long" and not bos_ok and pct_from_open < 0.8:
            return "VETO", 0.0, "做多缺 15m BOS 確認"
        if side == "short" and pct_from_open > -0.5:
            return "VETO", 0.0, "做空動能不足"
        if not bos_ok:
            return "REDUCE", 0.5, "結構未完全確認，減碼 0.5x"
        return "APPROVE", 1.0, "通過委員會審查"

    def _extract_verdict(self, decision: Any) -> Tuple[str, float, str]:
        verdict = ""
        if hasattr(decision, "cro_decision") and getattr(decision.cro_decision, "verdict", None):
            verdict = str(decision.cro_decision.verdict).upper()
        elif hasattr(decision, "verdict"):
            verdict = str(decision.verdict).upper()
        elif isinstance(decision, dict):
            verdict = str(
                decision.get("cro_decision", {}).get("verdict") or decision.get("verdict") or ""
            ).upper()

        if "VETO" in verdict or "REJECT" in verdict:
            return "VETO", 0.0, f"LLM:{verdict}"
        if "REDUCE" in verdict or "HALF" in verdict or "0.5" in verdict:
            return "REDUCE", 0.5, f"LLM:{verdict}"
        return "APPROVE", 1.0, f"LLM:{verdict or 'APPROVE'}"

    def decide(
        self,
        run_id: str,
        bot_id: str,
        stock: Dict[str, Any],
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
        key = self._cache_key(code, bot_id, side, pct_from_open, bos_ok, stage=stage)

        if key in self.cache:
            self.stats["cache_hits"] += 1
            res = self.cache[key]
            self.stats[f"verdict_{res[0]}"] += 1
            return res

        rule_v, rule_mult, rule_reason = self._rule_verdict(
            bot_id, side, pct_from_open, bos_ok, trade_val
        )

        if self.mode == "rule" or self.engine is None or BotProposal is None:
            self.stats["rule_only"] += 1
            res = (rule_v, rule_mult, rule_reason)
        elif self.mode == "hybrid" and rule_v == "VETO":
            self.stats["rule_veto_short_circuit"] += 1
            res = (rule_v, rule_mult, rule_reason)
        elif self.eval_count >= self.max_evals:
            self.stats["fallback_rule_cap"] += 1
            res = (rule_v, rule_mult, f"達評估上限改用規則:{rule_reason}")
        else:
            self.eval_count += 1
            try:
                proposal = BotProposal(
                    bot_id=bot_id,
                    symbol=code,
                    name=str(stock.get("name") or ""),
                    direction="LONG" if side == "long" else "SHORT",
                    entry_ref=float(entry_price),
                    cost_pct=float(COST_ROUND_TRIP_PCT),
                    fib_0618_dist_pct=0.0,
                    ma5=float(stock.get("t1_ma5") or entry_price),
                    ma20=float(stock.get("t1_ma20") or entry_price),
                    volume_ratio=float(stock.get("open_vol_ratio") or 1.0),
                    bos_confirmed=bool(bos_ok),
                    target_1272=float(entry_price * 1.03),
                    liquidity_ok=trade_val >= 5.0,
                    flags=[f"backtest_{stage}_gate", "t1_trend_filtered"],
                )
                decision = self.engine.evaluate_group(run_id, [proposal])
                v, mult, reason = self._extract_verdict(decision)
                self.stats["engine_evals"] += 1
                res = (v, mult, reason)
            except Exception as e:
                self.stats["llm_errors"] += 1
                res = (rule_v, rule_mult, f"LLM例外改用規則({e}):{rule_reason}")

        self.cache[key] = res
        self.stats[f"verdict_{res[0]}"] += 1
        return res

    def review_opening_pool(
        self,
        run_id: str,
        day: str,
        candidates: List[Dict[str, Any]],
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
                stock=cand,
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
    gate: TradeCommitteeGate,
    run_id: str,
    pool_limit: int = 20,
    max_gap_abs_pct: float = 8.5,
) -> Tuple[Dict[str, Dict[str, Dict[str, Any]]], Dict[str, Any]]:
    """結合 T-1 日線趨勢（MA5/MA20）與當日開盤前 3 根 5m 特徵，無前視偏差。"""
    close_hist_by_code: Dict[str, List[float]] = defaultdict(list)
    prev_day_vol_by_code: Dict[str, float] = {}
    pools_by_day: Dict[str, Dict[str, Dict[str, Any]]] = {}
    day_summaries: List[Dict[str, Any]] = []

    for day in all_days:
        scored: List[Dict[str, Any]] = []

        for code, day_map in bars_by_code.items():
            bars = day_map.get(day) or []
            if len(bars) < 4:
                continue
            base = stocks_by_code.get(code, {"code": code})
            open_px = float(bars[0][1])
            if open_px <= 0:
                continue

            hist = close_hist_by_code[code]
            prev_close = hist[-1] if hist else None
            t1_ma5 = sum(hist[-5:]) / len(hist[-5:]) if hist else open_px
            t1_ma20 = sum(hist[-20:]) / len(hist[-20:]) if hist else open_px

            if prev_close is not None:
                if prev_close > t1_ma5 and t1_ma5 >= t1_ma20:
                    t1_trend = "bull"
                elif prev_close < t1_ma5 and t1_ma5 <= t1_ma20:
                    t1_trend = "bear"
                else:
                    t1_trend = "neutral"
            else:
                t1_trend = "neutral"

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

            or_high = max(b[2] for b in bars[:3])
            or_low = min(b[3] for b in bars[:3])
            or_close = float(bars[2][4])
            or_range_pct = ((or_high - or_low) / open_px * 100.0) if open_px > 0 else 0.0
            or_move_pct = ((or_close - open_px) / open_px * 100.0) if open_px > 0 else 0.0

            avg_3bar_vol = (prev_day_vol / max(len(bars), 1)) * 3.0 if prev_day_vol > 0 else 0.0
            open_vol_ratio = (open_3_vol / avg_3bar_vol) if avg_3bar_vol > 0 else 1.0
            open_vol_breakout = open_vol_ratio >= 1.4 and or_range_pct >= 0.8

            if t1_trend == "bull" or (t1_trend == "neutral" and or_move_pct >= 0.4):
                open_bias = "bull"
            elif t1_trend == "bear" or (t1_trend == "neutral" and or_move_pct <= -0.4):
                open_bias = "bear"
            else:
                open_bias = "neutral"

            trend_bonus = 12.0 if t1_trend in ("bull", "bear") else 0.0
            opening_score = (
                min(est_trade_val_m, 200.0) * 0.25
                + min(open_vol_ratio, 5.0) * 8.0
                + min(or_range_pct, 5.0) * 5.0
                + (15.0 if open_vol_breakout else 0.0)
                + trend_bonus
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
                "open_gap_pct": round(gap_pct, 2),
                "or_high": or_high,
                "or_low": or_low,
                "or_range_pct": round(or_range_pct, 2),
                "open_vol_ratio": round(open_vol_ratio, 2),
                "open_volume_breakout": open_vol_breakout,
                "open_bias": open_bias,
                "opening_score": round(opening_score, 2),
            }
            scored.append(cand)
            close_hist_by_code[code].append(float(bars[-1][4]))
            prev_day_vol_by_code[code] = day_vol_so_far

        scored.sort(key=lambda x: float(x.get("opening_score") or 0.0), reverse=True)
        selected_for_review = scored[:pool_limit]
        approved_pool, open_audit = gate.review_opening_pool(run_id, day, selected_for_review)
        pools_by_day[day] = approved_pool
        day_summaries.append(
            {
                "day": day,
                "scored_count": len(scored),
                "reviewed_count": len(selected_for_review),
                "approved_count": len(approved_pool),
                "audit": open_audit,
            }
        )

    meta = {
        "pool_limit": pool_limit,
        "max_gap_abs_pct": max_gap_abs_pct,
        "days": day_summaries,
    }
    return pools_by_day, meta


def match_bot_signal(
    style: str,
    stock: Dict[str, Any],
    pct_from_open: float,
    counter_pct: float,
    c: float,
    or_high: float,
    or_low: float,
) -> Tuple[Optional[str], str]:
    if abs(pct_from_open) >= counter_pct:
        return None, "counter_trend_blocked"

    t1_trend = str(stock.get("t1_trend") or "neutral").lower()
    bias = str(stock.get("open_bias") or "neutral").lower()
    range_pct = float(stock.get("or_range_pct") or 0.0)

    if style == "bos":
        if c > or_high and pct_from_open >= 0.8 and t1_trend != "bear":
            return "long", "bos_long"
        if c < or_low and pct_from_open <= -0.8 and t1_trend != "bull":
            return "short", "bos_short"
        return None, "bos_wait"

    if style == "fib":
        if range_pct > 4.5:
            return None, "open_range_too_wide"
        if bias == "bull" and t1_trend != "bear" and 0.3 <= pct_from_open <= 1.3 and c >= or_low:
            return "long", "fib_long"
        if bias == "bear" and t1_trend != "bull" and -1.3 <= pct_from_open <= -0.3 and c <= or_high:
            return "short", "fib_short"
        return None, "fib_bias_mismatch"

    if c > or_high and pct_from_open >= 0.8 and t1_trend == "bull":
        return "long", "guard_long"
    if c < or_low and pct_from_open <= -0.8 and t1_trend == "bear":
        return "short", "guard_short"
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
    """同根 K 棒同時觸及停利與停損時，保守優先結算停損。"""
    if side == "long":
        sl_px = entry_px * (1.0 - stop_pct / 100.0)
        tp_px = entry_px * (1.0 + tp_pct / 100.0)
        trigger_px = entry_px * (1.0 + trail_trigger_pct / 100.0) if trail_trigger_pct > 0 else None
        lock_px = entry_px * (1.0 + trail_lock_pct / 100.0)
        trailing_active = False

        for _, _, h, l, _, _ in future_bars:
            if trigger_px is not None and h >= trigger_px:
                trailing_active = True
                sl_px = max(sl_px, lock_px)
            if l <= sl_px:
                return apply_tick_slippage(sl_px, "long", is_exit_stop=True, ticks=stop_slippage_ticks)
            if h >= tp_px:
                return tp_px
            if trailing_active and l <= lock_px:
                return apply_tick_slippage(lock_px, "long", is_exit_stop=True, ticks=1)
    else:
        sl_px = entry_px * (1.0 + stop_pct / 100.0)
        tp_px = entry_px * (1.0 - tp_pct / 100.0)
        trigger_px = entry_px * (1.0 - trail_trigger_pct / 100.0) if trail_trigger_pct > 0 else None
        lock_px = entry_px * (1.0 - trail_lock_pct / 100.0)
        trailing_active = False

        for _, _, h, l, _, _ in future_bars:
            if trigger_px is not None and l <= trigger_px:
                trailing_active = True
                sl_px = min(sl_px, lock_px)
            if h >= sl_px:
                return apply_tick_slippage(sl_px, "short", is_exit_stop=True, ticks=stop_slippage_ticks)
            if l <= tp_px:
                return tp_px
            if trailing_active and h >= lock_px:
                return apply_tick_slippage(lock_px, "short", is_exit_stop=True, ticks=1)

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
    entry_slippage_ticks = int(profile["entry_slippage_ticks"])
    stop_slippage_ticks = int(profile["stop_slippage_ticks"])
    trail_trigger_pct = float(profile.get("trail_trigger_pct") or 0.0)
    trail_lock_pct = float(profile.get("trail_lock_pct") or 0.0)
    daily_cap = int(profile["daily_cap"])
    price_cap = float(cfg.get("max_price") or 999999.0)
    min_trade_val = float(profile["min_trade_val"])
    min_idx = int(profile["min_idx"])
    size_ratio = float(profile["size_ratio"])
    style = str(profile["style"])

    all_days = sorted(days_subset if days_subset is not None else pools_by_day.keys())
    for day in all_days:
        day_pool = pools_by_day.get(day) or {}
        if not day_pool:
            skip_reasons["empty_opening_pool"] += 1
            continue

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
            if open_px <= 0 or open_px > price_cap:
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
                if hhmm < "09:15" or hhmm > "12:45":
                    continue
                pct_from_open = (c - open_px) / open_px * 100.0
                bos_ok = idx >= 6
                side, reason = match_bot_signal(
                    style, stock, pct_from_open, counter_pct, c, or_high, or_low
                )
                if not side:
                    skip_reasons[reason] += 1
                    continue

                if style == "bos" and not bool(stock.get("open_volume_breakout")):
                    skip_reasons["bos_no_open_volume_breakout"] += 1
                    continue

                verdict, size_mult, gate_reason = gate.decide(
                    run_id, bot_id, stock, side, c, pct_from_open, bos_ok, stage="trade"
                )
                if verdict == "VETO" or size_mult <= 0:
                    skip_reasons["committee_veto"] += 1
                    continue

                effective_mult = min(float(size_mult) * opening_mult, 1.0)
                avail_cash = max(0.0, min(cash, max_day_notional - reserved_notional))
                entry_exec_px = apply_tick_slippage(
                    c, side, is_exit_stop=False, ticks=entry_slippage_ticks
                )
                qty = int((avail_cash * size_ratio * effective_mult) // max(entry_exec_px, 1.0))
                if qty < 1:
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
                trades.append({"day": day, "code": code, "side": side, "pnl": pnl})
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
        "stop_pct": stop_pct,
        "tp_pct": tp_pct,
        "stop_slippage_ticks": stop_slippage_ticks,
        "max_position_mult": 1.0,
        "days_tested": len(all_days),
        "total_trades": len(trades),
        "win_rate": round(wins / len(trades) * 100.0, 1) if trades else 0.0,
        "total_pnl": total_pnl,
        "return_pct": round(total_pnl / INITIAL_CAPITAL * 100.0, 2),
        "profit_factor": pf,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "side_breakdown": {
            "long": _side_stats("long"),
            "short": _side_stats("short"),
        },
        "skip_reasons": dict(skip_reasons),
    }


def build_rolling_windows(
    all_days: List[str], window_days: int = 10, step_days: int = 5
) -> List[Dict[str, Any]]:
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
    pools_by_day, pool_meta = build_daily_opening_pools(
        all_days=all_days,
        stocks_by_code=stocks_by_code,
        bars_by_code=sub_bars,
        gate=gate,
        run_id=f"{run_id}_{slice_name}",
        pool_limit=pool_limit,
    )

    leaderboard = [
        simulate_bot_on_bars(bot_id, cfg, pools_by_day, sub_bars, gate, run_id)
        for bot_id, cfg in BOT_CONFIGS.items()
    ]

    windows = build_rolling_windows(all_days, window_days=window_days, step_days=step_days)
    rolling_results: List[Dict[str, Any]] = []
    for w in windows:
        w_bots = [
            {
                "bot_id": r["bot_id"],
                "trades": r["total_trades"],
                "win_rate": r["win_rate"],
                "pf": r["profit_factor"],
                "max_drawdown_pct": r["max_drawdown_pct"],
                "total_pnl": r["total_pnl"],
            }
            for r in (
                simulate_bot_on_bars(
                    bot_id, cfg, pools_by_day, sub_bars, gate, run_id, days_subset=w["days"]
                )
                for bot_id, cfg in BOT_CONFIGS.items()
            )
        ]
        rolling_results.append({"window": w["name"], "days_count": len(w["days"]), "bots": w_bots})

    return {
        "slice": slice_name,
        "symbols_count": len(stocks_by_code),
        "days_count": len(all_days),
        "leaderboard": leaderboard,
        "rolling_windows": rolling_results,
        "opening_pool_days": pool_meta["days"],
        "committee_stats": dict(gate.stats),
        "_pools_by_day": pools_by_day,
        "_sub_bars": sub_bars,
        "_all_days": all_days,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="多切片、滾動視窗與摩擦矩陣之多機器人回測")
    parser.add_argument("--committee-mode", choices=["rule", "hybrid", "llm"], default="hybrid")
    parser.add_argument("--limit-symbols", type=int, default=40)
    parser.add_argument("--pool-limit", type=int, default=20)
    parser.add_argument("--max-evals", type=int, default=60)
    parser.add_argument("--offset", type=int, default=0)
    parser.add_argument("--window-days", type=int, default=10)
    parser.add_argument("--step-days", type=int, default=5)
    parser.add_argument("--no-cache", action="store_true")
    parser.add_argument("--run-matrix", action="store_true")
    args = parser.parse_args()

    payload = load_json(DATA_PATH, {})
    stocks = payload.get("stocks") if isinstance(payload, dict) else []
    if not isinstance(stocks, list):
        stocks = []

    selected = stocks[args.offset : args.offset + args.limit_symbols]
    codes = [str(s.get("code")) for s in selected if s.get("code")]
    bars_by_code = {code: fetch_intraday_5m(code, use_cache=not args.no_cache) for code in codes}

    now_tw = datetime.now(TZ_TW)
    run_id = f"bt_{now_tw.strftime('%Y%m%d_%H%M')}"

    mid = max(1, len(selected) // 2)
    slices_spec = [("full", selected)]
    if len(selected) >= 6:
        slices_spec.append(("first_half", selected[:mid]))
        slices_spec.append(("second_half", selected[mid:]))

    slice_outputs: Dict[str, Dict[str, Any]] = {}
    for name, s_list in slices_spec:
        slice_outputs[name] = run_slice_evaluation(
            slice_name=name,
            stocks_slice=s_list,
            bars_by_code=bars_by_code,
            committee_mode=args.committee_mode,
            pool_limit=args.pool_limit,
            max_evals=args.max_evals,
            run_id=run_id,
            window_days=args.window_days,
            step_days=args.step_days,
        )

    primary = slice_outputs["full"]
    leaderboard = primary["leaderboard"]

    friction_matrix: List[Dict[str, Any]] = []
    if args.run_matrix:
        gate_dummy = TradeCommitteeGate(mode="rule", max_evals=0)
        for ticks in (0, 1, 2):
            rows = [
                simulate_bot_on_bars(
                    bot_id,
                    cfg,
                    primary["_pools_by_day"],
                    primary["_sub_bars"],
                    gate_dummy,
                    run_id,
                    days_subset=primary["_all_days"],
                    stop_slippage_override=ticks,
                )
                for bot_id, cfg in BOT_CONFIGS.items()
            ]
            friction_matrix.append(
                {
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
                }
            )

    clean_slices = {
        k: {kk: vv for kk, vv in v.items() if not kk.startswith("_")}
        for k, v in slice_outputs.items()
    }

    report = {
        "generated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "cost_round_trip_pct": float(COST_ROUND_TRIP_PCT),
        "symbols_count": len(codes),
        "offset": args.offset,
        "pool_mode": "t1_trend_opening_1tick_slippage_cross_val",
        "committee_gated": True,
        "committee_mode": args.committee_mode,
        "leaderboard": leaderboard,
        "cross_validation": {
            "window_days": args.window_days,
            "step_days": args.step_days,
            "cache_enabled": not args.no_cache,
            "slices": clean_slices,
            "friction_matrix": friction_matrix,
        },
    }

    save_json(OUT_PATH, report)

    summary = [(r["bot_id"], r["total_trades"], r["win_rate"], r["total_pnl"]) for r in leaderboard]
    print(f"回測完成 ({len(codes)} 檔 · 多切片+滾動視窗 · mode={args.committee_mode})：{summary}")
    for r in leaderboard:
        sb = r["side_breakdown"]
        print(f"  {r['bot_id']} 多空拆解 -> 多: {sb['long']} | 空: {sb['short']}")
    if friction_matrix:
        print(f"  摩擦矩陣組數: {len(friction_matrix)} (0/1/2 檔滑價)")


if __name__ == "__main__":
    main()
