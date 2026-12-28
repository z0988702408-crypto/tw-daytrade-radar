from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List


@dataclass
class DimensionScore:
    name: str
    score: float  # 0 ~ 100
    rating: str   # BULLISH / NEUTRAL / BEARISH
    summary: str
    key_points: List[str] = field(default_factory=list)


@dataclass
class SwingResearchReport:
    code: str
    name: str
    price: float
    regime: str
    dimensions: Dict[str, DimensionScore]
    cio_rating: str       # STRONG_BUY / BUY / HOLD / REDUCE / EXIT
    target_weight_pct: float
    buy_zone: List[float]
    invalidation_price: float
    thesis: str
    catalysts: List[str] = field(default_factory=list)
    risks: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "code": self.code,
            "name": self.name,
            "price": self.price,
            "regime": self.regime,
            "cio_rating": self.cio_rating,
            "target_weight_pct": self.target_weight_pct,
            "buy_zone": self.buy_zone,
            "invalidation_price": self.invalidation_price,
            "thesis": self.thesis,
            "catalysts": self.catalysts,
            "risks": self.risks,
            "dimensions": {
                k: {
                    "name": v.name,
                    "score": v.score,
                    "rating": v.rating,
                    "summary": v.summary,
                    "key_points": v.key_points,
                }
                for k, v in self.dimensions.items()
            },
        }
