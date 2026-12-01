"""
Turns the broker's fills into the rows the trade post-mortem works on, and measures how much of the real activity the
bot's own trade_log captured.

Pure logic (no database or network). The fills are the truth about WHAT happened (symbol, quantity, price, time,
order type). The bot's log is only consulted for WHY: an entry takes the setup name from the log row that placed it
(RS_MOMENTUM, PULLBACK_EMA20, ...), and a discretionary exit (T1 partial, time stop, stage-2 exit) takes its label
from the log. Anything the log never recorded is labelled as such instead of being dropped.
"""
from datetime import timedelta

UNLOGGED = "UNLOGGED"
BUY_LOOKBACK = timedelta(days=12)      # a stop-limit entry can fill days after the bot logged it
BUY_LOOKAHEAD = timedelta(minutes=15)  # the log row is written when the order is placed, normally before the fill
EXIT_WINDOW = timedelta(days=1)
STOP_TYPES = ("stop", "stop_limit", "trailing_stop")
LOGGED_EXIT_TRIGGERS = ("T1_PARTIAL", "TIME_STOP", "STAGE2_LOST", "TV_STAGE2_LOST")
# log rows that are bookkeeping rather than a decision, so they say nothing about the setup
NOT_A_SETUP = ("RECONCILE_BACKFILL", "STOP_HIT", "TARGET_HIT", "MANUAL")


def _entry_setup(fill: dict, log_rows: list[dict]) -> str:
    best = None
    for r in log_rows:
        if r["action"] != "BUY" or r["symbol"] != fill["symbol"] or (r.get("trigger") or "") in NOT_A_SETUP:
            continue
        if fill["filled_at"] - BUY_LOOKBACK <= r["created_at"] <= fill["filled_at"] + BUY_LOOKAHEAD:
            if best is None or r["created_at"] > best["created_at"]:
                best = r
    return best["trigger"] if best else UNLOGGED


def _exit_label(fill: dict, log_rows: list[dict]) -> str:
    otype = (fill.get("order_type") or "").lower()
    if otype in STOP_TYPES:
        return "STOP_HIT"
    if otype == "limit":
        return "TARGET_HIT"
    nearest, gap = None, None
    for r in log_rows:                                  # a market exit: the log says which rule asked for it
        if r["action"] != "SELL" or r["symbol"] != fill["symbol"] or r.get("trigger") not in LOGGED_EXIT_TRIGGERS:
            continue
        d = abs(r["created_at"] - fill["filled_at"])
        if d <= EXIT_WINDOW and (gap is None or d < gap):
            nearest, gap = r, d
    if nearest:
        return nearest["trigger"]
    return "MARKET_EXIT" if otype == "market" else "UNKNOWN_EXIT"


def merge_partial_fills(fills: list[dict]) -> list[dict]:
    """One order often fills in several pieces; that is one decision, not several trades. Fills sharing an order id
    (and side) become one fill: summed quantity, quantity-weighted price, the first time for an entry and the last
    time for an exit. Fills without an order id are left as they are."""
    groups, order = {}, []
    for f in sorted(fills, key=lambda x: x["filled_at"]):
        oid = f.get("order_id")
        if not oid:
            order.append(("single", f))
            continue
        key = (oid, f["side"])
        if key not in groups:
            groups[key] = []
            order.append(("group", key))
        groups[key].append(f)
    out = []
    for kind, ref in order:
        if kind == "single":
            out.append(ref)
            continue
        parts = groups[ref]
        qty = sum(p["qty"] for p in parts)
        px = sum(p["qty"] * p["price"] for p in parts) / qty
        when = min(p["filled_at"] for p in parts) if ref[1] == "buy" else max(p["filled_at"] for p in parts)
        out.append({**parts[0], "qty": qty, "price": px, "filled_at": when})
    return sorted(out, key=lambda x: x["filled_at"])


def rows_from_fills(fills: list[dict], log_rows: list[dict]) -> list[dict]:
    """fills: symbol, side (buy/sell), qty, price, filled_at, order_type, order_id. log_rows: symbol, action, trigger,
    created_at. Returns review rows (id, symbol, action BUY/SELL, qty, price, trigger, created_at, price_source) in
    time order, with the partial fills of each order merged."""
    out = []
    for i, f in enumerate(merge_partial_fills(fills), start=1):
        buy = f["side"] == "buy"
        out.append({"id": i, "symbol": f["symbol"], "action": "BUY" if buy else "SELL", "qty": f["qty"],
                    "price": f["price"], "created_at": f["filled_at"], "price_source": "fill",
                    "trigger": _entry_setup(f, log_rows) if buy else _exit_label(f, log_rows)})
    return out


def coverage(trades: list[dict], fills: list[dict], log_rows: list[dict]) -> dict:
    """How much of the broker's activity the bot's own log knew about."""
    log_symbols = {r["symbol"] for r in log_rows}
    missing = [t for t in trades if t["symbol"] not in log_symbols]
    fill_symbols = {f["symbol"] for f in fills}
    return {"fills": len(fills), "symbols": len(fill_symbols), "symbols_not_in_log": len(fill_symbols - log_symbols),
            "log_rows": len(log_rows), "trades": len(trades), "trades_not_in_log": len(missing),
            "pnl_not_in_log": round(sum(t["pnl"] for t in missing), 2),
            "wins_not_in_log": sum(1 for t in missing if t["pnl"] > 0)}
