"""
Trade post-mortem service: loads the trade log, adds the market-regime and S&P 500 benchmark context, and the broker
account's return. All read-only. The analysis itself lives in trade_review.py.
"""
import logging
from datetime import date

from sqlalchemy import text

from . import trade_review
from .database import get_all_user_settings

logger = logging.getLogger(__name__)


def _load_rows(db, uid: int, mode: str) -> list[dict]:
    rows = db.execute(
        text("""SELECT id, symbol, action, qty, price, trigger, created_at FROM trade_log
                WHERE mode = :m AND (user_id = :u OR user_id IS NULL) ORDER BY created_at, id"""),
        {"m": mode, "u": uid}).fetchall()
    return [{"id": r[0], "symbol": r[1], "action": r[2], "qty": float(r[3] or 0), "price": float(r[4] or 0),
             "trigger": r[5], "created_at": r[6]} for r in rows]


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
        equity = float(client.get_account().equity)
        deposited = float(settings.get(f"total_deposited_{mode}_main") or 0)
        out = {"equity": round(equity, 2), "deposited": round(deposited, 2),
               "return_pct": ((equity / deposited - 1) * 100) if deposited else None}
        out["open_positions"] = [
            {"symbol": p.symbol, "qty": float(p.qty), "entry": float(p.avg_entry_price),
             "price": float(p.current_price), "unrealized_pl": round(float(p.unrealized_pl), 2),
             "unrealized_pct": float(p.unrealized_plpc) * 100}
            for p in client.get_all_positions()]
    except Exception as exc:
        logger.warning("trade review: broker account unavailable: %s", exc)
    return out


def review(db, uid: int, mode: str, is_admin: bool = False) -> dict:
    rows = _load_rows(db, uid, mode)
    if not rows:
        return {"mode": mode, "empty": True}
    first = min(r["created_at"] for r in rows).date()
    regime_fn, bench_pct, regime_now = _index_context(first)
    account = _account(db, uid, mode, is_admin)
    out = trade_review.build_review(rows, regime_fn=regime_fn, account_return_pct=account.get("return_pct"),
                                    benchmark_pct=bench_pct)
    out.update(mode=mode, empty=False, account=account, benchmark_pct=bench_pct, regime_now=regime_now,
               generated=date.today().isoformat())
    return out
