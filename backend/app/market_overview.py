"""Market overview for the Overview tab: major indexes, rates/commodities/crypto and the eleven sector ETFs.

Read-only and public data only. Day change, one-month and year-to-date moves come from Yahoo daily history. While the
US market is open, sector ETFs get their price and previous close from Alpaca's snapshot (IEX feed, accepted only if
the last trade is recent), so the day move matches the broker's raw prices; anything Alpaca can't supply falls back to
the Yahoo bars. Indexes, futures and crypto are always Yahoo, which can lag the exchange by a few minutes.

The maths (`summarize`, `sector_summary`) is pure so it can be tested without a network; `get_overview` wires in the
data sources and a short shared cache.
"""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait
from datetime import datetime, timezone

from . import price_feed

logger = logging.getLogger(__name__)

MONTH_BARS = 21          # trading days back for the one-month move
HISTORY_DAYS = 400       # enough to reach the last close of the previous year from any date

# (symbol, display name, kind, live). kind "yield" is shown as a level with the change in basis points.
GROUPS = (
    ("indexes", "Indexes", (
        ("^GSPC", "S&P 500", "pct", False), ("^IXIC", "Nasdaq", "pct", False),
        ("^DJI", "Dow", "pct", False), ("^RUT", "Russell 2000", "pct", False))),
    ("macro", "Volatility, rates, commodities, crypto", (
        ("^VIX", "VIX", "pct", False), ("^TNX", "10-year yield", "yield", False),
        ("DX-Y.NYB", "US dollar", "pct", False), ("GC=F", "Gold", "pct", False),
        ("CL=F", "Oil (WTI)", "pct", False), ("BTC-USD", "Bitcoin", "pct", False))),
    ("sectors", "Sectors", (
        ("XLK", "Technology", "pct", True), ("XLC", "Communication", "pct", True),
        ("XLY", "Consumer discretionary", "pct", True), ("XLF", "Financials", "pct", True),
        ("XLI", "Industrials", "pct", True), ("XLV", "Health care", "pct", True),
        ("XLP", "Consumer staples", "pct", True), ("XLU", "Utilities", "pct", True),
        ("XLRE", "Real estate", "pct", True), ("XLB", "Materials", "pct", True),
        ("XLE", "Energy", "pct", True))),
)

FETCH_TIMEOUT_S = 15.0
_lock = threading.Lock()
_cache: dict = {"at": 0.0, "open": None, "data": None}


# ── Pure maths ───────────────────────────────────────────────────────────────

def _move(price: float, ref: float | None, kind: str) -> float | None:
    """Percent change, or basis points for a yield. None when there is no usable reference."""
    if ref is None or ref <= 0 or price is None:
        return None
    if kind == "yield":
        return round((price - ref) * 100.0, 1)
    return round((price / ref - 1.0) * 100.0, 2)


def summarize(rows: list, now: datetime, kind: str = "pct", live: tuple | None = None) -> dict | None:
    """`rows` is [(date, close)] oldest first. `live` is (price, previous_close, traded_at) from a real-time source
    and is used only when its trade is recent. Returns None when there isn't enough data to say anything."""
    if not rows or len(rows) < 2:
        return None
    price, prev, source = rows[-1][1], rows[-2][1], "yahoo"
    if live:
        lp, lprev, traded_at = live
        if lprev and lprev > 0 and price_feed.accept_trade(lp, traded_at, now):
            price, prev, source = float(lp), float(lprev), "alpaca"
    if price is None or price <= 0:
        return None
    year = now.astimezone(price_feed.ET).year
    ytd_ref = next((c for d, c in reversed(rows) if d.year < year), None)
    month_ref = rows[-1 - MONTH_BARS][1] if len(rows) > MONTH_BARS else None
    return {
        "price": round(price, 4),
        "change": round(price - prev, 4),
        "change_pct": _move(price, prev, "pct") if kind != "yield" else None,
        "change_bps": _move(price, prev, "yield") if kind == "yield" else None,
        "month": _move(price, month_ref, kind),
        "ytd": _move(price, ytd_ref, kind),
        "source": source,
        "as_of_day": rows[-1][0].isoformat(),
    }


def sector_summary(items: list) -> dict | None:
    """How broad the move is: advancers, decliners, leader and laggard by day change."""
    got = [i for i in items if i.get("change_pct") is not None]
    if not got:
        return None
    best = max(got, key=lambda i: i["change_pct"])
    worst = min(got, key=lambda i: i["change_pct"])
    return {"up": sum(1 for i in got if i["change_pct"] > 0), "down": sum(1 for i in got if i["change_pct"] < 0),
            "count": len(got),
            "leader": {"symbol": best["symbol"], "name": best["name"], "change_pct": best["change_pct"]},
            "laggard": {"symbol": worst["symbol"], "name": worst["name"], "change_pct": worst["change_pct"]}}


def build_overview(now: datetime, history_fn, live_fn) -> dict:
    """`history_fn(symbol) -> [(date, close)]` and `live_fn(symbols) -> {symbol: (price, prev_close, traded_at)}` are
    injected. A symbol with no data is listed with price None and named in `missing`; it never fails the whole call."""
    is_open = price_feed.is_market_hours(now)
    specs = [(g, s) for g, _, symbols in GROUPS for s in symbols]
    history: dict = {}
    pool = ThreadPoolExecutor(max_workers=8)
    try:
        futures = {pool.submit(history_fn, s[0]): s[0] for _, s in specs}
        done, _ = wait(futures, timeout=FETCH_TIMEOUT_S)
        for f in done:
            try:
                history[futures[f]] = f.result()
            except Exception as exc:
                logger.debug("market overview %s failed: %s", futures[f], exc)
    finally:
        pool.shutdown(wait=False)
    live: dict = {}
    if is_open:
        wanted = [s[0] for _, s in specs if s[3]]
        try:
            live = live_fn(wanted) or {}
        except Exception as exc:                       # the preferred source never breaks the page
            logger.warning("market overview live prices failed, using Yahoo: %s", str(exc)[:120])
    groups, missing = [], []
    today = now.astimezone(price_feed.ET).date().isoformat()
    for key, title, symbols in GROUPS:
        items = []
        for symbol, name, kind, wants_live in symbols:
            res = summarize(history.get(symbol) or [], now, kind, live.get(symbol) if wants_live else None)
            if res is None:
                missing.append(symbol)
            if res and is_open and res["source"] != "alpaca" and res["as_of_day"] < today:
                res["stale"] = True      # Yahoo has no bar for today yet: the move shown is the previous session's
            items.append({"symbol": symbol, "name": name, "kind": kind, **(res or {"price": None})})
        groups.append({"key": key, "title": title, "items": items})
    sectors = next(g["items"] for g in groups if g["key"] == "sectors")
    return {"updated": now.astimezone(timezone.utc).isoformat(), "market_open": is_open, "groups": groups,
            "sectors_summary": sector_summary(sectors), "missing": missing,
            "note": ("Sector ETFs use Alpaca trades while the market is open; indexes, futures and crypto come from "
                     "Yahoo and can lag by a few minutes.")}


# ── Data sources ─────────────────────────────────────────────────────────────

def _history(symbol: str) -> list:
    from .strategies import yf_client as yf
    df = yf.fetch_history(symbol, HISTORY_DAYS)
    if df is None or df.empty:
        return []
    return [(ts.date(), float(c)) for ts, c in df["Close"].items()]


def _alpaca_snapshots(symbols) -> dict:
    """{SYMBOL: (last trade price, previous day's close, trade time)} from Alpaca's IEX snapshot, using the paper-account
    keys from the environment (market data is the same for any account). {} when no keys are configured."""
    from .config import settings
    key, secret = settings.alpaca_paper_key, settings.alpaca_paper_secret
    if not key or not secret or not symbols:
        return {}
    from alpaca.data.enums import DataFeed
    from alpaca.data.historical import StockHistoricalDataClient
    from alpaca.data.requests import StockSnapshotRequest
    client = StockHistoricalDataClient(key, secret)
    request = StockSnapshotRequest(symbol_or_symbols=list(symbols), feed=DataFeed.IEX)
    pool = ThreadPoolExecutor(max_workers=1)
    try:                                                # a hard time limit: never hang the page on a slow feed
        snaps = pool.submit(client.get_stock_snapshot, request).result(timeout=8)
    finally:
        pool.shutdown(wait=False)
    out = {}
    for sym, snap in snaps.items():
        trade, prev_bar = getattr(snap, "latest_trade", None), getattr(snap, "previous_daily_bar", None)
        if trade is not None and prev_bar is not None:
            out[sym] = (trade.price, prev_bar.close, trade.timestamp)
    return out


def get_overview(now: datetime | None = None, history_fn=_history, live_fn=_alpaca_snapshots, cache=_cache) -> dict:
    """Shared by every viewer: public data, so one short cache serves all (60 s while the market is open, 15 min
    otherwise). A cached closed-market answer is dropped the moment the market opens. Failures are never cached."""
    now = now or datetime.now(timezone.utc)
    is_open = price_feed.is_market_hours(now)
    with _lock:
        fresh = cache["data"] is not None and cache["open"] == is_open \
            and time.time() - cache["at"] < price_feed.ttl_seconds(now)
        if fresh:
            return cache["data"]
        data = build_overview(now, history_fn, live_fn)
        total = sum(len(g["items"]) for g in data["groups"])
        if len(data["missing"]) < total:
            cache.update(at=time.time(), open=is_open, data=data)
        return data
