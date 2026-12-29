from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List


def _clamp(val: float, lo: float = 0.0, hi: float = 100.0) -> float:
    return max(lo, min(hi, val))


def _round_px(val: float) -> float:
    if val <= 0:
        return 0.0
    if val >= 1000:
        return round(val / 5.0) * 5.0
    if val >= 500:
        return round(val, 0)
    if val >= 100:
        return round(val * 2.0) / 2.0
    if val >= 50:
        return round(val, 1)
    return round(val, 2)


@dataclass
class SwingCommitteeEngine:
    """6 角色閘門式（Gatekeeping）中長線 AI 投研委員會引擎"""

    min_rr_ratio: float = 2.0
    max_single_weight_pct: float = 15.0
    max_total_exposure_pct: float = 80.0
    max_daily_loss_pct: float = 3.0

    def evaluate_stock(
        self,
        stock: Dict[str, Any],
        regime: str = "neutral",
        current_exposure_pct: float = 0.0,
        daily_pnl_pct: float = 0.0,
    ) -> Dict[str, Any]:
        code = str(stock.get("code") or "").strip()
        name = str(stock.get("name") or code).strip()
        is_etf = code.startswith("00")

        price = float(stock.get("price") or stock.get("close") or 0.0)
        ma60 = float(stock.get("ma60") or price)
        fib_618 = float(stock.get("fib_618") or (price * 0.92 if price > 0 else 0.0))
        pct_change = float(stock.get("pct_change") or 0.0)
        vol_ratio = float(stock.get("vol_ratio") or 1.0)  # 若上游未提供則預設 1.0

        rev_yoy = stock.get("revenue_yoy_pct")
        pe = stock.get("pe_ratio")
        news_risk = str(stock.get("news_risk") or "medium").lower()
        headline = str(stock.get("headline") or "近期無重大新聞標題").strip()

        reasons: List[str] = []
        failed_gates: List[str] = []

        # ── 1. 機會掃描員（Scout）──────────────────────────
        scout_score = 55.0
        if vol_ratio >= 2.0:
            scout_score += 20
            reasons.append(f"Scout：量能放大 {vol_ratio:.1f} 倍（符合異動門檻）")
        elif vol_ratio >= 1.3:
            scout_score += 10
            reasons.append(f"Scout：量能溫和放大 {vol_ratio:.1f} 倍")
        else:
            reasons.append(f"Scout：量能平穩（{vol_ratio:.1f} 倍）")

        if abs(pct_change) >= 3.0:
            scout_score += 12 if pct_change > 0 else -5
            reasons.append(f"Scout：偵測價格異動 {pct_change:+.2f}%")
        scout_pass = (scout_score >= 55.0) or is_etf

        # ── 2. 新聞分析員（News）───────────────────────────
        news_score = 55.0
        if is_etf:
            news_score = 65.0
            reasons.append("News：ETF 具分散風險特性，事件風險中性偏低")
        else:
            if rev_yoy is not None:
                ry = float(rev_yoy)
                if ry >= 20:
                    news_score += 22
                    reasons.append(f"News/財報：月營收 YoY +{ry:.1f}%（強勁成長）")
                elif ry >= 5:
                    news_score += 12
                    reasons.append(f"News/財報：月營收 YoY +{ry:.1f}%（溫和成長）")
                elif ry <= -10:
                    news_score -= 22
                    reasons.append(f"News/財報：月營收 YoY {ry:.1f}%（衰退警示）")
            if pe is not None and float(pe) > 0:
                pe_v = float(pe)
                if pe_v <= 16:
                    news_score += 10
                elif pe_v >= 32:
                    news_score -= 12
                    reasons.append(f"News/估值：本益比 {pe_v:.1f} 倍（偏高）")

        if news_risk == "low":
            news_score += 15
            reasons.append(f"News：正向催化劑（{headline[:24]}）")
        elif news_risk == "high":
            news_score -= 28
            reasons.append(f"News：利空/風險事件（{headline[:24]}）")
        else:
            reasons.append(f"News：中性觀察（{headline[:24]}）")
        news_score = _clamp(news_score)
        news_pass = news_risk != "high" and news_score >= 45.0
        if not news_pass:
            failed_gates.append("NEWS")

        # ── 3. 市場情緒員（Sentiment）──────────────────────
        sentiment_score = 50.0 + pct_change * 4.0 + (12.0 if news_risk == "low" else (-18.0 if news_risk == "high" else 0.0))
        sentiment_score = _clamp(sentiment_score)
        is_hype = (sentiment_score >= 70.0 and vol_ratio < 1.2) or (abs(pct_change) >= 5.0 and vol_ratio < 1.1)
        if is_hype:
            reasons.append(f"Sentiment：情緒 {sentiment_score:.0f} 但量能未跟上，標記為 HYPE（炒作警示）")
            failed_gates.append("SENTIMENT_HYPE")
        else:
            reasons.append(f"Sentiment：情緒分數 {sentiment_score:.0f}/100（無明顯量價背離炒作）")
        sentiment_pass = not is_hype and sentiment_score >= 35.0
        if not sentiment_pass and "SENTIMENT_HYPE" not in failed_gates:
            failed_gates.append("SENTIMENT")

        # ── 4. 圖表分析員（Charts）─────────────────────────
        bias_ma60 = ((price - ma60) / ma60 * 100.0) if (price > 0 and ma60 > 0) else 0.0
        if price > 0 and ma60 > 0:
            if -6.0 <= bias_ma60 <= 4.0:
                charts_score = 80.0
                reasons.append(f"Charts：貼近季線（乖離 {bias_ma60:+.1f}%），具低接優勢")
            elif 4.0 < bias_ma60 <= 12.0:
                charts_score = 68.0
                reasons.append(f"Charts：站穩季線（乖離 {bias_ma60:+.1f}%），趨勢健康")
            elif bias_ma60 > 12.0:
                charts_score = 42.0
                reasons.append(f"Charts：正乖離過大（{bias_ma60:+.1f}%），不宜追高")
            else:
                charts_score = 32.0
                reasons.append(f"Charts：跌破季線（乖離 {bias_ma60:+.1f}%），結構轉弱")
        else:
            charts_score = 50.0
            reasons.append("Charts：報價不足")

        support_base = min(ma60, fib_618) if (ma60 > 0 and fib_618 > 0) else (price * 0.94 if price > 0 else 0.0)
        entry_low = _round_px(support_base * 0.99)
        entry_high = _round_px(max(support_base * 1.015, min(price, ma60 * 1.02))) if price > 0 else 0.0
        entry_price = _round_px((entry_low + entry_high) / 2.0) if (entry_low > 0 and entry_high > 0) else _round_px(price)
        add_on_price = _round_px(max(price * 1.03, ma60 * 1.05)) if price > 0 else 0.0
        reduce_price = _round_px(max(price * 1.12, ma60 * 1.15)) if price > 0 else 0.0
        exit_price = _round_px(min(support_base * 0.94, ma60 * 0.92)) if price > 0 else 0.0

        # 風險報酬比（Risk / Reward）
        risk_per_share = max(0.01, (price - exit_price)) if price > exit_price else 0.0
        reward_per_share = max(0.0, (reduce_price - price)) if reduce_price > price else 0.0
        rr_ratio = round(reward_per_share / risk_per_share, 2) if risk_per_share > 0 else 0.0
        charts_pass = (charts_score >= 50.0) and (rr_ratio >= self.min_rr_ratio)
        if not charts_pass:
            failed_gates.append(f"CHARTS_RR({rr_ratio:.2f})")

        # ── 5. 風險管理員（Risk）───────────────────────────
        risk_status = "APPROVE"
        suggested_weight_pct = self.max_single_weight_pct
        if daily_pnl_pct <= -self.max_daily_loss_pct:
            risk_status = "REJECT"
            suggested_weight_pct = 0.0
            failed_gates.append("RISK_DAILY_LOSS")
            reasons.append(f"Risk：單日虧損達 {daily_pnl_pct:.2f}%，觸發停手閥")
        elif current_exposure_pct >= self.max_total_exposure_pct:
            risk_status = "REJECT"
            suggested_weight_pct = 0.0
            failed_gates.append("RISK_EXPOSURE")
            reasons.append(f"Risk：總曝險 {current_exposure_pct:.1f}% 已達上限 {self.max_total_exposure_pct:.0f}%")
        elif current_exposure_pct + self.max_single_weight_pct > self.max_total_exposure_pct or bias_ma60 > 12.0:
            risk_status = "REDUCE"
            suggested_weight_pct = round(self.max_single_weight_pct * 0.5, 1)
            reasons.append(f"Risk：曝險或乖離偏高，部位縮半至 {suggested_weight_pct:.1f}%")
        else:
            reasons.append(f"Risk：通過（單筆建議上限 {suggested_weight_pct:.1f}%）")

        risk_pass = risk_status != "REJECT"

        # ── 6. 最終決策員（Decision / Gatekeeping）──────────
        regime_adj = 4.0 if regime == "bull" else (-6.0 if regime == "bear" else 0.0)
        total_score = _clamp(
            scout_score * 0.15
            + news_score * 0.25
            + sentiment_score * 0.15
            + charts_score * 0.30
            + (80.0 if risk_status == "APPROVE" else (55.0 if risk_status == "REDUCE" else 20.0)) * 0.15
            + regime_adj
        )

        # 只要任一關卡未過，不可給 STRONG_BUY / BUY
        if risk_status == "REJECT" or (not news_pass and bias_ma60 < -6.0):
            decision = "REJECTED"
            rating = "EXIT" if bias_ma60 < -8.0 else "HOLD"
            action_group = "REDUCE_WATCH" if bias_ma60 < -8.0 else "HOLD_CORE"
            suggested_weight_pct = 0.0
        elif not failed_gates and total_score >= 70.0 and risk_status == "APPROVE":
            decision = "APPROVED"
            rating = "STRONG_BUY"
            action_group = "ENTRY_POTENTIAL"
        elif len(failed_gates) == 0 and total_score >= 60.0 and risk_status == "APPROVE":
            decision = "APPROVED"
            rating = "BUY"
            action_group = "ENTRY_POTENTIAL"
        elif len(failed_gates) <= 1 and total_score >= 52.0 and risk_pass:
            decision = "REDUCED"
            rating = "HOLD"
            action_group = "HOLD_CORE"
            suggested_weight_pct = round(self.max_single_weight_pct * 0.5, 1)
        elif total_score < 42.0 or bias_ma60 > 15.0:
            decision = "REJECTED"
            rating = "REDUCE" if bias_ma60 > 15.0 else "EXIT"
            action_group = "REDUCE_WATCH"
            suggested_weight_pct = 0.0
        else:
            decision = "REDUCED" if total_score >= 48.0 else "REJECTED"
            rating = "HOLD"
            action_group = "HOLD_CORE"

        thesis = (
            f"{name} [{decision}] 總分 {total_score:.1f}｜RR 1:{rr_ratio:.2f}｜"
            f"建議倉位 {suggested_weight_pct:.1f}%｜"
            f"建倉 {entry_price:.2f} / 增倉 {add_on_price:.2f} / "
            f"減倉 {reduce_price:.2f} / 平倉 {exit_price:.2f}"
        )

        return {
            "code": code,
            "name": name,
            "price": round(price, 2),
            "ma60": round(ma60, 2),
            "fib_618": round(fib_618, 2),
            "bias_ma60_pct": round(bias_ma60, 2),
            "pct_change": round(pct_change, 2),
            "vol_ratio": round(vol_ratio, 2),
            "revenue_yoy_pct": rev_yoy,
            "pe_ratio": pe,
            "news_risk": news_risk,
            "headline": headline,
            "risk_reward_ratio": rr_ratio,
            "suggested_weight_pct": suggested_weight_pct,
            "failed_gates": failed_gates,
            "team_reports": {
                "scout": {"score": round(scout_score, 1), "pass": scout_pass},
                "news": {"score": round(news_score, 1), "pass": news_pass},
                "sentiment": {"score": round(sentiment_score, 1), "pass": sentiment_pass, "is_hype": is_hype},
                "charts": {"score": round(charts_score, 1), "pass": charts_pass, "rr_ratio": rr_ratio},
                "risk": {"status": risk_status, "pass": risk_pass, "weight_pct": suggested_weight_pct},
            },
            "scores": {
                "scout": round(scout_score, 1),
                "news": round(news_score, 1),
                "sentiment": round(sentiment_score, 1),
                "kline": round(charts_score, 1),
                "financial": round(news_score, 1),
            },
            "total_score": round(total_score, 1),
            "decision": decision,  # APPROVED | REDUCED | REJECTED
            "cio_rating": rating,
            "action_group": action_group,
            "entry_price": entry_price,
            "buy_zone": [entry_low, entry_high],
            "add_on_price": add_on_price,
            "reduce_price": reduce_price,
            "exit_price": exit_price,
            "invalidation_price": exit_price,
            "reasons": reasons,
            "thesis": thesis,
        }

    def review_portfolio(
        self,
        stocks: List[Dict[str, Any]],
        regime: str = "neutral",
        current_exposure_pct: float = 0.0,
        daily_pnl_pct: float = 0.0,
    ) -> List[Dict[str, Any]]:
        reviews = [
            self.evaluate_stock(
                s,
                regime=regime,
                current_exposure_pct=current_exposure_pct,
                daily_pnl_pct=daily_pnl_pct,
            )
            for s in stocks
            if s.get("code")
        ]
        reviews.sort(key=lambda x: (x["decision"] == "APPROVED", x["total_score"]), reverse=True)
        return reviews
