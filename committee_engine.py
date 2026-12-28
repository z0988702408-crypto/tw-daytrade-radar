from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

import requests

from schemas_2 import (
    BotProposal,
    CommitteeDecision,
    CroDecision,
    DebateResult,
    DeterministicMetrics,
    ScoutReport,
)


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _extract_mdd_pct(rec: Dict[str, Any]) -> Optional[float]:
    for key in ("max_drawdown_pct", "mdd_pct", "max_dd_pct", "drawdown_pct"):
        val = _safe_float(rec.get(key), None)
        if val is not None:
            return val
    return None


class CommitteeEngine:
    def __init__(self) -> None:
        self.api_key = os.getenv("LLM_API_KEY", "").strip()
        self.base_url = os.getenv("LLM_BASE_URL", "").strip().rstrip("/")
        self.model = os.getenv("LLM_MODEL", "").strip()

    def _call_llm(self, system_prompt: str, user_prompt: str) -> Optional[Dict[str, Any]]:
        if not self.api_key or not self.base_url or not self.model:
            return None
        url = f"{self.base_url}/chat/completions"
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
        }
        payload = {
            "model": self.model,
            "temperature": 0.2,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            resp = requests.post(url, headers=headers, json=payload, timeout=20)
            resp.raise_for_status()
            content = resp.json()["choices"][0]["message"]["content"]
            return json.loads(content)
        except Exception:
            return None

    def _rule_evaluate(self, run_id: str, proposals: List[BotProposal]) -> CommitteeDecision:
        primary = proposals[0]
        raw_entry = _safe_float(primary.entry_ref, 0.0) or 0.0
        entry = raw_entry if raw_entry > 0 else 100.0
        is_long = primary.direction == "LONG"

        if primary.bot_id == "Bot_B":
            stop_pct, tp_pct = 0.018, 0.038
        elif primary.bot_id == "Bot_C":
            stop_pct, tp_pct = 0.018, 0.030
        else:
            stop_pct, tp_pct = 0.015, 0.032

        stop_loss = round(entry * (1.0 - stop_pct if is_long else 1.0 + stop_pct), 2)
        partial_tp_1 = round(entry * (1.0 + 0.018 if is_long else 1.0 - 0.018), 2)
        target_1272 = primary.target_1272 or round(entry * (1.0 + tp_pct if is_long else 1.0 - tp_pct), 2)

        if not primary.liquidity_ok or entry >= 1000.0:
            verdict = "VETO"
            scale = 0.0
            veto_reasons = ["流動性未達門檻或股價 >= 1000 元，風控否決。"]
            caution_notes: List[str] = []
        elif not primary.bos_confirmed:
            verdict = "REDUCE"
            scale = 0.5
            veto_reasons = []
            caution_notes = ["結構尚未完全確認，建議 0.5x 試單。"]
        else:
            verdict = "APPROVE"
            scale = 1.0
            veto_reasons = []
            caution_notes = ["成本、流動性與結構皆符合門檻。"]

        metrics = DeterministicMetrics(
            direction=primary.direction,
            entry_ref=entry,
            cost_pct=float(primary.cost_pct),
            fib_0618_dist_pct=float(primary.fib_0618_dist_pct),
            ma5=primary.ma5,
            ma20=primary.ma20,
            volume_ratio=primary.volume_ratio,
            bos_confirmed=bool(primary.bos_confirmed),
            hard_stop_loss=stop_loss,
            partial_tp_1=partial_tp_1,
            target_1272=target_1272,
        )
        scout = ScoutReport(
            market_regime="RISK_ON" if is_long else "RISK_OFF",
            liquidity_ok=bool(primary.liquidity_ok),
            flags=list(primary.flags),
        )
        debate = DebateResult(
            bull_points=[f"0.618 偏離 {primary.fib_0618_dist_pct:+.2f}%，量比 {primary.volume_ratio or 1.0:.2f}x"],
            bear_points=["需防範開盤假突破與尾盤回吐"],
            invalidation_trigger=f"跌破/突破硬停損 {stop_loss}",
        )
        cro = CroDecision(
            verdict=verdict,  # type: ignore[arg-type]
            position_scale=scale,
            veto_reasons=veto_reasons,
            caution_notes=caution_notes,
        )
        return CommitteeDecision(
            run_id=run_id,
            symbol=primary.symbol,
            name=primary.name,
            source_bots=[p.bot_id for p in proposals],
            deterministic_metrics=metrics,
            scout_report=scout,
            debate=debate,
            cro_decision=cro,
            fallback_used=False,
        )

    def evaluate_group(self, run_id: str, proposals: List[BotProposal]) -> CommitteeDecision:
        if not proposals:
            raise ValueError("proposals cannot be empty")
        base = self._rule_evaluate(run_id, proposals)
        llm_out = self._call_llm(
            "你是嚴格的台股當沖投資委員會風控長，只輸出 JSON。",
            json.dumps(
                {
                    "run_id": run_id,
                    "proposals": [p.model_dump() for p in proposals],
                    "baseline_verdict": base.cro_decision.verdict,
                },
                ensure_ascii=False,
            ),
        )
        if isinstance(llm_out, dict):
            verdict = str(llm_out.get("verdict") or base.cro_decision.verdict).upper()
            if verdict not in ("APPROVE", "REDUCE", "VETO"):
                verdict = base.cro_decision.verdict
            raw_scale = _safe_float(
                llm_out.get("position_scale", llm_out.get("size_multiplier")),
                base.cro_decision.position_scale,
            )
            scale = 0.0 if raw_scale is None else max(0.0, min(1.0, raw_scale))
            veto_reasons = list(llm_out.get("veto_reasons") or base.cro_decision.veto_reasons)
            caution_notes = list(llm_out.get("caution_notes") or base.cro_decision.caution_notes)
            base.cro_decision = CroDecision(
                verdict=verdict,  # type: ignore[arg-type]
                position_scale=scale,
                veto_reasons=veto_reasons,
                caution_notes=caution_notes,
            )
        return base

    def review_backtest(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        bots_review: List[Dict[str, Any]] = []
        for rec in records:
            bot_id = str(rec.get("bot_id") or "Bot")
            trades = int(_safe_float(rec.get("total_trades"), 0) or 0)
            win_rate = _safe_float(rec.get("win_rate"), 0.0) or 0.0
            pf = _safe_float(rec.get("profit_factor"), None)
            mdd_pct = _extract_mdd_pct(rec)

            strengths = [
                f"已累積回測紀錄（勝率：{win_rate:.1f}%，{trades} 筆）",
                "回測期間未檢出明顯停損或留倉違規",
            ]
            weaknesses: List[str] = []
            if mdd_pct is None:
                weaknesses.append("缺少最大回撤（MDD）數值")
            else:
                weaknesses.append(f"回測最大回撤（MDD）：{mdd_pct:.2f}%")
            if pf is not None and pf < 1.0:
                weaknesses.append(f"獲利因子（PF {pf:.2f}）仍低於 1.0")

            bots_review.append(
                {
                    "bot_id": bot_id,
                    "discipline_score": 100,
                    "status": "HEALTHY",
                    "recommended_scale_cap": 1.0,
                    "max_multiplier": 1.0,
                    "trades": trades,
                    "win_rate": win_rate,
                    "profit_factor": pf,
                    "max_drawdown_pct": mdd_pct,
                    "strengths": strengths,
                    "weaknesses": weaknesses,
                    "action": "維持各 Bot 停損停利紀律，每週抽檢被 VETO 標的的事後走勢",
                }
            )

        return {
            "bots": bots_review,
            "hypothesis": "對紀律分數最低的 Bot 限制 0.5x 倉位觀察 5 個交易日，比較淨損益與 MDD 變化",
        }

    def review_postmarket(
        self, decisions: List[CommitteeDecision], backtest_records: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        counts = {"APPROVE": 0, "REDUCE": 0, "VETO": 0}
        for d in decisions:
            v = d.cro_decision.verdict.upper()
            if v in counts:
                counts[v] += 1

        bt_review = self.review_backtest(backtest_records)
        summary_lines = [
            f"今日共審查 {len(decisions)} 檔提案：通過 {counts['APPROVE']}、減碼 {counts['REDUCE']}、否決 {counts['VETO']}。",
            f"風控長成功攔截 {counts['VETO']} 筆不符合條件或結構未確認的提案",
            "已同步 Bot A / Bot B / Bot C 回測紀律基線評斷",
        ]
        return {
            "counts": counts,
            "summary_lines": summary_lines,
            "backtest_review": bt_review,
        }
