from __future__ import annotations

import argparse
import json
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Dict, List

from dotenv import load_dotenv

from committee_engine import CommitteeEngine
from schemas import BotProposal, CommitteeDecision

load_dotenv()

DATA_DIR = Path("data")
HISTORY_DIR = DATA_DIR / "history"
DOCS_DATA_PATH = Path("docs/data/latest.json")
STOCKS_DATA_PATH = Path("docs/data/data.json")
BACKTEST_REPORT_PATH = Path("docs/data/backtest_report.json")


def _safe_float(val: object, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def load_sample_proposals() -> List[BotProposal]:
    """預設範例資料；僅在無 --input 且無 docs/data/data.json 時作為保底。"""
    return [
        BotProposal(
            bot_id="Bot_A",
            symbol="2330",
            name="台積電",
            direction="LONG",
            entry_ref=1000.0,
            cost_pct=0.435,
            fib_0618_dist_pct=-0.35,
            ma5=996.0,
            ma20=985.0,
            volume_ratio=1.8,
            bos_confirmed=True,
            target_1272=1025.0,
            liquidity_ok=True,
            flags=["量能突圍", "夜盤偏多"],
        ),
        BotProposal(
            bot_id="Bot_B",
            symbol="2330",
            name="台積電",
            direction="LONG",
            entry_ref=1000.0,
            cost_pct=0.435,
            fib_0618_dist_pct=-0.35,
            bos_confirmed=True,
            target_1272=1025.0,
            liquidity_ok=True,
            flags=["15m BOS"],
        ),
        BotProposal(
            bot_id="Bot_C",
            symbol="2603",
            name="長榮",
            direction="SHORT",
            entry_ref=210.0,
            cost_pct=0.435,
            fib_0618_dist_pct=1.42,
            volume_ratio=0.9,
            bos_confirmed=False,
            liquidity_ok=False,
            flags=["量縮觀望"],
        ),
    ]


def load_proposals_from_file(path: Path) -> List[BotProposal]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw = raw.get("proposals") or raw.get("items") or []
    return [BotProposal.model_validate(item) for item in raw]


def load_proposals_from_data_json(
    path: Path = STOCKS_DATA_PATH, limit: int = 6
) -> List[BotProposal]:
    if not path.exists():
        return []
    payload = json.loads(path.read_text(encoding="utf-8"))
    stocks = payload.get("stocks") if isinstance(payload, dict) else []
    if not isinstance(stocks, list) or not stocks:
        return []

    cost_pct = (
        _safe_float(payload.get("cost_threshold"), 0.435)
        if isinstance(payload, dict)
        else 0.435
    )
    proposals: List[BotProposal] = []

    for row in stocks[:limit]:
        if not isinstance(row, dict):
            continue
        code = str(row.get("code") or row.get("symbol") or "").strip()
        if not code:
            continue

        bias = str(row.get("fib_bias") or "").lower()
        direction = "SHORT" if bias == "bear" else "LONG"

        entry_ref = _safe_float(row.get("fib_618") or row.get("close"), 0.0)
        if entry_ref <= 0:
            continue

        flags: List[str] = []
        if row.get("volume_breakout"):
            flags.append("量能突圍")
        if row.get("above_ma5") and row.get("above_ma20"):
            flags.append("均線多排")

        proposals.append(
            BotProposal(
                bot_id="Bot_A" if direction == "LONG" else "Bot_C",
                symbol=code,
                name=str(row.get("name") or ""),
                direction=direction,
                entry_ref=entry_ref,
                cost_pct=cost_pct,
                fib_0618_dist_pct=_safe_float(row.get("dist_618_pct"), 0.0),
                ma5=_safe_float(row.get("ma5"), entry_ref),
                ma20=_safe_float(row.get("ma20"), entry_ref),
                volume_ratio=_safe_float(row.get("vol_ratio_5d"), 1.0),
                bos_confirmed=bool(row.get("volume_breakout")),
                target_1272=_safe_float(row.get("ext_1272"), entry_ref * 1.025),
                liquidity_ok=_safe_float(row.get("trade_val"), 0.0) >= 5.0,
                flags=flags,
            )
        )
    return proposals


def load_backtest_records() -> List[dict]:
    candidates = [BACKTEST_REPORT_PATH, Path("docs/data/backtest_report.json")]
    for p in candidates:
        if not p.exists():
            continue
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(payload, list):
                return [x for x in payload if isinstance(x, dict)]
            if isinstance(payload, dict):
                for key in (
                    "leaderboard",
                    "results",
                    "runs",
                    "bots",
                    "history",
                    "items",
                ):
                    val = payload.get(key)
                    if isinstance(val, list):
                        return [x for x in val if isinstance(x, dict)]
        except Exception:
            continue
    return []


def main() -> None:
    parser = argparse.ArgumentParser(description="AI 投資團隊排程管線")
    parser.add_argument(
        "--mode",
        choices=["premarket", "intraday", "postmarket"],
        default="intraday",
    )
    parser.add_argument(
        "--input",
        type=str,
        default="",
        help="Bot A/B/C 提案 JSON 檔案路徑（選填，未指定則優先讀取 docs/data/data.json）",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=6,
        help="從 data.json 轉入委員會審查的候選檔數上限",
    )
    args = parser.parse_args()

    now = datetime.now()
    run_id = f"{now.strftime('%Y%m%d_%H%M')}_{args.mode}"

    engine = CommitteeEngine()

    if args.input and Path(args.input).exists():
        proposals = load_proposals_from_file(Path(args.input))
    else:
        proposals = load_proposals_from_data_json(limit=args.limit)
        if not proposals:
            proposals = load_sample_proposals()

    grouped: Dict[str, List[BotProposal]] = defaultdict(list)
    for p in proposals:
        grouped[p.symbol].append(p)

    decisions: List[CommitteeDecision] = [
        engine.evaluate_group(run_id, items) for items in grouped.values()
    ]

    backtest_records = load_backtest_records()
    backtest_review = engine.review_backtest(backtest_records)
    postmarket_review = (
        engine.review_postmarket(decisions, backtest_records)
        if args.mode == "postmarket"
        else {"backtest_review": backtest_review}
    )

    output = {
        "run_id": run_id,
        "mode": args.mode,
        "updated_at": now.isoformat(timespec="seconds"),
        "decisions": [d.model_dump() for d in decisions],
        "postmarket_review": postmarket_review,
    }

    HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    DOCS_DATA_PATH.parent.mkdir(parents=True, exist_ok=True)

    snapshot_path = HISTORY_DIR / f"{run_id}.json"
    snapshot_path.write_text(
        json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    DOCS_DATA_PATH.write_text(
        json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    print(f"[OK] 已完成 {args.mode} 審查，共 {len(decisions)} 檔 -> {DOCS_DATA_PATH}")


if __name__ == "__main__":
    main()
