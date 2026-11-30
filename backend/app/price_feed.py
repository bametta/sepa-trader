"""
Price-feed rules for the savings tracker, kept free of network and database code so they can be tested alone.

During US market hours, stocks and ETFs are priced from Alpaca's market data (last trade, IEX feed) and the cache is
short (60 s). A trade is only trusted if it is recent: thinly traded ETFs can go a long time without an IEX trade, and
an old trade would show a wrong price, so those symbols fall back to Yahoo. Outside market hours, and for anything
Alpaca does not carry (crypto, mutual funds), Yahoo is used with the long cache (15 min). A failure of Alpaca is
never an error; it just means everything comes from Yahoo.
"""
import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
LIVE_TTL = 60            # seconds a price is reused while the market is open
IDLE_TTL = 15 * 60       # seconds a price is reused otherwise
MAX_TRADE_AGE = timedelta(minutes=10)
STOCK_SYMBOL = re.compile(r"^[A-Z]{1,5}$")        # plain US tickers; BRK.B, BTC-USD, mutual funds etc. go to Yahoo


_last_warn = [0.0]


def _warn_once(message: str, ts: float, every: float = 600.0) -> None:
    """Log a failure at most every 10 minutes, so a bad key does not fill the log once a minute."""
    if ts - _last_warn[0] >= every:
        _last_warn[0] = ts
        logger.warning(message)


def is_market_hours(now: datetime) -> bool:
    """Mon-Fri 9:30-16:00 Eastern. Holidays are not modelled: on a holiday no fresh trades exist, so the stale-trade
    rule sends every symbol to Yahoo anyway."""
    et = now.astimezone(ET)
    if et.weekday() >= 5:
        return False
    minutes = et.hour * 60 + et.minute
    return 9 * 60 + 30 <= minutes < 16 * 60


def ttl_seconds(now: datetime) -> int:
    return LIVE_TTL if is_market_hours(now) else IDLE_TTL


def is_stock_symbol(sym: str) -> bool:
    return bool(STOCK_SYMBOL.match(sym or ""))


def accept_trade(price, traded_at, now: datetime) -> bool:
    """A last trade is used only if it has a positive price and happened in the last 10 minutes."""
    if not price or price <= 0 or traded_at is None:
        return False
    if traded_at.tzinfo is None:
        traded_at = traded_at.replace(tzinfo=timezone.utc)
    age = now - traded_at
    return timedelta(0) <= age <= MAX_TRADE_AGE or (timedelta(seconds=-5) <= age < timedelta(0))   # tolerate clock skew


def resolve_prices(symbols, now: datetime, cache: dict, alpaca_fn, yahoo_fn) -> tuple[dict, dict]:
    """Returns ({SYMBOL: price}, meta). `alpaca_fn(symbols) -> {sym: (price, datetime)}` and
    `yahoo_fn(symbols) -> {sym: price}` are injected. `cache` maps SYMBOL -> (stored_at, price, ...)."""
    syms = sorted({s.upper() for s in symbols if s})
    ts = now.timestamp()
    ttl = ttl_seconds(now)
    prices, meta = {}, {"alpaca": 0, "yahoo": 0, "cached": 0, "market_open": is_market_hours(now),
                        "updated": now.astimezone(timezone.utc).isoformat()}
    need, ages = [], []
    for s in syms:
        hit = cache.get(s)
        if hit and ts - hit[0] < ttl:
            prices[s] = hit[1]
            ages.append(ts - hit[0])
            meta["cached"] += 1
        else:
            need.append(s)
    if need and meta["market_open"]:
        candidates = [s for s in need if is_stock_symbol(s)]
        trades = {}
        if candidates:
            try:
                trades = alpaca_fn(candidates) or {}
            except Exception as exc:                       # never let the preferred source break the page
                _warn_once("alpaca price feed failed, using Yahoo: %s" % str(exc)[:120], ts)
        for s, (price, traded_at) in trades.items():
            s = s.upper()
            if s in need and accept_trade(price, traded_at, now):
                prices[s] = float(price)
                cache[s] = (ts, float(price), "alpaca")
                meta["alpaca"] += 1
        need = [s for s in need if s not in prices]
    if need:
        for s, price in (yahoo_fn(need) or {}).items():
            if price:
                prices[s] = float(price)
                cache[s] = (ts, float(price), "yahoo")
                meta["yahoo"] += 1
    meta["missing"] = [s for s in syms if s not in prices]
    meta["oldest_age_s"] = round(max(ages)) if ages else 0     # how stale the most-reused price is
    return prices, meta
