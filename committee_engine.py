from __future__ import annotations

import json
import os
from typing import List, Optional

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

    def _normalize_bot_id(self, raw: object) -> str:
        s = str(raw or "").upper().replace("-", "_").replace(" ", "_")
        if s.startswith("BOT_A") or s == "A":
            return "Bot_A"
        if s.startswith("BOT_B") or s == "B":
            return "Bot_B"
        if s.startswith("BOT_C") or s.startswith("BOT_D") or s in ("C", "D"):
            return "Bot_C"
        return "Bot_A"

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

        debate_raw = self._call_llm_json(DEBATE_SYSTEM_PROMPT, payload)
        debate = None
        if debate_raw:
            try:
                debate = DebateResult.model_validate(debate_raw)
            except Exception:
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
            cro = None
            if cro_raw:
                try:
                    cro = CroDecision.model_validate(cro_raw)
                except Exception:
                    cro = None

            if cro is None:
                fallback_used = True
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

    def audit_bot_discipline(self, backtest_records: Optional[List[dict]] = None) -> dict:
        """先用確定性規則算各 Bot 紀律分數與權重上限，避免只靠 LLM 猜測。"""
        by_bot: dict = {}
        for row in backtest_records or []:
            if isinstance(row, dict):
                bid = self._normalize_bot_id(
                    row.get("bot_id") or row.get("bot") or row.get("strategy") or row.get("name")
                )
                by_bot[bid] = row

        audits = {}
        for bot_id in ("Bot_A", "Bot_B", "Bot_C"):
            r = by_bot.get(bot_id, {})
            score = 100
            violations: List[str] = []
            strengths: List[str] = []
            weaknesses: List[str] = []
            improvements: List[str] = []

            trades = r.get("trades") or r.get("samples")
            if isinstance(trades, (int, float)) and trades < 20:
                score -= 15
                violations.append(f"回測樣本數偏少（{int(trades)} 筆 < 20）")
                improvements.append("延長回測區間或納入更多 09:15–10:30 震盪日樣本後再調參")

            mdd_raw = r.get("max_drawdown") if r.get("max_drawdown") is not None else r.get("mdd")
            try:
                mdd_val = abs(float(mdd_raw))
                if mdd_val > 8.0:
                    score -= 25
                    violations.append(f"最大回撤偏深（{mdd_val:.2f}% > 8%）")
                    improvements.append("搭配大盤/夜盤濾網，連虧 2 筆當日降為 0.5x 倉位")
            except Exception:
                weaknesses.append("缺少最大回撤（MDD）數值")

            stop_compliance = r.get("stop_loss_compliance")
            if isinstance(stop_compliance, (int, float)) and stop_compliance < 0.95:
                score -= 30
                violations.append(f"1.5% 硬停損遵守率不足（{stop_compliance*100:.1f}%）")
                improvements.append("改為程式自動觸發市價/保護停損，禁止人工凹單")

            overnight_holds = r.get("overnight_holds")
            if isinstance(overnight_holds, (int, float)) and overnight_holds > 0:
                score -= 25
                violations.append(f"出現收盤未平倉/留倉 {int(overnight_holds)} 次")
                improvements.append("13:20 前強制平倉檢查，嚴守當沖不留倉紀律")

            if not r:
                score = 50
                weaknesses.append("尚未取得該 Bot 的回測報告紀錄")
                improvements.append("先跑完 Backtest Multi Bots 產出 backtest_report.json 再評估權重")
            else:
                win_rate = r.get("win_rate")
                if win_rate is not None:
                    strengths.append(f"已累積回測紀錄（勝率：{win_rate}）")
                if not violations:
                    strengths.append("回測期間未檢出明顯停損或留倉違規")

            if not weaknesses:
                weaknesses.append("需持續驗證 0.435% 成本與滑價在極端盤勢下的穩定度")
            if not improvements:
                improvements.append("維持 1.5% 硬停損與 1.8% 分批停利，每週抽檢被 VETO 標的的事後走勢")

            score = max(0, min(100, score))
            if score >= 80:
                status, cap = "HEALTHY", 1.0
            elif score >= 55:
                status, cap = "WATCH", 0.5
            else:
                status, cap = "PROBATION", 0.0

            audits[bot_id] = {
                "bot_id": bot_id,
                "discipline_score": score,
                "status": status,
                "recommended_scale_cap": cap,
                "violations": violations,
                "strengths": strengths,
                "weaknesses": weaknesses,
                "improvements": improvements,
            }
        return audits


    def review_backtest(self, backtest_records: Optional[List[dict]] = None) -> dict:
        """針對回測leaderboard與各 Bot 紀律指標產出客觀評論、風險與調參建議。"""
        audits = self.audit_bot_discipline(backtest_records)
        rows = [r for r in (backtest_records or []) if isinstance(r, dict)]
        by_bot = {}
        for r in rows:
            bid = self._normalize_bot_id(
                r.get("bot_id") or r.get("bot") or r.get("strategy") or r.get("name")
            )
            by_bot[bid] = r

        summaries = []
        recommendations = []
        for bot_id in ("Bot_A", "Bot_B", "Bot_C"):
            r = by_bot.get(bot_id, {})
            a = audits[bot_id]
            trades = r.get("total_trades", r.get("trades", 0))
            win_rate = r.get("win_rate", 0.0)
            pf = r.get("profit_factor", None)
            ret_pct = r.get("return_pct", 0.0)
            mdd = r.get("max_drawdown_pct", r.get("max_drawdown", 0.0))
            summaries.append({
                "bot_id": bot_id,
                "label": r.get("label", bot_id),
                "total_trades": trades,
                "win_rate": win_rate,
                "profit_factor": pf,
                "return_pct": ret_pct,
                "max_drawdown_pct": mdd,
                "discipline_score": a["discipline_score"],
                "status": a["status"],
                "recommended_scale_cap": a["recommended_scale_cap"],
            })
            if pf is not None and float(pf) < 1.0:
                recommendations.append(
                    f"{bot_id} 獲利因子 {pf} < 1.0（報酬 {ret_pct}%），建議收緊 09:15 後 BOS 確認與成本覆蓋門檻，暫維持 {a['recommended_scale_cap']}x 權重。"
                )
            elif not r:
                recommendations.append(f"{bot_id} 尚缺回測數據，先執行 Backtest Multi Bots 再開放放大倉位。")
            else:
                recommendations.append(
                    f"{bot_id} 紀律分數 {a['discipline_score']}（{a['status']}），維持 1.5% 硬停損與 1.8% 分批停利。"
                )

        best_pf_row = max(
            [x for x in summaries if isinstance(x.get("profit_factor"), (int, float))],
            key=lambda x: x["profit_factor"],
            default=None,
        )
        headline = (
            f"回測最佳獲利因子為 {best_pf_row['bot_id']}（PF {best_pf_row['profit_factor']}，MDD {best_pf_row['max_drawdown_pct']}%）。"
            if best_pf_row
            else "尚未取得完整回測績效，請先執行 Backtest Multi Bots。"
        )
        return {
            "headline": headline,
            "bots": summaries,
            "recommendations": recommendations,
        }

    def review_postmarket(
        self,
        decisions: List[CommitteeDecision],
        backtest_records: Optional[List[dict]] = None,
    ) -> dict:
        total = len(decisions)
        counts = {"APPROVE": 0, "REDUCE": 0, "VETO": 0}
        for d in decisions:
            counts[d.cro_decision.verdict] += 1

        base_audits = self.audit_bot_discipline(backtest_records)

        llm_res = self._call_llm_json(
            POSTMARKET_SYSTEM_PROMPT,
            {
                "total": total,
                "counts": counts,
                "decisions": [d.model_dump() for d in decisions],
                "bot_discipline_baseline": base_audits,
            },
        )

        if llm_res and isinstance(llm_res, dict) and "summary" in llm_res:
            merged_audits = dict(base_audits)
            llm_audits = llm_res.get("bot_audits") or {}
            if isinstance(llm_audits, dict):
                for bot_id, base in base_audits.items():
                    override = llm_audits.get(bot_id)
                    if isinstance(override, dict):
                        merged_audits[bot_id] = {
                            **base,
                            "strengths": override.get("strengths") or base["strengths"],
                            "weaknesses": override.get("weaknesses") or base["weaknesses"],
                            "violations": sorted(list({*base["violations"], *(override.get("violations") or [])})),
                            "improvements": override.get("improvements") or base["improvements"],
                        }
            backtest_review = self.review_backtest(backtest_records)
            return {
                "summary": llm_res.get("summary", ""),
                "highlights": llm_res.get("highlights") or [],
                "hypotheses": llm_res.get("hypotheses") or [],
                "bot_audits": merged_audits,
                "backtest_review": backtest_review,
            }

        backtest_review = self.review_backtest(backtest_records)
        return {
            "summary": f"今日共審查 {total} 檔提案：通過 {counts['APPROVE']}、減碼 {counts['REDUCE']}、否決 {counts['VETO']}。",
            "highlights": [
                f"風控長成功攔截 {counts['VETO']} 筆不符合條件或結構未確認的提案",
                "已同步 Bot A / Bot B / Bot C 回測紀律基線評斷",
            ],
            "hypotheses": [
                "對紀律分數最低的 Bot 限制 0.5x 倉位觀察 5 個交易日，比較淨損益與 MDD 變化"
            ],
            "bot_audits": base_audits,
            "backtest_review": backtest_review,
        }
