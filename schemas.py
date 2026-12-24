from __future__ import annotations

from datetime import datetime
from typing import Dict, List, Literal, Optional
from pydantic import BaseModel, Field, model_validator


class DeterministicMetrics(BaseModel):
    direction: Literal["LONG", "SHORT"] = "LONG"
    entry_ref: float = Field(..., gt=0)
    cost_pct: float = Field(default=0.435, ge=0)
    fib_0618_dist_pct: float = 0.0
    ma5: Optional[float] = None
    ma20: Optional[float] = None
    volume_ratio: Optional[float] = None
    bos_confirmed: bool = False
    hard_stop_loss: float = Field(..., gt=0)
    partial_tp_1: float = Field(..., gt=0)
    target_1272: Optional[float] = None


class ScoutReport(BaseModel):
    market_regime: Literal["RISK_ON", "NEUTRAL", "RISK_OFF"] = "NEUTRAL"
    liquidity_ok: bool = True
    flags: List[str] = Field(default_factory=list)


class DebateResult(BaseModel):
    bull_points: List[str] = Field(default_factory=list, max_length=4)
    bear_points: List[str] = Field(default_factory=list, max_length=4)
    invalidation_trigger: str = ""


class CroDecision(BaseModel):
    verdict: Literal["APPROVE", "REDUCE", "VETO"] = "VETO"
    position_scale: float = Field(default=0.0, ge=0.0, le=1.0)
    veto_reasons: List[str] = Field(default_factory=list)
    caution_notes: List[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def enforce_scale_rules(self) -> "CroDecision":
        if self.verdict == "VETO":
            self.position_scale = 0.0
        elif self.verdict == "REDUCE" and self.position_scale > 0.5:
            self.position_scale = 0.5
        return self


class CommitteeDecision(BaseModel):
    run_id: str
    timestamp: str = Field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    symbol: str
    name: str = ""
    source_bots: List[str] = Field(default_factory=list)
    deterministic_metrics: DeterministicMetrics
    scout_report: ScoutReport
    debate: DebateResult
    cro_decision: CroDecision
    fallback_used: bool = False


class BotProposal(BaseModel):
    bot_id: Literal["Bot_A", "Bot_B", "Bot_C"]
    symbol: str
    name: str = ""
    direction: Literal["LONG", "SHORT"] = "LONG"
    entry_ref: float
    cost_pct: float = 0.435
    fib_0618_dist_pct: float = 0.0
    ma5: Optional[float] = None
    ma20: Optional[float] = None
    volume_ratio: Optional[float] = None
    bos_confirmed: bool = False
    target_1272: Optional[float] = None
    liquidity_ok: bool = True
    flags: List[str] = Field(default_factory=list)


class BotDisciplineAudit(BaseModel):
    """單一 Bot 的回測紀律與評斷輸出。"""
    bot_id: Literal["Bot_A", "Bot_B", "Bot_C"]
    discipline_score: int = Field(ge=0, le=100)
    status: Literal["HEALTHY", "WATCH", "PROBATION"] = "WATCH"
    recommended_scale_cap: float = Field(ge=0.0, le=1.0)
    violations: List[str] = Field(default_factory=list)
    strengths: List[str] = Field(default_factory=list)
    weaknesses: List[str] = Field(default_factory=list)
    improvements: List[str] = Field(default_factory=list)


class PostmarketReviewPayload(BaseModel):
    summary: str
    highlights: List[str] = Field(default_factory=list)
    hypotheses: List[str] = Field(default_factory=list)
    bot_audits: Dict[str, BotDisciplineAudit] = Field(default_factory=dict)
