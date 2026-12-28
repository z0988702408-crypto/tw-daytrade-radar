from __future__ import annotations

import argparse
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

from committee_swing import SwingCommitteeEngine

TZ_TW = timezone(timedelta(hours=8))
DATA_DIR = Path("docs/data")


def load_stocks() -> List[Dict[str, Any]]:
    p = DATA_DIR / "data.json"
    if not p.exists():
        return []
    raw = json.loads(p.read_text(encoding="utf-8"))
    return raw.get("stocks") if isinstance(raw, dict) else []


def save_json(name: str, payload: Dict[str, Any]) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    (DATA_DIR / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=["premarket", "intraday", "postmarket"], required=True)
    args = parser.parse_args()

    now = datetime.now(TZ_TW).strftime("%Y-%m-%d %H:%M:%S")
    stocks = load_stocks()
    engine = SwingCommitteeEngine()
    reviews = engine.review_portfolio(stocks[:30], regime="neutral")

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
