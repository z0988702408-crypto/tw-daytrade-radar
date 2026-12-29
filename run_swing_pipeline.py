    engine = SwingCommitteeEngine()
    reviews = engine.review_portfolio(stocks, regime="neutral")
    sync_positions_snapshot(reviews, now)

    entry_candidates = [r for r in reviews if r.get("action_group") == "ENTRY_POTENTIAL"]
    reduce_watchlist = [r for r in reviews if r.get("action_group") == "REDUCE_WATCH"]

    if args.mode == "premarket":
        save_json("premarket.json", {
            "generated_at": now,
            "summary": (
                f"盤前策略更新：追蹤 {len(reviews)} 檔｜"
                f"潛力入場 {len(entry_candidates)} 檔、注意減倉/平倉 {len(reduce_watchlist)} 檔。"
            ),
            "entry_candidates": entry_candidates,
            "reduce_watchlist": reduce_watchlist,
            "candidates": reviews,
        })
    elif args.mode == "intraday":
        alerts = [r for r in reviews if r["cio_rating"] in ("STRONG_BUY", "BUY", "EXIT", "REDUCE")]
        save_json("intraday_alerts.json", {
            "generated_at": now,
            "summary": (
                f"盤中價位監控（{now}）：已更新 {len(reviews)} 檔報價｜"
                f"可入場 {len(entry_candidates)} 檔、警示減倉/平倉 {len(reduce_watchlist)} 檔。"
            ),
            "entry_candidates": entry_candidates,
            "reduce_watchlist": reduce_watchlist,
            "alerts": alerts,
        })
    else:
        save_json("post_market.json", {
            "generated_at": now,
            "summary": (
                f"盤後投研報告：完成 {len(reviews)} 檔 5 維度中長線審查｜"
                f"適合入場潛力股 {len(entry_candidates)} 檔、該注意減倉標的 {len(reduce_watchlist)} 檔。"
            ),
            "entry_candidates": entry_candidates,
            "reduce_watchlist": reduce_watchlist,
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
            "decisions": reviews,
        })
