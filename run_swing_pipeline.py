from __future__ import annotations

import argparse
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import quote
from urllib.request import Request, urlopen

from committee_swing import SwingCommitteeEngine

TZ_TW = timezone(timedelta(hours=8))
DATA_DIR = Path("docs/data")
CACHE_PATH = DATA_DIR / "fundamentals_cache.json"
USER_AGENT = "Mozilla/5.0 (compatible; SwingRadar/1.0)"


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


def fetch_revenue_yoy_finmind(code: str, token: str = "") -> Optional[float]:
    """抓取台股月營收並計算 YoY (%)；無資料回傳 None。"""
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

    # 依 revenue_year, revenue_month 排序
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
    """優先從 FinMind 抓最新本益比，失敗則改用 Yahoo quote 備援。"""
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

    # 備援：Yahoo Finance chart/quote 欄位較少，改查 v7 quote
    for suffix in (".TW", ".TWO"):
        q_url = f"https://query1.finance.yahoo.com/v7/finance/quote?symbols={quote(code + suffix)}"
        q_data = _http_get_json(q_url)
        result = (
            q_data.get("quoteResponse", {}).get("result", [])
            if isinstance(q_data, dict)
            else []
        )
        if result:
            pe = result[0].get("trailingPE")
            if pe is not None and float(pe) > 0:
                return round(float(pe), 2)
    return None


def fetch_news_summary(code: str, name: str = "", limit: int = 3) -> Dict[str, Any]:
    """從 Google News RSS 抓近況標題並做簡易風險標記。"""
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


def enrich_stocks_fundamentals(
    stocks: List[Dict[str, Any]],
    max_fetch: int = 20,
    cache_ttl_hours: float = 24.0,
) -> List[Dict[str, Any]]:
    """為候選股票補齊 revenue_yoy_pct、pe_ratio、headline 與 news_risk（含快取）。"""
    token = os.getenv("FINMIND_TOKEN", "").strip()
    cache = load_json(CACHE_PATH, {"updated_ts": 0.0, "items": {}})
    items_cache: Dict[str, Dict[str, Any]] = cache.get("items") if isinstance(cache.get("items"), dict) else {}
    now_ts = datetime.now(TZ_TW).timestamp()

    enriched_list: List[Dict[str, Any]] = []
    fetched_count = 0

    for idx, raw in enumerate(stocks):
        stock = dict(raw)
        code = str(stock.get("code") or "").strip()
        name = str(stock.get("name") or code).strip()
        if not code:
            continue

        cached = items_cache.get(code)
        cache_ok = (
            isinstance(cached, dict)
            and (now_ts - float(cached.get("ts") or 0.0)) <= cache_ttl_hours * 3600.0
        )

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


def load_stocks() -> List[Dict[str, Any]]:
    p = DATA_DIR / "data.json"
    if not p.exists():
        return []
    raw = json.loads(p.read_text(encoding="utf-8"))
    return raw.get("stocks") if isinstance(raw, dict) else []


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["premarket", "intraday", "postmarket"], required=True)
    parser.add_argument("--max-fetch", type=int, default=20, help="單次最多即時補抓幾檔基本面/新聞")
    parser.add_argument("--skip-enrich", action="store_true", help="略過外部抓取，僅用既有欄位")
    args = parser.parse_args()

    now = datetime.now(TZ_TW).strftime("%Y-%m-%d %H:%M:%S")
    stocks = load_stocks()[:30]
    if not args.skip_enrich:
        stocks = enrich_stocks_fundamentals(stocks, max_fetch=args.max_fetch)

    engine = SwingCommitteeEngine()
    reviews = engine.review_portfolio(stocks, regime="neutral")

    if args.mode == "premarket":
        save_json("premarket.json", {
            "generated_at": now,
            "summary": f"盤前策略更新：追蹤 {len(reviews)} 檔中長期候選，優先留意 MA60 與 Fib 0.618 低接區。",
            "candidates": reviews,
        })
    elif args.mode == "intraday":
        alerts = [r for r in reviews if r["cio_rating"] in ("STRONG_BUY", "EXIT")]
        save_json("intraday_alerts.json", {
            "generated_at": now,
            "summary": f"盤中價位監控：觸及強勢佈局或失效警示共 {len(alerts)} 檔。",
            "alerts": alerts,
        })
    else:
        save_json("post_market.json", {
            "generated_at": now,
            "summary": f"盤後投研報告：完成 {len(reviews)} 檔 5 維度審查（財報、法說、K線、價量、時事）。",
            "reviews": reviews,
        })
        save_json("latest.json", {
            "updated_at": now,
            "summary": f"CIO 盤後裁決更新（{len(reviews)} 檔中長期標的）。",
            "decisions": reviews,
        })


if __name__ == "__main__":
    main()
