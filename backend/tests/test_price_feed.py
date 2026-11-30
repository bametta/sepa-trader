"""Price-feed rules: market hours, TTLs, trusting only fresh Alpaca trades, and falling back to Yahoo."""
import unittest
from datetime import datetime, timedelta, timezone

from tests._loader import load

pf = load("price_feed")
UTC = timezone.utc
OPEN = datetime(2026, 11, 30, 15, 30, tzinfo=UTC)          # Mon 10:30 ET, market open
CLOSED = datetime(2026, 11, 30, 23, 0, tzinfo=UTC)         # Mon 18:00 ET, after the close


class Recorder:
    def __init__(self, alpaca=None, yahoo=None, alpaca_error=None):
        self.alpaca, self.yahoo, self.alpaca_error = alpaca or {}, yahoo or {}, alpaca_error
        self.alpaca_calls, self.yahoo_calls = [], []

    def alpaca_fn(self, syms):
        self.alpaca_calls.append(list(syms))
        if self.alpaca_error:
            raise self.alpaca_error
        return {s: self.alpaca[s] for s in syms if s in self.alpaca}

    def yahoo_fn(self, syms):
        self.yahoo_calls.append(list(syms))
        return {s: self.yahoo[s] for s in syms if s in self.yahoo}


class MarketHoursTests(unittest.TestCase):
    def test_open_and_closed_edges_in_both_dst_and_standard_time(self):
        cases = [
            (datetime(2026, 12, 1, 14, 30, tzinfo=UTC), True),     # 9:30 ET (EST)
            (datetime(2026, 12, 1, 14, 29, tzinfo=UTC), False),
            (datetime(2026, 12, 1, 20, 59, tzinfo=UTC), True),     # 15:59 ET
            (datetime(2026, 12, 1, 21, 0, tzinfo=UTC), False),     # 16:00 ET
            (datetime(2026, 6, 1, 13, 30, tzinfo=UTC), True),      # 9:30 ET (EDT)
            (datetime(2026, 6, 1, 13, 29, tzinfo=UTC), False),
            (datetime(2026, 11, 28, 16, 0, tzinfo=UTC), False),    # Saturday
            (datetime(2026, 11, 29, 16, 0, tzinfo=UTC), False),    # Sunday
        ]
        for when, expected in cases:
            with self.subTest(when=when):
                self.assertEqual(pf.is_market_hours(when), expected)

    def test_ttl_is_short_only_while_open(self):
        self.assertEqual(pf.ttl_seconds(OPEN), 60)
        self.assertEqual(pf.ttl_seconds(CLOSED), 900)


class AcceptTradeTests(unittest.TestCase):
    def test_only_recent_positive_trades_are_trusted(self):
        self.assertTrue(pf.accept_trade(100.0, OPEN - timedelta(minutes=2), OPEN))
        self.assertTrue(pf.accept_trade(100.0, OPEN - timedelta(minutes=10), OPEN))
        self.assertFalse(pf.accept_trade(100.0, OPEN - timedelta(minutes=11), OPEN))
        self.assertFalse(pf.accept_trade(100.0, OPEN - timedelta(hours=3), OPEN))
        self.assertFalse(pf.accept_trade(0, OPEN, OPEN))
        self.assertFalse(pf.accept_trade(None, OPEN, OPEN))
        self.assertFalse(pf.accept_trade(100.0, None, OPEN))

    def test_naive_timestamps_are_read_as_utc_and_small_clock_skew_is_tolerated(self):
        self.assertTrue(pf.accept_trade(100.0, (OPEN - timedelta(minutes=1)).replace(tzinfo=None), OPEN))
        self.assertTrue(pf.accept_trade(100.0, OPEN + timedelta(seconds=2), OPEN))
        self.assertFalse(pf.accept_trade(100.0, OPEN + timedelta(minutes=5), OPEN))      # future trade: not trusted


class SymbolTests(unittest.TestCase):
    def test_only_plain_us_tickers_go_to_alpaca(self):
        for s in ("VTI", "QQQM", "BND", "T"):
            self.assertTrue(pf.is_stock_symbol(s), s)
        for s in ("BTC-USD", "BRK.B", "FXAIX1", "", "vti", None):
            self.assertFalse(pf.is_stock_symbol(s), s)


class ResolveTests(unittest.TestCase):
    def test_fresh_alpaca_trade_wins_and_stale_or_non_stock_symbols_use_yahoo(self):
        r = Recorder(alpaca={"VTI": (360.5, OPEN - timedelta(seconds=30)), "TIP": (105.0, OPEN - timedelta(hours=4))},
                     yahoo={"TIP": 104.9, "BTC-USD": 60000.0})
        prices, meta = pf.resolve_prices(["vti", "TIP", "BTC-USD"], OPEN, {}, r.alpaca_fn, r.yahoo_fn)
        self.assertEqual(prices, {"VTI": 360.5, "TIP": 104.9, "BTC-USD": 60000.0})
        self.assertEqual(r.alpaca_calls, [["TIP", "VTI"]])                  # crypto never asked of Alpaca
        self.assertEqual(sorted(r.yahoo_calls[0]), ["BTC-USD", "TIP"])
        self.assertEqual((meta["alpaca"], meta["yahoo"], meta["cached"]), (1, 2, 0))
        self.assertTrue(meta["market_open"])

    def test_alpaca_failure_falls_back_to_yahoo_without_raising(self):
        r = Recorder(yahoo={"VTI": 359.0}, alpaca_error=RuntimeError("401 unauthorized"))
        prices, meta = pf.resolve_prices(["VTI"], OPEN, {}, r.alpaca_fn, r.yahoo_fn)
        self.assertEqual(prices, {"VTI": 359.0})
        self.assertEqual((meta["alpaca"], meta["yahoo"]), (0, 1))

    def test_when_the_market_is_closed_alpaca_is_not_asked(self):
        r = Recorder(alpaca={"VTI": (360.0, CLOSED)}, yahoo={"VTI": 359.0})
        prices, _ = pf.resolve_prices(["VTI"], CLOSED, {}, r.alpaca_fn, r.yahoo_fn)
        self.assertEqual(prices, {"VTI": 359.0})
        self.assertEqual(r.alpaca_calls, [])

    def test_cache_is_reused_for_60s_while_open_then_refreshed(self):
        r = Recorder(alpaca={"VTI": (360.0, OPEN)})
        cache = {}
        pf.resolve_prices(["VTI"], OPEN, cache, r.alpaca_fn, r.yahoo_fn)
        _, meta = pf.resolve_prices(["VTI"], OPEN + timedelta(seconds=30), cache, r.alpaca_fn, r.yahoo_fn)
        self.assertEqual((len(r.alpaca_calls), meta["cached"]), (1, 1))
        r.alpaca["VTI"] = (361.0, OPEN + timedelta(seconds=70))
        prices, _ = pf.resolve_prices(["VTI"], OPEN + timedelta(seconds=70), cache, r.alpaca_fn, r.yahoo_fn)
        self.assertEqual((len(r.alpaca_calls), prices["VTI"]), (2, 361.0))

    def test_cache_lasts_15_minutes_when_closed(self):
        r = Recorder(yahoo={"VTI": 359.0})
        cache = {}
        pf.resolve_prices(["VTI"], CLOSED, cache, r.alpaca_fn, r.yahoo_fn)
        pf.resolve_prices(["VTI"], CLOSED + timedelta(minutes=14), cache, r.alpaca_fn, r.yahoo_fn)
        self.assertEqual(len(r.yahoo_calls), 1)
        pf.resolve_prices(["VTI"], CLOSED + timedelta(minutes=16), cache, r.alpaca_fn, r.yahoo_fn)
        self.assertEqual(len(r.yahoo_calls), 2)

    def test_reports_missing_symbols_and_drops_empty_prices(self):
        r = Recorder(yahoo={"AAA": 10.0, "BBB": 0})
        prices, meta = pf.resolve_prices(["AAA", "BBB", "CCC", None, ""], CLOSED, {}, r.alpaca_fn, r.yahoo_fn)
        self.assertEqual(prices, {"AAA": 10.0})
        self.assertEqual(meta["missing"], ["BBB", "CCC"])

    def test_reports_how_stale_the_reused_prices_are(self):
        r = Recorder(alpaca={"VTI": (360.0, OPEN)})
        cache = {}
        pf.resolve_prices(["VTI"], OPEN, cache, r.alpaca_fn, r.yahoo_fn)
        _, meta = pf.resolve_prices(["VTI"], OPEN + timedelta(seconds=40), cache, r.alpaca_fn, r.yahoo_fn)
        self.assertEqual(meta["oldest_age_s"], 40)


if __name__ == "__main__":
    unittest.main()
