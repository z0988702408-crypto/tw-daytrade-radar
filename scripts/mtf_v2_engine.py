from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import requests

TZ_TW = timezone(timedelta(hours=8))
HEADERS = {"User-Agent": "Mozilla/5.0"}
MTF_CACHE_DIR = Path("data/cache/mtf")


def _save_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def to_yf_symbol(code: str) -> str:
    code = str(code).strip()
    if code.endswith(".TW") or code.endswith(".TWO"):
        return code
    return f"{code}.TW"


def trend_from_closes(closes: List[float], fast: int = 5, slow: int = 20) -> str:
    if len(closes) < 3:
        return "neutral"
    last = closes[-1]
    ma_f = sum(closes[-fast:]) / len(closes[-fast:])
    ma_s = sum(closes[-slow:]) / len(closes[-slow:])
    if last > ma_f and ma_f >= ma_s:
        return "bull"
    if last < ma_f and ma_f <= ma_s:
        return "bear"
    return "neutral"


def _fetch_yf_ohlcv(code: str, interval: str, range_str: str) -> List[Dict[str, Any]]:
    sym = to_yf_symbol(code)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?interval={interval}&range={range_str}"
    try:
        r = requests.get(url, headers=HEADERS, timeout=12)
        res = r.json()["chart"]["result"][0]
        ts = res.get("timestamp", [])
        q = res["indicators"]["quote"][0]
        rows: List[Dict[str, Any]] = []
        for t, o, h, l, c, v in zip(
            ts,
            q.get("open", []),
            q.get("high", []),
            q.get("low", []),
            q.get("close", []),
            q.get("volume", []),
        ):
            if None in (t, o, h, l, c):
                continue
            dt = datetime.fromtimestamp(t, TZ_TW)
            rows.append(
                {
                    "date": dt.strftime("%Y-%m-%d"),
                    "open": float(o),
                    "high": float(h),
                    "low": float(l),
                    "close": float(c),
                    "volume": float(v) if v is not None else 0.0,
                }
            )
        return rows
    except Exception:
        return []


def fetch_mtf_context(
    code: str,
    use_cache: bool = True,
    cache_ttl_hours: int = 12,
) -> Dict[str, Any]:
    cache_file = MTF_CACHE_DIR / f"{code}.json"
    if use_cache and cache_file.exists():
        try:
            raw = json.loads(cache_file.read_text(encoding="utf-8"))
            cached_at = float(raw.get("cached_at_ts") or 0.0)
            if (datetime.now(TZ_TW).timestamp() - cached_at) / 3600.0 <= cache_ttl_hours:
                return raw
        except Exception:
            pass

    d_rows = _fetch_yf_ohlcv(code, "1d", "1y")
    w_rows = _fetch_yf_ohlcv(code, "1wk", "2y")
    m_rows = _fetch_yf_ohlcv(code, "1mo", "5y")

    ctx = {
        "code": code,
        "cached_at_ts": datetime.now(TZ_TW).timestamp(),
        "d": d_rows,
        "w": w_rows,
        "m": m_rows,
    }
    if use_cache and (d_rows or w_rows or m_rows):
        try:
            _save_json(cache_file, ctx)
        except Exception:
            pass
    return ctx


def get_mtf_snapshot_before_day(mtf_ctx: Dict[str, Any], day: Optional[str] = None) -> Dict[str, Any]:
    if day:
        d_hist = [r for r in (mtf_ctx.get("d") or []) if r["date"] < day]
        w_hist = [r for r in (mtf_ctx.get("w") or []) if r["date"] < day]
        m_hist = [r for r in (mtf_ctx.get("m") or []) if r["date"] < day]
    else:
        d_hist = list(mtf_ctx.get("d") or [])
        w_hist = list(mtf_ctx.get("w") or [])
        m_hist = list(mtf_ctx.get("m") or [])

    d_closes = [r["close"] for r in d_hist]
    w_closes = [r["close"] for r in w_hist]
    m_closes = [r["close"] for r in m_hist]

    d_trend = trend_from_closes(d_closes, 5, 20)
    w_trend = trend_from_closes(w_closes, 5, 20)
    m_trend = trend_from_closes(m_closes, 3, 12)

    prev_bar_bear_reject = False
    prev_vol_ratio = 1.0
    if len(d_hist) >= 6:
        last = d_hist[-1]
        avg_vol = sum(r["volume"] for r in d_hist[-6:-1]) / 5.0
        prev_vol_ratio = (last["volume"] / avg_vol) if avg_vol > 0 else 1.0
        upper_wick = last["high"] - max(last["open"], last["close"])
        body = abs(last["close"] - last["open"])
        if prev_vol_ratio >= 1.5 and (last["close"] < last["open"] or upper_wick > body * 1.5):
            prev_bar_bear_reject = True

    return {
        "d_trend": d_trend,
        "w_trend": w_trend,
        "m_trend": m_trend,
        "prev_vol_ratio": round(prev_vol_ratio, 2),
        "prev_bar_bear_reject": prev_bar_bear_reject,
        "d_ma5": round(sum(d_closes[-5:]) / len(d_closes[-5:]), 2) if d_closes else None,
        "d_ma20": round(sum(d_closes[-20:]) / len(d_closes[-20:]), 2) if d_closes else None,
    }


def compute_mtf_regime_allocation(candidates: List[Dict[str, Any]]) -> Dict[str, Any]:
    """v2 動態多空配額：bear 日多 10% / 空 90%（多單 0.25x），bull 日多 70% / 空 30%。"""
    if not candidates:
        return {
            "regime": "neutral",
            "long_quota": 0.4,
            "short_quota": 0.6,
            "long_mult": 0.5,
            "short_mult": 0.85,
            "bull_score": 0.0,
            "bear_score": 0.0,
        }

    bull_pts = 0.0
    bear_pts = 0.0
    for c in candidates:
        for key, w in (("m_trend", 2.0), ("w_trend", 1.5), ("t1_trend", 1.0)):
            val = c.get(key)
            if val == "bull":
                bull_pts += w
            elif val == "bear":
                bear_pts += w

    total = bull_pts + bear_pts
    bull_ratio = (bull_pts / total) if total > 0 else 0.5

    if bull_ratio >= 0.62:
        return {
            "regime": "bull",
            "long_quota": 0.7,
            "short_quota": 0.3,
            "long_mult": 1.0,
            "short_mult": 0.5,
            "bull_score": round(bull_pts, 1),
            "bear_score": round(bear_pts, 1),
        }
    if bull_ratio <= 0.42:
        return {
            "regime": "bear",
            "long_quota": 0.1,
            "short_quota": 0.9,
            "long_mult": 0.25,
            "short_mult": 1.0,
            "bull_score": round(bull_pts, 1),
            "bear_score": round(bear_pts, 1),
        }
    return {
        "regime": "neutral",
        "long_quota": 0.4,
        "short_quota": 0.6,
        "long_mult": 0.5,
        "short_mult": 0.85,
        "bull_score": round(bull_pts, 1),
        "bear_score": round(bear_pts, 1),
    }


def score_opening_candidate(
    est_trade_val_m: float,
    open_vol_ratio: float,
    or_range_pct: float,
    open_vol_breakout: bool,
    m_trend: str,
    w_trend: str,
    t1_trend: str,
    prev_bar_bear_reject: bool,
) -> float:
    mtf_align_bonus = 0.0
    if m_trend == w_trend == t1_trend and t1_trend in ("bull", "bear"):
        mtf_align_bonus = 20.0
    elif w_trend == t1_trend and t1_trend in ("bull", "bear"):
        mtf_align_bonus = 10.0

    reject_penalty = -12.0 if prev_bar_bear_reject else 0.0
    return round(
        min(est_trade_val_m, 200.0) * 0.25
        + min(open_vol_ratio, 5.0) * 8.0
        + min(or_range_pct, 5.0) * 5.0
        + (15.0 if open_vol_breakout else 0.0)
        + mtf_align_bonus
        + reject_penalty,
        2,
    )


def evaluate_v2_committee_gate(
    bot_id: str,
    side: str,
    style: str,
    pct_from_open: float,
    bos_ok: bool,
    trade_val: float,
    stock: Dict[str, Any],
    day_regime: Dict[str, Any],
) -> Tuple[bool, float, str]:
    """回傳 (allowed, side_multiplier, reason_code)。"""
    if trade_val < 5.0:
        return False, 0.0, "low_liquidity"

    m_trend = str(stock.get("m_trend") or "neutral")
    w_trend = str(stock.get("w_trend") or "neutral")
    prev_reject = bool(stock.get("prev_bar_bear_reject"))
    open_vol_ok = bool(stock.get("open_volume_breakout"))
    is_bear_regime = str(day_regime.get("regime") or "neutral") == "bear"

    if side == "long":
        if m_trend == "bear" and w_trend == "bear":
            return False, 0.0, "mw_bear_blocks_long"
        # 修正：原本寫 style != "bos" 會誤殺所有 event_orb / guard 策略；改為只擋空方日的純 fib 逆勢多
        if is_bear_regime and style == "fib":
            return False, 0.0, "bear_regime_fib_blocked"
        if (is_bear_regime or prev_reject) and not (open_vol_ok or bos_ok):
            return False, 0.0, "long_blocked_no_vol_breakout"
        if not bos_ok and pct_from_open < 0.8:
            return False, 0.0, "long_missing_bos"
        mult = float(day_regime.get("long_mult") or 0.5)
        if prev_reject and not bos_ok:
            mult *= 0.5
        return True, min(mult, 1.0), "v2_long_approved"

    if pct_from_open > -0.5:
        return False, 0.0, "short_weak_momentum"
    if "bot_c" in bot_id.lower() and pct_from_open > -0.8:
        return False, 0.0, "bot_c_squeeze_guard"
    mult = float(day_regime.get("short_mult") or 0.85)
    if m_trend == "bull" and w_trend == "bull":
        mult *= 0.5
    return True, min(mult, 1.0), "v2_short_approved"
