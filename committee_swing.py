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
    """中長線（Swing / 存股）5 維度 AI 投研委員會引擎"""

    def evaluate_stock(self, stock: Dict[str, Any], regime: str = "neutral") -> Dict[str, Any]:
        code = str(stock.get("code") or "").strip()
        name = str(stock.get("name") or code).strip()
        is_etf = code.startswith("00")

        price = float(stock.get("price") or stock.get("close") or 0.0)
        ma60 = float(stock.get("ma60") or price)
        fib_618 = float(stock.get("fib_618") or (price * 0.92 if price > 0 else 0.0))
        pct_change = float(stock.get("pct_change") or 0.0)

        rev_yoy = stock.get("revenue_yoy_pct")
        pe = stock.get("pe_ratio")
        news_risk = str(stock.get("news_risk") or "medium").lower()
        headline = str(stock.get("headline") or "近期無重大新聞標題").strip()

        reasons: List[str] = []

        # 1. 財報面（營收 YoY + P/E 估值）
        fin_score = 55.0
        if is_etf:
            fin_score = 65.0
            reasons.append("財報：ETF 具分散持股特性，基本面給中性偏正基準分")
        else:
            if rev_yoy is not None:
                ry = float(rev_yoy)
                if ry >= 20:
                    fin_score += 22
                    reasons.append(f"財報：月營收 YoY +{ry:.1f}%（強勁成長）")
                elif ry >= 5:
                    fin_score += 12
                    reasons.append(f"財報：月營收 YoY +{ry:.1f}%（溫和成長）")
                elif ry <= -10:
                    fin_score -= 22
                    reasons.append(f"財報：月營收 YoY {ry:.1f}%（明顯衰退警示）")
                else:
                    fin_score -= 5
                    reasons.append(f"財報：月營收 YoY {ry:.1f}%（動能持平）")
            else:
                reasons.append("財報：暫無最新月營收 YoY 資料")

            if pe is not None and float(pe) > 0:
                pe_v = float(pe)
                if pe_v <= 16:
                    fin_score += 12
                    reasons.append(f"估值：本益比 {pe_v:.1f} 倍（合理偏低）")
                elif pe_v >= 32:
                    fin_score -= 14
                    reasons.append(f"估值：本益比 {pe_v:.1f} 倍（評價偏高，留意回檔）")
                else:
                    reasons.append(f"估值：本益比 {pe_v:.1f} 倍（中性區間）")

        # 2. 法說會／時事新聞面
        news_score = 55.0
        if news_risk == "low":
            news_score = 78.0
            reasons.append(f"法說/時事：正向題材（{headline[:26]}）")
        elif news_risk == "high":
            news_score = 28.0
            reasons.append(f"法說/時事：出現風險關鍵字（{headline[:26]}）")
        else:
            reasons.append(f"法說/時事：中性觀察（{headline[:26]}）")

        # 3. 歷史 K 線位階（MA60 與 Fib 0.618）
        kline_score = 50.0
        bias_ma60 = ((price - ma60) / ma60 * 100.0) if (price > 0 and ma60 > 0) else 0.0
        if price > 0 and ma60 > 0:
            if -6.0 <= bias_ma60 <= 4.0:
                kline_score = 78.0
                reasons.append(f"K線：股價貼近季線（乖離 {bias_ma60:+.1f}%），具中長線低接價值")
            elif 4.0 < bias_ma60 <= 12.0:
                kline_score = 68.0
                reasons.append(f"K線：站穩季線上方（乖離 {bias_ma60:+.1f}%），多頭結構健康")
            elif bias_ma60 > 12.0:
                kline_score = 42.0
                reasons.append(f"K線：季線正乖離過大（{bias_ma60:+.1f}%），不宜追高、留意獲利調節")
            else:
                kline_score = 32.0
                reasons.append(f"K線：跌破季線下方（乖離 {bias_ma60:+.1f}%），中長線趨勢轉弱")
        else:
            reasons.append("K線：報價不足，暫以中性計分")

        # 4. 價量動能
        pv_score = 55.0
        if pct_change >= 3.0:
            pv_score = 72.0 if bias_ma60 <= 12.0 else 48.0
            reasons.append(f"價量：短線強勢上漲 {pct_change:+.2f}%")
        elif pct_change <= -3.0:
            pv_score = 42.0 if bias_ma60 < -6.0 else 60.0
            reasons.append(f"價量：短線拉回 {pct_change:+.2f}%")
        else:
            reasons.append(f"價量：當日波動溫和（{pct_change:+.2f}%）")

        # 5. 市場環境調節
        regime_adj = 4.0 if regime == "bull" else (-6.0 if regime == "bear" else 0.0)

        # 加權總分
        total_score = _clamp(
            fin_score * 0.30
            + news_score * 0.20
            + kline_score * 0.30
            + pv_score * 0.20
            + regime_adj
        )

        # 計算中長線關鍵價位
        support_base = min(ma60, fib_618) if (ma60 > 0 and fib_618 > 0) else (price * 0.94 if price > 0 else 0.0)
        entry_low = _round_px(support_base * 0.99)
        entry_high = _round_px(max(support_base * 1.015, min(price, ma60 * 1.02))) if price > 0 else 0.0
        entry_price = _round_px((entry_low + entry_high) / 2.0) if (entry_low > 0 and entry_high > 0) else _round_px(price)
        add_on_price = _round_px(max(price * 1.03, ma60 * 1.05)) if price > 0 else 0.0
        reduce_price = _round_px(max(price * 1.12, ma60 * 1.15)) if price > 0 else 0.0
        exit_price = _round_px(min(support_base * 0.94, ma60 * 0.92)) if price > 0 else 0.0

        # 評級與分組
        if total_score >= 70.0 and bias_ma60 <= 12.0:
            rating = "STRONG_BUY"
            action_group = "ENTRY_POTENTIAL"
        elif total_score >= 60.0 and bias_ma60 <= 10.0:
            rating = "BUY"
            action_group = "ENTRY_POTENTIAL"
        elif total_score < 42.0 or (bias_ma60 < -8.0 and news_risk == "high"):
            rating = "EXIT"
            action_group = "REDUCE_WATCH"
        elif total_score < 50.0 or bias_ma60 > 15.0:
            rating = "REDUCE"
            action_group = "REDUCE_WATCH"
        else:
            rating = "HOLD"
            action_group = "HOLD_CORE"

        thesis = (
            f"{name} 綜合評分 {total_score:.1f}（{rating}）｜"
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
            "revenue_yoy_pct": rev_yoy,
            "pe_ratio": pe,
            "news_risk": news_risk,
            "headline": headline,
            "scores": {
                "financial": round(fin_score, 1),
                "news": round(news_score, 1),
                "kline": round(kline_score, 1),
                "price_volume": round(pv_score, 1),
            },
            "total_score": round(total_score, 1),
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

    def review_portfolio(self, stocks: List[Dict[str, Any]], regime: str = "neutral") -> List[Dict[str, Any]]:
        reviews = [self.evaluate_stock(s, regime=regime) for s in stocks if s.get("code")]
        reviews.sort(key=lambda x: x["total_score"], reverse=True)
        return reviews
