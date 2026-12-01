"""
Matching logged trades to the broker's actual fills.

Entries (and a few exits: T1 partial, time stop, stage-2 exit) are written to trade_log when the order is PLACED,
with the planned price. The broker's fill can differ (stop-limit slippage, market orders, partial fills), so the log
overstated results. This module decides which filled order belongs to which log row; the database and broker calls
live in position_manager.settle_fill_prices.

Pure logic, no database or network, so it is tested on its own.
"""
from datetime import timedelta

SLACK = timedelta(minutes=10)      # a fill can be stamped slightly before the row (clock differences)
MAX_WAIT = timedelta(days=10)      # a stop-limit entry can sit for days before it triggers
MAX_PRICE_GAP = 0.25               # a fill more than 25% away from the planned price is a different order
TOLERANCE = 1e-4

# Rows written from the broker's own fills (or bookkeeping with a known fill): their price is already the real one.
FILL_PRICED_TRIGGERS = ("RECONCILE_BACKFILL", "STOP_HIT", "TARGET_HIT", "MANUAL")


def is_fill_priced_trigger(trigger: str | None) -> bool:
    t = trigger or ""
    return t in FILL_PRICED_TRIGGERS or t.startswith("CORPORATE_ACTION")


def claimed_ids(fills: list[dict], settled_rows: list[dict]) -> set:
    """Fills already represented by a row that was written from that fill (same moment, same quantity)."""
    out = set()
    for r in settled_rows:
        for f in fills:
            if f["id"] in out:
                continue
            if abs((f["filled_at"] - r["created_at"]).total_seconds()) <= 2 and abs(f["qty"] - r["qty"]) <= max(TOLERANCE, 1e-6 * r["qty"]):
                out.add(f["id"])
                break
    return out


def choose_fill(row: dict, fills: list[dict], claimed: set) -> dict | None:
    """The earliest unclaimed fill that plausibly belongs to this row: not before the row (minus a little slack), not
    more than MAX_WAIT after it, no larger than the planned quantity, and near the planned price."""
    plan_qty, plan_px = row["qty"], row["price"]
    best = None
    for f in sorted(fills, key=lambda x: x["filled_at"]):
        if f["id"] in claimed:
            continue
        if f["filled_at"] < row["created_at"] - SLACK or f["filled_at"] > row["created_at"] + MAX_WAIT:
            continue
        if f["qty"] <= 0 or f["qty"] > plan_qty * (1 + TOLERANCE) + TOLERANCE:
            continue
        if plan_px and abs(f["price"] / plan_px - 1) > MAX_PRICE_GAP:
            continue
        best = f
        break
    return best


def plan_settlements(rows: list[dict], fills: list[dict], settled_rows: list[dict] | None = None) -> dict:
    """rows: log rows still priced from the plan (id, qty, price, created_at) for ONE symbol and side, any order.
    fills: that symbol's filled orders on that side (id, filled_at, qty, price).
    settled_rows: rows already written from fills, so their fills are not handed out again.
    Returns {"changes": [...], "unmatched": [row ids]} where each change has the new price/quantity and the old ones."""
    claimed = claimed_ids(fills, settled_rows or [])
    changes, unmatched = [], []
    for r in sorted(rows, key=lambda x: (x["created_at"], x["id"])):
        f = choose_fill(r, fills, claimed)
        if f is None:
            unmatched.append(r["id"])
            continue
        claimed.add(f["id"])
        changes.append({"id": r["id"], "old_price": r["price"], "old_qty": r["qty"],
                        "price": f["price"], "qty": f["qty"], "fill_id": f["id"], "filled_at": f["filled_at"]})
    return {"changes": changes, "unmatched": unmatched}
