from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List


@dataclass
class SwingBotConfig:
    bot_id: str
    label: str
    style: str               # trend_growth | fib_pullback | core_etf
    target_weight_pct: float # 單檔上限
    trail_stop_pct: float    # 移動停利回檔 %
    max_hold_days: int       # 參考持有天數上限（0 表示無硬性到期）
    initial_capital: float = 1_000_000.0


SWING_BOTS: Dict[str, SwingBotConfig] = {
    "bot_a": SwingBotConfig(
        bot_id="bot_a",
        label="Bot-A 趨勢成長組",
        style="trend_growth",
        target_weight_pct=15.0,
        trail_stop_pct=14.0,
        max_hold_days=180,
    ),
    "bot_b": SwingBotConfig(
        bot_id="bot_b",
        label="Bot-B 斐波低接組",
        style="fib_pullback",
        target_weight_pct=12.0,
        trail_stop_pct=12.0,
        max_hold_days=120,
    ),
    "bot_c": SwingBotConfig(
        bot_id="bot_c",
        label="Bot-C 存股核心組",
        style="core_etf",
        target_weight_pct=25.0,
        trail_stop_pct=18.0,
        max_hold_days=0,
    ),
}


@dataclass
class Position:
    code: str
    name: str
    shares: int
    avg_cost: float
    highest_px: float
    entry_day: str

    def market_value(self, px: float) -> float:
        return self.shares * px

    def unrealized_pnl(self, px: float) -> float:
        return (px - self.avg_cost) * self.shares


def should_enter_swing(bot: SwingBotConfig, closes: List[float], idx: int) -> bool:
    if idx < 60:
        return False
    px = closes[idx]
    ma20 = sum(closes[idx - 19 : idx + 1]) / 20.0
    ma60 = sum(closes[idx - 59 : idx + 1]) / 60.0
    if bot.style == "trend_growth":
        return px > ma60 and ma20 >= ma60
    if bot.style == "fib_pullback":
        win_high = max(closes[idx - 59 : idx + 1])
        win_low = min(closes[idx - 59 : idx + 1])
        fib_618 = win_high - (win_high - win_low) * 0.618
        return px >= ma60 * 0.96 and px <= fib_618 * 1.03
    # core_etf
    return px >= ma60 * 0.94


def should_exit_swing(bot: SwingBotConfig, pos: Position, px: float, closes: List[float], idx: int) -> bool:
    ma60 = sum(closes[idx - 59 : idx + 1]) / 60.0 if idx >= 59 else px
    drawdown_from_peak = (pos.highest_px - px) / pos.highest_px * 100.0 if pos.highest_px > 0 else 0.0
    if bot.style == "core_etf":
        return drawdown_from_peak >= bot.trail_stop_pct * 1.4
    return drawdown_from_peak >= bot.trail_stop_pct or (bot.style == "trend_growth" and px < ma60 * 0.97)
