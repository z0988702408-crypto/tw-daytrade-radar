from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from committee_engine import CommitteeEngine
from schemas import BotProposal, CommitteeDecision

TZ_TW = timezone(timedelta(hours=8))

DATA_JSON_PATH = Path("docs/data/data.json")
BACKTEST_REPORT_PATH = Path("docs/data/backtest_report.json")
LATEST_JSON_PATH = Path("docs/data/latest.json")


def _load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def _build_proposals_from_data(data_payload: Dict[str, Any], limit: int = 6) -> List[BotProposal]:
    stocks = data_payload.get("stocks") if isinstance(data_payload, dict) else []
    if not isinstance(stocks, list):
        return []

    proposals: List[BotProposal] = []
    for idx, s in enumerate(stocks[:limit]):
        if not isinstance(s, dict):
            continue
        code = str(s.get("code") or "").strip()
        if not code:
            continue
        price = float(s.get("close") or s.get("price") or s.get("entry_ref") or 100.0)
        if price <= 0:
            price = 100.0
        change_pct = float(s.get("change_pct") or 0.0)
        direction = "SHORT" if change_pct < -1.5 else "LONG"
        bot_id = "Bot_B" if idx % 3 == 1 else ("Bot_C" if idx % 3 == 2 else "Bot_A")
        trade_val = float(s.get("trade_val") or 0.0)

        proposals.append(
            BotProposal(
                bot_id=bot_id,
                symbol=code,
                name=str(s.get("name") or code),
                direction=direction,
                entry_ref=price,
                cost_pct=0.435,
                fib_0618_dist_pct=float(s.get("dist_618_pct") or 0.0),
                ma5=float(s.get("ma5") or price),
                ma20=float(s.get("ma20") or price),
                volume_ratio=float(s.get("vol_ratio_5d") or 1.0),
                bos_confirmed=bool(s.get("bos_confirmed") or s.get("volume_breakout") or False),
                target_1272=float(s.get("ext_1272") or round(price * 1.025, 2)),
                liquidity_ok=trade_val >= 5.0 if trade_val > 0 else True,
                flags=["postmarket_snapshot"],
            )
        )
    return proposals


def _sync_cro_scale(decision: CommitteeDecision) -> None:
    cro = getattr(decision, "cro_decision", None)
    if cro is None:
        return
    verdict = str(getattr(cro, "verdict", "APPROVE") or "APPROVE").upper()
    default_scale = 0.0 if verdict == "VETO" else (0.5 if verdict == "REDUCE" else 1.0)
    raw_scale = getattr(cro, "position_scale", None)
    if raw_scale is None:
        raw_scale = getattr(cro, "size_multiplier", None)
    scale = float(default_scale if raw_scale is None else raw_scale)

    fields = getattr(type(cro), "model_fields", {})
    if "position_scale" in fields:
        cro.position_scale = scale
    if "size_multiplier" in fields:
        cro.size_multiplier = scale


def _decision_to_dict(decision: CommitteeDecision, run_id: str, ts_iso: str) -> Dict[str, Any]:
    _sync_cro_scale(decision)
    raw = decision.model_dump() if hasattr(decision, "model_dump") else dict(decision)
    raw["run_id"] = run_id
    raw["timestamp"] = ts_iso

    cro = raw.get("cro_decision")
    if isinstance(cro, dict):
        verdict = str(cro.get("verdict") or "APPROVE").upper()
        scale = cro.get("position_scale")
        if scale is None:
            scale = cro.get("size_multiplier")
        if scale is None:
            scale = 0.0 if verdict == "VETO" else (0.5 if verdict == "REDUCE" else 1.0)
        cro["verdict"] = verdict
        cro["position_scale"] = float(scale)
        cro["size_multiplier"] = float(scale)
        cro.setdefault("veto_reasons", [] if verdict != "VETO" else [cro.get("reason") or "風控否決"])
        cro.setdefault("caution_notes", [] if not cro.get("reason") else [str(cro.get("reason"))])

    raw.setdefault("source_bots", [raw.get("bot_id")] if raw.get("bot_id") else [])
    raw.setdefault("fallback_used", False)
    return raw


def _build_frontend_review(
    raw_review: Dict[str, Any], bt_report: Dict[str, Any]
) -> Dict[str, Any]:
    if not isinstance(raw_review, dict):
        raw_review = {}

    bt_review = raw_review.get("backtest_review") if isinstance(raw_review.get("backtest_review"), dict) else {}
    bt_bots = bt_review.get("bots") if isinstance(bt_review.get("bots"), list) else []

    if not bt_bots and isinstance(bt_report.get("leaderboard"), list):
        bt_bots = bt_report["leaderboard"]

    bot_audits: Dict[str, Dict[str, Any]] = {}
    for b in bt_bots:
        if not isinstance(b, dict):
            continue
        bid = str(b.get("bot_id") or "Bot")
        mdd = b.get("max_drawdown_pct")
        if mdd is None:
            mdd = b.get("mdd_pct")
        weaknesses = list(b.get("weaknesses") or [])
        if mdd is not None and not any("MDD" in str(w) or "最大回撤" in str(w) for w in weaknesses):
            try:
                weaknesses.insert(0, f"回測最大回撤（MDD）：{float(mdd):.2f}%")
            except (TypeError, ValueError):
                pass
        if not weaknesses and b.get("profit_factor") is not None:
            try:
                pf_val = float(b["profit_factor"])
                if pf_val < 1.0:
                    weaknesses.append(f"獲利因子（PF {pf_val:.2f}）仍低於 1.0")
            except (TypeError, ValueError):
                pass

        improvements = list(b.get("improvements") or [])
        if not improvements and b.get("action"):
            improvements = [str(b["action"])]

        bot_audits[bid] = {
            "discipline_score": b.get("discipline_score", 100),
            "status": b.get("status", "HEALTHY"),
            "max_multiplier": b.get("max_multiplier", 1.0),
            "strengths": list(b.get("strengths") or []),
            "weaknesses": weaknesses,
            "violations": list(b.get("violations") or []),
            "improvements": improvements,
        }

    summary_lines = [str(x) for x in (raw_review.get("summary_lines") or []) if x]
    summary_text = summary_lines[0] if summary_lines else "盤後審查與回測紀律基線已同步。"
    highlights = summary_lines[1:] if len(summary_lines) > 1 else summary_lines

    hypotheses = [str(x) for x in (raw_review.get("hypotheses") or []) if x]
    hyp_single = bt_review.get("hypothesis")
    if not hypotheses and hyp_single:
        hypotheses = [str(hyp_single)]

    return {
        **raw_review,
        "summary": summary_text,
        "highlights": highlights,
        "hypotheses": hypotheses,
        "bot_audits": bot_audits,
    }


def run_postmarket(engine: CommitteeEngine, limit_symbols: int = 6) -> Dict[str, Any]:
    now_tw = datetime.now(TZ_TW)
    run_id = f"{now_tw.strftime('%Y%m%d_%H%M')}_postmarket"
    ts_iso = now_tw.strftime("%Y-%m-%dT%H:%M:%S")
    updated_at = now_tw.strftime("%Y-%m-%d %H:%M:%S")

    data_payload = _load_json(DATA_JSON_PATH, {})
    proposals = _build_proposals_from_data(data_payload, limit=limit_symbols)

    grouped: Dict[str, List[BotProposal]] = {}
    for p in proposals:
        grouped.setdefault(p.symbol, []).append(p)

    decisions: List[CommitteeDecision] = [
        engine.evaluate_group(run_id, items) for items in grouped.values()
    ]

    bt_report = _load_json(BACKTEST_REPORT_PATH, {})
    backtest_records = bt_report.get("leaderboard") if isinstance(bt_report, dict) else []
    if not isinstance(backtest_records, list):
        backtest_records = []

    raw_review = engine.review_postmarket(decisions, backtest_records)
    postmarket_review = _build_frontend_review(raw_review, bt_report if isinstance(bt_report, dict) else {})
    decision_dicts = [_decision_to_dict(d, run_id, ts_iso) for d in decisions]

    payload: Dict[str, Any] = {
        "run_id": run_id,
        "mode": "postmarket",
        "updated_at": updated_at,
        "backtest_updated_at": bt_report.get("generated_at") if isinstance(bt_report, dict) else None,
        "decisions": decision_dicts,
        "counts": postmarket_review.get("counts", {}),
        "summary_lines": postmarket_review.get("summary_lines", []),
        "postmarket_review": postmarket_review,
        "backtest_review": postmarket_review.get("backtest_review", {}),
    }

    LATEST_JSON_PATH.parent.mkdir(parents=True, exist_ok=True)
    LATEST_JSON_PATH.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"[OK] 已完成 postmarket 審查 · 共 {len(decision_dicts)} 檔 -> {LATEST_JSON_PATH}")
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description="AI 投資委員會管線")
    parser.add_argument("--mode", choices=["postmarket", "premarket", "intraday"], default="postmarket")
    parser.add_argument("--limit-symbols", type=int, default=6)
    args = parser.parse_args()

    engine = CommitteeEngine()
    if args.mode in ("postmarket", "premarket", "intraday"):
        run_postmarket(engine, limit_symbols=args.limit_symbols)


if __name__ == "__main__":
    main()
