"""
Log-gap watch: makes a missing trade_log row LOUD instead of silent.

The bot records each entry in trade_log itself. For a long stretch it silently failed to (about half the live
trades, mostly the fast losers). The Review no longer depends on the log (it is built from the broker's fills), but
the bot's own bookkeeping still matters, and a failure of it must not go unnoticed again.

Once a day this compares the broker's entry orders of the last few days (from the synced broker_fills) with the
bot's log and sends ONE Telegram message per gap, never repeating one it already sent. Read-only: it changes
nothing about trading. Live-account gaps are URGENT; paper gaps are informational.
"""
import json
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

from . import fills_review
from .database import get_user_setting, set_user_setting

logger = logging.getLogger(__name__)

GRACE = timedelta(minutes=30)        # the bot logs at placement, so a fill with no row this long after is a gap
LOOKBACK = timedelta(days=5)
REMEMBER = 300                       # how many alerted order ids to keep per account
BACKFILL_WINDOW = (timedelta(days=2), timedelta(days=40))


def missing_entries(fills: list[dict], log_rows: list[dict], now: datetime) -> list[dict]:
    """Entry orders (partial fills merged) in the lookback window that the bot's log has no real row for.
    Each gets `backfilled`: True when the bot's reconcile step noticed the position later (a bookkeeping row exists)."""
    out = []
    for f in fills_review.merge_partial_fills(fills):
        if f["side"] != "buy" or not (now - LOOKBACK <= f["filled_at"] <= now - GRACE):
            continue
        if fills_review._entry_setup(f, log_rows) != fills_review.UNLOGGED:
            continue
        before, after = BACKFILL_WINDOW
        noticed = any(r["symbol"] == f["symbol"] and r.get("trigger") == "RECONCILE_BACKFILL"
                      and f["filled_at"] - before <= r["created_at"] <= f["filled_at"] + after for r in log_rows)
        out.append({**f, "backfilled": noticed})
    return out


def alert_text(mode: str, gaps: list[dict]) -> str:
    lines = [f"- {g['symbol']}: {g['qty']:g} @ ${g['price']:.2f} on {g['filled_at'].date()}"
             + (" (the bot noticed it later via reconcile)" if g["backfilled"] else " (no trace in the log)")
             for g in gaps]
    n = len(gaps)
    return (f"LOG GAP [{mode.upper()}]: the broker filled {n} entr{'y' if n == 1 else 'ies'} the bot's trade log "
            f"has no record of:\n" + "\n".join(lines) +
            "\nThe Review tab is built from the broker's fills, so it is unaffected. If you also saw an "
            "'UNTRACKED POSITION' alert, that is the bot failing to write its own log after placing the order.")


def run_watch(db, notify, now: datetime | None = None) -> list[dict]:
    """For every account with synced fills, alert once per new gap. `notify(message, level)` sends it."""
    now = now or datetime.now(timezone.utc)
    out = []
    for uid, mode in db.execute(text("SELECT DISTINCT user_id, mode FROM broker_fills")).fetchall():
        fills = [{"symbol": r[0], "side": r[1], "qty": float(r[2]), "price": float(r[3]), "filled_at": r[4], "order_id": r[5]}
                 for r in db.execute(
                     text("""SELECT symbol, side, qty, price, filled_at, order_id FROM broker_fills
                             WHERE user_id = :u AND mode = :m AND filled_at >= :since ORDER BY filled_at"""),
                     {"u": uid, "m": mode, "since": now - LOOKBACK - timedelta(days=1)}).fetchall()]
        log_rows = [{"symbol": r[0], "action": r[1], "trigger": r[2], "created_at": r[3]} for r in db.execute(
            text("""SELECT symbol, action, trigger, created_at FROM trade_log
                    WHERE mode = :m AND (user_id = :u OR user_id IS NULL) AND created_at >= :since"""),
            {"u": uid, "m": mode, "since": now - LOOKBACK - timedelta(days=45)}).fetchall()]
        gaps = missing_entries(fills, log_rows, now)
        key = f"coverage_alerted_{mode}"
        try:
            seen = set(json.loads(get_user_setting(db, key, "[]", uid) or "[]"))
        except ValueError:
            seen = set()
        new = [g for g in gaps if (g.get("order_id") or f"{g['symbol']}|{g['filled_at'].isoformat()}") not in seen]
        if not new:
            continue
        notify(alert_text(mode, new), "URGENT" if mode == "live" else "INFO")
        ids = [g.get("order_id") or f"{g['symbol']}|{g['filled_at'].isoformat()}" for g in new]
        set_user_setting(db, key, json.dumps((list(seen) + ids)[-REMEMBER:]), uid)
        db.commit()
        out.append({"uid": uid, "mode": mode, "gaps": len(new)})
        logger.warning("coverage_watch [%s uid=%s]: %d entr%s missing from trade_log", mode, uid, len(new),
                       "y" if len(new) == 1 else "ies")
    return out
