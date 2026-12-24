from __future__ import annotations

import json
import os
from typing import List, Optional, Tuple

from openai import OpenAI

from prompts import CRO_SYSTEM_PROMPT, DEBATE_SYSTEM_PROMPT, POSTMARKET_SYSTEM_PROMPT
from schemas import (
    BotProposal,
    CommitteeDecision,
    CroDecision,
    DebateResult,
    DeterministicMetrics,
    ScoutReport,
)


class CommitteeEngine:
    """多代理 AI 投資團隊引擎：確定性護欄優先，LLM 負責辯論、審查與覆盤。"""

    HARD_STOP_PCT = 0.015   # 1.5% 硬停損
    PARTIAL_TP_PCT = 0.018  # 1.8% 分批停利

    def __init__(self) -> None:
        api_key = os.getenv("LLM_API_KEY", "").strip()
        base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").strip()
        self.model = os.getenv("LLM_MODEL", "gpt-4o-mini").strip()
        self.client: Optional[OpenAI] = (
            OpenAI(api_key=api_key, base_url=base_url) if api_key else None
        )

    def _compute_metrics(self, p: BotProposal) -> DeterministicMetrics:
        if p.direction == "LONG":
            stop_loss = round(p.entry_ref * (1 - self.HARD_STOP_PCT), 2)
            tp_1 = round(p.entry_ref * (1 + self.PARTIAL_TP_PCT), 2)
        else:
            stop_loss = round(p.entry_ref * (1 + self.HARD_STOP_PCT), 2)
            tp_1 = round(p.entry_ref * (1 - self.PARTIAL_TP_PCT), 2)

        return DeterministicMetrics(
            direction=p.direction,
            entry_ref=p.entry_ref,
            cost_pct=p.cost_pct,
            fib_0618_dist_pct=p.fib_0618_dist_pct,
            ma5=p.ma5,
            ma20=p.ma20,
            volume_ratio=p.volume_ratio,
            bos_confirmed=p.bos_confirmed,
            hard_stop_loss=stop_loss,
            partial_tp_1=tp_1,
            target_1272=p.target_1272,
        )

    def _call_llm_json(self, system_prompt: str, user_payload: dict) -> Optional[dict]:
        if not self.client:
            return None
        try:
            resp = self.client.chat.completions.create(
                model=self.model,
                temperature=0.2,
                response_format={"type": "json_object"},
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False)},
                ],
                timeout=25,
            )
            content = resp.choices[0].message.content or "{}"
            return json.loads(content)
        except Exception:
            return None

    def _hard_veto_check(self, p: BotProposal, m: DeterministicMetrics) -> List[str]:
        """確定性否決條件，優先於任何 LLM 判斷。"""
        reasons: List[str] = []
        if not p.liquidity_ok:
            reasons.append("流動性不足，觸發硬性否決")
        if m.cost_pct > 0.55:
            reasons.append(f"交易成本異常偏高 ({m.cost_pct}%)")
        if m.direction == "LONG" and m.hard_stop_loss >= m.entry_ref:
            reasons.append("多單停損價位設定異常")
        if m.direction == "SHORT" and m.hard_stop_loss <= m.entry_ref:
            reasons.append("空單停損價位設定異常")
        return reasons

    def evaluate_group(
        self, run_id: str, proposals: List[BotProposal]
    ) -> CommitteeDecision:
        """合併同一檔股票來自 Bot A/B/C 的提案，進行辯論與風控審查。"""
        primary = proposals[0]
        source_bots = sorted(list({p.bot_id for p in proposals}))
        metrics = self._compute_metrics(primary)
        scout = ScoutReport(
            market_regime="RISK_ON" if primary.bos_confirmed else "NEUTRAL",
            liquidity_ok=all(p.liquidity_ok for p in proposals),
            flags=sorted(list({f for p in proposals for f in p.flags})),
        )

        payload = {
            "symbol": primary.symbol,
            "name": primary.name,
            "source_bots": source_bots,
            "deterministic_metrics": metrics.model_dump(),
            "scout_report": scout.model_dump(),
        }

        fallback_used = False

        # 1. 多空辯論官
        debate_raw = self._call_llm_json(DEBATE_SYSTEM_PROMPT, payload)
        if debate_raw:
            try:
                debate = DebateResult.model_validate(debate_raw)
            except Exception:
                debate = None
        else:
            debate = None

        if debate is None:
            fallback_used = True
            debate = DebateResult(
                bull_points=[
                    f"由 {', '.join(source_bots)} 提出 {metrics.direction} 訊號",
                    f"0.618 距離 {metrics.fib_0618_dist_pct:+.2f}%，BOS={'確認' if metrics.bos_confirmed else '未確認'}",
                ],
                bear_points=[
                    f"需扣除 {metrics.cost_pct:.3f}% 交易成本後評估淨報酬",
                    "未啟用 LLM 辯論或 API 逾時，請留意假突破風險",
                ],
                invalidation_trigger=f"觸及硬停損價 {metrics.hard_stop_loss} 立即出場",
            )

        # 2. 硬性風控檢查
        hard_vetos = self._hard_veto_check(primary, metrics)
        if hard_vetos:
            cro = CroDecision(
                verdict="VETO",
                position_scale=0.0,
                veto_reasons=hard_vetos,
                caution_notes=["確定性護欄直接攔截，未交由 LLM 覆寫"],
            )
        else:
            cro_payload = {**payload, "debate": debate.model_dump()}
            cro_raw = self._call_llm_json(CRO_SYSTEM_PROMPT, cro_payload)
            cro: Optional[CroDecision] = None
            if cro_raw:
                try:
                    cro = CroDecision.model_validate(cro_raw)
                except Exception:
                    cro = None

            if cro is None:
                fallback_used = True
                # 安全退避：有 BOS 則減碼觀察，否則保守否決
                if metrics.bos_confirmed and scout.liquidity_ok:
                    cro = CroDecision(
                        verdict="REDUCE",
                        position_scale=0.5,
                        veto_reasons=[],
                        caution_notes=["離線/逾時安全模式：維持 1.5% 停損與 1.8% 分批停利"],
                    )
                else:
                    cro = CroDecision(
                        verdict="VETO",
                        position_scale=0.0,
                        veto_reasons=["15m BOS 尚未確認且未收到風控模型核准"],
                        caution_notes=[],
                    )

        return CommitteeDecision(
            run_id=run_id,
            symbol=primary.symbol,
            name=primary.name,
            source_bots=source_bots,
            deterministic_metrics=metrics,
            scout_report=scout,
            debate=debate,
            cro_decision=cro,
            fallback_used=fallback_used,
        )

    def review_postmarket(self, decisions: List[CommitteeDecision]) -> dict:
        total = len(decisions)
        counts = {"APPROVE": 0, "REDUCE": 0, "VETO": 0}
        for d in decisions:
            counts[d.cro_decision.verdict] += 1

        llm_res = self._call_llm_json(
            POSTMARKET_SYSTEM_PROMPT,
            {
                "total": total,
                "counts": counts,
                "decisions": [d.model_dump() for d in decisions],
            },
        )
        if llm_res and "summary" in llm_res:
            return llm_res

        return {
            "summary": f"今日共審查 {total} 檔提案：通過 {counts['APPROVE']}、減碼 {counts['REDUCE']}、否決 {counts['VETO']}。",
            "highlights": [
                f"風控長成功攔截 {counts['VETO']} 筆不符合條件或結構未確認的提案",
                "所有核准單皆已鎖定 1.5% 硬停損與 1.8% 分批停利規則",
            ],
            "hypotheses": [
                "觀察未來 5 日被 VETO 的標的在 09:15–10:30 的實際最大回撤，驗證否決閾值是否過嚴"
            ],
        }
