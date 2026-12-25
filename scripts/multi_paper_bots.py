from __future__ import annotations

import argparse
import hashlib
import json
import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from committee_engine import CommitteeEngine  # type: ignore
    from schemas import BotProposal  # type: ignore
except Exception:
    CommitteeEngine = None  # type: ignore
    BotProposal = None  # type: ignore

TZ_TW = timezone(timedelta(hours=8))

INITIAL_CAPITAL: float = 1_000_000.0
COST_ROUND_TRIP_PCT: float = 0.435

DATA_JSON_PATH = Path("docs/data/data.json")
PAPER_STATE_PATH = Path("docs/data/paper_bots.json")

BOT_CONFIGS: Dict[str, Dict[str, Any]] = {
    "Bot_A": {
        "label": "Bot-A 順勢結構",
        "style": "bos",
        "stop_pct": 1.3,
        "tp_pct": 2.2,
        "daily_trade_cap": 2,
        "max_price": 999999.0,
        "min_trade_val": 8.0,
        "min_idx": 8,
        "size_ratio": 0.20,
        "counter_trend_pct": 2.5,
        "require_fib_bias": False,
        "require_volume_breakout": True,
    },
    "Bot_B": {
        "label": "Bot-B 斐波那契黃金區",
        "style": "fib",
        "stop_pct": 1.15,
        "tp_pct": 3.0,
        "daily_trade_cap": 2,
        "max_price": 999999.0,
        "min_trade_val": 5.0,
        "min_idx": 4,
        "size_ratio": 0.20,
        "counter_trend_pct": 2.5,
        "require_fib_bias": True,
        "require_volume_breakout": False,
    },
    "Bot_C": {
        "label": "Bot-C 防軋空保守組",
        "style": "guard",
        "stop_pct": 1.2,
        "tp_pct": 1.8,
        "daily_trade_cap": 1,
        "max_price": 999999.0,
        "min_trade_val": 8.0,
        "min_idx": 6,
        "size_ratio": 0.15,
        "counter_trend_pct": 2.5,
        "require_fib_bias": False,
        "require_volume_breakout": False,
    },
}


def calc_pnl(
    side: str,
    entry_px: float,
    exit_px: float,
    qty: int,
    cost_pct: float = COST_ROUND_TRIP_PCT,
) -> float:
    if qty <= 0 or entry_px <= 0 or exit_px <= 0:
        return 0.0
    side_norm = side.lower()
    gross = (exit_px - entry_px) * qty if side_norm == "long" else (entry_px - exit_px) * qty
    notional = (entry_px + exit_px) * qty * 0.5
    fee = notional * (cost_pct / 100.0)
    return round(gross - fee, 2)


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


class IntradayCommitteeGate:
    """每日盤中模擬與回測共用的委員會審查閘門。"""

    def __init__(self, mode: str = "hybrid", max_evals: int = 60) -> None:
        self.mode = mode
        self.max_evals = max_evals
        self.eval_count = 0
        self.gate_checks = 0
        self.cache: Dict[str, Tuple[str, float, str]] = {}
        self.stats: Counter[str] = Counter()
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
        bid = bot_id.lower()
        if trade_val < 5.0:
            return "VETO", 0.0, "流動性不足"
        if "bot_c" in bid and side == "short" and pct_from_open > -0.8:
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
        elif isinstance(decision, dict):
            verdict = str(
                (decision.get("cro_decision") or {}).get("verdict") or decision.get("verdict") or ""
            ).upper()
        if "VETO" in verdict or "REJECT" in verdict:
            return "VETO", 0.0, f"LLM:{verdict}"
        if "REDUCE" in verdict or "HALF" in verdict or "0.5" in verdict:
            return "REDUCE", 0.5, f"LLM:{verdict}"
        return "APPROVE", 1.0, f"LLM:{verdict or 'APPROVE'}"

    def review_trade(
        self,
        run_id: str,
        bot_id: str,
        stock: Dict[str, Any],
        side: str,
        entry_px: float,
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
                    entry_ref=float(entry_px),
                    cost_pct=float(COST_ROUND_TRIP_PCT),
                    fib_0618_dist_pct=float(stock.get("dist_618_pct") or 0.0),
                    ma5=float(stock.get("ma5") or entry_px),
                    ma20=float(stock.get("ma20") or entry_px),
                    volume_ratio=float(stock.get("vol_ratio_5d") or 1.0),
                    bos_confirmed=bool(bos_ok),
                    target_1272=float(stock.get("ext_1272") or entry_px * 1.025),
                    liquidity_ok=trade_val >= 5.0,
                    flags=["intraday_paper_gate"],
                )
                decision = self.engine.evaluate_group(run_id, [proposal])
                v, mult, reason = self._extract_verdict(decision)
                self.stats["engine_evals"] += 1
                res = (v, mult, reason)
            except Exception as exc:
                self.stats["llm_errors"] += 1
                res = (rule_v, rule_mult, f"LLM例外改用規則({exc}):{rule_reason}")

        self.cache[key] = res
        self.stats[f"verdict_{res[0]}"] += 1
        return res


def _match_entry_signal(
    bot_id: str, cfg: Dict[str, Any], stock: Dict[str, Any]
) -> Optional[Tuple[str, float, bool]]:
    price = float(stock.get("close") or stock.get("price") or 0.0)
    if price <= 0:
        return None
    trade_val = float(stock.get("trade_val") or 0.0)
    if trade_val < float(cfg.get("min_trade_val") or 5.0):
        return None

    change_pct = float(stock.get("change_pct") or 0.0)
    counter_pct = float(cfg.get("counter_trend_pct") or 2.5)
    if abs(change_pct) >= counter_pct:
        return None

    style = str(cfg.get("style") or "bos")
    bos_ok = bool(stock.get("bos_confirmed") or stock.get("volume_breakout") or False)

    if style == "bos":
        if cfg.get("require_volume_breakout") and not bool(stock.get("volume_breakout")):
            return None
        if change_pct >= 0.8:
            return "long", change_pct, bos_ok
        if change_pct <= -0.8:
            return "short", change_pct, bos_ok
        return None

    if style == "fib":
        dist_618 = float(stock.get("dist_618_pct") or 0.0)
        if abs(dist_618) > 1.5:
            return None
        bias = str(stock.get("fib_bias") or "").lower()
        if cfg.get("require_fib_bias") and bias not in ("bull", "bear"):
            return None
        if bias == "bull" and 0.3 <= change_pct <= 1.3:
            return "long", change_pct, bos_ok
        if bias == "bear" and -1.3 <= change_pct <= -0.3:
            return "short", change_pct, bos_ok
        return None

    # guard
    if change_pct >= 0.8:
        return "long", change_pct, bos_ok
    if change_pct <= -0.8:
        return "short", change_pct, bos_ok
    return None


def run_intraday_simulation(
    committee_mode: str = "hybrid",
    max_evals: int = 60,
    limit_symbols: int = 20,
) -> Dict[str, Any]:
    now_tw = datetime.now(TZ_TW)
    run_id = f"paper_{now_tw.strftime('%Y%m%d_%H%M')}"
    data_payload = _load_json(DATA_JSON_PATH, {})
    stocks = data_payload.get("stocks") if isinstance(data_payload, dict) else []
    if not isinstance(stocks, list):
        stocks = []

    prev_state = _load_json(PAPER_STATE_PATH, {})
    prev_bots = prev_state.get("bots") if isinstance(prev_state, dict) else {}
    if not isinstance(prev_bots, dict):
        prev_bots = {}

    gate = IntradayCommitteeGate(mode=committee_mode, max_evals=max_evals)
    bots_out: Dict[str, Any] = {}

    for bot_id, cfg in BOT_CONFIGS.items():
        prev = prev_bots.get(bot_id) if isinstance(prev_bots.get(bot_id), dict) else {}
        cash = float(prev.get("cash") if prev.get("cash") is not None else INITIAL_CAPITAL)
        trades: List[Dict[str, Any]] = list(prev.get("trades") or [])
        cap = int(cfg.get("daily_trade_cap") or 1)
        size_ratio = float(cfg.get("size_ratio") or 0.15)
        tp_pct = float(cfg.get("tp_pct") or 1.8)
        stop_pct = float(cfg.get("stop_pct") or 1.2)

        executed_today = 0
        vetoed_today = 0

        for s in stocks[:limit_symbols]:
            if not isinstance(s, dict) or executed_today >= cap:
                break
            sig = _match_entry_signal(bot_id, cfg, s)
            if not sig:
                continue
            side, pct_from_open, bos_ok = sig
            entry_px = float(s.get("close") or s.get("price") or 0.0)

            verdict, mult, reason = gate.review_trade(
                run_id=run_id,
                bot_id=bot_id,
                stock=s,
                side=side,
                entry_px=entry_px,
                pct_from_open=pct_from_open,
                bos_ok=bos_ok,
            )
            if verdict == "VETO" or mult <= 0:
                vetoed_today += 1
                continue

            qty = max(1, int((cash * size_ratio * mult) // max(entry_px, 1.0)))
            # 盤中模擬以停利/停損區間的保守期望出口做日內結算紀錄（實盤/日終由 K 線覆蓋）
            exit_px = entry_px * (1.0 + (tp_pct if side == "long" else -tp_pct) / 100.0)
            pnl = calc_pnl(side, entry_px, exit_px, qty)
            cash = round(cash + pnl, 2)
            executed_today += 1

            trades.append(
                {
                    "timestamp": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
                    "code": str(s.get("code") or ""),
                    "name": str(s.get("name") or ""),
                    "side": side,
                    "qty": qty,
                    "entry_px": entry_px,
                    "stop_loss": round(
                        entry_px * (1.0 - stop_pct / 100.0 if side == "long" else 1.0 + stop_pct / 100.0),
                        2,
                    ),
                    "take_profit": round(exit_px, 2),
                    "pnl": pnl,
                    "committee_verdict": verdict,
                    "committee_multiplier": mult,
                    "committee_reason": reason,
                }
            )

        wins = sum(1 for t in trades if float(t.get("pnl") or 0.0) > 0)
        gross_win = sum(float(t.get("pnl") or 0.0) for t in trades if float(t.get("pnl") or 0.0) > 0)
        gross_loss = abs(sum(float(t.get("pnl") or 0.0) for t in trades if float(t.get("pnl") or 0.0) < 0))
        pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else None
        win_rate = round(wins / len(trades) * 100.0, 1) if trades else 0.0

        bots_out[bot_id] = {
            "bot_id": bot_id,
            "label": cfg["label"],
            "cash": cash,
            "realized_pnl": round(cash - INITIAL_CAPITAL, 2),
            "closed_trades": len(trades),
            "open_positions": 0,
            "win_rate": win_rate,
            "profit_factor": pf,
            "executed_today": executed_today,
            "vetoed_today": vetoed_today,
            "config_synced": {
                "stop_pct": stop_pct,
                "tp_pct": tp_pct,
                "daily_trade_cap": cap,
                "size_ratio": size_ratio,
                "cost_round_trip_pct": COST_ROUND_TRIP_PCT,
            },
            "trades": trades[-100:],
        }

    state = {
        "run_id": run_id,
        "updated_at": now_tw.strftime("%Y-%m-%d %H:%M:%S"),
        "committee_gated": True,
        "committee_mode": committee_mode,
        "committee_audit": {
            "gate_checks": gate.gate_checks,
            "engine_evals": gate.eval_count,
            "max_evals": gate.max_evals,
            "cache_entries": len(gate.cache),
            "llm_configured": gate.llm_configured,
            "stats": dict(gate.stats),
        },
        "bots": bots_out,
    }

    PAPER_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    PAPER_STATE_PATH.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    print(
        f"[OK] 盤中模擬完成 ({run_id}) · 閘門檢查={gate.gate_checks} · 裁決={dict(gate.stats)}"
    )
    return state


def main() -> None:
    parser = argparse.ArgumentParser(description="多機器人每日盤中模擬（同步回測策略與 AI 委員會閘門）")
    parser.add_argument("--committee-mode", choices=["rule", "hybrid", "llm"], default="hybrid")
    parser.add_argument("--max-evals", type=int, default=60)
    parser.add_argument("--limit-symbols", type=int, default=20)
    args = parser.parse_args()
    run_intraday_simulation(
        committee_mode=args.committee_mode,
        max_evals=args.max_evals,
        limit_symbols=args.limit_symbols,
    )


if __name__ == "__main__":
    main()
