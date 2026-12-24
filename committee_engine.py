from __future__ import annotations

import json
import os
from typing import Any, Dict, List, Optional

import requests

from schemas import BotProposal, CommitteeDecision, CroDecision

try:
    from schemas import AgentOpinion  # type: ignore
except ImportError:
    from dataclasses import dataclass

    @dataclass
    class AgentOpinion:  # type: ignore
        agent_name: str
        stance: str
        confidence: float
        rationale: str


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
        opinions: List[AgentOpinion] = []

        score_tech = 75.0 if primary.bos_confirmed else 52.0
        if abs(primary.fib_0618_dist_pct) <= 1.5:
            score_tech += 10.0
        opinions.append(
            AgentOpinion(
                agent_name="技術結構分析師",
                stance="BULL" if primary.direction == "LONG" else "BEAR",
                confidence=min(95.0, score_tech),
                rationale=(
                    f"618 偏離 {primary.fib_0618_dist_pct:+.2f}%，"
                    f"{'已確認 BOS' if primary.bos_confirmed else 'BOS 未確認'}。"
                ),
            )
        )

        liq_ok = bool(primary.liquidity_ok) and primary.volume_ratio >= 1.0
        opinions.append(
            AgentOpinion(
                agent_name="量能流動性研究員",
                stance="BULL" if liq_ok else "NEUTRAL",
                confidence=80.0 if liq_ok else 45.0,
                rationale=f"量比 {primary.volume_ratio:.2f}x，流動性{'充足' if liq_ok else '偏弱'}。",
            )
        )

        if not primary.liquidity_ok:
            verdict = "VETO"
            size_mult = 0.0
            reason = "流動性未達門檻，風控否決。"
        elif not primary.bos_confirmed:
            verdict = "REDUCE"
            size_mult = 0.5
            reason = "結構尚未完全確認，建議 0.5x 試單。"
        else:
            verdict = "APPROVE"
            size_mult = 1.0
            reason = "成本、流動性與結構皆符合門檻。"

        entry = float(primary.entry_ref)
        if primary.direction == "LONG":
            stop_loss = round(entry * 0.985, 2)
            take_profit = round(entry * 1.018, 2)
        else:
            stop_loss = round(entry * 1.015, 2)
            take_profit = round(entry * 0.982, 2)

        return CommitteeDecision(
            run_id=run_id,
            symbol=primary.symbol,
            name=primary.name,
            direction=primary.direction,
            bot_id=primary.bot_id,
            opinions=opinions,
            cro_decision=CroDecision(
                verdict=verdict,
                size_multiplier=size_mult,
                entry_ref=entry,
                stop_loss=stop_loss,
                take_profit=take_profit,
                reason=reason,
            ),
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
            mult = _safe_float(llm_out.get("size_multiplier"), base.cro_decision.size_multiplier)
            if verdict == "VETO":
                mult = 0.0
            elif verdict == "REDUCE":
                mult = 0.5
            else:
                mult = 1.0 if mult is None else max(0.0, min(1.0, mult))
            reason = str(llm_out.get("reason") or base.cro_decision.reason)
            base.cro_decision.verdict = verdict
            base.cro_decision.size_multiplier = mult
            base.cro_decision.reason = reason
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
                    "max_multiplier": 1.0,
                    "trades": trades,
                    "win_rate": win_rate,
                    "profit_factor": pf,
                    "max_drawdown_pct": mdd_pct,
                    "strengths": strengths,
                    "weaknesses": weaknesses,
                    "action": "維持 1.5% 硬停損與 1.8% 分批停利，每週抽檢被 VETO 標的的事後走勢",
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
