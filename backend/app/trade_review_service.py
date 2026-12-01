"""
Trade post-mortem service: loads the trade log, adds the market-regime and S&P 500 benchmark context, and the broker
account's return. All read-only. The analysis itself lives in trade_review.py.
"""
import logging
from datetime import date

from sqlalchemy import text

from . import account_pnl, fills_review, trade_review
from .database import get_all_user_settings

logger = logging.getLogger(__name__)


def _load_rows(db, uid: int, mode: str) -> list[dict]:
    rows = db.execute(
        text("""SELECT id, symbol, action, qty, price, trigger, created_at, price_source FROM trade_log
                WHERE mode = :m AND (user_id = :u OR user_id IS NULL) ORDER BY created_at, id"""),
        {"m": mode, "u": uid}).fetchall()
    return [{"id": r[0], "symbol": r[1], "action": r[2], "qty": float(r[3] or 0), "price": float(r[4] or 0),
             "trigger": r[5], "created_at": r[6], "price_source": r[7]} for r in rows]


def _load_fills(db, uid: int, mode: str) -> tuple[list[dict], object]:
    """The broker's fills as stored by fills_sync, and when they were last synced."""
    rows = db.execute(
        text("""SELECT symbol, side, qty, price, filled_at, order_type, synced_at, order_id FROM broker_fills
                WHERE user_id = :u AND mode = :m ORDER BY filled_at, id"""),
        {"u": uid, "m": mode}).fetchall()
    fills = [{"symbol": r[0], "side": r[1], "qty": float(r[2]), "price": float(r[3]), "filled_at": r[4],
              "order_type": r[5], "order_id": r[7]} for r in rows]
    return fills, (max(r[6] for r in rows) if rows else None)


def _index_context(first_day: date):
    """(regime_fn, benchmark_return_pct, regime_now): the S&P 500 trend on any date, and its return since `first_day`."""
    try:
        from .strategies import yf_client as yf
        df = yf.fetch_history("SPY", 600)
        close = df["Close"].astype(float)
        sma50, sma200 = close.rolling(50).mean(), close.rolling(200).mean()
    except Exception as exc:
        logger.warning("trade review: benchmark unavailable: %s", exc)
        return (lambda d: "unknown"), None, "unknown"

    def at(d):
        import pandas as pd
        pos = close.index.searchsorted(pd.Timestamp(d), side="right") - 1
        return None if pos < 0 else pos

    def regime_at_bar(i):
        if i is None or i < 0 or i >= len(close) or sma200.iloc[i] != sma200.iloc[i]:    # NaN before 200 days of data
            return "unknown"
        return trade_review.classify_regime(float(close.iloc[i]), float(sma50.iloc[i]), float(sma200.iloc[i]))

    def regime(d):
        """The trend as of the close BEFORE the date, which is what was known when the trade was decided."""
        i = at(d)
        if i is not None and close.index[i].date() >= d:
            i -= 1
        return regime_at_bar(i)

    i0 = at(first_day)
    bench = None
    if i0 is not None:
        bench = (float(close.iloc[-1]) / float(close.iloc[i0]) - 1) * 100
    return regime, bench, regime_at_bar(len(close) - 1)


def _account(db, uid: int, mode: str, is_admin: bool) -> dict:
    """Broker equity vs the deposits you recorded, and the open positions. {} if the broker can't be read."""
    out = {}
    try:
        from .routes.account import _resolve_alpaca_client
        settings = get_all_user_settings(db, uid)
        client = _resolve_alpaca_client(settings, mode, is_admin)
        acct = client.get_account()
        equity = float(acct.equity)
        deposited = float(settings.get(f"total_deposited_{mode}_main") or 0)
        out = {"equity": round(equity, 2), "deposited": round(deposited, 2)}
        # profit after the deposits and withdrawals the broker recorded (None when it has no transfer records)
        out["pnl"] = account_pnl.account_pnl(client, f"{mode}:Main:{getattr(acct, 'id', '')}", equity)
        out["open_positions"] = [
            {"symbol": p.symbol, "qty": float(p.qty), "entry": float(p.avg_entry_price),
             "price": float(p.current_price), "unrealized_pl": round(float(p.unrealized_pl), 2),
             "unrealized_pct": float(p.unrealized_plpc) * 100}
            for p in client.get_all_positions()]
        out["open_count"] = len(out["open_positions"])
    except Exception as exc:
        logger.warning("trade review: broker account unavailable: %s", exc)
    return out


def review(db, uid: int, mode: str, is_admin: bool = False, source: str = "auto") -> dict:
    """source: 'auto' (broker fills when any are stored, else the bot's log), 'broker', or 'log'."""
    log_rows = _load_rows(db, uid, mode)
    fills, synced_at = _load_fills(db, uid, mode) if source in ("auto", "broker") else ([], None)
    use_broker = bool(fills)
    rows = fills_review.rows_from_fills(fills, log_rows) if use_broker else log_rows
    if not rows:
        return {"mode": mode, "empty": True}
    first = min(r["created_at"] for r in rows).date()
    regime_fn, bench_pct, regime_now = _index_context(first)
    account = _account(db, uid, mode, is_admin)
    adjusted = (account or {}).get("pnl")
    if adjusted and adjusted.get("return_pct") is not None:
        # the honest return: profit after deposits and withdrawals, from the broker's own transfer records
        out = trade_review.build_review(rows, regime_fn=regime_fn, benchmark_pct=bench_pct,
                                        account_return_pct=adjusted["return_pct"])
        out["account_return_basis"] = "broker_cashflows"
    else:
        out = trade_review.build_review(rows, regime_fn=regime_fn, benchmark_pct=bench_pct,
                                        account=account if account else None)
    out.update(mode=mode, empty=False, account=account, benchmark_pct=bench_pct, regime_now=regime_now,
               generated=date.today().isoformat(), source="broker_fills" if use_broker else "trade_log")
    if use_broker:
        trades = trade_review.reconstruct(rows)["trades"]
        out["coverage"] = fills_review.coverage(trades, fills, log_rows)
        out["fills_synced_at"] = synced_at.isoformat() if synced_at else None
    else:
        out["fills_available"] = bool(_load_fills(db, uid, mode)[0]) if source == "log" else False
    return out
