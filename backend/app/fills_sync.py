"""
Broker fills ledger: every fill Alpaca reports is copied into `broker_fills`, so the trade history no longer depends
on the bot's own bookkeeping.

Why: the bot writes trade_log rows itself, and for a stretch of the live account's life it silently stopped doing so
(about half the trades, mostly the fast losers, were never logged), which made the Review tab look much better than
the account really was. The broker's fill records are the one source that cannot be wrong about what happened.

Idempotent and incremental: each run asks only for fills after the last one stored (with a safety overlap), inserts
with ON CONFLICT DO NOTHING, and then looks up the order type (stop / limit / market) of any fill that lacks one,
which is what tells a stop-out from a target from a discretionary exit. A broker error leaves everything for the
next run. Read-only toward the broker: nothing here places or changes an order.
"""
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import text

logger = logging.getLogger(__name__)

PAGE = 100
MAX_PAGES = 60                    # 6,000 fills per run is far beyond anything real
OVERLAP = timedelta(days=2)       # re-read a little history in case a fill was reported late; duplicates are ignored
ORDER_LOOKUPS_PER_RUN = 300


def parse_time(value) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def normalize_activity(a: dict) -> dict | None:
    """One broker activity -> the row we store, or None when it is not a usable fill."""
    try:
        side = str(a.get("side") or "").lower()
        qty, price = float(a.get("qty") or 0), float(a.get("price") or 0)
        when = parse_time(a.get("transaction_time"))
        act_id, symbol = str(a.get("id") or ""), str(a.get("symbol") or "").upper()
    except (TypeError, ValueError):
        return None
    if side not in ("buy", "sell") or qty <= 0 or price <= 0 or when is None or not act_id or not symbol:
        return None
    return {"activity_id": act_id, "symbol": symbol, "side": side, "qty": qty, "price": price,
            "filled_at": when, "order_id": str(a.get("order_id") or "") or None}


def fetch_fills(client, since: datetime | None) -> list[dict]:
    """Every fill since `since` (minus the overlap), oldest first, following the broker's paging."""
    out, token = [], None
    for _ in range(MAX_PAGES):
        params = {"activity_types": "FILL", "page_size": PAGE, "direction": "asc"}
        if since is not None:
            params["after"] = (since - OVERLAP).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        if token:
            params["page_token"] = token
        page = client.get("/account/activities", params)
        rows = page if isinstance(page, list) else []
        for a in rows:
            n = normalize_activity(a)
            if n:
                out.append(n)
        if len(rows) < PAGE:
            break
        token = rows[-1].get("id")
        if not token:
            break
    return out


def last_filled_at(db, uid: int, mode: str) -> datetime | None:
    return db.execute(text("SELECT MAX(filled_at) FROM broker_fills WHERE user_id = :u AND mode = :m"),
                      {"u": uid, "m": mode}).scalar()


def store_fills(db, uid: int, mode: str, fills: list[dict]) -> int:
    """Insert fills not stored yet; returns how many were new."""
    new = 0
    for f in fills:
        res = db.execute(
            text("""
                INSERT INTO broker_fills (user_id, mode, activity_id, symbol, side, qty, price, filled_at, order_id)
                VALUES (:u, :m, :aid, :sym, :side, :qty, :px, :at, :oid)
                ON CONFLICT (user_id, mode, activity_id) DO NOTHING
            """),
            {"u": uid, "m": mode, "aid": f["activity_id"], "sym": f["symbol"], "side": f["side"], "qty": f["qty"],
             "px": f["price"], "at": f["filled_at"], "oid": f["order_id"]})
        new += res.rowcount or 0
    return new


def resolve_order_types(db, client, uid: int, mode: str, limit: int = ORDER_LOOKUPS_PER_RUN) -> int:
    """Fill in order_type / order_class for fills that lack them (one broker lookup per distinct order)."""
    rows = db.execute(
        text("""SELECT DISTINCT order_id FROM broker_fills
                WHERE user_id = :u AND mode = :m AND order_type IS NULL AND order_id IS NOT NULL LIMIT :n"""),
        {"u": uid, "m": mode, "n": limit}).fetchall()
    done = 0
    for (oid,) in rows:
        try:
            o = client.get(f"/orders/{oid}")
        except Exception as exc:
            logger.warning("fills_sync [%s]: order %s lookup failed: %s", mode, oid, exc)
            continue
        otype = str((o or {}).get("order_type") or (o or {}).get("type") or "").lower() or "unknown"
        oclass = str((o or {}).get("order_class") or "").lower() or None
        db.execute(text("UPDATE broker_fills SET order_type = :t, order_class = :c "
                        "WHERE user_id = :u AND mode = :m AND order_id = :o"),
                   {"t": otype, "c": oclass, "u": uid, "m": mode, "o": oid})
        done += 1
    return done


def sync_account(db, client, uid: int, mode: str) -> dict:
    """Bring one account's fill ledger up to date. Never raises."""
    summary = {"mode": mode, "fetched": 0, "inserted": 0, "typed": 0, "error": None}
    try:
        since = last_filled_at(db, uid, mode)
        fills = fetch_fills(client, since)
        summary["fetched"] = len(fills)
        summary["inserted"] = store_fills(db, uid, mode, fills)
        db.commit()
        summary["typed"] = resolve_order_types(db, client, uid, mode)
        db.commit()
    except Exception as exc:
        summary["error"] = str(exc)[:200]
        logger.warning("fills_sync [%s uid=%s]: %s", mode, uid, exc)
        try:
            db.rollback()
        except Exception:
            pass
    return summary


def sync_all(db) -> list[dict]:
    """Every active user, paper and live, for whichever keys they have configured."""
    from fastapi import HTTPException

    from .database import get_all_user_settings
    from .routes.account import _resolve_alpaca_client

    out = []
    for uid, role in db.execute(text("SELECT id, role FROM users WHERE is_active")).fetchall():
        settings = get_all_user_settings(db, uid)
        for mode in ("paper", "live"):
            try:
                client = _resolve_alpaca_client(settings, mode, role == "admin")
            except HTTPException:
                continue                                    # no credentials for this mode
            except Exception as exc:
                logger.warning("fills_sync: client for uid=%s %s failed: %s", uid, mode, exc)
                continue
            res = sync_account(db, client, uid, mode)
            out.append({"uid": uid, **res})
            if res["inserted"] or res["error"]:
                logger.info("fills_sync [%s uid=%s]: fetched=%d new=%d typed=%d error=%s",
                            mode, uid, res["fetched"], res["inserted"], res["typed"], res["error"])
    return out
