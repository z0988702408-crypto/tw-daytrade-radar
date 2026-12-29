from __future__ import annotations

import argparse
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote
from urllib.request import Request, urlopen

from committee_swing import SwingCommitteeEngine

TZ_TW = timezone(timedelta(hours=8))
DATA_DIR = Path("docs/data")
CACHE_PATH = DATA_DIR / "fundamentals_cache.json"
LEDGER_PATH = DATA_DIR / "intraday_bot_ledger.json"
USER_AGENT = "Mozilla/5.0 (compatible; SwingRadar/1.0)"

TW_HOLIDAYS_2026_2027 = {
    # 2026
    "2026-01-01", "2026-02-16", "2026-02-17", "2026-02-18", "2026-02-19", "2026-02-20",
    "2026-02-27", "2026-04-03", "2026-05-01", "2026-06-19", "2026-09-25", "2026-10-09", "2026-12-25",
    # 2027
    "2027-01-01", "2027-02-08", "2027-02-09", "2027-02-10", "2027-02-11", "2027-02-12",
    "2027-03-01", "2027-04-02", "2027-04-05", "2027-06-11", "2027-09-17", "2027-10-11",
}


def is_tw_market_holiday(now_tw: datetime) -> Tuple[bool, str]:
    weekday = now_tw.weekday()  # 0=Mon .. 6=Sun
    date_str = now_tw.strftime("%Y-%m-%d")
    if weekday >= 5:
        return True, f"週末休市（{date_str}）"
    if date_str in TW_HOLIDAYS_2026_2027:
        return True, f"台股國定假日休市（{date_str}）"
    return False, ""


def load_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def save_json(name: str, payload: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def _http_get_json(url: str, timeout: int = 12) -> Optional[Dict[str, Any]]:
    req = Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception:
        return None


def fetch_live_quote_yf(code: str) -> Dict[str, Any]:
    """抓取台股最新盤中／收盤價、60 日均線、Fib 0.618 與 20 日量比（Yahoo chart API）。"""
    code = code.strip()
    for suffix in (".TW", ".TWO"):
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{quote(code + suffix)}?interval=1d&range=6mo"
        payload = _http_get_json(url, timeout=10)
        try:
            result = payload["chart"]["result"][0]
            meta = result.get("meta") or {}
            quote_obj = (result.get("indicators", {}).get("quote") or [{}])[0]
            closes = [float(x) for x in (quote_obj.get("close") or []) if x is not None]
            volumes = [float(x) for x in (quote_obj.get("volume") or []) if x is not None and float(x) > 0]
            if not closes:
                continue
            price = float(meta.get("regularMarketPrice") or closes[-1])
            prev_close = float(meta.get("chartPreviousClose") or (closes[-2] if len(closes) >= 2 else price))
            pct_change = ((price - prev_close) / prev_close * 100.0) if prev_close > 0 else 0.0
            ma60 = sum(closes[-60:]) / len(closes[-60:]) if closes else price
            win_slice = closes[-60:] if len(closes) >= 60 else closes
            hi, lo = max(win_slice), min(win_slice)
            fib_618 = hi - (hi - lo) * 0.618 if hi > lo else price * 0.92

            if len(volumes) >= 2:
                last_vol = volumes[-1]
                avg_vol_20 = sum(volumes[-21:-1]) / len(volumes[-21:-1]) if len(volumes) > 1 else last_vol
                vol_ratio = (last_vol / avg_vol_20) if avg_vol_20 > 0 else 1.0
            else:
                vol_ratio = 1.0

            return {
                "price": round(price, 2),
                "close": round(price, 2),
                "pct_change": round(pct_change, 2),
                "ma60": round(ma60, 2),
                "fib_618": round(fib_618, 2),
                "vol_ratio": round(max(0.1, min(vol_ratio, 10.0)), 2),
            }
        except Exception:
            continue
    return {}


def fetch_revenue_yoy_finmind(code: str, token: str = "") -> Optional[float]:
    start_date = (datetime.now(TZ_TW) - timedelta(days=460)).strftime("%Y-%m-01")
    url = (
        "https://api.finmindtrade.com/api/v4/data"
        f"?dataset=TaiwanStockMonthRevenue&data_id={quote(code)}&start_date={start_date}"
    )
    if token:
        url += f"&token={quote(token)}"

    payload = _http_get_json(url)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list) or len(rows) < 13:
        return None

    rows_sorted = sorted(
        rows,
        key=lambda r: (int(r.get("revenue_year") or 0), int(r.get("revenue_month") or 0)),
    )
    latest = rows_sorted[-1]
    latest_rev = float(latest.get("revenue") or 0.0)
    if latest_rev <= 0:
        return None

    target_y = int(latest.get("revenue_year") or 0) - 1
    target_m = int(latest.get("revenue_month") or 0)
    prev_year_row = next(
        (
            r
            for r in reversed(rows_sorted[:-1])
            if int(r.get("revenue_year") or 0) == target_y and int(r.get("revenue_month") or 0) == target_m
        ),
        None,
    )
    if not prev_year_row:
        return None
    prev_rev = float(prev_year_row.get("revenue") or 0.0)
    if prev_rev <= 0:
        return None
    return round((latest_rev - prev_rev) / prev_rev * 100.0, 2)


def fetch_pe_ratio(code: str, token: str = "") -> Optional[float]:
    start_date = (datetime.now(TZ_TW) - timedelta(days=30)).strftime("%Y-%m-%d")
    url = (
        "https://api.finmindtrade.com/api/v4/data"
        f"?dataset=TaiwanStockPER&data_id={quote(code)}&start_date={start_date}"
    )
    if token:
        url += f"&token={quote(token)}"

    payload = _http_get_json(url)
    rows = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(rows, list) and rows:
        for row in reversed(rows):
            pe = row.get("PER")
            if pe is not None and float(pe) > 0:
                return round(float(pe), 2)

    for suffix in (".TW", ".TWO"):
        q_url = f"https://query1.finance.yahoo.com/v7/finance/quote?symbols={quote(code + suffix)}"
        q_data = _http_get_json(q_url)
        result = q_data.get("quoteResponse", {}).get("result", []) if isinstance(q_data, dict) else []
        if result:
            pe = result[0].get("trailingPE")
            if pe is not None and float(pe) > 0:
                return round(float(pe), 2)
    return None


def fetch_news_summary(code: str, name: str = "", limit: int = 3) -> Dict[str, Any]:
    query = f"{code} {name} 台股".strip()
    url = f"https://news.google.com/rss/search?q={quote(query)}&hl=zh-TW&gl=TW&ceid=TW:zh-Hant"
    req = Request(url, headers={"User-Agent": USER_AGENT})
    headlines: List[str] = []
    try:
        with urlopen(req, timeout=10) as resp:
            xml_bytes = resp.read()
        root = ET.fromstring(xml_bytes)
        for item in root.findall(".//item")[:limit]:
            title = (item.findtext("title") or "").strip()
            title = re.sub(r"\s+-\s+[^-]+$", "", title)
            if title:
                headlines.append(title)
    except Exception:
        headlines = []

    joined = " ".join(headlines)
    high_risk_kw = ("裁員", "違約", "下市", "警示", "衰退", "虧損", "罰鍰", "調查", "停工")
    low_risk_kw = ("法說", "擴產", "創高", "訂單", "接單", "成長", "配息", "受惠")

    if any(k in joined for k in high_risk_kw):
        news_risk = "high"
    elif any(k in joined for k in low_risk_kw):
        news_risk = "low"
    else:
        news_risk = "medium"

    return {
        "headline": headlines[0] if headlines else "近期無重大新聞標題",
        "headlines": headlines,
        "news_risk": news_risk,
    }


def enrich_stocks_quotes(stocks: List[Dict[str, Any]], max_fetch: int = 30) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    for i, raw in enumerate(stocks):
        s = dict(raw)
        code = str(s.get("code") or "").strip()
        if code and i < max_fetch:
            q = fetch_live_quote_yf(code)
            for k, v in q.items():
                if v is not None:
                    s[k] = v
            time.sleep(0.15)
        out.append(s)
    return out


def enrich_stocks_fundamentals(
    stocks: List[Dict[str, Any]],
    max_fetch: int = 20,
    cache_ttl_hours: float = 24.0,
) -> List[Dict[str, Any]]:
    token = os.getenv("FINMIND_TOKEN", "").strip()
    cache = load_json(CACHE_PATH, {"updated_ts": 0.0, "items": {}})
    items_cache: Dict[str, Dict[str, Any]] = cache.get("items") if isinstance(cache.get("items"), dict) else {}
    now_ts = datetime.now(TZ_TW).timestamp()

    enriched_list: List[Dict[str, Any]] = []
    fetched_count = 0

    for raw in stocks:
        stock = dict(raw)
        code = str(stock.get("code") or "").strip()
        name = str(stock.get("name") or code).strip()
        if not code:
            continue

        cached = items_cache.get(code)
        cache_ok = isinstance(cached, dict) and (now_ts - float(cached.get("ts") or 0.0)) <= cache_ttl_hours * 3600.0

        if cache_ok:
            meta = cached
        elif fetched_count < max_fetch:
            rev_yoy = fetch_revenue_yoy_finmind(code, token=token)
            pe = fetch_pe_ratio(code, token=token)
            news = fetch_news_summary(code, name=name, limit=3)
            meta = {
                "ts": now_ts,
                "revenue_yoy_pct": rev_yoy,
                "pe_ratio": pe,
                "headline": news["headline"],
                "headlines": news["headlines"],
                "news_risk": news["news_risk"],
            }
            items_cache[code] = meta
            fetched_count += 1
            time.sleep(0.25)
        else:
            meta = {}

        if meta.get("revenue_yoy_pct") is not None and stock.get("revenue_yoy_pct") is None:
            stock["revenue_yoy_pct"] = meta["revenue_yoy_pct"]
        if meta.get("pe_ratio") is not None and stock.get("pe_ratio") is None:
            stock["pe_ratio"] = meta["pe_ratio"]
        if meta.get("headline"):
            stock["headline"] = meta["headline"]
            stock["headlines"] = meta.get("headlines", [])
        if meta.get("news_risk"):
            stock["news_risk"] = meta["news_risk"]

        enriched_list.append(stock)

    if fetched_count > 0:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        CACHE_PATH.write_text(
            json.dumps({"updated_ts": now_ts, "items": items_cache}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    return enriched_list


def sync_positions_file(path: Path, price_map: Dict[str, float], now_str: str) -> None:
    existing = load_json(path, None)
    if not isinstance(existing, dict):
        return
    positions = existing.get("positions")
    if not isinstance(positions, list):
        return
    updated_pos = []
    for p in positions:
        item = dict(p)
        code = str(item.get("code") or "")
        if price_map.get(code, 0.0) > 0:
            cur = price_map[code]
            avg = float(item.get("avg_cost") or cur)
            shares = int(item.get("shares") or 0)
            item["current_price"] = cur
            item["highest_px"] = max(float(item.get("highest_px") or cur), cur)
            item["unrealized_pnl"] = round((cur - avg) * shares, 2)
        updated_pos.append(item)
    existing["updated_at"] = now_str
    existing["positions"] = updated_pos
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), encoding="utf-8")


def sync_positions_snapshot(reviews: List[Dict[str, Any]], now_str: str) -> None:
    price_map = {str(r.get("code")): float(r.get("price") or 0.0) for r in reviews if r.get("code")}
    sync_positions_file(DATA_DIR / "bots_positions.json", price_map, now_str)
    sync_positions_file(DATA_DIR / "bots_positions_5y.json", price_map, now_str)


def get_ledger_risk_metrics(initial_cash: float = 1_000_000.0) -> Tuple[float, float]:
    """從盤中模擬帳本推估目前總曝險比例（%）與當日損益比例（%）。"""
    ledger = load_json(LEDGER_PATH, None)
    if not isinstance(ledger, dict):
        return 0.0, 0.0
    cash = float(ledger.get("cash", initial_cash))
    positions = ledger.get("positions") if isinstance(ledger.get("positions"), dict) else {}
    pos_val = sum(
        float(p.get("current_price") or p.get("avg_cost") or 0.0) * int(p.get("shares") or 0)
        for p in positions.values()
        if isinstance(p, dict)
    )
    total_eq = max(1.0, cash + pos_val)
    exposure_pct = (pos_val / total_eq) * 100.0
    realized = float(ledger.get("realized_pnl") or 0.0)
    unrealized = float(ledger.get("unrealized_pnl") or 0.0)
    daily_pnl_pct = ((realized + unrealized) / max(1.0, float(ledger.get("initial_cash", initial_cash)))) * 100.0
    return round(exposure_pct, 2), round(daily_pnl_pct, 2)


def update_intraday_sim_bot(
    reviews: List[Dict[str, Any]],
    now_dt: datetime,
    initial_cash: float = 1_000_000.0,
) -> Dict[str, Any]:
    """盤中模擬機器人：自今日起算累計買賣、持倉與損益（遵守閘門 APPROVED/REDUCED/REJECTED）。"""
    today_str = now_dt.strftime("%Y-%m-%d")
    now_str = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    ledger = load_json(
        LEDGER_PATH,
        {
            "bot_name": "Intraday-Sim-Bot",
            "started_on": today_str,
            "updated_at": now_str,
            "initial_cash": float(initial_cash),
            "cash": float(initial_cash),
            "realized_pnl": 0.0,
            "positions": {},
            "trades": [],
        },
    )

    cash = float(ledger.get("cash", initial_cash))
    realized_pnl = float(ledger.get("realized_pnl", 0.0))
    positions: Dict[str, Dict[str, Any]] = dict(ledger.get("positions") or {})
    trades: List[Dict[str, Any]] = list(ledger.get("trades") or [])

    by_code = {str(r.get("code")): r for r in reviews if r.get("code")}

    # 1. 先處理減倉 / 平倉訊號
    for code, pos in list(positions.items()):
        rev = by_code.get(code)
        if not rev:
            continue
        px = float(rev.get("price") or pos.get("current_price") or 0.0)
        if px <= 0:
            continue
        rating = str(rev.get("cio_rating") or "HOLD")
        decision = str(rev.get("decision") or "HOLD")
        shares = int(pos.get("shares") or 0)
        avg_cost = float(pos.get("avg_cost") or px)

        if (rating in ("EXIT", "REDUCE") or decision == "REJECTED" and rating == "EXIT") and shares > 0:
            sell_shares = shares if rating == "EXIT" else max(1, shares // 2)
            proceeds = sell_shares * px * (1.0 - 0.00285)
            pnl = (px - avg_cost) * sell_shares - sell_shares * px * 0.00435
            cash += proceeds
            realized_pnl += pnl
            trades.append({
                "time": now_str,
                "date": today_str,
                "side": "SELL_ALL" if sell_shares == shares else "REDUCE",
                "code": code,
                "name": rev.get("name") or pos.get("name") or code,
                "shares": sell_shares,
                "price": round(px, 2),
                "realized_pnl": round(pnl, 2),
                "reason": rating,
            })
            rem = shares - sell_shares
            if rem <= 0:
                del positions[code]
            else:
                pos["shares"] = rem
                pos["current_price"] = round(px, 2)
                pos["unrealized_pnl"] = round((px - avg_cost) * rem, 2)

    # 2. 再處理閘門放行（APPROVED）的潛力入場訊號
    for rev in reviews:
        if len(positions) >= 6:
            break
        if str(rev.get("decision") or "") != "APPROVED":
            continue
        rating = str(rev.get("cio_rating") or "HOLD")
        if rating not in ("STRONG_BUY", "BUY"):
            continue
        code = str(rev.get("code") or "")
        px = float(rev.get("price") or 0.0)
        if not code or px <= 0 or code in positions:
            continue
        weight_pct = float(rev.get("suggested_weight_pct") or 15.0)
        budget = min(cash * (weight_pct / 100.0), cash * 0.8)
        shares = int(budget // (px * 1.001425))
        if shares <= 0:
            continue
        cost = shares * px * 1.001425
        cash -= cost
        positions[code] = {
            "code": code,
            "name": rev.get("name") or code,
            "shares": shares,
            "avg_cost": round(px, 2),
            "current_price": round(px, 2),
            "highest_px": round(px, 2),
            "unrealized_pnl": 0.0,
            "entry_time": now_str,
        }
        trades.append({
            "time": now_str,
            "date": today_str,
            "side": "BUY",
            "code": code,
            "name": rev.get("name") or code,
            "shares": shares,
            "price": round(px, 2),
            "realized_pnl": 0.0,
            "reason": f"{rating}/APPROVED",
        })

    # 3. 盯盤更新未實現損益
    unrealized_pnl = 0.0
    for code, pos in positions.items():
        rev = by_code.get(code)
        px = (
            float(rev.get("price") or pos.get("current_price") or pos.get("avg_cost") or 0.0)
            if rev
            else float(pos.get("current_price") or 0.0)
        )
        shares = int(pos.get("shares") or 0)
        avg_cost = float(pos.get("avg_cost") or px)
        pos["current_price"] = round(px, 2)
        pos["highest_px"] = round(max(float(pos.get("highest_px") or px), px), 2)
        u_pnl = (px - avg_cost) * shares
        pos["unrealized_pnl"] = round(u_pnl, 2)
        unrealized_pnl += u_pnl

    payload = {
        "bot_name": "Intraday-Sim-Bot",
        "started_on": ledger.get("started_on") or today_str,
        "updated_at": now_str,
        "initial_cash": float(ledger.get("initial_cash", initial_cash)),
        "cash": round(cash, 2),
        "realized_pnl": round(realized_pnl, 2),
        "unrealized_pnl": round(unrealized_pnl, 2),
        "total_trades_count": len(trades),
        "positions": positions,
        "trades": trades[-200:],
    }
    save_json("intraday_bot_ledger.json", payload)
    return payload


def load_stocks() -> List[Dict[str, Any]]:
    p = DATA_DIR / "data.json"
    if not p.exists():
        return []
    raw = json.loads(p.read_text(encoding="utf-8"))
    return raw.get("stocks") if isinstance(raw, dict) else []


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["premarket", "intraday", "postmarket"], required=True)
    parser.add_argument("--max-fetch", type=int, default=20)
    parser.add_argument("--skip-enrich", action="store_true")
    parser.add_argument("--force", action="store_true", help="假日或非交易日時仍強制執行")
    args = parser.parse_args()

    now_dt = datetime.now(TZ_TW)
    now = now_dt.strftime("%Y-%m-%d %H:%M:%S")

    is_holiday, reason = is_tw_market_holiday(now_dt)
    if is_holiday and not args.force and args.mode in ("premarket", "intraday"):
        print(f"跳過 {args.mode}：{reason}")
        return

    stocks = load_stocks()[:30]
    stocks = enrich_stocks_quotes(stocks, max_fetch=len(stocks))
    if not args.skip_enrich and args.mode != "intraday":
        stocks = enrich_stocks_fundamentals(stocks, max_fetch=args.max_fetch)

    exposure_pct, daily_pnl_pct = get_ledger_risk_metrics()
    engine = SwingCommitteeEngine()
    reviews = engine.review_portfolio(
        stocks,
        regime="neutral",
        current_exposure_pct=exposure_pct,
        daily_pnl_pct=daily_pnl_pct,
    )
    sync_positions_snapshot(reviews, now)

    entry_candidates = [r for r in reviews if r.get("action_group") == "ENTRY_POTENTIAL"]
    reduce_watchlist = [r for r in reviews if r.get("action_group") == "REDUCE_WATCH"]
    decision_log = [
        {
            "time": now,
            "mode": args.mode,
            "code": r["code"],
            "name": r["name"],
            "decision": r["decision"],
            "cio_rating": r["cio_rating"],
            "total_score": r["total_score"],
            "risk_reward_ratio": r["risk_reward_ratio"],
            "suggested_weight_pct": r["suggested_weight_pct"],
            "failed_gates": r["failed_gates"],
        }
        for r in reviews
    ]

    if args.mode == "premarket":
        save_json("premarket.json", {
            "generated_at": now,
            "summary": (
                f"盤前策略更新：追蹤 {len(reviews)} 檔｜"
                f"潛力入場 {len(entry_candidates)} 檔、注意減倉/平倉 {len(reduce_watchlist)} 檔。"
            ),
            "entry_candidates": entry_candidates,
            "reduce_watchlist": reduce_watchlist,
            "decision_log": decision_log,
            "candidates": reviews,
        })
    elif args.mode == "intraday":
        ledger = update_intraday_sim_bot(reviews, now_dt)
        alerts = [r for r in reviews if r["cio_rating"] in ("STRONG_BUY", "BUY", "EXIT", "REDUCE")]
        save_json("intraday_alerts.json", {
            "generated_at": now,
            "summary": (
                f"盤中價位監控（{now}）：已更新 {len(reviews)} 檔報價｜"
                f"可入場 {len(entry_candidates)} 檔、警示減倉/平倉 {len(reduce_watchlist)} 檔｜"
                f"模擬機器人累計 {ledger['total_trades_count']} 筆（已實現 {ledger['realized_pnl']:+.0f}）。"
            ),
            "entry_candidates": entry_candidates,
            "reduce_watchlist": reduce_watchlist,
            "decision_log": decision_log,
            "alerts": alerts,
        })
    else:
        save_json("post_market.json", {
            "generated_at": now,
            "summary": (
                f"盤後投研報告：完成 {len(reviews)} 檔 6 角色閘門審查｜"
                f"適合入場潛力股 {len(entry_candidates)} 檔、該注意減倉標的 {len(reduce_watchlist)} 檔。"
            ),
            "entry_candidates": entry_candidates,
            "reduce_watchlist": reduce_watchlist,
            "decision_log": decision_log,
            "reviews": reviews,
        })
        save_json("latest.json", {
            "updated_at": now,
            "summary": (
                f"CIO 盤後裁決更新（{len(reviews)} 檔）："
                f"潛力入場 {len(entry_candidates)} 檔 / 注意減倉 {len(reduce_watchlist)} 檔。"
            ),
            "entry_candidates": entry_candidates,
            "reduce_watchlist": reduce_watchlist,
            "decision_log": decision_log,
            "decisions": reviews,
        })


if __name__ == "__main__":
    main()
