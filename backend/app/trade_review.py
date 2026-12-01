"""
Trade post-mortem: rebuilds trades from the trade log and shows where the strategy makes and loses money.

Pure logic (no database, network or clock) so it can be tested alone. The log is rebuilt first-in-first-out per
symbol: each buy opens a lot, each sell closes lots in order, and a lot is a "trade". Known log problems are handled
and counted, never hidden:
  - RECONCILE_BACKFILL buys are bookkeeping rows written when the broker holds a position the log does not know about.
    They are accepted only when the symbol has no open lot, and exact duplicates are ignored (a bug once wrote
    hundreds of copies of the same row).
  - A sell with no open lot to match (a position bought before the log began) is counted, not given a made-up P&L.
Planning and research aid, not advice. A few dozen trades is a small sample.
"""
from datetime import date, datetime

EPS = 1e-6
# Triggers whose rows are written from the broker's own fills, so their price is already the real one.
FILL_PRICED_TRIGGERS = ("RECONCILE_BACKFILL", "STOP_HIT", "TARGET_HIT", "MANUAL")

# What "ready for real money" means for an active strategy. Deliberately strict: most traders never meet it.
MIN_MONTHS = 12
MIN_TRADES = 50
MIN_PROFIT_FACTOR = 1.3


def _d(v) -> date:
    return v.date() if isinstance(v, datetime) else v


def setup_name(trigger: str) -> str:
    t = (trigger or "unknown").upper()
    if t.startswith("FILL_"):
        t = t[5:]
    return {"RECONCILE_BACKFILL": "unknown (backfilled)", "MONDAY_OPEN": "MONDAY_OPEN",
            "UNLOGGED": "not in the bot's log"}.get(t, t)


def hold_bucket(days: int) -> str:
    if days <= 5:
        return "1-5 days"
    if days <= 15:
        return "6-15 days"
    if days <= 30:
        return "16-30 days"
    return "over 30 days"


def classify_regime(close, sma50, sma200) -> str:
    """Broad market trend from the S&P 500 (or any index): the condition momentum setups need."""
    if None in (close, sma50, sma200):
        return "unknown"
    if close > sma50 > sma200:
        return "uptrend"
    if close < sma200:
        return "downtrend"
    return "choppy"


def reconstruct(rows: list[dict]) -> dict:
    """rows: dicts with symbol, action (BUY/SELL), qty, price, trigger, created_at (datetime), id.
    Returns {"trades": [closed], "open_partial": [...], "pieces": [...], "quality": {...}}."""
    rows = sorted(rows, key=lambda r: (r["created_at"], r.get("id") or 0))
    lots: dict[str, list[dict]] = {}
    done, seen_backfill = [], set()
    pieces = []
    quality = {"backfill_rows": 0, "backfill_ignored": 0, "unmatched_sell_qty": 0.0, "unmatched_sells": 0,
               "rows": len(rows), "plan_priced": 0}
    for r in rows:
        sym, qty, px = r["symbol"], float(r["qty"] or 0), float(r["price"] or 0)
        if qty <= 0 or px <= 0:
            continue
        # Rows logged when the order was placed carry the PLANNED price until matched to the broker's fill.
        trig = r.get("trigger") or ""
        if r.get("price_source") != "fill" and trig not in FILL_PRICED_TRIGGERS and not trig.startswith("CORPORATE_ACTION"):
            quality["plan_priced"] += 1
        book = lots.setdefault(sym, [])
        if r["action"] == "BUY":
            if r.get("trigger") == "RECONCILE_BACKFILL":
                quality["backfill_rows"] += 1
                key = (sym, qty, px, r["created_at"])
                if key in seen_backfill or any(l["qty_left"] > EPS for l in book):
                    quality["backfill_ignored"] += 1
                    continue
                seen_backfill.add(key)
            book.append({"symbol": sym, "entry_time": r["created_at"], "entry_price": px, "qty": qty, "qty_left": qty,
                         "setup": setup_name(r.get("trigger")), "pnl": 0.0, "exits": []})
        elif r["action"] == "SELL":
            left = qty
            for lot in book:
                if left <= EPS:
                    break
                if lot["qty_left"] <= EPS:
                    continue
                take = min(left, lot["qty_left"])
                gain = take * (px - lot["entry_price"])
                lot["pnl"] += gain
                lot["qty_left"] -= take
                lot["exits"].append({"time": r["created_at"], "reason": r.get("trigger") or "unknown",
                                     "qty": take, "price": px})
                pieces.append({"symbol": sym, "reason": r.get("trigger") or "unknown", "pnl": gain,
                               "qty": take, "setup": lot["setup"]})
                left -= take
            if left > EPS:
                quality["unmatched_sell_qty"] += left
                quality["unmatched_sells"] += 1
    trades, partial = [], []
    for sym, book in lots.items():
        for lot in book:
            cost = lot["qty"] * lot["entry_price"]
            base = {"symbol": sym, "setup": lot["setup"], "entry_date": _d(lot["entry_time"]),
                    "entry_price": lot["entry_price"], "qty": lot["qty"], "pnl": round(lot["pnl"], 2),
                    "pnl_pct": lot["pnl"] / cost if cost else 0.0}
            if lot["exits"] and lot["qty_left"] <= EPS:
                last = lot["exits"][-1]
                base.update(exit_date=_d(last["time"]), exit_reason=last["reason"],
                            took_partial=any(e["reason"] == "T1_PARTIAL" for e in lot["exits"][:-1]),
                            hold_days=max(1, (_d(last["time"]) - _d(lot["entry_time"])).days))
                trades.append(base)
            elif lot["exits"]:
                partial.append(base)
    return {"trades": trades, "open_partial": partial, "pieces": pieces, "quality": quality}


def summarize(trades: list[dict]) -> dict:
    n = len(trades)
    if not n:
        return {"n": 0}
    wins = [t["pnl"] for t in trades if t["pnl"] > 0]
    losses = [t["pnl"] for t in trades if t["pnl"] <= 0]
    gross_win, gross_loss = sum(wins), -sum(losses)
    avg_win = gross_win / len(wins) if wins else 0.0
    avg_loss = -gross_loss / len(losses) if losses else 0.0
    return {
        "n": n, "wins": len(wins), "losses": len(losses), "win_rate": len(wins) / n,
        "avg_win": round(avg_win, 2), "avg_loss": round(avg_loss, 2),
        "payoff_ratio": round(avg_win / -avg_loss, 2) if avg_loss < 0 and avg_win else None,
        "expectancy": round(sum(t["pnl"] for t in trades) / n, 2),
        "expectancy_pct": sum(t["pnl_pct"] for t in trades) / n,
        "profit_factor": round(gross_win / gross_loss, 2) if gross_loss > 0 else None,
        "total_pnl": round(sum(t["pnl"] for t in trades), 2),
        "avg_hold_days": round(sum(t["hold_days"] for t in trades) / n, 1),
    }


def group_stats(trades: list[dict], key) -> dict:
    groups: dict[str, list[dict]] = {}
    for t in trades:
        groups.setdefault(key(t) or "unknown", []).append(t)
    return {k: summarize(v) for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1]))}


def exit_breakdown(pieces: list[dict]) -> dict:
    out: dict[str, dict] = {}
    for p in pieces:
        e = out.setdefault(p["reason"], {"count": 0, "pnl": 0.0})
        e["count"] += 1
        e["pnl"] = round(e["pnl"] + p["pnl"], 2)
    return dict(sorted(out.items(), key=lambda kv: -kv[1]["count"]))


def scorecard(stats: dict, span_days: int, account_return_pct, benchmark_pct) -> dict:
    """Pass/fail against the bar for putting real money behind an active strategy."""
    n = stats.get("n", 0)
    pf = stats.get("profit_factor")
    beats = None if account_return_pct is None or benchmark_pct is None else account_return_pct > benchmark_pct
    criteria = [
        {"name": f"At least {MIN_MONTHS} months of history", "need": f"{MIN_MONTHS} months",
         "have": f"{span_days / 30.4:.1f} months", "ok": span_days >= MIN_MONTHS * 30.4},
        {"name": f"At least {MIN_TRADES} closed trades", "need": str(MIN_TRADES), "have": str(n), "ok": n >= MIN_TRADES},
        {"name": "Positive average result per trade", "need": "above $0",
         "have": f"${stats.get('expectancy', 0):,.0f}", "ok": stats.get("expectancy", 0) > 0 and n > 0},
        {"name": f"Profit factor of {MIN_PROFIT_FACTOR} or better", "need": f"{MIN_PROFIT_FACTOR}",
         "have": "n/a" if pf is None else str(pf), "ok": pf is not None and pf >= MIN_PROFIT_FACTOR},
        {"name": "Beats the S&P 500 over the same period", "need": "account return above the index",
         "have": "n/a" if beats is None else f"{account_return_pct:+.1f}% vs {benchmark_pct:+.1f}%", "ok": bool(beats)},
    ]
    return {"criteria": criteria, "ready": all(c["ok"] for c in criteria)}


def account_return(account: dict | None, realized_pnl: float) -> tuple[float | None, str]:
    """(percent, basis): the return on the money put in.
    'equity'        account value against what was deposited (includes open positions);
    'realized_only' the account is empty (funds were taken out), so only the realized trade results can be compared
                    with what was put in. An approximation, and labelled as one;
    'unknown'       no deposit figure recorded."""
    if not account or not account.get("deposited"):
        return None, "unknown"
    deposited = account["deposited"]
    if account.get("equity", 0) > 1 or account.get("open_count", 0) > 0:
        return (account["equity"] / deposited - 1) * 100, "equity"
    return realized_pnl / deposited * 100, "realized_only"


def build_review(rows: list[dict], regime_fn=None, account_return_pct=None, benchmark_pct=None,
                 account: dict | None = None) -> dict:
    rec = reconstruct(rows)
    trades = rec["trades"]
    for t in trades:
        t["regime"] = regime_fn(t["entry_date"]) if regime_fn else "unknown"
    stats = summarize(trades)
    dates = [_d(r["created_at"]) for r in rows] or [date.today()]
    span_days = (max(dates) - min(dates)).days
    basis = "equity" if account_return_pct is not None else "unknown"
    if account is not None:
        account_return_pct, basis = account_return(account, stats.get("total_pnl", 0.0))
    return {
        "account_return_pct": account_return_pct, "account_return_basis": basis,
        "stats": stats,
        "by_setup": group_stats(trades, lambda t: t["setup"]),
        "by_regime": group_stats(trades, lambda t: t["regime"]),
        "by_hold": group_stats(trades, lambda t: hold_bucket(t["hold_days"])),
        "exits": exit_breakdown(rec["pieces"]),
        "open_partial": rec["open_partial"],
        "worst": sorted(trades, key=lambda t: t["pnl"])[:5],
        "best": sorted(trades, key=lambda t: -t["pnl"])[:5],
        "quality": rec["quality"],
        "span_days": span_days,
        "scorecard": scorecard(stats, span_days, account_return_pct, benchmark_pct),
        "first": min(dates).isoformat(), "last": max(dates).isoformat(),
    }
