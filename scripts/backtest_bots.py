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


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def to_yf_symbol(code: str) -> str:
    code = code.strip()
    if code.endswith(".TW") or code.endswith(".TWO"):
        return code
    return f"{code}.TW"


def fetch_intraday_5m(code: str) -> Dict[str, List[Tuple[str, float, float, float, float]]]:
    sym = to_yf_symbol(code)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval=5m&range=1mo"
    try:
        r = requests.get(url, headers=HEADERS, timeout=12)
        res = r.json()["chart"]["result"][0]
        ts = res.get("timestamp", [])
        q = res["indicators"]["quote"][0]
        by_day: Dict[str, List[Tuple[str, float, float, float, float]]] = defaultdict(list)
        for t, o, h, l, c in zip(
            ts, q.get("open", []), q.get("high", []), q.get("low", []), q.get("close", [])
        ):
            if None in (t, o, h, l, c):
                continue
            dt = datetime.fromtimestamp(t, TZ_TW)
            hhmm = dt.hour * 100 + dt.minute
            if 900 <= hhmm <= 1330:
                day = dt.strftime("%Y-%m-%d")
                by_day[day].append((dt.strftime("%H:%M"), float(o), float(h), float(l), float(c)))
        return dict(by_day)
    except Exception:
        return {}


def get_bot_profile(bot_id: str, cfg: Dict[str, Any]) -> Dict[str, Any]:
    bid = bot_id.lower()
    if "bot_a" in bid or "bos" in bid:
        return {
            "style": "bos",
            "stop_pct": 1.3,
            "tp_pct": 2.2,
            "trail_trigger_pct": 0.0,
            "trail_lock_pct": 0.0,
            "daily_cap": min(int(cfg.get("daily_trade_cap") or 2), 2),
            "min_trade_val": 8.0,
            "min_idx": 8,
            "size_ratio": 0.20,
        }
    if "bot_b" in bid or "fib" in bid:
        return {
            "style": "fib",
            "stop_pct": 1.15,
            "tp_pct": 3.0,
            "trail_trigger_pct": 0.0,
            "trail_lock_pct": 0.0,
            "daily_cap": int(cfg.get("daily_trade_cap") or 2),
            "min_trade_val": 5.0,
            "min_idx": 4,
            "size_ratio": 0.20,
        }
    return {
        "style": "guard",
        "stop_pct": 1.2,
        "tp_pct": 1.8,
        "trail_trigger_pct": 0.0,
        "trail_lock_pct": 0.0,
        "daily_cap": min(int(cfg.get("daily_trade_cap") or 2), 1),
        "min_trade_val": 8.0,
        "min_idx": 6,
        "size_ratio": 0.15,
    }


class TradeCommitteeGate:
    def __init__(self, mode: str = "rule", max_evals: int = 80) -> None:
        self.mode = mode
        self.max_evals = max_evals
        self.eval_count = 0
        self.gate_checks = 0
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
        self, code: str, bot_id: str, side: str, pct_from_open: float, bos_ok: bool
    ) -> str:
        bucket = round(pct_from_open * 2) / 2.0
        raw = f"{code}|{bot_id}|{side}|{bucket}|{bos_ok}|{self.mode}"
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
    ) -> Tuple[str, float, str]:
        self.gate_checks += 1
        code = str(stock.get("code") or "")
        trade_val = float(stock.get("trade_val") or 0.0)
        key = self._cache_key(code, bot_id, side, pct_from_open, bos_ok)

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
                    fib_0618_dist_pct=float(stock.get("dist_618_pct") or 0.0),
                    ma5=float(stock.get("ma5") or entry_price),
                    ma20=float(stock.get("ma20") or entry_price),
                    volume_ratio=float(stock.get("vol_ratio_5d") or 1.0),
                    bos_confirmed=bool(bos_ok),
                    target_1272=float(stock.get("ext_1272") or entry_price * 1.025),
                    liquidity_ok=trade_val >= 5.0,
                    flags=["回測逐筆裁決"],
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


def daily_open_review(
    day: str,
    bars_by_code: Dict[str, Dict[str, List[Tuple[str, float, float, float, float]]]],
    stocks_by_code: Dict[str, Dict[str, Any]],
    min_trade_val: float,
    price_cap: float,
    min_or_range_pct: float = 0.4,
    max_or_range_pct: float = 4.5,
) -> Tuple[List[Dict[str, Any]], Counter[str]]:
    """每日開盤 09:00–09:15 (前三根 5m K 棒) 的當日開盤審查。"""
    passed: List[Dict[str, Any]] = []
    reasons: Counter[str] = Counter()

    for code, day_map in bars_by_code.items():
        bars = day_map.get(day) or []
        if len(bars) < 5:
            reasons["insufficient_bars"] += 1
            continue

        stock = stocks_by_code.get(code, {"code": code})
        trade_val = float(stock.get("trade_val") or 0.0)
        if trade_val < min_trade_val:
            reasons["low_trade_val"] += 1
            continue

        open_px = bars[0][1]
        if open_px <= 0 or open_px > price_cap:
            reasons["price_cap"] += 1
            continue

        or_bars = bars[:3]
        or_high = max(b[2] for b in or_bars)
        or_low = min(b[3] for b in or_bars)
        or_close = or_bars[-1][4]
        or_range_pct = (or_high - or_low) / open_px * 100.0
        or_ret_pct = (or_close - open_px) / open_px * 100.0

        # 開盤振幅過死或過於失控直接剔除
        if or_range_pct < min_or_range_pct:
            reasons["or_range_too_tight"] += 1
            continue
        if or_range_pct > max_or_range_pct:
            reasons["or_range_too_wild"] += 1
            continue

        # 開盤強弱評分：結合流動性與開盤振幅穩定度
        score = round(trade_val * 0.4 + or_range_pct * 10.0 - abs(or_ret_pct) * 2.0, 2)
        passed.append(
            {
                "code": code,
                "stock": stock,
                "bars": bars,
                "open_px": open_px,
                "or_high": or_high,
                "or_low": or_low,
                "or_range_pct": round(or_range_pct, 2),
                "or_ret_pct": round(or_ret_pct, 2),
                "open_review_score": score,
            }
        )

    passed.sort(key=lambda x: x["open_review_score"], reverse=True)
    return passed, reasons


def match_bot_signal(
    style: str,
    stock: Dict[str, Any],
    pct_from_open: float,
    counter_pct: float,
    c: float,
    or_high: float,
    or_low: float,
) -> Tuple[Optional[str], str]:
    dist_618 = stock.get("dist_618_pct")
    if dist_618 is None:
        dist_618 = 0.0
    else:
        try:
            dist_618 = float(dist_618)
        except (TypeError, ValueError):
            dist_618 = 0.0

    if abs(pct_from_open) >= counter_pct:
        return None, "counter_trend_blocked"

    if style == "bos":
        if c > or_high and pct_from_open >= 0.8:
            return "long", "bos_long"
        if c < or_low and pct_from_open <= -0.8:
            return "short", "bos_short"
        return None, "bos_wait"

    if style == "fib":
        if abs(dist_618) > 1.5:
            return None, "fib_too_far"
        bias = str(stock.get("fib_bias") or "").lower()
        if bias not in ("bull", "bear"):
            return None, "fib_bias_neutral"
        if bias == "bull" and 0.3 <= pct_from_open <= 1.3 and c >= or_low:
            return "long", "fib_long"
        if bias == "bear" and -1.3 <= pct_from_open <= -0.3 and c <= or_high:
            return "short", "fib_short"
        return None, "fib_bias_mismatch"

    if c > or_high and pct_from_open >= 0.8:
        return "long", "guard_long"
    if c < or_low and pct_from_open <= -0.8:
        return "short", "guard_short"
    return None, "guard_wait"


def resolve_exit_price(
    side: str,
    entry_px: float,
    future_bars: List[Tuple[str, float, float, float, float]],
    stop_pct: float,
    tp_pct: float,
    trail_trigger_pct: float = 0.0,
    trail_lock_pct: float = 0.0,
) -> float:
    if side == "long":
        sl_px = entry_px * (1.0 - stop_pct / 100.0)
        tp_px = entry_px * (1.0 + tp_pct / 100.0)
        trigger_px = entry_px * (1.0 + trail_trigger_pct / 100.0) if trail_trigger_pct > 0 else None
        lock_px = entry_px * (1.0 + trail_lock_pct / 100.0)
        trailing_active = False

        for _, _, h, l, _ in future_bars:
            if trigger_px is not None and h >= trigger_px:
                trailing_active = True
                sl_px = max(sl_px, lock_px)
            if l <= sl_px:
                return sl_px
            if h >= tp_px:
                return tp_px
            if trailing_active and l <= lock_px:
                return lock_px
    else:
        sl_px = entry_px * (1.0 + stop_pct / 100.0)
        tp_px = entry_px * (1.0 - tp_pct / 100.0)
        trigger_px = entry_px * (1.0 - trail_trigger_pct / 100.0) if trail_trigger_pct > 0 else None
        lock_px = entry_px * (1.0 - trail_lock_pct / 100.0)
        trailing_active = False

        for _, _, h, l, _ in future_bars:
            if trigger_px is not None and l <= trigger_px:
                trailing_active = True
                sl_px = min(sl_px, lock_px)
            if h >= sl_px:
                return sl_px
            if l <= tp_px:
                return tp_px
            if trailing_active and h >= lock_px:
                return lock_px
    return future_bars[-1][4] if future_bars else entry_px


def _calc_trade_pnl(side: str, entry_px: float, exit_px: float, qty: int) -> float:
    try:
        return float(calc_pnl(side, entry_px, exit_px, qty))
    except TypeError:
        return float(calc_pnl(side, entry_px, exit_px, qty, COST_ROUND_TRIP_PCT))


def simulate_bot_on_bars(
    bot_id: str,
    cfg: Dict[str, Any],
    stocks_by_code: Dict[str, Dict[str, Any]],
    bars_by_code: Dict[str, Dict[str, List[Tuple[str, float, float, float, float]]]],
    gate: TradeCommitteeGate,
    run_id: str,
    daily_top_k: int = 12,
) -> Dict[str, Any]:
    profile = get_bot_profile(bot_id, cfg)
    cash = float(INITIAL_CAPITAL)
    peak = cash
    max_dd_pct = 0.0
    trades: List[Dict[str, Any]] = []
    skip_reasons: Counter[str] = Counter()
    daily_reviews: List[Dict[str, Any]] = []

    counter_pct = float(cfg.get("counter_trend_pct") or 2.5)
    stop_pct = float(profile["stop_pct"])
    tp_pct = float(profile["tp_pct"])
    trail_trigger_pct = float(profile.get("trail_trigger_pct") or 0.0)
    trail_lock_pct = float(profile.get("trail_lock_pct") or 0.0)
    daily_cap = int(profile["daily_cap"])
    price_cap = float(cfg.get("max_price") or 999999.0)
    min_trade_val = float(profile["min_trade_val"])
    min_idx = int(profile["min_idx"])
    size_ratio = float(profile["size_ratio"])
    style = str(profile["style"])

    all_days = sorted({d for m in bars_by_code.values() for d in m.keys()})
    for day in all_days:
        day_trades = 0
        reviewed, rev_skips = daily_open_review(
            day=day,
            bars_by_code=bars_by_code,
            stocks_by_code=stocks_by_code,
            min_trade_val=min_trade_val,
            price_cap=price_cap,
        )
        skip_reasons.update(rev_skips)
        selected_today = reviewed[:daily_top_k]

        daily_reviews.append(
            {
                "day": day,
                "passed_count": len(reviewed),
                "selected_count": len(selected_today),
                "top_codes": [x["code"] for x in selected_today[:5]],
            }
        )

        for cand in selected_today:
            code = cand["code"]
            stock = cand["stock"]
            bars = cand["bars"]
            open_px = cand["open_px"]
            or_high = cand["or_high"]
            or_low = cand["or_low"]

            if len(bars) < min_idx + 2:
                continue

            entered = False
            for idx in range(min_idx, len(bars) - 1):
                if day_trades >= daily_cap:
                    skip_reasons["daily_trade_cap"] += 1
                    break
                hhmm, _, _, _, c = bars[idx]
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

                if style == "bos" and not bool(stock.get("volume_breakout")):
                    skip_reasons["bos_no_volume_breakout"] += 1
                    continue

                verdict, size_mult, gate_reason = gate.decide(
                    run_id, bot_id, stock, side, c, pct_from_open, bos_ok
                )
                if verdict == "VETO" or size_mult <= 0:
                    skip_reasons["committee_veto"] += 1
                    continue

                qty = max(1, int((cash * size_ratio * size_mult) // max(c, 1.0)))
                exit_px = resolve_exit_price(
                    side,
                    c,
                    bars[idx + 1 :],
                    stop_pct,
                    tp_pct,
                    trail_trigger_pct=trail_trigger_pct,
                    trail_lock_pct=trail_lock_pct,
                )

                pnl = _calc_trade_pnl(side, c, exit_px, qty)
                cash += pnl
                day_trades += 1
                entered = True
                peak = max(peak, cash)
                dd = (peak - cash) / peak * 100.0 if peak > 0 else 0.0
                max_dd_pct = max(max_dd_pct, dd)
                trades.append(
                    {
                        "day": day,
                        "code": code,
                        "side": side,
                        "pnl": pnl,
                        "verdict": verdict,
                        "reason": gate_reason,
                        "open_review_score": cand["open_review_score"],
                    }
                )
                break
            if entered and day_trades >= daily_cap:
                break

    wins = sum(1 for t in trades if t["pnl"] > 0)
    gross_win = sum(t["pnl"] for t in trades if t["pnl"] > 0)
    gross_loss = abs(sum(t["pnl"] for t in trades if t["pnl"] < 0))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else None
    total_pnl = round(cash - INITIAL_CAPITAL, 2)

    return {
        "bot_id": bot_id,
        "label": cfg.get("label") or bot_id,
        "style": style,
        "days_tested": len(all_days),
        "total_trades": len(trades),
        "win_rate": round(wins / len(trades) * 100.0, 1) if trades else 0.0,
        "total_pnl": total_pnl,
        "return_pct": round(total_pnl / INITIAL_CAPITAL * 100.0, 2),
        "profit_factor": pf,
        "max_drawdown_pct": round(max_dd_pct, 2),
        "skip_reasons": dict(skip_reasons),
        "daily_open_reviews": daily_reviews[-5:],
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="逐筆經 AI 委員會裁決＋每日開盤審查的多機器人回測")
    parser.add_argument("--committee-mode", choices=["rule", "hybrid", "llm"], default="hybrid")
    parser.add_argument("--limit-symbols", type=int, default=40)
    parser.add_argument("--max-evals", type=int, default=60)
    parser.add_argument("--daily-top-k", type=int, default=12)
    parser.add_argument("--offset", type=int, default=0)
    args = parser.parse_args()

    payload = load_json(DATA_PATH, {})
    stocks = payload.get("stocks") if isinstance(payload, dict) else []
    if not isinstance(stocks, list):
        stocks = []

    selected = stocks[args.offset : args.offset + args.limit_symbols]
    stocks_by_code = {str(s.get("code")): s for s in selected if s.get("code")}
    bars_by_code = {code: fetch_intraday_5m(code) for code in stocks_by_code}

    now_tw = datetime.now(TZ_TW)
    run_id = f"bt_{now_tw.strftime('%Y%m%d_%H%M')}"
    gate = TradeCommitteeGate(mode=args.committee_mode, max_evals=args.max_evals)

    leaderboard = [
        simulate_bot_on_bars(
            bot_id,
            cfg,
            stocks_by_code,
            bars_by_code,
            gate,
            run_id,
            daily_top_k=args.daily_top_k,
        )
        for bot_id, cfg in BOT_CONFIGS.items()
    ]

    report = {
        "generated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "cost_round_trip_pct": float(COST_ROUND_TRIP_PCT),
        "symbols_count": len(stocks_by_code),
        "daily_open_review_enabled": True,
        "daily_top_k": args.daily_top_k,
        "offset": args.offset,
        "committee_gated": True,
        "committee_mode": args.committee_mode,
        "committee_audit": {
            "gate_checks": gate.gate_checks,
            "engine_evals": gate.eval_count,
            "max_evals": gate.max_evals,
            "cache_entries": len(gate.cache),
            "llm_configured": gate.llm_configured,
            "fallback_rule_cap": int(gate.stats.get("fallback_rule_cap", 0)),
            "rule_veto_short_circuit": int(gate.stats.get("rule_veto_short_circuit", 0)),
        },
        "committee_stats": dict(gate.stats),
        "leaderboard": leaderboard,
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    summary = [
        (r["bot_id"], r["total_trades"], r["win_rate"], r["total_pnl"]) for r in leaderboard
    ]
    print(
        f"回測完成 (每日開盤審查 top_k={args.daily_top_k} · {len(stocks_by_code)} 檔 · mode={args.committee_mode})：{summary} · 裁決={dict(gate.stats)}"
    )


if __name__ == "__main__":
    main()
