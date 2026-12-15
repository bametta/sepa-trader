"""Performance tracker for the managed Alpaca IRA.

The number that matters is the return on the money invested, so deposits and withdrawals must not count as gains or
losses. This is a time-weighted return built from the broker's own daily equity history, with the broker's recorded
cash transfers taken out of each day's change:

    day return = (equity_today - transfers_today) / equity_yesterday - 1

Chained, that is the return a dollar invested on the first day would have earned. It is compared with two plain
yardsticks over the same days: all stocks (VTI) and a 50/50 stock/bond mix (VTI + BND, rebalanced daily), using
dividend-adjusted Yahoo prices. The IRA is about half stocks, so the 50/50 mix is the fairer comparison.

Securities that arrive in kind (the rollover) carry no cash amount and are not flows: the first equity day is the
starting value. Account fees are part of the result. The maths is pure so it can be tested without a network.
"""
import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone

from . import price_feed

logger = logging.getLogger(__name__)

ET = price_feed.ET
CASH_FLOW_TYPES = "CSD,CSW,ACATC,JNLC"          # deposits, withdrawals, ACAT cash, cash journals (as in account_pnl)
SHORT_HISTORY_SESSIONS = 60                     # below this the numbers say little about the strategy
PERIODS = (("today", "Today", 1), ("week", "Last 5 sessions", 5), ("month", "Last 21 sessions", 21))

_lock = threading.Lock()
_cache: dict = {}


# ── Inputs → clean series ────────────────────────────────────────────────────

def session_points(history: dict) -> list[tuple[date, float]]:
    """[(session date, equity)] oldest first, from Alpaca's portfolio history. Days before funding are zero and are
    dropped. Timestamps are converted to Eastern time so each point lands on its own session date."""
    out: dict = {}
    for ts, eq in zip(history.get("timestamp") or [], history.get("equity") or []):
        if eq and float(eq) > 0:
            out[datetime.fromtimestamp(ts, ET).date()] = float(eq)
    return sorted(out.items())


def cash_flows(rows: list[dict]) -> dict[date, float]:
    """Net cash moved in (positive) or out (negative) per calendar day, from executed transfer activity rows."""
    out: dict = {}
    for r in rows:
        if str(r.get("status") or "executed").lower() != "executed":
            continue
        try:
            d = date.fromisoformat(str(r.get("date") or "")[:10])
            amt = float(r.get("net_amount") or 0.0)
        except (TypeError, ValueError):
            continue
        if amt:
            out[d] = out.get(d, 0.0) + amt
    return out


def live_point_due(now: datetime, last_date: date) -> bool:
    """Add today's live equity as a point once it means something: the market is open, or it has closed today
    (before the open the live equity is just yesterday's close). The broker's history catches up later in the evening."""
    et = now.astimezone(ET)
    if et.weekday() >= 5 or et.date() <= last_date:
        return False
    return price_feed.is_market_hours(now) or et.hour >= 16


# ── Time-weighted return ─────────────────────────────────────────────────────

def twr(points: list[tuple[date, float]], flows: dict[date, float]) -> list[dict]:
    """Rows [{date, equity, flow, ret, index}], index 100 on the first day. A transfer is assigned to the first
    session on or after its date; transfers on or before the first day are part of the starting value."""
    if not points:
        return []
    base = points[0][0]
    dates = [d for d, _ in points]
    per_day: dict = {}
    for fd, amt in flows.items():
        if fd <= base:
            continue
        target = next((d for d in dates if d >= fd), None)
        if target is not None:
            per_day[target] = per_day.get(target, 0.0) + amt
    rows = [{"date": points[0][0], "equity": points[0][1], "flow": 0.0, "ret": 0.0, "index": 100.0}]
    idx = 100.0
    for (d, eq), (_, prev) in zip(points[1:], points):
        f = per_day.get(d, 0.0)
        r = (eq - f) / prev - 1.0
        idx *= 1.0 + r
        rows.append({"date": d, "equity": eq, "flow": f, "ret": r, "index": idx})
    return rows


def _by_date(rows: list) -> dict:
    return {d: c for d, c in rows}


def benchmark_index(dates: list[date], closes: dict) -> list[float | None]:
    """A buy-and-hold index (100 on the first date) from dividend-adjusted closes. None where a close is missing."""
    base = closes.get(dates[0])
    return [round(closes[d] / base * 100.0, 4) if base and closes.get(d) else None for d in dates]


def mix_index(dates: list[date], a: dict, b: dict, wa: float = 0.5) -> list[float | None]:
    """A two-fund mix rebalanced daily: each day earns wa * return(a) + (1 - wa) * return(b)."""
    out: list = [100.0]
    value: float | None = 100.0
    for prev, cur in zip(dates, dates[1:]):
        try:
            ra, rb = a[cur] / a[prev] - 1.0, b[cur] / b[prev] - 1.0
        except (KeyError, ZeroDivisionError):
            value = None                                  # a gap breaks the chain; later days stay empty
        if value is not None:
            value *= 1.0 + wa * ra + (1 - wa) * rb
        out.append(None if value is None else round(value, 4))
    return out


# ── Statistics ───────────────────────────────────────────────────────────────

def _pct(v: float | None) -> float | None:
    return None if v is None else round(v * 100.0, 2)


def window_return(index: list, n: int) -> float | None:
    """Return over the last n sessions as a fraction; None if the history is shorter or an endpoint is missing."""
    if len(index) <= n or index[-1] is None or index[-1 - n] is None:
        return None
    return index[-1] / index[-1 - n] - 1.0


def max_drawdown(index: list) -> float:
    peak, worst = None, 0.0
    for v in index:
        if v is None:
            continue
        peak = v if peak is None else max(peak, v)
        worst = min(worst, v / peak - 1.0)
    return worst


def build_performance(points: list, flow_rows: list[dict], closes: dict, live_equity: float | None,
                      now: datetime) -> dict | None:
    """`closes` maps 'VTI' and 'BND' to {date: adjusted close}. Returns None when there is no funded history yet."""
    points = list(points)
    if not points:
        return None
    flows = cash_flows(flow_rows)
    live = False
    if live_equity and live_equity > 0 and live_point_due(now, points[-1][0]):
        points.append((now.astimezone(ET).date(), float(live_equity)))
        live = True
    rows = twr(points, flows)
    dates = [r["date"] for r in rows]
    ira = [r["index"] for r in rows]
    stocks = benchmark_index(dates, closes.get("VTI", {}))
    mix = mix_index(dates, closes.get("VTI", {}), closes.get("BND", {}))

    periods = []
    for key, label, n in PERIODS:
        vals = [window_return(s, n) for s in (ira, stocks, mix)]
        if vals[0] is not None:
            periods.append({"key": key, "label": label, "ira": _pct(vals[0]), "stocks": _pct(vals[1]), "mix": _pct(vals[2])})
    since = [window_return(s, len(s) - 1) for s in (ira, stocks, mix)]
    periods.append({"key": "since", "label": f"Since {dates[0].strftime('%b %d')}",
                    "ira": _pct(since[0]) if since[0] is not None else 0.0,
                    "stocks": _pct(since[1]), "mix": _pct(since[2])})

    moves = [(r["date"], r["ret"]) for r in rows[1:]]
    best = max(moves, key=lambda m: m[1]) if moves else None
    worst = min(moves, key=lambda m: m[1]) if moves else None
    stats = {"max_drawdown": _pct(max_drawdown(ira)),
             "best_day": {"date": best[0].isoformat(), "pct": _pct(best[1])} if best else None,
             "worst_day": {"date": worst[0].isoformat(), "pct": _pct(worst[1])} if worst else None}
    sessions = len(rows) - 1
    notes = ["Return is time-weighted: deposits and withdrawals are taken out, so only market moves and fees count.",
             "Stocks = VTI. 50/50 = VTI and BND rebalanced daily, dividends included. The IRA is about half stocks, so 50/50 is the closer match."]
    if sessions < SHORT_HISTORY_SESSIONS:
        notes.insert(0, f"Only {sessions} trading day{'s' if sessions != 1 else ''} of history so far. Short-run moves are mostly "
                        "noise, so don't read them as a verdict on the strategy yet.")
    return {
        "as_of": now.astimezone(timezone.utc).isoformat(), "market_open": price_feed.is_market_hours(now), "live": live,
        "start": dates[0].isoformat(), "sessions": sessions, "start_equity": round(rows[0]["equity"], 2),
        "equity": round(rows[-1]["equity"], 2),
        "net_flows": round(sum(r["flow"] for r in rows), 2),
        "series": [{"date": d.isoformat(), "ira": round(i, 4), "stocks": s, "mix": m}
                   for d, i, s, m in zip(dates, ira, stocks, mix)],
        "periods": periods, "stats": stats,
        "flows": [{"date": d.isoformat(), "amount": round(a, 2)} for d, a in sorted(flows.items()) if d > dates[0]],
        "benchmarks": {"stocks": "VTI", "mix": "50% VTI / 50% BND"},
        "notes": notes,
    }


# ── Data sources and the shared cache ────────────────────────────────────────

def _bench_closes(symbol: str, start: date) -> dict:
    from .strategies import yf_client as yf
    df = yf.fetch_history(symbol, (date.today() - start).days + 15)
    if df is None or df.empty:
        return {}
    return {ts.date(): float(c) for ts, c in df["Close"].items()}


def _broker_inputs(db, uid: int):
    from . import account_pnl, alpaca_client as alp, ira_manager as ira
    ira.configure_client(db, uid)
    client = alp.get_client(ira.MODE)
    history = client.get("/account/portfolio/history", {"period": "all", "timeframe": "1D", "pnl_reset": "no_reset"})
    rows = account_pnl._fetch(client, CASH_FLOW_TYPES)
    live = float(client.get_account().equity)
    return history, rows, live


def get_performance(db, uid: int, now: datetime | None = None, broker_fn=_broker_inputs,
                    bench_fn=_bench_closes, cache: dict = _cache) -> dict | None:
    """Cached 60 s while the market is open and 15 min otherwise; a closed-market answer is dropped when it opens.
    Raises if the broker can't be reached (the route turns that into a 502); a benchmark outage only blanks the
    comparison lines."""
    now = now or datetime.now(timezone.utc)
    is_open = price_feed.is_market_hours(now)
    with _lock:
        hit = cache.get(uid)
        if hit and hit["open"] == is_open and time.time() - hit["at"] < price_feed.ttl_seconds(now):
            return hit["data"]
        history, rows, live_equity = broker_fn(db, uid)
        points = session_points(history)
        closes = {}
        if points:
            for sym in ("VTI", "BND"):
                try:
                    closes[sym] = bench_fn(sym, points[0][0])
                except Exception as exc:
                    logger.warning("ira performance: %s benchmark unavailable: %s", sym, str(exc)[:100])
                    closes[sym] = {}
        data = build_performance(points, rows, closes, live_equity, now)
        cache[uid] = {"at": time.time(), "open": is_open, "data": data}
        return data
