from __future__ import annotations

from typing import Any, Dict, List
from schemas_swing import DimensionScore, SwingResearchReport


def _rating_from_score(score: float) -> str:
    if score >= 62:
        return "BULLISH"
    if score <= 42:
        return "BEARISH"
    return "NEUTRAL"


class SwingCommitteeEngine:
    """5 維度中長期投研委員會（價量、財報、法說、K線、時事）+ CIO 裁決。"""

    def analyze_stock(self, stock: Dict[str, Any], regime: str = "neutral") -> SwingResearchReport:
        code = str(stock.get("code") or "")
        name = str(stock.get("name") or code)
        price = float(stock.get("close") or stock.get("price") or 0.0)

        # 1. 價量與籌碼
        vol_ratio = float(stock.get("vol_ratio") or 1.0)
        inst_net = float(stock.get("inst_net_m") or 0.0)
        vol_score = max(0.0, min(100.0, 50.0 + (vol_ratio - 1.0) * 20.0 + (12.0 if inst_net > 0 else -8.0)))
        dims_volume = DimensionScore(
            name="價量與籌碼",
            score=round(vol_score, 1),
            rating=_rating_from_score(vol_score),
            summary=f"量比 {vol_ratio:.2f}x，法人淨流向 {inst_net:+.1f}M",
            key_points=[
                "量能溫和放大且法人連買有利波段續抱" if inst_net > 0 else "留意法人調節與量縮回測",
            ],
        )

        # 2. 財報與估值
        yoy = float(stock.get("revenue_yoy_pct") or 0.0)
        gm = float(stock.get("gross_margin_pct") or 0.0)
        pe = float(stock.get("pe_ratio") or 18.0)
        fund_score = max(0.0, min(100.0, 50.0 + yoy * 0.8 + (gm - 25.0) * 0.6 - max(0.0, pe - 25.0) * 0.7))
        dims_earnings = DimensionScore(
            name="財報與估值",
            score=round(fund_score, 1),
            rating=_rating_from_score(fund_score),
            summary=f"營收 YoY {yoy:+.1f}% · 毛利率 {gm:.1f}% · PE {pe:.1f}",
            key_points=[
                "基本面成長支撐中長期估值" if yoy >= 10 else "營收動能普通，需追蹤季報毛利",
            ],
        )

        # 3. 法說與產業展望
        guidance = str(stock.get("guidance_tone") or "neutral").lower()
        call_score = 72.0 if guidance == "positive" else (35.0 if guidance == "negative" else 52.0)
        dims_call = DimensionScore(
            name="法說與展望",
            score=call_score,
            rating=_rating_from_score(call_score),
            summary=f"法說口徑：{guidance}",
            key_points=[str(stock.get("catalyst") or "追蹤下季產能利用率與資本支出")],
        )

        # 4. K 線與結構（MA60 / Fib 0.618）
        ma60 = float(stock.get("ma60") or price or 1.0)
        fib_618 = float(stock.get("fib_618") or price * 0.92)
        above_ma60 = price >= ma60
        chart_score = 70.0 if above_ma60 else 40.0
        dims_chart = DimensionScore(
            name="K線與結構",
            score=chart_score,
            rating=_rating_from_score(chart_score),
            summary=f"MA60 {ma60:.2f} · Fib 0.618 {fib_618:.2f}",
            key_points=[
                "站上季線維持多頭結構" if above_ma60 else "跌破季線，等待重新站回或低接",
            ],
        )

        # 5. 時事與總經
        news_risk = str(stock.get("news_risk") or "medium").lower()
        news_score = 70.0 if news_risk == "low" else (35.0 if news_risk == "high" else 55.0)
        dims_news = DimensionScore(
            name="時事與總經",
            score=news_score,
            rating=_rating_from_score(news_score),
            summary=f"事件風險：{news_risk} · 市場 Regime：{regime}",
            key_points=[str(stock.get("headline") or "留意匯率、美股科技與政策公告")],
        )

        dimensions = {
            "volume": dims_volume,
            "earnings": dims_earnings,
            "earnings_call": dims_call,
            "chart": dims_chart,
            "news": dims_news,
        }

        weighted = (
            dims_earnings.score * 0.30
            + dims_call.score * 0.20
            + dims_chart.score * 0.20
            + dims_volume.score * 0.15
            + dims_news.score * 0.15
        )

        if regime == "bear" and weighted < 75:
            cio_rating, weight = "REDUCE", 5.0
        elif weighted >= 72:
            cio_rating, weight = "STRONG_BUY", 15.0
        elif weighted >= 60:
            cio_rating, weight = "BUY", 10.0
        elif weighted >= 46:
            cio_rating, weight = "HOLD", 8.0
        else:
            cio_rating, weight = "EXIT", 0.0

        low_buy = round(min(price * 0.95, fib_618), 2) if price > 0 else 0.0
        high_buy = round(max(price * 0.99, ma60), 2) if price > 0 else 0.0
        invalidation = round(min(ma60 * 0.93, price * 0.88), 2) if price > 0 else 0.0

        return SwingResearchReport(
            code=code,
            name=name,
            price=price,
            regime=regime,
            dimensions=dimensions,
            cio_rating=cio_rating,
            target_weight_pct=weight,
            buy_zone=[low_buy, high_buy],
            invalidation_price=invalidation,
            thesis=f"{name} 綜合投研分數 {weighted:.1f}，建議評級 {cio_rating}。",
            catalysts=[str(stock.get("catalyst") or "月營收與法說更新")],
            risks=[f"跌破 {invalidation:.2f} 視為結構／論點失效"],
        )

    def review_portfolio(self, stocks: List[Dict[str, Any]], regime: str = "neutral") -> List[Dict[str, Any]]:
        return [self.analyze_stock(s, regime=regime).to_dict() for s in stocks]
